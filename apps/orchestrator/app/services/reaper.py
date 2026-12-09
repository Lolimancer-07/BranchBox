import asyncio
import logging
import shutil
import time
from collections.abc import Awaitable
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, cast

import docker
from docker.errors import APIError

from app.config import Settings
from app.services.build_scheduler import IMG_REFS_KEY_PREFIX
from app.services.repo_cache import cleanup_stale_mirrors
from app.services.sandbox_manager import SandboxManager
from app.services.security_policy import parse_mem_limit_bytes

if TYPE_CHECKING:
    from app.services.session_orchestrator import SessionOrchestrator

logger = logging.getLogger(__name__)


class SandboxReaper:
    """Activity-aware idle reaper, max-lifetime enforcer, orphan cleaner, and 75% disk GC."""

    def __init__(
        self,
        settings: Settings,
        docker_client: docker.DockerClient,
        sandbox_manager: SandboxManager,
        session_orchestrator: "SessionOrchestrator",
        project_service: Any | None = None,
    ) -> None:
        self.settings = settings
        self.docker = docker_client
        self.sandbox_manager = sandbox_manager
        self.orchestrator = session_orchestrator
        self.project_service = project_service
        self._task: asyncio.Task[None] | None = None
        self.last_gc_at: str | None = None
        self.last_gc_summary: str | None = None

    def start(self) -> None:
        if self._task is None or self._task.done():
            self._task = asyncio.create_task(self._loop(), name="branchbox-idle-reaper")

    async def stop(self) -> None:
        if self._task is not None and not self._task.done():
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)

    @staticmethod
    def _parse_iso_epoch(raw: str | None) -> float | None:
        if not raw:
            return None
        try:
            normalized = raw.strip().replace("Z", "+00:00")
            if "." in normalized and "+" in normalized:
                head, tail = normalized.split(".", 1)
                frac, tz = tail.split("+", 1)
                normalized = f"{head}.{frac[:6]}+{tz}"
            return datetime.fromisoformat(normalized).timestamp()
        except ValueError:
            return None

    @classmethod
    def _parse_created_epoch(cls, labels: dict[str, str], created_iso: str) -> float | None:
        raw_label = labels.get("branchbox.created_at")
        if raw_label:
            try:
                return float(raw_label)
            except ValueError:
                pass
        return cls._parse_iso_epoch(created_iso)

    def get_disk_metrics(self) -> dict[str, Any]:
        target_path = Path(self.settings.disk_monitor_path)
        if not target_path.exists():
            target_path = self.settings.sandbox_base_dir if self.settings.sandbox_base_dir.exists() else Path("/")
        usage = shutil.disk_usage(target_path)
        gb = 1024.0 ** 3
        used_pct = round((usage.used / usage.total) * 100.0, 2) if usage.total > 0 else 0.0
        return {
            "disk_path": str(target_path),
            "disk_total_gb": round(usage.total / gb, 2),
            "disk_used_gb": round(usage.used / gb, 2),
            "disk_free_gb": round(usage.free / gb, 2),
            "disk_used_percent": used_pct,
            "disk_gc_threshold_percent": self.settings.disk_gc_threshold_percent,
            "last_gc_at": self.last_gc_at,
            "last_gc_summary": self.last_gc_summary,
        }

    async def _prune_unused_branchbox_images(self, *, force_cache_prune: bool = False) -> int:
        referenced_cache_tags: set[str] = set()
        try:
            async for key in self.orchestrator.redis.scan_iter(match=f"{IMG_REFS_KEY_PREFIX}*"):
                cnt = int(await cast(Awaitable[int], self.orchestrator.redis.scard(key)))
                if cnt > 0:
                    referenced_cache_tags.add(key.split("branchbox:img_refs:", 1)[1])
        except Exception as exc:
            logger.debug("Cache image refcount scan skipped: %s", exc)

        cache_ttl_seconds = self.settings.cache_image_ttl_seconds
        now_epoch = time.time()

        def _prune() -> int:
            in_use_image_ids: set[str] = set()
            for container in self.docker.containers.list(all=True):
                try:
                    in_use_image_ids.add(str(container.image.id))
                except Exception as exc:
                    logger.debug("Could not resolve image ID for container: %s", exc)

            removed = 0
            for image in self.docker.images.list():
                tags = image.tags or []
                labels = getattr(image, "labels", None) or {}
                # Protect pre-warmed base images, trusted tap sidecar, and refcounted cached build images
                if labels.get("branchbox.prewarmed") == "true" or labels.get("branchbox.role") == "deploy":
                    continue
                if any(
                    t == "branchbox-tap:latest"
                    or t.startswith("branchbox-base-")
                    or t.startswith("branchbox-proj-")
                    or t.startswith("deploy-")
                    or "/deploy-" in t
                    for t in tags
                ):
                    continue
                if any(t in referenced_cache_tags for t in tags):
                    continue
                if any(t.startswith("branchbox-cache-") for t in tags) and not force_cache_prune and cache_ttl_seconds > 0:
                    attrs = getattr(image, "attrs", None) or {}
                    created_epoch = self._parse_created_epoch(labels, str(attrs.get("Created", "")))
                    if created_epoch is None or (now_epoch - created_epoch) < cache_ttl_seconds:
                        continue
                is_branchbox = any(t.startswith("branchbox-") and not t.startswith("branchbox-tap") for t in tags)
                if not is_branchbox:
                    continue
                if str(image.id) in in_use_image_ids:
                    continue
                try:
                    self.docker.images.remove(image=image.id, force=True)
                    removed += 1
                except APIError:
                    pass

            # Remove dangling untagged build artifacts created by multi-stage polyglot builds
            try:
                self.docker.images.prune(filters={"dangling": True})
            except APIError:
                pass
            return removed

        return await asyncio.to_thread(_prune)

    async def _run_builder_prune(self) -> str:
        def _prune() -> str:
            try:
                keep_bytes = parse_mem_limit_bytes(self.settings.disk_builder_keep_storage)
            except Exception:
                keep_bytes = 15 * 1024 * 1024 * 1024
            try:
                res = self.docker.api.prune_builds(keep_storage=keep_bytes)
                reclaimed = int((res or {}).get("SpaceReclaimed") or 0)
                return f"builder prune reclaimed {reclaimed / (1024 * 1024):.1f}MB"
            except Exception as exc:
                return f"builder prune skipped: {str(exc)[:100]}"

        return await asyncio.to_thread(_prune)

    async def _sweep_stale_dirs(self, min_age_seconds: int) -> int:
        base_dir = self.settings.sandbox_base_dir
        if not base_dir.exists():
            return 0
        now_epoch = time.time()

        def _find() -> tuple[list[Path], list[Path]]:
            stale_dirs: list[Path] = []
            stale_upload_files: list[Path] = []
            for entry in base_dir.iterdir():
                if not entry.is_dir():
                    continue
                if entry.name == ".uploads":
                    upload_ttl = max(600, min_age_seconds)
                    try:
                        for up_entry in entry.iterdir():
                            if not up_entry.is_file():
                                continue
                            try:
                                if (now_epoch - up_entry.stat().st_mtime) >= upload_ttl:
                                    stale_upload_files.append(up_entry)
                            except OSError:
                                continue
                    except OSError:
                        continue
                    continue
                if self.orchestrator.has_active_session_tasks(entry.name):
                    continue
                try:
                    age = now_epoch - entry.stat().st_mtime
                except OSError:
                    continue
                if entry.name.startswith("fixture-") and age < max(600, min_age_seconds):
                    continue
                if age >= min_age_seconds:
                    stale_dirs.append(entry)
            return stale_dirs, stale_upload_files

        removed = 0
        stale_dirs, stale_upload_files = await asyncio.to_thread(_find)
        for stale_dir in stale_dirs:
            await asyncio.to_thread(shutil.rmtree, stale_dir, True)
            removed += 1
        for stale_file in stale_upload_files:
            try:
                await asyncio.to_thread(stale_file.unlink, True)
                removed += 1
            except OSError:
                pass
        return removed

    async def run_disk_gc(self, *, force: bool = False) -> bool:
        metrics = self.get_disk_metrics()
        used_pct = float(metrics["disk_used_percent"])
        if not force and used_pct < self.settings.disk_gc_threshold_percent:
            return False

        evicted_sessions = 0
        oldest_sid = await self.orchestrator.find_oldest_active_session_id()
        if oldest_sid:
            await self.orchestrator.delete_session(
                oldest_sid,
                reason=f"Sandbox evicted by disk pressure garbage collector ({used_pct:.1f}% >= {self.settings.disk_gc_threshold_percent}%).",
            )
            evicted_sessions += 1

        pruned_imgs = await self._prune_unused_branchbox_images(force_cache_prune=True)
        removed_dirs = await self._sweep_stale_dirs(min_age_seconds=60)
        builder_note = await self._run_builder_prune()

        after_metrics = self.get_disk_metrics()
        self.last_gc_at = datetime.now(UTC).isoformat()
        self.last_gc_summary = (
            f"disk {used_pct:.1f}%->{after_metrics['disk_used_percent']:.1f}% | "
            f"evicted={evicted_sessions}, images={pruned_imgs}, dirs={removed_dirs}, {builder_note}"
        )
        return True

    async def reap_expired_sandboxes(self) -> int:
        idle_ttl_seconds = self.settings.sandbox_idle_ttl_minutes * 60
        max_lifetime_seconds = self.settings.sandbox_max_lifetime_minutes * 60
        now_epoch = time.time()
        reaped = 0
        redis_client = self.orchestrator.redis

        # 1. Activity-aware sweep of active Redis sessions
        active_session_ids: set[str] = set()
        active_instance_ids: set[str] = set()
        async for key in redis_client.scan_iter(match="branchbox:session:*"):
            sid = key.removeprefix("branchbox:session:")
            session = await self.orchestrator.get_session(sid)
            if session is None:
                continue
            if session.status == "stopped":
                continue

            active_session_ids.add(sid)
            for inst in session.instances:
                active_instance_ids.add(inst.instance_id)
            created_epoch = self._parse_iso_epoch(session.created_at) or now_epoch
            max_exp_epoch = self._parse_iso_epoch(session.max_expires_at) or (
                created_epoch + max_lifetime_seconds
            )
            session_exp_epoch = self._parse_iso_epoch(session.expires_at) or (
                created_epoch + idle_ttl_seconds
            )
            session_act_epoch = self._parse_iso_epoch(session.last_activity_at) or created_epoch

            tap_raw = await redis_client.get(self.orchestrator.activity_key(sid))
            tap_act_epoch = self._parse_iso_epoch(tap_raw) or 0.0
            latest_act_epoch = max(created_epoch, session_act_epoch, tap_act_epoch)

            effective_idle_deadline = min(
                max_exp_epoch,
                max(session_exp_epoch, latest_act_epoch + idle_ttl_seconds),
            )

            # Keep session expiry metadata synchronized with live tap activity
            if latest_act_epoch > session_act_epoch + 5.0 or effective_idle_deadline > session_exp_epoch + 5.0:
                await self.orchestrator.sync_session_activity(
                    sid,
                    last_activity_iso=datetime.fromtimestamp(latest_act_epoch, tz=UTC).isoformat(),
                    expires_iso=datetime.fromtimestamp(effective_idle_deadline, tz=UTC).isoformat(),
                )

            # Persistent workspaces transition from running -> sleeping via ProjectService rather than deletion.
            if session.persistent_project_id:
                if latest_act_epoch > session_act_epoch + 5.0:
                    await self.orchestrator.sync_session_activity(
                        sid,
                        last_activity_iso=datetime.fromtimestamp(latest_act_epoch, tz=UTC).isoformat(),
                        expires_iso=datetime.fromtimestamp(effective_idle_deadline, tz=UTC).isoformat(),
                    )
                continue

            if now_epoch >= max_exp_epoch:
                await self.orchestrator.delete_session(
                    sid,
                    reason=(
                        f"Sandbox terminated after reaching {self.settings.sandbox_max_lifetime_minutes}m "
                        "hard maximum lifetime."
                    ),
                )
                reaped += 1
                active_session_ids.discard(sid)
            elif now_epoch >= effective_idle_deadline and not self.orchestrator.is_session_building(sid):
                await self.orchestrator.delete_session(
                    sid,
                    reason=(
                        f"Sandbox reaped after {self.settings.sandbox_idle_ttl_minutes}m of user inactivity."
                    ),
                )
                reaped += 1
                active_session_ids.discard(sid)

        # 1b. Reconcile O(1) active-instance capacity set so crashes never cause counter drift
        if active_instance_ids:
            tmp_key = "branchbox:active_instances:reconcile"
            await redis_client.delete(tmp_key)
            await cast(Awaitable[int], redis_client.sadd(tmp_key, *active_instance_ids))
            await redis_client.rename(tmp_key, "branchbox:active_instances")
        else:
            await redis_client.delete("branchbox:active_instances")

        # 1c. Auto-sleep idle persistent workspaces (preserve /workspace volumes & DB records)
        if self.project_service is not None:
            reaped += await self.project_service.reap_idle_workspaces()

        # 2. Sweep orphaned managed containers (no active session or exceeded idle TTL)
        def _find_orphan_containers() -> tuple[set[str], list[tuple[str, str | None]]]:
            stale_sids: set[str] = set()
            orphan_containers: list[tuple[str, str | None]] = []
            containers = self.docker.containers.list(
                all=True,
                filters={"label": ["branchbox.managed=true"]},
            )
            for c in containers:
                labels = c.labels or {}
                role = str(labels.get("branchbox.role") or "")
                if role == "deploy" or labels.get("branchbox.deployment_id") or labels.get("branchbox.release_id"):
                    # Production deploy containers and their attached tap proxies are managed exclusively by DeployService.
                    continue
                sid = labels.get("branchbox.session_id")
                iid = labels.get("branchbox.instance_id")
                if sid and sid in active_session_ids:
                    continue
                created_epoch = self._parse_created_epoch(labels, str(c.attrs.get("Created", "")))
                if created_epoch is None or (now_epoch - created_epoch) < idle_ttl_seconds:
                    continue
                if sid:
                    stale_sids.add(sid)
                else:
                    orphan_containers.append((c.name or c.id, iid))
            return stale_sids, orphan_containers

        stale_sids, orphan_containers = await asyncio.to_thread(_find_orphan_containers)
        for sid in stale_sids:
            await self.orchestrator.delete_session(
                sid,
                reason=f"Orphaned sandbox containers cleaned after {self.settings.sandbox_idle_ttl_minutes}m TTL.",
            )
            reaped += 1

        for cname, iid in orphan_containers:
            await self.sandbox_manager.remove_container_if_exists(cname)
            if iid:
                await self.sandbox_manager.cleanup_instance_resources(iid)
            reaped += 1

        # 3. Sweep orphaned isolated Docker networks (branchbox-iso-*)
        def _find_expired_networks() -> list[str]:
            expired_nets: list[str] = []
            networks = self.docker.networks.list(filters={"label": ["branchbox.managed=true"]})
            for net in networks:
                name = str(net.name or "")
                if not name.startswith("branchbox-iso-"):
                    continue
                labels = net.attrs.get("Labels") or {}
                sid = labels.get("branchbox.session_id")
                if sid and sid in active_session_ids:
                    continue
                created_epoch = self._parse_created_epoch(labels, str(net.attrs.get("Created", "")))
                if created_epoch is not None and (now_epoch - created_epoch) >= idle_ttl_seconds:
                    expired_nets.append(name)
            return expired_nets

        for net_name in await asyncio.to_thread(_find_expired_networks):
            if await self.sandbox_manager.teardown_isolated_network(net_name):
                reaped += 1

        # 4. Sweep stale /tmp/branchbox-sandboxes/<session_id> directories and expired git mirrors
        reaped += await self._sweep_stale_dirs(min_age_seconds=idle_ttl_seconds)
        if self.settings.git_mirror_cache_enabled:
            reaped += await cleanup_stale_mirrors(
                self.settings.git_mirror_cache_dir,
                self.settings.git_mirror_ttl_seconds,
            )

        # 5. Sweep stale Redis tap streams, delta buffers, ignore keys, and activity keys
        stale_keys: list[str] = []
        for pattern in (
            "branchbox:tap:*",
            "branchbox:deltas:*",
            "branchbox:ignore_keys:*",
            "branchbox:activity:*",
        ):
            async for key in redis_client.scan_iter(match=pattern):
                parts = key.split(":")
                if len(parts) < 3:
                    continue
                sid = parts[2]
                if sid in active_session_ids or self.orchestrator.has_active_session_tasks(sid):
                    continue
                sess = await self.orchestrator.get_session(sid)
                if sess is None or sess.status == "stopped":
                    stale_keys.append(key)

        async for key in redis_client.scan_iter(match="branchbox:upstream_port:*"):
            iid = key.removeprefix("branchbox:upstream_port:")
            if iid not in active_instance_ids:
                stale_keys.append(key)

        if stale_keys:
            await redis_client.delete(*set(stale_keys))
            reaped += len(stale_keys)

        # 6. Check disk threshold & trigger GC when >= 75%
        await self.run_disk_gc(force=False)

        # 7. Sync deployment health states (crash / OOM / Sablier sleep-wake)
        deploy_svc = getattr(self.project_service, "_deploy_service", None) if self.project_service else None
        if deploy_svc is not None:
            try:
                await deploy_svc.sync_deployment_health_states()
            except Exception as exc:
                logger.debug("Deployment health sync skipped: %s", exc)
        return reaped

    async def _loop(self) -> None:
        while True:
            try:
                await asyncio.sleep(self.settings.reaper_interval_seconds)
                await self.reap_expired_sandboxes()
            except asyncio.CancelledError:
                raise
            except Exception:
                await asyncio.sleep(5)
