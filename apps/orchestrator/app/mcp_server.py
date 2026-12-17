"""FastMCP server exposing authenticated BranchBox project, inspection, deploy, diagnostic, and rollback tools."""

from __future__ import annotations

from contextvars import ContextVar, Token
from typing import Any

from fastmcp import FastMCP
from pydantic import ValidationError

from app.schemas import (
    DeployProjectRequest,
    DeploymentRollbackRequest,
    HostingMode,
    ManualDeployConfig,
    ManualRuntime,
    ProjectCreateRequest,
    SourceMode,
)
from app.services.auth_service import AuthPrincipal

mcp = FastMCP("branchbox")

_current_mcp_principal: ContextVar[AuthPrincipal | None] = ContextVar(
    "branchbox_mcp_principal",
    default=None,
)

# Service references populated cleanly from app.state
_db: Any = None
_auth_service: Any = None
_crypto_service: Any = None
_deploy_service: Any = None
_project_service: Any = None
_github_import_service: Any = None
_settings: Any = None


def _set_services(
    *,
    db: Any,
    auth_service: Any,
    crypto_service: Any,
    deploy_service: Any,
    project_service: Any,
    github_import_service: Any,
    settings: Any,
) -> None:
    global _db, _auth_service, _crypto_service, _deploy_service
    global _project_service, _github_import_service, _settings
    _db = db
    _auth_service = auth_service
    _crypto_service = crypto_service
    _deploy_service = deploy_service
    _project_service = project_service
    _github_import_service = github_import_service
    _settings = settings


def set_current_mcp_principal(principal: AuthPrincipal) -> Token[AuthPrincipal | None]:
    return _current_mcp_principal.set(principal)


def reset_current_mcp_principal(token: Token[AuthPrincipal | None]) -> None:
    _current_mcp_principal.reset(token)


def _require_principal() -> AuthPrincipal:
    principal = _current_mcp_principal.get()
    if principal is None:
        raise PermissionError("MCP authentication is required.")
    return principal


@mcp.tool
async def list_projects() -> list[dict[str, Any]]:
    """List persistent projects owned by the authenticated user along with latest deployment status."""
    principal = _require_principal()
    if _project_service is None:
        raise RuntimeError("Project service is not initialized.")

    projects = await _project_service.list_projects(principal=principal)
    results: list[dict[str, Any]] = []
    for proj in projects:
        dep_info: dict[str, Any] = {
            "deployment_id": None,
            "deployment_status": None,
            "deployment_url": None,
            "last_error": proj.last_error,
        }
        if _deploy_service is not None:
            try:
                dep_resp = await _deploy_service.get_project_deployments(
                    project_id=proj.id,
                    principal=principal,
                )
                if dep_resp.deployment is not None:
                    dep_info = {
                        "deployment_id": dep_resp.deployment.id,
                        "deployment_status": dep_resp.deployment.status,
                        "deployment_url": dep_resp.deployment.url,
                        "last_error": dep_resp.deployment.last_error,
                    }
            except Exception:
                pass
        results.append(
            {
                "id": proj.id,
                "name": proj.name,
                "slug": proj.slug,
                "source_type": proj.source_type,
                "repo_url": proj.repo_url,
                "default_branch": proj.default_branch,
                "workspace_status": proj.workspace_status,
                **dep_info,
            }
        )
    return results


@mcp.tool
async def inspect_repo(
    full_name: str,
    branch: str | None = None,
    root_dir: str | None = None,
) -> dict[str, Any]:
    """Inspect a GitHub repository ('owner/repo') for framework, root directory, services, and preflight hints."""
    principal = _require_principal()
    if _github_import_service is None:
        raise RuntimeError("GitHub import service is not initialized.")

    res = await _github_import_service.inspect_repo(
        user_id=principal.user_id,
        full_name=full_name,
        branch=branch,
        root_dir=root_dir,
    )
    return res.model_dump()


@mcp.tool
async def create_project(
    repo_url: str,
    runtime: ManualRuntime,
    branch: str = "main",
    name: str | None = None,
    root_directory: str = ".",
    install_command: str | None = None,
    build_command: str | None = None,
    start_command: str | None = None,
    output_directory: str | None = None,
    dockerfile_path: str = "Dockerfile",
    app_port: int = 3000,
    healthcheck_path: str = "/",
    env_vars: dict[str, str] | None = None,
    source_mode: SourceMode = "git",
    hosting_mode: HostingMode = "scale_to_zero",
    idle_sleep_minutes: int = 15,
    deploy_immediately: bool = False,
) -> dict[str, Any]:
    """Create a BranchBox project with explicit deterministic ManualDeployConfig (never auto-detects)."""
    principal = _require_principal()
    if _project_service is None:
        raise RuntimeError("Project service is not initialized.")

    try:
        cfg_payload: dict[str, Any] = {
            "deploy_mode": "manual",
            "runtime": runtime,
            "root_directory": root_directory,
            "install_command": install_command,
            "build_command": build_command,
            "start_command": start_command,
            "dockerfile_path": dockerfile_path,
            "app_port": app_port,
            "healthcheck_path": healthcheck_path,
            "env_vars": env_vars or {},
            "branch": branch,
            "source_mode": source_mode,
            "hosting_mode": hosting_mode,
            "idle_sleep_minutes": idle_sleep_minutes,
            "auto_deploy_on_push": False,
        }
        if output_directory is not None or runtime == "static":
            cfg_payload["output_directory"] = output_directory if output_directory is not None else "dist"
        manual_cfg = ManualDeployConfig.model_validate(cfg_payload)
    except ValidationError as exc:
        raise ValueError(str(exc)) from exc

    create_req = ProjectCreateRequest(
        repo_url=repo_url,
        name=name,
        branch=manual_cfg.branch,
        auto_start=False,
        deploy_immediately=False,
        manual_config=manual_cfg,
    )
    proj = await _project_service.create_git_project(
        principal=principal,
        payload=create_req,
    )
    dep_info: dict[str, Any] | None = None
    if deploy_immediately and _deploy_service is not None:
        dep = await _deploy_service.deploy_project(
            project_id=proj.id,
            principal=principal,
            payload=DeployProjectRequest(
                branch=manual_cfg.branch,
                async_mode=False,
                manual_config=manual_cfg,
            ),
        )
        dep_info = {
            "deployment_id": dep.id,
            "status": dep.status,
            "url": dep.url,
        }
    return {
        "project_id": proj.id,
        "name": proj.name,
        "deploy_mode": "manual",
        "runtime": proj.runtime,
        "branch": proj.default_branch,
        "deployment": dep_info,
    }


@mcp.tool
async def deploy_project(
    project_id: str,
    branch: str | None = None,
    async_mode: bool = False,
    runtime: ManualRuntime | None = None,
    root_directory: str | None = None,
    install_command: str | None = None,
    build_command: str | None = None,
    start_command: str | None = None,
    output_directory: str | None = None,
    dockerfile_path: str | None = None,
    app_port: int | None = None,
    healthcheck_path: str | None = None,
    env_vars: dict[str, str] | None = None,
    source_mode: SourceMode | None = None,
    hosting_mode: HostingMode | None = None,
    idle_sleep_minutes: int | None = None,
) -> dict[str, Any]:
    """Trigger a deterministic manual production deployment for a persistent project."""
    principal = _require_principal()
    if _deploy_service is None or _project_service is None:
        raise RuntimeError("Deploy/Project service is not initialized.")

    proj = await _project_service.get_project(project_id=project_id, principal=principal)
    eff_runtime: ManualRuntime = runtime or proj.runtime
    merged_cfg: dict[str, Any] = {
        "deploy_mode": "manual",
        "runtime": eff_runtime,
        "root_directory": root_directory if root_directory is not None else proj.root_directory,
        "install_command": install_command if install_command is not None else proj.install_command,
        "build_command": build_command if build_command is not None else proj.build_command,
        "start_command": start_command if start_command is not None else proj.start_command,
        "dockerfile_path": dockerfile_path if dockerfile_path is not None else (proj.dockerfile_path or "Dockerfile"),
        "app_port": app_port if app_port is not None else proj.app_port,
        "healthcheck_path": healthcheck_path if healthcheck_path is not None else proj.healthcheck_path,
        "env_vars": env_vars or {},
        "branch": (branch.strip() if isinstance(branch, str) and branch.strip() else proj.default_branch) or "main",
        "source_mode": source_mode or getattr(proj, "source_mode", "git") or "git",
        "hosting_mode": hosting_mode or getattr(proj, "hosting_mode", "scale_to_zero") or "scale_to_zero",
        "idle_sleep_minutes": idle_sleep_minutes if idle_sleep_minutes is not None else int(getattr(proj, "idle_sleep_minutes", 15) or 15),
        "auto_deploy_on_push": False,
    }
    if output_directory is not None:
        merged_cfg["output_directory"] = output_directory
    elif proj.output_directory is not None or eff_runtime == "static":
        merged_cfg["output_directory"] = proj.output_directory or "dist"

    try:
        validated_cfg = ManualDeployConfig.model_validate(merged_cfg)
    except ValidationError as exc:
        raise ValueError(
            f"Missing or invalid manual deploy configuration for project '{project_id}': {exc}"
        ) from exc

    if env_vars:
        await _project_service.upsert_secrets(
            project_id=project_id,
            principal=principal,
            secrets_map=env_vars,
        )

    req = DeployProjectRequest(
        branch=validated_cfg.branch,
        async_mode=bool(async_mode),
        manual_config=validated_cfg,
    )
    dep = await _deploy_service.deploy_project(
        project_id=project_id,
        principal=principal,
        payload=req,
    )
    latest_release = dep.releases[0] if dep.releases else None
    return {
        "deployment_id": dep.id,
        "project_id": dep.project_id,
        "status": dep.status,
        "url": dep.url,
        "active_release_id": dep.active_release_id,
        "latest_release_id": latest_release.id if latest_release else None,
        "latest_release_status": latest_release.status if latest_release else None,
        "last_error": dep.last_error,
    }


@mcp.tool
async def get_deploy_diagnosis(
    project_id: str,
    deploy_id: str | None = None,
) -> dict[str, Any]:
    """Retrieve structured failure diagnostics, source file/line pointers, and build log tails."""
    principal = _require_principal()
    if _deploy_service is None:
        raise RuntimeError("Deploy service is not initialized.")

    if deploy_id:
        detail = await _deploy_service.get_deployment_detail(
            deploy_id=deploy_id,
            principal=principal,
        )
        if detail.deployment.project_id != project_id:
            raise PermissionError("Deployment release does not belong to the specified project.")
        dep = detail.deployment
        release = detail.release
    else:
        proj_deps = await _deploy_service.get_project_deployments(
            project_id=project_id,
            principal=principal,
        )
        dep = proj_deps.deployment
        if dep is None:
            return {
                "project_id": project_id,
                "status": "not_deployed",
                "message": "No deployment exists yet for this project.",
            }
        release = next((r for r in dep.releases if r.id == dep.active_release_id), None)
        if release is None and dep.releases:
            release = dep.releases[0]

    diag = release.diagnostic if release is not None else None
    return {
        "project_id": project_id,
        "deployment_id": dep.id,
        "release_id": release.id if release else None,
        "version": release.version if release else None,
        "status": release.status if release else dep.status,
        "error": (release.error if release else None) or dep.last_error,
        "diagnostic": (
            {
                "error_code": diag.error_code,
                "code": diag.code or diag.error_code,
                "failing_stage": diag.failing_stage,
                "category": diag.category,
                "title": diag.title or diag.error_code,
                "cause": diag.cause or diag.summary,
                "file": diag.file,
                "line": diag.line,
                "fix": diag.fix or diag.suggested_action,
                "log_tail": diag.log_tail,
            }
            if diag is not None
            else None
        ),
        "logs_tail": release.logs_tail if release else [],
    }


@mcp.tool
async def set_env_vars(
    project_id: str,
    env_vars: dict[str, str],
) -> dict[str, Any]:
    """Create or update encrypted environment secrets on a persistent project (values are never returned)."""
    principal = _require_principal()
    if _project_service is None:
        raise RuntimeError("Project service is not initialized.")

    res = await _project_service.upsert_secrets(
        project_id=project_id,
        principal=principal,
        secrets_map=env_vars,
    )
    return {
        "project_id": res.project_id,
        "updated_count": len(env_vars),
        "secret_keys": [item.key for item in res.items],
    }


@mcp.tool
async def get_runtime_logs(
    project_id: str,
    tail: int = 100,
    service_name: str | None = None,
) -> dict[str, Any]:
    """Fetch recent container runtime logs for a project's live deployment."""
    principal = _require_principal()
    if _deploy_service is None:
        raise RuntimeError("Deploy service is not initialized.")

    clamped_tail = max(1, min(int(tail), 2000))
    logs_resp = await _deploy_service.get_deployment_logs(
        project_id=project_id,
        principal=principal,
        tail=clamped_tail,
    )
    lines = logs_resp.lines
    if service_name and service_name.strip():
        needle = f"[{service_name.strip()}]"
        filtered = [ln for ln in lines if needle in ln]
        if filtered:
            lines = filtered
    return {
        "project_id": logs_resp.project_id,
        "deployment_id": logs_resp.deployment_id,
        "release_id": logs_resp.release_id,
        "container_name": logs_resp.container_name,
        "status": logs_resp.status,
        "lines": lines,
    }


@mcp.tool
async def rollback_project(
    project_id: str,
    target_deploy_id: str | None = None,
) -> dict[str, Any]:
    """Roll back a project's production deployment to the prior healthy release or a specific release_id."""
    principal = _require_principal()
    if _deploy_service is None:
        raise RuntimeError("Deploy service is not initialized.")

    payload = (
        DeploymentRollbackRequest(release_id=target_deploy_id.strip())
        if isinstance(target_deploy_id, str) and target_deploy_id.strip()
        else None
    )
    dep = await _deploy_service.rollback_deployment(
        project_id=project_id,
        principal=principal,
        payload=payload,
    )
    return {
        "deployment_id": dep.id,
        "project_id": dep.project_id,
        "status": dep.status,
        "active_release_id": dep.active_release_id,
        "url": dep.url,
    }
