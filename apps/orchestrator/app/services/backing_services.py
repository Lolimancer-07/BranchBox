"""Detection and isolated lifecycle management for ephemeral Postgres/Redis backing sidecars."""

from __future__ import annotations

import json
import logging
import os
import re
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urlparse, urlunparse

from docker.errors import APIError, ImageNotFound, NotFound

logger = logging.getLogger("branchbox.backing_services")

POSTGRES_IMAGE = "postgres:16-alpine"
REDIS_IMAGE = "redis:7-alpine"

POSTGRES_UID_GID = "70:70"
REDIS_UID_GID = "999:1000"

_SKIP_DIRS = {
    ".git",
    "node_modules",
    ".venv",
    "venv",
    "__pycache__",
    ".next",
    "dist",
    "build",
    "target",
    ".branchbox",
}

_COMPOSE_FILES = {
    "docker-compose.yml",
    "docker-compose.yaml",
    "compose.yml",
    "compose.yaml",
}

_ENV_CANDIDATES = (
    ".env.example",
    ".env.sample",
    ".env.template",
    ".env.local.example",
    ".env.dist",
)

_PG_PY_PACKAGES = {
    "psycopg2",
    "psycopg2-binary",
    "psycopg",
    "psycopg-binary",
    "asyncpg",
    "pg8000",
    "aiopg",
    "pygresql",
}

_REDIS_PY_PACKAGES = {
    "redis",
    "aioredis",
    "aredis",
    "django-redis",
    "flask-redis",
    "channels-redis",
    "rq",
    "dramatiq",
    "arq",
}

_PG_JS_PACKAGES = {
    "pg",
    "pg-promise",
    "postgres",
    "@vercel/postgres",
    "@neondatabase/serverless",
    "@prisma/adapter-pg",
    "slonik",
    "@mikro-orm/postgresql",
}

_REDIS_JS_PACKAGES = {
    "redis",
    "ioredis",
    "@redis/client",
    "@upstash/redis",
    "bull",
    "bullmq",
    "connect-redis",
}

_PG_GO_MARKERS = (
    "github.com/lib/pq",
    "github.com/jackc/pgx",
    "gorm.io/driver/postgres",
    "uptrace/bun/driver/pgdialect",
)

_REDIS_GO_MARKERS = (
    "github.com/redis/go-redis",
    "github.com/go-redis/redis",
    "github.com/gomodule/redigo",
    "github.com/rueian/rueidis",
)

_REQ_NAME_RE = re.compile(r"^([A-Za-z0-9][A-Za-z0-9_.-]*)")
_PYPROJECT_PG_RE = re.compile(r"['\"](psycopg2(?:-binary)?|psycopg(?:-binary)?|asyncpg|pg8000|aiopg)(?:[><=!~;\s\['\"]|$)")
_PYPROJECT_REDIS_RE = re.compile(
    r"['\"](redis|aioredis|aredis|django-redis|flask-redis|channels-redis|rq|dramatiq|arq)(?:[><=!~;\s\['\"]|$)"
)
_CARGO_PG_RE = re.compile(r"(?:^\s*(?:postgres|tokio-postgres|deadpool-postgres)\s*=|\"postgres\")", re.MULTILINE)
_CARGO_REDIS_RE = re.compile(r"^\s*(?:redis|deadpool-redis|fred)\s*=", re.MULTILINE)
_GEM_PG_RE = re.compile(r"\bgem\s+['\"]pg['\"]")
_GEM_REDIS_RE = re.compile(r"\bgem\s+['\"](?:redis|sidekiq)['\"]")
_LOCAL_HOST_SET = {"localhost", "127.0.0.1", "0.0.0.0", "postgres", "postgresql", "db", "redis", "cache"}


@dataclass
class BackingRequirements:
    needs_postgres: bool = False
    needs_redis: bool = False
    explicit_sqlite: bool = False
    reasons: list[str] = field(default_factory=list)


@dataclass
class StartedBackingServices:
    postgres_running: bool = False
    redis_running: bool = False
    postgres_container_id: str | None = None
    redis_container_id: str | None = None
    env_overrides: dict[str, str] = field(default_factory=dict)
    notes: list[str] = field(default_factory=list)


def pg_container_name(instance_id: str) -> str:
    return f"branchbox-pg-{instance_id}"


def redis_container_name(instance_id: str) -> str:
    return f"branchbox-redis-{instance_id}"


def _read_text_safe(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return ""


def _inspect_raw_env_examples(repo_dir: Path, req: BackingRequirements) -> None:
    for candidate in _ENV_CANDIDATES:
        env_path = repo_dir / candidate
        if not env_path.is_file():
            continue
        text = _read_text_safe(env_path)
        for line in text.splitlines():
            stripped = line.strip()
            if not stripped or stripped.startswith("#") or "=" not in stripped:
                continue
            if stripped.startswith("export "):
                stripped = stripped[len("export ") :].strip()
            key, raw_val = stripped.split("=", 1)
            clean_key = key.strip().upper()
            val_clean = raw_val.strip().strip("\"'").lower()
            if clean_key == "DATABASE_URL" and val_clean.startswith("sqlite"):
                req.explicit_sqlite = True
            if "postgres://" in val_clean or "postgresql://" in val_clean:
                req.needs_postgres = True
                if "env:postgres" not in req.reasons:
                    req.reasons.append("env:postgres")
            if "redis://" in val_clean or "rediss://" in val_clean:
                req.needs_redis = True
                if "env:redis" not in req.reasons:
                    req.reasons.append("env:redis")
            if clean_key in {"POSTGRES_HOST", "PGHOST", "POSTGRES_DB", "PGDATABASE"} and "sqlite" not in val_clean:
                req.needs_postgres = True
                if "env:pg_vars" not in req.reasons:
                    req.reasons.append("env:pg_vars")
            if clean_key in {"REDIS_HOST", "REDIS_URL", "REDIS_URI"} and val_clean:
                req.needs_redis = True
                if "env:redis_vars" not in req.reasons:
                    req.reasons.append("env:redis_vars")


def _scan_hydrated_env(hydrated_env: dict[str, str], req: BackingRequirements) -> None:
    for key, val in hydrated_env.items():
        uk = key.upper()
        lv = (val or "").strip().lower()
        if "postgres://" in lv or "postgresql://" in lv:
            req.needs_postgres = True
            if "hydrated:postgres" not in req.reasons:
                req.reasons.append("hydrated:postgres")
        elif uk in {"POSTGRES_HOST", "PGHOST", "POSTGRES_DB", "PGDATABASE"} and lv and "sqlite" not in lv:
            req.needs_postgres = True
            if "hydrated:pg_vars" not in req.reasons:
                req.reasons.append("hydrated:pg_vars")

        if "redis://" in lv or "rediss://" in lv:
            req.needs_redis = True
            if "hydrated:redis" not in req.reasons:
                req.reasons.append("hydrated:redis")
        elif uk in {"REDIS_HOST", "REDIS_URL", "REDIS_URI"} and lv:
            req.needs_redis = True
            if "hydrated:redis_vars" not in req.reasons:
                req.reasons.append("hydrated:redis_vars")


def _scan_requirements_txt(text: str, req: BackingRequirements) -> None:
    for line in text.splitlines():
        stripped = line.split("#", 1)[0].strip()
        if not stripped or stripped.startswith(("-", "--")):
            continue
        match = _REQ_NAME_RE.match(stripped)
        if not match:
            continue
        pkg = match.group(1).lower().replace("_", "-")
        if pkg in _PG_PY_PACKAGES and not req.needs_postgres:
            req.needs_postgres = True
            req.reasons.append(f"python:{pkg}")
        if pkg in _REDIS_PY_PACKAGES and not req.needs_redis:
            req.needs_redis = True
            req.reasons.append(f"python:{pkg}")


def _scan_package_json(text: str, req: BackingRequirements) -> None:
    try:
        data = json.loads(text)
    except Exception:
        return
    if not isinstance(data, dict):
        return
    deps: dict[str, Any] = {}
    for section in ("dependencies", "devDependencies", "optionalDependencies"):
        sec = data.get(section)
        if isinstance(sec, dict):
            deps.update(sec)
    for name in deps:
        lname = str(name).strip().lower()
        if lname in _PG_JS_PACKAGES and not req.needs_postgres:
            req.needs_postgres = True
            req.reasons.append(f"node:{lname}")
        if lname in _REDIS_JS_PACKAGES and not req.needs_redis:
            req.needs_redis = True
            req.reasons.append(f"node:{lname}")


def detect_backing_requirements(
    repo_dir: Path,
    hydrated_env: dict[str, str] | None = None,
) -> BackingRequirements:
    """Detect whether the repository expects Postgres and/or Redis backing services."""
    req = BackingRequirements()
    _inspect_raw_env_examples(repo_dir, req)
    if hydrated_env:
        _scan_hydrated_env(hydrated_env, req)

    seen_files = 0
    for root, dirs, files in os.walk(repo_dir):
        dirs[:] = [d for d in sorted(dirs) if d not in _SKIP_DIRS]
        rel = Path(root).relative_to(repo_dir)
        if len(rel.parts) > 3:
            dirs[:] = []
            continue

        for fname in sorted(files):
            seen_files += 1
            if seen_files > 1500:
                break
            low = fname.lower()
            fpath = Path(root) / fname

            if low in _COMPOSE_FILES:
                content = _read_text_safe(fpath).lower()
                if re.search(r"^\s*image:\s*['\"]?(?:[\w.-]+/)?(?:postgres|postgis|timescale/timescaledb|pgvector)", content, re.M):
                    req.needs_postgres = True
                    if "compose:postgres" not in req.reasons:
                        req.reasons.append("compose:postgres")
                if re.search(r"^\s*image:\s*['\"]?(?:[\w.-]+/)?(?:redis|valkey/valkey)\b", content, re.M):
                    req.needs_redis = True
                    if "compose:redis" not in req.reasons:
                        req.reasons.append("compose:redis")
            elif low.startswith("requirements") and low.endswith(".txt"):
                _scan_requirements_txt(_read_text_safe(fpath), req)
            elif low in {"pyproject.toml", "pipfile"}:
                content = _read_text_safe(fpath).lower()
                if _PYPROJECT_PG_RE.search(content):
                    req.needs_postgres = True
                    if "pyproject:postgres" not in req.reasons:
                        req.reasons.append("pyproject:postgres")
                if _PYPROJECT_REDIS_RE.search(content):
                    req.needs_redis = True
                    if "pyproject:redis" not in req.reasons:
                        req.reasons.append("pyproject:redis")
            elif low == "package.json":
                _scan_package_json(_read_text_safe(fpath), req)
            elif low == "go.mod":
                content = _read_text_safe(fpath).lower()
                if any(marker in content for marker in _PG_GO_MARKERS):
                    req.needs_postgres = True
                    if "go:postgres" not in req.reasons:
                        req.reasons.append("go:postgres")
                if any(marker in content for marker in _REDIS_GO_MARKERS):
                    req.needs_redis = True
                    if "go:redis" not in req.reasons:
                        req.reasons.append("go:redis")
            elif low == "cargo.toml":
                content = _read_text_safe(fpath).lower()
                if _CARGO_PG_RE.search(content):
                    req.needs_postgres = True
                    if "rust:postgres" not in req.reasons:
                        req.reasons.append("rust:postgres")
                if _CARGO_REDIS_RE.search(content):
                    req.needs_redis = True
                    if "rust:redis" not in req.reasons:
                        req.reasons.append("rust:redis")
            elif low == "gemfile":
                content = _read_text_safe(fpath).lower()
                if _GEM_PG_RE.search(content):
                    req.needs_postgres = True
                    if "ruby:pg" not in req.reasons:
                        req.reasons.append("ruby:pg")
                if _GEM_REDIS_RE.search(content):
                    req.needs_redis = True
                    if "ruby:redis" not in req.reasons:
                        req.reasons.append("ruby:redis")

        if seen_files > 1500:
            break

    # Respect explicit SQLite configuration unless a compose file or explicit Postgres URL also demands Postgres.
    if req.explicit_sqlite and not any(
        r in req.reasons for r in ("env:postgres", "hydrated:postgres", "compose:postgres")
    ):
        req.needs_postgres = False

    return req


def _extract_postgres_creds(hydrated_env: dict[str, str] | None) -> tuple[str, str, str]:
    env = hydrated_env or {}
    user = (env.get("POSTGRES_USER") or env.get("PGUSER") or "").strip()
    password = (env.get("POSTGRES_PASSWORD") or env.get("PGPASSWORD") or "").strip()
    db = (env.get("POSTGRES_DB") or env.get("PGDATABASE") or "").strip()

    for key in ("DATABASE_URL", "POSTGRES_URL", "POSTGRES_URI", "POSTGRESQL_URL"):
        raw = (env.get(key) or "").strip()
        if not raw or "postgres" not in raw.lower():
            continue
        try:
            parsed = urlparse(raw)
        except ValueError:
            continue
        if parsed.username and not user:
            user = parsed.username
        if parsed.password and not password:
            password = parsed.password
        path_db = (parsed.path or "").lstrip("/").strip()
        if path_db and not db:
            db = path_db
        break

    user = user if user and user != "branchbox-dev" else "branchbox"
    secret_val = (
        password if password and password != "branchbox-dev" else "branchbox"  # noqa: S105
    )
    db = db if db and db != "branchbox-dev" else "branchbox"
    return user, secret_val, db


def _rewrite_postgres_url(raw: str, *, user: str, password: str, db: str) -> str:
    stripped = (raw or "").strip()
    if not stripped or stripped == "branchbox-dev":
        return f"postgresql://{user}:{password}@postgres:5432/{db}"
    if stripped.startswith("sqlite://"):
        return f"postgresql://{user}:{password}@postgres:5432/{db}"
    try:
        parsed = urlparse(stripped)
    except ValueError:
        return f"postgresql://{user}:{password}@postgres:5432/{db}"
    scheme = parsed.scheme or "postgresql"
    if "postgres" not in scheme.lower():
        return stripped
    netloc = f"{user}:{password}@postgres:5432"
    path = f"/{db}"
    return urlunparse((scheme, netloc, path, parsed.params, parsed.query, parsed.fragment))


def _rewrite_redis_url(raw: str) -> str:
    stripped = (raw or "").strip()
    if not stripped or stripped == "branchbox-dev":
        return "redis://redis:6379/0"
    try:
        parsed = urlparse(stripped)
    except ValueError:
        return "redis://redis:6379/0"
    if parsed.scheme not in {"redis", "rediss"}:
        return "redis://redis:6379/0"
    netloc = "redis:6379"
    path = parsed.path or "/0"
    return urlunparse(("redis", netloc, path, parsed.params, parsed.query, parsed.fragment))


def compute_backing_env(
    hydrated_env: dict[str, str] | None,
    *,
    postgres_creds: tuple[str, str, str] | None,
    redis_started: bool,
    explicit_sqlite: bool = False,
) -> dict[str, str]:
    """Compute container runtime environment overrides pointing to isolated backing sidecars."""
    env = hydrated_env or {}
    overrides: dict[str, str] = {}

    if postgres_creds is not None:
        pg_user, pg_pass, pg_db = postgres_creds
        default_pg_url = f"postgresql://{pg_user}:{pg_pass}@postgres:5432/{pg_db}"
        overrides.update(
            {
                "PGHOST": "postgres",
                "PGPORT": "5432",
                "PGUSER": pg_user,
                "PGPASSWORD": pg_pass,
                "PGDATABASE": pg_db,
                "POSTGRES_HOST": "postgres",
                "POSTGRES_PORT": "5432",
                "POSTGRES_USER": pg_user,
                "POSTGRES_PASSWORD": pg_pass,
                "POSTGRES_DB": pg_db,
            }
        )
        for key in ("DATABASE_URL", "POSTGRES_URL", "POSTGRES_URI", "POSTGRESQL_URL", "SQLALCHEMY_DATABASE_URI"):
            if key in env:
                existing = env[key]
                if explicit_sqlite and key == "DATABASE_URL" and existing.strip().lower().startswith("sqlite"):
                    continue
                if (
                    existing.strip() in {"", "branchbox-dev", "sqlite:////app/data/branchbox.db"}
                    or "postgres" in existing.lower()
                ):
                    overrides[key] = _rewrite_postgres_url(existing, user=pg_user, password=pg_pass, db=pg_db)
        if not explicit_sqlite and "DATABASE_URL" not in overrides:
            overrides["DATABASE_URL"] = default_pg_url

    if redis_started:
        overrides["REDIS_HOST"] = "redis"
        overrides["REDIS_PORT"] = "6379"
        if "REDIS_PASSWORD" in env:
            overrides["REDIS_PASSWORD"] = ""
        for key in ("REDIS_URL", "REDIS_URI", "CELERY_BROKER_URL", "CELERY_RESULT_BACKEND"):
            if key in env:
                existing = env[key]
                if existing.strip() in {"", "branchbox-dev"} or "redis" in existing.lower():
                    overrides[key] = _rewrite_redis_url(existing)
        if "REDIS_URL" not in overrides:
            overrides["REDIS_URL"] = "redis://redis:6379/0"

    return overrides


def _wait_container_exec_ready(container: Any, cmd: list[str], *, timeout_s: float) -> bool:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        try:
            container.reload()
            if container.status in {"exited", "dead"}:
                return False
            res = container.exec_run(cmd, demux=False)
            if res.exit_code == 0:
                return True
        except Exception as exc:
            logger.debug("Backing readiness check retry: %s", exc)
        time.sleep(0.3)
    return False


def start_backing_services(
    docker_client: Any,
    *,
    session_id: str,
    instance_id: str,
    net_name: str,
    effective_runtime: str,
    requirements: BackingRequirements,
    hydrated_env: dict[str, str] | None = None,
) -> StartedBackingServices:
    """Start isolated ephemeral Postgres and/or Redis containers on the branch network."""
    result = StartedBackingServices()
    pg_creds: tuple[str, str, str] | None = None
    now_str = str(int(time.time()))

    if requirements.needs_postgres:
        pg_name = pg_container_name(instance_id)
        try:
            docker_client.images.get(POSTGRES_IMAGE)
            try:
                docker_client.containers.get(pg_name).remove(force=True)
            except NotFound:
                pass
            pg_user, pg_pass, pg_db = _extract_postgres_creds(hydrated_env)
            pg_container = docker_client.containers.run(
                image=POSTGRES_IMAGE,
                name=pg_name,
                detach=True,
                user=POSTGRES_UID_GID,
                runtime=effective_runtime,
                network=net_name,
                networking_config={
                    net_name: docker_client.api.create_endpoint_config(
                        aliases=["postgres", "db", "postgresql"]
                    )
                },
                mem_limit="256m",
                memswap_limit=256 * 1024 * 1024,
                nano_cpus=500_000_000,
                pids_limit=64,
                cap_drop=["ALL"],
                read_only=True,
                security_opt=["no-new-privileges:true"],
                tmpfs={
                    "/var/lib/postgresql/data": "rw,noexec,nosuid,nodev,uid=70,gid=70,mode=0700,size=128m",
                    "/var/run/postgresql": "rw,noexec,nosuid,nodev,uid=70,gid=70,mode=0775,size=16m",
                    "/tmp": "rw,noexec,nosuid,nodev,mode=1777,size=32m",
                },
                environment={
                    "POSTGRES_USER": pg_user,
                    "POSTGRES_PASSWORD": pg_pass,
                    "POSTGRES_DB": pg_db,
                    "PGDATA": "/var/lib/postgresql/data/pgdata",
                },
                labels={
                    "branchbox.managed": "true",
                    "branchbox.role": "backing",
                    "branchbox.backing_service": "postgres",
                    "branchbox.session_id": session_id,
                    "branchbox.instance_id": instance_id,
                    "branchbox.created_at": now_str,
                },
            )
            pg_ready = _wait_container_exec_ready(
                pg_container,
                ["pg_isready", "-U", pg_user, "-d", pg_db],
                timeout_s=15.0,
            )
            result.postgres_running = True
            result.postgres_container_id = str(pg_container.id)
            pg_creds = (pg_user, pg_pass, pg_db)
            if pg_ready:
                result.notes.append(f"Started ephemeral {POSTGRES_IMAGE} (host=postgres:5432, db={pg_db})")
            else:
                result.notes.append(f"Started ephemeral {POSTGRES_IMAGE} (still initializing db={pg_db})")
        except ImageNotFound:
            msg = f"Skipping Postgres backing sidecar: '{POSTGRES_IMAGE}' not cached locally."
            logger.warning(msg)
            result.notes.append(msg)
        except APIError as exc:
            msg = f"Could not start Postgres backing sidecar: {exc}"
            logger.warning(msg)
            result.notes.append(msg)

    if requirements.needs_redis:
        redis_name = redis_container_name(instance_id)
        try:
            docker_client.images.get(REDIS_IMAGE)
            try:
                docker_client.containers.get(redis_name).remove(force=True)
            except NotFound:
                pass
            redis_container = docker_client.containers.run(
                image=REDIS_IMAGE,
                name=redis_name,
                detach=True,
                user=REDIS_UID_GID,
                runtime=effective_runtime,
                network=net_name,
                networking_config={
                    net_name: docker_client.api.create_endpoint_config(
                        aliases=["redis", "cache"]
                    )
                },
                command=["redis-server", "--save", "", "--appendonly", "no"],
                mem_limit="64m",
                memswap_limit=64 * 1024 * 1024,
                nano_cpus=200_000_000,
                pids_limit=32,
                cap_drop=["ALL"],
                read_only=True,
                security_opt=["no-new-privileges:true"],
                tmpfs={
                    "/data": "rw,noexec,nosuid,nodev,uid=999,gid=1000,mode=0755,size=64m",
                    "/tmp": "rw,noexec,nosuid,nodev,mode=1777,size=16m",
                },
                labels={
                    "branchbox.managed": "true",
                    "branchbox.role": "backing",
                    "branchbox.backing_service": "redis",
                    "branchbox.session_id": session_id,
                    "branchbox.instance_id": instance_id,
                    "branchbox.created_at": now_str,
                },
            )
            redis_ready = _wait_container_exec_ready(
                redis_container,
                ["redis-cli", "ping"],
                timeout_s=8.0,
            )
            result.redis_running = True
            result.redis_container_id = str(redis_container.id)
            suffix = "ready" if redis_ready else "starting"
            result.notes.append(f"Started ephemeral {REDIS_IMAGE} (host=redis:6379, {suffix})")
        except ImageNotFound:
            msg = f"Skipping Redis backing sidecar: '{REDIS_IMAGE}' not cached locally."
            logger.warning(msg)
            result.notes.append(msg)
        except APIError as exc:
            msg = f"Could not start Redis backing sidecar: {exc}"
            logger.warning(msg)
            result.notes.append(msg)

    result.env_overrides = compute_backing_env(
        hydrated_env,
        postgres_creds=pg_creds,
        redis_started=result.redis_running,
        explicit_sqlite=requirements.explicit_sqlite,
    )
    return result
