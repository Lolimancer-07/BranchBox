import asyncio
import base64
import json
import logging
import re
import secrets
import shutil
import time
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Literal, cast
from urllib.parse import urlparse

import docker
import httpx
from docker.errors import APIError
from redis.asyncio import Redis

from app.config import Settings
from app.schemas import (
    BackingServiceHealth,
    BranchInstance,
    BranchStatus,
    BuildMode,
    DeleteSessionResponse,
    DetectedStack,
    DiagnosticDetail,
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
    SessionOverrides,
    SessionServicesResponse,
    StageTimings,
    TapEvent,
)
from app.services.backing_services import BackingRequirements, detect_backing_requirements
from app.services.build_scheduler import (
    PRIORITY_BACKGROUND,
    PRIORITY_COMPARE,
    PRIORITY_INTERACTIVE,
    PRIORITY_RESTART,
    PriorityBuildScheduler,
    SingleFlightBuildCoordinator,
    build_cache_tag,
    compute_build_key,
    compute_shared_layer_cache_key,
)
from app.services.builder import (
    BuildError,
    BuildHealOptions,
    _worker_base_candidate,
    apply_fast_preview_node_guards,
    build_fast_standard_image,
    build_native_dockerfile_image,
    build_polyglot_image,
    build_recipe_image,
    build_sandbox_slug,
    build_static_html_image,
    build_with_nixpacks,
    can_use_fast_standard,
    compute_capped_node_heap_mb,
    inspect_nixpacks_plan,
    is_prewarmed_base_error,
    mark_worker_prewarmed_unavailable,
    select_prewarmed_base_image,
    strip_tsc_build_prefix,
)
from app.services.detector import BranchboxConfigError, detect_stack
from app.services.diagnostics import analyze_failure, classify_failure, scrub_diagnostic_text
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
from app.services.git_credentials import WorkspaceCredentialService
from app.services.git_provider import fetch_optional_submodules_and_lfs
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
from app.services.repo_cache import fast_clone_with_mirror_cache
from app.services.sandbox_manager import SandboxManager, SandboxStartupError
from app.services.stream_service import (
    StreamService,
    stream_channel_name,
    stream_history_redis_key,
    stream_seq_redis_key,
)
from app.services.timing import MetricsRegistry, StageTimer, log_stage_event
from app.services.upload_service import (
    compute_workspace_fingerprints,
    safe_extract_zip,
    sanitize_project_name,
)

logger = logging.getLogger("branchbox.orchestrator")

SESSION_INDEX_KEY = "branchbox:sessions:index"
ACTIVE_SESSIONS_SET_KEY = "branchbox:sessions:active"


class BranchRestartConflictError(RuntimeError):
    """Raised when a branch restart is already in progress or invalid for current state."""


class BranchRestartFailedError(RuntimeError):
    """Raised when restarting a branch fails cleanly after marking state failed."""


class GitOnlyOperationError(RuntimeError):
    """Raised when a Git-only operation (compare branch, diff) is requested on an upload session."""

    status_code: int = 400


@dataclass
class _BuildAutoHealState:
    """Tracks automatic build recovery state and bounds retries cleanly per branch."""

    enabled: bool = True
    max_attempts: int = 2
    attempts_used: int = 0
    has_custom_build_cmd: bool = False
    heal_opts: BuildHealOptions = field(default_factory=BuildHealOptions)
    applied_codes: set[str] = field(default_factory=set)
    applied_actions: list[str] = field(default_factory=list)


def _sanitize_project_cache_id(raw_id: str | None) -> str:
    cleaned = re.sub(r"[^a-zA-Z0-9._-]", "-", (raw_id or "").strip()).strip(".-")
    return cleaned[:48]


def _is_non_nixpacks_fixable_error(exc: BaseException) -> bool:
    parts = [str(exc)]
    tail = getattr(exc, "error_tail", None)
    if isinstance(tail, (list, tuple)):
        parts.extend(str(item) for item in tail)
    combined = "\n".join(parts).lower()
    return any(
        tok in combined
        for tok in (
            "no space left on device",
            "enospc",
            "disk quota exceeded",
            "no matching distribution",
            "resolutionimpossible",
            "could not find a version",
            "err_pnpm_",
            "npm error",
            "error ts",
            "type error:",
            "syntaxerror",
            "indentationerror",
            "cannot find module",
            "module not found",
            "modulenotfounderror",
            "cannot find package",
            "failed to compile",
            "c/c++ library or cli repo detected",
            "no runnable web server found",
        )
    )


class SessionOrchestrator:
    """Coordinates parallel multi-branch sandbox lifecycles, diffs, and multiplexed streaming."""

    def __init__(
        self,
        settings: Settings,
        redis_client: Redis,
        docker_client: docker.DockerClient,
        sandbox_manager: SandboxManager,
        *,
        cred_service: WorkspaceCredentialService | None = None,
    ) -> None:
        self.settings = settings
        self.redis = redis_client
        self.docker = docker_client
        self.sandbox_manager = sandbox_manager
        self.cred_service = cred_service
        if cred_service is not None:
            self.sandbox_manager.set_credential_service(cred_service)
        self.stream_service = StreamService(settings=settings, redis_client=redis_client)
        self.build_scheduler = PriorityBuildScheduler(
            max_concurrent=settings.max_concurrent_builds,
            per_session_limit=settings.per_session_build_concurrency,
            redis_client=redis_client,
            lock_ttl_seconds=settings.build_lock_ttl_seconds,
        )
        self.build_coordinator = SingleFlightBuildCoordinator(
            redis_client,
            docker_client,
            lock_ttl_seconds=settings.build_lock_ttl_seconds,
        )
        self._session_locks: dict[str, asyncio.Lock] = {}
        self._session_tasks: dict[str, asyncio.Task[None]] = {}
        self._branch_tasks: dict[str, asyncio.Task[None]] = {}
        self._log_tasks: dict[str, asyncio.Task[None]] = {}
        self._health_tasks: dict[str, asyncio.Task[None]] = {}
        self._restarting_instances: set[str] = set()
        self._comparators: dict[str, DiffComparator] = {}
        self._instance_secrets: dict[str, list[str]] = {}
        self._session_overrides: dict[str, SessionOverrides] = {}
        self._session_env_overrides: dict[str, dict[str, str]] = {}
        self._session_tokens: dict[str, str] = {}
        self._upload_fingerprints: dict[str, tuple[str, str]] = {}
        self._session_started: dict[str, float] = {}
        self._session_preflight_ms: dict[str, float] = {}
        self._project_state_hook: Callable[[SandboxSession, BranchInstance | None], Awaitable[None]] | None = None
        self.metrics_registry = MetricsRegistry()
        self._metrics: dict[str, int] = self.metrics_registry.counters_snapshot()

    def set_credential_service(self, cred_service: WorkspaceCredentialService | None) -> None:
        self.cred_service = cred_service
        self.sandbox_manager.set_credential_service(cred_service)

    def set_project_state_hook(
        self,
        hook: Callable[[SandboxSession, BranchInstance | None], Awaitable[None]] | None,
    ) -> None:
        self._project_state_hook = hook

    @staticmethod
    def persistent_project_image_name(project_id: str) -> str:
        return f"branchbox-proj-{project_id}:latest"

    async def _notify_project_hook(
        self,
        session: SandboxSession,
        target: BranchInstance | None = None,
    ) -> None:
        if not session.persistent_project_id or self._project_state_hook is None:
            return
        try:
            await self._project_state_hook(session, target)
        except Exception as exc:
            logger.debug("Project state sync hook skipped for %s: %s", session.persistent_project_id, exc)

    def _inc_metric(self, name: str, delta: int = 1) -> int:
        val = self.metrics_registry.inc(name, delta)
        self._metrics[name] = val
        return val

    def metrics_snapshot(self) -> dict[str, int]:
        extra = {
            "active_branch_tasks": len(self._branch_tasks),
            "active_comparators": len(self._comparators),
            "active_builds": self.build_scheduler.active_count,
            "build_queue_waiting": self.build_scheduler.waiting_count,
        }
        merged = self.metrics_registry.counters_snapshot(self._metrics)
        merged.update(extra)
        return merged

    def metrics_detail(self) -> dict[str, object]:
        counters = self.metrics_snapshot()
        return {
            "counters": counters,
            "histograms": self.metrics_registry.histograms_snapshot(),
            "build_queue": {
                "max_concurrent_builds": self.settings.max_concurrent_builds,
                "per_session_build_concurrency": self.settings.per_session_build_concurrency,
                "active_builds": self.build_scheduler.active_count,
                "waiting": self.build_scheduler.waiting_count,
            },
            "cache": {
                "build_cache_hits": counters.get("build_cache_hits", 0),
                "build_dedupes": counters.get("build_dedupes", 0),
                "clone_cache_hits": counters.get("clone_cache_hits", 0),
                "registry_cache_hits": counters.get("registry_cache_hits", 0),
                "registry_fail_opens": counters.get("registry_fail_opens", 0),
            },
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
            if sess is None or sess.status == "stopped" or sess.persistent_project_id:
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
            pipe.zadd(SESSION_INDEX_KEY, {session.session_id: time.time()})
            if session.status == "stopped":
                pipe.srem(ACTIVE_SESSIONS_SET_KEY, session.session_id)
            else:
                pipe.sadd(ACTIVE_SESSIONS_SET_KEY, session.session_id)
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
        diagnostic: DiagnosticDetail | None = None,
        timings: StageTimings | None = None,
        backing_services: list[str] | None = None,
        backing_service_status: list[BackingServiceHealth] | None = None,
        effective_config_source: str | None = None,
        auto_heals: list[str] | None = None,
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
                    if diagnostic is not None:
                        updates["diagnostic"] = diagnostic
                    elif error == "" and error_code == "":
                        updates["diagnostic"] = None
                    if timings is not None:
                        updates["timings"] = timings
                    if backing_services is not None:
                        updates["backing_services"] = backing_services
                    if backing_service_status is not None:
                        updates["backing_service_status"] = backing_service_status
                    if effective_config_source is not None:
                        updates["effective_config_source"] = effective_config_source
                    if auto_heals is not None:
                        updates["auto_heals"] = list(auto_heals)
                    eff_status = str(updates.get("status", inst.status))
                    eff_cid = updates.get("container_id", inst.container_id)
                    updates["terminal_available"] = (eff_status == "running" and bool(eff_cid))
                    target = inst.model_copy(update=updates)
                    session.instances[idx] = target
                    break

            if target is None:
                return session, None

            await self._save_session(session)

        if status is not None or error is not None or detected_stack is not None:
            await self._notify_project_hook(session, target)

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
                    "backing_services": target.backing_services,
                    "effective_config_source": target.effective_config_source,
                    "diagnostic": target.diagnostic.model_dump() if target.diagnostic else None,
                    "timings": target.timings.model_dump() if target.timings else None,
                    "expires_at": session.expires_at,
                    "max_expires_at": session.max_expires_at,
                    "extended_count": session.extended_count,
                    "error": target.error,
                    "error_code": target.error_code,
                    "auto_heals": list(target.auto_heals),
                },
            )

        if timings is not None and status is None:
            await self.publish_stream_event(
                session_id,
                event_type="timing",
                branch=target.branch_name,
                service="timing",
                payload={
                    "instance_id": target.instance_id,
                    "branch_slug": target.branch_slug,
                    "timings": target.timings.model_dump() if target.timings else None,
                },
                persist_history=False,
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

    def _store_session_overrides(
        self,
        session_id: str,
        overrides: SessionOverrides | None,
        *,
        merge_env: bool = False,
    ) -> None:
        if overrides is None:
            return
        # Never store raw env_overrides secret values in shared override object persisted/reused carelessly
        self._session_overrides[session_id] = overrides.model_copy(
            update={"env_overrides": {k: "" for k in overrides.env_overrides}}
        )
        if overrides.env_overrides:
            if merge_env:
                merged_env = dict(self._session_env_overrides.get(session_id, {}))
                merged_env.update(overrides.env_overrides)
            else:
                merged_env = dict(overrides.env_overrides)
            self._session_env_overrides[session_id] = merged_env
            self._instance_secrets[f"__session_{session_id}"] = [
                v for v in merged_env.values() if len(v) >= 4
            ]

    def _merge_session_env(self, session_id: str, extra_env_vars: dict[str, str] | None) -> None:
        if not extra_env_vars:
            return
        merged_env = dict(self._session_env_overrides.get(session_id, {}))
        merged_env.update(extra_env_vars)
        self._session_env_overrides[session_id] = merged_env
        existing_secrets = list(self._instance_secrets.get(f"__session_{session_id}", ()))
        for val in merged_env.values():
            if len(val) >= 4 and val not in existing_secrets:
                existing_secrets.append(val)
        if existing_secrets:
            self._instance_secrets[f"__session_{session_id}"] = existing_secrets

    async def create_session(
        self,
        repo_url: str,
        branches: list[str],
        token: str | None = None,
        *,
        owner_id: str = "local",
        overrides: SessionOverrides | None = None,
        persistent_project_id: str | None = None,
        workspace_volume_name: str | None = None,
        extra_env_vars: dict[str, str] | None = None,
    ) -> SandboxSession:
        request_started = time.monotonic()
        preflight_started = time.monotonic()
        parsed = await check_repo_preflight(
            repo_url,
            sandbox_base_dir=self.settings.sandbox_base_dir,
            token=token or self.settings.github_token,
            max_repo_size_mb=self.settings.max_repo_size_mb,
            allow_local_fixtures=self.settings.allow_local_fixtures,
            redis_client=self.redis,
        )
        preflight_ms = round((time.monotonic() - preflight_started) * 1000.0, 2)
        clean_branches = [validate_branch_name(b) for b in branches]
        await verify_branches_exist(
            parsed,
            clean_branches,
            token=token or self.settings.github_token,
            redis_client=self.redis,
        )

        session_id = await self._generate_unique_session_id()
        self._session_started[session_id] = request_started
        self._session_preflight_ms[session_id] = preflight_ms
        self._session_tokens[session_id] = token or ""
        self._store_session_overrides(session_id, overrides)
        self._merge_session_env(session_id, extra_env_vars)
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
                    persistent_project_id=persistent_project_id,
                    workspace_volume_name=workspace_volume_name,
                )
            )

        session = SandboxSession(
            session_id=session_id,
            owner_id=owner_id,
            persistent_project_id=persistent_project_id,
            workspace_volume_name=workspace_volume_name,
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
            overrides_configured=overrides is not None,
            override_root_subdir=overrides.root_subdir if overrides else None,
            timings=StageTimings(
                preflight_ms=preflight_ms,
                stages_ms={"preflight_ms": preflight_ms},
            ),
        )

        await self._save_session(session)
        if instances:
            await cast(
                Awaitable[int],
                self.redis.sadd(ACTIVE_INSTANCES_SET_KEY, *(inst.instance_id for inst in instances)),
            )
        self._inc_metric("sessions_created")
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

    async def create_upload_session(
        self,
        *,
        staged_zip_path: Path,
        raw_project_name: str | None,
        compressed_size_bytes: int,
        owner_id: str = "local",
        overrides: SessionOverrides | None = None,
        persistent_project_id: str | None = None,
        workspace_volume_name: str | None = None,
        extra_env_vars: dict[str, str] | None = None,
    ) -> SandboxSession:
        request_started = time.monotonic()
        preflight_started = time.monotonic()
        session_id = await self._generate_unique_session_id()
        project_slug = sanitize_project_name(raw_project_name, fallback="local-project")
        raw_display = re.sub(r"[\x00-\x1f\x7f]+", "", (raw_project_name or "").strip())
        if raw_display.lower().endswith(".zip"):
            raw_display = raw_display[:-4]
        raw_display = raw_display.replace("\\", "/").rsplit("/", 1)[-1].strip()
        display_name = raw_display[:80] or project_slug

        branch_name = "local"
        instance_id = f"{session_id}-0"
        slug = build_sandbox_slug(branch_name, project_slug, session_id)
        net_name = self.sandbox_manager.network_name(instance_id)
        preview_url = f"{self.settings.public_scheme}://{slug}.{self.settings.preview_domain}"
        session_dir = self.settings.sandbox_base_dir / session_id
        dest_dir = self.sandbox_manager.branch_clone_dir(session_id, slug)

        try:
            extract_res = await asyncio.to_thread(
                safe_extract_zip,
                staged_zip_path,
                dest_dir,
                max_files=self.settings.max_upload_files,
                max_uncompressed_bytes=self.settings.max_upload_uncompressed_bytes,
                delete_archive=True,
            )
            preflight_ms = round((time.monotonic() - preflight_started) * 1000.0, 2)
            self._session_started[session_id] = request_started
            self._session_preflight_ms[session_id] = preflight_ms
            self._session_tokens[session_id] = ""
            self._upload_fingerprints[session_id] = (
                extract_res.content_fingerprint,
                extract_res.lockfile_fingerprint,
            )
            self._store_session_overrides(session_id, overrides)
            self._merge_session_env(session_id, extra_env_vars)

            now_dt = datetime.now(UTC)
            expires_dt = now_dt + timedelta(minutes=self.settings.sandbox_idle_ttl_minutes)
            max_expires_dt = now_dt + timedelta(minutes=self.settings.sandbox_max_lifetime_minutes)
            now_iso = now_dt.isoformat()
            expires_iso = expires_dt.isoformat()
            max_expires_iso = max_expires_dt.isoformat()

            instance = BranchInstance(
                instance_id=instance_id,
                branch_name=branch_name,
                branch_slug=slug,
                commit_sha=extract_res.content_fingerprint[:12] if extract_res.content_fingerprint else None,
                status="queued",
                network_name=net_name,
                preview_url=preview_url,
                source_type="upload",
                project_name=display_name,
                upload_file_count=extract_res.file_count,
                upload_size_bytes=compressed_size_bytes,
                persistent_project_id=persistent_project_id,
                workspace_volume_name=workspace_volume_name,
            )

            session = SandboxSession(
                session_id=session_id,
                owner_id=owner_id,
                source_type="upload",
                project_name=display_name,
                upload_file_count=extract_res.file_count,
                upload_size_bytes=compressed_size_bytes,
                persistent_project_id=persistent_project_id,
                workspace_volume_name=workspace_volume_name,
                repo_url=f"upload://local/{project_slug}",
                owner="local",
                repo_name=project_slug,
                base_branch=branch_name,
                compare_branch=None,
                preview_url=preview_url,
                instances=[instance],
                status="initializing",
                created_at=now_iso,
                expires_at=expires_iso,
                max_expires_at=max_expires_iso,
                last_activity_at=now_iso,
                extended_count=0,
                updated_at=now_iso,
                overrides_configured=overrides is not None,
                override_root_subdir=overrides.root_subdir if overrides else None,
                timings=StageTimings(
                    preflight_ms=preflight_ms,
                    stages_ms={"preflight_ms": preflight_ms},
                ),
            )

            await self._save_session(session)
            await cast(
                Awaitable[int],
                self.redis.sadd(ACTIVE_INSTANCES_SET_KEY, instance_id),
            )
            self._inc_metric("sessions_created")
            await self.redis.set(
                self.activity_key(session_id),
                now_iso,
                ex=self.settings.session_redis_ttl_seconds,
            )

            await self.publish_log(
                session_id,
                branch_name,
                (
                    f"[branchbox] Queued local upload '{display_name}' "
                    f"({extract_res.file_count} files, {compressed_size_bytes} bytes zip) -> {preview_url}"
                ),
                default_service="branchbox",
            )

            session_task = asyncio.create_task(
                self._run_session(session),
                name=f"branchbox-session-{session_id}",
            )
            self._session_tasks[session_id] = session_task
            return session
        except Exception:
            staged_zip_path.unlink(missing_ok=True)
            self._upload_fingerprints.pop(session_id, None)
            self._session_overrides.pop(session_id, None)
            self._session_env_overrides.pop(session_id, None)
            self._session_tokens.pop(session_id, None)
            self._session_started.pop(session_id, None)
            self._session_preflight_ms.pop(session_id, None)
            self._instance_secrets.pop(f"__session_{session_id}", None)
            if session_dir.exists():
                await asyncio.to_thread(shutil.rmtree, session_dir, True)
            raise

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
        existing_session = await self.get_session(session_id)
        if existing_session is None:
            return None
        if existing_session.source_type == "upload":
            raise GitOnlyOperationError(
                "Comparison branches are only supported for Git repository sessions."
            )
        clean_branch = validate_branch_name(branch)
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
            self._provision_branch(session, new_inst, priority=PRIORITY_COMPARE),
            name=f"branchbox-branch-{new_inst.instance_id}",
        )
        self._branch_tasks[new_inst.instance_id] = branch_task
        return session

    async def retry_session(
        self,
        session_id: str,
        *,
        overrides: SessionOverrides | None = None,
        branches: list[str] | None = None,
    ) -> SandboxSession | None:
        session = await self.get_session(session_id)
        if session is None:
            return None
        if session.status == "stopped":
            raise ValueError("Cannot retry a stopped session.")
        if session.source_type == "upload" and session.instances:
            primary_dir = self.sandbox_manager.branch_clone_dir(session_id, session.instances[0].branch_slug)
            if not primary_dir.is_dir():
                raise BranchboxConfigError(
                    "Uploaded workspace is no longer available on disk; please re-upload the folder."
                )

        self._store_session_overrides(session_id, overrides, merge_env=True)

        target_set = set(branches) if branches else None
        targets: list[BranchInstance] = []
        lock = self._get_session_lock(session_id)
        async with lock:
            fresh = await self.get_session(session_id)
            if fresh is None:
                return None
            if overrides is not None:
                fresh.overrides_configured = True
                fresh.override_root_subdir = overrides.root_subdir
            for idx, inst in enumerate(fresh.instances):
                should_retry = (
                    inst.branch_name in target_set
                    if target_set is not None
                    else inst.status == "failed"
                )
                if not should_retry:
                    continue
                if inst.instance_id in self._branch_tasks and not self._branch_tasks[inst.instance_id].done():
                    raise ValueError(f"Branch '{inst.branch_name}' is currently provisioning.")
                reset_inst = inst.model_copy(
                    update={
                        "status": "queued",
                        "error": None,
                        "error_code": None,
                        "diagnostic": None,
                        "auto_heals": [],
                        "terminal_available": False,
                    }
                )
                fresh.instances[idx] = reset_inst
                targets.append(reset_inst)
            if targets:
                await self._save_session(fresh)
                await cast(
                    Awaitable[int],
                    self.redis.sadd(ACTIVE_INSTANCES_SET_KEY, *(t.instance_id for t in targets)),
                )
            session = fresh

        for inst in targets:
            await self.publish_log(
                session_id,
                inst.branch_name,
                f"[branchbox] Retrying '{inst.branch_name}' with updated configuration...",
                default_service="branchbox",
            )
            task = asyncio.create_task(
                self._provision_branch(session, inst, priority=PRIORITY_RESTART),
                name=f"branchbox-branch-{inst.instance_id}",
            )
            self._branch_tasks[inst.instance_id] = task
        return session

    async def _build_nixpacks_or_fast(
        self,
        *,
        clone_dir: Path,
        img_name: str,
        stack: DetectedStack,
        build_log: Callable[[str], Awaitable[None]],
        sys_log: Callable[[str], Awaitable[None]],
        cache_registry: str = "",
        cache_key: str = "",
        telemetry_out: dict[str, Any] | None = None,
        heal_opts: BuildHealOptions | None = None,
        exclude_vcs_context: bool = True,
    ) -> None:
        nix_start_cmd: str | None = None
        nix_build_cmd: str | None = None
        nix_pkgs: list[str] | None = None
        primary_svc = stack.services[0] if len(stack.services) == 1 else None
        if primary_svc is not None:
            if stack.apt_pkgs:
                nix_pkgs = list(stack.apt_pkgs)
            if stack.source in {"branchbox_yml"} or stack.setup_cmd or primary_svc.build_cmd or primary_svc.cmd:
                if stack.source != "heuristic":
                    nix_build_cmd = primary_svc.build_cmd
                    nix_start_cmd = primary_svc.cmd
                elif not (clone_dir / "Procfile").is_file():
                    if primary_svc.build_cmd and stack.has_go:
                        nix_build_cmd = primary_svc.build_cmd
                        nix_start_cmd = primary_svc.cmd
                    elif stack.has_python:
                        nix_start_cmd = primary_svc.cmd

        if nix_build_cmd and heal_opts is not None and heal_opts.ts_eslint_bypassed and stack.preview_mode == "fast":
            stripped_cmd, changed = strip_tsc_build_prefix(nix_build_cmd)
            if changed:
                nix_build_cmd = stripped_cmd

        nix_dir = clone_dir / stack.root_subdir if stack.root_subdir and stack.root_subdir != "." else clone_dir
        effective_heal = heal_opts or BuildHealOptions()

        built_fast = False
        if can_use_fast_standard(clone_dir, stack):
            fast_cmd = nix_start_cmd or (stack.services[0].cmd if stack.services else "")
            if fast_cmd:
                try:
                    await self._run_with_prewarmed_fallback(
                        stack=stack,
                        mode="fast_standard",
                        cache_registry=cache_registry,
                        sys_log=sys_log,
                        build_call=lambda force_cold: build_fast_standard_image(
                            clone_dir=clone_dir,
                            image_name=img_name,
                            stack=stack,
                            start_cmd=fast_cmd,
                            docker_buildkit=self.settings.docker_buildkit,
                            log_cb=build_log,
                            timeout_seconds=self.settings.build_timeout_seconds,
                            docker_client=self.docker,
                            force_cold=force_cold,
                            build_worker_url=self.settings.build_worker_url,
                            build_worker_token=self.settings.build_worker_token,
                            require_build_worker=self.settings.require_build_worker,
                            cache_registry=cache_registry,
                            cache_key=cache_key,
                            telemetry_out=telemetry_out,
                            relaxed_node_install=effective_heal.relaxed_node_install,
                            node_max_old_space_mb=effective_heal.node_max_old_space_mb,
                            exclude_vcs_context=exclude_vcs_context,
                        ),
                    )
                    built_fast = True
                except BuildError as fast_exc:
                    await sys_log(
                        f"[fast-build] Slim build fell back to Railpack ({fast_exc})"
                    )

        if not built_fast:
            plan = await inspect_nixpacks_plan(nix_dir)
            nix_provider = str(
                (plan.get("variables") or {}).get("NIXPACKS_METADATA", "")
            ).strip().lower()
            if (
                nix_start_cmd
                and stack.source == "heuristic"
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
                and any(tok in nix_start_cmd for tok in ("python", "uvicorn", "gunicorn", "streamlit", "flask", "fastapi"))
            ):
                nix_pkgs = list(dict.fromkeys([*(nix_pkgs or []), "python3"]))

            await build_with_nixpacks(
                clone_dir=nix_dir,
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
                cache_registry=cache_registry,
                cache_key=cache_key,
                telemetry_out=telemetry_out,
                relaxed_node_install=effective_heal.relaxed_node_install,
                node_max_old_space_mb=effective_heal.node_max_old_space_mb,
                exclude_vcs_context=exclude_vcs_context,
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

    async def _run_with_prewarmed_fallback(
        self,
        *,
        stack: DetectedStack,
        mode: str,
        cache_registry: str,
        sys_log: Callable[[str], Awaitable[None]],
        build_call: Callable[[bool], Awaitable[None]],
    ) -> None:
        try:
            await build_call(False)
        except BuildError as exc:
            if not is_prewarmed_base_error(exc):
                raise
            candidate = _worker_base_candidate(stack, mode=mode)
            err_lower = str(exc).lower()
            if candidate and cache_registry.strip() and (
                "manifest" in err_lower or "not found" in err_lower or "registry" in err_lower
            ):
                mark_worker_prewarmed_unavailable(cache_registry, candidate)
            elif not cache_registry.strip():
                prewarmed = await asyncio.to_thread(select_prewarmed_base_image, stack, self.docker)
                if prewarmed is None:
                    raise
            await sys_log(
                f"[{mode}] Pre-warmed build failed ({exc}); retrying cold Python {stack.python_version_hint} / upstream base build..."
            )
            await build_call(True)

    async def _try_auto_heal_build_failure(
        self,
        *,
        exc: BuildError,
        clone_dir: Path,
        nix_dir: Path | None,
        stack: DetectedStack,
        attempt_logs: list[str],
        heal_state: _BuildAutoHealState,
        sys_log: Callable[[str], Awaitable[None]],
        secret_values: Sequence[str] = (),
    ) -> DetectedStack | None:
        if not heal_state.enabled or heal_state.attempts_used >= heal_state.max_attempts:
            return None

        analysis = analyze_failure(
            exc,
            failing_stage="build",
            logs=attempt_logs,
            secret_values=secret_values,
        )
        code = analysis.detail.error_code

        if code in {"typescript_error", "eslint_error"}:
            if stack.preview_mode != "fast":
                return None
            if "ts_eslint" in heal_state.applied_codes:
                return None

            actions = await asyncio.to_thread(
                apply_fast_preview_node_guards,
                clone_dir,
                stack,
                target_dir=nix_dir,
                has_custom_build_cmd=heal_state.has_custom_build_cmd,
                force=True,
            )
            updated_services: list[ServiceSpec] = []
            svc_stripped = False
            for svc in stack.services:
                if svc.kind == "node_web" and svc.build_cmd:
                    stripped_cmd, changed = strip_tsc_build_prefix(svc.build_cmd)
                    if changed:
                        updated_services.append(svc.model_copy(update={"build_cmd": stripped_cmd}))
                        svc_stripped = True
                        continue
                updated_services.append(svc)
            next_stack = (
                stack.model_copy(update={"services": updated_services})
                if svc_stripped
                else stack
            )

            heal_state.attempts_used += 1
            heal_state.applied_codes.add("ts_eslint")
            heal_state.heal_opts.ts_eslint_bypassed = True
            err_kind = "TypeScript" if code == "typescript_error" else "ESLint"
            loc = f" in {analysis.offending_file}" if analysis.offending_file else ""
            await sys_log(
                f"[auto-heal] Detected {err_kind} error{loc} — bypassing typecheck in fast-preview and retrying "
                f"(attempt {heal_state.attempts_used}/{heal_state.max_attempts})..."
            )
            notice = (
                f"Bypassed {err_kind} check in fast-preview"
                + (f" ({analysis.offending_file})" if analysis.offending_file else "")
            )
            if actions and not analysis.offending_file:
                notice = f"{notice}: {actions[0]}"
            heal_state.applied_actions.append(notice)
            return next_stack

        if code == "lockfile_mismatch":
            if "lockfile_mismatch" in heal_state.applied_codes:
                return None
            heal_state.attempts_used += 1
            heal_state.applied_codes.add("lockfile_mismatch")
            heal_state.heal_opts.relaxed_node_install = True
            await sys_log(
                "[auto-heal] Detected lockfile mismatch — retrying package install with relaxed flags "
                f"(--no-frozen-lockfile / --legacy-peer-deps) (attempt {heal_state.attempts_used}/{heal_state.max_attempts})..."
            )
            heal_state.applied_actions.append(
                "Retried package install with relaxed lockfile flags (--no-frozen-lockfile / --legacy-peer-deps)"
            )
            return stack

        if code == "build_oom":
            if "build_oom" in heal_state.applied_codes:
                return None
            limits = self.settings.get_resource_limits(stack.resource_profile)
            capped_mb = compute_capped_node_heap_mb(limits.mem_limit, requested_mb=2048)
            heal_state.attempts_used += 1
            heal_state.applied_codes.add("build_oom")
            heal_state.heal_opts.node_max_old_space_mb = capped_mb
            await sys_log(
                f"[auto-heal] Detected build out-of-memory — retrying once with "
                f"NODE_OPTIONS=--max-old-space-size={capped_mb} and NEXT_TELEMETRY_DISABLED=1 "
                f"(attempt {heal_state.attempts_used}/{heal_state.max_attempts})..."
            )
            heal_state.applied_actions.append(
                f"Raised Node.js build memory limit (NODE_OPTIONS=--max-old-space-size={capped_mb})"
            )
            return stack

        return None

    async def _execute_with_auto_heal(
        self,
        *,
        clone_dir: Path,
        nix_dir: Path | None,
        stack: DetectedStack,
        heal_state: _BuildAutoHealState,
        attempt_logs: list[str],
        sys_log: Callable[[str], Awaitable[None]],
        secret_values: Sequence[str],
        run_attempt: Callable[[DetectedStack, BuildHealOptions], Awaitable[None]],
        session_id: str | None = None,
        instance_id: str | None = None,
    ) -> DetectedStack:
        current_stack = stack
        while True:
            attempt_logs.clear()
            try:
                await run_attempt(current_stack, heal_state.heal_opts)
                return current_stack
            except BuildError as exc:
                next_stack = await self._try_auto_heal_build_failure(
                    exc=exc,
                    clone_dir=clone_dir,
                    nix_dir=nix_dir,
                    stack=current_stack,
                    attempt_logs=attempt_logs,
                    heal_state=heal_state,
                    sys_log=sys_log,
                    secret_values=secret_values,
                )
                if next_stack is None:
                    raise
                if session_id and instance_id:
                    await self._mutate_instance(
                        session_id,
                        instance_id,
                        auto_heals=list(heal_state.applied_actions),
                    )
                current_stack = next_stack

    async def _build_single_stack(
        self,
        *,
        clone_dir: Path,
        img_name: str,
        stack: DetectedStack,
        public_env: dict[str, str],
        build_log: Callable[[str], Awaitable[None]],
        sys_log: Callable[[str], Awaitable[None]],
        cache_registry: str = "",
        cache_key: str = "",
        telemetry_out: dict[str, Any] | None = None,
        heal_opts: BuildHealOptions | None = None,
        exclude_vcs_context: bool = True,
        project_cache_id: str = "",
        export_cache: bool = False,
        export_cache_mode: str = "",
        unify_workspace: bool = False,
        build_secrets: dict[str, str] | None = None,
    ) -> None:
        await sys_log(f"[branchbox] Stage: building {stack.mode} image {img_name}")
        effective_heal = heal_opts or BuildHealOptions()
        if stack.mode in {"polyglot_supervisor", "nixpacks", "recipe"}:
            from app.services.builder import validate_polyglot_runnable_target

            validate_polyglot_runnable_target(clone_dir, stack)

        if stack.mode == "polyglot_supervisor":
            await self._run_with_prewarmed_fallback(
                stack=stack,
                mode="polyglot",
                cache_registry=cache_registry,
                sys_log=sys_log,
                build_call=lambda force_cold: build_polyglot_image(
                    build_secrets=build_secrets,
                    clone_dir=clone_dir,
                    image_name=img_name,
                    stack=stack,
                    build_args=public_env,
                    docker_buildkit=self.settings.docker_buildkit,
                    log_cb=build_log,
                    timeout_seconds=self.settings.build_timeout_seconds,
                    docker_client=self.docker,
                    force_cold=force_cold,
                    build_worker_url=self.settings.build_worker_url,
                    build_worker_token=self.settings.build_worker_token,
                    require_build_worker=self.settings.require_build_worker,
                    cache_registry=cache_registry,
                    cache_key=cache_key,
                    telemetry_out=telemetry_out,
                    relaxed_node_install=effective_heal.relaxed_node_install,
                    node_max_old_space_mb=effective_heal.node_max_old_space_mb,
                    allow_next_ts_fallback=effective_heal.allow_next_ts_fallback,
                    exclude_vcs_context=exclude_vcs_context,
                    project_cache_id=project_cache_id,
                    export_cache=export_cache,
                    export_cache_mode=export_cache_mode,
                    unify_workspace=unify_workspace,
                ),
            )
        elif stack.mode == "standard":
            if not can_use_fast_standard(clone_dir, stack) or not stack.services:
                raise BuildError("Standard template build not applicable; falling back to Railpack.")
            fast_cmd = stack.services[0].cmd
            await self._run_with_prewarmed_fallback(
                stack=stack,
                mode="fast_standard",
                cache_registry=cache_registry,
                sys_log=sys_log,
                build_call=lambda force_cold: build_fast_standard_image(
                    build_secrets=build_secrets,
                    clone_dir=clone_dir,
                    image_name=img_name,
                    stack=stack,
                    start_cmd=fast_cmd,
                    docker_buildkit=self.settings.docker_buildkit,
                    log_cb=build_log,
                    timeout_seconds=self.settings.build_timeout_seconds,
                    docker_client=self.docker,
                    force_cold=force_cold,
                    build_worker_url=self.settings.build_worker_url,
                    build_worker_token=self.settings.build_worker_token,
                    require_build_worker=self.settings.require_build_worker,
                    cache_registry=cache_registry,
                    cache_key=cache_key,
                    telemetry_out=telemetry_out,
                    relaxed_node_install=effective_heal.relaxed_node_install,
                    node_max_old_space_mb=effective_heal.node_max_old_space_mb,
                    allow_next_ts_fallback=effective_heal.allow_next_ts_fallback,
                    exclude_vcs_context=exclude_vcs_context,
                    project_cache_id=project_cache_id,
                    export_cache=export_cache,
                    export_cache_mode=export_cache_mode,
                    unify_workspace=unify_workspace,
                ),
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
                cache_registry=cache_registry,
                cache_key=cache_key,
                telemetry_out=telemetry_out,
                exclude_vcs_context=exclude_vcs_context,
            )
        elif stack.mode == "native_dockerfile":
            native_build_args = dict(public_env)
            if effective_heal.node_max_old_space_mb is not None:
                native_build_args.setdefault(
                    "NODE_OPTIONS",
                    f"--max-old-space-size={int(effective_heal.node_max_old_space_mb)}",
                )
                native_build_args.setdefault("NEXT_TELEMETRY_DISABLED", "1")
            await build_native_dockerfile_image(
                build_secrets=build_secrets,
                clone_dir=clone_dir,
                image_name=img_name,
                stack=stack,
                build_args=native_build_args,
                exclude_vcs_context=exclude_vcs_context,
                export_cache=export_cache,
                export_cache_mode=export_cache_mode,
                docker_buildkit=self.settings.docker_buildkit,
                log_cb=build_log,
                timeout_seconds=self.settings.build_timeout_seconds,
                build_worker_url=self.settings.build_worker_url,
                build_worker_token=self.settings.build_worker_token,
                require_build_worker=self.settings.require_build_worker,
                cache_registry=cache_registry,
                cache_key=cache_key,
                telemetry_out=telemetry_out,
            )
        elif stack.mode == "recipe":
            await self._run_with_prewarmed_fallback(
                stack=stack,
                mode="recipe",
                cache_registry=cache_registry,
                sys_log=sys_log,
                build_call=lambda force_cold: build_recipe_image(
                    build_secrets=build_secrets,
                    clone_dir=clone_dir,
                    image_name=img_name,
                    stack=stack,
                    docker_buildkit=self.settings.docker_buildkit,
                    log_cb=build_log,
                    timeout_seconds=self.settings.build_timeout_seconds,
                    docker_client=self.docker,
                    force_cold=force_cold,
                    build_worker_url=self.settings.build_worker_url,
                    build_worker_token=self.settings.build_worker_token,
                    require_build_worker=self.settings.require_build_worker,
                    cache_registry=cache_registry,
                    cache_key=cache_key,
                    telemetry_out=telemetry_out,
                    exclude_vcs_context=exclude_vcs_context,
                    project_cache_id=project_cache_id,
                    export_cache=export_cache,
                    export_cache_mode=export_cache_mode,
                    unify_workspace=unify_workspace,
                ),
            )
        else:
            svc = stack.services[0] if stack.services else None
            await build_with_nixpacks(
                clone_dir=clone_dir / stack.root_subdir, image_name=img_name,
                docker_buildkit=True, log_cb=build_log,
                start_cmd=svc.cmd if svc and svc.cmd not in {"nixpacks-start", "railpack-start"} else None,
                build_cmd=svc.build_cmd if svc else None,
                timeout_seconds=self.settings.build_timeout_seconds,
                build_worker_url=self.settings.build_worker_url,
                build_worker_token=self.settings.build_worker_token,
                require_build_worker=True, build_secrets=build_secrets,
                cache_registry=cache_registry, cache_key=cache_key,
                telemetry_out=telemetry_out, exclude_vcs_context=exclude_vcs_context,
            )

    async def build_static_bundle(
        self,
        *,
        clone_dir: Path,
        dest_dir: Path,
        stack: DetectedStack,
        build_log: Callable[[str], Awaitable[None]],
        sys_log: Callable[[str], Awaitable[None]],
        cache_registry: str = "",
        cache_key: str = "",
        project_cache_id: str = "",
        build_secrets: dict[str, str] | None = None,
    ) -> DetectedStack:
        """Build static frontend assets into a host release directory for shared Nginx hosting."""
        from app.services.builder import copy_static_tree

        dest_dir.mkdir(parents=True, exist_ok=True)
        os.chmod(dest_dir, 0o755)
        if stack.mode == "static_html" and not stack.services[0].build_cmd if stack.services else stack.mode == "static_html":
            static_sub = (stack.static_root or stack.output_dir or ".").strip("/")
            src_root = clone_dir if not static_sub or static_sub == "." else (clone_dir / static_sub)
            copied = await asyncio.to_thread(copy_static_tree, src_root, dest_dir)
            if copied == 0:
                raise BuildError(f"Static HTML directory '{static_sub or '.'}' contains no servable files.")
            await build_log(f"[static-host] Packaged {copied} static asset(s) directly without container overhead")
            return stack

        spa_dir = stack.static_spa_output_dir or stack.output_dir or "dist"
        eff_stack = stack.model_copy(
            update={
                "preview_mode": "production",
                "mode": "standard",
                "static_spa_output_dir": spa_dir,
            }
        )
        start_cmd = eff_stack.services[0].cmd if eff_stack.services else "echo static"
        await build_log(f"[static-host] Exporting static SPA output ('{spa_dir}') for shared host...")
        async with self.build_scheduler.slot(f"static:{project_cache_id or dest_dir.name}"):
            await build_fast_standard_image(
                clone_dir=clone_dir,
                image_name=f"static-{project_cache_id or dest_dir.name}",
                stack=eff_stack,
                start_cmd=start_cmd,
                docker_buildkit=self.settings.docker_buildkit,
                log_cb=build_log,
                timeout_seconds=self.settings.build_timeout_seconds,
                docker_client=self.docker,
                build_worker_url=self.settings.build_worker_url,
                build_worker_token=self.settings.build_worker_token,
                require_build_worker=self.settings.require_build_worker,
                cache_registry=cache_registry,
                cache_key=cache_key,
                exclude_vcs_context=True,
                project_cache_id=project_cache_id,
                build_secrets=build_secrets,
                static_export_only=True,
                static_dest_dir=dest_dir,
            )
        await sys_log(f"[static-host] Static export ready in {dest_dir}")
        return eff_stack

    async def build_production_image(
        self,
        *,
        clone_dir: Path,
        img_name: str,
        stack: DetectedStack,
        public_env: dict[str, str],
        build_log: Callable[[str], Awaitable[None]],
        sys_log: Callable[[str], Awaitable[None]],
        cache_registry: str = "",
        cache_key: str = "",
        telemetry_out: dict[str, Any] | None = None,
        allow_next_ts_fallback: bool = True,
        project_cache_id: str = "",
        export_cache: bool = False,
        export_cache_mode: str = "",
        build_secrets: dict[str, str] | None = None,
    ) -> DetectedStack:
        """Build an immutable production image, allowing Next.js TS/ESLint fallback only if strict build fails on type/lint."""
        if stack.preview_mode != "production" and stack.mode != "native_dockerfile":
            raise BuildError("Production deployments must use preview_mode='production'.")
        prod_extra_kwargs: dict[str, Any] = {}
        if project_cache_id:
            prod_extra_kwargs["project_cache_id"] = project_cache_id
        if export_cache:
            prod_extra_kwargs["export_cache"] = True
        if export_cache_mode:
            prod_extra_kwargs["export_cache_mode"] = export_cache_mode
        if build_secrets:
            prod_extra_kwargs["build_secrets"] = build_secrets
        attempt_tail: list[str] = []

        async def tracked(line: str) -> None:
            attempt_tail.append(line)
            del attempt_tail[:-160]
            await build_log(line)

        async def build(candidate: DetectedStack) -> None:
            await self._build_single_stack(
                clone_dir=clone_dir, img_name=img_name, stack=candidate, public_env=public_env,
                build_log=tracked, sys_log=sys_log, cache_registry=cache_registry,
                cache_key=cache_key, telemetry_out=telemetry_out,
                heal_opts=BuildHealOptions(allow_next_ts_fallback=allow_next_ts_fallback),
                exclude_vcs_context=True, **prod_extra_kwargs,
            )

        async with self.build_scheduler.slot(f"deploy:{project_cache_id or img_name}"):
            try:
                await build(stack)
                return stack
            except BuildError as exc:
                primary_error = exc
            if stack.mode == "native_dockerfile":
                # Preserve the selected root and explicit commands when moving to recipes.
                await sys_log("[branchbox] Dockerfile failed; trying detected smart recipe")
                svc = stack.services[0] if stack.services else None
                stack = await asyncio.to_thread(
                    detect_stack, clone_dir, allow_native_dockerfile=False,
                    overrides=SessionOverrides(root_subdir=stack.root_subdir, preview_mode="production",
                                               install_cmd=stack.install_cmd, output_dir=stack.output_dir),
                    default_preview_mode="production",
                )
                try:
                    attempt_tail.clear()
                    await build(stack)
                    return stack
                except BuildError as exc:
                    primary_error = exc
            failure = BuildError(
                str(primary_error),
                error_tail=attempt_tail or primary_error.error_tail,
                error_code=getattr(primary_error, "error_code", None),
            )
            if _is_non_nixpacks_fixable_error(failure):
                raise failure
            if stack.mode not in {"standard", "recipe", "polyglot_supervisor"}:
                raise failure
            await sys_log("[railpack] No usable smart recipe; preparing fallback")
            fallback = stack.model_copy(update={"mode": "nixpacks"})
            try:
                await build(fallback)
            except BuildError as exc:
                if "prepare failed" in str(exc).lower():
                    raise failure from exc
                raise
            return fallback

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
        cache_registry: str = "",
        cache_key: str = "",
        telemetry_out: dict[str, Any] | None = None,
        build_public_env: dict[str, str] | None = None,
        heal_state: _BuildAutoHealState | None = None,
        attempt_logs: list[str] | None = None,
        secret_values: Sequence[str] = (),
        exclude_vcs_context: bool = True,
        project_cache_id: str = "",
        export_cache: bool = False,
        export_cache_mode: str = "",
        unify_workspace: bool = False,
    ) -> tuple[DetectedStack, dict[str, str], dict[str, str], str | None]:
        active_heal_state = heal_state or _BuildAutoHealState(
            enabled=self.settings.auto_heal_builds,
            max_attempts=self.settings.auto_heal_max_attempts,
        )
        if attempt_logs is None:
            active_attempt_logs: list[str] = []
            orig_build_log = build_log

            async def _tracked_build_log(line: str) -> None:
                active_attempt_logs.append(line)
                if len(active_attempt_logs) > 80:
                    del active_attempt_logs[: len(active_attempt_logs) - 80]
                await orig_build_log(line)

            effective_build_log = _tracked_build_log
        else:
            active_attempt_logs = attempt_logs
            effective_build_log = build_log
        if not active_heal_state.has_custom_build_cmd and stack.preview_mode == "fast" and stack.has_node:
            guard_actions = await asyncio.to_thread(
                apply_fast_preview_node_guards,
                clone_dir,
                stack,
                has_custom_build_cmd=active_heal_state.has_custom_build_cmd,
            )
            for act in guard_actions:
                await sys_log(f"[fast-preview] {act}")

        extra_stack_kwargs: dict[str, Any] = {}
        if project_cache_id:
            extra_stack_kwargs["project_cache_id"] = project_cache_id
        if export_cache:
            extra_stack_kwargs["export_cache"] = True
        if export_cache_mode:
            extra_stack_kwargs["export_cache_mode"] = export_cache_mode
        if unify_workspace:
            extra_stack_kwargs["unify_workspace"] = True

        async def _run_primary_attempt(cur_stack: DetectedStack, h_opts: BuildHealOptions) -> None:
            if exclude_vcs_context:
                await self._build_single_stack(
                    clone_dir=clone_dir,
                    img_name=img_name,
                    stack=cur_stack,
                    public_env=build_public_env if build_public_env is not None else public_env,
                    build_log=effective_build_log,
                    sys_log=sys_log,
                    cache_registry=cache_registry,
                    cache_key=cache_key,
                    telemetry_out=telemetry_out,
                    heal_opts=h_opts,
                    **extra_stack_kwargs,
                )
            else:
                await self._build_single_stack(
                    clone_dir=clone_dir,
                    img_name=img_name,
                    stack=cur_stack,
                    public_env=build_public_env if build_public_env is not None else public_env,
                    build_log=effective_build_log,
                    sys_log=sys_log,
                    cache_registry=cache_registry,
                    cache_key=cache_key,
                    telemetry_out=telemetry_out,
                    heal_opts=h_opts,
                    exclude_vcs_context=False,
                    **extra_stack_kwargs,
                )

        try:
            stack = await self._execute_with_auto_heal(
                clone_dir=clone_dir,
                nix_dir=(
                    clone_dir / stack.root_subdir
                    if stack.root_subdir and stack.root_subdir != "."
                    else clone_dir
                ),
                stack=stack,
                heal_state=active_heal_state,
                attempt_logs=active_attempt_logs,
                sys_log=sys_log,
                secret_values=secret_values,
                session_id=session_id,
                instance_id=instance_id,
                run_attempt=_run_primary_attempt,
            )
            return stack, secondary_urls, public_env, ws_url
        except BuildError as primary_exc:
            # 1. If native Dockerfile failed, re-detect without root Dockerfile and build via auto-stack
            if stack.mode == "native_dockerfile":
                await sys_log(
                    f"[dockerfile] Native Dockerfile build failed ({primary_exc}); "
                    "falling back to BranchBox auto-detected runtime..."
                )
                fb_ov = self._session_overrides.get(session_id)
                if fb_ov is not None:
                    fb_ov = fb_ov.model_copy(update={"dockerfile_path": None})
                fb_stack = await asyncio.to_thread(
                    detect_stack,
                    clone_dir,
                    allow_native_dockerfile=False,
                    overrides=fb_ov,
                    default_preview_mode=self.settings.js_preview_mode,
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
                    build_log=effective_build_log,
                    sys_log=sys_log,
                    cache_registry=cache_registry,
                    cache_key=cache_key,
                    telemetry_out=telemetry_out,
                    build_public_env=build_public_env,
                    heal_state=active_heal_state,
                    attempt_logs=active_attempt_logs,
                    secret_values=secret_values,
                    exclude_vcs_context=exclude_vcs_context,
                    project_cache_id=project_cache_id,
                    export_cache=export_cache,
                    export_cache_mode=export_cache_mode,
                    unify_workspace=unify_workspace,
                )

            # 2. If recipe or polyglot failed, try fast Node standard build before falling back to Railpack
            if stack.mode == "polyglot_supervisor" and stack.has_node:
                node_web_svc = next((s for s in stack.services if s.kind == "node_web"), None)
                if node_web_svc is not None:
                    node_only_stack = stack.model_copy(
                        update={
                            "mode": "standard",
                            "has_python": False,
                            "has_c": False,
                            "has_mosquitto": False,
                            "has_ml": False,
                            "has_go": False,
                            "has_rust": False,
                            "python_requirements_files": [],
                            "inferred_python_packages": [],
                            "primary_web_port": 3000,
                            "secondary_http_port": None,
                            "secondary_ws_port": None,
                            "mqtt_ws_port": None,
                            "services": [node_web_svc.model_copy(update={"port": 3000, "is_primary_web": True})],
                        }
                    )
                    if can_use_fast_standard(clone_dir, node_only_stack):
                        await sys_log(
                            f"[polyglot_supervisor] Build failed ({primary_exc}); trying fast Node.js fallback..."
                        )
                        fb_std_stack, secondary_urls, public_env, ws_url = await self._sync_stack_state(
                            session_id=session_id,
                            instance_id=instance_id,
                            branch_slug=branch_slug,
                            stack=node_only_stack,
                            hydrated_vars=hydrated_vars,
                        )
                        try:
                            fb_std_stack = await self._execute_with_auto_heal(
                                clone_dir=clone_dir,
                                nix_dir=clone_dir,
                                stack=fb_std_stack,
                                heal_state=active_heal_state,
                                attempt_logs=active_attempt_logs,
                                sys_log=sys_log,
                                secret_values=secret_values,
                                session_id=session_id,
                                instance_id=instance_id,
                                run_attempt=lambda cur_stack, h_opts: self._run_with_prewarmed_fallback(
                                    stack=cur_stack,
                                    mode="fast_standard",
                                    cache_registry=cache_registry,
                                    sys_log=sys_log,
                                    build_call=lambda force_cold: build_fast_standard_image(
                                        clone_dir=clone_dir,
                                        image_name=img_name,
                                        stack=cur_stack,
                                        start_cmd=cur_stack.services[0].cmd,
                                        docker_buildkit=self.settings.docker_buildkit,
                                        log_cb=effective_build_log,
                                        timeout_seconds=self.settings.build_timeout_seconds,
                                        docker_client=self.docker,
                                        force_cold=force_cold,
                                        build_worker_url=self.settings.build_worker_url,
                                        build_worker_token=self.settings.build_worker_token,
                                        require_build_worker=self.settings.require_build_worker,
                                        cache_registry=cache_registry,
                                        cache_key=cache_key,
                                        telemetry_out=telemetry_out,
                                        relaxed_node_install=h_opts.relaxed_node_install,
                                        node_max_old_space_mb=h_opts.node_max_old_space_mb,
                                        exclude_vcs_context=exclude_vcs_context,
                                        project_cache_id=project_cache_id,
                                        export_cache=export_cache,
                                        export_cache_mode=export_cache_mode,
                                        unify_workspace=unify_workspace,
                                    ),
                                ),
                            )
                            return fb_std_stack, secondary_urls, public_env, ws_url
                        except BuildError as fast_fb_exc:
                            primary_exc = fast_fb_exc

            skip_nixpacks = (
                (
                    stack.mode in {"recipe", "standard"}
                    and _is_non_nixpacks_fixable_error(primary_exc)
                    and (stack.source != "heuristic" or stack.mode == "recipe" or bool(stack.services and stack.services[0].cmd))
                )
                or (
                    stack.mode == "polyglot_supervisor"
                    and getattr(primary_exc, "error_code", None) == "unsupported_stack"
                    and _is_non_nixpacks_fixable_error(primary_exc)
                )
            )
            if stack.mode in {"standard", "recipe", "polyglot_supervisor"} and skip_nixpacks:
                await sys_log(f"[{stack.mode}] Build failed with a concrete dependency, compile, or disk error.")
                raise primary_exc
            elif stack.mode in {"standard", "recipe", "polyglot_supervisor"}:
                await sys_log(
                    f"[{stack.mode}] Build failed ({primary_exc}); falling back to Railpack..."
                )
                await asyncio.to_thread(shutil.rmtree, clone_dir / ".branchbox", True)
                nix_target = clone_dir
                if stack.mode == "polyglot_supervisor" and stack.has_node and stack.node_workdir not in {"", "."}:
                    cand_dir = clone_dir / stack.node_workdir
                    if cand_dir.is_dir():
                        nix_target = cand_dir
                orig_primary_svc = stack.services[0] if stack.services else None
                fb_start_cmd = (
                    orig_primary_svc.cmd
                    if (orig_primary_svc and orig_primary_svc.cmd and orig_primary_svc.cmd != "nixpacks-start")
                    else None
                )
                fb_build_cmd = orig_primary_svc.build_cmd if orig_primary_svc else None
                fb_pkgs = list(stack.apt_pkgs) if stack.apt_pkgs else None
                if fb_start_cmd and any(
                    tok in fb_start_cmd for tok in ("python", "uvicorn", "gunicorn", "streamlit", "flask", "fastapi")
                ):
                    fb_pkgs = list(dict.fromkeys([*(fb_pkgs or []), "python3"]))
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
                                cmd=fb_start_cmd or "nixpacks-start",
                                cwd="/app",
                                build_cmd=fb_build_cmd,
                                port=3000,
                                priority=40,
                                is_primary_web=True,
                                kind="custom",
                            )
                        ],
                    }
                )
                if not active_heal_state.has_custom_build_cmd and nix_stack.preview_mode == "fast":
                    nix_guards = await asyncio.to_thread(
                        apply_fast_preview_node_guards,
                        clone_dir,
                        nix_stack,
                        target_dir=nix_target,
                        has_custom_build_cmd=active_heal_state.has_custom_build_cmd,
                    )
                    for act in nix_guards:
                        await sys_log(f"[fast-preview] {act}")
                nix_stack, secondary_urls, public_env, ws_url = await self._sync_stack_state(
                    session_id=session_id,
                    instance_id=instance_id,
                    branch_slug=branch_slug,
                    stack=nix_stack,
                    hydrated_vars=hydrated_vars,
                )
                try:
                    nix_stack = await self._execute_with_auto_heal(
                        clone_dir=clone_dir,
                        nix_dir=nix_target,
                        stack=nix_stack,
                        heal_state=active_heal_state,
                        attempt_logs=active_attempt_logs,
                        sys_log=sys_log,
                        secret_values=secret_values,
                        session_id=session_id,
                        instance_id=instance_id,
                        run_attempt=lambda _cur_stack, h_opts: build_with_nixpacks(
                            clone_dir=nix_target,
                            image_name=img_name,
                            docker_buildkit=self.settings.docker_buildkit,
                            log_cb=effective_build_log,
                            start_cmd=fb_start_cmd,
                            build_cmd=fb_build_cmd,
                            pkgs=fb_pkgs,
                            timeout_seconds=self.settings.build_timeout_seconds,
                            build_worker_url=self.settings.build_worker_url,
                            build_worker_token=self.settings.build_worker_token,
                            require_build_worker=self.settings.require_build_worker,
                            cache_registry=cache_registry,
                            cache_key=cache_key,
                            telemetry_out=telemetry_out,
                            relaxed_node_install=h_opts.relaxed_node_install,
                            node_max_old_space_mb=h_opts.node_max_old_space_mb,
                            exclude_vcs_context=exclude_vcs_context,
                        ),
                    )
                    return nix_stack, secondary_urls, public_env, ws_url
                except BuildError as nix_exc:
                    nix_lower = str(nix_exc).lower()
                    if "no start command could be found" not in nix_lower and "nixpacks plan generation failed" not in nix_lower:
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
                        log_cb=effective_build_log,
                        timeout_seconds=self.settings.build_timeout_seconds,
                        build_worker_url=self.settings.build_worker_url,
                        build_worker_token=self.settings.build_worker_token,
                        require_build_worker=self.settings.require_build_worker,
                        cache_registry=cache_registry,
                        cache_key=cache_key,
                        telemetry_out=telemetry_out,
                        exclude_vcs_context=exclude_vcs_context,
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

    async def _provision_branch(
        self,
        session: SandboxSession,
        instance: BranchInstance,
        *,
        priority: int = PRIORITY_INTERACTIVE,
    ) -> None:
        session_id = session.session_id
        instance_id = instance.instance_id
        branch_name = instance.branch_name
        branch_slug = instance.branch_slug
        clone_dir = self.sandbox_manager.branch_clone_dir(session_id, branch_slug)
        img_name = self.sandbox_manager.image_name(instance_id)
        cname = self.sandbox_manager.container_name(instance_id)
        started_container_id: str | None = None
        timer = StageTimer()
        current_stage = "clone"
        recent_logs: list[str] = []
        attempt_logs: list[str] = []
        heal_state = _BuildAutoHealState(
            enabled=self.settings.auto_heal_builds,
            max_attempts=self.settings.auto_heal_max_attempts,
        )
        session_token = self._session_tokens.get(session_id, "") or self.settings.github_token
        cache_registry = self.settings.build_cache_registry.strip()
        build_key = ""
        build_telemetry: dict[str, object] = {}
        if session_token and len(session_token) >= 4:
            self._instance_secrets[instance_id] = [session_token]
        await self.build_coordinator.release_instance_refs(instance_id)

        async def build_log(line: str) -> None:
            safe_line = mask_secrets(line, self._instance_secrets.get(instance_id, ()))
            if timer.record_first_log() is not None:
                await self._mutate_instance(session_id, instance_id, timings=timer.to_schema())
            recent_logs.append(safe_line)
            if len(recent_logs) > 80:
                del recent_logs[: len(recent_logs) - 80]
            attempt_logs.append(safe_line)
            if len(attempt_logs) > 80:
                del attempt_logs[: len(attempt_logs) - 80]
            await self.publish_log(session_id, branch_name, safe_line, default_service="build")

        async def sys_log(line: str) -> None:
            safe_line = mask_secrets(line, self._instance_secrets.get(instance_id, ()))
            if timer.record_first_log() is not None:
                await self._mutate_instance(session_id, instance_id, timings=timer.to_schema())
            recent_logs.append(safe_line)
            if len(recent_logs) > 80:
                del recent_logs[: len(recent_logs) - 80]
            await self.publish_log(session_id, branch_name, safe_line, default_service="branchbox")

        try:
            self._inc_metric("builds_started")
            overrides = self._session_overrides.get(session_id)
            commit_sha: str | None = instance.commit_sha
            upload_content_fp = ""
            upload_lock_fp = ""

            if session.source_type == "upload":
                current_stage = "clone"
                if not clone_dir.is_dir():
                    raise BranchboxConfigError(
                        "Uploaded workspace is missing or expired; please upload the folder again."
                    )
                timer.stages_ms["clone_ms"] = 0.0
                await sys_log(
                    f"[branchbox] Stage: using uploaded workspace '{session.project_name or session.repo_name}' (skipped git clone)"
                )
                cached_fps = self._upload_fingerprints.get(session_id)
                if cached_fps is not None:
                    upload_content_fp, upload_lock_fp = cached_fps
                else:
                    upload_content_fp, upload_lock_fp = await asyncio.to_thread(
                        compute_workspace_fingerprints,
                        clone_dir,
                    )
                    self._upload_fingerprints[session_id] = (upload_content_fp, upload_lock_fp)
                if not commit_sha and upload_content_fp:
                    commit_sha = upload_content_fp[:12]
                log_stage_event(
                    logger,
                    stage="clone",
                    session_id=session_id,
                    instance_id=instance_id,
                    branch=branch_name,
                    duration_ms=0.0,
                    status="skipped",
                    mode="upload",
                )
                await self._mutate_instance(
                    session_id,
                    instance_id,
                    commit_sha=commit_sha,
                    timings=timer.to_schema(),
                )
            else:
                # Clone & detect concurrently before acquiring the build slot semaphore
                current_stage = "clone"
                await self._mutate_instance(session_id, instance_id, status="cloning")
                await sys_log(f"[branchbox] Stage: cloning {session.owner}/{session.repo_name} ({branch_name})")
                with timer.measure("clone"):
                    commit_sha, clone_cache_hit = await fast_clone_with_mirror_cache(
                        clone_url=session.repo_url,
                        branch=branch_name,
                        dest_dir=clone_dir,
                        cache_dir=self.settings.git_mirror_cache_dir,
                        owner_scope=session.owner_id,
                        log_cb=build_log,
                        token=session_token,
                        enabled=self.settings.git_mirror_cache_enabled,
                        timeout_seconds=self.settings.clone_timeout_seconds,
                        fetch_cooldown_seconds=self.settings.git_mirror_fetch_cooldown_seconds,
                    )
                if overrides and (overrides.allow_submodules or overrides.allow_lfs):
                    with timer.measure("clone"):
                        await fetch_optional_submodules_and_lfs(
                            clone_dir,
                            canonical_url=session.repo_url,
                            allow_submodules=overrides.allow_submodules,
                            allow_lfs=overrides.allow_lfs,
                            max_submodules=self.settings.max_submodules,
                            max_lfs_bytes=self.settings.max_lfs_bytes,
                            token=session_token,
                            sandbox_base_dir=self.settings.sandbox_base_dir,
                            allow_local_fixtures=self.settings.allow_local_fixtures,
                            log_cb=build_log,
                        )
                timer.clone_cache_hit = clone_cache_hit
                log_stage_event(
                    logger,
                    stage="clone",
                    session_id=session_id,
                    instance_id=instance_id,
                    branch=branch_name,
                    duration_ms=timer.stages_ms.get("clone_ms"),
                )
                await self._mutate_instance(
                    session_id,
                    instance_id,
                    commit_sha=commit_sha,
                    timings=timer.to_schema(),
                )

            current_stage = "detect"
            session_env_overrides = dict(self._session_env_overrides.get(session_id, {}))
            with timer.measure("detect"):
                hydration = await asyncio.to_thread(hydrate_env_file, clone_dir, write_file=False)
                # Merge runtime env overrides cleanly without leaking secrets into build args
                runtime_hydrated_vars = dict(hydration.hydrated_vars)
                if session_env_overrides:
                    runtime_hydrated_vars.update(session_env_overrides)
                secret_vals = list(self._instance_secrets.get(instance_id, ()))
                for sv in hydration.secret_values:
                    if sv not in secret_vals:
                        secret_vals.append(sv)
                for ov_val in session_env_overrides.values():
                    if len(ov_val) >= 4 and ov_val not in secret_vals:
                        secret_vals.append(ov_val)
                if secret_vals:
                    self._instance_secrets[instance_id] = secret_vals
                if runtime_hydrated_vars:
                    masked_keys = sorted(runtime_hydrated_vars.keys())
                    await sys_log(
                        f"[env] Prepared {len(runtime_hydrated_vars)} runtime env keys "
                        f"(injected at container start, excluded from image build): {', '.join(masked_keys[:12])}"
                    )

                stack = await asyncio.to_thread(
                    detect_stack,
                    clone_dir,
                    overrides=overrides,
                    default_preview_mode=self.settings.js_preview_mode,
                )
                if session.persistent_project_id and stack.mode != "native_dockerfile" and not stack.use_workspace_copy:
                    stack = stack.model_copy(update={"use_workspace_copy": True})
                backing_reqs = await asyncio.to_thread(
                    detect_backing_requirements,
                    clone_dir,
                    runtime_hydrated_vars,
                )
                backing_reqs.apply_declared(list(stack.declared_backing_services))
            if runtime_hydrated_vars:
                stack = stack.model_copy(
                    update={
                        "has_env_example": True,
                        "hydrated_env_keys": sorted(runtime_hydrated_vars.keys()),
                    }
                )
            secondary_urls, public_env = self.sandbox_manager.compute_secondary_routes(branch_slug, stack)
            ws_url = secondary_urls.get("ws") or secondary_urls.get("mqtt_ws")
            build_public_env, _ = self.sandbox_manager.build_placeholder_public_env(public_env, stack)
            build_commit_ref = (upload_content_fp or commit_sha or "") if session.source_type == "upload" else (commit_sha or "")
            is_private_build = True if session.source_type == "upload" else bool(session_token.strip())
            is_persistent_ws = bool(session.persistent_project_id)
            is_persistent_git = bool(session.persistent_project_id and session.source_type == "git")
            clean_proj_cache_id = _sanitize_project_cache_id(session.persistent_project_id)
            build_key = compute_build_key(
                canonical_repo_url=session.repo_url,
                commit_sha=build_commit_ref,
                stack=stack,
                public_env=build_public_env,
                owner_id=session.owner_id,
                is_private=is_private_build,
                include_vcs=is_persistent_git,
                unify_workspace=is_persistent_ws,
            )
            layer_cache_key = (
                clean_proj_cache_id
                if clean_proj_cache_id
                else compute_shared_layer_cache_key(
                    canonical_repo_url=session.repo_url,
                    stack=stack,
                    owner_id=session.owner_id,
                    is_private=is_private_build,
                    lockfile_fingerprint=(upload_lock_fp or None) if session.source_type == "upload" else None,
                )
            )
            timer.build_key = build_key
            initial_services = [
                ServiceHealth(
                    name=svc.name,
                    state="STARTING",
                    port=svc.port,
                    is_primary_web=svc.is_primary_web,
                )
                for svc in stack.services
            ]
            backing_kinds = backing_reqs.requested_kinds
            config_source = "session_override" if overrides is not None else stack.source
            await self._mutate_instance(
                session_id,
                instance_id,
                mode=stack.mode,
                resource_profile=stack.resource_profile,
                detected_stack=stack,
                secondary_urls=secondary_urls,
                ws_url=ws_url,
                services=initial_services,
                timings=timer.to_schema(),
                backing_services=backing_kinds,
                effective_config_source=config_source,
            )

            limits = self.settings.get_resource_limits(stack.resource_profile)
            svc_summary = ", ".join(f"{s.name}(p{s.priority})" for s in stack.services) or "default"
            writable_note = " | rw_workspace=/workspace" if stack.use_workspace_copy else ""
            preview_note = f" | preview={stack.preview_mode}" if stack.has_node else ""
            await sys_log(
                f"[detector] mode={stack.mode} source={stack.source} profile={limits.name} ({limits.mem_limit}, "
                f"{limits.nano_cpus / 1e9:.1f} vCPU, {limits.pids_limit} PIDs) | "
                f"stack={stack.languages or ['auto']} | services=[{svc_summary}]{writable_note}{preview_note}"
            )

            current_stage = "build_queue"
            if self.build_scheduler.is_locked():
                self._inc_metric("queue_enqueued")
                await sys_log(
                    f"[branchbox] Waiting for build slot (MAX_CONCURRENT_BUILDS={self.settings.max_concurrent_builds})..."
                )

            timer.start_stage("build_queue")
            async with self.build_scheduler.slot(session_id, priority=priority):
                timer.end_stage("build_queue")
                current_stage = "build"
                await self._mutate_instance(
                    session_id,
                    instance_id,
                    status="building",
                    auto_heals=[],
                    timings=timer.to_schema(),
                )
                heal_state.has_custom_build_cmd = bool(
                    (overrides and (overrides.build_cmd or any(s.build_cmd for s in overrides.services)))
                    or any(s.build_cmd for s in stack.services if s.kind == "node_web")
                )

                async def _build_once() -> None:
                    nonlocal stack, secondary_urls, public_env, ws_url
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
                        hydrated_vars=runtime_hydrated_vars,
                        build_log=build_log,
                        sys_log=sys_log,
                        cache_registry=cache_registry,
                        cache_key=layer_cache_key,
                        telemetry_out=build_telemetry,
                        build_public_env=build_public_env,
                        heal_state=heal_state,
                        attempt_logs=attempt_logs,
                        secret_values=self._instance_secrets.get(instance_id, ()),
                        exclude_vcs_context=not is_persistent_git,
                        project_cache_id=clean_proj_cache_id,
                        export_cache=bool(clean_proj_cache_id),
                        export_cache_mode="max" if clean_proj_cache_id else "",
                        unify_workspace=is_persistent_ws,
                    )

                initial_build_mode = stack.mode
                with timer.measure("build"):
                    cache_hit, deduped = await self.build_coordinator.execute_or_reuse(
                        build_key=build_key,
                        instance_id=instance_id,
                        instance_img_name=img_name,
                        build_fn=_build_once,
                        log_cb=build_log,
                        dedupe_enabled=self.settings.build_dedupe_enabled,
                        expected_mode=initial_build_mode,
                        allow_cache_store=lambda: stack.mode == initial_build_mode,
                    )
                if stack.mode != initial_build_mode and not cache_hit:
                    fallback_key = compute_build_key(
                        canonical_repo_url=session.repo_url,
                        commit_sha=build_commit_ref,
                        stack=stack,
                        public_env=build_public_env,
                        owner_id=session.owner_id,
                        is_private=is_private_build,
                        include_vcs=is_persistent_git,
                        unify_workspace=is_persistent_ws,
                    )
                    fallback_tag = build_cache_tag(fallback_key)
                    if await asyncio.to_thread(self.build_coordinator._tag_cache_image, img_name, fallback_tag):
                        await self.build_coordinator.register_image_ref(fallback_tag, instance_id)
                    timer.build_key = fallback_key
                timer.build_cache_hit = cache_hit
                timer.build_deduped = deduped
                image_load_ms = build_telemetry.get("image_load_ms")
                if isinstance(image_load_ms, (int, float)):
                    timer.stages_ms["image_load_ms"] = round(float(image_load_ms), 2)
                timer.registry_cache_hit = bool(build_telemetry.get("registry_cache_used"))
                if build_telemetry.get("registry_fail_open"):
                    self._inc_metric("registry_fail_opens")
                log_stage_event(
                    logger,
                    stage="build",
                    session_id=session_id,
                    instance_id=instance_id,
                    branch=branch_name,
                    mode=stack.mode,
                    duration_ms=timer.stages_ms.get("build_ms"),
                    cache_hit=timer.build_cache_hit,
                    deduped=timer.build_deduped,
                )

            # Build semaphore released; start container, probe health, and stream logs in parallel!
            if session.persistent_project_id:
                await asyncio.to_thread(
                    self._tag_persistent_image_safe,
                    img_name,
                    self.persistent_project_image_name(session.persistent_project_id),
                )

            current_stage = "start"
            await self._mutate_instance(
                session_id,
                instance_id,
                status="starting",
                timings=timer.to_schema(),
            )
            await sys_log(
                f"[branchbox] Stage: starting isolated container on {instance.network_name} (internal=True) -> {instance.preview_url}"
            )

            backing_notes: list[str] = []
            backing_statuses: list[Any] = []
            with timer.measure("container_start"):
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
                        hydrated_env=runtime_hydrated_vars,
                        backing_reqs=backing_reqs,
                        backing_notes_out=backing_notes,
                        backing_statuses_out=backing_statuses,
                        persistent_project_id=session.persistent_project_id,
                        workspace_volume_name=session.workspace_volume_name,
                        workspace_owner_id=session.owner_id,
                        source_type=session.source_type,
                        repo_url=session.repo_url,
                    )
                )
            started_container_id = container_id
            for note in backing_notes:
                await sys_log(f"[backing] {note}")
            if backing_statuses:
                await self._mutate_instance(
                    session_id,
                    instance_id,
                    backing_service_status=[
                        BackingServiceHealth(
                            kind=status.kind,
                            container_id=status.container_id,
                            running=status.running,
                            ready=status.ready,
                            detail=status.detail,
                        )
                        for status in backing_statuses
                    ],
                )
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
                timings=timer.to_schema(),
            )

            self._start_runtime_log_stream(session_id, instance_id, branch_name, container_id)

            async def _on_svc_update(svc_list: list[ServiceHealth]) -> None:
                await self._mutate_instance(session_id, instance_id, services=svc_list)

            current_stage = "health_probe"
            with timer.measure("health_probe"):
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
            final_timings = timer.finish(status="running")
            self.metrics_registry.observe_timings(final_timings)
            log_stage_event(
                logger,
                stage="running",
                session_id=session_id,
                instance_id=instance_id,
                branch=branch_name,
                mode=stack.mode,
                duration_ms=final_timings.total_ms,
                cache_hit=final_timings.build_cache_hit,
                deduped=final_timings.build_deduped,
            )
            await self._mutate_instance(
                session_id,
                instance_id,
                status="running",
                container_id=container_id,
                services=final_services,
                detected_upstream_port=detected_port,
                timings=final_timings,
                auto_heals=list(heal_state.applied_actions),
            )
            self._inc_metric("builds_succeeded")
            if stack.mode == "polyglot_supervisor":
                self._start_health_watcher(session_id, instance_id, branch_name, branch_slug, container_id, stack)

            await sys_log(
                f"[branchbox] Branch '{branch_name}' running at {instance.preview_url} "
                f"(ready in {(final_timings.total_ms or 0) / 1000:.1f}s)"
            )

        except asyncio.CancelledError:
            await cast(Awaitable[int], self.redis.srem(ACTIVE_INSTANCES_SET_KEY, instance_id))
            try:
                current = await self.get_session(session_id)
                if current is not None and current.status != "stopped":
                    cancel_timings = timer.finish(status="cancelled")
                    cancel_diag = classify_failure(
                        asyncio.CancelledError(),
                        failing_stage=current_stage,
                        logs=recent_logs,
                        explicit_code="cancelled",
                    )
                    await self._mutate_instance(
                        session_id,
                        instance_id,
                        status="failed",
                        error="Branch provisioning cancelled while orchestrator shut down. Click Relaunch Repo to retry.",
                        error_code="cancelled",
                        diagnostic=cancel_diag,
                        timings=cancel_timings,
                        container_id="",
                        tap_container_id="",
                    )
                await sys_log(f"[branchbox] Branch '{branch_name}' provisioning cancelled.")
            except Exception as cancel_exc:
                logger.debug("Ignoring cancellation cleanup error for %s: %s", instance_id, cancel_exc)
            raise
        except BranchboxConfigError as cfg_exc:
            self._inc_metric("builds_failed")
            await cast(Awaitable[int], self.redis.srem(ACTIVE_INSTANCES_SET_KEY, instance_id))
            secrets_list = self._instance_secrets.get(instance_id, ())
            cfg_timings = timer.finish(status="failed")
            diag = classify_failure(
                cfg_exc,
                failing_stage="detect",
                logs=recent_logs,
                secret_values=secrets_list,
                explicit_code="invalid_config",
            )
            err_msg = scrub_diagnostic_text(str(cfg_exc), secret_values=secrets_list)
            log_stage_event(
                logger,
                stage="detect",
                session_id=session_id,
                instance_id=instance_id,
                branch=branch_name,
                duration_ms=cfg_timings.total_ms,
                status="failed",
                error_code="invalid_config",
            )
            await self._mutate_instance(
                session_id,
                instance_id,
                status="failed",
                error=err_msg,
                error_code="invalid_config",
                diagnostic=diag,
                timings=cfg_timings,
                container_id="",
                tap_container_id="",
            )
            await sys_log(f"[branchbox] CONFIG ERROR: {err_msg}")
            self._instance_secrets.pop(instance_id, None)
        except (BuildError, SandboxStartupError, PolyglotStartupError, APIError, Exception) as exc:
            self._inc_metric("builds_failed")
            await cast(Awaitable[int], self.redis.srem(ACTIVE_INSTANCES_SET_KEY, instance_id))
            secrets_list = self._instance_secrets.get(instance_id, ())
            fail_timings = timer.finish(status="failed")
            diag_logs = attempt_logs if (current_stage == "build" and attempt_logs) else recent_logs
            diag = classify_failure(
                exc,
                failing_stage=current_stage,
                logs=diag_logs,
                secret_values=secrets_list,
            )
            err_msg = diag.summary or scrub_diagnostic_text(str(exc) or exc.__class__.__name__, secret_values=secrets_list)
            err_code = diag.error_code
            log_stage_event(
                logger,
                stage=diag.failing_stage,
                session_id=session_id,
                instance_id=instance_id,
                branch=branch_name,
                duration_ms=fail_timings.total_ms,
                status="failed",
                error_code=err_code,
            )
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
                diagnostic=diag,
                timings=fail_timings,
                container_id="",
                tap_container_id="",
                auto_heals=list(heal_state.applied_actions),
            )
            await sys_log(f"[branchbox] ERROR ({err_code}): {err_msg}")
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
        revoked_cid: str | None = None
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
                        revoked_cid = inst.container_id
                        updates["container_id"] = None
                    else:
                        updates["tap_container_id"] = None
                    session.instances[idx] = inst.model_copy(update=updates)
                    changed = True
                    break
            if changed:
                await self._save_session(session)
                await self._notify_project_hook(session)

        if changed:
            if self.cred_service is not None:
                if revoked_cid:
                    await self.cred_service.revoke_for_container(revoked_cid)
                await self.cred_service.revoke_for_session(session_id)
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
        session_ids = await cast(
            Awaitable[list[str]],
            self.redis.zrevrange(SESSION_INDEX_KEY, 0, -1),
        )
        if session_ids:
            raws = await cast(
                Awaitable[list[bytes | None]],
                self.redis.mget([self.session_key(sid) for sid in session_ids]),
            )
            stale: list[str] = []
            for sid, raw in zip(session_ids, raws, strict=True):
                if not raw:
                    stale.append(sid)
                    continue
                try:
                    session = SandboxSession.model_validate_json(raw)
                except Exception as exc:
                    logger.warning("Skipping corrupt session record %s: %s", sid, exc)
                    stale.append(sid)
                    continue
                if owner_id is not None and not is_admin and session.owner_id != owner_id:
                    continue
                sessions.append(session)
            if stale:
                await cast(Awaitable[int], self.redis.zrem(SESSION_INDEX_KEY, *stale))
        else:
            # Legacy sessions created before the index existed.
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
                await cast(
                    Awaitable[int],
                    self.redis.zadd(SESSION_INDEX_KEY, {session.session_id: time.time()}),
                )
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
            self._inc_metric("restarts_succeeded")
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
            self._inc_metric("restarts_failed")
            err_msg = str(exc) or exc.__class__.__name__
            diag = classify_failure(
                exc,
                failing_stage="restart",
                explicit_code="restart_failed",
            )
            await cast(Awaitable[int], self.redis.srem(ACTIVE_INSTANCES_SET_KEY, target.instance_id))
            await self._mutate_instance(
                session_id,
                target.instance_id,
                status="failed",
                error=err_msg,
                error_code="restart_failed",
                diagnostic=diag,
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
        if session.source_type == "upload":
            raise GitOnlyOperationError(
                "Code diff is only supported for Git repository sessions."
            )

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
        if session.source_type == "upload":
            raise GitOnlyOperationError(
                "File diff inspection is only supported for Git repository sessions."
            )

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

    def _tag_persistent_image_safe(self, source_image: str, persist_tag: str) -> None:
        repo, tag = persist_tag.rsplit(":", 1) if ":" in persist_tag else (persist_tag, "latest")
        try:
            self.docker.api.tag(source_image, repository=repo, tag=tag)
        except Exception as exc:
            logger.debug("Could not tag persistent project image %s -> %s: %s", source_image, persist_tag, exc)

    async def create_prebaked_project_session(
        self,
        *,
        project_id: str,
        project_name: str,
        project_slug: str,
        source_type: Literal["git", "upload"],
        repo_url: str | None,
        branch_name: str,
        owner_id: str,
        workspace_volume_name: str,
        runtime_image: str,
        stack: DetectedStack,
        overrides: SessionOverrides | None = None,
        extra_env_vars: dict[str, str] | None = None,
        backing_services: list[str] | None = None,
    ) -> SandboxSession:
        """Boot a persistent project directly from its prebuilt image + /workspace volume."""
        await asyncio.to_thread(self.docker.images.get, runtime_image)
        session_id = await self._generate_unique_session_id()
        instance_id = f"{session_id}-0"
        slug = build_sandbox_slug(branch_name, project_slug, session_id)
        net_name = self.sandbox_manager.network_name(instance_id)
        preview_url = f"{self.settings.public_scheme}://{slug}.{self.settings.preview_domain}"
        now_dt = datetime.now(UTC)
        now_iso = now_dt.isoformat()
        expires_iso = (now_dt + timedelta(minutes=self.settings.workspace_idle_sleep_minutes)).isoformat()
        max_expires_iso = (now_dt + timedelta(hours=24)).isoformat()

        self._session_started[session_id] = time.monotonic()
        self._store_session_overrides(session_id, overrides)
        self._merge_session_env(session_id, extra_env_vars)

        eff_stack = (
            stack.model_copy(update={"use_workspace_copy": True})
            if stack.mode != "native_dockerfile" and not stack.use_workspace_copy
            else stack
        )
        secondary_urls, _ = self.sandbox_manager.compute_secondary_routes(slug, eff_stack)
        ws_url = secondary_urls.get("ws") or secondary_urls.get("mqtt_ws")
        initial_services = [
            ServiceHealth(
                name=svc.name,
                state="STARTING",
                port=svc.port,
                is_primary_web=svc.is_primary_web,
            )
            for svc in eff_stack.services
        ]

        instance = BranchInstance(
            instance_id=instance_id,
            branch_name=branch_name,
            branch_slug=slug,
            status="starting",
            network_name=net_name,
            preview_url=preview_url,
            ws_url=ws_url,
            secondary_urls=secondary_urls,
            detected_stack=eff_stack,
            resource_profile=eff_stack.resource_profile,
            mode=eff_stack.mode,
            services=initial_services,
            backing_services=list(backing_services or []),
            source_type=source_type,
            project_name=project_name,
            persistent_project_id=project_id,
            workspace_volume_name=workspace_volume_name,
        )
        session = SandboxSession(
            session_id=session_id,
            owner_id=owner_id,
            source_type=source_type,
            project_name=project_name,
            persistent_project_id=project_id,
            workspace_volume_name=workspace_volume_name,
            repo_url=repo_url or f"upload://local/{project_slug}",
            owner="local" if source_type == "upload" else "project",
            repo_name=project_slug,
            base_branch=branch_name,
            compare_branch=None,
            preview_url=preview_url,
            instances=[instance],
            status="initializing",
            created_at=now_iso,
            expires_at=expires_iso,
            max_expires_at=max_expires_iso,
            last_activity_at=now_iso,
            extended_count=0,
            updated_at=now_iso,
            overrides_configured=overrides is not None,
            override_root_subdir=overrides.root_subdir if overrides else None,
        )
        await self._save_session(session)
        await cast(Awaitable[int], self.redis.sadd(ACTIVE_INSTANCES_SET_KEY, instance_id))
        await self.redis.set(
            self.activity_key(session_id),
            now_iso,
            ex=self.settings.session_redis_ttl_seconds,
        )
        await self.publish_log(
            session_id,
            branch_name,
            f"[branchbox] Waking persistent workspace '{project_name}' using saved /workspace volume...",
            default_service="branchbox",
        )
        task = asyncio.create_task(
            self._run_prebaked_project_branch(
                session=session,
                instance=instance,
                runtime_image=runtime_image,
                stack=eff_stack,
                backing_services=backing_services,
            ),
            name=f"branchbox-wake-{session_id}",
        )
        self._session_tasks[session_id] = task
        self._branch_tasks[instance_id] = task
        return session

    async def _run_prebaked_project_branch(
        self,
        *,
        session: SandboxSession,
        instance: BranchInstance,
        runtime_image: str,
        stack: DetectedStack,
        backing_services: list[str] | None = None,
    ) -> None:
        session_id = session.session_id
        instance_id = instance.instance_id
        branch_name = instance.branch_name
        branch_slug = instance.branch_slug
        timer = StageTimer()
        started_container_id: str | None = None
        runtime_env = dict(self._session_env_overrides.get(session_id, {}))
        self._instance_secrets[instance_id] = [v for v in runtime_env.values() if len(v) >= 4]
        secondary_urls, public_env = self.sandbox_manager.compute_secondary_routes(branch_slug, stack)
        backing_reqs: BackingRequirements | None = None
        if backing_services:
            backing_reqs = BackingRequirements()
            backing_reqs.apply_declared(list(backing_services))

        async def sys_log(line: str) -> None:
            safe_line = mask_secrets(line, self._instance_secrets.get(instance_id, ()))
            await self.publish_log(session_id, branch_name, safe_line, default_service="branchbox")

        try:
            with timer.measure("container_start"):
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
                        hydrated_env=runtime_env,
                        backing_reqs=backing_reqs,
                        persistent_project_id=session.persistent_project_id,
                        workspace_volume_name=session.workspace_volume_name,
                        workspace_owner_id=session.owner_id,
                        image_override=runtime_image,
                        source_type=session.source_type,
                        repo_url=session.repo_url,
                    )
                )
            started_container_id = container_id
            await self._mutate_instance(
                session_id,
                instance_id,
                container_id=container_id,
                tap_container_id=tap_container_id,
                tap_port_map=tap_port_map,
                network_name=net_name,
                security_posture=posture,
                timings=timer.to_schema(),
            )
            self._start_runtime_log_stream(session_id, instance_id, branch_name, container_id)

            async def _on_svc_update(svc_list: list[ServiceHealth]) -> None:
                await self._mutate_instance(session_id, instance_id, services=svc_list)

            with timer.measure("health_probe"):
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
            final_timings = timer.finish(status="running")
            await self._mutate_instance(
                session_id,
                instance_id,
                status="running",
                container_id=container_id,
                services=final_services,
                detected_upstream_port=detected_port,
                timings=final_timings,
            )
            if stack.mode == "polyglot_supervisor":
                self._start_health_watcher(session_id, instance_id, branch_name, branch_slug, container_id, stack)
            await sys_log(f"[branchbox] Workspace '{session.project_name}' is awake and running at {instance.preview_url}")
        except asyncio.CancelledError:
            await cast(Awaitable[int], self.redis.srem(ACTIVE_INSTANCES_SET_KEY, instance_id))
            raise
        except Exception as exc:
            await cast(Awaitable[int], self.redis.srem(ACTIVE_INSTANCES_SET_KEY, instance_id))
            err_msg = scrub_diagnostic_text(
                str(exc) or exc.__class__.__name__,
                secret_values=self._instance_secrets.get(instance_id, ()),
            )
            if started_container_id:
                await self.sandbox_manager.remove_container_if_exists(
                    self.sandbox_manager.tap_container_name(instance_id)
                )
                await self.sandbox_manager.remove_container_if_exists(
                    self.sandbox_manager.container_name(instance_id)
                )
                await self.sandbox_manager.teardown_isolated_network(instance.network_name)
            await self._mutate_instance(
                session_id,
                instance_id,
                status="failed",
                error=err_msg,
                error_code="wake_failed",
                container_id="",
                tap_container_id="",
            )
            await sys_log(f"[branchbox] ERROR: Wake failed: {err_msg}")
        finally:
            self._branch_tasks.pop(instance_id, None)
            self._session_tasks.pop(session_id, None)

    async def _teardown_session_runtime(
        self,
        session_id: str,
        session: SandboxSession | None,
        *,
        remove_ephemeral_images: bool,
    ) -> list[str]:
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
                *(self.build_coordinator.release_instance_refs(iid) for iid in instance_ids),
                return_exceptions=True,
            )
            if remove_ephemeral_images:
                await asyncio.gather(
                    *(self.sandbox_manager.cleanup_instance_resources(iid) for iid in instance_ids),
                    return_exceptions=True,
                )
            else:
                for iid in instance_ids:
                    await self.sandbox_manager.remove_container_if_exists(
                        self.sandbox_manager.tap_container_name(iid)
                    )
                    await self.sandbox_manager.remove_container_if_exists(
                        self.sandbox_manager.container_name(iid)
                    )
                    await self.sandbox_manager.teardown_isolated_network(
                        self.sandbox_manager.network_name(iid)
                    )

        if session_dir.exists():
            await asyncio.to_thread(shutil.rmtree, session_dir, True)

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
        return instance_ids

    async def suspend_persistent_session(
        self,
        session_id: str,
        *,
        reason: str | None = None,
    ) -> None:
        session = await self.get_session(session_id)
        if self.cred_service is not None:
            await self.cred_service.revoke_for_session(session_id)
            if session is not None and session.persistent_project_id:
                await self.cred_service.revoke_for_project(session.persistent_project_id)
        await self._teardown_session_runtime(
            session_id,
            session,
            remove_ephemeral_images=False,
        )
        if session is not None:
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
                        }
                    )
                    for inst in fresh.instances
                ]
                await self._save_session(fresh)
        self._session_locks.pop(session_id, None)
        self._session_overrides.pop(session_id, None)
        self._session_env_overrides.pop(session_id, None)
        self._session_tokens.pop(session_id, None)
        self._upload_fingerprints.pop(session_id, None)
        self._instance_secrets.pop(f"__session_{session_id}", None)
        if session is not None:
            note = reason or "Workspace suspended to free host RAM (/workspace files and terminal history preserved)."
            for inst in session.instances:
                await self.publish_log(
                    session_id,
                    inst.branch_name,
                    f"[branchbox] {note}",
                    default_service="branchbox",
                )

    async def delete_session(
        self,
        session_id: str,
        *,
        reason: str | None = None,
    ) -> DeleteSessionResponse | None:
        session = await self.get_session(session_id)
        if self.cred_service is not None:
            await self.cred_service.revoke_for_session(session_id)
            if session is not None and session.persistent_project_id:
                await self.cred_service.revoke_for_project(session.persistent_project_id)
        await self._teardown_session_runtime(
            session_id,
            session,
            remove_ephemeral_images=True,
        )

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
        self._session_overrides.pop(session_id, None)
        self._session_env_overrides.pop(session_id, None)
        self._session_tokens.pop(session_id, None)
        self._upload_fingerprints.pop(session_id, None)
        self._instance_secrets.pop(f"__session_{session_id}", None)
        self._inc_metric("sessions_deleted")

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
                await self._notify_project_hook(session)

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

    async def prebuild_repo_branch(
        self,
        *,
        repo_url: str,
        branch: str,
        preset_id: str = "preset",
    ) -> tuple[str, bool]:
        """Clone a public preset branch and warm its build-cache image at background priority."""
        parsed = resolve_clone_source(
            repo_url,
            self.settings.sandbox_base_dir,
            allow_local_fixtures=self.settings.allow_local_fixtures,
        )
        canonical_url = parsed.canonical_url
        warm_id = f"warm-{preset_id}-{secrets.token_hex(4)}"
        clone_dir = self.sandbox_manager.branch_clone_dir("_warm_pool", warm_id)
        img_name = self.sandbox_manager.image_name(warm_id)
        cache_registry = self.settings.build_cache_registry.strip()

        async def _noop_log(_line: str) -> None:
            return None

        try:
            commit_sha, _ = await fast_clone_with_mirror_cache(
                clone_url=canonical_url,
                branch=branch,
                dest_dir=clone_dir,
                cache_dir=self.settings.git_mirror_cache_dir,
                owner_scope="system:warm-pool",
                log_cb=_noop_log,
                token="",
                enabled=self.settings.git_mirror_cache_enabled,
                timeout_seconds=self.settings.clone_timeout_seconds,
                fetch_cooldown_seconds=self.settings.git_mirror_fetch_cooldown_seconds,
            )
            hydration = await asyncio.to_thread(hydrate_env_file, clone_dir, write_file=False)
            runtime_hydrated_vars = dict(hydration.hydrated_vars)
            stack = await asyncio.to_thread(
                detect_stack,
                clone_dir,
                default_preview_mode=self.settings.js_preview_mode,
            )
            if runtime_hydrated_vars:
                stack = stack.model_copy(
                    update={
                        "has_env_example": True,
                        "hydrated_env_keys": sorted(runtime_hydrated_vars.keys()),
                    }
                )
            branch_slug = build_sandbox_slug(branch, parsed.repo, warm_id)
            _, real_public_env = self.sandbox_manager.compute_secondary_routes(branch_slug, stack)
            build_public_env, _ = self.sandbox_manager.build_placeholder_public_env(real_public_env, stack)
            build_key = compute_build_key(
                canonical_repo_url=canonical_url,
                commit_sha=commit_sha,
                stack=stack,
                public_env=build_public_env,
                owner_id="system:warm-pool",
                is_private=False,
            )
            layer_cache_key = compute_shared_layer_cache_key(
                canonical_repo_url=canonical_url,
                stack=stack,
                owner_id="system:warm-pool",
                is_private=False,
            )

            async def _build_warm() -> None:
                await self._build_single_stack(
                    clone_dir=clone_dir,
                    img_name=img_name,
                    stack=stack,
                    public_env=build_public_env,
                    build_log=_noop_log,
                    sys_log=_noop_log,
                    cache_registry=cache_registry,
                    cache_key=layer_cache_key,
                )

            async with self.build_scheduler.slot(f"warm:{preset_id}", priority=PRIORITY_BACKGROUND):
                cache_hit, _ = await self.build_coordinator.execute_or_reuse(
                    build_key=build_key,
                    instance_id=warm_id,
                    instance_img_name=img_name,
                    build_fn=_build_warm,
                    log_cb=_noop_log,
                    dedupe_enabled=self.settings.build_dedupe_enabled,
                )
            return build_key, cache_hit
        finally:
            await self.build_coordinator.release_instance_refs(warm_id)
            await self.sandbox_manager.remove_image_if_exists(img_name)
            await asyncio.to_thread(shutil.rmtree, clone_dir, True)
