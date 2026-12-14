"""Detection and isolated lifecycle management for ephemeral backing sidecars.

Supported kinds: Postgres, MySQL/MariaDB, Redis/Valkey, and MongoDB. Each
sidecar is attached only to the branch's isolated network, has no host ports
or host mounts, and uses bounded tmpfs storage for its data directory.
"""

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
MYSQL_IMAGE = "mysql:8.4"
MONGO_IMAGE = "mongo:7"
REDIS_IMAGE = "redis:7-alpine"

POSTGRES_UID_GID = "70:70"
MYSQL_UID_GID = "999:999"
MONGO_UID_GID = "999:999"
REDIS_UID_GID = "999:1000"

DEFAULT_DATA_SIZE = "128m"
DEFAULT_SIDECARS_PER_BRANCH = 3
DEFAULT_SIDECARS_TOTAL = 16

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

_MYSQL_PY_PACKAGES = {
    "mysqlclient",
    "pymysql",
    "mysql-connector-python",
    "mysql-connector",
    "aiomysql",
    "asyncmy",
    "mariadb",
    "sqlalchemy-mysql",
}

_MONGO_PY_PACKAGES = {
    "pymongo",
    "motor",
    "mongoengine",
    "beanie",
    "umongo",
    "mongomock",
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

_MYSQL_JS_PACKAGES = {
    "mysql",
    "mysql2",
    "mariadb",
    "@mysql/xdevapi",
}

_MONGO_JS_PACKAGES = {
    "mongodb",
    "mongoose",
    "mongodb-memory-server",
    "@mongoosejs/double",
    "typegoose",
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

_MYSQL_GO_MARKERS = (
    "github.com/go-sql-driver/mysql",
    "gorm.io/driver/mysql",
)

_MONGO_GO_MARKERS = (
    "go.mongodb.org/mongo-driver",
    "gopkg.in/mgo.v2",
    "github.com/globalsign/mgo",
)

_REQ_NAME_RE = re.compile(r"^([A-Za-z0-9][A-Za-z0-9_.-]*)")
_PYPROJECT_PG_RE = re.compile(r"['\"](psycopg2(?:-binary)?|psycopg(?:-binary)?|asyncpg|pg8000|aiopg)(?:[><=!~;\s\['\"]|$)")
_PYPROJECT_REDIS_RE = re.compile(
    r"['\"](redis|aioredis|aredis|django-redis|flask-redis|channels-redis|rq|dramatiq|arq)(?:[><=!~;\s\['\"]|$)"
)
_PYPROJECT_MYSQL_RE = re.compile(
    r"['\"](mysqlclient|pymysql|mysql-connector-python|aiomysql|asyncmy|mariadb)(?:[><=!~;\s\['\"]|$)"
)
_PYPROJECT_MONGO_RE = re.compile(r"['\"](pymongo|motor|mongoengine|beanie|umongo)(?:[><=!~;\s\['\"]|$)")
_CARGO_PG_RE = re.compile(r"(?:^\s*(?:postgres|tokio-postgres|deadpool-postgres)\s*=|\"postgres\")", re.MULTILINE)
_CARGO_REDIS_RE = re.compile(r"^\s*(?:redis|deadpool-redis|fred)\s*=", re.MULTILINE)
_CARGO_MYSQL_RE = re.compile(r"^\s*(?:mysql|mysql_async|sqlx)\s*=", re.MULTILINE)
_CARGO_MONGO_RE = re.compile(r"^\s*(?:mongodb|mongo_driver)\s*=", re.MULTILINE)
_GEM_PG_RE = re.compile(r"\bgem\s+['\"]pg['\"]")
_GEM_REDIS_RE = re.compile(r"\bgem\s+['\"](?:redis|sidekiq)['\"]")
_GEM_MYSQL_RE = re.compile(r"\bgem\s+['\"](?:mysql2|trilogy)['\"]")
_GEM_MONGO_RE = re.compile(r"\bgem\s+['\"](?:mongo|mongoid)['\"]")
_COMPOSER_MYSQL_RE = re.compile(r"\"(?:doctrine/dbal|illuminate/database|ext-pdo-mysql)\"")
_COMPOSER_MONGO_RE = re.compile(r"\"(?:mongodb/mongodb|doctrine/mongodb-odm)\"")
_PRISMA_PROVIDER_RE = re.compile(r"provider\s*=\s*[\"'](postgresql|postgres|mysql|mongodb|sqlite)[\"']", re.I)
_LOCAL_HOST_SET = {
    "localhost",
    "127.0.0.1",
    "0.0.0.0",
    "postgres",
    "postgresql",
    "db",
    "redis",
    "cache",
    "mysql",
    "mariadb",
    "mongo",
    "mongodb",
}


_SAFE_TAG_VERSION_RE = re.compile(r"^[0-9][0-9a-zA-Z.-]{0,23}$")


def resolve_backing_image(kind: str, version: str | None) -> str:
    defaults = {
        "postgres": POSTGRES_IMAGE,
        "mysql": MYSQL_IMAGE,
        "mongo": MONGO_IMAGE,
        "redis": REDIS_IMAGE,
    }
    bases = {
        "postgres": "postgres",
        "mysql": "mysql",
        "mongo": "mongo",
        "redis": "redis",
    }
    clean = (version or "").strip()
    if clean and _SAFE_TAG_VERSION_RE.match(clean):
        base = bases.get(kind, kind)
        return f"{base}:{clean}"
    return defaults[kind]


@dataclass
class BackingRequirements:
    needs_postgres: bool = False
    needs_mysql: bool = False
    needs_redis: bool = False
    needs_mongo: bool = False
    explicit_sqlite: bool = False
    reasons: list[str] = field(default_factory=list)
    versions: dict[str, str] = field(default_factory=dict)
    databases: dict[str, str] = field(default_factory=dict)
    env_vars: dict[str, str] = field(default_factory=dict)

    @property
    def requested_kinds(self) -> list[str]:
        kinds: list[str] = []
        if self.needs_postgres:
            kinds.append("postgres")
        if self.needs_mysql:
            kinds.append("mysql")
        if self.needs_redis:
            kinds.append("redis")
        if self.needs_mongo:
            kinds.append("mongo")
        return kinds

    def apply_declared(self, declared: list[object]) -> None:
        for item in declared:
            kind = getattr(item, "kind", item)
            if kind == "postgres":
                self.needs_postgres = True
            elif kind == "mysql":
                self.needs_mysql = True
            elif kind == "redis":
                self.needs_redis = True
            elif kind == "mongo":
                self.needs_mongo = True
            ver = getattr(item, "version", None)
            db = getattr(item, "database", None)
            evar = getattr(item, "env_var", None)
            if isinstance(kind, str):
                if isinstance(ver, str) and ver.strip():
                    self.versions[kind] = ver.strip()
                if isinstance(db, str) and db.strip():
                    self.databases[kind] = db.strip()
                if isinstance(evar, str) and evar.strip():
                    self.env_vars[kind] = evar.strip()


@dataclass
class BackingServiceStatus:
    kind: str
    container_id: str | None = None
    running: bool = False
    ready: bool = False
    detail: str = ""


@dataclass
class StartedBackingServices:
    postgres_running: bool = False
    redis_running: bool = False
    mysql_running: bool = False
    mongo_running: bool = False
    postgres_container_id: str | None = None
    redis_container_id: str | None = None
    mysql_container_id: str | None = None
    mongo_container_id: str | None = None
    env_overrides: dict[str, str] = field(default_factory=dict)
    notes: list[str] = field(default_factory=list)
    statuses: list[BackingServiceStatus] = field(default_factory=list)

    @property
    def container_ids(self) -> dict[str, str]:
        out: dict[str, str] = {}
        for kind, cid in (
            ("postgres", self.postgres_container_id),
            ("mysql", self.mysql_container_id),
            ("redis", self.redis_container_id),
            ("mongo", self.mongo_container_id),
        ):
            if cid:
                out[kind] = cid
        return out


def pg_container_name(instance_id: str) -> str:
    return f"branchbox-pg-{instance_id}"


def mysql_container_name(instance_id: str) -> str:
    return f"branchbox-mysql-{instance_id}"


def mongo_container_name(instance_id: str) -> str:
    return f"branchbox-mongo-{instance_id}"


def redis_container_name(instance_id: str) -> str:
    return f"branchbox-redis-{instance_id}"


def backing_container_names(instance_id: str) -> tuple[str, ...]:
    return (
        pg_container_name(instance_id),
        mysql_container_name(instance_id),
        mongo_container_name(instance_id),
        redis_container_name(instance_id),
    )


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
            if "mysql://" in val_clean or "mariadb://" in val_clean:
                req.needs_mysql = True
                if "env:mysql" not in req.reasons:
                    req.reasons.append("env:mysql")
            if "mongodb://" in val_clean or "mongodb+srv://" in val_clean:
                req.needs_mongo = True
                if "env:mongo" not in req.reasons:
                    req.reasons.append("env:mongo")
            if "redis://" in val_clean or "rediss://" in val_clean:
                req.needs_redis = True
                if "env:redis" not in req.reasons:
                    req.reasons.append("env:redis")
            if clean_key in {"POSTGRES_HOST", "PGHOST", "POSTGRES_DB", "PGDATABASE"} and "sqlite" not in val_clean:
                req.needs_postgres = True
                if "env:pg_vars" not in req.reasons:
                    req.reasons.append("env:pg_vars")
            if clean_key in {"MYSQL_HOST", "MYSQL_DATABASE", "DB_HOST"} and "sqlite" not in val_clean:
                req.needs_mysql = True
                if "env:mysql_vars" not in req.reasons:
                    req.reasons.append("env:mysql_vars")
            if clean_key in {"MONGO_URL", "MONGODB_URI", "MONGO_URI", "MONGODB_URL"} and val_clean:
                req.needs_mongo = True
                if "env:mongo_vars" not in req.reasons:
                    req.reasons.append("env:mongo_vars")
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

        if "mysql://" in lv or "mariadb://" in lv:
            req.needs_mysql = True
            if "hydrated:mysql" not in req.reasons:
                req.reasons.append("hydrated:mysql")
        elif uk in {"MYSQL_HOST", "MYSQL_DATABASE"} and lv:
            req.needs_mysql = True
            if "hydrated:mysql_vars" not in req.reasons:
                req.reasons.append("hydrated:mysql_vars")

        if "mongodb://" in lv or "mongodb+srv://" in lv:
            req.needs_mongo = True
            if "hydrated:mongo" not in req.reasons:
                req.reasons.append("hydrated:mongo")
        elif uk in {"MONGO_URL", "MONGODB_URI", "MONGO_URI", "MONGODB_URL"} and lv:
            req.needs_mongo = True
            if "hydrated:mongo_vars" not in req.reasons:
                req.reasons.append("hydrated:mongo_vars")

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
        if pkg in _MYSQL_PY_PACKAGES and not req.needs_mysql:
            req.needs_mysql = True
            req.reasons.append(f"python:{pkg}")
        if pkg in _MONGO_PY_PACKAGES and not req.needs_mongo:
            req.needs_mongo = True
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
        if lname in _MYSQL_JS_PACKAGES and not req.needs_mysql:
            req.needs_mysql = True
            req.reasons.append(f"node:{lname}")
        if lname in _MONGO_JS_PACKAGES and not req.needs_mongo:
            req.needs_mongo = True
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
                if re.search(r"^\s*image:\s*['\"]?(?:[\w.-]+/)?(?:mysql|mariadb|percona)", content, re.M):
                    req.needs_mysql = True
                    if "compose:mysql" not in req.reasons:
                        req.reasons.append("compose:mysql")
                if re.search(r"^\s*image:\s*['\"]?(?:[\w.-]+/)?(?:mongo|mongodb)", content, re.M):
                    req.needs_mongo = True
                    if "compose:mongo" not in req.reasons:
                        req.reasons.append("compose:mongo")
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
                if _PYPROJECT_MYSQL_RE.search(content):
                    req.needs_mysql = True
                    if "pyproject:mysql" not in req.reasons:
                        req.reasons.append("pyproject:mysql")
                if _PYPROJECT_MONGO_RE.search(content):
                    req.needs_mongo = True
                    if "pyproject:mongo" not in req.reasons:
                        req.reasons.append("pyproject:mongo")
                if _PYPROJECT_REDIS_RE.search(content):
                    req.needs_redis = True
                    if "pyproject:redis" not in req.reasons:
                        req.reasons.append("pyproject:redis")
            elif low == "package.json":
                _scan_package_json(_read_text_safe(fpath), req)
            elif low == "schema.prisma":
                provider = _PRISMA_PROVIDER_RE.search(_read_text_safe(fpath))
                if provider:
                    kind = provider.group(1).lower()
                    if kind in {"postgres", "postgresql"}:
                        req.needs_postgres = True
                        req.reasons.append("prisma:postgres")
                    elif kind == "mysql":
                        req.needs_mysql = True
                        req.reasons.append("prisma:mysql")
                    elif kind == "mongodb":
                        req.needs_mongo = True
                        req.reasons.append("prisma:mongodb")
            elif low == "composer.json":
                content = _read_text_safe(fpath).lower()
                if _COMPOSER_MYSQL_RE.search(content):
                    req.needs_mysql = True
                    if "php:mysql" not in req.reasons:
                        req.reasons.append("php:mysql")
                if _COMPOSER_MONGO_RE.search(content):
                    req.needs_mongo = True
                    if "php:mongo" not in req.reasons:
                        req.reasons.append("php:mongo")
            elif low == "go.mod":
                content = _read_text_safe(fpath).lower()
                if any(marker in content for marker in _PG_GO_MARKERS):
                    req.needs_postgres = True
                    if "go:postgres" not in req.reasons:
                        req.reasons.append("go:postgres")
                if any(marker in content for marker in _MYSQL_GO_MARKERS):
                    req.needs_mysql = True
                    if "go:mysql" not in req.reasons:
                        req.reasons.append("go:mysql")
                if any(marker in content for marker in _MONGO_GO_MARKERS):
                    req.needs_mongo = True
                    if "go:mongo" not in req.reasons:
                        req.reasons.append("go:mongo")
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
                if _CARGO_MYSQL_RE.search(content):
                    req.needs_mysql = True
                    if "rust:mysql" not in req.reasons:
                        req.reasons.append("rust:mysql")
                if _CARGO_MONGO_RE.search(content):
                    req.needs_mongo = True
                    if "rust:mongo" not in req.reasons:
                        req.reasons.append("rust:mongo")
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
                if _GEM_MYSQL_RE.search(content):
                    req.needs_mysql = True
                    if "ruby:mysql" not in req.reasons:
                        req.reasons.append("ruby:mysql")
                if _GEM_MONGO_RE.search(content):
                    req.needs_mongo = True
                    if "ruby:mongo" not in req.reasons:
                        req.reasons.append("ruby:mongo")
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


def _extract_mysql_creds(hydrated_env: dict[str, str] | None) -> tuple[str, str, str]:
    env = hydrated_env or {}
    user = (env.get("MYSQL_USER") or "").strip()
    password = (env.get("MYSQL_PASSWORD") or env.get("MYSQL_ROOT_PASSWORD") or "").strip()
    db = (env.get("MYSQL_DATABASE") or "").strip()

    for key in ("DATABASE_URL", "MYSQL_URL", "MYSQL_URI"):
        raw = (env.get(key) or "").strip()
        if not raw or not ("mysql" in raw.lower() or "mariadb" in raw.lower()):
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
    secret_val = password if password and password != "branchbox-dev" else "branchbox"  # noqa: S105
    db = db if db and db != "branchbox-dev" else "branchbox"
    return user, secret_val, db


def _extract_mongo_db(hydrated_env: dict[str, str] | None) -> str:
    env = hydrated_env or {}
    db = (env.get("MONGO_DATABASE") or env.get("MONGO_DB") or "").strip()
    for key in ("MONGO_URL", "MONGODB_URI", "MONGO_URI", "MONGODB_URL"):
        raw = (env.get(key) or "").strip()
        if not raw:
            continue
        try:
            parsed = urlparse(raw)
        except ValueError:
            continue
        path_db = (parsed.path or "").lstrip("/").strip()
        if path_db and not db:
            db = path_db
        break
    return db if db and db != "branchbox-dev" else "branchbox"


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


def _rewrite_mysql_url(raw: str, *, user: str, password: str, db: str) -> str:
    stripped = (raw or "").strip()
    if not stripped or stripped == "branchbox-dev":
        return f"mysql://{user}:{password}@mysql:3306/{db}"
    try:
        parsed = urlparse(stripped)
    except ValueError:
        return f"mysql://{user}:{password}@mysql:3306/{db}"
    scheme = parsed.scheme or "mysql"
    if scheme.lower() not in {"mysql", "mysql+pymysql", "mysql+mysqldb", "mariadb", "mariadb+pymysql"}:
        return stripped
    netloc = f"{user}:{password}@mysql:3306"
    path = f"/{db}"
    return urlunparse((scheme, netloc, path, parsed.params, parsed.query, parsed.fragment))


def _rewrite_mongo_url(raw: str, *, db: str) -> str:
    stripped = (raw or "").strip()
    if not stripped or stripped == "branchbox-dev":
        return f"mongodb://mongo:27017/{db}"
    try:
        parsed = urlparse(stripped)
    except ValueError:
        return f"mongodb://mongo:27017/{db}"
    if parsed.scheme not in {"mongodb", "mongodb+srv"}:
        return f"mongodb://mongo:27017/{db}"
    netloc = "mongo:27017"
    path = f"/{db}" if db else (parsed.path or "")
    return urlunparse(("mongodb", netloc, path, parsed.params, parsed.query, parsed.fragment))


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
    mysql_creds: tuple[str, str, str] | None = None,
    mongo_started: bool = False,
    mongo_db: str | None = None,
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
                if "tenant-pgbouncer" in existing.lower():
                    continue
                if explicit_sqlite and key == "DATABASE_URL" and existing.strip().lower().startswith("sqlite"):
                    continue
                if (
                    existing.strip() in {"", "branchbox-dev", "sqlite:////app/data/branchbox.db"}
                    or "postgres" in existing.lower()
                ):
                    overrides[key] = _rewrite_postgres_url(existing, user=pg_user, password=pg_pass, db=pg_db)
        existing_db_url = env.get("DATABASE_URL", "")
        if not explicit_sqlite and "tenant-pgbouncer" not in existing_db_url.lower() and "DATABASE_URL" not in overrides:
            overrides["DATABASE_URL"] = default_pg_url

    if mysql_creds is not None:
        my_user, my_pass, my_db = mysql_creds
        overrides.update(
            {
                "MYSQL_HOST": "mysql",
                "MYSQL_PORT": "3306",
                "MYSQL_USER": my_user,
                "MYSQL_PASSWORD": my_pass,
                "MYSQL_DATABASE": my_db,
                "DB_HOST": "mysql",
                "DB_PORT": "3306",
            }
        )
        for key in ("DATABASE_URL", "MYSQL_URL", "MYSQL_URI", "SQLALCHEMY_DATABASE_URI"):
            if key in env:
                existing = env[key]
                if existing.strip().lower().startswith("sqlite"):
                    continue
                if existing.strip() in {"", "branchbox-dev"} or any(
                    marker in existing.lower() for marker in ("mysql", "mariadb")
                ):
                    overrides[key] = _rewrite_mysql_url(
                        existing, user=my_user, password=my_pass, db=my_db
                    )
        if "DATABASE_URL" not in overrides:
            overrides["DATABASE_URL"] = f"mysql://{my_user}:{my_pass}@mysql:3306/{my_db}"

    if mongo_started:
        selected_db = mongo_db or _extract_mongo_db(env)
        default_mongo_url = f"mongodb://mongo:27017/{selected_db}"
        overrides.update(
            {
                "MONGO_HOST": "mongo",
                "MONGO_PORT": "27017",
                "MONGO_DATABASE": selected_db,
                "MONGODB_DATABASE": selected_db,
            }
        )
        for key in ("MONGO_URL", "MONGODB_URI", "MONGO_URI", "MONGODB_URL"):
            if key in env:
                existing = env[key]
                if existing.strip() in {"", "branchbox-dev"} or "mongo" in existing.lower():
                    overrides[key] = _rewrite_mongo_url(existing, db=selected_db)
        if "MONGO_URL" not in overrides:
            overrides["MONGO_URL"] = default_mongo_url
        if "MONGODB_URI" not in overrides:
            overrides["MONGODB_URI"] = default_mongo_url

    if redis_started:
        overrides["REDIS_HOST"] = "redis"
        overrides["REDIS_PORT"] = "6379"
        if "REDIS_PASSWORD" in env:
            overrides["REDIS_PASSWORD"] = ""
        for key in ("REDIS_URL", "REDIS_URI", "CELERY_BROKER_URL", "CELERY_RESULT_BACKEND"):
            if key in env:
                existing = env[key]
                if "tenant-redis" in existing.lower():
                    continue
                if existing.strip() in {"", "branchbox-dev"} or "redis" in existing.lower():
                    overrides[key] = _rewrite_redis_url(existing)
        existing_redis_url = env.get("REDIS_URL", "")
        if "tenant-redis" not in existing_redis_url.lower() and "REDIS_URL" not in overrides:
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


def _count_backing_sidecars(docker_client: Any) -> int:
    try:
        containers = docker_client.containers.list(
            filters={"label": ["branchbox.managed=true", "branchbox.role=backing"]}
        )
        return len(containers)
    except Exception as exc:
        logger.debug("Could not count backing sidecars: %s", exc)
        return 0


def _sidecar_labels(
    *, session_id: str, instance_id: str, kind: str, created_at: str
) -> dict[str, str]:
    return {
        "branchbox.managed": "true",
        "branchbox.role": "backing",
        "branchbox.backing_service": kind,
        "branchbox.session_id": session_id,
        "branchbox.instance_id": instance_id,
        "branchbox.created_at": created_at,
    }


def _start_sidecar(
    docker_client: Any,
    *,
    image: str,
    name: str,
    aliases: list[str],
    user: str,
    runtime: str,
    network: str,
    command: list[str] | None,
    environment: dict[str, str],
    health_cmd: list[str],
    health_timeout: float,
    mem_limit: str,
    nano_cpus: int,
    pids_limit: int,
    tmpfs: dict[str, str],
    labels: dict[str, str],
) -> tuple[Any | None, bool, str]:
    try:
        docker_client.images.get(image)
    except ImageNotFound:
        return None, False, f"Skipping backing sidecar: '{image}' not cached locally."
    try:
        docker_client.containers.get(name).remove(force=True)
    except NotFound:
        pass
    try:
        container = docker_client.containers.run(
            image=image,
            name=name,
            detach=True,
            user=user,
            runtime=runtime,
            network=network,
            networking_config={
                network: docker_client.api.create_endpoint_config(aliases=aliases)
            },
            command=command,
            mem_limit=mem_limit,
            memswap_limit=parse_mem_bytes(mem_limit),
            nano_cpus=nano_cpus,
            pids_limit=pids_limit,
            cap_drop=["ALL"],
            read_only=True,
            security_opt=["no-new-privileges:true"],
            tmpfs=tmpfs,
            environment=environment,
            labels=labels,
        )
    except APIError as exc:
        return None, False, f"Could not start backing sidecar '{image}': {exc}"
    ready = _wait_container_exec_ready(container, health_cmd, timeout_s=health_timeout)
    return container, ready, ""


def parse_mem_bytes(value: str) -> int:
    cleaned = value.strip().lower()
    match = re.match(r"^(\d+)([kmg])?$", cleaned)
    if not match:
        return 256 * 1024 * 1024
    amount = int(match.group(1))
    unit = match.group(2) or ""
    factor = {"": 1, "k": 1024, "m": 1024 * 1024, "g": 1024 * 1024 * 1024}[unit]
    return amount * factor


def start_backing_services(
    docker_client: Any,
    *,
    session_id: str,
    instance_id: str,
    net_name: str,
    effective_runtime: str,
    requirements: BackingRequirements,
    hydrated_env: dict[str, str] | None = None,
    max_sidecars_per_branch: int = DEFAULT_SIDECARS_PER_BRANCH,
    max_sidecars_total: int = DEFAULT_SIDECARS_TOTAL,
    data_size: str = DEFAULT_DATA_SIZE,
) -> StartedBackingServices:
    """Start isolated ephemeral backing containers on the branch network."""
    result = StartedBackingServices()
    now_str = str(int(time.time()))
    requested = list(requirements.requested_kinds)
    if not requested:
        return result

    if max_sidecars_per_branch <= 0:
        result.notes.append("Backing sidecars disabled by capacity policy.")
        return result
    if len(requested) > max_sidecars_per_branch:
        skipped = requested[max_sidecars_per_branch:]
        requested = requested[:max_sidecars_per_branch]
        result.notes.append(
            f"Sidecar capacity policy skipped: {', '.join(skipped)} "
            f"(max {max_sidecars_per_branch} per branch)."
        )

    existing_total = _count_backing_sidecars(docker_client)
    pg_creds: tuple[str, str, str] | None = None
    mysql_creds: tuple[str, str, str] | None = None
    mongo_db: str | None = None

    for kind in requested:
        if existing_total >= max_sidecars_total:
            msg = (
                f"Sidecar capacity exhausted (host max {max_sidecars_total}); "
                f"skipping {kind}."
            )
            result.notes.append(msg)
            result.statuses.append(
                BackingServiceStatus(kind=kind, running=False, ready=False, detail=msg)
            )
            continue

        labels = _sidecar_labels(
            session_id=session_id, instance_id=instance_id, kind=kind, created_at=now_str
        )
        container: Any | None = None
        ready = False
        note = ""

        if kind == "postgres":
            pg_user, pg_pass, pg_db = _extract_postgres_creds(hydrated_env)
            if requirements.databases.get("postgres"):
                pg_db = requirements.databases["postgres"]
            pg_image = resolve_backing_image("postgres", requirements.versions.get("postgres"))
            container, ready, note = _start_sidecar(
                docker_client,
                image=pg_image,
                name=pg_container_name(instance_id),
                aliases=["postgres", "db", "postgresql"],
                user=POSTGRES_UID_GID,
                runtime=effective_runtime,
                network=net_name,
                command=None,
                environment={
                    "POSTGRES_USER": pg_user,
                    "POSTGRES_PASSWORD": pg_pass,
                    "POSTGRES_DB": pg_db,
                    "PGDATA": "/var/lib/postgresql/data/pgdata",
                },
                health_cmd=["pg_isready", "-U", pg_user, "-d", pg_db],
                health_timeout=15.0,
                mem_limit="256m",
                nano_cpus=500_000_000,
                pids_limit=64,
                tmpfs={
                    "/var/lib/postgresql/data": f"rw,noexec,nosuid,nodev,uid=70,gid=70,mode=0700,size={data_size}",
                    "/var/run/postgresql": "rw,noexec,nosuid,nodev,uid=70,gid=70,mode=0775,size=16m",
                    "/tmp": "rw,noexec,nosuid,nodev,mode=1777,size=32m",
                },
                labels=labels,
            )
            if container is not None:
                result.postgres_running = True
                result.postgres_container_id = str(container.id)
                pg_creds = (pg_user, pg_pass, pg_db)
                suffix = "ready" if ready else "starting"
                note = f"Started ephemeral {POSTGRES_IMAGE} (host=postgres:5432, db={pg_db}, {suffix})"

        elif kind == "mysql":
            my_user, my_pass, my_db = _extract_mysql_creds(hydrated_env)
            if requirements.databases.get("mysql"):
                my_db = requirements.databases["mysql"]
            my_image = resolve_backing_image("mysql", requirements.versions.get("mysql"))
            container, ready, note = _start_sidecar(
                docker_client,
                image=my_image,
                name=mysql_container_name(instance_id),
                aliases=["mysql", "mariadb", "db"],
                user=MYSQL_UID_GID,
                runtime=effective_runtime,
                network=net_name,
                command=[
                    "mysqld",
                    "--bind-address=0.0.0.0",
                    "--skip-log-bin",
                    "--innodb-buffer-pool-size=64M",
                ],
                environment={
                    "MYSQL_ROOT_PASSWORD": my_pass,
                    "MYSQL_DATABASE": my_db,
                    "MYSQL_USER": my_user,
                    "MYSQL_PASSWORD": my_pass,
                },
                health_cmd=[
                    "mysqladmin",
                    "ping",
                    "-h",
                    "127.0.0.1",
                    "-u",
                    my_user,
                    f"--password={my_pass}",
                    "--silent",
                ],
                health_timeout=30.0,
                mem_limit="512m",
                nano_cpus=750_000_000,
                pids_limit=128,
                tmpfs={
                    "/var/lib/mysql": f"rw,noexec,nosuid,nodev,uid=999,gid=999,mode=0755,size={data_size}",
                    "/var/run/mysqld": "rw,noexec,nosuid,nodev,uid=999,gid=999,mode=0775,size=16m",
                    "/tmp": "rw,noexec,nosuid,nodev,mode=1777,size=32m",
                },
                labels=labels,
            )
            if container is not None:
                result.mysql_running = True
                result.mysql_container_id = str(container.id)
                mysql_creds = (my_user, my_pass, my_db)
                suffix = "ready" if ready else "starting"
                note = f"Started ephemeral {MYSQL_IMAGE} (host=mysql:3306, db={my_db}, {suffix})"

        elif kind == "mongo":
            mongo_db = requirements.databases.get("mongo") or _extract_mongo_db(hydrated_env)
            mongo_image = resolve_backing_image("mongo", requirements.versions.get("mongo"))
            container, ready, note = _start_sidecar(
                docker_client,
                image=mongo_image,
                name=mongo_container_name(instance_id),
                aliases=["mongo", "mongodb"],
                user=MONGO_UID_GID,
                runtime=effective_runtime,
                network=net_name,
                command=["mongod", "--bind_ip_all"],
                environment={},
                health_cmd=[
                    "mongosh",
                    "--quiet",
                    "--eval",
                    "quit(db.adminCommand('ping').ok ? 0 : 1)",
                ],
                health_timeout=25.0,
                mem_limit="256m",
                nano_cpus=500_000_000,
                pids_limit=128,
                tmpfs={
                    "/data/db": f"rw,noexec,nosuid,nodev,uid=999,gid=999,mode=0755,size={data_size}",
                    "/tmp": "rw,noexec,nosuid,nodev,mode=1777,size=32m",
                },
                labels=labels,
            )
            if container is not None:
                result.mongo_running = True
                result.mongo_container_id = str(container.id)
                suffix = "ready" if ready else "starting"
                note = f"Started ephemeral {MONGO_IMAGE} (host=mongo:27017, db={mongo_db}, {suffix})"

        elif kind == "redis":
            redis_image = resolve_backing_image("redis", requirements.versions.get("redis"))
            container, ready, note = _start_sidecar(
                docker_client,
                image=redis_image,
                name=redis_container_name(instance_id),
                aliases=["redis", "cache"],
                user=REDIS_UID_GID,
                runtime=effective_runtime,
                network=net_name,
                command=["redis-server", "--save", "", "--appendonly", "no"],
                environment={},
                health_cmd=["redis-cli", "ping"],
                health_timeout=8.0,
                mem_limit="64m",
                nano_cpus=200_000_000,
                pids_limit=32,
                tmpfs={
                    "/data": "rw,noexec,nosuid,nodev,uid=999,gid=1000,mode=0755,size=64m",
                    "/tmp": "rw,noexec,nosuid,nodev,mode=1777,size=16m",
                },
                labels=labels,
            )
            if container is not None:
                result.redis_running = True
                result.redis_container_id = str(container.id)
                suffix = "ready" if ready else "starting"
                note = f"Started ephemeral {REDIS_IMAGE} (host=redis:6379, {suffix})"

        if container is not None:
            existing_total += 1
            result.notes.append(note)
            result.statuses.append(
                BackingServiceStatus(
                    kind=kind,
                    container_id=str(container.id),
                    running=True,
                    ready=ready,
                    detail=note,
                )
            )
        else:
            logger.warning(note)
            result.notes.append(note)
            result.statuses.append(
                BackingServiceStatus(kind=kind, running=False, ready=False, detail=note)
            )

    result.env_overrides = compute_backing_env(
        hydrated_env,
        postgres_creds=pg_creds,
        mysql_creds=mysql_creds,
        redis_started=result.redis_running,
        mongo_started=result.mongo_running,
        mongo_db=mongo_db,
        explicit_sqlite=requirements.explicit_sqlite,
    )
    if pg_creds is not None and requirements.env_vars.get("postgres"):
        u, p, d = pg_creds
        result.env_overrides[requirements.env_vars["postgres"]] = f"postgresql://{u}:{p}@postgres:5432/{d}"
    if mysql_creds is not None and requirements.env_vars.get("mysql"):
        u, p, d = mysql_creds
        result.env_overrides[requirements.env_vars["mysql"]] = f"mysql://{u}:{p}@mysql:3306/{d}"
    if result.redis_running and requirements.env_vars.get("redis"):
        result.env_overrides[requirements.env_vars["redis"]] = "redis://redis:6379/0"
    if result.mongo_running and requirements.env_vars.get("mongo"):
        result.env_overrides[requirements.env_vars["mongo"]] = f"mongodb://mongo:27017/{mongo_db or 'branchbox'}"
    return result

