from __future__ import annotations

import hashlib
import json
import logging
import re
import secrets
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any
from urllib.parse import urlparse

from fastapi import HTTPException, status
from redis.asyncio import Redis
from sqlalchemy import select

from app.config import Settings
from app.db import DatabaseManager
from app.models import Project
from app.services.github_auth import (
    GitHubAuthError,
    GitHubAuthService,
)

logger = logging.getLogger("branchbox.git_credentials")

CRED_TOKEN_PREFIX = "branchbox:ws_cred:tok:"  # noqa: S105 - Redis key prefix, not a password
CRED_CONTAINER_SET_PREFIX = "branchbox:ws_cred:container:"
CRED_PROJECT_SET_PREFIX = "branchbox:ws_cred:project:"
CRED_SESSION_SET_PREFIX = "branchbox:ws_cred:session:"
_ALLOWED_GIT_HOST = "github.com"
_SCP_SSH_RE = re.compile(r"^[^/\s@]+@([^:\s/]+):(.+)$")


def _hash_token(raw_token: str) -> str:
    return hashlib.sha256(raw_token.encode("utf-8")).hexdigest()


def extract_github_owner_repo(raw_url_or_path: str) -> tuple[str, str] | None:
    """Return ('github.com', 'owner/repo') lowercased if input refers to a GitHub repo path."""
    raw = (raw_url_or_path or "").strip()
    if not raw:
        return None

    host = ""
    path = ""
    if "://" in raw:
        parsed = urlparse(raw)
        host = (parsed.hostname or "").strip().lower()
        path = parsed.path or ""
    else:
        scp_match = _SCP_SSH_RE.match(raw)
        if scp_match:
            host = scp_match.group(1).strip().lower()
            path = scp_match.group(2)
        else:
            host = _ALLOWED_GIT_HOST
            path = raw

    if host in {"www.github.com", "github.com"}:
        host = _ALLOWED_GIT_HOST
    else:
        return None

    segments = [seg for seg in path.strip("/").split("/") if seg]
    if len(segments) < 2:
        return None
    owner = segments[0].strip()
    repo_part = segments[1].strip()
    if repo_part.lower().endswith(".git"):
        repo_part = repo_part[:-4]
    if not owner or not repo_part:
        return None
    return host, f"{owner}/{repo_part}".lower()


def format_github_noreply_email(github_id: int | None, username: str | None) -> str:
    """Return GitHub's privacy-safe noreply address so commits pass GH007 email checks."""
    clean_user = re.sub(r"[\r\n\x00\s]", "", (username or "").strip())
    if github_id and int(github_id) > 0 and clean_user:
        return f"{int(github_id)}+{clean_user}@users.noreply.github.com"[:255]
    if clean_user:
        return f"{clean_user}@users.noreply.github.com"[:255]
    return "developer@users.noreply.github.com"


@dataclass(frozen=True)
class WorkspaceGitContext:
    token: str
    credential_url: str
    user_name: str
    user_email: str
    repo_https_url: str | None = None


class WorkspaceCredentialService:
    """Issues and revokes short-lived per-container tokens for internal Git credential exchange."""

    def __init__(
        self,
        *,
        settings: Settings,
        db: DatabaseManager,
        github_auth: GitHubAuthService,
        redis_client: Redis,
    ) -> None:
        self.settings = settings
        self.db = db
        self.github_auth = github_auth
        self.redis = redis_client

    async def issue_container_token(
        self,
        *,
        project_id: str,
        user_id: str,
        container_id: str,
        session_id: str,
        repo_url: str | None,
        raw_token: str | None = None,
    ) -> str | None:
        parsed_repo = extract_github_owner_repo(repo_url or "")
        if parsed_repo is None:
            return None
        host, owner_repo = parsed_repo

        token_val = (raw_token or "").strip() or f"bbwc_{secrets.token_urlsafe(32)}"
        token_hash = _hash_token(token_val)
        ttl = max(60, int(self.settings.workspace_cred_ttl_seconds))
        record = {
            "project_id": project_id,
            "user_id": user_id,
            "container_id": container_id,
            "session_id": session_id,
            "host": host,
            "expected_repo": owner_repo,
            "issued_at": datetime.now(UTC).isoformat(),
        }

        tok_key = f"{CRED_TOKEN_PREFIX}{token_hash}"
        cset_key = f"{CRED_CONTAINER_SET_PREFIX}{container_id}"
        pset_key = f"{CRED_PROJECT_SET_PREFIX}{project_id}"
        sset_key = f"{CRED_SESSION_SET_PREFIX}{session_id}"

        await self.redis.set(tok_key, json.dumps(record, separators=(",", ":")), ex=ttl)
        for set_key in (cset_key, pset_key, sset_key):
            await self.redis.sadd(set_key, token_hash)  # type: ignore[misc]
            await self.redis.expire(set_key, ttl + 60)
        return token_val

    async def resolve_git_author(self, user_id: str) -> tuple[str, str]:
        user = await self.github_auth.get_user_profile(user_id)
        if user is None:
            return ("BranchBox Developer", "developer@users.noreply.github.com")
        name = (user.display_name or user.username or "BranchBox Developer").strip()
        # Strip characters that could break gitconfig syntax.
        name = re.sub(r"[\r\n\x00]", " ", name)[:120] or "BranchBox Developer"
        if bool(getattr(user, "prefer_public_git_email", False)):
            pub_email = (getattr(user, "public_email", None) or "").strip()
            if pub_email:
                safe_public = re.sub(r"[\r\n\x00]", "", pub_email)[:255]
                if safe_public:
                    return name, safe_public
        email = format_github_noreply_email(
            getattr(user, "github_id", None),
            getattr(user, "username", None),
        )
        return name, email

    async def _delete_token_hashes(self, hashes: set[str | bytes]) -> int:
        clean_hashes: list[str] = []
        for item in hashes:
            h = item.decode("utf-8") if isinstance(item, bytes) else str(item)
            if h:
                clean_hashes.append(h)
        if not clean_hashes:
            return 0
        tok_keys = [f"{CRED_TOKEN_PREFIX}{h}" for h in clean_hashes]
        deleted = await self.redis.delete(*tok_keys)
        return int(deleted or 0)

    async def revoke_for_container(self, container_id: str | None) -> int:
        if not container_id:
            return 0
        cset_key = f"{CRED_CONTAINER_SET_PREFIX}{container_id}"
        members = await self.redis.smembers(cset_key)  # type: ignore[misc]
        count = await self._delete_token_hashes(set(members or ()))
        await self.redis.delete(cset_key)
        return count

    async def revoke_for_project(self, project_id: str | None) -> int:
        if not project_id:
            return 0
        pset_key = f"{CRED_PROJECT_SET_PREFIX}{project_id}"
        members = await self.redis.smembers(pset_key)  # type: ignore[misc]
        count = await self._delete_token_hashes(set(members or ()))
        await self.redis.delete(pset_key)
        return count

    async def revoke_for_session(self, session_id: str | None) -> int:
        if not session_id:
            return 0
        sset_key = f"{CRED_SESSION_SET_PREFIX}{session_id}"
        members = await self.redis.smembers(sset_key)  # type: ignore[misc]
        count = await self._delete_token_hashes(set(members or ()))
        await self.redis.delete(sset_key)
        return count

    async def exchange_credential(
        self,
        *,
        raw_token: str,
        protocol: str,
        host: str,
        path: str,
    ) -> tuple[str, str]:
        clean_token = (raw_token or "").strip()
        if not clean_token:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Missing workspace credential token.",
            )

        clean_proto = (protocol or "").strip().lower()
        clean_host = (host or "").strip().lower()
        if clean_proto != "https" or clean_host != _ALLOWED_GIT_HOST:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Git credentials are only issued for HTTPS github.com requests.",
            )

        token_hash = _hash_token(clean_token)
        tok_key = f"{CRED_TOKEN_PREFIX}{token_hash}"
        raw_record = await self.redis.get(tok_key)
        if not raw_record:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Workspace credential token is invalid, expired, or revoked.",
            )

        try:
            record: dict[str, Any] = json.loads(
                raw_record.decode("utf-8") if isinstance(raw_record, bytes) else str(raw_record)
            )
        except Exception as exc:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Workspace credential record is malformed.",
            ) from exc

        project_id = str(record.get("project_id") or "")
        user_id = str(record.get("user_id") or "")
        expected_repo = str(record.get("expected_repo") or "").lower()
        if not project_id or not user_id or not expected_repo:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Workspace credential metadata is incomplete.",
            )

        parsed_req = extract_github_owner_repo(f"https://{clean_host}/{path.lstrip('/')}" if path else "")
        if parsed_req is None or parsed_req[1] != expected_repo:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Requested repository does not match the active workspace project.",
            )

        async with self.db.session() as db_session:
            project = (
                await db_session.execute(select(Project).where(Project.id == project_id))
            ).scalar_one_or_none()

        if project is None or project.user_id != user_id or project.source_type != "git":
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Workspace project is unavailable for Git authentication.",
            )
        if project.workspace_status not in {"starting", "running"}:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail=f"Workspace is currently {project.workspace_status}; wake it before running Git remotes.",
            )
        proj_repo = extract_github_owner_repo(project.repo_url or "")
        if proj_repo is None or proj_repo[1] != expected_repo:
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Project repository mismatch.",
            )

        try:
            gh_token = await self.github_auth.get_valid_github_token(user_id)
        except GitHubAuthError as exc:
            raise HTTPException(
                status_code=exc.status_code,
                detail=exc.detail,
            ) from exc

        return "x-access-token", gh_token
