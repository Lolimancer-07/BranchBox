import asyncio
import base64
import json
import logging
import secrets
import shutil
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import cast
from urllib.parse import urlparse

import docker
import httpx
from docker.errors import APIError
from redis.asyncio import Redis

from app.config import Settings
from app.schemas import (
    BranchInstance,
    BranchStatus,
    BuildMode,
    DeleteSessionResponse,
    DetectedStack,
    DiffFileContent,
    DiffResponse,
    ExtendSessionResponse,
    ReplayRequest,
    ResourceMetrics,
    ResourceProfile,
    RestartBranchResponse,
    RuntimeDeltaEvent,
    SandboxSession,
    SecurityPosture,
    ServiceHealth,
    ServiceSpec,
    SessionAggregateStatus,
    SessionServicesResponse,
    TapEvent,
)
from app.services.backing_services import detect_backing_requirements
from app.services.builder import (
    BuildError,
    build_fast_standard_image,
    build_native_dockerfile_image,
    build_polyglot_image,
    build_recipe_image,
    build_sandbox_slug,
    build_static_html_image,
    build_with_nixpacks,
    can_use_fast_standard,
    inspect_nixpacks_plan,
    select_prewarmed_base_image,
    shallow_clone_repo,
)
from app.services.detector import BranchboxConfigError, detect_stack
from app.services.diff_comparator import (
    DiffComparator,
    compare_tap_events,
    deltas_list_key,
    get_session_ignore_keys,
    ignore_keys_redis_key,
    set_session_ignore_keys,
    tap_stream_key,
)
from app.services.diff_service import get_branch_diff_summary, get_file_diff_contents
from app.services.env_hydrator import hydrate_env_file, mask_secrets
from app.services.github_service import (
    check_repo_preflight,
    resolve_clone_source,
    validate_branch_name,
    verify_branches_exist,
)
from app.services.health_prober import (
    PolyglotStartupError,
    inspect_polyglot_health,
    upstream_port_redis_key,
)
from app.services.rate_limiter import ACTIVE_INSTANCES_SET_KEY
from app.services.sandbox_manager import SandboxManager, SandboxStartupError
from app.services.stream_service import (
    StreamService,
    stream_channel_name,
    stream_history_redis_key,
    stream_seq_redis_key,
)

logger = logging.getLogger("branchbox.orchestrator")


class BranchRestartConflictError(RuntimeError):
    """Raised when a branch restart is already in progress or invalid for current state."""


class BranchRestartFailedError(RuntimeError):
    """Raised when restarting a branch fails cleanly after marking state failed."""


class SessionOrchestrator:
    """Coordinates parallel multi-branch sandbox lifecycles, diffs, and multiplexed streaming."""

    def __init__(
        self,
        settings: Settings,
        redis_client: Redis,
        docker_client: docker.DockerClient,
        sandbox_manager: SandboxManager,
    ) -> None:
        self.settings = settings
        self.redis = redis_client
        self.docker = docker_client
        self.sandbox_manager = sandbox_manager
        self.stream_service = StreamService(settings=settings, redis_client=redis_client)
        self._build_semaphore = asyncio.Semaphore(settings.max_concurrent_builds)
        self._session_locks: dict[str, asyncio.Lock] = {}
        self._session_tasks: dict[str, asyncio.Task[None]] = {}
        self._branch_tasks: dict[str, asyncio.Task[None]] = {}
        self._log_tasks: dict[str, asyncio.Task[None]] = {}
        self._health_tasks: dict[str, asyncio.Task[None]] = {}
        self._restarting_instances: set[str] = set()
        self._comparators: dict[str, DiffComparator] = {}
        self._instance_secrets: dict[str, list[str]] = {}
        self._metrics: dict[str, int] = {
            "sessions_created": 0,
            "builds_started": 0,
            "builds_succeeded": 0,
            "builds_failed": 0,
            "restarts_succeeded": 0,
            "restarts_failed": 0,
            "sessions_deleted": 0,
        }

    def metrics_snapshot(self) -> dict[str, int]:
        return {
            **self._metrics,
            "active_branch_tasks": len(self._branch_tasks),
            "active_comparators": len(self._comparators),
        }

    @staticmethod
    def session_key(session_id: str) -> str:
        return f"branchbox:session:{session_id}"

    @staticmethod
    def stream_channel(session_id: str) -> str:
        return stream_channel_name(session_id)

    @staticmethod
    def stream_history_key(session_id: str) -> str:
        return stream_history_redis_key(session_id)

    @staticmethod
    def stream_seq_key(session_id: str) -> str:
        return stream_seq_redis_key(session_id)

    @staticmethod
    def activity_key(session_id: str) -> str:
        return f"branchbox:activity:{session_id}"

    @staticmethod
    def diff_cache_key(
        session_id: str,
        base_branch: str | None = None,
        compare_branch: str | None = None,
    ) -> str:
        if base_branch and compare_branch:
            return f"branchbox:diff:{session_id}:{base_branch}:{compare_branch}"
        return f"branchbox:diff:{session_id}"

    def is_session_building(self, session_id: str) -> bool:
        prefix = f"{session_id}-"
        return any(
            iid.startswith(prefix) and not task.done()
            for iid, task in self._branch_tasks.items()
        )

    async def find_oldest_active_session_id(self) -> str | None:
        candidates: list[tuple[str, bool, str]] = []
        async for key in self.redis.scan_iter(match="branchbox:session:*"):
            sid = key.removeprefix("branchbox:session:")
            sess = await self.get_session(sid)
            if sess is None or sess.status == "stopped":
                continue
            act = sess.last_activity_at or sess.created_at
            candidates.append((sid, self.is_session_building(sid), act))
        if not candidates:
            return None
        # Prefer evicting idle non-building sessions before active builds
        candidates.sort(key=lambda item: (1 if item[1] else 0, item[2]))
        return candidates[0][0]

    async def sync_session_activity(
        self,
        session_id: str,
        *,
        last_activity_iso: str,
        expires_iso: str,
    ) -> None:
        lock = self._get_session_lock(session_id)
        async with lock:
            session = await self.get_session(session_id)
            if session is None or session.status == "stopped":
                return
            session.last_activity_at = last_activity_iso
            session.expires_at = expires_iso
            await self._save_session(session)

    def _get_session_lock(self, session_id: str) -> asyncio.Lock:
        lock = self._session_locks.get(session_id)
        if lock is None:
            lock = asyncio.Lock()
            self._session_locks[session_id] = lock
        return lock

    def has_active_session_tasks(self, session_id: str) -> bool:
        t = self._session_tasks.get(session_id)
        if t is not None and not t.done():
            return True
        prefix = f"{session_id}-"
        return any(
            iid.startswith(prefix) and not task.done()
            for iid, task in self._branch_tasks.items()
        )

    async def reconcile_interrupted_sessions(self) -> int:
        """Mark stale provisioning sessions left by a previous orchestrator shutdown as failed."""
        transient = {"queued", "cloning", "building", "starting"}
        reconciled = 0
        async for key in self.redis.scan_iter(match="branchbox:session:*"):
            sid = key.removeprefix("branchbox:session:")
            session = await self.get_session(sid)
            if session is None or session.status == "stopped":
                continue
            interrupted = [
                inst
                for inst in session.instances
                if inst.status in transient and inst.instance_id not in self._branch_tasks
            ]
            if not interrupted:
                continue
            for inst in interrupted:
                await self._mutate_instance(
                    sid,
                    inst.instance_id,
                    status="failed",
                    error="Provisioning was interrupted when the orchestrator restarted. Click Relaunch Repo to retry.",
                    container_id="",
                    tap_container_id="",
                )
                await self.publish_log(
                    sid,
                    inst.branch_name,
                    "[branchbox] Provisioning was interrupted by an orchestrator restart; click Relaunch Repo to retry.",
                    default_service="branchbox",
                )
                reconciled += 1
        return reconciled

    async def shutdown(self) -> None:
        for comp in list(self._comparators.values()):
            await comp.stop()
        self._comparators.clear()
        all_tasks = [
            *self._session_tasks.values(),
            *self._branch_tasks.values(),
            *self._log_tasks.values(),
            *self._health_tasks.values(),
        ]
        for t in all_tasks:
            t.cancel()
        if all_tasks:
            await asyncio.gather(*all_tasks, return_exceptions=True)

    def _ensure_comparator(self, session: SandboxSession) -> DiffComparator | None:
        if len(session.instances) < 2:
            return None
        existing = self._comparators.get(session.session_id)
        if existing is not None:
            return existing

        base_inst = session.instances[0]
        cmp_inst = session.instances[1]

        async def _publish_delta(delta: RuntimeDeltaEvent) -> None:
            await self.publish_stream_event(
                session.session_id,
                event_type="runtime_delta",
                branch="diff",
                service=delta.channel,
                payload=delta.model_dump(),
            )

        comparator = DiffComparator(
            session_id=session.session_id,
            base_branch=base_inst.branch_name,
            base_slug=base_inst.branch_slug,
            compare_branch=cmp_inst.branch_name,
            compare_slug=cmp_inst.branch_slug,
            settings=self.settings,
            redis_client=self.redis,
            publish_delta_cb=_publish_delta,
        )
        comparator.start()
        self._comparators[session.session_id] = comparator
        return comparator

    async def _generate_unique_session_id(self) -> str:
        for _ in range(10):
            # 128-bit cryptographic ID encoded as 26-char lowercase DNS-safe base32
            candidate = base64.b32encode(secrets.token_bytes(16)).decode("ascii").rstrip("=").lower()
            if not await self.redis.exists(self.session_key(candidate)):
                return candidate
        return base64.b32encode(secrets.token_bytes(16)).decode("ascii").rstrip("=").lower()

    @staticmethod
    def _compute_aggregate_status(instances: list[BranchInstance]) -> SessionAggregateStatus:
        if not instances:
            return "stopped"
        statuses = [inst.status for inst in instances]
        if all(s == "stopped" for s in statuses):
            return "stopped"
        if all(s == "failed" for s in statuses):
            return "failed"
        if all(s == "running" for s in statuses):
            return "running"
        if any(s == "running" for s in statuses) and any(s in {"failed", "stopped"} for s in statuses):
            return "partial"
        return "initializing"

    async def publish_stream_event(
        self,
        session_id: str,
        *,
        event_type: str,
        branch: str,
        service: str | None,
        payload: object,
        persist_history: bool = True,
    ) -> None:
        await self.stream_service.publish_stream_event(
            session_id,
            event_type=event_type,
            branch=branch,
            service=service,
            payload=payload,
            persist_history=persist_history,
        )

    async def publish_log(
        self,
        session_id: str,
        branch: str,
        line: str,
        *,
        default_service: str = "build",
    ) -> None:
        await self.stream_service.publish_log(
            session_id,
            branch,
            line,
            default_service=default_service,
        )

    async def _save_session(self, session: SandboxSession) -> None:
        session.updated_at = datetime.now(UTC).isoformat()
        session.status = self._compute_aggregate_status(session.instances)
        key = self.session_key(session.session_id)
        async with self.redis.pipeline(transaction=False) as pipe:
            pipe.set(key, session.model_dump_json(), ex=self.settings.session_redis_ttl_seconds)
            await pipe.execute()

    async def _mutate_instance(
        self,
        session_id: str,
        instance_id: str,
        *,
        status: BranchStatus | None = None,
        commit_sha: str | None = None,
        container_id: str | None = None,
        tap_container_id: str | None = None,
        tap_port_map: dict[str, int] | None = None,
        detected_upstream_port: int | None = None,
        network_name: str | None = None,
        ws_url: str | None = None,
        secondary_urls: dict[str, str] | None = None,
        detected_stack: DetectedStack | None = None,
        resource_profile: ResourceProfile | None = None,
        mode: BuildMode | None = None,
        services: list[ServiceHealth] | None = None,
        security_posture: SecurityPosture | None = None,
        resource_metrics: ResourceMetrics | None = None,
        error: str | None = None,
        error_code: str | None = None,
    ) -> tuple[SandboxSession | None, BranchInstance | None]:
        lock = self._get_session_lock(session_id)
        async with lock:
            session = await self.get_session(session_id)
            if session is None:
                return None, None
            target: BranchInstance | None = None
            for idx, inst in enumerate(session.instances):
                if inst.instance_id == instance_id:
                    updates: dict[str, object] = {}
                    if status is not None:
                        updates["status"] = status
                    if commit_sha is not None:
                        updates["commit_sha"] = commit_sha
                    if container_id is not None:
                        updates["container_id"] = container_id
                    if tap_container_id is not None:
                        updates["tap_container_id"] = tap_container_id
                    if tap_port_map is not None:
                        updates["tap_port_map"] = tap_port_map
                    if detected_upstream_port is not None:
                        updates["detected_upstream_port"] = detected_upstream_port
                    if network_name is not None:
                        updates["network_name"] = network_name
                    if ws_url is not None:
                        updates["ws_url"] = ws_url
                    if secondary_urls is not None:
                        updates["secondary_urls"] = secondary_urls
                    if detected_stack is not None:
                        updates["detected_stack"] = detected_stack
                    if resource_profile is not None:
                        updates["resource_profile"] = resource_profile
                    if mode is not None:
                        updates["mode"] = mode
                    if services is not None:
                        updates["services"] = services
                    if security_posture is not None:
                        updates["security_posture"] = security_posture
                    if resource_metrics is not None:
                        updates["resource_metrics"] = resource_metrics
                    if error is not None:
                        updates["error"] = error
                    if error_code is not None:
                        updates["error_code"] = error_code
                    eff_status = str(updates.get("status", inst.status))
                    eff_cid = updates.get("container_id", inst.container_id)
                    updates["terminal_available"] = (eff_status == "running" and bool(eff_cid))
                    target = inst.model_copy(update=updates)
                    session.instances[idx] = target
                    break

            if target is None:
                return session, None

            await self._save_session(session)

        if status is not None or security_posture is not None:
            await self.publish_stream_event(
                session_id,
                event_type="status",
                branch=target.branch_name,
                service=None,
                payload={
                    "session_status": session.status,
                    "instance_id": target.instance_id,
                    "branch_slug": target.branch_slug,
                    "status": target.status,
                    "commit_sha": target.commit_sha,
                    "container_id": None,
                    "network_name": "isolated",
                    "terminal_available": target.terminal_available,
                    "preview_url": target.preview_url,
                    "ws_url": target.ws_url,
                    "secondary_urls": target.secondary_urls,
                    "mode": target.mode,
                    "resource_profile": target.resource_profile,
                    "detected_stack": target.detected_stack.model_dump() if target.detected_stack else None,
                    "security_posture": target.security_posture.model_dump() if target.security_posture else None,
                    "expires_at": session.expires_at,
                    "max_expires_at": session.max_expires_at,
                    "extended_count": session.extended_count,
                    "error": target.error,
                    "error_code": target.error_code,
                },
            )

        if services is not None or detected_stack is not None:
            await self.publish_stream_event(
                session_id,
                event_type="service_health",
                branch=target.branch_name,
                service="supervisor",
                payload={
                    "instance_id": target.instance_id,
                    "branch_slug": target.branch_slug,
                    "mode": target.mode,
                    "resource_profile": target.resource_profile,
                    "secondary_urls": target.secondary_urls,
                    "detected_stack": target.detected_stack.model_dump() if target.detected_stack else None,
                    "services": [s.model_dump() for s in target.services],
                },
            )

        return session, target

    async def create_session(
        self,
        repo_url: str,
        branches: list[str],
        token: str | None = None,
        *,
        owner_id: str = "local",
    ) -> SandboxSession:
        parsed = await check_repo_preflight(
            repo_url,
            sandbox_base_dir=self.settings.sandbox_base_dir,
            token=token or self.settings.github_token,
            max_repo_size_mb=self.settings.max_repo_size_mb,
            allow_local_fixtures=self.settings.allow_local_fixtures,
            redis_client=self.redis,
        )
        clean_branches = [validate_branch_name(b) for b in branches]
        await verify_branches_exist(
            parsed,
            clean_branches,
            token=token or self.settings.github_token,
            redis_client=self.redis,
        )

        session_id = await self._generate_unique_session_id()
        now_dt = datetime.now(UTC)
        expires_dt = now_dt + timedelta(minutes=self.settings.sandbox_idle_ttl_minutes)
        max_expires_dt = now_dt + timedelta(minutes=self.settings.sandbox_max_lifetime_minutes)
        now_iso = now_dt.isoformat()
        expires_iso = expires_dt.isoformat()
        max_expires_iso = max_expires_dt.isoformat()

        used_slugs: set[str] = set()
        instances: list[BranchInstance] = []
        for idx, branch_name in enumerate(clean_branches):
            instance_id = f"{session_id}-{idx}"
            slug = build_sandbox_slug(branch_name, parsed.repo, session_id)
            if slug in used_slugs:
                # Guarantee unique hostnames if long branch names truncate identically
                head, sid = slug.rsplit("-", 1)
                slug = f"{head[:-1]}{idx}-{sid}"
            used_slugs.add(slug)
            net_name = self.sandbox_manager.network_name(instance_id)
            preview_url = f"{self.settings.public_scheme}://{slug}.{self.settings.preview_domain}"
            instances.append(
                BranchInstance(
                    instance_id=instance_id,
                    branch_name=branch_name,
                    branch_slug=slug,
                    status="queued",
                    network_name=net_name,
                    preview_url=preview_url,
                )
            )

        session = SandboxSession(
            session_id=session_id,
            owner_id=owner_id,
            repo_url=parsed.canonical_url,
            owner=parsed.owner,
            repo_name=parsed.repo,
            base_branch=clean_branches[0],
            compare_branch=clean_branches[1] if len(clean_branches) > 1 else None,
            preview_url=instances[0].preview_url,
            instances=instances,
            status="initializing",
            created_at=now_iso,
            expires_at=expires_iso,
            max_expires_at=max_expires_iso,
            last_activity_at=now_iso,
            extended_count=0,
            updated_at=now_iso,
        )

        await self._save_session(session)
        if instances:
            await cast(
                Awaitable[int],
                self.redis.sadd(ACTIVE_INSTANCES_SET_KEY, *(inst.instance_id for inst in instances)),
            )
        self._metrics["sessions_created"] += 1
        await self.redis.set(
            self.activity_key(session_id),
            now_iso,
            ex=self.settings.session_redis_ttl_seconds,
        )

        for inst in instances:
            await self.publish_log(
                session_id,
                inst.branch_name,
                f"[branchbox] Queued {parsed.owner}/{parsed.repo}@{inst.branch_name} -> {inst.preview_url}",
                default_service="branchbox",
            )

        # Immediately kick off background diff summary + live comparator + parallel branch orchestrator
        if session.compare_branch:
            asyncio.create_task(
                self._prefetch_diff(session, token=token),
                name=f"branchbox-diff-{session_id}",
            )
            self._ensure_comparator(session)

        session_task = asyncio.create_task(
            self._run_session(session),
            name=f"branchbox-session-{session_id}",
        )
        self._session_tasks[session_id] = session_task
        return session

    async def _prefetch_diff(self, session: SandboxSession, token: str | None = None) -> None:
        if not session.compare_branch:
            return
        try:
            diff = await get_branch_diff_summary(
                session_id=session.session_id,
                owner=session.owner,
                repo=session.repo_name,
                repo_url=session.repo_url,
                base_branch=session.base_branch,
                compare_branch=session.compare_branch,
                work_dir=self.settings.sandbox_base_dir / session.session_id,
                token=token or self.settings.github_token,
            )
            await self.redis.set(
                self.diff_cache_key(session.session_id, session.base_branch, session.compare_branch),
                diff.model_dump_json(),
                ex=self.settings.diff_cache_ttl_seconds,
            )
        except Exception as exc:
            logger.debug("Background diff prefetch skipped for %s: %s", session.session_id, exc)

    async def add_branch_to_session(
        self,
        session_id: str,
        branch: str,
        *,
        token: str | None = None,
    ) -> SandboxSession | None:
        clean_branch = validate_branch_name(branch)
        existing_session = await self.get_session(session_id)
        if existing_session is None:
            return None
        parsed_repo = resolve_clone_source(
            existing_session.repo_url,
            self.settings.sandbox_base_dir,
            allow_local_fixtures=self.settings.allow_local_fixtures,
        )
        await verify_branches_exist(
            parsed_repo,
            [clean_branch],
            token=token or self.settings.github_token,
            redis_client=self.redis,
        )
        lock = self._get_session_lock(session_id)
        new_inst: BranchInstance | None = None

        async with lock:
            session = await self.get_session(session_id)
            if session is None:
                return None
            if session.status == "stopped":
                raise ValueError("Cannot add a comparison branch to a stopped session.")
            if any(inst.branch_name == clean_branch for inst in session.instances):
                raise ValueError(f"Branch '{clean_branch}' is already part of this session.")
            if len(session.instances) >= 3:
                raise ValueError("At most 3 branches can run in a single session.")

            existing_ids = {inst.instance_id for inst in session.instances}
            idx = len(session.instances)
            while f"{session_id}-{idx}" in existing_ids:
                idx += 1
            instance_id = f"{session_id}-{idx}"

            used_slugs = {inst.branch_slug for inst in session.instances}
            slug = build_sandbox_slug(clean_branch, session.repo_name, session_id)
            if slug in used_slugs:
                head, sid = slug.rsplit("-", 1)
                slug = f"{head[:-1]}{idx}-{sid}"

            net_name = self.sandbox_manager.network_name(instance_id)
            preview_url = f"{self.settings.public_scheme}://{slug}.{self.settings.preview_domain}"
            new_inst = BranchInstance(
                instance_id=instance_id,
                branch_name=clean_branch,
                branch_slug=slug,
                status="queued",
                network_name=net_name,
                preview_url=preview_url,
            )
            session.instances.append(new_inst)
            if session.compare_branch is None:
                session.compare_branch = clean_branch
            await self._save_session(session)
            await cast(Awaitable[int], self.redis.sadd(ACTIVE_INSTANCES_SET_KEY, new_inst.instance_id))

        assert new_inst is not None
        await self.publish_log(
            session_id,
            new_inst.branch_name,
            f"[branchbox] Queued comparison {session.owner}/{session.repo_name}@{new_inst.branch_name} -> {new_inst.preview_url}",
            default_service="branchbox",
        )
        await self.publish_stream_event(
            session_id,
            event_type="status",
            branch=new_inst.branch_name,
            service=None,
            payload={
                "session_status": session.status,
                "instance_id": new_inst.instance_id,
                "branch_slug": new_inst.branch_slug,
                "status": new_inst.status,
                "commit_sha": new_inst.commit_sha,
                "container_id": None,
                "network_name": "isolated",
                "terminal_available": False,
                "preview_url": new_inst.preview_url,
                "ws_url": new_inst.ws_url,
                "secondary_urls": new_inst.secondary_urls,
                "mode": new_inst.mode,
                "resource_profile": new_inst.resource_profile,
                "detected_stack": None,
                "error": None,
                "error_code": None,
            },
        )

        if session.compare_branch:
            asyncio.create_task(
                self._prefetch_diff(session, token=token),
                name=f"branchbox-diff-{session_id}-{new_inst.instance_id}",
            )
            self._ensure_comparator(session)

        branch_task = asyncio.create_task(
            self._provision_branch(session, new_inst),
            name=f"branchbox-branch-{new_inst.instance_id}",
        )
        self._branch_tasks[new_inst.instance_id] = branch_task
        return session

    async def _build_nixpacks_or_fast(
        self,
        *,
        clone_dir: Path,
        img_name: str,
        stack: DetectedStack,
        build_log: Callable[[str], Awaitable[None]],
        sys_log: Callable[[str], Awaitable[None]],
    ) -> None:
        nix_start_cmd: str | None = None
        nix_build_cmd: str | None = None
        nix_pkgs: list[str] | None = None
        primary_svc = stack.services[0] if len(stack.services) == 1 else None
        if (
            stack.source == "heuristic"
            and not (clone_dir / "Procfile").is_file()
            and primary_svc is not None
        ):
            if primary_svc.build_cmd and stack.has_go:
                nix_build_cmd = primary_svc.build_cmd
                nix_start_cmd = primary_svc.cmd
            elif stack.has_python:
                nix_start_cmd = primary_svc.cmd

        built_fast = False
        if can_use_fast_standard(clone_dir, stack):
            fast_cmd = nix_start_cmd or (stack.services[0].cmd if stack.services else "")
            if fast_cmd:
                try:
                    await build_fast_standard_image(
                        clone_dir=clone_dir,
                        image_name=img_name,
                        stack=stack,
                        start_cmd=fast_cmd,
                        docker_buildkit=self.settings.docker_buildkit,
                        log_cb=build_log,
                        timeout_seconds=self.settings.build_timeout_seconds,
                        docker_client=self.docker,
                        build_worker_url=self.settings.build_worker_url,
                        build_worker_token=self.settings.build_worker_token,
                        require_build_worker=self.settings.require_build_worker,
                    )
                    built_fast = True
                except BuildError as fast_exc:
                    await sys_log(
                        f"[fast-build] Slim build fell back to Nixpacks ({fast_exc})"
                    )

        if not built_fast:
            plan = await inspect_nixpacks_plan(clone_dir)
            nix_provider = str(
                (plan.get("variables") or {}).get("NIXPACKS_METADATA", "")
            ).strip().lower()
            if (
                nix_start_cmd
                and any(tok in nix_start_cmd for tok in ("python", "uvicorn", "gunicorn"))
                and nix_provider not in {"", "python"}
            ):
                await sys_log(
                    f"[nixpacks] Ignoring Python start_cmd '{nix_start_cmd}' because Nixpacks detected provider '{nix_provider}'"
                )
                nix_start_cmd = None
            elif (
                nix_start_cmd
                and not nix_provider
                and any(tok in nix_start_cmd for tok in ("python", "uvicorn", "gunicorn"))
            ):
                nix_pkgs = ["python3"]

            await build_with_nixpacks(
                clone_dir=clone_dir,
                image_name=img_name,
                docker_buildkit=self.settings.docker_buildkit,
                log_cb=build_log,
                start_cmd=nix_start_cmd,
                build_cmd=nix_build_cmd,
                pkgs=nix_pkgs,
                timeout_seconds=self.settings.build_timeout_seconds,
                build_worker_url=self.settings.build_worker_url,
                build_worker_token=self.settings.build_worker_token,
                require_build_worker=self.settings.require_build_worker,
            )

    @staticmethod
    def _find_static_fallback_root(clone_dir: Path) -> str | None:
        for candidate in (".", "public", "dist", "build", "out", "docs", "www", "web"):
            target = clone_dir / candidate / "index.html" if candidate != "." else clone_dir / "index.html"
            if target.is_file():
                return candidate
        return None

    async def _sync_stack_state(
        self,
        *,
        session_id: str,
        instance_id: str,
        branch_slug: str,
        stack: DetectedStack,
        hydrated_vars: dict[str, str],
    ) -> tuple[DetectedStack, dict[str, str], dict[str, str], str | None]:
        if hydrated_vars:
            stack = stack.model_copy(
                update={
                    "has_env_example": True,
                    "hydrated_env_keys": sorted(hydrated_vars.keys()),
                }
            )
        secondary_urls, public_env = self.sandbox_manager.compute_secondary_routes(branch_slug, stack)
        ws_url = secondary_urls.get("ws") or secondary_urls.get("mqtt_ws")
        initial_services = [
            ServiceHealth(
                name=svc.name,
                state="STARTING",
                port=svc.port,
                is_primary_web=svc.is_primary_web,
            )
            for svc in stack.services
        ]
        await self._mutate_instance(
            session_id,
            instance_id,
            mode=stack.mode,
            resource_profile=stack.resource_profile,
            detected_stack=stack,
            secondary_urls=secondary_urls,
            ws_url=ws_url,
            services=initial_services,
        )
        return stack, secondary_urls, public_env, ws_url

    async def _build_single_stack(
        self,
        *,
        clone_dir: Path,
        img_name: str,
        stack: DetectedStack,
        public_env: dict[str, str],
        build_log: Callable[[str], Awaitable[None]],
        sys_log: Callable[[str], Awaitable[None]],
    ) -> None:
        await sys_log(f"[branchbox] Stage: building {stack.mode} image {img_name}")

        if stack.mode == "polyglot_supervisor":
            try:
                await build_polyglot_image(
                    clone_dir=clone_dir,
                    image_name=img_name,
                    stack=stack,
                    build_args=public_env,
                    docker_buildkit=self.settings.docker_buildkit,
                    log_cb=build_log,
                    timeout_seconds=self.settings.build_timeout_seconds,
                    docker_client=self.docker,
                    build_worker_url=self.settings.build_worker_url,
                    build_worker_token=self.settings.build_worker_token,
                    require_build_worker=self.settings.require_build_worker,
                )
            except BuildError as exc:
                prewarmed = await asyncio.to_thread(select_prewarmed_base_image, stack, self.docker)
                if prewarmed is None:
                    raise
                await sys_log(
                    f"[polyglot] Pre-warmed build failed ({exc}); retrying cold Python {stack.python_version_hint} build..."
                )
                await build_polyglot_image(
                    clone_dir=clone_dir,
                    image_name=img_name,
                    stack=stack,
                    build_args=public_env,
                    docker_buildkit=self.settings.docker_buildkit,
                    log_cb=build_log,
                    timeout_seconds=self.settings.build_timeout_seconds,
                    docker_client=self.docker,
                    force_cold=True,
                    build_worker_url=self.settings.build_worker_url,
                    build_worker_token=self.settings.build_worker_token,
                    require_build_worker=self.settings.require_build_worker,
                )
        elif stack.mode == "static_html":
            await build_static_html_image(
                clone_dir=clone_dir,
                image_name=img_name,
                stack=stack,
                docker_buildkit=self.settings.docker_buildkit,
                log_cb=build_log,
                timeout_seconds=self.settings.build_timeout_seconds,
                build_worker_url=self.settings.build_worker_url,
                build_worker_token=self.settings.build_worker_token,
                require_build_worker=self.settings.require_build_worker,
            )
        elif stack.mode == "native_dockerfile":
            await build_native_dockerfile_image(
                clone_dir=clone_dir,
                image_name=img_name,
                stack=stack,
                build_args=public_env,
                docker_buildkit=self.settings.docker_buildkit,
                log_cb=build_log,
                timeout_seconds=self.settings.build_timeout_seconds,
                build_worker_url=self.settings.build_worker_url,
                build_worker_token=self.settings.build_worker_token,
                require_build_worker=self.settings.require_build_worker,
            )
        elif stack.mode == "recipe":
            await build_recipe_image(
                clone_dir=clone_dir,
                image_name=img_name,
                stack=stack,
                docker_buildkit=self.settings.docker_buildkit,
                log_cb=build_log,
                timeout_seconds=self.settings.build_timeout_seconds,
                docker_client=self.docker,
                build_worker_url=self.settings.build_worker_url,
                build_worker_token=self.settings.build_worker_token,
                require_build_worker=self.settings.require_build_worker,
            )
        else:
            await self._build_nixpacks_or_fast(
                clone_dir=clone_dir,
                img_name=img_name,
                stack=stack,
                build_log=build_log,
                sys_log=sys_log,
            )

    async def _build_with_fallbacks(
        self,
        *,
        session_id: str,
        instance_id: str,
        branch_name: str,
        branch_slug: str,
        clone_dir: Path,
        img_name: str,
        stack: DetectedStack,
        secondary_urls: dict[str, str],
        public_env: dict[str, str],
        ws_url: str | None,
        hydrated_vars: dict[str, str],
        build_log: Callable[[str], Awaitable[None]],
        sys_log: Callable[[str], Awaitable[None]],
    ) -> tuple[DetectedStack, dict[str, str], dict[str, str], str | None]:
        try:
            await self._build_single_stack(
                clone_dir=clone_dir,
                img_name=img_name,
                stack=stack,
                public_env=public_env,
                build_log=build_log,
                sys_log=sys_log,
            )
            return stack, secondary_urls, public_env, ws_url
        except BuildError as primary_exc:
            # 1. If native Dockerfile failed, re-detect without root Dockerfile and build via auto-stack
            if stack.mode == "native_dockerfile":
                await sys_log(
                    f"[dockerfile] Native Dockerfile build failed ({primary_exc}); "
                    "falling back to BranchBox auto-detected runtime..."
                )
                fb_stack = await asyncio.to_thread(
                    detect_stack,
                    clone_dir,
                    allow_native_dockerfile=False,
                )
                fb_stack, secondary_urls, public_env, ws_url = await self._sync_stack_state(
                    session_id=session_id,
                    instance_id=instance_id,
                    branch_slug=branch_slug,
                    stack=fb_stack,
                    hydrated_vars=hydrated_vars,
                )
                return await self._build_with_fallbacks(
                    session_id=session_id,
                    instance_id=instance_id,
                    branch_name=branch_name,
                    branch_slug=branch_slug,
                    clone_dir=clone_dir,
                    img_name=img_name,
                    stack=fb_stack,
                    secondary_urls=secondary_urls,
                    public_env=public_env,
                    ws_url=ws_url,
                    hydrated_vars=hydrated_vars,
                    build_log=build_log,
                    sys_log=sys_log,
                )

            # 2. If recipe or polyglot failed, fall back to Nixpacks (primary web dir or repo root)
            if stack.mode in {"recipe", "polyglot_supervisor"}:
                await sys_log(
                    f"[{stack.mode}] Build failed ({primary_exc}); falling back to Nixpacks..."
                )
                nix_target = clone_dir
                if stack.mode == "polyglot_supervisor" and stack.has_node and stack.node_workdir not in {"", "."}:
                    cand_dir = clone_dir / stack.node_workdir
                    if cand_dir.is_dir():
                        nix_target = cand_dir
                nix_stack = stack.model_copy(
                    update={
                        "mode": "nixpacks",
                        "primary_web_port": 3000,
                        "secondary_http_port": None,
                        "secondary_ws_port": None,
                        "mqtt_ws_port": None,
                        "services": [
                            ServiceSpec(
                                name="app",
                                cmd="nixpacks-start",
                                cwd="/app",
                                port=3000,
                                priority=40,
                                is_primary_web=True,
                                kind="custom",
                            )
                        ],
                    }
                )
                nix_stack, secondary_urls, public_env, ws_url = await self._sync_stack_state(
                    session_id=session_id,
                    instance_id=instance_id,
                    branch_slug=branch_slug,
                    stack=nix_stack,
                    hydrated_vars=hydrated_vars,
                )
                try:
                    await build_with_nixpacks(
                        clone_dir=nix_target,
                        image_name=img_name,
                        docker_buildkit=self.settings.docker_buildkit,
                        log_cb=build_log,
                        timeout_seconds=self.settings.build_timeout_seconds,
                        build_worker_url=self.settings.build_worker_url,
                        build_worker_token=self.settings.build_worker_token,
                        require_build_worker=self.settings.require_build_worker,
                    )
                    return nix_stack, secondary_urls, public_env, ws_url
                except BuildError as nix_exc:
                    primary_exc = nix_exc

            # 3. Last-resort static HTML fallback if index.html exists
            if stack.mode != "static_html":
                static_root = self._find_static_fallback_root(clone_dir)
                if static_root is not None:
                    await sys_log(
                        f"[fallback] Build failed ({primary_exc}); falling back to static nginx serve (root={static_root})..."
                    )
                    static_stack = stack.model_copy(
                        update={
                            "mode": "static_html",
                            "source": "static_html",
                            "static_root": static_root,
                            "primary_web_port": 3000,
                            "secondary_http_port": None,
                            "secondary_ws_port": None,
                            "mqtt_ws_port": None,
                            "services": [
                                ServiceSpec(
                                    name="nginx",
                                    cmd="nginx -g 'daemon off;'",
                                    cwd="/app",
                                    port=3000,
                                    priority=40,
                                    is_primary_web=True,
                                    kind="static_web",
                                )
                            ],
                        }
                    )
                    static_stack, secondary_urls, public_env, ws_url = await self._sync_stack_state(
                        session_id=session_id,
                        instance_id=instance_id,
                        branch_slug=branch_slug,
                        stack=static_stack,
                        hydrated_vars=hydrated_vars,
                    )
                    await build_static_html_image(
                        clone_dir=clone_dir,
                        image_name=img_name,
                        stack=static_stack,
                        docker_buildkit=self.settings.docker_buildkit,
                        log_cb=build_log,
                        timeout_seconds=self.settings.build_timeout_seconds,
                        build_worker_url=self.settings.build_worker_url,
                        build_worker_token=self.settings.build_worker_token,
                        require_build_worker=self.settings.require_build_worker,
                    )
                    return static_stack, secondary_urls, public_env, ws_url

            raise primary_exc

    async def _run_session(self, session: SandboxSession) -> None:
        try:
            coros = [self._provision_branch(session, inst) for inst in session.instances]
            tasks = [
                asyncio.create_task(coro, name=f"branchbox-branch-{inst.instance_id}")
                for coro, inst in zip(coros, session.instances, strict=True)
            ]
            for task, inst in zip(tasks, session.instances, strict=True):
                self._branch_tasks[inst.instance_id] = task
            await asyncio.gather(*tasks, return_exceptions=True)
        finally:
            self._session_tasks.pop(session.session_id, None)

    async def _provision_branch(self, session: SandboxSession, instance: BranchInstance) -> None:
        session_id = session.session_id
        instance_id = instance.instance_id
        branch_name = instance.branch_name
        branch_slug = instance.branch_slug
        clone_dir = self.sandbox_manager.branch_clone_dir(session_id, branch_slug)
        img_name = self.sandbox_manager.image_name(instance_id)
        cname = self.sandbox_manager.container_name(instance_id)
        started_container_id: str | None = None

        async def build_log(line: str) -> None:
            safe_line = mask_secrets(line, self._instance_secrets.get(instance_id, ()))
            await self.publish_log(session_id, branch_name, safe_line, default_service="build")

        async def sys_log(line: str) -> None:
            safe_line = mask_secrets(line, self._instance_secrets.get(instance_id, ()))
            await self.publish_log(session_id, branch_name, safe_line, default_service="branchbox")

        try:
            self._metrics["builds_started"] += 1
            # Clone & detect concurrently before acquiring the build slot semaphore
            await self._mutate_instance(session_id, instance_id, status="cloning")
            await sys_log(f"[branchbox] Stage: cloning {session.owner}/{session.repo_name} ({branch_name})")
            commit_sha = await shallow_clone_repo(
                session.repo_url,
                branch_name,
                clone_dir,
                build_log,
                timeout_seconds=self.settings.clone_timeout_seconds,
            )
            await self._mutate_instance(session_id, instance_id, commit_sha=commit_sha)

            hydration = await asyncio.to_thread(hydrate_env_file, clone_dir, write_file=False)
            if hydration.secret_values:
                self._instance_secrets[instance_id] = hydration.secret_values
            if hydration.hydrated_vars:
                await sys_log(
                    f"[env] Prepared {len(hydration.hydrated_vars)} runtime env keys from {hydration.source_file} "
                    f"(injected at container start, excluded from image build): {', '.join(hydration.masked_summary)}"
                )

            stack = await asyncio.to_thread(detect_stack, clone_dir)
            backing_reqs = await asyncio.to_thread(
                detect_backing_requirements,
                clone_dir,
                hydration.hydrated_vars,
            )
            if hydration.hydrated_vars:
                stack = stack.model_copy(
                    update={
                        "has_env_example": True,
                        "hydrated_env_keys": sorted(hydration.hydrated_vars.keys()),
                    }
                )
            secondary_urls, public_env = self.sandbox_manager.compute_secondary_routes(branch_slug, stack)
            ws_url = secondary_urls.get("ws") or secondary_urls.get("mqtt_ws")
            initial_services = [
                ServiceHealth(
                    name=svc.name,
                    state="STARTING",
                    port=svc.port,
                    is_primary_web=svc.is_primary_web,
                )
                for svc in stack.services
            ]
            await self._mutate_instance(
                session_id,
                instance_id,
                mode=stack.mode,
                resource_profile=stack.resource_profile,
                detected_stack=stack,
                secondary_urls=secondary_urls,
                ws_url=ws_url,
                services=initial_services,
            )

            limits = self.settings.get_resource_limits(stack.resource_profile)
            svc_summary = ", ".join(f"{s.name}(p{s.priority})" for s in stack.services) or "default"
            writable_note = " | rw_workspace=/workspace" if stack.use_workspace_copy else ""
            await sys_log(
                f"[detector] mode={stack.mode} source={stack.source} profile={limits.name} ({limits.mem_limit}, "
                f"{limits.nano_cpus / 1e9:.1f} vCPU, {limits.pids_limit} PIDs) | "
                f"stack={stack.languages or ['auto']} | services=[{svc_summary}]{writable_note}"
            )

            if self._build_semaphore.locked():
                await sys_log(
                    f"[branchbox] Waiting for build slot (MAX_CONCURRENT_BUILDS={self.settings.max_concurrent_builds})..."
                )

            async with self._build_semaphore:
                await self._mutate_instance(session_id, instance_id, status="building")
                stack, secondary_urls, public_env, ws_url = await self._build_with_fallbacks(
                    session_id=session_id,
                    instance_id=instance_id,
                    branch_name=branch_name,
                    branch_slug=branch_slug,
                    clone_dir=clone_dir,
                    img_name=img_name,
                    stack=stack,
                    secondary_urls=secondary_urls,
                    public_env=public_env,
                    ws_url=ws_url,
                    hydrated_vars=hydration.hydrated_vars,
                    build_log=build_log,
                    sys_log=sys_log,
                )

            # Build semaphore released; start container, probe health, and stream logs in parallel!
            await self._mutate_instance(session_id, instance_id, status="starting")
            await sys_log(
                f"[branchbox] Stage: starting isolated container on {instance.network_name} (internal=True) -> {instance.preview_url}"
            )

            backing_notes: list[str] = []
            container_id, net_name, tap_container_id, tap_port_map, posture = (
                await self.sandbox_manager.start_branch_container(
                    session_id=session_id,
                    instance_id=instance_id,
                    owner=session.owner,
                    repo=session.repo_name,
                    branch_name=branch_name,
                    branch_slug=branch_slug,
                    stack=stack,
                    secondary_urls=secondary_urls,
                    public_env=public_env,
                    hydrated_env=hydration.hydrated_vars,
                    backing_reqs=backing_reqs,
                    backing_notes_out=backing_notes,
                )
            )
            started_container_id = container_id
            for note in backing_notes:
                await sys_log(f"[backing] {note}")
            await sys_log(
                f"[security] runtime={posture.runtime} gvisor={posture.gvisor_enforced} "
                f"internal_net=true egress_blocked=true ro_rootfs=true cap_drop=ALL "
                f"mem={posture.mem_limit} swap={posture.memswap_limit} pids={posture.pids_limit}"
            )
            await self._mutate_instance(
                session_id,
                instance_id,
                container_id=container_id,
                tap_container_id=tap_container_id,
                tap_port_map=tap_port_map,
                network_name=net_name,
                security_posture=posture,
            )

            self._start_runtime_log_stream(session_id, instance_id, branch_name, container_id)

            async def _on_svc_update(svc_list: list[ServiceHealth]) -> None:
                await self._mutate_instance(session_id, instance_id, services=svc_list)

            final_services = await self.sandbox_manager.wait_until_ready(
                container_id=container_id,
                instance_id=instance_id,
                branch_slug=branch_slug,
                stack=stack,
                on_services_update=_on_svc_update,
                log_cb=sys_log,
                redis_client=self.redis,
            )
            detected_port = next(
                (s.port for s in final_services if s.is_primary_web and s.port is not None),
                stack.primary_web_port,
            )
            await self._mutate_instance(
                session_id,
                instance_id,
                status="running",
                container_id=container_id,
                services=final_services,
                detected_upstream_port=detected_port,
            )
            self._metrics["builds_succeeded"] += 1
            if stack.mode == "polyglot_supervisor":
                self._start_health_watcher(session_id, instance_id, branch_name, branch_slug, container_id, stack)

            await sys_log(f"[branchbox] Branch '{branch_name}' running at {instance.preview_url}")

        except asyncio.CancelledError:
            await cast(Awaitable[int], self.redis.srem(ACTIVE_INSTANCES_SET_KEY, instance_id))
            try:
                current = await self.get_session(session_id)
                if current is not None and current.status != "stopped":
                    await self._mutate_instance(
                        session_id,
                        instance_id,
                        status="failed",
                        error="Branch provisioning cancelled while orchestrator shut down. Click Relaunch Repo to retry.",
                        error_code="cancelled",
                        container_id="",
                        tap_container_id="",
                    )
                await sys_log(f"[branchbox] Branch '{branch_name}' provisioning cancelled.")
            except Exception as cancel_exc:
                logger.debug("Ignoring cancellation cleanup error for %s: %s", instance_id, cancel_exc)
            raise
        except BranchboxConfigError as cfg_exc:
            self._metrics["builds_failed"] += 1
            await cast(Awaitable[int], self.redis.srem(ACTIVE_INSTANCES_SET_KEY, instance_id))
            err_msg = str(cfg_exc)
            await self._mutate_instance(
                session_id,
                instance_id,
                status="failed",
                error=err_msg,
                error_code="invalid_config",
                container_id="",
                tap_container_id="",
            )
            await sys_log(f"[branchbox] CONFIG ERROR: {err_msg}")
            self._instance_secrets.pop(instance_id, None)
        except (BuildError, SandboxStartupError, PolyglotStartupError, APIError, Exception) as exc:
            self._metrics["builds_failed"] += 1
            await cast(Awaitable[int], self.redis.srem(ACTIVE_INSTANCES_SET_KEY, instance_id))
            err_msg = str(exc) or exc.__class__.__name__
            if isinstance(exc, BuildError):
                err_code = "build_failed"
            elif isinstance(exc, (SandboxStartupError, PolyglotStartupError)):
                err_code = "startup_failed"
            elif isinstance(exc, APIError):
                err_code = "docker_error"
            else:
                err_code = "provision_failed"
            if started_container_id:
                await self.sandbox_manager.remove_container_if_exists(
                    self.sandbox_manager.tap_container_name(instance_id)
                )
                await self.sandbox_manager.remove_container_if_exists(cname)
                await self.sandbox_manager.teardown_isolated_network(instance.network_name)
            await self._mutate_instance(
                session_id,
                instance_id,
                status="failed",
                error=err_msg,
                error_code=err_code,
                container_id="",
                tap_container_id="",
            )
            await sys_log(f"[branchbox] ERROR: {err_msg}")
            self._instance_secrets.pop(instance_id, None)
        finally:
            self._branch_tasks.pop(instance_id, None)

    def _start_runtime_log_stream(
        self,
        session_id: str,
        instance_id: str,
        branch_name: str,
        container_id: str,
    ) -> None:
        existing = self._log_tasks.get(instance_id)
        if existing and not existing.done():
            existing.cancel()

        task = asyncio.create_task(
            self._stream_container_logs(session_id, instance_id, branch_name, container_id),
            name=f"branchbox-logs-{instance_id}",
        )
        self._log_tasks[instance_id] = task

    async def _stream_container_logs(
        self,
        session_id: str,
        instance_id: str,
        branch_name: str,
        container_id: str,
    ) -> None:
        try:
            await self.stream_service.stream_container_logs(
                docker_client=self.docker,
                session_id=session_id,
                instance_id=instance_id,
                branch_name=branch_name,
                container_id=container_id,
                secrets_getter=lambda iid: self._instance_secrets.get(iid, ()),
            )
        finally:
            self._log_tasks.pop(instance_id, None)

    def _start_health_watcher(
        self,
        session_id: str,
        instance_id: str,
        branch_name: str,
        branch_slug: str,
        container_id: str,
        stack: DetectedStack,
    ) -> None:
        existing = self._health_tasks.get(instance_id)
        if existing and not existing.done():
            existing.cancel()

        cname = self.sandbox_manager.container_name(instance_id)
        host_header = f"{branch_slug}.{self.settings.preview_domain}"

        async def _watch() -> None:
            last_key = ""
            try:
                async with httpx.AsyncClient(timeout=2.0, follow_redirects=False) as client:
                    while True:
                        await asyncio.sleep(5)
                        try:
                            c_status, health, _router_ready, _found_port, _lp = await inspect_polyglot_health(
                                docker_client=self.docker,
                                container_id=container_id,
                                stack=stack,
                                http_client=client,
                                traefik_api_url=self.settings.traefik_api_url,
                                traefik_proxy_url=self.settings.traefik_proxy_url,
                                router_name=cname,
                                host_header=host_header,
                                redis_client=self.redis,
                                instance_id=instance_id,
                            )
                        except PolyglotStartupError as exc:
                            await self.record_container_exit(
                                session_id,
                                instance_id,
                                branch_name,
                                branch_slug,
                                role="app",
                                exit_code=None,
                                reason=str(exc),
                            )
                            break
                        if c_status != "running":
                            await self.record_container_exit(
                                session_id,
                                instance_id,
                                branch_name,
                                branch_slug,
                                role="app",
                                exit_code=None,
                                reason=f"Container transitioned to '{c_status}'",
                            )
                            break
                        snap = "|".join(f"{h.name}:{h.state}:{h.port_open}:{h.http_ok}" for h in health)
                        if snap != last_key:
                            last_key = snap
                            await self._mutate_instance(session_id, instance_id, services=health)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.warning("Health watcher error for %s: %s", instance_id, exc)
            finally:
                self._health_tasks.pop(instance_id, None)

        self._health_tasks[instance_id] = asyncio.create_task(_watch(), name=f"branchbox-health-{instance_id}")

    async def record_container_exit(
        self,
        session_id: str,
        instance_id: str,
        branch_name: str,
        branch_slug: str,
        *,
        role: str = "app",
        exit_code: int | None = None,
        reason: str | None = None,
    ) -> None:
        if instance_id in self._restarting_instances:
            return
        detail = reason or (
            f"Sandbox {role} container exited unexpectedly"
            + (f" (exit code {exit_code})" if exit_code is not None else "")
            + "."
        )
        lock = self._get_session_lock(session_id)
        async with lock:
            session = await self.get_session(session_id)
            if session is None or session.status == "stopped":
                return
            changed = False
            for idx, inst in enumerate(session.instances):
                if inst.instance_id == instance_id and inst.status in {"starting", "running"}:
                    updates: dict[str, object] = {
                        "status": "failed",
                        "error": detail,
                        "error_code": "container_exited",
                        "terminal_available": False,
                    }
                    if role == "app":
                        updates["container_id"] = None
                    else:
                        updates["tap_container_id"] = None
                    session.instances[idx] = inst.model_copy(update=updates)
                    changed = True
                    break
            if changed:
                await self._save_session(session)

        if changed:
            await cast(Awaitable[int], self.redis.srem(ACTIVE_INSTANCES_SET_KEY, instance_id))
            await self.publish_log(session_id, branch_name, f"[branchbox] ERROR: {detail}", default_service="runtime")
            await self.publish_stream_event(
                session_id,
                event_type="status",
                branch=branch_name,
                service=None,
                payload={
                    "session_status": session.status if session else "failed",
                    "instance_id": instance_id,
                    "branch_slug": branch_slug,
                    "status": "failed",
                    "terminal_available": False,
                    "error": detail,
                    "error_code": "container_exited",
                },
            )

    async def get_session(self, session_id: str) -> SandboxSession | None:
        raw = await self.redis.get(self.session_key(session_id))
        if not raw:
            return None
        return SandboxSession.model_validate_json(raw)

    async def list_sessions(
        self,
        *,
        owner_id: str | None = None,
        is_admin: bool = False,
    ) -> list[SandboxSession]:
        sessions: list[SandboxSession] = []
        async for key in self.redis.scan_iter(match="branchbox:session:*"):
            raw = await self.redis.get(key)
            if not raw:
                continue
            try:
                session = SandboxSession.model_validate_json(raw)
            except Exception as exc:
                logger.warning("Skipping corrupt session record %s: %s", key, exc)
                continue
            if owner_id is not None and not is_admin and session.owner_id != owner_id:
                continue
            sessions.append(session)
        active = sorted(
            (s for s in sessions if s.status != "stopped"),
            key=lambda s: s.created_at,
            reverse=True,
        )
        stopped = sorted(
            (s for s in sessions if s.status == "stopped"),
            key=lambda s: s.created_at,
            reverse=True,
        )
        return active + stopped

    async def get_session_services(self, session_id: str) -> SessionServicesResponse | None:
        session = await self.get_session(session_id)
        if session is None or not session.instances:
            return None

        updated_instances: list[BranchInstance] = []
        for inst in session.instances:
            if (
                inst.mode == "polyglot_supervisor"
                and inst.status in {"starting", "running"}
                and inst.container_id
                and inst.detected_stack
            ):
                try:
                    async with httpx.AsyncClient(timeout=2.0, follow_redirects=False) as client:
                        _, live_svcs, _, _, _ = await inspect_polyglot_health(
                            docker_client=self.docker,
                            container_id=inst.container_id,
                            stack=inst.detected_stack,
                            http_client=client,
                            traefik_api_url=self.settings.traefik_api_url,
                            traefik_proxy_url=self.settings.traefik_proxy_url,
                            router_name=self.sandbox_manager.container_name(inst.instance_id),
                            host_header=f"{inst.branch_slug}.{self.settings.preview_domain}",
                            redis_client=self.redis,
                            instance_id=inst.instance_id,
                        )
                    await self._mutate_instance(session_id, inst.instance_id, services=live_svcs)
                    inst = inst.model_copy(update={"services": live_svcs})
                except Exception as exc:
                    logger.debug("Live polyglot inspection failed for %s: %s", inst.instance_id, exc)
            updated_instances.append(inst)

        primary = updated_instances[0]
        return SessionServicesResponse(
            session_id=session.session_id,
            status=primary.status,
            session_status=session.status,
            mode=primary.mode,
            resource_profile=primary.resource_profile,
            preview_url=primary.preview_url,
            secondary_urls=primary.secondary_urls,
            detected_stack=primary.detected_stack,
            services=primary.services,
            instances=updated_instances,
        )

    async def restart_branch(self, session_id: str, branch_slug: str) -> RestartBranchResponse | None:
        session = await self.get_session(session_id)
        if session is None:
            return None
        if session.status == "stopped":
            raise BranchRestartConflictError("Cannot restart a branch in a stopped session.")

        target = next((i for i in session.instances if i.branch_slug == branch_slug), None)
        if target is None or not target.container_id:
            return None
        if target.instance_id in self._restarting_instances:
            raise BranchRestartConflictError(f"Restart already in progress for branch '{target.branch_name}'.")
        if target.status not in {"running", "failed"}:
            raise BranchRestartConflictError(
                f"Cannot restart branch '{target.branch_name}' while status is '{target.status}'."
            )

        stack = target.detected_stack or DetectedStack()
        self._restarting_instances.add(target.instance_id)

        async def sys_log(line: str) -> None:
            await self.publish_log(session_id, target.branch_name, line, default_service="branchbox")

        async def _on_svc_update(svc_list: list[ServiceHealth]) -> None:
            await self._mutate_instance(session_id, target.instance_id, services=svc_list)

        try:
            await self._mutate_instance(session_id, target.instance_id, status="starting", error="", error_code="")
            services = await self.sandbox_manager.restart_branch_container(
                instance_id=target.instance_id,
                container_id=target.container_id,
                branch_slug=target.branch_slug,
                stack=stack,
                on_services_update=_on_svc_update,
                log_cb=sys_log,
                redis_client=self.redis,
            )
            await cast(Awaitable[int], self.redis.sadd(ACTIVE_INSTANCES_SET_KEY, target.instance_id))
            await self._mutate_instance(
                session_id,
                target.instance_id,
                status="running",
                services=services,
                error="",
                error_code="",
            )
            self._metrics["restarts_succeeded"] += 1
            return RestartBranchResponse(
                session_id=session_id,
                instance_id=target.instance_id,
                branch_name=target.branch_name,
                branch_slug=target.branch_slug,
                status="running",
                services=services,
                message=f"Branch '{target.branch_name}' restarted cleanly.",
            )
        except Exception as exc:
            self._metrics["restarts_failed"] += 1
            err_msg = str(exc) or exc.__class__.__name__
            await cast(Awaitable[int], self.redis.srem(ACTIVE_INSTANCES_SET_KEY, target.instance_id))
            await self._mutate_instance(
                session_id,
                target.instance_id,
                status="failed",
                error=err_msg,
                error_code="restart_failed",
            )
            await sys_log(f"[branchbox] ERROR: Restart failed: {err_msg}")
            raise BranchRestartFailedError(err_msg) from exc
        finally:
            self._restarting_instances.discard(target.instance_id)

    async def get_diff_summary(
        self,
        session_id: str,
        *,
        compare_branch: str | None = None,
        token: str | None = None,
    ) -> DiffResponse | None:
        session = await self.get_session(session_id)
        if session is None:
            return None

        target_compare = (
            validate_branch_name(compare_branch)
            if compare_branch and compare_branch.strip()
            else (session.compare_branch or session.base_branch)
        )
        cache_key = self.diff_cache_key(session_id, session.base_branch, target_compare)
        cached = await self.redis.get(cache_key)
        if cached:
            return DiffResponse.model_validate_json(cached)

        diff = await get_branch_diff_summary(
            session_id=session_id,
            owner=session.owner,
            repo=session.repo_name,
            repo_url=session.repo_url,
            base_branch=session.base_branch,
            compare_branch=target_compare,
            work_dir=self.settings.sandbox_base_dir / session_id,
            token=token or self.settings.github_token,
        )
        await self.redis.set(
            cache_key,
            diff.model_dump_json(),
            ex=self.settings.diff_cache_ttl_seconds,
        )
        return diff

    async def get_diff_file_content(
        self,
        session_id: str,
        *,
        file_path: str,
        base_branch: str | None = None,
        compare_branch: str | None = None,
        previous_path: str | None = None,
        token: str | None = None,
    ) -> DiffFileContent | None:
        session = await self.get_session(session_id)
        if session is None:
            return None

        base_ref = base_branch or session.base_branch
        compare_ref = compare_branch or session.compare_branch or session.base_branch

        base_inst = next((i for i in session.instances if i.branch_name == base_ref), None)
        cmp_inst = next((i for i in session.instances if i.branch_name == compare_ref), None)
        base_clone = (
            self.sandbox_manager.branch_clone_dir(session_id, base_inst.branch_slug)
            if base_inst
            else None
        )
        cmp_clone = (
            self.sandbox_manager.branch_clone_dir(session_id, cmp_inst.branch_slug)
            if cmp_inst
            else None
        )

        return await get_file_diff_contents(
            owner=session.owner,
            repo=session.repo_name,
            repo_url=session.repo_url,
            base_ref=base_ref,
            compare_ref=compare_ref,
            file_path=file_path,
            previous_path=previous_path,
            token=token or self.settings.github_token,
            base_clone_dir=base_clone,
            compare_clone_dir=cmp_clone,
        )

    async def get_stream_history(self, session_id: str) -> list[str]:
        return await cast(Awaitable[list[str]], self.redis.lrange(self.stream_history_key(session_id), 0, -1))

    async def get_stream_logs_after(
        self,
        session_id: str,
        after_seq: int = 0,
        limit: int = 200,
    ) -> tuple[list[dict[str, object]], bool, int]:
        return await self.stream_service.get_stream_logs_after(
            session_id,
            after_seq=after_seq,
            limit=limit,
        )

    async def get_ignore_keys(self, session_id: str) -> list[str] | None:
        session = await self.get_session(session_id)
        if session is None:
            return None
        return await get_session_ignore_keys(
            self.redis,
            session_id,
            self.settings.default_volatile_keys,
        )

    async def update_ignore_keys(self, session_id: str, keys: list[str]) -> list[str] | None:
        session = await self.get_session(session_id)
        if session is None:
            return None
        return await set_session_ignore_keys(
            self.redis,
            session_id,
            keys,
            self.settings.session_redis_ttl_seconds,
        )

    async def get_runtime_deltas(
        self,
        session_id: str,
        *,
        diverged_only: bool = False,
    ) -> list[RuntimeDeltaEvent] | None:
        session = await self.get_session(session_id)
        if session is None:
            return None
        raw_items = await cast(Awaitable[list[str]], self.redis.lrange(deltas_list_key(session_id), 0, -1))
        deltas: list[RuntimeDeltaEvent] = []
        for raw in raw_items:
            try:
                ev = RuntimeDeltaEvent.model_validate_json(raw)
            except Exception as exc:
                logger.debug("Skipping invalid delta event JSON in %s: %s", session_id, exc)
                continue
            if diverged_only and not ev.has_divergence:
                continue
            deltas.append(ev)
        return deltas

    async def replay_request(
        self,
        session_id: str,
        payload: ReplayRequest,
    ) -> RuntimeDeltaEvent | None:
        session = await self.get_session(session_id)
        if session is None:
            return None
        if len(session.instances) < 2:
            raise ValueError("Replay requires at least 2 active branches in the session.")

        base_inst = session.instances[0]
        cmp_inst = session.instances[1]
        for inst in (base_inst, cmp_inst):
            if inst.status != "running":
                raise ValueError(
                    f"Branch '{inst.branch_name}' is currently '{inst.status}', expected 'running'."
                )

        req_path = payload.path.strip()
        if not req_path.startswith("/"):
            req_path = f"/{req_path}"

        def _target_host(inst: BranchInstance) -> str:
            raw_url = (
                inst.preview_url
                if payload.target == "primary"
                else (inst.secondary_urls.get(payload.target) or inst.preview_url)
            )
            host = urlparse(raw_url).netloc
            if host:
                return host
            if payload.target != "primary":
                return f"{payload.target}--{inst.branch_slug}.{self.settings.preview_domain}"
            return f"{inst.branch_slug}.{self.settings.preview_domain}"

        replay_url = f"{self.settings.traefik_proxy_url.rstrip('/')}{req_path}"
        base_host = _target_host(base_inst)
        cmp_host = _target_host(cmp_inst)

        correlation_id = f"replay-{secrets.token_hex(6)}"
        fwd_headers: dict[str, str] = {}
        for k, v in payload.headers.items():
            if k.lower() in {"host", "content-length", "connection"}:
                continue
            fwd_headers[k] = v
        fwd_headers["X-BranchBox-Correlation-Id"] = correlation_id

        req_kwargs: dict[str, object] = {}
        if payload.body is not None:
            if isinstance(payload.body, (dict, list)):
                req_kwargs["json"] = payload.body
            else:
                req_kwargs["content"] = str(payload.body).encode("utf-8")

        comparator = self._ensure_comparator(session)
        waiter = comparator.prepare_correlation_waiter(correlation_id) if comparator else None

        async def _fire(client: httpx.AsyncClient, host_header: str) -> tuple[int, float, str, bytes]:
            t0 = asyncio.get_running_loop().time()
            req_headers = {**fwd_headers, "Host": host_header}
            resp = await client.request(payload.method, replay_url, headers=req_headers, **req_kwargs)  # type: ignore[arg-type]
            lat_ms = round((asyncio.get_running_loop().time() - t0) * 1000.0, 2)
            return resp.status_code, lat_ms, resp.headers.get("Content-Type", ""), resp.content

        try:
            async with httpx.AsyncClient(timeout=15.0, follow_redirects=False) as client:
                base_res, cmp_res = await asyncio.gather(
                    _fire(client, base_host),
                    _fire(client, cmp_host),
                )

            if waiter is not None:
                try:
                    return await asyncio.wait_for(waiter, timeout=1.0)
                except TimeoutError:
                    pass

            if comparator is not None:
                comparator.mark_correlation_handled(correlation_id)

            def _to_tap_event(inst: BranchInstance, res: tuple[int, float, str, bytes]) -> TapEvent:
                code, lat_ms, ct, raw = res
                p_json = None
                p_text = None
                truncated = len(raw) > self.settings.tap_max_capture_bytes
                sliced = raw[: self.settings.tap_max_capture_bytes] if truncated else raw
                try:
                    txt = sliced.decode("utf-8")
                    if not truncated and ("json" in ct.lower() or txt.lstrip().startswith(("{", "["))):
                        try:
                            p_json = json.loads(txt)
                        except ValueError:
                            p_text = txt
                    else:
                        p_text = txt
                except UnicodeDecodeError:
                    p_text = f"<binary {len(raw)} bytes>"
                return TapEvent(
                    event_id=secrets.token_hex(6),
                    session_id=session_id,
                    branch_slug=inst.branch_slug,
                    branch_name=inst.branch_name,
                    channel="http",
                    method=payload.method,
                    path=req_path,
                    status_code=code,
                    latency_ms=lat_ms,
                    correlation_id=correlation_id,
                    content_type=ct or None,
                    payload_json=p_json,
                    payload_text=p_text,
                    truncated=truncated,
                    timestamp=datetime.now(UTC).isoformat(),
                )

            ignore_keys = await get_session_ignore_keys(
                self.redis,
                session_id,
                self.settings.default_volatile_keys,
            )
            delta = compare_tap_events(
                session_id=session_id,
                base_branch=base_inst.branch_name,
                compare_branch=cmp_inst.branch_name,
                base_event=_to_tap_event(base_inst, base_res),
                compare_event=_to_tap_event(cmp_inst, cmp_res),
                ignore_keys=ignore_keys,
            )
            if comparator is not None:
                await comparator.persist_and_broadcast(delta)
            else:
                await self.publish_stream_event(
                    session_id,
                    event_type="runtime_delta",
                    branch="diff",
                    service=delta.channel,
                    payload=delta.model_dump(),
                )
            return delta
        finally:
            if comparator is not None:
                comparator.discard_correlation_waiter(correlation_id)

    async def delete_session(
        self,
        session_id: str,
        *,
        reason: str | None = None,
    ) -> DeleteSessionResponse | None:
        session = await self.get_session(session_id)
        session_dir = self.settings.sandbox_base_dir / session_id

        comp = self._comparators.pop(session_id, None)
        if comp is not None:
            await comp.stop()

        stask = self._session_tasks.pop(session_id, None)
        if stask and not stask.done():
            stask.cancel()
            await asyncio.gather(stask, return_exceptions=True)

        instance_ids = [inst.instance_id for inst in session.instances] if session else []
        for iid in instance_ids:
            for tmap in (self._branch_tasks, self._log_tasks, self._health_tasks):
                t = tmap.pop(iid, None)
                if t and not t.done():
                    t.cancel()
                    await asyncio.gather(t, return_exceptions=True)

        if instance_ids:
            await cast(Awaitable[int], self.redis.srem(ACTIVE_INSTANCES_SET_KEY, *instance_ids))
            await asyncio.gather(
                *(self.sandbox_manager.cleanup_instance_resources(iid) for iid in instance_ids),
                return_exceptions=True,
            )

        if session_dir.exists():
            await asyncio.to_thread(shutil.rmtree, session_dir, True)

        # Remove tap streams, deltas history, activity heartbeat, and ignore_keys state from Redis
        tap_keys: list[str] = [
            deltas_list_key(session_id),
            ignore_keys_redis_key(session_id),
            self.activity_key(session_id),
        ]
        if session:
            for inst in session.instances:
                tap_keys.append(tap_stream_key(session_id, inst.branch_slug))
        for iid in instance_ids:
            tap_keys.append(upstream_port_redis_key(iid))
            self._instance_secrets.pop(iid, None)
        async for key in self.redis.scan_iter(match=f"branchbox:tap:{session_id}:*"):
            tap_keys.append(key)
        if tap_keys:
            await self.redis.delete(*set(tap_keys))

        if session is None:
            return None

        message = reason or "All branch sandboxes stopped and isolated networks destroyed."
        lock = self._get_session_lock(session_id)
        async with lock:
            fresh = await self.get_session(session_id) or session
            fresh.instances = [
                inst.model_copy(
                    update={
                        "status": "stopped",
                        "container_id": None,
                        "tap_container_id": None,
                        "terminal_available": False,
                        "error": reason or inst.error,
                    }
                )
                for inst in fresh.instances
            ]
            await self._save_session(fresh)

        self._session_locks.pop(session_id, None)
        self._metrics["sessions_deleted"] += 1

        for inst in session.instances:
            await self.publish_stream_event(
                session_id,
                event_type="status",
                branch=inst.branch_name,
                service=None,
                payload={
                    "session_status": "stopped",
                    "instance_id": inst.instance_id,
                    "branch_slug": inst.branch_slug,
                    "status": "stopped",
                    "container_id": None,
                    "network_name": "isolated",
                    "terminal_available": False,
                    "error": reason,
                },
            )
            await self.publish_log(
                session_id,
                inst.branch_name,
                f"[branchbox] {message}",
                default_service="branchbox",
            )

        return DeleteSessionResponse(
            session_id=session_id,
            status="stopped",
            deleted=True,
            message=message,
        )

    async def record_resource_metrics(
        self,
        session_id: str,
        instance_id: str,
        branch_name: str,
        branch_slug: str,
        metrics: ResourceMetrics,
        *,
        announce_oom: bool = False,
        crashed_oom: bool = False,
    ) -> None:
        lock = self._get_session_lock(session_id)
        async with lock:
            session = await self.get_session(session_id)
            if session is None or session.status == "stopped":
                return
            changed = False
            crashed_now = False
            for idx, inst in enumerate(session.instances):
                if inst.instance_id == instance_id:
                    updates: dict[str, object] = {"resource_metrics": metrics}
                    if crashed_oom and inst.status == "running":
                        updates["status"] = "failed"
                        updates["error"] = "Sandbox terminated by cgroup OOM killer (memory limit exceeded)."
                        updates["error_code"] = "oom_killed"
                        updates["terminal_available"] = False
                        crashed_now = True
                    session.instances[idx] = inst.model_copy(update=updates)
                    changed = True
                    break
            if changed:
                await self._save_session(session)

        if crashed_now:
            await cast(Awaitable[int], self.redis.srem(ACTIVE_INSTANCES_SET_KEY, instance_id))

        await self.publish_stream_event(
            session_id,
            event_type="resource_metrics",
            branch=branch_name,
            service=None,
            payload={
                "instance_id": instance_id,
                "branch_slug": branch_slug,
                "metrics": metrics.model_dump(),
            },
            persist_history=False,
        )

        if announce_oom:
            await self.publish_log(
                session_id,
                branch_name,
                f"[security] OOMKilled triggered in branch '{branch_name}' (hard memory limit enforced; swap disabled).",
                default_service="security",
            )
        if crashed_now:
            await self.publish_stream_event(
                session_id,
                event_type="status",
                branch=branch_name,
                service=None,
                payload={
                    "session_status": session.status,
                    "instance_id": instance_id,
                    "branch_slug": branch_slug,
                    "status": "failed",
                    "terminal_available": False,
                    "error": "Sandbox terminated by cgroup OOM killer (memory limit exceeded).",
                    "error_code": "oom_killed",
                },
            )

    async def extend_session(self, session_id: str) -> ExtendSessionResponse | None:
        lock = self._get_session_lock(session_id)
        async with lock:
            session = await self.get_session(session_id)
            if session is None:
                return None
            if session.status == "stopped":
                raise ValueError("Cannot extend a stopped sandbox session.")

            now_dt = datetime.now(UTC)
            now_iso = now_dt.isoformat()
            try:
                created_dt = datetime.fromisoformat(session.created_at.replace("Z", "+00:00"))
            except ValueError:
                created_dt = now_dt

            if session.max_expires_at:
                try:
                    max_dt = datetime.fromisoformat(session.max_expires_at.replace("Z", "+00:00"))
                except ValueError:
                    max_dt = created_dt + timedelta(minutes=self.settings.sandbox_max_lifetime_minutes)
            else:
                max_dt = created_dt + timedelta(minutes=self.settings.sandbox_max_lifetime_minutes)

            candidate_exp = now_dt + timedelta(minutes=self.settings.sandbox_idle_ttl_minutes)
            new_exp_dt = min(candidate_exp, max_dt)

            session.expires_at = new_exp_dt.isoformat()
            session.max_expires_at = max_dt.isoformat()
            session.last_activity_at = now_iso
            session.extended_count = int(session.extended_count or 0) + 1
            await self._save_session(session)

        await self.redis.set(
            self.activity_key(session_id),
            now_iso,
            ex=self.settings.session_redis_ttl_seconds,
        )

        primary_branch = session.instances[0].branch_name if session.instances else session.base_branch
        primary_inst = session.instances[0] if session.instances else None
        if primary_inst is not None:
            await self.publish_stream_event(
                session_id,
                event_type="status",
                branch=primary_inst.branch_name,
                service=None,
                payload={
                    "session_status": session.status,
                    "instance_id": primary_inst.instance_id,
                    "branch_slug": primary_inst.branch_slug,
                    "status": primary_inst.status,
                    "expires_at": session.expires_at,
                    "max_expires_at": session.max_expires_at,
                    "extended_count": session.extended_count,
                },
            )
            await self.publish_log(
                session_id,
                primary_branch,
                f"[branchbox] Session extended (+{self.settings.sandbox_idle_ttl_minutes}m idle TTL, expires {session.expires_at}).",
                default_service="branchbox",
            )

        return ExtendSessionResponse(
            session_id=session_id,
            expires_at=session.expires_at,
            max_expires_at=session.max_expires_at or max_dt.isoformat(),
            idle_ttl_minutes=self.settings.sandbox_idle_ttl_minutes,
            extended_count=session.extended_count,
        )
