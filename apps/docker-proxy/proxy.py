from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import signal
from typing import Any
from urllib.parse import parse_qs, unquote, urlsplit

logger = logging.getLogger("branchbox.docker_proxy")

DOCKER_SOCKET_PATH = os.environ.get("DOCKER_SOCKET_PATH", "/var/run/docker.sock")
PROXY_HOST = os.environ.get("DOCKER_PROXY_HOST", "0.0.0.0")
PROXY_PORT = int(os.environ.get("DOCKER_PROXY_PORT", "2375"))
SABLIER_PROXY_PORT = int(os.environ.get("SABLIER_PROXY_PORT", "2376"))
REQUIRE_GVISOR = os.environ.get("REQUIRE_GVISOR", "true").strip().lower() == "true"

VERSION_PREFIX_RE = re.compile(r"^/v\d+\.\d+(?=/|$)")

ALLOWED_GET_PATTERNS = (
    re.compile(r"^/_ping$"),
    re.compile(r"^/version$"),
    re.compile(r"^/info$"),
    re.compile(r"^/containers/json$"),
    re.compile(r"^/containers/[A-Za-z0-9_.-]+/json$"),
    re.compile(r"^/containers/[A-Za-z0-9_.-]+/stats$"),
    re.compile(r"^/containers/[A-Za-z0-9_.-]+/logs$"),
    re.compile(r"^/containers/[A-Za-z0-9_.-]+/archive$"),
    re.compile(r"^/images/json$"),
    re.compile(r"^/images/[A-Za-z0-9_.:/@%-]+/json$"),
    re.compile(r"^/networks$"),
    re.compile(r"^/networks/[A-Za-z0-9_.-]+$"),
    re.compile(r"^/volumes$"),
    re.compile(r"^/volumes/(?:branchbox-(?:ws|data)|bb-data)-[a-z0-9-]+$"),
    re.compile(r"^/exec/[A-Za-z0-9_.-]+/json$"),
)

CONTAINER_ARCHIVE_RE = re.compile(r"^/containers/([A-Za-z0-9_.-]+)/archive$")
CONTAINER_OBSERVE_RE = re.compile(r"^/containers/([A-Za-z0-9_.-]+)/(stats|logs)$")
CONTAINER_MUTATION_RE = re.compile(
    r"^/containers/([A-Za-z0-9_.-]+)/(start|stop|kill|restart|wait|exec)$"
)
SABLIER_ALLOWED_GET_PATTERNS = (
    re.compile(r"^/_ping$"),
    re.compile(r"^/version$"),
    re.compile(r"^/events$"),
    re.compile(r"^/containers/json$"),
    re.compile(r"^/containers/[A-Za-z0-9_.-]+/json$"),
)
SABLIER_CONTAINER_LIFECYCLE_RE = re.compile(
    r"^/containers/([A-Za-z0-9_.-]+)/(start|stop)$"
)
CONTAINER_DELETE_RE = re.compile(r"^/containers/([A-Za-z0-9_.-]+)$")
NETWORK_MUTATION_RE = re.compile(r"^/networks/([A-Za-z0-9_.-]+)(?:/(connect|disconnect))?$")
VOLUME_MUTATION_RE = re.compile(r"^/volumes/([A-Za-z0-9_.-]+)$")
MANAGED_VOLUME_NAME_RE = re.compile(r"^(?:branchbox-(?:ws|data)|bb-data)-[a-z0-9-]+$")
EXEC_ACTION_RE = re.compile(r"^/exec/([A-Za-z0-9_.-]+)/(start|resize)$")
IMAGE_MUTATION_RE = re.compile(r"^/images/([A-Za-z0-9_.:/@%-]+)$")
IMAGE_TAG_RE = re.compile(r"^/images/([A-Za-z0-9_.:/@%-]+)/tag$")
BRANCHBOX_IMAGE_REPO_RE = re.compile(r"^branchbox-[a-z0-9][a-z0-9_.-]{0,127}$")
DEPLOY_IMAGE_REPO_RE = re.compile(
    r"^(?:(?:branchbox-registry|registry|127\.0\.0\.1):5000/)?deploy-[a-z0-9][a-z0-9_.-]{0,96}$"
)
BRANCHBOX_IMAGE_TAG_RE = re.compile(r"^[A-Za-z0-9_.-]{1,64}$")
ALLOWED_LOCAL_PULL_REPO = "127.0.0.1:5000/branchbox/builds"
ALLOWED_LOCAL_PULL_RE = re.compile(
    r"^(?:127\.0\.0\.1|localhost|registry|branchbox-registry):5000/(?:branchbox/builds|deploy-[a-z0-9][a-z0-9_.-]{0,96})$"
)
TENANT_CONNECTABLE_INFRA_RE = re.compile(r"^/?(?:branchbox-)?tenant-(?:pgbouncer|redis)$")


def strip_api_version(path_only: str) -> str:
    stripped = VERSION_PREFIX_RE.sub("", path_only)
    return stripped or "/"


def validate_container_create_payload(
    payload: dict[str, Any],
    *,
    require_gvisor: bool = REQUIRE_GVISOR,
) -> tuple[bool, str]:
    host_cfg = payload.get("HostConfig")
    if not isinstance(host_cfg, dict):
        host_cfg = {}

    if host_cfg.get("Privileged"):
        return False, "Privileged containers are forbidden by Docker socket policy."

    cap_add = host_cfg.get("CapAdd") or []
    if cap_add:
        return False, f"CapAdd ({cap_add}) is forbidden by Docker socket policy."

    net_mode = str(host_cfg.get("NetworkMode") or "").strip().lower()
    if net_mode == "host" or net_mode.startswith("container:"):
        return False, f"NetworkMode '{net_mode}' is forbidden by Docker socket policy."

    for ns_field in ("PidMode", "IpcMode", "UTSMode", "UsernsMode"):
        val = str(host_cfg.get(ns_field) or "").strip().lower()
        if val == "host" or val.startswith("container:"):
            return False, f"{ns_field} '{val}' is forbidden by Docker socket policy."

    labels = payload.get("Labels")
    if not isinstance(labels, dict):
        labels = {}

    if str(labels.get("branchbox.managed") or "").lower() != "true":
        return False, "All containers created via docker-proxy must carry label branchbox.managed=true."

    role = str(labels.get("branchbox.role") or "")
    if role in {"app", "backing"} and net_mode and not net_mode.startswith("branchbox-iso-"):
        return (
            False,
            f"NetworkMode '{net_mode}' is forbidden for role='{role}'; must use an isolated 'branchbox-iso-*' network.",
        )
    if role in {"deploy", "migrate"} and not (
        net_mode.startswith("branchbox-deploy-") or net_mode.startswith("bb-proj-")
    ):
        return (
            False,
            f"NetworkMode '{net_mode}' is forbidden for role='{role}'; must use an isolated 'branchbox-deploy-*' or 'bb-proj-*' network.",
        )

    binds = host_cfg.get("Binds") or []
    mounts = host_cfg.get("Mounts") or []
    if binds or mounts:
        ok_vol, vol_reason = _validate_workspace_volume_mounts(
            binds=binds,
            mounts=mounts,
            labels=labels,
            role=role,
        )
        if not ok_vol:
            return False, vol_reason

    cap_drop = {str(c).upper() for c in (host_cfg.get("CapDrop") or [])}
    if "ALL" not in cap_drop:
        return False, "Managed containers must set CapDrop=['ALL']."

    if host_cfg.get("ReadonlyRootfs") is not True:
        return False, "Managed containers must enforce ReadonlyRootfs=true."

    sec_opt = {str(s).lower() for s in (host_cfg.get("SecurityOpt") or [])}
    if "no-new-privileges:true" not in sec_opt and "no-new-privileges" not in sec_opt:
        return False, "Managed containers must set security_opt=['no-new-privileges:true']."

    role = str(labels.get("branchbox.role") or "")
    if role in {"deploy", "migrate"}:
        mem = int(host_cfg.get("Memory") or 0)
        nano_cpus = int(host_cfg.get("NanoCpus") or 0)
        if mem <= 0 or nano_cpus <= 0:
            return (
                False,
                f"Production {role} containers (role='{role}') must enforce positive Memory and NanoCpus limits.",
            )
    if require_gvisor and role in {"app", "deploy", "migrate"}:
        runtime = str(host_cfg.get("Runtime") or "").strip()
        if runtime != "runsc":
            return False, f"REQUIRE_GVISOR=true forbids runtime='{runtime or 'default'}' for role={role}."

    return True, "ok"


def _validate_workspace_volume_mounts(
    *,
    binds: Any,
    mounts: Any,
    labels: dict[str, Any],
    role: str,
) -> tuple[bool, str]:
    if not isinstance(binds, list) or not isinstance(mounts, list):
        return False, "Container volume configuration must be a list."
    project_id = str(labels.get("branchbox.project_id") or "").strip()
    if role == "app":
        expected_vols = (f"branchbox-ws-{project_id}",)
        expected_target = "/workspace"
    elif role in {"deploy", "migrate"}:
        expected_vols = (f"branchbox-data-{project_id}", f"bb-data-{project_id}")
        expected_target = "/data"
    else:
        return False, f"Volume mounts are only permitted for role='app', 'deploy', or 'migrate', not role='{role or 'none'}'."
    if not project_id:
        return False, "Managed volume mounts require label branchbox.project_id."
    for expected_vol in expected_vols:
        if not MANAGED_VOLUME_NAME_RE.match(expected_vol):
            return False, f"Invalid project volume name '{expected_vol}'."
    if len(binds) + len(mounts) > 1:
        return False, f"At most one {expected_target} named volume may be mounted per container."

    for raw_bind in binds:
        if not isinstance(raw_bind, str):
            return False, "Host path bind mounts (Binds) are forbidden by Docker socket policy."
        parts = raw_bind.split(":")
        if len(parts) not in (2, 3):
            return False, f"Malformed volume bind specification '{raw_bind}'."
        src, dst = parts[0].strip(), parts[1].strip()
        mode = parts[2].strip() if len(parts) == 3 else "rw"
        if "/" in src or ".." in src or not MANAGED_VOLUME_NAME_RE.match(src):
            return False, f"Host path or arbitrary volume bind '{src}' is forbidden by Docker socket policy."
        if src not in expected_vols:
            return False, f"Volume '{src}' does not match container project volume '{expected_vols[0]}'."
        if dst != expected_target:
            return False, f"Managed volumes for role='{role}' may only mount at '{expected_target}', not '{dst}'."
        if mode not in {"rw", "ro"}:
            return False, f"Unsupported volume mount mode '{mode}'."

    for mount in mounts:
        if not isinstance(mount, dict):
            return False, "Host Mounts are forbidden by Docker socket policy."
        mtype = str(mount.get("Type") or "").strip().lower()
        src = str(mount.get("Source") or "").strip()
        dst = str(mount.get("Target") or "").strip()
        if mtype != "volume":
            return False, f"Mount type '{mtype}' is forbidden; only named Docker volumes are allowed."
        if src not in expected_vols or not MANAGED_VOLUME_NAME_RE.match(src):
            return False, f"Volume mount source '{src}' does not match expected '{expected_vols[0]}'."
        if dst != expected_target:
            return False, f"Managed volumes for role='{role}' may only target '{expected_target}', not '{dst}'."

    return True, "ok"


def validate_volume_create_payload(payload: dict[str, Any]) -> tuple[bool, str]:
    name = str(payload.get("Name") or "").strip()
    if not MANAGED_VOLUME_NAME_RE.match(name):
        return False, f"Volume name '{name}' must match ^(?:branchbox-(?:ws|data)|bb-data)-[a-z0-9-]+$."
    raw_labels: Any = payload.get("Labels")
    labels: dict[str, Any] = raw_labels if isinstance(raw_labels, dict) else {}
    if str(labels.get("branchbox.managed") or "").lower() != "true":
        return False, "Created volumes must carry branchbox.managed=true."
    project_id = str(labels.get("branchbox.project_id") or "").strip()
    if not project_id or name not in {
        f"branchbox-ws-{project_id}",
        f"branchbox-data-{project_id}",
        f"bb-data-{project_id}",
    }:
        return (
            False,
            "Created managed volume name must match branchbox-ws-<project_id>, branchbox-data-<project_id>, or bb-data-<project_id>.",
        )
    return True, "ok"


def validate_network_create_payload(payload: dict[str, Any]) -> tuple[bool, str]:
    name = str(payload.get("Name") or "")
    raw_labels: Any = payload.get("Labels")
    labels: dict[str, Any] = raw_labels if isinstance(raw_labels, dict) else {}
    if str(labels.get("branchbox.managed") or "").lower() != "true":
        return False, "Created networks must carry branchbox.managed=true."
    if (
        name.startswith("branchbox-iso-")
        or name.startswith("branchbox-deploy-")
        or name.startswith("bb-proj-")
    ) and payload.get("Internal") is not True:
        return False, "Isolated sandbox/deploy/project networks must set Internal=true."
    return True, "ok"


async def _unix_json_get(path: str) -> tuple[int, dict[str, Any] | None]:
    reader, writer = await asyncio.open_unix_connection(DOCKER_SOCKET_PATH)
    try:
        req = f"GET {path} HTTP/1.1\r\nHost: localhost\r\nConnection: close\r\n\r\n".encode("ascii")
        writer.write(req)
        await writer.drain()
        raw_buf = bytearray()

        async def _read_all() -> bytes:
            while len(raw_buf) < 4 * 1024 * 1024:
                chunk = await reader.read(65536)
                if not chunk:
                    break
                raw_buf.extend(chunk)
            return bytes(raw_buf)

        raw = await asyncio.wait_for(_read_all(), timeout=5.0)
    finally:
        writer.close()
        await writer.wait_closed()

    head_end = raw.find(b"\r\n\r\n")
    if head_end == -1:
        return 502, None
    head = raw[:head_end].decode("latin1", errors="replace")
    body = raw[head_end + 4 :]
    first_line = head.splitlines()[0] if head else ""
    parts = first_line.split(" ", 2)
    status_code = int(parts[1]) if len(parts) >= 2 and parts[1].isdigit() else 500
    if "transfer-encoding: chunked" in head.lower():
        decoded = bytearray()
        pos = 0
        while pos < len(body):
            nl = body.find(b"\r\n", pos)
            if nl == -1:
                break
            size_hex = body[pos:nl].split(b";", 1)[0].strip()
            if not size_hex:
                break
            chunk_len = int(size_hex, 16)
            pos = nl + 2
            if chunk_len == 0:
                break
            decoded.extend(body[pos : pos + chunk_len])
            pos += chunk_len + 2
        body = bytes(decoded)
    try:
        parsed = json.loads(body.decode("utf-8"))
        return status_code, parsed if isinstance(parsed, dict) else None
    except Exception:
        return status_code, None


async def _is_managed_container(container_ref: str, *, allow_missing: bool = True) -> bool:
    code, info = await _unix_json_get(f"/containers/{container_ref}/json")
    if code != 200 or info is None:
        return allow_missing and code == 404
    labels = ((info.get("Config") or {}).get("Labels") or {})
    return str(labels.get("branchbox.managed") or "").lower() == "true"


async def _get_network_info(net_ref: str) -> tuple[int, dict[str, Any] | None]:
    return await _unix_json_get(f"/networks/{net_ref}")


async def _get_container_info(container_ref: str) -> tuple[int, dict[str, Any] | None]:
    return await _unix_json_get(f"/containers/{container_ref}/json")


async def _is_managed_network(net_ref: str) -> bool:
    code, info = await _get_network_info(net_ref)
    if code != 200 or info is None:
        return code == 404
    name = str(info.get("Name") or "")
    labels = info.get("Labels") or {}
    return (
        name.startswith("branchbox-")
        or name.startswith("bb-proj-")
        or str(labels.get("branchbox.managed") or "").lower() == "true"
    )


async def _is_managed_volume(vol_name: str) -> bool:
    if not MANAGED_VOLUME_NAME_RE.match(vol_name):
        return False
    code, info = await _unix_json_get(f"/volumes/{vol_name}")
    if code != 200 or info is None:
        return code == 404
    labels = info.get("Labels") or {}
    return str(labels.get("branchbox.managed") or "").lower() == "true"


async def _is_branchbox_image(img_ref: str) -> bool:
    decoded = unquote(img_ref)
    repo_part = decoded.rsplit(":", 1)[0] if ":" in decoded else decoded
    if (
        decoded.startswith("branchbox-")
        or decoded.startswith("deploy-")
        or ALLOWED_LOCAL_PULL_RE.match(repo_part) is not None
        or DEPLOY_IMAGE_REPO_RE.match(repo_part) is not None
    ):
        return True
    if not decoded.startswith("sha256:"):
        return False
    code, info = await _unix_json_get(f"/images/{img_ref}/json")
    if code != 200 or info is None:
        return False
    tags = info.get("RepoTags") or []
    return any(
        isinstance(t, str)
        and (
            t.startswith("branchbox-")
            or t.startswith("deploy-")
            or DEPLOY_IMAGE_REPO_RE.match(t.rsplit(":", 1)[0]) is not None
        )
        for t in tags
    )


async def authorize_request(method: str, raw_target: str, body: bytes) -> tuple[bool, str]:
    m = method.upper()
    path_only = raw_target.split("?", 1)[0]
    norm = strip_api_version(path_only)

    if m == "GET":
        cm_archive = CONTAINER_ARCHIVE_RE.match(norm)
        if cm_archive:
            if await _is_managed_container(cm_archive.group(1), allow_missing=False):
                return True, "ok"
            return False, f"Refusing archive read on unmanaged container '{cm_archive.group(1)}'."
        cm_observe = CONTAINER_OBSERVE_RE.match(norm)
        if cm_observe:
            cid, kind = cm_observe.group(1), cm_observe.group(2)
            if not await _is_managed_container(cid, allow_missing=False):
                return False, f"Refusing container '{kind}' read on unmanaged container '{cid}'."
            if kind == "stats":
                qs = parse_qs(urlsplit(raw_target).query, keep_blank_values=False)
                stream_val = (qs.get("stream") or [""])[0].strip().lower()
                if stream_val not in {"false", "0"}:
                    return False, "Streaming /stats is blocked; pass stream=false."
            return True, "ok"
        if any(pat.match(norm) for pat in ALLOWED_GET_PATTERNS):
            return True, "ok"
        return False, f"GET {norm} is not permitted by Docker socket policy."

    if m == "HEAD" and norm == "/_ping":
        return True, "ok"

    if m == "POST" and norm == "/containers/create":
        try:
            payload = json.loads(body.decode("utf-8"))
        except Exception:
            return False, "Invalid JSON payload on /containers/create."
        if not isinstance(payload, dict):
            return False, "Container create payload must be a JSON object."
        return validate_container_create_payload(payload)

    cm = CONTAINER_MUTATION_RE.match(norm)
    if m == "POST" and cm:
        if await _is_managed_container(cm.group(1), allow_missing=False):
            return True, "ok"
        return False, f"Refusing container '{cm.group(2)}' on unmanaged container '{cm.group(1)}'."

    cd = CONTAINER_DELETE_RE.match(norm)
    if m == "DELETE" and cd:
        if await _is_managed_container(cd.group(1)):
            return True, "ok"
        return False, f"Refusing DELETE on unmanaged container '{cd.group(1)}'."

    if m == "POST" and norm == "/networks/create":
        try:
            payload = json.loads(body.decode("utf-8"))
        except Exception:
            return False, "Invalid JSON payload on /networks/create."
        if not isinstance(payload, dict):
            return False, "Network create payload must be a JSON object."
        return validate_network_create_payload(payload)

    nm = NETWORK_MUTATION_RE.match(norm)
    if nm and m in {"POST", "DELETE"}:
        net_ref = nm.group(1)
        net_action = nm.group(2)
        if m == "POST" and net_action not in {"connect", "disconnect"}:
            return False, f"POST /networks/{net_ref} is not permitted by Docker socket policy."
        if m == "DELETE" and net_action is not None:
            return False, f"DELETE /networks/{net_ref}/{net_action} is not permitted by Docker socket policy."
        net_code, net_info = await _get_network_info(net_ref)
        if net_code != 200 or net_info is None:
            if net_code == 404 and net_action is None and m == "DELETE":
                return True, "ok"
            return False, f"Refusing network operation on unknown or unmanaged network '{net_ref}'."
        net_name = str(net_info.get("Name") or net_ref)
        net_labels = net_info.get("Labels") or {}
        if not (
            net_name.startswith("branchbox-")
            or net_name.startswith("bb-proj-")
            or str(net_labels.get("branchbox.managed") or "").lower() == "true"
        ):
            return False, f"Refusing network operation on unmanaged network '{net_ref}'."
        if m == "POST" and net_action == "connect":
            try:
                conn_payload = json.loads(body.decode("utf-8")) if body else {}
            except Exception:
                return False, "Invalid JSON payload on /networks/connect."
            if not isinstance(conn_payload, dict):
                return False, "Network connect payload must be a JSON object."
            container_ref = str(conn_payload.get("Container") or "").strip()
            if not container_ref:
                return False, "Network connect requires a Container reference."
            c_code, c_info = await _get_container_info(container_ref)
            if c_code != 200 or c_info is None:
                return False, f"Refusing network connect for unknown container '{container_ref}'."
            c_name = str(c_info.get("Name") or container_ref)
            c_labels = (c_info.get("Config") or {}).get("Labels") or {}
            is_connectable_tenant_infra = (
                str(c_labels.get("branchbox.tenant_connectable") or "").lower() == "true"
                and TENANT_CONNECTABLE_INFRA_RE.match(c_name) is not None
            )
            if is_connectable_tenant_infra:
                if not (
                    net_name.startswith("branchbox-deploy-")
                    or net_name.startswith("bb-proj-")
                    or net_name.startswith("branchbox-iso-")
                ):
                    return (
                        False,
                        f"Refusing to attach tenant infra '{c_name}' to non-deploy network '{net_name}'.",
                    )
                return True, "ok"
            if str(c_labels.get("branchbox.managed") or "").lower() != "true":
                return False, f"Refusing to connect unmanaged container '{container_ref}'."
            c_role = str(c_labels.get("branchbox.role") or "")
            if c_role in {"app", "backing"} and not net_name.startswith("branchbox-iso-"):
                return (
                    False,
                    f"Refusing to connect role='{c_role}' container to non-isolated network '{net_name}'.",
                )
            if c_role in {"deploy", "migrate"} and not (
                net_name.startswith("branchbox-deploy-") or net_name.startswith("bb-proj-")
            ):
                return (
                    False,
                    f"Refusing to connect role='{c_role}' container to non-deploy network '{net_name}'.",
                )
        return True, "ok"

    if m == "POST" and norm == "/volumes/create":
        try:
            payload = json.loads(body.decode("utf-8"))
        except Exception:
            return False, "Invalid JSON payload on /volumes/create."
        if not isinstance(payload, dict):
            return False, "Volume create payload must be a JSON object."
        return validate_volume_create_payload(payload)

    vm = VOLUME_MUTATION_RE.match(norm)
    if vm and m == "DELETE":
        if await _is_managed_volume(vm.group(1)):
            return True, "ok"
        return False, f"Refusing DELETE on unmanaged or non-workspace volume '{vm.group(1)}'."

    if m == "POST" and EXEC_ACTION_RE.match(norm):
        return True, "ok"

    if m == "POST" and norm in {"/images/load", "/images/prune", "/build/prune"}:
        return True, "ok"

    if m == "POST" and norm == "/images/create":
        qs = parse_qs(urlsplit(raw_target).query, keep_blank_values=False)
        from_image = (qs.get("fromImage") or [""])[0].strip()
        tag = (qs.get("tag") or [""])[0].strip()
        if ALLOWED_LOCAL_PULL_RE.match(from_image) is None:
            return False, f"Refusing image pull from untrusted source '{from_image}'."
        if not tag or not BRANCHBOX_IMAGE_TAG_RE.match(tag):
            return False, f"Refusing image pull with invalid tag '{tag}'."
        return True, "ok"

    it = IMAGE_TAG_RE.match(norm)
    if m == "POST" and it:
        qs = parse_qs(urlsplit(raw_target).query, keep_blank_values=False)
        target_repo = (qs.get("repo") or [""])[0].strip()
        target_tag = (qs.get("tag") or ["latest"])[0].strip()
        if BRANCHBOX_IMAGE_REPO_RE.match(target_repo) is None and DEPLOY_IMAGE_REPO_RE.match(target_repo) is None:
            return False, f"Refusing image tag into non-branchbox repository '{target_repo}'."
        if target_tag and not BRANCHBOX_IMAGE_TAG_RE.match(target_tag):
            return False, f"Invalid target image tag '{target_tag}'."
        if await _is_branchbox_image(it.group(1)):
            return True, "ok"
        return False, f"Refusing image tag from non-branchbox image '{it.group(1)}'."

    im = IMAGE_MUTATION_RE.match(norm)
    if m == "DELETE" and im:
        img_ref = unquote(im.group(1))
        img_repo = img_ref.rsplit(":", 1)[0] if ":" in img_ref else img_ref
        if (
            img_ref.startswith("branchbox-")
            or img_ref.startswith("deploy-")
            or img_ref.startswith("sha256:")
            or ALLOWED_LOCAL_PULL_RE.match(img_repo) is not None
            or DEPLOY_IMAGE_REPO_RE.match(img_repo) is not None
        ):
            return True, "ok"
        return False, f"Refusing image deletion on non-branchbox image '{img_ref}'."

    return False, f"{m} {norm} is blocked by Docker socket policy."


async def _is_deploy_container(container_ref: str) -> bool:
    code, info = await _get_container_info(container_ref)
    if code != 200 or info is None:
        return False
    labels = (info.get("Config") or {}).get("Labels") or {}
    return (
        str(labels.get("branchbox.managed") or "").lower() == "true"
        and str(labels.get("branchbox.role") or "") == "deploy"
    )


async def authorize_sablier_request(method: str, raw_target: str, body: bytes) -> tuple[bool, str]:
    """Least-privilege Docker API policy for Sablier scale-to-zero controller (port 2376).

    Permits only read-only discovery/events and start/stop on containers with
    ``branchbox.managed=true`` and ``branchbox.role=deploy``.
    """
    m = method.upper()
    path = urlsplit(raw_target).path
    norm = strip_api_version(path)

    if m in {"GET", "HEAD"}:
        if any(p.match(norm) for p in SABLIER_ALLOWED_GET_PATTERNS):
            return True, "ok"
        return False, f"{m} {norm} is blocked by Sablier Docker socket policy."

    if m == "POST":
        cm = SABLIER_CONTAINER_LIFECYCLE_RE.match(norm)
        if cm:
            cid, action = cm.group(1), cm.group(2)
            if await _is_deploy_container(cid):
                return True, "ok"
            return (
                False,
                f"Refusing Sablier '{action}' on non-deploy or unmanaged container '{cid}'.",
            )
        return False, f"POST {norm} is blocked by Sablier Docker socket policy."

    return False, f"{m} {norm} is blocked by Sablier Docker socket policy."


async def _read_http_request(
    reader: asyncio.StreamReader,
) -> tuple[bytes, str, str, dict[str, str], bytes, bool] | None:
    raw_head = bytearray()
    while b"\r\n\r\n" not in raw_head:
        chunk = await reader.readuntil(b"\n") if not raw_head else await reader.read(4096)
        if not chunk:
            return None
        raw_head.extend(chunk)
        if len(raw_head) > 128 * 1024:
            raise ValueError("HTTP request header too large")

    idx = raw_head.find(b"\r\n\r\n")
    head_bytes = bytes(raw_head[: idx + 4])
    remainder = bytes(raw_head[idx + 4 :])

    lines = head_bytes[:-4].decode("latin1", errors="replace").split("\r\n")
    req_parts = lines[0].split(" ", 2)
    if len(req_parts) != 3:
        raise ValueError("Malformed HTTP request line")
    method, target, _proto = req_parts

    headers: dict[str, str] = {}
    for ln in lines[1:]:
        if ":" in ln:
            k, v = ln.split(":", 1)
            headers[k.strip().lower()] = v.strip()

    is_chunked = "chunked" in headers.get("transfer-encoding", "").lower()
    if is_chunked:
        return head_bytes, method, target, headers, remainder, True

    content_length = int(headers.get("content-length") or "0")
    if content_length <= 0:
        return head_bytes, method, target, headers, remainder, False

    if content_length > 16 * 1024 * 1024:
        # Large streaming upload (e.g. /images/load tarball): pass remainder and stream directly
        return head_bytes, method, target, headers, remainder, True

    buf = bytearray(remainder)
    while len(buf) < content_length:
        more = await reader.read(min(65536, content_length - len(buf)))
        if not more:
            break
        buf.extend(more)
    return head_bytes, method, target, headers, bytes(buf[:content_length]), False


async def _pipe(src: asyncio.StreamReader, dst: asyncio.StreamWriter) -> None:
    try:
        while True:
            data = await src.read(1048576)
            if not data:
                break
            dst.write(data)
            await dst.drain()
    except (ConnectionResetError, BrokenPipeError, asyncio.CancelledError, OSError):
        pass
    finally:
        try:
            if dst.can_write_eof():
                dst.write_eof()
        except Exception as exc:
            logger.debug("Could not write EOF during docker proxy pipe teardown: %s", exc)


async def _send_json_error(writer: asyncio.StreamWriter, status_code: int, message: str) -> None:
    body = json.dumps({"message": message}).encode("utf-8")
    reason = "Forbidden" if status_code == 403 else "Bad Request"
    resp = (
        f"HTTP/1.1 {status_code} {reason}\r\n"
        "Content-Type: application/json\r\n"
        f"Content-Length: {len(body)}\r\n"
        "Connection: close\r\n\r\n"
    ).encode("ascii") + body
    writer.write(resp)
    await writer.drain()


def _rewrite_connection_close(head_bytes: bytes) -> bytes:
    """Force Connection: close on non-upgraded requests so keep-alive pools do not hang on pipe EOF."""
    raw = head_bytes[:-4].decode("latin1", errors="replace")
    lines = raw.split("\r\n")
    filtered = [lines[0]]
    for ln in lines[1:]:
        header_name = ln.split(":", 1)[0].strip().lower()
        if header_name in {"connection", "proxy-connection"}:
            continue
        filtered.append(ln)
    filtered.append("Connection: close")
    return ("\r\n".join(filtered) + "\r\n\r\n").encode("latin1")


async def _handle_client(
    client_reader: asyncio.StreamReader,
    client_writer: asyncio.StreamWriter,
    authorizer=authorize_request,
) -> None:
    upstream_writer: asyncio.StreamWriter | None = None
    try:
        parsed = await _read_http_request(client_reader)
        if parsed is None:
            return
        head_bytes, method, target, _headers, body_or_rem, stream_body = parsed

        allowed, reason = await authorizer(method, target, b"" if stream_body else body_or_rem)
        if not allowed:
            await _send_json_error(client_writer, 403, reason)
            return

        norm_path = strip_api_version(target.split("?", 1)[0])
        is_exec_start = method.upper() == "POST" and norm_path.startswith("/exec/") and norm_path.endswith("/start")
        is_upgrade = (
            _headers.get("upgrade", "").lower() == "tcp"
            or "upgrade" in _headers.get("connection", "").lower()
            or is_exec_start
        )
        forward_head = head_bytes if is_upgrade else _rewrite_connection_close(head_bytes)

        upstream_reader, upstream_writer = await asyncio.open_unix_connection(DOCKER_SOCKET_PATH)
        upstream_writer.write(forward_head)
        if body_or_rem:
            upstream_writer.write(body_or_rem)
        await upstream_writer.drain()

        if stream_body or is_upgrade:
            t1 = asyncio.create_task(_pipe(client_reader, upstream_writer))
            t2 = asyncio.create_task(_pipe(upstream_reader, client_writer))
            await asyncio.gather(t1, t2, return_exceptions=True)
        else:
            await _pipe(upstream_reader, client_writer)
    except Exception as exc:
        try:
            await _send_json_error(client_writer, 400, f"Docker proxy error: {exc}")
        except Exception as send_exc:
            logger.debug("Could not send JSON error response: %s", send_exc)
    finally:
        if upstream_writer is not None:
            upstream_writer.close()
        client_writer.close()


async def handle_client(client_reader: asyncio.StreamReader, client_writer: asyncio.StreamWriter) -> None:
    await _handle_client(client_reader, client_writer, authorizer=authorize_request)


async def handle_sablier_client(
    client_reader: asyncio.StreamReader, client_writer: asyncio.StreamWriter
) -> None:
    await _handle_client(client_reader, client_writer, authorizer=authorize_sablier_request)


async def main() -> None:
    server = await asyncio.start_server(handle_client, PROXY_HOST, PROXY_PORT)
    sablier_server = (
        await asyncio.start_server(handle_sablier_client, PROXY_HOST, SABLIER_PROXY_PORT)
        if SABLIER_PROXY_PORT > 0
        else None
    )
    stop_event = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, stop_event.set)
        except NotImplementedError:
            pass

    if sablier_server is not None:
        async with server, sablier_server:
            await stop_event.wait()
    else:
        async with server:
            await stop_event.wait()


if __name__ == "__main__":
    asyncio.run(main())
