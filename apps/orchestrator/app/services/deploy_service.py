from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import secrets
import shutil
import tempfile
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import docker
from docker.errors import ImageNotFound, NotFound
from fastapi import HTTPException, status
from sqlalchemy import func, select
from sqlalchemy.orm import selectinload

from app.config import Settings
from app.db import DatabaseManager
from app.models import CustomDomain, Deployment, DeploymentRelease, Project, ensure_utc, utcnow
from app.schemas import (
    CustomDomainCreateRequest,
    CustomDomainListResponse,
    CustomDomainResponse,
    CustomDomainVerifyResponse,
    DeleteCustomDomainResponse,
    DeleteDeploymentResponse,
    DeploymentLogsResponse,
    DeploymentMetricsResponse,
    DeploymentReleaseResponse,
    DeploymentReleaseStatus,
    DeploymentResponse,
    DeploymentRollbackRequest,
    DeploymentStatus,
    DeploymentUpdateRequest,
    DeployProjectRequest,
    DetectedStack,
    DiagnosticDetail,
    ProjectDeploymentsResponse,
    SessionOverrides,
    validate_env_mapping,
)
from app.services.auth_service import AuthPrincipal
from app.services.detector import detect_stack
from app.services.diagnostics import classify_failure
from app.services.domain_service import DnsLookupFn, lookup_dns_records, validate_custom_domain
from app.services.env_hydrator import hydrate_env_file
from app.services.github_service import resolve_clone_source
from app.services.health_prober import DeployStartupError, wait_for_deploy_ready
from app.services.project_service import ProjectService
from app.services.repo_cache import fast_clone_with_mirror_cache
from app.services.sandbox_manager import SandboxManager, SandboxStartupError
from app.services.session_orchestrator import SessionOrchestrator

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
        dns_lookup: DnsLookupFn | None = None,
    ) -> None:
        self.settings = settings
        self.db = db
        self.project_service = project_service
        self.orchestrator = orchestrator
        self.sandbox_manager = sandbox_manager
        self.docker = docker_client
        self.dns_lookup: DnsLookupFn = dns_lookup or lookup_dns_records
        self._deploy_locks: dict[str, asyncio.Lock] = {}

    def _get_lock(self, project_id: str) -> asyncio.Lock:
        lock = self._deploy_locks.get(project_id)
        if lock is None:
            lock = asyncio.Lock()
            self._deploy_locks[project_id] = lock
        return lock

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

    def _write_probe_route(self, release_id: str, tap_cname: str) -> None:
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
                f"          - url: {_yaml_quote(f'http://{tap_cname}:8081')}",
                "",
            ]
        )
        _atomic_write_text(self._probe_route_file(release_id), yaml_body)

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
    ) -> None:
        router_name = f"deploy-{project_id}"
        svc_name = f"{router_name}-svc"
        sablier_mw = f"sablier-{router_name}"
        attach_sablier = bool(
            scale_to_zero and self.settings.sablier_enabled and app_container_name
        )
        use_https = self.settings.public_scheme == "https"
        entrypoint = "websecure" if use_https else "web"
        lines = [
            "http:",
            "  routers:",
            f"    {router_name}:",
            "      entryPoints:",
            f"        - {entrypoint}",
            f"      rule: {_yaml_quote(f'Host(`{domain}`)')}",
            f"      service: {_yaml_quote(svc_name)}",
        ]
        if attach_sablier:
            lines.extend(
                [
                    "      middlewares:",
                    f"        - {_yaml_quote(sablier_mw)}",
                ]
            )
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
            if attach_sablier:
                lines.extend(
                    [
                        "      middlewares:",
                        f"        - {_yaml_quote(sablier_mw)}",
                    ]
                )
            if use_https:
                lines.extend(
                    [
                        "      tls:",
                        "        certResolver: letsencrypt_http",
                    ]
                )

        if attach_sablier and app_container_name:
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
                f"          - url: {_yaml_quote(f'http://{tap_cname}:8081')}",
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

        if dep is None or not dep.active_release_id or dep.status in {"stopped", "failed", "pending"}:
            self._remove_route_file(self._live_route_file(project_id))
            return

        active_rel = next((r for r in dep.releases if r.id == dep.active_release_id), None)
        if active_rel is None:
            self._remove_route_file(self._live_route_file(project_id))
            return

        tap_cname = active_rel.tap_container_name or self.sandbox_manager.deploy_tap_container_name(
            project_id, active_rel.id
        )
        app_cname = active_rel.container_name or self.sandbox_manager.deploy_container_name(
            project_id, active_rel.id
        )
        domain = dep.domain or f"{dep.subdomain}.{self.settings.deploy_base_domain}"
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
        return DeploymentReleaseResponse(
            id=rel.id,
            deployment_id=rel.deployment_id,
            project_id=rel.project_id,
            version=rel.version,
            commit_sha=rel.commit_sha,
            image_ref=rel.image_ref,
            status=rel_status,
            container_id=rel.container_id,
            network_name=rel.network_name,
            port=rel.port,
            build_duration_ms=rel.build_duration_ms,
            diagnostic=diag,
            error=rel.error,
            created_at=(ensure_utc(rel.created_at) or utcnow()).isoformat(),
            deployed_at=ensure_utc(rel.deployed_at).isoformat() if rel.deployed_at else None,
        )

    def _deployment_to_response(
        self,
        dep: Deployment,
        releases: list[DeploymentRelease],
    ) -> DeploymentResponse:
        domain = dep.domain or f"{dep.subdomain}.{self.settings.deploy_base_domain}"
        dep_status: DeploymentStatus = (
            dep.status  # type: ignore[assignment]
            if dep.status in {"pending", "building", "starting", "live", "sleeping", "stopped", "failed"}
            else "pending"
        )
        sorted_releases = sorted(releases, key=lambda r: r.version, reverse=True)
        return DeploymentResponse(
            id=dep.id,
            project_id=dep.project_id,
            subdomain=dep.subdomain,
            domain=domain,
            url=self._deployment_url(domain),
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
            created_at=(ensure_utc(dep.created_at) or utcnow()).isoformat(),
            updated_at=(ensure_utc(dep.updated_at) or utcnow()).isoformat(),
            releases=[self._release_to_response(r) for r in sorted_releases],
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
        async def _log(line: str) -> None:
            log_lines.append(line)

        if project.active_session_id and project.workspace_status == "running":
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
                branch=project.default_branch,
                dest_dir=staging_dir,
                cache_dir=self.settings.git_mirror_cache_dir,
                owner_scope=project.user_id,
                log_cb=_log,
                token=gh_token,
                enabled=self.settings.git_mirror_cache_enabled,
                timeout_seconds=self.settings.clone_timeout_seconds,
            )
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
        for rel in releases:
            if rel.id == active_release_id:
                kept_non_failed += 1
                continue
            if rel.status in {"live", "superseded", "stopped"}:
                kept_non_failed += 1
                if kept_non_failed > retain and rel.image_ref:
                    to_prune.append(rel.image_ref)
            elif rel.status == "failed" and rel.image_ref:
                to_prune.append(rel.image_ref)

        active_images = {
            r.image_ref
            for r in releases
            if r.image_ref and (r.id == active_release_id or r.status == "live")
        }
        for img_ref in to_prune:
            if img_ref in active_images:
                continue
            await self.sandbox_manager.remove_image_if_exists(img_ref)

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
    ) -> DeploymentResponse:
        primary_port = stack.primary_web_port or (stack.services[0].port if stack.services else None) or 3000
        health_path = stack.healthcheck.path if stack.healthcheck else "/"
        expected_status = set(stack.healthcheck.expected_status) if stack.healthcheck else None
        domain = dep.domain or f"{dep.subdomain}.{self.settings.deploy_base_domain}"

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
            log_lines.append(line)

        try:
            app_cid, app_cname, tap_cid, tap_cname, net_name = await self.sandbox_manager.start_deploy_release(
                project_id=project.id,
                deployment_id=dep.id,
                release_id=release.id,
                release_version=release.version,
                subdomain=dep.subdomain,
                scale_to_zero=dep.scale_to_zero,
                image_ref=release.image_ref,
                stack=stack,
                env_vars=env_vars,
                memory_limit_mb=dep.memory_limit_mb,
                cpu_limit=dep.cpu_limit,
                data_volume_name=dep.data_volume_name,
            )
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
            self._remove_route_file(self._probe_route_file(release.id))
        except Exception as exc:
            self._remove_route_file(self._probe_route_file(release.id))
            await self.sandbox_manager.remove_deploy_release_resources(
                container_ref=app_cid or app_cname or None,
                tap_ref=tap_cid or tap_cname or None,
                network_name=net_name or None,
            )
            diag = classify_failure(
                exc,
                failing_stage="health",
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
                    rel_row.error = str(exc)
                    rel_row.diagnostic_json = diag.model_dump_json()
                    dep_row = (
                        await db_session.execute(select(Deployment).where(Deployment.id == dep.id))
                    ).scalar_one()
                    dep_row.last_error = str(exc)
                    if not dep_row.active_release_id:
                        dep_row.status = "failed"
                    dep_row.updated_at = utcnow()
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail=f"Production candidate failed health check: {exc}",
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
                        r.container_id = app_cid
                        r.container_name = app_cname
                        r.tap_container_id = tap_cid
                        r.tap_container_name = tap_cname
                        r.network_name = net_name
                        r.port = resolved_port
                        r.deployed_at = now
                        r.error = None
                        r.diagnostic_json = None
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
                dep_row.image_ref = release.image_ref
                dep_row.domain = domain
                dep_row.status = "live"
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
        async with self.db.session() as db_session:
            dep_fresh = (
                await db_session.execute(
                    select(Deployment)
                    .options(selectinload(Deployment.releases))
                    .where(Deployment.id == dep.id)
                )
            ).scalar_one()
            return self._deployment_to_response(dep_fresh, list(dep_fresh.releases))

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
            scale_to_zero = (
                req.scale_to_zero
                if req.scale_to_zero is not None
                else (existing_dep.scale_to_zero if existing_dep is not None else True)
            )
            if not scale_to_zero:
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
                    existing_dep.idle_timeout_seconds
                    if existing_dep is not None
                    else self.settings.default_idle_timeout_seconds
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
            data_vol_name = (
                existing_dep.data_volume_name
                if existing_dep is not None and existing_dep.data_volume_name
                else (f"branchbox-data-{project.id}" if req.enable_data_volume else None)
            )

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
                            image_ref=image_ref,
                            domain=domain,
                            status="building",
                            active_release_id=None,
                            scale_to_zero=scale_to_zero,
                            idle_timeout_seconds=idle_timeout,
                            memory_limit_mb=memory_mb,
                            cpu_limit=cpu_limit,
                            data_volume_name=data_vol_name,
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
                        dep_row.domain = domain
                        dep_row.scale_to_zero = scale_to_zero
                        dep_row.idle_timeout_seconds = idle_timeout
                        dep_row.memory_limit_mb = memory_mb
                        dep_row.cpu_limit = cpu_limit
                        dep_row.data_volume_name = data_vol_name
                        if not dep_row.active_release_id:
                            dep_row.status = "building"
                        dep_row.updated_at = now

                    rel_row = DeploymentRelease(
                        id=release_id,
                        deployment_id=dep_row.id,
                        project_id=project.id,
                        version=next_version,
                        image_ref=image_ref,
                        status="building",
                        created_at=now,
                    )
                    db_session.add(rel_row)
                    dep_snapshot = dep_row
                    rel_snapshot = rel_row

            staging_root = Path(tempfile.mkdtemp(prefix=f"bb-deploy-{release_id}-"))
            src_dir = staging_root / "src"
            src_dir.mkdir(parents=True, exist_ok=True)
            log_lines: list[str] = []

            async def _build_log(line: str) -> None:
                log_lines.append(line)

            stack: DetectedStack | None = None
            secret_vals: list[str] = []
            try:
                commit_sha = await self._stage_project_source(project, src_dir, log_lines)
                parsed_settings = ProjectService._parse_settings(project.settings_json)
                saved_overrides = (
                    SessionOverrides.model_validate(parsed_settings["overrides"])
                    if isinstance(parsed_settings.get("overrides"), dict)
                    else SessionOverrides()
                )
                prod_overrides = saved_overrides.model_copy(update={"preview_mode": "production"})
                stack = await asyncio.to_thread(
                    detect_stack,
                    src_dir,
                    overrides=prod_overrides,
                    default_preview_mode="production",
                )
                if stack.preview_mode != "production" and stack.mode != "native_dockerfile":
                    stack = stack.model_copy(update={"preview_mode": "production"})

                hydration = await asyncio.to_thread(hydrate_env_file, src_dir, write_file=False)
                decrypted_secrets = await self.project_service._decrypt_project_secrets(project.id)
                validated_secrets = validate_env_mapping(
                    decrypted_secrets,
                    max_keys=64,
                    label="secrets",
                    block_reserved=True,
                )
                runtime_env = {**hydration.hydrated_vars, **validated_secrets}
                secret_vals = [v for v in runtime_env.values() if len(v) >= 4]
                public_env: dict[str, str] = {}

                clean_proj_cache_id = re.sub(r"[^a-zA-Z0-9._-]", "-", project.id).strip(".-")[:48]
                build_started = time.perf_counter()
                await self.orchestrator.build_production_image(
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
                )
                build_duration_ms = round((time.perf_counter() - build_started) * 1000.0, 2)

                # Cache stack metadata cleanly onto project settings for instant rollbacks too
                async with self.db.session() as db_session:
                    async with db_session.begin():
                        proj_row = (
                            await db_session.execute(select(Project).where(Project.id == project.id))
                        ).scalar_one()
                        cfg = ProjectService._parse_settings(proj_row.settings_json)
                        cfg["deploy_stack"] = stack.model_dump()
                        proj_row.settings_json = json.dumps(cfg)

            except HTTPException as http_exc:
                diag = await self._mark_release_build_failed(
                    dep_id=dep_snapshot.id,
                    release_id=rel_snapshot.id,
                    exc=http_exc,
                    log_lines=log_lines,
                    secret_values=secret_vals,
                    error_msg=str(http_exc.detail),
                )
                raise HTTPException(
                    status_code=http_exc.status_code,
                    detail=diag.summary or str(http_exc.detail),
                ) from http_exc
            except Exception as exc:
                diag = await self._mark_release_build_failed(
                    dep_id=dep_snapshot.id,
                    release_id=rel_snapshot.id,
                    exc=exc,
                    log_lines=log_lines,
                    secret_values=secret_vals,
                    error_msg=str(exc),
                )
                detail_msg = diag.summary if diag.summary and "did not complete successfully" not in diag.summary.lower() else str(exc)
                raise HTTPException(
                    status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                    detail=f"Production build failed: {detail_msg}",
                ) from exc
            finally:
                shutil.rmtree(staging_root, ignore_errors=True)

            return await self._boot_and_cutover_release(
                project=project,
                dep=dep_snapshot,
                release=rel_snapshot,
                stack=stack,
                env_vars=runtime_env,
                commit_sha=commit_sha,
                build_duration_ms=build_duration_ms,
                log_lines=log_lines,
            )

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
                rel_row.error = effective_error
                rel_row.diagnostic_json = diag.model_dump_json()
                dep_row = (
                    await db_session.execute(select(Deployment).where(Deployment.id == dep_id))
                ).scalar_one()
                dep_row.last_error = effective_error
                if not dep_row.active_release_id:
                    dep_row.status = "failed"
                dep_row.updated_at = utcnow()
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
            deployment=self._deployment_to_response(dep, releases) if dep is not None else None,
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

            if target.status == "failed":
                raise HTTPException(
                    status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                    detail=f"Cannot roll back to failed release v{target.version}.",
                )
            if target.id == dep.active_release_id and dep.status == "live":
                return self._deployment_to_response(dep, releases)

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
            if isinstance(parsed_settings.get("deploy_stack"), dict):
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
            return await self._boot_and_cutover_release(
                project=project,
                dep=dep,
                release=target,
                stack=stack,
                env_vars=runtime_env,
                commit_sha=target.commit_sha,
                build_duration_ms=target.build_duration_ms,
                log_lines=[],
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
                await self.sandbox_manager.stop_deploy_containers(
                    container_ref=active_rel.container_id or active_rel.container_name,
                    tap_ref=active_rel.tap_container_id or active_rel.tap_container_name,
                )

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

                dep_fresh = (
                    await db_session.execute(
                        select(Deployment)
                        .options(selectinload(Deployment.releases))
                        .where(Deployment.id == dep.id)
                    )
                ).scalar_one()
                return self._deployment_to_response(dep_fresh, list(dep_fresh.releases))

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

            c_ref = active_rel.container_id or active_rel.container_name
            t_ref = active_rel.tap_container_id or active_rel.tap_container_name
            if not c_ref or not t_ref:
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

            tap_cname = active_rel.tap_container_name or self.sandbox_manager.deploy_tap_container_name(
                project.id, active_rel.id
            )
            domain = dep.domain or f"{dep.subdomain}.{self.settings.deploy_base_domain}"
            port = active_rel.port or dep.detected_port or 3000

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

                dep_fresh = (
                    await db_session.execute(
                        select(Deployment)
                        .options(selectinload(Deployment.releases))
                        .where(Deployment.id == dep.id)
                    )
                ).scalar_one()
                return self._deployment_to_response(dep_fresh, list(dep_fresh.releases))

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
            return None

        dep_id = dep.id
        for rel in dep.releases:
            self._remove_route_file(self._probe_route_file(rel.id))
            await self.sandbox_manager.remove_deploy_release_resources(
                container_ref=rel.container_id or rel.container_name,
                tap_ref=rel.tap_container_id or rel.tap_container_name,
                network_name=rel.network_name,
            )
            if rel.image_ref:
                await self.sandbox_manager.remove_image_if_exists(rel.image_ref)

        self._remove_route_file(self._live_route_file(project_id))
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
                    if req.scale_to_zero is False and dep_row.scale_to_zero is True:
                        always_on_count = (
                            await db_session.execute(
                                select(func.count(Deployment.id))
                                .join(Project, Project.id == Deployment.project_id)
                                .where(
                                    Project.user_id == project.user_id,
                                    Deployment.id != dep_row.id,
                                    Deployment.scale_to_zero.is_(False),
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
                    if req.scale_to_zero is not None:
                        dep_row.scale_to_zero = req.scale_to_zero
                    if req.idle_timeout_seconds is not None:
                        dep_row.idle_timeout_seconds = req.idle_timeout_seconds
                    dep_row.updated_at = utcnow()

                dep_fresh = (
                    await db_session.execute(
                        select(Deployment)
                        .options(selectinload(Deployment.releases))
                        .where(Deployment.id == dep.id)
                    )
                ).scalar_one()

            await self._sync_live_deploy_route(project_id)
            return self._deployment_to_response(dep_fresh, list(dep_fresh.releases))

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
