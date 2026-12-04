import asyncio
from datetime import UTC, datetime
from typing import TYPE_CHECKING

import docker
from docker.errors import APIError, NotFound

from app.config import Settings
from app.schemas import ResourceMetrics
from app.services.security_policy import parse_mem_limit_bytes

if TYPE_CHECKING:
    from app.services.session_orchestrator import SessionOrchestrator


class ResourceMonitor:
    """Collects per-branch telemetry and detects unexpected app/tap exits across all stack modes."""

    def __init__(
        self,
        settings: Settings,
        docker_client: docker.DockerClient,
        orchestrator: "SessionOrchestrator",
    ) -> None:
        self.settings = settings
        self.docker = docker_client
        self.orchestrator = orchestrator
        self._task: asyncio.Task[None] | None = None
        self._oom_announced: set[str] = set()
        self._exit_reported: set[str] = set()

    def start(self) -> None:
        if self._task is None or self._task.done():
            self._task = asyncio.create_task(self._loop(), name="branchbox-resource-monitor")

    async def stop(self) -> None:
        if self._task is not None and not self._task.done():
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)

    @staticmethod
    def _compute_cpu_percent(stats: dict) -> float:
        cpu_stats = stats.get("cpu_stats") or {}
        precpu_stats = stats.get("precpu_stats") or {}
        cpu_usage = cpu_stats.get("cpu_usage") or {}
        precpu_usage = precpu_stats.get("cpu_usage") or {}

        total = float(cpu_usage.get("total_usage") or 0.0)
        pre_total = float(precpu_usage.get("total_usage") or 0.0)
        sys_total = float(cpu_stats.get("system_cpu_usage") or 0.0)
        pre_sys_total = float(precpu_stats.get("system_cpu_usage") or 0.0)

        cpu_delta = total - pre_total
        sys_delta = sys_total - pre_sys_total
        online_cpus = float(
            cpu_stats.get("online_cpus")
            or len(cpu_usage.get("percpu_usage") or [])
            or 1
        )
        if sys_delta > 0.0 and cpu_delta > 0.0:
            pct = (cpu_delta / sys_delta) * online_cpus * 100.0
            return round(min(max(pct, 0.0), online_cpus * 100.0), 2)
        return 0.0

    def _collect_container_sample(
        self, container_id: str
    ) -> tuple[dict[str, str], ResourceMetrics | None, bool, int | None] | None:
        try:
            c = self.docker.containers.get(container_id)
            c.reload()
        except (NotFound, APIError):
            return None

        labels = {str(k): str(v) for k, v in (c.labels or {}).items()}
        role = labels.get("branchbox.role", "app")
        profile = labels.get("branchbox.resource_profile", "standard")
        limits = self.settings.get_resource_limits(profile)
        configured_limit_bytes = (
            parse_mem_limit_bytes(self.settings.tap_mem_limit)
            if role == "tap"
            else parse_mem_limit_bytes(limits.mem_limit)
        )

        state = c.attrs.get("State") or {}
        oom_killed = bool(state.get("OOMKilled", False))
        exit_code = int(state.get("ExitCode") or 0)
        status = str(c.status or "")
        now_iso = datetime.now(UTC).isoformat()

        if status != "running":
            if status in ("exited", "dead"):
                is_oom = oom_killed or exit_code == 137
                if container_id in self._exit_reported:
                    return None
                limit_mb = round(configured_limit_bytes / (1024.0 * 1024.0), 1)
                metrics = (
                    ResourceMetrics(
                        cpu_percent=0.0,
                        memory_used_mb=limit_mb if oom_killed else 0.0,
                        memory_limit_mb=limit_mb,
                        memory_percent=100.0 if oom_killed else 0.0,
                        pids_current=0,
                        pids_limit=limits.pids_limit,
                        oom_killed=is_oom,
                        updated_at=now_iso,
                    )
                    if role == "app"
                    else None
                )
                return labels, metrics, is_oom, exit_code
            return None

        if role == "tap":
            return None

        try:
            stats = c.stats(stream=False)
        except (NotFound, APIError, Exception):
            return None

        cpu_pct = self._compute_cpu_percent(stats)

        mem_stats = stats.get("memory_stats") or {}
        mem_detail = mem_stats.get("stats") or {}
        raw_usage = float(mem_stats.get("usage") or 0.0)
        cache_bytes = float(
            mem_detail.get("inactive_file")
            or mem_detail.get("total_inactive_file")
            or mem_detail.get("cache")
            or 0.0
        )
        mem_used_bytes = max(0.0, raw_usage - cache_bytes)
        raw_limit = float(mem_stats.get("limit") or 0.0)
        effective_limit_bytes = float(configured_limit_bytes)
        if 0 < raw_limit <= float(configured_limit_bytes) * 1.25:
            effective_limit_bytes = raw_limit

        mem_used_mb = round(mem_used_bytes / (1024.0 * 1024.0), 1)
        mem_limit_mb = round(effective_limit_bytes / (1024.0 * 1024.0), 1)
        mem_pct = (
            round(min(100.0, (mem_used_bytes / effective_limit_bytes) * 100.0), 1)
            if effective_limit_bytes > 0
            else 0.0
        )

        pids_stats = stats.get("pids_stats") or {}
        pids_current = int(pids_stats.get("current") or 0)
        host_cfg = c.attrs.get("HostConfig") or {}
        pids_limit = int(host_cfg.get("PidsLimit") or limits.pids_limit)

        if not oom_killed:
            mem_events = mem_detail.get("oom_kill")
            if isinstance(mem_events, (int, float)) and mem_events > 0:
                oom_killed = True

        metrics = ResourceMetrics(
            cpu_percent=cpu_pct,
            memory_used_mb=mem_used_mb,
            memory_limit_mb=mem_limit_mb,
            memory_percent=mem_pct,
            pids_current=pids_current,
            pids_limit=pids_limit,
            oom_killed=oom_killed,
            updated_at=now_iso,
        )
        return labels, metrics, False, None

    async def collect_once(self) -> int:
        def _list_target_ids() -> list[str]:
            containers = self.docker.containers.list(
                all=True,
                filters={"label": ["branchbox.managed=true"]},
            )
            return [str(c.id) for c in containers]

        cids = await asyncio.to_thread(_list_target_ids)
        if not cids:
            self._oom_announced.clear()
            self._exit_reported.clear()
            return 0

        active_set = set(cids)
        self._oom_announced.intersection_update(active_set)
        self._exit_reported.intersection_update(active_set)

        samples = await asyncio.gather(
            *(asyncio.to_thread(self._collect_container_sample, cid) for cid in cids),
            return_exceptions=True,
        )

        emitted = 0
        for cid, sample in zip(cids, samples, strict=True):
            if isinstance(sample, BaseException) or sample is None:
                continue
            labels, metrics, crashed_oom, exit_code = sample
            sid = labels.get("branchbox.session_id")
            iid = labels.get("branchbox.instance_id")
            bname = labels.get("branchbox.branch")
            bslug = labels.get("branchbox.slug")
            role = labels.get("branchbox.role", "app")
            if not (sid and iid and bname and bslug):
                continue

            if exit_code is not None:
                self._exit_reported.add(cid)
                announce_oom = False
                if crashed_oom and cid not in self._oom_announced:
                    self._oom_announced.add(cid)
                    announce_oom = True
                if metrics is not None:
                    await self.orchestrator.record_resource_metrics(
                        sid,
                        iid,
                        bname,
                        bslug,
                        metrics,
                        announce_oom=announce_oom,
                        crashed_oom=crashed_oom,
                    )
                if role == "tap" or not crashed_oom:
                    await self.orchestrator.record_container_exit(
                        sid,
                        iid,
                        bname,
                        bslug,
                        role=role,
                        exit_code=exit_code,
                    )
                emitted += 1
                continue

            if metrics is not None:
                announce_oom = False
                if metrics.oom_killed and cid not in self._oom_announced:
                    self._oom_announced.add(cid)
                    announce_oom = True
                await self.orchestrator.record_resource_metrics(
                    sid,
                    iid,
                    bname,
                    bslug,
                    metrics,
                    announce_oom=announce_oom,
                    crashed_oom=False,
                )
                emitted += 1
        return emitted

    async def _loop(self) -> None:
        while True:
            try:
                await asyncio.sleep(self.settings.resource_monitor_interval_seconds)
                await self.collect_once()
            except asyncio.CancelledError:
                raise
            except Exception:
                await asyncio.sleep(3)
