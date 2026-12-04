import asyncio
import ipaddress
import os
import re
import signal
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

GITHUB_OWNER_RE = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9-]{0,37}[A-Za-z0-9])?$")
GITHUB_REPO_RE = re.compile(r"^[A-Za-z0-9._-]+$")
CONTROL_CHAR_RE = re.compile(r"[\x00-\x1f\x7f]")
MEM_LIMIT_RE = re.compile(r"^\s*(\d+(?:\.\d+)?)\s*([kKmMgG]?[bB]?)?\s*$")

BLOCKED_HOSTS = {
    "localhost",
    "localhost.localdomain",
    "metadata.google.internal",
    "metadata",
    "169.254.169.254",
    "0.0.0.0",
}


class SecurityPolicyError(ValueError):
    """Raised when a repository URL, metadata check, or runtime constraint violates policy."""

    def __init__(self, message: str, status_code: int = 422) -> None:
        super().__init__(message)
        self.status_code = status_code


@dataclass(frozen=True)
class ValidatedGitHubRepo:
    owner: str
    repo: str
    canonical_url: str


def _is_ip_literal(host: str) -> bool:
    cleaned = host.strip().strip("[]")
    if not cleaned:
        return False
    try:
        ipaddress.ip_address(cleaned)
        return True
    except ValueError:
        pass
    # Catch integer / hex / octal single-label IP forms such as 2130706433 or 0x7f000001
    if cleaned.isdigit() or cleaned.lower().startswith("0x"):
        return True
    return False


def validate_github_url(repo_url: str) -> ValidatedGitHubRepo:
    """Strictly allow ONLY https://github.com/<owner>/<repo> URLs."""
    raw = (repo_url or "").strip()
    if not raw:
        raise SecurityPolicyError("Repository URL cannot be empty.", status_code=422)
    if len(raw) > 512 or CONTROL_CHAR_RE.search(raw):
        raise SecurityPolicyError("Repository URL contains invalid characters or length.", status_code=422)

    parsed = urlparse(raw)
    scheme = (parsed.scheme or "").lower()
    if scheme != "https":
        raise SecurityPolicyError(
            f"Blocked URL scheme '{scheme or 'none'}': only https://github.com/<owner>/<repo> is permitted.",
            status_code=422,
        )

    if parsed.username or parsed.password or parsed.params or parsed.query or parsed.fragment:
        raise SecurityPolicyError(
            "Repository URL must not contain credentials, ports, query parameters, or fragments.",
            status_code=422,
        )

    host = (parsed.hostname or "").lower()
    if (
        not host
        or host in BLOCKED_HOSTS
        or host.endswith(".local")
        or host.endswith(".localhost")
        or host.endswith(".internal")
        or _is_ip_literal(host)
    ):
        raise SecurityPolicyError(
            f"Blocked non-public or SSRF-risk host '{host or parsed.netloc}'.",
            status_code=422,
        )

    if parsed.port is not None or parsed.netloc.lower() != "github.com":
        raise SecurityPolicyError(
            "Only public https://github.com/<owner>/<repo> URLs without custom ports are allowed.",
            status_code=422,
        )

    if ".." in parsed.path or "\\" in parsed.path:
        raise SecurityPolicyError("Invalid repository path.", status_code=422)

    segments = [seg for seg in parsed.path.split("/") if seg]
    if len(segments) != 2:
        raise SecurityPolicyError(
            "Repository URL must match https://github.com/<owner>/<repo>.",
            status_code=422,
        )

    owner, repo = segments
    if repo.endswith(".git"):
        repo = repo[:-4]

    if not GITHUB_OWNER_RE.match(owner):
        raise SecurityPolicyError("Invalid GitHub repository owner name.", status_code=422)
    if not repo or repo in {".", ".."} or not GITHUB_REPO_RE.match(repo):
        raise SecurityPolicyError("Invalid GitHub repository name.", status_code=422)

    return ValidatedGitHubRepo(
        owner=owner,
        repo=repo,
        canonical_url=f"https://github.com/{owner}/{repo}",
    )


def validate_clone_source(
    repo_url: str,
    sandbox_base_dir: Path,
    *,
    allow_local_fixtures: bool = False,
) -> ValidatedGitHubRepo:
    """Validate public GitHub repo URL, optionally allowing scoped fixture-* repos under sandbox_base_dir."""
    raw = (repo_url or "").strip()
    if raw.lower().startswith("file://"):
        if not allow_local_fixtures:
            raise SecurityPolicyError(
                "file:// repository URLs are blocked by security policy (only https://github.com/<owner>/<repo> is permitted).",
                status_code=422,
            )
        parsed = urlparse(raw)
        if parsed.netloc not in {"", "localhost"} or parsed.query or parsed.fragment or ".." in parsed.path:
            raise SecurityPolicyError("Invalid local fixture repository URI.", status_code=422)
        candidate = Path(parsed.path).resolve()
        base_resolved = sandbox_base_dir.resolve()
        if (
            not candidate.is_relative_to(base_resolved)
            or candidate == base_resolved
            or not candidate.name.startswith("fixture-")
        ):
            raise SecurityPolicyError(
                f"Local fixtures must use fixture-* directories inside {sandbox_base_dir}.",
                status_code=422,
            )
        if not (candidate / ".git").is_dir():
            raise SecurityPolicyError("Local fixture repository does not contain .git metadata.", status_code=422)
        repo_name = candidate.name
        if not GITHUB_REPO_RE.match(repo_name):
            raise SecurityPolicyError("Invalid fixture repository directory name.", status_code=422)
        return ValidatedGitHubRepo(owner="local", repo=repo_name, canonical_url=f"file://{candidate}")

    return validate_github_url(raw)


def validate_repo_preflight_metadata(
    repo_data: dict[str, Any],
    *,
    owner: str,
    repo: str,
    max_repo_size_mb: int,
) -> None:
    """Verify public visibility and repository size cap before cloning or building."""
    if repo_data.get("private"):
        raise SecurityPolicyError(
            f"Repository '{owner}/{repo}' is private. Only public repositories are supported.",
            status_code=403,
        )
    if repo_data.get("disabled"):
        raise SecurityPolicyError(
            f"Repository '{owner}/{repo}' is disabled on GitHub.",
            status_code=403,
        )

    size_kb = repo_data.get("size")
    max_kb = max_repo_size_mb * 1024
    if isinstance(size_kb, (int, float)) and size_kb > max_kb:
        raise SecurityPolicyError(
            f"Repository '{owner}/{repo}' size ({size_kb / 1024:.1f} MB) exceeds maximum allowed limit ({max_repo_size_mb} MB).",
            status_code=413,
        )


def validate_writable_relative_path(raw_path: str) -> str | None:
    """Validate nested relative writable directory (e.g. 'data/uploads'), rejecting traversal/absolute paths."""
    cleaned = (raw_path or "").strip().replace("\\", "/")
    if not cleaned or "\x00" in cleaned or cleaned.startswith("/"):
        return None
    parts = [p for p in Path(cleaned).parts if p not in {"", "."}]
    if not parts or any(p == ".." or not re.fullmatch(r"[A-Za-z0-9._-]+", p) for p in parts):
        return None
    return "/".join(parts)


def parse_mem_limit_bytes(mem_limit: str) -> int:
    """Parse Docker memory limit string (e.g. '512m', '2g', '64m') to integer bytes."""
    match = MEM_LIMIT_RE.match(mem_limit or "")
    if not match:
        raise SecurityPolicyError(f"Invalid memory limit specification: '{mem_limit}'.", status_code=500)
    value = float(match.group(1))
    unit = (match.group(2) or "b").lower().rstrip("b")
    multipliers = {
        "": 1,
        "k": 1024,
        "m": 1024 * 1024,
        "g": 1024 * 1024 * 1024,
    }
    if unit not in multipliers:
        raise SecurityPolicyError(f"Unsupported memory limit unit in '{mem_limit}'.", status_code=500)
    total = int(value * multipliers[unit])
    if total <= 0:
        raise SecurityPolicyError(f"Memory limit '{mem_limit}' must be positive.", status_code=500)
    return total


async def kill_process_group(proc: asyncio.subprocess.Process) -> None:
    """Terminate an async subprocess and its entire process group safely."""
    if proc.returncode is not None:
        return
    try:
        os.killpg(proc.pid, signal.SIGTERM)
    except (ProcessLookupError, PermissionError, OSError):
        try:
            proc.terminate()
        except ProcessLookupError:
            return
    try:
        await asyncio.wait_for(proc.wait(), timeout=3.0)
        return
    except TimeoutError:
        pass
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except (ProcessLookupError, PermissionError, OSError):
        try:
            proc.kill()
        except ProcessLookupError:
            pass
    try:
        await asyncio.wait_for(proc.wait(), timeout=2.0)
    except TimeoutError:
        pass
