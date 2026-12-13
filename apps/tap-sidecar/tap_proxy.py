import asyncio
import ipaddress
import json
import logging
import os
import re
import secrets
import signal
import time
from datetime import UTC, datetime
from pathlib import PurePosixPath
from typing import Any
from urllib.parse import urlparse

from aiohttp import ClientSession, ClientTimeout, WSMsgType, web
from multidict import CIMultiDict
from redis.asyncio import Redis

HOP_BY_HOP_REQUEST_HEADERS = {
    "connection",
    "keep-alive",
    "proxy-authenticate",
    "proxy-authorization",
    "te",
    "trailers",
    "transfer-encoding",
    "upgrade",
    "content-length",
}

HOP_BY_HOP_RESPONSE_HEADERS = {
    "connection",
    "keep-alive",
    "proxy-authenticate",
    "proxy-authorization",
    "te",
    "trailers",
    "transfer-encoding",
    "upgrade",
    "content-encoding",
    "content-length",
    "x-frame-options",
}

STATIC_EXTENSIONS = {
    ".js",
    ".mjs",
    ".cjs",
    ".css",
    ".map",
    ".png",
    ".jpg",
    ".jpeg",
    ".gif",
    ".webp",
    ".svg",
    ".ico",
    ".woff",
    ".woff2",
    ".ttf",
    ".eot",
    ".otf",
    ".wasm",
}

STATIC_PREFIXES = ("/_next/static/", "/static/", "/assets/")
FRAME_ANCESTORS_RE = re.compile(r"(?:^|;)\s*frame-ancestors[^;]*", re.IGNORECASE)
DEFAULT_FRAME_ANCESTORS = (
    "frame-ancestors 'self' http://localhost:3000 http://localhost:3001 http://localhost:3002 "
    "http://127.0.0.1:3000 http://127.0.0.1:3001 http://127.0.0.1:3002 "
    "http://branchbox.localtest.me"
)
ALLOWED_FRAME_ANCESTORS = (
    os.environ.get("BRANCHBOX_FRAME_ANCESTORS", "").strip() or DEFAULT_FRAME_ANCESTORS
)
SENSITIVE_KEY_RE = re.compile(
    r"(?:password|passwd|secret|token|api[-_]?key|private[-_]?key|authorization|cookie|set-cookie|jwt|session[-_]?id|bearer|credential)",
    re.IGNORECASE,
)
BEARER_TEXT_RE = re.compile(r"(Bearer\s+|Basic\s+)[A-Za-z0-9._\-+=]+", re.IGNORECASE)
QUERY_TOKEN_RE = re.compile(
    r"([?&](?:token|api[-_]?key|key|secret|client_secret|access_token|auth|password|passwd|code)=)[^&#\s]+",
    re.IGNORECASE,
)


def _redact_capture(value: Any, *, key_hint: str = "") -> Any:
    if key_hint and SENSITIVE_KEY_RE.search(key_hint):
        return "***REDACTED***"
    if isinstance(value, dict):
        return {k: _redact_capture(v, key_hint=str(k)) for k, v in value.items()}
    if isinstance(value, list):
        return [_redact_capture(item) for item in value]
    if isinstance(value, str):
        masked = BEARER_TEXT_RE.sub(r"\1***REDACTED***", value)
        masked = QUERY_TOKEN_RE.sub(r"\1***REDACTED***", masked)
        return masked
    return value


def _env_int(name: str, default: int) -> int:
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        return int(raw)
    except ValueError:
        return default


UPSTREAM_HOST = os.environ.get("UPSTREAM_HOST", "app").strip() or "app"
UPSTREAM_PORT = _env_int("UPSTREAM_PORT", 3000)
LISTEN_PORT = _env_int("LISTEN_PORT", 8081)
DISABLE_CAPTURE = os.environ.get("DISABLE_CAPTURE", "").strip().lower() in {"1", "true", "yes"}
PRESERVE_APP_HEADERS = os.environ.get("PRESERVE_APP_HEADERS", "").strip().lower() in {"1", "true", "yes"}
INSTANCE_ID = os.environ.get("INSTANCE_ID", "").strip()
SESSION_ID = os.environ.get("SESSION_ID", "unknown").strip()
BRANCH_NAME = os.environ.get("BRANCH_NAME", "").strip()
BRANCH_SLUG = os.environ.get("BRANCH_SLUG", "unknown").strip()
REDIS_URL = os.environ.get("REDIS_URL", "redis://redis:6379/0").strip()
MAX_CAPTURE_BYTES = _env_int("MAX_CAPTURE_BYTES", 65536)
STREAM_MAXLEN = _env_int("STREAM_MAXLEN", 500)
EVENT_QUEUE_MAX = _env_int("EVENT_QUEUE_MAX", 1024)
EVENT_BATCH_MAX = _env_int("EVENT_BATCH_MAX", 64)
EVENT_BATCH_WINDOW_SECONDS = float(os.environ.get("EVENT_BATCH_WINDOW_SECONDS", "0.05"))
WS_THROTTLE_SECONDS = float(os.environ.get("WS_THROTTLE_SECONDS", "0.1"))
ACTIVITY_HEARTBEAT_SECONDS = float(os.environ.get("ACTIVITY_HEARTBEAT_SECONDS", "30"))
AUTO_PROBE_PORTS = (3000, 8000, 5000, 5173, 8080, 4173, 8501, 7860, 80)
WORKSPACE_EGRESS_UPSTREAM = os.environ.get("WORKSPACE_EGRESS_UPSTREAM", "").strip()
WORKSPACE_EGRESS_FALLBACK_HOST = os.environ.get("WORKSPACE_EGRESS_FALLBACK_HOST", "").strip()
TAP_EGRESS_LISTEN_PORT = _env_int("TAP_EGRESS_LISTEN_PORT", 8888)
WORKSPACE_CRED_UPSTREAM = os.environ.get("WORKSPACE_CRED_UPSTREAM", "").strip()
WORKSPACE_CRED_FALLBACK_URL = os.environ.get("WORKSPACE_CRED_FALLBACK_URL", "").strip()
TAP_CRED_LISTEN_PORT = _env_int("TAP_CRED_LISTEN_PORT", 8889)
TAP_ISO_CIDR = os.environ.get("TAP_ISO_CIDR", "").strip()
logger = logging.getLogger("branchbox.tap_proxy")


def parse_upstream_host_port(raw_url: str, *, default_port: int = 3128) -> tuple[str, int] | None:
    clean = (raw_url or "").strip()
    if not clean:
        return None
    parsed = urlparse(clean if "://" in clean else f"http://{clean}")
    host = (parsed.hostname or "").strip()
    if not host:
        return None
    port = parsed.port or (443 if parsed.scheme == "https" else default_port)
    return host, port


def is_allowed_iso_peer(peer_host: str | None, allowed_cidr: str | None = None) -> bool:
    """Permit only peers from the sandbox's isolated network (or loopback for local tests)."""
    cidr = (TAP_ISO_CIDR if allowed_cidr is None else allowed_cidr).strip()
    if not peer_host:
        return False
    clean = peer_host.strip().strip("[]").split("%", 1)[0]
    try:
        ip = ipaddress.ip_address(clean)
    except ValueError:
        return False
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    if ip.is_loopback:
        return True
    if not cidr:
        return ip.is_private
    try:
        net = ipaddress.ip_network(cidr, strict=False)
    except ValueError:
        return False
    return ip in net


async def _pipe_tcp(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
    try:
        while True:
            data = await reader.read(65536)
            if not data:
                break
            writer.write(data)
            if writer.transport.get_write_buffer_size() >= 262144:
                await writer.drain()
        await writer.drain()
    except (ConnectionResetError, BrokenPipeError, asyncio.CancelledError, OSError):
        pass
    finally:
        try:
            if writer.can_write_eof():
                writer.write_eof()
        except Exception as exc:
            logger.debug("Could not write EOF during egress TCP relay teardown: %s", exc)


def make_egress_tcp_handler(
    upstream_host: str,
    upstream_port: int,
    *,
    fallback_host: str = "",
    iso_cidr: str | None = None,
):
    """Relay sandbox HTTP/CONNECT proxy traffic to workspace-egress-proxy without exposing other networks to app."""

    async def handle_egress_client(
        client_reader: asyncio.StreamReader,
        client_writer: asyncio.StreamWriter,
    ) -> None:
        upstream_writer: asyncio.StreamWriter | None = None
        try:
            peer = client_writer.get_extra_info("peername")
            peer_ip = peer[0] if isinstance(peer, tuple) and peer else None
            if not is_allowed_iso_peer(peer_ip, iso_cidr):
                return

            targets: list[tuple[str, int]] = [(upstream_host, upstream_port)]
            clean_fallback = fallback_host.strip()
            if clean_fallback and clean_fallback != upstream_host:
                targets.append((clean_fallback, upstream_port))

            upstream_reader: asyncio.StreamReader | None = None
            last_exc: Exception | None = None
            for host, port in targets:
                try:
                    upstream_reader, upstream_writer = await asyncio.wait_for(
                        asyncio.open_connection(host, port),
                        timeout=10.0,
                    )
                    break
                except Exception as exc:
                    last_exc = exc

            if upstream_reader is None or upstream_writer is None:
                detail = f"Workspace egress proxy unreachable: {last_exc}\n".encode("utf-8", errors="replace")
                client_writer.write(
                    f"HTTP/1.1 502 Bad Gateway\r\n"
                    f"Content-Type: text/plain\r\n"
                    f"Content-Length: {len(detail)}\r\n"
                    f"Connection: close\r\n\r\n".encode("ascii")
                    + detail
                )
                await client_writer.drain()
                return

            await asyncio.gather(
                _pipe_tcp(client_reader, upstream_writer),
                _pipe_tcp(upstream_reader, client_writer),
                return_exceptions=True,
            )
        finally:
            if upstream_writer is not None:
                upstream_writer.close()
            client_writer.close()

    return handle_egress_client


def make_cred_bridge_handler(
    cred_upstream_url: str,
    *,
    fallback_url: str = "",
    iso_cidr: str | None = None,
    client_session: ClientSession | None = None,
):
    """Forward strictly POST /internal/git-credentials to orchestrator with zero proxy forwarding headers."""
    owns_session = client_session is None
    session = client_session or ClientSession(
        timeout=ClientTimeout(total=15.0, connect=5.0),
        trust_env=False,
    )
    urls = [cred_upstream_url.strip()]
    clean_fallback = fallback_url.strip()
    if clean_fallback and clean_fallback != urls[0]:
        urls.append(clean_fallback)

    async def handle_cred_request(request: web.Request) -> web.Response:
        if not is_allowed_iso_peer(request.remote, iso_cidr):
            return web.Response(status=403, text="Forbidden")
        if request.method.upper() != "POST" or request.path != "/internal/git-credentials":
            return web.Response(status=403, text="Forbidden")
        for hdr in ("x-forwarded-for", "x-forwarded-host", "x-forwarded-proto", "x-real-ip", "forwarded"):
            if request.headers.get(hdr):
                return web.Response(status=403, text="Forbidden")

        body = await request.read()
        fwd_headers = {
            "Content-Type": request.headers.get("Content-Type", "application/json"),
            "Accept": request.headers.get("Accept", "application/json"),
        }
        auth = request.headers.get("Authorization")
        if auth:
            fwd_headers["Authorization"] = auth

        last_exc: Exception | None = None
        for target_url in urls:
            try:
                async with session.post(
                    target_url,
                    data=body,
                    headers=fwd_headers,
                    allow_redirects=False,
                ) as resp:
                    resp_body = await resp.read()
                    return web.Response(
                        status=resp.status,
                        body=resp_body,
                        headers={
                            "Content-Type": resp.headers.get("Content-Type", "application/json"),
                            "Cache-Control": "no-store",
                            "Pragma": "no-cache",
                        },
                    )
            except Exception as exc:
                last_exc = exc

        return web.Response(
            status=502,
            text=f"Git credential service unreachable: {last_exc}",
            headers={"Cache-Control": "no-store"},
        )

    return handle_cred_request, (session if owns_session else None)


def _parse_url_replacements() -> list[tuple[bytes, bytes]]:
    raw = os.environ.get("BRANCHBOX_URL_REPLACEMENTS", "").strip()
    if not raw:
        return []
    try:
        mapping = json.loads(raw)
    except ValueError:
        return []
    if not isinstance(mapping, dict):
        return []
    pairs = [
        (str(k).encode("utf-8"), str(v).encode("utf-8"))
        for k, v in mapping.items()
        if isinstance(k, str) and isinstance(v, str) and k and k != v
    ]
    pairs.sort(key=lambda item: len(item[0]), reverse=True)
    return pairs


URL_REPLACEMENTS: list[tuple[bytes, bytes]] = _parse_url_replacements()


def apply_url_replacements(body: bytes, content_type: str) -> bytes:
    if not URL_REPLACEMENTS or b"branchbox.invalid" not in body:
        return body
    ct = content_type.lower()
    if ct and not any(tok in ct for tok in ("html", "javascript", "ecmascript", "json", "text/")):
        return body
    updated = body
    for src, dst in URL_REPLACEMENTS:
        if src in updated:
            updated = updated.replace(src, dst)
    return updated


def parse_port_mappings() -> list[tuple[int, str, int]]:
    mappings: list[tuple[int, str, int]] = [(LISTEN_PORT, UPSTREAM_HOST, UPSTREAM_PORT)]
    seen_listen = {LISTEN_PORT}

    sec_listen = _env_int("SECONDARY_LISTEN_PORT", 8082)
    sec_upstream = _env_int("SECONDARY_UPSTREAM_PORT", 0)
    if sec_upstream > 0 and sec_listen not in seen_listen:
        mappings.append((sec_listen, UPSTREAM_HOST, sec_upstream))
        seen_listen.add(sec_listen)

    extra_raw = os.environ.get("EXTRA_PORT_MAPPINGS", "").strip()
    if extra_raw:
        for item in extra_raw.split(","):
            item = item.strip()
            if ":" not in item:
                continue
            parts = [p.strip() for p in item.split(":")]
            target_host = UPSTREAM_HOST
            if len(parts) == 2:
                left, right = parts
            elif len(parts) == 3:
                left, target_host, right = parts
                if not target_host:
                    target_host = UPSTREAM_HOST
            else:
                continue
            try:
                lp = int(left)
                up = int(right)
            except ValueError:
                continue
            if lp > 0 and up > 0 and lp not in seen_listen:
                mappings.append((lp, target_host, up))
                seen_listen.add(lp)

    return mappings


def sanitize_csp(value: str) -> str:
    cleaned = FRAME_ANCESTORS_RE.sub("", value).strip().strip(";").strip()
    if cleaned:
        return f"{cleaned}; {ALLOWED_FRAME_ANCESTORS}"
    return ALLOWED_FRAME_ANCESTORS


def is_static_noise(path: str, status_code: int, correlation_id: str | None) -> bool:
    if correlation_id or status_code >= 400:
        return False
    if path == "/favicon.ico" or any(path.startswith(prefix) for prefix in STATIC_PREFIXES):
        return True
    suffix = PurePosixPath(path).suffix.lower()
    return suffix in STATIC_EXTENSIONS


def should_capture_http(
    path: str,
    status_code: int,
    content_type: str,
    correlation_id: str | None,
) -> bool:
    if is_static_noise(path, status_code, correlation_id):
        return False
    if correlation_id or status_code >= 400:
        return True
    ct = content_type.lower()
    if not ct:
        return True
    return any(
        token in ct
        for token in (
            "application/json",
            "+json",
            "text/plain",
            "text/html",
            "application/xml",
            "text/xml",
            "text/csv",
        )
    )


def decode_payload(
    raw_bytes: bytes,
    content_type: str,
    max_bytes: int,
) -> tuple[Any, str | None, bool]:
    truncated = len(raw_bytes) > max_bytes
    sliced = raw_bytes[:max_bytes] if truncated else raw_bytes
    if not sliced:
        return None, None, truncated

    try:
        text = sliced.decode("utf-8")
    except UnicodeDecodeError:
        return None, f"<binary {len(raw_bytes)} bytes>", True

    ct = content_type.lower()
    stripped = text.lstrip()
    looks_json = (
        "json" in ct
        or (not truncated and (stripped.startswith("{") or stripped.startswith("[")))
    )
    if looks_json and not truncated:
        try:
            return json.loads(text), None, False
        except (ValueError, TypeError):
            pass

    return None, text, truncated


def extract_ws_topic(parsed_json: Any, fallback_path: str) -> str:
    if isinstance(parsed_json, dict):
        for key in ("topic", "event", "type", "channel", "name"):
            val = parsed_json.get(key)
            if isinstance(val, str) and val.strip():
                return val.strip()[:128]
    return fallback_path or "/"


def try_decode_mqtt_publish(data: bytes) -> tuple[str | None, bytes | None]:
    """Decode MQTT 3.1.1/5.0 PUBLISH packet bytes if valid, else (None, None)."""
    if len(data) < 4:
        return None, None
    packet_type = data[0] & 0xF0
    if packet_type != 0x30:
        return None, None

    idx = 1
    multiplier = 1
    rem_len = 0
    while idx < len(data) and idx <= 4:
        encoded = data[idx]
        idx += 1
        rem_len += (encoded & 0x7F) * multiplier
        multiplier *= 128
        if (encoded & 0x80) == 0:
            break
    else:
        return None, None

    if idx + 2 > len(data):
        return None, None
    topic_len = (data[idx] << 8) | data[idx + 1]
    idx += 2
    if topic_len <= 0 or idx + topic_len > len(data):
        return None, None

    try:
        topic = data[idx : idx + topic_len].decode("utf-8")
    except UnicodeDecodeError:
        return None, None
    idx += topic_len

    qos = (data[0] >> 1) & 0x03
    if qos > 0:
        if idx + 2 > len(data):
            return None, None
        idx += 2

    payload = data[idx:]
    return topic, payload


class TapState:
    def __init__(self) -> None:
        self.redis: Redis | None = (
            None
            if (DISABLE_CAPTURE or not REDIS_URL)
            else Redis.from_url(REDIS_URL, decode_responses=True)
        )
        self.http_client: ClientSession = ClientSession(
            auto_decompress=True,
            timeout=ClientTimeout(total=60, connect=10),
        )
        self.probe_client: ClientSession = ClientSession(
            auto_decompress=True,
            timeout=ClientTimeout(total=3.0, connect=1.0),
        )
        self.stream_key = f"branchbox:tap:{SESSION_ID}:{BRANCH_SLUG}"
        self.activity_key = f"branchbox:activity:{SESSION_ID}"
        self.upstream_port_key = f"branchbox:upstream_port:{INSTANCE_ID}" if INSTANCE_ID else ""
        self.primary_upstream_port: int = UPSTREAM_PORT
        self._last_upstream_sync: float = 0.0
        self._port_watch_task: asyncio.Task[None] | None = None
        self._batch_task: asyncio.Task[None] | None = None
        self.event_queue: asyncio.Queue[dict[str, Any]] = asyncio.Queue(maxsize=EVENT_QUEUE_MAX)
        self.events_emitted = 0
        self.events_dropped = 0
        self.pending_tasks: set[asyncio.Task[None]] = set()
        self.ws_last_emit: dict[str, float] = {}
        self.last_activity_report: float = 0.0

    def start_port_watcher(self) -> None:
        if self._port_watch_task is None or self._port_watch_task.done():
            self._port_watch_task = asyncio.create_task(self._watch_upstream_port())

    def start_event_batcher(self) -> None:
        if DISABLE_CAPTURE or self.redis is None:
            return
        if self._batch_task is None or self._batch_task.done():
            self._batch_task = asyncio.create_task(self._event_batcher())

    async def _watch_upstream_port(self) -> None:
        deadline = time.monotonic() + 180.0
        while True:
            try:
                await self.refresh_primary_upstream_port(force=True, probe_fallback=False)
                await asyncio.sleep(1.0 if time.monotonic() < deadline else 5.0)
            except asyncio.CancelledError:
                raise
            except Exception:
                await asyncio.sleep(2.0)

    async def refresh_primary_upstream_port(
        self,
        *,
        force: bool = False,
        probe_fallback: bool = True,
    ) -> int:
        now = time.monotonic()
        if not force and (now - self._last_upstream_sync) < 0.8:
            return self.primary_upstream_port
        self._last_upstream_sync = now

        if self.upstream_port_key and self.redis is not None:
            try:
                raw = await self.redis.get(self.upstream_port_key)
                if raw and str(raw).strip().isdigit():
                    port_val = int(str(raw).strip())
                    if 1 <= port_val <= 65535:
                        self.primary_upstream_port = port_val
                        return self.primary_upstream_port
            except Exception as exc:
                logger.debug("Could not read upstream port from Redis: %s", exc)

        if probe_fallback:
            candidates = [self.primary_upstream_port] + [
                p for p in AUTO_PROBE_PORTS if p != self.primary_upstream_port
            ]

            async def _can_connect(port: int) -> bool:
                try:
                    conn = asyncio.open_connection(UPSTREAM_HOST, port)
                    _reader, writer = await asyncio.wait_for(conn, timeout=0.35)
                    writer.close()
                    try:
                        await writer.wait_closed()
                    except Exception as close_exc:
                        logger.debug("Probe socket close error on port %s: %s", port, close_exc)
                    return True
                except Exception as conn_exc:
                    logger.debug("Probe connect to %s:%s failed: %s", UPSTREAM_HOST, port, conn_exc)
                    return False

            results = await asyncio.gather(*(_can_connect(p) for p in candidates))
            for port, ok in zip(candidates, results, strict=True):
                if ok:
                    self.primary_upstream_port = port
                    if self.upstream_port_key and self.redis is not None:
                        try:
                            await self.redis.set(self.upstream_port_key, str(port), ex=7200)
                        except Exception as redis_exc:
                            logger.debug("Could not cache probed port %s in Redis: %s", port, redis_exc)
                    break

        return self.primary_upstream_port

    async def close(self) -> None:
        if self._port_watch_task and not self._port_watch_task.done():
            self._port_watch_task.cancel()
            await asyncio.gather(self._port_watch_task, return_exceptions=True)
        if self._batch_task and not self._batch_task.done():
            self._batch_task.cancel()
            await asyncio.gather(self._batch_task, return_exceptions=True)
        remaining: list[dict[str, Any]] = []
        while not self.event_queue.empty():
            remaining.append(self.event_queue.get_nowait())
        if remaining:
            await self._flush_batch(remaining)
        if self.pending_tasks:
            await asyncio.gather(*list(self.pending_tasks), return_exceptions=True)
        await self.http_client.close()
        await self.probe_client.close()
        if self.redis is not None:
            await self.redis.aclose()

    def touch_activity_async(self) -> None:
        if DISABLE_CAPTURE or self.redis is None or SESSION_ID == "unknown":
            return
        now = time.monotonic()
        if (now - self.last_activity_report) < ACTIVITY_HEARTBEAT_SECONDS:
            return
        if len(self.pending_tasks) >= 256:
            return
        self.last_activity_report = now
        task = asyncio.create_task(self._push_activity_heartbeat())
        self.pending_tasks.add(task)
        task.add_done_callback(self.pending_tasks.discard)

    async def _push_activity_heartbeat(self) -> None:
        if self.redis is None:
            return
        try:
            await self.redis.set(
                self.activity_key,
                datetime.now(UTC).isoformat(),
                ex=7200,
            )
        except Exception as exc:
            logger.debug("Could not push activity heartbeat to Redis: %s", exc)

    def emit_event_async(self, event: dict[str, Any]) -> None:
        if DISABLE_CAPTURE or self.redis is None:
            return
        try:
            self.event_queue.put_nowait(event)
            self.events_emitted += 1
        except asyncio.QueueFull:
            self.events_dropped += 1
            if self.events_dropped == 1 or self.events_dropped % 100 == 0:
                logger.warning(
                    "Tap event queue full; dropped=%d emitted=%d",
                    self.events_dropped,
                    self.events_emitted,
                )

    async def _event_batcher(self) -> None:
        loop = asyncio.get_running_loop()
        while True:
            try:
                first = await self.event_queue.get()
                batch = [first]
                deadline = loop.time() + EVENT_BATCH_WINDOW_SECONDS
                while len(batch) < EVENT_BATCH_MAX:
                    remaining = deadline - loop.time()
                    if remaining <= 0:
                        break
                    try:
                        batch.append(await asyncio.wait_for(self.event_queue.get(), timeout=remaining))
                    except TimeoutError:
                        break
                await self._flush_batch(batch)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.debug("Tap event batch failed: %s", exc)

    async def _flush_batch(self, batch: list[dict[str, Any]]) -> None:
        if not batch or self.redis is None:
            return
        try:
            async with self.redis.pipeline(transaction=False) as pipe:
                for event in batch:
                    raw = json.dumps(event, separators=(",", ":"), default=str)
                    pipe.xadd(
                        self.stream_key,
                        {"event": raw},
                        maxlen=STREAM_MAXLEN,
                        approximate=True,
                    )
                await pipe.execute()
        except Exception as exc:
            logger.debug("Could not append tap event batch to Redis stream: %s", exc)

    async def _push_to_redis(self, event: dict[str, Any]) -> None:
        await self._flush_batch([event])

    def allow_ws_tap(self, topic: str) -> bool:
        now = time.monotonic()
        last = self.ws_last_emit.get(topic, 0.0)
        if now - last < WS_THROTTLE_SECONDS:
            return False
        self.ws_last_emit[topic] = now
        if len(self.ws_last_emit) > 512:
            oldest_key = min(self.ws_last_emit, key=self.ws_last_emit.get)  # type: ignore[arg-type]
            self.ws_last_emit.pop(oldest_key, None)
        return True


def build_event(
    *,
    channel: str,
    method: str,
    path: str,
    topic: str | None = None,
    status_code: int | None = None,
    latency_ms: float = 0.0,
    correlation_id: str | None = None,
    content_type: str | None = None,
    payload_json: Any = None,
    payload_text: str | None = None,
    truncated: bool = False,
) -> dict[str, Any]:
    return {
        "event_id": secrets.token_hex(6),
        "session_id": SESSION_ID,
        "branch_slug": BRANCH_SLUG,
        "branch_name": BRANCH_NAME,
        "channel": channel,
        "method": method,
        "path": str(_redact_capture(path)),
        "topic": topic,
        "status_code": status_code,
        "latency_ms": latency_ms,
        "correlation_id": correlation_id,
        "content_type": content_type,
        "payload_json": _redact_capture(payload_json),
        "payload_text": str(_redact_capture(payload_text)) if payload_text is not None else None,
        "truncated": truncated,
        "timestamp": datetime.now(UTC).isoformat(),
    }


def make_proxy_handler(
    state: TapState,
    default_upstream_port: int,
    *,
    upstream_host: str | None = None,
    is_primary: bool = False,
):
    force_localhost_host = False

    def _current_port() -> int:
        return state.primary_upstream_port if is_primary else default_upstream_port

    def _current_host() -> str:
        return upstream_host if upstream_host is not None else UPSTREAM_HOST

    def _rewrite_host_header(headers: dict[str, str], value: str) -> None:
        for existing in list(headers):
            if existing.lower() == "host":
                del headers[existing]
        headers["Host"] = value

    async def handle_ws(request: web.Request) -> web.StreamResponse:
        raw_proto = request.headers.get("Sec-WebSocket-Protocol", "")
        protocols = [p.strip() for p in raw_proto.split(",") if p.strip()]

        fwd_headers: dict[str, str] = {}
        for k, v in request.headers.items():
            kl = k.lower()
            if kl in HOP_BY_HOP_REQUEST_HEADERS or kl.startswith("sec-websocket-"):
                continue
            fwd_headers[k] = v

        upstream_ws = None
        last_exc: Exception | None = None
        port_refreshed = False
        for _attempt in range(2 if is_primary else 1):
            port = _current_port()
            ws_url = f"ws://{_current_host()}:{port}{request.raw_path}"
            if force_localhost_host:
                _rewrite_host_header(fwd_headers, f"localhost:{port}")
            try:
                upstream_ws = await state.http_client.ws_connect(
                    ws_url,
                    protocols=protocols,
                    headers=fwd_headers,
                    heartbeat=20.0,
                )
                break
            except Exception as exc:
                last_exc = exc
                if is_primary and not port_refreshed:
                    port_refreshed = True
                    await state.refresh_primary_upstream_port(force=True, probe_fallback=True)
                    continue
                break
        if upstream_ws is None:
            return web.Response(status=502, text=f"Upstream WebSocket failed: {last_exc}")

        selected_protocols = [upstream_ws.protocol] if upstream_ws.protocol else ()
        client_ws = web.WebSocketResponse(protocols=selected_protocols, heartbeat=20.0)
        await client_ws.prepare(request)

        req_path = request.path or "/"
        state.touch_activity_async()

        async def client_to_upstream() -> None:
            async for msg in client_ws:
                if msg.type == WSMsgType.TEXT:
                    state.touch_activity_async()
                    await upstream_ws.send_str(msg.data)
                elif msg.type == WSMsgType.BINARY:
                    state.touch_activity_async()
                    await upstream_ws.send_bytes(msg.data)
                elif msg.type == WSMsgType.CLOSE:
                    await upstream_ws.close(code=upstream_ws.close_code or 1000)
                    break

        async def upstream_to_client() -> None:
            async for msg in upstream_ws:
                if msg.type == WSMsgType.TEXT:
                    state.touch_activity_async()
                    await client_ws.send_str(msg.data)
                    raw_b = msg.data.encode("utf-8", errors="replace")
                    payload_json, payload_text, truncated = decode_payload(
                        raw_b, "application/json", MAX_CAPTURE_BYTES
                    )
                    topic = extract_ws_topic(payload_json, req_path)
                    if state.allow_ws_tap(topic):
                        state.emit_event_async(
                            build_event(
                                channel="ws_frame",
                                method="WS",
                                path=req_path,
                                topic=topic,
                                latency_ms=0.0,
                                content_type="application/json" if payload_json is not None else "text/plain",
                                payload_json=payload_json,
                                payload_text=payload_text,
                                truncated=truncated,
                            )
                        )
                elif msg.type == WSMsgType.BINARY:
                    await client_ws.send_bytes(msg.data)
                    mqtt_topic, mqtt_payload = try_decode_mqtt_publish(msg.data)
                    if mqtt_topic is not None and mqtt_payload is not None:
                        payload_json, payload_text, truncated = decode_payload(
                            mqtt_payload, "application/json", MAX_CAPTURE_BYTES
                        )
                        if state.allow_ws_tap(mqtt_topic):
                            state.emit_event_async(
                                build_event(
                                    channel="ws_frame",
                                    method="MQTT",
                                    path=req_path,
                                    topic=mqtt_topic,
                                    latency_ms=0.0,
                                    content_type="application/json" if payload_json is not None else "text/plain",
                                    payload_json=payload_json,
                                    payload_text=payload_text,
                                    truncated=truncated,
                                )
                            )
                elif msg.type == WSMsgType.CLOSE:
                    await client_ws.close(code=upstream_ws.close_code or 1000)
                    break

        t_c2u = asyncio.create_task(client_to_upstream())
        t_u2c = asyncio.create_task(upstream_to_client())
        try:
            _, pending = await asyncio.wait(
                {t_c2u, t_u2c},
                return_when=asyncio.FIRST_COMPLETED,
            )
            for t in pending:
                t.cancel()
            await asyncio.gather(*pending, return_exceptions=True)
        finally:
            if not upstream_ws.closed:
                await upstream_ws.close()
            if not client_ws.closed:
                await client_ws.close()

        return client_ws

    async def handle_request(request: web.Request) -> web.StreamResponse:
        nonlocal force_localhost_host
        if request.headers.get("Upgrade", "").lower() == "websocket":
            return await handle_ws(request)

        correlation_id = request.headers.get("X-BranchBox-Correlation-Id")
        is_probe = request.headers.get("X-BranchBox-Probe") == "1"
        if not is_probe:
            state.touch_activity_async()

        fwd_headers: dict[str, str] = {}
        for k, v in request.headers.items():
            if k.lower() in HOP_BY_HOP_REQUEST_HEADERS:
                continue
            fwd_headers[k] = v

        # Preserve edge-provided forwarding metadata and fill in missing values so
        # apps behind the tap see the public scheme/host and client address.
        public_scheme = os.environ.get("PUBLIC_SCHEME", "http")
        fwd_headers["X-Forwarded-Proto"] = (
            request.headers.get("X-Forwarded-Proto") or public_scheme
        )
        fwd_headers["X-Forwarded-Host"] = (
            request.headers.get("X-Forwarded-Host") or request.headers.get("Host", "")
        )
        peer_ip = request.remote or ""
        prior_forwarded = request.headers.get("X-Forwarded-For", "")
        if peer_ip:
            fwd_headers["X-Forwarded-For"] = (
                f"{prior_forwarded}, {peer_ip}" if prior_forwarded else peer_ip
            )

        req_body = await request.read()

        t0 = time.perf_counter()
        last_exc: Exception | None = None
        port_refreshed = False
        for _attempt in range(3):
            target_port = _current_port()
            target_url = f"http://{_current_host()}:{target_port}{request.raw_path}"
            if force_localhost_host:
                _rewrite_host_header(fwd_headers, f"localhost:{target_port}")
            try:
                client = state.probe_client if is_probe else state.http_client
                async with client.request(
                    method=request.method,
                    url=target_url,
                    headers=fwd_headers,
                    data=req_body if req_body else None,
                    allow_redirects=False,
                ) as upstream_resp:
                    out_headers: CIMultiDict[str] = CIMultiDict()
                    for k, v in upstream_resp.headers.items():
                        kl = k.lower()
                        if PRESERVE_APP_HEADERS:
                            if kl in HOP_BY_HOP_RESPONSE_HEADERS and kl != "x-frame-options":
                                continue
                            out_headers.add(k, v)
                            continue
                        if kl in HOP_BY_HOP_RESPONSE_HEADERS:
                            continue
                        if kl in ("content-security-policy", "content-security-policy-report-only"):
                            out_headers.add(k, sanitize_csp(v))
                            continue
                        out_headers.add(k, v)

                    if not PRESERVE_APP_HEADERS and "content-security-policy" not in {k.lower() for k in out_headers.keys()}:
                        out_headers.add("Content-Security-Policy", ALLOWED_FRAME_ANCESTORS)

                    resp_ct = upstream_resp.headers.get("Content-Type", "")
                    if "text/event-stream" in resp_ct.lower():
                        stream_resp = web.StreamResponse(
                            status=upstream_resp.status,
                            headers=out_headers,
                        )
                        await stream_resp.prepare(request)
                        captured = bytearray()
                        async for chunk in upstream_resp.content.iter_any():
                            await stream_resp.write(chunk)
                            if len(captured) < MAX_CAPTURE_BYTES:
                                need = MAX_CAPTURE_BYTES - len(captured)
                                captured.extend(chunk[:need])
                        await stream_resp.write_eof()
                        latency_ms = round((time.perf_counter() - t0) * 1000.0, 2)
                        if not is_probe:
                            payload_json, payload_text, truncated = decode_payload(
                                bytes(captured), resp_ct, MAX_CAPTURE_BYTES
                            )
                            state.emit_event_async(
                                build_event(
                                    channel="http",
                                    method=request.method,
                                    path=request.path_qs or "/",
                                    status_code=upstream_resp.status,
                                    latency_ms=latency_ms,
                                    correlation_id=correlation_id,
                                    content_type=resp_ct or None,
                                    payload_json=payload_json,
                                    payload_text=payload_text,
                                    truncated=truncated,
                                )
                            )
                        return stream_resp

                    raw_resp_body = apply_url_replacements(await upstream_resp.read(), resp_ct)
                    if (
                        upstream_resp.status == 403
                        and not force_localhost_host
                        and b"Blocked request. This host" in raw_resp_body
                    ):
                        force_localhost_host = True
                        continue
                    latency_ms = round((time.perf_counter() - t0) * 1000.0, 2)

                    if not is_probe and should_capture_http(
                        request.path or "/",
                        upstream_resp.status,
                        resp_ct,
                        correlation_id,
                    ):
                        payload_json, payload_text, truncated = decode_payload(
                            raw_resp_body, resp_ct, MAX_CAPTURE_BYTES
                        )
                        state.emit_event_async(
                            build_event(
                                channel="http",
                                method=request.method,
                                path=request.path_qs or "/",
                                status_code=upstream_resp.status,
                                latency_ms=latency_ms,
                                correlation_id=correlation_id,
                                content_type=resp_ct or None,
                                payload_json=payload_json,
                                payload_text=payload_text,
                                truncated=truncated,
                            )
                        )

                    return web.Response(
                        status=upstream_resp.status,
                        headers=out_headers,
                        body=raw_resp_body,
                    )
            except Exception as exc:
                last_exc = exc
                if is_primary and not port_refreshed:
                    port_refreshed = True
                    await state.refresh_primary_upstream_port(force=True, probe_fallback=True)
                    continue
                break

        latency_ms = round((time.perf_counter() - t0) * 1000.0, 2)
        if not is_probe:
            state.emit_event_async(
                build_event(
                    channel="http",
                    method=request.method,
                    path=request.path_qs or "/",
                    status_code=502,
                    latency_ms=latency_ms,
                    correlation_id=correlation_id,
                    content_type="text/plain",
                    payload_text=f"Upstream proxy error: {last_exc}",
                )
            )
        return web.Response(status=502, text=f"Upstream proxy error: {last_exc}")

    return handle_request


async def main() -> None:
    state = TapState()
    state.start_port_watcher()
    state.start_event_batcher()
    mappings = parse_port_mappings()
    runners: list[web.AppRunner] = []
    extra_servers: list[asyncio.Server] = []
    extra_sessions: list[ClientSession] = []

    for listen_port, upstream_host, upstream_port in mappings:
        app = web.Application(client_max_size=16 * 1024 * 1024)
        app.router.add_route(
            "*",
            "/{tail:.*}",
            make_proxy_handler(
                state,
                upstream_port,
                upstream_host=upstream_host,
                is_primary=(listen_port == LISTEN_PORT),
            ),
        )
        runner = web.AppRunner(app, access_log=None)
        await runner.setup()
        site = web.TCPSite(runner, host="0.0.0.0", port=listen_port)
        await site.start()
        runners.append(runner)
        print(
            f"[tap-sidecar] listening 0.0.0.0:{listen_port} -> {upstream_host}:{upstream_port} "
            f"(session={SESSION_ID}, slug={BRANCH_SLUG})",
            flush=True,
        )

    egress_target = parse_upstream_host_port(WORKSPACE_EGRESS_UPSTREAM)
    if egress_target is not None:
        up_host, up_port = egress_target
        egress_srv = await asyncio.start_server(
            make_egress_tcp_handler(
                up_host,
                up_port,
                fallback_host=WORKSPACE_EGRESS_FALLBACK_HOST,
            ),
            host="0.0.0.0",
            port=TAP_EGRESS_LISTEN_PORT,
        )
        extra_servers.append(egress_srv)
        print(
            f"[tap-sidecar] workspace egress relay 0.0.0.0:{TAP_EGRESS_LISTEN_PORT} -> "
            f"{up_host}:{up_port} (fallback={WORKSPACE_EGRESS_FALLBACK_HOST or 'none'})",
            flush=True,
        )

    if WORKSPACE_CRED_UPSTREAM:
        cred_handler, owned_sess = make_cred_bridge_handler(
            WORKSPACE_CRED_UPSTREAM,
            fallback_url=WORKSPACE_CRED_FALLBACK_URL,
        )
        if owned_sess is not None:
            extra_sessions.append(owned_sess)
        cred_app = web.Application(client_max_size=65536)
        cred_app.router.add_route("*", "/{tail:.*}", cred_handler)
        cred_runner = web.AppRunner(cred_app, access_log=None)
        await cred_runner.setup()
        cred_site = web.TCPSite(cred_runner, host="0.0.0.0", port=TAP_CRED_LISTEN_PORT)
        await cred_site.start()
        runners.append(cred_runner)
        print(
            f"[tap-sidecar] git credential bridge 0.0.0.0:{TAP_CRED_LISTEN_PORT} -> "
            f"{WORKSPACE_CRED_UPSTREAM}",
            flush=True,
        )

    stop_event = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, stop_event.set)
        except NotImplementedError:
            pass

    try:
        await stop_event.wait()
    finally:
        for srv in extra_servers:
            srv.close()
            await srv.wait_closed()
        for runner in runners:
            await runner.cleanup()
        for sess in extra_sessions:
            await sess.close()
        await state.close()


if __name__ == "__main__":
    asyncio.run(main())
