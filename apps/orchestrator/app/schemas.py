import json
import re
from pathlib import PurePosixPath
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

_SAFE_ENV_KEY_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]{0,127}$")
_RESERVED_SECRET_KEYS: frozenset[str] = frozenset(
    {
        "LD_PRELOAD",
        "LD_LIBRARY_PATH",
        "LD_AUDIT",
        "PATH",
        "HOME",
        "SHELL",
        "HISTFILE",
        "TMUX_TMPDIR",
        "DOCKER_HOST",
        "WORKSPACE_CRED_TOKEN",
        "GIT_CONFIG_GLOBAL",
        "GIT_CONFIG_SYSTEM",
        "GIT_CONFIG_NOSYSTEM",
        "GIT_ASKPASS",
        "GIT_SSH_COMMAND",
        "HTTP_PROXY",
        "HTTPS_PROXY",
        "NO_PROXY",
    }
)
_SAFE_APT_PKG_RE = re.compile(r"^[a-z0-9][a-z0-9+.-]{0,63}$")


def validate_env_mapping(
    values: dict[str, str],
    *,
    max_keys: int = 64,
    label: str = "env_overrides",
    block_reserved: bool = False,
) -> dict[str, str]:
    if len(values) > max_keys:
        raise ValueError(f"At most {max_keys} {label} keys are supported.")
    cleaned: dict[str, str] = {}
    for k, v in values.items():
        ks = str(k).strip()
        vs = str(v)
        if not _SAFE_ENV_KEY_RE.match(ks):
            raise ValueError(f"Invalid environment variable name '{ks}'.")
        if block_reserved and (ks.upper() in _RESERVED_SECRET_KEYS or ks.upper().startswith("BRANCHBOX_")):
            raise ValueError(f"Environment variable name '{ks}' is reserved by BranchBox.")
        if "\x00" in vs or "\n" in vs or len(vs) > 4096:
            raise ValueError(f"Value for env key '{ks}' contains disallowed newlines or exceeds 4096 chars.")
        cleaned[ks] = vs
    return cleaned
SUPPORTED_APT_ALLOWLIST: frozenset[str] = frozenset(
    {
        "build-essential",
        "ca-certificates",
        "cmake",
        "curl",
        "ffmpeg",
        "git",
        "imagemagick",
        "libpq-dev",
        "libsndfile1",
        "libsqlite3-dev",
        "libssl-dev",
        "libvips",
        "libxml2-dev",
        "libxslt1-dev",
        "make",
        "pkg-config",
        "poppler-utils",
        "postgresql-client",
        "python3-dev",
        "socat",
        "sqlite3",
        "tesseract-ocr",
        "unzip",
        "wget",
        "zlib1g-dev",
    }
)


def validate_safe_relpath(raw: str | None, *, field_name: str = "path", allow_dot: bool = True) -> str | None:
    """Validate that a user-provided repo path stays strictly relative and free of '..'."""
    if raw is None:
        return None
    cleaned = raw.strip().replace("\\", "/")
    if not cleaned:
        return "." if allow_dot else None
    if cleaned.startswith("/") or "\x00" in cleaned:
        raise ValueError(f"{field_name} must be a relative path inside the repository.")
    parts = PurePosixPath(cleaned).parts
    if any(p == ".." for p in parts):
        raise ValueError(f"{field_name} must not contain parent traversal ('..').")
    norm = "/".join(p for p in parts if p not in {"", "."})
    if not norm:
        if allow_dot:
            return "."
        raise ValueError(f"{field_name} cannot be empty.")
    return norm

def validate_healthcheck_path(raw: str | None) -> str:
    """Validate and normalize an HTTP healthcheck path (always starts with '/')."""
    if raw is None:
        return "/"
    cleaned = raw.strip()
    if not cleaned:
        return "/"
    if any(ch.isspace() or ord(ch) < 32 for ch in cleaned) or "\x00" in cleaned:
        raise ValueError("healthcheck_path must not contain whitespace or control characters.")
    if ".." in PurePosixPath(cleaned).parts:
        raise ValueError("healthcheck_path must not contain '..'.")
    if not cleaned.startswith("/"):
        cleaned = f"/{cleaned}"
    return cleaned


def _clean_optional_cmd(raw: str | None, *, field_name: str = "command") -> str | None:
    if raw is None:
        return None
    if "\x00" in raw:
        raise ValueError(f"{field_name} contains disallowed NUL bytes.")
    cleaned = raw.strip()
    return cleaned or None


def _clean_optional_relpath(raw: str | None, *, field_name: str, allow_dot: bool = True) -> str | None:
    if raw is None:
        return None
    if not raw.strip():
        return None
    return validate_safe_relpath(raw, field_name=field_name, allow_dot=allow_dot)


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

ResourceProfile = Literal["small", "standard", "large", "ml", "polyglot_ml"]
PreviewMode = Literal["fast", "production"]
DeployMode = Literal["manual", "auto"]
ManualRuntime = Literal["node20", "python312", "polyglot", "static", "dockerfile"]
SourceMode = Literal["git", "workspace"]
HostingMode = Literal["scale_to_zero", "always_on"]
ServiceType = Literal["web", "static", "worker"]
BuildMode = Literal[
    "manual",
    "standard",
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


BackingServiceKind = Literal["postgres", "mysql", "redis", "mongo"]
CompatTier = Literal["A", "B", "C"]


class BackingServiceConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    kind: BackingServiceKind
    version: str | None = Field(default=None, max_length=32)
    database: str | None = Field(default=None, max_length=64, pattern=r"^[a-zA-Z0-9_-]+$")
    env_var: str | None = Field(default=None, max_length=64, pattern=r"^[A-Z_][A-Z0-9_]*$")


class HealthcheckConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    path: str = Field(default="/", min_length=1, max_length=256)
    port: int | None = Field(default=None, ge=1, le=65535)
    expected_status: list[int] = Field(default_factory=lambda: [200, 201, 204, 301, 302, 304, 307, 308])
    timeout_seconds: int = Field(default=90, ge=5, le=600)
    tcp_only: bool = False

    @field_validator("path")
    @classmethod
    def _validate_path(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned.startswith("/"):
            cleaned = f"/{cleaned}"
        return cleaned


class DetectedStack(BaseModel):
    mode: BuildMode = "nixpacks"
    resource_profile: ResourceProfile = "standard"
    source: Literal[
        "branchbox_yml",
        "compose",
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
    has_prisma: bool = False
    node_package_manager: Literal["npm", "pnpm", "yarn"] = "npm"
    node_workdir: str = "."
    node_install_dir: str = "."
    node_is_monorepo: bool = False
    node_has_build_script: bool = False
    node_root_has_build_script: bool = False
    preview_mode: PreviewMode = "production"
    python_tool: Literal["pip", "uv", "poetry"] = "pip"
    python_version_hint: str = "3.12"
    python_requirements_files: list[str] = Field(default_factory=list)
    python_editable_packages: list[str] = Field(default_factory=list)
    inferred_python_packages: list[str] = Field(default_factory=list)
    runtime_versions: dict[str, str] = Field(default_factory=dict)
    has_compose_file: bool = False
    compose_services_count: int = 0
    static_root: str = "."
    root_subdir: str = "."
    dockerfile_path: str | None = None
    dockerfile_exposed_ports: list[int] = Field(default_factory=list)
    needs_writable_workspace: bool = False
    use_workspace_copy: bool = False
    writable_paths: list[str] = Field(default_factory=list)
    has_env_example: bool = False
    hydrated_env_keys: list[str] = Field(default_factory=list)
    apt_pkgs: list[str] = Field(default_factory=list)
    setup_cmd: str | None = None
    install_cmd: str | None = None
    migrate_cmd: str | None = None
    seed_cmd: str | None = None
    output_dir: str | None = None
    static_spa_output_dir: str | None = None
    service_type: ServiceType = "web"
    uses_sqlite: bool = False
    strip_amd64_platform: bool = False
    declared_backing_services: list[BackingServiceConfig] = Field(default_factory=list)
    healthcheck: HealthcheckConfig | None = None
    startup_timeout_seconds: int | None = None
    loopback_forwarder: bool = True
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


class BackingServiceHealth(BaseModel):
    kind: BackingServiceKind
    container_id: str | None = None
    running: bool = False
    ready: bool = False
    detail: str = ""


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


class StageTimings(BaseModel):
    started_at: str | None = None
    completed_at: str | None = None
    preflight_ms: float | None = None
    clone_ms: float | None = None
    detect_ms: float | None = None
    backing_ms: float | None = None
    build_queue_ms: float | None = None
    build_ms: float | None = None
    image_load_ms: float | None = None
    migrate_ms: float | None = None
    container_start_ms: float | None = None
    health_probe_ms: float | None = None
    time_to_first_log_ms: float | None = None
    time_to_running_ms: float | None = None
    total_ms: float | None = None
    build_cache_hit: bool = False
    build_deduped: bool = False
    clone_cache_hit: bool = False
    registry_cache_hit: bool = False
    build_key: str | None = None
    stages_ms: dict[str, float] = Field(default_factory=dict)


class DiagnosticDetail(BaseModel):
    error_code: str
    failing_stage: str = "provision"
    category: Literal["user_actionable", "repo_config", "platform", "capacity", "cancelled"] = "repo_config"
    summary: str = ""
    suggested_action: str = ""
    retryable_with_overrides: bool = False
    log_tail: list[str] = Field(default_factory=list)
    code: str = ""
    title: str = ""
    cause: str = ""
    file: str | None = None
    line: int | None = None
    fix: str = ""


class ServiceOverride(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(..., min_length=1, max_length=64, pattern=r"^[a-z0-9][a-z0-9_-]*$")
    cmd: str = Field(..., min_length=1, max_length=1024)
    cwd: str = Field(default=".", max_length=256)
    build_cmd: str | None = Field(default=None, max_length=1024)
    port: int | None = Field(default=None, ge=1, le=65535)
    is_primary_web: bool = False

    @field_validator("cwd")
    @classmethod
    def _validate_cwd(cls, value: str) -> str:
        norm = validate_safe_relpath(value, field_name="service.cwd", allow_dot=True)
        return norm or "."


class SessionOverrides(BaseModel):
    model_config = ConfigDict(extra="forbid")

    root_subdir: str | None = Field(default=None, max_length=256)
    selected_apps: list[str] = Field(default_factory=list, max_length=8)
    dockerfile_path: str | None = Field(default=None, max_length=256)
    framework_preset: str | None = Field(default=None, max_length=64)
    service_type: ServiceType | None = None
    install_cmd: str | None = Field(default=None, max_length=1024)
    build_cmd: str | None = Field(default=None, max_length=1024)
    start_cmd: str | None = Field(default=None, max_length=1024)
    output_dir: str | None = Field(default=None, max_length=256)
    strip_amd64_platform: bool | None = None
    migrate_cmd: str | None = Field(default=None, max_length=1024)
    seed_cmd: str | None = Field(default=None, max_length=1024)
    setup_cmd: str | None = Field(default=None, max_length=1024)
    port: int | None = Field(default=None, ge=1, le=65535)
    resource_profile: ResourceProfile | None = None
    preview_mode: PreviewMode | None = None
    startup_timeout_seconds: int | None = Field(default=None, ge=10, le=600)
    loopback_forwarder: bool = True
    backing_services: list[BackingServiceKind | BackingServiceConfig] = Field(default_factory=list, max_length=6)
    healthcheck: HealthcheckConfig | None = None
    apt_pkgs: list[str] = Field(default_factory=list, max_length=16)
    env_overrides: dict[str, str] = Field(default_factory=dict)
    services: list[ServiceOverride] = Field(default_factory=list, max_length=8)
    allow_submodules: bool = False
    allow_lfs: bool = False
    deploy_mode: DeployMode | None = None
    runtime: ManualRuntime | None = None
    healthcheck_path: str | None = Field(default=None, max_length=255)
    source_mode: SourceMode | None = None

    @field_validator("deploy_mode", mode="before")
    @classmethod
    def _coerce_deploy_mode(cls, value: Any) -> str | None:
        if value is None:
            return None
        return "manual"

    @field_validator("healthcheck_path")
    @classmethod
    def _validate_hc_path(cls, value: str | None) -> str | None:
        if value is None:
            return None
        return validate_healthcheck_path(value)

    @field_validator("root_subdir", "dockerfile_path", "output_dir")
    @classmethod
    def _validate_paths(cls, value: str | None, info: Any) -> str | None:
        return validate_safe_relpath(
            value,
            field_name=str(info.field_name),
            allow_dot=(info.field_name in {"root_subdir", "output_dir"}),
        )

    @field_validator("selected_apps")
    @classmethod
    def _validate_selected_apps(cls, values: list[str]) -> list[str]:
        out: list[str] = []
        for v in values:
            norm = validate_safe_relpath(v, field_name="selected_apps", allow_dot=True)
            if norm and norm not in out:
                out.append(norm)
        return out

    @field_validator("apt_pkgs")
    @classmethod
    def _validate_apt_pkgs(cls, values: list[str]) -> list[str]:
        cleaned: list[str] = []
        for pkg in values:
            p = pkg.strip().lower()
            if not p:
                continue
            if not _SAFE_APT_PKG_RE.match(p) or p not in SUPPORTED_APT_ALLOWLIST:
                raise ValueError(
                    f"Package '{pkg}' is not in the BranchBox apt_pkgs allowlist."
                )
            if p not in cleaned:
                cleaned.append(p)
        return cleaned

    @field_validator("env_overrides")
    @classmethod
    def _validate_env_overrides(cls, values: dict[str, str]) -> dict[str, str]:
        return validate_env_mapping(values, max_keys=64, label="env_overrides")


class ManualEnvVarItem(BaseModel):
    key: str = Field(..., min_length=1, max_length=128)
    value: str = Field(default="", max_length=4096)


class ManualDeployConfig(BaseModel):
    """Unified 100%-manual configuration contract across Projects, Deploys, Sessions, and MCP."""

    deploy_mode: Literal["manual"] = "manual"
    runtime: ManualRuntime
    root_directory: str = Field(default=".", max_length=255)
    install_command: str | None = Field(default=None, max_length=1024)
    build_command: str | None = Field(default=None, max_length=1024)
    start_command: str | None = Field(default=None, max_length=1024)
    output_directory: str | None = Field(default=None, max_length=255)
    dockerfile_path: str | None = Field(default="Dockerfile", max_length=255)
    app_port: int = Field(default=3000, ge=1, le=65535)
    healthcheck_path: str = Field(default="/", max_length=255)
    env_vars: dict[str, str] = Field(default_factory=dict)
    branch: str = Field(default="main", min_length=1, max_length=255)
    source_mode: SourceMode = "git"
    hosting_mode: HostingMode = "scale_to_zero"
    idle_sleep_minutes: int = Field(default=15, ge=1, le=1440)
    auto_deploy_on_push: bool = False

    @field_validator("deploy_mode", mode="before")
    @classmethod
    def _normalize_deploy_mode(cls, value: Any) -> Literal["manual"]:
        if value is not None and str(value).strip().lower() not in {"", "manual", "auto"}:
            raise ValueError("deploy_mode must be 'manual'.")
        return "manual"

    @field_validator("root_directory")
    @classmethod
    def _validate_root_directory(cls, value: str) -> str:
        return validate_safe_relpath(value, field_name="root_directory", allow_dot=True) or "."

    @field_validator("output_directory", "dockerfile_path")
    @classmethod
    def _validate_optional_paths(cls, value: str | None, info: Any) -> str | None:
        fname = str(info.field_name)
        return _clean_optional_relpath(value, field_name=fname, allow_dot=(fname == "output_directory"))

    @field_validator("install_command", "build_command", "start_command")
    @classmethod
    def _validate_cmds(cls, value: str | None, info: Any) -> str | None:
        return _clean_optional_cmd(value, field_name=str(info.field_name))

    @field_validator("healthcheck_path")
    @classmethod
    def _validate_healthcheck(cls, value: str) -> str:
        return validate_healthcheck_path(value)

    @field_validator("branch")
    @classmethod
    def _validate_branch(cls, value: str) -> str:
        clean = (value or "").strip()
        if not clean:
            raise ValueError("branch cannot be empty.")
        return clean[:255]

    @field_validator("env_vars", mode="before")
    @classmethod
    def _validate_env_vars(cls, value: Any) -> dict[str, str]:
        if value is None:
            return {}
        raw_map: dict[str, str] = {}
        if isinstance(value, dict):
            raw_map = {str(k): str(v) for k, v in value.items()}
        elif isinstance(value, list):
            for entry in value:
                if isinstance(entry, ManualEnvVarItem):
                    raw_map[entry.key] = entry.value
                elif isinstance(entry, dict) and "key" in entry:
                    raw_map[str(entry["key"])] = str(entry.get("value", ""))
                else:
                    raise ValueError("env_vars list entries must contain 'key' and 'value'.")
        else:
            raise ValueError("env_vars must be a mapping or list of {key, value} items.")
        return validate_env_mapping(raw_map, max_keys=64, label="env_vars")

    @field_validator("auto_deploy_on_push", mode="before")
    @classmethod
    def _normalize_auto_deploy(cls, value: Any) -> bool:
        return bool(value)

    @model_validator(mode="after")
    def _enforce_runtime_requirements(self) -> "ManualDeployConfig":
        if self.runtime in {"node20", "python312", "polyglot"} and not self.start_command:
            raise ValueError(f"start_command is required for manual '{self.runtime}' deployments.")
        if self.runtime == "static":
            if "output_directory" in self.model_fields_set and not self.output_directory:
                raise ValueError("output_directory is required when runtime is 'static' (use '.' for plain HTML).")
            if not self.output_directory:
                self.output_directory = "dist"
            self.start_command = None
        elif self.runtime == "dockerfile":
            self.start_command = None
            if not self.dockerfile_path:
                self.dockerfile_path = "Dockerfile"
        return self

    def to_session_overrides(self, existing: SessionOverrides | None = None) -> SessionOverrides:
        base_env = dict(existing.env_overrides) if existing else {}
        base_env.update(self.env_vars)
        updates: dict[str, Any] = {
            "deploy_mode": "manual",
            "runtime": self.runtime,
            "root_subdir": None if self.root_directory == "." else self.root_directory,
            "install_cmd": self.install_command,
            "build_cmd": self.build_command,
            "start_cmd": self.start_command,
            "output_dir": self.output_directory,
            "dockerfile_path": self.dockerfile_path if self.runtime == "dockerfile" else None,
            "port": self.app_port,
            "healthcheck_path": self.healthcheck_path,
            "source_mode": self.source_mode,
            "env_overrides": base_env,
        }
        if existing is not None:
            return existing.model_copy(update=updates)
        return SessionOverrides(**updates)


def manual_config_from_overrides(
    overrides: SessionOverrides,
    *,
    branch: str = "main",
    source_mode: SourceMode = "git",
) -> ManualDeployConfig:
    """Resolve and strictly validate ManualDeployConfig from SessionOverrides."""
    runtime: ManualRuntime | None = overrides.runtime
    if runtime is None:
        if overrides.service_type == "static" or overrides.output_dir is not None:
            runtime = "static"
        elif overrides.dockerfile_path:
            runtime = "dockerfile"
        elif overrides.start_cmd:
            runtime = "node20"
    if runtime is None:
        raise ValueError(
            "Explicit manual runtime is required (node20, python312, polyglot, static, or dockerfile)."
        )
    hc_path = overrides.healthcheck_path or (
        overrides.healthcheck.path if overrides.healthcheck is not None else "/"
    )
    payload: dict[str, Any] = {
        "deploy_mode": "manual",
        "runtime": runtime,
        "root_directory": overrides.root_subdir or ".",
        "install_command": overrides.install_cmd,
        "build_command": overrides.build_cmd,
        "start_command": overrides.start_cmd,
        "dockerfile_path": overrides.dockerfile_path or "Dockerfile",
        "app_port": overrides.port or 3000,
        "healthcheck_path": hc_path,
        "env_vars": dict(overrides.env_overrides),
        "branch": branch or "main",
        "source_mode": overrides.source_mode or source_mode,
    }
    if overrides.output_dir is not None or runtime == "static":
        payload["output_directory"] = overrides.output_dir
    return ManualDeployConfig.model_validate(payload)


class CreateSessionRequest(BaseModel):
    repo_url: str = Field(..., min_length=1, max_length=512)
    branches: list[str] = Field(default_factory=list)
    branch: str | None = Field(default=None, max_length=255)
    overrides: SessionOverrides | None = None
    manual_config: ManualDeployConfig | None = None
    runtime: ManualRuntime | None = None
    root_directory: str | None = Field(default=None, max_length=255)
    install_command: str | None = Field(default=None, max_length=1024)
    build_command: str | None = Field(default=None, max_length=1024)
    start_command: str | None = Field(default=None, max_length=1024)
    output_directory: str | None = Field(default=None, max_length=255)
    dockerfile_path: str | None = Field(default=None, max_length=255)
    app_port: int | None = Field(default=None, ge=1, le=65535)
    healthcheck_path: str | None = Field(default=None, max_length=255)
    env_vars: dict[str, str] | list[ManualEnvVarItem] | None = None
    source_mode: SourceMode | None = None
    allow_tier_c: bool = True

    @model_validator(mode="after")
    def _normalize_and_validate_manual(self) -> "CreateSessionRequest":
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

        if self.manual_config is not None:
            self.overrides = self.manual_config.to_session_overrides(self.overrides)
            return self

        if self.runtime is not None:
            cfg_payload: dict[str, Any] = {
                "runtime": self.runtime,
                "root_directory": self.root_directory or (self.overrides.root_subdir if self.overrides else None) or ".",
                "install_command": self.install_command if self.install_command is not None else (self.overrides.install_cmd if self.overrides else None),
                "build_command": self.build_command if self.build_command is not None else (self.overrides.build_cmd if self.overrides else None),
                "start_command": self.start_command if self.start_command is not None else (self.overrides.start_cmd if self.overrides else None),
                "dockerfile_path": self.dockerfile_path or (self.overrides.dockerfile_path if self.overrides else None) or "Dockerfile",
                "app_port": self.app_port or (self.overrides.port if self.overrides else None) or 3000,
                "healthcheck_path": self.healthcheck_path or (self.overrides.healthcheck_path if self.overrides else None) or "/",
                "env_vars": self.env_vars if self.env_vars is not None else (dict(self.overrides.env_overrides) if self.overrides else {}),
                "branch": cleaned[0],
                "source_mode": self.source_mode or (self.overrides.source_mode if self.overrides else None) or "git",
            }
            if self.output_directory is not None or (self.overrides and self.overrides.output_dir is not None):
                cfg_payload["output_directory"] = self.output_directory if self.output_directory is not None else self.overrides.output_dir
            self.manual_config = ManualDeployConfig.model_validate(cfg_payload)
            self.overrides = self.manual_config.to_session_overrides(self.overrides)
            return self

        if self.overrides is not None:
            self.manual_config = manual_config_from_overrides(
                self.overrides,
                branch=cleaned[0],
                source_mode=self.source_mode or "git",
            )
            self.overrides = self.manual_config.to_session_overrides(self.overrides)
            return self

        raise ValueError(
            "Manual configuration (manual_config or runtime + start_command) is required to launch a session."
        )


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
    diagnostic: DiagnosticDetail | None = None
    timings: StageTimings | None = None
    backing_services: list[str] = Field(default_factory=list)
    backing_service_status: list[BackingServiceHealth] = Field(default_factory=list)
    effective_config_source: str | None = None
    auto_heals: list[str] = Field(default_factory=list)
    source_type: Literal["git", "upload"] = "git"
    project_name: str | None = None
    upload_file_count: int | None = None
    upload_size_bytes: int | None = None
    persistent_project_id: str | None = None
    workspace_volume_name: str | None = None


class SandboxSession(BaseModel):
    session_id: str
    owner_id: str = "system"
    source_type: Literal["git", "upload"] = "git"
    project_name: str | None = None
    upload_file_count: int | None = None
    upload_size_bytes: int | None = None
    persistent_project_id: str | None = None
    workspace_volume_name: str | None = None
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
    timings: StageTimings | None = None
    overrides_configured: bool = False
    override_root_subdir: str | None = None
    manual_config: ManualDeployConfig | None = None


class InspectRepoRequest(BaseModel):
    repo_url: str = Field(..., min_length=1, max_length=512)
    branch: str | None = Field(default=None, max_length=255)
    overrides: SessionOverrides | None = None


class MonorepoAppCandidate(BaseModel):
    path: str
    name: str
    language: str = "unknown"
    port: int | None = None
    framework: str | None = None
    start_cmd: str | None = None


class CompatibilityReport(BaseModel):
    repo_url: str
    provider: str = "github"
    owner: str
    repo_name: str
    branch: str
    commit_sha: str | None = None
    tier: CompatTier = "A"
    confidence: float = Field(default=0.9, ge=0.0, le=1.0)
    detected_mode: BuildMode = "nixpacks"
    languages: list[str] = Field(default_factory=list)
    runtime_versions: dict[str, str] = Field(default_factory=dict)
    services: list[ServiceSpec] = Field(default_factory=list)
    monorepo_apps: list[MonorepoAppCandidate] = Field(default_factory=list)
    suggested_ports: list[int] = Field(default_factory=list)
    backing_services: list[str] = Field(default_factory=list)
    hydrated_env_keys: list[str] = Field(default_factory=list)
    missing_env_keys: list[str] = Field(default_factory=list)
    has_branchbox_yml: bool = False
    has_dockerfile: bool = False
    has_compose_file: bool = False
    unsupported_reasons: list[str] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)
    suggested_overrides: dict[str, Any] = Field(default_factory=dict)
    estimated_cold_build_seconds: tuple[int, int] = (20, 60)
    estimated_warm_build_seconds: tuple[int, int] = (5, 20)
    cached: bool = False
    error_code: str | None = None


class RetrySessionRequest(BaseModel):
    overrides: SessionOverrides | None = None
    manual_config: ManualDeployConfig | None = None
    runtime: ManualRuntime | None = None
    root_directory: str | None = Field(default=None, max_length=255)
    install_command: str | None = Field(default=None, max_length=1024)
    build_command: str | None = Field(default=None, max_length=1024)
    start_command: str | None = Field(default=None, max_length=1024)
    output_directory: str | None = Field(default=None, max_length=255)
    dockerfile_path: str | None = Field(default=None, max_length=255)
    app_port: int | None = Field(default=None, ge=1, le=65535)
    healthcheck_path: str | None = Field(default=None, max_length=255)
    env_vars: dict[str, str] | list[ManualEnvVarItem] | None = None
    source_mode: SourceMode | None = None
    branches: list[str] | None = None

    @model_validator(mode="after")
    def _normalize_retry_manual(self) -> "RetrySessionRequest":
        if self.manual_config is not None:
            self.overrides = self.manual_config.to_session_overrides(self.overrides)
            return self
        if self.runtime is not None:
            cfg_payload: dict[str, Any] = {
                "runtime": self.runtime,
                "root_directory": self.root_directory or (self.overrides.root_subdir if self.overrides else None) or ".",
                "install_command": self.install_command if self.install_command is not None else (self.overrides.install_cmd if self.overrides else None),
                "build_command": self.build_command if self.build_command is not None else (self.overrides.build_cmd if self.overrides else None),
                "start_command": self.start_command if self.start_command is not None else (self.overrides.start_cmd if self.overrides else None),
                "dockerfile_path": self.dockerfile_path or (self.overrides.dockerfile_path if self.overrides else None) or "Dockerfile",
                "app_port": self.app_port or (self.overrides.port if self.overrides else None) or 3000,
                "healthcheck_path": self.healthcheck_path or (self.overrides.healthcheck_path if self.overrides else None) or "/",
                "env_vars": self.env_vars if self.env_vars is not None else (dict(self.overrides.env_overrides) if self.overrides else {}),
                "source_mode": self.source_mode or (self.overrides.source_mode if self.overrides else None) or "git",
            }
            if self.output_directory is not None or (self.overrides and self.overrides.output_dir is not None):
                cfg_payload["output_directory"] = self.output_directory if self.output_directory is not None else self.overrides.output_dir
            self.manual_config = ManualDeployConfig.model_validate(cfg_payload)
            self.overrides = self.manual_config.to_session_overrides(self.overrides)
        elif self.overrides is not None and (
            self.overrides.runtime is not None
            or self.overrides.start_cmd is not None
            or self.overrides.dockerfile_path is not None
            or self.overrides.output_dir is not None
        ):
            self.manual_config = manual_config_from_overrides(
                self.overrides,
                branch=(self.branches[0] if self.branches else "main"),
                source_mode=self.source_mode or "git",
            )
            self.overrides = self.manual_config.to_session_overrides(self.overrides)
        return self


class PrewarmResponse(BaseModel):
    status: str = "ok"
    prewarmed_images: list[str] = Field(default_factory=list)
    warm_pool_ready: int = 0
    details: list[str] = Field(default_factory=list)


class AdminTestEmailRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    to: str | None = Field(default=None, max_length=320)
    subject: str | None = Field(default=None, max_length=200)
    message: str | None = Field(default=None, max_length=2000)


class AdminTestEmailResponse(BaseModel):
    ok: bool = True
    sent: bool = False
    skipped: bool = False
    to: str
    from_email: str
    reply_to: str | None = None
    detail: str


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
    type: Literal["log", "status", "service_health", "runtime_delta", "resource_metrics", "timing"]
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
    mode: Literal["passcode", "local_dev", "guest"] = "passcode"


class AuthConfigResponse(BaseModel):
    auth_required: bool = True
    public_access_enabled: bool = True
    allow_insecure_local: bool = False
    passcode_enabled: bool = True
    preview_domain: str = "localtest.me"
    github_oauth_enabled: bool = False


class AuthUserResponse(BaseModel):
    authenticated: bool
    user_id: str
    role: Literal["user", "admin"]
    scopes: list[str] = Field(default_factory=list)
    csrf_token: str = ""
    token: str | None = None
    username: str | None = None
    display_name: str | None = None
    avatar_url: str | None = None
    email: str | None = None
    auth_provider: str | None = None


class ApiTokenCreateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(..., min_length=1, max_length=128)

    @field_validator("name")
    @classmethod
    def _validate_name(cls, value: str) -> str:
        clean = value.strip()
        if not clean:
            raise ValueError("Token name cannot be blank.")
        return clean


class ApiTokenItem(BaseModel):
    id: str
    name: str
    prefix: str
    created_at: str
    last_used_at: str | None = None
    is_revoked: bool = False


class ApiTokenCreateResponse(BaseModel):
    token: str
    item: ApiTokenItem


class ApiTokenListResponse(BaseModel):
    items: list[ApiTokenItem] = Field(default_factory=list)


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


WorkspaceStatus = Literal["stopped", "starting", "running", "sleeping", "error"]


_SAFE_SVC_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,62}$")
_SAFE_ROUTE_PREFIX_RE = re.compile(r"^/[A-Za-z0-9/_-]{0,127}$")


def validate_safe_route_prefix(value: str | None) -> str | None:
    if value is None:
        return None
    cleaned = value.strip()
    if not cleaned:
        return None
    if not cleaned.startswith("/"):
        cleaned = f"/{cleaned}"
    if ".." in cleaned or "?" in cleaned or "#" in cleaned or not _SAFE_ROUTE_PREFIX_RE.match(cleaned):
        raise ValueError(f"Invalid route_prefix '{value}'. Must look like '/' or '/api'.")
    if len(cleaned) > 1 and cleaned.endswith("/"):
        cleaned = cleaned.rstrip("/")
    return cleaned or "/"


class ProjectServiceInput(BaseModel):
    name: str = Field(..., min_length=1, max_length=63, pattern=r"^[a-z0-9][a-z0-9-]{0,62}$")
    root_dir: str = Field(default=".", max_length=255)
    service_type: ServiceType = "web"
    route_prefix: str | None = Field(default=None, max_length=128)
    framework_preset: str | None = Field(default=None, max_length=64)
    install_cmd: str | None = Field(default=None, max_length=1024)
    build_cmd: str | None = Field(default=None, max_length=1024)
    start_cmd: str | None = Field(default=None, max_length=1024)
    output_dir: str | None = Field(default=None, max_length=255)
    release_command: str | None = Field(default=None, max_length=1024)
    detected_port: int | None = Field(default=None, ge=1, le=65535)
    sort_order: int = Field(default=0, ge=0, le=100)

    @field_validator("root_dir", "output_dir")
    @classmethod
    def _validate_paths(cls, value: str | None, info: Any) -> str | None:
        return validate_safe_relpath(value, field_name=str(info.field_name), allow_dot=True)

    @field_validator("route_prefix")
    @classmethod
    def _validate_prefix(cls, value: str | None) -> str | None:
        return validate_safe_route_prefix(value)


class ProjectServiceResponse(BaseModel):
    id: str
    project_id: str
    name: str
    root_dir: str = "."
    service_type: ServiceType = "web"
    route_prefix: str | None = None
    framework_preset: str | None = None
    install_cmd: str | None = None
    build_cmd: str | None = None
    start_cmd: str | None = None
    output_dir: str | None = None
    release_command: str | None = None
    detected_port: int | None = None
    sort_order: int = 0


class ProjectCreateRequest(BaseModel):
    repo_url: str = Field(..., min_length=1, max_length=512)
    name: str | None = Field(default=None, max_length=120)
    branch: str | None = Field(default=None, max_length=255)
    overrides: SessionOverrides | None = None
    secrets: dict[str, str] = Field(default_factory=dict)
    auto_start: bool = False
    deploy_immediately: bool = False
    manual_config: ManualDeployConfig | None = None
    deploy_mode: Literal["manual"] = "manual"
    auto_deploy_on_push: bool = False
    runtime: ManualRuntime = "node20"
    root_directory: str = Field(default=".", max_length=255)
    install_command: str | None = Field(default=None, max_length=1024)
    build_command: str | None = Field(default=None, max_length=1024)
    start_command: str | None = Field(default=None, max_length=1024)
    output_directory: str | None = Field(default=None, max_length=255)
    dockerfile_path: str | None = Field(default="Dockerfile", max_length=255)
    app_port: int = Field(default=3000, ge=1, le=65535)
    healthcheck_path: str = Field(default="/", max_length=255)
    env_vars: dict[str, str] | list[ManualEnvVarItem] | None = None
    source_mode: SourceMode = "git"
    hosting_mode: HostingMode = "scale_to_zero"
    idle_sleep_minutes: int = Field(default=15, ge=1, le=1440)
    attach_managed_pg: bool = False
    attach_managed_redis: bool = False
    services: list[ProjectServiceInput] = Field(default_factory=list, max_length=8)

    @field_validator("deploy_mode", mode="before")
    @classmethod
    def _force_manual_create(cls, value: Any) -> Literal["manual"]:
        return "manual"

    @model_validator(mode="after")
    def _sync_manual_config(self) -> "ProjectCreateRequest":
        if self.manual_config is not None:
            mc = self.manual_config
            self.deploy_mode = "manual"
            self.runtime = mc.runtime
            self.root_directory = mc.root_directory
            self.install_command = mc.install_command
            self.build_command = mc.build_command
            self.start_command = mc.start_command
            self.output_directory = mc.output_directory
            self.dockerfile_path = mc.dockerfile_path
            self.app_port = mc.app_port
            self.healthcheck_path = mc.healthcheck_path
            self.source_mode = mc.source_mode
            self.hosting_mode = mc.hosting_mode
            self.idle_sleep_minutes = mc.idle_sleep_minutes
            if not self.branch and mc.branch:
                self.branch = mc.branch
            if mc.env_vars:
                self.secrets = {**mc.env_vars, **self.secrets}
            self.auto_deploy_on_push = False
        elif self.env_vars is not None:
            normalized_env = ManualDeployConfig._validate_env_vars(self.env_vars)
            self.secrets = {**normalized_env, **self.secrets}
        self.auto_deploy_on_push = False
        if self.deploy_immediately:
            eff_start = self.start_command if self.start_command is not None else (self.overrides.start_cmd if self.overrides else None)
            eff_root = self.root_directory or (self.overrides.root_subdir if self.overrides else None) or "."
            eff_install = self.install_command if self.install_command is not None else (self.overrides.install_cmd if self.overrides else None)
            eff_build = self.build_command if self.build_command is not None else (self.overrides.build_cmd if self.overrides else None)
            eff_output = self.output_directory if self.output_directory is not None else (self.overrides.output_dir if self.overrides else None)
            eff_df = self.dockerfile_path or (self.overrides.dockerfile_path if self.overrides else None) or "Dockerfile"
            eff_port = self.app_port or (self.overrides.port if self.overrides else None) or 3000
            ManualDeployConfig.model_validate(
                {
                    "runtime": self.runtime,
                    "root_directory": eff_root,
                    "install_command": eff_install,
                    "build_command": eff_build,
                    "start_command": eff_start,
                    "output_directory": eff_output,
                    "dockerfile_path": eff_df,
                    "app_port": eff_port,
                    "healthcheck_path": self.healthcheck_path,
                    "branch": self.branch or "main",
                    "source_mode": self.source_mode,
                    "hosting_mode": self.hosting_mode,
                    "idle_sleep_minutes": self.idle_sleep_minutes,
                }
            )
        return self

    @field_validator("root_directory")
    @classmethod
    def _validate_root_dir(cls, value: str) -> str:
        return validate_safe_relpath(value, field_name="root_directory", allow_dot=True) or "."

    @field_validator("output_directory", "dockerfile_path")
    @classmethod
    def _validate_opt_paths(cls, value: str | None, info: Any) -> str | None:
        return _clean_optional_relpath(
            value,
            field_name=str(info.field_name),
            allow_dot=(str(info.field_name) == "output_directory"),
        )

    @field_validator("install_command", "build_command", "start_command")
    @classmethod
    def _validate_cmds(cls, value: str | None, info: Any) -> str | None:
        return _clean_optional_cmd(value, field_name=str(info.field_name))

    @field_validator("healthcheck_path")
    @classmethod
    def _validate_health_path(cls, value: str) -> str:
        return validate_healthcheck_path(value)

    @field_validator("secrets")
    @classmethod
    def _validate_secrets(cls, values: dict[str, str]) -> dict[str, str]:
        return validate_env_mapping(values, max_keys=64, label="secrets", block_reserved=True)


class ProjectUpdateRequest(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=120)
    default_branch: str | None = Field(default=None, max_length=255)
    branch: str | None = Field(default=None, max_length=255)
    manual_config: ManualDeployConfig | None = None
    deploy_mode: Literal["manual"] | None = None
    auto_deploy_on_push: bool | None = None
    runtime: ManualRuntime | None = None
    root_directory: str | None = Field(default=None, max_length=255)
    install_command: str | None = Field(default=None, max_length=1024)
    build_command: str | None = Field(default=None, max_length=1024)
    start_command: str | None = Field(default=None, max_length=1024)
    output_directory: str | None = Field(default=None, max_length=255)
    dockerfile_path: str | None = Field(default=None, max_length=255)
    app_port: int | None = Field(default=None, ge=1, le=65535)
    healthcheck_path: str | None = Field(default=None, max_length=255)
    source_mode: SourceMode | None = None
    hosting_mode: HostingMode | None = None
    idle_sleep_minutes: int | None = Field(default=None, ge=1, le=1440)
    attach_managed_pg: bool | None = None
    attach_managed_redis: bool | None = None

    @field_validator("deploy_mode", mode="before")
    @classmethod
    def _force_manual_update(cls, value: Any) -> str | None:
        if value is None:
            return None
        return "manual"

    @model_validator(mode="after")
    def _sync_manual_update(self) -> "ProjectUpdateRequest":
        if self.manual_config is not None:
            mc = self.manual_config
            self.deploy_mode = "manual"
            self.runtime = mc.runtime
            self.root_directory = mc.root_directory
            self.install_command = mc.install_command
            self.build_command = mc.build_command
            self.start_command = mc.start_command
            self.output_directory = mc.output_directory
            self.dockerfile_path = mc.dockerfile_path
            self.app_port = mc.app_port
            self.healthcheck_path = mc.healthcheck_path
            self.source_mode = mc.source_mode
            self.hosting_mode = mc.hosting_mode
            self.idle_sleep_minutes = mc.idle_sleep_minutes
            self.auto_deploy_on_push = False
            if mc.branch:
                self.default_branch = mc.branch
        return self

    @field_validator("root_directory", "output_directory", "dockerfile_path")
    @classmethod
    def _validate_paths(cls, value: str | None, info: Any) -> str | None:
        fname = str(info.field_name)
        if fname == "root_directory":
            if value is None:
                return None
            return validate_safe_relpath(value, field_name=fname, allow_dot=True) or "."
        return _clean_optional_relpath(
            value,
            field_name=fname,
            allow_dot=(fname == "output_directory"),
        )

    @field_validator("install_command", "build_command", "start_command")
    @classmethod
    def _validate_cmds(cls, value: str | None, info: Any) -> str | None:
        return _clean_optional_cmd(value, field_name=str(info.field_name))

    @field_validator("healthcheck_path")
    @classmethod
    def _validate_hc(cls, value: str | None) -> str | None:
        if value is None:
            return None
        return validate_healthcheck_path(value)


class ProjectSecretsUpsertRequest(BaseModel):
    secrets: dict[str, str] = Field(default_factory=dict)

    @field_validator("secrets")
    @classmethod
    def _validate_secrets(cls, values: dict[str, str]) -> dict[str, str]:
        return validate_env_mapping(values, max_keys=64, label="secrets", block_reserved=True)


class ProjectSecretInfo(BaseModel):
    id: str
    key: str
    masked_value: str
    updated_at: str


class ProjectSecretsResponse(BaseModel):
    project_id: str
    items: list[ProjectSecretInfo] = Field(default_factory=list)


class ProjectResponse(BaseModel):
    id: str
    name: str
    slug: str
    source_type: Literal["git", "upload"]
    repo_url: str | None = None
    default_branch: str
    workspace_volume_name: str
    workspace_status: WorkspaceStatus
    active_session_id: str | None = None
    preview_url: str | None = None
    workspace_disk_mb: float | None = None
    workspace_quota_mb: int = 1024
    quota_warning: str | None = None
    last_error: str | None = None
    last_active_at: str
    created_at: str
    settings: dict[str, Any] = Field(default_factory=dict)
    secret_count: int = 0
    managed_pg_enabled: bool = False
    managed_pg_role: str | None = None
    managed_pg_db: str | None = None
    managed_redis_enabled: bool = False
    managed_redis_user: str | None = None
    deploy_mode: Literal["manual"] = "manual"
    auto_deploy_on_push: bool = False
    runtime: ManualRuntime = "node20"
    root_directory: str = "."
    install_command: str | None = None
    build_command: str | None = None
    start_command: str | None = None
    output_directory: str | None = None
    dockerfile_path: str | None = "Dockerfile"
    app_port: int = 3000
    healthcheck_path: str = "/"
    source_mode: SourceMode = "git"
    hosting_mode: HostingMode = "scale_to_zero"
    idle_sleep_minutes: int = 15
    latest_commit_sha: str | None = None
    latest_commit_message: str | None = None
    latest_remote_sha: str | None = None
    latest_remote_commit_msg: str | None = None
    latest_commit_branch: str | None = None
    latest_commit_at: str | None = None
    services: list[ProjectServiceResponse] = Field(default_factory=list)
    latest_deployment: "DeploymentResponse | None" = None


class DeleteProjectResponse(BaseModel):
    project_id: str
    deleted: bool = True
    message: str


class GitCredentialRequest(BaseModel):
    protocol: str = Field(..., min_length=1, max_length=32)
    host: str = Field(..., min_length=1, max_length=255)
    path: str = Field(default="", max_length=512)


class GitCredentialResponse(BaseModel):
    username: str
    password: str


class GitStatusResponse(BaseModel):
    project_id: str
    branch: str
    upstream: str | None = None
    ahead: int = 0
    behind: int = 0
    dirty: bool = False
    modified_count: int = 0
    untracked_count: int = 0
    staged_count: int = 0
    clean: bool = True


WorkspaceEntryType = Literal["file", "dir"]


class WorkspaceFileEntry(BaseModel):
    name: str
    path: str
    type: WorkspaceEntryType
    size: int | None = None
    mtime_ms: float | None = None
    git_status: str | None = None
    has_children: bool = False
    children: list["WorkspaceFileEntry"] | None = None


class WorkspaceTreeResponse(BaseModel):
    project_id: str
    root_path: str = ""
    entries: list[WorkspaceFileEntry] = Field(default_factory=list)
    truncated: bool = False


class WorkspaceFileContentResponse(BaseModel):
    project_id: str
    path: str
    content: str | None = None
    size: int
    mtime_ms: float
    is_binary: bool = False
    language_hint: str = "plaintext"


class WorkspaceFileWriteRequest(BaseModel):
    path: str = Field(..., min_length=1, max_length=1024)
    content: str
    expected_mtime_ms: float | None = None


class WorkspaceFileWriteResponse(BaseModel):
    project_id: str
    path: str
    size: int
    mtime_ms: float
    language_hint: str = "plaintext"


class WorkspaceFileCreateRequest(BaseModel):
    path: str = Field(..., min_length=1, max_length=1024)
    type: WorkspaceEntryType = "file"
    content: str = ""
    overwrite: bool = False


class WorkspaceFileCreateResponse(BaseModel):
    project_id: str
    path: str
    type: WorkspaceEntryType
    size: int = 0
    mtime_ms: float | None = None


class WorkspaceFileRenameRequest(BaseModel):
    old_path: str = Field(..., min_length=1, max_length=1024)
    new_path: str = Field(..., min_length=1, max_length=1024)


class WorkspaceFileRenameResponse(BaseModel):
    project_id: str
    old_path: str
    new_path: str
    type: WorkspaceEntryType


class WorkspaceFileDeleteResponse(BaseModel):
    project_id: str
    path: str
    deleted: bool = True


class WorkspaceSearchMatch(BaseModel):
    path: str
    line_number: int | None = None
    line_text: str = ""
    match_type: Literal["filename", "content"] = "content"


class WorkspaceSearchResponse(BaseModel):
    project_id: str
    query: str
    matches: list[WorkspaceSearchMatch] = Field(default_factory=list)
    truncated: bool = False


class WorkspaceDiffResponse(BaseModel):
    project_id: str
    path: str | None = None
    is_git_repo: bool = True
    diff: str = ""
    original_content: str | None = None
    modified_content: str | None = None
    is_binary: bool = False


WorkspaceFileEntry.model_rebuild()


DeploymentStatus = Literal["pending", "building", "starting", "live", "sleeping", "stopped", "failed"]
DeploymentReleaseStatus = Literal["building", "starting", "live", "superseded", "stopped", "failed"]


class DeployProjectRequest(BaseModel):
    subdomain: str | None = Field(default=None, min_length=2, max_length=63)
    service_type: ServiceType | None = None
    scale_to_zero: bool | None = None
    idle_timeout_seconds: int | None = Field(default=None, ge=60, le=86400)
    memory_limit_mb: int | None = Field(default=None, ge=128, le=16384)
    cpu_limit: float | None = Field(default=None, ge=0.1, le=8.0)
    enable_data_volume: bool | None = None
    async_mode: bool = False
    branch: str | None = Field(default=None, max_length=255)
    root_dir: str | None = Field(default=None, max_length=255)
    framework_preset: str | None = Field(default=None, max_length=64)
    install_cmd: str | None = Field(default=None, max_length=1024)
    build_cmd: str | None = Field(default=None, max_length=1024)
    start_cmd: str | None = Field(default=None, max_length=1024)
    output_dir: str | None = Field(default=None, max_length=255)
    release_command: str | None = Field(default=None, max_length=1024)
    strip_amd64_platform: bool | None = None
    auto_deploy: bool | None = None
    attach_managed_pg: bool | None = None
    attach_managed_redis: bool | None = None
    services: list[ProjectServiceInput] | None = Field(default=None, max_length=8)
    commit_message: str | None = Field(default=None, max_length=500)
    commit_sha: str | None = Field(default=None, max_length=64)
    trigger_type: str | None = Field(default=None, max_length=32)
    manual_config: ManualDeployConfig | None = None
    deploy_mode: Literal["manual"] | None = None
    auto_deploy_on_push: bool | None = None
    runtime: ManualRuntime | None = None
    root_directory: str | None = Field(default=None, max_length=255)
    install_command: str | None = Field(default=None, max_length=1024)
    build_command: str | None = Field(default=None, max_length=1024)
    start_command: str | None = Field(default=None, max_length=1024)
    output_directory: str | None = Field(default=None, max_length=255)
    dockerfile_path: str | None = Field(default=None, max_length=255)
    app_port: int | None = Field(default=None, ge=1, le=65535)
    healthcheck_path: str | None = Field(default=None, max_length=255)
    env_vars: dict[str, str] | list[ManualEnvVarItem] | None = None
    source_mode: SourceMode | None = None
    hosting_mode: HostingMode | None = None
    idle_sleep_minutes: int | None = Field(default=None, ge=1, le=1440)

    @field_validator("deploy_mode", mode="before")
    @classmethod
    def _force_manual_deploy_req(cls, value: Any) -> str | None:
        if value is None:
            return None
        return "manual"

    @model_validator(mode="after")
    def _apply_manual_config_to_deploy_req(self) -> "DeployProjectRequest":
        if self.manual_config is not None:
            mc = self.manual_config
            self.deploy_mode = "manual"
            self.runtime = mc.runtime
            self.root_directory = mc.root_directory
            self.install_command = mc.install_command
            self.build_command = mc.build_command
            self.start_command = mc.start_command
            self.output_directory = mc.output_directory
            self.dockerfile_path = mc.dockerfile_path
            self.app_port = mc.app_port
            self.healthcheck_path = mc.healthcheck_path
            self.source_mode = mc.source_mode
            self.hosting_mode = mc.hosting_mode
            self.idle_sleep_minutes = mc.idle_sleep_minutes
            self.scale_to_zero = mc.hosting_mode == "scale_to_zero"
            self.idle_timeout_seconds = int(mc.idle_sleep_minutes) * 60
            if not self.branch and mc.branch:
                self.branch = mc.branch
            if mc.env_vars:
                self.env_vars = dict(mc.env_vars)
            self.auto_deploy_on_push = False
            self.auto_deploy = False
        else:
            if self.hosting_mode is not None:
                self.scale_to_zero = self.hosting_mode == "scale_to_zero"
            if self.idle_sleep_minutes is not None:
                self.idle_timeout_seconds = int(self.idle_sleep_minutes) * 60
        return self

    @field_validator("root_dir", "output_dir", "root_directory", "output_directory", "dockerfile_path")
    @classmethod
    def _validate_deploy_paths(cls, value: str | None, info: Any) -> str | None:
        fname = str(info.field_name)
        if fname in {"output_dir", "output_directory", "dockerfile_path"}:
            return _clean_optional_relpath(
                value,
                field_name=fname,
                allow_dot=(fname in {"output_dir", "output_directory"}),
            )
        return validate_safe_relpath(value, field_name=fname, allow_dot=True)

    @field_validator(
        "install_cmd",
        "build_cmd",
        "start_cmd",
        "install_command",
        "build_command",
        "start_command",
    )
    @classmethod
    def _validate_deploy_cmds(cls, value: str | None, info: Any) -> str | None:
        return _clean_optional_cmd(value, field_name=str(info.field_name))

    @field_validator("healthcheck_path")
    @classmethod
    def _validate_deploy_hc(cls, value: str | None) -> str | None:
        if value is None:
            return None
        return validate_healthcheck_path(value)


class DeploymentRollbackRequest(BaseModel):
    release_id: str | None = None
    version: int | None = Field(default=None, ge=1)


class DeploymentReleaseServiceState(BaseModel):
    name: str
    service_type: ServiceType = "web"
    root_dir: str = "."
    route_prefix: str | None = None
    content_hash: str = ""
    image_ref: str = ""
    static_path: str | None = None
    port: int | None = None
    reused_cached: bool = False
    status: str = "live"


class DeploymentReleaseResponse(BaseModel):
    id: str
    deployment_id: str
    project_id: str
    version: int
    commit_sha: str | None = None
    image_ref: str
    static_path: str | None = None
    status: DeploymentReleaseStatus
    container_id: str | None = None
    network_name: str | None = None
    port: int | None = None
    build_duration_ms: float | None = None
    diagnostic: DiagnosticDetail | None = None
    error: str | None = None
    branch: str | None = None
    commit_message: str | None = None
    trigger_type: str = "manual"
    build_stage: str = "queued"
    logs_tail: list[str] = Field(default_factory=list)
    services: list[DeploymentReleaseServiceState] = Field(default_factory=list)
    created_at: str
    deployed_at: str | None = None


class DeploymentResponse(BaseModel):
    id: str
    project_id: str
    subdomain: str
    service_type: ServiceType = "web"
    domain: str
    url: str
    image_ref: str
    status: DeploymentStatus
    active_release_id: str | None = None
    scale_to_zero: bool = True
    idle_timeout_seconds: int = 900
    memory_limit_mb: int = 512
    cpu_limit: float = 1.0
    data_volume_name: str | None = None
    detected_port: int | None = None
    last_error: str | None = None
    auto_deploy: bool = False
    branch: str | None = None
    root_dir: str = "."
    framework_preset: str | None = None
    install_cmd: str | None = None
    build_cmd: str | None = None
    start_cmd: str | None = None
    output_dir: str | None = None
    release_command: str | None = None
    deploy_mode: Literal["manual"] = "manual"
    runtime: ManualRuntime = "node20"
    dockerfile_path: str | None = "Dockerfile"
    app_port: int = 3000
    healthcheck_path: str = "/"
    source_mode: SourceMode = "git"
    hosting_mode: HostingMode = "scale_to_zero"
    idle_sleep_minutes: int = 15
    managed_pg_enabled: bool = False
    managed_redis_enabled: bool = False
    services: list[ProjectServiceResponse] = Field(default_factory=list)
    created_at: str
    updated_at: str
    releases: list[DeploymentReleaseResponse] = Field(default_factory=list)


class SubdomainCheckResponse(BaseModel):
    subdomain: str
    available: bool
    domain: str
    reason: str | None = None


class DeploymentDetailResponse(BaseModel):
    deployment: DeploymentResponse
    release: DeploymentReleaseResponse
    logs: list[str] = Field(default_factory=list)


class GitHubWebhookResponse(BaseModel):
    ok: bool = True
    status: str = "ok"
    event: str
    triggered_projects: list[str] = Field(default_factory=list)
    deployment_ids: list[str] = Field(default_factory=list)
    skipped_projects: list[str] = Field(default_factory=list)
    ignored_reason: str | None = None


class ProjectDeploymentsResponse(BaseModel):
    project_id: str
    deploy_base_domain: str
    deployment: DeploymentResponse | None = None


class DeleteDeploymentResponse(BaseModel):
    project_id: str
    deployment_id: str | None = None
    deleted: bool = True
    message: str = "Deployment removed."


class DeploymentUpdateRequest(BaseModel):
    service_type: ServiceType | None = None
    scale_to_zero: bool | None = None
    idle_timeout_seconds: int | None = Field(default=None, ge=60, le=86400)
    auto_deploy: bool | None = None
    auto_deploy_on_push: bool | None = None
    deploy_mode: Literal["manual"] | None = None
    runtime: ManualRuntime | None = None
    branch: str | None = Field(default=None, max_length=255)
    root_dir: str | None = Field(default=None, max_length=255)
    root_directory: str | None = Field(default=None, max_length=255)
    framework_preset: str | None = Field(default=None, max_length=64)
    install_cmd: str | None = Field(default=None, max_length=1024)
    install_command: str | None = Field(default=None, max_length=1024)
    build_cmd: str | None = Field(default=None, max_length=1024)
    build_command: str | None = Field(default=None, max_length=1024)
    start_cmd: str | None = Field(default=None, max_length=1024)
    start_command: str | None = Field(default=None, max_length=1024)
    output_dir: str | None = Field(default=None, max_length=255)
    output_directory: str | None = Field(default=None, max_length=255)
    dockerfile_path: str | None = Field(default=None, max_length=255)
    app_port: int | None = Field(default=None, ge=1, le=65535)
    healthcheck_path: str | None = Field(default=None, max_length=255)
    source_mode: SourceMode | None = None
    hosting_mode: HostingMode | None = None
    idle_sleep_minutes: int | None = Field(default=None, ge=1, le=1440)
    release_command: str | None = Field(default=None, max_length=1024)

    @field_validator("deploy_mode", mode="before")
    @classmethod
    def _force_manual_dep_update(cls, value: Any) -> str | None:
        if value is None:
            return None
        return "manual"

    @field_validator("root_dir", "output_dir", "root_directory", "output_directory", "dockerfile_path")
    @classmethod
    def _safe_paths(cls, value: str | None, info: Any) -> str | None:
        fname = str(info.field_name)
        if fname in {"output_dir", "output_directory", "dockerfile_path"}:
            return _clean_optional_relpath(
                value,
                field_name=fname,
                allow_dot=(fname in {"output_dir", "output_directory"}),
            )
        return validate_safe_relpath(value, field_name=fname, allow_dot=True)

    @field_validator(
        "install_cmd",
        "build_cmd",
        "start_cmd",
        "install_command",
        "build_command",
        "start_command",
    )
    @classmethod
    def _safe_cmds(cls, value: str | None, info: Any) -> str | None:
        return _clean_optional_cmd(value, field_name=str(info.field_name))

    @field_validator("healthcheck_path")
    @classmethod
    def _safe_hc(cls, value: str | None) -> str | None:
        if value is None:
            return None
        return validate_healthcheck_path(value)


class CustomDomainCreateRequest(BaseModel):
    domain: str = Field(..., min_length=3, max_length=253)


class CustomDomainResponse(BaseModel):
    id: str
    project_id: str
    domain: str
    verification_token: str
    txt_record_name: str
    txt_record_value: str
    cname_target: str
    verified: bool
    verified_at: str | None = None
    last_checked_at: str | None = None
    last_error: str | None = None
    created_at: str
    updated_at: str


class CustomDomainListResponse(BaseModel):
    project_id: str
    domains: list[CustomDomainResponse] = Field(default_factory=list)


class CustomDomainVerifyResponse(BaseModel):
    domain: CustomDomainResponse
    verified: bool
    matched_by: Literal["cname", "txt", "none"] = "none"
    message: str


class DeleteCustomDomainResponse(BaseModel):
    project_id: str
    domain_id: str
    deleted: bool = True
    message: str = "Custom domain removed."


class DeploymentMetricsResponse(BaseModel):
    project_id: str
    deployment_id: str
    status: DeploymentStatus
    active_release_id: str | None = None
    version: int | None = None
    container_status: str = "unknown"
    started_at: str | None = None
    uptime_seconds: int = 0
    restart_count: int = 0
    oom_killed: bool = False
    exit_code: int | None = None
    crash_reason: str | None = None
    memory_usage_bytes: int = 0
    memory_limit_bytes: int = 0
    memory_percent: float = 0.0
    cpu_percent: float = 0.0
    pids: int = 0
    last_error: str | None = None


class DeploymentLogsResponse(BaseModel):
    project_id: str
    deployment_id: str
    release_id: str | None = None
    container_name: str | None = None
    status: DeploymentStatus
    lines: list[str] = Field(default_factory=list)


class GitHubRepoItem(BaseModel):
    id: int
    full_name: str
    owner: str
    name: str
    private: bool = False
    default_branch: str = "main"
    language: str | None = None
    description: str | None = None
    pushed_at: str | None = None
    html_url: str
    installation_id: int | None = None
    from_installation: bool = False
    permissions: dict[str, bool] = Field(default_factory=dict)


class GitHubRepoListResponse(BaseModel):
    items: list[GitHubRepoItem] = Field(default_factory=list)
    owners: list[str] = Field(default_factory=list)
    total: int = 0
    cached: bool = False
    install_url: str = "https://github.com/settings/installations"


class GitHubInstallUrlResponse(BaseModel):
    url: str
    configured: bool = False
    app_slug: str | None = None


class GitHubInspectRequest(BaseModel):
    full_name: str = Field(..., min_length=3, max_length=200)
    branch: str | None = Field(default=None, max_length=255)
    root_dir: str | None = Field(default=None, max_length=255)


class GitHubInspectRootCandidate(BaseModel):
    path: str
    label: str
    framework: str | None = None


class GitHubInspectEnvVarHint(BaseModel):
    key: str
    required: bool = True
    is_secret: bool = False
    source: str = ".env.example"


class PreflightWarningItem(BaseModel):
    kind: Literal["missing_env", "localhost_url", "arm64_platform", "cuda_package", "info"]
    severity: Literal["warning", "error", "info"] = "warning"
    message: str
    file: str | None = None
    line: int | None = None
    snippet: str | None = None
    key: str | None = None


class InspectedServiceItem(BaseModel):
    name: str
    root_dir: str = "."
    service_type: ServiceType = "web"
    route_prefix: str | None = None
    framework: str = "generic"
    package_manager: str = "unknown"
    install_cmd: str = ""
    build_cmd: str = ""
    start_cmd: str = ""
    output_dir: str = ""
    release_command: str = ""
    port: int | None = None


class GitHubInspectResponse(BaseModel):
    full_name: str
    owner: str
    name: str
    private: bool = False
    html_url: str
    clone_url: str
    default_branch: str = "main"
    branch: str = "main"
    branches: list[str] = Field(default_factory=list)
    root_dir: str = "."
    candidate_roots: list[GitHubInspectRootCandidate] = Field(default_factory=list)
    framework: str = "generic"
    service_type: ServiceType = "web"
    package_manager: str = "unknown"
    install_cmd: str = ""
    build_cmd: str = ""
    start_cmd: str = ""
    output_dir: str = ""
    suggested_subdomain: str
    env_example_keys: list[GitHubInspectEnvVarHint] = Field(default_factory=list)
    missing_env_vars: list[GitHubInspectEnvVarHint] = Field(default_factory=list)
    preflight_warnings: list[PreflightWarningItem] = Field(default_factory=list)
    uses_sqlite: bool = False
    has_amd64_platform: bool = False
    has_prisma: bool = False
    has_dockerfile: bool = False
    needs_postgres: bool = False
    needs_redis: bool = False
    detected_release_command: str = ""
    services: list[InspectedServiceItem] = Field(default_factory=list)
    compose_detected: bool = False


def sanitize_instance_for_client(inst: BranchInstance, *, include_internals: bool = False) -> BranchInstance:
    term_ready = inst.terminal_available or (inst.status == "running" and bool(inst.container_id))
    if include_internals:
        return inst.model_copy(update={"terminal_available": term_ready})
    return inst.model_copy(
        update={
            "container_id": None,
            "tap_container_id": None,
            "network_name": "isolated",
            "workspace_volume_name": None,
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
            "workspace_volume_name": None,
            "instances": sanitized_instances,
        }
    )


def sanitize_snapshot_for_client(record: SnapshotRecord, *, include_owner: bool = False) -> SnapshotRecord:
    if include_owner:
        return record
    return record.model_copy(update={"owner_id": "redacted", "share_token": None})


ProjectResponse.model_rebuild()
