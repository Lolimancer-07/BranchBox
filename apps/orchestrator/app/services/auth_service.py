from __future__ import annotations

import base64
import hashlib
import hmac
import ipaddress
import json
import secrets
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Literal
from urllib.parse import urlparse

from fastapi import HTTPException, Request, Response, WebSocket, WebSocketException, status
from redis.asyncio import Redis
from sqlalchemy import select

from app.config import Settings

AUTH_COOKIE_NAME_PROD = "__Host-branchbox_auth"
AUTH_COOKIE_NAME_DEV = "branchbox_auth"
PAT_TOKEN_PREFIX = "bb_pat_"
REVOKED_KEY_PREFIX = "branchbox:auth:revoked:"
MUTATING_METHODS = {"POST", "PUT", "PATCH", "DELETE"}


def hash_api_token(raw_token: str) -> str:
    return hashlib.sha256(raw_token.encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class AuthPrincipal:
    user_id: str
    role: Literal["user", "admin"]
    scopes: tuple[str, ...]
    csrf_token: str
    auth_method: Literal["cookie", "bearer", "admin_key", "ws_token"]
    jti: str = ""
    exp: int = 0
    bound_session_id: str | None = None

    @property
    def is_admin(self) -> bool:
        return self.role == "admin"

    def has_scope(self, scope: str) -> bool:
        return self.is_admin or scope in self.scopes


def _b64u_encode(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _b64u_decode(data: str) -> bytes:
    pad = "=" * ((4 - len(data) % 4) % 4)
    return base64.urlsafe_b64decode((data + pad).encode("ascii"))


def _is_loopback_peer(client_host: str | None) -> bool:
    if not client_host:
        return False
    if client_host in {"localhost", "testclient"}:
        return True
    try:
        ip = ipaddress.ip_address(client_host.split("%", 1)[0])
        return ip.is_loopback or ip.is_private
    except ValueError:
        return False


class AuthService:
    """Stateless HMAC-SHA256 signed cookies, Bearer tokens, and scoped WS capability tokens."""

    def __init__(self, settings: Settings, redis_client: Redis | None = None, db: Any = None) -> None:
        self.settings = settings
        self.redis = redis_client
        self.db = db
        self._secret_bytes = settings.effective_auth_secret.encode("utf-8")

    @property
    def cookie_name(self) -> str:
        return AUTH_COOKIE_NAME_PROD if self.settings.public_scheme == "https" else AUTH_COOKIE_NAME_DEV

    def _sign(self, payload: dict[str, Any]) -> str:
        encoded = _b64u_encode(json.dumps(payload, separators=(",", ":"), sort_keys=True).encode("utf-8"))
        sig = hmac.new(self._secret_bytes, encoded.encode("ascii"), hashlib.sha256).digest()
        return f"v1.{encoded}.{_b64u_encode(sig)}"

    def _verify(self, token: str, *, expected_kind: str | None = None) -> dict[str, Any] | None:
        if not token or not isinstance(token, str):
            return None
        parts = token.split(".")
        if len(parts) != 3 or parts[0] != "v1":
            return None
        _, encoded, sig_b64 = parts
        expected_sig = hmac.new(self._secret_bytes, encoded.encode("ascii"), hashlib.sha256).digest()
        try:
            actual_sig = _b64u_decode(sig_b64)
            if not hmac.compare_digest(actual_sig, expected_sig):
                return None
            payload = json.loads(_b64u_decode(encoded).decode("utf-8"))
        except Exception:
            return None
        if not isinstance(payload, dict):
            return None
        now = int(datetime.now(UTC).timestamp())
        exp = int(payload.get("exp") or 0)
        if exp <= now:
            return None
        if expected_kind and payload.get("kind") != expected_kind:
            return None
        return payload

    async def is_revoked(self, jti: str) -> bool:
        if not jti or self.redis is None:
            return False
        try:
            return bool(await self.redis.exists(f"{REVOKED_KEY_PREFIX}{jti}"))
        except Exception:
            return False

    async def revoke_token(self, jti: str, exp: int) -> None:
        if not jti or self.redis is None:
            return
        now = int(datetime.now(UTC).timestamp())
        ttl = max(60, exp - now)
        await self.redis.set(f"{REVOKED_KEY_PREFIX}{jti}", "1", ex=ttl)

    def issue_session_cookie_token(
        self,
        *,
        user_id: str,
        role: Literal["user", "admin"] = "user",
        scopes: tuple[str, ...] = ("sessions", "terminal"),
        ttl_seconds: int | None = None,
    ) -> tuple[str, str, int]:
        now = int(datetime.now(UTC).timestamp())
        ttl = ttl_seconds or self.settings.auth_cookie_ttl_seconds
        exp = now + ttl
        csrf_token = secrets.token_urlsafe(24)
        jti = secrets.token_urlsafe(16)
        payload = {
            "kind": "session",
            "sub": user_id,
            "role": role,
            "scopes": list(scopes),
            "csrf": csrf_token,
            "jti": jti,
            "iat": now,
            "exp": exp,
        }
        return self._sign(payload), csrf_token, exp

    def issue_api_token(
        self,
        *,
        user_id: str,
        role: Literal["user", "admin"] = "user",
        scopes: tuple[str, ...] = ("sessions", "terminal"),
        ttl_seconds: int | None = None,
    ) -> str:
        now = int(datetime.now(UTC).timestamp())
        exp = now + (ttl_seconds or self.settings.auth_cookie_ttl_seconds)
        payload = {
            "kind": "bearer",
            "sub": user_id,
            "role": role,
            "scopes": list(scopes),
            "jti": secrets.token_urlsafe(16),
            "iat": now,
            "exp": exp,
        }
        return self._sign(payload)

    def issue_ws_capability_token(
        self,
        *,
        user_id: str,
        role: Literal["user", "admin"],
        session_id: str,
        scopes: tuple[str, ...],
        ttl_seconds: int | None = None,
    ) -> tuple[str, int]:
        now = int(datetime.now(UTC).timestamp())
        exp = now + (ttl_seconds or self.settings.ws_token_ttl_seconds)
        payload = {
            "kind": "ws",
            "sub": user_id,
            "role": role,
            "sid": session_id,
            "scopes": list(scopes),
            "jti": secrets.token_urlsafe(16),
            "iat": now,
            "exp": exp,
        }
        return self._sign(payload), exp

    def set_auth_cookie(self, response: Response, token: str) -> None:
        response.set_cookie(
            key=self.cookie_name,
            value=token,
            max_age=self.settings.auth_cookie_ttl_seconds,
            httponly=True,
            secure=(self.settings.public_scheme == "https"),
            samesite="lax",
            path="/",
        )

    def clear_auth_cookie(self, response: Response) -> None:
        response.delete_cookie(
            key=self.cookie_name,
            httponly=True,
            secure=(self.settings.public_scheme == "https"),
            samesite="lax",
            path="/",
        )

    def validate_login_credentials(
        self,
        *,
        access_key: str | None = None,
        username: str | None = None,
        mode: str = "passcode",
        client_host: str | None = None,
    ) -> tuple[str, Literal["user", "admin"], tuple[str, ...]]:
        clean_user = (username or "").strip()
        if clean_user:
            safe_user = "".join(ch for ch in clean_user if ch.isalnum() or ch in {"-", "_", "."})[:48]
        else:
            safe_user = ""

        key = (access_key or "").strip()
        admin_tok = self.settings.admin_bypass_token.strip()
        if admin_tok and key and hmac.compare_digest(key, admin_tok):
            return (f"admin:{safe_user}" if safe_user else "admin"), "admin", ("sessions", "terminal", "admin")

        user_tok = self.settings.auth_access_token.strip()
        if user_tok and key and hmac.compare_digest(key, user_tok):
            uid = f"user:{safe_user}" if safe_user else f"user:{secrets.token_hex(8)}"
            return uid, "user", ("sessions", "terminal")

        if mode == "guest" and self.settings.allow_public_access:
            uid = f"guest:{safe_user}" if safe_user else f"guest:{secrets.token_hex(8)}"
            return uid, "user", ("sessions", "terminal")

        if (
            mode == "local_dev"
            and self.settings.allow_insecure_local
            and self.settings.public_scheme == "http"
            and _is_loopback_peer(client_host)
        ):
            uid = f"local:{safe_user}" if safe_user else f"local:{secrets.token_hex(8)}"
            return uid, "user", ("sessions", "terminal")

        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Invalid credentials.",
            headers={"WWW-Authenticate": "Bearer"},
        )

    def is_origin_allowed(self, origin: str | None) -> bool:
        if not origin:
            return False
        normalized = origin.strip().rstrip("/").lower()
        allowed = {o.rstrip("/").lower() for o in self.settings.parse_allowed_origins()}
        if normalized in allowed:
            return True
        parsed = urlparse(normalized)
        if not parsed.scheme or not parsed.netloc:
            return False
        if self.settings.public_scheme == "http":
            hostname = (parsed.hostname or "").lower()
            if hostname in {"localhost", "127.0.0.1", "branchbox.localtest.me"}:
                return True
        return False

    async def _authenticate_pat(
        self,
        raw_token: str,
        *,
        db: Any = None,
    ) -> AuthPrincipal | None:
        if not raw_token.startswith(PAT_TOKEN_PREFIX) or len(raw_token) <= len(PAT_TOKEN_PREFIX):
            return None
        if db is None:
            return None
        from app.models import UserApiToken, utcnow

        token_digest = hash_api_token(raw_token)
        async with db.session() as db_session:
            row = (
                await db_session.execute(
                    select(UserApiToken).where(
                        UserApiToken.token_hash == token_digest,
                        UserApiToken.is_revoked.is_(False),
                    )
                )
            ).scalar_one_or_none()
            if row is None:
                return None
            row.last_used_at = utcnow()
            await db_session.commit()
            return AuthPrincipal(
                user_id=row.user_id,
                role="user",
                scopes=("sessions", "terminal"),
                csrf_token="",
                auth_method="bearer",
                jti=row.id,
                exp=0,
            )

    async def authenticate_http(
        self,
        request: Request,
        *,
        require_csrf: bool = True,
        allow_cookie: bool = True,
    ) -> AuthPrincipal:
        admin_hdr = (request.headers.get("x-branchbox-admin-key") or "").strip()
        admin_tok = self.settings.admin_bypass_token.strip()
        if admin_tok and admin_hdr and hmac.compare_digest(admin_hdr, admin_tok):
            return AuthPrincipal(
                user_id="admin",
                role="admin",
                scopes=("sessions", "terminal", "admin"),
                csrf_token="",
                auth_method="admin_key",
            )

        auth_hdr = (request.headers.get("authorization") or "").strip()
        if auth_hdr.lower().startswith("bearer "):
            bearer_token = auth_hdr[7:].strip()
            if bearer_token.startswith(PAT_TOKEN_PREFIX):
                db = self.db or getattr(getattr(request, "app", None), "state", None) and getattr(
                    request.app.state, "db", None
                )
                pat_principal = await self._authenticate_pat(bearer_token, db=db)
                if pat_principal is None:
                    raise HTTPException(
                        status_code=status.HTTP_401_UNAUTHORIZED,
                        detail="Invalid or revoked bearer token.",
                        headers={"WWW-Authenticate": "Bearer"},
                    )
                return pat_principal
            payload = self._verify(bearer_token, expected_kind="bearer")
            if payload is None:
                raise HTTPException(
                    status_code=status.HTTP_401_UNAUTHORIZED,
                    detail="Invalid or expired bearer token.",
                    headers={"WWW-Authenticate": "Bearer"},
                )
            jti = str(payload.get("jti") or "")
            if await self.is_revoked(jti):
                raise HTTPException(
                    status_code=status.HTTP_401_UNAUTHORIZED,
                    detail="Token has been revoked.",
                    headers={"WWW-Authenticate": "Bearer"},
                )
            return AuthPrincipal(
                user_id=str(payload["sub"]),
                role="admin" if payload.get("role") == "admin" else "user",
                scopes=tuple(str(s) for s in (payload.get("scopes") or ("sessions",))),
                csrf_token="",
                auth_method="bearer",
                jti=jti,
                exp=int(payload.get("exp") or 0),
            )

        if not allow_cookie:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Authentication required.",
                headers={"WWW-Authenticate": "Bearer"},
            )

        cookie_token = request.cookies.get(self.cookie_name) or request.cookies.get(AUTH_COOKIE_NAME_DEV)
        if cookie_token:
            payload = self._verify(cookie_token, expected_kind="session")
            if payload is None:
                raise HTTPException(
                    status_code=status.HTTP_401_UNAUTHORIZED,
                    detail="Invalid or expired session cookie.",
                )
            jti = str(payload.get("jti") or "")
            if await self.is_revoked(jti):
                raise HTTPException(
                    status_code=status.HTTP_401_UNAUTHORIZED,
                    detail="Session has been signed out.",
                )
            csrf_claim = str(payload.get("csrf") or "")
            if require_csrf and request.method.upper() in MUTATING_METHODS:
                origin = request.headers.get("origin")
                if origin and not self.is_origin_allowed(origin):
                    raise HTTPException(
                        status_code=status.HTTP_403_FORBIDDEN,
                        detail="Cross-site request origin rejected.",
                    )
                csrf_header = (request.headers.get("x-csrf-token") or "").strip()
                if not csrf_claim or not csrf_header or not hmac.compare_digest(csrf_header, csrf_claim):
                    raise HTTPException(
                        status_code=status.HTTP_403_FORBIDDEN,
                        detail="CSRF token missing or invalid.",
                    )
            return AuthPrincipal(
                user_id=str(payload["sub"]),
                role="admin" if payload.get("role") == "admin" else "user",
                scopes=tuple(str(s) for s in (payload.get("scopes") or ("sessions",))),
                csrf_token=csrf_claim,
                auth_method="cookie",
                jti=jti,
                exp=int(payload.get("exp") or 0),
            )

        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Authentication required.",
            headers={"WWW-Authenticate": "Bearer"},
        )

    async def authenticate_websocket(
        self,
        websocket: WebSocket,
        *,
        session_id: str,
        required_scope: Literal["stream", "terminal"],
    ) -> AuthPrincipal:
        origin = websocket.headers.get("origin")
        if origin is not None and not self.is_origin_allowed(origin):
            raise WebSocketException(code=status.WS_1008_POLICY_VIOLATION, reason="Origin not allowed")

        admin_hdr = (websocket.headers.get("x-branchbox-admin-key") or "").strip()
        admin_tok = self.settings.admin_bypass_token.strip()
        if admin_tok and admin_hdr and hmac.compare_digest(admin_hdr, admin_tok):
            return AuthPrincipal(
                user_id="admin",
                role="admin",
                scopes=("sessions", "terminal", "admin"),
                csrf_token="",
                auth_method="admin_key",
            )

        # 1. Explicit WS capability token in query or Sec-WebSocket-Protocol
        token_param = (websocket.query_params.get("token") or "").strip()
        if not token_param:
            proto_hdr = websocket.headers.get("sec-websocket-protocol") or ""
            for item in proto_hdr.split(","):
                cleaned = item.strip()
                if cleaned.startswith("branchbox-auth."):
                    token_param = cleaned[len("branchbox-auth.") :]
                    break

        if token_param:
            ws_payload = self._verify(token_param, expected_kind="ws")
            if ws_payload is not None:
                if str(ws_payload.get("sid") or "") != session_id:
                    raise WebSocketException(code=status.WS_1008_POLICY_VIOLATION, reason="Token session mismatch")
                jti = str(ws_payload.get("jti") or "")
                if await self.is_revoked(jti):
                    raise WebSocketException(code=status.WS_1008_POLICY_VIOLATION, reason="Token revoked")
                scopes = tuple(str(s) for s in (ws_payload.get("scopes") or ()))
                role: Literal["user", "admin"] = "admin" if ws_payload.get("role") == "admin" else "user"
                if role != "admin" and required_scope not in scopes:
                    raise WebSocketException(code=status.WS_1008_POLICY_VIOLATION, reason="Insufficient scope")
                return AuthPrincipal(
                    user_id=str(ws_payload["sub"]),
                    role=role,
                    scopes=scopes,
                    csrf_token="",
                    auth_method="ws_token",
                    jti=jti,
                    exp=int(ws_payload.get("exp") or 0),
                    bound_session_id=session_id,
                )

            bearer_payload = self._verify(token_param, expected_kind="bearer")
            if bearer_payload is not None:
                jti = str(bearer_payload.get("jti") or "")
                if await self.is_revoked(jti):
                    raise WebSocketException(code=status.WS_1008_POLICY_VIOLATION, reason="Token revoked")
                scopes = tuple(str(s) for s in (bearer_payload.get("scopes") or ("sessions",)))
                role = "admin" if bearer_payload.get("role") == "admin" else "user"
                if role != "admin" and required_scope not in scopes and (
                    required_scope == "stream" and "sessions" not in scopes
                ):
                    raise WebSocketException(code=status.WS_1008_POLICY_VIOLATION, reason="Insufficient scope")
                return AuthPrincipal(
                    user_id=str(bearer_payload["sub"]),
                    role=role,
                    scopes=scopes,
                    csrf_token="",
                    auth_method="bearer",
                    jti=jti,
                    exp=int(bearer_payload.get("exp") or 0),
                )
            raise WebSocketException(code=status.WS_1008_POLICY_VIOLATION, reason="Invalid token")

        # 2. Bearer header
        auth_hdr = (websocket.headers.get("authorization") or "").strip()
        if auth_hdr.lower().startswith("bearer "):
            bearer_payload = self._verify(auth_hdr[7:].strip(), expected_kind="bearer")
            if bearer_payload is None:
                raise WebSocketException(code=status.WS_1008_POLICY_VIOLATION, reason="Invalid bearer token")
            jti = str(bearer_payload.get("jti") or "")
            if await self.is_revoked(jti):
                raise WebSocketException(code=status.WS_1008_POLICY_VIOLATION, reason="Token revoked")
            scopes = tuple(str(s) for s in (bearer_payload.get("scopes") or ("sessions",)))
            role = "admin" if bearer_payload.get("role") == "admin" else "user"
            if role != "admin" and required_scope not in scopes and (
                required_scope == "stream" and "sessions" not in scopes
            ):
                raise WebSocketException(code=status.WS_1008_POLICY_VIOLATION, reason="Insufficient scope")
            return AuthPrincipal(
                user_id=str(bearer_payload["sub"]),
                role=role,
                scopes=scopes,
                csrf_token="",
                auth_method="bearer",
                jti=jti,
                exp=int(bearer_payload.get("exp") or 0),
            )

        # 3. Signed HttpOnly session cookie (requires valid Origin)
        cookie_token = websocket.cookies.get(self.cookie_name) or websocket.cookies.get(AUTH_COOKIE_NAME_DEV)
        if cookie_token:
            if not origin or not self.is_origin_allowed(origin):
                raise WebSocketException(code=status.WS_1008_POLICY_VIOLATION, reason="Origin required for cookie auth")
            cookie_payload = self._verify(cookie_token, expected_kind="session")
            if cookie_payload is None:
                raise WebSocketException(code=status.WS_1008_POLICY_VIOLATION, reason="Invalid cookie")
            jti = str(cookie_payload.get("jti") or "")
            if await self.is_revoked(jti):
                raise WebSocketException(code=status.WS_1008_POLICY_VIOLATION, reason="Session revoked")
            scopes = tuple(str(s) for s in (cookie_payload.get("scopes") or ("sessions",)))
            role = "admin" if cookie_payload.get("role") == "admin" else "user"
            if role != "admin" and required_scope not in scopes and (
                required_scope == "stream" and "sessions" not in scopes
            ):
                raise WebSocketException(code=status.WS_1008_POLICY_VIOLATION, reason="Insufficient scope")
            return AuthPrincipal(
                user_id=str(cookie_payload["sub"]),
                role=role,
                scopes=scopes,
                csrf_token=str(cookie_payload.get("csrf") or ""),
                auth_method="cookie",
                jti=jti,
                exp=int(cookie_payload.get("exp") or 0),
            )

        raise WebSocketException(code=status.WS_1008_POLICY_VIOLATION, reason="Authentication required")


def enforce_resource_owner(owner_id: str, principal: AuthPrincipal, *, resource_name: str = "Session") -> None:
    if principal.is_admin:
        return
    if not owner_id or owner_id != principal.user_id:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail=f"{resource_name} access denied.",
        )
