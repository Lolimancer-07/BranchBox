import asyncio
import json
import logging
import os
import re
import time
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import quote

import httpx
from redis.asyncio import Redis

from app.schemas import BranchesResponse, BranchInfo
from app.services.git_provider import (
    ProviderKind,
    git_auth_header_args,
    parse_git_repo_url,
)
from app.services.security_policy import (
    SecurityPolicyError,
    validate_clone_source,
    validate_github_url,
    validate_repo_preflight_metadata,
)

GITHUB_OWNER_RE = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9-]{0,37}[A-Za-z0-9])?$")
GITHUB_REPO_RE = re.compile(r"^[A-Za-z0-9._-]+$")
BRANCH_FORBIDDEN_RE = re.compile(r"[\x00-\x1f\x7f\s~^:?*\[\\]")
logger = logging.getLogger(__name__)


class GitHubValidationError(SecurityPolicyError):
    """Raised when a GitHub URL or branch name fails strict validation."""

    def __init__(self, message: str, status_code: int = 422) -> None:
        super().__init__(message, status_code=status_code)


class GitHubAPIError(RuntimeError):
    """Base error for GitHub REST API failures."""

    def __init__(self, message: str, status_code: int = 502) -> None:
        super().__init__(message)
        self.status_code = status_code


@dataclass(frozen=True)
class ParsedGitHubRepo:
    owner: str
    repo: str
    canonical_url: str
    provider: ProviderKind = "github"


def parse_github_url(repo_url: str) -> ParsedGitHubRepo:
    validated = validate_github_url(repo_url)
    return ParsedGitHubRepo(
        owner=validated.owner,
        repo=validated.repo,
        canonical_url=validated.canonical_url,
        provider="github",
    )


def resolve_clone_source(
    repo_url: str,
    sandbox_base_dir: Path,
    *,
    allow_local_fixtures: bool = False,
) -> ParsedGitHubRepo:
    """Validate supported Git repo URL (GitHub/GitLab/Bitbucket/Gitea) or local fixture."""
    raw = (repo_url or "").strip()
    if raw.startswith("file://") or "github.com" in raw.lower():
        validated = validate_clone_source(
            raw,
            sandbox_base_dir,
            allow_local_fixtures=allow_local_fixtures,
        )
        return ParsedGitHubRepo(
            owner=validated.owner,
            repo=validated.repo,
            canonical_url=validated.canonical_url,
            provider="local_fixture" if raw.startswith("file://") else "github",
        )
    parsed = parse_git_repo_url(
        raw,
        sandbox_base_dir=sandbox_base_dir,
        allow_local_fixtures=allow_local_fixtures,
    )
    return ParsedGitHubRepo(
        owner=parsed.owner,
        repo=parsed.repo,
        canonical_url=parsed.canonical_url,
        provider=parsed.provider,
    )


def validate_branch_name(branch: str) -> str:
    candidate = branch.strip()
    if not candidate:
        raise GitHubValidationError("Branch name cannot be empty.")
    if len(candidate) > 255:
        raise GitHubValidationError("Branch name exceeds maximum length of 255 characters.")
    if candidate.startswith("-") or candidate.startswith("/") or candidate.endswith("/"):
        raise GitHubValidationError("Invalid GitHub branch name.")
    if candidate.endswith(".lock") or ".." in candidate or "@{" in candidate or "//" in candidate:
        raise GitHubValidationError("Invalid GitHub branch name.")
    if BRANCH_FORBIDDEN_RE.search(candidate):
        raise GitHubValidationError("Branch name contains invalid characters.")
    return candidate


def _extract_next_link(link_header: str | None) -> str | None:
    if not link_header:
        return None
    for part in link_header.split(","):
        sections = [section.strip() for section in part.split(";")]
        if len(sections) >= 2 and sections[1] == 'rel="next"':
            url = sections[0]
            if url.startswith("<") and url.endswith(">"):
                return url[1:-1]
    return None


def _raise_for_github_status(response: httpx.Response, owner: str, repo: str) -> None:
    if response.status_code == 200:
        return
    if response.status_code == 404:
        raise GitHubAPIError(
            f"Repository '{owner}/{repo}' was not found or is private.",
            status_code=404,
        )
    if response.status_code == 401:
        raise GitHubAPIError("Invalid GITHUB_TOKEN provided for GitHub API.", status_code=401)
    if response.status_code in (403, 429):
        remaining = response.headers.get("X-RateLimit-Remaining")
        if remaining == "0" or response.status_code == 429:
            raise GitHubAPIError(
                "GitHub API rate limit exceeded. Set GITHUB_TOKEN for higher limits.",
                status_code=429,
            )
        raise GitHubAPIError("GitHub API rejected access to this repository.", status_code=403)

    raise GitHubAPIError(
        f"GitHub API error ({response.status_code}) while inspecting '{owner}/{repo}'.",
        status_code=502,
    )


_GITHUB_CIRCUIT_FAILS_KEY = "branchbox:github:circuit_fails"
_GITHUB_CIRCUIT_OPEN_KEY = "branchbox:github:circuit_open"
_LOCAL_CIRCUIT_STATE: dict[str, float] = {"fails": 0.0, "open_until": 0.0}


async def _ensure_github_circuit_closed(redis_client: Redis | None) -> None:
    if redis_client is not None:
        try:
            if await redis_client.exists(_GITHUB_CIRCUIT_OPEN_KEY):
                raise GitHubAPIError(
                    "GitHub API circuit breaker is temporarily open due to upstream failures. Please retry shortly.",
                    status_code=503,
                )
        except GitHubAPIError:
            raise
        except Exception as exc:
            logger.debug("Redis circuit-breaker check skipped: %s", exc)
    if _LOCAL_CIRCUIT_STATE["open_until"] > time.monotonic():
        raise GitHubAPIError(
            "GitHub API circuit breaker is temporarily open due to upstream failures. Please retry shortly.",
            status_code=503,
        )


async def _record_github_outcome(redis_client: Redis | None, *, ok: bool, trip_status: int | None = None) -> None:
    if ok:
        _LOCAL_CIRCUIT_STATE["fails"] = 0.0
        _LOCAL_CIRCUIT_STATE["open_until"] = 0.0
        if redis_client is not None:
            try:
                await redis_client.delete(_GITHUB_CIRCUIT_FAILS_KEY, _GITHUB_CIRCUIT_OPEN_KEY)
            except Exception as exc:
                logger.debug("Redis circuit-breaker reset skipped: %s", exc)
        return
    if trip_status is not None and trip_status not in {429, 500, 502, 503, 504}:
        return
    _LOCAL_CIRCUIT_STATE["fails"] += 1.0
    if _LOCAL_CIRCUIT_STATE["fails"] >= 3:
        _LOCAL_CIRCUIT_STATE["open_until"] = time.monotonic() + 30.0
    if redis_client is not None:
        try:
            fails = int(await redis_client.incr(_GITHUB_CIRCUIT_FAILS_KEY))
            await redis_client.expire(_GITHUB_CIRCUIT_FAILS_KEY, 60)
            if fails >= 3:
                await redis_client.set(_GITHUB_CIRCUIT_OPEN_KEY, "1", ex=30)
        except Exception as exc:
            logger.debug("Redis circuit-breaker increment skipped: %s", exc)


async def _github_get(
    client: httpx.AsyncClient,
    url: str,
    headers: dict[str, str],
    owner: str,
    repo: str,
    *,
    redis_client: Redis | None = None,
) -> httpx.Response:
    """Perform a GitHub GET request and translate transport/DNS/timeout errors into GitHubAPIError."""
    await _ensure_github_circuit_closed(redis_client)
    try:
        resp = await client.get(url, headers=headers)
    except httpx.TimeoutException as exc:
        await _record_github_outcome(redis_client, ok=False, trip_status=504)
        raise GitHubAPIError(
            f"Timed out connecting to GitHub API while inspecting '{owner}/{repo}'. Please try again.",
            status_code=504,
        ) from exc
    except httpx.RequestError as exc:
        await _record_github_outcome(redis_client, ok=False, trip_status=502)
        raise GitHubAPIError(
            f"Network/DNS error reaching GitHub API while inspecting '{owner}/{repo}' ({exc}). "
            "Check connectivity and retry.",
            status_code=502,
        ) from exc
    try:
        _raise_for_github_status(resp, owner, repo)
    except GitHubAPIError as exc:
        if exc.status_code in {429, 502, 503, 504}:
            await _record_github_outcome(redis_client, ok=False, trip_status=exc.status_code)
        raise
    await _record_github_outcome(redis_client, ok=True)
    return resp


async def _cache_repo_preflight(redis_client: Redis | None, owner: str, repo: str, repo_data: dict) -> None:
    if redis_client is None:
        return
    try:
        payload = json.dumps({
            "private": bool(repo_data.get("private", False)),
            "disabled": bool(repo_data.get("disabled", False)),
            "size": repo_data.get("size"),
        })
        await redis_client.set(f"branchbox:preflight:{owner.lower()}:{repo.lower()}", payload, ex=300)
    except Exception as exc:
        logger.debug("GitHub preflight cache write skipped: %s", exc)


async def _list_remote_refs_git(
    clone_url: str,
    *,
    token: str = "",
    provider: ProviderKind | None = None,
) -> set[str] | None:
    """List branch and tag short names using `git ls-remote` without consuming REST API quota."""
    env = os.environ.copy()
    env["GIT_TERMINAL_PROMPT"] = "0"
    auth_args = git_auth_header_args(clone_url, token, provider=provider)
    try:
        proc = await asyncio.create_subprocess_exec(
            "git",
            *auth_args,
            "ls-remote",
            "--heads",
            "--tags",
            "--",
            clone_url,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=env,
        )
        stdout_b, _ = await asyncio.wait_for(proc.communicate(), timeout=15.0)
        if proc.returncode != 0:
            return None
        refs: set[str] = set()
        for line in stdout_b.decode("utf-8", errors="replace").splitlines():
            parts = line.split("\t", 1)
            if len(parts) != 2:
                continue
            ref = parts[1].strip()
            if ref.endswith("^{}"):
                ref = ref[:-3]
            if ref.startswith("refs/heads/"):
                refs.add(ref[len("refs/heads/"):])
            elif ref.startswith("refs/tags/"):
                refs.add(ref[len("refs/tags/"):])
        return refs
    except Exception:
        return None


async def verify_branches_exist(
    parsed: ParsedGitHubRepo,
    branches: list[str],
    *,
    token: str | None = None,
    redis_client: Redis | None = None,
) -> None:
    """Ensure every requested branch or tag exists on the remote before queuing a clone."""
    if not branches:
        return

    if parsed.canonical_url.startswith("file://"):
        refs = await _list_remote_refs_git(parsed.canonical_url)
        if refs is not None:
            missing = [b for b in branches if b not in refs]
            if missing:
                available = ", ".join(sorted(refs)[:10]) or "none"
                raise GitHubValidationError(
                    f"Branch '{missing[0]}' does not exist in local repository '{parsed.repo}' "
                    f"(available: {available})."
                )
        return

    cache_key = f"branchbox:branch_names:{parsed.owner.lower()}:{parsed.repo.lower()}"
    if redis_client is not None:
        try:
            cached_raw = await redis_client.get(cache_key)
            if cached_raw:
                cached_names = set(json.loads(cached_raw))
                if all(b in cached_names for b in branches):
                    return
        except Exception as exc:
            logger.debug("Branch cache read skipped: %s", exc)

    # Prefer `git ls-remote` (fast, zero REST API quota consumption, works for GitHub/GitLab/Bitbucket/Gitea)
    refs = await _list_remote_refs_git(
        parsed.canonical_url,
        token=token or "",
        provider=parsed.provider,
    )
    if refs is not None:
        if redis_client is not None and refs:
            try:
                await redis_client.set(cache_key, json.dumps(sorted(refs)), ex=120)
            except Exception as exc:
                logger.debug("Branch cache write skipped: %s", exc)
        missing = [b for b in branches if b not in refs]
        if missing:
            available = ", ".join(sorted(refs)[:10]) or "none"
            raise GitHubValidationError(
                f"Branch '{missing[0]}' was not found in '{parsed.owner}/{parsed.repo}' "
                f"(available branches: {available})."
            )
        return

    # Fallback to GitHub REST API per-branch check if git ls-remote failed transiently
    headers = {
        "Accept": "application/vnd.github+json",
        "User-Agent": "BranchBox/1.0",
        "X-GitHub-Api-Version": "2022-11-28",
    }
    clean_token = (token or "").strip()
    if clean_token:
        headers["Authorization"] = f"Bearer {clean_token}"

    async with httpx.AsyncClient(timeout=10.0, follow_redirects=False) as client:
        for branch in branches:
            b_q = quote(branch, safe="")
            try:
                resp = await client.get(
                    f"https://api.github.com/repos/{parsed.owner}/{parsed.repo}/branches/{b_q}",
                    headers=headers,
                )
            except httpx.HTTPError:
                return
            if resp.status_code == 404:
                raise GitHubValidationError(
                    f"Branch '{branch}' was not found in '{parsed.owner}/{parsed.repo}'."
                )
            if resp.status_code in (403, 429):
                return


async def check_repo_preflight(
    repo_url: str,
    *,
    sandbox_base_dir: Path,
    token: str | None = None,
    max_repo_size_mb: int = 250,
    allow_local_fixtures: bool = False,
    redis_client: Redis | None = None,
) -> ParsedGitHubRepo:
    """Validate URL policy and check public visibility + size cap before cloning."""
    parsed = resolve_clone_source(
        repo_url,
        sandbox_base_dir,
        allow_local_fixtures=allow_local_fixtures,
    )
    if parsed.canonical_url.startswith("file://") or parsed.provider != "github":
        return parsed

    if redis_client is not None:
        try:
            cached = await redis_client.get(f"branchbox:preflight:{parsed.owner.lower()}:{parsed.repo.lower()}")
            if cached:
                validate_repo_preflight_metadata(
                    json.loads(cached),
                    owner=parsed.owner,
                    repo=parsed.repo,
                    max_repo_size_mb=max_repo_size_mb,
                )
                return parsed
        except SecurityPolicyError:
            raise
        except Exception as exc:
            logger.debug("Preflight cache read skipped: %s", exc)

    headers = {
        "Accept": "application/vnd.github+json",
        "User-Agent": "BranchBox/1.0",
        "X-GitHub-Api-Version": "2022-11-28",
    }
    clean_token = (token or "").strip()
    if clean_token:
        headers["Authorization"] = f"Bearer {clean_token}"

    async with httpx.AsyncClient(timeout=15.0, follow_redirects=False) as client:
        try:
            repo_resp = await _github_get(
                client,
                f"https://api.github.com/repos/{parsed.owner}/{parsed.repo}",
                headers,
                parsed.owner,
                parsed.repo,
            )
            repo_data = repo_resp.json()
        except GitHubAPIError as exc:
            if exc.status_code == 429:
                # GitHub REST API unauthenticated quota exhausted: confirm public reachability via git ls-remote
                refs = await _list_remote_refs_git(parsed.canonical_url)
                if refs is not None:
                    return parsed
            raise

    await _cache_repo_preflight(redis_client, parsed.owner, parsed.repo, repo_data)
    validate_repo_preflight_metadata(
        repo_data,
        owner=parsed.owner,
        repo=parsed.repo,
        max_repo_size_mb=max_repo_size_mb,
    )
    return parsed


async def fetch_branches(
    repo_url: str,
    token: str | None = None,
    *,
    max_repo_size_mb: int = 250,
    redis_client: Redis | None = None,
    cache_ttl_seconds: int = 120,
) -> BranchesResponse:
    parsed_provider = parse_git_repo_url(repo_url)
    parsed = ParsedGitHubRepo(
        owner=parsed_provider.owner,
        repo=parsed_provider.repo,
        canonical_url=parsed_provider.canonical_url,
        provider=parsed_provider.provider,
    )
    if parsed.provider != "github":
        refs = await _list_remote_refs_git(
            parsed.canonical_url,
            token=token or "",
            provider=parsed.provider,
        )
        if refs is None:
            raise GitHubAPIError(
                f"Repository '{parsed.owner}/{parsed.repo}' on {parsed.provider} could not be accessed or is private.",
                status_code=404,
            )
        default_br = "main" if "main" in refs else ("master" if "master" in refs else (sorted(refs)[0] if refs else "main"))
        branch_objs = [
            BranchInfo(name=b, commit_sha="", protected=False)
            for b in sorted(refs, key=lambda name: (0 if name == default_br else 1, name.lower()))
        ]
        return BranchesResponse(
            owner=parsed.owner,
            repo=parsed.repo,
            repo_url=parsed.canonical_url,
            default_branch=default_br,
            branches=branch_objs,
        )
    response_cache_key = f"branchbox:branches_resp:{parsed.owner.lower()}:{parsed.repo.lower()}"
    etag_cache_key = f"branchbox:branches_etag:{parsed.owner.lower()}:{parsed.repo.lower()}"
    cached_resp: BranchesResponse | None = None
    cached_etag: str | None = None

    if redis_client is not None:
        try:
            raw_cached = await redis_client.get(response_cache_key)
            if raw_cached:
                cached_resp = BranchesResponse.model_validate_json(raw_cached)
                fresh_ttl = await redis_client.ttl(response_cache_key)
                # Return immediately if within active cache window
                if fresh_ttl is not None and fresh_ttl > 0:
                    return cached_resp
            cached_etag = await redis_client.get(etag_cache_key)
        except Exception:
            cached_resp = None

    headers = {
        "Accept": "application/vnd.github+json",
        "User-Agent": "BranchBox/1.0",
        "X-GitHub-Api-Version": "2022-11-28",
    }
    clean_token = (token or "").strip()
    if clean_token:
        headers["Authorization"] = f"Bearer {clean_token}"

    await _ensure_github_circuit_closed(redis_client)

    async with httpx.AsyncClient(timeout=15.0, follow_redirects=False) as client:
        repo_resp = await _github_get(
            client,
            f"https://api.github.com/repos/{parsed.owner}/{parsed.repo}",
            headers,
            parsed.owner,
            parsed.repo,
            redis_client=redis_client,
        )
        repo_data = repo_resp.json()

        await _cache_repo_preflight(redis_client, parsed.owner, parsed.repo, repo_data)
        validate_repo_preflight_metadata(
            repo_data,
            owner=parsed.owner,
            repo=parsed.repo,
            max_repo_size_mb=max_repo_size_mb,
        )

        default_branch = str(repo_data.get("default_branch") or "main")

        branches: list[BranchInfo] = []
        next_url: str | None = (
            f"https://api.github.com/repos/{parsed.owner}/{parsed.repo}/branches?per_page=100"
        )
        pages_fetched = 0
        max_pages = 5
        first_etag: str | None = None

        while next_url and pages_fetched < max_pages:
            req_headers = dict(headers)
            if pages_fetched == 0 and cached_etag and cached_resp is not None:
                req_headers["If-None-Match"] = cached_etag
            try:
                raw_resp = await client.get(next_url, headers=req_headers)
            except httpx.TimeoutException as exc:
                await _record_github_outcome(redis_client, ok=False, trip_status=504)
                raise GitHubAPIError(
                    f"Timed out connecting to GitHub API while inspecting '{parsed.owner}/{parsed.repo}'.",
                    status_code=504,
                ) from exc
            except httpx.RequestError as exc:
                await _record_github_outcome(redis_client, ok=False, trip_status=502)
                raise GitHubAPIError(
                    f"Network/DNS error reaching GitHub API while inspecting '{parsed.owner}/{parsed.repo}' ({exc}).",
                    status_code=502,
                ) from exc

            if pages_fetched == 0 and raw_resp.status_code == 304 and cached_resp is not None:
                await _record_github_outcome(redis_client, ok=True)
                return cached_resp

            try:
                _raise_for_github_status(raw_resp, parsed.owner, parsed.repo)
            except GitHubAPIError as exc:
                if exc.status_code in {429, 502, 503, 504}:
                    await _record_github_outcome(redis_client, ok=False, trip_status=exc.status_code)
                raise

            await _record_github_outcome(redis_client, ok=True)
            if pages_fetched == 0:
                first_etag = raw_resp.headers.get("ETag")
            payload = raw_resp.json()
            for item in payload:
                commit = item.get("commit") or {}
                branches.append(
                    BranchInfo(
                        name=str(item["name"]),
                        commit_sha=str(commit.get("sha") or ""),
                        protected=bool(item.get("protected", False)),
                    )
                )
            next_url = _extract_next_link(raw_resp.headers.get("Link"))
            pages_fetched += 1

    branches.sort(
        key=lambda b: (
            0 if b.name == default_branch else 1,
            0 if b.name in {"main", "master"} else 1,
            b.name.lower(),
        )
    )

    result = BranchesResponse(
        owner=parsed.owner,
        repo=parsed.repo,
        repo_url=parsed.canonical_url,
        default_branch=default_branch,
        branches=branches,
    )

    if redis_client is not None:
        try:
            await redis_client.set(response_cache_key, result.model_dump_json(), ex=cache_ttl_seconds)
            if first_etag:
                await redis_client.set(etag_cache_key, first_etag, ex=max(cache_ttl_seconds * 2, 300))
            if branches:
                await redis_client.set(
                    f"branchbox:branch_names:{parsed.owner.lower()}:{parsed.repo.lower()}",
                    json.dumps([b.name for b in branches]),
                    ex=cache_ttl_seconds,
                )
        except Exception as exc:
            logger.debug("Branches list cache write skipped: %s", exc)

    return result
