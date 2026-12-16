from __future__ import annotations

import asyncio
import json
import logging
import re
import secrets
import socket
import struct
import tarfile
import tempfile
import time
from collections.abc import Awaitable, Callable
from dataclasses import replace
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import urlparse, urlunparse

import docker
import httpx
from docker.errors import APIError, ImageNotFound, NotFound
from docker.types import Ulimit
from fastapi import WebSocket, WebSocketDisconnect
from redis.asyncio import Redis

from app.config import Settings
from app.schemas import DetectedStack, SecurityPosture, ServiceHealth
from app.services.backing_services import (
    BackingRequirements,
    BackingServiceStatus,
    backing_container_names,
    start_backing_services,
)
from app.services.builder import build_subroute_host
from app.services.git_credentials import extract_github_owner_repo
from app.services.health_prober import (
    discover_listening_ports_in_container,
    probe_http_via_traefik,
    publish_discovered_upstream_port,
    start_loopback_forwarder,
    upstream_port_redis_key,
    wait_for_polyglot_ready,
)
from app.services.migrations import build_migration_plan, migration_env, run_migration_commands
from app.services.security_policy import parse_mem_limit_bytes, validate_writable_relative_path
from app.services.sqlite_runtime import default_sqlite_database_url

if TYPE_CHECKING:
    from app.services.git_credentials import WorkspaceCredentialService

logger = logging.getLogger(__name__)

_BLAS_THREAD_CAP_VARS = (
    "OMP_NUM_THREADS",
    "OPENBLAS_NUM_THREADS",
    "MKL_NUM_THREADS",
    "NUMEXPR_NUM_THREADS",
    "TORCH_NUM_THREADS",
)
MANAGED_VOLUME_NAME_RE = re.compile(r"^branchbox-(?:ws|data)-[a-z0-9-]+$")
_DEPLOY_ARCHIVE_SKIP_PARTS = frozenset(
    {
        ".git",
        ".bb-meta",
        ".branchbox",
        "node_modules",
        ".next",
        ".nuxt",
        ".svelte-kit",
        "__pycache__",
        ".venv",
        "venv",
        ".pytest_cache",
        ".mypy_cache",
        ".ruff_cache",
    }
)
_DEPLOY_ARCHIVE_SKIP_FILES = frozenset({".branchbox_ready", ".env", ".env.local", ".env.prod", ".env.production"})


def apply_runtime_resource_env(
    container_env: dict[str, str],
    stack: DetectedStack,
    mem_limit_bytes: int,
) -> None:
    """Apply conservative default V8 heap and BLAS/Torch thread caps within container RAM limits."""
    if stack.has_node:
        mem_limit_mb = mem_limit_bytes // (1024 * 1024)
        max_old_space_mb = max(256, min(1536, int(mem_limit_mb * 0.55)))
        existing_node_opts = container_env.get("NODE_OPTIONS", "").strip()
        if not existing_node_opts:
            container_env["NODE_OPTIONS"] = f"--max-old-space-size={max_old_space_mb}"
        elif "--max-old-space-size" not in existing_node_opts:
            container_env["NODE_OPTIONS"] = f"{existing_node_opts} --max-old-space-size={max_old_space_mb}"
    if stack.has_python or stack.has_ml:
        for var_name in _BLAS_THREAD_CAP_VARS:
            container_env.setdefault(var_name, "2")


class SandboxStartupError(RuntimeError):
    """Raised when a sandbox container or tap sidecar fails to start or become healthy."""


class SandboxManager:
    """Manages isolated branch containers, trusted tap sidecars, networks, and Traefik routing."""

    def __init__(
        self,
        settings: Settings,
        docker_client: docker.DockerClient,
        *,
        cred_service: WorkspaceCredentialService | None = None,
    ) -> None:
        self.settings = settings
        self.docker = docker_client
        self.cred_service = cred_service

    def set_credential_service(self, cred_service: WorkspaceCredentialService | None) -> None:
        self.cred_service = cred_service

    @staticmethod
    def container_name(instance_id: str) -> str:
        return f"branchbox-{instance_id}"

    @staticmethod
    def tap_container_name(instance_id: str) -> str:
        return f"branchbox-tap-{instance_id}"

    @staticmethod
    def image_name(instance_id: str) -> str:
        return f"branchbox-{instance_id}"

    @staticmethod
    def network_name(instance_id: str) -> str:
        return f"branchbox-iso-{instance_id}"

    def branch_clone_dir(self, session_id: str, branch_slug: str) -> Path:
        return self.settings.sandbox_base_dir / session_id / branch_slug

    def compute_secondary_routes(
        self,
        branch_slug: str,
        stack: DetectedStack,
    ) -> tuple[dict[str, str], dict[str, str]]:
        domain = self.settings.preview_domain
        http_scheme = self.settings.public_scheme
        ws_scheme = self.settings.ws_scheme
        secondary_urls: dict[str, str] = {}
        public_env: dict[str, str] = {}

        if stack.secondary_http_port:
            api_host = build_subroute_host("api", branch_slug, domain)
            api_url = f"{http_scheme}://{api_host}"
            secondary_urls["api"] = api_url
            public_env["NEXT_PUBLIC_API_URL"] = api_url
            public_env["VITE_API_URL"] = api_url

        if stack.secondary_ws_port:
            ws_host = build_subroute_host("ws", branch_slug, domain)
            ws_url = f"{ws_scheme}://{ws_host}"
            secondary_urls["ws"] = ws_url
            public_env["NEXT_PUBLIC_WS_URL"] = ws_url
            public_env["NEXT_PUBLIC_TELEMETRY_WS_URL"] = ws_url
            public_env["VITE_WS_URL"] = ws_url

        if stack.mqtt_ws_port:
            mqtt_host = build_subroute_host("mqtt", branch_slug, domain)
            mqtt_url = f"{ws_scheme}://{mqtt_host}"
            secondary_urls["mqtt_ws"] = mqtt_url
            public_env["NEXT_PUBLIC_MQTT_WS_URL"] = mqtt_url

        return secondary_urls, public_env

    def build_placeholder_public_env(
        self,
        public_env: dict[str, str],
        stack: DetectedStack,
    ) -> tuple[dict[str, str], dict[str, str]]:
        """Return deterministic build-time NEXT_PUBLIC_*/VITE_* placeholders and runtime URL replacements."""
        if not (stack.mode == "polyglot_supervisor" and stack.has_node and public_env):
            return dict(public_env), {}
        placeholder_urls = {
            "NEXT_PUBLIC_API_URL": f"{self.settings.public_scheme}://bb-api.branchbox.invalid",
            "VITE_API_URL": f"{self.settings.public_scheme}://bb-api.branchbox.invalid",
            "NEXT_PUBLIC_WS_URL": f"{self.settings.ws_scheme}://bb-ws.branchbox.invalid",
            "NEXT_PUBLIC_TELEMETRY_WS_URL": f"{self.settings.ws_scheme}://bb-ws.branchbox.invalid",
            "VITE_WS_URL": f"{self.settings.ws_scheme}://bb-ws.branchbox.invalid",
            "NEXT_PUBLIC_MQTT_WS_URL": f"{self.settings.ws_scheme}://bb-mqtt.branchbox.invalid",
        }
        build_env: dict[str, str] = {}
        replacements: dict[str, str] = {}
        for key, real_val in public_env.items():
            ph_url = placeholder_urls.get(key)
            if ph_url:
                build_env[key] = ph_url
                replacements[ph_url] = real_val
                ph_host = urlparse(ph_url).netloc
                real_host = urlparse(real_val).netloc
                if ph_host and real_host:
                    replacements[ph_host] = real_host
            else:
                build_env[key] = real_val
        return build_env, replacements

    def _extract_network_subnet(self, net_name: str) -> str:
        try:
            net = self.docker.networks.get(net_name)
            if hasattr(net, "reload"):
                net.reload()
            ipam_cfg = ((getattr(net, "attrs", None) or {}).get("IPAM") or {}).get("Config") or []
            for entry in ipam_cfg:
                if isinstance(entry, dict) and entry.get("Subnet"):
                    return str(entry["Subnet"]).strip()
        except Exception as exc:
            logger.debug("Could not inspect subnet for network %s: %s", net_name, exc)
        return ""

    def _resolve_ws_egress_ips(self, egress_net_name: str) -> tuple[str, str]:
        egress_proxy_ip = ""
        orchestrator_ip = ""
        try:
            egress_net = self.docker.networks.get(egress_net_name)
            if hasattr(egress_net, "reload"):
                egress_net.reload()
            containers = (getattr(egress_net, "attrs", None) or {}).get("Containers") or {}
            for info in containers.values():
                if not isinstance(info, dict):
                    continue
                cname = str(info.get("Name") or "").strip().lower()
                raw_ip = str(info.get("IPv4Address") or "").split("/", 1)[0].strip()
                if not raw_ip:
                    continue
                if "workspace-egress-proxy" in cname and not egress_proxy_ip:
                    egress_proxy_ip = raw_ip
                elif "orchestrator" in cname and not orchestrator_ip:
                    orchestrator_ip = raw_ip
        except Exception as exc:
            logger.debug("Could not resolve service IPs on %s: %s", egress_net_name, exc)
        return egress_proxy_ip, orchestrator_ip

    def _extract_container_ip(self, container_obj: Any, net_name: str) -> str:
        try:
            if hasattr(container_obj, "reload"):
                container_obj.reload()
            nets = (getattr(container_obj, "attrs", None) or {}).get("NetworkSettings", {}).get("Networks") or {}
            ip = str((nets.get(net_name) or {}).get("IPAddress") or "").strip()
            if ip:
                return ip
        except Exception as exc:
            logger.debug("Could not read container NetworkSettings IP for %s: %s", net_name, exc)
        try:
            net = self.docker.networks.get(net_name)
            if hasattr(net, "reload"):
                net.reload()
            containers = (getattr(net, "attrs", None) or {}).get("Containers") or {}
            cid = str(getattr(container_obj, "id", "") or "")
            if cid and cid in containers:
                raw_ip = str((containers[cid] or {}).get("IPv4Address") or "").split("/", 1)[0].strip()
                if raw_ip:
                    return raw_ip
        except Exception as exc:
            logger.debug("Could not read network Containers IP for %s: %s", net_name, exc)
        return ""

    @staticmethod
    def _replace_url_host(raw_url: str, new_host: str) -> str:
        clean = (raw_url or "").strip()
        if not clean or not new_host:
            return ""
        parsed = urlparse(clean)
        if not parsed.scheme or not parsed.hostname:
            return ""
        netloc = f"{new_host}:{parsed.port}" if parsed.port else new_host
        return urlunparse((parsed.scheme, netloc, parsed.path, parsed.params, parsed.query, parsed.fragment))

    def _find_traefik_container(self):
        try:
            return self.docker.containers.get(self.settings.traefik_container_name)
        except NotFound:
            matches = self.docker.containers.list(
                filters={"label": ["com.docker.compose.service=traefik"]}
            )
            if matches:
                return matches[0]
            return None

    def get_docker_runtimes(self) -> tuple[list[str], bool]:
        info = self.docker.info()
        runtimes = info.get("Runtimes") or {}
        names = sorted(str(k) for k in runtimes.keys())
        return names, "runsc" in names

    def ensure_runtime_policy(self) -> str:
        """Resolve sandbox OCI runtime, failing closed when REQUIRE_GVISOR=true and runsc is absent."""
        requested = (self.settings.sandbox_runtime or "runsc").strip()
        runtimes, has_runsc = self.get_docker_runtimes()

        if self.settings.require_gvisor:
            if requested != "runsc":
                raise SandboxStartupError(
                    f"REQUIRE_GVISOR=true forbids SANDBOX_RUNTIME='{requested}'. Set SANDBOX_RUNTIME=runsc."
                )
            if not has_runsc:
                raise SandboxStartupError(
                    f"gVisor ('runsc') is required (REQUIRE_GVISOR=true) but Docker only reports {runtimes}. "
                    "Run 'sudo ./scripts/setup-gvisor.sh' or set REQUIRE_GVISOR=false for fallback testing."
                )
            return "runsc"

        if requested in runtimes:
            return requested
        return "runc" if "runc" in runtimes or not runtimes else runtimes[0]

    async def create_isolated_network(self, session_id: str, instance_id: str) -> str:
        net_name = self.network_name(instance_id)

        def _create() -> str:
            try:
                self.docker.networks.get(net_name)
            except NotFound:
                self.docker.networks.create(
                    net_name,
                    driver="bridge",
                    internal=True,
                    labels={
                        "branchbox.managed": "true",
                        "branchbox.internal": "true",
                        "branchbox.session_id": session_id,
                        "branchbox.instance_id": instance_id,
                        "branchbox.created_at": str(int(time.time())),
                    },
                )
            return net_name

        return await asyncio.to_thread(_create)

    async def teardown_isolated_network(self, net_name: str) -> bool:
        def _teardown() -> bool:
            try:
                network = self.docker.networks.get(net_name)
            except NotFound:
                return False

            traefik = self._find_traefik_container()
            if traefik is not None:
                try:
                    network.disconnect(traefik, force=True)
                except APIError:
                    pass

            network.reload()
            for cid in list((network.attrs.get("Containers") or {}).keys()):
                try:
                    network.disconnect(cid, force=True)
                except APIError:
                    pass

            try:
                network.remove()
                return True
            except APIError:
                return False

        return await asyncio.to_thread(_teardown)

    @staticmethod
    def build_terminal_exec_config(*, persistent_workspace: bool = False) -> tuple[list[str], dict[str, str], str]:
        base_env = {
            "TERM": "xterm-256color",
            "COLORTERM": "truecolor",
            "LANG": "C.UTF-8",
        }
        if not persistent_workspace:
            return (
                [
                    "/bin/sh",
                    "-c",
                    "if [ -x /bin/bash ]; then exec /bin/bash -l; else exec /bin/sh -l; fi",
                ],
                {**base_env, "HISTFILE": "/tmp/.bash_history"},
                "/app",
            )
        bootstrap = (
            "mkdir -p /workspace/.bb-meta /tmp/tmux 2>/dev/null || true; "
            "touch /workspace/.bb-meta/bash_history 2>/dev/null || true; "
            'export HISTFILE="/workspace/.bb-meta/bash_history" '
            'HISTSIZE="5000" '
            'PROMPT_COMMAND="history -a" '
            'TMUX_TMPDIR="/tmp/tmux" '
            'GIT_CONFIG_GLOBAL="/tmp/bb-gitconfig"; '
            '[ -x /bin/bash ] && export SHELL=/bin/bash; '
            "if command -v tmux >/dev/null 2>&1; then "
            'tmux set-environment -g GIT_CONFIG_GLOBAL "/tmp/bb-gitconfig" 2>/dev/null || true; '
            "exec tmux new-session -A -s branchbox -c /workspace; "
            "elif [ -x /bin/bash ]; then "
            "exec /bin/bash -l; "
            "else "
            "exec /bin/sh -l; "
            "fi"
        )
        return (
            ["/bin/sh", "-c", bootstrap],
            {
                **base_env,
                "HISTFILE": "/workspace/.bb-meta/bash_history",
                "HISTSIZE": "5000",
                "PROMPT_COMMAND": "history -a",
                "TMUX_TMPDIR": "/tmp/tmux",
                "GIT_CONFIG_GLOBAL": "/tmp/bb-gitconfig",
            },
            "/workspace",
        )

    async def _ensure_managed_volume(
        self,
        *,
        project_id: str,
        volume_name: str,
        expected_prefix: str,
        user_id: str = "",
    ) -> str:
        expected = f"{expected_prefix}{project_id}"
        if volume_name != expected or not MANAGED_VOLUME_NAME_RE.match(volume_name):
            raise SandboxStartupError(f"Invalid managed volume name '{volume_name}'.")

        def _ensure() -> str:
            try:
                self.docker.volumes.get(volume_name)
            except (NotFound, KeyError):
                labels = {
                    "branchbox.managed": "true",
                    "branchbox.project_id": project_id,
                    "branchbox.created_at": str(int(time.time())),
                }
                if user_id:
                    labels["branchbox.user_id"] = user_id[:64]
                self.docker.volumes.create(name=volume_name, labels=labels)
            return volume_name

        return await asyncio.to_thread(_ensure)

    async def ensure_workspace_volume(
        self,
        *,
        project_id: str,
        volume_name: str,
        user_id: str = "",
    ) -> str:
        return await self._ensure_managed_volume(
            project_id=project_id,
            volume_name=volume_name,
            expected_prefix="branchbox-ws-",
            user_id=user_id,
        )

    async def ensure_data_volume(
        self,
        *,
        project_id: str,
        volume_name: str,
        user_id: str = "",
    ) -> str:
        prefix = "bb-data-" if volume_name.startswith("bb-data-") else "branchbox-data-"
        return await self._ensure_managed_volume(
            project_id=project_id,
            volume_name=volume_name,
            expected_prefix=prefix,
            user_id=user_id,
        )

    async def remove_workspace_volume_if_exists(self, volume_name: str) -> bool:
        if not volume_name or not MANAGED_VOLUME_NAME_RE.match(volume_name):
            return False

        def _remove() -> bool:
            try:
                vol = self.docker.volumes.get(volume_name)
                vol.remove(force=True)
                return True
            except (NotFound, KeyError, APIError):
                return False

        return await asyncio.to_thread(_remove)

    async def measure_workspace_usage_mb(self, container_ref: str) -> float | None:
        if not container_ref:
            return None

        def _measure() -> float | None:
            try:
                c = self.docker.containers.get(container_ref)
                res = c.exec_run(["du", "-sk", "/workspace"], demux=False)
                code = int(getattr(res, "exit_code", 1))
                out = getattr(res, "output", b"") or b""
                if code != 0 or not out:
                    return None
                text = out.decode("utf-8", errors="replace").strip() if isinstance(out, bytes) else str(out).strip()
                first_tok = text.split()[0]
                return round(int(first_tok) / 1024.0, 2)
            except Exception:
                return None

        return await asyncio.to_thread(_measure)

    @staticmethod
    def _build_runtime_tmpfs(stack: DetectedStack, *, is_persistent: bool = False) -> dict[str, str]:
        tmpfs_mounts: dict[str, str] = {
            "/tmp": f"rw,nosuid,nodev,mode=1777,size={'256m' if is_persistent else '128m'}",
            "/run": "rw,noexec,nosuid,nodev,mode=1777,size=16m",
            "/var/run": "rw,noexec,nosuid,nodev,mode=1777,size=16m",
            "/var/log/supervisor": "rw,noexec,nosuid,nodev,mode=1777,size=32m",
            "/var/lib/mosquitto": "rw,noexec,nosuid,nodev,mode=1777,size=16m",
            "/root/.cache": f"rw,noexec,nosuid,nodev,mode=1777,size={'256m' if is_persistent else '64m'}",
            "/root/.local": f"rw,noexec,nosuid,nodev,mode=1777,size={'64m' if is_persistent else '32m'}",
        }
        if is_persistent:
            tmpfs_mounts["/home/node/.cache"] = "rw,noexec,nosuid,nodev,mode=1777,size=128m"
            tmpfs_mounts["/home/app/.cache"] = "rw,noexec,nosuid,nodev,mode=1777,size=128m"
        if stack.mode in {"static_html", "native_dockerfile"}:
            tmpfs_mounts["/var/cache/nginx"] = "rw,noexec,nosuid,nodev,mode=1777,size=32m"
        if is_persistent:
            return tmpfs_mounts
        if stack.needs_writable_workspace or stack.mode == "native_dockerfile":
            data_size = "256m" if stack.resource_profile == "polyglot_ml" else "128m"
            tmpfs_mounts["/app/data"] = f"rw,noexec,nosuid,nodev,mode=1777,size={data_size}"
            tmpfs_mounts["/app/instance"] = "rw,noexec,nosuid,nodev,mode=1777,size=32m"
            tmpfs_mounts["/app/uploads"] = "rw,noexec,nosuid,nodev,mode=1777,size=64m"
            for wdir in stack.writable_paths:
                clean_rel = validate_writable_relative_path(wdir)
                if clean_rel and f"/app/{clean_rel}" not in tmpfs_mounts:
                    tmpfs_mounts[f"/app/{clean_rel}"] = "rw,noexec,nosuid,nodev,mode=1777,size=32m"
        if stack.use_workspace_copy:
            ws_size = "512m" if stack.resource_profile == "polyglot_ml" else "256m"
            tmpfs_mounts["/workspace"] = f"rw,noexec,nosuid,nodev,mode=1777,size={ws_size}"
        if stack.has_node and stack.mode != "native_dockerfile":
            node_subdir = stack.node_workdir.strip("/")
            node_base = f"/app/{node_subdir}" if node_subdir and node_subdir != "." else "/app"
            install_subdir = stack.node_install_dir.strip("/")
            install_base = f"/app/{install_subdir}" if install_subdir and install_subdir != "." else "/app"
            if stack.preview_mode == "fast":
                tmpfs_mounts[f"{node_base}/.next"] = "rw,noexec,nosuid,nodev,mode=1777,size=128m"
                tmpfs_mounts[f"{node_base}/.nuxt"] = "rw,noexec,nosuid,nodev,mode=1777,size=32m"
                tmpfs_mounts[f"{node_base}/.svelte-kit"] = "rw,noexec,nosuid,nodev,mode=1777,size=32m"
                tmpfs_mounts[f"{node_base}/.astro"] = "rw,noexec,nosuid,nodev,mode=1777,size=32m"
            elif "Next.js" in stack.languages:
                tmpfs_mounts[f"{node_base}/.next/cache"] = "rw,noexec,nosuid,nodev,mode=1777,size=32m"
            tmpfs_mounts[f"{install_base}/node_modules/.vite"] = "rw,noexec,nosuid,nodev,mode=1777,size=64m"
            tmpfs_mounts[f"{install_base}/node_modules/.cache"] = "rw,noexec,nosuid,nodev,mode=1777,size=64m"
            if node_base != install_base:
                tmpfs_mounts[f"{node_base}/node_modules/.vite"] = "rw,noexec,nosuid,nodev,mode=1777,size=64m"
                tmpfs_mounts[f"{node_base}/node_modules/.cache"] = "rw,noexec,nosuid,nodev,mode=1777,size=64m"
        elif "Next.js" in stack.languages:
            node_subdir = stack.node_workdir.strip("/")
            next_base = f"/app/{node_subdir}" if node_subdir and node_subdir != "." else "/app"
            tmpfs_mounts[f"{next_base}/.next/cache"] = "rw,noexec,nosuid,nodev,mode=1777,size=32m"
        return tmpfs_mounts

    async def start_branch_container(
        self,
        *,
        session_id: str,
        instance_id: str,
        owner: str,
        repo: str,
        branch_name: str,
        branch_slug: str,
        stack: DetectedStack,
        secondary_urls: dict[str, str],
        public_env: dict[str, str],
        hydrated_env: dict[str, str] | None = None,
        backing_reqs: BackingRequirements | None = None,
        backing_notes_out: list[str] | None = None,
        backing_statuses_out: list[BackingServiceStatus] | None = None,
        persistent_project_id: str | None = None,
        workspace_volume_name: str | None = None,
        workspace_owner_id: str = "",
        image_override: str | None = None,
        source_type: str = "git",
        repo_url: str | None = None,
    ) -> tuple[str, str, str, dict[str, int], SecurityPosture]:
        effective_runtime = await asyncio.to_thread(self.ensure_runtime_policy)
        net_name = await self.create_isolated_network(session_id, instance_id)
        cname = self.container_name(instance_id)
        tap_cname = self.tap_container_name(instance_id)
        iname = image_override or self.image_name(instance_id)
        limits = self.settings.get_resource_limits(stack.resource_profile)
        mem_limit_bytes = parse_mem_limit_bytes(limits.mem_limit)
        domain = self.settings.preview_domain
        primary_port = stack.primary_web_port or 3000
        is_persistent = bool(persistent_project_id and workspace_volume_name)
        if is_persistent:
            assert persistent_project_id is not None and workspace_volume_name is not None
            await self.ensure_workspace_volume(
                project_id=persistent_project_id,
                volume_name=workspace_volume_name,
                user_id=workspace_owner_id,
            )

        container_env: dict[str, str] = {
            **(hydrated_env or {}),
            "PORT": str(primary_port),
            "HOST": "0.0.0.0",
            "HOSTNAME": "0.0.0.0",
            "BIND": f"0.0.0.0:{primary_port}",
            "FLASK_RUN_HOST": "0.0.0.0",
            "FLASK_RUN_PORT": str(primary_port),
            "STREAMLIT_SERVER_ADDRESS": "0.0.0.0",
            "STREAMLIT_SERVER_PORT": str(primary_port),
            "GRADIO_SERVER_NAME": "0.0.0.0",
            "GRADIO_SERVER_PORT": str(primary_port),
            "VITE_HOST": "0.0.0.0",
            "MQTT_HOST": "127.0.0.1",
            "MQTT_PORT": "1883",
            "UAV_TWIN_WS_HOST": "0.0.0.0",
            "PYTHONDONTWRITEBYTECODE": "1",
            "XDG_CACHE_HOME": "/root/.cache",
            "NPM_CONFIG_CACHE": "/root/.cache/npm",
            "NPM_CONFIG_LOGS_DIR": "/tmp/npm-logs",
            "NPM_CONFIG_UPDATE_NOTIFIER": "false",
            "COREPACK_ENABLE_DOWNLOAD_PROMPT": "0",
            "COREPACK_ENABLE_NETWORK": "0",
            "COREPACK_ENABLE_STRICT": "0",
            "pnpm_config_manage_package_manager_versions": "false",
            "npm_config_manage_package_manager_versions": "false",
            **public_env,
        }
        container_env["BRANCHBOX_PREVIEW_MODE"] = stack.preview_mode
        if stack.use_workspace_copy or is_persistent:
            container_env["BRANCHBOX_WORKSPACE_COPY"] = "1"
        raw_workspace_cred_token: str | None = None
        effective_repo_url = (repo_url or "").strip()
        if not effective_repo_url and owner and repo:
            effective_repo_url = f"https://github.com/{owner}/{repo}"
        proxy_url = (self.settings.workspace_egress_proxy_url or "").strip() if is_persistent else ""
        wants_cred_bridge = bool(
            is_persistent
            and source_type == "git"
            and self.cred_service is not None
            and workspace_owner_id
            and extract_github_owner_repo(effective_repo_url) is not None
        )
        if is_persistent:
            container_env["BRANCHBOX_PERSISTENT_WORKSPACE"] = "1"
            container_env["HISTFILE"] = "/workspace/.bb-meta/bash_history"
            container_env["HISTSIZE"] = "5000"
            container_env["PROMPT_COMMAND"] = "history -a"
            container_env["TMUX_TMPDIR"] = "/tmp/tmux"
            container_env["GIT_CONFIG_GLOBAL"] = "/tmp/bb-gitconfig"
            if self.cred_service is not None and workspace_owner_id:
                git_name, git_email = await self.cred_service.resolve_git_author(workspace_owner_id)
                container_env["BRANCHBOX_GIT_USER_NAME"] = git_name
                container_env["BRANCHBOX_GIT_USER_EMAIL"] = git_email
            if wants_cred_bridge and self.cred_service is not None:
                raw_workspace_cred_token = f"bbwc_{secrets.token_urlsafe(32)}"
                container_env["WORKSPACE_CRED_TOKEN"] = raw_workspace_cred_token
        migration_plan = build_migration_plan(
            stack,
            timeout_seconds=self.settings.migration_timeout_seconds,
            retries=self.settings.migration_retries,
        )
        container_env.update(migration_env(migration_plan))
        apply_runtime_resource_env(container_env, stack, mem_limit_bytes)
        tmpfs_mounts = self._build_runtime_tmpfs(stack, is_persistent=is_persistent)

        pg_host = (self.settings.tenant_pgbouncer_host or "").strip()
        redis_host = (self.settings.tenant_redis_host or "").strip()
        attach_tenant_pg = bool(
            pg_host and any(pg_host in str(val) for val in container_env.values() if val)
        )
        attach_tenant_redis = bool(
            redis_host and any(redis_host in str(val) for val in container_env.values() if val)
        )
        if attach_tenant_pg or attach_tenant_redis:
            await self.attach_tenant_infra_to_network(
                net_name,
                attach_pg=attach_tenant_pg,
                attach_redis=attach_tenant_redis,
            )
            if backing_reqs is not None:
                backing_reqs = replace(
                    backing_reqs,
                    needs_postgres=False if attach_tenant_pg else backing_reqs.needs_postgres,
                    needs_redis=False if attach_tenant_redis else backing_reqs.needs_redis,
                )

        ulimits = [
            Ulimit(
                name="nofile",
                soft=self.settings.sandbox_nofile_soft,
                hard=self.settings.sandbox_nofile_hard,
            )
        ]

        posture = SecurityPosture(
            runtime=effective_runtime,
            gvisor_enforced=(effective_runtime == "runsc"),
            network_internal=True,
            egress_blocked=True,
            read_only_rootfs=True,
            cap_drop_all=True,
            no_new_privileges=True,
            mem_limit=limits.mem_limit,
            memswap_limit=limits.mem_limit,
            nano_cpus=limits.nano_cpus,
            pids_limit=limits.pids_limit,
            nofile_limit=self.settings.sandbox_nofile_hard,
        )

        # Untrusted branch app container: NO Traefik labels, attached EXCLUSIVELY to branchbox-iso-<id> (internal=True)
        app_labels: dict[str, str] = {
            "branchbox.managed": "true",
            "branchbox.role": "app",
            "branchbox.session_id": session_id,
            "branchbox.instance_id": instance_id,
            "branchbox.created_at": str(int(time.time())),
            "branchbox.repo": f"{owner}/{repo}",
            "branchbox.branch": branch_name,
            "branchbox.slug": branch_slug,
            "branchbox.mode": stack.mode,
            "branchbox.resource_profile": stack.resource_profile,
            "branchbox.network": net_name,
            "branchbox.runtime": effective_runtime,
        }
        if is_persistent and persistent_project_id:
            app_labels["branchbox.project_id"] = persistent_project_id
            app_labels["branchbox.persistent"] = "true"

        tap_port_map: dict[str, int] = {"primary": 8081}
        extra_mappings: list[tuple[int, int]] = []
        next_tap_port = 8082

        if stack.secondary_http_port and "api" in secondary_urls:
            tap_port_map["api"] = next_tap_port
            extra_mappings.append((next_tap_port, stack.secondary_http_port))
            next_tap_port += 1

        if stack.secondary_ws_port and "ws" in secondary_urls:
            tap_port_map["ws"] = next_tap_port
            extra_mappings.append((next_tap_port, stack.secondary_ws_port))
            next_tap_port += 1

        if stack.mqtt_ws_port and "mqtt_ws" in secondary_urls:
            tap_port_map["mqtt_ws"] = next_tap_port
            extra_mappings.append((next_tap_port, stack.mqtt_ws_port))
            next_tap_port += 1

        use_https = self.settings.public_scheme == "https"
        entrypoint_name = "websecure" if use_https else "web"
        mw_name = f"{cname}-iframe"
        frame_ancestors = self.settings.parse_frame_ancestors()
        edge_network_name = self.settings.branchbox_network
        try:
            self.docker.networks.get(self.settings.branchbox_tap_edge_network)
            edge_network_name = self.settings.branchbox_tap_edge_network
        except NotFound:
            pass

        tap_labels: dict[str, str] = {
            "traefik.enable": "true",
            "traefik.docker.network": edge_network_name,
            f"traefik.http.middlewares.{mw_name}.headers.customresponseheaders.X-Frame-Options": "",
            f"traefik.http.middlewares.{mw_name}.headers.customresponseheaders.Content-Security-Policy": frame_ancestors,
            f"traefik.http.middlewares.{mw_name}.headers.customresponseheaders.Permissions-Policy": (
                "camera=(), microphone=(), geolocation=(), payment=(), usb=()"
            ),
            f"traefik.http.middlewares.{mw_name}.headers.customresponseheaders.X-Content-Type-Options": "nosniff",
            f"traefik.http.routers.{cname}.rule": f"Host(`{branch_slug}.{domain}`)",
            f"traefik.http.routers.{cname}.entrypoints": entrypoint_name,
            f"traefik.http.routers.{cname}.middlewares": mw_name,
            f"traefik.http.routers.{cname}.service": cname,
            f"traefik.http.services.{cname}.loadbalancer.server.port": "8081",
            "branchbox.managed": "true",
            "branchbox.role": "tap",
            "branchbox.session_id": session_id,
            "branchbox.instance_id": instance_id,
            "branchbox.created_at": str(int(time.time())),
            "branchbox.branch": branch_name,
            "branchbox.slug": branch_slug,
            "branchbox.runtime": "runc",
        }
        if is_persistent and persistent_project_id:
            tap_labels["branchbox.project_id"] = persistent_project_id
            tap_labels["branchbox.persistent"] = "true"
        if use_https:
            tap_labels[f"traefik.http.routers.{cname}.tls"] = "true"
            tap_labels[f"traefik.http.routers.{cname}.tls.certresolver"] = "letsencrypt"
            tap_labels[f"traefik.http.routers.{cname}-probe.rule"] = f"Host(`{branch_slug}.{domain}`)"
            tap_labels[f"traefik.http.routers.{cname}-probe.entrypoints"] = "internal_probe"
            tap_labels[f"traefik.http.routers.{cname}-probe.middlewares"] = mw_name
            tap_labels[f"traefik.http.routers.{cname}-probe.service"] = cname

        if "api" in tap_port_map and "api" in secondary_urls:
            api_host = urlparse(secondary_urls["api"]).netloc or secondary_urls["api"]
            api_router = f"{cname}-api"
            tap_labels[f"traefik.http.routers.{api_router}.rule"] = f"Host(`{api_host}`)"
            tap_labels[f"traefik.http.routers.{api_router}.entrypoints"] = entrypoint_name
            tap_labels[f"traefik.http.routers.{api_router}.middlewares"] = mw_name
            tap_labels[f"traefik.http.routers.{api_router}.service"] = api_router
            tap_labels[f"traefik.http.services.{api_router}.loadbalancer.server.port"] = str(
                tap_port_map["api"]
            )
            if use_https:
                tap_labels[f"traefik.http.routers.{api_router}.tls"] = "true"
                tap_labels[f"traefik.http.routers.{api_router}.tls.certresolver"] = "letsencrypt"
                tap_labels[f"traefik.http.routers.{api_router}-probe.rule"] = f"Host(`{api_host}`)"
                tap_labels[f"traefik.http.routers.{api_router}-probe.entrypoints"] = "internal_probe"
                tap_labels[f"traefik.http.routers.{api_router}-probe.middlewares"] = mw_name
                tap_labels[f"traefik.http.routers.{api_router}-probe.service"] = api_router

        if "ws" in tap_port_map and "ws" in secondary_urls:
            ws_host = urlparse(secondary_urls["ws"]).netloc or secondary_urls["ws"]
            ws_router = f"{cname}-ws"
            tap_labels[f"traefik.http.routers.{ws_router}.rule"] = f"Host(`{ws_host}`)"
            tap_labels[f"traefik.http.routers.{ws_router}.entrypoints"] = entrypoint_name
            tap_labels[f"traefik.http.routers.{ws_router}.middlewares"] = mw_name
            tap_labels[f"traefik.http.routers.{ws_router}.service"] = ws_router
            tap_labels[f"traefik.http.services.{ws_router}.loadbalancer.server.port"] = str(
                tap_port_map["ws"]
            )
            if use_https:
                tap_labels[f"traefik.http.routers.{ws_router}.tls"] = "true"
                tap_labels[f"traefik.http.routers.{ws_router}.tls.certresolver"] = "letsencrypt"

        if "mqtt_ws" in tap_port_map and "mqtt_ws" in secondary_urls:
            mqtt_host = urlparse(secondary_urls["mqtt_ws"]).netloc or secondary_urls["mqtt_ws"]
            mqtt_router = f"{cname}-mqtt"
            tap_labels[f"traefik.http.routers.{mqtt_router}.rule"] = f"Host(`{mqtt_host}`)"
            tap_labels[f"traefik.http.routers.{mqtt_router}.entrypoints"] = entrypoint_name
            tap_labels[f"traefik.http.routers.{mqtt_router}.middlewares"] = mw_name
            tap_labels[f"traefik.http.routers.{mqtt_router}.service"] = mqtt_router
            tap_labels[f"traefik.http.services.{mqtt_router}.loadbalancer.server.port"] = str(
                tap_port_map["mqtt_ws"]
            )
            if use_https:
                tap_labels[f"traefik.http.routers.{mqtt_router}.tls"] = "true"
                tap_labels[f"traefik.http.routers.{mqtt_router}.tls.certresolver"] = "letsencrypt"

        tap_env: dict[str, str] = {
            "INSTANCE_ID": instance_id,
            "UPSTREAM_HOST": "app",
            "UPSTREAM_PORT": str(primary_port),
            "LISTEN_PORT": "8081",
            "EXTRA_PORT_MAPPINGS": ",".join(f"{lp}:{up}" for lp, up in extra_mappings),
            "SESSION_ID": session_id,
            "BRANCH_NAME": branch_name,
            "BRANCH_SLUG": branch_slug,
            "REDIS_URL": self.settings.tap_redis_url,
            "BRANCHBOX_FRAME_ANCESTORS": frame_ancestors,
            "PUBLIC_SCHEME": self.settings.public_scheme,
            "MAX_CAPTURE_BYTES": str(self.settings.tap_max_capture_bytes),
            "STREAM_MAXLEN": str(self.settings.tap_stream_maxlen),
            "ACTIVITY_HEARTBEAT_SECONDS": str(self.settings.activity_heartbeat_seconds),
        }
        _, url_replacements = self.build_placeholder_public_env(public_env, stack)
        if url_replacements:
            tap_env["BRANCHBOX_URL_REPLACEMENTS"] = json.dumps(
                url_replacements,
                separators=(",", ":"),
                sort_keys=True,
            )

        def _run() -> tuple[str, str, list[str], list[BackingServiceStatus]]:
            for name in (tap_cname, cname, *backing_container_names(instance_id)):
                try:
                    existing = self.docker.containers.get(name)
                    existing.remove(force=True)
                except NotFound:
                    pass

            try:
                self.docker.images.get(self.settings.tap_image)
            except ImageNotFound as exc:
                raise SandboxStartupError(
                    f"Tap sidecar image '{self.settings.tap_image}' not found. "
                    "Build it with: docker compose build tap-sidecar"
                ) from exc

            run_env = dict(container_env)
            backing_notes: list[str] = []
            backing_statuses: list[BackingServiceStatus] = []
            if (
                self.settings.effective_backing_services_enabled()
                and backing_reqs is not None
                and backing_reqs.requested_kinds
            ):
                started_backing = start_backing_services(
                    self.docker,
                    session_id=session_id,
                    instance_id=instance_id,
                    net_name=net_name,
                    effective_runtime=effective_runtime,
                    requirements=backing_reqs,
                    hydrated_env=hydrated_env,
                    max_sidecars_per_branch=self.settings.max_backing_sidecars_per_branch,
                    max_sidecars_total=self.settings.max_backing_sidecars_total,
                    data_size=self.settings.backing_data_size,
                )
                run_env.update(started_backing.env_overrides)
                backing_notes.extend(started_backing.notes)
                backing_statuses.extend(started_backing.statuses)

            run_kwargs: dict[str, Any] = {
                "image": iname,
                "name": cname,
                "detach": True,
                "runtime": effective_runtime,
                "network": net_name,
                "networking_config": {
                    net_name: self.docker.api.create_endpoint_config(aliases=["app"])
                },
                "mem_limit": limits.mem_limit,
                "memswap_limit": mem_limit_bytes,
                "nano_cpus": limits.nano_cpus,
                "pids_limit": limits.pids_limit,
                "ulimits": ulimits,
                "read_only": True,
                "tmpfs": tmpfs_mounts,
                "cap_drop": ["ALL"],
                "environment": run_env,
                "security_opt": ["no-new-privileges:true"],
                "labels": app_labels,
            }
            if is_persistent and workspace_volume_name:
                run_kwargs["volumes"] = {
                    workspace_volume_name: {"bind": "/workspace", "mode": "rw"}
                }

            def _create_tap() -> Any:
                tap_container = self.docker.containers.create(
                    image=self.settings.tap_image,
                    name=tap_cname,
                    detach=True,
                    runtime="runc",
                    network=edge_network_name,
                    mem_limit=self.settings.tap_mem_limit,
                    memswap_limit=parse_mem_limit_bytes(self.settings.tap_mem_limit),
                    nano_cpus=self.settings.tap_nano_cpus,
                    pids_limit=self.settings.tap_pids_limit,
                    cap_drop=["ALL"],
                    read_only=True,
                    tmpfs={"/tmp": "rw,noexec,nosuid,nodev,size=16m"},
                    environment=tap_env,
                    security_opt=["no-new-privileges:true"],
                    labels=tap_labels,
                )
                iso_net = self.docker.networks.get(net_name)
                iso_net.connect(tap_container)
                try:
                    tap_redis_net = self.docker.networks.get(self.settings.branchbox_tap_redis_network)
                    tap_redis_net.connect(tap_container)
                except (NotFound, KeyError):
                    pass
                return tap_container

            def _cleanup_aux() -> None:
                for aux_name in (tap_cname, *backing_container_names(instance_id)):
                    try:
                        self.docker.containers.get(aux_name).remove(force=True)
                    except Exception as cleanup_exc:
                        logger.debug("Auxiliary container %s cleanup failed: %s", aux_name, cleanup_exc)

            # Start the tap first: its Python boot is the longest pole, so app
            # container creation/start and app boot overlap with it.
            tap_container: Any = None
            app_container: Any = None
            try:
                tap_container = _create_tap()
                tap_container.start()
                app_container = self.docker.containers.create(**run_kwargs)
                app_container.start()
            except Exception:
                for container in (tap_container, app_container):
                    if container is not None:
                        try:
                            container.remove(force=True)
                        except Exception as cleanup_exc:
                            logger.debug("Container cleanup failed: %s", cleanup_exc)
                _cleanup_aux()
                raise
            return str(app_container.id), str(tap_container.id), backing_notes, backing_statuses

        def _prepare_and_start_persistent_tap() -> tuple[Any, str, dict[str, str], list[str], list[BackingServiceStatus]]:
            for name in (tap_cname, cname, *backing_container_names(instance_id)):
                try:
                    existing = self.docker.containers.get(name)
                    existing.remove(force=True)
                except NotFound:
                    pass

            try:
                self.docker.images.get(self.settings.tap_image)
            except ImageNotFound as exc:
                raise SandboxStartupError(
                    f"Tap sidecar image '{self.settings.tap_image}' not found. "
                    "Build it with: docker compose build tap-sidecar"
                ) from exc

            run_env = dict(container_env)
            backing_notes: list[str] = []
            backing_statuses: list[BackingServiceStatus] = []
            if (
                self.settings.effective_backing_services_enabled()
                and backing_reqs is not None
                and backing_reqs.requested_kinds
            ):
                started_backing = start_backing_services(
                    self.docker,
                    session_id=session_id,
                    instance_id=instance_id,
                    net_name=net_name,
                    effective_runtime=effective_runtime,
                    requirements=backing_reqs,
                    hydrated_env=hydrated_env,
                    max_sidecars_per_branch=self.settings.max_backing_sidecars_per_branch,
                    max_sidecars_total=self.settings.max_backing_sidecars_total,
                    data_size=self.settings.backing_data_size,
                )
                run_env.update(started_backing.env_overrides)
                backing_notes.extend(started_backing.notes)
                backing_statuses.extend(started_backing.statuses)

            egress_net = None
            egress_net_name = (self.settings.workspace_egress_network or "").strip()
            if egress_net_name:
                try:
                    egress_net = self.docker.networks.get(egress_net_name)
                except (NotFound, KeyError):
                    egress_net = None

            pers_tap_env = dict(tap_env)
            egress_proxy_ip = ""
            orchestrator_ip = ""
            if egress_net is not None:
                egress_proxy_ip, orchestrator_ip = self._resolve_ws_egress_ips(egress_net_name)
                iso_cidr = self._extract_network_subnet(net_name)
                if iso_cidr:
                    pers_tap_env["TAP_ISO_CIDR"] = iso_cidr
                if proxy_url:
                    pers_tap_env["TAP_EGRESS_LISTEN_PORT"] = "8888"
                    pers_tap_env["WORKSPACE_EGRESS_UPSTREAM"] = proxy_url
                    if egress_proxy_ip:
                        pers_tap_env["WORKSPACE_EGRESS_FALLBACK_HOST"] = egress_proxy_ip
                if wants_cred_bridge:
                    pers_tap_env["TAP_CRED_LISTEN_PORT"] = "8889"
                    pers_tap_env["WORKSPACE_CRED_UPSTREAM"] = self.settings.workspace_cred_url
                    fallback_cred_url = self._replace_url_host(
                        self.settings.workspace_cred_url, orchestrator_ip
                    )
                    if fallback_cred_url:
                        pers_tap_env["WORKSPACE_CRED_FALLBACK_URL"] = fallback_cred_url

            tap_container: Any = None
            try:
                tap_container = self.docker.containers.create(
                    image=self.settings.tap_image,
                    name=tap_cname,
                    detach=True,
                    runtime="runc",
                    network=edge_network_name,
                    mem_limit=self.settings.tap_mem_limit,
                    memswap_limit=parse_mem_limit_bytes(self.settings.tap_mem_limit),
                    nano_cpus=self.settings.tap_nano_cpus,
                    pids_limit=self.settings.tap_pids_limit,
                    cap_drop=["ALL"],
                    read_only=True,
                    tmpfs={"/tmp": "rw,noexec,nosuid,nodev,size=16m"},
                    environment=pers_tap_env,
                    security_opt=["no-new-privileges:true"],
                    labels=tap_labels,
                )
                iso_net = self.docker.networks.get(net_name)
                iso_net.connect(tap_container)
                try:
                    tap_redis_net = self.docker.networks.get(self.settings.branchbox_tap_redis_network)
                    tap_redis_net.connect(tap_container)
                except (NotFound, KeyError):
                    pass
                if egress_net is not None:
                    egress_net.connect(tap_container)
                tap_container.start()
                tap_host = self._extract_container_ip(tap_container, net_name) or tap_cname
                if egress_net is not None:
                    if proxy_url:
                        bridge_proxy = f"http://{tap_host}:8888"
                        no_proxy_val = (
                            "localhost,127.0.0.1,orchestrator,app,postgres,redis,mysql,mongo,.local,.internal"
                        )
                        run_env["HTTP_PROXY"] = bridge_proxy
                        run_env["HTTPS_PROXY"] = bridge_proxy
                        run_env["http_proxy"] = bridge_proxy
                        run_env["https_proxy"] = bridge_proxy
                        run_env["NO_PROXY"] = no_proxy_val
                        run_env["no_proxy"] = no_proxy_val
                    if wants_cred_bridge:
                        run_env["BRANCHBOX_CREDENTIAL_URL"] = f"http://{tap_host}:8889/internal/git-credentials"
                elif wants_cred_bridge:
                    run_env["BRANCHBOX_CREDENTIAL_URL"] = (
                        self._replace_url_host(self.settings.workspace_cred_url, orchestrator_ip)
                        or self.settings.workspace_cred_url
                    )
                return tap_container, str(tap_container.id), run_env, backing_notes, backing_statuses
            except Exception:
                if tap_container is not None:
                    try:
                        tap_container.remove(force=True)
                    except Exception as cleanup_exc:
                        logger.debug("Tap container cleanup failed: %s", cleanup_exc)
                for aux_name in (tap_cname, *backing_container_names(instance_id)):
                    try:
                        self.docker.containers.get(aux_name).remove(force=True)
                    except Exception as cleanup_exc:
                        logger.debug("Auxiliary container %s cleanup failed: %s", aux_name, cleanup_exc)
                raise

        def _create_persistent_app(run_env: dict[str, str]) -> Any:
            create_kwargs: dict[str, Any] = {
                "image": iname,
                "name": cname,
                "detach": True,
                "runtime": effective_runtime,
                "network": net_name,
                "networking_config": {
                    net_name: self.docker.api.create_endpoint_config(aliases=["app"])
                },
                "mem_limit": limits.mem_limit,
                "memswap_limit": mem_limit_bytes,
                "nano_cpus": limits.nano_cpus,
                "pids_limit": limits.pids_limit,
                "ulimits": ulimits,
                "read_only": True,
                "working_dir": "/workspace",
                "tmpfs": tmpfs_mounts,
                "cap_drop": ["ALL"],
                "environment": run_env,
                "security_opt": ["no-new-privileges:true"],
                "labels": app_labels,
            }
            if workspace_volume_name:
                create_kwargs["volumes"] = {
                    workspace_volume_name: {"bind": "/workspace", "mode": "rw"}
                }
            return self.docker.containers.create(**create_kwargs)

        if is_persistent:
            tap_container, tap_container_id, run_env, backing_notes, backing_statuses = await asyncio.to_thread(
                _prepare_and_start_persistent_tap
            )
            app_container: Any = None
            app_cid = ""
            try:
                app_container = await asyncio.to_thread(_create_persistent_app, run_env)
                app_cid = str(app_container.id)
                if (
                    raw_workspace_cred_token
                    and self.cred_service is not None
                    and persistent_project_id
                ):
                    await self.cred_service.issue_container_token(
                        project_id=persistent_project_id,
                        user_id=workspace_owner_id,
                        container_id=app_cid,
                        session_id=session_id,
                        repo_url=effective_repo_url,
                        raw_token=raw_workspace_cred_token,
                    )
                await asyncio.to_thread(app_container.start)
                container_id = app_cid
            except Exception:
                if app_cid and self.cred_service is not None:
                    try:
                        await self.cred_service.revoke_for_container(app_cid)
                    except Exception as cred_exc:
                        logger.debug("Credential revoke failed for %s: %s", app_cid, cred_exc)
                for c_obj in (app_container, tap_container):
                    if c_obj is not None:
                        try:
                            await asyncio.to_thread(c_obj.remove, force=True)
                        except Exception as rm_exc:
                            logger.debug("Container cleanup removal failed: %s", rm_exc)
                for aux_name in (cname, tap_cname, *backing_container_names(instance_id)):
                    try:
                        await self.remove_container_if_exists(aux_name)
                    except Exception as rm_exc:
                        logger.debug("Cleanup removal failed for %s: %s", aux_name, rm_exc)
                raise
        else:
            container_id, tap_container_id, backing_notes, backing_statuses = await asyncio.to_thread(_run)
        if backing_notes_out is not None:
            backing_notes_out.extend(backing_notes)
        if backing_statuses_out is not None:
            backing_statuses_out.extend(backing_statuses)
        if stack.mode == "native_dockerfile" and migration_plan.has_commands:
            native_container = await asyncio.to_thread(self.docker.containers.get, container_id)
            migrated = await asyncio.to_thread(
                run_migration_commands,
                native_container,
                migration_plan,
                log=logger.info,
            )
            if not migrated:
                raise SandboxStartupError(
                    "Migration command failed for native Dockerfile branch. "
                    "Check the branch logs and the configured migrate_cmd."
                )
        return container_id, net_name, tap_container_id, tap_port_map, posture

    async def wait_until_ready(
        self,
        *,
        container_id: str,
        instance_id: str,
        branch_slug: str,
        stack: DetectedStack,
        on_services_update: Callable[[list[ServiceHealth]], Awaitable[None]],
        log_cb: Callable[[str], Awaitable[None]],
        redis_client: Redis | None = None,
    ) -> list[ServiceHealth]:
        cname = self.container_name(instance_id)
        tap_cname = self.tap_container_name(instance_id)
        host_header = f"{branch_slug}.{self.settings.preview_domain}"

        if stack.mode == "polyglot_supervisor":
            return await wait_for_polyglot_ready(
                docker_client=self.docker,
                container_id=container_id,
                router_name=cname,
                host_header=host_header,
                traefik_api_url=self.settings.traefik_api_url,
                traefik_proxy_url=self.settings.traefik_proxy_url,
                stack=stack,
                timeout_seconds=(
                    stack.startup_timeout_seconds
                    or self.settings.sandbox_polyglot_readiness_timeout_seconds
                ),
                on_services_update=on_services_update,
                log_cb=log_cb,
                redis_client=redis_client,
                instance_id=instance_id,
            )

        timeout_s = stack.startup_timeout_seconds or (
            self.settings.sandbox_polyglot_readiness_timeout_seconds
            if stack.mode in {"native_dockerfile", "recipe"}
            else (
                max(90, self.settings.sandbox_readiness_timeout_seconds)
                if stack.preview_mode == "fast"
                else self.settings.sandbox_readiness_timeout_seconds
            )
        )
        deadline = time.monotonic() + timeout_s
        last_err = "Traefik route or container HTTP listener did not become ready"
        preferred_ports = list(stack.dockerfile_exposed_ports)
        if stack.primary_web_port and stack.primary_web_port not in preferred_ports:
            preferred_ports.append(stack.primary_web_port)
        warned_loopback: set[int] = set()
        last_announced_port: int | None = None
        last_probe_snapshot: str = ""

        def _check_container() -> tuple[str, str]:
            try:
                c = self.docker.containers.get(container_id)
                c.reload()
            except NotFound as exc:
                raise SandboxStartupError("Sandbox container disappeared during startup.") from exc
            tail = ""
            if c.status in ("exited", "dead", "removing"):
                tail = c.logs(tail=25).decode("utf-8", errors="replace").strip()
                return str(c.status), tail

            try:
                t = self.docker.containers.get(tap_cname)
                t.reload()
                if t.status in ("exited", "dead", "removing"):
                    tap_tail = t.logs(tail=20).decode("utf-8", errors="replace").strip()
                    raise SandboxStartupError(
                        f"Tap sidecar exited prematurely ({t.status}). {tap_tail[-300:]}"
                    )
            except NotFound as exc:
                raise SandboxStartupError("Tap sidecar container disappeared during startup.") from exc

            return str(c.status), tail

        async with httpx.AsyncClient(timeout=10.0, follow_redirects=False) as client:
            attempt = 0
            while time.monotonic() < deadline:
                attempt += 1
                c_status, tail = await asyncio.to_thread(_check_container)
                if c_status in ("exited", "dead", "removing"):
                    snippet = f" Last logs: {tail[-400:]}" if tail else ""
                    raise SandboxStartupError(f"Sandbox container exited prematurely ({c_status}).{snippet}")

                discovery = await asyncio.to_thread(
                    discover_listening_ports_in_container,
                    self.docker,
                    container_id,
                    preferred_ports=preferred_ports,
                )
                for lp in discovery.loopback_only_ports:
                    if lp not in warned_loopback:
                        warned_loopback.add(lp)
                        if stack.loopback_forwarder and await asyncio.to_thread(
                            start_loopback_forwarder, self.docker, container_id, lp
                        ):
                            await log_cb(
                                f"[branchbox] Started safe loopback forwarder (eth0:{lp} -> 127.0.0.1:{lp})"
                            )
                        else:
                            await log_cb(
                                f"[branchbox] Detected loopback-only binding on 127.0.0.1:{lp} — "
                                "process must bind 0.0.0.0 to accept tap proxy traffic"
                            )

                candidate_ports: list[int] = list(discovery.reachable_ports)
                if not discovery.exec_supported:
                    # Distroless / no-shell image: let tap proxy fallback-probe candidates on container network
                    candidate_ports = preferred_ports or [3000]

                if candidate_ports:
                    for cand_port in candidate_ports:
                        if discovery.exec_supported and cand_port != last_announced_port:
                            last_announced_port = cand_port
                            await publish_discovered_upstream_port(redis_client, instance_id, cand_port)
                            if stack.primary_web_port and cand_port != stack.primary_web_port:
                                await log_cb(
                                    f"[branchbox] Auto-discovered active upstream port :{cand_port} "
                                    f"(retargeting tap proxy from :{stack.primary_web_port})"
                                )
                        elif not discovery.exec_supported and last_announced_port is None:
                            last_announced_port = cand_port
                            await publish_discovered_upstream_port(redis_client, instance_id, cand_port)

                        router_ok, http_ok, code, err = await probe_http_via_traefik(
                            client,
                            self.settings.traefik_api_url,
                            self.settings.traefik_proxy_url,
                            cname,
                            host_header,
                            path=stack.healthcheck.path if stack.healthcheck else "/",
                            expected_status=(
                                set(stack.healthcheck.expected_status)
                                if stack.healthcheck
                                else None
                            ),
                            tcp_only=stack.healthcheck.tcp_only if stack.healthcheck else False,
                        )
                        if router_ok and http_ok:
                            resolved_port = cand_port
                            if not discovery.exec_supported and redis_client is not None:
                                try:
                                    raw_p = await redis_client.get(upstream_port_redis_key(instance_id))
                                    if raw_p and str(raw_p).isdigit():
                                        resolved_port = int(str(raw_p))
                                except Exception as exc:
                                    logger.debug("Could not read discovered upstream port for %s: %s", instance_id, exc)
                            await publish_discovered_upstream_port(redis_client, instance_id, resolved_port)
                            await log_cb(
                                f"[branchbox] App listening on :{resolved_port} via tap sidecar & Traefik (HTTP {code})"
                            )
                            return [
                                ServiceHealth(
                                    name=svc.name,
                                    state="RUNNING",
                                    port=resolved_port if (svc.is_primary_web or len(stack.services) == 1) else svc.port,
                                    port_open=True,
                                    http_ok=True if (svc.is_primary_web or len(stack.services) == 1) else None,
                                    is_primary_web=(svc.is_primary_web or len(stack.services) == 1),
                                )
                                for svc in stack.services
                            ]
                        if err:
                            last_err = err
                        probe_detail = (
                            "waiting on Traefik router"
                            if not router_ok
                            else (f"HTTP {code}" if code is not None else (err or "HTTP probe pending"))
                        )
                        snap = f"{cand_port}:{router_ok}:{http_ok}:{probe_detail}"
                        if snap != last_probe_snapshot and stack.services:
                            last_probe_snapshot = snap
                            await on_services_update(
                                [
                                    ServiceHealth(
                                        name=svc.name,
                                        state="STARTING",
                                        port=cand_port if (svc.is_primary_web or len(stack.services) == 1) else svc.port,
                                        port_open=True,
                                        http_ok=False if (svc.is_primary_web or len(stack.services) == 1) else None,
                                        is_primary_web=(svc.is_primary_web or len(stack.services) == 1),
                                        detail=probe_detail if (svc.is_primary_web or len(stack.services) == 1) else None,
                                    )
                                    for svc in stack.services
                                ]
                            )
                else:
                    last_err = (
                        f"Loopback-only binding detected on 127.0.0.1:{discovery.loopback_only_ports[0]}"
                        if discovery.loopback_only_ports
                        else "Waiting for container web listener to bind a TCP port"
                    )
                    if last_err != last_probe_snapshot and stack.services:
                        last_probe_snapshot = last_err
                        await on_services_update(
                            [
                                ServiceHealth(
                                    name=svc.name,
                                    state="STARTING",
                                    port=svc.port,
                                    port_open=False,
                                    http_ok=False if (svc.is_primary_web or len(stack.services) == 1) else None,
                                    is_primary_web=(svc.is_primary_web or len(stack.services) == 1),
                                    detail=last_err if (svc.is_primary_web or len(stack.services) == 1) else None,
                                )
                                for svc in stack.services
                            ]
                        )

                await asyncio.sleep(0.12 if attempt <= 10 else 0.5)

        raise SandboxStartupError(
            f"Sandbox timed out after {timeout_s}s: {last_err}"
        )

    async def restart_branch_container(
        self,
        *,
        instance_id: str,
        container_id: str,
        branch_slug: str,
        stack: DetectedStack,
        on_services_update: Callable[[list[ServiceHealth]], Awaitable[None]],
        log_cb: Callable[[str], Awaitable[None]],
        redis_client: Redis | None = None,
    ) -> list[ServiceHealth]:
        def _restart() -> None:
            c = self.docker.containers.get(container_id)
            c.reload()
            if stack.mode == "polyglot_supervisor" and c.status == "running":
                res = c.exec_run(
                    ["supervisorctl", "-c", "/etc/supervisor/conf.d/branchbox.conf", "restart", "all"],
                    demux=False,
                )
                if res.exit_code != 0:
                    c.restart(timeout=2)
            else:
                c.restart(timeout=2)

        await asyncio.to_thread(_restart)
        await log_cb("[branchbox] Restart initiated; re-verifying readiness...")
        return await self.wait_until_ready(
            container_id=container_id,
            instance_id=instance_id,
            branch_slug=branch_slug,
            stack=stack,
            on_services_update=on_services_update,
            log_cb=log_cb,
            redis_client=redis_client,
        )

    async def remove_container_if_exists(self, container_ref: str) -> bool:
        def _remove() -> tuple[bool, str | None]:
            try:
                container = self.docker.containers.get(container_ref)
                cid = str(getattr(container, "id", "") or "") or None
                container.remove(force=True)
                return True, cid
            except NotFound:
                return False, None

        removed, cid = await asyncio.to_thread(_remove)
        if self.cred_service is not None:
            if cid:
                await self.cred_service.revoke_for_container(cid)
            if container_ref and container_ref != cid:
                await self.cred_service.revoke_for_container(container_ref)
        return removed

    async def exec_container_command(
        self,
        container_ref: str,
        cmd: list[str],
        *,
        workdir: str = "/workspace",
    ) -> tuple[int, str]:
        def _exec() -> tuple[int, str]:
            container = self.docker.containers.get(container_ref)
            res = container.exec_run(cmd, workdir=workdir, demux=False)
            raw_out = getattr(res, "output", b"")
            if isinstance(raw_out, (bytes, bytearray)):
                text = raw_out.decode("utf-8", errors="replace")
            else:
                text = str(raw_out or "")
            exit_code = getattr(res, "exit_code", None)
            return (int(exit_code) if exit_code is not None else 1), text

        return await asyncio.to_thread(_exec)

    @staticmethod
    def _decode_multiplexed_output(raw: bytes) -> tuple[str, str]:
        if not raw:
            return "", ""
        stdout_chunks: list[bytes] = []
        stderr_chunks: list[bytes] = []
        pos = 0
        total = len(raw)
        parsed_any = False
        while pos + 8 <= total:
            stream_id = raw[pos]
            if stream_id not in {0, 1, 2} or raw[pos + 1 : pos + 4] != b"\x00\x00\x00":
                if not parsed_any:
                    return raw.decode("utf-8", errors="replace"), ""
                stdout_chunks.append(raw[pos:])
                break
            (frame_len,) = struct.unpack(">I", raw[pos + 4 : pos + 8])
            pos += 8
            if pos + frame_len > total:
                stdout_chunks.append(raw[pos:])
                break
            payload = raw[pos : pos + frame_len]
            if stream_id == 2:
                stderr_chunks.append(payload)
            else:
                stdout_chunks.append(payload)
            pos += frame_len
            parsed_any = True
        if not parsed_any and pos < total:
            return raw.decode("utf-8", errors="replace"), ""
        return (
            b"".join(stdout_chunks).decode("utf-8", errors="replace"),
            b"".join(stderr_chunks).decode("utf-8", errors="replace"),
        )

    async def exec_container_with_stdin(
        self,
        container_ref: str,
        cmd: list[str],
        stdin_data: bytes | str,
        *,
        workdir: str = "/workspace",
        timeout_seconds: float = 30.0,
    ) -> tuple[int, str, str]:
        payload_bytes = stdin_data.encode("utf-8") if isinstance(stdin_data, str) else stdin_data

        def _exec_io() -> tuple[int, str, str]:
            exec_res = self.docker.api.exec_create(
                container=container_ref,
                cmd=cmd,
                stdin=True,
                stdout=True,
                stderr=True,
                tty=False,
                workdir=workdir,
            )
            exec_id = exec_res["Id"]
            sock = self.docker.api.exec_start(
                exec_id=exec_id,
                detach=False,
                tty=False,
                stream=False,
                socket=True,
            )
            raw_sock = getattr(sock, "_sock", None)
            if raw_sock is None and hasattr(sock, "_response") and hasattr(sock._response, "fp"):
                raw_sock = getattr(sock._response.fp.raw, "_sock", None)
            try:
                if raw_sock is not None:
                    raw_sock.settimeout(timeout_seconds)
                if payload_bytes:
                    if raw_sock is not None:
                        raw_sock.sendall(payload_bytes)
                    elif hasattr(sock, "write"):
                        sock.write(payload_bytes)
                if raw_sock is not None and hasattr(raw_sock, "shutdown"):
                    try:
                        raw_sock.shutdown(socket.SHUT_WR)
                    except OSError:
                        pass

                out_buf = bytearray()
                read_fn = getattr(sock, "read", None)
                while True:
                    if callable(read_fn):
                        chunk = read_fn(65536)
                    elif raw_sock is not None:
                        chunk = raw_sock.recv(65536)
                    else:
                        chunk = b""
                    if not chunk:
                        break
                    out_buf.extend(chunk)
            finally:
                try:
                    sock.close()
                except Exception as exc:
                    logger.debug("Could not close stdin exec socket handle: %s", exc)

            stdout_txt, stderr_txt = self._decode_multiplexed_output(bytes(out_buf))
            try:
                inspect_res = self.docker.api.exec_inspect(exec_id)
                exit_code = inspect_res.get("ExitCode")
            except Exception:
                exit_code = 0
            return (int(exit_code) if exit_code is not None else 1), stdout_txt, stderr_txt

        return await asyncio.to_thread(_exec_io)

    async def remove_image_if_exists(self, image_ref: str) -> bool:
        def _remove() -> bool:
            try:
                self.docker.images.remove(image=image_ref, force=True)
                return True
            except NotFound:
                return False

        return await asyncio.to_thread(_remove)

    async def cleanup_instance_resources(self, instance_id: str) -> None:
        await self.remove_container_if_exists(self.tap_container_name(instance_id))
        await self.remove_container_if_exists(self.container_name(instance_id))
        for name in backing_container_names(instance_id):
            await self.remove_container_if_exists(name)

        def _remove_labeled() -> list[str]:
            removed_cids: list[str] = []
            try:
                tagged = self.docker.containers.list(
                    all=True,
                    filters={"label": f"branchbox.instance_id={instance_id}"},
                )
            except Exception:
                return removed_cids
            for container in tagged:
                cid = str(getattr(container, "id", "") or "")
                if cid:
                    removed_cids.append(cid)
                try:
                    container.remove(force=True)
                except Exception as exc:
                    logger.debug("Labeled container cleanup failed: %s", exc)
            return removed_cids

        removed_cids = await asyncio.to_thread(_remove_labeled)
        if self.cred_service is not None:
            for cid in removed_cids:
                await self.cred_service.revoke_for_container(cid)
        await self.teardown_isolated_network(self.network_name(instance_id))
        await self.remove_image_if_exists(self.image_name(instance_id))

    @staticmethod
    def deploy_container_name(project_id: str, release_id: str) -> str:
        clean_p = re.sub(r"[^a-z0-9-]+", "-", project_id.lower()).strip("-")[:20] or "proj"
        clean_r = re.sub(r"[^a-z0-9-]+", "-", release_id.lower()).strip("-")[:20] or "rel"
        return f"branchbox-deploy-{clean_p}-{clean_r}"

    @staticmethod
    def deploy_tap_container_name(project_id: str, release_id: str) -> str:
        clean_p = re.sub(r"[^a-z0-9-]+", "-", project_id.lower()).strip("-")[:20] or "proj"
        clean_r = re.sub(r"[^a-z0-9-]+", "-", release_id.lower()).strip("-")[:20] or "rel"
        return f"branchbox-deploy-tap-{clean_p}-{clean_r}"

    @staticmethod
    def deploy_network_name(project_id: str, release_id: str) -> str:
        clean_p = re.sub(r"[^a-z0-9-]+", "-", project_id.lower()).strip("-")[:20] or "proj"
        clean_r = re.sub(r"[^a-z0-9-]+", "-", release_id.lower()).strip("-")[:20] or "rel"
        return f"branchbox-deploy-{clean_p}-{clean_r}"

    async def export_container_workspace_archive(self, container_id: str, dest_dir: Path) -> Path:
        """Stream `/workspace` from a running workspace container safely into a local staging directory."""
        dest_root = dest_dir.resolve()
        dest_root.mkdir(parents=True, exist_ok=True)

        def _export() -> Path:
            container = self.docker.containers.get(container_id)
            stream, _stat = container.get_archive("/workspace/.")
            fd, tmp_tar_name = tempfile.mkstemp(prefix="bb-dep-arc-", suffix=".tar")
            tmp_tar = Path(tmp_tar_name)
            try:
                with open(fd, "wb") as fh:
                    for chunk in stream:
                        fh.write(chunk)
                with tarfile.open(tmp_tar, "r:*") as tf:
                    for member in tf.getmembers():
                        if member.islnk() or not (member.isfile() or member.isdir() or member.issym()):
                            continue
                        raw_parts = [p for p in Path(member.name).parts if p not in {"", "."}]
                        if raw_parts and raw_parts[0] == "workspace":
                            raw_parts = raw_parts[1:]
                        if not raw_parts:
                            continue
                        if any(p == ".." or "\\" in p or ":" in p for p in raw_parts):
                            continue
                        if any(p in _DEPLOY_ARCHIVE_SKIP_PARTS for p in raw_parts):
                            continue
                        if raw_parts[-1] in _DEPLOY_ARCHIVE_SKIP_FILES or raw_parts[-1].startswith(".env.") and raw_parts[-1] not in {".env.example", ".env.sample", ".env.template"}:
                            continue
                        raw_target = dest_root / Path(*raw_parts)
                        target = raw_target.resolve(strict=False)
                        if not target.is_relative_to(dest_root) or target == dest_root:
                            continue
                        if member.issym():
                            linkname = (member.linkname or "").strip()
                            if not linkname or "\\" in linkname or ":" in linkname:
                                continue
                            link_path = Path(linkname)
                            if link_path.is_absolute():
                                continue
                            resolved_link = (raw_target.parent / link_path).resolve(strict=False)
                            if not resolved_link.is_relative_to(dest_root) or resolved_link == dest_root:
                                continue
                            if raw_target.exists() or raw_target.is_symlink():
                                continue
                            raw_target.parent.mkdir(parents=True, exist_ok=True)
                            raw_target.symlink_to(linkname)
                            continue
                        if raw_target.is_symlink():
                            continue
                        if member.isdir():
                            target.mkdir(parents=True, exist_ok=True)
                        elif member.isfile():
                            target.parent.mkdir(parents=True, exist_ok=True)
                            src_f = tf.extractfile(member)
                            if src_f is not None:
                                with src_f, target.open("wb") as out_f:
                                    out_f.write(src_f.read())
            finally:
                tmp_tar.unlink(missing_ok=True)
            return dest_root

        return await asyncio.to_thread(_export)

    async def start_deploy_release(
        self,
        *,
        project_id: str,
        deployment_id: str,
        release_id: str,
        release_version: int,
        subdomain: str,
        scale_to_zero: bool,
        image_ref: str,
        stack: DetectedStack,
        env_vars: dict[str, str],
        memory_limit_mb: int,
        cpu_limit: float,
        data_volume_name: str | None = None,
        is_worker: bool = False,
    ) -> tuple[str, str, str, str, str]:
        """Start hardened candidate deploy container (`runsc`) and routing sidecar (`runc`) on an isolated deploy network."""
        effective_runtime = self.ensure_runtime_policy()
        primary_port = stack.primary_web_port or (stack.services[0].port if stack.services else None) or 3000
        health_path = stack.healthcheck.path if stack.healthcheck else "/"
        hc_path = health_path if health_path.startswith("/") else f"/{health_path}"

        app_cname = self.deploy_container_name(project_id, release_id)
        tap_cname = "" if is_worker else self.deploy_tap_container_name(project_id, release_id)
        net_name = self.deploy_network_name(project_id, release_id)

        mem_limit_str = f"{max(128, int(memory_limit_mb))}m"
        mem_limit_bytes = max(128, int(memory_limit_mb)) * 1024 * 1024
        nano_cpus = max(100_000_000, int(round(float(cpu_limit) * 1_000_000_000)))

        run_env = dict(env_vars)
        if not is_worker:
            run_env.setdefault("PORT", str(primary_port))
        run_env["BRANCHBOX_PRODUCTION"] = "1"
        run_env["NODE_ENV"] = "production"
        if stack.use_workspace_copy:
            run_env["BRANCHBOX_WORKSPACE_COPY"] = "1"
        apply_runtime_resource_env(run_env, stack, mem_limit_bytes)

        tmpfs_mounts = self._build_runtime_tmpfs(stack, is_persistent=False)
        ulimits = [
            Ulimit(
                name="nofile",
                soft=self.settings.sandbox_nofile_soft,
                hard=self.settings.sandbox_nofile_hard,
            )
        ]

        app_labels = {
            "branchbox.managed": "true",
            "branchbox.role": "deploy",
            "branchbox.service_type": "worker" if is_worker else "web",
            "branchbox.project_id": project_id,
            "branchbox.deployment_id": deployment_id,
            "branchbox.release_id": release_id,
            "branchbox.release_version": str(release_version),
            "branchbox.subdomain": subdomain,
            "branchbox.scale_to_zero": "false" if is_worker else ("true" if scale_to_zero else "false"),
            "branchbox.runtime": effective_runtime,
            "branchbox.created_at": str(int(time.time())),
        }
        tap_labels = {
            "traefik.enable": "false",
            "branchbox.managed": "true",
            "branchbox.role": "tap",
            "branchbox.project_id": project_id,
            "branchbox.deployment_id": deployment_id,
            "branchbox.release_id": release_id,
            "branchbox.subdomain": subdomain,
            "branchbox.runtime": "runc",
            "branchbox.created_at": str(int(time.time())),
        }
        tap_env = {
            "INSTANCE_ID": release_id,
            "UPSTREAM_HOST": "app",
            "UPSTREAM_PORT": str(primary_port),
            "LISTEN_PORT": "8081",
            "SESSION_ID": f"deploy-{deployment_id}",
            "BRANCH_NAME": "production",
            "BRANCH_SLUG": subdomain,
            "REDIS_URL": "",
            "DISABLE_CAPTURE": "true",
            "PRESERVE_APP_HEADERS": "true",
            "PUBLIC_SCHEME": self.settings.public_scheme,
        }

        healthcheck_cfg = None if is_worker else {
            "Test": [
                "CMD-SHELL",
                (
                    f"(command -v curl >/dev/null 2>&1 && curl -fsS http://127.0.0.1:{primary_port}{hc_path} >/dev/null) "
                    f"|| python3 -c \"import urllib.request; urllib.request.urlopen('http://127.0.0.1:{primary_port}{hc_path}', timeout=3)\""
                ),
            ],
            "Interval": 10_000_000_000,
            "Timeout": 5_000_000_000,
            "Retries": 3,
            "StartPeriod": 10_000_000_000,
        }

        if data_volume_name:
            await self.ensure_data_volume(project_id=project_id, volume_name=data_volume_name)

        def _create_and_start() -> tuple[str, str]:
            edge_net = self.settings.branchbox_network
            try:
                self.docker.networks.get(self.settings.branchbox_tap_edge_network)
                edge_net = self.settings.branchbox_tap_edge_network
            except NotFound:
                pass

            for cname in ([tap_cname, app_cname] if tap_cname else [app_cname]):
                try:
                    self.docker.containers.get(cname).remove(force=True)
                except NotFound:
                    pass

            try:
                self.docker.networks.get(net_name)
            except NotFound:
                self.docker.networks.create(
                    net_name,
                    driver="bridge",
                    internal=True,
                    labels={
                        "branchbox.managed": "true",
                        "branchbox.role": "deploy",
                        "branchbox.internal": "true",
                        "branchbox.project_id": project_id,
                        "branchbox.deployment_id": deployment_id,
                        "branchbox.release_id": release_id,
                        "branchbox.created_at": str(int(time.time())),
                    },
                )

            if not is_worker:
                try:
                    self.docker.images.get(self.settings.tap_image)
                except ImageNotFound as exc:
                    raise SandboxStartupError(
                        f"Tap sidecar image '{self.settings.tap_image}' not found."
                    ) from exc

            tap_container = None
            app_container = None
            try:
                if not is_worker:
                    tap_container = self.docker.containers.create(
                        image=self.settings.tap_image,
                        name=tap_cname,
                        detach=True,
                        runtime="runc",
                        network=edge_net,
                        mem_limit=self.settings.tap_mem_limit,
                        memswap_limit=parse_mem_limit_bytes(self.settings.tap_mem_limit),
                        nano_cpus=self.settings.tap_nano_cpus,
                        pids_limit=self.settings.tap_pids_limit,
                        cap_drop=["ALL"],
                        read_only=True,
                        tmpfs={"/tmp": "rw,noexec,nosuid,nodev,size=16m"},
                        environment=tap_env,
                        security_opt=["no-new-privileges:true"],
                        labels=tap_labels,
                    )
                    deploy_net = self.docker.networks.get(net_name)
                    deploy_net.connect(tap_container)
                    tap_container.start()

                create_kwargs: dict[str, Any] = {
                    "image": image_ref,
                    "name": app_cname,
                    "detach": True,
                    "runtime": effective_runtime,
                    "network": net_name,
                    "networking_config": {
                        net_name: self.docker.api.create_endpoint_config(aliases=["app"])
                    },
                    "mem_limit": mem_limit_str,
                    "memswap_limit": mem_limit_bytes,
                    "nano_cpus": nano_cpus,
                    "pids_limit": 256,
                    "ulimits": ulimits,
                    "read_only": True,
                    "tmpfs": tmpfs_mounts,
                    "cap_drop": ["ALL"],
                    "environment": run_env,
                    "security_opt": ["no-new-privileges:true"],
                    "labels": app_labels,
                }
                if healthcheck_cfg is not None:
                    create_kwargs["healthcheck"] = healthcheck_cfg
                if is_worker:
                    create_kwargs["restart_policy"] = {"Name": "unless-stopped"}
                if data_volume_name:
                    create_kwargs["volumes"] = {
                        data_volume_name: {"bind": "/data", "mode": "rw"}
                    }
                app_container = self.docker.containers.create(**create_kwargs)
                app_container.start()
                return str(app_container.id), (str(tap_container.id) if tap_container is not None else "")
            except Exception:
                for obj in (app_container, tap_container):
                    if obj is not None:
                        try:
                            obj.remove(force=True)
                        except Exception as cleanup_exc:
                            logger.debug("Deploy candidate cleanup removal failed: %s", cleanup_exc)
                raise

        app_cid, tap_cid = await asyncio.to_thread(_create_and_start)
        return app_cid, app_cname, tap_cid, tap_cname, net_name

    async def stop_deploy_containers(
        self,
        *,
        container_ref: str | None,
        tap_ref: str | None = None,
    ) -> None:
        def _stop() -> None:
            for ref in (container_ref, tap_ref):
                if not ref:
                    continue
                try:
                    c = self.docker.containers.get(ref)
                    c.stop(timeout=5)
                except (NotFound, APIError):
                    pass

        await asyncio.to_thread(_stop)

    async def start_or_restart_deploy_containers(
        self,
        *,
        container_ref: str | None,
        tap_ref: str | None = None,
    ) -> None:
        def _start() -> None:
            if tap_ref:
                t = self.docker.containers.get(tap_ref)
                t.reload()
                if t.status == "running":
                    t.restart(timeout=5)
                else:
                    t.start()
            if container_ref:
                c = self.docker.containers.get(container_ref)
                c.reload()
                if c.status == "running":
                    c.restart(timeout=5)
                else:
                    c.start()

        await asyncio.to_thread(_start)

    async def remove_deploy_release_resources(
        self,
        *,
        container_ref: str | None = None,
        tap_ref: str | None = None,
        network_name: str | None = None,
        extra_container_refs: list[str] | tuple[str, ...] = (),
        teardown_project_network: bool = False,
    ) -> None:
        if tap_ref:
            await self.remove_container_if_exists(tap_ref)
        for cref in extra_container_refs:
            if cref and cref != container_ref:
                await self.remove_container_if_exists(cref)
        if container_ref:
            await self.remove_container_if_exists(container_ref)
        if network_name and (
            network_name.startswith("branchbox-deploy-")
            or (teardown_project_network and network_name.startswith("bb-proj-"))
        ):
            await self.teardown_isolated_network(network_name)

    async def ensure_project_network(self, project_id: str) -> str:
        """Create or retrieve the private isolated per-project network `bb-proj-<project_id>`."""
        net_name = f"bb-proj-{project_id}"

        def _ensure() -> str:
            try:
                self.docker.networks.get(net_name)
                return net_name
            except NotFound:
                self.docker.networks.create(
                    name=net_name,
                    driver="bridge",
                    internal=True,
                    labels={
                        "branchbox.managed": "true",
                        "branchbox.project_id": project_id,
                        "branchbox.role": "project",
                        "branchbox.created_at": str(int(time.time())),
                    },
                )
                return net_name

        return await asyncio.to_thread(_ensure)

    async def ensure_deploy_network(self, release_id: str, project_id: str) -> str:
        """Create or retrieve an isolated `branchbox-deploy-*` network."""
        net_name = self.deploy_network_name(project_id, release_id)

        def _ensure() -> str:
            try:
                self.docker.networks.get(net_name)
                return net_name
            except NotFound:
                self.docker.networks.create(
                    name=net_name,
                    driver="bridge",
                    internal=True,
                    labels={
                        "branchbox.managed": "true",
                        "branchbox.project_id": project_id,
                        "branchbox.release_id": release_id,
                        "branchbox.created_at": str(int(time.time())),
                    },
                )
                return net_name

        return await asyncio.to_thread(_ensure)

    async def attach_tenant_infra_to_network(
        self,
        network_name: str,
        *,
        attach_pg: bool = False,
        attach_redis: bool = False,
    ) -> None:
        """Connect tenant-pgbouncer and/or tenant-redis onto the project's isolated network."""
        if not (attach_pg or attach_redis):
            return

        def _attach() -> None:
            try:
                net = self.docker.networks.get(network_name)
            except NotFound:
                return
            targets: list[tuple[str, str]] = []
            if attach_pg:
                targets.append(("branchbox-tenant-pgbouncer", self.settings.tenant_pgbouncer_host))
            if attach_redis:
                targets.append(("branchbox-tenant-redis", self.settings.tenant_redis_host))
            for cname, alias in targets:
                try:
                    c_obj = self.docker.containers.get(cname)
                except NotFound:
                    continue
                try:
                    net.connect(c_obj, aliases=[alias])
                except TypeError:
                    net.connect(c_obj)
                except APIError as exc:
                    msg = str(exc).lower()
                    if "already exists" not in msg and "already attached" not in msg:
                        logger.debug("Attach %s to %s failed: %s", cname, network_name, exc)

        await asyncio.to_thread(_attach)

    async def connect_container_to_network(
        self,
        network_name: str,
        container_ref: str,
        *,
        aliases: list[str] | None = None,
    ) -> None:
        def _connect() -> None:
            try:
                net = self.docker.networks.get(network_name)
                c_obj = self.docker.containers.get(container_ref)
            except NotFound:
                return
            try:
                if aliases:
                    net.connect(c_obj, aliases=aliases)
                else:
                    net.connect(c_obj)
            except TypeError:
                net.connect(c_obj)
            except APIError as exc:
                msg = str(exc).lower()
                if "already exists" not in msg and "already attached" not in msg:
                    raise

        await asyncio.to_thread(_connect)

    async def disconnect_container_from_network(self, network_name: str, container_ref: str) -> None:
        def _disconnect() -> None:
            try:
                net = self.docker.networks.get(network_name)
                net.disconnect(container_ref, force=True)
            except (NotFound, APIError):
                pass

        await asyncio.to_thread(_disconnect)

    async def run_one_off_migration(
        self,
        *,
        project_id: str,
        release_id: str,
        image_ref: str,
        command: str,
        network_name: str,
        env_vars: dict[str, str],
        memory_limit_mb: int = 512,
        cpu_limit: float = 1.0,
        data_volume_name: str | None = None,
        stack: DetectedStack | None = None,
        timeout_seconds: int = 180,
        log_cb: Callable[[str], Awaitable[None]] | None = None,
    ) -> tuple[int, list[str]]:
        """Run a short-lived hardened migration container before traffic cutover and stream output."""
        effective_runtime = self.ensure_runtime_policy()
        cname = f"bb-migrate-{release_id[:20]}"
        mem_limit_str = f"{max(128, int(memory_limit_mb))}m"
        mem_bytes = max(128, int(memory_limit_mb)) * 1024 * 1024
        nano_cpus = max(100_000_000, int(float(cpu_limit) * 1_000_000_000))
        volumes_spec: dict[str, dict[str, str]] | None = None
        if data_volume_name:
            await self.ensure_data_volume(project_id=project_id, volume_name=data_volume_name)
            volumes_spec = {data_volume_name: {"bind": "/data", "mode": "rw"}}

        run_env = {
            **env_vars,
            "CI": "true",
            "BRANCHBOX_PRODUCTION": "1",
        }
        if data_volume_name and "DATABASE_URL" not in run_env:
            run_env["DATABASE_URL"] = default_sqlite_database_url(stack)

        def _start_migrator() -> Any:
            try:
                old = self.docker.containers.get(cname)
                old.remove(force=True)
            except NotFound:
                pass
            container = self.docker.containers.create(
                image=image_ref,
                name=cname,
                command=["/bin/sh", "-lc", command],
                detach=True,
                network=network_name,
                runtime=effective_runtime,
                read_only=True,
                cap_drop=["ALL"],
                security_opt=["no-new-privileges:true"],
                mem_limit=mem_limit_str,
                memswap_limit=mem_bytes,
                nano_cpus=nano_cpus,
                pids_limit=256,
                restart_policy={"Name": "no"},
                tmpfs={
                    "/tmp": "rw,nosuid,nodev,mode=1777,size=256m",
                    "/run": "rw,noexec,nosuid,nodev,mode=1777,size=16m",
                    "/root/.cache": "rw,noexec,nosuid,nodev,mode=1777,size=128m",
                },
                volumes=volumes_spec,
                environment=run_env,
                labels={
                    "branchbox.managed": "true",
                    "branchbox.role": "migrate",
                    "branchbox.project_id": project_id,
                    "branchbox.release_id": release_id,
                    "branchbox.created_at": str(int(time.time())),
                },
            )
            container.start()
            return container

        container = await asyncio.to_thread(_start_migrator)
        captured_lines: list[str] = []
        sent_count = 0
        deadline = time.monotonic() + max(5, int(timeout_seconds))

        async def _flush_logs() -> None:
            nonlocal sent_count
            def _read_raw() -> str:
                try:
                    raw = container.logs(stdout=True, stderr=True, tail=300)
                except TypeError:
                    raw = container.logs(tail=300)
                return raw.decode("utf-8", errors="replace") if isinstance(raw, (bytes, bytearray)) else str(raw or "")

            txt = await asyncio.to_thread(_read_raw)
            lines = [ln.rstrip() for ln in txt.splitlines() if ln.strip()]
            if len(lines) > sent_count:
                new_lines = lines[sent_count:]
                sent_count = len(lines)
                captured_lines.extend(new_lines)
                if log_cb is not None:
                    for ln in new_lines:
                        await log_cb(f"[migrate] {ln}")

        try:
            exit_code: int | None = None
            while time.monotonic() < deadline:
                def _poll() -> tuple[str, int | None]:
                    container.reload()
                    attrs = getattr(container, "attrs", {}) or {}
                    st = attrs.get("State") or {}
                    status_str = str(getattr(container, "status", None) or st.get("Status") or "running").lower()
                    code_raw = st.get("ExitCode")
                    code_val = int(code_raw) if code_raw is not None else None
                    return status_str, code_val

                c_status, code_val = await asyncio.to_thread(_poll)
                await _flush_logs()
                if c_status in {"exited", "dead"}:
                    exit_code = 0 if code_val is None else code_val
                    break
                await asyncio.sleep(0.25)

            if exit_code is None:
                try:
                    await asyncio.to_thread(container.kill)
                except Exception:
                    pass
                await _flush_logs()
                raise RuntimeError(
                    f"Migration command '{command}' timed out after {timeout_seconds}s."
                )
            return exit_code, captured_lines
        finally:
            try:
                await asyncio.to_thread(container.remove, force=True)
            except Exception:
                pass

    async def start_deploy_service_container(
        self,
        *,
        project_id: str,
        deployment_id: str,
        release_id: str,
        service_name: str,
        subdomain: str,
        image_ref: str,
        network_name: str,
        stack: DetectedStack,
        env_vars: dict[str, str],
        memory_limit_mb: int,
        cpu_limit: float,
        scale_to_zero: bool,
        is_worker: bool = False,
        data_volume_name: str | None = None,
        port_override: int | None = None,
        aliases: list[str] | None = None,
    ) -> tuple[str, str]:
        """Create and start a hardened service container on `network_name`."""
        effective_runtime = self.ensure_runtime_policy()
        safe_svc = re.sub(r"[^a-z0-9-]+", "-", service_name.lower()).strip("-") or "app"
        cname = f"branchbox-deploy-{project_id}-{safe_svc}-{release_id}"
        mem_limit_str = f"{max(128, int(memory_limit_mb))}m"
        mem_bytes = max(128, int(memory_limit_mb)) * 1024 * 1024
        nano_cpus = max(100_000_000, int(round(float(cpu_limit) * 1_000_000_000)))
        app_port = port_override or stack.primary_web_port or (stack.services[0].port if stack.services else None) or 3000

        volumes_spec: dict[str, dict[str, str]] | None = None
        if data_volume_name:
            await self.ensure_data_volume(project_id=project_id, volume_name=data_volume_name)
            volumes_spec = {data_volume_name: {"bind": "/data", "mode": "rw"}}

        tmpfs_mounts = self._build_runtime_tmpfs(stack, is_persistent=False)
        ulimits = [
            Ulimit(
                name="nofile",
                soft=self.settings.sandbox_nofile_soft,
                hard=self.settings.sandbox_nofile_hard,
            )
        ]

        app_labels = {
            "branchbox.managed": "true",
            "branchbox.role": "deploy",
            "branchbox.service_type": "worker" if is_worker else "web",
            "branchbox.project_id": project_id,
            "branchbox.deployment_id": deployment_id,
            "branchbox.release_id": release_id,
            "branchbox.service_name": safe_svc,
            "branchbox.subdomain": subdomain,
            "branchbox.runtime": effective_runtime,
            "branchbox.created_at": str(int(time.time())),
        }
        if not is_worker and scale_to_zero and self.settings.sablier_enabled:
            app_labels["sablier.enable"] = "true"
            app_labels["sablier.group"] = project_id

        app_env = {
            **env_vars,
            "HOST": "0.0.0.0",
            "HOSTNAME": "0.0.0.0",
            "BRANCHBOX_PRODUCTION": "1",
            "NODE_ENV": "production",
            "BRANCHBOX_SERVICE_NAME": safe_svc,
        }
        if not is_worker:
            app_env["PORT"] = str(app_port)
        if stack.use_workspace_copy:
            app_env["BRANCHBOX_WORKSPACE_COPY"] = "1"
        apply_runtime_resource_env(app_env, stack, mem_bytes)
        if data_volume_name and "DATABASE_URL" not in app_env:
            app_env["DATABASE_URL"] = "file:/data/app.db"

        def _create_and_start() -> str:
            try:
                old = self.docker.containers.get(cname)
                old.remove(force=True)
            except NotFound:
                pass
            c_kwargs: dict[str, Any] = {
                "image": image_ref,
                "name": cname,
                "detach": True,
                "network": network_name,
                "runtime": effective_runtime,
                "read_only": True,
                "cap_drop": ["ALL"],
                "security_opt": ["no-new-privileges:true"],
                "mem_limit": mem_limit_str,
                "memswap_limit": mem_bytes,
                "nano_cpus": nano_cpus,
                "pids_limit": 256,
                "ulimits": ulimits,
                "tmpfs": tmpfs_mounts,
                "volumes": volumes_spec,
                "environment": app_env,
                "labels": app_labels,
                "restart_policy": {"Name": "unless-stopped"} if is_worker else {"Name": "no"},
            }
            if aliases:
                try:
                    c_kwargs["networking_config"] = self.docker.api.create_networking_config(
                        {network_name: self.docker.api.create_endpoint_config(aliases=aliases)}
                    )
                except Exception:
                    pass
            try:
                app_c = self.docker.containers.create(**c_kwargs)
            except TypeError:
                c_kwargs.pop("networking_config", None)
                app_c = self.docker.containers.create(**c_kwargs)
            if aliases and "networking_config" not in c_kwargs:
                # FakeDocker in unit tests doesn't inspect networking_config; ignore silently if already connected
                pass
            app_c.start()
            return str(app_c.id)

        cid = await asyncio.to_thread(_create_and_start)
        return cid, cname

    async def start_deploy_tap_container(
        self,
        *,
        project_id: str,
        deployment_id: str,
        release_id: str,
        subdomain: str,
        network_name: str,
        primary_upstream_host: str,
        primary_upstream_port: int,
        extra_mappings: list[tuple[int, str, int]] = (),
    ) -> tuple[str, str]:
        """Start one shared `runc` branchbox-tap proxy forwarding all public HTTP services in a project."""
        tap_cname = self.deploy_tap_container_name(project_id, release_id)
        tap_env = {
            "LISTEN_PORT": "8081",
            "UPSTREAM_HOST": primary_upstream_host,
            "UPSTREAM_PORT": str(primary_upstream_port),
            "SESSION_ID": f"deploy-{deployment_id}",
            "INSTANCE_ID": release_id,
            "BRANCH_SLUG": subdomain,
            "BRANCH_NAME": "production",
            "REDIS_URL": "",
            "PUBLIC_SCHEME": self.settings.public_scheme,
            "PRESERVE_APP_HEADERS": "true",
            "DISABLE_CAPTURE": "true",
        }
        if extra_mappings:
            tap_env["EXTRA_PORT_MAPPINGS"] = ",".join(
                f"{lp}:{uh}:{up}" for lp, uh, up in extra_mappings
            )

        tap_labels = {
            "traefik.enable": "false",
            "branchbox.managed": "true",
            "branchbox.role": "tap",
            "branchbox.project_id": project_id,
            "branchbox.deployment_id": deployment_id,
            "branchbox.release_id": release_id,
            "branchbox.subdomain": subdomain,
            "branchbox.runtime": "runc",
            "branchbox.created_at": str(int(time.time())),
        }

        def _start_tap() -> str:
            try:
                self.docker.images.get(self.settings.tap_image)
            except ImageNotFound as exc:
                raise SandboxStartupError(
                    f"Tap sidecar image '{self.settings.tap_image}' not found."
                ) from exc

            edge_net = self.settings.branchbox_network
            try:
                self.docker.networks.get(self.settings.branchbox_tap_edge_network)
                edge_net = self.settings.branchbox_tap_edge_network
            except NotFound:
                pass

            try:
                old = self.docker.containers.get(tap_cname)
                old.remove(force=True)
            except NotFound:
                pass
            tap_c = self.docker.containers.create(
                image=self.settings.tap_image,
                name=tap_cname,
                detach=True,
                network=edge_net,
                runtime="runc",
                read_only=True,
                cap_drop=["ALL"],
                security_opt=["no-new-privileges:true"],
                mem_limit=self.settings.tap_mem_limit,
                memswap_limit=parse_mem_limit_bytes(self.settings.tap_mem_limit),
                nano_cpus=self.settings.tap_nano_cpus,
                pids_limit=self.settings.tap_pids_limit,
                tmpfs={"/tmp": "rw,noexec,nosuid,nodev,mode=1777,size=16m"},
                environment=tap_env,
                labels=tap_labels,
            )
            try:
                self.docker.networks.get(network_name).connect(tap_c)
            except NotFound:
                pass
            tap_c.start()
            return str(tap_c.id)

        tap_cid = await asyncio.to_thread(_start_tap)
        return tap_cid, tap_cname

    async def stream_container_pty(
        self,
        container: docker.models.containers.Container,
        websocket: WebSocket,
        initial_cols: int = 80,
        initial_rows: int = 24,
        on_activity: Callable[[], Awaitable[None]] | None = None,
        persistent_workspace: bool = False,
    ) -> None:
        """Attach an interactive PTY session (tmux/bash/sh) to a sandbox container and bridge it to WebSocket."""
        cmd, pty_env, workdir = self.build_terminal_exec_config(
            persistent_workspace=persistent_workspace
        )

        def _create_exec():
            exec_res = self.docker.api.exec_create(
                container=container.id,
                cmd=cmd,
                stdin=True,
                stdout=True,
                stderr=True,
                tty=True,
                environment=pty_env,
                workdir=workdir,
            )
            exec_id = exec_res["Id"]
            sock = self.docker.api.exec_start(
                exec_id=exec_id,
                detach=False,
                tty=True,
                stream=True,
                socket=True,
            )
            return exec_id, sock

        exec_id, sock = await asyncio.to_thread(_create_exec)

        raw_sock = getattr(sock, "_sock", None)
        if raw_sock is None and hasattr(sock, "_response") and hasattr(sock._response, "fp"):
            raw_sock = getattr(sock._response.fp.raw, "_sock", None)

        if raw_sock is None:
            await websocket.send_text("\r\n\x1b[31m[BranchBox Terminal] Error: Unable to access container PTY socket.\x1b[0m\r\n")
            try:
                sock.close()
            except Exception as exc:
                logger.debug("Could not close PTY socket handle: %s", exc)
            return

        # Set initial dimensions
        try:
            await asyncio.to_thread(
                self.docker.api.exec_resize,
                exec_id,
                height=initial_rows,
                width=initial_cols,
            )
        except Exception as exc:
            logger.debug("Initial PTY resize failed: %s", exc)

        raw_sock.setblocking(False)
        loop = asyncio.get_running_loop()

        async def reader() -> None:
            try:
                while True:
                    chunk = await loop.sock_recv(raw_sock, 4096)
                    if not chunk:
                        await websocket.send_text("\r\n\x1b[33m\r\n[BranchBox Terminal] Process completed.\x1b[0m\r\n")
                        break
                    await websocket.send_text(chunk.decode("utf-8", errors="replace"))
            except (asyncio.CancelledError, ConnectionResetError, OSError):
                pass

        last_activity_ts = 0.0

        async def _touch_activity() -> None:
            nonlocal last_activity_ts
            if on_activity is None:
                return
            now = time.monotonic()
            if (now - last_activity_ts) < self.settings.activity_heartbeat_seconds:
                return
            last_activity_ts = now
            try:
                await on_activity()
            except Exception as exc:
                logger.debug("Terminal activity callback failed: %s", exc)

        async def writer() -> None:
            try:
                while True:
                    msg = await websocket.receive()
                    text_data = msg.get("text")
                    bytes_data = msg.get("bytes")
                    if text_data is not None:
                        if text_data.startswith("{") and '"type"' in text_data:
                            try:
                                ctrl = json.loads(text_data)
                                if ctrl.get("type") == "resize":
                                    c = int(ctrl.get("cols", 0))
                                    r = int(ctrl.get("rows", 0))
                                    if c > 0 and r > 0:
                                        await asyncio.to_thread(
                                            self.docker.api.exec_resize,
                                            exec_id,
                                            height=r,
                                            width=c,
                                        )
                                    continue
                                elif ctrl.get("type") in ("input", "stdin"):
                                    inp = ctrl.get("data", "")
                                    if inp:
                                        await _touch_activity()
                                        await loop.sock_sendall(
                                            raw_sock, inp.encode("utf-8", errors="replace")
                                        )
                                    continue
                            except Exception as exc:
                                logger.debug("Ignoring malformed terminal control message: %s", exc)
                        await _touch_activity()
                        await loop.sock_sendall(raw_sock, text_data.encode("utf-8", errors="replace"))
                    elif bytes_data is not None:
                        await _touch_activity()
                        await loop.sock_sendall(raw_sock, bytes_data)
            except (WebSocketDisconnect, asyncio.CancelledError):
                pass

        reader_task = asyncio.create_task(reader())
        writer_task = asyncio.create_task(writer())

        try:
            done, pending = await asyncio.wait(
                {reader_task, writer_task},
                return_when=asyncio.FIRST_COMPLETED,
            )
            for t in pending:
                t.cancel()
            await asyncio.gather(*pending, return_exceptions=True)
            for t in done:
                task_exc = t.exception()
                if task_exc and not isinstance(task_exc, (WebSocketDisconnect, asyncio.CancelledError)):
                    logger.debug("Terminal task ended with error: %s", task_exc)
        finally:
            try:
                sock.close()
            except Exception as close_exc:
                logger.debug("Could not close PTY socket on teardown: %s", close_exc)
            try:
                await websocket.close()
            except Exception as ws_exc:
                logger.debug("Could not close terminal WebSocket on teardown: %s", ws_exc)
