import asyncio
from collections.abc import Awaitable, Callable
import json
import re
import shlex
import time

import docker
from docker.errors import NotFound
import httpx

from app.schemas import DetectedStack, ServiceHealth, ServiceSpec, SupervisorState

SUPERVISOR_LINE_RE = re.compile(
    r"^(?P<name>\S+)\s+(?P<state>STARTING|RUNNING|BACKOFF|STOPPING|EXITED|FATAL|STOPPED|UNKNOWN)\s*(?P<detail>.*)$"
)
PID_RE = re.compile(r"\bpid\s+(\d+)")
UPTIME_RE = re.compile(r"\buptime\s+(\S+)")


class PolyglotStartupError(RuntimeError):
    """Raised when supervised services fail to start or pass health probes."""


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
) -> tuple[bool, bool, int | None, str | None]:
    """Verify Traefik router registration and HTTP < 500 response through the edge proxy."""
    router_registered = False
    try:
        tr_resp = await client.get(f"{traefik_api_url.rstrip('/')}/api/http/routers/{router_name}@docker")
        router_registered = tr_resp.status_code == 200
    except httpx.HTTPError:
        router_registered = False

    if not router_registered:
        return False, False, None, f"Traefik router {router_name}@docker not yet registered"

    try:
        resp = await client.get(
            f"{traefik_proxy_url.rstrip('/')}/",
            headers={"Host": host_header, "X-BranchBox-Probe": "1"},
        )
        return True, resp.status_code < 500, resp.status_code, None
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
) -> tuple[str, list[ServiceHealth], bool]:
    ports_to_check = sorted({svc.port for svc in stack.services if svc.port is not None})
    ports_json = json.dumps(ports_to_check)

    def _exec_supervisor_and_ports() -> tuple[str, str, str, dict[int, bool]]:
        try:
            c = docker_client.containers.get(container_id)
            c.reload()
        except NotFound as exc:
            raise PolyglotStartupError("Sandbox container disappeared while probing health.") from exc

        if c.status in ("exited", "dead", "removing"):
            tail = c.logs(tail=30).decode("utf-8", errors="replace").strip()
            return str(c.status), tail, "", {}

        probe_py = (
            "import json,socket\n"
            f"ports={ports_json}\n"
            "res={}\n"
            "for p in ports:\n"
            " s=socket.socket()\n"
            " s.settimeout(0.8)\n"
            " try:\n  res[p]=(s.connect_ex(('127.0.0.1',p))==0)\n except Exception:\n  res[p]=False\n"
            " finally:\n  s.close()\n"
            "print('__BB_PORTS__' + json.dumps(res))\n"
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
        for line in raw_out.splitlines():
            if line.startswith("__BB_PORTS__"):
                try:
                    decoded = json.loads(line.removeprefix("__BB_PORTS__"))
                    port_map = {int(k): bool(v) for k, v in decoded.items()}
                except Exception:
                    port_map = {}
            else:
                sup_lines.append(line)
        return str(c.status), "", "\n".join(sup_lines), port_map

    c_status, tail_logs, sup_out, port_map = await asyncio.to_thread(_exec_supervisor_and_ports)
    if c_status in ("exited", "dead", "removing"):
        snippet = f" Last logs: {tail_logs[-400:]}" if tail_logs else ""
        raise PolyglotStartupError(f"Sandbox container exited prematurely ({c_status}).{snippet}")

    services_health = parse_supervisorctl_status(sup_out, stack.services)
    router_ready = False
    http_verified = False

    has_primary_web = any(s.is_primary_web and s.port is not None for s in services_health)
    if has_primary_web:
        primary_svc = next(s for s in services_health if s.is_primary_web and s.port is not None)
        if port_map.get(primary_svc.port, False):
            router_ready, http_verified, _code, _err = await probe_http_via_traefik(
                http_client,
                traefik_api_url,
                traefik_proxy_url,
                router_name,
                host_header,
            )
    else:
        router_ready = True
        http_verified = True

    updated: list[ServiceHealth] = []
    for item in services_health:
        is_open = port_map.get(item.port) if item.port is not None else None
        http_ok = http_verified if item.is_primary_web and item.port is not None else None
        updated.append(item.model_copy(update={"port_open": is_open, "http_ok": http_ok}))

    return c_status, updated, router_ready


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
) -> list[ServiceHealth]:
    deadline = time.monotonic() + timeout_seconds
    last_snapshot = ""
    latest_health: list[ServiceHealth] = []
    router_ready = False

    async with httpx.AsyncClient(timeout=5.0, follow_redirects=False, verify=False) as client:
        attempt = 0
        while time.monotonic() < deadline:
            attempt += 1
            _status, health_list, router_ready = await inspect_polyglot_health(
                docker_client=docker_client,
                container_id=container_id,
                stack=stack,
                http_client=client,
                traefik_api_url=traefik_api_url,
                traefik_proxy_url=traefik_proxy_url,
                router_name=router_name,
                host_header=host_header,
            )
            latest_health = health_list

            snapshot = "|".join(f"{h.name}:{h.state}:{h.port_open}:{h.http_ok}" for h in health_list)
            if snapshot != last_snapshot:
                last_snapshot = snapshot
                await on_services_update(health_list)

            fatal_services = [h for h in health_list if h.state == "FATAL"]
            if fatal_services:
                details = "; ".join(f"{h.name} ({h.detail or 'FATAL'})" for h in fatal_services)
                raise PolyglotStartupError(f"Supervised service entered FATAL state: {details}")

            all_running = bool(health_list) and all(h.state == "RUNNING" for h in health_list)
            ports_ready = all(
                (h.port is None or h.port_open is True) and (not h.is_primary_web or h.http_ok is True)
                for h in health_list
            )

            if all_running and ports_ready and router_ready:
                break

            await asyncio.sleep(0.35 if attempt <= 12 else 0.7)

    if not (latest_health and all(h.state == "RUNNING" for h in latest_health)):
        pending = ", ".join(f"{h.name}={h.state}" for h in latest_health if h.state != "RUNNING")
        raise PolyglotStartupError(
            f"Timed out after {timeout_seconds}s waiting for supervisor services ({pending})."
        )

    unready_ports = [
        f"{h.name}:{h.port}"
        for h in latest_health
        if (h.port is not None and h.port_open is not True)
        or (h.is_primary_web and h.http_ok is not True)
    ]
    if unready_ports or not router_ready:
        raise PolyglotStartupError(
            f"Timed out after {timeout_seconds}s waiting for service ports/routing ({', '.join(unready_ports) or 'traefik'})."
        )

    await log_cb(f"[health] All {len(latest_health)} supervised services RUNNING and routed")
    return latest_health
