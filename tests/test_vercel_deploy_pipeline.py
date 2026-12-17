from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import json
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest
from app.models import Deployment, DeploymentRelease, OAuthToken, Project, User
from app.schemas import DetectedStack, ServiceSpec, SessionOverrides
from app.services import deploy_service as deploy_service_mod
from app.services.builder import prepare_fast_standard_artifacts
from app.services.detector import detect_stack
from app.services.github_import_service import GitHubImportService
from fastapi.testclient import TestClient


async def _seed_user_with_token(
    app: Any,
    tc: TestClient,
    *,
    user_id: str,
    github_id: int,
    username: str,
    access_token: str = "ghu_valid_tok",
) -> dict[str, str]:
    now = datetime.now(UTC)
    async with app.state.db.session() as s:
        async with s.begin():
            if await s.get(User, user_id) is None:
                s.add(
                    User(
                        id=user_id,
                        github_id=github_id,
                        username=username,
                        email=f"{username}@example.com",
                        created_at=now,
                        updated_at=now,
                    )
                )
            existing_tok = await s.get(OAuthToken, (user_id, "github"))
            enc_acc = app.state.crypto_service.encrypt(access_token)
            enc_ref = app.state.crypto_service.encrypt("ghr_refresh_tok")
            if existing_tok is None:
                s.add(
                    OAuthToken(
                        user_id=user_id,
                        provider="github",
                        access_token_enc=enc_acc,
                        refresh_token_enc=enc_ref,
                        expires_at=now + timedelta(hours=6),
                        updated_at=now,
                    )
                )
            else:
                existing_tok.access_token_enc = enc_acc
                existing_tok.refresh_token_enc = enc_ref
                existing_tok.expires_at = now + timedelta(hours=6)

    tok, csrf, _ = app.state.auth_service.issue_session_cookie_token(
        user_id=user_id,
        role="user",
        scopes=("sessions", "terminal"),
    )
    tc.cookies.set("branchbox_auth", tok)
    return {"X-CSRF-Token": csrf, "Origin": app.state.settings.public_origin}


def _b64_content(text: str) -> dict[str, Any]:
    return {
        "type": "file",
        "encoding": "base64",
        "size": len(text.encode("utf-8")),
        "content": base64.b64encode(text.encode("utf-8")).decode("ascii"),
    }


@pytest.mark.asyncio
async def test_github_repos_merge_dedup_filter_cache_and_install_url(
    isolated_app: tuple[Any, ...],
) -> None:
    app, settings, _, _, fake_redis = isolated_app
    settings.github_app_slug = "branchbox-app"
    settings.github_client_id = "Iv123"
    await app.state.db.init_db()

    api_calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        api_calls.append(path)
        if path == "/user/installations":
            return httpx.Response(200, json={"installations": [{"id": 77}]})
        if path == "/user/installations/77/repositories":
            return httpx.Response(
                200,
                json={
                    "repositories": [
                        {
                            "id": 101,
                            "full_name": "acme-org/private-portal",
                            "name": "private-portal",
                            "owner": {"login": "acme-org"},
                            "private": True,
                            "default_branch": "main",
                            "language": "TypeScript",
                            "pushed_at": "2026-12-10T10:00:00Z",
                            "html_url": "https://github.com/acme-org/private-portal",
                            "permissions": {"push": True, "admin": False},
                        },
                        {
                            "id": 102,
                            "full_name": "devuser/shared-app",
                            "name": "shared-app",
                            "owner": {"login": "devuser"},
                            "private": False,
                            "default_branch": "main",
                            "language": "Python",
                            "pushed_at": "2026-12-11T10:00:00Z",
                            "html_url": "https://github.com/devuser/shared-app",
                        },
                    ]
                },
            )
        if path == "/user/repos":
            return httpx.Response(
                200,
                json=[
                    {
                        "id": 102,
                        "full_name": "devuser/shared-app",
                        "name": "shared-app",
                        "owner": {"login": "devuser"},
                        "private": False,
                        "default_branch": "main",
                        "language": "Python",
                        "pushed_at": "2026-12-11T10:00:00Z",
                        "html_url": "https://github.com/devuser/shared-app",
                    },
                    {
                        "id": 103,
                        "full_name": "devuser/landing-site",
                        "name": "landing-site",
                        "owner": {"login": "devuser"},
                        "private": False,
                        "default_branch": "master",
                        "language": "JavaScript",
                        "pushed_at": "2026-12-09T08:00:00Z",
                        "html_url": "https://github.com/devuser/landing-site",
                    },
                ],
            )
        return httpx.Response(404, json={"message": "not found"})

    app.state.github_import_service = GitHubImportService(
        settings=settings,
        db=app.state.db,
        github_auth=app.state.github_auth,
        redis_client=fake_redis,
        http_client_factory=lambda: httpx.AsyncClient(
            base_url="https://api.github.com",
            transport=httpx.MockTransport(handler),
        ),
    )

    tc = TestClient(app)
    await _seed_user_with_token(
        app, tc, user_id="usr_gh_1", github_id=501, username="devuser"
    )

    inst_resp = tc.get("/api/github/install-url")
    assert inst_resp.status_code == 200
    assert inst_resp.json()["url"] == "https://github.com/apps/branchbox-app/installations/new"
    assert inst_resp.json()["app_slug"] == "branchbox-app"

    r1 = tc.get("/api/github/repos")
    assert r1.status_code == 200
    body = r1.json()
    assert body["cached"] is False
    assert body["total"] == 3
    # Sorted by pushed_at descending; deduplicated devuser/shared-app keeps installation_id
    assert [it["full_name"] for it in body["items"]] == [
        "devuser/shared-app",
        "acme-org/private-portal",
        "devuser/landing-site",
    ]
    assert body["items"][0]["installation_id"] == 77
    assert body["items"][0]["from_installation"] is True
    assert body["owners"] == ["devuser", "acme-org"]

    calls_after_first = len(api_calls)
    r2 = tc.get("/api/github/repos?owner=acme-org&q=portal")
    assert r2.status_code == 200
    b2 = r2.json()
    assert b2["cached"] is True
    assert len(api_calls) == calls_after_first  # Served from 60s Redis cache
    assert [it["full_name"] for it in b2["items"]] == ["acme-org/private-portal"]

    r3 = tc.get("/api/github/repos?refresh=1")
    assert r3.status_code == 200
    assert r3.json()["cached"] is False
    assert len(api_calls) > calls_after_first


@pytest.mark.asyncio
async def test_github_inspect_monorepo_vite_and_streamlit(
    isolated_app: tuple[Any, ...],
) -> None:
    app, settings, _, _, fake_redis = isolated_app
    await app.state.db.init_db()

    files_by_repo: dict[str, dict[str, Any]] = {
        "acme/mono": {
            "default_branch": "main",
            "branches": [{"name": "main"}, {"name": "staging"}],
            "tree": [
                {"path": "package.json", "type": "blob"},
                {"path": "pnpm-workspace.yaml", "type": "blob"},
                {"path": "pnpm-lock.yaml", "type": "blob"},
                {"path": "apps/web/package.json", "type": "blob"},
                {"path": "apps/web/prisma/schema.prisma", "type": "blob"},
                {"path": "apps/web/.env.example", "type": "blob"},
                {"path": "apps/api/requirements.txt", "type": "blob"},
                {"path": "apps/api/main.py", "type": "blob"},
            ],
            "contents": {
                "package.json": json.dumps({"name": "mono", "private": True, "workspaces": ["apps/*"]}),
                "apps/web/package.json": json.dumps(
                    {
                        "name": "@mono/web",
                        "dependencies": {"next": "15.5.0", "@prisma/client": "6.0.0"},
                        "scripts": {"build": "next build", "start": "next start"},
                    }
                ),
                "apps/web/.env.example": "DATABASE_URL=\nNEXTAUTH_SECRET=changeme\nPORT=3000\n",
                "apps/api/requirements.txt": "fastapi>=0.115\nuvicorn\n",
                "apps/api/main.py": "from fastapi import FastAPI\napp = FastAPI()\n",
            },
        },
        "acme/vite-spa": {
            "default_branch": "main",
            "branches": [{"name": "main"}],
            "tree": [
                {"path": "package.json", "type": "blob"},
                {"path": "package-lock.json", "type": "blob"},
                {"path": "src/main.tsx", "type": "blob"},
            ],
            "contents": {
                "package.json": json.dumps(
                    {
                        "name": "vite-spa",
                        "dependencies": {"react": "19.0.0"},
                        "devDependencies": {"vite": "6.0.0"},
                        "scripts": {"dev": "vite", "build": "vite build"},
                    }
                )
            },
        },
        "acme/py-dashboard": {
            "default_branch": "main",
            "branches": [{"name": "main"}],
            "tree": [
                {"path": "requirements.txt", "type": "blob"},
                {"path": "streamlit_app.py", "type": "blob"},
            ],
            "contents": {
                "requirements.txt": "streamlit==1.40.0\npandas\n",
                "streamlit_app.py": "import streamlit as st\nst.title('Hi')\n",
            },
        },
    }

    def handler(request: httpx.Request) -> httpx.Response:
        parts = request.url.path.strip("/").split("/")
        # /repos/{owner}/{repo}...
        if len(parts) < 3 or parts[0] != "repos":
            return httpx.Response(404)
        key = f"{parts[1]}/{parts[2]}"
        repo_spec = files_by_repo.get(key)
        if not repo_spec:
            return httpx.Response(404)
        if len(parts) == 3:
            return httpx.Response(
                200,
                json={
                    "full_name": key,
                    "private": False,
                    "default_branch": repo_spec["default_branch"],
                    "html_url": f"https://github.com/{key}",
                    "clone_url": f"https://github.com/{key}.git",
                },
            )
        if parts[3] == "branches":
            return httpx.Response(200, json=repo_spec["branches"])
        if len(parts) >= 5 and parts[3] == "git" and parts[4] == "trees":
            return httpx.Response(200, json={"tree": repo_spec["tree"]})
        if parts[3] == "contents":
            rel = "/".join(parts[4:])
            txt = repo_spec["contents"].get(rel)
            if txt is None:
                return httpx.Response(404)
            return httpx.Response(200, json=_b64_content(txt))
        return httpx.Response(404)

    app.state.github_import_service = GitHubImportService(
        settings=settings,
        db=app.state.db,
        github_auth=app.state.github_auth,
        redis_client=fake_redis,
        http_client_factory=lambda: httpx.AsyncClient(
            base_url="https://api.github.com",
            transport=httpx.MockTransport(handler),
        ),
    )

    tc = TestClient(app)
    headers = await _seed_user_with_token(
        app, tc, user_id="usr_insp", github_id=502, username="inspuser"
    )

    # 1) Next.js + Prisma monorepo auto-picks apps/web cleanly
    res_mono = tc.post("/api/github/inspect", headers=headers, json={"full_name": "acme/mono"})
    assert res_mono.status_code == 200, res_mono.text
    mono = res_mono.json()
    assert mono["root_dir"] == "apps/web"
    assert [c["path"] for c in mono["candidate_roots"]][:3] == [".", "apps/web", "apps/api"]
    assert mono["framework"] == "nextjs"
    assert mono["package_manager"] == "pnpm"
    assert mono["has_prisma"] is True
    assert mono["output_dir"] == ".next"
    # Env keys ONLY (never returning secrets/values)
    assert [k["key"] for k in mono["env_example_keys"]] == [
        "DATABASE_URL",
        "NEXTAUTH_SECRET",
        "PORT",
    ]
    assert mono["env_example_keys"][1]["is_secret"] is True
    assert "value" not in mono["env_example_keys"][1]

    # Switching root_dir to apps/api detects FastAPI cleanly
    res_api = tc.post(
        "/api/github/inspect",
        headers=headers,
        json={"full_name": "acme/mono", "branch": "staging", "root_dir": "apps/api"},
    )
    assert res_api.status_code == 200
    assert res_api.json()["framework"] == "fastapi"
    assert res_api.json()["branch"] == "staging"

    # 2) Vite SPA
    res_vite = tc.post("/api/github/inspect", headers=headers, json={"full_name": "acme/vite-spa"})
    assert res_vite.status_code == 200
    vite = res_vite.json()
    assert vite["framework"] == "vite"
    assert vite["output_dir"] == "dist"
    assert vite["package_manager"] == "npm"
    assert vite["start_cmd"] == ""

    # 3) Python Streamlit
    res_st = tc.post("/api/github/inspect", headers=headers, json={"full_name": "acme/py-dashboard"})
    assert res_st.status_code == 200
    st = res_st.json()
    assert st["framework"] == "streamlit"
    assert "--server.headless true" in st["start_cmd"]
    assert "0.0.0.0" in st["start_cmd"]


def test_static_spa_production_nginx_dockerfile_and_fast_preview_untouched(tmp_path: Path) -> None:
    (tmp_path / "package.json").write_text(
        json.dumps(
            {
                "name": "spa-demo",
                "dependencies": {"react": "19.0.0"},
                "devDependencies": {"vite": "6.0.0"},
                "scripts": {"dev": "vite", "build": "vite build"},
            }
        ),
        encoding="utf-8",
    )
    (tmp_path / "package-lock.json").write_text('{"lockfileVersion":3}', encoding="utf-8")

    # Fast preview stays on Node HMR dev server
    fast_stack = detect_stack(tmp_path, default_preview_mode="fast")
    assert fast_stack.preview_mode == "fast"
    assert fast_stack.static_spa_output_dir is None

    # Production deploy enables Nginx SPA output with SPA fallback & custom install_cmd support
    prod_stack = detect_stack(
        tmp_path,
        overrides=SessionOverrides(preview_mode="production", install_cmd="npm install --legacy-peer-deps"),
        default_preview_mode="production",
    )
    assert prod_stack.preview_mode == "production"
    assert prod_stack.static_spa_output_dir == "dist"
    assert prod_stack.install_cmd == "npm install --legacy-peer-deps"

    df_path = prepare_fast_standard_artifacts(
        tmp_path,
        prod_stack,
        prod_stack.services[0].cmd,
    )
    df_text = df_path.read_text(encoding="utf-8")
    assert "AS bb-builder" in df_text
    assert "npm install --legacy-peer-deps" in df_text
    assert "FROM nginx:1.27-alpine" in df_text
    assert "try_files $uri $uri/ /index.html;" in df_text
    assert "pid /tmp/nginx.pid;" in df_text
    assert "USER nginx" in df_text
    assert 'LABEL branchbox.mode="static-spa"' in df_text


@pytest.mark.asyncio
async def test_async_deploy_sse_stream_persisted_logs_and_promote_rollback(
    isolated_app: tuple[Any, ...],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    app, settings, orchestrator, _, fake_redis = isolated_app
    settings.traefik_dynamic_dir = tmp_path / "traefik"
    settings.traefik_dynamic_dir.mkdir(parents=True, exist_ok=True)
    await app.state.db.init_db()

    now = datetime.now(UTC)
    user_id = "usr_dep_1"
    proj_id = "proj_stream_1"
    async with app.state.db.session() as s:
        async with s.begin():
            s.add(
                User(
                    id=user_id,
                    github_id=601,
                    username="depowner",
                    email="depowner@example.com",
                    created_at=now,
                    updated_at=now,
                )
            )
            s.add(
                Project(
                    id=proj_id,
                    user_id=user_id,
                    name="Stream Web",
                    slug="stream-web",
                    source_type="git",
                    repo_url="https://github.com/depowner/stream-web",
                    default_branch="main",
                    workspace_volume_name="branchbox-ws-stream1",
                    workspace_status="sleeping",
                    last_active_at=now,
                    deploy_mode="manual",
                    runtime="node20",
                    start_command="npm start",
                    app_port=3000,
                    created_at=now,
                )
            )

    tok, csrf, _ = app.state.auth_service.issue_session_cookie_token(
        user_id=user_id,
        role="user",
        scopes=("sessions", "terminal"),
    )
    headers = {"X-CSRF-Token": csrf, "Origin": settings.public_origin}

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://branchbox.localtest.me",
        cookies={"branchbox_auth": tok},
        timeout=10.0,
    ) as client:
        # Ensure lazy init of deploy_service cleanly on isolated_app state
        await client.get(f"/api/projects/{proj_id}/deployments")
        svc = app.state.deploy_service
        assert svc is not None
        svc.redis = fake_redis

        # Subdomain check tests
        chk_ok = await client.get("/api/deployments/check-subdomain?subdomain=stream-web")
        assert chk_ok.status_code == 200 and chk_ok.json()["available"] is True
        chk_res = await client.get("/api/deployments/check-subdomain?subdomain=api")
        assert chk_res.status_code == 200 and chk_res.json()["available"] is False

        async def fake_stage(project: Project, staging_dir: Path, log_lines: list[str]) -> str:
            (staging_dir / "index.html").write_text("<h1>Hello</h1>", encoding="utf-8")
            log_lines.append("Cloned commit abc1234")
            return "abc1234"

        build_calls: list[str] = []

        async def fake_build_prod(
            *,
            img_name: str,
            build_log: Any,
            **kwargs: Any,
        ) -> None:
            del kwargs
            build_calls.append(img_name)
            await build_log("pnpm install --frozen-lockfile")
            await asyncio.sleep(0.05)
            await build_log("building static bundle...")

        async def fake_start_release(**kwargs: Any) -> tuple[str, str, str, str, str]:
            rid = kwargs["release_id"]
            return (f"cid-{rid}", f"app-{rid}", f"tid-{rid}", f"tap-{rid}", f"branchbox-deploy-{rid}")

        async def fake_wait_ready(**kwargs: Any) -> int:
            del kwargs
            return 3000

        async def fake_rm_res(**kwargs: Any) -> None:
            del kwargs
            return None

        async def fake_rm_img(_ref: str) -> None:
            return None

        async def fake_wait_live_route(pid: str, tap_name: str) -> None:
            del pid, tap_name
            return None

        monkeypatch.setattr(svc, "_stage_project_source", fake_stage)
        monkeypatch.setattr(svc, "_wait_for_live_route", fake_wait_live_route)
        monkeypatch.setattr(orchestrator, "build_production_image", fake_build_prod)
        monkeypatch.setattr(svc.sandbox_manager, "start_deploy_release", fake_start_release)
        monkeypatch.setattr(svc.sandbox_manager, "remove_deploy_release_resources", fake_rm_res)
        monkeypatch.setattr(svc.sandbox_manager, "remove_image_if_exists", fake_rm_img)
        monkeypatch.setattr(deploy_service_mod, "wait_for_deploy_ready", fake_wait_ready)

        # Trigger async deploy
        resp = await client.post(
            f"/api/projects/{proj_id}/deploy?async=1",
            headers=headers,
            json={"subdomain": "stream-web", "auto_deploy": False, "async_mode": True},
        )
        assert resp.status_code == 201, resp.text
        dep_data = resp.json()
        rel1_id = dep_data["releases"][0]["id"]
        assert dep_data["auto_deploy"] is False

        # Stream SSE until done
        sse_events: list[dict[str, Any]] = []
        async with client.stream(
            "GET", f"/api/projects/{proj_id}/deployments/{rel1_id}/stream"
        ) as stream_resp:
            assert stream_resp.status_code == 200
            async for line in stream_resp.aiter_lines():
                if line.startswith("data:"):
                    sse_events.append(json.loads(line[5:].strip()))
        assert any(ev.get("done") and ev.get("status") == "live" for ev in sse_events)

        # Persisted detail + logs survive refresh
        detail = await client.get(f"/api/projects/{proj_id}/deployments/{rel1_id}")
        assert detail.status_code == 200
        d_json = detail.json()
        assert d_json["release"]["status"] == "live"
        assert any("building static bundle" in ln for ln in d_json["logs"])

        # Trigger v2 sync & then promote v1 cleanly without rebuilding!
        resp2 = await client.post(f"/api/projects/{proj_id}/deploy", headers=headers, json={})
        assert resp2.status_code == 201
        rel2_id = resp2.json()["releases"][0]["id"]
        assert len(build_calls) == 2

        # Ensure fake docker daemon reports v1 image present for promote
        app.state.docker.images.add(d_json["release"]["image_ref"])
        promo = await client.post(f"/api/deployments/{rel1_id}/promote", headers=headers)
        assert promo.status_code == 200, promo.text
        assert promo.json()["active_release_id"] == rel1_id
        assert len(build_calls) == 2  # Zero rebuilds on promote!
        assert rel2_id != rel1_id


@pytest.mark.asyncio
async def test_github_webhook_hmac_verification_and_auto_deploy(
    isolated_app: tuple[Any, ...],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app, settings, _, _, _ = isolated_app
    settings.github_webhook_secret = "whsec_super_secret_123"
    await app.state.db.init_db()

    tc = TestClient(app)
    now = datetime.now(UTC)
    proj_id = "proj_wh_1"
    async with app.state.db.session() as s:
        async with s.begin():
            s.add(
                User(
                    id="usr_wh",
                    github_id=701,
                    username="whowner",
                    email="wh@example.com",
                    created_at=now,
                    updated_at=now,
                )
            )
            s.add(
                Project(
                    id=proj_id,
                    user_id="usr_wh",
                    name="Webhook Site",
                    slug="webhook-site",
                    source_type="git",
                    repo_url="https://github.com/whowner/Webhook-Site.git",
                    default_branch="main",
                    workspace_volume_name="branchbox-ws-wh",
                    workspace_status="sleeping",
                    last_active_at=now,
                    deploy_mode="manual",
                    runtime="node20",
                    start_command="npm start",
                    app_port=3000,
                    created_at=now,
                )
            )
            s.add(
                Deployment(
                    id="dep_wh_1",
                    project_id=proj_id,
                    subdomain="webhook-site",
                    image_ref="",
                    domain="webhook-site.apps.localtest.me",
                    status="live",
                    auto_deploy=True,
                    deploy_mode="auto",
                    branch="main",
                    created_at=now,
                    updated_at=now,
                )
            )

    payload_bytes = json.dumps(
        {
            "ref": "refs/heads/main",
            "deleted": False,
            "repository": {
                "full_name": "whowner/Webhook-Site",
                "html_url": "https://github.com/whowner/Webhook-Site",
            },
            "head_commit": {"message": "feat: deploy on push"},
        }
    ).encode("utf-8")

    # Reject invalid / missing HMAC
    bad_resp = tc.post(
        "/api/webhooks/github",
        content=payload_bytes,
        headers={"X-GitHub-Event": "push", "X-Hub-Signature-256": "sha256=deadbeef"},
    )
    assert bad_resp.status_code == 401

    tc.get("/health")  # ensure lifespan initialized app state
    svc = app.state.deploy_service
    if svc is None:
        from app.main import get_deploy_service

        tc.get(f"/api/deployments/check-subdomain?subdomain=pingcheck", headers={"x-branchbox-admin-key": settings.admin_bypass_token})
        svc = app.state.deploy_service

    enqueued_calls: list[dict[str, Any]] = []

    async def fake_run_async(**kwargs: Any) -> None:
        enqueued_calls.append(kwargs)

    monkeypatch.setattr(svc, "_run_async_release_job", fake_run_async)

    valid_sig = "sha256=" + hmac.new(
        settings.github_webhook_secret.encode("utf-8"),
        payload_bytes,
        hashlib.sha256,
    ).hexdigest()

    ok_resp = tc.post(
        "/api/webhooks/github",
        content=payload_bytes,
        headers={"X-GitHub-Event": "push", "X-Hub-Signature-256": valid_sig},
    )
    assert ok_resp.status_code == 200, ok_resp.text
    res_json = ok_resp.json()
    assert res_json["status"] == "manual_deploy_required"
    assert res_json["triggered_projects"] == []
    assert res_json["skipped_projects"] == [proj_id]
    assert res_json["deployment_ids"] == []
    await asyncio.sleep(0.05)
    assert len(enqueued_calls) == 0

    async with app.state.db.session() as s:
        proj = await s.get(Project, proj_id)
        assert proj is not None
        assert proj.latest_commit_message == "feat: deploy on push"


def test_error_classifier_precedence_and_file_location() -> None:
    from app.services.error_classifier import classify_build_error

    prisma = classify_build_error(
        "Error: @prisma/client did not initialize yet. Please run \"prisma generate\" "
        "and try to import it again.\nCannot find module './.prisma/client'"
    )
    assert prisma["code"] == "prisma_generate"
    assert "Prisma" in prisma["title"]

    read_only = classify_build_error(
        "npm ERR! code EROFS\nnpm ERR! syscall open\nnpm ERR! path /app/.next/cache\n"
        "npm ERR! errno -30\nnpm ERR! EROFS: read-only file system, open '/app/.next/cache'"
    )
    assert read_only["code"] == "read_only_filesystem"

    oom = classify_build_error("FATAL ERROR: Reached heap out of memory\n#10 ERROR: process exited with code 137")
    assert oom["code"] == "build_oom"

    missing_env = classify_build_error(
        "Error: Invalid environment variables: DATABASE_URL\nenvironment variable DATABASE_URL is not set"
    )
    assert missing_env["code"] == "missing_env"

    ts_error = classify_build_error(
        "./src/app/page.tsx:12:5\nType error: Property 'foo' does not exist on type 'Bar'."
    )
    assert ts_error["code"] == "typescript_error"
    assert ts_error["file"] == "src/app/page.tsx"
    assert ts_error["line"] == 12

    lockfile = classify_build_error("ERR_PNPM_OUTDATED_LOCKFILE Cannot install with frozen-lockfile")
    assert lockfile["code"] == "lockfile_mismatch"

    # Concrete classifier diagnoses still take precedence over the generic fallback.
    generic = classify_build_error("ERROR: failed to solve: process did not complete successfully")
    assert generic["code"] == "build_failed"
    assert generic["file"] is None and generic["line"] is None
    for key in ("title", "cause", "fix"):
        assert generic[key]
