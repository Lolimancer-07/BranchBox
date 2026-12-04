from __future__ import annotations

import asyncio
import base64
import hashlib
import logging
import os
import shutil
import time
from collections.abc import Awaitable, Callable
from pathlib import Path

from app.services.builder import BuildError, _run_streaming_command, shallow_clone_repo

logger = logging.getLogger("branchbox.repo_cache")

_MIRROR_LOCKS: dict[str, asyncio.Lock] = {}


def _get_mirror_lock(key: str) -> asyncio.Lock:
    lock = _MIRROR_LOCKS.get(key)
    if lock is None:
        lock = asyncio.Lock()
        _MIRROR_LOCKS[key] = lock
    return lock


def compute_mirror_key(canonical_url: str, *, owner_scope: str, is_private: bool) -> str:
    """Compute cache key for a repo mirror; isolate private repos strictly per owner."""
    scope = f"priv:{owner_scope}" if is_private else "public"
    raw = f"{canonical_url.rstrip('/')}|{scope}"
    return hashlib.sha256(raw.encode()).hexdigest()[:24]


def _extra_auth_args(clone_url: str, token: str) -> list[str]:
    clean = token.strip()
    if clean and clone_url.startswith("https://github.com/"):
        basic = base64.b64encode(f"x-access-token:{clean}".encode()).decode("ascii")
        return ["-c", f"http.extraHeader=Authorization: Basic {basic}"]
    return []


async def clone_with_mirror_cache(
    *,
    clone_url: str,
    branch: str,
    dest_dir: Path,
    cache_dir: Path,
    owner_scope: str,
    log_cb: Callable[[str], Awaitable[None]],
    token: str = "",
    enabled: bool = True,
    timeout_seconds: int = 60,
    allow_submodules: bool = False,
) -> tuple[str, bool]:
    """Clone branch into dest_dir using a local bare mirror cache when eligible.

    Returns (commit_sha, cache_hit). Never persists tokens inside cached git configs.
    Fails open to direct shallow_clone_repo on mirror error.
    """
    is_private = bool(token.strip())
    is_local_fixture = clone_url.startswith("file://")
    if not enabled or is_local_fixture or allow_submodules:
        sha = await shallow_clone_repo(
            clone_url,
            branch,
            dest_dir,
            log_cb,
            timeout_seconds=timeout_seconds,
            token=token,
            allow_submodules=allow_submodules,
        )
        return sha, False

    mirror_key = compute_mirror_key(clone_url, owner_scope=owner_scope, is_private=is_private)
    mirror_dir = cache_dir / f"{mirror_key}.git"
    lock = _get_mirror_lock(mirror_key)

    env = os.environ.copy()
    env["GIT_TERMINAL_PROMPT"] = "0"
    auth_args = _extra_auth_args(clone_url, token)

    cache_hit = False
    try:
        async with lock:
            await asyncio.to_thread(cache_dir.mkdir, parents=True, exist_ok=True)
            if not (mirror_dir / "HEAD").is_file():
                await log_cb(f"[git-cache] Initializing mirror {mirror_key} for {branch}")
                if mirror_dir.exists():
                    await asyncio.to_thread(shutil.rmtree, mirror_dir, True)
                init_cmd = [
                    "git",
                    *auth_args,
                    "clone",
                    "--bare",
                    "--filter=blob:none",
                    "--single-branch",
                    "--branch",
                    branch,
                    "--",
                    clone_url,
                    str(mirror_dir),
                ]
                rc = await _run_streaming_command(
                    init_cmd,
                    env=env,
                    log_cb=log_cb,
                    timeout_seconds=timeout_seconds,
                    step_label=f"git mirror init ({branch})",
                )
                if rc != 0:
                    await asyncio.to_thread(shutil.rmtree, mirror_dir, True)
                    raise BuildError(f"git mirror init exited with {rc}")
            else:
                cache_hit = True
                await log_cb(f"[git-cache] Updating cached mirror {mirror_key} ({branch})")
                fetch_cmd = [
                    "git",
                    *auth_args,
                    "-C",
                    str(mirror_dir),
                    "fetch",
                    "--prune",
                    "--force",
                    "origin",
                    f"+refs/heads/{branch}:refs/heads/{branch}",
                ]
                rc = await _run_streaming_command(
                    fetch_cmd,
                    env=env,
                    log_cb=log_cb,
                    timeout_seconds=min(30, timeout_seconds),
                    step_label=f"git mirror refresh ({branch})",
                )
                if rc != 0:
                    # Handle tag target cleanly before giving up on mirror
                    tag_cmd = [
                        "git",
                        *auth_args,
                        "-C",
                        str(mirror_dir),
                        "fetch",
                        "--force",
                        "origin",
                        f"refs/tags/{branch}:refs/tags/{branch}",
                    ]
                    rc2 = await _run_streaming_command(
                        tag_cmd,
                        env=env,
                        log_cb=log_cb,
                        timeout_seconds=min(30, timeout_seconds),
                        step_label=f"git mirror tag refresh ({branch})",
                    )
                    if rc2 != 0:
                        await asyncio.to_thread(shutil.rmtree, mirror_dir, True)
                        raise BuildError(f"git mirror refresh exited with {rc}/{rc2}")

            try:
                os.utime(mirror_dir, None)
            except OSError:
                pass

            if dest_dir.exists():
                await asyncio.to_thread(shutil.rmtree, dest_dir, True)
            await asyncio.to_thread(dest_dir.parent.mkdir, parents=True, exist_ok=True)

            # Clone from mirror locally (using --reference-if-able + network origin fallback for filtered blobs)
            clone_cmd = [
                "git",
                *auth_args,
                "clone",
                "--depth",
                "1",
                "--single-branch",
                "--no-tags",
                "--reference-if-able",
                str(mirror_dir),
                "--branch",
                branch,
                "--",
                clone_url,
                str(dest_dir),
            ]
            rc = await _run_streaming_command(
                clone_cmd,
                env=env,
                log_cb=log_cb,
                timeout_seconds=timeout_seconds,
                step_label=f"git clone cached ({branch})",
            )
            if rc != 0:
                raise BuildError(f"git clone using mirror exited with {rc}")

            # Resolve exact HEAD commit SHA
            rev_proc = await asyncio.create_subprocess_exec(
                "git",
                "-C",
                str(dest_dir),
                "rev-parse",
                "HEAD",
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                env=env,
            )
            out_b, err_b = await rev_proc.communicate()
            if rev_proc.returncode != 0:
                raise BuildError(err_b.decode("utf-8", errors="replace").strip() or "rev-parse failed")
            sha = out_b.decode("utf-8", errors="replace").strip()
            await log_cb(f"[git-cache] Checked out {sha[:12]} (mirror_hit={cache_hit})")
            return sha, cache_hit
    except Exception as exc:
        logger.debug("Mirror cache fallback for %s (%s): %s", branch, mirror_key, exc)
        await log_cb(f"[git-cache] Falling back to direct shallow clone ({exc})")
        sha = await shallow_clone_repo(
            clone_url,
            branch,
            dest_dir,
            log_cb,
            timeout_seconds=timeout_seconds,
            token=token,
            allow_submodules=allow_submodules,
        )
        return sha, False


async def cleanup_stale_mirrors(cache_dir: Path, ttl_seconds: int) -> int:
    """Remove unused bare git mirrors older than ttl_seconds."""
    if not cache_dir.is_dir():
        return 0
    now = time.time()

    def _sweep() -> int:
        removed = 0
        for entry in cache_dir.iterdir():
            if not entry.is_dir() or not entry.name.endswith(".git"):
                continue
            try:
                age = now - entry.stat().st_mtime
            except OSError:
                continue
            if age >= ttl_seconds:
                shutil.rmtree(entry, ignore_errors=True)
                removed += 1
        return removed

    return await asyncio.to_thread(_sweep)
