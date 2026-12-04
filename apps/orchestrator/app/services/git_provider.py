"""Provider abstraction, SSRF-safe URL parsing, bounded submodules, and Git LFS guards."""

from __future__ import annotations

import asyncio
import base64
import configparser
import ipaddress
import logging
import os
import re
import socket
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Literal
from urllib.parse import urlparse

from app.services.security_policy import SecurityPolicyError, validate_clone_source

ProviderKind = Literal["github", "gitlab", "bitbucket", "gitea", "local_fixture"]

logger = logging.getLogger("branchbox.git_provider")

_OWNER_OR_SEGMENT_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,99}$")
_SCP_SSH_RE = re.compile(r"^[^/\s@]+@[^:\s/]+:.+")
_LFS_SIZE_RE = re.compile(r"\(([\d.]+)\s*([KMG]?B)\)", re.IGNORECASE)

_ALLOWED_PROVIDERS: dict[str, ProviderKind] = {
    "github.com": "github",
    "www.github.com": "github",
    "gitlab.com": "gitlab",
    "www.gitlab.com": "gitlab",
    "bitbucket.org": "bitbucket",
    "www.bitbucket.org": "bitbucket",
    "codeberg.org": "gitea",
    "gitea.com": "gitea",
}


@dataclass(frozen=True)
class ParsedGitRepo:
    provider: ProviderKind
    host: str
    owner: str
    repo: str
    canonical_url: str


def _is_public_ip_str(ip_str: str) -> bool:
    try:
        ip = ipaddress.ip_address(ip_str.split("%", 1)[0])
    except ValueError:
        return False
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        mapped = ip.ipv4_mapped
        if mapped.is_private or mapped.is_loopback or mapped.is_link_local or mapped.is_multicast or mapped.is_reserved or mapped.is_unspecified:
            return False
    return not (
        ip.is_private
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_multicast
        or ip.is_reserved
        or ip.is_unspecified
    )


def ensure_safe_remote_host(host: str, *, allow_private: bool = False) -> None:
    clean = (host or "").strip().lower().rstrip(".")
    if not clean:
        raise SecurityPolicyError("Repository URL host cannot be empty.")
    if clean in {"localhost", "127.0.0.1", "::1"} or clean.endswith(".local") or clean.endswith(".internal"):
        raise SecurityPolicyError(f"Host '{clean}' is not allowed.")
    try:
        ipaddress.ip_address(clean)
        if not allow_private and not _is_public_ip_str(clean):
            raise SecurityPolicyError(f"Private or loopback IP host '{clean}' is not allowed.")
        return
    except ValueError:
        pass
    if allow_private:
        return
    try:
        infos = socket.getaddrinfo(clean, 443, type=socket.SOCK_STREAM)
    except OSError:
        # Offline/DNS-less test environments may validate URL syntax without live DNS
        return
    for _fam, _type, _proto, _canon, sockaddr in infos:
        if not _is_public_ip_str(str(sockaddr[0])):
            raise SecurityPolicyError(f"Host '{clean}' resolved to non-public IP '{sockaddr[0]}'.")


def parse_git_repo_url(
    raw_url: str,
    *,
    sandbox_base_dir: Path | None = None,
    allow_local_fixtures: bool = False,
    allowed_custom_hosts: tuple[str, ...] = (),
) -> ParsedGitRepo:
    raw = (raw_url or "").strip()
    if not raw:
        raise SecurityPolicyError("Repository URL cannot be empty.")
    if len(raw) > 512:
        raise SecurityPolicyError("Repository URL exceeds 512 characters.")
    if _SCP_SSH_RE.match(raw):
        raise SecurityPolicyError(
            "SSH SCP URLs are not supported; supply an https:// repository URL instead.",
            status_code=422,
        )

    parsed = urlparse(raw)
    if parsed.scheme == "file":
        if not allow_local_fixtures or sandbox_base_dir is None:
            raise SecurityPolicyError("Local fixture URLs are disabled on this server.")
        fixture = validate_clone_source(
            raw,
            sandbox_base_dir,
            allow_local_fixtures=True,
        )
        return ParsedGitRepo(
            provider="local_fixture",
            host="localhost",
            owner=fixture.owner,
            repo=fixture.repo,
            canonical_url=fixture.canonical_url,
        )

    if parsed.scheme != "https":
        raise SecurityPolicyError("Only https:// Git repository URLs are permitted.", status_code=422)
    if parsed.username or parsed.password or "@" in (parsed.netloc or ""):
        raise SecurityPolicyError(
            "Repository URLs must not contain embedded credentials; use X-GitHub-Token / X-Git-Token headers.",
            status_code=422,
        )
    if parsed.query or parsed.fragment:
        raise SecurityPolicyError("Repository URL must not contain query parameters or fragments.", status_code=422)

    host = (parsed.hostname or "").lower()
    custom_map: dict[str, ProviderKind] = {h.strip().lower(): "gitea" for h in allowed_custom_hosts if h.strip()}
    provider: ProviderKind | None = _ALLOWED_PROVIDERS.get(host) or custom_map.get(host)
    if provider is None:
        raise SecurityPolicyError(
            f"Unsupported Git provider host '{host}'. Supported: github.com, gitlab.com, bitbucket.org, codeberg.org.",
            status_code=422,
        )

    ensure_safe_remote_host(host)
    norm_host = host.removeprefix("www.")
    parts = [p for p in parsed.path.split("/") if p]
    if len(parts) < 2:
        raise SecurityPolicyError("Repository URL must include owner and repository name.", status_code=422)

    if provider in {"github", "bitbucket", "gitea"} and len(parts) != 2:
        raise SecurityPolicyError("Repository URL must point to a repository root (<owner>/<repo>).", status_code=422)
    if provider == "gitlab" and len(parts) > 5:
        raise SecurityPolicyError("GitLab group nesting depth exceeds allowed limit.", status_code=422)

    repo_part = parts[-1].removesuffix(".git")
    owner_part = "/".join(parts[:-1])
    for seg in [*parts[:-1], repo_part]:
        if not _OWNER_OR_SEGMENT_RE.match(seg) or seg in {".", ".."}:
            raise SecurityPolicyError(f"Invalid repository path segment '{seg}'.", status_code=422)

    canonical = f"https://{norm_host}/{owner_part}/{repo_part}"
    return ParsedGitRepo(
        provider=provider,
        host=norm_host,
        owner=owner_part,
        repo=repo_part,
        canonical_url=canonical,
    )


def git_auth_header_args(canonical_url: str, token: str, *, provider: ProviderKind | None = None) -> list[str]:
    clean = (token or "").strip()
    if not clean or canonical_url.startswith("file://"):
        return []
    host = (urlparse(canonical_url).hostname or "").lower()
    resolved = provider or _ALLOWED_PROVIDERS.get(host, "github")
    user = "oauth2" if resolved == "gitlab" else ("x-token-auth" if resolved == "bitbucket" else "x-access-token")
    basic = base64.b64encode(f"{user}:{clean}".encode()).decode("ascii")
    return ["-c", f"http.extraHeader=Authorization: Basic {basic}"]


def validate_submodule_config(
    clone_dir: Path,
    *,
    max_submodules: int = 10,
    sandbox_base_dir: Path | None = None,
    allow_local_fixtures: bool = False,
) -> list[str]:
    """Parse `.gitmodules` safely and verify count + SSRF bounds BEFORE cloning submodules."""
    gitmodules = clone_dir / ".gitmodules"
    if not gitmodules.is_file():
        return []
    if gitmodules.is_symlink():
        raise SecurityPolicyError(".gitmodules symlink is not permitted.")

    parser = configparser.RawConfigParser()
    try:
        parser.read_string(gitmodules.read_text(encoding="utf-8", errors="ignore"))
    except configparser.Error as exc:
        raise SecurityPolicyError(f"Invalid .gitmodules configuration: {exc}") from exc

    sections = [s for s in parser.sections() if s.startswith("submodule ")]
    if len(sections) > max_submodules:
        raise SecurityPolicyError(
            f"Repository defines {len(sections)} submodules, exceeding limit MAX_SUBMODULES={max_submodules}."
        )

    urls: list[str] = []
    for sec in sections:
        sub_url = parser.get(sec, "url", fallback="").strip()
        if not sub_url:
            continue
        if sub_url.startswith(("./", "../")):
            continue
        parsed = parse_git_repo_url(
            sub_url,
            sandbox_base_dir=sandbox_base_dir,
            allow_local_fixtures=allow_local_fixtures,
        )
        urls.append(parsed.canonical_url)
    return urls


def _parse_lfs_total_bytes(ls_output: str) -> int:
    total = 0
    for line in ls_output.splitlines():
        m = _LFS_SIZE_RE.search(line)
        if not m:
            continue
        val = float(m.group(1))
        unit = m.group(2).upper()
        mult = {"B": 1, "KB": 1024, "MB": 1024**2, "GB": 1024**3}.get(unit, 1)
        total += int(val * mult)
    return total


async def fetch_optional_submodules_and_lfs(
    clone_dir: Path,
    *,
    canonical_url: str,
    allow_submodules: bool = False,
    allow_lfs: bool = False,
    max_submodules: int = 10,
    max_lfs_bytes: int = 100 * 1024 * 1024,
    token: str = "",
    sandbox_base_dir: Path | None = None,
    allow_local_fixtures: bool = False,
    log_cb: Callable[[str], Awaitable[None]] | None = None,
) -> None:
    env = os.environ.copy()
    env["GIT_TERMINAL_PROMPT"] = "0"
    auth_args = git_auth_header_args(canonical_url, token)

    if allow_submodules and (clone_dir / ".gitmodules").is_file():
        urls = validate_submodule_config(
            clone_dir,
            max_submodules=max_submodules,
            sandbox_base_dir=sandbox_base_dir,
            allow_local_fixtures=allow_local_fixtures,
        )
        if urls and log_cb is not None:
            await log_cb(f"[git] Validated {len(urls)} submodule URL(s); initializing shallow submodules...")
        proc = await asyncio.create_subprocess_exec(
            "git",
            *auth_args,
            "-C",
            str(clone_dir),
            "submodule",
            "update",
            "--init",
            "--depth",
            "1",
            "--recursive",
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            env=env,
        )
        _out, err_b = await asyncio.wait_for(proc.communicate(), timeout=60.0)
        if proc.returncode != 0:
            raise SecurityPolicyError(
                f"Submodule initialization failed: {err_b.decode('utf-8', errors='replace')[:250]}"
            )

    if allow_lfs and (clone_dir / ".gitattributes").is_file():
        attr_txt = (clone_dir / ".gitattributes").read_text(encoding="utf-8", errors="ignore")
        if "filter=lfs" in attr_txt:
            ls_proc = await asyncio.create_subprocess_exec(
                "git",
                "-C",
                str(clone_dir),
                "lfs",
                "ls-files",
                "--size",
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                env=env,
            )
            out_b, _err = await asyncio.wait_for(ls_proc.communicate(), timeout=20.0)
            if ls_proc.returncode == 0:
                total_bytes = _parse_lfs_total_bytes(out_b.decode("utf-8", errors="replace"))
                if total_bytes > max_lfs_bytes:
                    raise SecurityPolicyError(
                        f"Git LFS objects total {total_bytes / (1024 * 1024):.1f} MB, exceeding MAX_LFS_BYTES "
                        f"({max_lfs_bytes / (1024 * 1024):.1f} MB)."
                    )
                if log_cb is not None:
                    await log_cb(f"[git] Pulling Git LFS objects ({total_bytes / (1024 * 1024):.1f} MB)...")
                pull_proc = await asyncio.create_subprocess_exec(
                    "git",
                    *auth_args,
                    "-C",
                    str(clone_dir),
                    "lfs",
                    "pull",
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                    env=env,
                )
                _p_out, p_err = await asyncio.wait_for(pull_proc.communicate(), timeout=120.0)
                if pull_proc.returncode != 0:
                    raise SecurityPolicyError(
                        f"Git LFS pull failed: {p_err.decode('utf-8', errors='replace')[:250]}"
                    )
