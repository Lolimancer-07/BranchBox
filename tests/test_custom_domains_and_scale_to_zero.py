from __future__ import annotations

import asyncio
import importlib.util
import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import pytest
from app.models import CustomDomain, Project, User
from app.schemas import DetectedStack
from app.services import deploy_service as deploy_service_mod
from fastapi.testclient import TestClient
from sqlalchemy import func, inspect, select


def _load_docker_proxy_module():
    proxy_path = Path(__file__).resolve().parents[1] / "apps" / "docker-proxy" / "proxy.py"
    spec = importlib.util.spec_from_file_location("branchbox_docker_proxy_p2", proxy_path)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


async def _seed_user_and_project(
    app: Any,
    tc: TestClient,
    *,
    user_id: str,
    github_id: int,
    username: str,
    project_id: str,
    project_name: str = "My Production App",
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
            s.add(
                Project(
                    id=project_id,
                    user_id=user_id,
                    name=project_name,
                    slug=f"app-{project_id[-4:]}",
                    source_type="git",
                    repo_url="https://github.com/octocat/Hello-World",
                    default_branch="main",
                    workspace_volume_name=f"branchbox-ws-{project_id}",
                    workspace_status="sleeping",
                    last_active_at=now,
                    settings_json=json.dumps({"overrides": {"preview_mode": "production"}}),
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
    tc.cookies.set("branchbox_auth", tok)
    return {"X-CSRF-Token": csrf, "Origin": app.state.settings.public_origin}


def _patch_fast_deploy(app: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    svc = app.state.deploy_service
    assert svc is not None

    async def fake_stage_source(project: Project, staging_dir: Path, log_lines: list[str]) -> str:
        del project, log_lines
        (staging_dir / "package.json").write_text(
            '{"name":"app","scripts":{"build":"next build","start":"next start"}}'
        )
        return "deadbeef1234"

    def fake_detect_stack(_path: str, **_kwargs: Any) -> DetectedStack:
        return DetectedStack(
            languages=["node"],
            frameworks=["nextjs"],
            primary_web_port=3000,
        )

    async def fake_build_prod_image(**kwargs: Any) -> str:
        return str(kwargs["img_name"])

    async def fake_start_deploy_release(**kwargs: Any) -> tuple[str, str, str, str, str]:
        pid = kwargs["project_id"]
        rid = kwargs["release_id"]
        return (
            f"cid-app-{rid}",
            f"branchbox-deploy-{pid}-{rid}",
            f"cid-tap-{rid}",
            f"branchbox-deploy-tap-{pid}-{rid}",
            f"branchbox-deploy-{pid}-{rid}",
        )

    async def fake_remove_resources(**kwargs: Any) -> None:
        del kwargs

    async def fake_wait_ready(**kwargs: Any) -> int:
        del kwargs
        return 3000

    monkeypatch.setattr(svc, "_stage_project_source", fake_stage_source)
    monkeypatch.setattr(svc.orchestrator, "build_production_image", fake_build_prod_image)
    monkeypatch.setattr(svc.sandbox_manager, "start_deploy_release", fake_start_deploy_release)
    monkeypatch.setattr(svc.sandbox_manager, "remove_deploy_release_resources", fake_remove_resources)
    monkeypatch.setattr(deploy_service_mod, "wait_for_deploy_ready", fake_wait_ready)


def test_custom_domains_table_exists_and_domain_validation(isolated_app: Any) -> None:
    app = isolated_app[0]
    asyncio.run(app.state.db.ensure_initialized())
    tc = TestClient(app)

    async def _check_schema() -> set[str]:
        async with app.state.db.engine.connect() as conn:
            return await conn.run_sync(lambda sc: set(inspect(sc).get_table_names()))

    tables = asyncio.run(_check_schema())
    assert "custom_domains" in tables

    headers = asyncio.run(
        _seed_user_and_project(
            app,
            tc,
            user_id="usr_dom_1",
            github_id=7101,
            username="domuser",
            project_id="proj_dom_1",
            project_name="Domain App",
        )
    )

    invalid_domains = [
        "localhost",
        "app.localtest.me",
        "service.internal",
        "printer.local",
        "127.0.0.1",
        "::1",
        "*.example.com",
        "https://app.example.com",
        "app.example.com:8443",
        "branchbox.localtest.me",
        "foo.branchbox.localtest.me",
        "foo.apps.branchbox.localtest.me",
        "foo.preview.branchbox.localtest.me",
    ]
    for bad in invalid_domains:
        res = tc.post(
            "/api/projects/proj_dom_1/domains",
            json={"domain": bad},
            headers=headers,
        )
        assert res.status_code == 400, f"Expected 400 for {bad}, got {res.status_code}: {res.text}"

    ok = tc.post(
        "/api/projects/proj_dom_1/domains",
        json={"domain": "APP.Example.com."},
        headers=headers,
    )
    assert ok.status_code == 201, ok.text
    data = ok.json()
    assert data["domain"] == "app.example.com"
    assert data["verified"] is False
    assert data["txt_record_name"] == "_branchbox.app.example.com"
    assert data["txt_record_value"].startswith("branchbox-verify=")


def test_custom_domain_dns_verification_and_traefik_routes(
    isolated_app: Any,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    app = isolated_app[0]
    asyncio.run(app.state.db.ensure_initialized())
    tc = TestClient(app)
    app.state.settings.traefik_dynamic_dir = tmp_path / "traefik-dynamic"
    app.state.settings.public_scheme = "https"
    app.state.settings.base_domain = "branchbox.localtest.me"
    app.state.settings.allowed_origins = "https://branchbox.localtest.me,http://localhost:3002"

    headers = asyncio.run(
        _seed_user_and_project(
            app,
            tc,
            user_id="usr_dom_2",
            github_id=7102,
            username="verifyuser",
            project_id="proj_dom_2",
            project_name="Verify App",
        )
    )
    assert tc.get("/api/projects/proj_dom_2/deployments").status_code == 200
    _patch_fast_deploy(app, monkeypatch)

    dns_table: dict[tuple[str, str], list[str]] = {}

    async def fake_dns_lookup(hostname: str, record_type: str, _timeout: float) -> list[str]:
        return list(dns_table.get((hostname.lower(), record_type.upper()), []))

    app.state.deploy_service.dns_lookup = fake_dns_lookup

    dep_res = tc.post(
        "/api/projects/proj_dom_2/deploy",
        json={"subdomain": "verifyapp"},
        headers=headers,
    )
    assert dep_res.status_code == 201, dep_res.text
    route_file = app.state.settings.traefik_dynamic_dir / "deploy-proj_dom_2.yml"
    assert route_file.exists()

    add_cname = tc.post(
        "/api/projects/proj_dom_2/domains",
        json={"domain": "cname.example.org"},
        headers=headers,
    )
    assert add_cname.status_code == 201
    cname_dom = add_cname.json()

    add_txt = tc.post(
        "/api/projects/proj_dom_2/domains",
        json={"domain": "txt.example.org"},
        headers=headers,
    )
    assert add_txt.status_code == 201
    txt_dom = add_txt.json()

    content_before = route_file.read_text(encoding="utf-8")
    assert "cname.example.org" not in content_before
    assert "txt.example.org" not in content_before

    fail_res = tc.post(
        f"/api/projects/proj_dom_2/domains/{cname_dom['id']}/verify",
        headers=headers,
    )
    assert fail_res.status_code == 200
    assert fail_res.json()["verified"] is False
    assert fail_res.json()["matched_by"] == "none"
    assert "cname.example.org" not in route_file.read_text(encoding="utf-8")

    dns_table[("cname.example.org", "CNAME")] = ["verifyapp.apps.branchbox.localtest.me"]
    ok_cname = tc.post(
        f"/api/projects/proj_dom_2/domains/{cname_dom['id']}/verify",
        headers=headers,
    )
    assert ok_cname.status_code == 200
    assert ok_cname.json()["verified"] is True
    assert ok_cname.json()["matched_by"] == "cname"

    route_text = route_file.read_text(encoding="utf-8")
    assert "Host(`cname.example.org`)" in route_text
    assert "certResolver: letsencrypt_http" in route_text
    assert "sablier-deploy-proj_dom_2" in route_text

    dns_table[("_branchbox.txt.example.org", "TXT")] = [txt_dom["txt_record_value"]]
    ok_txt = tc.post(
        f"/api/projects/proj_dom_2/domains/{txt_dom['id']}/verify",
        headers=headers,
    )
    assert ok_txt.status_code == 200
    assert ok_txt.json()["verified"] is True
    assert ok_txt.json()["matched_by"] == "txt"

    route_text_2 = route_file.read_text(encoding="utf-8")
    assert "Host(`cname.example.org`)" in route_text_2
    assert "Host(`txt.example.org`)" in route_text_2

    other_headers = asyncio.run(
        _seed_user_and_project(
            app,
            tc,
            user_id="usr_dom_other",
            github_id=7199,
            username="otheruser",
            project_id="proj_dom_other",
        )
    )
    assert tc.get("/api/projects/proj_dom_2/domains", headers=other_headers).status_code == 403
    assert (
        tc.delete(
            f"/api/projects/proj_dom_2/domains/{cname_dom['id']}",
            headers=other_headers,
        ).status_code
        == 403
    )

    tok, csrf, _ = app.state.auth_service.issue_session_cookie_token(
        user_id="usr_dom_2",
        role="user",
        scopes=("sessions", "terminal"),
    )
    tc.cookies.set("branchbox_auth", tok)
    owner_headers = {"X-CSRF-Token": csrf, "Origin": app.state.settings.public_origin}

    del_res = tc.delete(
        f"/api/projects/proj_dom_2/domains/{cname_dom['id']}",
        headers=owner_headers,
    )
    assert del_res.status_code == 200
    route_after_del = route_file.read_text(encoding="utf-8")
    assert "cname.example.org" not in route_after_del
    assert "Host(`txt.example.org`)" in route_after_del

    async def _count_domains() -> int:
        async with app.state.db.session() as s:
            return int(
                (
                    await s.execute(
                        select(func.count(CustomDomain.id)).where(
                            CustomDomain.project_id == "proj_dom_2"
                        )
                    )
                ).scalar_one()
            )

    assert asyncio.run(_count_domains()) == 1


def test_scale_to_zero_sablier_middleware_and_always_on_quota(
    isolated_app: Any,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    app = isolated_app[0]
    asyncio.run(app.state.db.ensure_initialized())
    tc = TestClient(app)
    app.state.settings.traefik_dynamic_dir = tmp_path / "traefik-dynamic"
    app.state.settings.max_always_on_deployments_per_user = 1

    headers = asyncio.run(
        _seed_user_and_project(
            app,
            tc,
            user_id="usr_s2z",
            github_id=7201,
            username="s2zuser",
            project_id="proj_s2z_1",
            project_name="App One",
        )
    )
    headers = asyncio.run(
        _seed_user_and_project(
            app,
            tc,
            user_id="usr_s2z",
            github_id=7201,
            username="s2zuser",
            project_id="proj_s2z_2",
            project_name="App Two",
        )
    )
    assert tc.get("/api/projects/proj_s2z_1/deployments").status_code == 200
    _patch_fast_deploy(app, monkeypatch)

    d1 = tc.post(
        "/api/projects/proj_s2z_1/deploy",
        json={"subdomain": "s2zone"},
        headers=headers,
    )
    assert d1.status_code == 201, d1.text
    d2 = tc.post(
        "/api/projects/proj_s2z_2/deploy",
        json={"subdomain": "s2ztwo"},
        headers=headers,
    )
    assert d2.status_code == 201, d2.text

    route_1 = app.state.settings.traefik_dynamic_dir / "deploy-proj_s2z_1.yml"
    route_1_text = route_1.read_text(encoding="utf-8")
    assert "sablier-deploy-proj_s2z_1" in route_1_text
    assert "sablierUrl" in route_1_text
    assert 'sessionDuration: "900s"' in route_1_text

    p1 = tc.patch(
        "/api/projects/proj_s2z_1/deployments",
        json={"scale_to_zero": False, "idle_timeout_seconds": 1800},
        headers=headers,
    )
    assert p1.status_code == 200, p1.text
    assert p1.json()["scale_to_zero"] is False
    assert p1.json()["idle_timeout_seconds"] == 1800
    assert "sablier-deploy-proj_s2z_1" not in route_1.read_text(encoding="utf-8")

    p2 = tc.patch(
        "/api/projects/proj_s2z_2/deployments",
        json={"scale_to_zero": False},
        headers=headers,
    )
    assert p2.status_code == 429, p2.text


@pytest.mark.asyncio
async def test_docker_proxy_sablier_listener_only_allows_deploy_start_stop(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    proxy = _load_docker_proxy_module()

    containers = {
        "deploy-ok": {
            "Config": {
                "Labels": {
                    "branchbox.managed": "true",
                    "branchbox.role": "deploy",
                }
            }
        },
        "app-sandbox": {
            "Config": {
                "Labels": {
                    "branchbox.managed": "true",
                    "branchbox.role": "app",
                }
            }
        },
        "tap-sidecar": {
            "Config": {
                "Labels": {
                    "branchbox.managed": "true",
                    "branchbox.role": "tap",
                }
            }
        },
        "postgres-unmanaged": {
            "Config": {
                "Labels": {}
            }
        },
    }

    async def fake_get_container_info(ref: str) -> tuple[int, dict[str, Any] | None]:
        info = containers.get(ref)
        return (200, info) if info is not None else (404, None)

    monkeypatch.setattr(proxy, "_get_container_info", fake_get_container_info)

    for path in ("/_ping", "/v1.45/version", "/events", "/containers/json", "/containers/deploy-ok/json"):
        ok, reason = await proxy.authorize_sablier_request("GET", path, b"")
        assert ok, f"Expected GET {path} allowed, got {reason}"

    for action in ("start", "stop"):
        ok, reason = await proxy.authorize_sablier_request(
            "POST", f"/v1.45/containers/deploy-ok/{action}", b""
        )
        assert ok, f"Expected deploy {action} allowed, got {reason}"

        for forbidden_ref in ("app-sandbox", "tap-sidecar", "postgres-unmanaged", "missing"):
            ok_bad, _ = await proxy.authorize_sablier_request(
                "POST", f"/containers/{forbidden_ref}/{action}", b""
            )
            assert not ok_bad, f"Sablier must NOT {action} {forbidden_ref}"

    for method, path in (
        ("POST", "/containers/create"),
        ("POST", "/containers/deploy-ok/exec"),
        ("DELETE", "/containers/deploy-ok"),
        ("POST", "/volumes/create"),
        ("POST", "/networks/create"),
        ("GET", "/containers/deploy-ok/archive?path=/etc/passwd"),
    ):
        ok_bad, _ = await proxy.authorize_sablier_request(method, path, b"")
        assert not ok_bad, f"Sablier must block {method} {path}"


def test_dual_domain_production_tls_cookies_and_custom_domain_guards(
    isolated_app: Any,
    tmp_path: Path,
) -> None:
    from app.config import Settings
    from app.services.domain_service import validate_custom_domain
    from fastapi import HTTPException, Response

    app = isolated_app[0]
    dual_settings = Settings(
        PUBLIC_SCHEME="https",
        BASE_DOMAIN="branchbox.rocks",
        DEPLOY_BASE_DOMAIN="branchbox.tech",
        AUTH_SECRET="prod-secret-key-at-least-32-chars!!",
        BRANCHBOX_ENCRYPTION_KEY="AAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAAA=",
        ALLOW_INSECURE_LOCAL=False,
    )
    assert dual_settings.base_domain == "branchbox.rocks"
    assert dual_settings.preview_domain == "preview.branchbox.rocks"
    assert dual_settings.deploy_base_domain == "branchbox.tech"

    for forbidden in (
        "branchbox.rocks",
        "app.branchbox.rocks",
        "preview.branchbox.rocks",
        "branch.preview.branchbox.rocks",
        "branchbox.tech",
        "myapp.branchbox.tech",
    ):
        with pytest.raises(HTTPException) as exc_info:
            validate_custom_domain(forbidden, dual_settings)
        assert exc_info.value.status_code == 400

    assert validate_custom_domain("app.example.com", dual_settings) == "app.example.com"

    # Auth cookies stay host-only (no Domain= attribute -> bound strictly to BASE_DOMAIN, never leaked to branchbox.tech)
    resp = Response()
    app.state.auth_service.set_auth_cookie(resp, "signed-token")
    set_cookie_hdr = resp.headers.get("set-cookie", "").lower()
    assert "branchbox_auth=" in set_cookie_hdr
    assert "domain=" not in set_cookie_hdr

    # Traefik dynamic route for dual-domain emits wildcard TLS SANs for DEPLOY_BASE_DOMAIN
    from app.services.deploy_service import DeployService

    dual_settings.traefik_dynamic_dir = tmp_path / "traefik-dyn"
    deploy_svc = DeployService(
        settings=dual_settings,
        db=app.state.db,
        project_service=app.state.project_service,
        orchestrator=app.state.orchestrator,
        sandbox_manager=app.state.sandbox_manager,
        docker_client=app.state.docker,
    )
    deploy_svc._write_live_deploy_route(
        project_id="proj_dual",
        domain="demo.branchbox.tech",
        tap_cname="branchbox-deploy-tap-proj_dual-rel1",
        custom_domains=["custom.example.org"],
        scale_to_zero=True,
        idle_timeout_seconds=900,
        app_container_name="branchbox-deploy-proj_dual-rel1",
    )
    route_yaml = (dual_settings.traefik_dynamic_dir / "deploy-proj_dual.yml").read_text(encoding="utf-8")
    assert 'Host(`demo.branchbox.tech`)' in route_yaml
    assert 'main: "branchbox.tech"' in route_yaml
    assert '"*.branchbox.tech"' in route_yaml
    assert 'certResolver: letsencrypt_http' in route_yaml
