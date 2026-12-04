from __future__ import annotations

import asyncio
import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import patch

from app.schemas import BranchInstance, DiffResponse, RuntimeDeltaEvent, SandboxSession
from app.services.snapshot_service import SnapshotService, redact_delta_event
from fastapi.testclient import TestClient


def _make_sample_session(owner_id: str = "user:alice") -> SandboxSession:
    now = datetime.now(UTC)
    return SandboxSession(
        session_id="snap-sess-1",
        owner_id=owner_id,
        repo_url="https://github.com/octocat/Hello-World",
        owner="octocat",
        repo_name="Hello-World",
        base_branch="main",
        compare_branch="feature",
        preview_url="http://main--hello.localtest.me",
        instances=[
            BranchInstance(
                instance_id="snap-sess-1-0",
                branch_name="main",
                branch_slug="main--hello",
                commit_sha="1111111",
                status="running",
                network_name="branchbox-iso-snap-0",
                preview_url="http://main--hello.localtest.me",
            )
        ],
        status="running",
        created_at=now.isoformat(),
        expires_at=(now + timedelta(minutes=15)).isoformat(),
        max_expires_at=(now + timedelta(minutes=60)).isoformat(),
        last_activity_at=now.isoformat(),
        updated_at=now.isoformat(),
    )


def test_delta_redaction_strips_secrets_and_query_tokens() -> None:
    delta = RuntimeDeltaEvent(
        delta_id="d1",
        session_id="s1",
        base_branch="main",
        compare_branch="dev",
        channel="http",
        method="POST",
        endpoint="/api/login?token=supersecret&api_key=abc123&page=1",
        base_status=200,
        compare_status=200,
        base_latency_ms=10.0,
        compare_latency_ms=12.0,
        latency_diff_ms=2.0,
        has_divergence=True,
        status_mismatch=False,
        base_payload={"access_token": "tok-secret", "user": "alice", "nested": {"password": "pw"}},
        compare_payload={"Authorization": "Bearer secret999", "user": "bob"},
        base_text="Authorization: Bearer raw-secret-token",
        compare_text="safe output",
        timestamp=datetime.now(UTC).isoformat(),
    )
    redacted = redact_delta_event(delta)
    assert "supersecret" not in redacted.endpoint
    assert "abc123" not in redacted.endpoint
    assert "page=1" in redacted.endpoint
    assert redacted.base_payload["access_token"] == "***REDACTED***"
    assert redacted.base_payload["nested"]["password"] == "***REDACTED***"
    assert redacted.base_payload["user"] == "alice"
    assert redacted.compare_payload["Authorization"] == "***REDACTED***"
    assert "raw-secret-token" not in (redacted.base_text or "")


def test_snapshot_quotas_privacy_pagination_and_delete(tmp_path: Path) -> None:
    svc = SnapshotService(
        db_path=tmp_path / "snap.db",
        fallback_dir=tmp_path,
        max_ttl_days=7,
        max_total=5,
        max_per_user=2,
    )
    sess = _make_sample_session("user:alice")

    s1 = asyncio.run(svc.create_snapshot(session=sess, diff_summary=None, deltas=[], owner_id="user:alice", is_public=False))
    s2 = asyncio.run(svc.create_snapshot(session=sess, diff_summary=None, deltas=[], owner_id="user:alice", is_public=True))
    assert len(s1.snapshot_id) >= 20
    assert s1.is_public is False and s1.share_token is None
    assert s2.is_public is True and s2.share_token

    # Creating a 3rd snapshot for user prunes oldest (FIFO bounded quota <= max_per_user)
    s3 = asyncio.run(svc.create_snapshot(session=sess, diff_summary=None, deltas=[], owner_id="user:alice"))
    assert asyncio.run(svc.get_snapshot(s1.snapshot_id)) is None
    assert asyncio.run(svc.get_snapshot(s3.snapshot_id)) is not None

    page = asyncio.run(svc.list_snapshots(owner_id="user:alice", limit=1, offset=0))
    assert page.total == 2 and len(page.items) == 1

    assert asyncio.run(svc.delete_snapshot(s2.snapshot_id)) is True
    assert asyncio.run(svc.get_snapshot(s2.snapshot_id)) is None


def test_snapshot_http_privacy_token_and_diff_error_propagation(isolated_app) -> None:
    app, _, orchestrator, snapshot_service, _ = isolated_app
    alice = TestClient(app)
    bob = TestClient(app)
    anon = TestClient(app)

    alice_login = alice.post(
        "/api/auth/login",
        json={"access_key": "user-passcode-123", "username": "alice", "mode": "passcode"},
    ).json()
    alice_csrf = alice_login["csrf_token"]
    bob.post(
        "/api/auth/login",
        json={"access_key": "user-passcode-123", "username": "bob", "mode": "passcode"},
    )

    sess = _make_sample_session("user:alice")
    asyncio.run(orchestrator._save_session(sess))
    asyncio.run(
        orchestrator.redis.set(
            orchestrator.diff_cache_key(sess.session_id, "main", "feature"),
            DiffResponse(
                session_id=sess.session_id,
                base_branch="main",
                compare_branch="feature",
                source="identical",
            ).model_dump_json(),
        )
    )

    # Default is private
    priv = alice.post(
        f"/api/sessions/{sess.session_id}/snapshot",
        headers={"X-CSRF-Token": alice_csrf, "Origin": "http://localhost:3002"},
        json={},
    )
    assert priv.status_code == 201
    priv_id = priv.json()["snapshot_id"]
    assert priv.json()["is_public"] is False

    # Anonymous & Bob cannot read Alice's private snapshot
    assert anon.get(f"/api/snapshots/{priv_id}").status_code == 401
    assert bob.get(f"/api/snapshots/{priv_id}").status_code == 403
    assert alice.get(f"/api/snapshots/{priv_id}").status_code == 200

    # Public snapshot requires capability token for anonymous access
    pub = alice.post(
        f"/api/sessions/{sess.session_id}/snapshot",
        headers={"X-CSRF-Token": alice_csrf, "Origin": "http://localhost:3002"},
        json={"is_public": True, "acknowledge_redaction": True},
    )
    assert pub.status_code == 201
    pub_id = pub.json()["snapshot_id"]
    token = pub.json()["share_url"].split("token=")[1]
    assert anon.get(f"/api/snapshots/{pub_id}").status_code == 401
    assert anon.get(f"/api/snapshots/{pub_id}?token=wrong").status_code == 401
    ok_pub = anon.get(f"/api/snapshots/{pub_id}?token={token}")
    assert ok_pub.status_code == 200
    assert ok_pub.json()["owner_id"] == "redacted"
    assert ok_pub.json()["share_token"] is None
    assert asyncio.run(snapshot_service.get_snapshot(pub_id)) is not None

    # Delete private snapshot by owner works; delete by non-owner forbidden
    assert bob.delete(
        f"/api/snapshots/{priv_id}",
        headers={"X-CSRF-Token": "bad", "Origin": "http://localhost:3002"},
    ).status_code in (401, 403)
    del_ok = alice.delete(
        f"/api/snapshots/{priv_id}",
        headers={"X-CSRF-Token": alice_csrf, "Origin": "http://localhost:3002"},
    )
    assert del_ok.status_code == 200


def test_snapshot_init_db_falls_back_on_readonly_db_error(tmp_path: Path) -> None:
    ro_dir = tmp_path / "readonly-data"
    ro_dir.mkdir()
    primary_db = ro_dir / "branchbox.db"
    fallback_dir = tmp_path / "fallback"
    svc = SnapshotService(db_path=primary_db, fallback_dir=fallback_dir)

    orig_init_at = SnapshotService._init_db_at

    async def _failing_primary_init(self: SnapshotService, path: Path) -> None:
        if path == primary_db:
            raise sqlite3.OperationalError("attempt to write a readonly database")
        await orig_init_at(self, path)

    with patch.object(SnapshotService, "_init_db_at", _failing_primary_init):
        asyncio.run(svc.init_db())

    assert svc.db_path == fallback_dir / "branchbox.db"
    assert svc.db_path.is_file()

    sess = _make_sample_session("user:bob")
    rec = asyncio.run(svc.create_snapshot(session=sess, diff_summary=None, deltas=[], owner_id="user:bob"))
    assert rec.owner_id == "user:bob"
