import asyncio
from collections import deque
from contextlib import asynccontextmanager
from datetime import datetime, timezone
import json
import logging
import os
from typing import Annotated

import docker
from fastapi import (
    Depends,
    FastAPI,
    Header,
    HTTPException,
    Query,
    Request,
    Response,
    WebSocket,
    WebSocketDisconnect,
    status,
)
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from redis.asyncio import Redis

from app.config import settings
from app.schemas import (
    AddCompareBranchRequest,
    BranchesRequest,
    BranchesResponse,
    CreateSessionRequest,
    CreateSnapshotResponse,
    DeleteSessionResponse,
    DemoPreset,
    DiffFileContent,
    DiffResponse,
    ExtendSessionResponse,
    HealthResponse,
    IgnoreKeysRequest,
    IgnoreKeysResponse,
    RateLimitStatus,
    RelaunchSnapshotResponse,
    ReplayRequest,
    RestartBranchResponse,
    RuntimeDeltaEvent,
    SandboxSession,
    SessionServicesResponse,
    SnapshotRecord,
    SystemHealthResponse,
)
from app.services.builder import list_available_prewarmed_images
from app.services.diff_service import DiffError, get_file_diff_contents
from app.services.github_service import GitHubAPIError, GitHubValidationError, fetch_branches
from app.services.rate_limiter import RateLimiter, rate_limit_headers
from app.services.reaper import SandboxReaper
from app.services.resource_monitor import ResourceMonitor
from app.services.sandbox_manager import SandboxManager
from app.services.security_policy import SecurityPolicyError
from app.services.session_orchestrator import SessionOrchestrator
from app.services.snapshot_service import SnapshotService


@asynccontextmanager
async def lifespan(app: FastAPI):
    settings.sandbox_base_dir.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(settings.sandbox_base_dir, 0o1777)
    except OSError:
        pass

    redis_client = Redis.from_url(settings.redis_url, decode_responses=True)
    docker_client = docker.from_env()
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
    reaper = SandboxReaper(
        settings=settings,
        docker_client=docker_client,
        sandbox_manager=sandbox_manager,
        session_orchestrator=orchestrator,
    )
    resource_monitor = ResourceMonitor(
        settings=settings,
        docker_client=docker_client,
        orchestrator=orchestrator,
    )
    snapshot_service = SnapshotService(
        db_path=settings.snapshot_db_path,
        fallback_dir=settings.sandbox_base_dir,
    )
    await snapshot_service.init_db()
    rate_limiter = RateLimiter(settings=settings, redis_client=redis_client)

    reaper.start()
    resource_monitor.start()

    app.state.redis = redis_client
    app.state.docker = docker_client
    app.state.sandbox_manager = sandbox_manager
    app.state.orchestrator = orchestrator
    app.state.reaper = reaper
    app.state.resource_monitor = resource_monitor
    app.state.snapshot_service = snapshot_service
    app.state.rate_limiter = rate_limiter

    try:
        yield
    finally:
        await resource_monitor.stop()
        await reaper.stop()
        await orchestrator.shutdown()
        await redis_client.aclose()
        docker_client.close()


app = FastAPI(
    title="BranchBox Orchestrator",
    version="0.3.0",
    lifespan=lifespan,
)

logger = logging.getLogger("branchbox.orchestrator")


@app.exception_handler(Exception)
async def unhandled_exception_handler(request: Request, exc: Exception) -> JSONResponse:
    logger.exception("Unhandled error handling %s %s", request.method, request.url.path)
    return JSONResponse(
        status_code=500,
        content={"detail": f"Internal orchestrator error ({type(exc).__name__}): {exc}"},
    )

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
)


def get_orchestrator(request: Request) -> SessionOrchestrator:
    return request.app.state.orchestrator


def get_snapshot_service(request: Request) -> SnapshotService:
    return request.app.state.snapshot_service


def get_rate_limiter(request: Request) -> RateLimiter:
    return request.app.state.rate_limiter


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
        sandbox_ttl_minutes=settings.sandbox_ttl_minutes,
        sandbox_runtime=settings.sandbox_runtime,
        require_gvisor=settings.require_gvisor,
        gvisor_available=gvisor_available,
        public_scheme=settings.public_scheme,
        base_domain=settings.base_domain,
        max_active_sessions=settings.max_active_sessions,
        rate_limit_sessions_per_hour=settings.rate_limit_sessions_per_hour,
    )


@app.get("/api/system/health", response_model=SystemHealthResponse)
async def system_health(request: Request) -> SystemHealthResponse:
    redis_status = "ok"
    docker_status = "ok"
    runtimes: list[str] = []
    prewarmed_images: list[str] = []
    gvisor_available = False
    active_sessions = 0
    active_branch_containers = 0

    try:
        await asyncio.wait_for(request.app.state.redis.ping(), timeout=2.5)
        async for key in request.app.state.redis.scan_iter(match="branchbox:session:*"):
            raw = await request.app.state.redis.get(key)
            if not raw:
                continue
            try:
                parsed = json.loads(raw)
                if parsed.get("status") != "stopped":
                    active_sessions += 1
            except Exception:
                pass
    except Exception:
        redis_status = "error"

    try:
        await asyncio.wait_for(asyncio.to_thread(request.app.state.docker.ping), timeout=2.5)
        runtimes, gvisor_available = await asyncio.to_thread(
            request.app.state.sandbox_manager.get_docker_runtimes
        )
        prewarmed_images = await asyncio.to_thread(
            list_available_prewarmed_images,
            request.app.state.docker,
        )
        containers = await asyncio.to_thread(
            request.app.state.docker.containers.list,
            filters={"label": ["branchbox.managed=true", "branchbox.role=app"]},
        )
        active_branch_containers = len(containers)
    except Exception:
        docker_status = "error"

    disk_metrics = await asyncio.to_thread(request.app.state.reaper.get_disk_metrics)
    policy_ok = (not settings.require_gvisor) or gvisor_available
    overall = "ok" if redis_status == "ok" and docker_status == "ok" and policy_ok else "degraded"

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


@app.post("/api/repos/branches", response_model=BranchesResponse)
async def list_repo_branches(
    request: Request,
    payload: BranchesRequest,
    github_token_header: Annotated[str | None, Header(alias="GITHUB_TOKEN")] = None,
    x_github_token: Annotated[str | None, Header(alias="X-GitHub-Token")] = None,
) -> BranchesResponse:
    token = x_github_token or github_token_header or settings.github_token
    try:
        return await fetch_branches(
            payload.repo_url,
            token=token,
            max_repo_size_mb=settings.max_repo_size_mb,
            redis_client=request.app.state.redis,
        )
    except (GitHubValidationError, SecurityPolicyError) as exc:
        raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc
    except GitHubAPIError as exc:
        raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc


@app.get("/api/demos", response_model=list[DemoPreset])
async def list_demo_presets() -> list[DemoPreset]:
    return [DemoPreset.model_validate(item) for item in settings.parse_demo_presets()]


@app.get("/api/rate-limit", response_model=RateLimitStatus)
async def get_rate_limit_status(
    request: Request,
    rate_limiter: RateLimiter = Depends(get_rate_limiter),
) -> RateLimitStatus:
    return await rate_limiter.get_status(request)


@app.post("/api/sessions", response_model=SandboxSession, status_code=status.HTTP_201_CREATED)
async def create_session(
    request: Request,
    response: Response,
    payload: CreateSessionRequest,
    orchestrator: SessionOrchestrator = Depends(get_orchestrator),
    rate_limiter: RateLimiter = Depends(get_rate_limiter),
    github_token_header: Annotated[str | None, Header(alias="GITHUB_TOKEN")] = None,
    x_github_token: Annotated[str | None, Header(alias="X-GitHub-Token")] = None,
) -> SandboxSession:
    rl_status = await rate_limiter.check_and_consume(request)
    for k, v in rate_limit_headers(rl_status).items():
        response.headers[k] = v

    token = x_github_token or github_token_header or settings.github_token
    try:
        return await orchestrator.create_session(payload.repo_url, payload.branches, token=token)
    except (GitHubValidationError, SecurityPolicyError) as exc:
        raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc
    except GitHubAPIError as exc:
        raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc


@app.get("/api/sessions", response_model=list[SandboxSession])
async def list_sessions(
    orchestrator: SessionOrchestrator = Depends(get_orchestrator),
) -> list[SandboxSession]:
    return await orchestrator.list_sessions()


@app.get("/api/sessions/{session_id}", response_model=SandboxSession)
async def get_session(
    session_id: str,
    orchestrator: SessionOrchestrator = Depends(get_orchestrator),
) -> SandboxSession:
    session = await orchestrator.get_session(session_id)
    if session is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Session not found.")
    return session


@app.post("/api/sessions/{session_id}/extend", response_model=ExtendSessionResponse)
async def extend_session_lifetime(
    session_id: str,
    orchestrator: SessionOrchestrator = Depends(get_orchestrator),
) -> ExtendSessionResponse:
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
    orchestrator: SessionOrchestrator = Depends(get_orchestrator),
) -> SessionServicesResponse:
    result = await orchestrator.get_session_services(session_id)
    if result is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Session not found.")
    return result


@app.post(
    "/api/sessions/{session_id}/branches/{branch_slug}/restart",
    response_model=RestartBranchResponse,
)
async def restart_branch(
    session_id: str,
    branch_slug: str,
    orchestrator: SessionOrchestrator = Depends(get_orchestrator),
) -> RestartBranchResponse:
    try:
        res = await orchestrator.restart_branch(session_id, branch_slug)
    except Exception as exc:
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Failed to restart branch '{branch_slug}': {exc}",
        ) from exc

    if res is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Branch '{branch_slug}' or running container not found in session '{session_id}'.",
        )
    return res


@app.post(
    "/api/sessions/{session_id}/compare",
    response_model=SandboxSession,
    status_code=status.HTTP_201_CREATED,
)
async def add_compare_branch(
    session_id: str,
    payload: AddCompareBranchRequest,
    orchestrator: SessionOrchestrator = Depends(get_orchestrator),
    github_token_header: Annotated[str | None, Header(alias="GITHUB_TOKEN")] = None,
    x_github_token: Annotated[str | None, Header(alias="X-GitHub-Token")] = None,
) -> SandboxSession:
    token = x_github_token or github_token_header or settings.github_token
    try:
        session = await orchestrator.add_branch_to_session(
            session_id,
            payload.branch,
            token=token,
        )
    except GitHubValidationError as exc:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc

    if session is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Session not found.")
    return session


@app.get("/api/sessions/{session_id}/logs")
async def get_session_logs(
    session_id: str,
    after_seq: int = Query(default=0, ge=0),
    orchestrator: SessionOrchestrator = Depends(get_orchestrator),
) -> dict[str, object]:
    session = await orchestrator.get_session(session_id)
    if session is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Session not found.")
    events = await orchestrator.get_stream_logs_after(session_id, after_seq=after_seq)
    return {"session_id": session_id, "events": events}


@app.get("/api/sessions/{session_id}/diff", response_model=DiffResponse)
async def get_session_diff(
    session_id: str,
    compare: str | None = Query(default=None),
    orchestrator: SessionOrchestrator = Depends(get_orchestrator),
    github_token_header: Annotated[str | None, Header(alias="GITHUB_TOKEN")] = None,
    x_github_token: Annotated[str | None, Header(alias="X-GitHub-Token")] = None,
) -> DiffResponse:
    token = x_github_token or github_token_header or settings.github_token
    try:
        diff = await orchestrator.get_diff_summary(
            session_id,
            compare_branch=compare,
            token=token,
        )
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
    path: str = Query(..., min_length=1),
    base: str | None = Query(default=None),
    compare: str | None = Query(default=None),
    previous_path: str | None = Query(default=None),
    orchestrator: SessionOrchestrator = Depends(get_orchestrator),
    github_token_header: Annotated[str | None, Header(alias="GITHUB_TOKEN")] = None,
    x_github_token: Annotated[str | None, Header(alias="X-GitHub-Token")] = None,
) -> DiffFileContent:
    token = x_github_token or github_token_header or settings.github_token
    try:
        content = await orchestrator.get_diff_file_content(
            session_id,
            file_path=path,
            base_branch=base,
            compare_branch=compare,
            previous_path=previous_path,
            token=token,
        )
    except DiffError as exc:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(exc)) from exc

    if content is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Session not found.")
    return content


@app.delete("/api/sessions/{session_id}", response_model=DeleteSessionResponse)
async def delete_session(
    session_id: str,
    orchestrator: SessionOrchestrator = Depends(get_orchestrator),
) -> DeleteSessionResponse:
    result = await orchestrator.delete_session(session_id)
    if result is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Session not found.")
    return result


@app.post("/api/sessions/{session_id}/replay", response_model=RuntimeDeltaEvent)
async def replay_session_request(
    session_id: str,
    payload: ReplayRequest,
    orchestrator: SessionOrchestrator = Depends(get_orchestrator),
) -> RuntimeDeltaEvent:
    try:
        delta = await orchestrator.replay_request(session_id, payload)
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    except Exception as exc:
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail=f"Failed to replay request across branches: {exc}",
        ) from exc

    if delta is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Session not found.")
    return delta


@app.get("/api/sessions/{session_id}/deltas", response_model=list[RuntimeDeltaEvent])
async def get_session_deltas(
    session_id: str,
    diverged_only: bool = Query(default=False),
    orchestrator: SessionOrchestrator = Depends(get_orchestrator),
) -> list[RuntimeDeltaEvent]:
    deltas = await orchestrator.get_runtime_deltas(session_id, diverged_only=diverged_only)
    if deltas is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Session not found.")
    return deltas


@app.get("/api/sessions/{session_id}/deltas/ignore-keys", response_model=IgnoreKeysResponse)
async def get_session_delta_ignore_keys(
    session_id: str,
    orchestrator: SessionOrchestrator = Depends(get_orchestrator),
) -> IgnoreKeysResponse:
    keys = await orchestrator.get_ignore_keys(session_id)
    if keys is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Session not found.")
    return IgnoreKeysResponse(session_id=session_id, keys=keys)


@app.put("/api/sessions/{session_id}/deltas/ignore-keys", response_model=IgnoreKeysResponse)
async def update_session_delta_ignore_keys(
    session_id: str,
    payload: IgnoreKeysRequest,
    orchestrator: SessionOrchestrator = Depends(get_orchestrator),
) -> IgnoreKeysResponse:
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
    orchestrator: SessionOrchestrator = Depends(get_orchestrator),
    snapshot_service: SnapshotService = Depends(get_snapshot_service),
    github_token_header: Annotated[str | None, Header(alias="GITHUB_TOKEN")] = None,
    x_github_token: Annotated[str | None, Header(alias="X-GitHub-Token")] = None,
) -> CreateSnapshotResponse:
    session = await orchestrator.get_session(session_id)
    if session is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Session not found.")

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
        except Exception:
            diff_summary = None

    deltas = await orchestrator.get_runtime_deltas(session_id) or []
    record = await snapshot_service.create_snapshot(
        session=session,
        diff_summary=diff_summary,
        deltas=deltas,
    )
    return CreateSnapshotResponse(
        snapshot_id=record.snapshot_id,
        share_url=f"{settings.public_origin}/s/{record.snapshot_id}",
        created_at=record.created_at,
    )


@app.get("/api/snapshots/{snapshot_id}", response_model=SnapshotRecord)
async def get_snapshot(
    snapshot_id: str,
    snapshot_service: SnapshotService = Depends(get_snapshot_service),
) -> SnapshotRecord:
    record = await snapshot_service.get_snapshot(snapshot_id)
    if record is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Snapshot not found.")
    return record


@app.get("/api/snapshots/{snapshot_id}/diff/file", response_model=DiffFileContent)
async def get_snapshot_diff_file(
    snapshot_id: str,
    path: str = Query(..., min_length=1),
    base: str | None = Query(default=None),
    compare: str | None = Query(default=None),
    previous_path: str | None = Query(default=None),
    snapshot_service: SnapshotService = Depends(get_snapshot_service),
    github_token_header: Annotated[str | None, Header(alias="GITHUB_TOKEN")] = None,
    x_github_token: Annotated[str | None, Header(alias="X-GitHub-Token")] = None,
) -> DiffFileContent:
    record = await snapshot_service.get_snapshot(snapshot_id)
    if record is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Snapshot not found.")

    base_ref = record.base_sha or base or record.base_branch
    compare_ref = record.compare_sha or compare or record.compare_branch or record.base_branch
    token = x_github_token or github_token_header or settings.github_token
    try:
        return await get_file_diff_contents(
            owner=record.owner,
            repo=record.repo_name,
            repo_url=record.repo_url,
            base_ref=base_ref,
            compare_ref=compare_ref,
            file_path=path,
            previous_path=previous_path,
            token=token,
        )
    except DiffError as exc:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail=str(exc)) from exc


@app.post(
    "/api/snapshots/{snapshot_id}/relaunch",
    response_model=RelaunchSnapshotResponse,
    status_code=status.HTTP_201_CREATED,
)
async def relaunch_snapshot(
    snapshot_id: str,
    request: Request,
    response: Response,
    orchestrator: SessionOrchestrator = Depends(get_orchestrator),
    snapshot_service: SnapshotService = Depends(get_snapshot_service),
    rate_limiter: RateLimiter = Depends(get_rate_limiter),
    github_token_header: Annotated[str | None, Header(alias="GITHUB_TOKEN")] = None,
    x_github_token: Annotated[str | None, Header(alias="X-GitHub-Token")] = None,
) -> RelaunchSnapshotResponse:
    rl_status = await rate_limiter.check_and_consume(request)
    for k, v in rate_limit_headers(rl_status).items():
        response.headers[k] = v

    record = await snapshot_service.get_snapshot(snapshot_id)
    if record is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="Snapshot not found.")

    branches = [record.base_branch]
    if record.compare_branch and record.compare_branch != record.base_branch:
        branches.append(record.compare_branch)

    token = x_github_token or github_token_header or settings.github_token
    try:
        new_session = await orchestrator.create_session(record.repo_url, branches, token=token)
    except (GitHubValidationError, SecurityPolicyError) as exc:
        raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc
    except GitHubAPIError as exc:
        raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc

    return RelaunchSnapshotResponse(
        snapshot_id=record.snapshot_id,
        session_id=new_session.session_id,
        preview_url=new_session.preview_url,
        preview_urls=[inst.preview_url for inst in new_session.instances],
        session=new_session,
    )


async def _serve_multiplexed_stream(websocket: WebSocket, session_id: str) -> None:
    await websocket.accept()
    orchestrator: SessionOrchestrator = websocket.app.state.orchestrator
    redis_client: Redis = websocket.app.state.redis

    session = await orchestrator.get_session(session_id)
    if session is None:
        await websocket.send_text(
            json.dumps(
                {
                    "type": "status",
                    "branch": "session",
                    "service": None,
                    "timestamp": datetime.now(timezone.utc).isoformat(),
                    "payload": {"error": "Session not found."},
                }
            )
        )
        await websocket.close(code=4404)
        return

    pubsub = redis_client.pubsub()
    channel = orchestrator.stream_channel(session_id)
    await pubsub.subscribe(channel)

    try:
        seen_seqs: set[int] = set()
        seen_seq_order: deque[int] = deque()

        def _mark_seq_seen(seq: int) -> bool:
            if seq in seen_seqs:
                return False
            seen_seqs.add(seq)
            seen_seq_order.append(seq)
            if len(seen_seq_order) > 4096:
                oldest = seen_seq_order.popleft()
                seen_seqs.discard(oldest)
            return True

        history = await orchestrator.get_stream_history(session_id)
        for raw_entry in history:
            try:
                parsed = json.loads(raw_entry)
                seq = int(parsed.get("seq", 0))
                if seq > 0:
                    _mark_seq_seen(seq)
            except (ValueError, TypeError):
                pass
            await websocket.send_text(raw_entry)

        now_iso = datetime.now(timezone.utc).isoformat()
        for inst in session.instances:
            await websocket.send_text(
                json.dumps(
                    {
                        "type": "status",
                        "branch": inst.branch_name,
                        "service": None,
                        "timestamp": now_iso,
                        "payload": {
                            "session_status": session.status,
                            "instance_id": inst.instance_id,
                            "branch_slug": inst.branch_slug,
                            "status": inst.status,
                            "commit_sha": inst.commit_sha,
                            "container_id": inst.container_id,
                            "network_name": inst.network_name,
                            "preview_url": inst.preview_url,
                            "ws_url": inst.ws_url,
                            "secondary_urls": inst.secondary_urls,
                            "mode": inst.mode,
                            "resource_profile": inst.resource_profile,
                            "detected_stack": inst.detected_stack.model_dump()
                            if inst.detected_stack
                            else None,
                            "security_posture": inst.security_posture.model_dump()
                            if inst.security_posture
                            else None,
                            "expires_at": session.expires_at,
                            "max_expires_at": session.max_expires_at,
                            "extended_count": session.extended_count,
                            "error": inst.error,
                        },
                    }
                )
            )
            if inst.resource_metrics:
                await websocket.send_text(
                    json.dumps(
                        {
                            "type": "resource_metrics",
                            "branch": inst.branch_name,
                            "service": None,
                            "timestamp": now_iso,
                            "payload": {
                                "instance_id": inst.instance_id,
                                "branch_slug": inst.branch_slug,
                                "metrics": inst.resource_metrics.model_dump(),
                            },
                        }
                    )
                )
            if inst.detected_stack or inst.services:
                await websocket.send_text(
                    json.dumps(
                        {
                            "type": "service_health",
                            "branch": inst.branch_name,
                            "service": "supervisor",
                            "timestamp": now_iso,
                            "payload": {
                                "instance_id": inst.instance_id,
                                "branch_slug": inst.branch_slug,
                                "mode": inst.mode,
                                "resource_profile": inst.resource_profile,
                                "secondary_urls": inst.secondary_urls,
                                "detected_stack": inst.detected_stack.model_dump()
                                if inst.detected_stack
                                else None,
                                "services": [s.model_dump() for s in inst.services],
                            },
                        }
                    )
                )

        async def forward_pubsub() -> None:
            while True:
                msg = await pubsub.get_message(ignore_subscribe_messages=True, timeout=1.0)
                if msg is None:
                    continue
                data = msg.get("data")
                if not isinstance(data, str):
                    continue
                try:
                    parsed = json.loads(data)
                    seq = int(parsed.get("seq", 0))
                    if seq > 0 and not _mark_seq_seen(seq):
                        continue
                except (ValueError, TypeError):
                    pass
                await websocket.send_text(data)

        async def watch_client_disconnect() -> None:
            while True:
                await websocket.receive_text()

        forward_task = asyncio.create_task(forward_pubsub())
        disconnect_task = asyncio.create_task(watch_client_disconnect())
        try:
            done, pending = await asyncio.wait(
                {forward_task, disconnect_task},
                return_when=asyncio.FIRST_COMPLETED,
            )
            for t in pending:
                t.cancel()
            await asyncio.gather(*pending, return_exceptions=True)
            for t in done:
                exc = t.exception()
                if exc and not isinstance(exc, WebSocketDisconnect):
                    raise exc
        except WebSocketDisconnect:
            pass
    finally:
        await pubsub.unsubscribe(channel)
        await pubsub.aclose()


@app.websocket("/ws/sessions/{session_id}/stream")
async def stream_session_events(websocket: WebSocket, session_id: str) -> None:
    await _serve_multiplexed_stream(websocket, session_id)


@app.websocket("/ws/sessions/{session_id}/logs")
async def stream_session_logs_compat(websocket: WebSocket, session_id: str) -> None:
    await _serve_multiplexed_stream(websocket, session_id)


async def _handle_terminal_connection(
    websocket: WebSocket,
    session_id: str,
    instance_id: str | None,
    branch: str | None,
    cols: int,
    rows: int,
) -> None:
    await websocket.accept()
    orchestrator: SessionOrchestrator = websocket.app.state.orchestrator
    sandbox_manager: SandboxManager = websocket.app.state.sandbox_manager

    session = await orchestrator.get_session(session_id)
    if session is None:
        await websocket.send_text(
            f"\r\n\x1b[31m[BranchBox Terminal] Error: Session '{session_id}' not found.\x1b[0m\r\n"
        )
        await websocket.close(code=4404)
        return

    target_instance = None
    if instance_id:
        target_instance = next((inst for inst in session.instances if inst.instance_id == instance_id), None)
    elif branch:
        target_instance = next((inst for inst in session.instances if inst.branch_name == branch or inst.branch_slug == branch), None)

    if target_instance is None:
        target_instance = next((inst for inst in session.instances if inst.status == "running"), None)
        if target_instance is None and session.instances:
            target_instance = session.instances[0]

    if target_instance is None:
        await websocket.send_text(
            "\r\n\x1b[31m[BranchBox Terminal] Error: No sandbox instances available for this session.\x1b[0m\r\n"
        )
        await websocket.close(code=4404)
        return

    candidate_names: list[str] = []
    if target_instance.container_id:
        candidate_names.append(target_instance.container_id)
    candidate_names.append(sandbox_manager.container_name(target_instance.instance_id))
    candidate_names.append(f"branchbox-{session_id}")

    container = None
    for name in candidate_names:
        try:
            c = await asyncio.to_thread(sandbox_manager.docker.containers.get, name)
            c.reload()
            if c.status == "running":
                container = c
                break
        except Exception:
            continue

    if container is None:
        await websocket.send_text(
            f"\r\n\x1b[33m[BranchBox Terminal] Sandbox container for branch '{target_instance.branch_name}' is not running (status: {target_instance.status}).\x1b[0m\r\n"
            f"\x1b[90m(If the build is still in progress, the terminal will be ready once the container starts.)\x1b[0m\r\n"
        )
        await websocket.close(code=4400)
        return

    await websocket.send_text(
        f"\x1b[36mConnected to BranchBox sandbox container [{container.name}]\x1b[0m\r\n"
        f"\x1b[90mBranch: {target_instance.branch_name} | Session: {session_id}\x1b[0m\r\n\r\n"
    )

    async def _touch_pty_activity() -> None:
        await orchestrator.redis.set(
            orchestrator.activity_key(session_id),
            datetime.now(timezone.utc).isoformat(),
            ex=settings.session_redis_ttl_seconds,
        )

    await _touch_pty_activity()
    await sandbox_manager.stream_container_pty(
        container=container,
        websocket=websocket,
        initial_cols=cols,
        initial_rows=rows,
        on_activity=_touch_pty_activity,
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
    await _handle_terminal_connection(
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
    await _handle_terminal_connection(
        websocket=websocket,
        session_id=session_id,
        instance_id=instance_id,
        branch=None,
        cols=cols,
        rows=rows,
    )
