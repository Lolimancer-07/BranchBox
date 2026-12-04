from __future__ import annotations

import asyncio
import contextlib
import hashlib
import heapq
import json
import logging
import secrets
from collections.abc import AsyncIterator, Awaitable, Callable
from typing import cast

import docker
from docker.errors import DockerException, ImageNotFound
from redis.asyncio import Redis

from app.schemas import DetectedStack
from app.services.env_hydrator import SECRET_KEY_PATTERN

logger = logging.getLogger("branchbox.build_scheduler")

PRIORITY_INTERACTIVE = 0
PRIORITY_COMPARE = 1
PRIORITY_RESTART = 2
PRIORITY_SNAPSHOT = 3
PRIORITY_BACKGROUND = 4

IMG_REFS_KEY_PREFIX = "branchbox:img_refs:"
BUILD_LOCK_KEY_PREFIX = "branchbox:buildlock:"
BUILD_ADMISSION_KEY_PREFIX = "branchbox:buildslot:"
BUILD_SESSION_SLOT_KEY_PREFIX = "branchbox:buildsess:"

_RELEASE_LOCK_LUA = """
if redis.call('get', KEYS[1]) == ARGV[1] then
    return redis.call('del', KEYS[1])
end
return 0
"""


def build_cache_tag(build_key: str) -> str:
    return f"branchbox-cache-{build_key}:latest"


def img_refs_key(image_tag: str) -> str:
    return f"{IMG_REFS_KEY_PREFIX}{image_tag}"


def compute_build_key(
    *,
    canonical_repo_url: str,
    commit_sha: str,
    stack: DetectedStack,
    public_env: dict[str, str],
    owner_id: str,
    is_private: bool,
    prewarmed_base: str | None = None,
) -> str:
    """Compute a deterministic build artifact key that NEVER includes hydrated secret values."""
    safe_services = []
    for svc in stack.services:
        safe_svc_env = {
            k: v
            for k, v in sorted(svc.env.items())
            if not SECRET_KEY_PATTERN.search(k)
        }
        safe_services.append(
            {
                "name": svc.name,
                "cmd": svc.cmd,
                "cwd": svc.cwd,
                "build_cmd": svc.build_cmd,
                "port": svc.port,
                "secondary_ports": sorted(svc.secondary_ports),
                "kind": svc.kind,
                "env": safe_svc_env,
            }
        )

    # Public NEXT_PUBLIC_* URLs are baked into frontend bundles per branch_slug when present
    safe_public_env: dict[str, str] = {}
    if stack.mode == "polyglot_supervisor" and stack.has_node:
        safe_public_env = {
            k: v
            for k, v in sorted(public_env.items())
            if not SECRET_KEY_PATTERN.search(k)
        }

    scope = f"priv:{owner_id}" if is_private else "public"
    payload = {
        "scope": scope,
        "repo": canonical_repo_url.rstrip("/"),
        "commit": commit_sha,
        "mode": stack.mode,
        "root_subdir": stack.root_subdir,
        "dockerfile_path": stack.dockerfile_path,
        "static_root": stack.static_root,
        "profile": stack.resource_profile,
        "npm": stack.node_package_manager,
        "py_ver": stack.python_version_hint,
        "versions": dict(sorted(stack.runtime_versions.items())),
        "apt": sorted(stack.apt_pkgs),
        "setup_cmd": stack.setup_cmd,
        "public_env": safe_public_env,
        "base": prewarmed_base or "",
        "services": safe_services,
    }
    encoded = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()
    return hashlib.sha256(encoded).hexdigest()[:24]


class PriorityBuildScheduler:
    """Fair priority build slot scheduler with per-session concurrency bounds.

    When a Redis client is configured, admission is reserved through Redis
    (`SET NX PX` + per-session counters) so build capacity is enforced across
    orchestrator restarts; otherwise it falls back to the in-process queue.
    """

    def __init__(
        self,
        *,
        max_concurrent: int = 1,
        per_session_limit: int = 2,
        redis_client: Redis | None = None,
        lock_ttl_seconds: int = 900,
    ) -> None:
        self._max_concurrent = max(1, max_concurrent)
        self._per_session_limit = max(1, per_session_limit)
        self._redis = redis_client
        self._lock_ttl_seconds = max(30, lock_ttl_seconds)
        self._active_total = 0
        self._active_per_session: dict[str, int] = {}
        self._seq = 0
        # heap entries: (priority, seq, session_id, future)
        self._waiters: list[tuple[int, int, str, asyncio.Future[None]]] = []

    @property
    def redis(self) -> Redis | None:
        return self._redis

    @property
    def active_count(self) -> int:
        return self._active_total

    @property
    def waiting_count(self) -> int:
        return sum(1 for _, _, _, fut in self._waiters if not fut.done())

    def is_locked(self) -> bool:
        return self._active_total >= self._max_concurrent

    def _can_run(self, session_id: str) -> bool:
        if self._active_total >= self._max_concurrent:
            return False
        return self._active_per_session.get(session_id, 0) < self._per_session_limit

    def _wake_next(self) -> None:
        requeue: list[tuple[int, int, str, asyncio.Future[None]]] = []
        woke = False
        while self._waiters:
            entry = heapq.heappop(self._waiters)
            _, _, sid, fut = entry
            if fut.done():
                continue
            if not woke and self._can_run(sid):
                self._active_total += 1
                self._active_per_session[sid] = self._active_per_session.get(sid, 0) + 1
                fut.set_result(None)
                woke = True
                break
            requeue.append(entry)
        for item in requeue:
            heapq.heappush(self._waiters, item)

    async def _try_acquire_redis_slot(self, session_id: str) -> str | None:
        """Reserve the single global build admission slot in Redis; returns token or None."""
        redis = self.redis
        if redis is None:
            return None
        token = secrets.token_hex(16)
        key = f"{BUILD_ADMISSION_KEY_PREFIX}global"
        acquired = await redis.set(key, token, ex=self._lock_ttl_seconds, nx=True)
        if not acquired:
            return None
        count_key = f"{BUILD_SESSION_SLOT_KEY_PREFIX}{session_id}"
        current = int(await redis.get(count_key) or 0)
        new_count = current + 1
        await redis.set(count_key, str(new_count))
        if new_count > self._per_session_limit:
            await self._release_admission_token(token, session_id)
            return None
        return token

    async def _release_admission_token(self, token: str, session_id: str) -> None:
        redis = self.redis
        if redis is None:
            return
        key = f"{BUILD_ADMISSION_KEY_PREFIX}global"
        released = False
        try:
            released = bool(await cast(Awaitable[object], redis.eval(_RELEASE_LOCK_LUA, 1, key, token)))
        except Exception as exc:
            logger.debug("Build admission release failed: %s", exc)
        if released:
            count_key = f"{BUILD_SESSION_SLOT_KEY_PREFIX}{session_id}"
            current = int(await redis.get(count_key) or 0)
            if current <= 1:
                try:
                    await redis.delete(count_key)
                except Exception as exc:  # pragma: no cover - defensive
                    logger.debug("Build session slot cleanup failed: %s", exc)
            else:
                try:
                    await redis.set(count_key, str(current - 1))
                except Exception as exc:  # pragma: no cover - defensive
                    logger.debug("Build session slot decrement failed: %s", exc)

    @contextlib.asynccontextmanager
    async def slot(self, session_id: str, *, priority: int = PRIORITY_INTERACTIVE) -> AsyncIterator[None]:
        token: str | None = None
        if self.redis is not None:
            token = await self._try_acquire_redis_slot(session_id)
        if token is not None:
            self._active_total += 1
            self._active_per_session[session_id] = self._active_per_session.get(session_id, 0) + 1
            try:
                yield
            finally:
                self._release(session_id)
                await self._release_admission_token(token, session_id)
            return

        if self._can_run(session_id):
            self._active_total += 1
            self._active_per_session[session_id] = self._active_per_session.get(session_id, 0) + 1
        else:
            loop = asyncio.get_running_loop()
            fut: asyncio.Future[None] = loop.create_future()
            self._seq += 1
            heapq.heappush(self._waiters, (priority, self._seq, session_id, fut))
            try:
                await fut
            except BaseException:
                if not fut.done():
                    fut.cancel()
                else:
                    # Slot was granted concurrently right before cancellation
                    self._release(session_id)
                raise

        try:
            yield
        finally:
            self._release(session_id)

    def _release(self, session_id: str) -> None:
        self._active_total = max(0, self._active_total - 1)
        cur = self._active_per_session.get(session_id, 0)
        if cur <= 1:
            self._active_per_session.pop(session_id, None)
        else:
            self._active_per_session[session_id] = cur - 1
        self._wake_next()


class SingleFlightBuildCoordinator:
    """Coalesces identical in-flight builds and reuses cached Docker images via refcounts."""

    def __init__(self, redis_client: Redis, docker_client: docker.DockerClient, *, lock_ttl_seconds: int = 900) -> None:
        self.redis = redis_client
        self.docker = docker_client
        self.lock_ttl_seconds = lock_ttl_seconds
        self._inflight: dict[str, asyncio.Future[str]] = {}

    def _try_reuse_local_image(self, cache_tag: str, instance_img_name: str) -> bool:
        try:
            img = self.docker.images.get(cache_tag)
            repo, tag = instance_img_name.rsplit(":", 1) if ":" in instance_img_name else (instance_img_name, "latest")
            img.tag(repo, tag=tag)
            return True
        except (ImageNotFound, DockerException):
            return False

    def _tag_cache_image(self, instance_img_name: str, cache_tag: str) -> bool:
        try:
            img = self.docker.images.get(instance_img_name)
            repo, tag = cache_tag.rsplit(":", 1) if ":" in cache_tag else (cache_tag, "latest")
            img.tag(repo, tag=tag)
            return True
        except (ImageNotFound, DockerException):
            return False

    async def register_image_ref(self, cache_tag: str, instance_id: str) -> None:
        try:
            await cast(Awaitable[int], self.redis.sadd(img_refs_key(cache_tag), instance_id))
        except Exception as exc:
            logger.debug("Could not register image refcount for %s: %s", cache_tag, exc)

    async def release_instance_refs(self, instance_id: str) -> None:
        try:
            async for key in self.redis.scan_iter(match=f"{IMG_REFS_KEY_PREFIX}*"):
                await cast(Awaitable[int], self.redis.srem(key, instance_id))
        except Exception as exc:
            logger.debug("Could not release image refcount for %s: %s", instance_id, exc)

    async def is_image_referenced(self, cache_tag: str) -> bool:
        try:
            return int(await cast(Awaitable[int], self.redis.scard(img_refs_key(cache_tag)))) > 0
        except Exception:
            return False

    async def execute_or_reuse(
        self,
        *,
        build_key: str,
        instance_id: str,
        instance_img_name: str,
        build_fn: Callable[[], Awaitable[None]],
        log_cb: Callable[[str], Awaitable[None]],
        dedupe_enabled: bool = True,
    ) -> tuple[bool, bool]:
        """Execute build_fn or reuse identical cached/in-flight image.

        Returns (cache_hit, deduped).
        """
        if not dedupe_enabled:
            await build_fn()
            return False, False

        cache_tag = build_cache_tag(build_key)

        # 1. Fast local image cache check
        if await asyncio.to_thread(self._try_reuse_local_image, cache_tag, instance_img_name):
            await self.register_image_ref(cache_tag, instance_id)
            await log_cb(f"[build-cache] Hit cached image {cache_tag} -> {instance_img_name}")
            return True, False

        # 2. In-process single-flight coalesce
        existing_fut = self._inflight.get(build_key)
        if existing_fut is not None:
            await log_cb(f"[build-dedupe] Coalescing onto identical in-flight build {build_key[:12]}...")
            await asyncio.shield(existing_fut)
            if await asyncio.to_thread(self._try_reuse_local_image, cache_tag, instance_img_name):
                await self.register_image_ref(cache_tag, instance_id)
                await log_cb(f"[build-dedupe] Reused coalesced image {cache_tag} -> {instance_img_name}")
                return True, True
            # If the cached tag vanished concurrently, build once cleanly
            await build_fn()
            return False, True

        # 3. Acquire distributed Redis lock across orchestrator workers if available
        loop = asyncio.get_running_loop()
        my_fut: asyncio.Future[str] = loop.create_future()
        self._inflight[build_key] = my_fut

        lock_key = f"{BUILD_LOCK_KEY_PREFIX}{build_key}"
        lock_token = secrets.token_hex(12)
        acquired_lock = False
        try:
            for _ in range(30):
                try:
                    ok = await self.redis.set(lock_key, lock_token, ex=self.lock_ttl_seconds, nx=True)
                    if ok:
                        acquired_lock = True
                        break
                except Exception:
                    break
                # Another worker holds lock: wait briefly and check cache image
                await asyncio.sleep(2.0)
                if await asyncio.to_thread(self._try_reuse_local_image, cache_tag, instance_img_name):
                    await self.register_image_ref(cache_tag, instance_id)
                    if not my_fut.done():
                        my_fut.set_result(cache_tag)
                    await log_cb(f"[build-dedupe] Reused peer-built image {cache_tag}")
                    return True, True

            await build_fn()
            if await asyncio.to_thread(self._tag_cache_image, instance_img_name, cache_tag):
                await self.register_image_ref(cache_tag, instance_id)
            if not my_fut.done():
                my_fut.set_result(cache_tag)
            return False, False
        except BaseException as exc:
            if not my_fut.done():
                my_fut.set_exception(exc)
            raise
        finally:
            self._inflight.pop(build_key, None)
            if acquired_lock:
                try:
                    await cast(
                        Awaitable[object],
                        self.redis.eval(_RELEASE_LOCK_LUA, 1, lock_key, lock_token),
                    )
                except Exception as exc:
                    logger.debug("Build lock release skipped for %s: %s", build_key, exc)
