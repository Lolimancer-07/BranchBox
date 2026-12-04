from __future__ import annotations

import asyncio
import json
import logging
import re
from collections import deque
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any, cast

import docker
from fastapi import WebSocket, WebSocketDisconnect
from redis.asyncio import Redis

from app.config import Settings
from app.services.env_hydrator import mask_secrets

if TYPE_CHECKING:
    from app.services.session_orchestrator import SessionOrchestrator

TAG_PREFIX_RE = re.compile(r"^\[([A-Za-z0-9_-]+)\]\s*")
logger = logging.getLogger("branchbox.stream")


def stream_channel_name(session_id: str) -> str:
    return f"branchbox:stream:{session_id}"


def stream_history_redis_key(session_id: str) -> str:
    return f"branchbox:stream_history:{session_id}"


def stream_seq_redis_key(session_id: str) -> str:
    return f"branchbox:stream_seq:{session_id}"


def extract_service_tag(line: str, default: str = "system") -> str:
    match = TAG_PREFIX_RE.match(line)
    if match:
        return match.group(1).lower()
    return default


class StreamService:
    """Manages Redis Stream event persistence, cursor-based resume, and chunked container logs."""

    def __init__(self, settings: Settings, redis_client: Redis) -> None:
        self.settings = settings
        self.redis = redis_client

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
        seq = await self.redis.incr(stream_seq_redis_key(session_id))
        envelope = {
            "type": event_type,
            "branch": branch,
            "service": service,
            "timestamp": datetime.now(UTC).isoformat(),
            "payload": payload,
            "seq": seq,
        }
        raw = json.dumps(envelope)
        ttl = self.settings.session_redis_ttl_seconds
        hist_key = stream_history_redis_key(session_id)
        max_items = self.settings.stream_history_limit

        async with self.redis.pipeline(transaction=False) as pipe:
            pipe.expire(stream_seq_redis_key(session_id), ttl)
            if persist_history:
                pipe.rpush(hist_key, raw)
                pipe.ltrim(hist_key, -max_items, -1)
                pipe.expire(hist_key, ttl)
            pipe.publish(stream_channel_name(session_id), raw)
            await pipe.execute()

    async def publish_log(
        self,
        session_id: str,
        branch: str,
        line: str,
        *,
        default_service: str = "build",
    ) -> None:
        service = extract_service_tag(line, default=default_service)
        await self.publish_stream_event(
            session_id,
            event_type="log",
            branch=branch,
            service=service,
            payload=line,
        )

    async def get_stream_history(self, session_id: str) -> list[str]:
        return await cast(Awaitable[list[str]], self.redis.lrange(stream_history_redis_key(session_id), 0, -1))

    async def get_stream_logs_after(
        self,
        session_id: str,
        *,
        after_seq: int = 0,
        limit: int = 200,
    ) -> tuple[list[dict[str, Any]], bool, int]:
        safe_limit = max(1, min(limit, self.settings.stream_replay_limit))
        raw_items = await self.get_stream_history(session_id)
        events: list[dict[str, Any]] = []
        last_seq = after_seq
        has_more = False

        for raw in raw_items:
            try:
                parsed = json.loads(raw)
            except (ValueError, TypeError):
                continue
            seq = parsed.get("seq")
            if isinstance(seq, int):
                if seq <= after_seq:
                    continue
                last_seq = max(last_seq, seq)
            if len(events) >= safe_limit:
                has_more = True
                break
            events.append(parsed)
        return events, has_more, last_seq

    async def stream_container_logs(
        self,
        *,
        docker_client: docker.DockerClient,
        session_id: str,
        instance_id: str,
        branch_name: str,
        container_id: str,
        secrets_getter: Callable[[str], list[str] | tuple[str, ...]],
    ) -> None:
        """Stream container logs via Docker SDK chunked reader without 1 MiB line limits or CLI binary."""
        loop = asyncio.get_running_loop()
        queue: asyncio.Queue[bytes | None] = asyncio.Queue(maxsize=512)
        stop_flag = False

        def _blocking_reader() -> None:
            try:
                container = docker_client.containers.get(container_id)
                log_iter = container.logs(stream=True, follow=True, tail=100)
                for chunk in log_iter:
                    if stop_flag:
                        break
                    if chunk:
                        fut = asyncio.run_coroutine_threadsafe(queue.put(chunk), loop)
                        fut.result(timeout=5.0)
            except Exception as exc:
                if not stop_flag:
                    logger.debug("Container log stream ended for %s: %s", instance_id, exc)
            finally:
                try:
                    asyncio.run_coroutine_threadsafe(queue.put(None), loop).result(timeout=2.0)
                except Exception as exc:
                    logger.debug("Could not signal EOF to log stream queue for %s: %s", instance_id, exc)

        reader_task = asyncio.create_task(asyncio.to_thread(_blocking_reader))
        buffer = ""
        max_line_chars = 65536

        try:
            while True:
                chunk = await queue.get()
                if chunk is None:
                    break
                text = chunk.decode("utf-8", errors="replace").replace("\r\n", "\n").replace("\r", "\n")
                buffer += text
                while "\n" in buffer:
                    line, buffer = buffer.split("\n", 1)
                    if len(line) > max_line_chars:
                        line = line[:max_line_chars] + "... [truncated]"
                    if line:
                        safe_line = mask_secrets(line, secrets_getter(instance_id))
                        await self.publish_log(session_id, branch_name, safe_line, default_service="runtime")
                if len(buffer) > max_line_chars:
                    part = buffer[:max_line_chars] + "... [truncated]"
                    buffer = buffer[max_line_chars:]
                    safe_part = mask_secrets(part, secrets_getter(instance_id))
                    await self.publish_log(session_id, branch_name, safe_part, default_service="runtime")
            if buffer:
                safe_line = mask_secrets(buffer[:max_line_chars], secrets_getter(instance_id))
                if safe_line:
                    await self.publish_log(session_id, branch_name, safe_line, default_service="runtime")
        except asyncio.CancelledError:
            stop_flag = True
            raise
        finally:
            stop_flag = True
            if not reader_task.done():
                reader_task.cancel()
            await asyncio.gather(reader_task, return_exceptions=True)


async def _send_with_backpressure(websocket: WebSocket, text: str, timeout_s: float = 2.5) -> bool:
    try:
        await asyncio.wait_for(websocket.send_text(text), timeout=timeout_s)
        return True
    except (TimeoutError, WebSocketDisconnect, RuntimeError):
        return False


async def serve_multiplexed_stream(
    websocket: WebSocket,
    session_id: str,
    *,
    after_seq: int = 0,
    include_internals: bool = False,
) -> None:
    orchestrator: SessionOrchestrator = websocket.app.state.orchestrator
    redis_client: Redis = websocket.app.state.redis
    settings: Settings = orchestrator.settings

    session = await orchestrator.get_session(session_id)
    if session is None:
        await websocket.accept()
        await websocket.send_text(
            json.dumps(
                {
                    "type": "status",
                    "branch": "session",
                    "service": None,
                    "timestamp": datetime.now(UTC).isoformat(),
                    "payload": {"error": "Session not found."},
                }
            )
        )
        await websocket.close(code=4404)
        return

    await websocket.accept()
    pubsub = redis_client.pubsub()
    channel = stream_channel_name(session_id)
    await pubsub.subscribe(channel)

    try:
        seen_seqs: set[int] = set()
        seen_seq_order: deque[int] = deque()

        def _mark_seq_seen(seq: int) -> bool:
            if seq in seen_seqs:
                return False
            seen_seqs.add(seq)
            seen_seq_order.append(seq)
            if len(seen_seq_order) > 4096:
                oldest = seen_seq_order.popleft()
                seen_seqs.discard(oldest)
            return True

        history = await orchestrator.get_stream_history(session_id)
        replay_candidates: list[tuple[int, str]] = []
        for raw_entry in history:
            try:
                parsed = json.loads(raw_entry)
                seq = int(parsed.get("seq", 0))
            except (ValueError, TypeError):
                seq = 0
            if after_seq > 0 and seq > 0 and seq <= after_seq:
                continue
            replay_candidates.append((seq, raw_entry))

        max_replay = settings.stream_replay_limit
        if len(replay_candidates) > max_replay:
            replay_candidates = replay_candidates[-max_replay:]

        for seq, raw_entry in replay_candidates:
            if seq > 0:
                _mark_seq_seen(seq)
            if not await _send_with_backpressure(websocket, raw_entry):
                return

        now_iso = datetime.now(UTC).isoformat()
        for inst in session.instances:
            status_payload = {
                "session_status": session.status,
                "instance_id": inst.instance_id,
                "branch_slug": inst.branch_slug,
                "status": inst.status,
                "commit_sha": inst.commit_sha,
                "container_id": inst.container_id if include_internals else None,
                "network_name": inst.network_name if include_internals else "isolated",
                "terminal_available": inst.status == "running" and bool(inst.container_id),
                "preview_url": inst.preview_url,
                "ws_url": inst.ws_url,
                "secondary_urls": inst.secondary_urls,
                "mode": inst.mode,
                "resource_profile": inst.resource_profile,
                "detected_stack": inst.detected_stack.model_dump() if inst.detected_stack else None,
                "security_posture": inst.security_posture.model_dump() if inst.security_posture else None,
                "backing_services": inst.backing_services,
                "effective_config_source": inst.effective_config_source,
                "diagnostic": inst.diagnostic.model_dump() if inst.diagnostic else None,
                "timings": inst.timings.model_dump() if inst.timings else None,
                "expires_at": session.expires_at,
                "max_expires_at": session.max_expires_at,
                "extended_count": session.extended_count,
                "error": inst.error,
                "error_code": inst.error_code,
            }
            if not await _send_with_backpressure(
                websocket,
                json.dumps(
                    {
                        "type": "status",
                        "branch": inst.branch_name,
                        "service": None,
                        "timestamp": now_iso,
                        "payload": status_payload,
                    }
                ),
            ):
                return
            if inst.resource_metrics:
                if not await _send_with_backpressure(
                    websocket,
                    json.dumps(
                        {
                            "type": "resource_metrics",
                            "branch": inst.branch_name,
                            "service": None,
                            "timestamp": now_iso,
                            "payload": {
                                "instance_id": inst.instance_id,
                                "branch_slug": inst.branch_slug,
                                "metrics": inst.resource_metrics.model_dump(),
                            },
                        }
                    ),
                ):
                    return
            if inst.detected_stack or inst.services:
                if not await _send_with_backpressure(
                    websocket,
                    json.dumps(
                        {
                            "type": "service_health",
                            "branch": inst.branch_name,
                            "service": "supervisor",
                            "timestamp": now_iso,
                            "payload": {
                                "instance_id": inst.instance_id,
                                "branch_slug": inst.branch_slug,
                                "mode": inst.mode,
                                "resource_profile": inst.resource_profile,
                                "secondary_urls": inst.secondary_urls,
                                "detected_stack": inst.detected_stack.model_dump() if inst.detected_stack else None,
                                "services": [s.model_dump() for s in inst.services],
                            },
                        }
                    ),
                ):
                    return

        async def forward_pubsub() -> None:
            while True:
                msg = await pubsub.get_message(ignore_subscribe_messages=True, timeout=1.0)
                if msg is None:
                    continue
                data = msg.get("data")
                if not isinstance(data, str):
                    continue
                try:
                    parsed = json.loads(data)
                    seq = int(parsed.get("seq", 0))
                    if seq > 0 and not _mark_seq_seen(seq):
                        continue
                except (ValueError, TypeError):
                    pass
                if not await _send_with_backpressure(websocket, data, timeout_s=2.0):
                    # Slow/unresponsive client dropped cleanly to protect orchestrator memory
                    break

        async def watch_client_disconnect() -> None:
            while True:
                await websocket.receive_text()

        forward_task = asyncio.create_task(forward_pubsub())
        disconnect_task = asyncio.create_task(watch_client_disconnect())
        try:
            done, pending = await asyncio.wait(
                {forward_task, disconnect_task},
                return_when=asyncio.FIRST_COMPLETED,
            )
            for t in pending:
                t.cancel()
            await asyncio.gather(*pending, return_exceptions=True)
            for t in done:
                exc = t.exception()
                if exc and not isinstance(exc, WebSocketDisconnect):
                    raise exc
        except WebSocketDisconnect:
            pass
    finally:
        await pubsub.unsubscribe(channel)
        await pubsub.aclose()
