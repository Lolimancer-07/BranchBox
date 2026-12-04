from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from app.schemas import BranchInstance, SandboxSession
from starlette.websockets import WebSocketDisconnect


def _make_session(session_id: str, owner_id: str) -> SandboxSession:
    now = datetime.now(UTC)
    return SandboxSession(
        session_id=session_id,
        owner_id=owner_id,
        repo_url="https://github.com/octocat/Hello-World",
        owner="octocat",
        repo_name="Hello-World",
        base_branch="main",
        compare_branch="dev",
        preview_url=f"http://main--hello-{session_id}.localtest.me",
        instances=[
            BranchInstance(
                instance_id=f"{session_id}-0",
                branch_name="main",
                branch_slug=f"main--hello-{session_id}",
                status="running",
                container_id="secret-container-id-alice-1234",
                tap_container_id="secret-tap-id-alice-5678",
                network_name=f"branchbox-iso-{session_id}-0",
                terminal_available=True,
                preview_url=f"http://main--hello-{session_id}.localtest.me",
            ),
            BranchInstance(
                instance_id=f"{session_id}-1",
                branch_name="dev",
                branch_slug=f"dev--hello-{session_id}",
                status="running",
                container_id="secret-container-id-alice-9999",
                tap_container_id="secret-tap-id-alice-8888",
                network_name=f"branchbox-iso-{session_id}-1",
                terminal_available=True,
                preview_url=f"http://dev--hello-{session_id}.localtest.me",
            ),
        ],
        status="running",
        created_at=now.isoformat(),
        expires_at=(now + timedelta(minutes=15)).isoformat(),
        max_expires_at=(now + timedelta(minutes=60)).isoformat(),
        last_activity_at=now.isoformat(),
        extended_count=0,
        updated_at=now.isoformat(),
    )


def test_unauthenticated_endpoints_fail_closed(client) -> None:
    assert client.get("/health").status_code == 200
    assert client.get("/docs").status_code == 404
    assert client.get("/openapi.json").status_code == 404

    for method, path, body in (
        ("GET", "/api/sessions", None),
        ("POST", "/api/sessions", {"repo_url": "https://github.com/octocat/Hello-World", "branches": ["main"]}),
        ("GET", "/api/sessions/abc", None),
        ("DELETE", "/api/sessions/abc", None),
        ("POST", "/api/repos/branches", {"repo_url": "https://github.com/octocat/Hello-World"}),
        ("GET", "/api/system/health", None),
        ("GET", "/api/system/metrics", None),
        ("GET", "/api/rate-limit", None),
        ("GET", "/api/snapshots", None),
        ("GET", "/api/snapshots/missing", None),
    ):
        resp = client.request(method, path, json=body)
        assert resp.status_code == 401, f"{method} {path} returned {resp.status_code}"


def test_metrics_token_and_admin_authorization(client) -> None:
    resp = client.post(
        "/api/auth/login",
        json={"access_key": "user-passcode-123", "username": "alice", "mode": "passcode"},
    )
    assert resp.status_code == 200
    tok_resp = client.post(
        "/api/auth/token",
        headers={"X-CSRF-Token": resp.json()["csrf_token"], "Origin": "http://localhost:3002"},
    )
    assert tok_resp.status_code == 200
    bearer = tok_resp.json()["token"]

    assert client.get("/api/system/metrics", headers={"Authorization": f"Bearer {bearer}"}).status_code == 403
    ok_metrics = client.get("/api/system/metrics", headers={"X-Metrics-Token": "metrics-token-789"})
    assert ok_metrics.status_code == 200
    assert "counters" in ok_metrics.json()


def test_local_dev_login_gate_enforces_flag_and_loopback(isolated_app) -> None:
    from fastapi.testclient import TestClient
    app, settings, *_ = isolated_app
    tc = TestClient(app)

    # Disabled when ALLOW_INSECURE_LOCAL=False
    denied = tc.post("/api/auth/login", json={"mode": "local_dev", "username": "dev"})
    assert denied.status_code == 401

    # Enabled on HTTP loopback when ALLOW_INSECURE_LOCAL=True
    settings.allow_insecure_local = True
    ok = tc.post("/api/auth/login", json={"mode": "local_dev", "username": "dev"})
    assert ok.status_code == 200
    assert ok.json()["user_id"] == "local:dev"


def test_cookie_csrf_origin_logout_and_ownership_enforcement(isolated_app) -> None:
    from fastapi.testclient import TestClient

    app, _, orchestrator, *_ = isolated_app
    alice_client = TestClient(app)
    bob_client = TestClient(app)
    admin_client = TestClient(app)

    alice_login = alice_client.post(
        "/api/auth/login",
        json={"access_key": "user-passcode-123", "username": "alice", "mode": "passcode"},
    )
    assert alice_login.status_code == 200
    alice_csrf = alice_login.json()["csrf_token"]

    bob_login = bob_client.post(
        "/api/auth/login",
        json={"access_key": "user-passcode-123", "username": "bob", "mode": "passcode"},
    )
    assert bob_login.status_code == 200
    bob_csrf = bob_login.json()["csrf_token"]

    sess = _make_session("sess-alice-1", "user:alice")
    asyncio.run(orchestrator._save_session(sess))

    # Missing CSRF rejected on mutating cookie requests
    no_csrf = alice_client.post(f"/api/sessions/{sess.session_id}/extend")
    assert no_csrf.status_code == 403

    # Disallowed Origin rejected on mutating cookie requests
    bad_origin = alice_client.post(
        f"/api/sessions/{sess.session_id}/extend",
        headers={"X-CSRF-Token": alice_csrf, "Origin": "https://evil.example"},
    )
    assert bad_origin.status_code == 403

    # Alice sees sanitized own session (container_id redacted, terminal_available=True)
    alice_get = alice_client.get(f"/api/sessions/{sess.session_id}")
    assert alice_get.status_code == 200
    body = alice_get.json()
    assert body["owner_id"] == "redacted"
    assert body["instances"][0]["container_id"] is None
    assert body["instances"][0]["network_name"] == "isolated"
    assert body["instances"][0]["terminal_available"] is True

    # Bob is forbidden from reading, extending, restarting, deleting, or snapshot-ing Alice's session
    assert bob_client.get(f"/api/sessions/{sess.session_id}").status_code == 403
    assert (
        bob_client.post(
            f"/api/sessions/{sess.session_id}/extend",
            headers={"X-CSRF-Token": bob_csrf, "Origin": "http://localhost:3002"},
        ).status_code
        == 403
    )
    assert (
        bob_client.delete(
            f"/api/sessions/{sess.session_id}",
            headers={"X-CSRF-Token": bob_csrf, "Origin": "http://localhost:3002"},
        ).status_code
        == 403
    )
    assert (
        bob_client.post(
            f"/api/sessions/{sess.session_id}/ws-token",
            headers={"X-CSRF-Token": bob_csrf, "Origin": "http://localhost:3002"},
            json={"scopes": ["stream"]},
        ).status_code
        == 403
    )

    # Bob's list_sessions omits Alice's session
    assert bob_client.get("/api/sessions").json() == []

    # Admin key sees full internals and can read all sessions
    admin_get = admin_client.get(
        f"/api/sessions/{sess.session_id}",
        headers={"X-BranchBox-Admin-Key": "admin-bypass-456"},
    )
    assert admin_get.status_code == 200
    assert admin_get.json()["instances"][0]["container_id"] == "secret-container-id-alice-1234"

    # Cookie logout revokes token jti cleanly
    cookie_before = dict(alice_client.cookies)
    logout_resp = alice_client.post(
        "/api/auth/logout",
        headers={"X-CSRF-Token": alice_csrf, "Origin": "http://localhost:3002"},
    )
    assert logout_resp.status_code == 200
    stale_resp = alice_client.get(f"/api/sessions/{sess.session_id}", cookies=cookie_before)
    assert stale_resp.status_code == 401


def test_ws_capability_token_scopes_and_terminal_guard(isolated_app) -> None:
    from fastapi.testclient import TestClient

    app, _, orchestrator, *_ = isolated_app
    tc = TestClient(app)

    login = tc.post(
        "/api/auth/login",
        json={"access_key": "user-passcode-123", "username": "alice", "mode": "passcode"},
    )
    csrf = login.json()["csrf_token"]
    sess = _make_session("sess-ws-1", "user:alice")
    asyncio.run(orchestrator._save_session(sess))

    # Issue stream-only token (no terminal scope)
    tok_resp = tc.post(
        f"/api/sessions/{sess.session_id}/ws-token",
        headers={"X-CSRF-Token": csrf, "Origin": "http://localhost:3002"},
        json={"scopes": ["stream"]},
    )
    assert tok_resp.status_code == 200
    stream_only_token = tok_resp.json()["token"]

    # Stream token works on /stream
    with tc.websocket_connect(f"/ws/sessions/{sess.session_id}/stream?token={stream_only_token}") as ws:
        frame: dict[str, Any] = ws.receive_json()
        assert frame["type"] == "status"

    # Stream-only token MUST be rejected before accept on /terminal!
    with pytest.raises(WebSocketDisconnect):
        with tc.websocket_connect(f"/ws/sessions/{sess.session_id}/terminal?token={stream_only_token}"):
            pass


def test_guest_public_access_mode_and_isolation(isolated_app, monkeypatch: pytest.MonkeyPatch) -> None:
    from fastapi.testclient import TestClient

    app, settings, orchestrator, *_ = isolated_app
    tc1 = TestClient(app)
    tc2 = TestClient(app)

    # Default allow_public_access=True issues unique isolated guest sessions
    assert tc1.get("/api/auth/config").json()["public_access_enabled"] is True
    g1 = tc1.post("/api/auth/login", json={"mode": "guest"})
    g2 = tc2.post("/api/auth/login", json={"mode": "guest"})
    assert g1.status_code == 200
    assert g2.status_code == 200
    u1 = g1.json()["user_id"]
    u2 = g2.json()["user_id"]
    assert u1.startswith("guest:") and u2.startswith("guest:") and u1 != u2

    sess = _make_session("sess-guest-1", u1)
    asyncio.run(orchestrator._save_session(sess))
    assert tc1.get(f"/api/sessions/{sess.session_id}").status_code == 200
    assert tc2.get(f"/api/sessions/{sess.session_id}").status_code == 403

    # Disabling ALLOW_PUBLIC_ACCESS rejects guest mode cleanly
    monkeypatch.setattr(settings, "allow_public_access", False)
    assert tc1.get("/api/auth/config").json()["public_access_enabled"] is False
    assert tc1.post("/api/auth/login", json={"mode": "guest"}).status_code == 401
