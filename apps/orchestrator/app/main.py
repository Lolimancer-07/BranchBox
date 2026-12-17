import asyncio
import ipaddress
import json
import logging
import os
import re
import secrets
import time
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from typing import Annotated, Any, Literal

import docker
from fastapi import (
    Body,
    Depends,
    FastAPI,
    Header,
    HTTPException,
    Query,
    Request,
    Response,
    WebSocket,
    WebSocketException,
    status,
)
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse, RedirectResponse, StreamingResponse
from fastapi.security import HTTPBearer, HTTPAuthorizationCredentials
from pydantic import ValidationError
from redis.asyncio import Redis
from sqlalchemy import func, select
from starlette.middleware.trustedhost import TrustedHostMiddleware

from app.config import settings
from app.db import DatabaseManager
from app.mcp_server import mcp, reset_current_mcp_principal, set_current_mcp_principal
from app.models import User, UserApiToken, utcnow
from app.schemas import (
    AddCompareBranchRequest,
    AdminTestEmailRequest,
    AdminTestEmailResponse,
    ApiTokenCreateRequest,
    ApiTokenCreateResponse,
    ApiTokenItem,
    ApiTokenListResponse,
    AuthConfigResponse,
    AuthLoginRequest,
    AuthUserResponse,
    BranchesRequest,
    BranchesResponse,
    CompatibilityReport,
    CreateSessionRequest,
    CreateSnapshotRequest,
    CreateSnapshotResponse,
    CustomDomainCreateRequest,
    CustomDomainListResponse,
    CustomDomainResponse,
    CustomDomainVerifyResponse,
    DeleteCustomDomainResponse,
    DeleteDeploymentResponse,
    DeleteProjectResponse,
    DeleteSessionResponse,
    DeleteSnapshotResponse,
    DemoPreset,
    DeploymentDetailResponse,
    DeploymentLogsResponse,
    DeploymentMetricsResponse,
    DeploymentResponse,
    DeploymentRollbackRequest,
    DeploymentUpdateRequest,
    DeployProjectRequest,
    DiffFileContent,
    DiffResponse,
    ExtendSessionResponse,
    GitCredentialRequest,
    GitCredentialResponse,
    GitHubInspectRequest,
    GitHubInspectResponse,
    GitHubInstallUrlResponse,
    GitHubRepoListResponse,
    GitHubWebhookResponse,
    GitStatusResponse,
    HealthResponse,
    IgnoreKeysRequest,
    IgnoreKeysResponse,
    InspectRepoRequest,
    ManualDeployConfig,
    manual_config_from_overrides,
    PaginatedLogsResponse,
    PaginatedSnapshotsResponse,
    PrewarmResponse,
    ProjectCreateRequest,
    ProjectDeploymentsResponse,
    ProjectResponse,
    ProjectSecretsResponse,
    ProjectSecretsUpsertRequest,
    ProjectUpdateRequest,
    RateLimitStatus,
    RelaunchSnapshotResponse,
    ReplayRequest,
    RestartBranchResponse,
    RetrySessionRequest,
    RuntimeDeltaEvent,
    SandboxSession,
    SessionOverrides,
    SessionServicesResponse,
    SnapshotRecord,
    SubdomainCheckResponse,
    SystemHealthResponse,
    WorkspaceDiffResponse,
    WorkspaceFileContentResponse,
    WorkspaceFileCreateRequest,
    WorkspaceFileCreateResponse,
    WorkspaceFileDeleteResponse,
    WorkspaceFileRenameRequest,
    WorkspaceFileRenameResponse,
    WorkspaceFileWriteRequest,
    WorkspaceFileWriteResponse,
    WorkspaceSearchResponse,
    WorkspaceTreeResponse,
    WsTokenRequest,
    WsTokenResponse,
    sanitize_instance_for_client,
    sanitize_session_for_client,
    sanitize_snapshot_for_client,
)
from app.services.auth_service import (
    AuthPrincipal,
    AuthService,
    PAT_TOKEN_PREFIX,
    enforce_resource_owner,
    hash_api_token,
)
from app.services.builder import list_available_prewarmed_images
from app.services.compat_inspector import inspect_repository
from app.services.crypto_service import CryptoService
from app.services.deploy_service import DeployService
from app.services.detector import BranchboxConfigError
from app.services.diff_service import DiffError, get_file_diff_contents
from app.services.git_credentials import WorkspaceCredentialService
from app.services.github_auth import (
    OAUTH_STATE_COOKIE_NAME_DEV,
    GitHubAuthError,
    GitHubAuthService,
)
from app.services.github_import_service import GitHubImportService
from app.services.github_service import GitHubAPIError, GitHubValidationError, fetch_branches
from app.services.logging_utils import configure_structured_logging, request_id_var, session_id_var
from app.services.mailer import MailerService
from app.services.project_service import ProjectService
from app.services.rate_limiter import RateLimiter, extract_client_ip, rate_limit_headers
from app.services.reaper import SandboxReaper
from app.services.resource_monitor import ResourceMonitor
from app.services.sandbox_manager import SandboxManager
from app.services.security_policy import SecurityPolicyError
from app.services.session_orchestrator import (
    ACTIVE_SESSIONS_SET_KEY,
    BranchRestartConflictError,
    BranchRestartFailedError,
    GitOnlyOperationError,
    SessionOrchestrator,
)
from app.services.snapshot_service import SnapshotService
from app.services.stream_service import serve_multiplexed_stream
from app.services.terminal_service import handle_terminal_connection
from app.services.upload_service import (
    MULTIPART_OVERHEAD_BYTES,
    UploadError,
    stream_multipart_upload_to_tempfile,
)
from app.services.warm_pool import WarmPoolManager
from app.services.workspace_files_service import WorkspaceFilesService
from app.services.tenant_infra_service import TenantInfraService

configure_structured_logging(settings.log_level)
logger = logging.getLogger("branchbox.orchestrator")

SESSION_PATH_RE = re.compile(r"^/api/sessions/([^/]+)")


@asynccontextmanager
async def lifespan(app: FastAPI):
    settings.sandbox_base_dir.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(settings.sandbox_base_dir, 0o700)
    except OSError as exc:
        logger.debug("Could not chmod sandbox_base_dir: %s", exc)

    redis_client = Redis.from_url(settings.redis_url, decode_responses=True)
    docker_url = settings.docker_host.strip()
    docker_client = (
        docker.DockerClient(base_url=docker_url, max_pool_size=50)
        if docker_url
        else docker.from_env(max_pool_size=50)
    )
    sandbox_manager = SandboxManager(settings=settings, docker_client=docker_client)

    # Fail closed on startup if gVisor ('runsc') is required by policy yet missing in Docker
    await asyncio.to_thread(sandbox_manager.ensure_runtime_policy)

    orchestrator = SessionOrchestrator(
        settings=settings,
        redis_client=redis_client,
        docker_client=docker_client,
        sandbox_manager=sandbox_manager,
    )
    await orchestrator.reconcile_interrupted_sessions()
    resource_monitor = ResourceMonitor(
        settings=settings,
        docker_client=docker_client,
        orchestrator=orchestrator,
    )
    snapshot_service = SnapshotService(
        db_path=settings.snapshot_db_path,
        fallback_dir=settings.sandbox_base_dir,
        max_ttl_days=settings.snapshot_max_ttl_days,
        max_total=settings.snapshot_max_total,
        max_per_user=settings.snapshot_max_per_user,
    )
    await snapshot_service.init_db()
    await snapshot_service.purge_expired()
    rate_limiter = RateLimiter(settings=settings, redis_client=redis_client)
    auth_service = AuthService(settings=settings, redis_client=redis_client)
    crypto_service = CryptoService(
        encryption_key=settings.branchbox_encryption_key,
        fallback_secret=settings.effective_auth_secret,
        require_explicit_key=(settings.public_scheme == "https"),
    )
    crypto_service.validate_prod_configuration()
    db = DatabaseManager(settings.effective_database_url)
    await db.init_db()
    auth_service.db = db
    github_auth = GitHubAuthService(
        settings=settings,
        db=db,
        crypto=crypto_service,
        redis_client=redis_client,
    )
    github_import_service = GitHubImportService(
        settings=settings,
        db=db,
        github_auth=github_auth,
        redis_client=redis_client,
    )
    cred_service = WorkspaceCredentialService(
        settings=settings,
        db=db,
        github_auth=github_auth,
        redis_client=redis_client,
    )
    orchestrator.set_credential_service(cred_service)
    tenant_infra_service = TenantInfraService(
        settings=settings,
        db=db,
        crypto=crypto_service,
    )
    project_service = ProjectService(
        settings=settings,
        db=db,
        crypto=crypto_service,
        github_auth=github_auth,
        orchestrator=orchestrator,
        sandbox_manager=sandbox_manager,
        redis_client=redis_client,
        cred_service=cred_service,
        tenant_infra=tenant_infra_service,
    )
    workspace_files_service = WorkspaceFilesService(
        project_service=project_service,
        orchestrator=orchestrator,
        sandbox_manager=sandbox_manager,
    )
    deploy_service = DeployService(
        settings=settings,
        db=db,
        project_service=project_service,
        orchestrator=orchestrator,
        sandbox_manager=sandbox_manager,
        docker_client=docker_client,
        redis_client=redis_client,
        tenant_infra=tenant_infra_service,
    )
    project_service.set_deploy_service(deploy_service)
    reaper = SandboxReaper(
        settings=settings,
        docker_client=docker_client,
        sandbox_manager=sandbox_manager,
        session_orchestrator=orchestrator,
        project_service=project_service,
    )
    warm_pool = WarmPoolManager(settings=settings, docker_client=docker_client)
    mailer = MailerService(settings=settings)

    reaper.start()
    resource_monitor.start()
    if settings.warm_pool_enabled:
        warm_pool.start_background_prewarm(orchestrator)

    app.state.settings = settings
    app.state.redis = redis_client
    app.state.docker = docker_client
    app.state.db = db
    app.state.crypto_service = crypto_service
    app.state.github_auth = github_auth
    app.state.github_import_service = github_import_service
    app.state.cred_service = cred_service
    app.state.tenant_infra_service = tenant_infra_service
    app.state.project_service = project_service
    app.state.workspace_files_service = workspace_files_service
    app.state.deploy_service = deploy_service
    app.state.sandbox_manager = sandbox_manager
    app.state.orchestrator = orchestrator
    app.state.reaper = reaper
    app.state.resource_monitor = resource_monitor
    app.state.snapshot_service = snapshot_service
    app.state.rate_limiter = rate_limiter
    app.state.auth_service = auth_service
    app.state.warm_pool = warm_pool
    app.state.mailer = mailer

    try:
        yield
    finally:
        await warm_pool.stop()
        await resource_monitor.stop()
        await reaper.stop()
        await deploy_service.stop_background_tasks()
        await orchestrator.shutdown()
        await db.close()
        await redis_client.aclose()
        docker_client.close()


# Build the MCP ASGI app
mcp_app = mcp.http_app(path="/mcp", stateless_http=True)


def _sync_mcp_services_from_app(app_obj: FastAPI) -> None:
    from app.mcp_server import _set_services

    state = app_obj.state
    db_mgr = getattr(state, "db", None)
    cfg = getattr(state, "settings", settings)
    if getattr(state, "tenant_infra_service", None) is None and db_mgr is not None:
        state.tenant_infra_service = TenantInfraService(
            settings=cfg,
            db=db_mgr,
            crypto=state.crypto_service,
        )
        if getattr(state, "project_service", None) is not None:
            state.project_service.set_tenant_infra(state.tenant_infra_service)
    if getattr(state, "deploy_service", None) is None and db_mgr is not None:
        dep_svc = DeployService(
            settings=cfg,
            db=db_mgr,
            project_service=state.project_service,
            orchestrator=state.orchestrator,
            sandbox_manager=state.sandbox_manager,
            docker_client=state.docker,
            redis_client=getattr(state, "redis", None),
            tenant_infra=getattr(state, "tenant_infra_service", None),
        )
        state.project_service.set_deploy_service(dep_svc)
        state.deploy_service = dep_svc
    if getattr(state, "github_import_service", None) is None and db_mgr is not None:
        state.github_import_service = GitHubImportService(
            settings=cfg,
            db=db_mgr,
            github_auth=state.github_auth,
            redis_client=getattr(state, "redis", None),
        )
    _set_services(
        db=db_mgr,
        auth_service=getattr(state, "auth_service", None),
        crypto_service=getattr(state, "crypto_service", None),
        deploy_service=getattr(state, "deploy_service", None),
        project_service=getattr(state, "project_service", None),
        github_import_service=getattr(state, "github_import_service", None),
        settings=cfg,
    )


class McpAuthAndDispatchMiddleware:
    """Authenticate Bearer/PAT/admin requests to /mcp without 307 redirects."""

    def __init__(self, inner_app: Any) -> None:
        self.inner_app = inner_app

    async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        if scope.get("type") != "http":
            await self.inner_app(scope, receive, send)
            return

        path = scope.get("path") or ""
        if path != "/mcp" and not path.startswith("/mcp/"):
            await self.inner_app(scope, receive, send)
            return

        app_obj = scope.get("app") or app
        auth_svc: AuthService | None = getattr(app_obj.state, "auth_service", None)
        if auth_svc is None:
            resp = JSONResponse(status_code=503, content={"detail": "Auth service unavailable."})
            await resp(scope, receive, send)
            return

        request = Request(scope)
        try:
            principal = await auth_svc.authenticate_http(
                request,
                require_csrf=False,
                allow_cookie=False,
            )
            if not principal.has_scope("sessions"):
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    detail="Insufficient token scope for MCP access.",
                )
        except HTTPException as exc:
            resp = JSONResponse(
                status_code=exc.status_code,
                content={"detail": exc.detail},
                headers=exc.headers or None,
            )
            await resp(scope, receive, send)
            return

        _sync_mcp_services_from_app(app_obj)
        patched_scope = (
            dict(scope, path="/mcp", raw_path=b"/mcp") if path == "/mcp/" else scope
        )
        token = set_current_mcp_principal(principal)
        try:
            await mcp_app(patched_scope, receive, send)
        finally:
            reset_current_mcp_principal(token)


@asynccontextmanager
async def combined_lifespan(app: FastAPI):
    """Combine the existing FastAPI lifespan with the MCP server lifespan."""
    # First, run the existing lifespan to initialize all services
    async with lifespan(app):
        _sync_mcp_services_from_app(app)
        # Then run the MCP lifespan (initializes session manager, etc.)
        async with mcp_app.lifespan(app):
            yield


app = FastAPI(
    title="BranchBox Orchestrator",
    version="0.3.0",
    lifespan=combined_lifespan,
    docs_url="/docs" if settings.expose_openapi_docs else None,
    redoc_url="/redoc" if settings.expose_openapi_docs else None,
    openapi_url="/openapi.json" if settings.expose_openapi_docs else None,
)

app.add_middleware(McpAuthAndDispatchMiddleware)
app.add_middleware(
    CORSMiddleware,
    allow_origins=settings.parse_allowed_origins(),
    allow_credentials=True,
    allow_methods=["GET", "POST", "PUT", "PATCH", "DELETE", "OPTIONS"],
    allow_headers=[
        "Authorization",
        "Content-Type",
        "X-CSRF-Token",
        "X-BranchBox-Admin-Key",
        "X-GitHub-Token",
        "GITHUB_TOKEN",
        "X-Metrics-Token",
        "X-Request-Id",
    ],
)
app.add_middleware(TrustedHostMiddleware, allowed_hosts=settings.parse_allowed_hosts())


@app.middleware("http")
async def attach_request_context(request: Request, call_next):
    req_id = (request.headers.get("x-request-id") or "").strip()[:64] or secrets.token_hex(8)
    request.state.request_id = req_id
    req_tok = request_id_var.set(req_id)
    match = SESSION_PATH_RE.match(request.url.path)
    sess_tok = session_id_var.set(match.group(1) if match else "-")
    try:
        response = await call_next(request)
        response.headers["X-Request-Id"] = req_id
        return response
    finally:
        session_id_var.reset(sess_tok)
        request_id_var.reset(req_tok)


@app.exception_handler(Exception)
async def unhandled_exception_handler(request: Request, exc: Exception) -> JSONResponse:
    req_id = getattr(request.state, "request_id", request_id_var.get())
    logger.exception("Unhandled error handling %s %s (request_id=%s)", request.method, request.url.path, req_id)
    return JSONResponse(
        status_code=500,
        content={"detail": "Internal server error.", "request_id": req_id},
    )


def get_orchestrator(request: Request) -> SessionOrchestrator:
    return request.app.state.orchestrator


def get_snapshot_service(request: Request) -> SnapshotService:
    return request.app.state.snapshot_service


def get_rate_limiter(request: Request) -> RateLimiter:
    return request.app.state.rate_limiter


def get_auth_service(request: Request) -> AuthService:
    return request.app.state.auth_service


def get_github_auth(request: Request) -> GitHubAuthService:
    return request.app.state.github_auth


def get_github_import_service(request: Request) -> GitHubImportService:
    svc = getattr(request.app.state, "github_import_service", None)
    if svc is None:
        svc = GitHubImportService(
            settings=getattr(request.app.state, "settings", settings),
            db=request.app.state.db,
            github_auth=request.app.state.github_auth,
            redis_client=request.app.state.redis,
        )
        request.app.state.github_import_service = svc
    return svc


def get_project_service(request: Request) -> ProjectService:
    return request.app.state.project_service


def get_workspace_files_service(request: Request) -> WorkspaceFilesService:
    svc = getattr(request.app.state, "workspace_files_service", None)
    if svc is None:
        svc = WorkspaceFilesService(
            project_service=request.app.state.project_service,
            orchestrator=request.app.state.orchestrator,
            sandbox_manager=request.app.state.sandbox_manager,
        )
        request.app.state.workspace_files_service = svc
    return svc


def get_workspace_credential_service(request: Request) -> WorkspaceCredentialService:
    return request.app.state.cred_service


def get_tenant_infra_service(request: Request) -> TenantInfraService:
    svc = getattr(request.app.state, "tenant_infra_service", None)
    if svc is None:
        svc = TenantInfraService(
            settings=getattr(request.app.state, "settings", settings),
            db=request.app.state.db,
            crypto=request.app.state.crypto_service,
        )
        request.app.state.tenant_infra_service = svc
        if getattr(request.app.state, "project_service", None) is not None:
            request.app.state.project_service.set_tenant_infra(svc)
    return svc


def get_deploy_service(request: Request) -> DeployService:
    svc = getattr(request.app.state, "deploy_service", None)
    if svc is None:
        tenant_svc = get_tenant_infra_service(request)
        svc = DeployService(
            settings=getattr(request.app.state, "settings", settings),
            db=request.app.state.db,
            project_service=request.app.state.project_service,
            orchestrator=request.app.state.orchestrator,
            sandbox_manager=request.app.state.sandbox_manager,
            docker_client=request.app.state.docker,
            redis_client=getattr(request.app.state, "redis", None),
            tenant_infra=tenant_svc,
        )
        request.app.state.project_service.set_deploy_service(svc)
        request.app.state.deploy_service = svc
    return svc


def get_mailer(request: Request) -> MailerService:
    svc = getattr(request.app.state, "mailer", None)
    if svc is None:
        svc = MailerService(settings=getattr(request.app.state, "settings", settings))
        request.app.state.mailer = svc
    return svc


def _require_internal_peer(request: Request) -> None:
    """Reject requests arriving through external proxies or non-internal peer IPs."""
    for hdr in ("x-forwarded-for", "x-forwarded-host", "x-forwarded-proto", "x-real-ip", "forwarded"):
        if request.headers.get(hdr):
            raise HTTPException(
                status_code=status.HTTP_403_FORBIDDEN,
                detail="Internal credential endpoint cannot be accessed via proxy.",
            )
    peer_host = (request.client.host if request.client else "").strip()
    if peer_host == "testclient":
        return
    try:
        ip = ipaddress.ip_address(peer_host.split("%", 1)[0])
    except ValueError as exc:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Invalid internal peer address.",
        ) from exc
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    if not (ip.is_private or ip.is_loopback):
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Internal credential endpoint is restricted to isolated workspace networks.",
        )


def get_active_settings() -> Any:
    return getattr(app.state, "settings", None) or settings


async def require_auth(
    request: Request,
    auth_service: AuthService = Depends(get_auth_service),
) -> AuthPrincipal:
    return await auth_service.authenticate_http(request, require_csrf=True)


async def optional_auth(
    request: Request,
    auth_service: AuthService = Depends(get_auth_service),
) -> AuthPrincipal | None:
    try:
        return await auth_service.authenticate_http(request, require_csrf=True)
    except HTTPException as exc:
        if exc.status_code == status.HTTP_401_UNAUTHORIZED:
            return None
        raise


def _has_snapshot_access(
    record: SnapshotRecord,
    principal: AuthPrincipal | None,
    share_token: str | None,
) -> bool:
    if principal is not None and (principal.is_admin or record.owner_id == principal.user_id):
        return True
    if record.is_public and record.share_token and share_token:
        return secrets.compare_digest(share_token.strip(), record.share_token)
    return False


@app.get("/api/auth/config", response_model=AuthConfigResponse)
async def get_auth_config(
    auth_service: AuthService = Depends(get_auth_service),
) -> AuthConfigResponse:
    cfg = auth_service.settings
    return AuthConfigResponse(
        auth_required=True,
        public_access_enabled=cfg.allow_public_access,
        allow_insecure_local=(cfg.allow_insecure_local and cfg.public_scheme == "http"),
        passcode_enabled=bool(cfg.auth_access_token.strip() or cfg.admin_bypass_token.strip()),
        preview_domain=cfg.preview_domain,
        github_oauth_enabled=cfg.github_oauth_enabled,
    )


def _resolve_github_oauth_redirect_uri(github_auth: GitHubAuthService) -> str:
    """Derive explicit GitHub OAuth callback URI from configured app base URL."""
    return github_auth.settings.effective_github_oauth_redirect_uri


@app.get("/api/auth/github/login")
async def auth_github_login(
    request: Request,
    next: str | None = Query(default=None),
    github_auth: GitHubAuthService = Depends(get_github_auth),
    rate_limiter: RateLimiter = Depends(get_rate_limiter),
) -> RedirectResponse:
    await rate_limiter.check_action_rate(request, bucket="auth_github_login", limit=60, window_seconds=900)
    redirect_uri = _resolve_github_oauth_redirect_uri(github_auth)
    try:
        authorize_url, signed_cookie, _ = await github_auth.start_login(
            next_path=next,
            redirect_uri=redirect_uri,
        )
    except GitHubAuthError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.detail) from exc

    redirect_resp = RedirectResponse(url=authorize_url, status_code=status.HTTP_302_FOUND)
    github_auth.set_state_cookie(redirect_resp, signed_cookie)
    return redirect_resp


@app.get("/api/auth/github/callback")
async def auth_github_callback(
    request: Request,
    code: str | None = Query(default=None),
    state: str | None = Query(default=None),
    error: str | None = Query(default=None),
    error_description: str | None = Query(default=None),
    github_auth: GitHubAuthService = Depends(get_github_auth),
    auth_service: AuthService = Depends(get_auth_service),
    rate_limiter: RateLimiter = Depends(get_rate_limiter),
) -> RedirectResponse:
    await rate_limiter.check_action_rate(request, bucket="auth_github_callback", limit=60, window_seconds=900)
    state_cookie = request.cookies.get(github_auth.state_cookie_name) or request.cookies.get(
        OAUTH_STATE_COOKIE_NAME_DEV
    )
    redirect_uri = _resolve_github_oauth_redirect_uri(github_auth)
    try:
        user, next_path = await github_auth.complete_callback(
            code=code,
            state=state,
            error=error,
            error_description=error_description,
            state_cookie_value=state_cookie,
            redirect_uri=redirect_uri,
        )
    except GitHubAuthError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.detail) from exc

    session_token, _csrf_token, _ = auth_service.issue_session_cookie_token(
        user_id=user.id,
        role="user",
        scopes=("sessions", "terminal"),
    )
    redirect_resp = RedirectResponse(url=next_path, status_code=status.HTTP_302_FOUND)
    github_auth.clear_state_cookie(redirect_resp)
    auth_service.set_auth_cookie(redirect_resp, session_token)
    return redirect_resp


@app.get("/api/github/install-url", response_model=GitHubInstallUrlResponse)
async def get_github_install_url(
    principal: Annotated[AuthPrincipal, Depends(require_auth)],
    github_import: GitHubImportService = Depends(get_github_import_service),
) -> GitHubInstallUrlResponse:
    _ = principal
    return await github_import.get_install_url()


@app.get("/api/github/repos", response_model=GitHubRepoListResponse)
async def list_github_repos(
    request: Request,
    principal: Annotated[AuthPrincipal, Depends(require_auth)],
    q: str = Query(default="", max_length=120),
    owner: str = Query(default="", max_length=120),
    refresh: bool = Query(default=False),
    github_import: GitHubImportService = Depends(get_github_import_service),
    rate_limiter: RateLimiter = Depends(get_rate_limiter),
) -> GitHubRepoListResponse:
    await rate_limiter.check_action_rate(request, bucket="github_repos_list", limit=120, window_seconds=900)
    return await github_import.list_accessible_repos(
        user_id=principal.user_id,
        query=q,
        owner=owner,
        refresh=refresh,
    )


@app.post("/api/github/inspect", response_model=GitHubInspectResponse)
async def inspect_github_repo_tree(
    request: Request,
    payload: GitHubInspectRequest,
    principal: Annotated[AuthPrincipal, Depends(require_auth)],
    github_import: GitHubImportService = Depends(get_github_import_service),
    rate_limiter: RateLimiter = Depends(get_rate_limiter),
) -> GitHubInspectResponse:
    await rate_limiter.check_action_rate(request, bucket="github_repo_inspect", limit=120, window_seconds=900)
    return await github_import.inspect_repo(
        user_id=principal.user_id,
        full_name=payload.full_name,
        branch=payload.branch,
        root_dir=payload.root_dir,
    )


@app.post("/api/auth/login", response_model=AuthUserResponse)
async def auth_login(
    request: Request,
    response: Response,
    payload: AuthLoginRequest,
    auth_service: AuthService = Depends(get_auth_service),
    rate_limiter: RateLimiter = Depends(get_rate_limiter),
) -> AuthUserResponse:
    await rate_limiter.check_action_rate(request, bucket="auth_login", limit=30, window_seconds=900)
    client_ip = extract_client_ip(request, settings)
    uid, role, scopes = auth_service.validate_login_credentials(
        access_key=payload.access_key,
        username=payload.username,
        mode=payload.mode,
        client_host=client_ip,
    )
    token, csrf_token, _ = auth_service.issue_session_cookie_token(
        user_id=uid,
        role=role,
        scopes=scopes,
    )
    auth_service.set_auth_cookie(response, token)
    return AuthUserResponse(
        authenticated=True,
        user_id=uid,
        role=role,
        scopes=list(scopes),
        csrf_token=csrf_token,
        auth_provider=payload.mode,
    )


@app.post("/api/auth/logout")
async def auth_logout(
    response: Response,
    principal: Annotated[AuthPrincipal, Depends(require_auth)],
    auth_service: AuthService = Depends(get_auth_service),
    github_auth: GitHubAuthService = Depends(get_github_auth),
) -> dict[str, bool]:
    if principal.jti:
        await auth_service.revoke_token(principal.jti, principal.exp)
    auth_service.clear_auth_cookie(response)
    github_auth.clear_state_cookie(response)
    return {"authenticated": False}


@app.get("/api/auth/me", response_model=AuthUserResponse)
async def auth_me(
    principal: Annotated[AuthPrincipal, Depends(require_auth)],
    github_auth: GitHubAuthService = Depends(get_github_auth),
) -> AuthUserResponse:
    user_profile = await github_auth.get_user_profile(principal.user_id)
    if user_profile is not None:
        return AuthUserResponse(
            authenticated=True,
            user_id=principal.user_id,
            role=principal.role,
            scopes=list(principal.scopes),
            csrf_token=principal.csrf_token,
            username=user_profile.username,
            display_name=user_profile.display_name,
            avatar_url=user_profile.avatar_url,
            email=user_profile.email,
            auth_provider="github",
        )
    if principal.auth_method == "admin_key":
        provider = "admin_key"
    elif principal.user_id.startswith("guest:"):
        provider = "guest"
    elif principal.user_id.startswith("local:"):
        provider = "local_dev"
    else:
        provider = "passcode"
    return AuthUserResponse(
        authenticated=True,
        user_id=principal.user_id,
        role=principal.role,
        scopes=list(principal.scopes),
        csrf_token=principal.csrf_token,
        auth_provider=provider,
    )


@app.post("/api/auth/token", response_model=AuthUserResponse)
async def auth_issue_token(
    principal: Annotated[AuthPrincipal, Depends(require_auth)],
    auth_service: AuthService = Depends(get_auth_service),
) -> AuthUserResponse:
    api_token = auth_service.issue_api_token(
        user_id=principal.user_id,
        role=principal.role,
        scopes=principal.scopes,
    )
    return AuthUserResponse(
        authenticated=True,
        user_id=principal.user_id,
        role=principal.role,
        scopes=list(principal.scopes),
        csrf_token=principal.csrf_token,
        token=api_token,
    )


def _to_api_token_item(row: UserApiToken) -> ApiTokenItem:
    return ApiTokenItem(
        id=row.id,
        name=row.name,
        prefix=f"{PAT_TOKEN_PREFIX}{row.prefix}",
        created_at=row.created_at.isoformat(),
        last_used_at=row.last_used_at.isoformat() if row.last_used_at is not None else None,
        is_revoked=bool(row.is_revoked),
    )


async def _list_user_api_tokens(
    db: DatabaseManager,
    *,
    user_id: str,
    include_revoked: bool = False,
) -> ApiTokenListResponse:
    async with db.session() as db_session:
        stmt = (
            select(UserApiToken)
            .where(UserApiToken.user_id == user_id)
            .order_by(UserApiToken.created_at.desc())
        )
        if not include_revoked:
            stmt = stmt.where(UserApiToken.is_revoked.is_(False))
        rows = (await db_session.execute(stmt)).scalars().all()
    return ApiTokenListResponse(items=[_to_api_token_item(row) for row in rows])


@app.get("/api/tokens", response_model=ApiTokenListResponse)
async def list_api_tokens(
    request: Request,
    include_revoked: bool = Query(default=False),
    principal: Annotated[AuthPrincipal, Depends(require_auth)] = ...,
) -> ApiTokenListResponse:
    db: DatabaseManager = request.app.state.db
    return await _list_user_api_tokens(
        db,
        user_id=principal.user_id,
        include_revoked=include_revoked,
    )


@app.post("/api/tokens", response_model=ApiTokenCreateResponse, status_code=status.HTTP_201_CREATED)
async def create_api_token(
    request: Request,
    payload: ApiTokenCreateRequest,
    principal: Annotated[AuthPrincipal, Depends(require_auth)],
) -> ApiTokenCreateResponse:
    db: DatabaseManager = request.app.state.db
    now = utcnow()
    secret_body = secrets.token_urlsafe(32)
    raw_token = f"{PAT_TOKEN_PREFIX}{secret_body}"
    token_id = f"pat_{secrets.token_hex(8)}"

    async with db.session() as db_session:
        async with db_session.begin():
            user_row = (
                await db_session.execute(select(User).where(User.id == principal.user_id))
            ).scalar_one_or_none()
            if user_row is None:
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    detail="Personal access tokens require a signed-in GitHub account.",
                )
            active_count = (
                await db_session.execute(
                    select(func.count(UserApiToken.id)).where(
                        UserApiToken.user_id == principal.user_id,
                        UserApiToken.is_revoked.is_(False),
                    )
                )
            ).scalar_one()
            if int(active_count) >= 25:
                raise HTTPException(
                    status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                    detail="At most 25 active personal access tokens are allowed per user.",
                )
            row = UserApiToken(
                id=token_id,
                user_id=principal.user_id,
                name=payload.name,
                token_hash=hash_api_token(raw_token),
                prefix=secret_body[:8],
                created_at=now,
                last_used_at=None,
                is_revoked=False,
            )
            db_session.add(row)
        await db_session.refresh(row)

    return ApiTokenCreateResponse(token=raw_token, item=_to_api_token_item(row))


@app.delete("/api/tokens/{token_id}", response_model=ApiTokenListResponse)
async def revoke_api_token(
    token_id: str,
    request: Request,
    principal: Annotated[AuthPrincipal, Depends(require_auth)],
) -> ApiTokenListResponse:
    db: DatabaseManager = request.app.state.db
    owner_id = principal.user_id
    async with db.session() as db_session:
        async with db_session.begin():
            row = (
                await db_session.execute(select(UserApiToken).where(UserApiToken.id == token_id))
            ).scalar_one_or_none()
            if row is None:
                raise HTTPException(
                    status_code=status.HTTP_404_NOT_FOUND,
                    detail="API token not found.",
                )
            enforce_resource_owner(row.user_id, principal, resource_name="API token")
            owner_id = row.user_id
            row.is_revoked = True
    return await _list_user_api_tokens(db, user_id=owner_id, include_revoked=False)


@app.post("/api/sessions/{session_id}/ws-token", response_model=WsTokenResponse)
async def issue_ws_token(
    session_id: str,
    payload: WsTokenRequest,
    principal: Annotated[AuthPrincipal, Depends(require_auth)],
    orchestrator: SessionOrchestrator = Depends(get_orchestrator),
    auth_service: AuthService = Depends(get_auth_service),
) -> WsTokenResponse:
    session = await orchestrator.get_session(session_id)
    if session is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Session not found.")
    enforce_resource_owner(session.owner_id, principal, resource_name="Session")

    requested = tuple(dict.fromkeys(payload.scopes or ["stream"]))
    if not principal.is_admin:
        for scope in requested:
            if scope not in principal.scopes and not (scope == "stream" and "sessions" in principal.scopes):
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    detail=f"Missing '{scope}' scope.",
                )

    ws_token, exp = auth_service.issue_ws_capability_token(
        user_id=principal.user_id,
        session_id=session_id,
        role=principal.role,
        scopes=requested,
    )
    return WsTokenResponse(
        session_id=session_id,
        token=ws_token,
        scopes=list(requested),
        expires_at=exp,
    )


@app.get("/health", response_model=HealthResponse)
async def health_check(request: Request) -> HealthResponse:
    redis_status = "ok"
    docker_status = "ok"
    gvisor_available = False
    try:
        await asyncio.wait_for(request.app.state.redis.ping(), timeout=2.5)
    except Exception:
        redis_status = "error"

    try:
        await asyncio.wait_for(asyncio.to_thread(request.app.state.docker.ping), timeout=2.5)
        _, gvisor_available = await asyncio.to_thread(
            request.app.state.sandbox_manager.get_docker_runtimes
        )
    except Exception:
        docker_status = "error"

    overall = "ok" if redis_status == "ok" and docker_status == "ok" else "degraded"
    return HealthResponse(
        status=overall,
        redis=redis_status,
        docker=docker_status,
        max_concurrent_builds=settings.max_concurrent_builds,
        sandbox_ttl_minutes=settings.sandbox_ttl_minutes or settings.sandbox_idle_ttl_minutes,
        sandbox_runtime=settings.sandbox_runtime,
        require_gvisor=settings.require_gvisor,
        gvisor_available=gvisor_available,
        public_scheme=settings.public_scheme,
        base_domain=settings.base_domain,
        max_active_sessions=settings.max_active_sessions,
        rate_limit_sessions_per_hour=settings.rate_limit_sessions_per_hour,
    )


@app.get("/api/system/health", response_model=SystemHealthResponse)
async def system_health(
    request: Request,
    principal: Annotated[AuthPrincipal, Depends(require_auth)],
) -> SystemHealthResponse:
    redis_status = "ok"
    docker_status = "ok"
    runtimes: list[str] = []
    prewarmed_images: list[str] = []
    gvisor_available = False
    active_sessions = 0
    active_branch_containers = 0

    try:
        await asyncio.wait_for(request.app.state.redis.ping(), timeout=2.5)
        active_sessions = int(
            await asyncio.wait_for(
                request.app.state.redis.scard(ACTIVE_SESSIONS_SET_KEY),
                timeout=2.5,
            )
        )
        if active_sessions == 0 and not await request.app.state.redis.exists("branchbox:session_index_migrated"):
            # One-time upgrade path for sessions written before the active-session set existed.
            async for key in request.app.state.redis.scan_iter(match="branchbox:session:*"):
                raw = await request.app.state.redis.get(key)
                if not raw:
                    continue
                try:
                    parsed = json.loads(raw)
                    if parsed.get("status") != "stopped":
                        active_sessions += 1
                        sid = str(parsed.get("session_id") or key.removeprefix("branchbox:session:"))
                        await request.app.state.redis.sadd(ACTIVE_SESSIONS_SET_KEY, sid)
                except ValueError as exc:
                    logger.debug("Skipping malformed session during health scan (%s): %s", key, exc)
            await request.app.state.redis.set("branchbox:session_index_migrated", "1")
    except Exception:
        redis_status = "error"

    try:
        await asyncio.wait_for(asyncio.to_thread(request.app.state.docker.ping), timeout=2.5)
        cache = getattr(request.app.state, "health_cache", None)
        if cache is None:
            cache = {}
            request.app.state.health_cache = cache
        cache_key = f"docker:{'admin' if principal.is_admin else 'user'}"
        cached = cache.get(cache_key)
        now_mono = time.monotonic()
        if cached is not None and now_mono - cached[0] < settings.health_cache_ttl_seconds:
            runtimes, gvisor_available, prewarmed_images, active_branch_containers = cached[1]
        else:
            runtimes, gvisor_available = await asyncio.to_thread(
                request.app.state.sandbox_manager.get_docker_runtimes
            )
            if principal.is_admin:
                prewarmed_images = await asyncio.to_thread(
                    list_available_prewarmed_images,
                    request.app.state.docker,
                )
            else:
                runtimes = ["runsc"] if gvisor_available else []
            containers = await asyncio.to_thread(
                request.app.state.docker.containers.list,
                filters={"label": ["branchbox.managed=true", "branchbox.role=app"]},
            )
            active_branch_containers = len(containers)
            cache[cache_key] = (
                now_mono,
                (runtimes, gvisor_available, prewarmed_images, active_branch_containers),
            )
    except Exception:
        docker_status = "error"

    disk_metrics = await asyncio.to_thread(request.app.state.reaper.get_disk_metrics)
    policy_ok = (not settings.require_gvisor) or gvisor_available
    overall: Literal["ok", "degraded"] = (
        "ok" if redis_status == "ok" and docker_status == "ok" and policy_ok else "degraded"
    )

    return SystemHealthResponse(
        status=overall,
        redis=redis_status,
        docker=docker_status,
        sandbox_runtime=settings.sandbox_runtime,
        require_gvisor=settings.require_gvisor,
        gvisor_available=gvisor_available,
        docker_runtimes=runtimes,
        prewarmed_images=prewarmed_images,
        public_scheme=settings.public_scheme,
        base_domain=settings.base_domain,
        active_sessions=active_sessions,
        max_active_sessions=settings.max_active_sessions,
        rate_limit_sessions_per_hour=settings.rate_limit_sessions_per_hour,
        active_branch_containers=active_branch_containers,
        disk_path=str(disk_metrics["disk_path"]),
        disk_total_gb=float(disk_metrics["disk_total_gb"]),
        disk_used_gb=float(disk_metrics["disk_used_gb"]),
        disk_free_gb=float(disk_metrics["disk_free_gb"]),
        disk_used_percent=float(disk_metrics["disk_used_percent"]),
        disk_gc_threshold_percent=int(disk_metrics["disk_gc_threshold_percent"]),
        last_gc_at=disk_metrics["last_gc_at"],
        last_gc_summary=disk_metrics["last_gc_summary"],
        idle_ttl_minutes=settings.sandbox_idle_ttl_minutes,
        max_lifetime_minutes=settings.sandbox_max_lifetime_minutes,
    )


@app.get("/api/system/metrics")
async def system_metrics(
    request: Request,
    orchestrator: SessionOrchestrator = Depends(get_orchestrator),
    rate_limiter: RateLimiter = Depends(get_rate_limiter),
    x_metrics_token: Annotated[str | None, Header(alias="X-Metrics-Token")] = None,
    auth_service: AuthService = Depends(get_auth_service),
) -> dict[str, object]:
    expected_metrics = settings.metrics_token.strip()
    authorized = bool(expected_metrics and x_metrics_token and secrets.compare_digest(x_metrics_token, expected_metrics))
    if not authorized:
        principal = await auth_service.authenticate_http(request, require_csrf=False)
        if not principal.is_admin:
            raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Metrics access restricted to admins.")

    disk_metrics = await asyncio.to_thread(request.app.state.reaper.get_disk_metrics)
    active_instances = await rate_limiter.count_active_instances()
    detail = orchestrator.metrics_detail()
    return {
        "timestamp": datetime.now(UTC).isoformat(),
        "counters": detail["counters"],
        "histograms": detail["histograms"],
        "build_queue": detail["build_queue"],
        "cache": detail["cache"],
        "active_instances": active_instances,
        "max_active_instances": settings.max_active_sessions,
        "disk_free_gb": float(disk_metrics["disk_free_gb"]),
        "disk_used_percent": float(disk_metrics["disk_used_percent"]),
    }


@app.post("/api/system/prewarm", response_model=PrewarmResponse)
async def prewarm_system_cache(
    request: Request,
    principal: Annotated[AuthPrincipal, Depends(require_auth)],
    orchestrator: SessionOrchestrator = Depends(get_orchestrator),
) -> PrewarmResponse:
    if not principal.is_admin:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="System prewarm is restricted to admins.",
        )
    warm_pool: WarmPoolManager = request.app.state.warm_pool
    return await warm_pool.run_prewarm(orchestrator=orchestrator)


@app.post("/api/admin/test-email", response_model=AdminTestEmailResponse)
async def send_admin_test_email(
    request: Request,
    principal: Annotated[AuthPrincipal, Depends(require_auth)],
    payload: AdminTestEmailRequest | None = Body(default=None),
    mailer: MailerService = Depends(get_mailer),
) -> AdminTestEmailResponse:
    if not principal.is_admin:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Admin email test is restricted to admins.",
        )
    active_settings = getattr(request.app.state, "settings", settings)
    body = payload or AdminTestEmailRequest()
    recipient = (body.to or active_settings.admin_email or "").strip()
    subject = (body.subject or "").strip() or f"BranchBox SMTP Verification ({active_settings.base_domain})"
    text_body = (body.message or "").strip() or (
        f"BranchBox SMTP test message sent by {principal.user_id}.\n"
        f"Host: {active_settings.base_domain}\n"
        f"Reply-To: {active_settings.support_email}\n"
    )
    try:
        result = await mailer.send_user_email(
            to_email=recipient,
            subject=subject,
            text_body=text_body,
        )
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc

    if result.error:
        raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail=result.error)

    return AdminTestEmailResponse(
        ok=result.ok,
        sent=result.sent,
        skipped=result.skipped,
        to=result.to,
        from_email=result.from_email,
        reply_to=result.reply_to,
        detail=result.detail,
    )


@app.post("/api/repos/branches", response_model=BranchesResponse)
async def list_repo_branches(
    request: Request,
    payload: BranchesRequest,
    principal: Annotated[AuthPrincipal, Depends(require_auth)],
    rate_limiter: RateLimiter = Depends(get_rate_limiter),
    github_token_header: Annotated[str | None, Header(alias="GITHUB_TOKEN")] = None,
    x_github_token: Annotated[str | None, Header(alias="X-GitHub-Token")] = None,
    x_git_token: Annotated[str | None, Header(alias="X-Git-Token")] = None,
) -> BranchesResponse:
    del principal
    await rate_limiter.check_action_rate(request, bucket="repo_branches", limit=60, window_seconds=3600)
    provided_token = x_git_token or x_github_token or github_token_header
    active_settings = get_active_settings()
    if provided_token and not active_settings.private_repos_enabled:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="Private repository tokens are disabled on this server (PRIVATE_REPOS_ENABLED=false).",
        )
    token = provided_token or active_settings.github_token
    try:
        return await fetch_branches(
            payload.repo_url,
            token=token,
            max_repo_size_mb=active_settings.max_repo_size_mb,
            redis_client=request.app.state.redis,
        )
    except (GitHubValidationError, SecurityPolicyError) as exc:
        raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc
    except GitHubAPIError as exc:
        raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc


@app.post("/api/repos/inspect", response_model=CompatibilityReport)
async def inspect_repo_compatibility(
    request: Request,
    payload: InspectRepoRequest,
    principal: Annotated[AuthPrincipal, Depends(require_auth)],
    rate_limiter: RateLimiter = Depends(get_rate_limiter),
    github_token_header: Annotated[str | None, Header(alias="GITHUB_TOKEN")] = None,
    x_github_token: Annotated[str | None, Header(alias="X-GitHub-Token")] = None,
    x_git_token: Annotated[str | None, Header(alias="X-Git-Token")] = None,
) -> CompatibilityReport:
    del principal
    await rate_limiter.check_action_rate(request, bucket="repo_inspect", limit=60, window_seconds=3600)
    active_settings = get_active_settings()
    if payload.overrides is not None and not active_settings.session_overrides_enabled:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="Session overrides are disabled on this server (SESSION_OVERRIDES_ENABLED=false).",
        )
    provided_token = x_git_token or x_github_token or github_token_header
    if provided_token and not active_settings.private_repos_enabled:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="Private repository tokens are disabled on this server (PRIVATE_REPOS_ENABLED=false).",
        )
    token = provided_token or active_settings.github_token
    try:
        return await inspect_repository(
            payload.repo_url,
            settings=active_settings,
            branch=payload.branch,
            overrides=payload.overrides,
            token=token,
            redis_client=request.app.state.redis,
        )
    except (GitHubValidationError, SecurityPolicyError, BranchboxConfigError) as exc:
        raise HTTPException(status_code=getattr(exc, "status_code", 422), detail=str(exc)) from exc
    except GitHubAPIError as exc:
        raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc


@app.get("/api/demos", response_model=list[DemoPreset])
async def list_demo_presets(
    principal: Annotated[AuthPrincipal, Depends(require_auth)],
) -> list[DemoPreset]:
    del principal
    return [DemoPreset.model_validate(item) for item in settings.parse_demo_presets()]


@app.get("/api/rate-limit", response_model=RateLimitStatus)
async def get_rate_limit_status(
    request: Request,
    principal: Annotated[AuthPrincipal, Depends(require_auth)],
    rate_limiter: RateLimiter = Depends(get_rate_limiter),
) -> RateLimitStatus:
    del principal
    return await rate_limiter.get_status(request)


@app.post("/api/sessions", response_model=SandboxSession, status_code=status.HTTP_201_CREATED)
async def create_session(
    request: Request,
    response: Response,
    payload: CreateSessionRequest,
    principal: Annotated[AuthPrincipal, Depends(require_auth)],
    orchestrator: SessionOrchestrator = Depends(get_orchestrator),
    rate_limiter: RateLimiter = Depends(get_rate_limiter),
    github_token_header: Annotated[str | None, Header(alias="GITHUB_TOKEN")] = None,
    x_github_token: Annotated[str | None, Header(alias="X-GitHub-Token")] = None,
    x_git_token: Annotated[str | None, Header(alias="X-Git-Token")] = None,
) -> SandboxSession:
    rl_status = await rate_limiter.check_and_consume(
        request,
        requested_instances=len(payload.branches),
        check_capacity=True,
    )
    for k, v in rate_limit_headers(rl_status).items():
        response.headers[k] = v

    active_settings = get_active_settings()
    if payload.overrides is not None and not active_settings.session_overrides_enabled:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="Session overrides are disabled on this server (SESSION_OVERRIDES_ENABLED=false).",
        )
    provided_token = x_git_token or x_github_token or github_token_header
    if provided_token and not active_settings.private_repos_enabled:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="Private repository tokens are disabled on this server (PRIVATE_REPOS_ENABLED=false).",
        )
    token = provided_token or active_settings.github_token
    try:
        session = await orchestrator.create_session(
            payload.repo_url,
            payload.branches,
            token=token,
            owner_id=principal.user_id,
            overrides=payload.overrides,
            manual_config=payload.manual_config,
        )
        return sanitize_session_for_client(session, include_internals=principal.is_admin)
    except (GitHubValidationError, SecurityPolicyError, BranchboxConfigError) as exc:
        raise HTTPException(status_code=getattr(exc, "status_code", 422), detail=str(exc)) from exc
    except GitHubAPIError as exc:
        raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc


def _normalize_raw_upload_manual(raw_overrides: dict[str, Any]) -> tuple[SessionOverrides, ManualDeployConfig]:
    """Normalize upload `overrides_json` (supports both SessionOverrides and ManualDeployConfig keys)."""
    alias_to_ov: dict[str, str] = {
        "root_directory": "root_subdir",
        "install_command": "install_cmd",
        "build_command": "build_cmd",
        "start_command": "start_cmd",
        "output_directory": "output_dir",
        "app_port": "port",
        "env_vars": "env_overrides",
    }
    ov_input = dict(raw_overrides)
    for src_key, dst_key in alias_to_ov.items():
        if src_key in ov_input and dst_key not in ov_input:
            ov_input[dst_key] = ov_input.pop(src_key)
    for drop_key in ("branch", "hosting_mode", "idle_sleep_minutes", "auto_deploy_on_push"):
        ov_input.pop(drop_key, None)
    overrides = SessionOverrides.model_validate(ov_input)
    manual_cfg = manual_config_from_overrides(overrides, branch="local", source_mode="workspace")
    synced_overrides = manual_cfg.to_session_overrides(overrides)
    return synced_overrides, manual_cfg


def _parse_upload_overrides_json(
    raw_overrides_json: str | None,
    active_settings: Any,
    *,
    require_manual: bool = False,
) -> tuple[SessionOverrides | None, ManualDeployConfig | None]:
    if not raw_overrides_json:
        if require_manual:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail="Manual configuration (overrides_json with runtime and start_command / output_directory) is required.",
            )
        return None, None
    if not active_settings.session_overrides_enabled:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="Session overrides are disabled on this server (SESSION_OVERRIDES_ENABLED=false).",
        )
    try:
        raw_overrides = json.loads(raw_overrides_json)
    except json.JSONDecodeError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=f"Invalid overrides_json JSON: {exc.msg}",
        ) from exc
    if not isinstance(raw_overrides, dict):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="Invalid overrides_json payload: expected a JSON object.",
        )
    try:
        return _normalize_raw_upload_manual(raw_overrides)
    except (ValidationError, ValueError) as exc:
        msg = exc.errors()[0].get("msg", str(exc)) if isinstance(exc, ValidationError) else str(exc)
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=f"Invalid overrides_json configuration: {msg}",
        ) from exc


async def _intake_upload_archive(
    request: Request,
    response: Response,
    *,
    rate_limiter: RateLimiter,
    active_settings: Any,
):
    if not active_settings.upload_enabled:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="Local folder/archive uploads are disabled on this server (UPLOAD_ENABLED=false).",
        )

    content_length = request.headers.get("content-length")
    if content_length:
        try:
            declared_len = int(content_length.strip())
        except ValueError:
            declared_len = -1
        if declared_len > active_settings.max_upload_compressed_bytes + MULTIPART_OVERHEAD_BYTES:
            raise HTTPException(
                status_code=status.HTTP_413_REQUEST_ENTITY_TOO_LARGE,
                detail=(
                    f"Uploaded archive exceeds {active_settings.max_upload_compressed_bytes} byte "
                    "compressed limit."
                ),
            )

    rl_status = await rate_limiter.check_and_consume(
        request,
        requested_instances=1,
        check_capacity=True,
    )
    for k, v in rate_limit_headers(rl_status).items():
        response.headers[k] = v

    staging_dir = active_settings.sandbox_base_dir / ".uploads"
    try:
        return await stream_multipart_upload_to_tempfile(
            content_type=request.headers.get("content-type"),
            content_length=content_length,
            body_stream=request.stream,
            staging_dir=staging_dir,
            max_compressed_bytes=active_settings.max_upload_compressed_bytes,
        )
    except UploadError as exc:
        raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc


@app.post("/api/sessions/upload", response_model=SandboxSession, status_code=status.HTTP_201_CREATED)
async def create_upload_session(
    request: Request,
    response: Response,
    principal: Annotated[AuthPrincipal, Depends(require_auth)],
    orchestrator: SessionOrchestrator = Depends(get_orchestrator),
    rate_limiter: RateLimiter = Depends(get_rate_limiter),
) -> SandboxSession:
    active_settings = get_active_settings()
    upload_res = await _intake_upload_archive(
        request,
        response,
        rate_limiter=rate_limiter,
        active_settings=active_settings,
    )
    try:
        parsed_overrides, parsed_manual_cfg = _parse_upload_overrides_json(
            upload_res.overrides_json,
            active_settings,
            require_manual=True,
        )
        raw_project_name = upload_res.project_name or upload_res.filename
        session = await orchestrator.create_upload_session(
            staged_zip_path=upload_res.zip_path,
            raw_project_name=raw_project_name,
            compressed_size_bytes=upload_res.compressed_bytes,
            owner_id=principal.user_id,
            overrides=parsed_overrides,
            manual_config=parsed_manual_cfg,
        )
        return sanitize_session_for_client(session, include_internals=principal.is_admin)
    except UploadError as exc:
        raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc
    except (SecurityPolicyError, BranchboxConfigError) as exc:
        raise HTTPException(status_code=getattr(exc, "status_code", 422), detail=str(exc)) from exc
    finally:
        upload_res.zip_path.unlink(missing_ok=True)


@app.post("/api/projects", response_model=ProjectResponse, status_code=status.HTTP_201_CREATED)
async def create_project(
    request: Request,
    response: Response,
    principal: Annotated[AuthPrincipal, Depends(require_auth)],
    project_service: ProjectService = Depends(get_project_service),
    deploy_service: DeployService = Depends(get_deploy_service),
    rate_limiter: RateLimiter = Depends(get_rate_limiter),
    github_token_header: Annotated[str | None, Header(alias="GITHUB_TOKEN")] = None,
    x_github_token: Annotated[str | None, Header(alias="X-GitHub-Token")] = None,
    x_git_token: Annotated[str | None, Header(alias="X-Git-Token")] = None,
) -> ProjectResponse:
    active_settings = get_active_settings()
    content_type = (request.headers.get("content-type") or "").lower()
    if "multipart/form-data" in content_type:
        upload_res = await _intake_upload_archive(
            request,
            response,
            rate_limiter=rate_limiter,
            active_settings=active_settings,
        )
        try:
            parsed_overrides, _parsed_manual_cfg = _parse_upload_overrides_json(
                upload_res.overrides_json,
                active_settings,
                require_manual=False,
            )
            raw_project_name = upload_res.project_name or upload_res.filename
            return await project_service.create_upload_project(
                principal=principal,
                staged_zip_path=upload_res.zip_path,
                raw_project_name=raw_project_name,
                compressed_size_bytes=upload_res.compressed_bytes,
                overrides=parsed_overrides,
            )
        except UploadError as exc:
            raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc
        except (SecurityPolicyError, BranchboxConfigError) as exc:
            raise HTTPException(status_code=getattr(exc, "status_code", 422), detail=str(exc)) from exc
        finally:
            upload_res.zip_path.unlink(missing_ok=True)

    await rate_limiter.check_action_rate(request, bucket="projects_create", limit=30, window_seconds=3600)
    try:
        raw_body = await request.json()
    except Exception as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="Invalid JSON request body.") from exc
    try:
        payload = ProjectCreateRequest.model_validate(raw_body)
    except ValidationError as exc:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=exc.errors()) from exc

    if payload.overrides is not None and not active_settings.session_overrides_enabled:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="Session overrides are disabled on this server (SESSION_OVERRIDES_ENABLED=false).",
        )
    provided_token = x_git_token or x_github_token or github_token_header
    if provided_token and not active_settings.private_repos_enabled:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="Private repository tokens are disabled on this server (PRIVATE_REPOS_ENABLED=false).",
        )
    try:
        proj_resp = await project_service.create_git_project(
            principal=principal,
            payload=payload,
            override_github_token=provided_token,
        )
    except (GitHubValidationError, SecurityPolicyError, BranchboxConfigError) as exc:
        raise HTTPException(status_code=getattr(exc, "status_code", 422), detail=str(exc)) from exc
    except GitHubAPIError as exc:
        raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc

    if payload.deploy_immediately:
        dep_resp = await deploy_service.deploy_project(
            project_id=proj_resp.id,
            principal=principal,
            payload=DeployProjectRequest(
                branch=proj_resp.default_branch,
                async_mode=False,
            ),
        )
        return proj_resp.model_copy(update={"latest_deployment": dep_resp})
    return proj_resp


@app.get("/api/projects", response_model=list[ProjectResponse])
async def list_projects(
    principal: Annotated[AuthPrincipal, Depends(require_auth)],
    project_service: ProjectService = Depends(get_project_service),
) -> list[ProjectResponse]:
    return await project_service.list_projects(principal=principal)


@app.get("/api/projects/{project_id}", response_model=ProjectResponse)
async def get_project(
    project_id: str,
    principal: Annotated[AuthPrincipal, Depends(require_auth)],
    auto_wake: bool = Query(default=False),
    project_service: ProjectService = Depends(get_project_service),
) -> ProjectResponse:
    return await project_service.get_project(
        project_id=project_id,
        principal=principal,
        auto_wake=auto_wake,
    )


@app.patch("/api/projects/{project_id}", response_model=ProjectResponse)
async def update_project(
    project_id: str,
    payload: ProjectUpdateRequest,
    principal: Annotated[AuthPrincipal, Depends(require_auth)],
    project_service: ProjectService = Depends(get_project_service),
) -> ProjectResponse:
    try:
        return await project_service.update_project(
            project_id=project_id,
            principal=principal,
            payload=payload,
        )
    except GitHubValidationError as exc:
        raise HTTPException(status_code=getattr(exc, "status_code", 422), detail=str(exc)) from exc


@app.delete("/api/projects/{project_id}", response_model=DeleteProjectResponse)
async def delete_project(
    project_id: str,
    principal: Annotated[AuthPrincipal, Depends(require_auth)],
    project_service: ProjectService = Depends(get_project_service),
) -> DeleteProjectResponse:
    return await project_service.delete_project(project_id=project_id, principal=principal)


@app.post("/api/projects/{project_id}/wake", response_model=ProjectResponse)
async def wake_project(
    project_id: str,
    principal: Annotated[AuthPrincipal, Depends(require_auth)],
    project_service: ProjectService = Depends(get_project_service),
    github_token_header: Annotated[str | None, Header(alias="GITHUB_TOKEN")] = None,
    x_github_token: Annotated[str | None, Header(alias="X-GitHub-Token")] = None,
    x_git_token: Annotated[str | None, Header(alias="X-Git-Token")] = None,
) -> ProjectResponse:
    provided_token = x_git_token or x_github_token or github_token_header
    try:
        return await project_service.wake_project(
            project_id=project_id,
            principal=principal,
            override_github_token=provided_token,
        )
    except (GitHubValidationError, SecurityPolicyError, BranchboxConfigError) as exc:
        raise HTTPException(status_code=getattr(exc, "status_code", 422), detail=str(exc)) from exc
    except GitHubAPIError as exc:
        raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc


@app.post("/api/projects/{project_id}/sleep", response_model=ProjectResponse)
async def sleep_project(
    project_id: str,
    principal: Annotated[AuthPrincipal, Depends(require_auth)],
    project_service: ProjectService = Depends(get_project_service),
) -> ProjectResponse:
    return await project_service.sleep_project(
        project_id=project_id,
        principal=principal,
        reason="Workspace put to sleep by user (/workspace files and terminal history preserved).",
    )


@app.get("/api/projects/{project_id}/secrets", response_model=ProjectSecretsResponse)
async def list_project_secrets(
    project_id: str,
    principal: Annotated[AuthPrincipal, Depends(require_auth)],
    project_service: ProjectService = Depends(get_project_service),
) -> ProjectSecretsResponse:
    return await project_service.list_secrets(project_id=project_id, principal=principal)


@app.put("/api/projects/{project_id}/secrets", response_model=ProjectSecretsResponse)
async def upsert_project_secrets(
    project_id: str,
    payload: ProjectSecretsUpsertRequest,
    principal: Annotated[AuthPrincipal, Depends(require_auth)],
    project_service: ProjectService = Depends(get_project_service),
) -> ProjectSecretsResponse:
    return await project_service.upsert_secrets(
        project_id=project_id,
        principal=principal,
        secrets_map=payload.secrets,
    )


@app.delete("/api/projects/{project_id}/secrets/{secret_key}", response_model=ProjectSecretsResponse)
async def delete_project_secret(
    project_id: str,
    secret_key: str,
    principal: Annotated[AuthPrincipal, Depends(require_auth)],
    project_service: ProjectService = Depends(get_project_service),
) -> ProjectSecretsResponse:
    return await project_service.delete_secret(
        project_id=project_id,
        principal=principal,
        secret_key=secret_key,
    )


@app.delete("/api/projects/{project_id}/secrets", response_model=ProjectSecretsResponse)
async def delete_project_secret_query(
    project_id: str,
    principal: Annotated[AuthPrincipal, Depends(require_auth)],
    key: str = Query(..., min_length=1, max_length=128),
    project_service: ProjectService = Depends(get_project_service),
) -> ProjectSecretsResponse:
    return await project_service.delete_secret(
        project_id=project_id,
        principal=principal,
        secret_key=key,
    )


@app.get("/api/projects/{project_id}/git-status", response_model=GitStatusResponse)
async def get_project_git_status(
    project_id: str,
    principal: Annotated[AuthPrincipal, Depends(require_auth)],
    project_service: ProjectService = Depends(get_project_service),
) -> GitStatusResponse:
    return await project_service.get_git_status(
        project_id=project_id,
        principal=principal,
    )


@app.get("/api/projects/{project_id}/files/tree", response_model=WorkspaceTreeResponse)
async def get_project_files_tree(
    project_id: str,
    principal: Annotated[AuthPrincipal, Depends(require_auth)],
    path: str = Query(default=""),
    depth: int = Query(default=2, ge=1, le=5),
    files_service: WorkspaceFilesService = Depends(get_workspace_files_service),
) -> WorkspaceTreeResponse:
    return await files_service.list_tree(
        project_id=project_id,
        principal=principal,
        path=path,
        depth=depth,
    )


@app.get("/api/projects/{project_id}/files/content", response_model=WorkspaceFileContentResponse)
async def get_project_file_content(
    project_id: str,
    principal: Annotated[AuthPrincipal, Depends(require_auth)],
    path: str = Query(..., min_length=1, max_length=1024),
    files_service: WorkspaceFilesService = Depends(get_workspace_files_service),
) -> WorkspaceFileContentResponse:
    return await files_service.read_file(
        project_id=project_id,
        principal=principal,
        path=path,
    )


@app.put("/api/projects/{project_id}/files/content", response_model=WorkspaceFileWriteResponse)
async def put_project_file_content(
    project_id: str,
    payload: WorkspaceFileWriteRequest,
    principal: Annotated[AuthPrincipal, Depends(require_auth)],
    files_service: WorkspaceFilesService = Depends(get_workspace_files_service),
) -> WorkspaceFileWriteResponse:
    return await files_service.write_file(
        project_id=project_id,
        principal=principal,
        path=payload.path,
        content=payload.content,
        expected_mtime_ms=payload.expected_mtime_ms,
    )


@app.post("/api/projects/{project_id}/files/create", response_model=WorkspaceFileCreateResponse, status_code=status.HTTP_201_CREATED)
async def post_project_file_create(
    project_id: str,
    payload: WorkspaceFileCreateRequest,
    principal: Annotated[AuthPrincipal, Depends(require_auth)],
    files_service: WorkspaceFilesService = Depends(get_workspace_files_service),
) -> WorkspaceFileCreateResponse:
    return await files_service.create_entry(
        project_id=project_id,
        principal=principal,
        path=payload.path,
        entry_type=payload.type,
        content=payload.content,
        overwrite=payload.overwrite,
    )


@app.post("/api/projects/{project_id}/files/rename", response_model=WorkspaceFileRenameResponse)
async def post_project_file_rename(
    project_id: str,
    payload: WorkspaceFileRenameRequest,
    principal: Annotated[AuthPrincipal, Depends(require_auth)],
    files_service: WorkspaceFilesService = Depends(get_workspace_files_service),
) -> WorkspaceFileRenameResponse:
    return await files_service.rename_entry(
        project_id=project_id,
        principal=principal,
        old_path=payload.old_path,
        new_path=payload.new_path,
    )


@app.delete("/api/projects/{project_id}/files", response_model=WorkspaceFileDeleteResponse)
async def delete_project_file(
    project_id: str,
    principal: Annotated[AuthPrincipal, Depends(require_auth)],
    path: str = Query(..., min_length=1, max_length=1024),
    files_service: WorkspaceFilesService = Depends(get_workspace_files_service),
) -> WorkspaceFileDeleteResponse:
    return await files_service.delete_entry(
        project_id=project_id,
        principal=principal,
        path=path,
    )


@app.get("/api/projects/{project_id}/files/search", response_model=WorkspaceSearchResponse)
async def search_project_files(
    project_id: str,
    principal: Annotated[AuthPrincipal, Depends(require_auth)],
    q: str = Query(..., min_length=1, max_length=256),
    max_results: int = Query(default=100, ge=1, le=200),
    files_service: WorkspaceFilesService = Depends(get_workspace_files_service),
) -> WorkspaceSearchResponse:
    return await files_service.search_files(
        project_id=project_id,
        principal=principal,
        query=q,
        max_results=max_results,
    )


@app.get("/api/projects/{project_id}/files/diff", response_model=WorkspaceDiffResponse)
async def get_project_file_diff(
    project_id: str,
    principal: Annotated[AuthPrincipal, Depends(require_auth)],
    path: str | None = Query(default=None, max_length=1024),
    files_service: WorkspaceFilesService = Depends(get_workspace_files_service),
) -> WorkspaceDiffResponse:
    return await files_service.git_diff(
        project_id=project_id,
        principal=principal,
        path=path,
    )


@app.post(
    "/api/projects/{project_id}/deploy",
    response_model=DeploymentResponse,
    status_code=status.HTTP_201_CREATED,
)
async def deploy_project(
    project_id: str,
    request: Request,
    principal: Annotated[AuthPrincipal, Depends(require_auth)],
    async_query: bool = Query(default=False, alias="async"),
    payload: DeployProjectRequest | None = Body(default=None),
    deploy_service: DeployService = Depends(get_deploy_service),
    rate_limiter: RateLimiter = Depends(get_rate_limiter),
) -> DeploymentResponse:
    await rate_limiter.check_action_rate(request, bucket="projects_deploy", limit=30, window_seconds=3600)
    eff_payload = payload or DeployProjectRequest()
    if async_query and not eff_payload.async_mode:
        eff_payload = eff_payload.model_copy(update={"async_mode": True})
    try:
        return await deploy_service.deploy_project(
            project_id=project_id,
            principal=principal,
            payload=eff_payload,
        )
    except (GitHubValidationError, SecurityPolicyError, BranchboxConfigError) as exc:
        raise HTTPException(status_code=getattr(exc, "status_code", 422), detail=str(exc)) from exc
    except GitHubAPIError as exc:
        raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc


@app.get("/api/deployments/check-subdomain", response_model=SubdomainCheckResponse)
async def check_deployment_subdomain(
    subdomain: str = Query(..., min_length=1, max_length=63),
    project_id: str | None = Query(default=None),
    principal: Annotated[AuthPrincipal, Depends(require_auth)] = ...,
    deploy_service: DeployService = Depends(get_deploy_service),
) -> SubdomainCheckResponse:
    _ = principal
    return await deploy_service.check_subdomain_availability(
        subdomain=subdomain,
        project_id=project_id,
    )


@app.get("/api/deployments/{deploy_id}", response_model=DeploymentDetailResponse)
async def get_deployment_by_id(
    deploy_id: str,
    principal: Annotated[AuthPrincipal, Depends(require_auth)],
    deploy_service: DeployService = Depends(get_deploy_service),
) -> DeploymentDetailResponse:
    return await deploy_service.get_deployment_detail(
        deploy_id=deploy_id,
        principal=principal,
    )


@app.post("/api/deployments/{deploy_id}/promote", response_model=DeploymentResponse)
async def promote_deployment_release(
    deploy_id: str,
    principal: Annotated[AuthPrincipal, Depends(require_auth)],
    deploy_service: DeployService = Depends(get_deploy_service),
) -> DeploymentResponse:
    return await deploy_service.promote_deployment(
        deploy_id=deploy_id,
        principal=principal,
    )


@app.post("/api/webhooks/github", response_model=GitHubWebhookResponse)
async def github_webhook_handler(
    request: Request,
    x_hub_signature_256: str | None = Header(default=None),
    x_github_event: str = Header(default="push"),
    deploy_service: DeployService = Depends(get_deploy_service),
) -> GitHubWebhookResponse:
    raw_body = await request.body()
    return await deploy_service.handle_github_webhook(
        raw_body=raw_body,
        signature_256=x_hub_signature_256,
        github_event=x_github_event,
    )


@app.get("/api/projects/{project_id}/deployments", response_model=ProjectDeploymentsResponse)
async def get_project_deployments(
    project_id: str,
    principal: Annotated[AuthPrincipal, Depends(require_auth)],
    deploy_service: DeployService = Depends(get_deploy_service),
) -> ProjectDeploymentsResponse:
    return await deploy_service.get_project_deployments(
        project_id=project_id,
        principal=principal,
    )


@app.post("/api/projects/{project_id}/deployments/rollback", response_model=DeploymentResponse)
async def rollback_project_deployment(
    project_id: str,
    principal: Annotated[AuthPrincipal, Depends(require_auth)],
    payload: DeploymentRollbackRequest | None = Body(default=None),
    deploy_service: DeployService = Depends(get_deploy_service),
) -> DeploymentResponse:
    return await deploy_service.rollback_deployment(
        project_id=project_id,
        principal=principal,
        payload=payload,
    )


@app.post("/api/projects/{project_id}/deployments/stop", response_model=DeploymentResponse)
async def stop_project_deployment(
    project_id: str,
    principal: Annotated[AuthPrincipal, Depends(require_auth)],
    deploy_service: DeployService = Depends(get_deploy_service),
) -> DeploymentResponse:
    return await deploy_service.stop_deployment(
        project_id=project_id,
        principal=principal,
    )


@app.post("/api/projects/{project_id}/deployments/restart", response_model=DeploymentResponse)
async def restart_project_deployment(
    project_id: str,
    principal: Annotated[AuthPrincipal, Depends(require_auth)],
    deploy_service: DeployService = Depends(get_deploy_service),
) -> DeploymentResponse:
    return await deploy_service.restart_deployment(
        project_id=project_id,
        principal=principal,
    )


@app.delete("/api/projects/{project_id}/deployments", response_model=DeleteDeploymentResponse)
async def delete_project_deployment(
    project_id: str,
    principal: Annotated[AuthPrincipal, Depends(require_auth)],
    delete_data: bool = Query(default=True),
    deploy_service: DeployService = Depends(get_deploy_service),
) -> DeleteDeploymentResponse:
    return await deploy_service.delete_deployment(
        project_id=project_id,
        principal=principal,
        delete_data=delete_data,
    )


@app.patch("/api/projects/{project_id}/deployments", response_model=DeploymentResponse)
async def update_project_deployment_settings(
    project_id: str,
    payload: DeploymentUpdateRequest,
    principal: Annotated[AuthPrincipal, Depends(require_auth)],
    deploy_service: DeployService = Depends(get_deploy_service),
) -> DeploymentResponse:
    return await deploy_service.update_deployment_settings(
        project_id=project_id,
        principal=principal,
        req=payload,
    )


@app.get("/api/projects/{project_id}/domains", response_model=CustomDomainListResponse)
async def list_project_custom_domains(
    project_id: str,
    principal: Annotated[AuthPrincipal, Depends(require_auth)],
    deploy_service: DeployService = Depends(get_deploy_service),
) -> CustomDomainListResponse:
    return await deploy_service.list_custom_domains(
        project_id=project_id,
        principal=principal,
    )


@app.post(
    "/api/projects/{project_id}/domains",
    response_model=CustomDomainResponse,
    status_code=status.HTTP_201_CREATED,
)
async def add_project_custom_domain(
    project_id: str,
    payload: CustomDomainCreateRequest,
    principal: Annotated[AuthPrincipal, Depends(require_auth)],
    deploy_service: DeployService = Depends(get_deploy_service),
) -> CustomDomainResponse:
    return await deploy_service.add_custom_domain(
        project_id=project_id,
        principal=principal,
        req=payload,
    )


@app.post(
    "/api/projects/{project_id}/domains/{domain_id}/verify",
    response_model=CustomDomainVerifyResponse,
)
async def verify_project_custom_domain(
    project_id: str,
    domain_id: str,
    principal: Annotated[AuthPrincipal, Depends(require_auth)],
    deploy_service: DeployService = Depends(get_deploy_service),
) -> CustomDomainVerifyResponse:
    return await deploy_service.verify_custom_domain(
        project_id=project_id,
        domain_id=domain_id,
        principal=principal,
    )


@app.delete(
    "/api/projects/{project_id}/domains/{domain_id}",
    response_model=DeleteCustomDomainResponse,
)
async def delete_project_custom_domain(
    project_id: str,
    domain_id: str,
    principal: Annotated[AuthPrincipal, Depends(require_auth)],
    deploy_service: DeployService = Depends(get_deploy_service),
) -> DeleteCustomDomainResponse:
    return await deploy_service.delete_custom_domain(
        project_id=project_id,
        domain_id=domain_id,
        principal=principal,
    )


@app.get(
    "/api/projects/{project_id}/deployments/metrics",
    response_model=DeploymentMetricsResponse,
)
async def get_project_deployment_metrics(
    project_id: str,
    principal: Annotated[AuthPrincipal, Depends(require_auth)],
    deploy_service: DeployService = Depends(get_deploy_service),
) -> DeploymentMetricsResponse:
    return await deploy_service.get_deployment_metrics(
        project_id=project_id,
        principal=principal,
    )


@app.get(
    "/api/projects/{project_id}/deployments/logs",
    response_model=DeploymentLogsResponse,
)
async def get_project_deployment_logs(
    project_id: str,
    principal: Annotated[AuthPrincipal, Depends(require_auth)],
    tail: int = Query(default=200, ge=1, le=2000),
    deploy_service: DeployService = Depends(get_deploy_service),
) -> DeploymentLogsResponse:
    return await deploy_service.get_deployment_logs(
        project_id=project_id,
        principal=principal,
        tail=tail,
    )


@app.get(
    "/api/projects/{project_id}/deployments/{deploy_id}",
    response_model=DeploymentDetailResponse,
)
async def get_project_deployment_release(
    project_id: str,
    deploy_id: str,
    principal: Annotated[AuthPrincipal, Depends(require_auth)],
    deploy_service: DeployService = Depends(get_deploy_service),
) -> DeploymentDetailResponse:
    return await deploy_service.get_deployment_detail(
        deploy_id=deploy_id,
        principal=principal,
        project_id=project_id,
    )


@app.get("/api/projects/{project_id}/deployments/{deploy_id}/stream")
async def stream_project_deployment_events(
    project_id: str,
    deploy_id: str,
    principal: Annotated[AuthPrincipal, Depends(require_auth)],
    deploy_service: DeployService = Depends(get_deploy_service),
) -> StreamingResponse:
    # Authenticate ownership before sending SSE headers (generator bodies run later).
    await deploy_service.get_deployment_detail(
        project_id=project_id, deploy_id=deploy_id, principal=principal,
    )
    event_gen = deploy_service.stream_deployment_events(
        project_id=project_id,
        deploy_id=deploy_id,
        principal=principal,
    )
    return StreamingResponse(
        event_gen,
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "X-Accel-Buffering": "no",
        },
    )


@app.post("/internal/git-credentials", response_model=GitCredentialResponse)
async def exchange_internal_git_credentials(
    request: Request,
    response: Response,
    payload: GitCredentialRequest,
    authorization: Annotated[str | None, Header(alias="Authorization")] = None,
    cred_service: WorkspaceCredentialService = Depends(get_workspace_credential_service),
) -> GitCredentialResponse:
    _require_internal_peer(request)
    raw_auth = (authorization or "").strip()
    if not raw_auth.lower().startswith("bearer "):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Missing Bearer workspace credential token.",
        )
    raw_token = raw_auth[7:].strip()
    username, password = await cred_service.exchange_credential(
        raw_token=raw_token,
        protocol=payload.protocol,
        host=payload.host,
        path=payload.path,
    )
    response.headers["Cache-Control"] = "no-store"
    response.headers["Pragma"] = "no-cache"
    return GitCredentialResponse(username=username, password=password)


@app.get("/api/sessions", response_model=list[SandboxSession])
async def list_sessions(
    principal: Annotated[AuthPrincipal, Depends(require_auth)],
    orchestrator: SessionOrchestrator = Depends(get_orchestrator),
) -> list[SandboxSession]:
    sessions = await orchestrator.list_sessions(
        owner_id=principal.user_id,
        is_admin=principal.is_admin,
    )
    return [sanitize_session_for_client(s, include_internals=principal.is_admin) for s in sessions]


@app.get("/api/sessions/{session_id}", response_model=SandboxSession)
async def get_session(
    session_id: str,
    principal: Annotated[AuthPrincipal, Depends(require_auth)],
    orchestrator: SessionOrchestrator = Depends(get_orchestrator),
) -> SandboxSession:
    session = await orchestrator.get_session(session_id)
    if session is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Session not found.")
    enforce_resource_owner(session.owner_id, principal, resource_name="Session")
    return sanitize_session_for_client(session, include_internals=principal.is_admin)


@app.post("/api/sessions/{session_id}/extend", response_model=ExtendSessionResponse)
async def extend_session_lifetime(
    session_id: str,
    principal: Annotated[AuthPrincipal, Depends(require_auth)],
    orchestrator: SessionOrchestrator = Depends(get_orchestrator),
) -> ExtendSessionResponse:
    session = await orchestrator.get_session(session_id)
    if session is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Session not found.")
    enforce_resource_owner(session.owner_id, principal, resource_name="Session")
    try:
        result = await orchestrator.extend_session(session_id)
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    if result is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Session not found.")
    return result


@app.get("/api/sessions/{session_id}/services", response_model=SessionServicesResponse)
async def get_session_services(
    session_id: str,
    principal: Annotated[AuthPrincipal, Depends(require_auth)],
    orchestrator: SessionOrchestrator = Depends(get_orchestrator),
) -> SessionServicesResponse:
    session = await orchestrator.get_session(session_id)
    if session is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Session not found.")
    enforce_resource_owner(session.owner_id, principal, resource_name="Session")
    result = await orchestrator.get_session_services(session_id)
    if result is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Session not found.")
    return result.model_copy(
        update={
            "instances": [
                sanitize_instance_for_client(inst, include_internals=principal.is_admin)
                for inst in result.instances
            ]
        }
    )


@app.post(
    "/api/sessions/{session_id}/branches/{branch_slug}/restart",
    response_model=RestartBranchResponse,
)
async def restart_branch(
    session_id: str,
    branch_slug: str,
    request: Request,
    principal: Annotated[AuthPrincipal, Depends(require_auth)],
    orchestrator: SessionOrchestrator = Depends(get_orchestrator),
    rate_limiter: RateLimiter = Depends(get_rate_limiter),
) -> RestartBranchResponse:
    session = await orchestrator.get_session(session_id)
    if session is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Session not found.")
    enforce_resource_owner(session.owner_id, principal, resource_name="Session")
    await rate_limiter.check_action_rate(request, bucket="branch_restart", limit=30, window_seconds=3600)

    try:
        res = await orchestrator.restart_branch(session_id, branch_slug)
    except BranchRestartConflictError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    except BranchRestartFailedError as exc:
        logger.warning("Restart failed for %s/%s: %s", session_id, branch_slug, exc)
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail=f"Failed to restart branch '{branch_slug}'. Check session logs for details.",
        ) from exc

    if res is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Branch '{branch_slug}' or container not found in session '{session_id}'.",
        )
    return res


@app.post("/api/sessions/{session_id}/retry", response_model=SandboxSession)
async def retry_session(
    session_id: str,
    request: Request,
    payload: RetrySessionRequest,
    principal: Annotated[AuthPrincipal, Depends(require_auth)],
    orchestrator: SessionOrchestrator = Depends(get_orchestrator),
    rate_limiter: RateLimiter = Depends(get_rate_limiter),
) -> SandboxSession:
    session = await orchestrator.get_session(session_id)
    if session is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Session not found.")
    enforce_resource_owner(session.owner_id, principal, resource_name="Session")
    if payload.overrides is not None and not get_active_settings().session_overrides_enabled:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="Session overrides are disabled on this server (SESSION_OVERRIDES_ENABLED=false).",
        )
    await rate_limiter.check_action_rate(request, bucket="session_retry", limit=30, window_seconds=3600)
    try:
        updated = await orchestrator.retry_session(
            session_id,
            overrides=payload.overrides,
            manual_config=payload.manual_config,
            branches=payload.branches,
        )
    except BranchboxConfigError as exc:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    if updated is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Session not found.")
    return sanitize_session_for_client(updated, include_internals=principal.is_admin)


@app.post(
    "/api/sessions/{session_id}/compare",
    response_model=SandboxSession,
    status_code=status.HTTP_201_CREATED,
)
async def add_compare_branch(
    session_id: str,
    request: Request,
    response: Response,
    payload: AddCompareBranchRequest,
    principal: Annotated[AuthPrincipal, Depends(require_auth)],
    orchestrator: SessionOrchestrator = Depends(get_orchestrator),
    rate_limiter: RateLimiter = Depends(get_rate_limiter),
    github_token_header: Annotated[str | None, Header(alias="GITHUB_TOKEN")] = None,
    x_github_token: Annotated[str | None, Header(alias="X-GitHub-Token")] = None,
    x_git_token: Annotated[str | None, Header(alias="X-Git-Token")] = None,
) -> SandboxSession:
    existing = await orchestrator.get_session(session_id)
    if existing is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Session not found.")
    enforce_resource_owner(existing.owner_id, principal, resource_name="Session")

    rl_status = await rate_limiter.check_and_consume(
        request,
        requested_instances=1,
        check_capacity=True,
    )
    for k, v in rate_limit_headers(rl_status).items():
        response.headers[k] = v

    provided_token = x_git_token or x_github_token or github_token_header
    active_settings = get_active_settings()
    if provided_token and not active_settings.private_repos_enabled:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="Private repository tokens are disabled on this server (PRIVATE_REPOS_ENABLED=false).",
        )
    token = provided_token or active_settings.github_token
    try:
        session = await orchestrator.add_branch_to_session(
            session_id,
            payload.branch,
            token=token,
        )
    except GitOnlyOperationError as exc:
        raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc
    except GitHubValidationError as exc:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(exc)) from exc
    except GitHubAPIError as exc:
        raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc

    if session is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Session not found.")
    return sanitize_session_for_client(session, include_internals=principal.is_admin)


@app.get("/api/sessions/{session_id}/logs", response_model=PaginatedLogsResponse)
async def get_session_logs(
    session_id: str,
    principal: Annotated[AuthPrincipal, Depends(require_auth)],
    after_seq: int = Query(default=0, ge=0),
    limit: int = Query(default=200, ge=1, le=500),
    orchestrator: SessionOrchestrator = Depends(get_orchestrator),
) -> PaginatedLogsResponse:
    session = await orchestrator.get_session(session_id)
    if session is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Session not found.")
    enforce_resource_owner(session.owner_id, principal, resource_name="Session")
    events, has_more, next_after_seq = await orchestrator.get_stream_logs_after(
        session_id,
        after_seq=after_seq,
        limit=limit,
    )
    return PaginatedLogsResponse(
        session_id=session_id,
        events=events,
        total_returned=len(events),
        has_more=has_more,
        next_after_seq=next_after_seq,
    )


@app.get("/api/sessions/{session_id}/diff", response_model=DiffResponse)
async def get_session_diff(
    session_id: str,
    principal: Annotated[AuthPrincipal, Depends(require_auth)],
    compare: str | None = Query(default=None),
    orchestrator: SessionOrchestrator = Depends(get_orchestrator),
    github_token_header: Annotated[str | None, Header(alias="GITHUB_TOKEN")] = None,
    x_github_token: Annotated[str | None, Header(alias="X-GitHub-Token")] = None,
    x_git_token: Annotated[str | None, Header(alias="X-Git-Token")] = None,
) -> DiffResponse:
    session = await orchestrator.get_session(session_id)
    if session is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Session not found.")
    enforce_resource_owner(session.owner_id, principal, resource_name="Session")
    provided_token = x_git_token or x_github_token or github_token_header
    active_settings = get_active_settings()
    if provided_token and not active_settings.private_repos_enabled:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="Private repository tokens are disabled on this server (PRIVATE_REPOS_ENABLED=false).",
        )
    token = provided_token or active_settings.github_token
    try:
        diff = await orchestrator.get_diff_summary(
            session_id,
            compare_branch=compare,
            token=token,
        )
    except GitOnlyOperationError as exc:
        raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc
    except GitHubValidationError as exc:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(exc)) from exc
    except DiffError as exc:
        raise HTTPException(status_code=status.HTTP_502_BAD_GATEWAY, detail=str(exc)) from exc

    if diff is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Session not found.")
    return diff


@app.get("/api/sessions/{session_id}/diff/file", response_model=DiffFileContent)
async def get_session_diff_file(
    session_id: str,
    principal: Annotated[AuthPrincipal, Depends(require_auth)],
    path: str = Query(..., min_length=1),
    base: str | None = Query(default=None),
    compare: str | None = Query(default=None),
    previous_path: str | None = Query(default=None),
    orchestrator: SessionOrchestrator = Depends(get_orchestrator),
    github_token_header: Annotated[str | None, Header(alias="GITHUB_TOKEN")] = None,
    x_github_token: Annotated[str | None, Header(alias="X-GitHub-Token")] = None,
    x_git_token: Annotated[str | None, Header(alias="X-Git-Token")] = None,
) -> DiffFileContent:
    session = await orchestrator.get_session(session_id)
    if session is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Session not found.")
    enforce_resource_owner(session.owner_id, principal, resource_name="Session")
    provided_token = x_git_token or x_github_token or github_token_header
    active_settings = get_active_settings()
    if provided_token and not active_settings.private_repos_enabled:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="Private repository tokens are disabled on this server (PRIVATE_REPOS_ENABLED=false).",
        )
    token = provided_token or active_settings.github_token
    try:
        content = await orchestrator.get_diff_file_content(
            session_id,
            file_path=path,
            base_branch=base,
            compare_branch=compare,
            previous_path=previous_path,
            token=token,
        )
    except GitOnlyOperationError as exc:
        raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc
    except DiffError as exc:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(exc)) from exc

    if content is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Session not found.")
    return content


@app.delete("/api/sessions/{session_id}", response_model=DeleteSessionResponse)
async def delete_session(
    session_id: str,
    principal: Annotated[AuthPrincipal, Depends(require_auth)],
    orchestrator: SessionOrchestrator = Depends(get_orchestrator),
) -> DeleteSessionResponse:
    session = await orchestrator.get_session(session_id)
    if session is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Session not found.")
    enforce_resource_owner(session.owner_id, principal, resource_name="Session")
    result = await orchestrator.delete_session(session_id)
    if result is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Session not found.")
    return result


@app.post("/api/sessions/{session_id}/replay", response_model=RuntimeDeltaEvent)
async def replay_session_request(
    session_id: str,
    request: Request,
    payload: ReplayRequest,
    principal: Annotated[AuthPrincipal, Depends(require_auth)],
    orchestrator: SessionOrchestrator = Depends(get_orchestrator),
    rate_limiter: RateLimiter = Depends(get_rate_limiter),
) -> RuntimeDeltaEvent:
    session = await orchestrator.get_session(session_id)
    if session is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Session not found.")
    enforce_resource_owner(session.owner_id, principal, resource_name="Session")
    await rate_limiter.check_action_rate(request, bucket="replay", limit=120, window_seconds=3600)

    try:
        delta = await orchestrator.replay_request(session_id, payload)
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    except Exception as exc:
        logger.warning("Replay failed for %s: %s", session_id, exc)
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail="Failed to replay request across branches.",
        ) from exc

    if delta is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Session not found.")
    return delta


@app.get("/api/sessions/{session_id}/deltas", response_model=list[RuntimeDeltaEvent])
async def get_session_deltas(
    session_id: str,
    principal: Annotated[AuthPrincipal, Depends(require_auth)],
    diverged_only: bool = Query(default=False),
    orchestrator: SessionOrchestrator = Depends(get_orchestrator),
) -> list[RuntimeDeltaEvent]:
    session = await orchestrator.get_session(session_id)
    if session is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Session not found.")
    enforce_resource_owner(session.owner_id, principal, resource_name="Session")
    deltas = await orchestrator.get_runtime_deltas(session_id, diverged_only=diverged_only)
    if deltas is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Session not found.")
    return deltas


@app.get("/api/sessions/{session_id}/deltas/ignore-keys", response_model=IgnoreKeysResponse)
async def get_session_delta_ignore_keys(
    session_id: str,
    principal: Annotated[AuthPrincipal, Depends(require_auth)],
    orchestrator: SessionOrchestrator = Depends(get_orchestrator),
) -> IgnoreKeysResponse:
    session = await orchestrator.get_session(session_id)
    if session is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Session not found.")
    enforce_resource_owner(session.owner_id, principal, resource_name="Session")
    keys = await orchestrator.get_ignore_keys(session_id)
    if keys is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Session not found.")
    return IgnoreKeysResponse(session_id=session_id, keys=keys)


@app.put("/api/sessions/{session_id}/deltas/ignore-keys", response_model=IgnoreKeysResponse)
async def update_session_delta_ignore_keys(
    session_id: str,
    payload: IgnoreKeysRequest,
    principal: Annotated[AuthPrincipal, Depends(require_auth)],
    orchestrator: SessionOrchestrator = Depends(get_orchestrator),
) -> IgnoreKeysResponse:
    session = await orchestrator.get_session(session_id)
    if session is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Session not found.")
    enforce_resource_owner(session.owner_id, principal, resource_name="Session")
    keys = await orchestrator.update_ignore_keys(session_id, payload.keys)
    if keys is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Session not found.")
    return IgnoreKeysResponse(session_id=session_id, keys=keys)


@app.post(
    "/api/sessions/{session_id}/snapshot",
    response_model=CreateSnapshotResponse,
    status_code=status.HTTP_201_CREATED,
)
async def create_session_snapshot(
    session_id: str,
    principal: Annotated[AuthPrincipal, Depends(require_auth)],
    payload: CreateSnapshotRequest | None = None,
    orchestrator: SessionOrchestrator = Depends(get_orchestrator),
    snapshot_service: SnapshotService = Depends(get_snapshot_service),
    github_token_header: Annotated[str | None, Header(alias="GITHUB_TOKEN")] = None,
    x_github_token: Annotated[str | None, Header(alias="X-GitHub-Token")] = None,
) -> CreateSnapshotResponse:
    req_body = payload or CreateSnapshotRequest()
    session = await orchestrator.get_session(session_id)
    if session is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Session not found.")
    enforce_resource_owner(session.owner_id, principal, resource_name="Session")

    if req_body.is_public and not req_body.acknowledge_redaction:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Public snapshot sharing requires explicit acknowledgment that redacted payloads may be visible to link holders.",
        )

    diff_summary: DiffResponse | None = None
    compare_target = session.compare_branch or (
        session.instances[1].branch_name if len(session.instances) > 1 else None
    )
    if compare_target:
        token = x_github_token or github_token_header or settings.github_token
        try:
            diff_summary = await orchestrator.get_diff_summary(
                session_id,
                compare_branch=compare_target,
                token=token,
            )
        except (DiffError, GitHubAPIError, GitHubValidationError) as exc:
            raise HTTPException(
                status_code=status.HTTP_502_BAD_GATEWAY,
                detail=f"Failed to compute branch diff before saving snapshot: {exc}",
            ) from exc

    deltas = await orchestrator.get_runtime_deltas(session_id) or []
    try:
        record = await snapshot_service.create_snapshot(
            session=session,
            diff_summary=diff_summary,
            deltas=deltas,
            owner_id=principal.user_id,
            is_public=req_body.is_public,
        )
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_429_TOO_MANY_REQUESTS, detail=str(exc)) from exc

    share_url = f"{settings.public_origin}/s/{record.snapshot_id}"
    if record.is_public and record.share_token:
        share_url = f"{share_url}?token={record.share_token}"
    return CreateSnapshotResponse(
        snapshot_id=record.snapshot_id,
        share_url=share_url,
        is_public=record.is_public,
        expires_at=record.expires_at,
        created_at=record.created_at,
    )


@app.get("/api/snapshots", response_model=PaginatedSnapshotsResponse)
async def list_snapshots(
    principal: Annotated[AuthPrincipal, Depends(require_auth)],
    limit: int = Query(default=20, ge=1, le=100),
    offset: int = Query(default=0, ge=0),
    snapshot_service: SnapshotService = Depends(get_snapshot_service),
) -> PaginatedSnapshotsResponse:
    return await snapshot_service.list_snapshots(
        owner_id=None if principal.is_admin else principal.user_id,
        limit=limit,
        offset=offset,
    )


@app.get("/api/snapshots/{snapshot_id}", response_model=SnapshotRecord)
async def get_snapshot(
    snapshot_id: str,
    principal: Annotated[AuthPrincipal | None, Depends(optional_auth)],
    token: str | None = Query(default=None),
    snapshot_service: SnapshotService = Depends(get_snapshot_service),
) -> SnapshotRecord:
    if principal is None and not token:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Authentication or valid share token required.",
        )
    record = await snapshot_service.get_snapshot(snapshot_id)
    if record is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Snapshot not found.")
    if not _has_snapshot_access(record, principal, token):
        if principal is None:
            raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Authentication or valid share token required.")
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Snapshot access denied.")
    is_owner = bool(principal is not None and (principal.is_admin or record.owner_id == principal.user_id))
    return sanitize_snapshot_for_client(record, include_owner=is_owner)


@app.get("/api/snapshots/{snapshot_id}/diff/file", response_model=DiffFileContent)
async def get_snapshot_diff_file(
    snapshot_id: str,
    principal: Annotated[AuthPrincipal | None, Depends(optional_auth)],
    path: str = Query(..., min_length=1),
    base: str | None = Query(default=None),
    compare: str | None = Query(default=None),
    previous_path: str | None = Query(default=None),
    token: str | None = Query(default=None),
    snapshot_service: SnapshotService = Depends(get_snapshot_service),
    github_token_header: Annotated[str | None, Header(alias="GITHUB_TOKEN")] = None,
    x_github_token: Annotated[str | None, Header(alias="X-GitHub-Token")] = None,
) -> DiffFileContent:
    if principal is None and not token:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Authentication or valid share token required.",
        )
    record = await snapshot_service.get_snapshot(snapshot_id)
    if record is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Snapshot not found.")
    if not _has_snapshot_access(record, principal, token):
        if principal is None:
            raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Authentication or valid share token required.")
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Snapshot access denied.")

    base_ref = record.base_sha or base or record.base_branch
    compare_ref = record.compare_sha or compare or record.compare_branch or record.base_branch
    gh_token = x_github_token or github_token_header or settings.github_token
    try:
        return await get_file_diff_contents(
            owner=record.owner,
            repo=record.repo_name,
            repo_url=record.repo_url,
            base_ref=base_ref,
            compare_ref=compare_ref,
            file_path=path,
            previous_path=previous_path,
            token=gh_token,
        )
    except GitOnlyOperationError as exc:
        raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc
    except DiffError as exc:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(exc)) from exc


@app.delete("/api/snapshots/{snapshot_id}", response_model=DeleteSnapshotResponse)
async def delete_snapshot(
    snapshot_id: str,
    principal: Annotated[AuthPrincipal, Depends(require_auth)],
    snapshot_service: SnapshotService = Depends(get_snapshot_service),
) -> DeleteSnapshotResponse:
    record = await snapshot_service.get_snapshot(snapshot_id)
    if record is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Snapshot not found.")
    enforce_resource_owner(record.owner_id, principal, resource_name="Snapshot")
    deleted = await snapshot_service.delete_snapshot(snapshot_id)
    if not deleted:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Snapshot not found.")
    return DeleteSnapshotResponse(snapshot_id=snapshot_id, deleted=True)


@app.post(
    "/api/snapshots/{snapshot_id}/relaunch",
    response_model=RelaunchSnapshotResponse,
    status_code=status.HTTP_201_CREATED,
)
async def relaunch_snapshot(
    snapshot_id: str,
    request: Request,
    response: Response,
    principal: Annotated[AuthPrincipal, Depends(require_auth)],
    share_token: str | None = Query(default=None, alias="token"),
    orchestrator: SessionOrchestrator = Depends(get_orchestrator),
    snapshot_service: SnapshotService = Depends(get_snapshot_service),
    rate_limiter: RateLimiter = Depends(get_rate_limiter),
    github_token_header: Annotated[str | None, Header(alias="GITHUB_TOKEN")] = None,
    x_github_token: Annotated[str | None, Header(alias="X-GitHub-Token")] = None,
) -> RelaunchSnapshotResponse:
    record = await snapshot_service.get_snapshot(snapshot_id)
    if record is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Snapshot not found.")
    if not _has_snapshot_access(record, principal, share_token):
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail="Snapshot access denied.")
    if record.repo_url.startswith("upload://"):
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail="Local upload snapshots do not have a Git remote to relaunch; upload the folder again to launch a fresh sandbox.",
        )

    branches = [record.base_branch]
    if record.compare_branch and record.compare_branch != record.base_branch:
        branches.append(record.compare_branch)

    rl_status = await rate_limiter.check_and_consume(
        request,
        requested_instances=len(branches),
        check_capacity=True,
    )
    for k, v in rate_limit_headers(rl_status).items():
        response.headers[k] = v

    gh_token = x_github_token or github_token_header or settings.github_token
    try:
        new_session = await orchestrator.create_session(
            record.repo_url,
            branches,
            token=gh_token,
            owner_id=principal.user_id,
        )
    except (GitHubValidationError, SecurityPolicyError) as exc:
        raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc
    except GitHubAPIError as exc:
        raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc

    safe_session = sanitize_session_for_client(new_session, include_internals=principal.is_admin)
    return RelaunchSnapshotResponse(
        snapshot_id=record.snapshot_id,
        session_id=safe_session.session_id,
        preview_url=safe_session.preview_url,
        preview_urls=[inst.preview_url for inst in safe_session.instances],
        session=safe_session,
    )


async def _authorize_websocket_session(
    websocket: WebSocket,
    session_id: str,
    *,
    required_scope: Literal["stream", "terminal"],
) -> AuthPrincipal:
    auth_service: AuthService = websocket.app.state.auth_service
    principal = await auth_service.authenticate_websocket(
        websocket,
        session_id=session_id,
        required_scope=required_scope,
    )
    orchestrator: SessionOrchestrator = websocket.app.state.orchestrator
    session = await orchestrator.get_session(session_id)
    if session is None:
        raise WebSocketException(code=4404, reason="Session not found.")
    if not principal.is_admin and session.owner_id != principal.user_id:
        raise WebSocketException(code=status.WS_1008_POLICY_VIOLATION, reason="Session access denied.")
    return principal


@app.websocket("/ws/sessions/{session_id}/stream")
async def stream_session_events(
    websocket: WebSocket,
    session_id: str,
    after_seq: int = Query(default=0, ge=0),
) -> None:
    principal = await _authorize_websocket_session(websocket, session_id, required_scope="stream")
    await serve_multiplexed_stream(
        websocket,
        session_id,
        after_seq=after_seq,
        include_internals=principal.is_admin,
    )


@app.websocket("/ws/sessions/{session_id}/logs")
async def stream_session_logs_compat(
    websocket: WebSocket,
    session_id: str,
    after_seq: int = Query(default=0, ge=0),
) -> None:
    principal = await _authorize_websocket_session(websocket, session_id, required_scope="stream")
    await serve_multiplexed_stream(
        websocket,
        session_id,
        after_seq=after_seq,
        include_internals=principal.is_admin,
    )


@app.websocket("/ws/sessions/{session_id}/terminal")
async def stream_session_terminal(
    websocket: WebSocket,
    session_id: str,
    instance_id: str | None = Query(default=None),
    branch: str | None = Query(default=None),
    cols: int = Query(default=80, ge=1, le=500),
    rows: int = Query(default=24, ge=1, le=200),
) -> None:
    await _authorize_websocket_session(websocket, session_id, required_scope="terminal")
    await handle_terminal_connection(
        websocket=websocket,
        session_id=session_id,
        instance_id=instance_id,
        branch=branch,
        cols=cols,
        rows=rows,
    )


@app.websocket("/ws/sessions/{session_id}/instances/{instance_id}/terminal")
async def stream_instance_terminal(
    websocket: WebSocket,
    session_id: str,
    instance_id: str,
    cols: int = Query(default=80, ge=1, le=500),
    rows: int = Query(default=24, ge=1, le=200),
) -> None:
    await _authorize_websocket_session(websocket, session_id, required_scope="terminal")
    await handle_terminal_connection(
        websocket=websocket,
        session_id=session_id,
        instance_id=instance_id,
        branch=None,
        cols=cols,
        rows=rows,
    )


@app.websocket("/ws/projects/{project_id}/deployments/logs")
async def stream_project_deployment_logs(
    websocket: WebSocket,
    project_id: str,
    tail: int = Query(default=100, ge=1, le=1000),
) -> None:
    auth_service: AuthService = websocket.app.state.auth_service
    principal = await auth_service.authenticate_websocket(
        websocket,
        session_id=None,
        required_scope="stream",
    )
    deploy_service: DeployService | None = getattr(websocket.app.state, "deploy_service", None)
    if deploy_service is None:
        raise WebSocketException(code=4503, reason="Deployment service unavailable.")
    try:
        await deploy_service.get_deployment_logs(
            project_id=project_id,
            principal=principal,
            tail=tail,
        )
    except HTTPException as exc:
        code = 4404 if exc.status_code == 404 else status.WS_1008_POLICY_VIOLATION
        raise WebSocketException(code=code, reason=str(exc.detail)) from exc

    await websocket.accept()
    sent_count = 0
    try:
        while True:
            snapshot = await deploy_service.get_deployment_logs(
                project_id=project_id,
                principal=principal,
                tail=tail,
            )
            lines = snapshot.lines
            if sent_count == 0:
                await websocket.send_json(
                    {"type": "snapshot", "status": snapshot.status, "lines": lines}
                )
                sent_count = len(lines)
            elif len(lines) > sent_count:
                await websocket.send_json(
                    {"type": "append", "status": snapshot.status, "lines": lines[sent_count:]}
                )
                sent_count = len(lines)
            await asyncio.sleep(2.0)
    except Exception:
        return
