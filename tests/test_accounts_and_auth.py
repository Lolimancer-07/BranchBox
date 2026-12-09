from __future__ import annotations

import asyncio
import os
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

import httpx
import pytest
from app.config import Settings
from app.db import DatabaseManager, normalize_async_database_url
from app.models import OAuthToken, Project, ProjectSecret, User
from app.services.crypto_service import (
    CryptoConfigurationError,
    CryptoDecryptionError,
    CryptoService,
    normalize_fernet_key,
)
from app.services.github_auth import GitHubTokenExpiredError, sanitize_post_login_redirect
from cryptography.fernet import Fernet
from fastapi.testclient import TestClient
from sqlalchemy import inspect, select
from sqlalchemy.exc import IntegrityError


def test_crypto_service_fernet_hex_and_prod_validation() -> None:
    fernet_key = Fernet.generate_key().decode("ascii")
    hex_key = os.urandom(32).hex()

    for key in (fernet_key, hex_key):
        svc = CryptoService(encryption_key=key, require_explicit_key=True)
        svc.validate_prod_configuration()
        ciphertext = svc.encrypt("ghu_super_secret_token")
        assert "ghu_super_secret_token" not in ciphertext
        assert svc.decrypt(ciphertext) == "ghu_super_secret_token"

        other = CryptoService(encryption_key=Fernet.generate_key().decode("ascii"))
        with pytest.raises(CryptoDecryptionError):
            other.decrypt(ciphertext)

        tampered = ciphertext[:-2] + ("AA" if not ciphertext.endswith("AA") else "BB")
        with pytest.raises(CryptoDecryptionError):
            svc.decrypt(tampered)

    with pytest.raises(CryptoConfigurationError):
        normalize_fernet_key("not-a-valid-key")
    with pytest.raises(CryptoConfigurationError):
        normalize_fernet_key("CHANGE_ME_GENERATE_WITH_OPENSSL_RAND_HEX_32")

    missing_prod = CryptoService(encryption_key="", require_explicit_key=True)
    with pytest.raises(CryptoConfigurationError):
        missing_prod.validate_prod_configuration()

    with pytest.raises(ValueError, match="BRANCHBOX_ENCRYPTION_KEY"):
        Settings(
            PUBLIC_SCHEME="https",
            BASE_DOMAIN="branchbox.dev",
            ALLOW_INSECURE_LOCAL=False,
            AUTH_SECRET="valid-secret-value-for-prod-123456",
            GITHUB_CLIENT_ID="iv1.test",
            GITHUB_CLIENT_SECRET="secret",
            BRANCHBOX_ENCRYPTION_KEY="",
        )


def test_normalize_database_url_schemes() -> None:
    assert (
        normalize_async_database_url("postgres://u:p@db:5432/branchbox")
        == "postgresql+asyncpg://u:p@db:5432/branchbox"
    )
    assert (
        normalize_async_database_url("postgresql://u:p@db:5432/branchbox")
        == "postgresql+asyncpg://u:p@db:5432/branchbox"
    )
    assert (
        normalize_async_database_url("sqlite:///tmp/test.db")
        == "sqlite+aiosqlite:///tmp/test.db"
    )


async def test_alembic_schema_constraints_and_cascades(tmp_path: Path) -> None:
    db_path = tmp_path / "track2_schema.db"
    db = DatabaseManager(f"sqlite+aiosqlite:///{db_path}")
    await db.init_db()
    await db.ping()

    async with db.engine.connect() as conn:
        table_names = set(
            await conn.run_sync(lambda sync_conn: inspect(sync_conn).get_table_names())
        )
    assert {
        "alembic_version",
        "users",
        "oauth_tokens",
        "projects",
        "project_secrets",
        "deployments",
    }.issubset(table_names)

    now = datetime.now(UTC)
    async with db.session() as s:
        async with s.begin():
            s.add(
                User(
                    id="usr_schema_1",
                    github_id=1001,
                    username="alice",
                    email="alice@example.com",
                    created_at=now,
                    updated_at=now,
                )
            )
            s.add(
                Project(
                    id="proj_1",
                    user_id="usr_schema_1",
                    name="demo-app",
                    slug="demo-app-1",
                    source_type="git",
                    repo_url="https://github.com/octocat/Hello-World",
                    default_branch="main",
                    workspace_volume_name="branchbox-ws-proj_1",
                    workspace_status="stopped",
                    last_active_at=now,
                    settings_json="{}",
                    created_at=now,
                )
            )
            s.add(
                ProjectSecret(
                    id="sec_1",
                    project_id="proj_1",
                    key="API_KEY",
                    value_enc="encrypted_val",
                    updated_at=now,
                )
            )

    with pytest.raises(IntegrityError):
        async with db.session() as s:
            async with s.begin():
                s.add(
                    ProjectSecret(
                        id="sec_2",
                        project_id="proj_1",
                        key="API_KEY",
                        value_enc="duplicate_key",
                        updated_at=now,
                    )
                )

    async with db.session() as s:
        async with s.begin():
            user = (await s.execute(select(User).where(User.id == "usr_schema_1"))).scalar_one()
            await s.delete(user)

    async with db.session() as s:
        remaining_projects = (await s.execute(select(Project))).scalars().all()
        remaining_secrets = (await s.execute(select(ProjectSecret))).scalars().all()
        assert remaining_projects == []
        assert remaining_secrets == []

    await db.close()


def test_github_oauth_csrf_callback_upsert_profile_and_admin_compat(
    isolated_app: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app, test_settings, *_ = isolated_app
    tc = TestClient(app)

    # Unconfigured OAuth reports disabled and fails closed with 503
    assert tc.get("/api/auth/config").json()["github_oauth_enabled"] is False
    assert tc.get("/api/auth/github/login", follow_redirects=False).status_code == 503

    # Configure GitHub App credentials + mock transport
    monkeypatch.setattr(test_settings, "github_app_id", "12345")
    monkeypatch.setattr(test_settings, "github_client_id", "Iv1.testclientid")
    monkeypatch.setattr(test_settings, "github_client_secret", "test_client_secret")
    assert tc.get("/api/auth/config").json()["github_oauth_enabled"] is True

    mock_profile: dict[str, Any] = {
        "id": 987654,
        "login": "octo-dev",
        "name": "Octo Developer",
        "avatar_url": "https://avatars.githubusercontent.com/u/987654",
        "email": None,
    }
    mock_tokens: dict[str, Any] = {
        "access_token": "ghu_initial_access_token",
        "expires_in": 28800,
        "refresh_token": "ghr_initial_refresh_token",
        "refresh_token_expires_in": 15811200,
        "token_type": "bearer",
    }

    captured_exchange_forms: list[dict[str, list[str]]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/access_token"):
            captured_exchange_forms.append(parse_qs(request.content.decode("utf-8")))
            return httpx.Response(200, json=mock_tokens)
        if request.url.path.endswith("/user"):
            return httpx.Response(200, json=mock_profile)
        if request.url.path.endswith("/user/emails"):
            return httpx.Response(
                200,
                json=[
                    {"email": "secondary@example.com", "primary": False, "verified": True},
                    {"email": "octo@verified.dev", "primary": True, "verified": True},
                ],
            )
        return httpx.Response(404, json={"message": "Not Found"})

    app.state.github_auth._http_client_factory = lambda: httpx.AsyncClient(
        transport=httpx.MockTransport(handler)
    )

    # Open redirect attempts sanitize back to "/"
    assert sanitize_post_login_redirect("https://evil.example/steal") == "/"
    assert sanitize_post_login_redirect("//evil.example/steal") == "/"
    assert sanitize_post_login_redirect("/dashboard?tab=projects") == "/dashboard?tab=projects"

    login_resp = tc.get("/api/auth/github/login?next=/dashboard", follow_redirects=False)
    assert login_resp.status_code == 302
    auth_location = urlparse(login_resp.headers["location"])
    auth_qs = parse_qs(auth_location.query)
    assert auth_qs["client_id"] == ["Iv1.testclientid"]
    assert auth_qs["redirect_uri"] == ["http://branchbox.localtest.me/api/auth/github/callback"]
    state = auth_qs["state"][0]
    assert "branchbox_oauth_state" in login_resp.cookies

    # CSRF defense: wrong or missing state fails closed
    bad_state_resp = tc.get(
        "/api/auth/github/callback?code=code1&state=forged_state",
        follow_redirects=False,
    )
    assert bad_state_resp.status_code == 403

    # Declined OAuth fails cleanly
    denied_resp = tc.get(
        "/api/auth/github/callback?error=access_denied&error_description=User+denied",
        follow_redirects=False,
    )
    assert denied_resp.status_code == 400

    # Valid callback exchanges code, creates user + encrypted tokens, sets session cookie
    cb_resp = tc.get(
        f"/api/auth/github/callback?code=valid_code_1&state={state}",
        follow_redirects=False,
    )
    assert cb_resp.status_code == 302
    assert cb_resp.headers["location"] == "/dashboard"
    assert "branchbox_auth" in cb_resp.cookies
    assert captured_exchange_forms[-1]["redirect_uri"] == [
        "http://branchbox.localtest.me/api/auth/github/callback"
    ]

    # Production domain base URL derives HTTPS callback URI automatically
    prod_settings = Settings(
        PUBLIC_SCHEME="https",
        BASE_DOMAIN="branchbox.rocks",
        BRANCHBOX_DOMAIN="branchbox.rocks",
        ALLOW_INSECURE_LOCAL=False,
        AUTH_SECRET="valid-secret-value-for-prod-123456",
    )
    assert (
        prod_settings.effective_github_oauth_redirect_uri
        == "https://branchbox.rocks/api/auth/github/callback"
    )

    # Replaying the exact same single-use state fails
    replay_resp = tc.get(
        f"/api/auth/github/callback?code=valid_code_1&state={state}",
        follow_redirects=False,
    )
    assert replay_resp.status_code in (400, 403)

    # /api/auth/me returns enriched GitHub user identity
    me_resp = tc.get("/api/auth/me")
    assert me_resp.status_code == 200
    me = me_resp.json()
    assert me["authenticated"] is True
    assert me["user_id"].startswith("usr_")
    assert me["username"] == "octo-dev"
    assert me["display_name"] == "Octo Developer"
    assert me["email"] == "octo@verified.dev"
    assert me["auth_provider"] == "github"

    # Verify stored tokens are encrypted at rest (no plaintext leak in DB)
    async def _inspect_db() -> tuple[int, str, str | None]:
        async with app.state.db.session() as s:
            users = (await s.execute(select(User))).scalars().all()
            tok = (
                await s.execute(select(OAuthToken).where(OAuthToken.user_id == me["user_id"]))
            ).scalar_one()
            return len(users), tok.access_token_enc, tok.refresh_token_enc

    user_count, access_enc, refresh_enc = asyncio.run(_inspect_db())
    assert user_count == 1
    assert "ghu_initial_access_token" not in access_enc
    assert refresh_enc and "ghr_initial_refresh_token" not in refresh_enc
    assert app.state.crypto_service.decrypt(access_enc) == "ghu_initial_access_token"
    assert app.state.crypto_service.decrypt(refresh_enc) == "ghr_initial_refresh_token"

    # Re-login with same github_id upserts instead of duplicating user row
    mock_profile["name"] = "Octo Updated"
    mock_tokens["access_token"] = "ghu_relogin_access"
    mock_tokens["refresh_token"] = "ghr_relogin_refresh"
    relogin = tc.get("/api/auth/github/login", follow_redirects=False)
    relogin_state = parse_qs(urlparse(relogin.headers["location"]).query)["state"][0]
    re_cb = tc.get(
        f"/api/auth/github/callback?code=code2&state={relogin_state}",
        follow_redirects=False,
    )
    assert re_cb.status_code == 302
    assert re_cb.headers["location"] == "/"

    async def _count_users() -> tuple[int, str | None]:
        async with app.state.db.session() as s:
            users = (await s.execute(select(User))).scalars().all()
            return len(users), users[0].display_name

    user_count_after, updated_name = asyncio.run(_count_users())
    assert user_count_after == 1
    assert updated_name == "Octo Updated"

    # Logout revokes session token
    csrf_token = tc.get("/api/auth/me").json()["csrf_token"]
    logout_resp = tc.post(
        "/api/auth/logout",
        headers={"X-CSRF-Token": csrf_token, "Origin": "http://localhost:3002"},
    )
    assert logout_resp.status_code == 200
    assert TestClient(app).get("/api/auth/me").status_code == 401
    assert tc.get("/api/auth/me").status_code == 401

    # ADMIN_BYPASS_TOKEN continues working seamlessly (scripts/verify-prod.sh compat)
    admin_me = TestClient(app).get(
        "/api/auth/me",
        headers={"X-BranchBox-Admin-Key": "admin-bypass-456"},
    )
    assert admin_me.status_code == 200
    assert admin_me.json()["user_id"] == "admin"
    assert admin_me.json()["role"] == "admin"
    assert admin_me.json()["auth_provider"] == "admin_key"


async def test_concurrent_github_token_refresh_rotation_is_atomic(
    isolated_app: Any,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    app, test_settings, *_ = isolated_app
    monkeypatch.setattr(test_settings, "github_app_id", "12345")
    monkeypatch.setattr(test_settings, "github_client_id", "Iv1.testclientid")
    monkeypatch.setattr(test_settings, "github_client_secret", "test_client_secret")

    github_auth = app.state.github_auth
    db = app.state.db
    crypto = app.state.crypto_service

    now = datetime.now(UTC)
    user_id = "usr_refresh_test"
    async with db.session() as s:
        async with s.begin():
            s.add(
                User(
                    id=user_id,
                    github_id=424242,
                    username="concurrent-user",
                    created_at=now,
                    updated_at=now,
                )
            )
            s.add(
                OAuthToken(
                    user_id=user_id,
                    provider="github",
                    access_token_enc=crypto.encrypt("ghu_expired_1"),
                    refresh_token_enc=crypto.encrypt("ghr_single_use_1"),
                    expires_at=now - timedelta(minutes=5),
                    refresh_expires_at=now + timedelta(days=30),
                    updated_at=now,
                )
            )

    refresh_calls: list[dict[str, str]] = []
    current_valid_refresh = "ghr_single_use_1"

    def refresh_handler(request: httpx.Request) -> httpx.Response:
        nonlocal current_valid_refresh
        body = parse_qs(request.content.decode("utf-8"))
        supplied_rt = body.get("refresh_token", [""])[0]
        refresh_calls.append({"refresh_token": supplied_rt})
        if supplied_rt != current_valid_refresh:
            return httpx.Response(200, json={"error": "bad_refresh_token"})
        if len(refresh_calls) == 1:
            current_valid_refresh = "ghr_rotated_2"
            return httpx.Response(
                200,
                json={
                    "access_token": "ghu_fresh_2",
                    "expires_in": 28800,
                    "refresh_token": "ghr_rotated_2",
                    "refresh_token_expires_in": 15811200,
                },
            )
        current_valid_refresh = "ghr_rotated_3"
        return httpx.Response(
            200,
            json={
                "access_token": "ghu_fresh_3",
                "expires_in": 28800,
                "refresh_token": "ghr_rotated_3",
                "refresh_token_expires_in": 15811200,
            },
        )

    github_auth._http_client_factory = lambda: httpx.AsyncClient(
        transport=httpx.MockTransport(refresh_handler)
    )

    # 5 concurrent callers hit an expired token -> GitHub refresh MUST run once!
    tokens = await asyncio.gather(
        *[github_auth.get_valid_github_token(user_id) for _ in range(5)]
    )
    assert tokens == ["ghu_fresh_2"] * 5
    assert len(refresh_calls) == 1
    assert refresh_calls[0]["refresh_token"] == "ghr_single_use_1"

    # Subsequent read while fresh uses DB cache and makes 0 HTTP calls
    cached = await github_auth.get_valid_github_token(user_id)
    assert cached == "ghu_fresh_2"
    assert len(refresh_calls) == 1

    # Simulate expiry of ghu_fresh_2 -> next refresh uses rotated ghr_rotated_2
    async with db.session() as s:
        async with s.begin():
            tok_row = (
                await s.execute(select(OAuthToken).where(OAuthToken.user_id == user_id))
            ).scalar_one()
            assert crypto.decrypt(tok_row.refresh_token_enc or "") == "ghr_rotated_2"
            tok_row.expires_at = datetime.now(UTC) - timedelta(seconds=10)

    next_tok = await github_auth.get_valid_github_token(user_id)
    assert next_tok == "ghu_fresh_3"
    assert len(refresh_calls) == 2
    assert refresh_calls[1]["refresh_token"] == "ghr_rotated_2"

    # Expired refresh token fails closed with GitHubTokenExpiredError
    async with db.session() as s:
        async with s.begin():
            tok_row = (
                await s.execute(select(OAuthToken).where(OAuthToken.user_id == user_id))
            ).scalar_one()
            tok_row.expires_at = datetime.now(UTC) - timedelta(minutes=1)
            tok_row.refresh_expires_at = datetime.now(UTC) - timedelta(seconds=1)

    with pytest.raises(GitHubTokenExpiredError):
        await github_auth.get_valid_github_token(user_id)
