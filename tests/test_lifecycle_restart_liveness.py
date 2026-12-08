from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta

from app.schemas import BranchInstance, DetectedStack, SandboxSession, ServiceHealth
from app.services.rate_limiter import ACTIVE_INSTANCES_SET_KEY
from app.services.resource_monitor import ResourceMonitor
from app.services.session_orchestrator import BranchRestartConflictError, BranchRestartFailedError
from fastapi.testclient import TestClient


def _running_session(session_id: str, owner_id: str = "user:alice") -> SandboxSession:
    now = datetime.now(UTC)
    return SandboxSession(
        session_id=session_id,
        owner_id=owner_id,
        repo_url="https://github.com/octocat/Hello-World",
        owner="octocat",
        repo_name="Hello-World",
        base_branch="main",
        preview_url=f"http://main--hello-{session_id}.localtest.me",
        instances=[
            BranchInstance(
                instance_id=f"{session_id}-0",
                branch_name="main",
                branch_slug=f"main--hello-{session_id}",
                status="running",
                container_id="cid-1",
                tap_container_id="tid-1",
                network_name=f"branchbox-iso-{session_id}-0",
                terminal_available=True,
                preview_url=f"http://main--hello-{session_id}.localtest.me",
                detected_stack=DetectedStack(),
                services=[ServiceHealth(name="app", state="RUNNING", port=3000, is_primary_web=True)],
            )
        ],
        status="running",
        created_at=now.isoformat(),
        expires_at=(now + timedelta(minutes=15)).isoformat(),
        max_expires_at=(now + timedelta(minutes=60)).isoformat(),
        last_activity_at=now.isoformat(),
        updated_at=now.isoformat(),
    )


def test_restart_branch_failure_transitions_to_failed_and_guards_conflicts(
    isolated_app,
    monkeypatch,
) -> None:
    app, _, orchestrator, *_ = isolated_app
    tc = TestClient(app)
    login = tc.post(
        "/api/auth/login",
        json={"access_key": "user-passcode-123", "username": "alice", "mode": "passcode"},
    ).json()
    csrf = login["csrf_token"]

    sess = _running_session("sess-restart-1")
    asyncio.run(orchestrator._save_session(sess))
    asyncio.run(orchestrator.redis.sadd(ACTIVE_INSTANCES_SET_KEY, "sess-restart-1-0"))

    async def boom_restart(**kwargs):
        del kwargs
        raise RuntimeError("docker restart failed")

    monkeypatch.setattr(orchestrator.sandbox_manager, "restart_branch_container", boom_restart)

    resp = tc.post(
        f"/api/sessions/{sess.session_id}/branches/{sess.instances[0].branch_slug}/restart",
        headers={"X-CSRF-Token": csrf, "Origin": "http://localhost:3002"},
    )
    assert resp.status_code == 502

    # Must NEVER stay stuck in 'starting'; must transition to 'failed' & drop active set membership
    updated = asyncio.run(orchestrator.get_session(sess.session_id))
    assert updated is not None
    assert updated.instances[0].status == "failed"
    assert updated.instances[0].error_code == "restart_failed"
    assert updated.instances[0].terminal_available is False
    assert asyncio.run(orchestrator.redis.scard(ACTIVE_INSTANCES_SET_KEY)) == 0

    # Concurrent restart guard raises conflict
    orchestrator._restarting_instances.add("sess-restart-1-0")
    try:
        try:
            asyncio.run(orchestrator.restart_branch(sess.session_id, sess.instances[0].branch_slug))
            raise AssertionError("Expected BranchRestartConflictError")
        except BranchRestartConflictError:
            pass
    finally:
        orchestrator._restarting_instances.discard("sess-restart-1-0")
    assert BranchRestartFailedError is not None


def test_resource_monitor_detects_unexpected_container_exit(isolated_app) -> None:
    _, test_settings, orchestrator, *_ = isolated_app
    sess = _running_session("sess-exit-1")
    asyncio.run(orchestrator._save_session(sess))
    asyncio.run(orchestrator.redis.sadd(ACTIVE_INSTANCES_SET_KEY, "sess-exit-1-0"))

    class CrashedContainer:
        id = "cid-crashed"
        name = "branchbox-app-sess-exit-1-0"
        status = "exited"
        attrs = {"State": {"Status": "exited", "ExitCode": 1, "OOMKilled": False}}
        labels = {
            "branchbox.managed": "true",
            "branchbox.role": "app",
            "branchbox.session_id": sess.session_id,
            "branchbox.instance_id": "sess-exit-1-0",
            "branchbox.branch": "main",
            "branchbox.slug": sess.instances[0].branch_slug,
        }

        def reload(self) -> None:
            return None

    orchestrator.docker.containers._items = [CrashedContainer()]
    monitor = ResourceMonitor(
        settings=test_settings,
        docker_client=orchestrator.docker,
        orchestrator=orchestrator,
    )
    asyncio.run(monitor.collect_once())

    after = asyncio.run(orchestrator.get_session(sess.session_id))
    assert after is not None
    assert after.instances[0].status == "failed"
    assert after.instances[0].error_code == "container_exited"
    assert "1" in (after.instances[0].error or "")
    assert asyncio.run(orchestrator.redis.scard(ACTIVE_INSTANCES_SET_KEY)) == 0


def test_polyglot_nextjs_python_transitions_running_without_reprobing_healthy_web(
    isolated_app,
    monkeypatch,
) -> None:
    import json
    from app.schemas import ServiceSpec
    from app.services import health_prober as hp_mod

    _, _, orchestrator, *_ = isolated_app
    now = datetime.now(UTC)
    stack = DetectedStack(
        mode="polyglot_supervisor",
        resource_profile="polyglot_ml",
        has_python=True,
        has_ml=True,
        has_node=True,
        primary_web_port=3000,
        services=[
            ServiceSpec(name="web", cmd="next dev", port=3000, is_primary_web=True, kind="node_web", priority=40),
            ServiceSpec(name="ml", cmd="python3 worker.py", port=None, is_primary_web=False, kind="python_worker", priority=20),
        ],
    )
    sess = SandboxSession(
        session_id="sess-poly-ready",
        owner_id="user:alice",
        repo_url="https://github.com/Lolimancer-07/scam_krne_wale_teri_MKC",
        owner="Lolimancer-07",
        repo_name="scam_krne_wale_teri_MKC",
        base_branch="main",
        preview_url="http://main--scam-sess-poly-ready.localtest.me",
        instances=[
            BranchInstance(
                instance_id="sess-poly-ready-0",
                branch_name="main",
                branch_slug="main--scam-sess-poly-ready",
                status="starting",
                container_id="cid-poly",
                network_name="branchbox-iso-sess-poly-ready-0",
                preview_url="http://main--scam-sess-poly-ready.localtest.me",
                detected_stack=stack,
                mode="polyglot_supervisor",
                services=[
                    ServiceHealth(name="web", state="STARTING", port=3000, is_primary_web=True),
                    ServiceHealth(name="ml", state="STARTING", is_primary_web=False),
                ],
            )
        ],
        status="initializing",
        created_at=now.isoformat(),
        expires_at=(now + timedelta(minutes=15)).isoformat(),
        max_expires_at=(now + timedelta(minutes=60)).isoformat(),
        last_activity_at=now.isoformat(),
        updated_at=now.isoformat(),
    )
    asyncio.run(orchestrator._save_session(sess))

    class _ExecRes:
        def __init__(self, text: str) -> None:
            self.output = text.encode("utf-8")

    tick = 0

    class _PolyContainer:
        status = "running"

        def reload(self) -> None:
            return None

        def exec_run(self, _cmd, **_kw):
            nonlocal tick
            tick += 1
            raw_proc = "  sl  local_address rem_address   st\n   0: 00000000:0BB8 00000000:0000 0A\n"
            ml_state = "STARTING" if tick < 3 else "RUNNING"
            return _ExecRes(
                f"web                              RUNNING   pid 42, uptime 0:00:0{tick}\n"
                f"ml                               {ml_state}   pid 55, uptime 0:00:0{tick}\n"
                '__BB_PORTS__{"3000": true}\n'
                f"__BB_PROCNET__{json.dumps(raw_proc)}\n"
            )

    class _Docker:
        class _Containers:
            def get(self, _cid: str) -> _PolyContainer:
                return _PolyContainer()

        containers = _Containers()

    probe_calls: list[str] = []

    async def fake_traefik_probe(*args, **kwargs):
        del kwargs
        probe_calls.append(str(args[4]))
        if len(probe_calls) == 1:
            return False, False, None, "Traefik router not yet registered"
        return True, True, 200, None

    monkeypatch.setattr(hp_mod, "probe_http_via_traefik", fake_traefik_probe)
    service_snapshots: list[list[ServiceHealth]] = []

    async def _on_update(svcs: list[ServiceHealth]) -> None:
        service_snapshots.append(svcs)
        await orchestrator._mutate_instance(sess.session_id, "sess-poly-ready-0", services=svcs)

    async def _noop_log(_line: str) -> None:
        return None

    final_svcs = asyncio.run(
        hp_mod.wait_for_polyglot_ready(
            docker_client=_Docker(),  # type: ignore[arg-type]
            container_id="cid-poly",
            router_name="branchbox-sess-poly-ready-0",
            host_header="main--scam-sess-poly-ready.localtest.me",
            traefik_api_url="http://traefik:8080",
            traefik_proxy_url="http://traefik:80",
            stack=stack,
            timeout_seconds=10,
            on_services_update=_on_update,
            log_cb=_noop_log,
            redis_client=orchestrator.redis,
            instance_id="sess-poly-ready-0",
        )
    )
    # Tick 1 saw router unregistered; Tick 2 got 200 OK; Tick 3 (waiting on ml) MUST NOT re-probe HTTP!
    assert len(probe_calls) == 2
    assert tick == 3
    assert service_snapshots[0][0].detail == "waiting on Traefik router"
    assert [s.state for s in final_svcs] == ["RUNNING", "RUNNING"]
    assert final_svcs[0].http_ok is True

    asyncio.run(
        orchestrator._mutate_instance(
            sess.session_id,
            "sess-poly-ready-0",
            status="running",
            container_id="cid-poly",
            services=final_svcs,
            detected_upstream_port=3000,
        )
    )
    updated = asyncio.run(orchestrator.get_session(sess.session_id))
    assert updated is not None
    assert updated.status == "running"
    assert updated.instances[0].status == "running"
