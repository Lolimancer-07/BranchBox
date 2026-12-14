from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import logging
import re
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any
from urllib.parse import quote

import httpx
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import padding, rsa
from fastapi import HTTPException, status
from redis.asyncio import Redis
from sqlalchemy import select

from app.config import Settings
from app.db import DatabaseManager
from app.models import User
from app.schemas import (
    GitHubInspectEnvVarHint,
    GitHubInspectResponse,
    GitHubInspectRootCandidate,
    GitHubInstallUrlResponse,
    GitHubRepoItem,
    GitHubRepoListResponse,
    InspectedServiceItem,
    validate_safe_relpath,
)
from app.services.env_hydrator import (
    ENV_EXAMPLE_CANDIDATES,
    SECRET_KEY_PATTERN,
    _is_placeholder,
)
from app.services.preflight_scanner import (
    ASTRO_SSR_ADAPTERS,
    NEXT_STATIC_EXPORT_RE,
    classify_service_type,
    detect_db_and_redis_needs,
    detect_release_command_from_metadata,
    detect_sqlite_usage,
    parse_compose_services_for_deploy,
    scan_preflight_sources,
    select_preflight_scan_paths,
)
from app.services.github_auth import GitHubAuthService, GitHubTokenExpiredError
from app.services.github_service import (
    GITHUB_OWNER_RE,
    GITHUB_REPO_RE,
    _extract_next_link,
    validate_branch_name,
)

logger = logging.getLogger(__name__)


class _RefreshingGitHubAuth(httpx.Auth):
    def __init__(self, service: GitHubAuthService, user_id: str, token: str) -> None:
        self.service, self.user_id, self.token = service, user_id, token

    async def async_auth_flow(self, request: httpx.Request):
        if self.token:
            request.headers["Authorization"] = f"Bearer {self.token}"
        rejected = self.token
        response = yield request
        if response.status_code == 401 and rejected:
            await response.aread()
            try:
                self.token = await self.service.get_valid_github_token(self.user_id, rejected_token=rejected)
            except GitHubTokenExpiredError as exc:
                raise HTTPException(status_code=401, detail=exc.detail) from exc
            request.headers["Authorization"] = f"Bearer {self.token}"
            yield request

_REPO_CACHE_TTL_SECONDS = 60
_APP_SLUG_CACHE_KEY = "bb:gh:app_slug"
_APP_SLUG_CACHE_TTL_SECONDS = 3600
_MAX_FILE_BYTES = 128 * 1024
_ENV_KEY_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
_SKIP_TREE_SEGMENTS = {
    "node_modules",
    ".git",
    ".next",
    ".nuxt",
    ".svelte-kit",
    ".astro",
    "dist",
    "build",
    "out",
    "__pycache__",
    ".venv",
    "venv",
    "target",
    "coverage",
    ".turbo",
    ".cache",
}
_APP_MARKER_FILENAMES = {
    "package.json",
    "requirements.txt",
    "pyproject.toml",
    "manage.py",
    "Dockerfile",
    "dockerfile",
    "app.py",
    "main.py",
    "streamlit_app.py",
    "server.py",
    "bot.py",
    "worker.py",
    "index.ts",
    "index.js",
}
_UI_ROOT_PRIORITY = (
    ".",
    "apps/web",
    "apps/frontend",
    "apps/client",
    "apps/app",
    "web",
    "frontend",
    "client",
    "app",
)


def _b64u_encode(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def _build_github_app_jwt(app_id: str, private_key_b64: str) -> str | None:
    """Sign a short-lived RS256 GitHub App JWT using cryptography without extra deps."""
    clean_id = app_id.strip()
    clean_b64 = private_key_b64.strip()
    if not clean_id or not clean_b64:
        return None
    try:
        pem_bytes = base64.b64decode(clean_b64.encode("ascii"), validate=False)
        if b"BEGIN " not in pem_bytes:
            # Handle already-plain PEM passed mistakenly in b64 slot
            pem_bytes = clean_b64.encode("utf-8")
        private_key = serialization.load_pem_private_key(pem_bytes, password=None)
        if not isinstance(private_key, rsa.RSAPrivateKey):
            return None
        now = int(time.time())
        header = _b64u_encode(json.dumps({"alg": "RS256", "typ": "JWT"}, separators=(",", ":")).encode("utf-8"))
        payload = _b64u_encode(
            json.dumps(
                {"iat": max(0, now - 60), "exp": now + 300, "iss": clean_id},
                separators=(",", ":"),
            ).encode("utf-8")
        )
        signing_input = f"{header}.{payload}".encode("ascii")
        signature = private_key.sign(signing_input, padding.PKCS1v15(), hashes.SHA256())
        return f"{header}.{payload}.{_b64u_encode(signature)}"
    except Exception:
        return None


def _github_headers(token: str) -> dict[str, str]:
    headers = {
        "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28",
        "User-Agent": "BranchBox-Orchestrator",
    }
    if token:
        headers["Authorization"] = f"Bearer {token}"
    return headers


def _normalize_repo_payload(
    raw: dict[str, Any],
    *,
    installation_id: int | None = None,
    from_installation: bool = False,
) -> GitHubRepoItem | None:
    full_name = str(raw.get("full_name") or "").strip()
    if "/" not in full_name:
        return None
    owner_obj = raw.get("owner") if isinstance(raw.get("owner"), dict) else {}
    owner = str(owner_obj.get("login") or full_name.split("/", 1)[0]).strip()
    name = str(raw.get("name") or full_name.split("/", 1)[1]).strip()
    repo_id = int(raw.get("id") or 0)
    if repo_id <= 0:
        return None
    perms_raw = raw.get("permissions") if isinstance(raw.get("permissions"), dict) else {}
    perms = {str(k): bool(v) for k, v in perms_raw.items()}
    return GitHubRepoItem(
        id=repo_id,
        full_name=full_name,
        owner=owner,
        name=name,
        private=bool(raw.get("private")),
        default_branch=str(raw.get("default_branch") or "main").strip() or "main",
        language=str(raw["language"]).strip() if raw.get("language") else None,
        description=str(raw["description"]).strip() if raw.get("description") else None,
        pushed_at=str(raw["pushed_at"]).strip() if raw.get("pushed_at") else None,
        html_url=str(raw.get("html_url") or f"https://github.com/{full_name}"),
        installation_id=installation_id,
        from_installation=from_installation,
        permissions=perms,
    )


def _slugify_subdomain(name: str) -> str:
    slug = re.sub(r"[^a-z0-9-]+", "-", (name or "").lower()).strip("-")
    slug = re.sub(r"-{2,}", "-", slug)
    return (slug[:48].strip("-") or "app")


def _extract_env_example_keys(content: str, *, source_name: str) -> list[GitHubInspectEnvVarHint]:
    hints: list[GitHubInspectEnvVarHint] = []
    seen: set[str] = set()
    for raw_line in content.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[len("export ") :].strip()
        if "=" not in line:
            continue
        key_raw, val_raw = line.split("=", 1)
        key = key_raw.strip()
        if not key or not _ENV_KEY_RE.match(key) or key in seen:
            continue
        seen.add(key)
        # Strip inline comment carefully without keeping sample values
        val_clean = val_raw.strip()
        if not (val_clean.startswith('"') or val_clean.startswith("'")):
            comment_idx = val_clean.find(" #")
            if comment_idx != -1:
                val_clean = val_clean[:comment_idx].strip()
        is_secret = bool(SECRET_KEY_PATTERN.search(key))
        required = is_secret or _is_placeholder(val_clean)
        hints.append(
            GitHubInspectEnvVarHint(
                key=key,
                required=required,
                is_secret=is_secret,
                source=source_name,
            )
        )
    return hints


def _parse_python_dependencies(requirements_txt: str, pyproject_toml: str) -> set[str]:
    deps: set[str] = set()
    for raw_line in requirements_txt.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#") or line.startswith("-"):
            continue
        pkg = re.split(r"[=<>!~;\[\s]", line, maxsplit=1)[0].strip().lower()
        if pkg:
            deps.add(pkg)
    for m in re.finditer(r"[\"']([A-Za-z0-9._-]+)(?:[=<>!~\[][^\"']*)?[\"']", pyproject_toml):
        deps.add(m.group(1).lower())
    return deps


def _detect_package_manager(
    *,
    tree_paths: set[str],
    root_dir: str,
    pkg_json: dict[str, Any] | None,
) -> str:
    prefix = "" if root_dir == "." else f"{root_dir}/"
    # Check lockfiles in active root first, then repo root for workspaces
    for candidate_prefix in ([prefix, ""] if prefix else [""]):
        if f"{candidate_prefix}pnpm-lock.yaml" in tree_paths or f"{candidate_prefix}pnpm-workspace.yaml" in tree_paths:
            return "pnpm"
        if f"{candidate_prefix}yarn.lock" in tree_paths:
            return "yarn"
        if f"{candidate_prefix}bun.lockb" in tree_paths or f"{candidate_prefix}bun.lock" in tree_paths:
            return "bun"
        if f"{candidate_prefix}package-lock.json" in tree_paths:
            return "npm"
    if isinstance(pkg_json, dict):
        pm_decl = str(pkg_json.get("packageManager") or "").lower()
        if pm_decl.startswith("pnpm@"):
            return "pnpm"
        if pm_decl.startswith("yarn@"):
            return "yarn"
        if pm_decl.startswith("bun@"):
            return "bun"
        return "npm"
    if f"{prefix}uv.lock" in tree_paths or "uv.lock" in tree_paths:
        return "uv"
    if f"{prefix}poetry.lock" in tree_paths or "poetry.lock" in tree_paths:
        return "poetry"
    if f"{prefix}requirements.txt" in tree_paths or f"{prefix}pyproject.toml" in tree_paths:
        return "pip"
    return "unknown"


def _pm_commands(pm: str, scripts: dict[str, Any]) -> tuple[str, str, str]:
    if pm == "pnpm":
        install_cmd = "pnpm install --frozen-lockfile"
        build_cmd = "pnpm run build" if "build" in scripts else ""
        start_cmd = "pnpm start" if "start" in scripts else ""
    elif pm == "yarn":
        install_cmd = "yarn install --frozen-lockfile"
        build_cmd = "yarn build" if "build" in scripts else ""
        start_cmd = "yarn start" if "start" in scripts else ""
    elif pm == "bun":
        install_cmd = "bun install"
        build_cmd = "bun run build" if "build" in scripts else ""
        start_cmd = "bun run start" if "start" in scripts else ""
    else:
        install_cmd = "npm ci"
        build_cmd = "npm run build" if "build" in scripts else ""
        start_cmd = "npm start" if "start" in scripts else ""
    return install_cmd, build_cmd, start_cmd


class GitHubImportService:
    """Zero-clone GitHub repository listing, installation URL lookup, and tree inspection."""

    def __init__(
        self,
        *,
        settings: Settings,
        db: DatabaseManager,
        github_auth: GitHubAuthService,
        redis_client: Redis | None = None,
        http_client_factory: Callable[[], httpx.AsyncClient] | None = None,
    ) -> None:
        self.settings = settings
        self.db = db
        self.github_auth = github_auth
        self.redis = redis_client
        self._http_client_factory = http_client_factory

    def _new_client(self, *, timeout: float = 12.0) -> httpx.AsyncClient:
        if self._http_client_factory is not None:
            return self._http_client_factory()
        return httpx.AsyncClient(
            base_url=self.settings.github_api_base_url.rstrip("/"),
            timeout=timeout,
            follow_redirects=False,
        )

    async def get_install_url(self) -> GitHubInstallUrlResponse:
        slug = self.settings.github_app_slug.strip()
        if not slug and self.redis is not None:
            try:
                cached = await self.redis.get(_APP_SLUG_CACHE_KEY)
                if cached:
                    slug = cached.decode("utf-8") if isinstance(cached, bytes) else str(cached)
            except Exception:
                pass

        if not slug:
            jwt_tok = _build_github_app_jwt(
                self.settings.github_app_id,
                self.settings.github_app_private_key_b64,
            )
            if jwt_tok:
                try:
                    async with self._new_client(timeout=6.0) as client:
                        resp = await client.get("/app", headers=_github_headers(jwt_tok))
                    if resp.status_code == 200:
                        data = resp.json()
                        fetched_slug = str(data.get("slug") or "").strip()
                        if fetched_slug:
                            slug = fetched_slug
                            if self.redis is not None:
                                try:
                                    await self.redis.set(
                                        _APP_SLUG_CACHE_KEY,
                                        slug,
                                        ex=_APP_SLUG_CACHE_TTL_SECONDS,
                                    )
                                except Exception:
                                    pass
                except Exception:
                    logger.debug("Unable to fetch GitHub App slug from /app endpoint", exc_info=True)

        if slug:
            return GitHubInstallUrlResponse(
                url=f"https://github.com/apps/{quote(slug, safe='')}/installations/new",
                configured=True,
                app_slug=slug,
            )
        return GitHubInstallUrlResponse(
            url="https://github.com/settings/installations",
            configured=bool(self.settings.github_client_id.strip()),
            app_slug=None,
        )

    async def _get_user_login(self, user_id: str) -> str:
        async with self.db.session() as db_session:
            row = (await db_session.execute(select(User.username).where(User.id == user_id))).scalar_one_or_none()
        return str(row or "").strip()

    async def _fetch_paginated_github_list(
        self,
        client: httpx.AsyncClient,
        *,
        initial_path: str,
        headers: dict[str, str],
        list_key: str | None = None,
        max_pages: int | None = None,
        tolerate_forbidden: bool = False,
    ) -> list[dict[str, Any]]:
        results: list[dict[str, Any]] = []
        next_url: str | None = initial_path
        page = 0
        base_prefix = self.settings.github_api_base_url.rstrip("/")
        seen_urls: set[str] = set()
        while next_url and (max_pages is None or page < max_pages):
            if next_url in seen_urls:
                raise HTTPException(status_code=502, detail="GitHub returned a pagination loop.")
            seen_urls.add(next_url)
            page += 1
            req_url = next_url
            if req_url.startswith(base_prefix):
                req_url = req_url[len(base_prefix) :] or "/"
            if not req_url.startswith("/") or req_url.startswith("//"):
                raise HTTPException(status_code=502, detail="GitHub returned an invalid pagination URL.")
            resp = await client.get(req_url, headers=headers)
            if resp.status_code == 401:
                raise HTTPException(
                    status_code=status.HTTP_401_UNAUTHORIZED,
                    detail="GitHub session expired. Please reconnect your GitHub account.",
                )
            if resp.status_code in (403, 404) and tolerate_forbidden:
                break
            if resp.status_code != 200:
                raise HTTPException(
                    status_code=status.HTTP_502_BAD_GATEWAY,
                    detail=f"GitHub API returned status {resp.status_code} while listing repositories.",
                )
            body = resp.json()
            if list_key is None:
                items = body if isinstance(body, list) else []
            else:
                items = body.get(list_key, []) if isinstance(body, dict) else []
            if isinstance(items, list):
                results.extend(item for item in items if isinstance(item, dict))
            next_url = _extract_next_link(resp.headers.get("Link") or resp.headers.get("link"))
        return results

    async def list_accessible_repos(
        self,
        *,
        user_id: str,
        query: str = "",
        owner: str = "",
        refresh: bool = False,
    ) -> GitHubRepoListResponse:
        cache_key = f"bb:gh:repos:{user_id}"
        cached = False
        raw_items: list[dict[str, Any]] | None = None

        if not refresh and self.redis is not None:
            try:
                blob = await self.redis.get(cache_key)
                if blob:
                    parsed = json.loads(blob.decode("utf-8") if isinstance(blob, bytes) else str(blob))
                    if isinstance(parsed, list):
                        raw_items = parsed
                        cached = True
            except Exception:
                raw_items = None

        if raw_items is None:
            try:
                token = await self.github_auth.get_valid_github_token(user_id)
            except GitHubTokenExpiredError as exc:
                raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail=exc.detail) from exc

            headers = _github_headers(token)
            merged: dict[str, GitHubRepoItem] = {}

            try:
                async with self._new_client(timeout=15.0) as client:
                    client.auth = _RefreshingGitHubAuth(self.github_auth, user_id, token)
                    installations_task = self._fetch_paginated_github_list(
                        client,
                        initial_path="/user/installations?per_page=100",
                        headers=headers,
                        list_key="installations",
                        tolerate_forbidden=True,
                    )
                    user_repos_task = self._fetch_paginated_github_list(
                        client,
                        initial_path="/user/repos?affiliation=owner,collaborator,organization_member&sort=pushed&per_page=100",
                        headers=headers,
                        list_key=None,
                        tolerate_forbidden=False,
                    )
                    installations, user_repos = await asyncio.gather(installations_task, user_repos_task)
                    # GitHub App user tokens can limit /user/repos to installed repositories.
                    # Public owned repositories remain importable without installation.
                    login = await self._get_user_login(user_id)
                    if login:
                        user_repos.extend(await self._fetch_paginated_github_list(
                            client,
                            initial_path=f"/users/{quote(login, safe='')}/repos?type=owner&sort=pushed&per_page=100",
                            headers=headers,
                            tolerate_forbidden=True,
                        ))

                    for raw_repo in user_repos:
                        item = _normalize_repo_payload(raw_repo)
                        if item is not None:
                            merged[item.full_name.lower()] = item

                    sem = asyncio.Semaphore(5)

                    async def _load_installation(inst_id: int) -> tuple[int, list[dict[str, Any]]]:
                        async with sem:
                            repos = await self._fetch_paginated_github_list(
                                client,
                                initial_path=f"/user/installations/{inst_id}/repositories?per_page=100",
                                headers=headers,
                                list_key="repositories",
                                tolerate_forbidden=True,
                            )
                            return inst_id, repos

                    inst_ids: list[int] = []
                    for inst in installations:
                        try:
                            iid = int(inst.get("id") or 0)
                            if iid > 0:
                                inst_ids.append(iid)
                        except (TypeError, ValueError):
                            continue

                    if inst_ids:
                        inst_results = await asyncio.gather(*(_load_installation(iid) for iid in inst_ids))
                        for inst_id, inst_repos in inst_results:
                            for raw_repo in inst_repos:
                                item = _normalize_repo_payload(
                                    raw_repo,
                                    installation_id=inst_id,
                                    from_installation=True,
                                )
                                if item is not None:
                                    merged[item.full_name.lower()] = item
            except HTTPException:
                raise
            except httpx.HTTPError as exc:
                raise HTTPException(
                    status_code=status.HTTP_502_BAD_GATEWAY,
                    detail=f"Unable to reach GitHub API: {exc}",
                ) from exc

            sorted_items = sorted(
                merged.values(),
                key=lambda r: (r.pushed_at or "", r.full_name.lower()),
                reverse=True,
            )
            raw_items = [item.model_dump() for item in sorted_items]
            if self.redis is not None:
                try:
                    await self.redis.set(cache_key, json.dumps(raw_items), ex=_REPO_CACHE_TTL_SECONDS)
                except Exception:
                    pass

        all_items = [GitHubRepoItem.model_validate(item) for item in raw_items]
        user_login = await self._get_user_login(user_id)
        unique_owners = sorted({item.owner for item in all_items}, key=str.lower)
        if user_login and user_login in unique_owners:
            unique_owners = [user_login, *[o for o in unique_owners if o != user_login]]

        filtered = all_items
        clean_owner = owner.strip().lower()
        if clean_owner and clean_owner != "all":
            filtered = [item for item in filtered if item.owner.lower() == clean_owner]
        clean_query = query.strip().lower()
        if clean_query:
            filtered = [
                item
                for item in filtered
                if clean_query in item.full_name.lower()
                or (item.description and clean_query in item.description.lower())
                or (item.language and clean_query in item.language.lower())
            ]

        install_info = await self.get_install_url()
        return GitHubRepoListResponse(
            items=filtered,
            owners=unique_owners,
            total=len(filtered),
            cached=cached,
            install_url=install_info.url,
        )

    async def _resolve_optional_github_token(self, user_id: str) -> str:
        try:
            return await self.github_auth.get_valid_github_token(user_id)
        except GitHubTokenExpiredError as exc:
            if "no github oauth token" in exc.detail.lower():
                return self.settings.github_token.strip()
            raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail=exc.detail) from exc

    async def _fetch_repo_text_file(
        self,
        client: httpx.AsyncClient,
        *,
        owner: str,
        repo: str,
        rel_path: str,
        ref: str,
        headers: dict[str, str],
    ) -> str | None:
        encoded_path = quote(rel_path.lstrip("/"), safe="/")
        resp = await client.get(
            f"/repos/{quote(owner, safe='')}/{quote(repo, safe='')}/contents/{encoded_path}?ref={quote(ref, safe='')}",
            headers=headers,
        )
        if resp.status_code != 200:
            return None
        payload = resp.json()
        if not isinstance(payload, dict) or payload.get("type") != "file":
            return None
        if int(payload.get("size") or 0) > _MAX_FILE_BYTES:
            return None
        if payload.get("encoding") == "base64" and isinstance(payload.get("content"), str):
            try:
                raw_bytes = base64.b64decode(payload["content"])
                return raw_bytes.decode("utf-8", errors="replace")
            except Exception:
                return None
        return None

    async def inspect_repo(
        self,
        *,
        user_id: str,
        full_name: str,
        branch: str | None = None,
        root_dir: str | None = None,
    ) -> GitHubInspectResponse:
        cleaned_full = full_name.strip().strip("/")
        if cleaned_full.startswith("https://github.com/"):
            cleaned_full = cleaned_full[len("https://github.com/") :].removesuffix(".git").strip("/")
        if "/" not in cleaned_full or cleaned_full.count("/") != 1:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail="Repository name must be in 'owner/repo' format.",
            )
        owner, repo = cleaned_full.split("/", 1)
        if not GITHUB_OWNER_RE.match(owner) or not GITHUB_REPO_RE.match(repo):
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail="Invalid GitHub repository owner or name.",
            )

        requested_branch = validate_branch_name(branch) if branch and branch.strip() else None
        requested_root: str | None = None
        if root_dir is not None and root_dir.strip():
            requested_root = validate_safe_relpath(root_dir, field_name="root_dir", allow_dot=True) or "."

        token = await self._resolve_optional_github_token(user_id)
        headers = _github_headers(token)

        try:
            async with self._new_client(timeout=15.0) as client:
                client.auth = _RefreshingGitHubAuth(self.github_auth, user_id, token)
                repo_resp, branches_resp = await asyncio.gather(
                    client.get(f"/repos/{owner}/{repo}", headers=headers),
                    client.get(f"/repos/{owner}/{repo}/branches?per_page=100", headers=headers),
                )
                if repo_resp.status_code == 401:
                    raise HTTPException(
                        status_code=status.HTTP_401_UNAUTHORIZED,
                        detail="GitHub session expired. Please reconnect your GitHub account.",
                    )
                if repo_resp.status_code == 404:
                    raise HTTPException(
                        status_code=status.HTTP_404_NOT_FOUND,
                        detail=f"Repository '{owner}/{repo}' not found or access not granted.",
                    )
                if repo_resp.status_code != 200:
                    raise HTTPException(
                        status_code=status.HTTP_502_BAD_GATEWAY,
                        detail=f"GitHub API error ({repo_resp.status_code}) while reading repository metadata.",
                    )

                repo_meta = repo_resp.json()
                default_branch = str(repo_meta.get("default_branch") or "main").strip() or "main"
                target_branch = requested_branch or default_branch
                branch_names: list[str] = []
                if branches_resp.status_code == 200 and isinstance(branches_resp.json(), list):
                    branch_names = [
                        str(b.get("name") or "").strip()
                        for b in branches_resp.json()
                        if isinstance(b, dict) and b.get("name")
                    ]
                if default_branch not in branch_names:
                    branch_names.insert(0, default_branch)
                if target_branch not in branch_names:
                    branch_names.insert(0, target_branch)

                tree_resp = await client.get(
                    f"/repos/{owner}/{repo}/git/trees/{quote(target_branch, safe='')}?recursive=1",
                    headers=headers,
                )
                if tree_resp.status_code == 404:
                    raise HTTPException(
                        status_code=status.HTTP_404_NOT_FOUND,
                        detail=f"Branch '{target_branch}' not found in '{owner}/{repo}'.",
                    )
                if tree_resp.status_code != 200:
                    raise HTTPException(
                        status_code=status.HTTP_502_BAD_GATEWAY,
                        detail=f"GitHub API error ({tree_resp.status_code}) while inspecting repository tree.",
                    )
                tree_data = tree_resp.json()
                if tree_data.get("truncated"):
                    raise HTTPException(status_code=422, detail="Repository tree is too large to inspect completely. Choose a smaller repository.")
                raw_tree = tree_data.get("tree") if isinstance(tree_data, dict) else []
                tree_blobs: list[str] = []
                if isinstance(raw_tree, list):
                    for entry in raw_tree:
                        if not isinstance(entry, dict) or entry.get("type") != "blob":
                            continue
                        p = str(entry.get("path") or "").strip().lstrip("/")
                        if not p:
                            continue
                        parts = p.split("/")
                        if any(seg in _SKIP_TREE_SEGMENTS for seg in parts[:-1]):
                            continue
                        tree_blobs.append(p)
                blob_set = set(tree_blobs)

                # Discover candidate root directories (<= 3 segments deep)
                root_dirs_found: set[str] = set()
                for blob in tree_blobs:
                    parent = str(Path(blob).parent.as_posix())
                    fname = Path(blob).name
                    depth = 0 if parent == "." else len(parent.split("/"))
                    if depth > 3:
                        continue
                    if fname in _APP_MARKER_FILENAMES or (parent == "." and fname == "index.html"):
                        root_dirs_found.add(parent)
                    elif parent == "." and fname.endswith(".html"):
                        root_dirs_found.add(".")

                if not root_dirs_found:
                    root_dirs_found.add(".")

                def _root_sort_key(path: str) -> tuple[int, str]:
                    if path in _UI_ROOT_PRIORITY:
                        return (_UI_ROOT_PRIORITY.index(path), path)
                    return (len(_UI_ROOT_PRIORITY), path)

                ordered_roots = sorted(root_dirs_found, key=_root_sort_key)

                # Pre-fetch root package.json to check whether root is purely a monorepo coordinator
                root_pkg_json: dict[str, Any] | None = None
                if "package.json" in blob_set:
                    root_pkg_txt = await self._fetch_repo_text_file(
                        client,
                        owner=owner,
                        repo=repo,
                        rel_path="package.json",
                        ref=target_branch,
                        headers=headers,
                    )
                    if root_pkg_txt:
                        try:
                            parsed = json.loads(root_pkg_txt)
                            if isinstance(parsed, dict):
                                root_pkg_json = parsed
                        except Exception:
                            pass

                if requested_root is not None:
                    if requested_root != "." and not any(b.startswith(f"{requested_root}/") for b in tree_blobs):
                        raise HTTPException(
                            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                            detail=f"Root directory '{requested_root}' does not exist in branch '{target_branch}'.",
                        )
                    active_root = requested_root
                    if active_root not in ordered_roots:
                        ordered_roots.insert(0, active_root)
                else:
                    active_root = ordered_roots[0]
                    # If root is a monorepo wrapper (workspaces/pnpm-workspace/turbo) without direct web framework
                    # and a concrete app subdir exists (e.g., apps/web, frontend), pick the first concrete app root.
                    if active_root == "." and len(ordered_roots) > 1:
                        root_deps = {}
                        if root_pkg_json:
                            root_deps = {
                                **(root_pkg_json.get("dependencies") or {}),
                                **(root_pkg_json.get("devDependencies") or {}),
                            }
                        has_root_framework = any(
                            fw in root_deps
                            for fw in ("next", "vite", "react-scripts", "astro", "@sveltejs/kit", "nuxt", "@remix-run/node")
                        )
                        is_monorepo_root = (
                            "pnpm-workspace.yaml" in blob_set
                            or "turbo.json" in blob_set
                            or bool(root_pkg_json and root_pkg_json.get("workspaces"))
                        )
                        has_root_py = any(
                            f in blob_set
                            for f in ("requirements.txt", "pyproject.toml", "manage.py", "app.py", "main.py", "streamlit_app.py")
                        )
                        if is_monorepo_root and not has_root_framework and not has_root_py and "Dockerfile" not in blob_set:
                            non_root_candidates = [r for r in ordered_roots if r != "."]
                            if non_root_candidates:
                                active_root = non_root_candidates[0]

                prefix = "" if active_root == "." else f"{active_root}/"

                async def _fetch_if_in_tree(rel: str) -> str | None:
                    if rel not in blob_set:
                        return None
                    return await self._fetch_repo_text_file(
                        client,
                        owner=owner,
                        repo=repo,
                        rel_path=rel,
                        ref=target_branch,
                        headers=headers,
                    )

                # Fetch manifests & .env examples in parallel
                env_paths_to_check: list[tuple[str, str]] = []
                for env_name in ENV_EXAMPLE_CANDIDATES:
                    if active_root != ".":
                        rel_env = f"{prefix}{env_name}"
                        if rel_env in blob_set:
                            env_paths_to_check.append((env_name, rel_env))
                    if env_name in blob_set:
                        env_paths_to_check.append((env_name, env_name))

                py_candidates = [
                    rel
                    for rel in (
                        f"{prefix}streamlit_app.py",
                        f"{prefix}app.py",
                        f"{prefix}main.py",
                        f"{prefix}server.py",
                        f"{prefix}bot.py",
                        f"{prefix}worker.py",
                        f"{prefix}manage.py",
                        f"{prefix}app/main.py",
                    )
                    if rel in blob_set
                ][:4]

                pkg_path = f"{prefix}package.json"
                req_path = f"{prefix}requirements.txt"
                pyproj_path = f"{prefix}pyproject.toml"
                df_path = f"{prefix}Dockerfile"
                prisma_path = next(
                    (
                        rel
                        for rel in (f"{prefix}prisma/schema.prisma", "prisma/schema.prisma")
                        if rel in blob_set
                    ),
                    f"{prefix}prisma/schema.prisma",
                )
                next_cfg_path = next(
                    (
                        f"{prefix}{nm}"
                        for nm in ("next.config.ts", "next.config.mjs", "next.config.js", "next.config.cjs")
                        if f"{prefix}{nm}" in blob_set
                    ),
                    f"{prefix}next.config.mjs",
                )
                astro_cfg_path = next(
                    (
                        f"{prefix}{nm}"
                        for nm in ("astro.config.mjs", "astro.config.ts", "astro.config.js")
                        if f"{prefix}{nm}" in blob_set
                    ),
                    f"{prefix}astro.config.mjs",
                )
                drizzle_cfg_path = next(
                    (
                        rel
                        for rel in (
                            f"{prefix}drizzle.config.ts",
                            f"{prefix}drizzle.config.js",
                            f"{prefix}drizzle.config.mjs",
                            "drizzle.config.ts",
                            "drizzle.config.js",
                        )
                        if rel in blob_set
                    ),
                    f"{prefix}drizzle.config.ts",
                )
                compose_path = next(
                    (
                        nm
                        for nm in ("docker-compose.yml", "docker-compose.yaml", "compose.yml", "compose.yaml")
                        if nm in blob_set
                    ),
                    "docker-compose.yml",
                )
                preflight_paths = [
                    rel
                    for rel in select_preflight_scan_paths(tree_blobs, root_dir=active_root)
                    if rel not in py_candidates
                ][:20]

                pkg_task = (
                    asyncio.sleep(0, result=json.dumps(root_pkg_json))
                    if active_root == "." and root_pkg_json is not None
                    else _fetch_if_in_tree(pkg_path)
                )
                req_task = _fetch_if_in_tree(req_path)
                pyproj_task = _fetch_if_in_tree(pyproj_path)
                df_task = _fetch_if_in_tree(df_path)
                prisma_task = _fetch_if_in_tree(prisma_path)
                next_cfg_task = _fetch_if_in_tree(next_cfg_path)
                astro_cfg_task = _fetch_if_in_tree(astro_cfg_path)
                drizzle_cfg_task = _fetch_if_in_tree(drizzle_cfg_path)
                compose_task = _fetch_if_in_tree(compose_path)
                env_tasks = [_fetch_if_in_tree(rel) for _, rel in env_paths_to_check[:4]]
                py_tasks = [_fetch_if_in_tree(rel) for rel in py_candidates]

                sem = asyncio.Semaphore(8)

                async def _bounded_fetch(rel: str) -> str | None:
                    async with sem:
                        return await _fetch_if_in_tree(rel)

                scan_tasks = [_bounded_fetch(rel) for rel in preflight_paths]

                results = await asyncio.gather(
                    pkg_task,
                    req_task,
                    pyproj_task,
                    df_task,
                    prisma_task,
                    next_cfg_task,
                    astro_cfg_task,
                    drizzle_cfg_task,
                    compose_task,
                    *env_tasks,
                    *py_tasks,
                    *scan_tasks,
                )
                pkg_txt = results[0]
                req_txt = results[1] or ""
                pyproj_txt = results[2] or ""
                df_txt = results[3]
                prisma_txt = results[4] or ""
                next_cfg_txt = results[5] or ""
                astro_cfg_txt = results[6] or ""
                drizzle_cfg_txt = results[7] or ""
                compose_txt = results[8] or ""
                idx = 9
                env_contents: list[tuple[str, str | None]] = []
                for source_name, _ in env_paths_to_check[:4]:
                    env_contents.append((source_name, results[idx]))
                    idx += 1
                py_contents: list[tuple[str, str]] = []
                for rel in py_candidates:
                    txt = results[idx]
                    idx += 1
                    if txt:
                        py_contents.append((rel, txt))
                source_texts: dict[str, str] = {rel: txt for rel, txt in py_contents}
                for rel in preflight_paths:
                    txt = results[idx]
                    idx += 1
                    if txt:
                        source_texts[rel] = txt
        except HTTPException:
            raise
        except httpx.HTTPError as exc:
            raise HTTPException(
                status_code=status.HTTP_502_BAD_GATEWAY,
                detail=f"Unable to inspect repository via GitHub API: {exc}",
            ) from exc

        pkg_json: dict[str, Any] | None = None
        if pkg_txt:
            try:
                loaded = json.loads(pkg_txt)
                if isinstance(loaded, dict):
                    pkg_json = loaded
            except Exception:
                pkg_json = None

        has_dockerfile = df_txt is not None
        has_prisma = (
            f"{prefix}prisma/schema.prisma" in blob_set
            or "prisma/schema.prisma" in blob_set
            or any(b.endswith("/prisma/schema.prisma") and (prefix == "" or b.startswith(prefix)) for b in blob_set)
        )
        if pkg_json is not None:
            all_node_deps = {
                **(pkg_json.get("dependencies") or {}),
                **(pkg_json.get("devDependencies") or {}),
            }
            if "prisma" in all_node_deps or "@prisma/client" in all_node_deps:
                has_prisma = True
        else:
            all_node_deps = {}

        package_manager = _detect_package_manager(tree_paths=blob_set, root_dir=active_root, pkg_json=pkg_json)

        framework = "generic"
        install_cmd = ""
        build_cmd = ""
        start_cmd = ""
        output_dir = ""

        py_deps: set[str] = _parse_python_dependencies(req_txt, pyproj_txt) if (req_txt or pyproj_txt) else set()
        if pkg_json is not None:
            scripts = pkg_json.get("scripts") if isinstance(pkg_json.get("scripts"), dict) else {}
            install_cmd, build_cmd, start_cmd = _pm_commands(package_manager, scripts)
            if "next" in all_node_deps:
                framework = "nextjs"
                if next_cfg_txt and NEXT_STATIC_EXPORT_RE.search(next_cfg_txt):
                    output_dir = "out"
                    start_cmd = ""
                else:
                    output_dir = ".next"
                    if not start_cmd:
                        start_cmd = f"{package_manager} start" if package_manager != "npm" else "npm start"
            elif "@sveltejs/kit" in all_node_deps:
                framework = "sveltekit"
                output_dir = "build"
            elif "nuxt" in all_node_deps:
                framework = "nuxt"
                output_dir = ".output"
                if not start_cmd:
                    start_cmd = "node .output/server/index.mjs"
            elif "astro" in all_node_deps:
                framework = "astro"
                output_dir = "dist"
                if not (all_node_deps.keys() & ASTRO_SSR_ADAPTERS):
                    start_cmd = ""
            elif "vite" in all_node_deps:
                framework = "vite"
                output_dir = "dist"
                start_cmd = ""
            elif "react-scripts" in all_node_deps:
                framework = "cra"
                output_dir = "build"
                start_cmd = ""
            else:
                framework = "node"
                if not start_cmd and isinstance(pkg_json.get("main"), str) and pkg_json["main"].strip():
                    start_cmd = f"node {pkg_json['main'].strip()}"
        elif req_txt or pyproj_txt or py_contents:
            py_deps = _parse_python_dependencies(req_txt, pyproj_txt)
            combined_py_txt = "\n".join(txt for _, txt in py_contents)
            combined_lower = combined_py_txt.lower()
            if package_manager == "uv":
                install_cmd = "uv sync" if pyproj_txt else "uv pip install -r requirements.txt"
            elif package_manager == "poetry":
                install_cmd = "poetry install"
            else:
                install_cmd = "pip install -r requirements.txt" if req_txt else "pip install ."

            preferred_py_names = ("app.py", "main.py", "wsgi.py", "asgi.py", "server.py", "streamlit_app.py", "manage.py")
            entry_rel = next(
                (p for name in preferred_py_names for p in py_candidates if Path(p).name == name),
                py_contents[0][0] if py_contents else (py_candidates[0] if py_candidates else "app.py"),
            )
            entry_local = entry_rel[len(prefix) :] if prefix and entry_rel.startswith(prefix) else entry_rel
            entry_txt = next((txt for p, txt in py_contents if p == entry_rel), combined_py_txt)

            if "streamlit" in py_deps or "import streamlit" in combined_lower or entry_local == "streamlit_app.py":
                framework = "streamlit"
                start_cmd = (
                    f"streamlit run {entry_local} --server.address 0.0.0.0 "
                    "--server.port ${PORT:-3000} --server.headless true"
                )
            elif f"{prefix}manage.py" in blob_set or "django" in py_deps:
                framework = "django"
                start_cmd = "python3 manage.py runserver 0.0.0.0:${PORT:-3000}"
            elif "fastapi" in py_deps or "FastAPI(" in combined_py_txt or Path(entry_local).name == "asgi.py":
                framework = "fastapi"
                mod = entry_local[:-3].replace("/", ".") if entry_local.endswith(".py") else "main"
                var = "application" if "application =" in entry_txt and "app =" not in entry_txt else "app"
                start_cmd = f"uvicorn {mod}:{var} --host 0.0.0.0 --port ${{PORT:-3000}}"
            elif "flask" in py_deps or "Flask(" in combined_py_txt or Path(entry_local).name == "wsgi.py":
                framework = "flask"
                mod = entry_local[:-3].replace("/", ".") if entry_local.endswith(".py") else "app"
                var = "application" if "application =" in entry_txt and "app =" not in entry_txt else "app"
                start_cmd = f"gunicorn {mod}:{var} --bind 0.0.0.0:${{PORT:-3000}}"
            else:
                framework = "python"
                if py_candidates:
                    start_cmd = f"python3 {entry_local}"
        elif has_dockerfile:
            framework = "dockerfile"
            package_manager = "docker"
        elif f"{prefix}index.html" in blob_set or "index.html" in blob_set:
            framework = "static"
            package_manager = "static"
            output_dir = "."

        if has_dockerfile:
            framework = "dockerfile"

        has_astro_ssr = bool(
            astro_cfg_txt
            and (
                any(ad in astro_cfg_txt for ad in ASTRO_SSR_ADAPTERS)
                or re.search(r"""output\s*:\s*["']server["']""", astro_cfg_txt)
            )
        )
        service_type = classify_service_type(
            framework=framework,
            has_dockerfile=has_dockerfile,
            dockerfile_text=df_txt or "",
            node_deps={str(k): str(v) for k, v in all_node_deps.items()},
            python_deps=py_deps,
            next_config_text=next_cfg_txt,
            has_astro_ssr=has_astro_ssr,
        )
        uses_sqlite = detect_sqlite_usage(
            tree_paths=blob_set,
            node_deps={str(k): str(v) for k, v in all_node_deps.items()},
            python_deps=py_deps,
            prisma_schema_text=prisma_txt,
            source_texts=source_texts,
        )

        # Merge .env example keys cleanly without duplicating keys
        env_hints: list[GitHubInspectEnvVarHint] = []
        seen_env_keys: set[str] = set()
        for source_name, env_txt in env_contents:
            if not env_txt:
                continue
            for hint in _extract_env_example_keys(env_txt, source_name=source_name):
                if hint.key not in seen_env_keys:
                    seen_env_keys.add(hint.key)
                    env_hints.append(hint)

        preflight = scan_preflight_sources(
            source_files=source_texts,
            dockerfile_text=df_txt,
            dockerfile_path=df_path,
            node_deps={str(k): str(v) for k, v in all_node_deps.items()},
            python_deps=py_deps,
            known_env_keys=seen_env_keys,
            uses_sqlite=uses_sqlite,
            root_dir=active_root,
        )

        # Sprint 3: DB/Redis needs, auto-detected migration command, & multi-service topology
        compose_services, compose_pg, compose_redis = parse_compose_services_for_deploy(compose_txt)
        compose_detected = bool(compose_services)
        has_prisma_migrations = any(
            b.startswith(f"{prefix}prisma/migrations/") or b.startswith("prisma/migrations/")
            for b in blob_set
        )
        has_alembic_ini = f"{prefix}alembic.ini" in blob_set or "alembic.ini" in blob_set
        has_django_manage = f"{prefix}manage.py" in blob_set or "manage.py" in blob_set
        detected_release_command = detect_release_command_from_metadata(
            has_prisma=has_prisma,
            has_prisma_migrations=has_prisma_migrations,
            node_deps={str(k): str(v) for k, v in all_node_deps.items()},
            python_deps=py_deps,
            package_manager=package_manager,
            has_alembic_ini=has_alembic_ini,
            has_django_manage=has_django_manage,
            framework=framework,
        )

        all_known_env = seen_env_keys | {h.key for h in preflight.missing_env_vars}
        agg_node_deps: dict[str, str] = {str(k): str(v) for k, v in all_node_deps.items()}
        agg_py_deps: set[str] = set(py_deps)
        collected_prisma_texts: list[str] = [prisma_txt] if prisma_txt else []

        # Re-open client briefly if multi-root manifests need inspection (e.g. apps/web + apps/api)
        sub_roots = [r for r in ordered_roots if r != "."][:5]
        services_out: list[InspectedServiceItem] = []

        async def _inspect_subdir_metadata(
            sub_client: httpx.AsyncClient,
            sr: str,
        ) -> tuple[dict[str, str], set[str], str | None, str, str, str, str, str, str, str, int | None]:
            sr_clean = (sr or ".").strip("/")
            sr_prefix = f"{sr_clean}/" if sr_clean and sr_clean != "." else ""
            sub_pkg_txt, sub_req_txt, sub_pyproj_txt, sub_df_txt, sub_prisma_txt = await asyncio.gather(
                self._fetch_repo_text_file(sub_client, owner=owner, repo=repo, rel_path=f"{sr_prefix}package.json", ref=target_branch, headers=headers) if f"{sr_prefix}package.json" in blob_set else asyncio.sleep(0, result=None),
                self._fetch_repo_text_file(sub_client, owner=owner, repo=repo, rel_path=f"{sr_prefix}requirements.txt", ref=target_branch, headers=headers) if f"{sr_prefix}requirements.txt" in blob_set else asyncio.sleep(0, result=None),
                self._fetch_repo_text_file(sub_client, owner=owner, repo=repo, rel_path=f"{sr_prefix}pyproject.toml", ref=target_branch, headers=headers) if f"{sr_prefix}pyproject.toml" in blob_set else asyncio.sleep(0, result=None),
                self._fetch_repo_text_file(sub_client, owner=owner, repo=repo, rel_path=f"{sr_prefix}Dockerfile", ref=target_branch, headers=headers) if f"{sr_prefix}Dockerfile" in blob_set else asyncio.sleep(0, result=None),
                self._fetch_repo_text_file(sub_client, owner=owner, repo=repo, rel_path=f"{sr_prefix}prisma/schema.prisma", ref=target_branch, headers=headers) if f"{sr_prefix}prisma/schema.prisma" in blob_set else asyncio.sleep(0, result=None),
            )
            sub_node_deps: dict[str, str] = {}
            sub_scripts: dict[str, Any] = {}
            if sub_pkg_txt:
                try:
                    sp_json = json.loads(sub_pkg_txt)
                    if isinstance(sp_json, dict):
                        for sect in ("dependencies", "devDependencies"):
                            blk = sp_json.get(sect)
                            if isinstance(blk, dict):
                                sub_node_deps.update({str(k): str(v) for k, v in blk.items()})
                                agg_node_deps.update({str(k): str(v) for k, v in blk.items()})
                        if isinstance(sp_json.get("scripts"), dict):
                            sub_scripts = sp_json["scripts"]
                except Exception:
                    pass
            sub_py_deps = _parse_python_dependencies(sub_req_txt or "", sub_pyproj_txt or "")
            agg_py_deps.update(sub_py_deps)
            if sub_prisma_txt:
                collected_prisma_texts.append(sub_prisma_txt)

            sub_fw = "generic"
            sub_pm = "unknown"
            sub_inst = ""
            sub_bld = ""
            sub_strt = ""
            sub_out = ""
            sub_port: int | None = None
            if sub_node_deps or sub_pkg_txt:
                sub_pm = "pnpm" if f"{sr_prefix}pnpm-lock.yaml" in blob_set or "pnpm-lock.yaml" in blob_set else "npm"
                dl = {k.lower() for k in sub_node_deps.keys()}
                if "next" in dl:
                    sub_fw, sub_out, sub_port = "nextjs", ".next", 3000
                elif "vite" in dl:
                    sub_fw, sub_out = "vite", "dist"
                elif any(k in dl for k in ("express", "fastify", "hono", "@nestjs/core", "koa")):
                    sub_fw, sub_port = "node", 3001
                else:
                    sub_fw, sub_port = "node", 3000
                sub_inst = f"{sub_pm} install"
                if "build" in sub_scripts:
                    sub_bld = f"{sub_pm} run build"
                if "start" in sub_scripts:
                    sub_strt = f"{sub_pm} start"
            elif sub_py_deps or sub_req_txt or sub_pyproj_txt:
                sub_pm = "pip"
                if "fastapi" in sub_py_deps or "uvicorn" in sub_py_deps or f"{sr_prefix}asgi.py" in blob_set:
                    sub_mod = "app" if f"{sr_prefix}app.py" in blob_set else ("asgi" if f"{sr_prefix}asgi.py" in blob_set else "main")
                    sub_fw, sub_port, sub_strt = "fastapi", 8000, f"uvicorn {sub_mod}:app --host 0.0.0.0 --port ${{PORT:-3000}}"
                elif "django" in sub_py_deps or f"{sr_prefix}manage.py" in blob_set:
                    sub_fw, sub_port, sub_strt = "django", 8000, "python3 manage.py runserver 0.0.0.0:${PORT:-3000}"
                elif "flask" in sub_py_deps or f"{sr_prefix}wsgi.py" in blob_set:
                    sub_mod = "wsgi" if f"{sr_prefix}wsgi.py" in blob_set else ("main" if f"{sr_prefix}main.py" in blob_set else "app")
                    sub_fw, sub_port, sub_strt = "flask", 5000, f"gunicorn {sub_mod}:app --bind 0.0.0.0:${{PORT:-3000}}"
                else:
                    sub_fw = "python"
                sub_inst = "pip install -r requirements.txt" if sub_req_txt else "pip install ."
            elif sub_df_txt is not None:
                sub_fw, sub_pm, sub_port = "dockerfile", "docker", 8000

            sub_rel_cmd = detect_release_command_from_metadata(
                has_prisma=bool(sub_prisma_txt),
                has_prisma_migrations=any(b.startswith(f"{sr_prefix}prisma/migrations/") for b in blob_set),
                node_deps=sub_node_deps,
                python_deps=sub_py_deps,
                package_manager=sub_pm,
                has_alembic_ini=f"{sr_prefix}alembic.ini" in blob_set,
                has_django_manage=f"{sr_prefix}manage.py" in blob_set,
                framework=sub_fw,
            )
            return (
                sub_node_deps,
                sub_py_deps,
                sub_df_txt,
                sub_fw,
                sub_pm,
                sub_inst,
                sub_bld,
                sub_strt,
                sub_out,
                sub_rel_cmd,
                sub_port,
            )

        if len(compose_services) >= 2:
            async with self._new_client(timeout=12.0) as sub_client:
                sub_client.auth = _RefreshingGitHubAuth(self.github_auth, user_id, token)

                async def _enrich_compose(cs: InspectedServiceItem) -> InspectedServiceItem:
                    _nd, _pd, _df, sub_fw, sub_pm, sub_inst, sub_bld, sub_strt, sub_out, sub_rel_cmd, _sport = await _inspect_subdir_metadata(sub_client, cs.root_dir or ".")
                    return cs.model_copy(
                        update={
                            "framework": cs.framework if cs.framework != "generic" else sub_fw,
                            "package_manager": sub_pm if sub_pm != "unknown" else cs.package_manager,
                            "install_cmd": cs.install_cmd or sub_inst,
                            "build_cmd": cs.build_cmd or sub_bld,
                            "start_cmd": cs.start_cmd or sub_strt,
                            "output_dir": cs.output_dir or sub_out,
                            "release_command": cs.release_command or sub_rel_cmd,
                        }
                    )

                services_out = list(await asyncio.gather(*(_enrich_compose(cs) for cs in compose_services)))
            if not detected_release_command:
                detected_release_command = next(
                    (s.release_command for s in services_out if s.release_command),
                    "",
                )
        elif len(sub_roots) >= 2:
            async with self._new_client(timeout=12.0) as sub_client:
                sub_client.auth = _RefreshingGitHubAuth(self.github_auth, user_id, token)

                async def _inspect_subroot(sr: str) -> InspectedServiceItem:
                    if sr == active_root:
                        raw_leaf = Path(sr).name.lower()
                        svc_name = re.sub(r"[^a-z0-9-]+", "-", raw_leaf).strip("-") or "app"
                        if svc_name in {"frontend", "client", "ui"}:
                            svc_name = "web"
                        if svc_name in {"backend", "server"}:
                            svc_name = "api"
                        route_pref: str | None = None
                        if service_type != "worker":
                            route_pref = "/api" if svc_name in {"api", "backend", "server"} else "/"
                        return InspectedServiceItem(
                            name=svc_name,
                            root_dir=sr,
                            service_type=service_type,
                            route_prefix=route_pref,
                            framework=framework,
                            package_manager=package_manager,
                            install_cmd=install_cmd,
                            build_cmd=build_cmd,
                            start_cmd=start_cmd,
                            output_dir=output_dir,
                            release_command=detected_release_command,
                            port=3000 if service_type == "web" else None,
                        )

                    sub_node_deps, sub_py_deps, sub_df_txt, sub_fw, sub_pm, sub_inst, sub_bld, sub_strt, sub_out, sub_rel_cmd, sub_port = await _inspect_subdir_metadata(sub_client, sr)
                    sub_stype = classify_service_type(
                        framework=sub_fw,
                        has_dockerfile=sub_df_txt is not None,
                        dockerfile_text=sub_df_txt or "",
                        node_deps=sub_node_deps,
                        python_deps=sub_py_deps,
                    )
                    raw_leaf = Path(sr).name.lower()
                    svc_name = re.sub(r"[^a-z0-9-]+", "-", raw_leaf).strip("-") or "service"
                    if svc_name in {"frontend", "client", "ui"}:
                        svc_name = "web"
                    elif svc_name in {"backend", "server"}:
                        svc_name = "api"
                    sub_route: str | None = None
                    if sub_stype != "worker":
                        sub_route = "/api" if svc_name == "api" else ("/" if svc_name == "web" else f"/{svc_name}")
                    return InspectedServiceItem(
                        name=svc_name,
                        root_dir=sr,
                        service_type=sub_stype,
                        route_prefix=sub_route,
                        framework=sub_fw,
                        package_manager=sub_pm,
                        install_cmd=sub_inst,
                        build_cmd=sub_bld,
                        start_cmd=sub_strt,
                        output_dir=sub_out,
                        release_command=sub_rel_cmd,
                        port=None if sub_stype == "worker" else sub_port,
                    )

                services_out = list(await asyncio.gather(*(_inspect_subroot(sr) for sr in sub_roots)))
                # Deduplicate any identical service names cleanly
                used_svc_names: set[str] = set()
                for idx_svc, s_item in enumerate(services_out):
                    base_nm = s_item.name
                    if base_nm in used_svc_names:
                        s_item.name = f"{base_nm}-{idx_svc + 1}"
                    used_svc_names.add(s_item.name)
                if not detected_release_command:
                    detected_release_command = next(
                        (s.release_command for s in services_out if s.release_command),
                        "",
                    )

        needs_postgres, needs_redis = detect_db_and_redis_needs(
            node_deps=agg_node_deps,
            python_deps=agg_py_deps,
            prisma_schema_text="\n".join(collected_prisma_texts),
            drizzle_config_text=drizzle_cfg_txt,
            compose_needs_pg=compose_pg,
            compose_needs_redis=compose_redis,
            uses_sqlite=uses_sqlite,
            env_keys=all_known_env,
        )

        candidate_models = [
            GitHubInspectRootCandidate(
                path=r,
                label="Repository Root (.)" if r == "." else r,
                framework=framework if r == active_root else None,
            )
            for r in ordered_roots
        ]
        base_slug = _slugify_subdomain(repo)
        if active_root != "." and len(ordered_roots) > 1:
            leaf = _slugify_subdomain(Path(active_root).name)
            if leaf and leaf not in base_slug:
                base_slug = _slugify_subdomain(f"{base_slug}-{leaf}")

        return GitHubInspectResponse(
            full_name=str(repo_meta.get("full_name") or f"{owner}/{repo}"),
            owner=owner,
            name=repo,
            private=bool(repo_meta.get("private")),
            html_url=str(repo_meta.get("html_url") or f"https://github.com/{owner}/{repo}"),
            clone_url=str(repo_meta.get("clone_url") or f"https://github.com/{owner}/{repo}.git"),
            default_branch=default_branch,
            branch=target_branch,
            branches=branch_names,
            root_dir=active_root,
            candidate_roots=candidate_models,
            framework=framework,
            service_type=service_type,
            package_manager=package_manager,
            install_cmd=install_cmd,
            build_cmd=build_cmd,
            start_cmd=start_cmd,
            output_dir=output_dir,
            suggested_subdomain=base_slug,
            env_example_keys=env_hints,
            missing_env_vars=preflight.missing_env_vars,
            preflight_warnings=preflight.preflight_warnings,
            uses_sqlite=uses_sqlite,
            has_amd64_platform=preflight.has_amd64_platform,
            has_prisma=has_prisma,
            has_dockerfile=has_dockerfile,
            needs_postgres=needs_postgres,
            needs_redis=needs_redis,
            detected_release_command=detected_release_command,
            services=services_out,
            compose_detected=compose_detected,
        )
