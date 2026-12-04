from __future__ import annotations

import os
import re
import secrets
from collections.abc import Iterable
from dataclasses import dataclass, field
from pathlib import Path

ENV_EXAMPLE_CANDIDATES = (
    ".env.example",
    ".env.sample",
    ".env.template",
    ".env.dist",
    "env.example",
)

SECRET_KEY_PATTERN = re.compile(
    r"(?:SECRET|JWT|TOKEN|API_KEY|PRIVATE_KEY|ENCRYPTION|SIGNING|SALT|PASSPHRASE|AUTH_KEY|SESSION_KEY|APP_KEY)",
    re.IGNORECASE,
)

PLACEHOLDER_VALUES = {
    "",
    '""',
    "''",
    "change_me",
    "changeme",
    "replace_me",
    "replaceme",
    "todo",
    "fixme",
    "xxx",
    "xxxx",
    "none",
    "null",
    "your_key_here",
    "your_token_here",
    "your_secret_here",
    "enter_your_key",
    "put_your_key_here",
    "secret",
    "supersecret",
    "mysecret",
}

PLACEHOLDER_PREFIXES = (
    "your_",
    "your-",
    "<your",
    "replace_",
    "replace-",
    "insert_",
    "enter_",
    "example_",
    "dummy_",
    "fake_",
)

SQLITE_DEP_TOKENS = (
    "sqlite",
    "sqlite3",
    "aiosqlite",
    "better-sqlite3",
    "sqlalchemy",
    "sqlmodel",
    "prisma",
    "flask",
    "django",
)

WRITABLE_DIR_NAMES = ("data", "instance", "uploads", "storage", "media")

SKIP_SCAN_DIRS = {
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


@dataclass
class EnvHydrationResult:
    source_file: str | None = None
    created_env_file: bool = False
    hydrated_vars: dict[str, str] = field(default_factory=dict)
    secret_keys: set[str] = field(default_factory=set)
    secret_values: list[str] = field(default_factory=list)
    masked_summary: list[str] = field(default_factory=list)


@dataclass
class WritableNeeds:
    needs_writable_workspace: bool = False
    writable_paths: list[str] = field(default_factory=list)
    repo_size_mb: float = 0.0
    use_workspace_copy: bool = False


def _strip_quotes(val: str) -> str:
    s = val.strip()
    if len(s) >= 2 and ((s[0] == '"' and s[-1] == '"') or (s[0] == "'" and s[-1] == "'")):
        return s[1:-1]
    return s


def _strip_inline_comment(raw: str) -> str:
    if raw.startswith(('"', "'")):
        quote = raw[0]
        end_idx = raw.find(quote, 1)
        if end_idx != -1:
            return raw[: end_idx + 1]
    # Unquoted value: trim trailing " # comment"
    hash_idx = raw.find(" #")
    if hash_idx != -1:
        return raw[:hash_idx].rstrip()
    return raw.rstrip()


def _is_placeholder(raw_value: str) -> bool:
    unquoted = _strip_quotes(raw_value).strip()
    if not unquoted:
        return True
    lower = unquoted.lower()
    if lower in PLACEHOLDER_VALUES:
        return True
    if any(lower.startswith(prefix) for prefix in PLACEHOLDER_PREFIXES):
        return True
    if lower.startswith("<") and lower.endswith(">"):
        return True
    if lower.endswith("_here") or lower.endswith("-here"):
        return True
    if re.fullmatch(r"x{3,}", lower):
        return True
    return False


def _is_secret_key(key: str) -> bool:
    return bool(SECRET_KEY_PATTERN.search(key))


def _synthesize_env_value(key: str, raw_value: str, *, has_sqlite: bool) -> tuple[str, bool]:
    upper = key.upper()
    if not _is_placeholder(raw_value):
        val = _strip_quotes(raw_value)
        # Upgrade SQLite relative URLs if placeholder-like :memory: wasn't requested
        return val, _is_secret_key(upper)

    if upper == "PORT":
        return "3000", False
    if upper in ("HOST", "HOSTNAME", "FLASK_RUN_HOST", "STREAMLIT_SERVER_ADDRESS", "VITE_HOST"):
        return "0.0.0.0", False
    if upper == "BIND":
        return "0.0.0.0:3000", False
    if upper == "NODE_ENV":
        return "development", False
    if upper in ("FLASK_ENV", "APP_ENV", "ENV"):
        return "development", False
    if upper in ("DEBUG", "FLASK_DEBUG", "DJANGO_DEBUG"):
        return "true", False

    if "SQLITE" in upper or (
        upper == "DATABASE_URL"
        and (
            "sqlite" in _strip_quotes(raw_value).lower()
            or has_sqlite
            or _is_placeholder(raw_value)
        )
    ):
        return "sqlite:////app/data/branchbox.db", False

    if upper == "ALLOWED_HOSTS" or upper == "DJANGO_ALLOWED_HOSTS":
        return "*", False

    if _is_secret_key(upper):
        return secrets.token_hex(32), True

    # Non-secret empty key: keep safe local default rather than failing startup
    return "branchbox-dev", False


def compute_repo_source_size_mb(repo_dir: Path) -> float:
    total = 0
    for root, dirs, files in os.walk(repo_dir):
        dirs[:] = [d for d in dirs if d not in SKIP_SCAN_DIRS]
        for fname in files:
            fpath = Path(root) / fname
            try:
                if not fpath.is_symlink():
                    total += fpath.stat().st_size
            except OSError:
                continue
    return round(total / (1024 * 1024), 2)


def inspect_writable_needs(
    repo_dir: Path,
    *,
    has_env_example: bool = False,
) -> WritableNeeds:
    """Detect whether the repo likely writes local runtime state (SQLite/uploads/.env)."""
    writable_dirs: list[str] = []
    has_sqlite_file = False
    has_sqlite_dep = False

    for dname in WRITABLE_DIR_NAMES:
        candidate = repo_dir / dname
        if candidate.is_dir():
            writable_dirs.append(dname)

    for root, dirs, files in os.walk(repo_dir):
        dirs[:] = [d for d in dirs if d not in SKIP_SCAN_DIRS]
        rel = Path(root).relative_to(repo_dir)
        if len(rel.parts) > 3:
            dirs[:] = []
            continue
        for fname in files:
            low = fname.lower()
            if low.endswith((".sqlite", ".sqlite3", ".db")):
                has_sqlite_file = True
                break
            if low in ("requirements.txt", "pyproject.toml", "package.json", "pipfile"):
                try:
                    content = (Path(root) / fname).read_text(encoding="utf-8", errors="ignore").lower()
                except OSError:
                    continue
                if any(tok in content for tok in SQLITE_DEP_TOKENS):
                    has_sqlite_dep = True
        if has_sqlite_file and has_sqlite_dep:
            break

    env_ex = has_env_example or any((repo_dir / c).is_file() for c in ENV_EXAMPLE_CANDIDATES)
    needs_writable = bool(has_sqlite_file or has_sqlite_dep or writable_dirs or env_ex)
    repo_size_mb = compute_repo_source_size_mb(repo_dir)

    paths = sorted(set(["data", *writable_dirs])) if needs_writable else []
    use_workspace_copy = needs_writable and repo_size_mb < 64.0
    return WritableNeeds(
        needs_writable_workspace=needs_writable,
        writable_paths=paths,
        repo_size_mb=repo_size_mb,
        use_workspace_copy=use_workspace_copy,
    )


def hydrate_env_file(repo_dir: Path, *, write_file: bool = False) -> EnvHydrationResult:
    """Hydrate environment variables from `.env.example`/`.sample`/`.template` for runtime container injection."""
    result = EnvHydrationResult()
    existing_env = repo_dir / ".env"
    if existing_env.is_file():
        # Never preserve repository-committed .env inside Docker build layers; parse values for runtime injection only if needed
        try:
            existing_env.unlink()
        except OSError:
            pass

    example_path: Path | None = None
    for candidate in ENV_EXAMPLE_CANDIDATES:
        p = repo_dir / candidate
        if p.is_file():
            example_path = p
            result.source_file = candidate
            break

    if example_path is None:
        return result

    try:
        raw_lines = example_path.read_text(encoding="utf-8", errors="ignore").splitlines()
    except OSError:
        return result

    writable = inspect_writable_needs(repo_dir, has_env_example=True)
    has_sqlite = bool(writable.needs_writable_workspace)

    hydrated_lines: list[str] = [
        "# Generated automatically by BranchBox from " + (result.source_file or ".env.example"),
    ]
    for line in raw_lines:
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if stripped.startswith("export "):
            stripped = stripped[len("export "):].strip()
        if "=" not in stripped:
            continue

        key, raw_val = stripped.split("=", 1)
        clean_key = key.strip()
        if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", clean_key):
            continue

        val_clean = _strip_inline_comment(raw_val.strip())
        final_val, is_secret = _synthesize_env_value(clean_key, val_clean, has_sqlite=has_sqlite)

        result.hydrated_vars[clean_key] = final_val
        if is_secret:
            result.secret_keys.add(clean_key)
            if len(final_val) >= 8:
                result.secret_values.append(final_val)
            result.masked_summary.append(f"{clean_key}=***")
        else:
            result.masked_summary.append(f"{clean_key}={final_val}")

        # Quote safely if spaces or special chars
        if any(ch in final_val for ch in (" ", "#", "$", "\n")):
            escaped = final_val.replace('"', '\\"')
            hydrated_lines.append(f'{clean_key}="{escaped}"')
        else:
            hydrated_lines.append(f"{clean_key}={final_val}")

    # Inject standard server bind hints if referenced template omitted them
    for key, val in (("PORT", "3000"), ("HOST", "0.0.0.0")):
        if key not in result.hydrated_vars:
            result.hydrated_vars[key] = val
            hydrated_lines.append(f"{key}={val}")

    if write_file:
        existing_env.write_text("\n".join(hydrated_lines) + "\n", encoding="utf-8")
    result.created_env_file = bool(result.hydrated_vars)
    return result


def mask_secrets(text: str, secret_values: Iterable[str]) -> str:
    if not text or not secret_values:
        return text
    masked = text
    for secret in secret_values:
        if secret and len(secret) >= 6 and secret in masked:
            masked = masked.replace(secret, "***REDACTED***")
    return masked

