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
