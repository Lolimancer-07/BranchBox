from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta

import pytest
from app.schemas import BranchInstance, SandboxSession
from fastapi.testclient import TestClient
from starlette.websockets import WebSocketDisconnect


def test_trusted_host_rejects_untrusted_host(isolated_app) -> None:
    app, *_ = isolated_app
    tc = TestClient(app)
    resp = tc.get("/health", headers={"Host": "evil.attacker.example"})
    assert resp.status_code == 400


def test_cors_rejects_wildcard_and_untrusted_origins(isolated_app) -> None:
    app, *_ = isolated_app
    tc = TestClient(app)

    disallowed = tc.options(
        "/api/auth/config",
        headers={
            "Origin": "https://evil.attacker.example",
            "Access-Control-Request-Method": "GET",
        },
    )
    assert "access-control-allow-origin" not in disallowed.headers

    allowed = tc.options(
        "/api/auth/config",
        headers={
            "Origin": "http://localhost:3002",
            "Access-Control-Request-Method": "GET",
        },
    )
    assert allowed.status_code == 200
    assert allowed.headers.get("access-control-allow-origin") == "http://localhost:3002"
    assert allowed.headers.get("access-control-allow-credentials") == "true"


def test_websocket_rejects_disallowed_origin_and_missing_auth_before_accept(isolated_app) -> None:
    app, _, orchestrator, *_ = isolated_app
    now = datetime.now(UTC)
    sess = SandboxSession(
        session_id="ws-origin-1",
        owner_id="user:alice",
        repo_url="https://github.com/octocat/Hello-World",
        owner="octocat",
        repo_name="Hello-World",
        base_branch="main",
        preview_url="http://main--hello-wsorig1.localtest.me",
        instances=[
            BranchInstance(
                instance_id="ws-origin-1-0",
                branch_name="main",
                branch_slug="main--hello-wsorig1",
                status="running",
                network_name="branchbox-iso-ws-origin-1-0",
                preview_url="http://main--hello-wsorig1.localtest.me",
            )
        ],
        status="running",
        created_at=now.isoformat(),
        expires_at=(now + timedelta(minutes=15)).isoformat(),
        max_expires_at=(now + timedelta(minutes=60)).isoformat(),
        last_activity_at=now.isoformat(),
        updated_at=now.isoformat(),
    )
    asyncio.run(orchestrator._save_session(sess))

    tc = TestClient(app)
    tc.post(
        "/api/auth/login",
        json={"access_key": "user-passcode-123", "username": "alice", "mode": "passcode"},
    )

    # Cookie auth with forged Origin rejected before accept()
    with pytest.raises(WebSocketDisconnect):
        with tc.websocket_connect(
            f"/ws/sessions/{sess.session_id}/stream",
            headers={"Origin": "https://evil.attacker.example"},
        ):
            pass

    # Completely unauthenticated WS rejected before accept()
    anon = TestClient(app)
    with pytest.raises(WebSocketDisconnect):
        with anon.websocket_connect(f"/ws/sessions/{sess.session_id}/stream"):
            pass
