from dataclasses import dataclass
import json
from pathlib import Path
from typing import Any, Literal
from pydantic import Field, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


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
        "compare_branch": "feature/anomaly-detector",
        "tags": ["C", "MQTT", "Python ML", "Next.js"],
    },
    {
        "id": "express-confetti",
        "title": "Express Branch Diff Demo",
        "description": (
            "Lightweight two-branch Node.js/Express demo for sub-10s cold starts, "
            "side-by-side iframe preview, and live runtime delta inspection."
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

    max_concurrent_builds: int = Field(default=1, ge=1, alias="MAX_CONCURRENT_BUILDS")
    docker_buildkit: bool = Field(default=True, alias="DOCKER_BUILDKIT")

    sandbox_ttl_minutes: int = Field(default=15, ge=1, alias="SANDBOX_TTL_MINUTES")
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
    build_timeout_seconds: int = Field(default=600, ge=30, alias="BUILD_TIMEOUT_SECONDS")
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
    sandbox_nano_cpus: int = Field(default=500_000_000, ge=100_000_000, alias="SANDBOX_NANO_CPUS")
    sandbox_pids_limit: int = Field(default=256, ge=32, alias="SANDBOX_PIDS_LIMIT")

    # Polyglot / ML profile (TensorFlow, PyTorch, or 3+ concurrent services)
    polyglot_ml_mem_limit: str = Field(default="2g", alias="POLYGLOT_ML_MEM_LIMIT")
    polyglot_ml_nano_cpus: int = Field(default=2_000_000_000, ge=500_000_000, alias="POLYGLOT_ML_NANO_CPUS")
    polyglot_ml_pids_limit: int = Field(default=512, ge=64, alias="POLYGLOT_ML_PIDS_LIMIT")

    sandbox_readiness_timeout_seconds: int = Field(
        default=30,
        ge=5,
        alias="SANDBOX_READINESS_TIMEOUT_SECONDS",
    )
    sandbox_polyglot_readiness_timeout_seconds: int = Field(
        default=60,
        ge=10,
        alias="SANDBOX_POLYGLOT_READINESS_TIMEOUT_SECONDS",
    )
    reaper_interval_seconds: int = Field(default=60, ge=10, alias="REAPER_INTERVAL_SECONDS")

    branchbox_network: str = Field(default="branchbox-net", alias="BRANCHBOX_NETWORK")
    branchbox_domain: str = Field(default="localtest.me", alias="BRANCHBOX_DOMAIN")
    public_scheme: Literal["http", "https"] = Field(default="http", alias="PUBLIC_SCHEME")
    base_domain: str = Field(default="", alias="BASE_DOMAIN")
    traefik_container_name: str = Field(default="branchbox-traefik", alias="TRAEFIK_CONTAINER_NAME")
    traefik_api_url: str = Field(default="http://traefik:8080", alias="TRAEFIK_API_URL")
    traefik_proxy_url: str = Field(default="http://traefik:80", alias="TRAEFIK_PROXY_URL")

    # Phase 6: Public beta capacity, sliding-window rate limits, snapshots & demo presets
    max_active_sessions: int = Field(default=8, ge=1, alias="MAX_ACTIVE_SESSIONS")
    rate_limit_sessions_per_hour: int = Field(
        default=5,
        ge=1,
        alias="RATE_LIMIT_SESSIONS_PER_HOUR",
    )
    admin_bypass_token: str = Field(default="", alias="ADMIN_BYPASS_TOKEN")
    snapshot_db_path: Path = Field(
        default=Path("/data/branchbox.db"),
        alias="SNAPSHOT_DB_PATH",
    )
    demo_presets_json: str = Field(default="", alias="DEMO_PRESETS_JSON")

    redis_url: str = Field(default="redis://redis:6379/0", alias="REDIS_URL")
    session_redis_ttl_seconds: int = Field(default=7200, ge=300, alias="SESSION_REDIS_TTL_SECONDS")
    diff_cache_ttl_seconds: int = Field(default=900, ge=60, alias="DIFF_CACHE_TTL_SECONDS")
    stream_history_limit: int = Field(default=2000, ge=200, alias="STREAM_HISTORY_LIMIT")

    # Phase 4: Tap sidecar & Live Runtime Diffing Engine
    tap_image: str = Field(default="branchbox-tap:latest", alias="TAP_IMAGE")
    tap_mem_limit: str = Field(default="64m", alias="TAP_MEM_LIMIT")
    tap_nano_cpus: int = Field(default=200_000_000, ge=50_000_000, alias="TAP_NANO_CPUS")
    tap_pids_limit: int = Field(default=64, ge=16, alias="TAP_PIDS_LIMIT")
    tap_max_capture_bytes: int = Field(default=65536, ge=1024, alias="TAP_MAX_CAPTURE_BYTES")
    tap_stream_maxlen: int = Field(default=500, ge=50, alias="TAP_STREAM_MAXLEN")
    correlation_window_ms: int = Field(default=2500, ge=100, alias="CORRELATION_WINDOW_MS")
    runtime_delta_history_limit: int = Field(default=200, ge=20, alias="RUNTIME_DELTA_HISTORY_LIMIT")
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

    @model_validator(mode="after")
    def _sync_domain_and_scheme(self) -> "Settings":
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

        if self.public_scheme == "https" and self.traefik_proxy_url.strip() == "http://traefik:80":
            self.traefik_proxy_url = "https://traefik:443"
        return self

    @property
    def ws_scheme(self) -> str:
        return "wss" if self.public_scheme == "https" else "ws"

    @property
    def public_origin(self) -> str:
        return f"{self.public_scheme}://{self.base_domain or self.branchbox_domain}"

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

    def get_resource_limits(self, profile: str) -> ResourceProfileLimits:
        if profile == "polyglot_ml":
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
