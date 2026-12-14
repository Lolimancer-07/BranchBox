import ipaddress
import json
import os
import re
import secrets
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from pydantic import Field, PrivateAttr, field_validator, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


def compute_adaptive_build_concurrency() -> int:
    """Auto-size concurrent builds from host CPUs and MemAvailable, capped in [1, 4]."""
    cpus = os.cpu_count() or 2
    by_cpu = max(1, cpus // 2)
    mem_cap = 4
    try:
        meminfo = Path("/proc/meminfo").read_text(encoding="utf-8", errors="ignore")
        for line in meminfo.splitlines():
            if line.startswith("MemAvailable:"):
                kb = int(line.split()[1])
                avail_gb = kb / (1024 * 1024)
                mem_cap = max(1, int(avail_gb // 2.0))
                break
    except OSError:
        pass
    return max(1, min(4, by_cpu, mem_cap))

MEM_LIMIT_PATTERN = re.compile(r"^\s*(\d+)\s*([kmgKMG]?)\s*$")


def validate_mem_limit_spec(raw: str, *, field_name: str) -> str:
    match = MEM_LIMIT_PATTERN.match(raw or "")
    if not match:
        raise ValueError(f"{field_name} has invalid memory limit '{raw}' (expected e.g. '512m', '2g').")
    num = int(match.group(1))
    unit = match.group(2).lower()
    mult = {"": 1, "k": 1024, "m": 1024**2, "g": 1024**3}[unit]
    total = num * mult
    if total < 16 * 1024 * 1024:
        raise ValueError(f"{field_name}='{raw}' must be at least 16m.")
    return f"{num}{unit}"


DEFAULT_DEMO_PRESETS: list[dict[str, Any]] = [
    {
        "id": "propulsionx",
        "title": "PropulsionX (UAV Digital Twin)",
        "description": (
            "Full-stack C simulation engine, Mosquitto MQTT broker, Python ML anomaly "
            "detector, and Next.js live telemetry dashboard."
        ),
        "repo_url": "https://github.com/Lolimancer-07/UAV_Digital_Twin",
        "base_branch": "main",
        "compare_branch": None,
        "tags": ["C", "MQTT", "Python ML", "Next.js"],
    },
    {
        "id": "express-confetti",
        "title": "Express Branch Diff Demo",
        "description": (
            "Lightweight two-branch Node.js/Express showcase for sub-10s cold starts, "
            "side-by-side iframe preview, and live runtime deltas."
        ),
        "repo_url": "https://github.com/render-examples/express-hello-world",
        "base_branch": "main",
        "compare_branch": "crc/add-confetti",
        "tags": ["Node.js", "Express", "Fast Build"],
    },
]


@dataclass(frozen=True)
class ResourceProfileLimits:
    name: str
    mem_limit: str
    nano_cpus: int
    pids_limit: int


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    github_token: str = Field(default="", alias="GITHUB_TOKEN")

    max_concurrent_builds: int = Field(
        default_factory=compute_adaptive_build_concurrency,
        ge=1,
        alias="MAX_CONCURRENT_BUILDS",
    )
    build_dedupe_enabled: bool = Field(default=True, alias="BUILD_DEDUPE_ENABLED")
    build_cache_registry: str = Field(default="", alias="BUILD_CACHE_REGISTRY")
    js_preview_mode: Literal["fast", "production"] = Field(default="fast", alias="JS_PREVIEW_MODE")
    auto_heal_builds: bool = Field(default=True, alias="AUTO_HEAL_BUILDS")
    auto_heal_max_attempts: int = Field(default=2, ge=0, le=5, alias="AUTO_HEAL_MAX_ATTEMPTS")
    backing_services_enabled: bool = Field(default=True, alias="BACKING_SERVICES_ENABLED")
    compose_translation_enabled: bool = Field(default=True, alias="COMPOSE_TRANSLATION_ENABLED")
    session_overrides_enabled: bool = Field(default=True, alias="SESSION_OVERRIDES_ENABLED")
    warm_pool_enabled: bool = Field(default=False, alias="WARM_POOL_ENABLED")
    warm_pool_target_count: int = Field(default=1, ge=0, le=4, alias="WARM_POOL_TARGET_COUNT")
    private_repos_enabled: bool = Field(default=True, alias="PRIVATE_REPOS_ENABLED")
    upload_enabled: bool = Field(default=True, alias="UPLOAD_ENABLED")
    max_upload_compressed_bytes: int = Field(
        default=50 * 1024 * 1024,
        ge=1024,
        alias="MAX_UPLOAD_COMPRESSED_BYTES",
    )
    max_upload_uncompressed_bytes: int = Field(
        default=200 * 1024 * 1024,
        ge=1024,
        alias="MAX_UPLOAD_UNCOMPRESSED_BYTES",
    )
    max_upload_files: int = Field(default=5000, ge=1, alias="MAX_UPLOAD_FILES")
    perf_budget_enforcement: bool = Field(default=False, alias="PERF_BUDGET_ENFORCEMENT")
    egress_ecosystem_scoping: bool = Field(default=False, alias="EGRESS_ECOSYSTEM_SCOPING")
    git_mirror_cache_enabled: bool = Field(default=True, alias="GIT_MIRROR_CACHE_ENABLED")
    git_mirror_cache_dir: Path = Field(
        default=Path("/tmp/branchbox-git-cache"),
        alias="GIT_MIRROR_CACHE_DIR",
    )
    git_mirror_ttl_seconds: int = Field(default=3600, ge=60, alias="GIT_MIRROR_TTL_SECONDS")
    git_mirror_fetch_cooldown_seconds: float = Field(
        default=10.0,
        ge=0.0,
        alias="GIT_MIRROR_FETCH_COOLDOWN_SECONDS",
    )
    cache_image_ttl_seconds: int = Field(default=1800, ge=0, alias="CACHE_IMAGE_TTL_SECONDS")
    preflight_cache_ttl_seconds: int = Field(default=600, ge=30, alias="PREFLIGHT_CACHE_TTL_SECONDS")
    build_lock_ttl_seconds: int = Field(default=900, ge=60, alias="BUILD_LOCK_TTL_SECONDS")
    per_session_build_concurrency: int = Field(default=2, ge=1, le=8, alias="PER_SESSION_BUILD_CONCURRENCY")
    max_backing_sidecars_per_branch: int = Field(default=3, ge=0, le=8, alias="MAX_BACKING_SIDECARS_PER_BRANCH")
    max_backing_sidecars_total: int = Field(default=16, ge=0, le=128, alias="MAX_BACKING_SIDECARS_TOTAL")
    backing_data_size: str = Field(default="128m", alias="BACKING_DATA_SIZE")
    migration_timeout_seconds: int = Field(default=120, ge=5, le=600, alias="MIGRATION_TIMEOUT_SECONDS")
    migration_retries: int = Field(default=2, ge=1, le=5, alias="MIGRATION_RETRIES")
    max_submodules: int = Field(default=10, ge=0, le=50, alias="MAX_SUBMODULES")
    max_lfs_bytes: int = Field(default=100 * 1024 * 1024, ge=0, alias="MAX_LFS_BYTES")

    small_mem_limit: str = Field(default="256m", alias="SMALL_MEM_LIMIT")
    small_nano_cpus: int = Field(default=500_000_000, ge=50_000_000, alias="SMALL_NANO_CPUS")
    small_pids_limit: int = Field(default=128, ge=32, alias="SMALL_PIDS_LIMIT")

    large_mem_limit: str = Field(default="1g", alias="LARGE_MEM_LIMIT")
    large_nano_cpus: int = Field(default=1_000_000_000, ge=250_000_000, alias="LARGE_NANO_CPUS")
    large_pids_limit: int = Field(default=384, ge=32, alias="LARGE_PIDS_LIMIT")

    @field_validator("max_concurrent_builds", mode="before")
    @classmethod
    def _coerce_max_concurrent_builds(cls, raw: object) -> int:
        if isinstance(raw, str):
            trimmed = raw.strip().lower()
            if trimmed in {"auto", "0", ""}:
                return compute_adaptive_build_concurrency()
            return max(1, min(8, int(trimmed)))
        if isinstance(raw, int):
            if raw <= 0:
                return compute_adaptive_build_concurrency()
            return max(1, min(8, raw))
        return 1
    docker_buildkit: bool = Field(default=True, alias="DOCKER_BUILDKIT")

    sandbox_ttl_minutes: int | None = Field(default=None, ge=1, alias="SANDBOX_TTL_MINUTES")
    sandbox_idle_ttl_minutes: int = Field(default=15, ge=1, alias="SANDBOX_IDLE_TTL_MINUTES")
    sandbox_max_lifetime_minutes: int = Field(default=60, ge=5, alias="SANDBOX_MAX_LIFETIME_MINUTES")
    sandbox_base_dir: Path = Field(
        default=Path("/tmp/branchbox-sandboxes"),
        alias="SANDBOX_BASE_DIR",
    )

    # Phase 5: Security hardening, gVisor isolation & resource governance
    sandbox_runtime: str = Field(default="runsc", alias="SANDBOX_RUNTIME")
    require_gvisor: bool = Field(default=True, alias="REQUIRE_GVISOR")
    sandbox_nofile_soft: int = Field(default=1024, ge=64, alias="SANDBOX_NOFILE_SOFT")
    sandbox_nofile_hard: int = Field(default=2048, ge=128, alias="SANDBOX_NOFILE_HARD")
    max_repo_size_mb: int = Field(default=250, ge=10, alias="MAX_REPO_SIZE_MB")
    clone_timeout_seconds: int = Field(default=60, ge=10, alias="CLONE_TIMEOUT_SECONDS")
    build_timeout_seconds: int = Field(default=900, ge=30, alias="BUILD_TIMEOUT_SECONDS")
    disk_gc_threshold_percent: int = Field(default=75, ge=20, le=98, alias="DISK_GC_THRESHOLD_PERCENT")
    disk_monitor_path: str = Field(default="/", alias="DISK_MONITOR_PATH")
    disk_builder_keep_storage: str = Field(default="15GB", alias="DISK_BUILDER_KEEP_STORAGE")
    resource_monitor_interval_seconds: int = Field(
        default=3,
        ge=1,
        le=30,
        alias="RESOURCE_MONITOR_INTERVAL_SECONDS",
    )
    activity_heartbeat_seconds: int = Field(default=30, ge=5, alias="ACTIVITY_HEARTBEAT_SECONDS")
    allow_local_fixtures: bool = Field(default=False, alias="ALLOW_LOCAL_FIXTURES")

    # Standard profile (single Node/Python web app)
    sandbox_mem_limit: str = Field(default="512m", alias="SANDBOX_MEM_LIMIT")
    sandbox_nano_cpus: int = Field(default=1_000_000_000, ge=100_000_000, alias="SANDBOX_NANO_CPUS")
    sandbox_pids_limit: int = Field(default=256, ge=32, alias="SANDBOX_PIDS_LIMIT")

    # Polyglot / ML profile (TensorFlow, PyTorch, or 3+ concurrent services)
    polyglot_ml_mem_limit: str = Field(default="3g", alias="POLYGLOT_ML_MEM_LIMIT")
    polyglot_ml_nano_cpus: int = Field(default=2_000_000_000, ge=500_000_000, alias="POLYGLOT_ML_NANO_CPUS")
    polyglot_ml_pids_limit: int = Field(default=512, ge=64, alias="POLYGLOT_ML_PIDS_LIMIT")

    sandbox_readiness_timeout_seconds: int = Field(
        default=45,
        ge=5,
        alias="SANDBOX_READINESS_TIMEOUT_SECONDS",
    )
    sandbox_polyglot_readiness_timeout_seconds: int = Field(
        default=120,
        ge=10,
        alias="SANDBOX_POLYGLOT_READINESS_TIMEOUT_SECONDS",
    )
    enable_ephemeral_services: bool = Field(
        default=True,
        alias="ENABLE_EPHEMERAL_SERVICES",
    )
    reaper_interval_seconds: int = Field(default=60, ge=10, alias="REAPER_INTERVAL_SECONDS")
    health_cache_ttl_seconds: float = Field(default=2.0, ge=0.0, le=30.0, alias="HEALTH_CACHE_TTL_SECONDS")

    # Networking & preview origin isolation
    branchbox_network: str = Field(default="branchbox-net", alias="BRANCHBOX_NETWORK")
    branchbox_tap_edge_network: str = Field(default="branchbox-tap-edge", alias="BRANCHBOX_TAP_EDGE_NETWORK")
    branchbox_tap_redis_network: str = Field(default="branchbox-tap-redis", alias="BRANCHBOX_TAP_REDIS_NETWORK")
    branchbox_domain: str = Field(default="localtest.me", alias="BRANCHBOX_DOMAIN")
    preview_domain: str = Field(default="", alias="PREVIEW_DOMAIN")
    public_scheme: Literal["http", "https"] = Field(default="http", alias="PUBLIC_SCHEME")
    base_domain: str = Field(default="", alias="BASE_DOMAIN")
    traefik_container_name: str = Field(default="branchbox-traefik", alias="TRAEFIK_CONTAINER_NAME")
    traefik_api_url: str = Field(default="http://traefik:8080", alias="TRAEFIK_API_URL")
    traefik_proxy_url: str = Field(default="http://traefik:80", alias="TRAEFIK_PROXY_URL")
    internal_probe_use_http: bool = Field(default=True, alias="INTERNAL_PROBE_USE_HTTP")

    # Access control, host/origin allowlists & trust boundaries
    auth_secret: str = Field(default="", alias="AUTH_SECRET")
    auth_access_token: str = Field(default="", alias="AUTH_ACCESS_TOKEN")
    allow_public_access: bool = Field(default=True, alias="ALLOW_PUBLIC_ACCESS")
    allow_insecure_local: bool = Field(default=False, alias="ALLOW_INSECURE_LOCAL")
    auth_cookie_ttl_seconds: int = Field(default=86400, ge=300, alias="AUTH_COOKIE_TTL_SECONDS")
    ws_token_ttl_seconds: int = Field(default=300, ge=30, alias="WS_TOKEN_TTL_SECONDS")
    expose_openapi_docs: bool = Field(default=False, alias="EXPOSE_OPENAPI_DOCS")
    allowed_origins: str = Field(default="", alias="ALLOWED_ORIGINS")
    allowed_hosts: str = Field(default="", alias="ALLOWED_HOSTS")
    trusted_proxy_cidrs: str = Field(
        default="127.0.0.1/32,::1/128,172.16.0.0/12,10.0.0.0/8",
        alias="TRUSTED_PROXY_CIDRS",
    )
    orchestrator_host: str = Field(default="127.0.0.1", alias="ORCHESTRATOR_HOST")
    orchestrator_port: int = Field(default=8000, ge=1, le=65535, alias="ORCHESTRATOR_PORT")

    # Build worker & Docker policy proxy isolation
    docker_host: str = Field(default="", alias="DOCKER_HOST")
    build_worker_url: str = Field(default="", alias="BUILD_WORKER_URL")
    build_worker_token: str = Field(default="", alias="BUILD_WORKER_TOKEN")
    require_build_worker: bool = Field(default=False, alias="REQUIRE_BUILD_WORKER")

    # Public Beta capacity, sliding-window rate limits, snapshots & demo presets
    max_active_sessions: int = Field(default=8, ge=1, alias="MAX_ACTIVE_SESSIONS")
    rate_limit_sessions_per_hour: int = Field(
        default=5,
        ge=1,
        alias="RATE_LIMIT_SESSIONS_PER_HOUR",
    )
    admin_bypass_token: str = Field(default="", alias="ADMIN_BYPASS_TOKEN")
    metrics_token: str = Field(default="", alias="METRICS_TOKEN")
    snapshot_db_path: Path = Field(
        default=Path("/data/branchbox.db"),
        alias="SNAPSHOT_DB_PATH",
    )
    snapshot_max_ttl_days: int = Field(default=30, ge=1, alias="SNAPSHOT_MAX_TTL_DAYS")
    snapshot_max_total: int = Field(default=500, ge=1, alias="SNAPSHOT_MAX_TOTAL")
    snapshot_max_per_user: int = Field(default=50, ge=1, alias="SNAPSHOT_MAX_PER_USER")
    demo_presets_json: str = Field(default="", alias="DEMO_PRESETS_JSON")

    # PostgreSQL persistence, encrypted secrets & GitHub App OAuth (Track 2)
    database_url: str = Field(default="", alias="DATABASE_URL")
    branchbox_encryption_key: str = Field(default="", alias="BRANCHBOX_ENCRYPTION_KEY")
    github_app_id: str = Field(default="", alias="GITHUB_APP_ID")
    github_app_slug: str = Field(default="", alias="GITHUB_APP_SLUG")
    github_client_id: str = Field(default="", alias="GITHUB_CLIENT_ID")
    github_client_secret: str = Field(default="", alias="GITHUB_CLIENT_SECRET")
    github_app_private_key_b64: str = Field(default="", alias="GITHUB_APP_PRIVATE_KEY_B64")
    github_webhook_secret: str = Field(default="", alias="GITHUB_WEBHOOK_SECRET")
    github_oauth_redirect_uri: str = Field(default="", alias="GITHUB_OAUTH_REDIRECT_URI")
    github_oauth_post_login_redirect: str = Field(default="/", alias="GITHUB_OAUTH_POST_LOGIN_REDIRECT")
    github_oauth_base_url: str = Field(default="https://github.com/login/oauth", alias="GITHUB_OAUTH_BASE_URL")
    github_api_base_url: str = Field(default="https://api.github.com", alias="GITHUB_API_BASE_URL")
    max_projects_per_user: int = Field(default=5, ge=1, le=100, alias="MAX_PROJECTS_PER_USER")
    max_running_workspaces_per_user: int = Field(
        default=2, ge=1, le=20, alias="MAX_RUNNING_WORKSPACES_PER_USER"
    )
    workspace_idle_sleep_minutes: int = Field(default=20, ge=1, le=1440, alias="WORKSPACE_IDLE_SLEEP_MINUTES")
    workspace_quota_mb: int = Field(default=1024, ge=64, le=51200, alias="WORKSPACE_QUOTA_MB")
    workspace_egress_network: str = Field(default="branchbox-ws-egress", alias="WORKSPACE_EGRESS_NETWORK")
    workspace_egress_proxy_url: str = Field(
        default="http://workspace-egress-proxy:3128",
        alias="WORKSPACE_EGRESS_PROXY_URL",
    )
    workspace_cred_url: str = Field(
        default="http://orchestrator:8000/internal/git-credentials",
        alias="WORKSPACE_CRED_URL",
    )
    workspace_cred_ttl_seconds: int = Field(default=86400, ge=300, alias="WORKSPACE_CRED_TTL_SECONDS")

    # Production deployments & custom domains (Track 3)
    deploy_base_domain: str = Field(default="", alias="DEPLOY_BASE_DOMAIN")
    default_deploy_memory_mb: int = Field(default=512, ge=128, le=16384, alias="DEFAULT_DEPLOY_MEMORY_MB")
    default_deploy_cpu: float = Field(default=1.0, ge=0.1, le=8.0, alias="DEFAULT_DEPLOY_CPU")
    default_idle_timeout_seconds: int = Field(default=900, ge=60, le=86400, alias="DEFAULT_IDLE_TIMEOUT_SECONDS")
    max_always_on_deployments_per_user: int = Field(
        default=1, ge=0, le=20, alias="MAX_ALWAYS_ON_DEPLOYMENTS_PER_USER"
    )
    deploy_retain_releases: int = Field(default=3, ge=1, le=20, alias="DEPLOY_RETAIN_RELEASES")
    deploy_health_timeout_seconds: int = Field(
        default=90, ge=10, le=600, alias="DEPLOY_HEALTH_TIMEOUT_SECONDS"
    )
    traefik_dynamic_dir: Path = Field(default=Path("/etc/traefik/dynamic"), alias="TRAEFIK_DYNAMIC_DIR")
    sablier_enabled: bool = Field(default=True, alias="SABLIER_ENABLED")
    sablier_url: str = Field(default="http://sablier:10000", alias="SABLIER_URL")
    sablier_strategy: Literal["dynamic", "blocking"] = Field(default="dynamic", alias="SABLIER_STRATEGY")
    sablier_blocking_timeout_seconds: int = Field(
        default=30, ge=5, le=120, alias="SABLIER_BLOCKING_TIMEOUT_SECONDS"
    )
    custom_domain_dns_timeout_seconds: float = Field(
        default=5.0, ge=1.0, le=30.0, alias="CUSTOM_DOMAIN_DNS_TIMEOUT_SECONDS"
    )
    static_host_dir: Path = Field(
        default=Path("/var/lib/branchbox/static"), alias="STATIC_HOST_DIR"
    )
    static_host_url: str = Field(default="http://static-host:8080", alias="STATIC_HOST_URL")
    static_retain_releases: int = Field(default=3, ge=1, le=20, alias="STATIC_RETAIN_RELEASES")
    worker_stability_seconds: float = Field(
        default=10.0, ge=0.05, le=120.0, alias="WORKER_STABILITY_SECONDS"
    )
    deploy_migration_timeout_seconds: int = Field(
        default=180, ge=10, le=900, alias="DEPLOY_MIGRATION_TIMEOUT_SECONDS"
    )
    deploy_public_verify_timeout_seconds: float = Field(
        default=15.0, ge=1.0, le=120.0, alias="DEPLOY_PUBLIC_VERIFY_TIMEOUT_SECONDS"
    )

    # Shared isolated tenant Postgres + PgBouncer & Redis (Sprint 3)
    tenant_pg_host: str = Field(default="tenant-postgres", alias="TENANT_PG_HOST")
    tenant_pg_port: int = Field(default=5432, ge=1, le=65535, alias="TENANT_PG_PORT")
    tenant_pg_admin_user: str = Field(default="postgres", alias="TENANT_PG_ADMIN_USER")
    tenant_pg_admin_password: str = Field(default="", alias="TENANT_PG_ADMIN_PASSWORD")
    tenant_pgbouncer_host: str = Field(default="tenant-pgbouncer", alias="TENANT_PGBOUNCER_HOST")
    tenant_pgbouncer_port: int = Field(default=6432, ge=1, le=65535, alias="TENANT_PGBOUNCER_PORT")
    tenant_pg_connection_limit: int = Field(default=15, ge=1, le=100, alias="TENANT_PG_CONNECTION_LIMIT")
    tenant_redis_host: str = Field(default="tenant-redis", alias="TENANT_REDIS_HOST")
    tenant_redis_port: int = Field(default=6379, ge=1, le=65535, alias="TENANT_REDIS_PORT")
    tenant_redis_admin_password: str = Field(default="", alias="TENANT_REDIS_ADMIN_PASSWORD")
    tenant_network_name: str = Field(default="bb-tenants", alias="TENANT_NETWORK_NAME")

    # Transactional & Admin SMTP (Titan Mail / standard SMTP)
    smtp_host: str = Field(default="", alias="SMTP_HOST")
    smtp_port: int = Field(default=465, ge=1, le=65535, alias="SMTP_PORT")
    smtp_secure: bool = Field(default=True, alias="SMTP_SECURE")
    smtp_user: str = Field(default="", alias="SMTP_USER")
    smtp_password: str = Field(default="", alias="SMTP_PASSWORD")
    smtp_from_name: str = Field(default="BranchBox", alias="SMTP_FROM_NAME")
    smtp_from_email: str = Field(default="rishi@branchbox.tech", alias="SMTP_FROM_EMAIL")
    admin_email: str = Field(default="rishi@branchbox.tech", alias="ADMIN_EMAIL")
    support_email: str = Field(default="sibani@branchbox.tech", alias="SUPPORT_EMAIL")

    # Redis (control-plane + restricted tap credentials)
    redis_url: str = Field(default="redis://redis:6379/0", alias="REDIS_URL")
    tap_redis_url: str = Field(default="", alias="TAP_REDIS_URL")
    session_redis_ttl_seconds: int = Field(default=7200, ge=300, alias="SESSION_REDIS_TTL_SECONDS")
    diff_cache_ttl_seconds: int = Field(default=900, ge=60, alias="DIFF_CACHE_TTL_SECONDS")
    branch_cache_ttl_seconds: int = Field(default=120, ge=10, alias="BRANCH_CACHE_TTL_SECONDS")
    stream_history_limit: int = Field(default=2000, ge=200, alias="STREAM_HISTORY_LIMIT")
    stream_replay_limit: int = Field(default=500, ge=10, alias="STREAM_REPLAY_LIMIT")
    max_replay_body_bytes: int = Field(default=65536, ge=1024, alias="MAX_REPLAY_BODY_BYTES")

    # Tap sidecar & Live Runtime Diffing Engine
    tap_image: str = Field(default="branchbox-tap:latest", alias="TAP_IMAGE")
    tap_mem_limit: str = Field(default="192m", alias="TAP_MEM_LIMIT")
    tap_nano_cpus: int = Field(default=1_000_000_000, ge=50_000_000, alias="TAP_NANO_CPUS")
    tap_pids_limit: int = Field(default=64, ge=16, alias="TAP_PIDS_LIMIT")
    tap_max_capture_bytes: int = Field(default=65536, ge=1024, alias="TAP_MAX_CAPTURE_BYTES")
    tap_stream_maxlen: int = Field(default=500, ge=50, alias="TAP_STREAM_MAXLEN")
    correlation_window_ms: int = Field(default=2500, ge=100, alias="CORRELATION_WINDOW_MS")
    runtime_delta_history_limit: int = Field(default=200, ge=20, alias="RUNTIME_DELTA_HISTORY_LIMIT")
    log_level: str = Field(default="INFO", alias="LOG_LEVEL")
    default_volatile_keys: tuple[str, ...] = (
        "timestamp",
        "ts",
        "time",
        "created_at",
        "updated_at",
        "request_id",
        "trace_id",
        "uuid",
        "uptime",
    )

    _generated_ephemeral_secret: str = PrivateAttr(default="")

    @model_validator(mode="after")
    def _validate_and_sync(self) -> "Settings":
        scheme = (self.public_scheme or "http").strip().lower()
        self.public_scheme = "https" if scheme == "https" else "http"

        clean_base = self.base_domain.strip().strip("/")
        clean_branchbox = self.branchbox_domain.strip().strip("/") or "localtest.me"
        if clean_base and clean_branchbox == "localtest.me":
            clean_branchbox = clean_base
        elif not clean_base:
            clean_base = clean_branchbox

        self.base_domain = clean_base
        self.branchbox_domain = clean_branchbox

        clean_preview = self.preview_domain.strip().strip("/")
        if not clean_preview:
            clean_preview = f"preview.{clean_branchbox}" if clean_branchbox != "localtest.me" else "localtest.me"
        self.preview_domain = clean_preview

        clean_deploy = self.deploy_base_domain.strip().strip("/")
        if not clean_deploy:
            clean_deploy = "apps.branchbox.localtest.me" if clean_base == "localtest.me" else f"apps.{clean_base}"
        self.deploy_base_domain = clean_deploy.lower()

        if self.sandbox_ttl_minutes is not None and "sandbox_idle_ttl_minutes" not in self.model_fields_set:
            self.sandbox_idle_ttl_minutes = self.sandbox_ttl_minutes
        self.sandbox_ttl_minutes = self.sandbox_idle_ttl_minutes

        if self.sandbox_idle_ttl_minutes > self.sandbox_max_lifetime_minutes:
            raise ValueError("SANDBOX_IDLE_TTL_MINUTES cannot exceed SANDBOX_MAX_LIFETIME_MINUTES.")

        if self.sandbox_nofile_soft > self.sandbox_nofile_hard:
            raise ValueError("SANDBOX_NOFILE_SOFT cannot exceed SANDBOX_NOFILE_HARD.")

        self.sandbox_mem_limit = validate_mem_limit_spec(self.sandbox_mem_limit, field_name="SANDBOX_MEM_LIMIT")
        self.polyglot_ml_mem_limit = validate_mem_limit_spec(
            self.polyglot_ml_mem_limit, field_name="POLYGLOT_ML_MEM_LIMIT"
        )
        self.tap_mem_limit = validate_mem_limit_spec(self.tap_mem_limit, field_name="TAP_MEM_LIMIT")

        if self.sandbox_runtime not in {"runsc", "runc"}:
            raise ValueError(f"Unsupported SANDBOX_RUNTIME '{self.sandbox_runtime}'. Expected 'runsc' or 'runc'.")
        if self.require_gvisor and self.sandbox_runtime != "runsc":
            raise ValueError("REQUIRE_GVISOR=true requires SANDBOX_RUNTIME=runsc.")

        for cidr in (c.strip() for c in self.trusted_proxy_cidrs.split(",") if c.strip()):
            ipaddress.ip_network(cidr, strict=False)

        if self.public_scheme == "https":
            if self.allow_insecure_local:
                raise ValueError("ALLOW_INSECURE_LOCAL cannot be enabled when PUBLIC_SCHEME=https.")
            if not self.auth_secret.strip():
                raise ValueError("AUTH_SECRET is required when PUBLIC_SCHEME=https.")
            if self.internal_probe_use_http and self.traefik_proxy_url.strip() == "https://traefik:443":
                # Internal container-to-container probes use Traefik's internal HTTP health or verified endpoint
                pass
        else:
            if not self.auth_secret.strip():
                self._generated_ephemeral_secret = secrets.token_urlsafe(32)

        if not self.tap_redis_url.strip():
            self.tap_redis_url = self.redis_url

        if self.public_scheme == "https" and self.traefik_proxy_url.strip() == "http://traefik:80":
            self.traefik_proxy_url = "https://traefik:443"

        if self.branchbox_encryption_key.strip():
            from app.services.crypto_service import normalize_fernet_key

            normalize_fernet_key(self.branchbox_encryption_key)

        if self.public_scheme == "https" and self.github_oauth_enabled and not self.branchbox_encryption_key.strip():
            raise ValueError("BRANCHBOX_ENCRYPTION_KEY is required when GitHub OAuth is enabled in HTTPS mode.")

        if self.sandbox_base_dir.exists() and not os.access(self.sandbox_base_dir, os.W_OK):
            self.sandbox_base_dir = Path("/tmp/branchbox-work")
        if "traefik_dynamic_dir" not in self.model_fields_set:
            if not (self.traefik_dynamic_dir.exists() and os.access(self.traefik_dynamic_dir, os.W_OK)):
                self.traefik_dynamic_dir = self.sandbox_base_dir / ".traefik-dynamic"
        return self

    @property
    def effective_auth_secret(self) -> str:
        return self.auth_secret.strip() or self._generated_ephemeral_secret

    @property
    def github_oauth_enabled(self) -> bool:
        return bool(self.github_client_id.strip() and self.github_client_secret.strip())

    @property
    def effective_database_url(self) -> str:
        raw = self.database_url.strip()
        if raw:
            return raw
        db_dir = self.snapshot_db_path.parent
        return f"sqlite+aiosqlite:///{db_dir / 'branchbox_accounts.db'}"

    @property
    def effective_github_oauth_redirect_uri(self) -> str:
        explicit = self.github_oauth_redirect_uri.strip()
        if explicit:
            return explicit
        origin = self.public_origin
        if self.public_scheme == "http" and origin == "http://localtest.me":
            origin = "http://branchbox.localtest.me"
        return f"{origin}/api/auth/github/callback"

    @property
    def ws_scheme(self) -> str:
        return "wss" if self.public_scheme == "https" else "ws"

    @property
    def public_origin(self) -> str:
        return f"{self.public_scheme}://{self.base_domain or self.branchbox_domain}"

    def parse_allowed_origins(self) -> list[str]:
        origins: list[str] = []
        if self.allowed_origins.strip():
            origins.extend(o.strip().rstrip("/") for o in self.allowed_origins.split(",") if o.strip())
        origins.append(self.public_origin)
        if self.base_domain:
            origins.append(f"{self.public_scheme}://{self.base_domain}")
        if self.branchbox_domain and self.branchbox_domain != self.base_domain:
            origins.append(f"{self.public_scheme}://{self.branchbox_domain}")
        if self.public_scheme == "http":
            origins.extend(
                [
                    "http://branchbox.localtest.me",
                    "http://localhost",
                    "http://localhost:3000",
                    "http://localhost:3001",
                    "http://localhost:3002",
                    "http://127.0.0.1",
                    "http://127.0.0.1:3000",
                    "http://127.0.0.1:3001",
                    "http://127.0.0.1:3002",
                ]
            )
        deduped: list[str] = []
        for o in origins:
            if o not in deduped:
                deduped.append(o)
        return deduped

    def parse_allowed_hosts(self) -> list[str]:
        hosts: list[str] = []
        if self.allowed_hosts.strip():
            hosts.extend(h.strip().lower() for h in self.allowed_hosts.split(",") if h.strip())
        for h in (self.base_domain, self.branchbox_domain):
            clean = h.strip().lower()
            if clean:
                hosts.append(clean)
        hosts.extend(["orchestrator", "orchestrator:8000", "localhost", "127.0.0.1", "testserver"])
        if self.public_scheme == "http":
            hosts.extend(["branchbox.localtest.me", "localhost:8000", "127.0.0.1:8000", "localhost:3002", "127.0.0.1:3002"])
        deduped: list[str] = []
        for h in hosts:
            if h not in deduped:
                deduped.append(h)
        return deduped

    def parse_frame_ancestors(self) -> str:
        ancestors: list[str] = ["'self'", self.public_origin]
        if self.base_domain:
            ancestors.append(f"{self.public_scheme}://{self.base_domain}")
        if self.public_scheme == "http":
            ancestors.extend(
                [
                    "http://branchbox.localtest.me",
                    "http://localhost:3000",
                    "http://localhost:3001",
                    "http://localhost:3002",
                    "http://127.0.0.1:3000",
                    "http://127.0.0.1:3001",
                    "http://127.0.0.1:3002",
                ]
            )
        deduped: list[str] = []
        for a in ancestors:
            if a not in deduped:
                deduped.append(a)
        return "frame-ancestors " + " ".join(deduped)

    def parse_trusted_proxy_networks(self) -> list[ipaddress.IPv4Network | ipaddress.IPv6Network]:
        return [
            ipaddress.ip_network(c.strip(), strict=False)
            for c in self.trusted_proxy_cidrs.split(",")
            if c.strip()
        ]

    def parse_demo_presets(self) -> list[dict[str, Any]]:
        raw = self.demo_presets_json.strip()
        if raw:
            try:
                parsed = json.loads(raw)
                if isinstance(parsed, list) and parsed:
                    return [item for item in parsed if isinstance(item, dict)]
            except json.JSONDecodeError:
                pass
        return list(DEFAULT_DEMO_PRESETS)

    def effective_backing_services_enabled(self) -> bool:
        return bool(self.enable_ephemeral_services and self.backing_services_enabled)

    def get_resource_limits(self, profile: str) -> ResourceProfileLimits:
        if profile == "small":
            return ResourceProfileLimits(
                name="small",
                mem_limit=self.small_mem_limit,
                nano_cpus=self.small_nano_cpus,
                pids_limit=self.small_pids_limit,
            )
        if profile == "large":
            return ResourceProfileLimits(
                name="large",
                mem_limit=self.large_mem_limit,
                nano_cpus=self.large_nano_cpus,
                pids_limit=self.large_pids_limit,
            )
        if profile in {"polyglot_ml", "ml"}:
            return ResourceProfileLimits(
                name="polyglot_ml",
                mem_limit=self.polyglot_ml_mem_limit,
                nano_cpus=self.polyglot_ml_nano_cpus,
                pids_limit=self.polyglot_ml_pids_limit,
            )
        return ResourceProfileLimits(
            name="standard",
            mem_limit=self.sandbox_mem_limit,
            nano_cpus=self.sandbox_nano_cpus,
            pids_limit=self.sandbox_pids_limit,
        )


settings = Settings()
