from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
import pytest
from alembic import command
from alembic.config import Config as AlembicConfig
from app.db import ALEMBIC_INI_PATH, ALEMBIC_SCRIPT_LOCATION
from app.models import Deployment, DeploymentRelease, Project, User
from app.schemas import SessionOverrides
from app.services import deploy_service as deploy_service_mod
from app.services import manual_builder as manual_builder_mod
from app.services import session_orchestrator as session_orch_mod
from app.services.builder import BuildError
from app.services.health_prober import PortDiscoveryResult, verify_live_public_http, wait_for_deploy_ready
from app.services.manual_builder import build_manual_artifact, prepare_manual_dockerfile
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, inspect


def _seed_user_and_login(
    app: Any,
    tc: TestClient,
    *,
    user_id: str = "usr_manual",
    github_id: int = 8801,
    username: str = "manualdev",
) -> dict[str, str]:
    now = datetime.now(UTC)

    async def _seed() -> None:
        await app.state.db.init_db()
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

    asyncio.run(_seed())
    tok, csrf, _ = app.state.auth_service.issue_session_cookie_token(
        user_id=user_id,
        role="user",
        scopes=("sessions", "terminal"),
    )
    tc.cookies.set("branchbox_auth", tok)
    return {"X-CSRF-Token": csrf, "Origin": app.state.settings.public_origin}


def test_alembic_upgrade_0009_to_0010_and_downgrade(tmp_path: Path) -> None:
    db_path = tmp_path / "alembic_manual_test.db"
    db_url = f"sqlite:///{db_path}"
    cfg = AlembicConfig(str(ALEMBIC_INI_PATH) if ALEMBIC_INI_PATH.exists() else None)
    cfg.set_main_option("path_separator", "os")
    cfg.set_main_option("script_location", str(ALEMBIC_SCRIPT_LOCATION))
    cfg.set_main_option("sqlalchemy.url", db_url)

    command.upgrade(cfg, "0009_user_api_tokens")
    eng = create_engine(db_url)
    with eng.connect() as conn:
        proj_cols_before = {c["name"] for c in inspect(conn).get_columns("projects")}
        assert "deploy_mode" not in proj_cols_before

    command.upgrade(cfg, "head")
    with eng.connect() as conn:
        proj_cols = {c["name"] for c in inspect(conn).get_columns("projects")}
        dep_cols = {c["name"] for c in inspect(conn).get_columns("deployments")}
        for expected in (
            "deploy_mode",
            "auto_deploy_on_push",
            "runtime",
            "root_directory",
            "install_command",
            "build_command",
            "start_command",
            "output_directory",
            "dockerfile_path",
            "app_port",
            "healthcheck_path",
            "latest_commit_sha",
            "latest_commit_message",
        ):
            assert expected in proj_cols
        for expected in ("deploy_mode", "runtime", "dockerfile_path", "app_port", "healthcheck_path"):
            assert expected in dep_cols

    command.downgrade(cfg, "0009_user_api_tokens")
    with eng.connect() as conn:
        proj_cols_down = {c["name"] for c in inspect(conn).get_columns("projects")}
        assert "deploy_mode" not in proj_cols_down
    eng.dispose()


@pytest.mark.asyncio
async def test_manual_dockerfile_generation_all_runtimes_without_railpack_or_polyglot(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = tmp_path / "mono_repo"
    (repo / "apps" / "web").mkdir(parents=True)
    (repo / "apps" / "api").mkdir(parents=True)
    (repo / "static_plain").mkdir(parents=True)
    (repo / "static_plain" / "index.html").write_text("<h1>Plain HTML</h1>", encoding="utf-8")
    (repo / "apps" / "api" / "Dockerfile.prod").write_text("FROM python:3.12-slim\nCMD [\"python\", \"-m\", \"http.server\", \"8000\"]\n", encoding="utf-8")

    # Fail test immediately if any auto-detect / Railpack / polyglot function is invoked
    from app.services import builder as builder_mod
    from app.services import detector as detector_mod

    def _forbidden(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("Auto-detection / Railpack / polyglot must NEVER run in manual mode!")

    monkeypatch.setattr(detector_mod, "detect_stack", _forbidden)
    monkeypatch.setattr(builder_mod, "build_with_nixpacks", _forbidden)
    monkeypatch.setattr(builder_mod, "build_polyglot_image", _forbidden)

    buildx_calls: list[dict[str, Any]] = []

    async def fake_buildx(**kwargs: Any) -> None:
        buildx_calls.append(kwargs)
        if kwargs.get("export_static") and kwargs.get("static_dest_dir") is not None:
            dest = Path(kwargs["static_dest_dir"])
            dest.mkdir(parents=True, exist_ok=True)
            (dest / "index.html").write_text("<h1>Built SPA</h1>", encoding="utf-8")

    monkeypatch.setattr(manual_builder_mod, "_build_with_buildx", fake_buildx)

    async def _noop_log(_line: str) -> None:
        return None

    # 1. node20 with root_directory + registry prewarmed base + shell start_command
    stack_node, exp_node = await build_manual_artifact(
        clone_dir=repo,
        image_name="img:node",
        runtime="node20",
        root_directory="apps/web",
        install_command="pnpm install",
        build_command="pnpm build",
        start_command="npm start && echo ok",
        app_port=4000,
        healthcheck_path="/health",
        build_worker_url="http://build-worker:8090",
        cache_registry="registry:5000",
        log_cb=_noop_log,
    )
    assert exp_node is False
    assert stack_node.mode == "manual"
    assert stack_node.primary_web_port == 4000
    assert stack_node.healthcheck is not None and stack_node.healthcheck.path == "/health"
    df_node = Path(buildx_calls[-1]["dockerfile_path"]).read_text(encoding="utf-8")
    assert "FROM registry:5000/branchbox/branchbox-base-node20:latest" in df_node
    assert "WORKDIR /app" in df_node
    assert "COPY apps/web/ /app/" in df_node
    assert "RUN pnpm install" in df_node
    assert "RUN pnpm build" in df_node
    assert "EXPOSE 4000" in df_node
    assert "PORT=4000" in df_node
    assert 'CMD ["/bin/sh", "-c", "npm start && echo ok"]' in df_node

    # 2. python312
    await build_manual_artifact(
        clone_dir=repo,
        image_name="img:py",
        runtime="python312",
        root_directory=".",
        install_command="pip install -r requirements.txt",
        build_command=None,
        start_command="uvicorn main:app --host 0.0.0.0 --port $PORT",
        app_port=8000,
        build_worker_url="http://build-worker:8090",
        cache_registry="registry:5000",
        log_cb=_noop_log,
    )
    df_py = Path(buildx_calls[-1]["dockerfile_path"]).read_text(encoding="utf-8")
    assert "FROM registry:5000/branchbox/branchbox-base-python-ml:latest" in df_py
    assert 'CMD ["/bin/sh", "-c", "uvicorn main:app --host 0.0.0.0 --port $PORT"]' in df_py

    # 3. polyglot
    await build_manual_artifact(
        clone_dir=repo,
        image_name="img:poly",
        runtime="polyglot",
        start_command="supervisord -c /etc/supervisor.conf",
        app_port=3000,
        build_worker_url="http://build-worker:8090",
        cache_registry="registry:5000",
        log_cb=_noop_log,
    )
    df_poly = Path(buildx_calls[-1]["dockerfile_path"]).read_text(encoding="utf-8")
    assert "FROM registry:5000/branchbox/branchbox-base-polyglot:latest" in df_poly

    # 4. static plain HTML (empty install & build -> zero BuildKit call!)
    prev_buildx_count = len(buildx_calls)
    plain_dest = tmp_path / "static_plain_out"
    stack_plain, exp_plain = await build_manual_artifact(
        clone_dir=repo,
        image_name="img:plain",
        runtime="static",
        root_directory="static_plain",
        output_directory=".",
        static_dest_dir=plain_dest,
        log_cb=_noop_log,
    )
    assert exp_plain is True
    assert stack_plain.service_type == "static"
    assert len(buildx_calls) == prev_buildx_count  # zero container/BuildKit call
    assert (plain_dest / "index.html").read_text(encoding="utf-8") == "<h1>Plain HTML</h1>"

    # 5. static built SPA -> exports dist via FROM scratch
    spa_dest = tmp_path / "static_spa_out"
    await build_manual_artifact(
        clone_dir=repo,
        image_name="img:spa",
        runtime="static",
        root_directory="apps/web",
        install_command="npm install",
        build_command="npm run build",
        output_directory="dist",
        static_dest_dir=spa_dest,
        build_worker_url="http://build-worker:8090",
        cache_registry="registry:5000",
        log_cb=_noop_log,
    )
    df_spa = Path(buildx_calls[-1]["dockerfile_path"]).read_text(encoding="utf-8")
    assert "FROM registry:5000/branchbox/branchbox-base-node20:latest AS bb-builder" in df_spa
    assert "FROM scratch" in df_spa
    assert "COPY --from=bb-builder /tmp/bb-manual-static/ /" in df_spa
    assert buildx_calls[-1]["export_static"] is True
    assert (spa_dest / "index.html").read_text(encoding="utf-8") == "<h1>Built SPA</h1>"

    # 6. custom Dockerfile scoped to root_directory + dockerfile_path
    await build_manual_artifact(
        clone_dir=repo,
        image_name="img:df",
        runtime="dockerfile",
        root_directory="apps/api",
        dockerfile_path="Dockerfile.prod",
        app_port=8088,
        log_cb=_noop_log,
    )
    assert Path(buildx_calls[-1]["clone_dir"]) == (repo / "apps" / "api").resolve()
    assert Path(buildx_calls[-1]["dockerfile_path"]) == (repo / "apps" / "api" / "Dockerfile.prod").resolve()

    # 7. Validation errors
    with pytest.raises(BuildError, match="start_command is required"):
        prepare_manual_dockerfile(repo, runtime="node20", start_command=None)
    with pytest.raises(ValueError, match="must not contain parent traversal"):
        prepare_manual_dockerfile(repo, runtime="node20", root_directory="../escape", start_command="npm start")


def test_project_crud_manual_defaults_no_autobuild_patch_and_webhook_skip(
    isolated_app: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app, settings, orchestrator, _, _ = isolated_app
    settings.github_webhook_secret = "whsec_manual_test_secret"
    tc = TestClient(app)
    hdrs = _seed_user_and_login(app, tc)

    tc.get("/api/deployments/check-subdomain?subdomain=initcheck", headers=hdrs)
    deploy_svc = app.state.deploy_service
    assert deploy_svc is not None

    create_sess_calls: list[str] = []

    async def fake_create_session(*_args: Any, **_kwargs: Any) -> Any:
        create_sess_calls.append("called")
        raise AssertionError("auto_start=False must not create a sandbox session!")

    monkeypatch.setattr(orchestrator, "create_session", fake_create_session)
    assert not hasattr(deploy_service_mod, "detect_stack")
    from app.services import detector as detector_mod

    monkeypatch.setattr(
        detector_mod,
        "detect_stack",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(AssertionError("detect_stack should not run in manual mode")),
    )

    async def fake_stage(project: Project, staging_dir: Path, log_lines: list[str]) -> str:
        del project
        (staging_dir / "main.py").write_text("print('hi')\n", encoding="utf-8")
        log_lines.append("Staged manual source")
        return "abc999111"

    manual_build_calls: list[dict[str, Any]] = []

    async def fake_build_manual(**kwargs: Any) -> tuple[Any, bool]:
        manual_build_calls.append(kwargs)
        app.state.docker.images.add(kwargs["image_name"])
        from app.services.manual_builder import build_manual_detected_stack

        return (
            build_manual_detected_stack(
                runtime=kwargs["runtime"],
                root_directory=kwargs["root_directory"],
                install_command=kwargs.get("install_command"),
                build_command=kwargs.get("build_command"),
                start_command=kwargs.get("start_command"),
                output_directory=kwargs.get("output_directory"),
                dockerfile_path=kwargs.get("dockerfile_path"),
                app_port=kwargs["app_port"],
                healthcheck_path=kwargs["healthcheck_path"],
            ),
            False,
        )

    async def fake_start_deploy_release(**kwargs: Any) -> tuple[str, str, str, str, str]:
        rid = kwargs["release_id"]
        pid = kwargs["project_id"]
        return f"cid-{rid}", f"app-{rid}", f"tap-{rid}", f"tapname-{rid}", f"net-{pid}"

    async def fake_wait_ready(**kwargs: Any) -> int:
        return int(kwargs["preferred_ports"][0])

    async def fake_verify_http(**_kwargs: Any) -> tuple[bool, int | None, str]:
        return True, 200, "HTTP 200"

    monkeypatch.setattr(deploy_svc, "_stage_project_source", fake_stage)
    monkeypatch.setattr(session_orch_mod, "build_manual_artifact", fake_build_manual)
    monkeypatch.setattr(deploy_svc.sandbox_manager, "start_deploy_release", fake_start_deploy_release)
    monkeypatch.setattr(deploy_svc.sandbox_manager, "remove_deploy_release_resources", lambda **_kw: asyncio.sleep(0))
    monkeypatch.setattr(deploy_service_mod, "wait_for_deploy_ready", fake_wait_ready)
    monkeypatch.setattr(deploy_service_mod, "verify_live_public_http", fake_verify_http)

    # 1. POST /api/projects saves config without triggering deploy or build
    create_resp = tc.post(
        "/api/projects",
        headers=hdrs,
        json={
            "repo_url": "https://github.com/manualdev/py-api",
            "name": "Py API",
            "branch": "main",
            "auto_start": False,
        },
    )
    assert create_resp.status_code == 201, create_resp.text
    proj = create_resp.json()
    proj_id = proj["id"]
    assert proj["deploy_mode"] == "manual"
    assert proj["auto_deploy_on_push"] is False
    assert proj["runtime"] == "node20"
    assert proj["app_port"] == 3000
    assert proj["healthcheck_path"] == "/"
    assert proj["latest_deployment"] is None
    assert len(manual_build_calls) == 0
    assert len(create_sess_calls) == 0

    # Deploying without start_command in node20 manual mode rejects cleanly (422)
    missing_start = tc.post(f"/api/projects/{proj_id}/deploy", headers=hdrs, json={})
    assert missing_start.status_code == 422

    # 2. PATCH /api/projects/{id} updates manual config cleanly
    patch_resp = tc.patch(
        f"/api/projects/{proj_id}",
        headers=hdrs,
        json={
            "deploy_mode": "manual",
            "runtime": "python312",
            "root_directory": "services/api",
            "install_command": "pip install -r requirements.txt",
            "start_command": "uvicorn main:app --host 0.0.0.0 --port $PORT",
            "app_port": 8000,
            "healthcheck_path": "/healthz",
        },
    )
    assert patch_resp.status_code == 200, patch_resp.text
    patched = patch_resp.json()
    assert patched["runtime"] == "python312"
    assert patched["root_directory"] == "services/api"
    assert patched["start_command"] == "uvicorn main:app --host 0.0.0.0 --port $PORT"
    assert patched["app_port"] == 8000
    assert patched["healthcheck_path"] == "/healthz"

    # 3. GitHub push webhook skips build in manual mode & records latest commit
    wh_payload = json.dumps(
        {
            "ref": "refs/heads/main",
            "deleted": False,
            "repository": {
                "full_name": "manualdev/py-api",
                "html_url": "https://github.com/manualdev/py-api",
            },
            "head_commit": {"id": "deadbeef12345678", "message": "feat: add health endpoint"},
        }
    ).encode("utf-8")
    sig = "sha256=" + hmac.new(
        settings.github_webhook_secret.encode("utf-8"),
        wh_payload,
        hashlib.sha256,
    ).hexdigest()
    wh_resp = tc.post(
        "/api/webhooks/github",
        content=wh_payload,
        headers={"X-GitHub-Event": "push", "X-Hub-Signature-256": sig},
    )
    assert wh_resp.status_code == 200, wh_resp.text
    wh_body = wh_resp.json()
    assert wh_body["status"] == "manual_deploy_required"
    assert wh_body["triggered_projects"] == []
    assert wh_body["skipped_projects"] == [proj_id]
    assert len(manual_build_calls) == 0

    proj_after_wh = tc.get(f"/api/projects/{proj_id}").json()
    assert proj_after_wh["latest_commit_sha"] == "deadbeef12345678"
    assert proj_after_wh["latest_remote_sha"] == "deadbeef12345678"
    assert proj_after_wh["latest_commit_message"] == "feat: add health endpoint"
    assert proj_after_wh["latest_remote_commit_msg"] == "feat: add health endpoint"

    # 4. Explicit manual deploy via POST /api/projects/{id}/deploy succeeds with overrides
    dep_resp = tc.post(
        f"/api/projects/{proj_id}/deploy",
        headers=hdrs,
        json={"branch": "main", "commit_sha": "deadbeef12345678", "app_port": 8080},
    )
    assert dep_resp.status_code == 201, dep_resp.text
    dep = dep_resp.json()
    assert dep["status"] == "live"
    assert dep["deploy_mode"] == "manual"
    assert dep["runtime"] == "python312"
    assert dep["detected_port"] == 8080
    assert len(manual_build_calls) == 1
    assert manual_build_calls[0]["runtime"] == "python312"
    assert manual_build_calls[0]["app_port"] == 8080

    # 5. POST /api/projects with deploy_immediately=True creates AND triggers immediate manual deploy
    imm_resp = tc.post(
        "/api/projects",
        headers=hdrs,
        json={
            "repo_url": "https://github.com/manualdev/imm-node",
            "name": "Imm Node",
            "branch": "main",
            "deploy_mode": "manual",
            "runtime": "node20",
            "install_command": "npm install",
            "build_command": "npm run build",
            "start_command": "npm start",
            "app_port": 3000,
            "deploy_immediately": True,
        },
    )
    assert imm_resp.status_code == 201, imm_resp.text
    imm = imm_resp.json()
    assert imm["latest_deployment"] is not None
    assert imm["latest_deployment"]["status"] == "live"
    assert len(manual_build_calls) == 2


@pytest.mark.asyncio
async def test_health_prober_tcp_fallback_on_401_and_404(monkeypatch: pytest.MonkeyPatch) -> None:
    # 1. wait_for_deploy_ready should pass when Traefik returns HTTP 404 or 401 and TCP port listens
    class _FakeContainer:
        status = "running"
        attrs = {"State": {"Status": "running", "Health": {}}}

        def reload(self) -> None:
            return None

        def logs(self, tail: int = 30) -> bytes:
            return b""

    class _FakeDocker:
        class containers:
            @staticmethod
            def get(_cid: str) -> _FakeContainer:
                return _FakeContainer()

    monkeypatch.setattr(
        "app.services.health_prober.discover_listening_ports_in_container",
        lambda *_args, **_kwargs: PortDiscoveryResult(reachable_ports=[8000], exec_supported=True),
    )

    probe_codes = iter([404, 401])

    async def fake_probe(*_args: Any, **_kwargs: Any) -> tuple[bool, bool, int | None, str | None]:
        return True, False, next(probe_codes), None

    monkeypatch.setattr("app.services.health_prober.probe_http_via_traefik", fake_probe)

    port_404 = await wait_for_deploy_ready(
        docker_client=_FakeDocker(),  # type: ignore[arg-type]
        container_id="cid-404",
        tap_container_name="tap-404",
        probe_router_name="r-404",
        probe_host_header="h-404",
        traefik_api_url="http://traefik:8080",
        traefik_proxy_url="http://traefik:8089",
        preferred_ports=[8000],
        timeout_seconds=3.0,
        health_path="/",
        expected_status={200},
    )
    assert port_404 == 8000

    port_401 = await wait_for_deploy_ready(
        docker_client=_FakeDocker(),  # type: ignore[arg-type]
        container_id="cid-401",
        tap_container_name="tap-401",
        probe_router_name="r-401",
        probe_host_header="h-401",
        traefik_api_url="http://traefik:8080",
        traefik_proxy_url="http://traefik:8089",
        preferred_ports=[8000],
        timeout_seconds=3.0,
        health_path="/",
        expected_status={200},
    )
    assert port_401 == 8000

    # 2. verify_live_public_http passes on 404/401 when tcp_fallback_check returns True, rejects 502
    status_seq = [404, 502]

    class _MockAsyncClient:
        def __init__(self, **_kwargs: Any) -> None:
            pass

        async def __aenter__(self) -> _MockAsyncClient:
            return self

        async def __aexit__(self, *_args: Any) -> None:
            return None

        async def get(self, *_args: Any, **_kwargs: Any) -> Any:
            code = status_seq.pop(0) if status_seq else 502
            return type("Resp", (), {"status_code": code})()

    monkeypatch.setattr("app.services.health_prober.httpx.AsyncClient", _MockAsyncClient)

    ok_404, code_404, msg_404 = await verify_live_public_http(
        traefik_proxy_url="http://traefik:8089",
        domain="api.branchbox.tech",
        timeout_seconds=1.5,
        path="/",
        tcp_fallback_check=lambda: asyncio.sleep(0, result=True),
    )
    assert ok_404 is True and code_404 == 404 and "TCP" in msg_404

    ok_502, _, _ = await verify_live_public_http(
        traefik_proxy_url="http://traefik:8089",
        domain="api.branchbox.tech",
        timeout_seconds=1.1,
        path="/",
        tcp_fallback_check=lambda: asyncio.sleep(0, result=True),
    )
    assert ok_502 is False


@pytest.mark.asyncio
async def test_session_orchestrator_manual_mode_bypasses_detector_and_railpack(
    isolated_app: Any,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    _, _, orchestrator, _, _ = isolated_app
    sample_repo = tmp_path / "manual_sess_repo"
    sample_repo.mkdir()
    (sample_repo / "app.py").write_text("print('hello')\n", encoding="utf-8")

    assert not hasattr(session_orch_mod, "detect_stack")
    assert not hasattr(session_orch_mod, "build_with_nixpacks")
    assert not hasattr(session_orch_mod, "build_polyglot_image")
    from app.services import detector as detector_mod

    monkeypatch.setattr(
        detector_mod,
        "detect_stack",
        lambda *_args, **_kwargs: (_ for _ in ()).throw(AssertionError("detect_stack must be bypassed in manual session mode!")),
    )

    manual_calls: list[dict[str, Any]] = []

    async def fake_manual_build(**kwargs: Any) -> tuple[Any, bool]:
        manual_calls.append(kwargs)
        from app.services.manual_builder import build_manual_detected_stack

        return (
            build_manual_detected_stack(
                runtime=kwargs["runtime"],
                root_directory=kwargs["root_directory"],
                install_command=kwargs.get("install_command"),
                build_command=kwargs.get("build_command"),
                start_command=kwargs.get("start_command"),
                app_port=kwargs["app_port"],
                healthcheck_path=kwargs["healthcheck_path"],
            ),
            False,
        )

    monkeypatch.setattr(session_orch_mod, "build_manual_artifact", fake_manual_build)

    ov = SessionOverrides(
        deploy_mode="manual",
        runtime="python312",
        install_cmd="pip install -r requirements.txt",
        start_cmd="python app.py",
        port=8000,
        healthcheck_path="/healthz",
    )
    from app.services.manual_builder import build_manual_detected_stack

    stack = build_manual_detected_stack(
        runtime=ov.runtime or "node20",
        install_command=ov.install_cmd,
        start_command=ov.start_cmd,
        app_port=ov.port or 3000,
        healthcheck_path=ov.healthcheck_path or "/",
    )
    async def _log(_line: str) -> None:
        return None

    res_stack, _, _, _ = await orchestrator._build_with_fallbacks(
        session_id="sess-manual",
        instance_id="sess-manual-0",
        branch_name="main",
        branch_slug="main-manual",
        clone_dir=sample_repo,
        img_name="branchbox:sess-manual",
        stack=stack,
        secondary_urls={},
        public_env={},
        ws_url=None,
        hydrated_vars={},
        build_log=_log,
        sys_log=_log,
    )
    assert res_stack.mode == "manual"
    assert len(manual_calls) == 1
    assert manual_calls[0]["runtime"] == "python312"
    assert manual_calls[0]["start_command"] == "python app.py"


def test_dockerfile_manual_sets_writable_home_caches_and_host_port(tmp_path: Path) -> None:
    repo = tmp_path / "df_manual_env_repo"
    repo.mkdir()
    (repo / "app.py").write_text("print('ok')\n", encoding="utf-8")

    df_path = prepare_manual_dockerfile(
        repo,
        runtime="python312",
        install_command="pip install -r requirements.txt",
        start_command="streamlit run app.py --server.port $PORT --server.address 0.0.0.0",
        app_port=3000,
    )
    rendered = df_path.read_text(encoding="utf-8")
    assert "HOME=/tmp" in rendered
    assert "MPLCONFIGDIR=/tmp/matplotlib" in rendered
    assert "XDG_CACHE_HOME=/tmp/.cache" in rendered
    assert "HOST=0.0.0.0" in rendered
    assert "PORT=3000" in rendered


def test_sessions_api_rejects_missing_manual_config_with_422(isolated_app: Any) -> None:
    app, _, _, _, _ = isolated_app
    tc = TestClient(app)
    hdrs = _seed_user_and_login(app, tc)

    # Missing manual_config entirely -> 422
    r_missing = tc.post(
        "/api/sessions",
        headers=hdrs,
        json={"repo_url": "https://github.com/octocat/Hello-World", "branches": ["main"]},
    )
    assert r_missing.status_code == 422

    # server runtime without start_command -> 422
    r_no_start = tc.post(
        "/api/sessions",
        headers=hdrs,
        json={
            "repo_url": "https://github.com/octocat/Hello-World",
            "branches": ["main"],
            "manual_config": {"runtime": "python312", "app_port": 3000},
        },
    )
    assert r_no_start.status_code == 422
    assert "start_command" in r_no_start.text


@pytest.mark.asyncio
async def test_mcp_create_and_deploy_project_require_manual_config_and_bypass_autodetect(
    isolated_app: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from app.mcp_server import (
        _set_services,
        mcp,
        reset_current_mcp_principal,
        set_current_mcp_principal,
    )
    from app.services.auth_service import AuthPrincipal

    app, settings, orchestrator, _, _ = isolated_app
    await app.state.db.init_db()
    now = datetime.now(UTC)
    async with app.state.db.session() as s:
        async with s.begin():
            if await s.get(User, "usr_mcp_m1") is None:
                s.add(
                    User(
                        id="usr_mcp_m1",
                        github_id=8899,
                        username="mcpmanual",
                        email="mcpmanual@example.com",
                        created_at=now,
                        updated_at=now,
                    )
                )
    tc = TestClient(app)
    tok, csrf, _ = app.state.auth_service.issue_session_cookie_token(
        user_id="usr_mcp_m1",
        role="user",
        scopes=("sessions", "terminal"),
    )
    tc.cookies.set("branchbox_auth", tok)
    hdrs = {"X-CSRF-Token": csrf, "Origin": settings.public_origin}

    tc.get("/api/projects", headers=hdrs)
    tc.get("/api/deployments/check-subdomain?subdomain=initcheck", headers=hdrs)
    deploy_svc = app.state.deploy_service
    assert deploy_svc is not None
    _set_services(
        db=app.state.db,
        auth_service=app.state.auth_service,
        crypto_service=app.state.crypto_service,
        deploy_service=deploy_svc,
        project_service=app.state.project_service,
        github_import_service=app.state.github_import_service,
        settings=settings,
    )

    monkeypatch.setattr(
        "app.services.detector.detect_stack",
        lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError("MCP manual deploy must not call detect_stack")),
    )

    built_images: list[str] = []

    async def fake_build_prod(**kwargs: Any) -> Any:
        built_images.append(str(kwargs["img_name"]))
        app.state.docker.images.add(str(kwargs["img_name"]))
        return kwargs["stack"]

    async def fake_stage(project: Project, staging_dir: Path, log_lines: list[str]) -> str:
        del project, log_lines
        (staging_dir / "main.py").write_text("print('mcp')\n", encoding="utf-8")
        return "mcp123456"

    async def fake_start_release(**kwargs: Any) -> tuple[str, str, str, str, str]:
        rid = kwargs["release_id"]
        pid = kwargs["project_id"]
        return f"cid-{rid}", f"app-{rid}", f"tap-{rid}", f"tapname-{rid}", f"net-{pid}"

    async def fake_wait_ready(**_kwargs: Any) -> int:
        return 3000

    async def fake_verify_http(**_kwargs: Any) -> tuple[bool, int | None, str]:
        return True, 200, "HTTP 200"

    monkeypatch.setattr(deploy_svc, "_stage_project_source", fake_stage)
    monkeypatch.setattr(orchestrator, "build_production_image", fake_build_prod)
    monkeypatch.setattr(deploy_svc.sandbox_manager, "start_deploy_release", fake_start_release)
    monkeypatch.setattr(deploy_service_mod, "wait_for_deploy_ready", fake_wait_ready)
    monkeypatch.setattr(deploy_service_mod, "verify_live_public_http", fake_verify_http)

    principal = AuthPrincipal(
        user_id="usr_mcp_m1",
        role="user",
        scopes=("sessions", "terminal"),
        csrf_token="",
        auth_method="bearer",
    )
    tok_ctx = set_current_mcp_principal(principal)
    try:
        # 1. create_project without start_command for python312 raises validation error
        create_tool = await mcp.get_tool("create_project")
        deploy_tool = await mcp.get_tool("deploy_project")
        with pytest.raises(Exception, match="start_command"):
            await create_tool.run(
                {
                    "repo_url": "https://github.com/manualdev/mcp-api",
                    "runtime": "python312",
                }
            )

        # 2. create_project with valid manual config saves project without triggering build
        create_res = await create_tool.run(
            {
                "repo_url": "https://github.com/manualdev/mcp-api",
                "name": "MCP API",
                "runtime": "python312",
                "install_command": "pip install -r requirements.txt",
                "start_command": "uvicorn main:app --host 0.0.0.0 --port $PORT",
                "app_port": 3000,
            }
        )
        # FastMCP tool.run returns a ToolResult or sequence of content blocks
        blocks = getattr(create_res, "content", create_res)
        first_block = blocks[0] if isinstance(blocks, (list, tuple)) else blocks
        raw_txt = getattr(first_block, "text", None) or str(first_block)
        created_proj = json.loads(raw_txt)
        proj_id_mcp = created_proj.get("id") or created_proj["project_id"]
        assert created_proj["deploy_mode"] == "manual"
        assert created_proj["runtime"] == "python312"
        assert len(built_images) == 0

        # 3. deploy_project runs deterministic manual build cleanly
        del hdrs
        await deploy_tool.run(
            {
                "project_id": proj_id_mcp,
                "runtime": "python312",
                "start_command": "uvicorn main:app --host 0.0.0.0 --port $PORT",
            }
        )
        assert len(built_images) == 1
    finally:
        reset_current_mcp_principal(tok_ctx)
