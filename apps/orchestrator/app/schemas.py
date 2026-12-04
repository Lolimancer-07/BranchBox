import json
from typing import Any, Literal

from pydantic import BaseModel, Field, model_validator

BranchStatus = Literal[
    "queued",
    "cloning",
    "building",
    "starting",
    "running",
    "failed",
    "stopped",
]
SessionStatus = BranchStatus

SessionAggregateStatus = Literal[
    "initializing",
    "running",
    "partial",
    "failed",
    "stopped",
]

ResourceProfile = Literal["standard", "polyglot_ml"]
BuildMode = Literal[
    "nixpacks",
    "polyglot_supervisor",
    "native_dockerfile",
    "static_html",
    "recipe",
]
ServiceKind = Literal[
    "broker",
    "c_binary",
    "python_worker",
    "python_web",
    "node_web",
    "go_web",
    "rust_web",
    "static_web",
    "custom",
]
SupervisorState = Literal[
    "STARTING",
    "RUNNING",
    "BACKOFF",
    "STOPPING",
    "EXITED",
    "FATAL",
    "STOPPED",
    "UNKNOWN",
]
DiffStatus = Literal["added", "modified", "removed", "renamed"]
TapChannel = Literal["http", "ws_frame"]
FieldDiffKind = Literal["added", "removed", "changed", "type_changed"]


class ServiceSpec(BaseModel):
    name: str = Field(..., min_length=1, max_length=64, pattern=r"^[a-z0-9][a-z0-9_-]*$")
    cmd: str = Field(..., min_length=1)
    cwd: str = "/app"
    build_cmd: str | None = None
    port: int | None = Field(default=None, ge=1, le=65535)
    secondary_ports: list[int] = Field(default_factory=list)
    priority: int = Field(default=30, ge=1, le=999)
    is_primary_web: bool = False
    requires_broker: bool = False
    kind: ServiceKind = "custom"
    env: dict[str, str] = Field(default_factory=dict)


class DetectedStack(BaseModel):
    mode: BuildMode = "nixpacks"
    resource_profile: ResourceProfile = "standard"
    source: Literal[
        "branchbox_yml",
        "dockerfile",
        "static_html",
        "procfile",
        "pyproject",
        "cargo",
        "go_mod",
        "heuristic",
    ] = "heuristic"
    languages: list[str] = Field(default_factory=list)
    has_mosquitto: bool = False
    has_c: bool = False
    has_go: bool = False
    has_rust: bool = False
    has_python: bool = False
    has_ml: bool = False
    has_node: bool = False
    node_package_manager: Literal["npm", "pnpm", "yarn"] = "npm"
    node_workdir: str = "."
    node_install_dir: str = "."
    node_is_monorepo: bool = False
    node_has_build_script: bool = False
    node_root_has_build_script: bool = False
    python_tool: Literal["pip", "uv", "poetry"] = "pip"
    python_version_hint: str = "3.12"
    python_requirements_files: list[str] = Field(default_factory=list)
    python_editable_packages: list[str] = Field(default_factory=list)
    inferred_python_packages: list[str] = Field(default_factory=list)
    has_compose_file: bool = False
    compose_services_count: int = 0
    static_root: str = "."
    dockerfile_path: str | None = None
    dockerfile_exposed_ports: list[int] = Field(default_factory=list)
    needs_writable_workspace: bool = False
    use_workspace_copy: bool = False
    writable_paths: list[str] = Field(default_factory=list)
    has_env_example: bool = False
    hydrated_env_keys: list[str] = Field(default_factory=list)
    primary_web_port: int | None = 3000
    secondary_http_port: int | None = None
    secondary_ws_port: int | None = None
    mqtt_ws_port: int | None = None
    services: list[ServiceSpec] = Field(default_factory=list)


class ServiceHealth(BaseModel):
    name: str
    state: SupervisorState = "UNKNOWN"
    pid: int | None = None
    uptime: str | None = None
    port: int | None = None
    port_open: bool | None = None
    http_ok: bool | None = None
    is_primary_web: bool = False
    detail: str | None = None


class BranchesRequest(BaseModel):
    repo_url: str = Field(..., min_length=1, max_length=512)


class BranchInfo(BaseModel):
    name: str
    commit_sha: str
    protected: bool = False


class BranchesResponse(BaseModel):
    owner: str
    repo: str
    repo_url: str
    default_branch: str
    branches: list[BranchInfo]


class CreateSessionRequest(BaseModel):
    repo_url: str = Field(..., min_length=1, max_length=512)
    branches: list[str] = Field(default_factory=list)
    branch: str | None = Field(default=None, max_length=255)

    @model_validator(mode="after")
    def _normalize_branches(self) -> "CreateSessionRequest":
        raw = list(self.branches)
        if not raw and self.branch:
            raw = [self.branch]
        cleaned: list[str] = []
        seen: set[str] = set()
        for item in raw:
            b = item.strip()
            if not b or b in seen:
                continue
            seen.add(b)
            cleaned.append(b)
        if len(cleaned) < 1:
            raise ValueError("At least 1 branch must be selected.")
        if len(cleaned) > 3:
            raise ValueError("At most 3 branches can be launched in a single session.")
        self.branches = cleaned
        return self


class AddCompareBranchRequest(BaseModel):
    branch: str = Field(..., min_length=1, max_length=255)


class SecurityPosture(BaseModel):
    runtime: str = "runsc"
    gvisor_enforced: bool = True
    network_internal: bool = True
    egress_blocked: bool = True
    read_only_rootfs: bool = True
    cap_drop_all: bool = True
    no_new_privileges: bool = True
    mem_limit: str = "512m"
    memswap_limit: str = "512m"
    nano_cpus: int = 500_000_000
    pids_limit: int = 256
    nofile_limit: int = 2048


class ResourceMetrics(BaseModel):
    cpu_percent: float = 0.0
    memory_used_mb: float = 0.0
    memory_limit_mb: float = 0.0
    memory_percent: float = 0.0
    pids_current: int = 0
    pids_limit: int = 0
    oom_killed: bool = False
    updated_at: str


class BranchInstance(BaseModel):
    instance_id: str
    branch_name: str
    branch_slug: str
    commit_sha: str | None = None
    status: BranchStatus = "queued"
    container_id: str | None = None
    tap_container_id: str | None = None
    terminal_available: bool = False
    tap_port_map: dict[str, int] = Field(default_factory=dict)
    detected_upstream_port: int | None = None
    network_name: str
    preview_url: str
    ws_url: str | None = None
    secondary_urls: dict[str, str] = Field(default_factory=dict)
    detected_stack: DetectedStack | None = None
    resource_profile: ResourceProfile = "standard"
    mode: BuildMode = "nixpacks"
    services: list[ServiceHealth] = Field(default_factory=list)
    security_posture: SecurityPosture | None = None
    resource_metrics: ResourceMetrics | None = None
    error: str | None = None
    error_code: str | None = None


class SandboxSession(BaseModel):
    session_id: str
    owner_id: str = "system"
    repo_url: str
    owner: str
    repo_name: str
    base_branch: str
    compare_branch: str | None = None
    preview_url: str
    instances: list[BranchInstance] = Field(default_factory=list)
    status: SessionAggregateStatus = "initializing"
    created_at: str
    expires_at: str
    max_expires_at: str | None = None
    last_activity_at: str | None = None
    extended_count: int = 0
    updated_at: str


class SessionServicesResponse(BaseModel):
    session_id: str
    status: BranchStatus
    session_status: SessionAggregateStatus
    mode: BuildMode
    resource_profile: ResourceProfile
    preview_url: str
    secondary_urls: dict[str, str] = Field(default_factory=dict)
    detected_stack: DetectedStack | None = None
    services: list[ServiceHealth] = Field(default_factory=list)
    instances: list[BranchInstance] = Field(default_factory=list)


class RestartBranchResponse(BaseModel):
    session_id: str
    instance_id: str
    branch_name: str
    branch_slug: str
    status: BranchStatus
    services: list[ServiceHealth] = Field(default_factory=list)
    message: str


class DeleteSessionResponse(BaseModel):
    session_id: str
    status: SessionAggregateStatus
    deleted: bool
    message: str


class DiffFileSummary(BaseModel):
    path: str
    status: DiffStatus = "modified"
    additions: int = 0
    deletions: int = 0
    previous_path: str | None = None
    language: str = "plaintext"


class DiffResponse(BaseModel):
    session_id: str
    base_branch: str
    compare_branch: str
    source: Literal["github_api", "git_fallback", "identical"] = "github_api"
    ahead_by: int = 0
    behind_by: int = 0
    total_commits: int = 0
    files: list[DiffFileSummary] = Field(default_factory=list)


class DiffFileContent(BaseModel):
    path: str
    base_ref: str
    compare_ref: str
    language: str = "plaintext"
    original_content: str = ""
    modified_content: str = ""
    is_binary: bool = False
    truncated: bool = False


class TapEvent(BaseModel):
    event_id: str
    session_id: str
    branch_slug: str
    branch_name: str = ""
    channel: TapChannel = "http"
    method: str = "GET"
    path: str = "/"
    topic: str | None = None
    status_code: int | None = None
    latency_ms: float = 0.0
    correlation_id: str | None = None
    content_type: str | None = None
    payload_json: Any = None
    payload_text: str | None = None
    truncated: bool = False
    timestamp: str


class FieldDiff(BaseModel):
    path: str
    kind: FieldDiffKind
    base_value: Any = None
    compare_value: Any = None
    numeric_delta: float | None = None
    pct_delta: float | None = None


class RuntimeDeltaEvent(BaseModel):
    delta_id: str
    session_id: str
    base_branch: str
    compare_branch: str
    channel: TapChannel
    method: str
    endpoint: str
    correlation_id: str | None = None
    base_status: int | None = None
    compare_status: int | None = None
    base_latency_ms: float = 0.0
    compare_latency_ms: float = 0.0
    latency_diff_ms: float = 0.0
    has_divergence: bool = False
    status_mismatch: bool = False
    diffs: list[FieldDiff] = Field(default_factory=list)
    base_text: str | None = None
    compare_text: str | None = None
    base_payload: Any = None
    compare_payload: Any = None
    ignored_keys: list[str] = Field(default_factory=list)
    timestamp: str


class ReplayRequest(BaseModel):
    method: Literal["GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"] = "GET"
    path: str = Field(default="/", min_length=1, max_length=2048)
    headers: dict[str, str] = Field(default_factory=dict)
    body: Any = None
    target: Literal["primary", "api"] = "primary"

    @model_validator(mode="after")
    def _validate_bounds(self) -> "ReplayRequest":
        if len(self.headers) > 32:
            raise ValueError("At most 32 replay headers may be supplied.")
        for k, v in self.headers.items():
            if len(str(k)) > 128 or len(str(v)) > 4096:
                raise ValueError("Replay header name/value exceeds maximum allowed length.")
        if self.body is not None:
            encoded = self.body.encode("utf-8") if isinstance(self.body, str) else json.dumps(self.body).encode("utf-8")
            if len(encoded) > 65536:
                raise ValueError("Replay body exceeds maximum 65536 byte limit.")
        return self


class IgnoreKeysRequest(BaseModel):
    keys: list[str] = Field(default_factory=list)


class IgnoreKeysResponse(BaseModel):
    session_id: str
    keys: list[str]


class StreamEnvelope(BaseModel):
    type: Literal["log", "status", "service_health", "runtime_delta", "resource_metrics"]
    branch: str
    service: str | None = None
    timestamp: str
    payload: Any
    seq: int | None = None


class ExtendSessionResponse(BaseModel):
    session_id: str
    expires_at: str
    max_expires_at: str
    idle_ttl_minutes: int
    extended_count: int


class SystemHealthResponse(BaseModel):
    status: Literal["ok", "degraded"]
    redis: str
    docker: str
    sandbox_runtime: str
    require_gvisor: bool
    gvisor_available: bool
    docker_runtimes: list[str] = Field(default_factory=list)
    prewarmed_images: list[str] = Field(default_factory=list)
    public_scheme: str = "http"
    base_domain: str = "localtest.me"
    active_sessions: int = 0
    max_active_sessions: int = 8
    rate_limit_sessions_per_hour: int = 5
    active_branch_containers: int = 0
    disk_path: str
    disk_total_gb: float
    disk_used_gb: float
    disk_free_gb: float
    disk_used_percent: float
    disk_gc_threshold_percent: int
    last_gc_at: str | None = None
    last_gc_summary: str | None = None
    idle_ttl_minutes: int
    max_lifetime_minutes: int


class HealthResponse(BaseModel):
    status: str
    redis: str
    docker: str
    max_concurrent_builds: int
    sandbox_ttl_minutes: int
    sandbox_runtime: str = "runsc"
    require_gvisor: bool = True
    gvisor_available: bool = False
    public_scheme: str = "http"
    base_domain: str = "localtest.me"
    max_active_sessions: int = 8
    rate_limit_sessions_per_hour: int = 5


class DemoPreset(BaseModel):
    id: str
    title: str
    description: str = ""
    repo_url: str
    base_branch: str = "main"
    compare_branch: str | None = None
    tags: list[str] = Field(default_factory=list)


class SnapshotRecord(BaseModel):
    snapshot_id: str
    session_id: str
    owner_id: str = "system"
    is_public: bool = False
    share_token: str | None = None
    expires_at: str | None = None
    repo_url: str
    owner: str
    repo_name: str
    base_branch: str
    compare_branch: str | None = None
    base_sha: str | None = None
    compare_sha: str | None = None
    detected_stack: DetectedStack | None = None
    diff_summary: DiffResponse | None = None
    deltas: list[RuntimeDeltaEvent] = Field(default_factory=list)
    services: list[ServiceHealth] = Field(default_factory=list)
    created_at: str


class CreateSnapshotRequest(BaseModel):
    is_public: bool = False
    acknowledge_redaction: bool = True


class CreateSnapshotResponse(BaseModel):
    snapshot_id: str
    share_url: str
    is_public: bool = False
    expires_at: str | None = None
    created_at: str


class SnapshotSummary(BaseModel):
    snapshot_id: str
    session_id: str
    repo_url: str
    owner: str
    repo_name: str
    base_branch: str
    compare_branch: str | None = None
    is_public: bool = False
    expires_at: str | None = None
    created_at: str


class PaginatedSnapshotsResponse(BaseModel):
    items: list[SnapshotSummary] = Field(default_factory=list)
    total: int = 0
    limit: int = 20
    offset: int = 0


class DeleteSnapshotResponse(BaseModel):
    snapshot_id: str
    deleted: bool = True


class PaginatedLogsResponse(BaseModel):
    session_id: str
    events: list[dict[str, Any]] = Field(default_factory=list)
    total_returned: int = 0
    has_more: bool = False
    next_after_seq: int = 0


class AuthLoginRequest(BaseModel):
    access_key: str = Field(default="", max_length=512)
    username: str = Field(default="", max_length=64)
    mode: Literal["passcode", "local_dev"] = "passcode"


class AuthConfigResponse(BaseModel):
    auth_required: bool = True
    allow_insecure_local: bool = False
    passcode_enabled: bool = True
    preview_domain: str = "localtest.me"


class AuthUserResponse(BaseModel):
    authenticated: bool
    user_id: str
    role: Literal["user", "admin"]
    scopes: list[str] = Field(default_factory=list)
    csrf_token: str = ""
    token: str | None = None


def _default_ws_scopes() -> list[Literal["stream", "terminal"]]:
    return ["stream"]


class WsTokenRequest(BaseModel):
    scopes: list[Literal["stream", "terminal"]] = Field(default_factory=_default_ws_scopes)


class WsTokenResponse(BaseModel):
    session_id: str
    token: str
    scopes: list[str]
    expires_at: int


class RelaunchSnapshotResponse(BaseModel):
    snapshot_id: str
    session_id: str
    preview_url: str
    preview_urls: list[str] = Field(default_factory=list)
    session: SandboxSession


class RateLimitStatus(BaseModel):
    limit: int
    remaining: int
    reset_seconds: int
    active_sessions: int
    max_active_sessions: int
    bypassed: bool = False


def sanitize_instance_for_client(inst: BranchInstance, *, include_internals: bool = False) -> BranchInstance:
    term_ready = inst.terminal_available or (inst.status == "running" and bool(inst.container_id))
    if include_internals:
        return inst.model_copy(update={"terminal_available": term_ready})
    return inst.model_copy(
        update={
            "container_id": None,
            "tap_container_id": None,
            "network_name": "isolated",
            "terminal_available": term_ready,
        }
    )


def sanitize_session_for_client(session: SandboxSession, *, include_internals: bool = False) -> SandboxSession:
    sanitized_instances = [
        sanitize_instance_for_client(inst, include_internals=include_internals)
        for inst in session.instances
    ]
    if include_internals:
        return session.model_copy(update={"instances": sanitized_instances})
    return session.model_copy(
        update={
            "owner_id": "redacted",
            "instances": sanitized_instances,
        }
    )


def sanitize_snapshot_for_client(record: SnapshotRecord, *, include_owner: bool = False) -> SnapshotRecord:
    if include_owner:
        return record
    return record.model_copy(update={"owner_id": "redacted", "share_token": None})
