from __future__ import annotations

import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable

import yaml

from app.schemas import (
    GitHubInspectEnvVarHint,
    InspectedServiceItem,
    PreflightWarningItem,
    ServiceType,
    validate_safe_relpath,
)
from app.services.env_hydrator import SECRET_KEY_PATTERN

_MAX_SCAN_FILE_BYTES = 128 * 1024
_MAX_SCAN_FILES = 40

_SKIP_SCAN_DIRS = frozenset(
    {
        "node_modules",
        ".git",
        ".next",
        ".nuxt",
        ".svelte-kit",
        ".astro",
        "dist",
        "build",
        "out",
        "__pycache__",
        ".venv",
        "venv",
        "target",
        "coverage",
        ".turbo",
        ".cache",
    }
)

_SOURCE_EXTS = frozenset({".js", ".jsx", ".ts", ".tsx", ".mjs", ".cjs", ".py", ".vue", ".svelte"})
_FRONTEND_EXTS = frozenset({".js", ".jsx", ".ts", ".tsx", ".mjs", ".cjs", ".vue", ".svelte"})
_FRONTEND_DIR_HINTS = ("src/", "app/", "pages/", "components/", "client/", "frontend/", "web/")

_PROCESS_ENV_DOT_RE = re.compile(r"\bprocess\.env\.([A-Z][A-Z0-9_]{1,63})\b")
_PROCESS_ENV_BRACKET_RE = re.compile(r"""\bprocess\.env\[\s*["']([A-Z][A-Z0-9_]{1,63})["']\s*\]""")
_IMPORT_META_ENV_RE = re.compile(r"\bimport\.meta\.env\.([A-Z][A-Z0-9_]{1,63})\b")
_PY_OS_GETENV_RE = re.compile(r"""\bos\.getenv\(\s*["']([A-Z][A-Z0-9_]{1,63})["']""")
_PY_OS_ENVIRON_GET_RE = re.compile(r"""\bos\.environ\.get\(\s*["']([A-Z][A-Z0-9_]{1,63})["']""")
_PY_OS_ENVIRON_BRACKET_RE = re.compile(r"""\bos\.environ\[\s*["']([A-Z][A-Z0-9_]{1,63})["']\s*\]""")

_LOCALHOST_URL_RE = re.compile(
    r"https?://(?:localhost|127\.0\.0\.1)(?::(\d{1,5}))?(?:[/?#\"'\s`]|$)",
    re.IGNORECASE,
)

_FROM_PLATFORM_AMD64_RE = re.compile(
    r"^(\s*FROM\s+)(?:--platform\s*=\s*linux/amd64|--platform\s+linux/amd64)\s+(.*)$",
    re.IGNORECASE,
)

_AUTO_MANAGED_ENV_VARS = frozenset(
    {
        "NODE_ENV",
        "PORT",
        "HOST",
        "HOSTNAME",
        "PWD",
        "HOME",
        "PATH",
        "CI",
        "TZ",
        "LANG",
        "TERM",
        "SHELL",
        "USER",
        "NEXT_RUNTIME",
        "NEXT_PHASE",
        "NEXT_TELEMETRY_DISABLED",
        "NEXT_PUBLIC_VERCEL_URL",
        "VERCEL",
        "VERCEL_ENV",
        "VERCEL_URL",
        "DEV",
        "PROD",
        "SSR",
        "BASE_URL",
        "MODE",
        "BRANCHBOX_PRODUCTION",
        "BRANCHBOX_SUBDIR",
        "PYTHONUNBUFFERED",
        "PYTHONDONTWRITEBYTECODE",
        "PYTHONPATH",
        "NPM_CONFIG_AUDIT",
        "NPM_CONFIG_FUND",
        "SKIP_ENV_VALIDATION",
    }
)

SQLITE_NODE_PACKAGES = frozenset(
    {"better-sqlite3", "sqlite3", "sql.js", "@libsql/client"}
)
SQLITE_PYTHON_PACKAGES = frozenset({"aiosqlite", "sqlite-utils", "sqlmodel"})
SQLITE_PRISMA_RE = re.compile(r"""provider\s*=\s*["']sqlite["']""", re.IGNORECASE)
PG_PRISMA_RE = re.compile(r"""provider\s*=\s*["']postgres(?:ql)?["']""", re.IGNORECASE)
PG_DRIZZLE_RE = re.compile(r"""(?:dialect\s*:\s*["']postgresql["']|pgTable|drizzle-orm/node-postgres|drizzle-orm/postgres-js|drizzle\(\s*pool)""", re.IGNORECASE)

PG_NODE_PACKAGES = frozenset(
    {"pg", "postgres", "drizzle-orm", "@prisma/client", "prisma", "typeorm", "knex", "sequelize", "kysely"}
)
PG_PYTHON_PACKAGES = frozenset(
    {
        "psycopg",
        "psycopg-binary",
        "psycopg2",
        "psycopg2-binary",
        "asyncpg",
        "sqlalchemy",
        "django",
        "sqlmodel",
        "tortoise-orm",
        "databases",
    }
)
REDIS_NODE_PACKAGES = frozenset(
    {"redis", "ioredis", "@upstash/redis", "bullmq", "bull", "connect-redis"}
)
REDIS_PYTHON_PACKAGES = frozenset(
    {"redis", "aioredis", "celery", "rq", "dramatiq", "arq", "django-redis", "channels-redis"}
)

NODE_WORKER_PACKAGES = frozenset(
    {
        "discord.js",
        "@discordjs/rest",
        "telegraf",
        "grammy",
        "node-telegram-bot-api",
        "@slack/bolt",
        "bullmq",
        "bull",
        "agenda",
        "bree",
    }
)
PYTHON_WORKER_PACKAGES = frozenset(
    {
        "discord.py",
        "discord",
        "py-cord",
        "nextcord",
        "disnake",
        "python-telegram-bot",
        "aiogram",
        "pytelegrambotapi",
        "telebot",
        "pyrogram",
        "telethon",
        "celery",
        "rq",
        "dramatiq",
        "huey",
        "apscheduler",
    }
)
WEB_NODE_PACKAGES = frozenset(
    {
        "next",
        "vite",
        "react-scripts",
        "astro",
        "@sveltejs/kit",
        "nuxt",
        "@remix-run/node",
        "express",
        "fastify",
        "koa",
        "hono",
        "@nestjs/core",
        "polka",
    }
)
WEB_PYTHON_PACKAGES = frozenset(
    {
        "fastapi",
        "flask",
        "django",
        "streamlit",
        "gradio",
        "aiohttp",
        "tornado",
        "starlette",
        "sanic",
        "litestar",
        "bottle",
        "nicegui",
        "dash",
    }
)
ASTRO_SSR_ADAPTERS = frozenset(
    {
        "@astrojs/node",
        "@astrojs/vercel",
        "@astrojs/netlify",
        "@astrojs/cloudflare",
        "@astrojs/deno",
    }
)
NEXT_STATIC_EXPORT_RE = re.compile(r"""output\s*:\s*["']export["']""")

CUDA_ARM64_INCOMPATIBLE_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"^nvidia-[a-z0-9._-]+$", re.IGNORECASE), "NVIDIA CUDA driver/library package"),
    (re.compile(r"^bitsandbytes$", re.IGNORECASE), "CUDA-centric 4/8-bit quantization package"),
    (re.compile(r"^vllm$", re.IGNORECASE), "GPU LLM inference engine requiring NVIDIA CUDA"),
    (re.compile(r"^triton$", re.IGNORECASE), "GPU kernel compiler typically unavailable on CPU-only ARM64"),
    (re.compile(r"^flash-attn$", re.IGNORECASE), "CUDA FlashAttention native extension"),
    (re.compile(r"^xformers$", re.IGNORECASE), "CUDA-accelerated transformer extension"),
    (re.compile(r"^cupy(?:-[a-z0-9]+)?$", re.IGNORECASE), "CUDA NumPy GPU package"),
    (re.compile(r"^deepspeed$", re.IGNORECASE), "GPU distributed training library"),
    (re.compile(r"^tensorflow-gpu$", re.IGNORECASE), "NVIDIA GPU TensorFlow build"),
    (re.compile(r"^auto-gptq$", re.IGNORECASE), "CUDA quantization extension"),
)


@dataclass
class PreflightScanResult:
    missing_env_vars: list[GitHubInspectEnvVarHint] = field(default_factory=list)
    preflight_warnings: list[PreflightWarningItem] = field(default_factory=list)
    has_amd64_platform: bool = False


def strip_dockerfile_amd64_platform(dockerfile_text: str) -> tuple[str, bool]:
    """Remove `--platform=linux/amd64` from Dockerfile `FROM` lines so native multi-arch builds succeed on ARM64."""
    changed = False
    out_lines: list[str] = []
    for line in dockerfile_text.splitlines():
        m = _FROM_PLATFORM_AMD64_RE.match(line)
        if m:
            out_lines.append(f"{m.group(1)}{m.group(2)}")
            changed = True
        else:
            out_lines.append(line)
    suffix = "\n" if dockerfile_text.endswith("\n") else ""
    return "\n".join(out_lines) + suffix, changed


def detect_sqlite_usage(
    *,
    tree_paths: Iterable[str] = (),
    node_deps: dict[str, str] | None = None,
    python_deps: set[str] | None = None,
    prisma_schema_text: str = "",
    source_texts: dict[str, str] | None = None,
) -> bool:
    """Return True when the repo uses SQLite via Prisma, Node bindings, Python drivers, or checked-in .db files."""
    if prisma_schema_text and SQLITE_PRISMA_RE.search(prisma_schema_text):
        return True
    deps_n = {k.lower() for k in (node_deps or {}).keys()}
    if deps_n & SQLITE_NODE_PACKAGES:
        return True
    deps_p = {d.lower() for d in (python_deps or set())}
    if deps_p & SQLITE_PYTHON_PACKAGES:
        return True
    for p in tree_paths:
        low = p.lower()
        if any(seg in _SKIP_SCAN_DIRS for seg in Path(low).parts[:-1]):
            continue
        if low.endswith((".db", ".sqlite", ".sqlite3")):
            return True
    for text in (source_texts or {}).values():
        low = text.lower()
        if "sqlite:///" in low or "better-sqlite3" in low or "import aiosqlite" in low or "sqlite3.connect(" in low:
            return True
    return False


def classify_service_type(
    *,
    framework: str,
    has_dockerfile: bool = False,
    dockerfile_text: str = "",
    node_deps: dict[str, str] | None = None,
    python_deps: set[str] | None = None,
    next_config_text: str = "",
    has_astro_ssr: bool = False,
    has_start_override: bool = False,
) -> ServiceType:
    """Determine default service_type ('static', 'worker', or 'web') from detected repo metadata."""
    fw = (framework or "").strip().lower()
    deps_n = {k.lower() for k in (node_deps or {}).keys()}
    deps_p = {d.lower() for d in (python_deps or set())}

    if fw in {"vite", "cra", "static"} and not has_start_override:
        return "static"
    if fw == "astro" and not has_astro_ssr and not (deps_n & ASTRO_SSR_ADAPTERS) and not has_start_override:
        return "static"
    if fw == "nextjs" and next_config_text and NEXT_STATIC_EXPORT_RE.search(next_config_text) and not has_start_override:
        return "static"

    has_node_worker = bool(deps_n & NODE_WORKER_PACKAGES)
    has_node_web = bool(deps_n & WEB_NODE_PACKAGES)
    has_py_worker = bool(deps_p & PYTHON_WORKER_PACKAGES)
    has_py_web = bool(deps_p & WEB_PYTHON_PACKAGES)
    has_dockerfile_expose = bool(
        dockerfile_text
        and re.search(r"^\s*EXPOSE\s+\d+", dockerfile_text, re.IGNORECASE | re.MULTILINE)
    )

    if (has_node_worker and not has_node_web) or (has_py_worker and not has_py_web):
        if fw in {"node", "python", "dockerfile", "generic"} and not has_dockerfile_expose:
            return "worker"
    return "web"


def _is_frontend_scan_path(rel_path: str, *, root_dir: str = ".") -> bool:
    norm = rel_path.replace("\\", "/").lstrip("./")
    prefix = "" if root_dir in {"", "."} else f"{root_dir.strip('/')}/"
    sub = norm[len(prefix) :] if prefix and norm.startswith(prefix) else norm
    ext = Path(sub).suffix.lower()
    if ext not in _FRONTEND_EXTS:
        return False
    if ext in {".tsx", ".jsx", ".vue", ".svelte"}:
        return True
    if "/" not in sub:
        return True
    return any(sub.startswith(hint) or f"/{hint}" in f"/{sub}" for hint in _FRONTEND_DIR_HINTS)


def _strip_line_comment(line: str, ext: str) -> str:
    stripped = line.lstrip()
    if ext == ".py":
        return "" if stripped.startswith("#") else line
    if stripped.startswith("//") or stripped.startswith("/*") or stripped.startswith("*"):
        return ""
    return line


def scan_preflight_sources(
    *,
    source_files: dict[str, str],
    dockerfile_text: str | None = None,
    dockerfile_path: str = "Dockerfile",
    node_deps: dict[str, str] | None = None,
    python_deps: set[str] | None = None,
    known_env_keys: set[str] | None = None,
    uses_sqlite: bool = False,
    root_dir: str = ".",
) -> PreflightScanResult:
    """Scan bounded repo files for missing env vars, frontend localhost URLs, and ARM64 incompatibilities."""
    known = {k.strip() for k in (known_env_keys or set()) if k.strip()}
    discovered_env: dict[str, str] = {}
    warnings: list[PreflightWarningItem] = []
    seen_localhost: set[tuple[str, int]] = set()
    has_amd64_platform = False

    if dockerfile_text:
        for line_no, raw_line in enumerate(dockerfile_text.splitlines(), start=1):
            if _FROM_PLATFORM_AMD64_RE.match(raw_line):
                has_amd64_platform = True
                warnings.append(
                    PreflightWarningItem(
                        kind="arm64_platform",
                        severity="warning",
                        file=dockerfile_path,
                        line=line_no,
                        snippet=raw_line.strip()[:160],
                        message=(
                            f"{dockerfile_path}:{line_no} pins --platform=linux/amd64; "
                            "production runs on ARM64 — unpin to allow native multi-arch builds."
                        ),
                    )
                )

    all_pkg_names = sorted({*(k.lower() for k in (node_deps or {}).keys()), *(p.lower() for p in (python_deps or set()))})
    for pkg in all_pkg_names:
        for pat, desc in CUDA_ARM64_INCOMPATIBLE_PATTERNS:
            if pat.match(pkg):
                warnings.append(
                    PreflightWarningItem(
                        kind="cuda_package",
                        severity="warning",
                        snippet=pkg,
                        message=(
                            f"Dependency '{pkg}' ({desc}) is not supported on CPU-only ARM64 VMs "
                            "and may fail to install or run."
                        ),
                    )
                )
                break

    for rel_path in sorted(source_files.keys()):
        content = source_files[rel_path]
        if not content:
            continue
        ext = Path(rel_path).suffix.lower()
        if ext not in _SOURCE_EXTS:
            continue

        is_frontend = _is_frontend_scan_path(rel_path, root_dir=root_dir)
        for line_no, raw_line in enumerate(content.splitlines(), start=1):
            clean = _strip_line_comment(raw_line, ext)
            if not clean:
                continue

            if ext == ".py":
                env_matches = (
                    _PY_OS_GETENV_RE.findall(clean)
                    + _PY_OS_ENVIRON_GET_RE.findall(clean)
                    + _PY_OS_ENVIRON_BRACKET_RE.findall(clean)
                )
            else:
                env_matches = (
                    _PROCESS_ENV_DOT_RE.findall(clean)
                    + _PROCESS_ENV_BRACKET_RE.findall(clean)
                    + _IMPORT_META_ENV_RE.findall(clean)
                )
            for key in env_matches:
                if key in _AUTO_MANAGED_ENV_VARS or key in known:
                    continue
                if uses_sqlite and key == "DATABASE_URL":
                    continue
                discovered_env.setdefault(key, rel_path)

            if is_frontend:
                loc_match = _LOCALHOST_URL_RE.search(clean)
                if loc_match and (rel_path, line_no) not in seen_localhost:
                    seen_localhost.add((rel_path, line_no))
                    warnings.append(
                        PreflightWarningItem(
                            kind="localhost_url",
                            severity="warning",
                            file=rel_path,
                            line=line_no,
                            snippet=raw_line.strip()[:160],
                            message=(
                                f"Hardcoded localhost URL in {rel_path}:{line_no} — "
                                "browsers outside the container cannot reach localhost; use a relative path or env var."
                            ),
                        )
                    )

    missing_hints = [
        GitHubInspectEnvVarHint(
            key=key,
            required=True,
            is_secret=bool(SECRET_KEY_PATTERN.search(key)),
            source=f"code scan ({src})",
        )
        for key, src in sorted(discovered_env.items())
    ]

    for hint in missing_hints:
        warnings.append(
            PreflightWarningItem(
                kind="missing_env",
                severity="warning",
                key=hint.key,
                file=hint.source.removeprefix("code scan (").rstrip(")"),
                message=f"Referenced runtime environment variable {hint.key} is not set yet.",
            )
        )

    return PreflightScanResult(
        missing_env_vars=missing_hints,
        preflight_warnings=warnings,
        has_amd64_platform=has_amd64_platform,
    )


def select_preflight_scan_paths(tree_blobs: Iterable[str], *, root_dir: str = ".") -> list[str]:
    """Select up to _MAX_SCAN_FILES bounded source files prioritized under frontend/app directories."""
    prefix = "" if root_dir in {"", "."} else f"{root_dir.strip('/')}/"
    frontend_paths: list[str] = []
    other_paths: list[str] = []
    for raw in sorted(set(tree_blobs)):
        norm = raw.replace("\\", "/").lstrip("./")
        if prefix and not norm.startswith(prefix):
            continue
        parts = Path(norm).parts
        if any(seg in _SKIP_SCAN_DIRS for seg in parts[:-1]):
            continue
        ext = Path(norm).suffix.lower()
        if ext not in _SOURCE_EXTS:
            continue
        if norm.endswith((".d.ts", ".min.js", ".bundle.js")):
            continue
        if _is_frontend_scan_path(norm, root_dir=root_dir):
            frontend_paths.append(norm)
        else:
            other_paths.append(norm)
    combined = frontend_paths + other_paths
    return combined[:_MAX_SCAN_FILES]


def scan_local_repo_preflight(
    repo_dir: Path,
    *,
    root_dir: str = ".",
    known_env_keys: set[str] | None = None,
    uses_sqlite: bool = False,
) -> PreflightScanResult:
    """Run bounded static preflight scanning on a local repository clone."""
    tree_blobs: list[str] = []
    for walk_root, dirs, filenames in os.walk(repo_dir):
        rel_root = Path(walk_root).relative_to(repo_dir)
        dirs[:] = sorted(d for d in dirs if d not in _SKIP_SCAN_DIRS)
        if len(rel_root.parts) > 5:
            dirs[:] = []
            continue
        for fname in sorted(filenames):
            rel = (rel_root / fname).as_posix() if rel_root != Path(".") else fname
            tree_blobs.append(rel)

    selected = select_preflight_scan_paths(tree_blobs, root_dir=root_dir)
    source_files: dict[str, str] = {}
    for rel in selected:
        fp = repo_dir / rel
        try:
            if fp.is_file() and fp.stat().st_size <= _MAX_SCAN_FILE_BYTES:
                source_files[rel] = fp.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue

    prefix = "" if root_dir in {"", "."} else f"{root_dir.strip('/')}/"
    df_rel = f"{prefix}Dockerfile"
    df_path = repo_dir / df_rel
    df_txt: str | None = None
    if df_path.is_file():
        try:
            df_txt = df_path.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            df_txt = None

    return scan_preflight_sources(
        source_files=source_files,
        dockerfile_text=df_txt,
        dockerfile_path=df_rel,
        known_env_keys=known_env_keys,
        uses_sqlite=uses_sqlite,
        root_dir=root_dir,
    )


def detect_db_and_redis_needs(
    *,
    node_deps: dict[str, str] | None = None,
    python_deps: set[str] | None = None,
    prisma_schema_text: str = "",
    drizzle_config_text: str = "",
    compose_needs_pg: bool = False,
    compose_needs_redis: bool = False,
    uses_sqlite: bool = False,
    env_keys: Iterable[str] = (),
) -> tuple[bool, bool]:
    """Infer whether the repository needs managed Postgres and/or Redis."""
    deps_n = {k.lower() for k in (node_deps or {}).keys()}
    deps_p = {d.lower() for d in (python_deps or set())}
    keys_upper = {k.strip().upper() for k in env_keys if k and k.strip()}

    has_explicit_pg_schema = bool(
        (prisma_schema_text and PG_PRISMA_RE.search(prisma_schema_text))
        or (drizzle_config_text and PG_DRIZZLE_RE.search(drizzle_config_text))
    )
    has_pg_pkg = bool((deps_n & PG_NODE_PACKAGES) or (deps_p & PG_PYTHON_PACKAGES))
    has_pg_env = any(k.startswith("POSTGRES") or k == "PGHOST" for k in keys_upper)
    if prisma_schema_text and SQLITE_PRISMA_RE.search(prisma_schema_text) and not has_pg_env and not compose_needs_pg:
        needs_pg = False
    elif uses_sqlite and not has_explicit_pg_schema and not compose_needs_pg and not ((deps_n & {"pg", "postgres"}) or (deps_p & {"psycopg", "psycopg-binary", "psycopg2", "psycopg2-binary", "asyncpg"})):
        needs_pg = False
    else:
        needs_pg = bool(compose_needs_pg or has_explicit_pg_schema or has_pg_pkg or has_pg_env)

    has_redis_pkg = bool((deps_n & REDIS_NODE_PACKAGES) or (deps_p & REDIS_PYTHON_PACKAGES))
    has_redis_env = any(k == "REDIS_URL" or k.startswith("REDIS_") for k in keys_upper)
    needs_redis = bool(compose_needs_redis or has_redis_pkg or has_redis_env)
    return needs_pg, needs_redis


def detect_release_command_from_metadata(
    *,
    has_prisma: bool = False,
    has_prisma_migrations: bool = False,
    node_deps: dict[str, str] | None = None,
    python_deps: set[str] | None = None,
    package_manager: str = "npm",
    has_alembic_ini: bool = False,
    has_django_manage: bool = False,
    framework: str = "",
) -> str:
    """Return an auto-detected pre-cutover DB migration command, or '' if none found."""
    deps_n = {k.lower() for k in (node_deps or {}).keys()}
    deps_p = {d.lower() for d in (python_deps or set())}
    if has_prisma_migrations or (has_prisma and ("prisma" in deps_n or "@prisma/client" in deps_n)):
        pm = (package_manager or "npm").strip().lower()
        if pm == "pnpm":
            return "pnpm exec prisma migrate deploy"
        if pm == "bun":
            return "bunx prisma migrate deploy"
        if pm == "yarn":
            return "yarn prisma migrate deploy"
        return "npx prisma migrate deploy"
    if has_alembic_ini or "alembic" in deps_p:
        return "alembic upgrade head"
    if has_django_manage and ("django" in deps_p or framework.lower() == "django"):
        return "python3 manage.py migrate --noinput"
    return ""


_COMPOSE_INFRA_TOKENS = (
    "postgres",
    "postgresql",
    "postgis",
    "mysql",
    "mariadb",
    "mongo",
    "mongodb",
    "redis",
    "valkey",
    "memcached",
    "rabbitmq",
    "kafka",
    "zookeeper",
    "minio",
    "mailhog",
    "traefik",
    "nginx-proxy",
)


def parse_compose_services_for_deploy(
    compose_text: str,
) -> tuple[list[InspectedServiceItem], bool, bool]:
    """Parse docker-compose YAML safely into multi-service deploy definitions + DB/Redis flags."""
    if not compose_text.strip():
        return [], False, False
    try:
        loaded = yaml.safe_load(compose_text)
    except Exception:
        return [], False, False
    if not isinstance(loaded, dict):
        return [], False, False
    raw_services = loaded.get("services")
    if not isinstance(raw_services, dict):
        return [], False, False

    needs_pg = False
    needs_redis = False
    out: list[InspectedServiceItem] = []
    seen_names: set[str] = set()

    for raw_name, cfg in raw_services.items():
        if not isinstance(cfg, dict):
            continue
        raw_name_str = str(raw_name).strip().lower()
        image_str = str(cfg.get("image") or "").strip().lower()
        if any(tok in raw_name_str or tok in image_str for tok in ("postgres", "postgresql", "postgis")):
            needs_pg = True
        if any(tok in raw_name_str or tok in image_str for tok in ("redis", "valkey")):
            needs_redis = True
        if any(tok in raw_name_str or tok in image_str for tok in _COMPOSE_INFRA_TOKENS):
            continue

        clean_name = re.sub(r"[^a-z0-9-]+", "-", raw_name_str).strip("-")[:60] or "app"
        if clean_name in seen_names:
            continue

        build_cfg = cfg.get("build")
        root_dir = "."
        if isinstance(build_cfg, str) and build_cfg.strip():
            root_dir = validate_safe_relpath(build_cfg, field_name="root_dir", allow_dot=True) or "."
        elif isinstance(build_cfg, dict):
            ctx = str(build_cfg.get("context") or ".").strip()
            root_dir = validate_safe_relpath(ctx, field_name="root_dir", allow_dot=True) or "."

        port: int | None = None
        ports_raw = cfg.get("ports")
        if isinstance(ports_raw, list) and ports_raw:
            first_port = str(ports_raw[0]).strip().strip("\"'")
            port_part = first_port.split("/")[-2 if "/" in first_port else -1]
            c_port_str = port_part.split(":")[-1]
            if c_port_str.isdigit():
                port = int(c_port_str)
        if port is None:
            expose_raw = cfg.get("expose")
            if isinstance(expose_raw, list) and expose_raw:
                exp_str = str(expose_raw[0]).strip()
                if exp_str.isdigit():
                    port = int(exp_str)

        cmd_raw = cfg.get("command")
        if isinstance(cmd_raw, list):
            start_cmd = " ".join(str(x) for x in cmd_raw if x is not None).strip()
        elif isinstance(cmd_raw, str):
            start_cmd = cmd_raw.strip()
        else:
            start_cmd = ""

        is_worker_name = any(tok in clean_name for tok in ("worker", "bot", "celery", "cron", "queue", "jobs"))
        svc_type: ServiceType = "worker" if (is_worker_name or (port is None and not isinstance(ports_raw, list) and not isinstance(cfg.get("expose"), list))) else "web"
        route_prefix: str | None = None
        if svc_type != "worker":
            if clean_name in {"api", "backend", "server"}:
                route_prefix = "/api"
            elif clean_name in {"web", "frontend", "client", "app", "ui"}:
                route_prefix = "/"
            else:
                route_prefix = f"/{clean_name}"

        seen_names.add(clean_name)
        out.append(
            InspectedServiceItem(
                name=clean_name,
                root_dir=root_dir,
                service_type=svc_type,
                route_prefix=route_prefix,
                start_cmd=start_cmd,
                port=port,
            )
        )

    # Ensure primary HTTP service uses '/' when no explicit '/' was chosen yet
    public_svcs = [s for s in out if s.service_type != "worker"]
    if public_svcs and not any(s.route_prefix == "/" for s in public_svcs):
        public_svcs[0].route_prefix = "/"
    return out, needs_pg, needs_redis
