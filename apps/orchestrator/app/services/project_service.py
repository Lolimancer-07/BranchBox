from __future__ import annotations

import json
import logging
import re
import secrets
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from docker.errors import ImageNotFound
from fastapi import HTTPException, status
from redis.asyncio import Redis
from sqlalchemy import func, select
from sqlalchemy.orm import selectinload

from app.config import Settings
from app.db import DatabaseManager
from app.models import (
    Deployment,
    Project,
    ProjectSecret,
    ProjectService as ProjectServiceModel,
    User,
    ensure_utc,
    utcnow,
)
from app.schemas import (
    BranchInstance,
    DeleteProjectResponse,
    DeployMode,
    DetectedStack,
    GitStatusResponse,
    HostingMode,
    ManualDeployConfig,
    ManualRuntime,
    ProjectCreateRequest,
    ProjectResponse,
    ProjectSecretInfo,
    ProjectSecretsResponse,
    ProjectServiceInput,
    ProjectServiceResponse,
    ProjectUpdateRequest,
    SandboxSession,
    ServiceType,
    SessionOverrides,
    SourceMode,
    WorkspaceStatus,
    manual_config_from_overrides,
    validate_env_mapping,
)
from app.services.auth_service import AuthPrincipal, enforce_resource_owner
from app.services.crypto_service import CryptoService
from app.services.git_credentials import WorkspaceCredentialService
from app.services.github_service import validate_branch_name
from app.services.github_auth import GitHubAuthService, GitHubTokenExpiredError
from app.services.sandbox_manager import SandboxManager
from app.services.session_orchestrator import SessionOrchestrator
from app.services.tenant_infra_service import TenantInfraService

logger = logging.getLogger("branchbox.projects")

_SLUG_CLEAN_RE = re.compile(r"[^a-z0-9-]+")
_ACTIVITY_DEBOUNCE_SECONDS = 10.0


def _sanitize_slug_part(raw: str, *, fallback: str = "project") -> str:
    cleaned = _SLUG_CLEAN_RE.sub("-", (raw or "").strip().lower()).strip("-")
    return cleaned[:48] or fallback


def _mask_secret_value(plaintext_len: int) -> str:
    del plaintext_len
    return "••••••••"


def parse_git_status_porcelain(
    project_id: str,
    output: str,
    *,
    default_branch: str = "main",
) -> GitStatusResponse:
    """Parse `git status --porcelain=v1 -b` output into structured branch & change counts."""
    lines = [ln for ln in (output or "").splitlines() if ln.strip()]
    branch = default_branch
    upstream: str | None = None
    ahead = 0
    behind = 0

    body_lines = lines
    if lines and lines[0].startswith("## "):
        header = lines[0][3:].strip()
        body_lines = lines[1:]
        if header.startswith("No commits yet on "):
            branch = header[len("No commits yet on ") :].strip() or default_branch
        elif header.startswith("HEAD (no branch)"):
            branch = "HEAD (detached)"
        else:
            bracket_idx = header.find(" [")
            bracket_part = ""
            if bracket_idx != -1 and header.endswith("]"):
                bracket_part = header[bracket_idx + 2 : -1]
                header = header[:bracket_idx].strip()
            if "..." in header:
                b_part, u_part = header.split("...", 1)
                branch = b_part.strip() or default_branch
                upstream = u_part.strip() or None
            else:
                branch = header or default_branch
            if bracket_part:
                ahead_m = re.search(r"ahead\s+(\d+)", bracket_part)
                behind_m = re.search(r"behind\s+(\d+)", bracket_part)
                if ahead_m:
                    ahead = int(ahead_m.group(1))
                if behind_m:
                    behind = int(behind_m.group(1))

    modified_count = 0
    untracked_count = 0
    staged_count = 0
    for ln in body_lines:
        if len(ln) < 2:
            continue
        code = ln[:2]
        if code == "??":
            untracked_count += 1
        else:
            if code[0] not in {" ", "?"}:
                staged_count += 1
            if code[1] not in {" ", "?"}:
                modified_count += 1

    dirty = (modified_count + untracked_count + staged_count) > 0
    return GitStatusResponse(
        project_id=project_id,
        branch=branch,
        upstream=upstream,
        ahead=ahead,
        behind=behind,
        dirty=dirty,
        modified_count=modified_count,
        untracked_count=untracked_count,
        staged_count=staged_count,
        clean=not dirty,
    )


class ProjectService:
    """Manages persistent user projects, encrypted secrets, /workspace volumes, and sleep/wake."""

    def __init__(
        self,
        *,
        settings: Settings,
        db: DatabaseManager,
        crypto: CryptoService,
        github_auth: GitHubAuthService,
        orchestrator: SessionOrchestrator,
        sandbox_manager: SandboxManager,
        redis_client: Redis,
        cred_service: WorkspaceCredentialService | None = None,
        tenant_infra: TenantInfraService | None = None,
    ) -> None:
        self.settings = settings
        self.db = db
        self.crypto = crypto
        self.github_auth = github_auth
        self.orchestrator = orchestrator
        self.sandbox_manager = sandbox_manager
        self.redis = redis_client
        self.cred_service = cred_service
        if cred_service is not None and self.orchestrator.cred_service is None:
            self.orchestrator.set_credential_service(cred_service)
        self.tenant_infra = tenant_infra
        self.deploy_service: Any | None = None
        self._last_activity_flush: dict[str, float] = {}
        self.orchestrator.set_project_state_hook(self.on_session_state_change)

    def set_deploy_service(self, deploy_service: Any | None) -> None:
        self.deploy_service = deploy_service

    def set_tenant_infra(self, tenant_infra: TenantInfraService | None) -> None:
        self.tenant_infra = tenant_infra

    @staticmethod
    def _parse_iso_dt(raw: str | None) -> datetime | None:
        if not raw:
            return None
        try:
            normalized = raw.strip().replace("Z", "+00:00")
            if "." in normalized and "+" in normalized:
                head, tail = normalized.split(".", 1)
                frac, tz = tail.split("+", 1)
                normalized = f"{head}.{frac[:6]}+{tz}"
            return ensure_utc(datetime.fromisoformat(normalized))
        except ValueError:
            return None

    @staticmethod
    def _parse_settings(raw: str | None) -> dict[str, Any]:
        if not raw:
            return {}
        try:
            parsed = json.loads(raw)
            return parsed if isinstance(parsed, dict) else {}
        except Exception:
            return {}

    def _build_quota_warning(self, disk_mb: float | None) -> str | None:
        if disk_mb is None:
            return None
        quota = self.settings.workspace_quota_mb
        if disk_mb >= quota:
            return f"Workspace disk usage ({disk_mb:.1f} MB) reached the {quota} MB quota."
        if disk_mb >= quota * 0.85:
            return f"Workspace disk usage ({disk_mb:.1f} MB) is approaching the {quota} MB quota."
        return None

    @staticmethod
    def _service_to_response(svc: ProjectServiceModel) -> ProjectServiceResponse:
        stype: ServiceType = (
            svc.service_type  # type: ignore[assignment]
            if svc.service_type in {"web", "static", "worker"}
            else "web"
        )
        return ProjectServiceResponse(
            id=svc.id,
            project_id=svc.project_id,
            name=svc.name,
            root_dir=svc.root_dir or ".",
            service_type=stype,
            route_prefix=svc.route_prefix,
            framework_preset=svc.framework_preset,
            install_cmd=svc.install_cmd,
            build_cmd=svc.build_cmd,
            start_cmd=svc.start_cmd,
            output_dir=svc.output_dir,
            release_command=svc.release_command,
            detected_port=svc.detected_port,
            sort_order=svc.sort_order,
        )

    async def sync_project_services(
        self,
        project_id: str,
        services: list[ProjectServiceInput],
    ) -> list[ProjectServiceResponse]:
        """Replace configured services for a project cleanly while validating unique names."""
        seen_names: set[str] = set()
        now = utcnow()
        rows_out: list[ProjectServiceResponse] = []
        async with self.db.session() as db_session:
            async with db_session.begin():
                existing = (
                    await db_session.execute(
                        select(ProjectServiceModel).where(ProjectServiceModel.project_id == project_id)
                    )
                ).scalars().all()
                by_name = {row.name: row for row in existing}
                kept_names: set[str] = set()
                for idx, item in enumerate(services):
                    if item.name in seen_names:
                        raise HTTPException(
                            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                            detail=f"Duplicate service name '{item.name}'.",
                        )
                    seen_names.add(item.name)
                    kept_names.add(item.name)
                    eff_order = item.sort_order if item.sort_order > 0 else idx
                    row = by_name.get(item.name)
                    if row is None:
                        row = ProjectServiceModel(
                            id=f"psvc_{secrets.token_hex(6)}",
                            project_id=project_id,
                            name=item.name,
                            created_at=now,
                            updated_at=now,
                        )
                        db_session.add(row)
                    row.root_dir = item.root_dir or "."
                    row.service_type = item.service_type
                    row.route_prefix = None if item.service_type == "worker" else item.route_prefix
                    row.framework_preset = item.framework_preset
                    row.install_cmd = item.install_cmd
                    row.build_cmd = item.build_cmd
                    row.start_cmd = item.start_cmd
                    row.output_dir = item.output_dir
                    row.release_command = item.release_command
                    row.detected_port = item.detected_port
                    row.sort_order = eff_order
                    row.updated_at = now
                    rows_out.append(self._service_to_response(row))
                for old_name, old_row in by_name.items():
                    if old_name not in kept_names:
                        await db_session.delete(old_row)
        rows_out.sort(key=lambda s: s.sort_order)
        return rows_out

    def _to_response(
        self,
        project: Project,
        *,
        secret_count: int = 0,
        services: list[ProjectServiceResponse] | None = None,
    ) -> ProjectResponse:
        parsed_settings = self._parse_settings(project.settings_json)
        public_settings: dict[str, Any] = {}
        if "overrides" in parsed_settings and isinstance(parsed_settings["overrides"], dict):
            public_settings["overrides"] = parsed_settings["overrides"]
        if "backing_services" in parsed_settings and isinstance(parsed_settings["backing_services"], list):
            public_settings["backing_services"] = parsed_settings["backing_services"]

        last_active = ensure_utc(project.last_active_at) or utcnow()
        created = ensure_utc(project.created_at) or utcnow()
        ws_status: WorkspaceStatus = (
            project.workspace_status  # type: ignore[assignment]
            if project.workspace_status in {"stopped", "starting", "running", "sleeping", "error"}
            else "stopped"
        )
        if services is not None:
            svc_list = services
        else:
            raw_svcs = list(getattr(project, "services", None) or [])
            svc_list = [
                self._service_to_response(s)
                for s in sorted(raw_svcs, key=lambda item: item.sort_order)
            ]
        raw_deploy_mode = "manual"
        deploy_mode: Literal["manual"] = "manual"
        raw_runtime = str(getattr(project, "runtime", "node20") or "node20")
        runtime: ManualRuntime = (
            raw_runtime  # type: ignore[assignment]
            if raw_runtime in {"node20", "python312", "polyglot", "static", "dockerfile"}
            else "node20"
        )
        raw_source_mode = str(getattr(project, "source_mode", "git") or "git")
        source_mode: SourceMode = "workspace" if raw_source_mode == "workspace" else "git"
        raw_hosting_mode = str(getattr(project, "hosting_mode", "scale_to_zero") or "scale_to_zero")
        hosting_mode: HostingMode = "always_on" if raw_hosting_mode == "always_on" else "scale_to_zero"
        idle_sleep_minutes = max(1, int(getattr(project, "idle_sleep_minutes", 15) or 15))
        raw_latest_commit_at = getattr(project, "latest_commit_at", None)
        latest_commit_at_dt = ensure_utc(raw_latest_commit_at) if raw_latest_commit_at is not None else None
        latest_sha = getattr(project, "latest_commit_sha", None)
        latest_msg = getattr(project, "latest_commit_message", None)
        return ProjectResponse(
            id=project.id,
            name=project.name,
            slug=project.slug,
            source_type="upload" if project.source_type == "upload" else "git",
            repo_url=project.repo_url,
            default_branch=project.default_branch,
            workspace_volume_name=project.workspace_volume_name,
            workspace_status=ws_status,
            active_session_id=project.active_session_id,
            preview_url=project.preview_url,
            workspace_disk_mb=project.workspace_disk_mb,
            workspace_quota_mb=self.settings.workspace_quota_mb,
            quota_warning=self._build_quota_warning(project.workspace_disk_mb),
            last_error=project.last_error,
            last_active_at=last_active.isoformat(),
            created_at=created.isoformat(),
            settings=public_settings,
            secret_count=secret_count,
            managed_pg_enabled=bool(getattr(project, "managed_pg_enabled", False)),
            managed_pg_role=getattr(project, "managed_pg_role", None),
            managed_pg_db=getattr(project, "managed_pg_db", None),
            managed_redis_enabled=bool(getattr(project, "managed_redis_enabled", False)),
            managed_redis_user=getattr(project, "managed_redis_user", None),
            deploy_mode=deploy_mode,
            auto_deploy_on_push=False,
            runtime=runtime,
            root_directory=str(getattr(project, "root_directory", None) or "."),
            install_command=getattr(project, "install_command", None),
            build_command=getattr(project, "build_command", None),
            start_command=getattr(project, "start_command", None),
            output_directory=getattr(project, "output_directory", None),
            dockerfile_path=getattr(project, "dockerfile_path", None),
            app_port=int(getattr(project, "app_port", 3000) or 3000),
            healthcheck_path=str(getattr(project, "healthcheck_path", None) or "/"),
            source_mode=source_mode,
            hosting_mode=hosting_mode,
            idle_sleep_minutes=idle_sleep_minutes,
            latest_commit_sha=latest_sha,
            latest_commit_message=latest_msg,
            latest_remote_sha=latest_sha,
            latest_remote_commit_msg=latest_msg,
            latest_commit_branch=getattr(project, "latest_commit_branch", None),
            latest_commit_at=latest_commit_at_dt.isoformat() if latest_commit_at_dt is not None else None,
            services=svc_list,
        )

    async def _require_account_user(self, principal: AuthPrincipal) -> User:
        async with self.db.session() as db_session:
            user = (
                await db_session.execute(select(User).where(User.id == principal.user_id))
            ).scalar_one_or_none()
        if user is None:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Sign in with GitHub to create and manage persistent projects.",
            )
        return user

    async def _load_owned_project(
        self,
        project_id: str,
        principal: AuthPrincipal,
    ) -> tuple[Project, int]:
        async with self.db.session() as db_session:
            project = (
                await db_session.execute(
                    select(Project)
                    .options(selectinload(Project.services))
                    .where(Project.id == project_id)
                )
            ).scalar_one_or_none()
            if project is None:
                raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Project not found.")
            enforce_resource_owner(project.user_id, principal, resource_name="Project")
            count_row = await db_session.execute(
                select(func.count(ProjectSecret.id)).where(ProjectSecret.project_id == project.id)
            )
            secret_count = int(count_row.scalar() or 0)
            return project, secret_count

    async def _load_project_internal(self, project_id: str) -> tuple[Project, int]:
        async with self.db.session() as db_session:
            project = (
                await db_session.execute(
                    select(Project)
                    .options(selectinload(Project.services))
                    .where(Project.id == project_id)
                )
            ).scalar_one()
            count_row = await db_session.execute(
                select(func.count(ProjectSecret.id)).where(ProjectSecret.project_id == project.id)
            )
            secret_count = int(count_row.scalar() or 0)
            return project, secret_count

    async def _check_project_quota(self, user_id: str) -> None:
        async with self.db.session() as db_session:
            total = int(
                (
                    await db_session.execute(
                        select(func.count(Project.id)).where(Project.user_id == user_id)
                    )
                ).scalar()
                or 0
            )
        if total >= self.settings.max_projects_per_user:
            raise HTTPException(
                status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                detail=(
                    f"Project limit reached ({total}/{self.settings.max_projects_per_user} projects). "
                    "Delete an unused project before creating another."
                ),
            )

    async def _check_running_workspace_quota(self, user_id: str, *, exclude_project_id: str | None = None) -> None:
        async with self.db.session() as db_session:
            stmt = select(func.count(Project.id)).where(
                Project.user_id == user_id,
                Project.workspace_status.in_(("starting", "running")),
            )
            if exclude_project_id:
                stmt = stmt.where(Project.id != exclude_project_id)
            active_count = int((await db_session.execute(stmt)).scalar() or 0)
        if active_count >= self.settings.max_running_workspaces_per_user:
            raise HTTPException(
                status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                detail=(
                    f"Running workspace limit reached ({active_count}/{self.settings.max_running_workspaces_per_user} active). "
                    "Sleep an active workspace before starting or waking another."
                ),
            )

    async def _decrypt_project_secrets(self, project_id: str) -> dict[str, str]:
        async with self.db.session() as db_session:
            rows = (
                await db_session.execute(
                    select(ProjectSecret).where(ProjectSecret.project_id == project_id)
                )
            ).scalars().all()
        decrypted: dict[str, str] = {}
        for row in rows:
            decrypted[row.key] = self.crypto.decrypt(row.value_enc)
        return decrypted

    async def _resolve_user_github_token(self, user_id: str) -> str:
        try:
            return await self.github_auth.get_valid_github_token(user_id)
        except GitHubTokenExpiredError:
            return self.settings.github_token

    async def create_git_project(
        self,
        *,
        principal: AuthPrincipal,
        payload: ProjectCreateRequest,
        override_github_token: str | None = None,
    ) -> ProjectResponse:
        user = await self._require_account_user(principal)
        await self._check_project_quota(user.id)
        should_start_workspace = payload.auto_start
        if payload.deploy_immediately and "auto_start" not in payload.model_fields_set:
            should_start_workspace = False
        if should_start_workspace:
            await self._check_running_workspace_quota(user.id)

        project_id = f"proj-{secrets.token_hex(6)}"
        volume_name = f"branchbox-ws-{project_id}"
        tail_name = (payload.repo_url.rstrip("/").rsplit("/", 1)[-1]).removesuffix(".git")
        display_name = (payload.name or tail_name or "workspace").strip()[:120]
        slug = f"{_sanitize_slug_part(display_name)}-{project_id[-6:]}"
        branch = validate_branch_name((payload.branch or "main").strip() or "main")

        eff_root_dir = (
            payload.root_directory
            if "root_directory" in payload.model_fields_set or not (payload.overrides and payload.overrides.root_subdir)
            else (payload.overrides.root_subdir or ".")
        )
        eff_install_cmd = (
            payload.install_command
            if payload.install_command is not None
            else (payload.overrides.install_cmd if payload.overrides else None)
        )
        eff_build_cmd = (
            payload.build_command
            if payload.build_command is not None
            else (payload.overrides.build_cmd if payload.overrides else None)
        )
        eff_start_cmd = (
            payload.start_command
            if payload.start_command is not None
            else (payload.overrides.start_cmd if payload.overrides else None)
        )
        eff_output_dir = (
            payload.output_directory
            if payload.output_directory is not None
            else (payload.overrides.output_dir if payload.overrides else None)
        )
        eff_dockerfile_path = (
            payload.dockerfile_path
            if "dockerfile_path" in payload.model_fields_set
            else ((payload.overrides.dockerfile_path if payload.overrides and payload.overrides.dockerfile_path else None) or "Dockerfile")
        )
        eff_app_port = (
            payload.app_port
            if "app_port" in payload.model_fields_set
            else ((payload.overrides.port if payload.overrides and payload.overrides.port else None) or 3000)
        )
        eff_health_path = payload.healthcheck_path or "/"

        if (
            payload.deploy_immediately
            and payload.runtime in {"node20", "python312", "polyglot"}
            and not eff_start_cmd
        ):
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail=f"start_command is required when deploying manual {payload.runtime} projects.",
            )

        settings_dict: dict[str, Any] = {}
        if payload.overrides is not None:
            # Store non-secret override fields cleanly; secrets belong in project_secrets.
            settings_dict["overrides"] = payload.overrides.model_copy(
                update={"env_overrides": {}}
            ).model_dump()
            merged_secrets = {**payload.overrides.env_overrides, **payload.secrets}
        else:
            merged_secrets = dict(payload.secrets)

        validated_secrets = validate_env_mapping(
            merged_secrets,
            max_keys=64,
            label="secrets",
            block_reserved=True,
        )

        now = utcnow()
        async with self.db.session() as db_session:
            async with db_session.begin():
                proj = Project(
                    id=project_id,
                    user_id=user.id,
                    name=display_name,
                    slug=slug,
                    source_type="git",
                    repo_url=payload.repo_url.strip(),
                    default_branch=branch,
                    workspace_volume_name=volume_name,
                    workspace_status="stopped",
                    last_active_at=now,
                    settings_json=json.dumps(settings_dict),
                    deploy_mode="manual",
                    auto_deploy_on_push=False,
                    runtime=payload.runtime,
                    root_directory=eff_root_dir or ".",
                    install_command=eff_install_cmd,
                    build_command=eff_build_cmd,
                    start_command=eff_start_cmd,
                    output_directory=eff_output_dir,
                    dockerfile_path=eff_dockerfile_path,
                    app_port=eff_app_port,
                    healthcheck_path=eff_health_path,
                    source_mode=payload.source_mode,
                    hosting_mode=payload.hosting_mode,
                    idle_sleep_minutes=payload.idle_sleep_minutes,
                    created_at=now,
                )
                db_session.add(proj)
                await db_session.flush()
                for key, val in validated_secrets.items():
                    db_session.add(
                        ProjectSecret(
                            id=f"sec_{secrets.token_hex(8)}",
                            project_id=project_id,
                            key=key,
                            value_enc=self.crypto.encrypt(val),
                            updated_at=now,
                        )
                    )

        await self.sandbox_manager.ensure_workspace_volume(
            project_id=project_id,
            volume_name=volume_name,
            user_id=user.id,
        )

        if payload.services:
            await self.sync_project_services(project_id, payload.services)

        if self.tenant_infra is not None:
            if payload.attach_managed_pg:
                await self.tenant_infra.ensure_project_postgres(project_id)
            if payload.attach_managed_redis:
                await self.tenant_infra.ensure_project_redis(project_id)

        if not should_start_workspace:
            loaded_proj, secret_count = await self._load_project_internal(project_id)
            return self._to_response(loaded_proj, secret_count=secret_count)

        effective_secrets = (
            await self._decrypt_project_secrets(project_id)
            if (payload.attach_managed_pg or payload.attach_managed_redis)
            else validated_secrets
        )

        gh_token = override_github_token or await self._resolve_user_github_token(user.id)
        ws_manual_cfg = payload.manual_config
        ws_overrides = payload.overrides
        if ws_manual_cfg is not None:
            ws_overrides = ws_manual_cfg.to_session_overrides(ws_overrides)
        elif proj.start_command or proj.runtime in {"static", "dockerfile"}:
            ws_manual_cfg = ManualDeployConfig.model_validate(
                {
                    "runtime": proj.runtime,
                    "root_directory": proj.root_directory or ".",
                    "install_command": proj.install_command,
                    "build_command": proj.build_command,
                    "start_command": proj.start_command,
                    "output_directory": proj.output_directory or ("dist" if proj.runtime == "static" else None),
                    "dockerfile_path": proj.dockerfile_path or "Dockerfile",
                    "app_port": proj.app_port or 3000,
                    "healthcheck_path": proj.healthcheck_path or "/",
                    "branch": branch,
                    "source_mode": proj.source_mode,
                    "hosting_mode": proj.hosting_mode,
                    "idle_sleep_minutes": proj.idle_sleep_minutes,
                }
            )
            ws_overrides = ws_manual_cfg.to_session_overrides(ws_overrides)
        try:
            session = await self.orchestrator.create_session(
                proj.repo_url or payload.repo_url,
                [branch],
                token=gh_token,
                owner_id=user.id,
                overrides=ws_overrides,
                manual_config=ws_manual_cfg,
                persistent_project_id=project_id,
                workspace_volume_name=volume_name,
                extra_env_vars=effective_secrets,
            )
        except Exception:
            await self._rollback_failed_project_creation(project_id, volume_name)
            raise

        async with self.db.session() as db_session:
            async with db_session.begin():
                row = (
                    await db_session.execute(
                        select(Project)
                        .options(selectinload(Project.services))
                        .where(Project.id == project_id)
                    )
                ).scalar_one()
                row.workspace_status = "starting"
                row.active_session_id = session.session_id
                row.preview_url = session.preview_url
                row.last_active_at = utcnow()
                return self._to_response(row, secret_count=len(effective_secrets))

    async def create_upload_project(
        self,
        *,
        principal: AuthPrincipal,
        staged_zip_path: Path,
        raw_project_name: str | None,
        compressed_size_bytes: int,
        overrides: SessionOverrides | None = None,
        secrets_map: dict[str, str] | None = None,
    ) -> ProjectResponse:
        user = await self._require_account_user(principal)
        await self._check_project_quota(user.id)
        await self._check_running_workspace_quota(user.id)

        project_id = f"proj-{secrets.token_hex(6)}"
        volume_name = f"branchbox-ws-{project_id}"
        clean_raw = (raw_project_name or "local-project").strip()
        if clean_raw.lower().endswith(".zip"):
            clean_raw = clean_raw[:-4]
        display_name = clean_raw.replace("\\", "/").rsplit("/", 1)[-1].strip()[:120] or "local-project"
        slug = f"{_sanitize_slug_part(display_name)}-{project_id[-6:]}"

        settings_dict: dict[str, Any] = {}
        merged_secrets = dict(secrets_map or {})
        if overrides is not None:
            settings_dict["overrides"] = overrides.model_copy(
                update={"env_overrides": {}}
            ).model_dump()
            merged_secrets = {**overrides.env_overrides, **merged_secrets}

        validated_secrets = validate_env_mapping(
            merged_secrets,
            max_keys=64,
            label="secrets",
            block_reserved=True,
        )

        now = utcnow()
        up_manual_cfg: ManualDeployConfig | None = None
        if overrides is not None:
            up_manual_cfg = manual_config_from_overrides(overrides, branch="local", source_mode="workspace")
        async with self.db.session() as db_session:
            async with db_session.begin():
                proj = Project(
                    id=project_id,
                    user_id=user.id,
                    name=display_name,
                    slug=slug,
                    source_type="upload",
                    repo_url=f"upload://local/{_sanitize_slug_part(display_name)}",
                    default_branch="local",
                    workspace_volume_name=volume_name,
                    workspace_status="starting",
                    last_active_at=now,
                    settings_json=json.dumps(settings_dict),
                    deploy_mode="manual",
                    auto_deploy_on_push=False,
                    runtime=(up_manual_cfg.runtime if up_manual_cfg else "node20"),
                    root_directory=(up_manual_cfg.root_directory if up_manual_cfg else "."),
                    install_command=(up_manual_cfg.install_command if up_manual_cfg else None),
                    build_command=(up_manual_cfg.build_command if up_manual_cfg else None),
                    start_command=(up_manual_cfg.start_command if up_manual_cfg else None),
                    output_directory=(up_manual_cfg.output_directory if up_manual_cfg else None),
                    dockerfile_path=(up_manual_cfg.dockerfile_path if up_manual_cfg else "Dockerfile"),
                    app_port=(up_manual_cfg.app_port if up_manual_cfg else 3000),
                    healthcheck_path=(up_manual_cfg.healthcheck_path if up_manual_cfg else "/"),
                    source_mode="workspace",
                    created_at=now,
                )
                db_session.add(proj)
                await db_session.flush()
                for key, val in validated_secrets.items():
                    db_session.add(
                        ProjectSecret(
                            id=f"sec_{secrets.token_hex(8)}",
                            project_id=project_id,
                            key=key,
                            value_enc=self.crypto.encrypt(val),
                            updated_at=now,
                        )
                    )

        await self.sandbox_manager.ensure_workspace_volume(
            project_id=project_id,
            volume_name=volume_name,
            user_id=user.id,
        )

        try:
            session = await self.orchestrator.create_upload_session(
                staged_zip_path=staged_zip_path,
                raw_project_name=display_name,
                compressed_size_bytes=compressed_size_bytes,
                owner_id=user.id,
                overrides=overrides,
                manual_config=up_manual_cfg,
                persistent_project_id=project_id,
                workspace_volume_name=volume_name,
                extra_env_vars=validated_secrets,
            )
        except Exception:
            await self._rollback_failed_project_creation(project_id, volume_name)
            raise

        async with self.db.session() as db_session:
            async with db_session.begin():
                row = (
                    await db_session.execute(
                        select(Project)
                        .options(selectinload(Project.services))
                        .where(Project.id == project_id)
                    )
                ).scalar_one()
                row.active_session_id = session.session_id
                row.preview_url = session.preview_url
                row.last_active_at = utcnow()
                return self._to_response(row, secret_count=len(validated_secrets))

    async def _rollback_failed_project_creation(self, project_id: str, volume_name: str) -> None:
        try:
            async with self.db.session() as db_session:
                async with db_session.begin():
                    row = (
                        await db_session.execute(select(Project).where(Project.id == project_id))
                    ).scalar_one_or_none()
                    if row is not None:
                        await db_session.delete(row)
        finally:
            await self.sandbox_manager.remove_workspace_volume_if_exists(volume_name)

    async def list_projects(self, *, principal: AuthPrincipal) -> list[ProjectResponse]:
        async with self.db.session() as db_session:
            stmt = select(Project).options(selectinload(Project.services)).order_by(Project.last_active_at.desc())
            if not principal.is_admin:
                stmt = stmt.where(Project.user_id == principal.user_id)
            projects = (await db_session.execute(stmt)).scalars().all()
            if not projects:
                return []
            proj_ids = [p.id for p in projects]
            counts_rows = (
                await db_session.execute(
                    select(ProjectSecret.project_id, func.count(ProjectSecret.id))
                    .where(ProjectSecret.project_id.in_(proj_ids))
                    .group_by(ProjectSecret.project_id)
                )
            ).all()
            counts = {str(pid): int(cnt) for pid, cnt in counts_rows}
        return [self._to_response(p, secret_count=counts.get(p.id, 0)) for p in projects]

    async def get_project(
        self,
        *,
        project_id: str,
        principal: AuthPrincipal,
        auto_wake: bool = False,
    ) -> ProjectResponse:
        project, secret_count = await self._load_owned_project(project_id, principal)
        if auto_wake and project.workspace_status in {"sleeping", "stopped"}:
            return await self.wake_project(project_id=project_id, principal=principal)
        return self._to_response(project, secret_count=secret_count)

    async def update_project(
        self,
        *,
        project_id: str,
        principal: AuthPrincipal,
        payload: ProjectUpdateRequest,
    ) -> ProjectResponse:
        await self._load_owned_project(project_id, principal)

        if self.tenant_infra is not None:
            if payload.attach_managed_pg is True:
                await self.tenant_infra.ensure_project_postgres(project_id)
            if payload.attach_managed_redis is True:
                await self.tenant_infra.ensure_project_redis(project_id)

        fields = payload.model_fields_set
        async with self.db.session() as db_session:
            async with db_session.begin():
                proj = (
                    await db_session.execute(
                        select(Project)
                        .options(selectinload(Project.services))
                        .where(Project.id == project_id)
                    )
                ).scalar_one()
                if "name" in fields and payload.name is not None:
                    proj.name = payload.name.strip()[:120]
                next_branch = payload.default_branch if "default_branch" in fields else (
                    payload.branch if "branch" in fields else None
                )
                if next_branch is not None and next_branch.strip():
                    proj.default_branch = validate_branch_name(next_branch.strip())
                proj.deploy_mode = "manual"
                proj.auto_deploy_on_push = False
                if "runtime" in fields and payload.runtime is not None:
                    proj.runtime = payload.runtime
                if "root_directory" in fields:
                    proj.root_directory = payload.root_directory or "."
                if "install_command" in fields:
                    proj.install_command = payload.install_command
                if "build_command" in fields:
                    proj.build_command = payload.build_command
                if "start_command" in fields:
                    proj.start_command = payload.start_command
                if "output_directory" in fields:
                    proj.output_directory = payload.output_directory
                if "dockerfile_path" in fields:
                    proj.dockerfile_path = payload.dockerfile_path
                if "app_port" in fields and payload.app_port is not None:
                    proj.app_port = int(payload.app_port)
                if "healthcheck_path" in fields and payload.healthcheck_path is not None:
                    proj.healthcheck_path = payload.healthcheck_path
                if "source_mode" in fields and payload.source_mode is not None:
                    proj.source_mode = payload.source_mode
                if "hosting_mode" in fields and payload.hosting_mode is not None:
                    proj.hosting_mode = payload.hosting_mode
                if "idle_sleep_minutes" in fields and payload.idle_sleep_minutes is not None:
                    proj.idle_sleep_minutes = int(payload.idle_sleep_minutes)

                # Keep deployment configuration synchronized with updated project settings.
                dep_rows = (
                    await db_session.execute(select(Deployment).where(Deployment.project_id == project_id))
                ).scalars().all()
                now = utcnow()
                for dep in dep_rows:
                    if next_branch is not None and next_branch.strip():
                        dep.branch = proj.default_branch
                    dep.deploy_mode = "manual"
                    dep.auto_deploy = False
                    if "runtime" in fields and payload.runtime is not None:
                        dep.runtime = proj.runtime
                        if proj.runtime == "static":
                            dep.service_type = "static"
                            dep.scale_to_zero = False
                        elif dep.service_type == "static":
                            dep.service_type = "web"
                    if "root_directory" in fields:
                        dep.root_dir = proj.root_directory
                    if "install_command" in fields:
                        dep.install_cmd = proj.install_command
                    if "build_command" in fields:
                        dep.build_cmd = proj.build_command
                    if "start_command" in fields:
                        dep.start_cmd = proj.start_command
                    if "output_directory" in fields:
                        dep.output_dir = proj.output_directory
                    if "dockerfile_path" in fields:
                        dep.dockerfile_path = proj.dockerfile_path
                    if "app_port" in fields and payload.app_port is not None:
                        dep.app_port = proj.app_port
                    if "healthcheck_path" in fields and payload.healthcheck_path is not None:
                        dep.healthcheck_path = proj.healthcheck_path
                    if "source_mode" in fields and payload.source_mode is not None:
                        dep.source_mode = proj.source_mode
                    if "hosting_mode" in fields and payload.hosting_mode is not None:
                        dep.hosting_mode = proj.hosting_mode
                        if dep.service_type not in {"static", "worker"}:
                            dep.scale_to_zero = proj.hosting_mode == "scale_to_zero"
                    if "idle_sleep_minutes" in fields and payload.idle_sleep_minutes is not None:
                        dep.idle_sleep_minutes = proj.idle_sleep_minutes
                        dep.idle_timeout_seconds = proj.idle_sleep_minutes * 60
                    dep.updated_at = now

        loaded_proj, secret_count = await self._load_project_internal(project_id)
        return self._to_response(loaded_proj, secret_count=secret_count)

    async def wake_project(
        self,
        *,
        project_id: str,
        principal: AuthPrincipal,
        override_github_token: str | None = None,
    ) -> ProjectResponse:
        project, secret_count = await self._load_owned_project(project_id, principal)

        if project.workspace_status in {"starting", "running"} and project.active_session_id:
            existing_sess = await self.orchestrator.get_session(project.active_session_id)
            if existing_sess is not None and existing_sess.status not in {"stopped", "failed"}:
                return self._to_response(project, secret_count=secret_count)

        await self._check_running_workspace_quota(project.user_id, exclude_project_id=project.id)
        await self.sandbox_manager.ensure_workspace_volume(
            project_id=project.id,
            volume_name=project.workspace_volume_name,
            user_id=project.user_id,
        )

        decrypted_secrets = await self._decrypt_project_secrets(project.id)
        parsed_settings = self._parse_settings(project.settings_json)
        overrides = (
            SessionOverrides.model_validate(parsed_settings["overrides"])
            if isinstance(parsed_settings.get("overrides"), dict)
            else None
        )
        saved_stack = (
            DetectedStack.model_validate(parsed_settings["detected_stack"])
            if isinstance(parsed_settings.get("detected_stack"), dict)
            else None
        )
        backing_services = (
            list(parsed_settings["backing_services"])
            if isinstance(parsed_settings.get("backing_services"), list)
            else []
        )

        session: SandboxSession | None = None
        if project.runtime_image and saved_stack is not None:
            try:
                session = await self.orchestrator.create_prebaked_project_session(
                    project_id=project.id,
                    project_name=project.name,
                    project_slug=project.slug,
                    source_type="upload" if project.source_type == "upload" else "git",
                    repo_url=project.repo_url,
                    branch_name=project.default_branch,
                    owner_id=project.user_id,
                    workspace_volume_name=project.workspace_volume_name,
                    runtime_image=project.runtime_image,
                    stack=saved_stack,
                    overrides=overrides,
                    extra_env_vars=decrypted_secrets,
                    backing_services=backing_services,
                )
            except ImageNotFound:
                session = None

        if session is None:
            if project.source_type != "git" or not project.repo_url:
                raise HTTPException(
                    status_code=status.HTTP_409_CONFLICT,
                    detail="Uploaded workspace runtime image is unavailable; re-upload the folder to rebuild.",
                )
            gh_token = override_github_token or await self._resolve_user_github_token(project.user_id)
            wake_manual_cfg: ManualDeployConfig | None = None
            if project.start_command or project.runtime in {"static", "dockerfile"}:
                wake_manual_cfg = ManualDeployConfig.model_validate(
                    {
                        "runtime": project.runtime,
                        "root_directory": project.root_directory or ".",
                        "install_command": project.install_command,
                        "build_command": project.build_command,
                        "start_command": project.start_command,
                        "output_directory": project.output_directory or ("dist" if project.runtime == "static" else None),
                        "dockerfile_path": project.dockerfile_path or "Dockerfile",
                        "app_port": project.app_port or 3000,
                        "healthcheck_path": project.healthcheck_path or "/",
                        "branch": project.default_branch,
                        "source_mode": getattr(project, "source_mode", "git") or "git",
                        "hosting_mode": getattr(project, "hosting_mode", "scale_to_zero") or "scale_to_zero",
                        "idle_sleep_minutes": int(getattr(project, "idle_sleep_minutes", 15) or 15),
                    }
                )
                overrides = wake_manual_cfg.to_session_overrides(overrides)
            session = await self.orchestrator.create_session(
                project.repo_url,
                [project.default_branch],
                token=gh_token,
                owner_id=project.user_id,
                overrides=overrides,
                manual_config=wake_manual_cfg,
                persistent_project_id=project.id,
                workspace_volume_name=project.workspace_volume_name,
                extra_env_vars=decrypted_secrets,
            )

        async with self.db.session() as db_session:
            async with db_session.begin():
                row = (
                    await db_session.execute(
                        select(Project)
                        .options(selectinload(Project.services))
                        .where(Project.id == project.id)
                    )
                ).scalar_one()
                row.workspace_status = "starting"
                row.active_session_id = session.session_id
                row.preview_url = session.preview_url
                row.last_error = None
                row.last_active_at = utcnow()
                return self._to_response(row, secret_count=secret_count)

    async def sleep_project(
        self,
        *,
        project_id: str,
        principal: AuthPrincipal | None = None,
        reason: str | None = None,
    ) -> ProjectResponse:
        if principal is not None:
            project, secret_count = await self._load_owned_project(project_id, principal)
        else:
            async with self.db.session() as db_session:
                found_project = (
                    await db_session.execute(
                        select(Project)
                        .options(selectinload(Project.services))
                        .where(Project.id == project_id)
                    )
                ).scalar_one_or_none()
                if found_project is None:
                    raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Project not found.")
                project = found_project
                secret_count = int(
                    (
                        await db_session.execute(
                            select(func.count(ProjectSecret.id)).where(ProjectSecret.project_id == project.id)
                        )
                    ).scalar()
                    or 0
                )

        if project.active_session_id:
            await self.orchestrator.suspend_persistent_session(
                project.active_session_id,
                reason=reason,
            )
        active_cred = self.cred_service or self.orchestrator.cred_service
        if active_cred is not None:
            await active_cred.revoke_for_project(project.id)

        async with self.db.session() as db_session:
            async with db_session.begin():
                row = (
                    await db_session.execute(
                        select(Project)
                        .options(selectinload(Project.services))
                        .where(Project.id == project.id)
                    )
                ).scalar_one()
                row.workspace_status = "sleeping"
                row.active_session_id = None
                row.last_error = None
                return self._to_response(row, secret_count=secret_count)

    async def delete_project(
        self,
        *,
        project_id: str,
        principal: AuthPrincipal,
    ) -> DeleteProjectResponse:
        project, _ = await self._load_owned_project(project_id, principal)

        if self.deploy_service is not None:
            await self.deploy_service.cleanup_project_deployments(project.id, delete_data=True)
        if project.active_session_id:
            await self.orchestrator.delete_session(
                project.active_session_id,
                reason="Persistent project deleted by user.",
            )
        if self.tenant_infra is not None:
            await self.tenant_infra.deprovision_project_resources(project)
        active_cred = self.cred_service or self.orchestrator.cred_service
        if active_cred is not None:
            await active_cred.revoke_for_project(project.id)
        if project.runtime_image:
            await self.sandbox_manager.remove_image_if_exists(project.runtime_image)
        await self.sandbox_manager.remove_workspace_volume_if_exists(project.workspace_volume_name)

        async with self.db.session() as db_session:
            async with db_session.begin():
                row = (
                    await db_session.execute(select(Project).where(Project.id == project.id))
                ).scalar_one_or_none()
                if row is not None:
                    await db_session.delete(row)

        self._last_activity_flush.pop(project_id, None)
        return DeleteProjectResponse(
            project_id=project_id,
            deleted=True,
            message="Project, containers, and persistent /workspace volume deleted.",
        )

    async def list_secrets(
        self,
        *,
        project_id: str,
        principal: AuthPrincipal,
    ) -> ProjectSecretsResponse:
        project, _ = await self._load_owned_project(project_id, principal)
        async with self.db.session() as db_session:
            rows = (
                await db_session.execute(
                    select(ProjectSecret)
                    .where(ProjectSecret.project_id == project.id)
                    .order_by(ProjectSecret.key.asc())
                )
            ).scalars().all()
        items = [
            ProjectSecretInfo(
                id=row.id,
                key=row.key,
                masked_value=_mask_secret_value(len(row.value_enc)),
                updated_at=(ensure_utc(row.updated_at) or utcnow()).isoformat(),
            )
            for row in rows
        ]
        return ProjectSecretsResponse(project_id=project.id, items=items)

    async def upsert_secrets(
        self,
        *,
        project_id: str,
        principal: AuthPrincipal,
        secrets_map: dict[str, str],
    ) -> ProjectSecretsResponse:
        project, _ = await self._load_owned_project(project_id, principal)
        validated = validate_env_mapping(secrets_map, max_keys=64, label="secrets", block_reserved=True)
        now = utcnow()
        async with self.db.session() as db_session:
            async with db_session.begin():
                existing_rows = (
                    await db_session.execute(
                        select(ProjectSecret).where(ProjectSecret.project_id == project.id)
                    )
                ).scalars().all()
                by_key = {row.key: row for row in existing_rows}
                if len(set(by_key.keys()) | set(validated.keys())) > 64:
                    raise HTTPException(
                        status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                        detail="At most 64 secrets are supported per project.",
                    )
                for key, val in validated.items():
                    enc_val = self.crypto.encrypt(val)
                    existing = by_key.get(key)
                    if existing is not None:
                        existing.value_enc = enc_val
                        existing.updated_at = now
                    else:
                        db_session.add(
                            ProjectSecret(
                                id=f"sec_{secrets.token_hex(8)}",
                                project_id=project.id,
                                key=key,
                                value_enc=enc_val,
                                updated_at=now,
                            )
                        )
        return await self.list_secrets(project_id=project.id, principal=principal)

    async def delete_secret(
        self,
        *,
        project_id: str,
        principal: AuthPrincipal,
        secret_key: str,
    ) -> ProjectSecretsResponse:
        project, _ = await self._load_owned_project(project_id, principal)
        async with self.db.session() as db_session:
            async with db_session.begin():
                row = (
                    await db_session.execute(
                        select(ProjectSecret).where(
                            ProjectSecret.project_id == project.id,
                            ProjectSecret.key == secret_key,
                        )
                    )
                ).scalar_one_or_none()
                if row is None:
                    raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=f"Secret '{secret_key}' not found.")
                await db_session.delete(row)
        return await self.list_secrets(project_id=project.id, principal=principal)

    async def get_git_status(
        self,
        *,
        project_id: str,
        principal: AuthPrincipal,
    ) -> GitStatusResponse:
        project, _ = await self._load_owned_project(project_id, principal)
        if project.source_type != "git":
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Git status is only available for Git repository projects.",
            )
        if project.workspace_status != "running" or not project.active_session_id:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="Workspace must be running to inspect Git status.",
            )
        session = await self.orchestrator.get_session(project.active_session_id)
        container_id = (
            session.instances[0].container_id
            if session is not None and session.instances
            else None
        )
        if not container_id:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="Workspace container is not currently active.",
            )
        try:
            exit_code, output = await self.sandbox_manager.exec_container_command(
                container_id,
                ["git", "-C", "/workspace", "status", "--porcelain=v1", "-b"],
                workdir="/workspace",
            )
        except Exception as exc:
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="Could not inspect Git status inside the running workspace.",
            ) from exc
        if exit_code != 0:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail="Workspace does not contain a valid Git repository.",
            )
        return parse_git_status_porcelain(
            project.id,
            output,
            default_branch=project.default_branch,
        )

    async def touch_project_activity(self, project_id: str) -> None:
        now_mono = datetime.now(UTC).timestamp()
        prev = self._last_activity_flush.get(project_id, 0.0)
        if (now_mono - prev) < _ACTIVITY_DEBOUNCE_SECONDS:
            return
        self._last_activity_flush[project_id] = now_mono
        async with self.db.session() as db_session:
            async with db_session.begin():
                row = (
                    await db_session.execute(select(Project).where(Project.id == project_id))
                ).scalar_one_or_none()
                if row is not None and row.workspace_status == "running":
                    row.last_active_at = utcnow()

    async def on_session_state_change(
        self,
        session: SandboxSession,
        target: BranchInstance | None = None,
    ) -> None:
        project_id = session.persistent_project_id
        if not project_id:
            return
        inst = target or (session.instances[0] if session.instances else None)
        async with self.db.session() as db_session:
            async with db_session.begin():
                row = (
                    await db_session.execute(select(Project).where(Project.id == project_id))
                ).scalar_one_or_none()
                if row is None:
                    return
                if inst is None:
                    return
                if inst.status == "running":
                    row.workspace_status = "running"
                    row.active_session_id = session.session_id
                    row.preview_url = inst.preview_url
                    row.last_error = None
                    row.last_active_at = utcnow()
                    row.runtime_image = SessionOrchestrator.persistent_project_image_name(project_id)
                    cfg = self._parse_settings(row.settings_json)
                    if inst.detected_stack is not None:
                        cfg["detected_stack"] = inst.detected_stack.model_dump()
                    if inst.backing_services:
                        cfg["backing_services"] = list(inst.backing_services)
                    row.settings_json = json.dumps(cfg)
                elif inst.status == "failed":
                    row.workspace_status = "error"
                    row.last_error = inst.error or "Workspace startup failed."
                elif inst.status in {"queued", "cloning", "building", "starting"}:
                    if row.workspace_status != "sleeping":
                        row.workspace_status = "starting"
                        row.active_session_id = session.session_id

    async def project_exists(self, project_id: str) -> bool:
        async with self.db.session() as db_session:
            found = (
                await db_session.execute(select(Project.id).where(Project.id == project_id))
            ).scalar_one_or_none()
        return found is not None

    async def reap_idle_workspaces(self) -> int:
        idle_seconds = self.settings.workspace_idle_sleep_minutes * 60
        now_dt = utcnow()
        slept = 0

        async with self.db.session() as db_session:
            running_projects = (
                await db_session.execute(
                    select(Project).where(Project.workspace_status == "running")
                )
            ).scalars().all()

        for proj in running_projects:
            sid = proj.active_session_id
            if sid and self.orchestrator.is_session_building(sid):
                continue

            latest_dt = ensure_utc(proj.last_active_at) or ensure_utc(proj.created_at) or now_dt
            if sid:
                tap_raw = await self.redis.get(self.orchestrator.activity_key(sid))
                tap_dt = self._parse_iso_dt(tap_raw)
                if tap_dt is not None and tap_dt > latest_dt:
                    latest_dt = tap_dt
                    async with self.db.session() as db_session:
                        async with db_session.begin():
                            row = (
                                await db_session.execute(select(Project).where(Project.id == proj.id))
                            ).scalar_one_or_none()
                            if row is not None:
                                row.last_active_at = tap_dt

            # Measure /workspace disk usage periodically on live workspace containers
            if sid:
                sess = await self.orchestrator.get_session(sid)
                cname_or_id = (
                    (sess.instances[0].container_id or self.sandbox_manager.container_name(sess.instances[0].instance_id))
                    if sess and sess.instances
                    else None
                )
                if cname_or_id:
                    used_mb = await self.sandbox_manager.measure_workspace_usage_mb(cname_or_id)
                    if used_mb is not None:
                        async with self.db.session() as db_session:
                            async with db_session.begin():
                                row = (
                                    await db_session.execute(select(Project).where(Project.id == proj.id))
                                ).scalar_one_or_none()
                                if row is not None:
                                    row.workspace_disk_mb = used_mb
                        if used_mb >= self.settings.workspace_quota_mb * 0.9:
                            logger.warning(
                                "Persistent workspace %s disk usage %.1fMB is near/over quota %dMB",
                                proj.id,
                                used_mb,
                                self.settings.workspace_quota_mb,
                            )

            if now_dt - latest_dt >= timedelta(seconds=idle_seconds):
                await self.sleep_project(
                    project_id=proj.id,
                    principal=None,
                    reason=(
                        f"Workspace put to sleep after {self.settings.workspace_idle_sleep_minutes}m "
                        "of inactivity (/workspace files preserved)."
                    ),
                )
                slept += 1

        return slept
