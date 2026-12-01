from dataclasses import dataclass
import json
from pathlib import Path
import re

import httpx
from redis.asyncio import Redis

from app.schemas import BranchInfo, BranchesResponse
from app.services.security_policy import (
    SecurityPolicyError,
    validate_clone_source,
    validate_github_url,
    validate_repo_preflight_metadata,
)

GITHUB_OWNER_RE = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9-]{0,37}[A-Za-z0-9])?$")
GITHUB_REPO_RE = re.compile(r"^[A-Za-z0-9._-]+$")
BRANCH_FORBIDDEN_RE = re.compile(r"[\x00-\x1f\x7f\s~^:?*\[\\]")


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


def parse_github_url(repo_url: str) -> ParsedGitHubRepo:
    validated = validate_github_url(repo_url)
    return ParsedGitHubRepo(
        owner=validated.owner,
        repo=validated.repo,
        canonical_url=validated.canonical_url,
    )


def resolve_clone_source(
    repo_url: str,
    sandbox_base_dir: Path,
    *,
    allow_local_fixtures: bool = False,
) -> ParsedGitHubRepo:
    """Validate GitHub repo URL or scoped local fixture under sandbox_base_dir."""
    validated = validate_clone_source(
        repo_url,
        sandbox_base_dir,
        allow_local_fixtures=allow_local_fixtures,
    )
    return ParsedGitHubRepo(
        owner=validated.owner,
        repo=validated.repo,
        canonical_url=validated.canonical_url,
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


async def _github_get(
    client: httpx.AsyncClient,
    url: str,
    headers: dict[str, str],
    owner: str,
    repo: str,
) -> httpx.Response:
    """Perform a GitHub GET request and translate transport/DNS/timeout errors into GitHubAPIError."""
    try:
        resp = await client.get(url, headers=headers)
    except httpx.TimeoutException as exc:
        raise GitHubAPIError(
            f"Timed out connecting to GitHub API while inspecting '{owner}/{repo}'. Please try again.",
            status_code=504,
        ) from exc
    except httpx.RequestError as exc:
        raise GitHubAPIError(
            f"Network/DNS error reaching GitHub API while inspecting '{owner}/{repo}' ({exc}). "
            "Check connectivity and retry.",
            status_code=502,
        ) from exc
    _raise_for_github_status(resp, owner, repo)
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
    except Exception:
        pass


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
    if parsed.canonical_url.startswith("file://"):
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
        except Exception:
            pass

    headers = {
        "Accept": "application/vnd.github+json",
        "User-Agent": "BranchBox/1.0",
        "X-GitHub-Api-Version": "2022-11-28",
    }
    clean_token = (token or "").strip()
    if clean_token:
        headers["Authorization"] = f"Bearer {clean_token}"

    async with httpx.AsyncClient(timeout=15.0, follow_redirects=False) as client:
        repo_resp = await _github_get(
            client,
            f"https://api.github.com/repos/{parsed.owner}/{parsed.repo}",
            headers,
            parsed.owner,
            parsed.repo,
        )
        repo_data = repo_resp.json()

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
) -> BranchesResponse:
    parsed = parse_github_url(repo_url)
    headers = {
        "Accept": "application/vnd.github+json",
        "User-Agent": "BranchBox/1.0",
        "X-GitHub-Api-Version": "2022-11-28",
    }
    clean_token = (token or "").strip()
    if clean_token:
        headers["Authorization"] = f"Bearer {clean_token}"

    async with httpx.AsyncClient(timeout=15.0, follow_redirects=False) as client:
        repo_resp = await _github_get(
            client,
            f"https://api.github.com/repos/{parsed.owner}/{parsed.repo}",
            headers,
            parsed.owner,
            parsed.repo,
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

        while next_url and pages_fetched < max_pages:
            resp = await _github_get(client, next_url, headers, parsed.owner, parsed.repo)
            payload = resp.json()
            for item in payload:
                commit = item.get("commit") or {}
                branches.append(
                    BranchInfo(
                        name=str(item["name"]),
                        commit_sha=str(commit.get("sha") or ""),
                        protected=bool(item.get("protected", False)),
                    )
                )
            next_url = _extract_next_link(resp.headers.get("Link"))
            pages_fetched += 1

    branches.sort(
        key=lambda b: (
            0 if b.name == default_branch else 1,
            0 if b.name in {"main", "master"} else 1,
            b.name.lower(),
        )
    )

    return BranchesResponse(
        owner=parsed.owner,
        repo=parsed.repo,
        repo_url=parsed.canonical_url,
        default_branch=default_branch,
        branches=branches,
    )
