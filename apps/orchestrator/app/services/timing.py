from __future__ import annotations

import contextlib
import json
import logging
import math
import time
from collections import deque
from collections.abc import Iterator
from datetime import UTC, datetime
from threading import Lock
from typing import Any

from app.schemas import StageTimings

STAGE_KEYS: tuple[str, ...] = (
    "preflight_ms",
    "clone_ms",
    "detect_ms",
    "backing_ms",
    "build_queue_ms",
    "build_ms",
    "image_load_ms",
    "migrate_ms",
    "container_start_ms",
    "health_probe_ms",
    "time_to_first_log_ms",
    "time_to_running_ms",
    "total_ms",
)


class StageTimer:
    """Tracks monotonic timestamps and stage durations for a branch/session run."""

    def __init__(self, *, build_key: str | None = None) -> None:
        now = time.monotonic()
        self.t0: float = now
        self.started_at: str = datetime.now(UTC).isoformat()
        self.completed_at: str | None = None
        self.marks: dict[str, float] = {"t0": now}
        self._active_starts: dict[str, float] = {}
        self.stages_ms: dict[str, float] = {}
        self.build_cache_hit: bool = False
        self.build_deduped: bool = False
        self.clone_cache_hit: bool = False
        self.registry_cache_hit: bool = False
        self.build_key: str | None = build_key

    def mark(self, name: str) -> float:
        now = time.monotonic()
        self.marks[name] = now
        return round((now - self.t0) * 1000.0, 2)

    def start_stage(self, stage: str) -> None:
        self._active_starts[stage] = time.monotonic()

    def end_stage(self, stage: str) -> float:
        now = time.monotonic()
        started = self._active_starts.pop(stage, now)
        elapsed_ms = round(max(0.0, (now - started) * 1000.0), 2)
        key = stage if stage.endswith("_ms") else f"{stage}_ms"
        self.stages_ms[key] = round(self.stages_ms.get(key, 0.0) + elapsed_ms, 2)
        return elapsed_ms

    @contextlib.contextmanager
    def measure(self, stage: str) -> Iterator[None]:
        self.start_stage(stage)
        try:
            yield
        finally:
            self.end_stage(stage)

    def record_first_log(self) -> float | None:
        if "time_to_first_log_ms" in self.stages_ms:
            return None
        elapsed = round(max(0.0, (time.monotonic() - self.t0) * 1000.0), 2)
        self.stages_ms["time_to_first_log_ms"] = elapsed
        return elapsed

    def finish(self, *, status: str = "ok") -> StageTimings:
        now = time.monotonic()
        total_ms = round(max(0.0, (now - self.t0) * 1000.0), 2)
        self.stages_ms["total_ms"] = total_ms
        if status == "running" and "time_to_running_ms" not in self.stages_ms:
            self.stages_ms["time_to_running_ms"] = total_ms
        self.completed_at = datetime.now(UTC).isoformat()
        return self.to_schema()

    def to_schema(self) -> StageTimings:
        total_ms = self.stages_ms.get("total_ms")
        if total_ms is None:
            total_ms = round(max(0.0, (time.monotonic() - self.t0) * 1000.0), 2)
        return StageTimings(
            started_at=self.started_at,
            completed_at=self.completed_at,
            preflight_ms=self.stages_ms.get("preflight_ms"),
            clone_ms=self.stages_ms.get("clone_ms"),
            detect_ms=self.stages_ms.get("detect_ms"),
            backing_ms=self.stages_ms.get("backing_ms"),
            build_queue_ms=self.stages_ms.get("build_queue_ms"),
            build_ms=self.stages_ms.get("build_ms"),
            image_load_ms=self.stages_ms.get("image_load_ms"),
            migrate_ms=self.stages_ms.get("migrate_ms"),
            container_start_ms=self.stages_ms.get("container_start_ms"),
            health_probe_ms=self.stages_ms.get("health_probe_ms"),
            time_to_first_log_ms=self.stages_ms.get("time_to_first_log_ms"),
            time_to_running_ms=self.stages_ms.get("time_to_running_ms"),
            total_ms=total_ms,
            build_cache_hit=self.build_cache_hit,
            build_deduped=self.build_deduped,
            clone_cache_hit=self.clone_cache_hit,
            registry_cache_hit=self.registry_cache_hit,
            build_key=self.build_key,
            stages_ms=dict(self.stages_ms),
        )


def _percentile(sorted_vals: list[float], pct: float) -> float:
    if not sorted_vals:
        return 0.0
    if len(sorted_vals) == 1:
        return sorted_vals[0]
    rank = (pct / 100.0) * (len(sorted_vals) - 1)
    low = math.floor(rank)
    high = math.ceil(rank)
    if low == high:
        return sorted_vals[low]
    frac = rank - low
    return sorted_vals[low] + (sorted_vals[high] - sorted_vals[low]) * frac


class MetricsRegistry:
    """Thread-safe counters and bounded rolling latency histograms for /api/system/metrics."""

    DEFAULT_HISTOGRAMS: tuple[str, ...] = (
        "clone_ms",
        "detect_ms",
        "backing_ms",
        "build_queue_ms",
        "build_ms",
        "image_load_ms",
        "migrate_ms",
        "container_start_ms",
        "health_probe_ms",
        "time_to_running_ms",
        "session_create_ms",
        "api_health_ms",
        "api_sessions_list_ms",
        "api_diff_ms",
    )

    def __init__(self, *, max_samples: int = 256) -> None:
        self._lock = Lock()
        self._max_samples = max_samples
        self._counters: dict[str, int] = {
            "sessions_created": 0,
            "sessions_deleted": 0,
            "builds_started": 0,
            "builds_succeeded": 0,
            "builds_failed": 0,
            "build_cache_hits": 0,
            "build_dedupes": 0,
            "clone_cache_hits": 0,
            "registry_cache_hits": 0,
            "registry_fail_opens": 0,
            "restarts_succeeded": 0,
            "restarts_failed": 0,
            "queue_enqueued": 0,
            "queue_timeouts": 0,
            "admissions_rejected": 0,
            "tap_events_dropped": 0,
        }
        self._samples: dict[str, deque[float]] = {
            name: deque(maxlen=max_samples) for name in self.DEFAULT_HISTOGRAMS
        }
        self._sums_ms: dict[str, float] = {name: 0.0 for name in self.DEFAULT_HISTOGRAMS}
        self._counts: dict[str, int] = {name: 0 for name in self.DEFAULT_HISTOGRAMS}

    def inc(self, name: str, delta: int = 1) -> int:
        with self._lock:
            val = self._counters.get(name, 0) + delta
            self._counters[name] = val
            return val

    def get_counter(self, name: str) -> int:
        with self._lock:
            return self._counters.get(name, 0)

    def observe_ms(self, name: str, value_ms: float | None) -> None:
        if value_ms is None or value_ms < 0:
            return
        clean = round(float(value_ms), 2)
        with self._lock:
            buf = self._samples.get(name)
            if buf is None:
                buf = deque(maxlen=self._max_samples)
                self._samples[name] = buf
                self._sums_ms[name] = 0.0
                self._counts[name] = 0
            buf.append(clean)
            self._sums_ms[name] += clean
            self._counts[name] += 1

    def observe_timings(self, timings: StageTimings) -> None:
        for key in (
            "clone_ms",
            "detect_ms",
            "backing_ms",
            "build_queue_ms",
            "build_ms",
            "image_load_ms",
            "migrate_ms",
            "container_start_ms",
            "health_probe_ms",
            "time_to_running_ms",
        ):
            val = getattr(timings, key, None)
            if val is not None:
                self.observe_ms(key, val)
        if timings.build_cache_hit:
            self.inc("build_cache_hits")
        if timings.build_deduped:
            self.inc("build_dedupes")
        if timings.clone_cache_hit:
            self.inc("clone_cache_hits")
        if timings.registry_cache_hit:
            self.inc("registry_cache_hits")

    def counters_snapshot(self, extra: dict[str, int] | None = None) -> dict[str, int]:
        with self._lock:
            snap = dict(self._counters)
        if extra:
            snap.update(extra)
        return snap

    def histograms_snapshot(self) -> dict[str, dict[str, float | int]]:
        with self._lock:
            out: dict[str, dict[str, float | int]] = {}
            for name, buf in self._samples.items():
                vals = sorted(buf)
                cnt = self._counts.get(name, 0)
                total = round(self._sums_ms.get(name, 0.0), 2)
                out[name] = {
                    "count": cnt,
                    "sum_ms": total,
                    "avg_ms": round(total / cnt, 2) if cnt else 0.0,
                    "p50_ms": round(_percentile(vals, 50.0), 2),
                    "p95_ms": round(_percentile(vals, 95.0), 2),
                    "max_ms": vals[-1] if vals else 0.0,
                }
            return out


def log_stage_event(
    log: logging.Logger,
    *,
    stage: str,
    session_id: str,
    instance_id: str | None = None,
    branch: str | None = None,
    duration_ms: float | None = None,
    mode: str | None = None,
    cache_hit: bool = False,
    deduped: bool = False,
    status: str = "ok",
    error_code: str | None = None,
    extra: dict[str, Any] | None = None,
) -> None:
    payload: dict[str, Any] = {
        "event": "branchbox.stage",
        "stage": stage,
        "session_id": session_id,
        "status": status,
    }
    if instance_id:
        payload["instance_id"] = instance_id
    if branch:
        payload["branch"] = branch
    if duration_ms is not None:
        payload["duration_ms"] = round(duration_ms, 2)
    if mode:
        payload["mode"] = mode
    if cache_hit:
        payload["cache_hit"] = True
    if deduped:
        payload["deduped"] = True
    if error_code:
        payload["error_code"] = error_code
    if extra:
        payload.update(extra)
    log.info(json.dumps(payload, separators=(",", ":"), default=str))
