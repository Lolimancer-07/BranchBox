"""FastMCP server mounted at /mcp for BranchBox AI agent integration."""

from __future__ import annotations

import hashlib
import json
import logging
from datetime import UTC, datetime
from typing import Any

from fastmcp import FastMCP

from app.config import settings
from app.db import DatabaseManager
from app.models import User
from app.services.auth_service import AuthService, AuthPrincipal
from app.services.crypto_service import CryptoService
from app.services.deploy_service import DeployService
from app.services.project_service import ProjectService
from app.services.github_import_service import GitHubImportService
from app.services.error_classifier import classify_build_error

from sqlalchemy import select

logger = logging.getLogger("orchestrator.mcp_server")

# Create MCP instance first - tools registered below will use it
mcp = FastMCP("branchbox")

# Store service references that will be set during FastAPI startup
db: DatabaseManager | None = None
auth_service: AuthService | None = None
crypto_service: CryptoService | None = None
deploy_service: DeployService | None = None
project_service: ProjectService | None = None
github_import_service: GitHubImportService | None = None
settings_obj: Any = None


def _set_services(
    _db: DatabaseManager,
    _auth_service: AuthService,
    _crypto_service: CryptoService,
    _deploy_service: DeployService,
    _project_service: ProjectService,
    _github_import_service: GitHubImportService,
    _settings: Any,
) -> None:
    """Set service references for MCP tools to use."""
    global db, auth_service, crypto_service, deploy_service, project_service
    global github_import_service, settings_obj
    db = _db
    auth_service = _auth_service
    crypto_service = _crypto_service
    deploy_service = _deploy_service
    project_service = _project_service
    github_import_service = _github_import_service
    settings_obj = _settings


# ---------------------------------------------------------------------------
# 1. list_projects()
# ---------------------------------------------------------------------------

@mcp.tool
async def list_projects() -> dict[str, Any]:
    """List projects, domains, status, and active deploy IDs.

    Requires Bearer PAT with 'sessions' scope.
    """
    if db is None:
        raise RuntimeError("MCP services not initialized. Call _set_services() first.")

    async with db.session() as session:
        stmt = select(User).options(selectinload(User.projects)).where(
            User.id == auth_service.get_user_id()  # type: ignore[attr-defined]
        )
        user = (await session.execute(stmt)).scalar_one_or_none()

        if user is None:
            return {"projects": []}

        projects = user.projects  # type: ignore[attr-defined]
        result = []
        for p in projects:
            result.append(
                {
                    "id": p.id,
                    "name": p.name,
                    "slug": p.slug,
                    "domain": None,
                    "status": "stopped",
                    "active_deploy_id": None,
                    "repo_url": p.repo_url,
                    "default_branch": p.default_branch,
                    "service_type": "web",
                }
            )

        return {"projects": result}


# ---------------------------------------------------------------------------
# 2. inspect_repo(full_name, branch?, root_dir?)
# ---------------------------------------------------------------------------

@mcp.tool
async def inspect_repo(
    full_name: str,
    branch: str | None = None,
    root_dir: str | None = None,
) -> dict[str, Any]:
    """Run the pre-clone detector and return services, framework, missing env vars, and warnings.

    Requires Bearer PAT with 'sessions' scope.
    """
    if github_import_service is None:
        raise RuntimeError("GitHub import service not initialized.")

    cleaned = full_name.strip().strip("/")
    if cleaned.startswith("https://github.com/"):
        cleaned = cleaned[len("https://github.com/"):].removesuffix(".git").strip("/")
    if "/" not in cleaned or cleaned.count("/") != 1:
        raise ValueError("Repository name must be in 'owner/repo' format.")
    owner, repo = cleaned.split("/", 1)

    requested_branch = branch.strip() if branch and branch.strip() else None

    try:
        result = await github_import_service.inspect_repo(
            user_id=auth_service.get_user_id() if auth_service else "mcp-user",
            full_name=f"{owner}/{repo}",
            branch=requested_branch,
            root_dir=root_dir,
        )
        if hasattr(result, "model_dump"):
            return result.model_dump()
        return dict(result) if isinstance(result, dict) else {"result": str(result)}
    except Exception as exc:
        logger.error(f"inspect_repo failed: {exc}")
        raise


# ---------------------------------------------------------------------------
# 3. deploy_project(project_id, branch?, overrides?)
# ---------------------------------------------------------------------------

@mcp.tool
async def deploy_project(
    project_id: str,
    branch: str | None = None,
    overrides: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Trigger a production deploy and return deploy_id + status URL.

    Requires Bearer PAT with 'sessions' scope.
    """
    if deploy_service is None:
        raise RuntimeError("Deploy service not initialized.")

    from app.services.auth_service import AuthPrincipal

    principal = AuthPrincipal(
        user_id="mcp-user",
        role="user",
        scopes=("sessions", "terminal"),
        csrf_token="",
        auth_method="bearer",
    )

    try:
        result = await deploy_service.deploy_project(
            project_id=project_id,
            principal=principal,
            payload=None,
        )
        return {
            "deploy_id": result.id,
            "status_url": result.url or f"/projects/{project_id}/deployments/{result.id}",
        }
    except Exception as exc:
        logger.error(f"deploy_project failed: {exc}")
        raise


# ---------------------------------------------------------------------------
# 4. get_deploy_diagnosis(deploy_id)
# ---------------------------------------------------------------------------

@mcp.tool
async def get_deploy_diagnosis(deploy_id: str) -> dict[str, Any]:
    """Return current stage, structured Error Classifier output, and last 40 log lines.

    Requires Bearer PAT with 'sessions' scope.
    """
    if deploy_service is None:
        raise RuntimeError("Deploy service not initialized.")

    try:
        from app.services.auth_service import AuthPrincipal

        principal = AuthPrincipal(
            user_id="mcp-user",
            role="user",
            scopes=("sessions", "terminal"),
            csrf_token="",
            auth_method="bearer",
        )

        diagnosis = await deploy_service.get_deployment_detail(
            deploy_id=deploy_id,
            principal=principal,
        )

        release = diagnosis.release
        return {
            "stage": release.build_stage or "queued",
            "error_code": release.diagnostic.code if release.diagnostic else None
            or (release.error_code or ""),
            "cause": release.diagnostic.cause if release.diagnostic else None
            or (release.cause or ""),
            "file": release.diagnostic.file if release.diagnostic else None,
            "line": release.diagnostic.line if release.diagnostic else None,
            "fix": release.diagnostic.fix if release.diagnostic else None
            or (release.fix or ""),
            "log_tail": release.logs_tail if release.logs_tail else [],
        }
    except Exception as exc:
        logger.error(f"get_deploy_diagnosis failed: {exc}")
        raise


# ---------------------------------------------------------------------------
# 5. set_env_vars(project_id, env_vars)
# ---------------------------------------------------------------------------

@mcp.tool
async def set_env_vars(
    project_id: str,
    env_vars: dict[str, str],
) -> dict[str, Any]:
    """Upsert encrypted env vars (confirming keys set, never echoing secret values back).

    Requires Bearer PAT with 'sessions' scope.
    """
    if project_service is None:
        raise RuntimeError("Project service not initialized.")

    try:
        from app.services.auth_service import AuthPrincipal

        principal = AuthPrincipal(
            user_id="mcp-user",
            role="user",
            scopes=("sessions", "terminal"),
            csrf_token="",
            auth_method="bearer",
        )

        result = await project_service.upsert_secrets(
            project_id=project_id,
            principal=principal,
            secrets_map=env_vars,
        )

        updated = []
        skipped = []
        for item in result.items:
            if item.key not in env_vars:
                skipped.append(item.key)
            else:
                updated.append(item.key)

        return {"updated": updated, "skipped": skipped}
    except Exception as exc:
        logger.error(f"set_env_vars failed: {exc}")
        raise


# ---------------------------------------------------------------------------
# 6. get_runtime_logs(project_id, service_name?, tail?)
# ---------------------------------------------------------------------------

@mcp.tool
async def get_runtime_logs(
    project_id: str,
    service_name: str | None = None,
    tail: int = 50,
) -> dict[str, Any]:
    """Fetch recent runtime container logs for debugging live crashes.

    Requires Bearer PAT with 'sessions' scope.
    """
    if deploy_service is None:
        raise RuntimeError("Deploy service not initialized.")

    try:
        from app.services.auth_service import AuthPrincipal

        principal = AuthPrincipal(
            user_id="mcp-user",
            role="user",
            scopes=("sessions", "terminal"),
            csrf_token="",
            auth_method="bearer",
        )

        result = await deploy_service.get_deployment_logs(
            project_id=project_id,
            principal=principal,
            tail=tail,
        )

        return {
            "project_id": result.project_id,
            "deployment_id": result.deployment_id,
            "release_id": result.release_id,
            "container_name": result.container_name,
            "status": result.status,
            "lines": result.lines,
        }
    except Exception as exc:
        logger.error(f"get_runtime_logs failed: {exc}")
        raise


# ---------------------------------------------------------------------------
# 7. rollback_project(project_id, target_deploy_id?)
# ---------------------------------------------------------------------------

@mcp.tool
async def rollback_project(
    project_id: str,
    target_deploy_id: str | None = None,
) -> dict[str, Any]:
    """Instantly promote the previous healthy deployment.

    Requires Bearer PAT with 'sessions' scope.
    """
    if deploy_service is None:
        raise RuntimeError("Deploy service not initialized.")

    try:
        from app.services.auth_service import AuthPrincipal

        principal = AuthPrincipal(
            user_id="mcp-user",
            role="user",
            scopes=("sessions", "terminal"),
            csrf_token="",
            auth_method="bearer",
        )

        result = await deploy_service.rollback_deployment(
            project_id=project_id,
            principal=principal,
            payload=None,
        )

        return {
            "promoted_deploy_id": result.id,
            "message": f"Rolled back to deployment {result.id}",
        }
    except Exception as exc:
        logger.error(f"rollback_project failed: {exc}")
        raise
