from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import json
import logging
import secrets
import time
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import urlencode
from weakref import WeakValueDictionary

import httpx
from fastapi import Response
from redis.asyncio import Redis
from sqlalchemy import select

from app.config import Settings
from app.db import DatabaseManager
from app.models import OAuthToken, User, ensure_utc, utcnow
from app.services.crypto_service import CryptoService

logger = logging.getLogger("branchbox.github_auth")

OAUTH_STATE_COOKIE_NAME_PROD = "__Host-branchbox_oauth_state"
OAUTH_STATE_COOKIE_NAME_DEV = "branchbox_oauth_state"
OAUTH_STATE_REDIS_PREFIX = "branchbox:oauth:state:"
OAUTH_STATE_TTL_SECONDS = 600
TOKEN_REFRESH_SKEW_SECONDS = 120


def _b64u_encode(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _b64u_decode(data: str) -> bytes:
    pad = "=" * ((4 - len(data) % 4) % 4)
    return base64.urlsafe_b64decode((data + pad).encode("ascii"))


def sanitize_post_login_redirect(raw_next: str | None, *, default: str = "/") -> str:
    """Allow only safe relative same-origin paths after login (blocks open redirects)."""
    fallback = default if (default and default.startswith("/") and not default.startswith("//")) else "/"
    candidate = (raw_next or "").strip()
    if not candidate:
        return fallback
    if not candidate.startswith("/") or candidate.startswith("//") or "\\" in candidate:
        return fallback
    if any(ord(ch) < 32 or ord(ch) == 127 for ch in candidate):
        return fallback
    return candidate


class GitHubAuthError(RuntimeError):
    """Typed HTTP-mappable error for GitHub OAuth & token lifecycle."""

    def __init__(self, status_code: int, detail: str) -> None:
        super().__init__(detail)
        self.status_code = status_code
        self.detail = detail


class GitHubOAuthConfigError(GitHubAuthError):
    def __init__(self, detail: str = "GitHub OAuth is not configured on this server.") -> None:
        super().__init__(503, detail)


class GitHubOAuthStateError(GitHubAuthError):
    pass


class GitHubTokenExpiredError(GitHubAuthError):
    pass


class GitHubAuthService:
    """GitHub App OAuth login, encrypted token persistence, and atomic refresh rotation."""

    def __init__(
        self,
        *,
        settings: Settings,
        db: DatabaseManager,
        crypto: CryptoService,
        redis_client: Redis | None = None,
        http_client_factory: Callable[[], httpx.AsyncClient] | None = None,
    ) -> None:
        self.settings = settings
        self.db = db
        self.crypto = crypto
        self.redis = redis_client
        self._http_client_factory = http_client_factory or self._default_http_client
        self._refresh_locks: WeakValueDictionary[str, asyncio.Lock] = WeakValueDictionary()

    @staticmethod
    def _default_http_client() -> httpx.AsyncClient:
        return httpx.AsyncClient(
            timeout=httpx.Timeout(15.0, connect=5.0),
            follow_redirects=False,
        )

    @property
    def state_cookie_name(self) -> str:
        return (
            OAUTH_STATE_COOKIE_NAME_PROD
            if self.settings.public_scheme == "https"
            else OAUTH_STATE_COOKIE_NAME_DEV
        )

    def _get_user_lock(self, user_id: str) -> asyncio.Lock:
        lock = self._refresh_locks.get(user_id)
        if lock is None:
            lock = asyncio.Lock()
            self._refresh_locks[user_id] = lock
        return lock

    def _sign_state_payload(self, payload: dict[str, Any]) -> str:
        secret_bytes = self.settings.effective_auth_secret.encode("utf-8")
        encoded = _b64u_encode(
            json.dumps(payload, separators=(",", ":"), sort_keys=True).encode("utf-8")
        )
        sig = hmac.new(secret_bytes, encoded.encode("ascii"), hashlib.sha256).digest()
        return f"v1.{encoded}.{_b64u_encode(sig)}"

    def _verify_state_payload(self, token: str | None) -> dict[str, Any] | None:
        if not token or not isinstance(token, str):
            return None
        parts = token.split(".")
        if len(parts) != 3 or parts[0] != "v1":
            return None
        _, encoded, sig_b64 = parts
        secret_bytes = self.settings.effective_auth_secret.encode("utf-8")
        expected_sig = hmac.new(secret_bytes, encoded.encode("ascii"), hashlib.sha256).digest()
        try:
            actual_sig = _b64u_decode(sig_b64)
            if not hmac.compare_digest(actual_sig, expected_sig):
                return None
            payload = json.loads(_b64u_decode(encoded).decode("utf-8"))
        except Exception:
            return None
        if not isinstance(payload, dict):
            return None
        if int(payload.get("exp") or 0) <= int(time.time()):
            return None
        return payload

    def set_state_cookie(self, response: Response, signed_cookie: str) -> None:
        response.set_cookie(
            key=self.state_cookie_name,
            value=signed_cookie,
            max_age=OAUTH_STATE_TTL_SECONDS,
            httponly=True,
            secure=(self.settings.public_scheme == "https"),
            samesite="lax",
            path="/",
        )

    def clear_state_cookie(self, response: Response) -> None:
        response.delete_cookie(
            key=self.state_cookie_name,
            httponly=True,
            secure=(self.settings.public_scheme == "https"),
            samesite="lax",
            path="/",
        )

    def _require_oauth_configured(self) -> tuple[str, str]:
        client_id = self.settings.github_client_id.strip()
        client_secret = self.settings.github_client_secret.strip()
        if not client_id or not client_secret:
            raise GitHubOAuthConfigError()
        return client_id, client_secret

    async def start_login(
        self,
        *,
        next_path: str | None = None,
        redirect_uri: str | None = None,
    ) -> tuple[str, str, str]:
        client_id, _ = self._require_oauth_configured()
        safe_next = sanitize_post_login_redirect(
            next_path,
            default=self.settings.github_oauth_post_login_redirect,
        )
        state = secrets.token_urlsafe(32)
        exp = int(time.time()) + OAUTH_STATE_TTL_SECONDS

        eff_redirect_uri = (redirect_uri or "").strip() or self.settings.effective_github_oauth_redirect_uri
        if self.redis is not None:
            await self.redis.set(
                f"{OAUTH_STATE_REDIS_PREFIX}{state}",
                json.dumps({"next": safe_next, "exp": exp, "redirect_uri": eff_redirect_uri}),
                ex=OAUTH_STATE_TTL_SECONDS,
            )

        signed_cookie = self._sign_state_payload(
            {"state": state, "next": safe_next, "exp": exp, "redirect_uri": eff_redirect_uri}
        )
        params: dict[str, str] = {
            "client_id": client_id,
            "redirect_uri": eff_redirect_uri,
            "state": state,
        }
        if not self.settings.github_app_id.strip():
            # Classic GitHub OAuth Apps require explicit scope; GitHub Apps ignore scope.
            params["scope"] = "read:user user:email"
        authorize_url = f"{self.settings.github_oauth_base_url.rstrip('/')}/authorize?{urlencode(params)}"
        return authorize_url, signed_cookie, safe_next

    async def _verify_and_consume_state(
        self,
        *,
        state: str | None,
        state_cookie_value: str | None,
    ) -> tuple[str, str]:
        clean_state = (state or "").strip()
        if not clean_state:
            raise GitHubOAuthStateError(400, "Missing OAuth state parameter.")

        cookie_payload = self._verify_state_payload(state_cookie_value)
        if cookie_payload is None:
            raise GitHubOAuthStateError(403, "OAuth state cookie missing or invalid.")

        cookie_state = str(cookie_payload.get("state") or "")
        if not cookie_state or not hmac.compare_digest(cookie_state, clean_state):
            raise GitHubOAuthStateError(403, "OAuth state mismatch.")

        if self.redis is not None:
            redis_key = f"{OAUTH_STATE_REDIS_PREFIX}{clean_state}"
            deleted = await self.redis.delete(redis_key)
            if deleted != 1:
                raise GitHubOAuthStateError(400, "OAuth state expired or already used.")

        safe_next = sanitize_post_login_redirect(
            str(cookie_payload.get("next") or ""),
            default=self.settings.github_oauth_post_login_redirect,
        )
        state_redirect_uri = str(cookie_payload.get("redirect_uri") or "").strip()
        return safe_next, state_redirect_uri

    @staticmethod
    def _compute_expiry(expires_in: Any) -> datetime | None:
        if expires_in is None or expires_in == "":
            return None
        try:
            seconds = int(expires_in)
        except (TypeError, ValueError):
            return None
        if seconds <= 0:
            return utcnow()
        return utcnow() + timedelta(seconds=seconds)

    async def _exchange_code(
        self,
        *,
        client: httpx.AsyncClient,
        client_id: str,
        client_secret: str,
        code: str,
        redirect_uri: str,
    ) -> dict[str, Any]:
        token_url = f"{self.settings.github_oauth_base_url.rstrip('/')}/access_token"
        resp = await client.post(
            token_url,
            data={
                "client_id": client_id,
                "client_secret": client_secret,
                "code": code,
                "redirect_uri": redirect_uri,
            },
            headers={"Accept": "application/json"},
        )
        if resp.status_code >= 400:
            raise GitHubAuthError(502, f"GitHub token exchange failed ({resp.status_code}).")
        data = resp.json()
        if not isinstance(data, dict) or data.get("error"):
            err_msg = data.get("error_description") or data.get("error") or "Invalid OAuth code"
            raise GitHubAuthError(401, f"GitHub OAuth error: {err_msg}")
        if not data.get("access_token"):
            raise GitHubAuthError(502, "GitHub token exchange omitted access_token.")
        return data

    async def _fetch_github_profile(
        self,
        *,
        client: httpx.AsyncClient,
        access_token: str,
    ) -> dict[str, Any]:
        api_base = self.settings.github_api_base_url.rstrip("/")
        headers = {
            "Authorization": f"Bearer {access_token}",
            "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28",
        }
        user_resp = await client.get(f"{api_base}/user", headers=headers)
        if user_resp.status_code != 200:
            raise GitHubAuthError(502, f"Failed to fetch GitHub user profile ({user_resp.status_code}).")
        profile = user_resp.json()
        if not isinstance(profile, dict) or profile.get("id") is None or not profile.get("login"):
            raise GitHubAuthError(502, "GitHub user profile payload missing id or login.")

        raw_profile_email = str(profile["email"]).strip() if profile.get("email") else None
        email: str | None = raw_profile_email
        public_email: str | None = (
            raw_profile_email
            if raw_profile_email and not raw_profile_email.lower().endswith("@users.noreply.github.com")
            else None
        )
        try:
            emails_resp = await client.get(f"{api_base}/user/emails", headers=headers)
            if emails_resp.status_code == 200:
                emails = emails_resp.json()
                if isinstance(emails, list):
                    if not email:
                        primary_verified = next(
                            (
                                e.get("email")
                                for e in emails
                                if isinstance(e, dict) and e.get("primary") and e.get("verified") and e.get("email")
                            ),
                            None,
                        )
                        any_verified = next(
                            (
                                e.get("email")
                                for e in emails
                                if isinstance(e, dict) and e.get("verified") and e.get("email")
                            ),
                            None,
                        )
                        email = primary_verified or any_verified

                    verified_public = [
                        str(e.get("email")).strip()
                        for e in emails
                        if isinstance(e, dict)
                        and e.get("verified")
                        and str(e.get("visibility") or "").lower() == "public"
                        and e.get("email")
                        and not str(e.get("email")).strip().lower().endswith("@users.noreply.github.com")
                    ]
                    if public_email:
                        matching = next(
                            (
                                e
                                for e in emails
                                if isinstance(e, dict)
                                and str(e.get("email") or "").strip().lower() == public_email.lower()
                            ),
                            None,
                        )
                        if matching is not None and (
                            not matching.get("verified")
                            or str(matching.get("visibility") or "").lower() == "private"
                        ):
                            public_email = None
                    elif verified_public:
                        public_email = verified_public[0]
        except Exception as exc:
            logger.debug("Optional /user/emails fetch failed cleanly: %s", exc)

        return {
            "github_id": int(profile["id"]),
            "username": str(profile["login"]),
            "display_name": str(profile["name"]) if profile.get("name") else None,
            "avatar_url": str(profile["avatar_url"]) if profile.get("avatar_url") else None,
            "email": str(email) if email else None,
            "public_email": public_email,
        }

    async def complete_callback(
        self,
        *,
        code: str | None,
        state: str | None,
        error: str | None = None,
        error_description: str | None = None,
        state_cookie_value: str | None = None,
        redirect_uri: str | None = None,
    ) -> tuple[User, str]:
        client_id, client_secret = self._require_oauth_configured()
        if error:
            raise GitHubOAuthStateError(400, f"GitHub authorization error: {error_description or error}")
        clean_code = (code or "").strip()
        if not clean_code:
            raise GitHubOAuthStateError(400, "Missing OAuth authorization code.")

        safe_next, state_redirect_uri = await self._verify_and_consume_state(
            state=state,
            state_cookie_value=state_cookie_value,
        )
        eff_redirect_uri = (
            (redirect_uri or "").strip()
            or state_redirect_uri
            or self.settings.effective_github_oauth_redirect_uri
        )

        async with self._http_client_factory() as client:
            token_data = await self._exchange_code(
                client=client,
                client_id=client_id,
                client_secret=client_secret,
                code=clean_code,
                redirect_uri=eff_redirect_uri,
            )
            access_token = str(token_data["access_token"])
            refresh_token = str(token_data["refresh_token"]) if token_data.get("refresh_token") else None
            expires_at = self._compute_expiry(token_data.get("expires_in"))
            refresh_expires_at = self._compute_expiry(token_data.get("refresh_token_expires_in"))
            profile = await self._fetch_github_profile(client=client, access_token=access_token)

        access_token_enc = self.crypto.encrypt(access_token)
        refresh_token_enc = self.crypto.encrypt(refresh_token) if refresh_token else None
        now = utcnow()

        async with self.db.session() as db_session:
            async with db_session.begin():
                stmt = select(User).where(User.github_id == profile["github_id"]).with_for_update()
                user = (await db_session.execute(stmt)).scalar_one_or_none()
                if user is None:
                    user = User(
                        id=f"usr_{secrets.token_hex(12)}",
                        github_id=profile["github_id"],
                        username=profile["username"],
                        email=profile["email"],
                        public_email=profile["public_email"],
                        prefer_public_git_email=False,
                        display_name=profile["display_name"],
                        avatar_url=profile["avatar_url"],
                        created_at=now,
                        updated_at=now,
                    )
                    db_session.add(user)
                    await db_session.flush()
                else:
                    user.username = profile["username"]
                    user.email = profile["email"]
                    user.public_email = profile["public_email"]
                    if not profile["public_email"]:
                        user.prefer_public_git_email = False
                    user.display_name = profile["display_name"]
                    user.avatar_url = profile["avatar_url"]
                    user.updated_at = now

                tok_stmt = (
                    select(OAuthToken)
                    .where(OAuthToken.user_id == user.id, OAuthToken.provider == "github")
                    .with_for_update()
                )
                tok_row = (await db_session.execute(tok_stmt)).scalar_one_or_none()
                if tok_row is None:
                    tok_row = OAuthToken(
                        user_id=user.id,
                        provider="github",
                        access_token_enc=access_token_enc,
                        refresh_token_enc=refresh_token_enc,
                        expires_at=expires_at,
                        refresh_expires_at=refresh_expires_at,
                        updated_at=now,
                    )
                    db_session.add(tok_row)
                else:
                    tok_row.access_token_enc = access_token_enc
                    tok_row.refresh_token_enc = refresh_token_enc
                    tok_row.expires_at = expires_at
                    tok_row.refresh_expires_at = refresh_expires_at
                    tok_row.updated_at = now

        return user, safe_next

    async def get_user_profile(self, user_id: str) -> User | None:
        if not user_id:
            return None
        async with self.db.session() as db_session:
            stmt = select(User).where(User.id == user_id)
            return (await db_session.execute(stmt)).scalar_one_or_none()

    async def get_valid_github_token(self, user_id: str, *, rejected_token: str | None = None) -> str:
        """Return a valid GitHub access token, refreshing & rotating atomically if near expiry."""
        lock = self._get_user_lock(user_id)
        async with lock:
            async with self.db.session() as db_session:
                async with db_session.begin():
                    stmt = (
                        select(OAuthToken)
                        .where(OAuthToken.user_id == user_id, OAuthToken.provider == "github")
                        .with_for_update()
                    )
                    tok_row = (await db_session.execute(stmt)).scalar_one_or_none()
                    if tok_row is None:
                        raise GitHubTokenExpiredError(401, "No GitHub OAuth token found for account.")

                    now = datetime.now(UTC)
                    expires_at = ensure_utc(tok_row.expires_at)
                    current_access_token = self.crypto.decrypt(tok_row.access_token_enc)
                    # A concurrent request may already have rotated the rejected token.
                    needs_forced_refresh = rejected_token is not None and hmac.compare_digest(
                        current_access_token, rejected_token
                    )
                    if not needs_forced_refresh and (
                        expires_at is None or expires_at > now + timedelta(seconds=TOKEN_REFRESH_SKEW_SECONDS)
                    ):
                        return current_access_token

                    if not tok_row.refresh_token_enc:
                        raise GitHubTokenExpiredError(
                            401,
                            "GitHub access token expired and no refresh token is available; please sign in again.",
                        )

                    refresh_expires_at = ensure_utc(tok_row.refresh_expires_at)
                    if refresh_expires_at is not None and refresh_expires_at <= now:
                        raise GitHubTokenExpiredError(
                            401,
                            "GitHub refresh token expired; please sign in again.",
                        )

                    client_id, client_secret = self._require_oauth_configured()
                    current_refresh_token = self.crypto.decrypt(tok_row.refresh_token_enc)
                    token_url = f"{self.settings.github_oauth_base_url.rstrip('/')}/access_token"
                    async with self._http_client_factory() as client:
                        resp = await client.post(
                            token_url,
                            data={
                                "client_id": client_id,
                                "client_secret": client_secret,
                                "grant_type": "refresh_token",
                                "refresh_token": current_refresh_token,
                            },
                            headers={"Accept": "application/json"},
                        )

                    if resp.status_code >= 400:
                        raise GitHubTokenExpiredError(
                            401,
                            f"GitHub token refresh failed ({resp.status_code}); please sign in again.",
                        )
                    payload = resp.json()
                    if not isinstance(payload, dict) or payload.get("error") or not payload.get("access_token"):
                        err = payload.get("error_description") or payload.get("error") if isinstance(payload, dict) else "invalid_response"
                        raise GitHubTokenExpiredError(
                            401,
                            f"GitHub token refresh rejected ({err}); please sign in again.",
                        )

                    new_access_token = str(payload["access_token"])
                    new_refresh_token = (
                        str(payload["refresh_token"])
                        if payload.get("refresh_token")
                        else current_refresh_token
                    )
                    new_expires_at = self._compute_expiry(payload.get("expires_in"))
                    new_refresh_expires_at = (
                        self._compute_expiry(payload.get("refresh_token_expires_in"))
                        if payload.get("refresh_token_expires_in") is not None
                        else refresh_expires_at
                    )

                    tok_row.access_token_enc = self.crypto.encrypt(new_access_token)
                    tok_row.refresh_token_enc = self.crypto.encrypt(new_refresh_token)
                    tok_row.expires_at = new_expires_at
                    tok_row.refresh_expires_at = new_refresh_expires_at
                    tok_row.updated_at = utcnow()
                    return new_access_token
