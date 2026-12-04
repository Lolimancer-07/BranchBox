from __future__ import annotations

import asyncio
from datetime import UTC, datetime, timedelta

import pytest
from app.schemas import BranchInstance, ReplayRequest, SandboxSession
from fastapi.testclient import TestClient
from pydantic import ValidationError


def test_replay_request_enforces_header_and_body_bounds() -> None:
    too_many_headers = {f"X-H-{i}": "v" for i in range(33)}
    with pytest.raises(ValidationError, match="headers"):
        ReplayRequest(method="GET", path="/", headers=too_many_headers)

    with pytest.raises(ValidationError, match="65536"):
        ReplayRequest(method="POST", path="/", body="a" * 70000)


def test_replay_routes_via_traefik_with_host_header_and_paginated_logs(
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

    now = datetime.now(UTC)
    sess = SandboxSession(
        session_id="replay-sess-1",
        owner_id="user:alice",
        repo_url="https://github.com/octocat/Hello-World",
        owner="octocat",
        repo_name="Hello-World",
        base_branch="main",
        compare_branch="dev",
        preview_url="http://main--hello.localtest.me",
        instances=[
            BranchInstance(
                instance_id="replay-sess-1-0",
                branch_name="main",
                branch_slug="main--hello",
                status="running",
                network_name="branchbox-iso-0",
                preview_url="http://main--hello.localtest.me",
            ),
            BranchInstance(
                instance_id="replay-sess-1-1",
                branch_name="dev",
                branch_slug="dev--hello",
                status="running",
                network_name="branchbox-iso-1",
                preview_url="http://dev--hello.localtest.me",
            ),
        ],
        status="running",
        created_at=now.isoformat(),
        expires_at=(now + timedelta(minutes=15)).isoformat(),
        max_expires_at=(now + timedelta(minutes=60)).isoformat(),
        last_activity_at=now.isoformat(),
        updated_at=now.isoformat(),
    )
    asyncio.run(orchestrator._save_session(sess))

    seen_calls: list[tuple[str, str]] = []

    class FakeHttpResp:
        def __init__(self, body: bytes) -> None:
            self.status_code = 200
            self.headers = {"Content-Type": "application/json"}
            self.content = body

    class FakeAsyncClient:
        def __init__(self, *args, **kwargs) -> None:
            del args, kwargs

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args) -> None:
            return None

        async def request(self, method: str, url: str, headers: dict[str, str] | None = None, **kwargs):
            del method, kwargs
            host_hdr = (headers or {}).get("Host", "")
            seen_calls.append((url, host_hdr))
            if host_hdr.startswith("main--"):
                return FakeHttpResp(b'{"version": 1}')
            return FakeHttpResp(b'{"version": 2}')

    import app.services.session_orchestrator as so_mod

    monkeypatch.setattr(so_mod.httpx, "AsyncClient", FakeAsyncClient)

    replay_resp = tc.post(
        f"/api/sessions/{sess.session_id}/replay",
        headers={"X-CSRF-Token": csrf, "Origin": "http://localhost:3002"},
        json={"method": "GET", "path": "/api/info"},
    )
    assert replay_resp.status_code == 200
    assert replay_resp.json()["has_divergence"] is True
    assert {host for _, host in seen_calls} == {"main--hello.localtest.me", "dev--hello.localtest.me"}
    assert all(url.startswith("http://traefik:80/api/info") for url, _ in seen_calls)

    # Paginated logs endpoint with after_seq + limit + has_more
    for idx in range(5):
        asyncio.run(orchestrator.publish_log(sess.session_id, "main", f"line-{idx}"))

    page1 = tc.get(f"/api/sessions/{sess.session_id}/logs?after_seq=0&limit=3").json()
    assert len(page1["events"]) == 3
    assert page1["has_more"] is True
    page2 = tc.get(
        f"/api/sessions/{sess.session_id}/logs?after_seq={page1['next_after_seq']}&limit=10"
    ).json()
    assert page2["total_returned"] == 2
    assert page2["has_more"] is False
