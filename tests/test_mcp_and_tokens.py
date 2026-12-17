from __future__ import annotations

import asyncio
import json
from contextlib import asynccontextmanager
from typing import Any

from app.db import ensure_alembic_version_column_width
from app.main import mcp_app
from app.models import Deployment, DeploymentRelease, Project, User, UserApiToken
from app.schemas import DiagnosticDetail
from app.services.auth_service import AuthService
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import select


def _mcp_headers(token: str) -> dict[str, str]:
    return {
        "Authorization": f"Bearer {token}",
        "Accept": "application/json, text/event-stream",
        "Content-Type": "application/json",
    }


def _parse_mcp_payload(response: Any) -> dict[str, Any]:
    ctype = (response.headers.get("content-type") or "").lower()
    if "text/event-stream" in ctype:
        for line in response.text.splitlines():
            trimmed = line.strip()
            if trimmed.startswith("data:"):
                raw = trimmed[5:].strip()
                if raw:
                    return json.loads(raw)
        raise AssertionError(f"Empty SSE response from /mcp: {response.text!r}")
    return response.json()


def _mcp_call(
    client: TestClient,
    *,
    token: str,
    method: str,
    params: dict[str, Any] | None = None,
    req_id: int = 1,
    path: str = "/mcp",
) -> dict[str, Any]:
    resp = client.post(
        path,
        headers=_mcp_headers(token),
        json={
            "jsonrpc": "2.0",
            "id": req_id,
            "method": method,
            "params": params or {},
        },
        follow_redirects=False,
    )
    assert resp.status_code == 200, f"Expected 200 on {path} {method}, got {resp.status_code}: {resp.text}"
    return _parse_mcp_payload(resp)


async def _seed_users_and_projects(app: FastAPI) -> None:
    db = app.state.db
    async with db.session() as db_session:
        async with db_session.begin():
            db_session.add_all(
                [
                    User(
                        id="usr_alice",
                        github_id=1001,
                        username="alice",
                        display_name="Alice",
                    ),
                    User(
                        id="usr_bob",
                        github_id=1002,
                        username="bob",
                        display_name="Bob",
                    ),
                ]
            )
            db_session.add_all(
                [
                    Project(
                        id="proj_alice",
                        user_id="usr_alice",
                        name="alice-app",
                        slug="alice-app",
                        source_type="git",
                        repo_url="https://github.com/alice/app",
                        default_branch="main",
                        workspace_volume_name="branchbox-ws-proj_alice",
                        workspace_status="stopped",
                    ),
                    Project(
                        id="proj_bob",
                        user_id="usr_bob",
                        name="bob-app",
                        slug="bob-app",
                        source_type="git",
                        repo_url="https://github.com/bob/secret-app",
                        default_branch="main",
                        workspace_volume_name="branchbox-ws-proj_bob",
                        workspace_status="stopped",
                    ),
                ]
            )
            db_session.add(
                Deployment(
                    id="dep_alice",
                    project_id="proj_alice",
                    subdomain="alice-app",
                    service_type="web",
                    domain="alice-app.apps.localtest.me",
                    image_ref="branchbox-registry:5000/deploy-proj_alice:v1",
                    status="failed",
                    active_release_id="rel_alice_1",
                    last_error="Type error in page.tsx",
                )
            )
            diag = DiagnosticDetail(
                error_code="TYPESCRIPT_ERROR",
                failing_stage="build",
                category="user_actionable",
                summary="TypeScript build failed at src/app/page.tsx:42",
                suggested_action="Fix the mismatched prop type on line 42.",
                log_tail=["error TS2322: Type 'number' is not assignable to type 'string'."],
                code="TYPESCRIPT_ERROR",
                title="TypeScript compilation error",
                cause="Type 'number' is not assignable to type 'string'.",
                file="src/app/page.tsx",
                line=42,
                fix="Pass a string prop at src/app/page.tsx:42.",
            )
            db_session.add(
                DeploymentRelease(
                    id="rel_alice_1",
                    deployment_id="dep_alice",
                    project_id="proj_alice",
                    version=1,
                    image_ref="branchbox-registry:5000/deploy-proj_alice:v1",
                    status="failed",
                    diagnostic_json=diag.model_dump_json(),
                    error="Type error in page.tsx",
                    branch="main",
                )
            )


def _session_cookies_and_csrf(auth_service: AuthService, user_id: str) -> tuple[dict[str, str], dict[str, str]]:
    cookie_tok, csrf, _ = auth_service.issue_session_cookie_token(
        user_id=user_id,
        role="user",
        scopes=("sessions", "terminal"),
    )
    return {auth_service.cookie_name: cookie_tok}, {"X-CSRF-Token": csrf}


def test_unauthenticated_mcp_requests_are_rejected(client: TestClient) -> None:
    for method in ("get", "post"):
        for path in ("/mcp", "/mcp/"):
            resp = getattr(client, method)(path, follow_redirects=False)
            assert resp.status_code == 401
            assert resp.headers.get("www-authenticate") == "Bearer"


def test_api_token_crud_and_pat_authentication(isolated_app) -> None:
    app, _, _, _, _ = isolated_app
    asyncio.run(_seed_users_and_projects(app))
    auth_service: AuthService = app.state.auth_service

    client = TestClient(app)

    # Ephemeral passcode principal (no row in users table) is rejected cleanly (403, not 500)
    passcode_cookies, passcode_csrf = _session_cookies_and_csrf(auth_service, "user:ephemeral")
    res_ephem = client.post(
        "/api/tokens",
        json={"name": "ephem"},
        cookies=passcode_cookies,
        headers=passcode_csrf,
    )
    assert res_ephem.status_code == 403

    alice_cookies, alice_csrf = _session_cookies_and_csrf(auth_service, "usr_alice")
    bob_cookies, bob_csrf = _session_cookies_and_csrf(auth_service, "usr_bob")

    # Alice creates PAT
    create_res = client.post(
        "/api/tokens",
        json={"name": "Cursor IDE"},
        cookies=alice_cookies,
        headers=alice_csrf,
    )
    assert create_res.status_code == 201
    created = create_res.json()
    raw_pat = created["token"]
    token_id = created["item"]["id"]
    assert raw_pat.startswith("bb_pat_")
    assert len(raw_pat) > 20
    assert created["item"]["name"] == "Cursor IDE"
    assert created["item"]["prefix"].startswith("bb_pat_")
    assert created["item"]["is_revoked"] is False

    # Listing returns masked metadata only, scoped to owner
    list_alice = client.get("/api/tokens", cookies=alice_cookies)
    assert list_alice.status_code == 200
    alice_items = list_alice.json()["items"]
    assert len(alice_items) == 1
    assert "token" not in alice_items[0]
    assert raw_pat not in json.dumps(alice_items)

    list_bob = client.get("/api/tokens", cookies=bob_cookies)
    assert list_bob.status_code == 200
    assert list_bob.json()["items"] == []

    # PAT works as Bearer token on /api/auth/me and updates last_used_at
    me_res = client.get("/api/auth/me", headers={"Authorization": f"Bearer {raw_pat}"})
    assert me_res.status_code == 200
    assert me_res.json()["user_id"] == "usr_alice"
    assert me_res.json()["username"] == "alice"

    async def _check_last_used() -> None:
        async with app.state.db.session() as db_session:
            row = (
                await db_session.execute(select(UserApiToken).where(UserApiToken.id == token_id))
            ).scalar_one()
            assert row.last_used_at is not None

    asyncio.run(_check_last_used())

    # Bob cannot revoke Alice's token
    revoke_forbidden = client.delete(
        f"/api/tokens/{token_id}",
        cookies=bob_cookies,
        headers=bob_csrf,
    )
    assert revoke_forbidden.status_code == 403

    # Alice revokes her token; subsequent Bearer usage fails
    revoke_ok = client.delete(
        f"/api/tokens/{token_id}",
        cookies=alice_cookies,
        headers=alice_csrf,
    )
    assert revoke_ok.status_code == 200
    assert revoke_ok.json()["items"] == []

    me_revoked = client.get("/api/auth/me", headers={"Authorization": f"Bearer {raw_pat}"})
    assert me_revoked.status_code == 401


def test_mcp_streamable_http_auth_user_isolation_and_tools(isolated_app) -> None:
    app, _, _, _, _ = isolated_app
    asyncio.run(_seed_users_and_projects(app))
    auth_service: AuthService = app.state.auth_service

    # Run only mcp_app lifespan (avoid real Redis/Docker lifespan in test env)
    @asynccontextmanager
    async def mcp_only_lifespan(target_app: FastAPI):
        async with mcp_app.lifespan(target_app):
            yield

    orig_lifespan = app.router.lifespan_context
    app.router.lifespan_context = mcp_only_lifespan
    try:
        with TestClient(app) as client:
            alice_cookies, alice_csrf = _session_cookies_and_csrf(auth_service, "usr_alice")
            bob_cookies, bob_csrf = _session_cookies_and_csrf(auth_service, "usr_bob")

            alice_pat = client.post(
                "/api/tokens",
                json={"name": "Alice Agent"},
                cookies=alice_cookies,
                headers=alice_csrf,
            ).json()
            bob_pat = client.post(
                "/api/tokens",
                json={"name": "Bob Agent"},
                cookies=bob_cookies,
                headers=bob_csrf,
            ).json()

            alice_token = alice_pat["token"]
            alice_token_id = alice_pat["item"]["id"]
            bob_token = bob_pat["token"]

            # Cookies alone do NOT authenticate /mcp (requires Bearer PAT or admin key)
            cookie_only_mcp = client.post(
                "/mcp",
                cookies=alice_cookies,
                json={"jsonrpc": "2.0", "id": 1, "method": "tools/list", "params": {}},
                follow_redirects=False,
            )
            assert cookie_only_mcp.status_code == 401

            # Both /mcp and /mcp/ respond 200 with zero 307 redirect
            init_payload = _mcp_call(
                client,
                token=alice_token,
                method="initialize",
                params={
                    "protocolVersion": "2025-03-26",
                    "capabilities": {},
                    "clientInfo": {"name": "pytest", "version": "1.0"},
                },
                path="/mcp",
            )
            assert "result" in init_payload

            tools_payload = _mcp_call(
                client,
                token=alice_token,
                method="tools/list",
                path="/mcp/",
                req_id=2,
            )
            tool_names = {t["name"] for t in tools_payload["result"]["tools"]}
            assert tool_names == {
                "list_projects",
                "create_project",
                "inspect_repo",
                "deploy_project",
                "get_deploy_diagnosis",
                "set_env_vars",
                "get_runtime_logs",
                "rollback_project",
            }

            # Alice sees ONLY proj_alice in list_projects
            alice_projects_payload = _mcp_call(
                client,
                token=alice_token,
                method="tools/call",
                params={"name": "list_projects", "arguments": {}},
                req_id=3,
            )
            assert alice_projects_payload["result"]["isError"] is False
            alice_projects = json.loads(alice_projects_payload["result"]["content"][0]["text"])
            assert [p["id"] for p in alice_projects] == ["proj_alice"]
            assert alice_projects[0]["deployment_status"] == "failed"

            # Alice reads diagnosis for proj_alice cleanly
            diag_payload = _mcp_call(
                client,
                token=alice_token,
                method="tools/call",
                params={"name": "get_deploy_diagnosis", "arguments": {"project_id": "proj_alice"}},
                req_id=4,
            )
            assert diag_payload["result"]["isError"] is False
            diag_res = json.loads(diag_payload["result"]["content"][0]["text"])
            assert diag_res["diagnostic"]["code"] == "TYPESCRIPT_ERROR"
            assert diag_res["diagnostic"]["file"] == "src/app/page.tsx"
            assert diag_res["diagnostic"]["line"] == 42
            assert "Pass a string prop" in diag_res["diagnostic"]["fix"]

            # Alice sets env var on proj_alice (value is not echoed back)
            set_env_payload = _mcp_call(
                client,
                token=alice_token,
                method="tools/call",
                params={
                    "name": "set_env_vars",
                    "arguments": {"project_id": "proj_alice", "env_vars": {"API_SECRET": "super-secret-value"}},
                },
                req_id=5,
            )
            assert set_env_payload["result"]["isError"] is False
            set_env_text = set_env_payload["result"]["content"][0]["text"]
            assert "super-secret-value" not in set_env_text
            set_env_res = json.loads(set_env_text)
            assert set_env_res["secret_keys"] == ["API_SECRET"]

            # Cross-user isolation: Bob CANNOT diagnose or edit Alice's project via MCP
            bob_cross_diag = _mcp_call(
                client,
                token=bob_token,
                method="tools/call",
                params={"name": "get_deploy_diagnosis", "arguments": {"project_id": "proj_alice"}},
                req_id=6,
            )
            assert bob_cross_diag["result"]["isError"] is True

            bob_cross_env = _mcp_call(
                client,
                token=bob_token,
                method="tools/call",
                params={
                    "name": "set_env_vars",
                    "arguments": {"project_id": "proj_alice", "env_vars": {"HACK": "1"}},
                },
                req_id=7,
            )
            assert bob_cross_env["result"]["isError"] is True

            # Revoking Alice's PAT immediately invalidates MCP access
            rev = client.delete(
                f"/api/tokens/{alice_token_id}",
                cookies=alice_cookies,
                headers=alice_csrf,
            )
            assert rev.status_code == 200

            revoked_mcp = client.post(
                "/mcp",
                headers=_mcp_headers(alice_token),
                json={"jsonrpc": "2.0", "id": 8, "method": "tools/list", "params": {}},
                follow_redirects=False,
            )
            assert revoked_mcp.status_code == 401
    finally:
        app.router.lifespan_context = orig_lifespan


def test_ensure_alembic_version_column_width_for_postgres() -> None:
    class _ScalarResult:
        def __init__(self, value: Any) -> None:
            self._value = value

        def scalar_one_or_none(self) -> Any:
            return self._value

    class _FakeDialect:
        def __init__(self, name: str) -> None:
            self.name = name

    class _FakeConn:
        def __init__(self, dialect_name: str, responses: list[Any]) -> None:
            self.dialect = _FakeDialect(dialect_name)
            self._responses = list(responses)
            self.sqls: list[str] = []

        def execute(self, stmt: Any) -> _ScalarResult:
            self.sqls.append(str(stmt))
            val = self._responses.pop(0) if self._responses else None
            return _ScalarResult(val)

    # SQLite does nothing
    sqlite_conn = _FakeConn("sqlite", [])
    ensure_alembic_version_column_width(sqlite_conn)  # type: ignore[arg-type]
    assert sqlite_conn.sqls == []

    # Fresh Postgres DB creates alembic_version with VARCHAR(128)
    fresh_pg = _FakeConn("postgresql", [None])
    ensure_alembic_version_column_width(fresh_pg)  # type: ignore[arg-type]
    assert any("CREATE TABLE alembic_version" in s and "VARCHAR(128)" in s for s in fresh_pg.sqls)

    # Existing Postgres DB with VARCHAR(32) widens to VARCHAR(128)
    narrow_pg = _FakeConn("postgresql", [1, 32])
    ensure_alembic_version_column_width(narrow_pg)  # type: ignore[arg-type]
    assert any("ALTER TABLE alembic_version ALTER COLUMN version_num TYPE VARCHAR(128)" in s for s in narrow_pg.sqls)

    # Already-widened Postgres DB skips ALTER
    wide_pg = _FakeConn("postgresql", [1, 128])
    ensure_alembic_version_column_width(wide_pg)  # type: ignore[arg-type]
    assert not any("ALTER TABLE" in s for s in wide_pg.sqls)
