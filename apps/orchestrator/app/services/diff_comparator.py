import asyncio
import json
import logging
import secrets
from collections import defaultdict, deque
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit

from redis.asyncio import Redis

from app.config import Settings
from app.schemas import FieldDiff, RuntimeDeltaEvent, TapEvent

logger = logging.getLogger(__name__)


def tap_stream_key(session_id: str, branch_slug: str) -> str:
    return f"branchbox:tap:{session_id}:{branch_slug}"


def deltas_list_key(session_id: str) -> str:
    return f"branchbox:deltas:{session_id}"


def ignore_keys_redis_key(session_id: str) -> str:
    return f"branchbox:ignore_keys:{session_id}"


async def get_session_ignore_keys(
    redis_client: Redis,
    session_id: str,
    default_keys: tuple[str, ...],
) -> list[str]:
    raw = await redis_client.get(ignore_keys_redis_key(session_id))
    if raw is None:
        return list(default_keys)
    try:
        parsed = json.loads(raw)
        if isinstance(parsed, list):
            return [str(item).strip() for item in parsed if str(item).strip()]
    except (ValueError, TypeError):
        pass
    return list(default_keys)


async def set_session_ignore_keys(
    redis_client: Redis,
    session_id: str,
    keys: list[str],
    ttl_seconds: int,
) -> list[str]:
    cleaned: list[str] = []
    seen: set[str] = set()
    for raw_k in keys:
        k = raw_k.strip()
        if not k or k in seen:
            continue
        seen.add(k)
        cleaned.append(k)
    await redis_client.set(
        ignore_keys_redis_key(session_id),
        json.dumps(cleaned),
        ex=ttl_seconds,
    )
    return cleaned


def normalize_endpoint(event: TapEvent) -> str:
    if event.channel == "ws_frame":
        topic = (event.topic or event.path or "/").strip()
        return topic or "/"
    parts = urlsplit(event.path or "/")
    clean_path = parts.path.rstrip("/") or "/"
    if parts.query:
        sorted_q = urlencode(sorted(parse_qsl(parts.query, keep_blank_values=True)))
        return f"{clean_path}?{sorted_q}"
    return clean_path


def _parse_event_epoch(ts_iso: str) -> float:
    try:
        return datetime.fromisoformat(ts_iso.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return datetime.now(UTC).timestamp()


def strip_volatile_keys(value: Any, ignore_keys_lower: set[str]) -> Any:
    if isinstance(value, dict):
        return {
            k: strip_volatile_keys(v, ignore_keys_lower)
            for k, v in value.items()
            if str(k).lower() not in ignore_keys_lower
        }
    if isinstance(value, list):
        return [strip_volatile_keys(item, ignore_keys_lower) for item in value]
    return value


def _is_numeric(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def compute_field_diffs(base_val: Any, compare_val: Any, prefix: str = "") -> list[FieldDiff]:
    diffs: list[FieldDiff] = []

    if isinstance(base_val, dict) and isinstance(compare_val, dict):
        all_keys = sorted(set(base_val.keys()) | set(compare_val.keys()), key=str)
        for key in all_keys:
            child_path = f"{prefix}.{key}" if prefix else str(key)
            if key not in base_val:
                diffs.append(
                    FieldDiff(
                        path=child_path,
                        kind="added",
                        compare_value=compare_val[key],
                    )
                )
            elif key not in compare_val:
                diffs.append(
                    FieldDiff(
                        path=child_path,
                        kind="removed",
                        base_value=base_val[key],
                    )
                )
            else:
                diffs.extend(compute_field_diffs(base_val[key], compare_val[key], child_path))
        return diffs

    if isinstance(base_val, list) and isinstance(compare_val, list):
        max_len = max(len(base_val), len(compare_val))
        for idx in range(max_len):
            item_path = f"{prefix}[{idx}]" if prefix else f"[{idx}]"
            if idx >= len(base_val):
                diffs.append(
                    FieldDiff(
                        path=item_path,
                        kind="added",
                        compare_value=compare_val[idx],
                    )
                )
            elif idx >= len(compare_val):
                diffs.append(
                    FieldDiff(
                        path=item_path,
                        kind="removed",
                        base_value=base_val[idx],
                    )
                )
            else:
                diffs.extend(compute_field_diffs(base_val[idx], compare_val[idx], item_path))
        return diffs

    if _is_numeric(base_val) and _is_numeric(compare_val):
        b_num = float(base_val)
        c_num = float(compare_val)
        if b_num != c_num:
            num_delta = round(c_num - b_num, 6)
            pct_delta = round(((c_num - b_num) / b_num) * 100.0, 2) if b_num != 0.0 else None
            diffs.append(
                FieldDiff(
                    path=prefix or "$",
                    kind="changed",
                    base_value=base_val,
                    compare_value=compare_val,
                    numeric_delta=num_delta,
                    pct_delta=pct_delta,
                )
            )
        return diffs

    if type(base_val) is not type(compare_val):
        diffs.append(
            FieldDiff(
                path=prefix or "$",
                kind="type_changed",
                base_value=base_val,
                compare_value=compare_val,
            )
        )
        return diffs

    if base_val != compare_val:
        diffs.append(
            FieldDiff(
                path=prefix or "$",
                kind="changed",
                base_value=base_val,
                compare_value=compare_val,
            )
        )
    return diffs


def compare_tap_events(
    *,
    session_id: str,
    base_branch: str,
    compare_branch: str,
    base_event: TapEvent,
    compare_event: TapEvent,
    ignore_keys: list[str],
) -> RuntimeDeltaEvent:
    ignore_lower = {k.lower() for k in ignore_keys}
    endpoint = normalize_endpoint(base_event)

    status_mismatch = (
        base_event.status_code is not None
        and compare_event.status_code is not None
        and base_event.status_code != compare_event.status_code
    )
    latency_diff_ms = round(compare_event.latency_ms - base_event.latency_ms, 2)

    diffs: list[FieldDiff] = []
    filtered_base_json: Any = None
    filtered_compare_json: Any = None
    base_text_out: str | None = None
    compare_text_out: str | None = None
    text_differs = False

    if base_event.payload_json is not None and compare_event.payload_json is not None:
        filtered_base_json = strip_volatile_keys(base_event.payload_json, ignore_lower)
        filtered_compare_json = strip_volatile_keys(compare_event.payload_json, ignore_lower)
        diffs = compute_field_diffs(filtered_base_json, filtered_compare_json)
    elif base_event.payload_json is not None or compare_event.payload_json is not None:
        filtered_base_json = (
            strip_volatile_keys(base_event.payload_json, ignore_lower)
            if base_event.payload_json is not None
            else base_event.payload_text
        )
        filtered_compare_json = (
            strip_volatile_keys(compare_event.payload_json, ignore_lower)
            if compare_event.payload_json is not None
            else compare_event.payload_text
        )
        diffs = [
            FieldDiff(
                path="$",
                kind="type_changed",
                base_value=filtered_base_json,
                compare_value=filtered_compare_json,
            )
        ]
    else:
        b_txt = base_event.payload_text or ""
        c_txt = compare_event.payload_text or ""
        if b_txt != c_txt:
            text_differs = True
            base_text_out = b_txt[:4096]
            compare_text_out = c_txt[:4096]
            diffs = [
                FieldDiff(
                    path="$",
                    kind="changed",
                    base_value=b_txt[:512],
                    compare_value=c_txt[:512],
                )
            ]

    has_divergence = status_mismatch or bool(diffs) or text_differs
    return RuntimeDeltaEvent(
        delta_id=secrets.token_hex(6),
        session_id=session_id,
        base_branch=base_branch,
        compare_branch=compare_branch,
        channel=base_event.channel,
        method=base_event.method,
        endpoint=endpoint,
        correlation_id=base_event.correlation_id or compare_event.correlation_id,
        base_status=base_event.status_code,
        compare_status=compare_event.status_code,
        base_latency_ms=round(base_event.latency_ms, 2),
        compare_latency_ms=round(compare_event.latency_ms, 2),
        latency_diff_ms=latency_diff_ms,
        has_divergence=has_divergence,
        status_mismatch=status_mismatch,
        diffs=diffs,
        base_text=base_text_out,
        compare_text=compare_text_out,
        base_payload=filtered_base_json,
        compare_payload=filtered_compare_json,
        ignored_keys=list(ignore_keys),
        timestamp=datetime.now(UTC).isoformat(),
    )


class DiffComparator:
    """Consumes per-branch Redis tap streams and emits live RuntimeDeltaEvent comparisons."""

    def __init__(
        self,
        *,
        session_id: str,
        base_branch: str,
        base_slug: str,
        compare_branch: str,
        compare_slug: str,
        settings: Settings,
        redis_client: Redis,
        publish_delta_cb: Callable[[RuntimeDeltaEvent], Awaitable[None]],
    ) -> None:
        self.session_id = session_id
        self.base_branch = base_branch
        self.base_slug = base_slug
        self.compare_branch = compare_branch
        self.compare_slug = compare_slug
        self.settings = settings
        self.redis = redis_client
        self.publish_delta_cb = publish_delta_cb

        self.base_stream = tap_stream_key(session_id, base_slug)
        self.compare_stream = tap_stream_key(session_id, compare_slug)

        self._task: asyncio.Task[None] | None = None
        self._pending_corr: dict[str, dict[str, TapEvent]] = {}
        self._handled_corr: set[str] = set()
        self._corr_waiters: dict[str, asyncio.Future[RuntimeDeltaEvent]] = {}
        self._pending_passive: dict[str, dict[tuple[str, str, str], deque[tuple[float, TapEvent]]]] = {
            "base": defaultdict(lambda: deque(maxlen=64)),
            "compare": defaultdict(lambda: deque(maxlen=64)),
        }

    def start(self) -> None:
        if self._task is None or self._task.done():
            self._task = asyncio.create_task(
                self._run(),
                name=f"branchbox-comparator-{self.session_id}",
            )

    async def stop(self) -> None:
        if self._task is not None and not self._task.done():
            self._task.cancel()
            await asyncio.gather(self._task, return_exceptions=True)
        for fut in self._corr_waiters.values():
            if not fut.done():
                fut.cancel()
        self._corr_waiters.clear()

    def mark_correlation_handled(self, correlation_id: str) -> None:
        self._handled_corr.add(correlation_id)
        self._pending_corr.pop(correlation_id, None)
        if len(self._handled_corr) > 1000:
            self._handled_corr = set(list(self._handled_corr)[-500:])

    def prepare_correlation_waiter(self, correlation_id: str) -> asyncio.Future[RuntimeDeltaEvent]:
        loop = asyncio.get_running_loop()
        fut: asyncio.Future[RuntimeDeltaEvent] = loop.create_future()
        self._corr_waiters[correlation_id] = fut
        return fut

    def discard_correlation_waiter(self, correlation_id: str) -> None:
        self._corr_waiters.pop(correlation_id, None)

    async def persist_and_broadcast(self, delta: RuntimeDeltaEvent) -> None:
        list_key = deltas_list_key(self.session_id)
        raw = delta.model_dump_json()
        ttl = self.settings.session_redis_ttl_seconds
        limit = self.settings.runtime_delta_history_limit
        async with self.redis.pipeline(transaction=False) as pipe:
            pipe.rpush(list_key, raw)
            pipe.ltrim(list_key, -limit, -1)
            pipe.expire(list_key, ttl)
            await pipe.execute()
        await self.publish_delta_cb(delta)

    async def _run(self) -> None:
        last_ids: dict[str, str] = {
            self.base_stream: "0-0",
            self.compare_stream: "0-0",
        }
        try:
            while True:
                results = await self.redis.xread(
                    streams=last_ids,  # type: ignore[arg-type]
                    count=50,
                    block=1000,
                )
                if not results:
                    continue

                for stream_name, entries in results:
                    side = "base" if stream_name == self.base_stream else "compare"
                    for entry_id, fields in entries:
                        last_ids[stream_name] = entry_id
                        raw_json = fields.get("event") if isinstance(fields, dict) else None
                        if not raw_json:
                            continue
                        try:
                            tap_event = TapEvent.model_validate_json(raw_json)
                        except Exception as exc:
                            logger.debug("Skipping malformed tap event JSON: %s", exc)
                            continue
                        await self._handle_tap_event(side, tap_event)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.debug("Tap comparator stream loop ended: %s", exc)

    async def _handle_tap_event(self, side: str, event: TapEvent) -> None:
        other_side = "compare" if side == "base" else "base"

        if event.correlation_id:
            corr_id = event.correlation_id
            if corr_id in self._handled_corr:
                return
            bucket = self._pending_corr.setdefault(corr_id, {})
            bucket[side] = event
            if "base" in bucket and "compare" in bucket:
                pair = self._pending_corr.pop(corr_id)
                self.mark_correlation_handled(corr_id)
                ignore_keys = await get_session_ignore_keys(
                    self.redis,
                    self.session_id,
                    self.settings.default_volatile_keys,
                )
                delta = compare_tap_events(
                    session_id=self.session_id,
                    base_branch=self.base_branch,
                    compare_branch=self.compare_branch,
                    base_event=pair["base"],
                    compare_event=pair["compare"],
                    ignore_keys=ignore_keys,
                )
                await self.persist_and_broadcast(delta)
                waiter = self._corr_waiters.pop(corr_id, None)
                if waiter and not waiter.done():
                    waiter.set_result(delta)
            return

        # Passive stream correlation within sliding correlation window
        key = (event.channel, event.method.upper(), normalize_endpoint(event))
        event_epoch = _parse_event_epoch(event.timestamp)
        window_sec = self.settings.correlation_window_ms / 1000.0

        other_queue = self._pending_passive[other_side][key]
        while other_queue and (event_epoch - other_queue[0][0]) > window_sec:
            other_queue.popleft()

        matched_event: TapEvent | None = None
        for idx, (cand_epoch, cand_event) in enumerate(other_queue):
            if abs(event_epoch - cand_epoch) <= window_sec:
                del other_queue[idx]
                matched_event = cand_event
                break

        if matched_event is not None:
            base_ev = event if side == "base" else matched_event
            cmp_ev = matched_event if side == "base" else event
            ignore_keys = await get_session_ignore_keys(
                self.redis,
                self.session_id,
                self.settings.default_volatile_keys,
            )
            delta = compare_tap_events(
                session_id=self.session_id,
                base_branch=self.base_branch,
                compare_branch=self.compare_branch,
                base_event=base_ev,
                compare_event=cmp_ev,
                ignore_keys=ignore_keys,
            )
            await self.persist_and_broadcast(delta)
            return

        own_queue = self._pending_passive[side][key]
        while own_queue and (event_epoch - own_queue[0][0]) > window_sec:
            own_queue.popleft()
        own_queue.append((event_epoch, event))
