from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import logging
import os
import re
import secrets
import shutil
import subprocess
import tempfile
import time
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import docker
import httpx
from docker.errors import ImageNotFound, NotFound
from fastapi import HTTPException, status
from redis.asyncio import Redis
from sqlalchemy import func, select
from sqlalchemy.orm import selectinload

from app.config import Settings
from app.db import DatabaseManager
from app.models import (
    CustomDomain,
    Deployment,
    DeploymentRelease,
    Project,
    ProjectService as ProjectServiceRow,
    ensure_utc,
    utcnow,
)
from app.schemas import (
    CustomDomainCreateRequest,
    CustomDomainListResponse,
    CustomDomainResponse,
    CustomDomainVerifyResponse,
    DeleteCustomDomainResponse,
    DeleteDeploymentResponse,
    DeploymentDetailResponse,
    DeploymentLogsResponse,
    DeploymentMetricsResponse,
    DeploymentReleaseResponse,
    DeploymentReleaseServiceState,
    DeploymentReleaseStatus,
    DeploymentResponse,
    DeploymentRollbackRequest,
    DeploymentStatus,
    DeploymentUpdateRequest,
    DeployMode,
    DeployProjectRequest,
    DetectedStack,
    DiagnosticDetail,
    GitHubWebhookResponse,
    HostingMode,
    ManualRuntime,
    ProjectDeploymentsResponse,
    ProjectServiceInput,
    ProjectServiceResponse,
    ServiceType,
    SessionOverrides,
    SourceMode,
    SubdomainCheckResponse,
    validate_env_mapping,
    validate_safe_route_prefix,
)
from app.services.auth_service import AuthPrincipal, enforce_resource_owner
from app.services.builder import copy_static_tree
from app.services.diagnostics import classify_failure
from app.services.domain_service import DnsLookupFn, lookup_dns_records, validate_custom_domain
from app.services.env_hydrator import hydrate_env_file, mask_secrets
from app.services.github_service import resolve_clone_source, validate_branch_name
from app.services.health_prober import (
    DeployStartupError,
    check_tcp_port,
    discover_listening_ports_in_container,
    verify_live_public_http,
    wait_for_deploy_ready,
    wait_for_worker_stable,
)
from app.services.manual_builder import (
    build_manual_detected_stack,
    validate_manual_deploy_config,
)
from app.services.migrations import detect_staged_release_command
from app.services.preflight_scanner import detect_sqlite_usage
from app.services.project_service import ProjectService
from app.services.repo_cache import fast_clone_with_mirror_cache
from app.services.sandbox_manager import SandboxManager, SandboxStartupError
from app.services.session_orchestrator import SessionOrchestrator
from app.services.sqlite_runtime import default_sqlite_database_url

logger = logging.getLogger("branchbox.deploy")

_SUBDOMAIN_LABEL_RE = re.compile(r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?$")
_SUBDOMAIN_CLEAN_RE = re.compile(r"[^a-z0-9-]+")
_RESERVED_SUBDOMAINS = frozenset(
    {
        "admin",
        "api",
        "app",
        "apps",
        "auth",
        "branchbox",
        "dashboard",
        "internal",
        "localhost",
        "mail",
        "ns1",
        "ns2",
        "preview",
        "root",
        "static",
        "traefik",
        "ws",
        "wss",
        "www",
    }
)


def normalize_subdomain_candidate(raw: str, *, fallback: str = "app") -> str:
    cleaned = _SUBDOMAIN_CLEAN_RE.sub("-", (raw or "").strip().lower()).strip("-")
    cleaned = cleaned[:48].strip("-")
    if not cleaned or len(cleaned) < 2:
        cleaned = fallback
    if cleaned in _RESERVED_SUBDOMAINS:
        cleaned = f"{cleaned}-{secrets.token_hex(2)}"
    return cleaned


def validate_explicit_subdomain(raw: str) -> str:
    cand = (raw or "").strip().lower()
    if not _SUBDOMAIN_LABEL_RE.match(cand):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=(
                "Subdomain must be 1–63 lowercase alphanumeric/hyphen characters "
                "and cannot start or end with a hyphen."
            ),
        )
    if cand in _RESERVED_SUBDOMAINS:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=f"Subdomain '{cand}' is reserved by the platform.",
        )
    return cand


_HASH_SKIP_DIRS = frozenset(
    {
        ".git",
        "node_modules",
        ".next",
        ".nuxt",
        "dist",
        "build",
        "__pycache__",
        ".venv",
        "venv",
        ".cache",
        "target",
    }
)


class _MigrationStageError(RuntimeError):
    """Internal marker so failed release commands classify under failing_stage='migrate'."""


def compute_service_content_hash(
    src_dir: Path,
    *,
    root_dir: str = ".",
    service_cfg: dict[str, Any] | None = None,
    public_env: dict[str, str] | None = None,
    secret_keys: list[str] | tuple[str, ...] = (),
) -> str:
    """Compute a deterministic hash for one service directory + build configuration."""
    clean_root = (root_dir or ".").strip().strip("/")
    target = src_dir.resolve() if not clean_root or clean_root == "." else (src_dir / clean_root).resolve()
    h = hashlib.sha256()
    h.update(clean_root.encode("utf-8"))
    h.update(b"\x00")
    h.update(json.dumps(service_cfg or {}, sort_keys=True, default=str).encode("utf-8"))
    h.update(b"\x00")
    h.update(json.dumps(public_env or {}, sort_keys=True).encode("utf-8"))
    h.update(b"\x00")
    h.update(json.dumps(sorted(secret_keys)).encode("utf-8"))
    if target.is_dir():
        for dirpath, dirnames, filenames in os.walk(target):
            dirnames[:] = sorted(d for d in dirnames if d not in _HASH_SKIP_DIRS)
            for fname in sorted(filenames):
                fpath = Path(dirpath) / fname
                if fpath.is_symlink() or not fpath.is_file():
                    continue
                try:
                    rel = fpath.relative_to(target).as_posix()
                    data = fpath.read_bytes()
                except OSError:
                    continue
                h.update(rel.encode("utf-8"))
                h.update(b":")
                h.update(hashlib.sha256(data).digest())
    return h.hexdigest()[:24]


def _atomic_write_text(target_path: Path, content: str, *, mode: int = 0o644) -> None:
    target_path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{target_path.name}.",
        suffix=".tmp",
        dir=str(target_path.parent),
    )
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(content)
            fh.flush()
            os.fsync(fh.fileno())
        os.chmod(tmp_path, mode)
        os.replace(tmp_path, target_path)
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise


def _yaml_quote(value: str) -> str:
    return json.dumps(value)


class DeployService:
    """Manages immutable production deployments, blue-green cutovers, and instant rollbacks."""

    def __init__(
        self,
        *,
        settings: Settings,
        db: DatabaseManager,
        project_service: ProjectService,
        orchestrator: SessionOrchestrator,
        sandbox_manager: SandboxManager,
        docker_client: docker.DockerClient,
        redis_client: Redis | None = None,
        dns_lookup: DnsLookupFn | None = None,
        tenant_infra: Any | None = None,
    ) -> None:
        self.settings = settings
        self.db = db
        self.project_service = project_service
        self.orchestrator = orchestrator
        self.sandbox_manager = sandbox_manager
        self.docker = docker_client
        self.redis = redis_client
        self.dns_lookup: DnsLookupFn = dns_lookup or lookup_dns_records
        self.tenant_infra = tenant_infra
        self._deploy_locks: dict[str, asyncio.Lock] = {}
        self._release_logs: dict[str, list[str]] = {}
        self._release_stages: dict[str, str] = {}
        self._release_subscribers: dict[str, list[asyncio.Queue[dict[str, Any]]]] = {}
        self._deploy_tasks: dict[str, asyncio.Task[None]] = {}
        self._log_flush_times: dict[str, float] = {}

    def _get_lock(self, project_id: str) -> asyncio.Lock:
        lock = self._deploy_locks.get(project_id)
        if lock is None:
            lock = asyncio.Lock()
            self._deploy_locks[project_id] = lock
        return lock

    async def stop_background_tasks(self) -> None:
        tasks = list(self._deploy_tasks.values())
        for t in tasks:
            if not t.done():
                t.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        self._deploy_tasks.clear()

    @staticmethod
    def _classify_stage_from_log_line(line: str, current_stage: str) -> str | None:
        low = line.lower()
        if current_stage in {"detecting", "building"} and any(
            tok in low
            for tok in (
                "pnpm install",
                "npm ci",
                "npm install",
                "yarn install",
                "pip install",
                "uv pip install",
                "uv sync",
                "bun install",
                "[install]",
            )
        ):
            return "installing"
        if current_stage in {"building", "migrating"} and "[migrate]" in low:
            return "migrating"
        if current_stage in {"starting", "verifying"} and "[verify]" in low:
            return "verifying"
        if current_stage == "installing" and any(
            tok in low
            for tok in (
                "bb_node_build",
                "next build",
                "vite build",
                "astro build",
                "pnpm run build",
                "npm run build",
                "yarn build",
                "[static-html]",
                "[static-spa]",
                "exporting layers",
                "writing config",
                "[auto-heal]",
            )
        ):
            return "building"
        return None

    async def _emit_release_event(
        self,
        release_id: str,
        *,
        line: str | None = None,
        stage: str | None = None,
        status_val: str | None = None,
        error: str | None = None,
        diagnostic: DiagnosticDetail | None = None,
        done: bool = False,
        secret_values: list[str] | tuple[str, ...] = (),
    ) -> None:
        safe_line: str | None = None
        if line is not None:
            safe_line = mask_secrets(line, secret_values)
            buf = self._release_logs.setdefault(release_id, [])
            buf.append(safe_line)
            if len(buf) > 500:
                del buf[: len(buf) - 500]
        if stage is not None:
            self._release_stages[release_id] = stage

        event_payload: dict[str, Any] = {
            "type": "done" if done else ("line" if safe_line is not None else "stage"),
            "release_id": release_id,
            "stage": stage or self._release_stages.get(release_id, "building"),
            "status": status_val,
            "line": safe_line,
            "error": mask_secrets(error, secret_values) if error else None,
            "diagnostic": diagnostic.model_dump() if diagnostic is not None else None,
            "done": done,
        }
        if self.redis is not None:
            try:
                if safe_line is not None:
                    list_key = f"bb:deploy:logs:{release_id}"
                    await self.redis.rpush(list_key, safe_line)
                    await self.redis.ltrim(list_key, -500, -1)
                    await self.redis.expire(list_key, 3600)
                await self.redis.publish(f"bb:deploy:stream:{release_id}", json.dumps(event_payload))
            except Exception:
                pass
        for q in list(self._release_subscribers.get(release_id, ())):
            try:
                q.put_nowait(event_payload)
            except asyncio.QueueFull:
                q.get_nowait()
                q.put_nowait(event_payload)

    async def _flush_release_logs_to_db(
        self,
        release_id: str,
        *,
        stage: str | None = None,
    ) -> None:
        lines = self._release_logs.get(release_id, [])
        joined = "\n".join(lines[-500:]) if lines else None
        async with self.db.session() as db_session:
            async with db_session.begin():
                rel_row = (
                    await db_session.execute(
                        select(DeploymentRelease).where(DeploymentRelease.id == release_id)
                    )
                ).scalar_one_or_none()
                if rel_row is None:
                    return
                if joined is not None:
                    rel_row.logs_text = joined
                if stage is not None:
                    rel_row.build_stage = stage

    def _deployment_url(self, domain: str) -> str:
        return f"{self.settings.public_scheme}://{domain}"

    def _live_route_file(self, project_id: str) -> Path:
        return self.settings.traefik_dynamic_dir / f"deploy-{project_id}.yml"

    def _probe_route_file(self, release_id: str) -> Path:
        return self.settings.traefik_dynamic_dir / f"_probe-{release_id}.yml"

    @staticmethod
    def _probe_router_name(release_id: str) -> str:
        return f"probe-{release_id}"

    @staticmethod
    def _probe_host_header(release_id: str) -> str:
        return f"_probe-{release_id}.internal"

    def _write_probe_route(self, release_id: str, tap_cname: str, *, tap_port: int = 8081) -> None:
        router_name = self._probe_router_name(release_id)
        host_header = self._probe_host_header(release_id)
        probe_ep = "internal_probe" if ":8089" in self.settings.traefik_proxy_url else "web"
        svc_name = f"{router_name}-svc"
        yaml_body = "\n".join(
            [
                "http:",
                "  routers:",
                f"    {router_name}:",
                "      entryPoints:",
                f"        - {probe_ep}",
                f"      rule: {_yaml_quote(f'Host(`{host_header}`)')}",
                f"      service: {_yaml_quote(svc_name)}",
                "  services:",
                f"    {svc_name}:",
                "      loadBalancer:",
                "        servers:",
                f"          - url: {_yaml_quote(f'http://{tap_cname}:{tap_port}')}",
                "",
            ]
        )
        _atomic_write_text(self._probe_route_file(release_id), yaml_body)

    def _write_multiservice_live_route(
        self,
        *,
        project_id: str,
        domain: str,
        routes: list[dict[str, Any]],
        custom_domains: list[str] | None = None,
        scale_to_zero: bool = False,
        idle_timeout_seconds: int = 900,
        sablier_containers: list[str] | None = None,
    ) -> None:
        """Write priority-ordered single-origin Traefik path-prefix routes (e.g. `/api` vs `/`)."""
        base_router = f"deploy-{project_id}"
        use_https = self.settings.public_scheme == "https"
        entrypoint = "websecure" if use_https else "web"
        deploy_domain = self.settings.deploy_base_domain
        sablier_mw = f"sablier-{base_router}"
        attach_sablier = bool(
            scale_to_zero and self.settings.sablier_enabled and sablier_containers
        )

        ordered_routes = sorted(
            routes,
            key=lambda item: (
                0 if (item.get("prefix") or "/") != "/" else 1,
                -len(str(item.get("prefix") or "/")),
                str(item.get("name") or ""),
            ),
        )
        if not ordered_routes:
            self._remove_route_file(self._live_route_file(project_id))
            return

        router_lines: list[str] = ["http:", "  routers:"]
        mw_lines: list[str] = []
        svc_lines: list[str] = ["  services:"]
        primary_svc_assigned = False

        for r_idx, rt in enumerate(ordered_routes):
            r_name = re.sub(r"[^a-zA-Z0-9_-]+", "-", str(rt.get("name") or f"svc{r_idx}")).strip("-") or f"svc{r_idx}"
            prefix = str(rt.get("prefix") or "/").strip() or "/"
            if not prefix.startswith("/"):
                prefix = f"/{prefix}"
            priority = 10 if prefix == "/" else (100 + len(prefix))
            svc_name = (
                f"{base_router}-svc"
                if (prefix == "/" or (not primary_svc_assigned and r_idx == len(ordered_routes) - 1))
                else f"{base_router}-svc-{r_name}"
            )
            if svc_name == f"{base_router}-svc":
                primary_svc_assigned = True

            is_static_rt = bool(rt.get("static_project_key"))
            static_mw = f"static-hdr-{base_router}-{r_name}"
            active_mws: list[str] = []
            if is_static_rt:
                active_mws.append(static_mw)
                mw_lines.extend(
                    [
                        f"    {static_mw}:",
                        "      headers:",
                        "        customRequestHeaders:",
                        f"          X-BranchBox-Project: {_yaml_quote(str(rt['static_project_key']))}",
                    ]
                )
            elif attach_sablier:
                active_mws.append(sablier_mw)

            def _rule_for(host: str) -> str:
                if prefix == "/":
                    return f"Host(`{host}`)"
                return f"Host(`{host}`) && PathPrefix(`{prefix}`)"

            router_id = f"{base_router}-{r_name}"
            router_lines.extend(
                [
                    f"    {router_id}:",
                    "      entryPoints:",
                    f"        - {entrypoint}",
                    f"      rule: {_yaml_quote(_rule_for(domain))}",
                    f"      priority: {priority}",
                    f"      service: {_yaml_quote(svc_name)}",
                ]
            )
            if active_mws:
                router_lines.append("      middlewares:")
                for mw in active_mws:
                    router_lines.append(f"        - {_yaml_quote(mw)}")
            if use_https:
                router_lines.extend(
                    [
                        "      tls:",
                        "        certResolver: letsencrypt",
                        "        domains:",
                        f"          - main: {_yaml_quote(deploy_domain)}",
                        "            sans:",
                        f"              - {_yaml_quote(f'*.{deploy_domain}')}",
                    ]
                )
                if ":8089" in self.settings.traefik_proxy_url:
                    router_lines.extend(
                        [
                            f"    {router_id}-probe:",
                            "      entryPoints:",
                            "        - internal_probe",
                            f"      rule: {_yaml_quote(_rule_for(domain))}",
                            f"      priority: {priority}",
                            f"      service: {_yaml_quote(svc_name)}",
                        ]
                    )
                    if is_static_rt:
                        router_lines.extend(
                            [
                                "      middlewares:",
                                f"        - {_yaml_quote(static_mw)}",
                            ]
                        )

            for cd_idx, cd_domain in enumerate(custom_domains or []):
                cd_router = f"{router_id}-cd-{cd_idx}"
                router_lines.extend(
                    [
                        f"    {cd_router}:",
                        "      entryPoints:",
                        f"        - {entrypoint}",
                        f"      rule: {_yaml_quote(_rule_for(cd_domain))}",
                        f"      priority: {priority}",
                        f"      service: {_yaml_quote(svc_name)}",
                    ]
                )
                if active_mws:
                    router_lines.append("      middlewares:")
                    for mw in active_mws:
                        router_lines.append(f"        - {_yaml_quote(mw)}")
                if use_https:
                    router_lines.extend(
                        [
                            "      tls:",
                            "        certResolver: letsencrypt_http",
                        ]
                    )

            svc_lines.extend(
                [
                    f"    {svc_name}:",
                    "      loadBalancer:",
                    "        servers:",
                    f"          - url: {_yaml_quote(str(rt['target_url']))}",
                ]
            )

        if attach_sablier and sablier_containers:
            joined_names = ",".join(sablier_containers)
            mw_lines.extend(
                [
                    f"    {sablier_mw}:",
                    "      plugin:",
                    "        sablier:",
                    f"          sablierUrl: {_yaml_quote(self.settings.sablier_url)}",
                    f"          names: {_yaml_quote(joined_names)}",
                    f"          sessionDuration: {_yaml_quote(f'{idle_timeout_seconds}s')}",
                ]
            )
            if self.settings.sablier_strategy == "blocking":
                mw_lines.extend(
                    [
                        "          blocking:",
                        f"            timeout: {_yaml_quote(f'{self.settings.sablier_blocking_timeout_seconds}s')}",
                    ]
                )
            else:
                mw_lines.extend(
                    [
                        "          dynamic:",
                        f"            displayName: {_yaml_quote(domain)}",
                        "            theme: \"ghost\"",
                        "            showDetails: true",
                        "            refreshFrequency: \"2s\"",
                    ]
                )

        all_lines = router_lines + (["  middlewares:", *mw_lines] if mw_lines else []) + svc_lines + [""]
        _atomic_write_text(self._live_route_file(project_id), "\n".join(all_lines))

    def _write_live_deploy_route(
        self,
        *,
        project_id: str,
        domain: str,
        tap_cname: str,
        custom_domains: list[str] | None = None,
        scale_to_zero: bool = False,
        idle_timeout_seconds: int = 900,
        app_container_name: str | None = None,
        static_project_id: str | None = None,
    ) -> None:
        router_name = f"deploy-{project_id}"
        svc_name = f"{router_name}-svc"
        sablier_mw = f"sablier-{router_name}"
        static_hdr_mw = f"static-hdr-{router_name}"
        is_static = bool(static_project_id)
        attach_sablier = bool(
            not is_static and scale_to_zero and self.settings.sablier_enabled and app_container_name
        )
        use_https = self.settings.public_scheme == "https"
        entrypoint = "websecure" if use_https else "web"
        target_url = (
            self.settings.static_host_url.rstrip("/")
            if is_static
            else f"http://{tap_cname}:8081"
        )
        active_mws: list[str] = []
        if is_static:
            active_mws.append(static_hdr_mw)
        elif attach_sablier:
            active_mws.append(sablier_mw)

        lines = [
            "http:",
            "  routers:",
            f"    {router_name}:",
            "      entryPoints:",
            f"        - {entrypoint}",
            f"      rule: {_yaml_quote(f'Host(`{domain}`)')}",
            f"      service: {_yaml_quote(svc_name)}",
        ]
        if active_mws:
            lines.append("      middlewares:")
            for mw in active_mws:
                lines.append(f"        - {_yaml_quote(mw)}")
        if use_https:
            deploy_domain = self.settings.deploy_base_domain
            lines.extend(
                [
                    "      tls:",
                    "        certResolver: letsencrypt",
                    "        domains:",
                    f"          - main: {_yaml_quote(deploy_domain)}",
                    "            sans:",
                    f"              - {_yaml_quote(f'*.{deploy_domain}')}",
                ]
            )
            if ":8089" in self.settings.traefik_proxy_url:
                lines.extend(
                    [
                        f"    {router_name}-probe:",
                        "      entryPoints:",
                        "        - internal_probe",
                        f"      rule: {_yaml_quote(f'Host(`{domain}`)')}",
                        f"      service: {_yaml_quote(svc_name)}",
                    ]
                )
                if is_static:
                    lines.extend(
                        [
                            "      middlewares:",
                            f"        - {_yaml_quote(static_hdr_mw)}",
                        ]
                    )
        for idx, cd_domain in enumerate(custom_domains or []):
            cd_router = f"{router_name}-cd-{idx}"
            lines.extend(
                [
                    f"    {cd_router}:",
                    "      entryPoints:",
                    f"        - {entrypoint}",
                    f"      rule: {_yaml_quote(f'Host(`{cd_domain}`)')}",
                    f"      service: {_yaml_quote(svc_name)}",
                ]
            )
            if active_mws:
                lines.append("      middlewares:")
                for mw in active_mws:
                    lines.append(f"        - {_yaml_quote(mw)}")
            if use_https:
                lines.extend(
                    [
                        "      tls:",
                        "        certResolver: letsencrypt_http",
                    ]
                )

        if is_static and static_project_id:
            lines.extend(
                [
                    "  middlewares:",
                    f"    {static_hdr_mw}:",
                    "      headers:",
                    "        customRequestHeaders:",
                    f"          X-BranchBox-Project: {_yaml_quote(static_project_id)}",
                ]
            )
        elif attach_sablier and app_container_name:
            lines.extend(
                [
                    "  middlewares:",
                    f"    {sablier_mw}:",
                    "      plugin:",
                    "        sablier:",
                    f"          sablierUrl: {_yaml_quote(self.settings.sablier_url)}",
                    f"          names: {_yaml_quote(app_container_name)}",
                    f"          sessionDuration: {_yaml_quote(f'{idle_timeout_seconds}s')}",
                ]
            )
            if self.settings.sablier_strategy == "blocking":
                lines.extend(
                    [
                        "          blocking:",
                        f"            timeout: {_yaml_quote(f'{self.settings.sablier_blocking_timeout_seconds}s')}",
                    ]
                )
            else:
                lines.extend(
                    [
                        "          dynamic:",
                        f"            displayName: {_yaml_quote(domain)}",
                        "            theme: \"ghost\"",
                        "            showDetails: true",
                        "            refreshFrequency: \"2s\"",
                    ]
                )

        lines.extend(
            [
                "  services:",
                f"    {svc_name}:",
                "      loadBalancer:",
                "        servers:",
                f"          - url: {_yaml_quote(target_url)}",
                "",
            ]
        )
        _atomic_write_text(self._live_route_file(project_id), "\n".join(lines))

    async def _list_verified_domain_names(self, project_id: str) -> list[str]:
        async with self.db.session() as db_session:
            rows = (
                await db_session.execute(
                    select(CustomDomain.domain)
                    .where(
                        CustomDomain.project_id == project_id,
                        CustomDomain.verified.is_(True),
                    )
                    .order_by(CustomDomain.created_at.asc())
                )
            ).scalars().all()
        return [str(r) for r in rows]

    async def _sync_live_deploy_route(self, project_id: str) -> None:
        async with self.db.session() as db_session:
            dep = (
                await db_session.execute(
                    select(Deployment)
                    .options(selectinload(Deployment.releases))
                    .where(Deployment.project_id == project_id)
                )
            ).scalar_one_or_none()
            verified_domains = (
                await db_session.execute(
                    select(CustomDomain.domain)
                    .where(
                        CustomDomain.project_id == project_id,
                        CustomDomain.verified.is_(True),
                    )
                    .order_by(CustomDomain.created_at.asc())
                )
            ).scalars().all()

        if dep is None or not dep.active_release_id or dep.status in {"stopped", "failed", "pending"} or dep.service_type == "worker":
            self._remove_route_file(self._live_route_file(project_id))
            return

        active_rel = next((r for r in dep.releases if r.id == dep.active_release_id), None)
        if active_rel is None:
            self._remove_route_file(self._live_route_file(project_id))
            return

        domain = dep.domain or f"{dep.subdomain}.{self.settings.deploy_base_domain}"
        parsed_states = self._parse_release_service_states_raw(active_rel)
        if len(parsed_states) >= 2:
            tap_cname = active_rel.tap_container_name or self.sandbox_manager.deploy_tap_container_name(
                project_id, active_rel.id
            )
            routes = self._build_routes_from_service_states(
                project_id=project_id,
                service_states=parsed_states,
                tap_cname=tap_cname,
            )
            if not routes:
                self._remove_route_file(self._live_route_file(project_id))
                return
            sablier_containers = [
                str(s["container_name"])
                for s in parsed_states
                if s.get("service_type") == "web" and s.get("container_name")
            ]
            self._write_multiservice_live_route(
                project_id=project_id,
                domain=domain,
                custom_domains=[str(d) for d in verified_domains],
                routes=routes,
                scale_to_zero=bool(dep.scale_to_zero),
                idle_timeout_seconds=dep.idle_timeout_seconds,
                sablier_containers=sablier_containers,
            )
            return

        if dep.service_type == "static":
            self._write_live_deploy_route(
                project_id=project_id,
                domain=domain,
                tap_cname="",
                custom_domains=[str(d) for d in verified_domains],
                scale_to_zero=False,
                static_project_id=project_id,
            )
            return

        tap_cname = active_rel.tap_container_name or self.sandbox_manager.deploy_tap_container_name(
            project_id, active_rel.id
        )
        app_cname = active_rel.container_name or self.sandbox_manager.deploy_container_name(
            project_id, active_rel.id
        )
        self._write_live_deploy_route(
            project_id=project_id,
            domain=domain,
            tap_cname=tap_cname,
            custom_domains=[str(d) for d in verified_domains],
            scale_to_zero=bool(dep.scale_to_zero),
            idle_timeout_seconds=dep.idle_timeout_seconds,
            app_container_name=app_cname,
        )

    def _remove_route_file(self, path: Path) -> None:
        try:
            path.unlink(missing_ok=True)
        except OSError as exc:
            logger.debug("Could not unlink Traefik route file %s: %s", path, exc)

    @staticmethod
    def _parse_release_service_states_raw(rel: DeploymentRelease) -> list[dict[str, Any]]:
        raw = getattr(rel, "service_states_json", None)
        if not raw:
            return []
        try:
            data = json.loads(raw)
        except Exception:
            return []
        return [item for item in data if isinstance(item, dict)] if isinstance(data, list) else []

    def _build_routes_from_service_states(
        self,
        *,
        project_id: str,
        service_states: list[dict[str, Any]],
        tap_cname: str,
    ) -> list[dict[str, Any]]:
        routes: list[dict[str, Any]] = []
        next_extra_port = 8082
        primary_assigned = False
        # Assign 8081 to the '/' service (or first web service), then 8082+ to others matching start_deploy_tap_container
        web_states = [s for s in service_states if s.get("service_type") == "web"]
        primary_web = next((s for s in web_states if (s.get("route_prefix") or "/") == "/"), None)
        if primary_web is None and web_states:
            primary_web = web_states[0]

        for st in service_states:
            svc_type = st.get("service_type")
            if svc_type == "worker":
                continue
            prefix = str(st.get("route_prefix") or "/").strip() or "/"
            if svc_type == "static":
                routes.append(
                    {
                        "name": st.get("name") or "static",
                        "prefix": prefix,
                        "target_url": self.settings.static_host_url.rstrip("/"),
                        "static_project_key": f"{project_id}__{st.get('name') or 'static'}",
                    }
                )
            elif svc_type == "web":
                tap_port = st.get("tap_port")
                if not isinstance(tap_port, int):
                    if not primary_assigned and primary_web is not None and st.get("name") == primary_web.get("name"):
                        tap_port = 8081
                        primary_assigned = True
                    else:
                        tap_port = next_extra_port
                        next_extra_port += 1
                routes.append(
                    {
                        "name": st.get("name") or "web",
                        "prefix": prefix,
                        "target_url": f"http://{tap_cname}:{tap_port}",
                    }
                )
        return routes

    @staticmethod
    def _service_to_response(svc: ProjectServiceRow) -> ProjectServiceResponse:
        svc_type: ServiceType = (
            svc.service_type  # type: ignore[assignment]
            if svc.service_type in {"web", "static", "worker"}
            else "web"
        )
        return ProjectServiceResponse(
            id=svc.id,
            project_id=svc.project_id,
            name=svc.name,
            root_dir=svc.root_dir or ".",
            service_type=svc_type,
            route_prefix=svc.route_prefix,
            framework_preset=svc.framework_preset,
            install_cmd=svc.install_cmd,
            build_cmd=svc.build_cmd,
            start_cmd=svc.start_cmd,
            output_dir=svc.output_dir,
            release_command=svc.release_command,
            detected_port=svc.detected_port,
            sort_order=svc.sort_order or 0,
        )

    @staticmethod
    def _release_to_response(rel: DeploymentRelease) -> DeploymentReleaseResponse:
        diag: DiagnosticDetail | None = None
        if rel.diagnostic_json:
            try:
                diag = DiagnosticDetail.model_validate(json.loads(rel.diagnostic_json))
            except Exception:
                diag = None
        rel_status: DeploymentReleaseStatus = (
            rel.status  # type: ignore[assignment]
            if rel.status in {"building", "starting", "live", "superseded", "stopped", "failed"}
            else "failed"
        )
        svc_states: list[DeploymentReleaseServiceState] = []
        for raw_item in DeployService._parse_release_service_states_raw(rel):
            try:
                svc_states.append(DeploymentReleaseServiceState.model_validate(raw_item))
            except Exception:
                continue
        return DeploymentReleaseResponse(
            id=rel.id,
            deployment_id=rel.deployment_id,
            project_id=rel.project_id,
            version=rel.version,
            commit_sha=rel.commit_sha,
            image_ref=rel.image_ref,
            static_path=rel.static_path,
            status=rel_status,
            container_id=rel.container_id,
            network_name=rel.network_name,
            port=rel.port,
            build_duration_ms=rel.build_duration_ms,
            diagnostic=diag,
            error=rel.error,
            branch=rel.branch,
            commit_message=rel.commit_message,
            trigger_type=rel.trigger_type or "manual",
            build_stage=rel.build_stage or (
                "live" if rel_status == "live" else "failed" if rel_status == "failed" else "queued"
            ),
            logs_tail=[ln for ln in (rel.logs_text or "").splitlines()[-60:] if ln],
            services=svc_states,
            created_at=(ensure_utc(rel.created_at) or utcnow()).isoformat(),
            deployed_at=ensure_utc(rel.deployed_at).isoformat() if rel.deployed_at else None,
        )

    def _deployment_to_response(
        self,
        dep: Deployment,
        releases: list[DeploymentRelease],
        *,
        project: Project | None = None,
    ) -> DeploymentResponse:
        svc_type: ServiceType = (
            dep.service_type  # type: ignore[assignment]
            if getattr(dep, "service_type", "web") in {"web", "static", "worker"}
            else "web"
        )
        domain = dep.domain or f"{dep.subdomain}.{self.settings.deploy_base_domain}"
        dep_status: DeploymentStatus = (
            dep.status  # type: ignore[assignment]
            if dep.status in {"pending", "building", "starting", "live", "sleeping", "stopped", "failed"}
            else "pending"
        )
        sorted_releases = sorted(releases, key=lambda r: r.version, reverse=True)
        proj_services: list[ProjectServiceResponse] = []
        if project is not None:
            raw_services = list(getattr(project, "services", []) or [])
            raw_services.sort(key=lambda s: (s.sort_order or 0, s.created_at or utcnow()))
            proj_services = [self._service_to_response(s) for s in raw_services]
        eff_deploy_mode: DeployMode = "manual"
        raw_runtime = str(
            getattr(dep, "runtime", None)
            or (getattr(project, "runtime", None) if project is not None else None)
            or "node20"
        )
        eff_runtime: ManualRuntime = (
            raw_runtime  # type: ignore[assignment]
            if raw_runtime in {"node20", "python312", "polyglot", "static", "dockerfile"}
            else "node20"
        )
        eff_df_path = getattr(dep, "dockerfile_path", None)
        if eff_df_path is None and project is not None:
            eff_df_path = getattr(project, "dockerfile_path", "Dockerfile")
        eff_app_port = int(
            getattr(dep, "app_port", None)
            or (getattr(project, "app_port", None) if project is not None else None)
            or 3000
        )
        eff_hc_path = str(
            getattr(dep, "healthcheck_path", None)
            or (getattr(project, "healthcheck_path", None) if project is not None else None)
            or "/"
        )
        raw_source_mode = str(
            getattr(dep, "source_mode", None)
            or (getattr(project, "source_mode", None) if project is not None else None)
            or "git"
        )
        eff_source_mode: SourceMode = "workspace" if raw_source_mode == "workspace" else "git"
        raw_hosting_mode = str(
            getattr(dep, "hosting_mode", None)
            or (getattr(project, "hosting_mode", None) if project is not None else None)
            or ("scale_to_zero" if dep.scale_to_zero else "always_on")
        )
        eff_hosting_mode: HostingMode = "always_on" if raw_hosting_mode == "always_on" else "scale_to_zero"
        eff_idle_mins = max(
            1,
            int(
                getattr(dep, "idle_sleep_minutes", None)
                or (getattr(project, "idle_sleep_minutes", None) if project is not None else None)
                or max(1, round((dep.idle_timeout_seconds or 900) / 60))
            ),
        )
        return DeploymentResponse(
            id=dep.id,
            project_id=dep.project_id,
            subdomain=dep.subdomain,
            service_type=svc_type,
            domain=domain,
            url="" if svc_type == "worker" else self._deployment_url(domain),
            image_ref=dep.image_ref,
            status=dep_status,
            active_release_id=dep.active_release_id,
            scale_to_zero=dep.scale_to_zero,
            idle_timeout_seconds=dep.idle_timeout_seconds,
            memory_limit_mb=dep.memory_limit_mb,
            cpu_limit=dep.cpu_limit,
            data_volume_name=dep.data_volume_name,
            detected_port=dep.detected_port,
            last_error=dep.last_error,
            auto_deploy=False,
            branch=dep.branch,
            root_dir=dep.root_dir or ".",
            framework_preset=dep.framework_preset,
            install_cmd=dep.install_cmd,
            build_cmd=dep.build_cmd,
            start_cmd=dep.start_cmd,
            output_dir=dep.output_dir,
            release_command=dep.release_command,
            deploy_mode="manual",
            runtime=eff_runtime,
            dockerfile_path=eff_df_path,
            app_port=eff_app_port,
            healthcheck_path=eff_hc_path,
            source_mode=eff_source_mode,
            hosting_mode=eff_hosting_mode,
            idle_sleep_minutes=eff_idle_mins,
            managed_pg_enabled=bool(getattr(project, "managed_pg_enabled", False)) if project is not None else False,
            managed_redis_enabled=bool(getattr(project, "managed_redis_enabled", False)) if project is not None else False,
            services=proj_services,
            created_at=(ensure_utc(dep.created_at) or utcnow()).isoformat(),
            updated_at=(ensure_utc(dep.updated_at) or utcnow()).isoformat(),
            releases=[self._release_to_response(r) for r in sorted_releases],
        )

    async def _reload_deployment_response(self, dep_id: str) -> DeploymentResponse:
        async with self.db.session() as db_session:
            dep_fresh = (
                await db_session.execute(
                    select(Deployment)
                    .options(selectinload(Deployment.releases))
                    .where(Deployment.id == dep_id)
                )
            ).scalar_one()
            proj_fresh = (
                await db_session.execute(
                    select(Project)
                    .options(selectinload(Project.services))
                    .where(Project.id == dep_fresh.project_id)
                )
            ).scalar_one_or_none()
            return self._deployment_to_response(
                dep_fresh,
                list(dep_fresh.releases),
                project=proj_fresh,
            )

    async def _load_owned_deployment(
        self,
        project_id: str,
        principal: AuthPrincipal,
        *,
        require_deployment: bool = True,
    ) -> tuple[Project, Deployment | None, list[DeploymentRelease]]:
        project, _ = await self.project_service._load_owned_project(project_id, principal)
        async with self.db.session() as db_session:
            dep = (
                await db_session.execute(
                    select(Deployment)
                    .options(selectinload(Deployment.releases))
                    .where(Deployment.project_id == project.id)
                )
            ).scalar_one_or_none()
            if dep is None and require_deployment:
                raise HTTPException(
                    status_code=status.HTTP_404_NOT_FOUND,
                    detail="No production deployment exists for this project yet.",
                )
            releases = list(dep.releases) if dep is not None else []
            return project, dep, releases

    async def _allocate_unique_subdomain(
        self,
        project: Project,
        requested_subdomain: str | None,
        existing_dep: Deployment | None,
    ) -> str:
        if requested_subdomain:
            explicit = validate_explicit_subdomain(requested_subdomain)
            async with self.db.session() as db_session:
                conflict = (
                    await db_session.execute(
                        select(Deployment.id).where(
                            Deployment.subdomain == explicit,
                            Deployment.project_id != project.id,
                        )
                    )
                ).scalar_one_or_none()
            if conflict is not None:
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail=f"Subdomain '{explicit}' is already claimed by another deployment.",
                )
            return explicit

        if existing_dep is not None and existing_dep.subdomain:
            return existing_dep.subdomain

        base = normalize_subdomain_candidate(project.slug or project.name, fallback=project.id[-8:])
        candidate = base
        async with self.db.session() as db_session:
            for attempt in range(8):
                conflict = (
                    await db_session.execute(
                        select(Deployment.id).where(Deployment.subdomain == candidate)
                    )
                ).scalar_one_or_none()
                if conflict is None:
                    return candidate
                suffix = secrets.token_hex(2 if attempt < 4 else 3)
                candidate = f"{base[:40].strip('-')}-{suffix}"
        return f"{base[:36].strip('-')}-{secrets.token_hex(4)}"

    async def _check_always_on_quota(
        self,
        *,
        user_id: str,
        exclude_project_id: str,
    ) -> None:
        cap = self.settings.max_always_on_deployments_per_user
        async with self.db.session() as db_session:
            count = int(
                (
                    await db_session.execute(
                        select(func.count(Deployment.id))
                        .join(Project, Project.id == Deployment.project_id)
                        .where(
                            Project.user_id == user_id,
                            Deployment.project_id != exclude_project_id,
                            Deployment.scale_to_zero.is_(False),
                            Deployment.service_type != "static",
                            Deployment.status.in_(("building", "starting", "live", "sleeping")),
                        )
                    )
                ).scalar()
                or 0
            )
        if count >= cap:
            raise HTTPException(
                status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                detail=(
                    f"Always-on deployment limit reached ({count}/{cap}). "
                    "Enable Scale-to-Zero on a deployment or stop an existing always-on app first."
                ),
            )

    async def _stage_project_source(
        self,
        project: Project,
        staging_dir: Path,
        log_lines: list[str],
    ) -> str | None:
        """Populate `staging_dir` from live `/workspace` container or Git mirror clone."""
        target_branch = getattr(project, "_deploy_target_branch", None) or project.default_branch
        deploy_log_cb = getattr(project, "_deploy_log_cb", None)

        async def _log(line: str) -> None:
            log_lines.append(line)
            if deploy_log_cb is not None:
                await deploy_log_cb(line)

        deploy_source_mode = (
            getattr(project, "_deploy_source_mode", None)
            or getattr(project, "source_mode", None)
            or "workspace"
        )
        prefer_workspace = (project.source_type == "upload") or (deploy_source_mode == "workspace")
        if (
            prefer_workspace
            and project.active_session_id
            and not getattr(project, "_deploy_from_git", False)
            and project.workspace_status == "running"
            and target_branch == project.default_branch
        ):
            session = await self.orchestrator.get_session(project.active_session_id)
            container_id = (
                session.instances[0].container_id
                if session is not None and session.instances
                else None
            )
            if container_id:
                try:
                    await self.sandbox_manager.export_container_workspace_archive(container_id, staging_dir)
                    commit_sha: str | None = None
                    if project.source_type == "git":
                        try:
                            rc, sha_out = await self.sandbox_manager.exec_container_command(
                                container_id,
                                ["git", "-C", "/workspace", "rev-parse", "--short", "HEAD"],
                                workdir="/workspace",
                            )
                            if rc == 0 and sha_out.strip():
                                commit_sha = sha_out.strip()[:16]
                        except Exception:
                            commit_sha = None
                    if any(staging_dir.iterdir()):
                        return commit_sha
                except Exception as exc:
                    logger.debug("Workspace archive export failed for %s: %s", project.id, exc)

        if project.source_type == "git" and project.repo_url:
            gh_token = await self.project_service._resolve_user_github_token(project.user_id)
            parsed = resolve_clone_source(
                project.repo_url,
                self.settings.sandbox_base_dir,
                allow_local_fixtures=self.settings.allow_local_fixtures,
            )
            sha, _ = await fast_clone_with_mirror_cache(
                clone_url=parsed.canonical_url,
                branch=target_branch,
                dest_dir=staging_dir,
                cache_dir=self.settings.git_mirror_cache_dir,
                owner_scope=project.user_id,
                log_cb=_log,
                token=gh_token,
                enabled=self.settings.git_mirror_cache_enabled,
                timeout_seconds=self.settings.clone_timeout_seconds,
            )
            requested_sha = str(getattr(project, "_deploy_commit_sha", "") or "").strip()
            if requested_sha and re.fullmatch(r"[0-9a-fA-F]{4,64}", requested_sha) and (staging_dir / ".git").exists():
                chk = await asyncio.to_thread(
                    subprocess.run,
                    ["git", "-C", str(staging_dir), "checkout", "--detach", requested_sha],
                    capture_output=True,
                    text=True,
                    timeout=10,
                )
                if chk.returncode != 0:
                    await asyncio.to_thread(
                        subprocess.run,
                        ["git", "-C", str(staging_dir), "fetch", "--depth=1", "origin", requested_sha],
                        capture_output=True,
                        text=True,
                        timeout=20,
                    )
                    await asyncio.to_thread(
                        subprocess.run,
                        ["git", "-C", str(staging_dir), "checkout", "--detach", "FETCH_HEAD"],
                        capture_output=True,
                        text=True,
                        timeout=10,
                    )
                rev = await asyncio.to_thread(
                    subprocess.run,
                    ["git", "-C", str(staging_dir), "rev-parse", "HEAD"],
                    capture_output=True,
                    text=True,
                    timeout=5,
                )
                if rev.returncode == 0 and rev.stdout.strip():
                    sha = rev.stdout.strip()
            return sha[:16] if sha else None

        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=(
                "Uploaded workspace is currently sleeping or offline. "
                "Wake the project workspace before triggering a production deploy."
            ),
        )

    async def _prune_old_release_images(
        self,
        deployment_id: str,
        *,
        active_release_id: str | None,
    ) -> None:
        retain = max(1, int(self.settings.deploy_retain_releases))
        async with self.db.session() as db_session:
            releases = (
                await db_session.execute(
                    select(DeploymentRelease)
                    .where(DeploymentRelease.deployment_id == deployment_id)
                    .order_by(DeploymentRelease.version.desc())
                )
            ).scalars().all()

        kept_non_failed = 0
        to_prune: list[str] = []
        active_images: set[str] = set()
        for rel in releases:
            rel_imgs = [rel.image_ref] if rel.image_ref else []
            for st in self._parse_release_service_states_raw(rel):
                if st.get("image_ref"):
                    rel_imgs.append(str(st["image_ref"]))
            is_active_rel = rel.id == active_release_id or rel.status == "live"
            if is_active_rel:
                active_images.update(rel_imgs)
                kept_non_failed += 1
                continue
            if rel.status in {"live", "superseded", "stopped"}:
                kept_non_failed += 1
                if kept_non_failed > retain:
                    to_prune.extend(rel_imgs)
            elif rel.status == "failed":
                to_prune.extend(rel_imgs)

        for img_ref in dict.fromkeys(to_prune):
            if img_ref in active_images or img_ref.startswith("static-host://"):
                continue
            await self.sandbox_manager.remove_image_if_exists(img_ref)

    async def _wait_for_live_route(
        self,
        project_id: str,
        tap_name: str = "",
        *,
        expected_url: str | None = None,
    ) -> None:
        """Do not retire the previous app until Traefik has consumed the atomic file update."""
        deadline = time.monotonic() + 15
        target_url = expected_url or f"http://{tap_name}:8081"
        url = f"{self.settings.traefik_api_url.rstrip('/')}/api/http/services/deploy-{project_id}-svc@file"
        in_container = Path("/.dockerenv").exists()
        traefik_internal_host = "traefik:" in self.settings.traefik_api_url.lower()
        saw_http_response = False
        connect_errors = 0
        async with httpx.AsyncClient(timeout=2) as client:
            while time.monotonic() < deadline:
                try:
                    response = await client.get(url)
                    saw_http_response = True
                    if response.status_code == 200:
                        servers = response.json().get("loadBalancer", {}).get("servers", [])
                        if any(server.get("url") == target_url for server in servers):
                            return
                except httpx.ConnectError:
                    connect_errors += 1
                    if not in_container and traefik_internal_host and not saw_http_response and connect_errors >= 3:
                        return
                except (httpx.HTTPError, ValueError):
                    pass
                await asyncio.sleep(0.25)
        raise DeployStartupError("Traefik did not activate the healthy release route in time.")

    def _static_project_dir(self, project_id: str) -> Path:
        return self.settings.static_host_dir / project_id

    def _atomic_swap_static_symlink(self, project_id: str, release_id: str) -> Path:
        try:
            if self.settings.static_host_dir.exists():
                os.chmod(self.settings.static_host_dir, 0o775)
        except OSError:
            pass
        proj_dir = self._static_project_dir(project_id)
        proj_dir.mkdir(parents=True, exist_ok=True)
        os.chmod(proj_dir, 0o775)
        target_dir = proj_dir / release_id
        if not target_dir.is_dir():
            raise DeployStartupError(f"Static release directory '{target_dir}' does not exist.")
        try:
            os.chmod(target_dir, 0o775)
        except OSError:
            pass
        link_path = proj_dir / "current"
        tmp_link = proj_dir / f".current.tmp.{secrets.token_hex(4)}"
        os.symlink(release_id, tmp_link)
        os.replace(tmp_link, link_path)
        return link_path

    async def _prune_old_static_releases(
        self,
        deployment_id: str,
        *,
        project_id: str,
        active_release_id: str | None,
    ) -> None:
        retain = max(1, int(self.settings.static_retain_releases))
        async with self.db.session() as db_session:
            releases = (
                await db_session.execute(
                    select(DeploymentRelease)
                    .where(DeploymentRelease.deployment_id == deployment_id)
                    .order_by(DeploymentRelease.version.desc())
                )
            ).scalars().all()

        kept_non_failed = 0
        kept_dirs: set[Path] = set()
        for rel in releases:
            if not rel.static_path:
                continue
            p = Path(rel.static_path).resolve()
            if rel.id == active_release_id or rel.status == "live":
                kept_dirs.add(p)
                kept_non_failed += 1
            elif rel.status in {"superseded", "stopped"}:
                kept_non_failed += 1
                if kept_non_failed <= retain:
                    kept_dirs.add(p)

        proj_dir = self._static_project_dir(project_id)
        if not proj_dir.is_dir():
            return
        for child in proj_dir.iterdir():
            if child.name == "current" or child.name.startswith(".current.tmp.") or not child.is_dir():
                continue
            if child.resolve() not in kept_dirs:
                shutil.rmtree(child, ignore_errors=True)

    async def _verify_post_cutover_public_http(
        self,
        *,
        release_id: str,
        domain: str,
        paths: list[str] | None = None,
        secret_values: list[str] | tuple[str, ...] = (),
        app_container_id: str | None = None,
        tap_container_name: str | None = None,
        app_port: int | None = None,
    ) -> None:
        """Verify live routed URL returns HTTP 2xx/3xx (or TCP fallback on 401/404) before marking Live."""
        check_paths = paths or ["/"]
        await self._emit_release_event(
            release_id,
            line=f"[verify] Checking live HTTP response at {self._deployment_url(domain)}...",
            stage="verifying",
            secret_values=secret_values,
        )

        async def _tcp_check() -> bool:
            if app_container_id:
                try:
                    disc = await asyncio.to_thread(
                        discover_listening_ports_in_container,
                        self.docker,
                        app_container_id,
                        preferred_ports=[app_port] if app_port else None,
                    )
                    if disc.exec_supported:
                        if app_port and app_port in disc.reachable_ports:
                            return True
                        if not app_port and disc.reachable_ports:
                            return True
                except Exception:
                    pass
            if tap_container_name:
                return await check_tcp_port(tap_container_name, 8081)
            return False

        for idx, check_path in enumerate(check_paths):
            ok, status_code, msg = await verify_live_public_http(
                traefik_proxy_url=self.settings.traefik_proxy_url,
                domain=domain,
                timeout_seconds=self.settings.deploy_public_verify_timeout_seconds,
                path=check_path,
                allow_4xx_non_gateway=(idx > 0 or check_path != "/"),
                tcp_fallback_host=tap_container_name,
                tcp_fallback_port=8081 if tap_container_name else None,
                tcp_fallback_check=_tcp_check if (app_container_id or tap_container_name) else None,
            )
            if not ok:
                raise DeployStartupError(
                    f"Post-cutover live HTTP verification failed on {domain}{check_path}: {msg}"
                )
            if status_code is not None:
                await self._emit_release_event(
                    release_id,
                    line=f"[verify] {domain}{check_path} -> HTTP {status_code}",
                    stage="verifying",
                    secret_values=secret_values,
                )

    @staticmethod
    def _restore_static_symlink(static_key_dir: Path, prev_target: str | None) -> None:
        current_link = static_key_dir / "current"
        if prev_target is not None:
            tmp_link = static_key_dir / f".current.tmp.{secrets.token_hex(4)}"
            os.symlink(prev_target, tmp_link)
            os.replace(tmp_link, current_link)
        else:
            try:
                current_link.unlink(missing_ok=True)
            except OSError:
                pass

    async def _cutover_static_release(
        self,
        *,
        project: Project,
        dep: Deployment,
        release: DeploymentRelease,
        static_dir: Path,
        commit_sha: str | None,
        build_duration_ms: float | None,
        log_lines: list[str],
    ) -> DeploymentResponse:
        domain = dep.domain or f"{dep.subdomain}.{self.settings.deploy_base_domain}"
        if not static_dir.is_dir() or not any(static_dir.iterdir()):
            raise DeployStartupError("Static build completed without servable output files.")

        static_root = self._static_project_dir(project.id)
        current_link = static_root / "current"
        prev_link_target = os.readlink(current_link) if current_link.is_symlink() else None
        swapped_symlink = False

        live_route = self._live_route_file(project.id)
        previous_route = live_route.read_text() if live_route.exists() else None
        route_written = False
        try:
            self._atomic_swap_static_symlink(project.id, release.id)
            swapped_symlink = True
            verified_domains = await self._list_verified_domain_names(project.id)
            self._write_live_deploy_route(
                project_id=project.id,
                domain=domain,
                tap_cname="",
                custom_domains=verified_domains,
                scale_to_zero=False,
                static_project_id=project.id,
            )
            route_written = True
            await self._wait_for_live_route(
                project.id,
                expected_url=self.settings.static_host_url.rstrip("/"),
            )
            await self._verify_post_cutover_public_http(
                release_id=release.id,
                domain=domain,
                paths=["/"],
            )
        except Exception as exc:
            if swapped_symlink:
                self._restore_static_symlink(static_root, prev_link_target)
            if route_written:
                if previous_route is not None:
                    _atomic_write_text(live_route, previous_route)
                else:
                    self._remove_route_file(live_route)
            diag = classify_failure(exc, failing_stage="health", logs=log_lines[-120:])
            async with self.db.session() as db_session:
                async with db_session.begin():
                    rel_row = (
                        await db_session.execute(
                            select(DeploymentRelease).where(DeploymentRelease.id == release.id)
                        )
                    ).scalar_one()
                    rel_row.status = "failed"
                    rel_row.build_stage = "failed"
                    rel_row.error = str(exc)
                    rel_row.diagnostic_json = diag.model_dump_json()
                    dep_row = (
                        await db_session.execute(select(Deployment).where(Deployment.id == dep.id))
                    ).scalar_one()
                    dep_row.last_error = str(exc)
                    if not dep_row.active_release_id:
                        dep_row.status = "failed"
                    dep_row.updated_at = utcnow()
            await self._emit_release_event(
                release.id,
                line=f"[error] Static site cutover failed: {exc}",
                stage="failed",
                status_val="failed",
                error=str(exc),
                diagnostic=diag,
                done=True,
            )
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail=f"Static site cutover failed: {exc}",
            ) from exc

        old_cleanup_refs: list[tuple[str | None, str | None, str | None]] = []
        async with self.db.session() as db_session:
            async with db_session.begin():
                dep_row = (
                    await db_session.execute(select(Deployment).where(Deployment.id == dep.id))
                ).scalar_one()
                prev_active_id = dep_row.active_release_id
                all_rels = (
                    await db_session.execute(
                        select(DeploymentRelease).where(DeploymentRelease.deployment_id == dep.id)
                    )
                ).scalars().all()
                now = utcnow()
                for r in all_rels:
                    if r.id == release.id:
                        r.status = "live"
                        r.build_stage = "live"
                        r.commit_sha = commit_sha
                        r.build_duration_ms = build_duration_ms
                        r.static_path = str(static_dir)
                        r.image_ref = release.image_ref or f"static-host://{project.id}/{release.id}"
                        r.port = 8080
                        r.container_id = None
                        r.container_name = None
                        r.tap_container_id = None
                        r.tap_container_name = None
                        r.network_name = None
                        r.deployed_at = now
                        r.error = None
                        r.diagnostic_json = None
                        merged_logs = self._release_logs.get(release.id) or log_lines
                        if merged_logs:
                            r.logs_text = "\n".join(merged_logs[-500:])
                    elif r.id == prev_active_id or r.status == "live":
                        if r.container_id or r.tap_container_id or r.network_name:
                            old_cleanup_refs.append(
                                (
                                    r.container_id or r.container_name,
                                    r.tap_container_id or r.tap_container_name,
                                    r.network_name,
                                )
                            )
                        r.status = "superseded"
                        r.container_id = None
                        r.container_name = None
                        r.tap_container_id = None
                        r.tap_container_name = None
                        r.network_name = None

                dep_row.active_release_id = release.id
                dep_row.service_type = "static"
                dep_row.image_ref = release.image_ref or f"static-host://{project.id}/{release.id}"
                dep_row.domain = domain
                dep_row.status = "live"
                dep_row.scale_to_zero = False
                dep_row.detected_port = 8080
                dep_row.last_error = None
                dep_row.updated_at = now

        for old_app, old_tap, old_net in old_cleanup_refs:
            await self.sandbox_manager.remove_deploy_release_resources(
                container_ref=old_app,
                tap_ref=old_tap,
                network_name=old_net,
            )

        await self._prune_old_static_releases(dep.id, project_id=project.id, active_release_id=release.id)
        await self._emit_release_event(
            release.id,
            line=f"[static-host] Live at {self._deployment_url(domain)}",
            stage="live",
            status_val="live",
            done=True,
        )
        await self._flush_release_logs_to_db(release.id, stage="live")
        return await self._reload_deployment_response(dep.id)

    async def _boot_and_cutover_release(
        self,
        *,
        project: Project,
        dep: Deployment,
        release: DeploymentRelease,
        stack: DetectedStack,
        env_vars: dict[str, str],
        commit_sha: str | None,
        build_duration_ms: float | None,
        log_lines: list[str],
        is_worker: bool = False,
        active_data_volume_name: str | None = None,
        migration_command: str | None = None,
    ) -> DeploymentResponse:
        primary_port = stack.primary_web_port or (stack.services[0].port if stack.services else None) or 3000
        health_path = stack.healthcheck.path if stack.healthcheck else "/"
        expected_status = set(stack.healthcheck.expected_status) if stack.healthcheck else None
        domain = dep.domain or f"{dep.subdomain}.{self.settings.deploy_base_domain}"
        resolved_data_vol = active_data_volume_name if active_data_volume_name is not None else dep.data_volume_name

        async with self.db.session() as db_session:
            async with db_session.begin():
                rel_row = (
                    await db_session.execute(
                        select(DeploymentRelease).where(DeploymentRelease.id == release.id)
                    )
                ).scalar_one()
                rel_row.status = "starting"
                rel_row.commit_sha = commit_sha
                rel_row.build_duration_ms = build_duration_ms
                dep_row = (
                    await db_session.execute(select(Deployment).where(Deployment.id == dep.id))
                ).scalar_one()
                if not dep_row.active_release_id:
                    dep_row.status = "starting"
                dep_row.updated_at = utcnow()

        app_cid = ""
        app_cname = ""
        tap_cid = ""
        tap_cname = ""
        net_name = ""

        async def _deploy_log(line: str) -> None:
            line = mask_secrets(line, tuple(env_vars.values()))
            log_lines.append(line)
            await self._emit_release_event(release.id, line=line, stage="starting")

        async def _mig_log(line: str) -> None:
            line = mask_secrets(line, tuple(env_vars.values()))
            log_lines.append(line)
            await self._emit_release_event(release.id, line=line, stage="migrating")

        probe_label = "process stability check" if is_worker else "health probes"
        await self._emit_release_event(
            release.id,
            line=f"[branchbox] Starting release v{release.version} {probe_label}...",
            stage="starting",
            status_val="starting",
        )
        await self._flush_release_logs_to_db(release.id, stage="starting")

        live_route = self._live_route_file(project.id)
        previous_route = live_route.read_text() if live_route.exists() else None
        route_written = False
        resolved_port: int | None = None
        try:
            net_name = self.sandbox_manager.deploy_network_name(project.id, release.id)
            attach_pg = bool(getattr(project, "managed_pg_enabled", False))
            attach_redis = bool(getattr(project, "managed_redis_enabled", False))
            if migration_command:
                net_name = await self.sandbox_manager.ensure_deploy_network(release.id, project.id)
                if attach_pg or attach_redis:
                    await self.sandbox_manager.attach_tenant_infra_to_network(
                        net_name,
                        attach_pg=attach_pg,
                        attach_redis=attach_redis,
                    )
                await self._emit_release_event(
                    release.id,
                    line=f"[migrate] Running pre-cutover release command: {migration_command}",
                    stage="migrating",
                    secret_values=tuple(env_vars.values()),
                )
                await self._flush_release_logs_to_db(release.id, stage="migrating")
                mig_rc, _ = await self.sandbox_manager.run_one_off_migration(
                    project_id=project.id,
                    release_id=release.id,
                    image_ref=release.image_ref,
                    command=migration_command,
                    network_name=net_name,
                    env_vars=env_vars,
                    memory_limit_mb=dep.memory_limit_mb,
                    cpu_limit=dep.cpu_limit,
                    data_volume_name=resolved_data_vol,
                    stack=stack,
                    timeout_seconds=self.settings.deploy_migration_timeout_seconds,
                    log_cb=_mig_log,
                )
                if mig_rc != 0:
                    raise _MigrationStageError(
                        f"Pre-cutover migration failed with exit code {mig_rc}: {migration_command}"
                    )
                await self._emit_release_event(
                    release.id,
                    line="[migrate] Pre-cutover release command succeeded.",
                    stage="starting",
                )

            app_cid, app_cname, tap_cid, tap_cname, net_name = await self.sandbox_manager.start_deploy_release(
                project_id=project.id,
                deployment_id=dep.id,
                release_id=release.id,
                release_version=release.version,
                subdomain=dep.subdomain,
                scale_to_zero=(False if is_worker else dep.scale_to_zero),
                image_ref=release.image_ref,
                stack=stack,
                env_vars=env_vars,
                memory_limit_mb=dep.memory_limit_mb,
                cpu_limit=dep.cpu_limit,
                data_volume_name=resolved_data_vol,
                is_worker=is_worker,
            )
            if attach_pg or attach_redis:
                await self.sandbox_manager.attach_tenant_infra_to_network(
                    net_name,
                    attach_pg=attach_pg,
                    attach_redis=attach_redis,
                )
            if is_worker:
                await wait_for_worker_stable(
                    docker_client=self.docker,
                    container_id=app_cid,
                    stability_seconds=self.settings.worker_stability_seconds,
                    log_cb=_deploy_log,
                )
                self._remove_route_file(live_route)
            else:
                self._write_probe_route(release.id, tap_cname)

                preferred_ports = list(stack.dockerfile_exposed_ports)
                if primary_port not in preferred_ports:
                    preferred_ports.insert(0, primary_port)

                resolved_port = await wait_for_deploy_ready(
                    docker_client=self.docker,
                    container_id=app_cid,
                    tap_container_name=tap_cname,
                    probe_router_name=self._probe_router_name(release.id),
                    probe_host_header=self._probe_host_header(release.id),
                    traefik_api_url=self.settings.traefik_api_url,
                    traefik_proxy_url=self.settings.traefik_proxy_url,
                    preferred_ports=preferred_ports,
                    timeout_seconds=self.settings.deploy_health_timeout_seconds,
                    health_path=health_path,
                    expected_status=expected_status,
                    log_cb=_deploy_log,
                )

                # Healthy: atomic Traefik cutover to live subdomain route, then tear down probe route & old container
                verified_domains = await self._list_verified_domain_names(project.id)
                self._write_live_deploy_route(
                    project_id=project.id,
                    domain=domain,
                    tap_cname=tap_cname,
                    custom_domains=verified_domains,
                    scale_to_zero=bool(dep.scale_to_zero),
                    idle_timeout_seconds=dep.idle_timeout_seconds,
                    app_container_name=app_cname,
                )
                route_written = True
                await self._wait_for_live_route(project.id, tap_cname)
                self._remove_route_file(self._probe_route_file(release.id))
                await self._verify_post_cutover_public_http(
                    release_id=release.id,
                    domain=domain,
                    paths=[health_path or "/"],
                    secret_values=tuple(env_vars.values()),
                    app_container_id=app_cid,
                    tap_container_name=tap_cname,
                    app_port=resolved_port,
                )
        except Exception as exc:
            if route_written:
                if previous_route is not None:
                    _atomic_write_text(live_route, previous_route)
                else:
                    self._remove_route_file(live_route)
            self._remove_route_file(self._probe_route_file(release.id))
            await self.sandbox_manager.remove_deploy_release_resources(
                container_ref=app_cid or app_cname or None,
                tap_ref=tap_cid or tap_cname or None,
                network_name=net_name or None,
            )
            diag = classify_failure(
                exc,
                failing_stage="migrate" if isinstance(exc, _MigrationStageError) else "health",
                logs=log_lines[-120:],
                secret_values=[v for v in env_vars.values() if len(v) >= 4],
            )
            async with self.db.session() as db_session:
                async with db_session.begin():
                    rel_row = (
                        await db_session.execute(
                            select(DeploymentRelease).where(DeploymentRelease.id == release.id)
                        )
                    ).scalar_one()
                    rel_row.status = "failed"
                    rel_row.build_stage = "failed"
                    rel_row.error = mask_secrets(str(exc), tuple(env_vars.values()))
                    rel_row.diagnostic_json = diag.model_dump_json()
                    merged_logs = self._release_logs.get(release.id) or log_lines
                    rel_row.logs_text = "\n".join(merged_logs[-500:]) if merged_logs else None
                    dep_row = (
                        await db_session.execute(select(Deployment).where(Deployment.id == dep.id))
                    ).scalar_one()
                    dep_row.last_error = rel_row.error
                    if not dep_row.active_release_id:
                        dep_row.status = "failed"
                    dep_row.updated_at = utcnow()
            await self._emit_release_event(
                release.id,
                line=f"[error] Health check failed: {exc}",
                stage="failed",
                status_val="failed",
                error=str(exc),
                diagnostic=diag,
                done=True,
                secret_values=[v for v in env_vars.values() if len(v) >= 4],
            )
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail=f"Production candidate failed health check: {mask_secrets(str(exc), tuple(env_vars.values()))}",
            ) from exc

        old_cleanup_refs: list[tuple[str | None, str | None, str | None]] = []
        async with self.db.session() as db_session:
            async with db_session.begin():
                dep_row = (
                    await db_session.execute(select(Deployment).where(Deployment.id == dep.id))
                ).scalar_one()
                prev_active_id = dep_row.active_release_id
                all_rels = (
                    await db_session.execute(
                        select(DeploymentRelease).where(DeploymentRelease.deployment_id == dep.id)
                    )
                ).scalars().all()
                now = utcnow()
                for r in all_rels:
                    if r.id == release.id:
                        r.status = "live"
                        r.build_stage = "live"
                        r.container_id = app_cid
                        r.container_name = app_cname
                        r.tap_container_id = tap_cid or None
                        r.tap_container_name = tap_cname or None
                        r.network_name = net_name
                        r.port = resolved_port
                        r.deployed_at = now
                        r.error = None
                        r.diagnostic_json = None
                        merged_logs = self._release_logs.get(release.id) or log_lines
                        if merged_logs:
                            r.logs_text = "\n".join(merged_logs[-500:])
                    elif r.id == prev_active_id or r.status == "live":
                        if r.container_id or r.tap_container_id or r.network_name:
                            old_cleanup_refs.append(
                                (
                                    r.container_id or r.container_name,
                                    r.tap_container_id or r.tap_container_name,
                                    r.network_name,
                                )
                            )
                        r.status = "superseded"
                        r.container_id = None
                        r.container_name = None
                        r.tap_container_id = None
                        r.tap_container_name = None
                        r.network_name = None

                dep_row.active_release_id = release.id
                dep_row.service_type = "worker" if is_worker else "web"
                dep_row.image_ref = release.image_ref
                dep_row.domain = domain
                dep_row.status = "live"
                if is_worker:
                    dep_row.scale_to_zero = False
                if resolved_data_vol:
                    dep_row.data_volume_name = resolved_data_vol
                dep_row.detected_port = resolved_port
                dep_row.last_error = None
                dep_row.updated_at = now

        for old_app, old_tap, old_net in old_cleanup_refs:
            await self.sandbox_manager.remove_deploy_release_resources(
                container_ref=old_app,
                tap_ref=old_tap,
                network_name=old_net,
            )

        await self._prune_old_release_images(dep.id, active_release_id=release.id)
        live_msg = (
            "[worker] Background worker running (Always-On)"
            if is_worker
            else f"[branchbox] Live at {self._deployment_url(domain)}"
        )
        await self._emit_release_event(
            release.id,
            line=live_msg,
            stage="live",
            status_val="live",
            done=True,
        )
        await self._flush_release_logs_to_db(release.id, stage="live")
        return await self._reload_deployment_response(dep.id)

    @staticmethod
    def _build_deploy_overrides_from_deployment(
        saved_overrides: SessionOverrides,
        dep: Deployment,
    ) -> SessionOverrides:
        patch: dict[str, Any] = {"preview_mode": "production"}
        if dep.root_dir and dep.root_dir != ".":
            patch["root_subdir"] = dep.root_dir
        elif dep.root_dir == ".":
            patch["root_subdir"] = None
        if dep.framework_preset is not None:
            patch["framework_preset"] = dep.framework_preset
        if dep.install_cmd is not None:
            patch["install_cmd"] = dep.install_cmd
        if dep.build_cmd is not None:
            patch["build_cmd"] = dep.build_cmd
        if dep.start_cmd is not None:
            patch["start_cmd"] = dep.start_cmd
        if dep.output_dir is not None:
            patch["output_dir"] = dep.output_dir
        dep_svc_type = getattr(dep, "service_type", None)
        if dep_svc_type in {"web", "static", "worker"} and getattr(dep, "_explicit_service_type", True):
            patch["service_type"] = dep_svc_type
        if saved_overrides.strip_amd64_platform is not None:
            patch["strip_amd64_platform"] = saved_overrides.strip_amd64_platform
        return saved_overrides.model_copy(update=patch)

    async def _execute_release_pipeline_locked(
        self,
        *,
        project: Project,
        dep: Deployment,
        release: DeploymentRelease,
        target_branch: str,
        raise_on_error: bool,
        explicit_service_type: bool = False,
        explicit_data_volume: bool | None = None,
    ) -> DeploymentResponse | None:
        release_id = release.id
        image_ref = release.image_ref
        self._release_logs[release_id] = []
        self._release_stages[release_id] = "cloning"
        current_stage = "cloning"
        self._log_flush_times[release_id] = time.monotonic()

        staging_root = Path(tempfile.mkdtemp(prefix=f"bb-deploy-{release_id}-"))
        src_dir = staging_root / "src"
        src_dir.mkdir(parents=True, exist_ok=True)
        log_lines: list[str] = []
        secret_vals: list[str] = []

        async def _build_log(line: str) -> None:
            nonlocal current_stage
            next_stage = self._classify_stage_from_log_line(line, current_stage)
            if next_stage is not None:
                current_stage = next_stage
            masked = mask_secrets(line, secret_vals)
            log_lines.append(masked)
            del log_lines[:-500]
            await self._emit_release_event(
                release_id,
                line=masked,
                stage=current_stage,
                secret_values=secret_vals,
            )
            now_mono = time.monotonic()
            if now_mono - self._log_flush_times.get(release_id, 0.0) >= 1.5:
                self._log_flush_times[release_id] = now_mono
                await self._flush_release_logs_to_db(release_id, stage=current_stage)

        stack: DetectedStack | None = None
        try:
            await self._emit_release_event(
                release_id,
                line=f"[branchbox] Staging source (branch: {target_branch})...",
                stage="cloning",
                status_val="building",
            )
            await self._flush_release_logs_to_db(release_id, stage="cloning")

            # Attach branch/commit/log callback cleanly without altering the 3-arg _stage_project_source signature
            dep_source_mode = (
                getattr(dep, "source_mode", None)
                or getattr(project, "source_mode", None)
                or ("workspace" if project.source_type == "upload" else "git")
            )
            setattr(project, "_deploy_target_branch", target_branch)
            setattr(project, "_deploy_commit_sha", release.commit_sha)
            setattr(project, "_deploy_from_git", dep_source_mode == "git" and project.source_type == "git")
            setattr(project, "_deploy_source_mode", dep_source_mode)
            setattr(project, "_deploy_log_cb", _build_log)
            try:
                commit_sha = await self._stage_project_source(project, src_dir, log_lines)
            finally:
                for attr_name in (
                    "_deploy_target_branch",
                    "_deploy_commit_sha",
                    "_deploy_from_git",
                    "_deploy_source_mode",
                    "_deploy_log_cb",
                ):
                    if hasattr(project, attr_name):
                        delattr(project, attr_name)

            # Ensure any log_lines pushed directly inside _stage_project_source are reflected in stream buffer
            if log_lines and len(self._release_logs.get(release_id, [])) < len(log_lines):
                existing_len = len(self._release_logs.get(release_id, []))
                for extra_line in log_lines[existing_len:]:
                    await self._emit_release_event(release_id, line=extra_line, stage="cloning")

            # Capture latest git commit message if not already specified
            detected_msg: str | None = None
            if not release.commit_message and (src_dir / ".git").exists():
                try:
                    proc = await asyncio.to_thread(
                        subprocess.run,
                        ["git", "-C", str(src_dir), "log", "-1", "--pretty=%s"],
                        capture_output=True,
                        text=True,
                        timeout=3,
                    )
                    if proc.returncode == 0 and proc.stdout.strip():
                        detected_msg = proc.stdout.strip()[:400]
                except Exception:
                    detected_msg = None

            if detected_msg:
                async with self.db.session() as db_session:
                    async with db_session.begin():
                        r_row = (
                            await db_session.execute(
                                select(DeploymentRelease).where(DeploymentRelease.id == release_id)
                            )
                        ).scalar_one_or_none()
                        if r_row is not None and not r_row.commit_message:
                            r_row.commit_message = detected_msg

            current_stage = "detecting"
            parsed_settings = ProjectService._parse_settings(project.settings_json)
            saved_overrides = (
                SessionOverrides.model_validate(parsed_settings["overrides"])
                if isinstance(parsed_settings.get("overrides"), dict)
                else SessionOverrides()
            )

            # Reload fresh project + services inside lock
            async with self.db.session() as db_session:
                fresh_proj = (
                    await db_session.execute(
                        select(Project)
                        .options(selectinload(Project.services))
                        .where(Project.id == project.id)
                    )
                ).scalar_one_or_none()
            if fresh_proj is not None:
                project = fresh_proj
            proj_services = sorted(
                list(getattr(project, "services", []) or []),
                key=lambda s: (s.sort_order or 0, s.created_at or utcnow()),
            )

            eff_deploy_mode = "manual"
            use_manual_mode = len(proj_services) < 2

            decrypted_secrets = await self.project_service._decrypt_project_secrets(project.id)
            validated_secrets = validate_env_mapping(
                decrypted_secrets,
                max_keys=64,
                label="secrets",
                block_reserved=True,
            )
            runtime_env = dict(validated_secrets)
            secret_vals = [v for v in runtime_env.values() if v]
            public_env: dict[str, str] = {}

            if use_manual_mode:
                manual_runtime: ManualRuntime = (
                    getattr(dep, "runtime", None)
                    or getattr(project, "runtime", "node20")
                    or "node20"
                )  # type: ignore[assignment]
                manual_root = dep.root_dir or getattr(project, "root_directory", ".") or "."
                manual_install = (
                    dep.install_cmd
                    if dep.install_cmd is not None
                    else getattr(project, "install_command", None)
                )
                manual_build = (
                    dep.build_cmd
                    if dep.build_cmd is not None
                    else getattr(project, "build_command", None)
                )
                manual_start = (
                    dep.start_cmd
                    if dep.start_cmd is not None
                    else getattr(project, "start_command", None)
                )
                manual_output = (
                    dep.output_dir
                    if dep.output_dir is not None
                    else getattr(project, "output_directory", None)
                )
                manual_df = (
                    getattr(dep, "dockerfile_path", None)
                    or getattr(project, "dockerfile_path", "Dockerfile")
                    or "Dockerfile"
                )
                manual_port = int(
                    getattr(dep, "app_port", None)
                    or getattr(project, "app_port", 3000)
                    or 3000
                )
                manual_hc = str(
                    getattr(dep, "healthcheck_path", None)
                    or getattr(project, "healthcheck_path", "/")
                    or "/"
                )
                manual_svc_type: ServiceType = (
                    "static"
                    if manual_runtime == "static"
                    else (
                        dep.service_type  # type: ignore[assignment]
                        if explicit_service_type and dep.service_type in {"web", "worker"}
                        else "web"
                    )
                )
                await self._emit_release_event(
                    release_id,
                    line=(
                        f"[branchbox] Manual deploy mode (runtime={manual_runtime}, root={manual_root}, "
                        f"port={manual_port}); skipping auto-detection..."
                    ),
                    stage="detecting",
                )
                await self._flush_release_logs_to_db(release_id, stage="detecting")
                stack = build_manual_detected_stack(
                    runtime=manual_runtime,
                    root_directory=manual_root,
                    install_command=manual_install,
                    build_command=manual_build,
                    start_command=manual_start,
                    output_directory=manual_output,
                    dockerfile_path=manual_df,
                    app_port=manual_port,
                    healthcheck_path=manual_hc,
                    service_type=manual_svc_type,
                    preview_mode="production",
                    strip_amd64_platform=bool(saved_overrides.strip_amd64_platform),
                )
                resolved_service_type = manual_svc_type
                ms_result_ready = False
                ms_plan = None
                active_data_vol = None if resolved_service_type == "static" else dep.data_volume_name
                if explicit_data_volume is True and resolved_service_type != "static" and not active_data_vol:
                    active_data_vol = f"branchbox-data-{project.id}"
                if resolved_service_type != "static" and active_data_vol and not stack.uses_sqlite:
                    eff_src = src_dir if manual_root in {"", "."} else (src_dir / manual_root)
                    if eff_src.is_dir():
                        def _check_sqlite_dir() -> bool:
                            pkg_deps: dict[str, str] = {}
                            pkg_f = eff_src / "package.json"
                            if pkg_f.is_file():
                                try:
                                    pkg_data = json.loads(pkg_f.read_text(encoding="utf-8", errors="replace"))
                                    if isinstance(pkg_data, dict):
                                        for sec in ("dependencies", "devDependencies"):
                                            if isinstance(pkg_data.get(sec), dict):
                                                pkg_deps.update({str(k): str(v) for k, v in pkg_data[sec].items()})
                                except Exception:
                                    pass
                            prisma_txt = ""
                            prisma_f = eff_src / "prisma" / "schema.prisma"
                            if prisma_f.is_file():
                                try:
                                    prisma_txt = prisma_f.read_text(encoding="utf-8", errors="replace")
                                except Exception:
                                    prisma_txt = ""
                            tree = [
                                str(p.relative_to(eff_src))
                                for p in eff_src.rglob("*")
                                if p.is_file()
                            ][:500]
                            return detect_sqlite_usage(
                                tree_paths=tree,
                                node_deps=pkg_deps,
                                prisma_schema_text=prisma_txt,
                            )

                        if await asyncio.to_thread(_check_sqlite_dir):
                            stack = stack.model_copy(update={"uses_sqlite": True})
                single_migration_cmd = (
                    dep.release_command
                    or (proj_services[0].release_command if proj_services else None)
                )
                async with self.db.session() as db_session:
                    async with db_session.begin():
                        d_row = (
                            await db_session.execute(select(Deployment).where(Deployment.id == dep.id))
                        ).scalar_one()
                        d_row.service_type = resolved_service_type
                        d_row.data_volume_name = active_data_vol
                        if resolved_service_type in {"static", "worker"}:
                            d_row.scale_to_zero = False
                        dep.service_type = resolved_service_type
                        dep.data_volume_name = active_data_vol
                        if resolved_service_type in {"static", "worker"}:
                            dep.scale_to_zero = False

                current_stage = "building"
                await self._emit_release_event(
                    release_id,
                    line=f"[manual:{manual_runtime}] Starting deterministic build for release v{release.version} ({target_branch})...",
                    stage="building",
                )
                await self._flush_release_logs_to_db(release_id, stage="building")

                clean_proj_cache_id = re.sub(r"[^a-zA-Z0-9._-]", "-", project.id).strip(".-")[:48]
                build_started = time.perf_counter()
                static_release_dir: Path | None = (
                    self._static_project_dir(project.id) / release_id
                    if resolved_service_type == "static"
                    else None
                )
                if resolved_service_type == "static" and static_release_dir is not None:
                    static_ret = await self.orchestrator.build_static_bundle(
                        clone_dir=src_dir,
                        dest_dir=static_release_dir,
                        stack=stack,
                        build_log=_build_log,
                        sys_log=_build_log,
                        cache_registry=self.settings.build_cache_registry.strip(),
                        cache_key=clean_proj_cache_id or f"deploy-{project.id}",
                        project_cache_id=clean_proj_cache_id,
                        build_secrets=validated_secrets,
                    )
                    if isinstance(static_ret, DetectedStack):
                        stack = static_ret
                    if not (static_release_dir / "index.html").is_file():
                        if manual_start and manual_start.strip():
                            shutil.rmtree(static_release_dir, ignore_errors=True)
                            static_release_dir = None
                            resolved_service_type = "web"
                            stack = build_manual_detected_stack(
                                runtime="node20",
                                root_directory=manual_root,
                                install_command=manual_install,
                                build_command=manual_build,
                                start_command=manual_start,
                                app_port=manual_port or 3000,
                                healthcheck_path=manual_hc,
                                service_type="web",
                                preview_mode="production",
                                strip_amd64_platform=bool(saved_overrides.strip_amd64_platform),
                            ).model_copy(update={"static_spa_output_dir": None, "output_dir": None})
                            async with self.db.session() as db_session:
                                async with db_session.begin():
                                    d_row = (
                                        await db_session.execute(select(Deployment).where(Deployment.id == dep.id))
                                    ).scalar_one()
                                    d_row.service_type = "web"
                                    dep.service_type = "web"
                        else:
                            raise DeployStartupError("Static build did not produce index.html")
                if resolved_service_type != "static":
                    built_ret = await self.orchestrator.build_production_image(
                        clone_dir=src_dir,
                        img_name=image_ref,
                        stack=stack,
                        public_env=public_env,
                        build_log=_build_log,
                        sys_log=_build_log,
                        cache_registry=self.settings.build_cache_registry.strip(),
                        cache_key=clean_proj_cache_id or f"deploy-{project.id}",
                        project_cache_id=clean_proj_cache_id,
                        export_cache=True,
                        export_cache_mode="max",
                        build_secrets=validated_secrets,
                    )
                    if isinstance(built_ret, DetectedStack):
                        stack = built_ret
                    static_release_dir = None
            else:
                # Multi-service projects build deterministically from saved service configs (zero auto-detection).
                resolved_service_type = (
                    dep.service_type  # type: ignore[assignment]
                    if dep.service_type in {"web", "static", "worker"}
                    else "web"
                )
                ms_plan = await self._prepare_multiservice_release_artifacts(
                    project=project,
                    dep=dep,
                    release=release,
                    proj_services=proj_services,
                    src_dir=src_dir,
                    target_branch=target_branch,
                    public_env=public_env,
                    validated_secrets=validated_secrets,
                    explicit_data_volume=explicit_data_volume,
                    build_log=_build_log,
                )
                stack = ms_plan["plans"][0]["stack"] if ms_plan["plans"] else build_manual_detected_stack(
                    runtime="node20",
                    start_command=dep.start_cmd or "npm start",
                    app_port=int(getattr(dep, "app_port", 3000) or 3000),
                )
                current_stage = "starting"
                await self._flush_release_logs_to_db(release_id, stage="starting")
                ms_result_ready = True
                active_data_vol = ms_plan["active_data_vol"]
                single_migration_cmd = ms_plan["migration_command"]
                static_release_dir = None

            if not ms_result_ready:
                build_duration_ms = round((time.perf_counter() - build_started) * 1000.0, 2)

                async with self.db.session() as db_session:
                    async with db_session.begin():
                        proj_row = (
                            await db_session.execute(select(Project).where(Project.id == project.id))
                        ).scalar_one()
                        cfg = ProjectService._parse_settings(proj_row.settings_json)
                        cfg["deploy_stack"] = stack.model_dump()
                        proj_row.settings_json = json.dumps(cfg)
                        release_row = (await db_session.execute(
                            select(DeploymentRelease).where(DeploymentRelease.id == release_id)
                        )).scalar_one()
                        release_row.stack_json = stack.model_dump_json()
                        if static_release_dir is not None:
                            release_row.static_path = str(static_release_dir)
                            release_row.image_ref = f"static-host://{project.id}/{release_id}"
                            release.static_path = release_row.static_path
                            release.image_ref = release_row.image_ref

                current_stage = "starting"
                await self._flush_release_logs_to_db(release_id, stage="starting")

        except HTTPException as http_exc:
            diag = await self._mark_release_build_failed(
                dep_id=dep.id,
                release_id=release_id,
                exc=http_exc,
                log_lines=log_lines,
                secret_values=secret_vals,
                error_msg=str(http_exc.detail),
            )
            if raise_on_error:
                raise HTTPException(
                    status_code=http_exc.status_code,
                    detail=diag.summary or str(http_exc.detail),
                ) from http_exc
            return None
        except Exception as exc:
            diag = await self._mark_release_build_failed(
                dep_id=dep.id,
                release_id=release_id,
                exc=exc,
                log_lines=log_lines,
                secret_values=secret_vals,
                error_msg=str(exc),
            )
            detail_msg = (
                diag.summary
                if diag.summary and "did not complete successfully" not in diag.summary.lower()
                else str(exc)
            )
            if raise_on_error:
                raise HTTPException(
                    status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                    detail=f"Production build failed: {detail_msg}",
                ) from exc
            return None
        finally:
            shutil.rmtree(staging_root, ignore_errors=True)
            self._log_flush_times.pop(release_id, None)

        try:
            if ms_result_ready and ms_plan is not None:
                return await self._boot_and_cutover_multiservice(
                    project=project,
                    dep=dep,
                    release=release,
                    service_plans=ms_plan["plans"],
                    env_vars=ms_plan["runtime_env"],
                    commit_sha=commit_sha,
                    build_duration_ms=ms_plan["build_duration_ms"],
                    log_lines=log_lines,
                    active_data_volume_name=ms_plan["active_data_vol"],
                    migration_command=ms_plan["migration_command"],
                    migration_image_ref=ms_plan["migration_image_ref"],
                )
            if resolved_service_type == "static" and static_release_dir is not None:
                return await self._cutover_static_release(
                    project=project,
                    dep=dep,
                    release=release,
                    static_dir=static_release_dir,
                    commit_sha=commit_sha,
                    build_duration_ms=build_duration_ms,
                    log_lines=log_lines,
                )
            if active_data_vol and stack.uses_sqlite and "DATABASE_URL" not in runtime_env:
                runtime_env["DATABASE_URL"] = default_sqlite_database_url(stack)
            return await self._boot_and_cutover_release(
                project=project,
                dep=dep,
                release=release,
                stack=stack,
                env_vars=runtime_env,
                commit_sha=commit_sha,
                build_duration_ms=build_duration_ms,
                log_lines=log_lines,
                is_worker=(resolved_service_type == "worker"),
                active_data_volume_name=active_data_vol,
                migration_command=single_migration_cmd,
            )
        except Exception:
            if raise_on_error:
                raise
            return None

    async def _prepare_multiservice_release_artifacts(
        self,
        *,
        project: Project,
        dep: Deployment,
        release: DeploymentRelease,
        proj_services: list[ProjectServiceRow],
        src_dir: Path,
        target_branch: str,
        public_env: dict[str, str],
        validated_secrets: dict[str, str],
        explicit_data_volume: bool | None,
        build_log: Any,
    ) -> dict[str, Any]:
        """Inspect, content-hash, cache-reuse or build every service in a multi-service project."""
        release_id = release.id
        prev_states_by_name: dict[str, dict[str, Any]] = {}
        if dep.active_release_id:
            async with self.db.session() as db_session:
                prev_rel = (
                    await db_session.execute(
                        select(DeploymentRelease).where(DeploymentRelease.id == dep.active_release_id)
                    )
                ).scalar_one_or_none()
            if prev_rel is not None:
                for item in self._parse_release_service_states_raw(prev_rel):
                    if item.get("name"):
                        prev_states_by_name[str(item["name"])] = item

        await self._emit_release_event(
            release_id,
            line=f"[branchbox] Multi-service pipeline: evaluating {len(proj_services)} services...",
            stage="detecting",
        )

        service_plans: list[dict[str, Any]] = []
        any_sqlite = False
        migration_command: str | None = (
            dep.release_command
            or next((s.release_command for s in proj_services if s.release_command), None)
        )
        migration_image_ref: str | None = None
        build_started = time.perf_counter()

        for svc in proj_services:
            svc_type: ServiceType = (
                svc.service_type  # type: ignore[assignment]
                if svc.service_type in {"web", "static", "worker"}
                else "web"
            )
            svc_root = svc.root_dir or "."
            svc_port = svc.detected_port or (8080 if svc_type == "static" else 3000)
            svc_cmd_str = (svc.start_cmd or "").lower()
            svc_runtime: ManualRuntime = (
                "static"
                if svc_type == "static"
                else (
                    "python312"
                    if any(tok in svc_cmd_str or tok in (svc.install_cmd or "").lower() for tok in ("python", "uvicorn", "gunicorn", "flask", "streamlit", "pip"))
                    else "node20"
                )
            )
            svc_stack = build_manual_detected_stack(
                runtime=svc_runtime,
                root_directory=svc_root,
                install_command=svc.install_cmd,
                build_command=svc.build_cmd,
                start_command=svc.start_cmd or ("npm start" if svc_runtime == "node20" else "python main.py"),
                output_directory=svc.output_dir or ("dist" if svc_runtime == "static" else None),
                app_port=svc_port,
                healthcheck_path="/",
                service_type=svc_type,
                preview_mode="production",
            )

            if svc_type != "static" and svc_stack.uses_sqlite:
                any_sqlite = True

            svc_cfg_for_hash = {
                "name": svc.name,
                "service_type": svc_type,
                "root_dir": svc_root,
                "framework_preset": svc.framework_preset,
                "install_cmd": svc.install_cmd,
                "build_cmd": svc.build_cmd,
                "start_cmd": svc.build_cmd and svc.start_cmd or svc.start_cmd,
                "output_dir": svc.output_dir,
                "detected_port": svc.detected_port,
            }
            content_hash = await asyncio.to_thread(
                compute_service_content_hash,
                src_dir,
                root_dir=svc_root,
                service_cfg=svc_cfg_for_hash,
                public_env=public_env,
                secret_keys=list(validated_secrets.keys()),
            )
            prev_st = prev_states_by_name.get(svc.name)
            reused_cached = False
            svc_image_ref = f"branchbox-registry:5000/deploy-{project.id}-{svc.name}:v{release.version}"
            svc_static_dir: Path | None = None

            if svc_type == "static":
                static_key = f"{project.id}__{svc.name}"
                svc_static_dir = self._static_project_dir(static_key) / release_id
                prev_static = Path(str(prev_st["static_path"])) if prev_st and prev_st.get("static_path") else None
                static_fallback_reason: str | None = None
                try:
                    if (
                        prev_st is not None
                        and prev_st.get("content_hash") == content_hash
                        and prev_st.get("service_type") == "static"
                        and prev_static is not None
                        and prev_static.is_dir()
                        and any(prev_static.iterdir())
                    ):
                        await asyncio.to_thread(copy_static_tree, prev_static, svc_static_dir)
                        svc_image_ref = str(prev_st.get("image_ref") or f"static-host://{static_key}/{release_id}")
                        reused_cached = True
                        await self._emit_release_event(
                            release_id,
                            line=f"[branchbox] [{svc.name}] Unchanged (hash {content_hash[:8]}); reusing cached static bundle",
                            stage="building",
                        )
                    else:
                        await self._emit_release_event(
                            release_id,
                            line=f"[static-host] [{svc.name}] Building manual static service ({svc_root})...",
                            stage="building",
                        )
                        clean_ms_cache = re.sub(r"[^a-zA-Z0-9._-]", "-", f"{project.id}-{svc.name}").strip(".-")[:48]
                        ms_static_ret = await self.orchestrator.build_static_bundle(
                            clone_dir=src_dir,
                            dest_dir=svc_static_dir,
                            stack=svc_stack,
                            build_log=build_log,
                            sys_log=build_log,
                            cache_registry=self.settings.build_cache_registry.strip(),
                            cache_key=clean_ms_cache or f"deploy-{project.id}-{svc.name}",
                            project_cache_id=clean_ms_cache,
                            build_secrets=validated_secrets,
                        )
                        if isinstance(ms_static_ret, DetectedStack):
                            svc_stack = ms_static_ret
                        svc_image_ref = f"static-host://{static_key}/{release_id}"
                    if not (svc_static_dir / "index.html").is_file():
                        static_fallback_reason = "Static export did not produce index.html"
                except Exception as svc_static_exc:
                    static_fallback_reason = str(svc_static_exc) or "Static export failed"

                if static_fallback_reason is not None:
                    raise DeployStartupError(static_fallback_reason)

            if svc_type != "static":
                prev_img = str(prev_st.get("image_ref") or "") if prev_st else ""
                if (
                    prev_st is not None
                    and prev_st.get("content_hash") == content_hash
                    and prev_st.get("service_type") == svc_type
                    and prev_img
                    and not prev_img.startswith("static-host://")
                ):
                    try:
                        await asyncio.to_thread(self.docker.images.get, prev_img)
                        svc_image_ref = prev_img
                        reused_cached = True
                        await self._emit_release_event(
                            release_id,
                            line=f"[branchbox] [{svc.name}] Unchanged (hash {content_hash[:8]}); reusing cached image {prev_img}",
                            stage="building",
                        )
                    except ImageNotFound:
                        reused_cached = False

                if not reused_cached:
                    await self._emit_release_event(
                        release_id,
                        line=f"[branchbox] [{svc.name}] Building {svc_type} service (root={svc_root}, branch={target_branch})...",
                        stage="building",
                    )
                    clean_cache = re.sub(r"[^a-zA-Z0-9._-]", "-", f"{project.id}-{svc.name}").strip(".-")[:48]
                    ms_built_ret = await self.orchestrator.build_production_image(
                        clone_dir=src_dir,
                        img_name=svc_image_ref,
                        stack=svc_stack,
                        public_env=public_env,
                        build_log=build_log,
                        sys_log=build_log,
                        cache_registry=self.settings.build_cache_registry.strip(),
                        cache_key=clean_cache or f"deploy-{project.id}-{svc.name}",
                        project_cache_id=clean_cache,
                        export_cache=True,
                        export_cache_mode="max",
                        build_secrets=validated_secrets,
                    )
                    if isinstance(ms_built_ret, DetectedStack):
                        svc_stack = ms_built_ret

                if migration_image_ref is None:
                    migration_image_ref = svc_image_ref
                if migration_command is None:
                    mig_dir = (
                        src_dir
                        if not svc_stack.root_subdir or svc_stack.root_subdir == "."
                        else (src_dir / svc_stack.root_subdir)
                    )
                    detected_cmd = await asyncio.to_thread(
                        detect_staged_release_command,
                        mig_dir,
                        package_manager=getattr(svc_stack, "node_package_manager", None),
                    )
                    if detected_cmd:
                        migration_command = detected_cmd
                        migration_image_ref = svc_image_ref
                elif svc.release_command and svc.release_command == migration_command:
                    migration_image_ref = svc_image_ref

            port = (
                svc.detected_port
                or svc_stack.primary_web_port
                or (svc_stack.services[0].port if svc_stack.services else None)
                or (8080 if svc_type == "static" else 3000)
            )
            route_prefix = svc.route_prefix if svc_type != "worker" else None
            if svc_type != "worker" and not route_prefix:
                route_prefix = "/" if len(service_plans) == 0 else f"/{svc.name}"
            service_plans.append(
                {
                    "name": svc.name,
                    "service_type": svc_type,
                    "root_dir": svc_root,
                    "route_prefix": route_prefix,
                    "content_hash": content_hash,
                    "image_ref": svc_image_ref,
                    "static_path": str(svc_static_dir) if svc_static_dir is not None else None,
                    "port": int(port) if svc_type != "worker" else None,
                    "reused_cached": reused_cached,
                    "stack": svc_stack,
                    "health_path": svc_stack.healthcheck.path if svc_stack.healthcheck else "/",
                    "expected_status": set(svc_stack.healthcheck.expected_status) if svc_stack.healthcheck else None,
                }
            )

        active_data_vol = dep.data_volume_name
        has_container_svc = any(p["service_type"] != "static" for p in service_plans)
        if not has_container_svc:
            active_data_vol = None
        elif explicit_data_volume is not False and not active_data_vol and any_sqlite:
            active_data_vol = f"branchbox-data-{project.id}"
            await self._emit_release_event(
                release_id,
                line=f"[branchbox] SQLite detected; provisioning persistent /data volume ({active_data_vol})",
                stage="detecting",
            )
        sqlite_stack = next(
            (
                plan["stack"]
                for plan in service_plans
                if plan.get("service_type") != "static"
                and isinstance(plan.get("stack"), DetectedStack)
                and plan["stack"].uses_sqlite
            ),
            None,
        )
        runtime_env = dict(validated_secrets)
        if active_data_vol and any_sqlite and "DATABASE_URL" not in runtime_env:
            runtime_env["DATABASE_URL"] = default_sqlite_database_url(sqlite_stack)

        build_duration_ms = round((time.perf_counter() - build_started) * 1000.0, 2)
        return {
            "plans": service_plans,
            "runtime_env": runtime_env,
            "active_data_vol": active_data_vol,
            "migration_command": migration_command,
            "migration_image_ref": migration_image_ref,
            "build_duration_ms": build_duration_ms,
        }

    async def _boot_and_cutover_multiservice(
        self,
        *,
        project: Project,
        dep: Deployment,
        release: DeploymentRelease,
        service_plans: list[dict[str, Any]],
        env_vars: dict[str, str],
        commit_sha: str | None,
        build_duration_ms: float | None,
        log_lines: list[str],
        active_data_volume_name: str | None = None,
        migration_command: str | None = None,
        migration_image_ref: str | None = None,
    ) -> DeploymentResponse:
        domain = dep.domain or f"{dep.subdomain}.{self.settings.deploy_base_domain}"
        resolved_data_vol = active_data_volume_name if active_data_volume_name is not None else dep.data_volume_name
        async with self.db.session() as db_session:
            async with db_session.begin():
                rel_row = (
                    await db_session.execute(
                        select(DeploymentRelease).where(DeploymentRelease.id == release.id)
                    )
                ).scalar_one()
                rel_row.status = "starting"
                rel_row.commit_sha = commit_sha
                rel_row.build_duration_ms = build_duration_ms
                dep_row = (
                    await db_session.execute(select(Deployment).where(Deployment.id == dep.id))
                ).scalar_one()
                if not dep_row.active_release_id:
                    dep_row.status = "starting"
                dep_row.updated_at = utcnow()

        async def _mig_log(line: str) -> None:
            masked = mask_secrets(line, tuple(env_vars.values()))
            log_lines.append(masked)
            await self._emit_release_event(release.id, line=masked, stage="migrating")

        async def _svc_log(line: str) -> None:
            masked = mask_secrets(line, tuple(env_vars.values()))
            log_lines.append(masked)
            await self._emit_release_event(release.id, line=masked, stage="starting")

        await self._emit_release_event(
            release.id,
            line=f"[branchbox] Starting multi-service release v{release.version} ({len(service_plans)} services)...",
            stage="starting",
            status_val="starting",
        )
        await self._flush_release_logs_to_db(release.id, stage="starting")

        live_route = self._live_route_file(project.id)
        previous_route = live_route.read_text() if live_route.exists() else None
        route_written = False
        swapped_static_links: list[tuple[Path, str | None]] = []
        started_cids: list[str] = []
        tap_cid = ""
        tap_cname = ""
        proj_net = ""

        has_web = any(p["service_type"] == "web" for p in service_plans)
        has_public_http = any(p["service_type"] in {"web", "static"} for p in service_plans)
        eff_dep_type: ServiceType = "web" if has_web else ("static" if has_public_http else "worker")

        try:
            proj_net = await self.sandbox_manager.ensure_project_network(project.id)
            await self.sandbox_manager.attach_tenant_infra_to_network(
                proj_net,
                attach_pg=bool(getattr(project, "managed_pg_enabled", False)),
                attach_redis=bool(getattr(project, "managed_redis_enabled", False)),
            )

            # Inject internal DNS service URLs (<SVC>_INTERNAL_URL=http://<svc>:<port>)
            ms_env = dict(env_vars)
            for p in service_plans:
                if p["service_type"] == "web" and p.get("port"):
                    env_key = f"{re.sub(r'[^A-Z0-9]+', '_', str(p['name']).upper()).strip('_')}_INTERNAL_URL"
                    ms_env.setdefault(env_key, f"http://{p['name']}:{p['port']}")

            migration_stack = next(
                (
                    p["stack"]
                    for p in service_plans
                    if p.get("service_type") != "static"
                    and isinstance(p.get("stack"), DetectedStack)
                    and p["stack"].uses_sqlite
                ),
                None,
            )

            if migration_command and migration_image_ref:
                await self._emit_release_event(
                    release.id,
                    line=f"[migrate] Running pre-cutover release command: {migration_command}",
                    stage="migrating",
                    secret_values=tuple(ms_env.values()),
                )
                await self._flush_release_logs_to_db(release.id, stage="migrating")
                mig_rc, _ = await self.sandbox_manager.run_one_off_migration(
                    project_id=project.id,
                    release_id=release.id,
                    image_ref=migration_image_ref,
                    command=migration_command,
                    network_name=proj_net,
                    env_vars=ms_env,
                    memory_limit_mb=dep.memory_limit_mb,
                    cpu_limit=dep.cpu_limit,
                    data_volume_name=resolved_data_vol,
                    stack=migration_stack,
                    timeout_seconds=self.settings.deploy_migration_timeout_seconds,
                    log_cb=_mig_log,
                )
                if mig_rc != 0:
                    raise _MigrationStageError(
                        f"Pre-cutover migration failed with exit code {mig_rc}: {migration_command}"
                    )
                await self._emit_release_event(
                    release.id,
                    line="[migrate] Pre-cutover release command succeeded.",
                    stage="starting",
                )

            web_plans = [p for p in service_plans if p["service_type"] == "web"]
            primary_web = next((p for p in web_plans if (p.get("route_prefix") or "/") == "/"), None)
            if primary_web is None and web_plans:
                primary_web = web_plans[0]

            next_extra_port = 8082
            extra_mappings: list[tuple[int, str, int]] = []
            for p in service_plans:
                if p["service_type"] == "static":
                    continue
                svc_is_worker = p["service_type"] == "worker"
                raw_stack = p.get("stack")
                svc_stack = (
                    raw_stack
                    if isinstance(raw_stack, DetectedStack)
                    else DetectedStack.model_validate(raw_stack)
                    if isinstance(raw_stack, dict)
                    else DetectedStack(mode="standard", source="heuristic", preview_mode="production")
                )
                svc_port = int(p.get("port") or 3000)
                cid, cname = await self.sandbox_manager.start_deploy_service_container(
                    project_id=project.id,
                    deployment_id=dep.id,
                    release_id=release.id,
                    service_name=str(p["name"]),
                    subdomain=dep.subdomain,
                    image_ref=str(p["image_ref"]),
                    network_name=proj_net,
                    stack=svc_stack,
                    env_vars=ms_env,
                    memory_limit_mb=dep.memory_limit_mb,
                    cpu_limit=dep.cpu_limit,
                    scale_to_zero=bool(dep.scale_to_zero and not svc_is_worker),
                    is_worker=svc_is_worker,
                    data_volume_name=resolved_data_vol,
                    port_override=svc_port if not svc_is_worker else None,
                    aliases=[str(p["name"])],
                )
                p["container_id"] = cid
                p["container_name"] = cname
                started_cids.append(cid)
                if not svc_is_worker:
                    if primary_web is not None and p["name"] == primary_web["name"]:
                        p["tap_port"] = 8081
                    else:
                        p["tap_port"] = next_extra_port
                        extra_mappings.append((next_extra_port, cname, svc_port))
                        next_extra_port += 1

            if primary_web is not None:
                tap_cid, tap_cname = await self.sandbox_manager.start_deploy_tap_container(
                    project_id=project.id,
                    deployment_id=dep.id,
                    release_id=release.id,
                    subdomain=dep.subdomain,
                    network_name=proj_net,
                    primary_upstream_host=str(primary_web["container_name"]),
                    primary_upstream_port=int(primary_web.get("port") or 3000),
                    extra_mappings=extra_mappings,
                )

            # Verify workers and web HTTP services
            for p in service_plans:
                if p["service_type"] == "worker":
                    await wait_for_worker_stable(
                        docker_client=self.docker,
                        container_id=str(p["container_id"]),
                        stability_seconds=self.settings.worker_stability_seconds,
                        log_cb=_svc_log,
                    )
                elif p["service_type"] == "web":
                    svc_tap_port = int(p.get("tap_port") or 8081)
                    self._write_probe_route(release.id, tap_cname, tap_port=svc_tap_port)
                    resolved_svc_port = await wait_for_deploy_ready(
                        docker_client=self.docker,
                        container_id=str(p["container_id"]),
                        tap_container_name=tap_cname,
                        probe_router_name=self._probe_router_name(release.id),
                        probe_host_header=self._probe_host_header(release.id),
                        traefik_api_url=self.settings.traefik_api_url,
                        traefik_proxy_url=self.settings.traefik_proxy_url,
                        preferred_ports=[int(p.get("port") or 3000)],
                        timeout_seconds=self.settings.deploy_health_timeout_seconds,
                        health_path=str(p.get("health_path") or "/"),
                        expected_status=p.get("expected_status"),
                        log_cb=_svc_log,
                    )
                    p["port"] = resolved_svc_port
            self._remove_route_file(self._probe_route_file(release.id))

            # Atomic cutover for static symlinks + single-origin priority-ordered Traefik routes
            for p in service_plans:
                if p["service_type"] == "static" and p.get("static_path"):
                    static_key = f"{project.id}__{p['name']}"
                    static_dir = Path(str(p["static_path"]))
                    if not static_dir.is_dir() or not any(static_dir.iterdir()):
                        raise DeployStartupError(
                            f"Static service '{p['name']}' has no servable build output."
                        )
                    key_root = self._static_project_dir(static_key)
                    cur_link = key_root / "current"
                    prev_target = os.readlink(cur_link) if cur_link.is_symlink() else None
                    self._atomic_swap_static_symlink(static_key, release.id)
                    swapped_static_links.append((key_root, prev_target))

            verified_domains = await self._list_verified_domain_names(project.id)
            routes = self._build_routes_from_service_states(
                project_id=project.id,
                service_states=service_plans,
                tap_cname=tap_cname,
            )
            if routes:
                sablier_cnames = [
                    str(p["container_name"])
                    for p in web_plans
                    if p.get("container_name")
                ]
                self._write_multiservice_live_route(
                    project_id=project.id,
                    domain=domain,
                    custom_domains=verified_domains,
                    routes=routes,
                    scale_to_zero=bool(dep.scale_to_zero and has_web),
                    idle_timeout_seconds=dep.idle_timeout_seconds,
                    sablier_containers=sablier_cnames,
                )
                route_written = True
                ordered_rt = sorted(
                    routes,
                    key=lambda item: (
                        0 if (item.get("prefix") or "/") != "/" else 1,
                        -len(str(item.get("prefix") or "/")),
                        str(item.get("name") or ""),
                    ),
                )
                primary_rt = next((r for r in ordered_rt if (r.get("prefix") or "/") == "/"), ordered_rt[-1])
                await self._wait_for_live_route(
                    project.id,
                    expected_url=str(primary_rt["target_url"]),
                )
                verify_paths: list[str] = []
                for rt in ordered_rt:
                    pfx = str(rt.get("prefix") or "/")
                    if pfx not in verify_paths:
                        verify_paths.append(pfx)
                if "/" in verify_paths:
                    verify_paths.remove("/")
                    verify_paths.insert(0, "/")
                await self._verify_post_cutover_public_http(
                    release_id=release.id,
                    domain=domain,
                    paths=verify_paths,
                    secret_values=tuple(ms_env.values()),
                )
            else:
                self._remove_route_file(live_route)
        except Exception as exc:
            for key_root, prev_target in reversed(swapped_static_links):
                self._restore_static_symlink(key_root, prev_target)
            if route_written:
                if previous_route is not None:
                    _atomic_write_text(live_route, previous_route)
                else:
                    self._remove_route_file(live_route)
            self._remove_route_file(self._probe_route_file(release.id))
            await self.sandbox_manager.remove_deploy_release_resources(
                tap_ref=tap_cid or tap_cname or None,
                extra_container_refs=started_cids,
                teardown_project_network=False,
            )
            diag = classify_failure(
                exc,
                failing_stage="migrate" if isinstance(exc, _MigrationStageError) else "health",
                logs=log_lines[-120:],
                secret_values=[v for v in env_vars.values() if len(v) >= 4],
            )
            async with self.db.session() as db_session:
                async with db_session.begin():
                    rel_row = (
                        await db_session.execute(
                            select(DeploymentRelease).where(DeploymentRelease.id == release.id)
                        )
                    ).scalar_one()
                    rel_row.status = "failed"
                    rel_row.build_stage = "failed"
                    rel_row.error = mask_secrets(str(exc), tuple(env_vars.values()))
                    rel_row.diagnostic_json = diag.model_dump_json()
                    merged_logs = self._release_logs.get(release.id) or log_lines
                    rel_row.logs_text = "\n".join(merged_logs[-500:]) if merged_logs else None
                    dep_row = (
                        await db_session.execute(select(Deployment).where(Deployment.id == dep.id))
                    ).scalar_one()
                    dep_row.last_error = rel_row.error
                    if not dep_row.active_release_id:
                        dep_row.status = "failed"
                    dep_row.updated_at = utcnow()
            await self._emit_release_event(
                release.id,
                line=f"[error] Multi-service deploy failed: {exc}",
                stage="failed",
                status_val="failed",
                error=str(exc),
                diagnostic=diag,
                done=True,
                secret_values=[v for v in env_vars.values() if len(v) >= 4],
            )
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail=mask_secrets(str(exc), tuple(env_vars.values())),
            ) from exc

        serialized_states: list[dict[str, Any]] = []
        for p in service_plans:
            st_obj = p.get("stack")
            serialized_states.append(
                {
                    "name": p["name"],
                    "service_type": p["service_type"],
                    "root_dir": p["root_dir"],
                    "route_prefix": p.get("route_prefix"),
                    "content_hash": p["content_hash"],
                    "image_ref": p["image_ref"],
                    "static_path": p.get("static_path"),
                    "port": p.get("port"),
                    "reused_cached": bool(p.get("reused_cached", False)),
                    "status": "live",
                    "container_id": p.get("container_id"),
                    "container_name": p.get("container_name"),
                    "tap_port": p.get("tap_port"),
                    "stack_json": st_obj.model_dump_json() if isinstance(st_obj, DetectedStack) else p.get("stack_json"),
                }
            )

        primary_entry = next((s for s in serialized_states if s["service_type"] == "web"), serialized_states[0])
        old_cleanup_batches: list[tuple[str | None, str | None, list[str]]] = []
        async with self.db.session() as db_session:
            async with db_session.begin():
                dep_row = (
                    await db_session.execute(select(Deployment).where(Deployment.id == dep.id))
                ).scalar_one()
                prev_active_id = dep_row.active_release_id
                all_rels = (
                    await db_session.execute(
                        select(DeploymentRelease).where(DeploymentRelease.deployment_id == dep.id)
                    )
                ).scalars().all()
                now = utcnow()
                for r in all_rels:
                    if r.id == release.id:
                        r.status = "live"
                        r.build_stage = "live"
                        r.commit_sha = commit_sha
                        r.build_duration_ms = build_duration_ms
                        r.image_ref = str(primary_entry["image_ref"])
                        r.container_id = primary_entry.get("container_id")
                        r.container_name = primary_entry.get("container_name")
                        r.tap_container_id = tap_cid or None
                        r.tap_container_name = tap_cname or None
                        r.network_name = proj_net
                        r.port = primary_entry.get("port")
                        r.service_states_json = json.dumps(serialized_states)
                        r.deployed_at = now
                        r.error = None
                        r.diagnostic_json = None
                        merged_logs = self._release_logs.get(release.id) or log_lines
                        if merged_logs:
                            r.logs_text = "\n".join(merged_logs[-500:])
                    elif r.id == prev_active_id or r.status == "live":
                        extra_refs = [
                            str(s.get("container_id") or s.get("container_name"))
                            for s in self._parse_release_service_states_raw(r)
                            if (s.get("container_id") or s.get("container_name"))
                        ]
                        if r.container_id or r.tap_container_id or extra_refs:
                            old_cleanup_batches.append(
                                (
                                    r.container_id or r.container_name,
                                    r.tap_container_id or r.tap_container_name,
                                    extra_refs,
                                )
                            )
                        r.status = "superseded"
                        r.container_id = None
                        r.container_name = None
                        r.tap_container_id = None
                        r.tap_container_name = None
                        r.network_name = None

                dep_row.active_release_id = release.id
                dep_row.service_type = eff_dep_type
                dep_row.image_ref = str(primary_entry["image_ref"])
                dep_row.domain = domain
                dep_row.status = "live"
                if eff_dep_type != "web":
                    dep_row.scale_to_zero = False
                if resolved_data_vol:
                    dep_row.data_volume_name = resolved_data_vol
                dep_row.detected_port = primary_entry.get("port")
                dep_row.last_error = None
                dep_row.updated_at = now

        for old_app, old_tap, old_extras in old_cleanup_batches:
            await self.sandbox_manager.remove_deploy_release_resources(
                container_ref=old_app,
                tap_ref=old_tap,
                extra_container_refs=old_extras,
                teardown_project_network=False,
            )

        await self._prune_old_release_images(dep.id, active_release_id=release.id)
        for p in service_plans:
            if p["service_type"] == "static":
                await self._prune_old_static_releases(
                    dep.id,
                    project_id=f"{project.id}__{p['name']}",
                    active_release_id=release.id,
                )

        await self._emit_release_event(
            release.id,
            line=f"[branchbox] Multi-service release v{release.version} live at {self._deployment_url(domain)}",
            stage="live",
            status_val="live",
            done=True,
        )
        await self._flush_release_logs_to_db(release.id, stage="live")
        return await self._reload_deployment_response(dep.id)

    async def _run_async_release_job(
        self,
        *,
        project_id: str,
        dep_id: str,
        release_id: str,
        target_branch: str,
        explicit_service_type: bool = False,
        explicit_data_volume: bool | None = None,
    ) -> None:
        lock = self._get_lock(project_id)
        async with lock:
            async with self.db.session() as db_session:
                project = (
                    await db_session.execute(
                        select(Project)
                        .options(selectinload(Project.services))
                        .where(Project.id == project_id)
                    )
                ).scalar_one_or_none()
                dep = (
                    await db_session.execute(select(Deployment).where(Deployment.id == dep_id))
                ).scalar_one_or_none()
                release = (
                    await db_session.execute(
                        select(DeploymentRelease).where(DeploymentRelease.id == release_id)
                    )
                ).scalar_one_or_none()
            if project is None or dep is None or release is None:
                return
            await self._execute_release_pipeline_locked(
                project=project,
                dep=dep,
                release=release,
                target_branch=target_branch,
                raise_on_error=False,
                explicit_service_type=explicit_service_type,
                explicit_data_volume=explicit_data_volume,
            )

    async def deploy_project(
        self,
        *,
        project_id: str,
        principal: AuthPrincipal,
        payload: DeployProjectRequest | None = None,
    ) -> DeploymentResponse:
        req = payload or DeployProjectRequest()
        lock = self._get_lock(project_id)
        async with lock:
            project, existing_dep, existing_releases = await self._load_owned_deployment(
                project_id,
                principal,
                require_deployment=False,
            )
            if req.services is not None:
                await self.project_service.sync_project_services(project.id, req.services)
            if self.tenant_infra is not None:
                if req.attach_managed_pg is True or bool(getattr(project, "managed_pg_enabled", False)):
                    await self.tenant_infra.ensure_project_postgres(project.id)
                if req.attach_managed_redis is True or bool(getattr(project, "managed_redis_enabled", False)):
                    await self.tenant_infra.ensure_project_redis(project.id)
            async with self.db.session() as db_session:
                project = (
                    await db_session.execute(
                        select(Project)
                        .options(selectinload(Project.services))
                        .where(Project.id == project_id)
                    )
                ).scalar_one()

            if req.env_vars:
                await self.project_service.upsert_secrets(
                    project_id=project_id,
                    principal=principal,
                    secrets_map=(
                        dict(req.env_vars)
                        if isinstance(req.env_vars, dict)
                        else {item.key: item.value for item in req.env_vars}
                    ),
                )

            deploy_mode = "manual"
            runtime = (
                req.runtime
                if req.runtime is not None
                else (
                    existing_dep.runtime
                    if existing_dep is not None
                    and getattr(existing_dep, "runtime", None) in {"node20", "python312", "polyglot", "static", "dockerfile"}
                    else getattr(project, "runtime", "node20") or "node20"
                )
            )
            source_mode: SourceMode = (
                req.source_mode
                if req.source_mode is not None
                else (
                    existing_dep.source_mode  # type: ignore[assignment]
                    if existing_dep is not None and getattr(existing_dep, "source_mode", None) in {"git", "workspace"}
                    else (
                        project.source_mode  # type: ignore[assignment]
                        if getattr(project, "source_mode", None) in {"git", "workspace"}
                        else ("workspace" if project.source_type == "upload" else "git")
                    )
                )
            )
            hosting_mode: HostingMode = (
                req.hosting_mode
                if req.hosting_mode is not None
                else (
                    "always_on"
                    if req.scale_to_zero is False
                    else (
                        "scale_to_zero"
                        if req.scale_to_zero is True
                        else (
                            existing_dep.hosting_mode  # type: ignore[assignment]
                            if existing_dep is not None and getattr(existing_dep, "hosting_mode", None) in {"scale_to_zero", "always_on"}
                            else (
                                project.hosting_mode  # type: ignore[assignment]
                                if getattr(project, "hosting_mode", None) in {"scale_to_zero", "always_on"}
                                else "scale_to_zero"
                            )
                        )
                    )
                )
            )
            idle_sleep_minutes = (
                int(req.idle_sleep_minutes)
                if req.idle_sleep_minutes is not None
                else (
                    max(1, round(int(req.idle_timeout_seconds) / 60))
                    if req.idle_timeout_seconds is not None
                    else (
                        int(getattr(existing_dep, "idle_sleep_minutes", 0) or 0)
                        if existing_dep is not None and getattr(existing_dep, "idle_sleep_minutes", None)
                        else int(getattr(project, "idle_sleep_minutes", 15) or 15)
                    )
                )
            )
            explicit_service_type = req.service_type is not None or (
                existing_dep is not None and getattr(existing_dep, "service_type", None) in {"web", "static", "worker"}
            )
            proj_svc_list = list(getattr(project, "services", []) or [])
            default_from_services: ServiceType = "web"
            if proj_svc_list:
                if all(s.service_type == "worker" for s in proj_svc_list):
                    default_from_services = "worker"
                elif all(s.service_type == "static" for s in proj_svc_list):
                    default_from_services = "static"
            resolved_prelim_type: ServiceType = (
                req.service_type
                if req.service_type is not None
                else (
                    "static"
                    if deploy_mode == "manual" and runtime == "static"
                    else (
                        "web"
                        if deploy_mode == "manual" and not proj_svc_list
                        else (
                            existing_dep.service_type  # type: ignore[assignment]
                            if existing_dep is not None and getattr(existing_dep, "service_type", None) in {"web", "static", "worker"}
                            else (
                                default_from_services
                                if proj_svc_list
                                else (
                                    "static"
                                    if (req.framework_preset or "").strip().lower() in {"vite", "cra", "static"} and not (req.start_command or req.start_cmd)
                                    else "web"
                                )
                            )
                        )
                    )
                )
            )
            scale_to_zero = (
                req.scale_to_zero
                if req.scale_to_zero is not None
                else (hosting_mode == "scale_to_zero")
            )
            if resolved_prelim_type in {"static", "worker"}:
                scale_to_zero = False
            if resolved_prelim_type != "static" and not scale_to_zero:
                await self._check_always_on_quota(
                    user_id=project.user_id,
                    exclude_project_id=project.id,
                )

            subdomain = await self._allocate_unique_subdomain(project, req.subdomain, existing_dep)
            domain = f"{subdomain}.{self.settings.deploy_base_domain}"
            idle_timeout = (
                req.idle_timeout_seconds
                if req.idle_timeout_seconds is not None
                else (
                    int(idle_sleep_minutes) * 60
                    if req.idle_sleep_minutes is not None
                    else (
                        existing_dep.idle_timeout_seconds
                        if existing_dep is not None
                        else (int(idle_sleep_minutes) * 60 or self.settings.default_idle_timeout_seconds)
                    )
                )
            )
            memory_mb = (
                req.memory_limit_mb
                if req.memory_limit_mb is not None
                else (
                    existing_dep.memory_limit_mb
                    if existing_dep is not None
                    else self.settings.default_deploy_memory_mb
                )
            )
            cpu_limit = (
                req.cpu_limit
                if req.cpu_limit is not None
                else (
                    existing_dep.cpu_limit
                    if existing_dep is not None
                    else self.settings.default_deploy_cpu
                )
            )
            if resolved_prelim_type == "static":
                data_vol_name = None
            elif req.enable_data_volume is False:
                data_vol_name = None
            elif req.enable_data_volume is True:
                data_vol_name = (
                    existing_dep.data_volume_name
                    if existing_dep is not None and existing_dep.data_volume_name
                    else f"branchbox-data-{project.id}"
                )
            else:
                data_vol_name = existing_dep.data_volume_name if existing_dep is not None else None
            target_branch = (
                validate_branch_name(req.branch)
                if req.branch is not None and req.branch.strip()
                else ((existing_dep.branch if existing_dep and existing_dep.branch else None) or project.default_branch)
            )
            req_fields = req.model_fields_set
            root_dir = (
                req.root_directory
                if "root_directory" in req_fields and req.root_directory is not None
                else (
                    req.root_dir
                    if "root_dir" in req_fields and req.root_dir is not None
                    else (
                        existing_dep.root_dir
                        if existing_dep is not None and existing_dep.root_dir
                        else (getattr(project, "root_directory", ".") or ".")
                    )
                )
            )
            framework_preset = (
                req.framework_preset.strip() or None
                if req.framework_preset is not None
                else (existing_dep.framework_preset if existing_dep is not None else None)
            )
            install_cmd = (
                req.install_command
                if "install_command" in req_fields
                else (
                    req.install_cmd
                    if "install_cmd" in req_fields
                    else (
                        existing_dep.install_cmd
                        if existing_dep is not None
                        else getattr(project, "install_command", None)
                    )
                )
            )
            build_cmd = (
                req.build_command
                if "build_command" in req_fields
                else (
                    req.build_cmd
                    if "build_cmd" in req_fields
                    else (
                        existing_dep.build_cmd
                        if existing_dep is not None
                        else getattr(project, "build_command", None)
                    )
                )
            )
            start_cmd = (
                req.start_command
                if "start_command" in req_fields
                else (
                    req.start_cmd
                    if "start_cmd" in req_fields
                    else (
                        existing_dep.start_cmd
                        if existing_dep is not None
                        else getattr(project, "start_command", None)
                    )
                )
            )
            output_dir = (
                req.output_directory
                if "output_directory" in req_fields
                else (
                    req.output_dir
                    if "output_dir" in req_fields
                    else (
                        existing_dep.output_dir
                        if existing_dep is not None
                        else getattr(project, "output_directory", None)
                    )
                )
            )
            dockerfile_path = (
                req.dockerfile_path
                if "dockerfile_path" in req_fields
                else (
                    existing_dep.dockerfile_path
                    if existing_dep is not None and getattr(existing_dep, "dockerfile_path", None)
                    else (getattr(project, "dockerfile_path", "Dockerfile") or "Dockerfile")
                )
            )
            app_port = int(
                req.app_port
                if req.app_port is not None
                else (
                    existing_dep.app_port
                    if existing_dep is not None and getattr(existing_dep, "app_port", None)
                    else (getattr(project, "app_port", 3000) or 3000)
                )
            )
            healthcheck_path = str(
                req.healthcheck_path
                if req.healthcheck_path is not None
                else (
                    existing_dep.healthcheck_path
                    if existing_dep is not None and getattr(existing_dep, "healthcheck_path", None)
                    else (getattr(project, "healthcheck_path", "/") or "/")
                )
            )
            release_command = (
                req.release_command.strip() or None
                if req.release_command is not None
                else (existing_dep.release_command if existing_dep is not None else None)
            )
            auto_deploy = False
            trigger_type = (req.trigger_type or "manual").strip() or "manual"
            commit_message = req.commit_message.strip() if req.commit_message else None
            requested_commit_sha = req.commit_sha.strip()[:64] if req.commit_sha and req.commit_sha.strip() else None

            if len(proj_svc_list) < 2:
                try:
                    validate_manual_deploy_config(
                        runtime=runtime,  # type: ignore[arg-type]
                        root_directory=root_dir or ".",
                        install_command=install_cmd,
                        build_command=build_cmd,
                        start_command=start_cmd,
                        output_directory=output_dir,
                        dockerfile_path=dockerfile_path,
                        app_port=app_port,
                        healthcheck_path=healthcheck_path,
                    )
                except Exception as exc:
                    raise HTTPException(
                        status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                        detail=str(exc),
                    ) from exc

            next_version = (max((r.version for r in existing_releases), default=0)) + 1
            release_id = f"rel_{secrets.token_hex(6)}"
            image_ref = f"branchbox-registry:5000/deploy-{project.id}:v{next_version}"
            now = utcnow()

            async with self.db.session() as db_session:
                async with db_session.begin():
                    if existing_dep is None:
                        dep_row = Deployment(
                            id=f"dep_{secrets.token_hex(6)}",
                            project_id=project.id,
                            subdomain=subdomain,
                            service_type=resolved_prelim_type,
                            image_ref=image_ref,
                            domain=domain,
                            status="building",
                            active_release_id=None,
                            scale_to_zero=scale_to_zero,
                            idle_timeout_seconds=idle_timeout,
                            memory_limit_mb=memory_mb,
                            cpu_limit=cpu_limit,
                            data_volume_name=data_vol_name,
                            auto_deploy=auto_deploy,
                            branch=target_branch,
                            root_dir=root_dir or ".",
                            framework_preset=framework_preset,
                            install_cmd=install_cmd,
                            build_cmd=build_cmd,
                            start_cmd=start_cmd,
                            output_dir=output_dir,
                            release_command=release_command,
                            deploy_mode="manual",
                            runtime=runtime,
                            dockerfile_path=dockerfile_path,
                            app_port=app_port,
                            healthcheck_path=healthcheck_path,
                            source_mode=source_mode,
                            hosting_mode=hosting_mode,
                            idle_sleep_minutes=idle_sleep_minutes,
                            created_at=now,
                            updated_at=now,
                        )
                        db_session.add(dep_row)
                        await db_session.flush()
                    else:
                        dep_row = (
                            await db_session.execute(
                                select(Deployment).where(Deployment.id == existing_dep.id)
                            )
                        ).scalar_one()
                        dep_row.subdomain = subdomain
                        dep_row.service_type = resolved_prelim_type
                        dep_row.domain = domain
                        dep_row.scale_to_zero = scale_to_zero
                        dep_row.idle_timeout_seconds = idle_timeout
                        dep_row.memory_limit_mb = memory_mb
                        dep_row.cpu_limit = cpu_limit
                        dep_row.data_volume_name = data_vol_name
                        dep_row.auto_deploy = False
                        dep_row.branch = target_branch
                        dep_row.root_dir = root_dir or "."
                        dep_row.framework_preset = framework_preset
                        dep_row.install_cmd = install_cmd
                        dep_row.build_cmd = build_cmd
                        dep_row.start_cmd = start_cmd
                        dep_row.output_dir = output_dir
                        dep_row.release_command = release_command
                        dep_row.deploy_mode = "manual"
                        dep_row.runtime = runtime
                        dep_row.dockerfile_path = dockerfile_path
                        dep_row.app_port = app_port
                        dep_row.healthcheck_path = healthcheck_path
                        dep_row.source_mode = source_mode
                        dep_row.hosting_mode = hosting_mode
                        dep_row.idle_sleep_minutes = idle_sleep_minutes
                        if not dep_row.active_release_id:
                            dep_row.status = "building"
                        dep_row.updated_at = now

                    rel_row = DeploymentRelease(
                        id=release_id,
                        deployment_id=dep_row.id,
                        project_id=project.id,
                        version=next_version,
                        commit_sha=requested_commit_sha,
                        image_ref=image_ref,
                        status="building",
                        branch=target_branch,
                        commit_message=commit_message,
                        trigger_type=trigger_type,
                        build_stage="queued",
                        created_at=now,
                    )
                    db_session.add(rel_row)

                    # Keep Project manual fields + settings_json synchronized
                    proj_row = (
                        await db_session.execute(select(Project).where(Project.id == project.id))
                    ).scalar_one()
                    proj_row.deploy_mode = "manual"
                    proj_row.auto_deploy_on_push = False
                    proj_row.runtime = runtime
                    proj_row.root_directory = root_dir or "."
                    proj_row.install_command = install_cmd
                    proj_row.build_command = build_cmd
                    proj_row.start_command = start_cmd
                    proj_row.output_directory = output_dir
                    proj_row.dockerfile_path = dockerfile_path
                    proj_row.app_port = app_port
                    proj_row.healthcheck_path = healthcheck_path
                    proj_row.source_mode = source_mode
                    proj_row.hosting_mode = hosting_mode
                    proj_row.idle_sleep_minutes = idle_sleep_minutes
                    cfg = ProjectService._parse_settings(proj_row.settings_json)
                    ov_dict = cfg.get("overrides") if isinstance(cfg.get("overrides"), dict) else {}
                    if root_dir and root_dir != ".":
                        ov_dict["root_subdir"] = root_dir
                    else:
                        ov_dict.pop("root_subdir", None)
                    for key_name, val in (
                        ("framework_preset", framework_preset),
                        ("install_cmd", install_cmd),
                        ("build_cmd", build_cmd),
                        ("start_cmd", start_cmd),
                        ("output_dir", output_dir),
                    ):
                        if val is not None:
                            ov_dict[key_name] = val
                        else:
                            ov_dict.pop(key_name, None)
                    if req.strip_amd64_platform is not None:
                        ov_dict["strip_amd64_platform"] = bool(req.strip_amd64_platform)
                    cfg["overrides"] = ov_dict
                    proj_row.settings_json = json.dumps(cfg)

                    dep_snapshot = dep_row
                    setattr(dep_snapshot, "_explicit_service_type", explicit_service_type)
                    rel_snapshot = rel_row
                    project_snapshot = (
                        await db_session.execute(
                            select(Project)
                            .options(selectinload(Project.services))
                            .where(Project.id == project.id)
                        )
                    ).scalar_one()

            if req.async_mode:
                self._release_logs[release_id] = [f"[branchbox] Release v{next_version} queued ({trigger_type})..."]
                self._release_stages[release_id] = "queued"
                task = asyncio.create_task(
                    self._run_async_release_job(
                        project_id=project.id,
                        dep_id=dep_snapshot.id,
                        release_id=release_id,
                        target_branch=target_branch,
                        explicit_service_type=explicit_service_type,
                        explicit_data_volume=req.enable_data_volume,
                    ),
                    name=f"branchbox-deploy-{release_id}",
                )
                self._deploy_tasks[release_id] = task
                task.add_done_callback(lambda _t, rid=release_id: self._deploy_tasks.pop(rid, None))
                return await self._reload_deployment_response(dep_snapshot.id)

            result = await self._execute_release_pipeline_locked(
                project=project_snapshot,
                dep=dep_snapshot,
                release=rel_snapshot,
                target_branch=target_branch,
                raise_on_error=True,
                explicit_service_type=explicit_service_type,
                explicit_data_volume=req.enable_data_volume,
            )
            assert result is not None
            return result

    async def _mark_release_build_failed(
        self,
        *,
        dep_id: str,
        release_id: str,
        exc: BaseException,
        log_lines: list[str],
        secret_values: list[str],
        error_msg: str,
    ) -> DiagnosticDetail:
        diag = classify_failure(
            exc,
            failing_stage="build",
            logs=log_lines[-160:],
            secret_values=secret_values,
        )
        effective_error = diag.summary or error_msg
        if (
            "did not complete successfully" in effective_error.lower()
            or effective_error.startswith("buildctl failed with exit code")
        ) and diag.log_tail:
            for candidate in reversed(diag.log_tail):
                low = candidate.lower()
                if "did not complete successfully" in low or low.startswith("failed to solve:"):
                    continue
                if any(
                    tok in low
                    for tok in ("error", "failed", "module not found", "syntax", "cannot ", "enoent", "erofs", "prisma")
                ):
                    effective_error = f"{error_msg.split(':', 1)[0]}: {candidate[:300]}"
                    break
        async with self.db.session() as db_session:
            async with db_session.begin():
                rel_row = (
                    await db_session.execute(
                        select(DeploymentRelease).where(DeploymentRelease.id == release_id)
                    )
                ).scalar_one()
                rel_row.status = "failed"
                rel_row.build_stage = "failed"
                rel_row.error = effective_error
                rel_row.diagnostic_json = diag.model_dump_json()
                merged_logs = self._release_logs.get(release_id) or [
                    mask_secrets(ln, secret_values) for ln in log_lines
                ]
                rel_row.logs_text = "\n".join(merged_logs[-500:]) if merged_logs else None
                dep_row = (
                    await db_session.execute(select(Deployment).where(Deployment.id == dep_id))
                ).scalar_one()
                dep_row.last_error = effective_error
                if not dep_row.active_release_id:
                    dep_row.status = "failed"
                dep_row.updated_at = utcnow()
        await self._emit_release_event(
            release_id,
            line=f"[error] {effective_error}",
            stage="failed",
            status_val="failed",
            error=effective_error,
            diagnostic=diag,
            done=True,
            secret_values=secret_values,
        )
        return diag

    async def get_project_deployments(
        self,
        *,
        project_id: str,
        principal: AuthPrincipal,
    ) -> ProjectDeploymentsResponse:
        _project, dep, releases = await self._load_owned_deployment(
            project_id,
            principal,
            require_deployment=False,
        )
        return ProjectDeploymentsResponse(
            project_id=project_id,
            deploy_base_domain=self.settings.deploy_base_domain,
            deployment=self._deployment_to_response(dep, releases, project=_project) if dep is not None else None,
        )

    async def rollback_deployment(
        self,
        *,
        project_id: str,
        principal: AuthPrincipal,
        payload: DeploymentRollbackRequest | None = None,
    ) -> DeploymentResponse:
        req = payload or DeploymentRollbackRequest()
        lock = self._get_lock(project_id)
        async with lock:
            project, dep, releases = await self._load_owned_deployment(
                project_id,
                principal,
                require_deployment=True,
            )
            assert dep is not None
            target: DeploymentRelease | None = None
            if req.release_id:
                target = next((r for r in releases if r.id == req.release_id), None)
                if target is None:
                    raise HTTPException(
                        status_code=status.HTTP_404_NOT_FOUND,
                        detail=f"Release '{req.release_id}' not found.",
                    )
            elif req.version is not None:
                target = next((r for r in releases if r.version == req.version), None)
                if target is None:
                    raise HTTPException(
                        status_code=status.HTTP_404_NOT_FOUND,
                        detail=f"Release v{req.version} not found.",
                    )
            else:
                prior = [
                    r
                    for r in sorted(releases, key=lambda x: x.version, reverse=True)
                    if r.id != dep.active_release_id and r.status in {"superseded", "stopped", "live"}
                ]
                if not prior:
                    raise HTTPException(
                        status_code=status.HTTP_400_BAD_REQUEST,
                        detail="No previous healthy release is available for rollback.",
                    )
                target = prior[0]

            if target.status not in {"superseded", "stopped", "live"}:
                raise HTTPException(
                    status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                    detail=f"Cannot roll back to failed release v{target.version}.",
                )
            if target.id == dep.active_release_id and dep.status == "live":
                return self._deployment_to_response(dep, releases, project=project)

            target_states = self._parse_release_service_states_raw(target)
            if len(target_states) >= 2:
                rollback_plans: list[dict[str, Any]] = []
                for st in target_states:
                    svc_t = str(st.get("service_type") or "web")
                    if svc_t == "static":
                        sp = Path(str(st.get("static_path") or ""))
                        if not sp.is_dir() or not any(sp.iterdir()):
                            raise HTTPException(
                                status_code=status.HTTP_409_CONFLICT,
                                detail=f"Static release artifacts for '{st.get('name')}' are no longer present.",
                            )
                    else:
                        img_ref = str(st.get("image_ref") or "")
                        try:
                            await asyncio.to_thread(self.docker.images.get, img_ref)
                        except ImageNotFound as exc:
                            raise HTTPException(
                                status_code=status.HTTP_409_CONFLICT,
                                detail=f"Rollback image '{img_ref}' is no longer present in local storage.",
                            ) from exc
                    st_stack = (
                        DetectedStack.model_validate_json(st["stack_json"])
                        if st.get("stack_json")
                        else DetectedStack(mode="standard", source="heuristic", preview_mode="production")
                    )
                    rollback_plans.append(
                        {
                            "name": st["name"],
                            "service_type": svc_t,
                            "root_dir": st.get("root_dir") or ".",
                            "route_prefix": st.get("route_prefix"),
                            "content_hash": st.get("content_hash") or "",
                            "image_ref": st.get("image_ref") or "",
                            "static_path": st.get("static_path"),
                            "port": st.get("port"),
                            "reused_cached": True,
                            "stack": st_stack,
                            "health_path": st_stack.healthcheck.path if st_stack.healthcheck else "/",
                            "expected_status": set(st_stack.healthcheck.expected_status) if st_stack.healthcheck else None,
                        }
                    )
                decrypted_secrets = await self.project_service._decrypt_project_secrets(project.id)
                runtime_env = validate_env_mapping(
                    decrypted_secrets,
                    max_keys=64,
                    label="secrets",
                    block_reserved=True,
                )
                return await self._boot_and_cutover_multiservice(
                    project=project,
                    dep=dep,
                    release=target,
                    service_plans=rollback_plans,
                    env_vars=runtime_env,
                    commit_sha=target.commit_sha,
                    build_duration_ms=target.build_duration_ms,
                    log_lines=[],
                    active_data_volume_name=dep.data_volume_name,
                )

            if target.static_path:
                static_dir = Path(target.static_path)
                if not static_dir.is_dir():
                    raise HTTPException(
                        status_code=status.HTTP_409_CONFLICT,
                        detail=(
                            f"Static release directory '{target.static_path}' is no longer present. "
                            "Trigger a fresh deploy instead."
                        ),
                    )
                return await self._cutover_static_release(
                    project=project,
                    dep=dep,
                    release=target,
                    static_dir=static_dir,
                    commit_sha=target.commit_sha,
                    build_duration_ms=target.build_duration_ms,
                    log_lines=[],
                )

            def _ensure_image_present() -> None:
                self.docker.images.get(target.image_ref)

            try:
                await asyncio.to_thread(_ensure_image_present)
            except ImageNotFound as exc:
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail=(
                        f"Rollback image '{target.image_ref}' is no longer present in local storage. "
                        "Trigger a fresh deploy instead."
                    ),
                ) from exc

            parsed_settings = ProjectService._parse_settings(project.settings_json)
            stack: DetectedStack
            if target.stack_json:
                stack = DetectedStack.model_validate_json(target.stack_json)
            elif isinstance(parsed_settings.get("deploy_stack"), dict):
                stack = DetectedStack.model_validate(parsed_settings["deploy_stack"])
            elif isinstance(parsed_settings.get("detected_stack"), dict):
                stack = DetectedStack.model_validate(parsed_settings["detected_stack"])
            else:
                stack = DetectedStack(
                    mode="standard",
                    source="heuristic",
                    primary_web_port=target.port or dep.detected_port or 3000,
                    preview_mode="production",
                )
            if target.port:
                stack = stack.model_copy(update={"primary_web_port": target.port})

            decrypted_secrets = await self.project_service._decrypt_project_secrets(project.id)
            runtime_env = validate_env_mapping(
                decrypted_secrets,
                max_keys=64,
                label="secrets",
                block_reserved=True,
            )
            if dep.data_volume_name and stack.uses_sqlite and "DATABASE_URL" not in runtime_env:
                runtime_env["DATABASE_URL"] = default_sqlite_database_url(stack)
            is_worker = dep.service_type == "worker" or stack.service_type == "worker"
            return await self._boot_and_cutover_release(
                project=project,
                dep=dep,
                release=target,
                stack=stack,
                env_vars=runtime_env,
                commit_sha=target.commit_sha,
                build_duration_ms=target.build_duration_ms,
                log_lines=[],
                is_worker=is_worker,
                active_data_volume_name=dep.data_volume_name,
            )

    async def stop_deployment(
        self,
        *,
        project_id: str,
        principal: AuthPrincipal,
    ) -> DeploymentResponse:
        lock = self._get_lock(project_id)
        async with lock:
            project, dep, releases = await self._load_owned_deployment(
                project_id,
                principal,
                require_deployment=True,
            )
            assert dep is not None
            active_rel = next((r for r in releases if r.id == dep.active_release_id), None)
            self._remove_route_file(self._live_route_file(project.id))
            if active_rel is not None:
                extra_refs = [
                    str(s.get("container_id") or s.get("container_name"))
                    for s in self._parse_release_service_states_raw(active_rel)
                    if (s.get("container_id") or s.get("container_name"))
                ]
                primary_ref = active_rel.container_id or active_rel.container_name
                await self.sandbox_manager.stop_deploy_containers(
                    container_ref=primary_ref,
                    tap_ref=active_rel.tap_container_id or active_rel.tap_container_name,
                )
                for eref in extra_refs:
                    if eref != primary_ref:
                        await self.sandbox_manager.stop_deploy_containers(container_ref=eref)

            async with self.db.session() as db_session:
                async with db_session.begin():
                    dep_row = (
                        await db_session.execute(select(Deployment).where(Deployment.id == dep.id))
                    ).scalar_one()
                    dep_row.status = "stopped"
                    dep_row.updated_at = utcnow()
                    if active_rel is not None:
                        rel_row = (
                            await db_session.execute(
                                select(DeploymentRelease).where(DeploymentRelease.id == active_rel.id)
                            )
                        ).scalar_one()
                        rel_row.status = "stopped"

            return await self._reload_deployment_response(dep.id)

    async def restart_deployment(
        self,
        *,
        project_id: str,
        principal: AuthPrincipal,
    ) -> DeploymentResponse:
        lock = self._get_lock(project_id)
        async with lock:
            project, dep, releases = await self._load_owned_deployment(
                project_id,
                principal,
                require_deployment=True,
            )
            assert dep is not None
            active_rel = next((r for r in releases if r.id == dep.active_release_id), None)
            if active_rel is None:
                raise HTTPException(
                    status_code=status.HTTP_400_BAD_REQUEST,
                    detail="No active release to restart; run deploy first.",
                )

            parsed_states = self._parse_release_service_states_raw(active_rel)
            if len(parsed_states) >= 2:
                t_ref = active_rel.tap_container_id or active_rel.tap_container_name
                c_refs = [
                    str(s.get("container_id") or s.get("container_name"))
                    for s in parsed_states
                    if s.get("service_type") != "static" and (s.get("container_id") or s.get("container_name"))
                ]
                try:
                    if t_ref:
                        await self.sandbox_manager.start_or_restart_deploy_containers(
                            container_ref=c_refs[0] if c_refs else None,
                            tap_ref=t_ref,
                        )
                        extra_crefs = c_refs[1:]
                    else:
                        extra_crefs = c_refs
                    for cref in extra_crefs:
                        await self.sandbox_manager.start_or_restart_deploy_containers(container_ref=cref)
                except (NotFound, SandboxStartupError) as exc:
                    raise HTTPException(
                        status_code=status.HTTP_409_CONFLICT,
                        detail=f"Could not restart multi-service deployment containers: {exc}",
                    ) from exc

                for s in parsed_states:
                    if s.get("service_type") == "worker" and (s.get("container_id") or s.get("container_name")):
                        await wait_for_worker_stable(
                            docker_client=self.docker,
                            container_id=str(s.get("container_id") or s.get("container_name")),
                            stability_seconds=self.settings.worker_stability_seconds,
                        )
                await self._sync_live_deploy_route(project.id)
                async with self.db.session() as db_session:
                    async with db_session.begin():
                        dep_row = (
                            await db_session.execute(select(Deployment).where(Deployment.id == dep.id))
                        ).scalar_one()
                        dep_row.status = "live"
                        dep_row.last_error = None
                        dep_row.updated_at = utcnow()
                        rel_row = (
                            await db_session.execute(
                                select(DeploymentRelease).where(DeploymentRelease.id == active_rel.id)
                            )
                        ).scalar_one()
                        rel_row.status = "live"
                return await self._reload_deployment_response(dep.id)

            if dep.service_type == "static":
                static_dir = Path(active_rel.static_path) if active_rel.static_path else (self._static_project_dir(project.id) / active_rel.id)
                if not static_dir.is_dir():
                    raise HTTPException(
                        status_code=status.HTTP_409_CONFLICT,
                        detail="Static release files are missing; trigger a fresh deploy.",
                    )
                return await self._cutover_static_release(
                    project=project,
                    dep=dep,
                    release=active_rel,
                    static_dir=static_dir,
                    commit_sha=active_rel.commit_sha,
                    build_duration_ms=active_rel.build_duration_ms,
                    log_lines=[],
                )

            c_ref = active_rel.container_id or active_rel.container_name
            t_ref = active_rel.tap_container_id or active_rel.tap_container_name
            is_worker = dep.service_type == "worker"
            if not c_ref or (not is_worker and not t_ref):
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail="Release containers are missing; trigger deploy or rollback to start fresh containers.",
                )

            try:
                await self.sandbox_manager.start_or_restart_deploy_containers(
                    container_ref=c_ref,
                    tap_ref=t_ref,
                )
            except (NotFound, SandboxStartupError) as exc:
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail=f"Could not restart deployment container: {exc}",
                ) from exc

            domain = dep.domain or f"{dep.subdomain}.{self.settings.deploy_base_domain}"
            port = active_rel.port or dep.detected_port or 3000

            if is_worker:
                try:
                    await wait_for_worker_stable(
                        docker_client=self.docker,
                        container_id=c_ref,
                        stability_seconds=self.settings.worker_stability_seconds,
                    )
                    self._remove_route_file(self._live_route_file(project.id))
                    resolved_port: int | None = None
                except DeployStartupError as exc:
                    raise HTTPException(
                        status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                        detail=f"Worker restart failed stability check: {exc}",
                    ) from exc
            else:
                tap_cname = active_rel.tap_container_name or self.sandbox_manager.deploy_tap_container_name(
                    project.id, active_rel.id
                )
                self._write_probe_route(active_rel.id, tap_cname)
                try:
                    resolved_port = await wait_for_deploy_ready(
                        docker_client=self.docker,
                        container_id=c_ref,
                        tap_container_name=tap_cname,
                        probe_router_name=self._probe_router_name(active_rel.id),
                        probe_host_header=self._probe_host_header(active_rel.id),
                        traefik_api_url=self.settings.traefik_api_url,
                        traefik_proxy_url=self.settings.traefik_proxy_url,
                        preferred_ports=[port],
                        timeout_seconds=self.settings.deploy_health_timeout_seconds,
                    )
                    verified_domains = await self._list_verified_domain_names(project.id)
                    app_cname = active_rel.container_name or self.sandbox_manager.deploy_container_name(
                        project.id, active_rel.id
                    )
                    self._write_live_deploy_route(
                        project_id=project.id,
                        domain=domain,
                        tap_cname=tap_cname,
                        custom_domains=verified_domains,
                        scale_to_zero=bool(dep.scale_to_zero),
                        idle_timeout_seconds=dep.idle_timeout_seconds,
                        app_container_name=app_cname,
                    )
                except DeployStartupError as exc:
                    raise HTTPException(
                        status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                        detail=f"Deployment restart failed health check: {exc}",
                    ) from exc
                finally:
                    self._remove_route_file(self._probe_route_file(active_rel.id))

            async with self.db.session() as db_session:
                async with db_session.begin():
                    dep_row = (
                        await db_session.execute(select(Deployment).where(Deployment.id == dep.id))
                    ).scalar_one()
                    dep_row.status = "live"
                    dep_row.detected_port = resolved_port
                    dep_row.last_error = None
                    dep_row.updated_at = utcnow()
                    rel_row = (
                        await db_session.execute(
                            select(DeploymentRelease).where(DeploymentRelease.id == active_rel.id)
                        )
                    ).scalar_one()
                    rel_row.status = "live"
                    rel_row.port = resolved_port

            return await self._reload_deployment_response(dep.id)

    async def cleanup_project_deployments(
        self,
        project_id: str,
        *,
        delete_data: bool = True,
    ) -> str | None:
        async with self.db.session() as db_session:
            dep = (
                await db_session.execute(
                    select(Deployment)
                    .options(selectinload(Deployment.releases))
                    .where(Deployment.project_id == project_id)
                )
            ).scalar_one_or_none()
        if dep is None:
            self._remove_route_file(self._live_route_file(project_id))
            await self.sandbox_manager.remove_deploy_release_resources(
                network_name=f"bb-proj-{project_id}",
                teardown_project_network=True,
            )
            return None

        dep_id = dep.id
        for rel in dep.releases:
            self._remove_route_file(self._probe_route_file(rel.id))
            extra_refs = [
                str(s.get("container_id") or s.get("container_name"))
                for s in self._parse_release_service_states_raw(rel)
                if (s.get("container_id") or s.get("container_name"))
            ]
            is_proj_net = bool(rel.network_name and rel.network_name.startswith("bb-proj-"))
            await self.sandbox_manager.remove_deploy_release_resources(
                container_ref=rel.container_id or rel.container_name,
                tap_ref=rel.tap_container_id or rel.tap_container_name,
                network_name=None if is_proj_net else rel.network_name,
                extra_container_refs=extra_refs,
            )
            rel_imgs = [rel.image_ref] if rel.image_ref else []
            for s in self._parse_release_service_states_raw(rel):
                if s.get("image_ref"):
                    rel_imgs.append(str(s["image_ref"]))
            for img_ref in dict.fromkeys(rel_imgs):
                if img_ref and not img_ref.startswith("static-host://"):
                    await self.sandbox_manager.remove_image_if_exists(img_ref)

        await self.sandbox_manager.remove_deploy_release_resources(
            network_name=f"bb-proj-{project_id}",
            teardown_project_network=True,
        )
        self._remove_route_file(self._live_route_file(project_id))
        shutil.rmtree(self._static_project_dir(project_id), ignore_errors=True)
        for ms_dir in self.settings.static_host_dir.glob(f"{project_id}__*"):
            shutil.rmtree(ms_dir, ignore_errors=True)
        if delete_data and dep.data_volume_name:
            await self.sandbox_manager.remove_workspace_volume_if_exists(dep.data_volume_name)

        async with self.db.session() as db_session:
            async with db_session.begin():
                row = (
                    await db_session.execute(select(Deployment).where(Deployment.id == dep_id))
                ).scalar_one_or_none()
                if row is not None:
                    await db_session.delete(row)

        return dep_id

    async def delete_deployment(
        self,
        *,
        project_id: str,
        principal: AuthPrincipal,
        delete_data: bool = True,
    ) -> DeleteDeploymentResponse:
        lock = self._get_lock(project_id)
        async with lock:
            await self._load_owned_deployment(
                project_id,
                principal,
                require_deployment=True,
            )
            dep_id = await self.cleanup_project_deployments(project_id, delete_data=delete_data)
            return DeleteDeploymentResponse(
                project_id=project_id,
                deployment_id=dep_id,
                deleted=True,
                message="Production deployment, containers, routes, and release images deleted.",
            )

    async def update_deployment_settings(
        self,
        *,
        project_id: str,
        principal: AuthPrincipal,
        req: DeploymentUpdateRequest,
    ) -> DeploymentResponse:
        lock = self._get_lock(project_id)
        async with lock:
            project, dep, _ = await self._load_owned_deployment(
                project_id,
                principal,
                require_deployment=True,
            )
            assert dep is not None
            async with self.db.session() as db_session:
                async with db_session.begin():
                    dep_row = (
                        await db_session.execute(select(Deployment).where(Deployment.id == dep.id))
                    ).scalar_one()
                    if req.service_type is not None:
                        dep_row.service_type = req.service_type
                        if req.service_type in {"static", "worker"}:
                            dep_row.scale_to_zero = False
                    eff_svc_type = dep_row.service_type
                    if req.scale_to_zero is True and eff_svc_type == "worker":
                        raise HTTPException(
                            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                            detail="Background Worker deployments run Always-On and cannot enable scale-to-zero.",
                        )
                    if req.scale_to_zero is False and dep_row.scale_to_zero is True and eff_svc_type != "static":
                        always_on_count = (
                            await db_session.execute(
                                select(func.count(Deployment.id))
                                .join(Project, Project.id == Deployment.project_id)
                                .where(
                                    Project.user_id == project.user_id,
                                    Deployment.id != dep_row.id,
                                    Deployment.scale_to_zero.is_(False),
                                    Deployment.service_type != "static",
                                    Deployment.status.in_(("building", "starting", "live", "sleeping")),
                                )
                            )
                        ).scalar_one()
                        if always_on_count >= self.settings.max_always_on_deployments_per_user:
                            raise HTTPException(
                                status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                                detail=(
                                    f"Always-On deployment quota reached "
                                    f"(max {self.settings.max_always_on_deployments_per_user} per user). "
                                    "Enable scale-to-zero on an existing Always-On deployment first."
                                ),
                            )
                    if req.scale_to_zero is not None and eff_svc_type not in {"static", "worker"}:
                        dep_row.scale_to_zero = req.scale_to_zero
                    if req.idle_timeout_seconds is not None:
                        dep_row.idle_timeout_seconds = req.idle_timeout_seconds
                    req_fields = req.model_fields_set
                    dep_row.auto_deploy = False
                    dep_row.deploy_mode = "manual"
                    if req.runtime is not None:
                        dep_row.runtime = req.runtime
                        if req.runtime == "static":
                            dep_row.service_type = "static"
                            dep_row.scale_to_zero = False
                        elif dep_row.service_type == "static":
                            dep_row.service_type = "web"
                    if req.source_mode is not None:
                        dep_row.source_mode = req.source_mode
                    if req.hosting_mode is not None:
                        dep_row.hosting_mode = req.hosting_mode
                        if dep_row.service_type not in {"static", "worker"}:
                            dep_row.scale_to_zero = req.hosting_mode == "scale_to_zero"
                    if req.idle_sleep_minutes is not None:
                        dep_row.idle_sleep_minutes = int(req.idle_sleep_minutes)
                        dep_row.idle_timeout_seconds = int(req.idle_sleep_minutes) * 60
                    if req.branch is not None:
                        dep_row.branch = validate_branch_name(req.branch) if req.branch.strip() else None
                    if "root_directory" in req_fields:
                        dep_row.root_dir = (req.root_directory or "").strip() or "."
                    elif req.root_dir is not None:
                        dep_row.root_dir = req.root_dir.strip() or "."
                    if req.framework_preset is not None:
                        dep_row.framework_preset = req.framework_preset.strip() or None
                    if "install_command" in req_fields:
                        dep_row.install_cmd = req.install_command
                    elif req.install_cmd is not None:
                        dep_row.install_cmd = req.install_cmd
                    if "build_command" in req_fields:
                        dep_row.build_cmd = req.build_command
                    elif req.build_cmd is not None:
                        dep_row.build_cmd = req.build_cmd
                    if "start_command" in req_fields:
                        dep_row.start_cmd = req.start_command
                    elif req.start_cmd is not None:
                        dep_row.start_cmd = req.start_cmd
                    if "output_directory" in req_fields:
                        dep_row.output_dir = req.output_directory
                    elif req.output_dir is not None:
                        dep_row.output_dir = req.output_dir
                    if "dockerfile_path" in req_fields:
                        dep_row.dockerfile_path = req.dockerfile_path
                    if req.app_port is not None:
                        dep_row.app_port = int(req.app_port)
                    if req.healthcheck_path is not None:
                        dep_row.healthcheck_path = req.healthcheck_path
                    if req.release_command is not None:
                        dep_row.release_command = req.release_command.strip() or None
                    dep_row.updated_at = utcnow()

                    # Sync updated deployment config onto parent Project row
                    proj_row = (
                        await db_session.execute(select(Project).where(Project.id == project_id))
                    ).scalar_one()
                    proj_row.auto_deploy_on_push = False
                    proj_row.deploy_mode = "manual"
                    if req.source_mode is not None:
                        proj_row.source_mode = dep_row.source_mode
                    if req.hosting_mode is not None:
                        proj_row.hosting_mode = dep_row.hosting_mode
                    if req.idle_sleep_minutes is not None:
                        proj_row.idle_sleep_minutes = dep_row.idle_sleep_minutes
                    if req.runtime is not None:
                        proj_row.runtime = dep_row.runtime
                    if "root_directory" in req_fields or req.root_dir is not None:
                        proj_row.root_directory = dep_row.root_dir
                    if "install_command" in req_fields or req.install_cmd is not None:
                        proj_row.install_command = dep_row.install_cmd
                    if "build_command" in req_fields or req.build_cmd is not None:
                        proj_row.build_command = dep_row.build_cmd
                    if "start_command" in req_fields or req.start_cmd is not None:
                        proj_row.start_command = dep_row.start_cmd
                    if "output_directory" in req_fields or req.output_dir is not None:
                        proj_row.output_directory = dep_row.output_dir
                    if "dockerfile_path" in req_fields:
                        proj_row.dockerfile_path = dep_row.dockerfile_path
                    if req.app_port is not None:
                        proj_row.app_port = dep_row.app_port
                    if req.healthcheck_path is not None:
                        proj_row.healthcheck_path = dep_row.healthcheck_path

            await self._sync_live_deploy_route(project_id)
            return await self._reload_deployment_response(dep.id)

    def _custom_domain_to_response(
        self,
        cd: CustomDomain,
        *,
        cname_target: str,
    ) -> CustomDomainResponse:
        return CustomDomainResponse(
            id=cd.id,
            project_id=cd.project_id,
            domain=cd.domain,
            verification_token=cd.verification_token,
            txt_record_name=f"_branchbox.{cd.domain}",
            txt_record_value=cd.verification_token,
            cname_target=cname_target,
            verified=bool(cd.verified),
            verified_at=ensure_utc(cd.verified_at).isoformat() if cd.verified_at else None,
            last_checked_at=ensure_utc(cd.last_checked_at).isoformat() if cd.last_checked_at else None,
            last_error=cd.last_error,
            created_at=ensure_utc(cd.created_at).isoformat(),
            updated_at=ensure_utc(cd.updated_at).isoformat(),
        )

    def _cname_target_for(self, dep: Deployment | None) -> str:
        if dep is not None:
            return dep.domain or f"{dep.subdomain}.{self.settings.deploy_base_domain}"
        return self.settings.deploy_base_domain

    async def list_custom_domains(
        self,
        *,
        project_id: str,
        principal: AuthPrincipal,
    ) -> CustomDomainListResponse:
        _, dep, _ = await self._load_owned_deployment(
            project_id,
            principal,
            require_deployment=False,
        )
        cname_target = self._cname_target_for(dep)
        async with self.db.session() as db_session:
            rows = (
                await db_session.execute(
                    select(CustomDomain)
                    .where(CustomDomain.project_id == project_id)
                    .order_by(CustomDomain.created_at.asc())
                )
            ).scalars().all()
        return CustomDomainListResponse(
            project_id=project_id,
            domains=[self._custom_domain_to_response(r, cname_target=cname_target) for r in rows],
        )

    async def add_custom_domain(
        self,
        *,
        project_id: str,
        principal: AuthPrincipal,
        req: CustomDomainCreateRequest,
    ) -> CustomDomainResponse:
        _, dep, _ = await self._load_owned_deployment(
            project_id,
            principal,
            require_deployment=False,
        )
        domain = validate_custom_domain(req.domain, self.settings)
        cname_target = self._cname_target_for(dep)
        now = utcnow()
        token = f"branchbox-verify={secrets.token_urlsafe(18)}"
        cd = CustomDomain(
            id=f"dom_{secrets.token_hex(8)}",
            project_id=project_id,
            domain=domain,
            verification_token=token,
            verified=False,
            created_at=now,
            updated_at=now,
        )
        async with self.db.session() as db_session:
            async with db_session.begin():
                existing = (
                    await db_session.execute(
                        select(CustomDomain).where(CustomDomain.domain == domain)
                    )
                ).scalar_one_or_none()
                if existing is not None:
                    raise HTTPException(
                        status_code=status.HTTP_409_CONFLICT,
                        detail=f"Custom domain '{domain}' is already registered.",
                    )
                db_session.add(cd)
            await db_session.refresh(cd)
        return self._custom_domain_to_response(cd, cname_target=cname_target)

    async def verify_custom_domain(
        self,
        *,
        project_id: str,
        domain_id: str,
        principal: AuthPrincipal,
    ) -> CustomDomainVerifyResponse:
        _, dep, _ = await self._load_owned_deployment(
            project_id,
            principal,
            require_deployment=False,
        )
        cname_target = self._cname_target_for(dep)
        async with self.db.session() as db_session:
            cd = (
                await db_session.execute(
                    select(CustomDomain).where(
                        CustomDomain.id == domain_id,
                        CustomDomain.project_id == project_id,
                    )
                )
            ).scalar_one_or_none()
        if cd is None:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Custom domain not found.",
            )

        timeout = self.settings.custom_domain_dns_timeout_seconds
        cname_records, txt_records = await asyncio.gather(
            self.dns_lookup(cd.domain, "CNAME", timeout),
            self.dns_lookup(f"_branchbox.{cd.domain}", "TXT", timeout),
        )

        accepted_cnames = {
            cname_target.lower().rstrip("."),
            self.settings.deploy_base_domain.lower().rstrip("."),
            self.settings.base_domain.lower().rstrip("."),
        }
        matched_by = "none"
        if any(rec.strip().lower().rstrip(".") in accepted_cnames for rec in cname_records):
            matched_by = "cname"
        elif any(rec.strip() == cd.verification_token for rec in txt_records):
            matched_by = "txt"

        now = utcnow()
        async with self.db.session() as db_session:
            async with db_session.begin():
                cd_row = (
                    await db_session.execute(
                        select(CustomDomain).where(CustomDomain.id == cd.id)
                    )
                ).scalar_one()
                cd_row.last_checked_at = now
                cd_row.updated_at = now
                if matched_by != "none":
                    cd_row.verified = True
                    cd_row.verified_at = cd_row.verified_at or now
                    cd_row.last_error = None
                else:
                    cd_row.verified = False
                    cd_row.last_error = (
                        f"DNS verification failed for '{cd.domain}'. "
                        f"Create CNAME -> {cname_target} or TXT _branchbox.{cd.domain} = {cd.verification_token}."
                    )
            await db_session.refresh(cd_row)

        if matched_by != "none":
            await self._sync_live_deploy_route(project_id)
            return CustomDomainVerifyResponse(
                domain=self._custom_domain_to_response(cd_row, cname_target=cname_target),
                verified=True,
                matched_by=matched_by,  # type: ignore[arg-type]
                message=f"Verified custom domain '{cd_row.domain}' via {matched_by.upper()}.",
            )

        return CustomDomainVerifyResponse(
            domain=self._custom_domain_to_response(cd_row, cname_target=cname_target),
            verified=False,
            matched_by="none",
            message=cd_row.last_error or "DNS verification failed.",
        )

    async def delete_custom_domain(
        self,
        *,
        project_id: str,
        domain_id: str,
        principal: AuthPrincipal,
    ) -> DeleteCustomDomainResponse:
        await self._load_owned_deployment(
            project_id,
            principal,
            require_deployment=False,
        )
        async with self.db.session() as db_session:
            async with db_session.begin():
                cd_row = (
                    await db_session.execute(
                        select(CustomDomain).where(
                            CustomDomain.id == domain_id,
                            CustomDomain.project_id == project_id,
                        )
                    )
                ).scalar_one_or_none()
                if cd_row is None:
                    raise HTTPException(
                        status_code=status.HTTP_404_NOT_FOUND,
                        detail="Custom domain not found.",
                    )
                await db_session.delete(cd_row)

        await self._sync_live_deploy_route(project_id)
        return DeleteCustomDomainResponse(
            project_id=project_id,
            domain_id=domain_id,
            deleted=True,
            message="Custom domain removed.",
        )

    @staticmethod
    def _calc_container_stats(stats: dict[str, Any]) -> tuple[float, int, int, float, int]:
        cpu_stats = stats.get("cpu_stats") or {}
        precpu_stats = stats.get("precpu_stats") or {}
        cpu_delta = float((cpu_stats.get("cpu_usage") or {}).get("total_usage") or 0) - float(
            (precpu_stats.get("cpu_usage") or {}).get("total_usage") or 0
        )
        system_delta = float(cpu_stats.get("system_cpu_usage") or 0) - float(
            precpu_stats.get("system_cpu_usage") or 0
        )
        online_cpus = int(
            cpu_stats.get("online_cpus")
            or len((cpu_stats.get("cpu_usage") or {}).get("percpu_usage") or [])
            or 1
        )
        cpu_pct = 0.0
        if system_delta > 0 and cpu_delta > 0:
            cpu_pct = round((cpu_delta / system_delta) * online_cpus * 100.0, 2)

        mem_stats = stats.get("memory_stats") or {}
        mem_usage = int(mem_stats.get("usage") or 0)
        cache_bytes = int((mem_stats.get("stats") or {}).get("cache") or 0)
        working_mem = max(0, mem_usage - cache_bytes)
        mem_limit = int(mem_stats.get("limit") or 0)
        mem_pct = round((working_mem / mem_limit) * 100.0, 2) if mem_limit > 0 else 0.0
        pids = int((stats.get("pids_stats") or {}).get("current") or 0)
        return cpu_pct, working_mem, mem_limit, mem_pct, pids

    @staticmethod
    def _parse_docker_timestamp(raw: str | None) -> datetime | None:
        if not raw or raw.startswith("0001-01-01"):
            return None
        try:
            cleaned = raw.replace("Z", "+00:00")
            # Python fromisoformat handles up to 6 fractional digits; trim nanoseconds if present
            if "." in cleaned:
                head, rest = cleaned.split(".", 1)
                tz_idx = max(rest.find("+"), rest.find("-"))
                if tz_idx != -1:
                    frac, tz = rest[:tz_idx], rest[tz_idx:]
                    cleaned = f"{head}.{frac[:6]}{tz}"
                else:
                    cleaned = f"{head}.{rest[:6]}"
            return ensure_utc(datetime.fromisoformat(cleaned))
        except Exception:
            return None

    async def get_deployment_metrics(
        self,
        *,
        project_id: str,
        principal: AuthPrincipal,
    ) -> DeploymentMetricsResponse:
        _, dep, releases = await self._load_owned_deployment(
            project_id,
            principal,
            require_deployment=True,
        )
        assert dep is not None
        active_rel = next((r for r in releases if r.id == dep.active_release_id), None)
        if active_rel is None and releases:
            active_rel = releases[0]

        container_status = "missing"
        started_at: str | None = None
        uptime_seconds = 0
        restart_count = 0
        oom_killed = False
        exit_code: int | None = None
        crash_reason: str | None = None
        mem_usage = 0
        mem_limit = int(dep.memory_limit_mb * 1024 * 1024)
        mem_pct = 0.0
        cpu_pct = 0.0
        pids = 0

        c_ref = (active_rel.container_id or active_rel.container_name) if active_rel else None
        if c_ref:
            def _inspect_sync() -> dict[str, Any]:
                c = self.docker.containers.get(c_ref)
                c.reload()
                attrs = getattr(c, "attrs", {}) or {}
                state = attrs.get("State") or {}
                c_status = str(getattr(c, "status", None) or state.get("Status") or "unknown").lower()
                stats_obj: dict[str, Any] = {}
                if c_status == "running":
                    try:
                        stats_obj = c.stats(stream=False) or {}
                    except Exception:
                        stats_obj = {}
                return {
                    "status": c_status,
                    "state": state,
                    "restart_count": int(attrs.get("RestartCount") or 0),
                    "stats": stats_obj,
                }

            try:
                info = await asyncio.to_thread(_inspect_sync)
                container_status = str(info["status"])
                state = info["state"]
                restart_count = int(info["restart_count"])
                oom_killed = bool(state.get("OOMKilled") or False)
                raw_exit = state.get("ExitCode")
                exit_code = int(raw_exit) if raw_exit is not None else None
                started_dt = self._parse_docker_timestamp(state.get("StartedAt"))
                if started_dt is not None:
                    started_at = started_dt.isoformat()
                    if container_status == "running":
                        uptime_seconds = max(0, int((datetime.now(UTC) - started_dt).total_seconds()))
                if info["stats"]:
                    cpu_pct, mem_usage, stat_limit, mem_pct, pids = self._calc_container_stats(info["stats"])
                    if stat_limit > 0:
                        mem_limit = stat_limit
                if oom_killed:
                    crash_reason = "Container terminated by OOM killer (memory limit exceeded)."
                elif container_status in {"exited", "dead"} and exit_code not in (None, 0):
                    crash_reason = f"Container exited with non-zero code {exit_code}."
            except NotFound:
                container_status = "missing"
            except Exception as exc:
                logger.debug("Metrics inspection failed for project %s: %s", project_id, exc)

        return DeploymentMetricsResponse(
            project_id=project_id,
            deployment_id=dep.id,
            status=dep.status,  # type: ignore[arg-type]
            active_release_id=active_rel.id if active_rel else None,
            version=active_rel.version if active_rel else None,
            container_status=container_status,
            started_at=started_at,
            uptime_seconds=uptime_seconds,
            restart_count=restart_count,
            oom_killed=oom_killed,
            exit_code=exit_code,
            crash_reason=crash_reason,
            memory_usage_bytes=mem_usage,
            memory_limit_bytes=mem_limit,
            memory_percent=mem_pct,
            cpu_percent=cpu_pct,
            pids=pids,
            last_error=dep.last_error,
        )

    async def get_deployment_logs(
        self,
        *,
        project_id: str,
        principal: AuthPrincipal,
        tail: int = 200,
    ) -> DeploymentLogsResponse:
        _, dep, releases = await self._load_owned_deployment(
            project_id,
            principal,
            require_deployment=True,
        )
        assert dep is not None
        active_rel = next((r for r in releases if r.id == dep.active_release_id), None)
        if active_rel is None and releases:
            active_rel = releases[0]

        c_ref = (active_rel.container_id or active_rel.container_name) if active_rel else None
        lines: list[str] = []
        if c_ref:
            clamped_tail = max(1, min(int(tail), 2000))

            def _read_logs() -> list[str]:
                c = self.docker.containers.get(c_ref)
                raw = c.logs(tail=clamped_tail, timestamps=True)
                text = raw.decode("utf-8", errors="replace") if isinstance(raw, (bytes, bytearray)) else str(raw)
                return [ln for ln in text.splitlines() if ln.strip()]

            try:
                lines = await asyncio.to_thread(_read_logs)
            except NotFound:
                lines = ["[branchbox] Deployment container is not currently present."]
            except Exception as exc:
                lines = [f"[branchbox] Failed to read logs: {exc}"]

        return DeploymentLogsResponse(
            project_id=project_id,
            deployment_id=dep.id,
            release_id=active_rel.id if active_rel else None,
            container_name=active_rel.container_name if active_rel else None,
            status=dep.status,  # type: ignore[arg-type]
            lines=lines,
        )

    async def check_subdomain_availability(
        self,
        *,
        subdomain: str,
        project_id: str | None = None,
    ) -> SubdomainCheckResponse:
        clean = (subdomain or "").strip().lower()
        domain_preview = f"{clean}.{self.settings.deploy_base_domain}"
        if not clean:
            return SubdomainCheckResponse(
                subdomain="",
                available=False,
                domain=domain_preview,
                reason="Subdomain cannot be empty.",
            )
        try:
            normalized = validate_explicit_subdomain(clean)
        except HTTPException as exc:
            return SubdomainCheckResponse(
                subdomain=clean,
                available=False,
                domain=domain_preview,
                reason=str(exc.detail),
            )
        async with self.db.session() as db_session:
            stmt = select(Deployment.id).where(Deployment.subdomain == normalized)
            if project_id:
                stmt = stmt.where(Deployment.project_id != project_id)
            conflict = (await db_session.execute(stmt)).scalar_one_or_none()
        if conflict is not None:
            return SubdomainCheckResponse(
                subdomain=normalized,
                available=False,
                domain=f"{normalized}.{self.settings.deploy_base_domain}",
                reason=f"'{normalized}' is already claimed by another deployment.",
            )
        return SubdomainCheckResponse(
            subdomain=normalized,
            available=True,
            domain=f"{normalized}.{self.settings.deploy_base_domain}",
            reason=None,
        )

    async def _resolve_release_and_deployment(
        self,
        *,
        deploy_id: str,
        principal: AuthPrincipal,
        project_id: str | None = None,
    ) -> tuple[Project, Deployment, DeploymentRelease, list[DeploymentRelease]]:
        async with self.db.session() as db_session:
            rel = (
                await db_session.execute(
                    select(DeploymentRelease).where(DeploymentRelease.id == deploy_id)
                )
            ).scalar_one_or_none()
            dep: Deployment | None = None
            if rel is not None:
                dep = (
                    await db_session.execute(
                        select(Deployment)
                        .options(selectinload(Deployment.releases))
                        .where(Deployment.id == rel.deployment_id)
                    )
                ).scalar_one_or_none()
            else:
                dep = (
                    await db_session.execute(
                        select(Deployment)
                        .options(selectinload(Deployment.releases))
                        .where(Deployment.id == deploy_id)
                    )
                ).scalar_one_or_none()
                if dep is not None:
                    sorted_rels = sorted(dep.releases, key=lambda r: r.version, reverse=True)
                    rel = (
                        next((r for r in sorted_rels if r.id == dep.active_release_id), None)
                        or (sorted_rels[0] if sorted_rels else None)
                    )

            if dep is None or rel is None:
                raise HTTPException(
                    status_code=status.HTTP_404_NOT_FOUND,
                    detail="Deployment release not found.",
                )
            if project_id is not None and dep.project_id != project_id:
                raise HTTPException(
                    status_code=status.HTTP_404_NOT_FOUND,
                    detail="Deployment release does not belong to this project.",
                )
            proj = (
                await db_session.execute(
                    select(Project)
                    .options(selectinload(Project.services))
                    .where(Project.id == dep.project_id)
                )
            ).scalar_one_or_none()
            if proj is None:
                raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Project not found.")
            enforce_resource_owner(proj.user_id, principal, resource_name="Deployment")
            return proj, dep, rel, list(dep.releases)

    async def _load_release_log_lines(self, rel: DeploymentRelease) -> list[str]:
        in_mem = self._release_logs.get(rel.id)
        if in_mem:
            return list(in_mem)
        if self.redis is not None:
            try:
                raw_items = await self.redis.lrange(f"bb:deploy:logs:{rel.id}", 0, -1)
                if raw_items:
                    return [
                        item.decode("utf-8", errors="replace") if isinstance(item, bytes) else str(item)
                        for item in raw_items
                    ]
            except Exception:
                pass
        if rel.logs_text:
            return [ln for ln in rel.logs_text.splitlines() if ln]
        return []

    async def get_deployment_detail(
        self,
        *,
        deploy_id: str,
        principal: AuthPrincipal,
        project_id: str | None = None,
    ) -> DeploymentDetailResponse:
        proj, dep, rel, all_rels = await self._resolve_release_and_deployment(
            deploy_id=deploy_id,
            principal=principal,
            project_id=project_id,
        )
        logs = await self._load_release_log_lines(rel)
        return DeploymentDetailResponse(
            deployment=self._deployment_to_response(dep, all_rels, project=proj),
            release=self._release_to_response(rel),
            logs=logs,
        )

    async def promote_deployment(
        self,
        *,
        deploy_id: str,
        principal: AuthPrincipal,
    ) -> DeploymentResponse:
        proj, _, rel, _ = await self._resolve_release_and_deployment(
            deploy_id=deploy_id,
            principal=principal,
        )
        return await self.rollback_deployment(
            project_id=proj.id,
            principal=principal,
            payload=DeploymentRollbackRequest(release_id=rel.id),
        )

    async def stream_deployment_events(
        self, *, project_id: str, deploy_id: str, principal: AuthPrincipal,
    ) -> AsyncIterator[str]:
        _, dep, rel, _ = await self._resolve_release_and_deployment(
            deploy_id=deploy_id, principal=principal, project_id=project_id,
        )
        rel_id = rel.id
        q: asyncio.Queue[dict[str, Any]] = asyncio.Queue(maxsize=512)
        self._release_subscribers.setdefault(rel_id, []).append(q)
        pubsub = None
        if self.redis is not None:
            try:
                pubsub = self.redis.pubsub()
                await pubsub.subscribe(f"bb:deploy:stream:{rel_id}")
            except Exception:
                if pubsub is not None:
                    await pubsub.aclose()
                pubsub = None
        terminal = {"live", "failed", "superseded", "stopped"}

        async def snapshot(row: DeploymentRelease) -> dict:
            return {
                "type": "snapshot", "release_id": rel_id, "deployment_id": dep.id,
                "status": row.status, "stage": self._release_stages.get(rel_id) or row.build_stage,
                "logs": await self._load_release_log_lines(row), "error": row.error,
                "diagnostic": json.loads(row.diagnostic_json) if row.diagnostic_json else None,
                "done": row.status in terminal,
            }

        try:
            initial = await snapshot(rel)
            yield f"data: {json.dumps(initial)}\n\n"
            if initial["done"]:
                return
            last_check = time.monotonic()
            while True:
                event = None
                if pubsub is not None:
                    message = await pubsub.get_message(ignore_subscribe_messages=True, timeout=1)
                    if message and message.get("type") == "message":
                        event = json.loads(message["data"])
                    else:
                        await asyncio.sleep(0.05)
                else:
                    try:
                        event = await asyncio.wait_for(q.get(), timeout=1)
                    except TimeoutError:
                        pass
                if event:
                    yield f"data: {json.dumps(event)}\n\n"
                    if event.get("done"):
                        return
                if time.monotonic() - last_check >= 5:
                    last_check = time.monotonic()
                    async with self.db.session() as session:
                        fresh = (await session.execute(select(DeploymentRelease).where(
                            DeploymentRelease.id == rel_id
                        ))).scalar_one_or_none()
                    if fresh:
                        update = await snapshot(fresh)
                        yield f"data: {json.dumps(update)}\n\n"
                        if update["done"]:
                            return
                    else:
                        return
        finally:
            if pubsub is not None:
                await pubsub.aclose()
            subscribers = self._release_subscribers.get(rel_id, [])
            if q in subscribers:
                subscribers.remove(q)
            if not subscribers:
                self._release_subscribers.pop(rel_id, None)

    async def handle_github_webhook(
        self,
        *,
        raw_body: bytes,
        signature_256: str | None,
        github_event: str,
    ) -> GitHubWebhookResponse:
        secret = self.settings.github_webhook_secret.strip()
        if not secret:
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="GitHub webhook secret is not configured on this server.",
            )
        provided_sig = (signature_256 or "").strip()
        expected_sig = "sha256=" + hmac.new(
            secret.encode("utf-8"), raw_body, hashlib.sha256
        ).hexdigest()
        if not provided_sig or not hmac.compare_digest(provided_sig, expected_sig):
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Invalid GitHub webhook signature.",
            )

        clean_event = (github_event or "").strip().lower() or "unknown"
        if clean_event == "ping":
            return GitHubWebhookResponse(ok=True, event="ping")
        if clean_event != "push":
            return GitHubWebhookResponse(
                ok=True,
                event=clean_event,
                ignored_reason=f"Event '{clean_event}' does not trigger deployments.",
            )

        try:
            payload = json.loads(raw_body.decode("utf-8"))
        except Exception as exc:
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Invalid webhook JSON payload.",
            ) from exc

        if payload.get("deleted"):
            return GitHubWebhookResponse(ok=True, event="push", ignored_reason="Branch deleted.")

        ref = str(payload.get("ref") or "").strip()
        if not ref.startswith("refs/heads/"):
            return GitHubWebhookResponse(
                ok=True,
                event="push",
                ignored_reason=f"Ref '{ref}' is not a branch push.",
            )
        pushed_branch = ref[len("refs/heads/") :]

        repo_obj = payload.get("repository") if isinstance(payload.get("repository"), dict) else {}
        repo_full_name = str(repo_obj.get("full_name") or "").strip().lower()
        repo_html_url = str(repo_obj.get("html_url") or "").strip().lower().rstrip("/")
        if repo_html_url.endswith(".git"):
            repo_html_url = repo_html_url[:-4]
        head_commit = payload.get("head_commit") if isinstance(payload.get("head_commit"), dict) else {}
        commit_sha = str(head_commit.get("id") or payload.get("after") or "").strip()[:64] or None
        if commit_sha and set(commit_sha) == {"0"}:
            commit_sha = None
        commit_msg = str(head_commit.get("message") or "").splitlines()[0][:400] if head_commit.get("message") else None

        if not repo_full_name and not repo_html_url:
            return GitHubWebhookResponse(
                ok=True,
                status="ignored",
                event="push",
                ignored_reason="Webhook payload omitted repository identifier.",
            )

        async with self.db.session() as db_session:
            async with db_session.begin():
                rows = (
                    await db_session.execute(
                        select(Project, Deployment)
                        .outerjoin(Deployment, Deployment.project_id == Project.id)
                    )
                ).all()

                skipped_projects: list[str] = []
                now = utcnow()
                for proj, dep in rows:
                    proj_url = (proj.repo_url or "").strip().lower().rstrip("/")
                    if proj_url.endswith(".git"):
                        proj_url = proj_url[:-4]
                    matched_repo = (
                        (repo_html_url and proj_url == repo_html_url)
                        or (repo_full_name and proj_url.endswith(f"/{repo_full_name}"))
                    )
                    if not matched_repo:
                        continue
                    target_branch = ((dep.branch if dep is not None and dep.branch else None) or proj.default_branch or "main").strip()
                    if target_branch != pushed_branch:
                        continue

                    if commit_sha:
                        proj.latest_commit_sha = commit_sha
                    if commit_msg:
                        proj.latest_commit_message = commit_msg
                    proj.latest_commit_branch = pushed_branch
                    proj.latest_commit_at = now
                    if proj.id not in skipped_projects:
                        skipped_projects.append(proj.id)

        return GitHubWebhookResponse(
            ok=True,
            status="manual_deploy_required",
            event="push",
            triggered_projects=[],
            deployment_ids=[],
            skipped_projects=skipped_projects,
            ignored_reason=(
                "Auto-deploy on push is disabled (manual deploy mode); recorded latest remote commit."
                if skipped_projects
                else "No matching project for repository/branch; manual deploy required."
            ),
        )

    async def sync_deployment_health_states(self) -> int:
        """Detect crashed/OOM'd or Sablier-slept/woken deploy containers and sync Postgres state."""
        async with self.db.session() as db_session:
            deps = (
                await db_session.execute(
                    select(Deployment)
                    .options(selectinload(Deployment.releases))
                    .where(Deployment.status.in_(("live", "sleeping")))
                )
            ).scalars().all()

        updates = 0
        for dep in deps:
            active_rel = next((r for r in dep.releases if r.id == dep.active_release_id), None)
            if active_rel is None:
                continue
            c_ref = active_rel.container_id or active_rel.container_name
            if not c_ref:
                continue

            def _inspect_status(ref: str = c_ref) -> tuple[str, bool, int | None] | None:
                try:
                    c = self.docker.containers.get(ref)
                    c.reload()
                    attrs = getattr(c, "attrs", {}) or {}
                    state = attrs.get("State") or {}
                    c_status = str(getattr(c, "status", None) or state.get("Status") or "").lower()
                    oom = bool(state.get("OOMKilled") or False)
                    raw_exit = state.get("ExitCode")
                    code = int(raw_exit) if raw_exit is not None else None
                    return c_status, oom, code
                except NotFound:
                    return ("missing", False, None)
                except Exception:
                    return None

            res = await asyncio.to_thread(_inspect_status)
            if res is None:
                continue
            c_status, oom_killed, exit_code = res

            next_status: str | None = None
            next_error: str | None = None
            remove_route = False

            if oom_killed or (c_status in {"exited", "dead"} and exit_code not in (None, 0)):
                next_status = "failed"
                next_error = (
                    "Deployment crashed due to Out-Of-Memory (OOMKilled). Increase memory limit or optimize usage."
                    if oom_killed
                    else f"Deployment container exited unexpectedly with status code {exit_code}."
                )
                remove_route = True
            elif dep.status == "live" and c_status == "exited" and exit_code == 0 and dep.scale_to_zero:
                next_status = "sleeping"
            elif dep.status == "sleeping" and c_status == "running":
                next_status = "live"
                next_error = None
            elif dep.status == "live" and c_status == "missing":
                next_status = "failed"
                next_error = "Deployment container disappeared unexpectedly."
                remove_route = True

            if next_status and next_status != dep.status:
                async with self.db.session() as db_session:
                    async with db_session.begin():
                        d_row = (
                            await db_session.execute(select(Deployment).where(Deployment.id == dep.id))
                        ).scalar_one_or_none()
                        r_row = (
                            await db_session.execute(
                                select(DeploymentRelease).where(DeploymentRelease.id == active_rel.id)
                            )
                        ).scalar_one_or_none()
                        if d_row is not None:
                            d_row.status = next_status
                            if next_error is not None:
                                d_row.last_error = next_error
                            elif next_status == "live":
                                d_row.last_error = None
                            d_row.updated_at = utcnow()
                        if r_row is not None and next_status == "failed":
                            r_row.status = "failed"
                            r_row.error = next_error
                if remove_route:
                    self._remove_route_file(self._live_route_file(dep.project_id))
                updates += 1

        return updates
