from __future__ import annotations

import asyncio
import base64
import importlib.util
import io
import json
import inspect as py_inspect
import os
import subprocess
import sys
import tarfile
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest
from app.models import OAuthToken, Project, User
from app.schemas import DetectedStack, ServiceSpec
from app.services import builder as builder_mod
from app.services.builder import (
    build_polyglot_image,
    prepare_fast_standard_artifacts,
    prepare_polyglot_artifacts,
    safe_extract_static_bundle,
)
from app.services.github_import_service import GitHubImportService
from app.services.health_prober import DeployStartupError, wait_for_worker_stable
from app.services.preflight_scanner import (
    classify_service_type,
    detect_sqlite_usage,
    scan_preflight_sources,
    strip_dockerfile_amd64_platform,
)
from fastapi.testclient import TestClient
from jinja2 import Environment, FileSystemLoader
from sqlalchemy import inspect

REPO_ROOT = Path(__file__).resolve().parents[1]


def _b64_content(text: str) -> dict[str, Any]:
    encoded = base64.b64encode(text.encode("utf-8")).decode("ascii")
    return {
        "type": "file",
        "encoding": "base64",
        "size": len(text.encode("utf-8")),
        "content": encoded,
    }


def _load_docker_proxy() -> Any:
    mod_name = "branchbox_docker_proxy_sprint2_test"
    path = REPO_ROOT / "apps" / "docker-proxy" / "proxy.py"
    spec = importlib.util.spec_from_file_location(mod_name, path)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    sys.modules[mod_name] = mod
    spec.loader.exec_module(mod)
    return mod


async def _seed_user_with_project(
    app: Any,
    tc: TestClient,
    *,
    user_id: str,
    github_id: int,
    username: str,
    project_id: str,
    project_slug: str,
    access_token: str = "ghu_valid_tok",
    runtime: str = "node20",
    build_command: str | None = None,
    start_command: str | None = "npm start",
    output_directory: str | None = None,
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
            if await s.get(Project, project_id) is None:
                s.add(
                    Project(
                        id=project_id,
                        user_id=user_id,
                        name=project_slug,
                        slug=project_slug,
                        source_type="git",
                        repo_url=f"https://github.com/{username}/{project_slug}",
                        default_branch="main",
                        workspace_volume_name=f"branchbox-ws-{project_id}",
                        workspace_status="stopped",
                        last_active_at=now,
                        deploy_mode="manual",
                        runtime=runtime,
                        build_command=build_command,
                        start_command=start_command,
                        output_directory=output_directory,
                        app_port=80 if runtime == "static" else 3000,
                        created_at=now,
                    )
                )
            existing_tok = await s.get(OAuthToken, (user_id, "github"))
            enc_acc = app.state.crypto_service.encrypt(access_token)
            enc_ref = app.state.crypto_service.encrypt("ghr_valid_ref")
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
    return {"X-CSRF-Token": csrf, "Origin": "http://localhost:3002"}


class _FakeDeployDockerState:
    def __init__(self, fake_docker: Any) -> None:
        self.fake_docker = fake_docker
        self.created_containers: list[dict[str, Any]] = []
        self.created_networks: list[dict[str, Any]] = []
        self._live: dict[str, Any] = {}
        fake_docker.images.add("branchbox-tap:latest")
        state = self

        class _FakeContainer:
            def __init__(self, cid: str, name: str, kwargs: dict[str, Any]) -> None:
                self.id = cid
                self.name = name
                self.labels = dict(kwargs.get("labels") or {})
                self.status = "running"
                self.attrs = {
                    "Created": datetime.now(UTC).isoformat(),
                    "State": {"Status": "running", "ExitCode": 0, "Health": {"Status": "healthy"}},
                    "Config": {"Labels": self.labels},
                }

            def start(self) -> None:
                self.status = "running"

            def stop(self, timeout: int = 5) -> None:
                del timeout
                self.status = "exited"

            def restart(self, timeout: int = 5) -> None:
                del timeout
                self.status = "running"

            def reload(self) -> None:
                return None

            def logs(self, tail: int = 20) -> bytes:
                del tail
                return b"running\n"

            def remove(self, force: bool = False) -> None:
                del force
                state._live.pop(self.name, None)
                state._live.pop(self.id, None)

        class _FakeNet:
            def __init__(self, name: str, labels: dict[str, Any]) -> None:
                self.name = name
                self.attrs = {"Labels": labels, "Containers": {}, "Created": datetime.now(UTC).isoformat()}

            def connect(self, container: Any) -> None:
                self.attrs["Containers"][container.id] = {}

            def disconnect(self, ref: Any, force: bool = False) -> None:
                del force
                self.attrs["Containers"].pop(getattr(ref, "id", ref), None)

            def reload(self) -> None:
                return None

            def remove(self) -> None:
                nets.pop(self.name, None)

        nets: dict[str, _FakeNet] = {}

        class _DeployContainers:
            def create(self, **kwargs: Any) -> _FakeContainer:
                name = kwargs["name"]
                c = _FakeContainer(f"cid-{name}", name, kwargs)
                state.created_containers.append(kwargs)
                state._live[name] = c
                state._live[c.id] = c
                return c

            def get(self, ref: str) -> Any:
                if ref not in state._live:
                    from docker.errors import NotFound

                    raise NotFound(ref)
                return state._live[ref]

            def list(self, **kwargs: Any) -> list[Any]:
                del kwargs
                seen: set[str] = set()
                out = []
                for c in state._live.values():
                    if c.id not in seen:
                        seen.add(c.id)
                        out.append(c)
                return out

        class _DeployNetworks:
            def create(self, name: str, **kwargs: Any) -> _FakeNet:
                net = _FakeNet(name, dict(kwargs.get("labels") or {}))
                nets[name] = net
                state.created_networks.append({"name": name, **kwargs})
                return net

            def get(self, name: str) -> _FakeNet:
                if name not in nets:
                    from docker.errors import NotFound

                    raise NotFound(name)
                return nets[name]

            def list(self, **kwargs: Any) -> list[_FakeNet]:
                del kwargs
                return list(nets.values())

        fake_docker.containers = _DeployContainers()
        fake_docker.networks = _DeployNetworks()
        fake_docker.api.create_endpoint_config = lambda **kw: kw


def test_sprint2_preflight_scanner_sqlite_worker_and_strip_amd64() -> None:
    # Static classification across frameworks
    assert classify_service_type(framework="vite") == "static"
    assert classify_service_type(framework="cra") == "static"
    assert classify_service_type(framework="static") == "static"
    assert classify_service_type(framework="astro") == "static"
    assert (
        classify_service_type(framework="astro", node_deps={"@astrojs/node": "^8.0.0"})
        == "web"
    )
    assert (
        classify_service_type(
            framework="nextjs",
            node_deps={"next": "15.1.0"},
            next_config_text="module.exports = { output: 'export' };",
        )
        == "static"
    )
    assert (
        classify_service_type(
            framework="nextjs",
            node_deps={"next": "15.1.0"},
            next_config_text="module.exports = { reactStrictMode: true };",
        )
        == "web"
    )

    # Worker classification
    assert (
        classify_service_type(framework="node", node_deps={"discord.js": "^14.0.0"})
        == "worker"
    )
    assert (
        classify_service_type(
            framework="node", node_deps={"discord.js": "^14.0.0", "express": "^4.19.0"}
        )
        == "web"
    )
    assert (
        classify_service_type(framework="python", python_deps={"discord.py"}) == "worker"
    )
    assert (
        classify_service_type(
            framework="python", python_deps={"python-telegram-bot", "sqlalchemy"}
        )
        == "worker"
    )
    assert (
        classify_service_type(framework="python", python_deps={"celery", "fastapi"})
        == "web"
    )

    # SQLite detection
    assert detect_sqlite_usage(prisma_schema_text='datasource db {\n  provider = "sqlite"\n}')
    assert detect_sqlite_usage(node_deps={"better-sqlite3": "^11.0.0"})
    assert detect_sqlite_usage(python_deps={"aiosqlite"})
    assert detect_sqlite_usage(tree_paths=["data/app.db"])
    assert not detect_sqlite_usage(
        prisma_schema_text='datasource db { provider = "postgresql" }',
        node_deps={"pg": "^8.12.0"},
    )

    # Source scanner: env vars, localhost frontend check, ARM64 Dockerfile + CUDA packages
    dockerfile = (
        "FROM --platform=linux/amd64 node:20-slim AS base\n"
        "WORKDIR /app\n"
        "RUN npm install\n"
    )
    stripped_df, changed = strip_dockerfile_amd64_platform(dockerfile)
    assert changed is True
    assert stripped_df.startswith("FROM node:20-slim AS base\n")
    assert "--platform=linux/amd64" not in stripped_df

    scan = scan_preflight_sources(
        source_files={
            "src/App.tsx": (
                "const api = 'http://localhost:8000/api';\n"
                "const key = process.env.STRIPE_SECRET_KEY;\n"
                "const autoPort = process.env.PORT;\n"
            ),
            "server/db.ts": (
                "const local = 'http://127.0.0.1:5432';\n"
                "const dbUrl = process.env.DATABASE_URL;\n"
                "const custom = process.env.DISCORD_WEBHOOK_URL;\n"
            ),
            "bot.py": (
                'token = os.environ["BOT_TOKEN"]\n'
                "# comment os.getenv('IGNORED_COMMENT_KEY')\n"
            ),
        },
        known_env_keys={"STRIPE_SECRET_KEY"},
        dockerfile_text=dockerfile,
        python_deps={"vllm", "nvidia-cudnn-cu12", "httpx"},
        root_dir=".",
        uses_sqlite=True,
    )
    assert scan.has_amd64_platform is True
    missing_keys = [h.key for h in scan.missing_env_vars]
    assert "BOT_TOKEN" in missing_keys
    assert "DISCORD_WEBHOOK_URL" in missing_keys
    assert "STRIPE_SECRET_KEY" not in missing_keys
    assert "PORT" not in missing_keys
    assert "DATABASE_URL" not in missing_keys  # auto-managed for SQLite
    assert "IGNORED_COMMENT_KEY" not in missing_keys

    warnings_by_kind = {}
    for w in scan.preflight_warnings:
        warnings_by_kind.setdefault(w.kind, []).append(w)
    assert len(warnings_by_kind["localhost_url"]) == 1
    assert warnings_by_kind["localhost_url"][0].file == "src/App.tsx"
    assert warnings_by_kind["localhost_url"][0].line == 1
    assert "arm64_platform" in warnings_by_kind
    assert "cuda_package" in warnings_by_kind


def test_sprint2_gvisor_overlay_script_dry_run_and_schema_columns(
    isolated_app: Any,
) -> None:
    app, _, _, _, _ = isolated_app
    asyncio.run(app.state.db.ensure_initialized())

    async def _inspect_cols() -> tuple[set[str], set[str]]:
        async with app.state.db.engine.connect() as conn:
            def _sync(sync_conn):
                insp = inspect(sync_conn)
                return (
                    {c["name"] for c in insp.get_columns("deployments")},
                    {c["name"] for c in insp.get_columns("deployment_releases")},
                )
            return await conn.run_sync(_sync)

    dep_cols, rel_cols = asyncio.run(_inspect_cols())
    assert "service_type" in dep_cols
    assert "static_path" in rel_cols

    script = REPO_ROOT / "scripts" / "configure-gvisor-overlay.sh"
    res = subprocess.run(
        ["bash", str(script), "--dry-run", "--daemon-json", "/dev/null"],
        check=True,
        capture_output=True,
        text=True,
    )
    parsed = json.loads(res.stdout)
    runtime_args = parsed["runtimes"]["runsc"]["runtimeArgs"]
    assert "--overlay2=root:self,size=1g" in runtime_args


def test_sprint2_static_hosting_export_cutover_rollback_and_delete(
    isolated_app: Any,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app, test_settings, orchestrator, _, _ = isolated_app
    test_settings.static_host_dir = tmp_path / "static_host"
    test_settings.static_retain_releases = 2
    fake_state = _FakeDeployDockerState(app.state.docker)

    # Verify Dockerfile.standard.j2 renders FROM scratch when static_export_only=True
    spa_repo = tmp_path / "spa_tpl_repo"
    spa_repo.mkdir(parents=True, exist_ok=True)
    (spa_repo / "package.json").write_text(
        json.dumps({"name": "spa", "scripts": {"build": "vite build"}}),
        encoding="utf-8",
    )
    spa_stack = DetectedStack(
        primary_language="node",
        has_node=True,
        framework="vite",
        preview_mode="production",
        install_cmd="npm ci",
        static_spa_output_dir="dist",
        services=[
            ServiceSpec(
                name="web",
                kind="static_web",
                language="node",
                framework="vite",
                cwd=".",
                build_cmd="npm run build",
                cmd="static",
                port=80,
                is_primary_web=True,
            )
        ],
    )
    df_path = prepare_fast_standard_artifacts(
        spa_repo,
        spa_stack,
        "",
        static_export_only=True,
    )
    rendered = df_path.read_text(encoding="utf-8")
    assert "FROM scratch" in rendered
    assert "COPY --from=bb-builder /tmp/bb-spa-dist/ /" in rendered

    # Verify safe_extract_static_bundle blocks traversal & symlinks
    tar_buf = io.BytesIO()
    with tarfile.open(fileobj=tar_buf, mode="w:gz") as tf:
        html = b"<html><body>Safe SPA</body></html>"
        ti = tarfile.TarInfo("index.html")
        ti.size = len(html)
        tf.addfile(ti, io.BytesIO(html))
    safe_tar = tmp_path / "safe_spa.tar.gz"
    safe_tar.parent.mkdir(parents=True, exist_ok=True)
    safe_tar.write_bytes(tar_buf.getvalue())
    dest_dir = tmp_path / "extracted_spa"
    count = safe_extract_static_bundle(safe_tar, dest_dir)
    assert count == 1
    assert (dest_dir / "index.html").read_text(encoding="utf-8") == "<html><body>Safe SPA</body></html>"

    bad_buf = io.BytesIO()
    with tarfile.open(fileobj=bad_buf, mode="w:gz") as tf:
        evil = tarfile.TarInfo("../escape.txt")
        evil.size = 4
        tf.addfile(evil, io.BytesIO(b"evil"))
        sym = tarfile.TarInfo("sym_link")
        sym.type = tarfile.SYMTYPE
        sym.linkname = "/etc/passwd"
        tf.addfile(sym)
    bad_tar = tmp_path / "bad_spa.tar.gz"
    bad_tar.write_bytes(bad_buf.getvalue())
    bad_out = tmp_path / "bad_out"
    skipped_count = safe_extract_static_bundle(bad_tar, bad_out)
    assert skipped_count == 0
    assert not (tmp_path / "escape.txt").exists()
    assert not (bad_out / "sym_link").exists()

    tc = TestClient(app)
    hdrs = asyncio.run(
        _seed_user_with_project(
            app,
            tc,
            user_id="usr_static",
            github_id=701,
            username="staticuser",
            project_id="proj-static-1",
            project_slug="vite-docs",
            runtime="static",
            build_command="npm run build",
            start_command=None,
            output_directory="dist",
        )
    )
    assert tc.get("/api/projects/proj-static-1/deployments").status_code == 200
    deploy_svc = app.state.deploy_service

    async def fake_stage(project: Project, staging_dir: Path, log_lines: list[str]) -> str:
        del project, log_lines
        (staging_dir / "package.json").write_text(
            json.dumps(
                {
                    "name": "vite-docs",
                    "scripts": {"build": "vite build"},
                    "devDependencies": {"vite": "^5.4.0"},
                }
            ),
            encoding="utf-8",
        )
        return "commitstatic1"

    built_versions = 0

    async def fake_build_static(
        *,
        clone_dir: Path,
        dest_dir: Path,
        stack: Any,
        build_log: Any,
        sys_log: Any,
        **kwargs: Any,
    ) -> Any:
        nonlocal built_versions
        del clone_dir, sys_log, kwargs
        assert stack.preview_mode == "production"
        built_versions += 1
        dest_dir.mkdir(parents=True, exist_ok=True)
        (dest_dir / "index.html").write_text(
            f"<html><body>Static v{built_versions}</body></html>",
            encoding="utf-8",
        )
        await build_log(f"Exported static bundle v{built_versions}")
        return stack

    monkeypatch.setattr(deploy_svc, "_stage_project_source", fake_stage)
    monkeypatch.setattr(orchestrator, "build_static_bundle", fake_build_static)

    # Deploy v1
    r1 = tc.post("/api/projects/proj-static-1/deploy", headers=hdrs, json={})
    assert r1.status_code == 201, r1.text
    d1 = r1.json()
    assert d1["service_type"] == "static"
    assert d1["status"] == "live"
    assert d1["scale_to_zero"] is False
    assert d1["url"] == f"{test_settings.public_scheme}://vite-docs.{test_settings.deploy_base_domain}"
    assert len(fake_state.created_containers) == 0  # Zero app/tap containers created!

    rel1_id = d1["active_release_id"]
    static_proj_dir = test_settings.static_host_dir / "proj-static-1"
    current_link = static_proj_dir / "current"
    assert current_link.is_symlink()
    assert os.readlink(current_link) == rel1_id
    assert "Static v1" in (current_link / "index.html").read_text(encoding="utf-8")

    # Verify Traefik config routes to shared static-host with X-BranchBox-Project header & no Sablier
    route_file = test_settings.traefik_dynamic_dir / "deploy-proj-static-1.yml"
    route_yaml = route_file.read_text(encoding="utf-8")
    assert "http://static-host:8080" in route_yaml
    assert 'X-BranchBox-Project: "proj-static-1"' in route_yaml
    assert "sablier" not in route_yaml.lower()

    # Verify nginx.conf security & SPA fallback rules exist
    nginx_conf = (REPO_ROOT / "infra" / "static-host" / "nginx.conf").read_text(encoding="utf-8")
    assert "$http_x_branchbox_project" in nginx_conf
    assert "try_files $uri $uri/ /index.html;" in nginx_conf

    # Deploy v2
    r2 = tc.post("/api/projects/proj-static-1/deploy", headers=hdrs, json={})
    assert r2.status_code == 201, r2.text
    rel2_id = r2.json()["active_release_id"]
    assert rel2_id != rel1_id
    assert os.readlink(current_link) == rel2_id
    assert "Static v2" in (current_link / "index.html").read_text(encoding="utf-8")

    # Instant rollback to v1 via symlink swap without rebuilding
    calls_before_rollback = built_versions
    rb = tc.post(
        "/api/projects/proj-static-1/deployments/rollback",
        headers=hdrs,
        json={"release_id": rel1_id},
    )
    assert rb.status_code == 200, rb.text
    assert built_versions == calls_before_rollback
    assert rb.json()["active_release_id"] == rel1_id
    assert os.readlink(current_link) == rel1_id
    assert "Static v1" in (current_link / "index.html").read_text(encoding="utf-8")

    # Delete removes static project dir and Traefik route
    d_del = tc.delete("/api/projects/proj-static-1/deployments", headers=hdrs)
    assert d_del.status_code == 200
    assert not static_proj_dir.exists()
    assert not route_file.exists()


def test_sprint2_sqlite_auto_data_volume_and_docker_proxy_bb_data(
    isolated_app: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    docker_proxy = _load_docker_proxy()
    for vol_prefix in ("branchbox-data-proj-sql-1", "bb-data-proj-sql-1"):
        ok_c, msg_c = docker_proxy.validate_container_create_payload(
            {
                "Labels": {
                    "branchbox.managed": "true",
                    "branchbox.role": "deploy",
                    "branchbox.project_id": "proj-sql-1",
                },
                "HostConfig": {
                    "Runtime": "runsc",
                    "CapDrop": ["ALL"],
                    "ReadonlyRootfs": True,
                    "SecurityOpt": ["no-new-privileges:true"],
                    "NetworkMode": "branchbox-deploy-proj-sql-1-v1",
                    "Memory": 536870912,
                    "NanoCpus": 1_000_000_000,
                    "Binds": [f"{vol_prefix}:/data:rw"],
                },
            },
            require_gvisor=True,
        )
        assert ok_c, msg_c
        ok_v, msg_v = docker_proxy.validate_volume_create_payload(
            {
                "Name": vol_prefix,
                "Labels": {"branchbox.managed": "true", "branchbox.project_id": "proj-sql-1"},
            }
        )
        assert ok_v, msg_v

    app, test_settings, orchestrator, _, _ = isolated_app
    test_settings.sandbox_runtime = "runsc"
    test_settings.require_gvisor = True
    monkeypatch.setattr(app.state.docker, "info", lambda: {"Runtimes": {"runc": {}, "runsc": {}}})
    fake_state = _FakeDeployDockerState(app.state.docker)

    tc = TestClient(app)
    hdrs = asyncio.run(
        _seed_user_with_project(
            app,
            tc,
            user_id="usr_sql",
            github_id=702,
            username="sqluser",
            project_id="proj-sql-1",
            project_slug="sqlite-notes",
        )
    )
    assert tc.get("/api/projects/proj-sql-1/deployments").status_code == 200
    deploy_svc = app.state.deploy_service

    async def fake_stage(project: Project, staging_dir: Path, log_lines: list[str]) -> str:
        del project, log_lines
        (staging_dir / "package.json").write_text(
            json.dumps(
                {
                    "name": "sqlite-notes",
                    "scripts": {"build": "next build", "start": "next start"},
                    "dependencies": {"next": "15.1.0", "better-sqlite3": "^11.0.0"},
                }
            ),
            encoding="utf-8",
        )
        return "commitsql1"

    captured_public_envs: list[dict[str, str]] = []

    async def fake_build_prod(**kwargs: Any) -> None:
        captured_public_envs.append(dict(kwargs.get("public_env") or {}))
        app.state.docker.images.add(kwargs["img_name"])

    async def fake_wait_ready(**kwargs: Any) -> int:
        del kwargs
        return 3000

    monkeypatch.setattr(deploy_svc, "_stage_project_source", fake_stage)
    monkeypatch.setattr(orchestrator, "build_production_image", fake_build_prod)
    monkeypatch.setattr("app.services.deploy_service.wait_for_deploy_ready", fake_wait_ready)

    resp = tc.post("/api/projects/proj-sql-1/deploy", headers=hdrs, json={"enable_data_volume": True})
    assert resp.status_code == 201, resp.text
    dep = resp.json()
    assert dep["service_type"] == "web"
    assert dep["data_volume_name"] == "branchbox-data-proj-sql-1"
    # Build-time image never received DATABASE_URL
    assert "DATABASE_URL" not in captured_public_envs[0]

    # App runtime container received DATABASE_URL="file:/data/app.db" + hardened runsc + /data mount
    app_containers = [
        c
        for c in fake_state.created_containers
        if (c.get("labels") or {}).get("branchbox.role") == "deploy"
    ]
    tap_containers = [
        c
        for c in fake_state.created_containers
        if (c.get("labels") or {}).get("branchbox.role") == "tap"
    ]
    assert len(app_containers) == 1
    assert len(tap_containers) == 1
    assert tap_containers[0]["runtime"] == "runc"
    c_app = app_containers[0]
    assert c_app["runtime"] == "runsc"
    assert c_app["read_only"] is True
    assert c_app["cap_drop"] == ["ALL"]
    assert c_app["environment"]["DATABASE_URL"] == "file:/data/app.db"
    vols = c_app.get("volumes") or {}
    assert "branchbox-data-proj-sql-1" in vols
    assert vols["branchbox-data-proj-sql-1"]["bind"] == "/data"


def test_sprint2_worker_mode_isolation_and_stability_probe(
    isolated_app: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Unit test wait_for_worker_stable directly (running vs crashed)
    class _WorkerContainer:
        def __init__(self, *, crashes: bool) -> None:
            self.crashes = crashes
            self.calls = 0
            self.status = "running"
            self.attrs = {"State": {"Status": "running", "ExitCode": 0}, "RestartCount": 0}

        def reload(self) -> None:
            self.calls += 1
            if self.crashes and self.calls >= 1:
                self.status = "exited"
                self.attrs = {
                    "State": {"Status": "exited", "ExitCode": 1, "OOMKilled": False},
                    "RestartCount": 0,
                }

        def logs(self, tail: int = 80) -> bytes:
            del tail
            return b"Traceback (most recent call last):\nKeyError: 'DISCORD_TOKEN'\n"

    class _WorkerDocker:
        def __init__(self, container: _WorkerContainer) -> None:
            self.container = container

        @property
        def containers(self):
            c = self.container

            class _Ops:
                def get(self, cid: str):
                    del cid
                    return c

            return _Ops()

    asyncio.run(
        wait_for_worker_stable(
            docker_client=_WorkerDocker(_WorkerContainer(crashes=False)),  # type: ignore[arg-type]
            container_id="worker-ok",
            stability_seconds=0.05,
        )
    )
    with pytest.raises(DeployStartupError, match="crashed during startup"):
        asyncio.run(
            wait_for_worker_stable(
                docker_client=_WorkerDocker(_WorkerContainer(crashes=True)),  # type: ignore[arg-type]
                container_id="worker-bad",
                stability_seconds=0.1,
            )
        )

    app, test_settings, orchestrator, _, _ = isolated_app
    test_settings.sandbox_runtime = "runsc"
    test_settings.require_gvisor = True
    test_settings.worker_stability_seconds = 0.05
    monkeypatch.setattr(app.state.docker, "info", lambda: {"Runtimes": {"runc": {}, "runsc": {}}})
    fake_state = _FakeDeployDockerState(app.state.docker)

    tc = TestClient(app)
    hdrs = asyncio.run(
        _seed_user_with_project(
            app,
            tc,
            user_id="usr_wrk",
            github_id=703,
            username="wrkuser",
            project_id="proj-wrk-1",
            project_slug="discord-bot",
            runtime="python312",
            start_command="python bot.py",
        )
    )
    assert tc.get("/api/projects/proj-wrk-1/deployments").status_code == 200
    deploy_svc = app.state.deploy_service

    async def fake_stage(project: Project, staging_dir: Path, log_lines: list[str]) -> str:
        del project, log_lines
        (staging_dir / "requirements.txt").write_text("discord.py==2.4.0\n", encoding="utf-8")
        (staging_dir / "bot.py").write_text("print('bot ready')\n", encoding="utf-8")
        return "commitwrk1"

    async def fake_build_prod(**kwargs: Any) -> None:
        app.state.docker.images.add(kwargs["img_name"])

    monkeypatch.setattr(deploy_svc, "_stage_project_source", fake_stage)
    monkeypatch.setattr(orchestrator, "build_production_image", fake_build_prod)

    resp = tc.post("/api/projects/proj-wrk-1/deploy", headers=hdrs, json={"service_type": "worker", "runtime": "python312", "install_command": "pip install -r requirements.txt", "start_command": "python bot.py"})
    assert resp.status_code == 201, resp.text
    dep = resp.json()
    assert dep["service_type"] == "worker"
    assert dep["status"] == "live"
    assert dep["scale_to_zero"] is False
    assert dep["url"] == ""

    # No Traefik public route written for worker
    assert not (test_settings.traefik_dynamic_dir / "deploy-proj-wrk-1.yml").exists()

    # Worker container is hardened runsc + unless-stopped, with ZERO tap container!
    assert len(fake_state.created_containers) == 1
    wc = fake_state.created_containers[0]
    assert wc["labels"]["branchbox.role"] == "deploy"
    assert wc["runtime"] == "runsc"
    assert wc["read_only"] is True
    assert wc["cap_drop"] == ["ALL"]
    assert wc["restart_policy"] == {"Name": "unless-stopped"}


@pytest.mark.asyncio
async def test_sprint2_github_inspect_returns_service_type_sqlite_and_preflight_warnings(
    isolated_app: Any,
) -> None:
    app, settings, _, _, fake_redis = isolated_app
    await app.state.db.ensure_initialized()

    files = {
        "acme/worker-preflight": {
            "default_branch": "main",
            "branches": [{"name": "main"}],
            "tree": [
                {"path": "requirements.txt", "type": "blob"},
                {"path": "bot.py", "type": "blob"},
                {"path": "Dockerfile", "type": "blob"},
                {"path": "src/App.tsx", "type": "blob"},
                {"path": "data/bot.sqlite", "type": "blob"},
            ],
            "contents": {
                "requirements.txt": "python-telegram-bot==21.0\nvllm==0.6.0\n",
                "bot.py": 'import os\nTOKEN = os.getenv("TELEGRAM_BOT_TOKEN")\n',
                "Dockerfile": "FROM --platform=linux/amd64 python:3.12-slim\nCMD [\"python\", \"bot.py\"]\n",
                "src/App.tsx": "export const API = 'http://localhost:8000/status';\n",
            },
        }
    }

    def handler(request: httpx.Request) -> httpx.Response:
        parts = request.url.path.strip("/").split("/")
        if len(parts) < 3 or parts[0] != "repos":
            return httpx.Response(404)
        key = f"{parts[1]}/{parts[2]}"
        repo_spec = files.get(key)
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
    hdrs = await _seed_user_with_project(
        app,
        tc,
        user_id="usr_pf_1",
        github_id=704,
        username="pfuser",
        project_id="proj-pf-1",
        project_slug="worker-preflight",
    )
    res = tc.post(
        "/api/github/inspect",
        headers=hdrs,
        json={"full_name": "acme/worker-preflight"},
    )
    assert res.status_code == 200, res.text
    body = res.json()
    assert body["uses_sqlite"] is True, body
    assert body["has_amd64_platform"] is True, body
    assert body["service_type"] == "worker", body
    assert any(h["key"] == "TELEGRAM_BOT_TOKEN" for h in body["missing_env_vars"]), body
    kinds = {w["kind"] for w in body["preflight_warnings"]}
    assert {"localhost_url", "arm64_platform", "cuda_package", "missing_env"}.issubset(kinds), body


@pytest.mark.asyncio
async def test_prepare_artifact_helpers_and_polyglot_build_support_static_export_only(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Every prepare_*_artifacts helper in builder must expose static_export_only: bool = False
    artifact_helpers = [
        (name, fn)
        for name, fn in py_inspect.getmembers(builder_mod, py_inspect.isfunction)
        if name.startswith("prepare_") and name.endswith("_artifacts")
    ]
    assert {name for name, _ in artifact_helpers} >= {
        "prepare_fast_standard_artifacts",
        "prepare_polyglot_artifacts",
    }
    for name, fn in artifact_helpers:
        param = py_inspect.signature(fn).parameters.get("static_export_only")
        assert param is not None, f"{name} must accept static_export_only"
        assert param.default is False, f"{name}.static_export_only default must be False"

    std_dir = tmp_path / "std_repo"
    std_dir.mkdir()
    (std_dir / "package.json").write_text(
        json.dumps({"name": "std", "scripts": {"build": "npm run build", "start": "npm start"}}),
        encoding="utf-8",
    )
    std_stack = DetectedStack(
        primary_language="node",
        has_node=True,
        framework="nextjs",
        preview_mode="production",
        install_cmd="npm ci",
        services=[
            ServiceSpec(
                name="web",
                kind="node_web",
                language="node",
                framework="nextjs",
                cwd=".",
                build_cmd="npm run build",
                cmd="npm start",
                port=3000,
                is_primary_web=True,
            )
        ],
    )
    std_df = prepare_fast_standard_artifacts(std_dir, std_stack, "npm start", static_export_only=False)
    assert std_df.is_file()

    poly_dir = tmp_path / "poly_repo"
    poly_dir.mkdir()
    (poly_dir / "requirements.txt").write_text("fastapi\nuvicorn\n", encoding="utf-8")
    (poly_dir / "package.json").write_text(
        json.dumps({"name": "poly-web", "scripts": {"dev": "next dev", "build": "next build"}}),
        encoding="utf-8",
    )
    poly_stack = DetectedStack(
        primary_language="polyglot",
        mode="polyglot_supervisor",
        has_python=True,
        has_node=True,
        node_package_manager="npm",
        python_requirements_files=["requirements.txt"],
        services=[
            ServiceSpec(name="api", cmd="uvicorn app:app --port 8000", port=8000, kind="python_web"),
            ServiceSpec(name="web", cmd="npm run dev", port=3000, is_primary_web=True, kind="node_web"),
        ],
    )

    for static_flag in (False, True):
        ports = prepare_polyglot_artifacts(
            poly_dir,
            poly_stack,
            static_export_only=static_flag,
        )
        assert ports == [3000, 8000]
        assert (poly_dir / ".branchbox" / "Dockerfile").is_file()

    captured_calls: list[dict[str, Any]] = []

    async def _fake_buildx(**kwargs: Any) -> None:
        captured_calls.append(kwargs)

    monkeypatch.setattr(builder_mod, "_build_with_buildx", _fake_buildx)
    logs: list[str] = []

    async def _log(msg: str) -> None:
        logs.append(msg)

    await build_polyglot_image(
        clone_dir=poly_dir,
        image_name="poly-test:latest",
        stack=poly_stack,
        build_args={},
        docker_buildkit=True,
        log_cb=_log,
        build_worker_url="http://build-worker:8090",
        cache_registry="branchbox-registry:5000",
        static_export_only=False,
    )
    assert len(captured_calls) == 1
    assert captured_calls[0]["export_static"] is False
    assert (poly_dir / ".branchbox" / "Dockerfile.deps").is_file()
    assert (poly_dir / ".branchbox" / "Dockerfile.app").is_file()


def test_static_tree_group_permissions_and_fallback_to_container_server(
    isolated_app: Any,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    import stat
    import tarfile
    from app.services.builder import copy_static_tree, safe_extract_static_bundle

    # 1. Verify safe_extract_static_bundle and copy_static_tree enforce 0775 dirs / 0664 files
    src_dir = tmp_path / "static_src"
    (src_dir / "assets").mkdir(parents=True)
    (src_dir / "index.html").write_text("<html>ok</html>", encoding="utf-8")
    (src_dir / "assets" / "app.js").write_text("console.log(1)", encoding="utf-8")

    copied_dir = tmp_path / "static_copied"
    assert copy_static_tree(src_dir, copied_dir) == 2
    assert stat.S_IMODE(copied_dir.stat().st_mode) == 0o775
    assert stat.S_IMODE((copied_dir / "assets").stat().st_mode) == 0o775
    assert stat.S_IMODE((copied_dir / "index.html").stat().st_mode) == 0o664

    tar_path = tmp_path / "bundle.tar.gz"
    with tarfile.open(tar_path, "w:gz") as tf:
        tf.add(src_dir / "index.html", arcname="index.html")
        tf.add(src_dir / "assets" / "app.js", arcname="assets/app.js")
    ext_dir = tmp_path / "static_ext"
    assert safe_extract_static_bundle(tar_path, ext_dir) == 2
    assert stat.S_IMODE(ext_dir.stat().st_mode) == 0o775
    assert stat.S_IMODE((ext_dir / "assets").stat().st_mode) == 0o775
    assert stat.S_IMODE((ext_dir / "assets" / "app.js").stat().st_mode) == 0o664

    # 2. When a static-capable Node project produces no index.html in static export,
    # deploy_service falls back cleanly to building and running the web container server.
    app, test_settings, orchestrator, _, _ = isolated_app
    test_settings.static_host_dir = tmp_path / "static-host"
    test_settings.traefik_dynamic_dir = tmp_path / "traefik-dynamic"
    fake_state = _FakeDeployDockerState(app.state.docker)

    tc = TestClient(app)
    hdrs = asyncio.run(
        _seed_user_with_project(
            app,
            tc,
            user_id="usr_stfb",
            github_id=719,
            username="stfbuser",
            project_id="proj-static-fb",
            project_slug="ssr-fallback",
            runtime="static",
            build_command="npm run build",
            start_command="vite preview --host 0.0.0.0 --port $PORT",
            output_directory="dist",
        )
    )
    assert tc.get("/api/projects/proj-static-fb/deployments", headers=headers_dict(hdrs) if False else hdrs).status_code == 200
    deploy_svc = app.state.deploy_service

    async def fake_stage(project: Project, staging_dir: Path, log_lines: list[str]) -> str:
        del project, log_lines
        (staging_dir / "package.json").write_text(
            json.dumps(
                {
                    "name": "ssr-fallback",
                    "dependencies": {"vite": "6.0.0"},
                    "scripts": {"build": "vite build", "preview": "vite preview"},
                }
            ),
            encoding="utf-8",
        )
        return "sha-fb-1"

    async def empty_static_bundle(
        clone_dir: Path,
        dest_dir: Path,
        stack: Any,
        build_log: Any,
        sys_log: Any,
        **kwargs: Any,
    ) -> Any:
        del clone_dir, sys_log, kwargs
        dest_dir.mkdir(parents=True, exist_ok=True)
        # Intentionally omit index.html to trigger fallback to container server
        await build_log("Static export produced no index.html")
        return stack

    prod_builds: list[str] = []

    async def fake_prod_image(**kwargs: Any) -> Any:
        img = str(kwargs["img_name"])
        prod_builds.append(img)
        app.state.docker.images.add(img)
        assert kwargs["stack"].service_type == "web"
        assert kwargs["stack"].static_spa_output_dir is None
        return kwargs["stack"]

    async def fake_wait_ready(**_kwargs: Any) -> int:
        return 3000

    async def fake_verify_http(**_kwargs: Any) -> tuple[bool, int | None, str]:
        return True, 200, "ok"

    monkeypatch.setattr(deploy_svc, "_stage_project_source", fake_stage)
    monkeypatch.setattr(orchestrator, "build_static_bundle", empty_static_bundle)
    monkeypatch.setattr(orchestrator, "build_production_image", fake_prod_image)
    monkeypatch.setattr("app.services.deploy_service.wait_for_deploy_ready", fake_wait_ready)
    monkeypatch.setattr("app.services.deploy_service.verify_live_public_http", fake_verify_http)

    r = tc.post(
        "/api/projects/proj-static-fb/deploy",
        headers=hdrs,
        json={
            "service_type": "static",
            "runtime": "static",
            "build_command": "npm run build",
            "start_command": "vite preview --host 0.0.0.0 --port $PORT",
            "output_directory": "dist",
        },
    )
    assert r.status_code == 201, r.text
    payload = r.json()
    assert payload["status"] == "live"
    assert payload["service_type"] == "web"
    assert len(prod_builds) == 1
    assert len(fake_state.created_containers) >= 1
