from __future__ import annotations

import asyncio
import importlib.util
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from app.models import Deployment, DeploymentRelease, Project, User
from app.schemas import DetectedStack
from app.services import deploy_service as deploy_service_mod
from fastapi.testclient import TestClient


def _load_docker_proxy_module():
    proxy_path = Path(__file__).resolve().parents[1] / "apps" / "docker-proxy" / "proxy.py"
    spec = importlib.util.spec_from_file_location("branchbox_docker_proxy_p3", proxy_path)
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
                    name=f"App {project_id}",
                    slug=f"app-{project_id[-4:]}",
                    source_type="git",
                    repo_url="https://github.com/octocat/Hello-World",
                    default_branch="main",
                    workspace_volume_name=f"branchbox-ws-{project_id}",
                    workspace_status="sleeping",
                    last_active_at=now,
                    settings_json=json.dumps({"overrides": {"preview_mode": "fast"}}),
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


@pytest.mark.asyncio
async def test_docker_proxy_stats_and_logs_require_managed_and_non_streaming(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    proxy = _load_docker_proxy_module()

    async def fake_is_managed(ref: str, allow_missing: bool = False) -> bool:
        del allow_missing
        return ref == "branchbox-deploy-1"

    monkeypatch.setattr(proxy, "_is_managed_container", fake_is_managed)

    # Managed non-streaming stats + logs allowed
    ok_stats, _ = await proxy.authorize_request("GET", "/v1.45/containers/branchbox-deploy-1/stats?stream=false", b"")
    assert ok_stats
    ok_logs, _ = await proxy.authorize_request("GET", "/containers/branchbox-deploy-1/logs?tail=100", b"")
    assert ok_logs

    # Streaming stats blocked
    bad_stream, _ = await proxy.authorize_request("GET", "/containers/branchbox-deploy-1/stats?stream=true", b"")
    assert not bad_stream
    bad_no_stream, _ = await proxy.authorize_request("GET", "/containers/branchbox-deploy-1/stats", b"")
    assert not bad_no_stream

    # Unmanaged container blocked
    bad_unmanaged_stats, _ = await proxy.authorize_request("GET", "/containers/host-postgres/stats?stream=false", b"")
    assert not bad_unmanaged_stats
    bad_unmanaged_logs, _ = await proxy.authorize_request("GET", "/containers/host-postgres/logs", b"")
    assert not bad_unmanaged_logs


def test_deployment_metrics_logs_ownership_and_crash_sync(
    isolated_app: Any,
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    app = isolated_app[0]
    asyncio.run(app.state.db.ensure_initialized())
    tc = TestClient(app)
    app.state.settings.traefik_dynamic_dir = tmp_path / "traefik-dynamic"

    owner_headers = asyncio.run(
        _seed_user_and_project(
            app,
            tc,
            user_id="usr_obs_1",
            github_id=8101,
            username="obsuser",
            project_id="proj_obs_1",
        )
    )
    assert tc.get("/api/projects/proj_obs_1/deployments").status_code == 200
    svc = app.state.deploy_service
    assert svc is not None

    async def fake_stage_source(project: Project, staging_dir: Path, log_lines: list[str]) -> str:
        del project, log_lines
        (staging_dir / "package.json").write_text('{"name":"obs","scripts":{"build":"next build","start":"next start"}}')
        return "cafebabe"

    monkeypatch.setattr(svc, "_stage_project_source", fake_stage_source)
    monkeypatch.setattr(
        deploy_service_mod,
        "detect_stack",
        lambda _p, **_k: DetectedStack(languages=["node"], frameworks=["nextjs"], primary_web_port=3000),
    )

    async def fake_build(**kwargs: Any) -> str:
        return str(kwargs["img_name"])

    monkeypatch.setattr(svc.orchestrator, "build_production_image", fake_build)

    async def fake_start(**kwargs: Any) -> tuple[str, str, str, str, str]:
        pid, rid = kwargs["project_id"], kwargs["release_id"]
        return f"cid-app-{rid}", f"branchbox-deploy-{pid}-{rid}", f"cid-tap-{rid}", f"branchbox-deploy-tap-{pid}-{rid}", f"branchbox-deploy-{pid}-{rid}"

    monkeypatch.setattr(svc.sandbox_manager, "start_deploy_release", fake_start)

    async def fake_wait(**kwargs: Any) -> int:
        del kwargs
        return 3000

    monkeypatch.setattr(deploy_service_mod, "wait_for_deploy_ready", fake_wait)

    dep_res = tc.post("/api/projects/proj_obs_1/deploy", json={"subdomain": "obsapp"}, headers=owner_headers)
    assert dep_res.status_code == 201, dep_res.text
    dep_data = dep_res.json()
    cid = dep_data["releases"][0]["container_id"]

    # Mock Docker container inspection & stats/logs on app.state.docker
    started_at = (datetime.now(UTC) - timedelta(seconds=125)).isoformat()
    container_state: dict[str, Any] = {
        "status": "running",
        "State": {"Status": "running", "OOMKilled": False, "ExitCode": 0, "StartedAt": started_at},
        "RestartCount": 2,
    }

    class _MockDeployContainer:
        @property
        def status(self) -> str:
            return str(container_state["status"])

        @property
        def attrs(self) -> dict[str, Any]:
            return container_state

        def reload(self) -> None:
            return None

        def stats(self, stream: bool = False) -> dict[str, Any]:
            assert stream is False
            return {
                "cpu_stats": {"cpu_usage": {"total_usage": 300_000_000, "percpu_usage": [1, 2]}, "system_cpu_usage": 1_000_000_000, "online_cpus": 2},
                "precpu_stats": {"cpu_usage": {"total_usage": 100_000_000}, "system_cpu_usage": 500_000_000},
                "memory_stats": {"usage": 134_217_728, "limit": 536_870_912, "stats": {"cache": 0}},
                "pids_stats": {"current": 14},
            }

        def logs(self, tail: int = 200, timestamps: bool = True) -> bytes:
            del tail, timestamps
            return b"2026-12-09T10:00:00Z Ready on :3000\n2026-12-09T10:00:02Z GET / 200\n"

    monkeypatch.setattr(app.state.docker.containers, "get", lambda ref: _MockDeployContainer() if ref == cid else None)

    m_res = tc.get("/api/projects/proj_obs_1/deployments/metrics")
    assert m_res.status_code == 200, m_res.text
    metrics = m_res.json()
    assert metrics["container_status"] == "running"
    assert metrics["uptime_seconds"] >= 120
    assert metrics["restart_count"] == 2
    assert metrics["cpu_percent"] == 80.0
    assert metrics["memory_percent"] == 25.0
    assert metrics["pids"] == 14

    l_res = tc.get("/api/projects/proj_obs_1/deployments/logs?tail=50")
    assert l_res.status_code == 200, l_res.text
    assert any("Ready on :3000" in ln for ln in l_res.json()["lines"])

    # Ownership check for non-owner
    asyncio.run(
        _seed_user_and_project(
            app,
            tc,
            user_id="usr_obs_2",
            github_id=8199,
            username="stranger",
            project_id="proj_obs_2",
        )
    )
    assert tc.get("/api/projects/proj_obs_1/deployments/metrics").status_code == 403
    assert tc.get("/api/projects/proj_obs_1/deployments/logs").status_code == 403

    # Test crash sync: Sablier idle sleep (exited 0) -> sleeping -> wake -> running -> OOM -> failed
    route_file = app.state.settings.traefik_dynamic_dir / "deploy-proj_obs_1.yml"
    assert route_file.exists()

    container_state["status"] = "exited"
    container_state["State"] = {"Status": "exited", "OOMKilled": False, "ExitCode": 0, "StartedAt": started_at}
    assert asyncio.run(svc.sync_deployment_health_states()) == 1
    assert route_file.exists()  # Sablier route remains active while sleeping

    container_state["status"] = "running"
    container_state["State"] = {"Status": "running", "OOMKilled": False, "ExitCode": 0, "StartedAt": started_at}
    assert asyncio.run(svc.sync_deployment_health_states()) == 1

    container_state["status"] = "exited"
    container_state["State"] = {"Status": "exited", "OOMKilled": True, "ExitCode": 137, "StartedAt": started_at}
    assert asyncio.run(svc.sync_deployment_health_states()) == 1
    assert not route_file.exists()  # Crashed deployment removes live route

    async def _get_dep_state() -> tuple[str, str | None, str]:
        async with app.state.db.session() as s:
            from sqlalchemy import select
            dep = (await s.execute(select(Deployment).where(Deployment.project_id == "proj_obs_1"))).scalar_one()
            rel = (await s.execute(select(DeploymentRelease).where(DeploymentRelease.id == dep.active_release_id))).scalar_one()
            return dep.status, dep.last_error, rel.status

    dep_status, dep_err, rel_status = asyncio.run(_get_dep_state())
    assert dep_status == "failed"
    assert rel_status == "failed"
    assert dep_err and "OOMKilled" in dep_err
