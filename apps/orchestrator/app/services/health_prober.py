import asyncio
import json
import logging
import re
import shlex
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from pathlib import Path

import docker
import httpx
from docker.errors import NotFound
from redis.asyncio import Redis

from app.schemas import DetectedStack, ServiceHealth, ServiceSpec, SupervisorState

logger = logging.getLogger(__name__)

SUPERVISOR_LINE_RE = re.compile(
    r"^(?P<name>\S+)\s+(?P<state>STARTING|RUNNING|BACKOFF|STOPPING|EXITED|FATAL|STOPPED|UNKNOWN)\s*(?P<detail>.*)$"
)
PID_RE = re.compile(r"\bpid\s+(\d+)")
UPTIME_RE = re.compile(r"\buptime\s+(\S+)")

NON_HTTP_INFRA_PORTS = {1883, 3306, 9001, 5432, 6379, 27017}
CANDIDATE_WEB_PORT_RANK = (3000, 8000, 5000, 5173, 8080, 4000, 4173, 4200, 8501, 7860, 80)

LOOPBACK_ADDR_HEX_V4 = {"0100007F"}
LOOPBACK_ADDR_HEX_V6 = {
    "00000000000000000000000001000000",
    "00000000000000000000000000000001",
    "0000000000000000FFFF00000100007F",
}


class PolyglotStartupError(RuntimeError):
    """Raised when supervised services fail to start or pass health probes."""


@dataclass
class PortDiscoveryResult:
    reachable_ports: list[int] = field(default_factory=list)
    loopback_only_ports: list[int] = field(default_factory=list)
    selected_port: int | None = None
    exec_supported: bool = True


def upstream_port_redis_key(instance_id: str) -> str:
    return f"branchbox:upstream_port:{instance_id}"


async def check_tcp_port(host: str, port: int, timeout_seconds: float = 2.0) -> bool:
    """Return True if a TCP connection succeeds against host:port within timeout_seconds."""
    clean_host = (host or "").strip()
    if not clean_host or not (1 <= int(port) <= 65535):
        return False
    writer = None
    try:
        _, writer = await asyncio.wait_for(
            asyncio.open_connection(clean_host, int(port)),
            timeout=max(0.2, float(timeout_seconds)),
        )
        return True
    except (OSError, TimeoutError, ValueError):
        return False
    finally:
        if writer is not None:
            try:
                writer.close()
                await writer.wait_closed()
            except Exception:
                pass


def rank_candidate_ports(
    ports: set[int] | list[int],
    *,
    preferred_ports: list[int] | None = None,
) -> list[int]:
    """Order discovered listening ports with standard web framework ports prioritized."""
    filtered = sorted({int(p) for p in ports if 1 <= int(p) <= 65535 and int(p) not in NON_HTTP_INFRA_PORTS})
    ranked: list[int] = []
    seen: set[int] = set()

    for p in CANDIDATE_WEB_PORT_RANK:
        if p in filtered and p not in seen:
            ranked.append(p)
            seen.add(p)

    if preferred_ports:
        for p in preferred_ports:
            if p in filtered and p not in seen:
                ranked.append(p)
                seen.add(p)

    for p in filtered:
        if p not in seen:
            ranked.append(p)
            seen.add(p)

    return ranked


def parse_proc_net_tcp_output(
    raw_output: str,
    *,
    preferred_ports: list[int] | None = None,
) -> PortDiscoveryResult:
    """Parse `/proc/net/tcp` and `/proc/net/tcp6` `LISTEN` (state 0A) sockets."""
    all_listeners: dict[int, set[bool]] = {}  # port -> set of is_loopback flags

    for raw_line in raw_output.splitlines():
        cols = raw_line.strip().split()
        if len(cols) < 4 or ":" not in cols[1]:
            continue
        state_hex = cols[3].upper()
        if state_hex != "0A":
            continue
        addr_hex, _, port_hex = cols[1].rpartition(":")
        try:
            port = int(port_hex, 16)
        except ValueError:
            continue
        if port <= 0 or port > 65535 or port in NON_HTTP_INFRA_PORTS:
            continue

        addr_upper = addr_hex.upper()
        if len(addr_upper) == 8:
            # IPv4 in little-endian hex: loopback 127.0.0.0/8 ends in '7F'
            is_loopback = addr_upper in LOOPBACK_ADDR_HEX_V4 or addr_upper.endswith("7F")
        else:
            is_loopback = addr_upper in LOOPBACK_ADDR_HEX_V6
        all_listeners.setdefault(port, set()).add(is_loopback)

    reachable = [p for p, flags in all_listeners.items() if False in flags]
    loopback_only = sorted(p for p, flags in all_listeners.items() if False not in flags and True in flags)
    ranked_reachable = rank_candidate_ports(reachable, preferred_ports=preferred_ports)
    return PortDiscoveryResult(
        reachable_ports=ranked_reachable,
        loopback_only_ports=loopback_only,
        selected_port=ranked_reachable[0] if ranked_reachable else None,
        exec_supported=True,
    )


async def publish_discovered_upstream_port(
    redis_client: Redis | None,
    instance_id: str | None,
    port: int,
) -> None:
    if redis_client is None or not instance_id:
        return
    try:
        await redis_client.set(upstream_port_redis_key(instance_id), str(port), ex=7200)
    except Exception as exc:
        logger.debug("Could not cache discovered upstream port for %s: %s", instance_id, exc)


def start_loopback_forwarder(
    docker_client: docker.DockerClient,
    container_id: str,
    port: int,
) -> bool:
    """Spawn a non-blocking container-internal eth0 -> 127.0.0.1 forwarder for loopback-only dev servers."""
    if not (1 <= int(port) <= 65535):
        return False
    py_relay = (
        "import socket,sys,threading\n"
        f"port={int(port)}\n"
        "ip=next((x for x in socket.gethostbyname_ex(socket.gethostname())[2] if not x.startswith('127.')),'')\n"
        "if not ip: sys.exit(1)\n"
        "s=socket.socket(); s.setsockopt(socket.SOL_SOCKET,socket.SO_REUSEADDR,1); s.bind((ip,port)); s.listen(64)\n"
        "def pipe(a,b):\n"
        "  try:\n"
        "    while (d:=a.recv(8192)): b.sendall(d)\n"
        "  except Exception: pass\n"
        "  finally:\n"
        "    for x in (a,b):\n"
        "      try: x.close()\n"
        "      except Exception: pass\n"
        "while True:\n"
        "  c,_=s.accept()\n"
        "  try: u=socket.create_connection(('127.0.0.1',port),3)\n"
        "  except Exception: c.close(); continue\n"
        "  threading.Thread(target=pipe,args=(c,u),daemon=True).start()\n"
        "  threading.Thread(target=pipe,args=(u,c),daemon=True).start()\n"
    )
    shell_cmd = (
        f"IP=$(hostname -i 2>/dev/null | tr ' ' '\\n' | grep -v '^127\\.' | head -n1); "
        f"if command -v socat >/dev/null 2>&1 && [ -n \"$IP\" ]; then "
        f"nohup socat TCP-LISTEN:{int(port)},bind=$IP,reuseaddr,fork TCP:127.0.0.1:{int(port)} >/dev/null 2>&1 & exit 0; "
        f"elif command -v python3 >/dev/null 2>&1; then "
        f"nohup python3 -c {shlex.quote(py_relay)} >/dev/null 2>&1 & exit 0; fi; exit 1"
    )
    try:
        container = docker_client.containers.get(container_id)
        res = container.exec_run(["sh", "-c", shell_cmd], detach=False, demux=False)
        return int(getattr(res, "exit_code", 1) or 0) == 0
    except Exception:
        return False


def discover_listening_ports_in_container(
    docker_client: docker.DockerClient,
    container_id: str,
    *,
    preferred_ports: list[int] | None = None,
) -> PortDiscoveryResult:
    """Read `/proc/net/tcp` and `/proc/net/tcp6` inside a running container without injecting tools."""
    def _probe() -> PortDiscoveryResult:
        try:
            c = docker_client.containers.get(container_id)
        except NotFound:
            return PortDiscoveryResult(exec_supported=False)

        for cmd in (
            ["/bin/sh", "-c", "cat /proc/net/tcp /proc/net/tcp6 2>/dev/null"],
            ["cat", "/proc/net/tcp", "/proc/net/tcp6"],
        ):
            try:
                res = c.exec_run(cmd, demux=False)
                out = (res.output or b"").decode("utf-8", errors="replace")
                if "local_address" in out or ":0" in out:
                    return parse_proc_net_tcp_output(out, preferred_ports=preferred_ports)
                if res.exit_code == 0 and out.strip():
                    return parse_proc_net_tcp_output(out, preferred_ports=preferred_ports)
            except Exception as exc:
                logger.debug("Container port probe command %s failed: %s", cmd[0], exc)
                continue
        return PortDiscoveryResult(exec_supported=False)

    return _probe()


def parse_supervisorctl_status(
    output: str,
    declared_services: list[ServiceSpec],
) -> list[ServiceHealth]:
    parsed_by_name: dict[str, ServiceHealth] = {}
    ports_by_name = {svc.name: svc.port for svc in declared_services}
    primary_by_name = {svc.name: svc.is_primary_web for svc in declared_services}

    for raw_line in output.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        match = SUPERVISOR_LINE_RE.match(line)
        if not match:
            continue
        name = match.group("name")
        state: SupervisorState = match.group("state")  # type: ignore[assignment]
        detail = match.group("detail").strip()

        pid_match = PID_RE.search(detail)
        uptime_match = UPTIME_RE.search(detail)
        pid = int(pid_match.group(1)) if pid_match else None
        uptime = uptime_match.group(1).rstrip(",") if uptime_match else None

        parsed_by_name[name] = ServiceHealth(
            name=name,
            state=state,
            pid=pid,
            uptime=uptime,
            port=ports_by_name.get(name),
            is_primary_web=primary_by_name.get(name, False),
            detail=detail or None,
        )

    ordered: list[ServiceHealth] = []
    for svc in declared_services:
        if svc.name in parsed_by_name:
            ordered.append(parsed_by_name[svc.name])
        else:
            ordered.append(
                ServiceHealth(
                    name=svc.name,
                    state="UNKNOWN",
                    port=svc.port,
                    is_primary_web=svc.is_primary_web,
                )
            )
    return ordered


async def probe_http_via_traefik(
    client: httpx.AsyncClient,
    traefik_api_url: str,
    traefik_proxy_url: str,
    router_name: str,
    host_header: str,
    *,
    path: str = "/",
    expected_status: set[int] | None = None,
    tcp_only: bool = False,
    provider: str = "docker",
) -> tuple[bool, bool, int | None, str | None]:
    """Verify Traefik router registration and an accepted HTTP response.

    ``expected_status`` narrows acceptance to explicit codes; when omitted any
    response below 500 (except WebSocket upgrade 426) counts as healthy.
    """
    router_registered = False
    try:
        tr_resp = await client.get(f"{traefik_api_url.rstrip('/')}/api/http/routers/{router_name}@{provider}")
        router_registered = tr_resp.status_code == 200
    except httpx.HTTPError:
        router_registered = False

    if not router_registered:
        return False, False, None, f"Traefik router {router_name}@{provider} not yet registered"

    if tcp_only:
        return True, True, None, None

    try:
        resp = await client.get(
            f"{traefik_proxy_url.rstrip('/')}{path if path.startswith('/') else '/' + path}",
            headers={"Host": host_header, "X-BranchBox-Probe": "1"},
        )
        if expected_status:
            ok = resp.status_code in expected_status
        else:
            ok = resp.status_code < 500 and resp.status_code != 426
        return True, ok, resp.status_code, None
    except httpx.HTTPError as exc:
        return True, False, None, str(exc)


async def inspect_polyglot_health(
    docker_client: docker.DockerClient,
    container_id: str,
    stack: DetectedStack,
    http_client: httpx.AsyncClient,
    *,
    traefik_api_url: str,
    traefik_proxy_url: str,
    router_name: str,
    host_header: str,
    redis_client: Redis | None = None,
    instance_id: str | None = None,
    verified_web_port: int | None = None,
) -> tuple[str, list[ServiceHealth], bool, int | None, list[int]]:
    ports_to_check = sorted({svc.port for svc in stack.services if svc.port is not None})
    broker_ports = sorted({svc.port for svc in stack.services if svc.port is not None and svc.kind == "broker"})
    ports_json = json.dumps(ports_to_check)
    broker_ports_json = json.dumps(broker_ports)

    def _exec_supervisor_and_ports() -> tuple[str, str, str, dict[int, bool], str]:
        try:
            c = docker_client.containers.get(container_id)
            c.reload()
        except NotFound as exc:
            raise PolyglotStartupError("Sandbox container disappeared while probing health.") from exc

        if c.status in ("exited", "dead", "removing"):
            tail = c.logs(tail=30).decode("utf-8", errors="replace").strip()
            return str(c.status), tail, "", {}, ""

        probe_py = (
            "import json,socket\n"
            f"ports={ports_json}\n"
            f"broker_ports=set({broker_ports_json})\n"
            "data=''\n"
            "listen=set()\n"
            "for f in ('/proc/net/tcp','/proc/net/tcp6'):\n"
            " try:\n"
            "  txt=open(f).read()\n"
            "  data += txt + '\\n'\n"
            "  for ln in txt.splitlines()[1:]:\n"
            "   parts=ln.split()\n"
            "   if len(parts)>=4 and parts[3]=='0A' and ':' in parts[1]:\n"
            "    listen.add(int(parts[1].rsplit(':',1)[1],16))\n"
            " except Exception: pass\n"
            "res={}\n"
            "for p in ports:\n"
            " if p in broker_ports and data:\n"
            "  res[p]=(p in listen)\n"
            "  continue\n"
            " s=socket.socket()\n"
            " s.settimeout(0.8)\n"
            " try:\n  res[p]=(s.connect_ex(('127.0.0.1',p))==0)\n except Exception:\n  res[p]=False\n"
            " finally:\n  s.close()\n"
            "print('__BB_PORTS__' + json.dumps(res))\n"
            "print('__BB_PROCNET__' + json.dumps(data))\n"
        )
        cmd = [
            "/bin/bash",
            "-c",
            f"supervisorctl -c /etc/supervisor/conf.d/branchbox.conf status; python3 -c {shlex.quote(probe_py)}",
        ]
        exec_res = c.exec_run(cmd, demux=False)
        raw_out = (exec_res.output or b"").decode("utf-8", errors="replace")

        sup_lines: list[str] = []
        port_map: dict[int, bool] = {}
        proc_net_raw = ""
        for line in raw_out.splitlines():
            if line.startswith("__BB_PORTS__"):
                try:
                    decoded = json.loads(line.removeprefix("__BB_PORTS__"))
                    port_map = {int(k): bool(v) for k, v in decoded.items()}
                except Exception:
                    port_map = {}
            elif line.startswith("__BB_PROCNET__"):
                try:
                    proc_net_raw = json.loads(line.removeprefix("__BB_PROCNET__"))
                except Exception:
                    proc_net_raw = ""
            else:
                sup_lines.append(line)
        return str(c.status), "", "\n".join(sup_lines), port_map, proc_net_raw

    c_status, tail_logs, sup_out, port_map, proc_net_raw = await asyncio.to_thread(
        _exec_supervisor_and_ports
    )
    if c_status in ("exited", "dead", "removing"):
        snippet = f" Last logs: {tail_logs[-400:]}" if tail_logs else ""
        raise PolyglotStartupError(f"Sandbox container exited prematurely ({c_status}).{snippet}")

    preferred = [stack.primary_web_port] if stack.primary_web_port else []
    discovery = (
        parse_proc_net_tcp_output(proc_net_raw, preferred_ports=preferred)
        if proc_net_raw
        else PortDiscoveryResult()
    )

    services_health = parse_supervisorctl_status(sup_out, stack.services)
    router_ready = False
    http_verified = False
    verified_port: int | None = None
    primary_blocker: str | None = None

    has_primary_web = any(s.is_primary_web for s in services_health)
    if has_primary_web:
        primary_svc = next(s for s in services_health if s.is_primary_web)
        declared_port = primary_svc.port
        non_primary_ports: set[int] = {
            int(p)
            for svc in stack.services
            if not svc.is_primary_web
            for p in ([svc.port] if svc.port else []) + list(svc.secondary_ports)
        }
        if stack.secondary_ws_port:
            non_primary_ports.add(int(stack.secondary_ws_port))
        if stack.mqtt_ws_port:
            non_primary_ports.add(int(stack.mqtt_ws_port))
        if declared_port:
            non_primary_ports.discard(int(declared_port))

        candidate_ports: list[int] = [
            p for p in discovery.reachable_ports if p not in non_primary_ports
        ]
        if declared_port and port_map.get(declared_port, False) and declared_port not in candidate_ports:
            candidate_ports.append(declared_port)

        if (
            verified_web_port is not None
            and verified_web_port in candidate_ports
            and primary_svc.state not in {"FATAL", "BACKOFF", "EXITED", "STOPPED"}
        ):
            # Primary web already passed HTTP readiness and its port remains open; avoid re-probing every tick.
            router_ready = True
            http_verified = True
            verified_port = verified_web_port
            primary_blocker = "ready"
        elif candidate_ports:
            # Prefer declared port first if it is listening & reachable, otherwise highest-ranked candidate
            ordered_try: list[int] = []
            if declared_port and declared_port in candidate_ports:
                ordered_try.append(declared_port)
            for p in candidate_ports:
                if p not in ordered_try:
                    ordered_try.append(p)

            for cand_port in ordered_try:
                await publish_discovered_upstream_port(redis_client, instance_id, cand_port)
                router_ready, http_verified, code, err = await probe_http_via_traefik(
                    http_client,
                    traefik_api_url,
                    traefik_proxy_url,
                    router_name,
                    host_header,
                    path=stack.healthcheck.path if stack.healthcheck else "/",
                    expected_status=(
                        set(stack.healthcheck.expected_status) if stack.healthcheck else None
                    ),
                    tcp_only=stack.healthcheck.tcp_only if stack.healthcheck else False,
                )
                if router_ready and (
                    http_verified
                    or (code in (401, 404) and cand_port in candidate_ports)
                ):
                    http_verified = True
                    verified_port = cand_port
                    primary_blocker = "ready"
                    break
                if not router_ready:
                    primary_blocker = "waiting on Traefik router"
                elif code is not None:
                    primary_blocker = f"HTTP {code}"
                elif err:
                    primary_blocker = err[:120]
        else:
            if discovery.loopback_only_ports:
                primary_blocker = f"loopback-only on 127.0.0.1:{discovery.loopback_only_ports[0]}"
            elif declared_port:
                primary_blocker = f"waiting on :{declared_port} listener"
            else:
                primary_blocker = "waiting on web listener"
    else:
        router_ready = True
        http_verified = True

    updated: list[ServiceHealth] = []
    for item in services_health:
        eff_port = verified_port if (item.is_primary_web and verified_port) else item.port
        is_open = True if (item.is_primary_web and verified_port) else (
            port_map.get(item.port) if item.port is not None else None
        )
        http_ok = http_verified if item.is_primary_web else None
        detail = item.detail
        if item.is_primary_web and primary_blocker:
            detail = primary_blocker
        elif not item.is_primary_web and item.port is not None and is_open is False and not detail:
            detail = f"waiting on :{item.port}"
        updated.append(
            item.model_copy(
                update={
                    "port": eff_port,
                    "port_open": is_open,
                    "http_ok": http_ok,
                    "detail": detail,
                }
            )
        )

    sup_low = sup_out.lower()
    sup_unavailable = (
        c_status == "running"
        and bool(updated)
        and all(item.state == "UNKNOWN" for item in updated)
        and (
            not sup_low.strip()
            or "no such file" in sup_low
            or "cannot open" in sup_low
            or "cant open" in sup_low
            or "could not find" in sup_low
            or "refused connection" in sup_low
            or "not found" in sup_low
        )
    )
    if sup_unavailable and router_ready and http_verified and verified_port is not None:
        updated = [
            (
                item.model_copy(
                    update={
                        "state": "RUNNING",
                        "port": verified_port,
                        "port_open": True,
                        "http_ok": True,
                        "detail": "supervisorctl unavailable; HTTP probe verified",
                    }
                )
                if item.is_primary_web
                else item
            )
            for item in updated
        ]

    return c_status, updated, router_ready, verified_port or discovery.selected_port, discovery.loopback_only_ports


def _extract_service_crash_snippet(docker_client: docker.DockerClient, container_id: str, svc_name: str) -> str:
    """Return the most recent error/log lines for a crashing supervised program."""
    try:
        container = docker_client.containers.get(container_id)
        raw_logs = container.logs(tail=80).decode("utf-8", errors="replace")
    except Exception:
        return ""
    tag = f"[{svc_name}]"
    tagged = [line.strip() for line in raw_logs.splitlines() if tag in line and line.strip()]
    lines = tagged[-4:] if tagged else [line.strip() for line in raw_logs.splitlines() if line.strip()][-4:]
    if not lines:
        return ""
    return " Last output: " + " | ".join(lines)[-320:]


async def wait_for_polyglot_ready(
    *,
    docker_client: docker.DockerClient,
    container_id: str,
    router_name: str,
    host_header: str,
    traefik_api_url: str,
    traefik_proxy_url: str,
    stack: DetectedStack,
    timeout_seconds: int,
    on_services_update: Callable[[list[ServiceHealth]], Awaitable[None]],
    log_cb: Callable[[str], Awaitable[None]],
    redis_client: Redis | None = None,
    instance_id: str | None = None,
) -> list[ServiceHealth]:
    deadline = time.monotonic() + timeout_seconds
    last_snapshot = ""
    latest_health: list[ServiceHealth] = []
    router_ready = False
    warned_loopback_ports: set[int] = set()
    discovered_port: int | None = None
    last_pids: dict[str, int] = {}
    crash_restarts: dict[str, int] = {}
    degraded_notes: dict[str, str] = {}
    primary_ready = False
    primary_ready_since: float | None = None
    verified_web_port: int | None = None
    secondary_grace_seconds = min(25.0, float(timeout_seconds))

    def _apply_degraded(items: list[ServiceHealth]) -> list[ServiceHealth]:
        if not degraded_notes:
            return items
        out: list[ServiceHealth] = []
        for item in items:
            note = degraded_notes.get(item.name)
            if note is not None:
                out.append(item.model_copy(update={"state": "FATAL", "port_open": False, "detail": note[:320]}))
            else:
                out.append(item)
        return out

    async with httpx.AsyncClient(timeout=10.0, follow_redirects=False) as client:
        attempt = 0
        while time.monotonic() < deadline:
            attempt += 1
            _status, health_list, router_ready, found_port, loopback_ports = await inspect_polyglot_health(
                docker_client=docker_client,
                container_id=container_id,
                stack=stack,
                http_client=client,
                traefik_api_url=traefik_api_url,
                traefik_proxy_url=traefik_proxy_url,
                router_name=router_name,
                host_header=host_header,
                redis_client=redis_client,
                instance_id=instance_id,
                verified_web_port=verified_web_port,
            )
            latest_health = health_list
            if found_port:
                discovered_port = found_port

            primary_http_port = next(
                (
                    h.port
                    for h in health_list
                    if h.is_primary_web
                    and h.http_ok is True
                    and h.port is not None
                    and h.state not in {"FATAL", "BACKOFF", "EXITED", "STOPPED"}
                ),
                None,
            )
            verified_web_port = primary_http_port if router_ready else None

            for lp in loopback_ports:
                if lp not in warned_loopback_ports:
                    warned_loopback_ports.add(lp)
                    if getattr(stack, "loopback_forwarder", True) and await asyncio.to_thread(
                        start_loopback_forwarder, docker_client, container_id, lp
                    ):
                        await log_cb(
                            f"[branchbox] Started safe loopback forwarder (eth0:{lp} -> 127.0.0.1:{lp})"
                        )
                    else:
                        await log_cb(
                            f"[branchbox] Detected loopback-only binding on 127.0.0.1:{lp} — "
                            "service must listen on 0.0.0.0 for tap proxy reachability"
                        )

            effective_health = _apply_degraded(health_list)
            snapshot = "|".join(
                f"{h.name}:{h.state}:{h.port}:{h.port_open}:{h.http_ok}:{h.detail or ''}"
                for h in effective_health
            )
            if snapshot != last_snapshot:
                last_snapshot = snapshot
                await on_services_update(effective_health)

            has_primary_declared = any(h.is_primary_web for h in health_list)
            primary_ready = (
                has_primary_declared
                and all(
                    h.state == "RUNNING"
                    and (h.port is None or h.port_open is True)
                    and h.http_ok is True
                    for h in health_list
                    if h.is_primary_web
                )
                and router_ready
            )
            if primary_ready and primary_ready_since is None:
                primary_ready_since = time.monotonic()

            fatal_services = [h for h in health_list if h.state == "FATAL"]
            if fatal_services:
                primary_fatal = [h for h in fatal_services if h.is_primary_web]
                if primary_fatal or not has_primary_declared:
                    target = (primary_fatal or fatal_services)[0]
                    details = "; ".join(f"{h.name} ({h.detail or 'FATAL'})" for h in (primary_fatal or fatal_services))
                    snippet = await asyncio.to_thread(
                        _extract_service_crash_snippet, docker_client, container_id, target.name
                    )
                    raise PolyglotStartupError(f"Supervised service entered FATAL state: {details}.{snippet}")
                for h in fatal_services:
                    if h.name not in degraded_notes:
                        snippet = await asyncio.to_thread(
                            _extract_service_crash_snippet, docker_client, container_id, h.name
                        )
                        degraded_notes[h.name] = f"Service entered FATAL state.{snippet}".strip()
                        await log_cb(f"[health] WARN: Secondary service '{h.name}' stopped ({degraded_notes[h.name]}); keeping sandbox running.")

            for h in health_list:
                if h.pid is not None:
                    prev_pid = last_pids.get(h.name)
                    if prev_pid is not None and prev_pid != h.pid and not h.port_open:
                        crash_restarts[h.name] = crash_restarts.get(h.name, 0) + 1
                    last_pids[h.name] = h.pid
                elif h.state in {"BACKOFF", "EXITED"} and h.name in last_pids:
                    crash_restarts[h.name] = crash_restarts.get(h.name, 0) + 1
                    last_pids.pop(h.name, None)

                if crash_restarts.get(h.name, 0) >= 3 and h.name not in degraded_notes:
                    snippet = await asyncio.to_thread(
                        _extract_service_crash_snippet, docker_client, container_id, h.name
                    )
                    if h.is_primary_web or not has_primary_declared:
                        raise PolyglotStartupError(
                            f"Supervised service '{h.name}' crashed repeatedly during startup.{snippet}"
                        )
                    degraded_notes[h.name] = f"Crashed repeatedly during startup.{snippet}".strip()
                    await log_cb(
                        f"[health] WARN: Secondary service '{h.name}' crashed repeatedly during startup;{snippet or ' continuing with primary web.'}"
                    )

            all_running = bool(health_list) and all(
                (h.state == "RUNNING" or h.name in degraded_notes) for h in health_list
            )
            ports_ready = all(
                (h.name in degraded_notes)
                or ((h.port is None or h.port_open is True) and (not h.is_primary_web or h.http_ok is True))
                for h in health_list
            )

            if all_running and ports_ready and router_ready:
                break

            if (
                primary_ready
                and all(
                    h.is_primary_web
                    or (h.state == "UNKNOWN" and h.detail is None)
                    for h in health_list
                )
                and any(
                    h.detail == "supervisorctl unavailable; HTTP probe verified"
                    for h in health_list
                    if h.is_primary_web
                )
            ):
                for h in health_list:
                    if not h.is_primary_web and h.name not in degraded_notes:
                        degraded_notes[h.name] = "Skipped secondary supervisor check (supervisorctl unavailable)."
                await log_cb(
                    "[health] WARN: supervisorctl unavailable in container; verified primary HTTP endpoint directly."
                )
                break

            if (
                primary_ready
                and primary_ready_since is not None
                and (time.monotonic() - primary_ready_since) >= secondary_grace_seconds
            ):
                for h in health_list:
                    if h.is_primary_web or h.name in degraded_notes:
                        continue
                    if h.state != "RUNNING" or (h.port is not None and h.port_open is not True):
                        snippet = await asyncio.to_thread(
                            _extract_service_crash_snippet, docker_client, container_id, h.name
                        )
                        degraded_notes[h.name] = f"Did not become ready within {int(secondary_grace_seconds)}s.{snippet}".strip()
                        await log_cb(
                            f"[health] WARN: Secondary service '{h.name}' not ready; continuing with primary web preview."
                        )
                break

            await asyncio.sleep(0.2 if attempt <= 12 else 0.7)

    final_health = _apply_degraded(latest_health)
    if final_health != latest_health:
        await on_services_update(final_health)

    has_primary_declared = any(h.is_primary_web for h in final_health)
    primary_ok = (
        has_primary_declared
        and all(
            h.state == "RUNNING" and (h.port is None or h.port_open is True) and h.http_ok is True
            for h in final_health
            if h.is_primary_web
        )
        and router_ready
    )

    if not primary_ok:
        if not (final_health and all(h.state == "RUNNING" for h in final_health)):
            pending = ", ".join(f"{h.name}={h.state}" for h in final_health if h.state != "RUNNING")
            raise PolyglotStartupError(
                f"Timed out after {timeout_seconds}s waiting for supervisor services ({pending})."
            )

        unready_ports = [
            f"{h.name}:{h.port}"
            for h in final_health
            if (h.port is not None and h.port_open is not True)
            or (h.is_primary_web and h.http_ok is not True)
        ]
        if unready_ports or not router_ready:
            raise PolyglotStartupError(
                f"Timed out after {timeout_seconds}s waiting for service ports/routing ({', '.join(unready_ports) or 'traefik'})."
            )

    port_note = f" (primary port :{discovered_port})" if discovered_port else ""
    if degraded_notes:
        await log_cb(
            f"[health] Primary web RUNNING and routed{port_note}; degraded secondary service(s): {', '.join(sorted(degraded_notes))}"
        )
    else:
        await log_cb(f"[health] All {len(final_health)} supervised services RUNNING and routed{port_note}")
    return final_health


class DeployStartupError(RuntimeError):
    """Raised when a production deploy candidate container fails startup or health checks."""


async def wait_for_deploy_ready(
    *,
    docker_client: docker.DockerClient,
    container_id: str,
    tap_container_name: str,
    probe_router_name: str,
    probe_host_header: str,
    traefik_api_url: str,
    traefik_proxy_url: str,
    preferred_ports: list[int],
    timeout_seconds: int = 90,
    health_path: str = "/",
    expected_status: set[int] | None = None,
    log_cb: Callable[[str], Awaitable[None]] | None = None,
) -> int:
    """Wait for a blue-green production deploy candidate to pass port & HTTP health checks."""
    deadline = time.monotonic() + max(5, timeout_seconds)
    last_err = "Production container HTTP health probe did not pass"
    warned_loopback: set[int] = set()

    def _inspect_candidate() -> tuple[str, str, str]:
        c = docker_client.containers.get(container_id)
        c.reload()
        state = c.attrs.get("State") or {}
        health_status = str(((state.get("Health") or {}).get("Status")) or "")
        tail = ""
        if c.status in ("exited", "dead", "removing") or health_status == "unhealthy":
            tail = c.logs(tail=30).decode("utf-8", errors="replace").strip()
        try:
            t = docker_client.containers.get(tap_container_name)
            t.reload()
            if t.status in ("exited", "dead", "removing"):
                tap_tail = t.logs(tail=20).decode("utf-8", errors="replace").strip()
                raise DeployStartupError(
                    f"Deploy proxy sidecar exited prematurely ({t.status}). {tap_tail[-300:]}"
                )
        except NotFound as exc:
            raise DeployStartupError("Deploy proxy sidecar disappeared during startup.") from exc
        return str(c.status), health_status, tail

    async with httpx.AsyncClient(timeout=10.0, follow_redirects=False) as client:
        attempt = 0
        while time.monotonic() < deadline:
            attempt += 1
            try:
                c_status, docker_health, tail = await asyncio.to_thread(_inspect_candidate)
            except NotFound as exc:
                raise DeployStartupError("Production deploy container disappeared during startup.") from exc

            if c_status in ("exited", "dead", "removing"):
                snippet = f" Last logs: {tail[-400:]}" if tail else ""
                raise DeployStartupError(f"Production container exited prematurely ({c_status}).{snippet}")
            if docker_health == "unhealthy" and attempt >= 3:
                snippet = f" Last logs: {tail[-400:]}" if tail else ""
                raise DeployStartupError(f"Docker HEALTHCHECK reported unhealthy.{snippet}")

            discovery = await asyncio.to_thread(
                discover_listening_ports_in_container,
                docker_client,
                container_id,
                preferred_ports=preferred_ports,
            )
            for lp in discovery.loopback_only_ports:
                if lp not in warned_loopback:
                    warned_loopback.add(lp)
                    ok_fwd = await asyncio.to_thread(start_loopback_forwarder, docker_client, container_id, lp)
                    if ok_fwd and log_cb is not None:
                        await log_cb(f"[deploy] Started safe loopback forwarder (eth0:{lp} -> 127.0.0.1:{lp})")

            candidate_ports = list(discovery.reachable_ports)
            if not discovery.exec_supported:
                candidate_ports = list(preferred_ports or [3000])

            if candidate_ports:
                router_ok, http_ok, code, err = await probe_http_via_traefik(
                    client,
                    traefik_api_url,
                    traefik_proxy_url,
                    probe_router_name,
                    probe_host_header,
                    path=health_path,
                    expected_status=expected_status,
                    provider="file",
                )
                if router_ok and (http_ok or (code is not None and code < 500 and code != 426)):
                    resolved = candidate_ports[0]
                    if log_cb is not None:
                        await log_cb(
                            f"[deploy] Candidate healthy on :{resolved} via Traefik probe (HTTP {code})"
                        )
                    return resolved
                if router_ok and code in (401, 404):
                    resolved = candidate_ports[0]
                    tcp_ok = discovery.exec_supported or await check_tcp_port(tap_container_name, 8081)
                    if tcp_ok:
                        if log_cb is not None:
                            await log_cb(
                                f"[deploy] HTTP {code} on {health_path}; TCP port :{resolved} fallback passed"
                            )
                        return resolved
                if err:
                    last_err = err
                elif code is not None:
                    last_err = f"HTTP {code} on {health_path}"
            else:
                last_err = (
                    f"Loopback-only binding on 127.0.0.1:{discovery.loopback_only_ports[0]}"
                    if discovery.loopback_only_ports
                    else "Waiting for production server to listen on a TCP port"
                )

            await asyncio.sleep(0.15 if attempt <= 10 else 0.6)

    raise DeployStartupError(f"Production deploy timed out after {timeout_seconds}s: {last_err}")


async def wait_for_worker_stable(
    *,
    docker_client: docker.DockerClient,
    container_id: str,
    stability_seconds: float = 10.0,
    log_cb: Callable[[str], Awaitable[None]] | None = None,
) -> None:
    """Confirm a background worker stays actively running without crashing or restarting for stability_seconds."""
    window = max(0.05, float(stability_seconds))
    if log_cb is not None:
        await log_cb(f"[worker] Verifying background worker stability for {window:.0f}s...")
    deadline = time.monotonic() + window

    def _inspect() -> tuple[str, int, int, bool, str]:
        c = docker_client.containers.get(container_id)
        c.reload()
        attrs = getattr(c, "attrs", {}) or {}
        state = attrs.get("State") or {}
        c_status = str(getattr(c, "status", None) or state.get("Status") or "unknown").lower()
        restarts = int(attrs.get("RestartCount") or 0)
        exit_code = int(state.get("ExitCode") or 0)
        oom = bool(state.get("OOMKilled") or False)
        logs = ""
        if c_status != "running" or restarts > 0 or oom:
            try:
                raw = c.logs(tail=60)
                logs = raw.decode("utf-8", errors="replace").strip() if isinstance(raw, (bytes, bytearray)) else str(raw).strip()
            except Exception:
                logs = ""
        return c_status, restarts, exit_code, oom, logs

    while True:
        try:
            c_status, restarts, exit_code, oom, tail = await asyncio.to_thread(_inspect)
        except NotFound as exc:
            raise DeployStartupError("Background worker container disappeared during startup.") from exc

        if oom:
            snippet = f" Last logs: {tail[-500:]}" if tail else ""
            raise DeployStartupError(f"Background worker terminated by OOM killer during startup.{snippet}")
        if c_status in ("exited", "dead", "removing") or restarts > 0:
            snippet = f" Last logs: {tail[-500:]}" if tail else ""
            raise DeployStartupError(
                f"Background worker crashed during startup stability check "
                f"(status={c_status}, exit_code={exit_code}, restarts={restarts}).{snippet}"
            )

        remaining = deadline - time.monotonic()
        if remaining <= 0:
            if log_cb is not None:
                await log_cb("[worker] Process remained active cleanly; marking Live (Always-On)")
            return
        await asyncio.sleep(min(0.5, remaining))


async def verify_live_public_http(
    *,
    traefik_proxy_url: str,
    domain: str,
    timeout_seconds: float = 15.0,
    path: str = "/",
    allow_4xx_non_gateway: bool = False,
    tcp_fallback_host: str | None = None,
    tcp_fallback_port: int | None = None,
    tcp_fallback_check: Callable[[], Awaitable[bool]] | None = None,
) -> tuple[bool, int | None, str]:
    """Verify the newly routed live domain responds cleanly through Traefik after cutover."""
    base = traefik_proxy_url.strip().rstrip("/")
    if not base:
        return True, 200, "Traefik proxy URL unconfigured; skipped live check."
    req_path = path if path.startswith("/") else f"/{path}"
    target_url = f"{base}{req_path}"
    deadline = time.monotonic() + max(1.0, float(timeout_seconds))
    last_status: int | None = None
    last_err = ""
    in_container = Path("/.dockerenv").exists()
    traefik_internal_host = "traefik:" in base.lower()
    saw_http_response = False
    connect_errors = 0

    async with httpx.AsyncClient(follow_redirects=False, timeout=4.0) as client:
        while time.monotonic() < deadline:
            try:
                resp = await client.get(
                    target_url,
                    headers={"Host": domain, "X-BranchBox-Probe": "post-cutover"},
                )
                saw_http_response = True
                last_status = resp.status_code
                if 200 <= resp.status_code < 400:
                    return True, resp.status_code, f"HTTP {resp.status_code}"
                if allow_4xx_non_gateway and 400 <= resp.status_code < 500 and resp.status_code != 404:
                    return True, resp.status_code, f"HTTP {resp.status_code}"
                if resp.status_code in (401, 404):
                    tcp_ok = False
                    if tcp_fallback_check is not None:
                        try:
                            tcp_ok = bool(await tcp_fallback_check())
                        except Exception:
                            tcp_ok = False
                    if not tcp_ok and tcp_fallback_host and tcp_fallback_port:
                        tcp_ok = await check_tcp_port(tcp_fallback_host, tcp_fallback_port)
                    if tcp_ok:
                        return True, resp.status_code, f"HTTP {resp.status_code} (TCP fallback ok)"
                last_err = f"HTTP {resp.status_code} from {domain}{req_path}"
            except httpx.ConnectError as exc:
                connect_errors += 1
                last_err = str(exc) or exc.__class__.__name__
                if not in_container and traefik_internal_host and not saw_http_response and connect_errors >= 2:
                    return True, None, "Skipped live HTTP verification outside Docker network."
                await asyncio.sleep(0.05)
                continue
            except Exception as exc:
                last_err = str(exc) or exc.__class__.__name__
            await asyncio.sleep(0.5)

    return False, last_status, last_err or f"Timed out verifying http://{domain}{req_path}"
