"""Migration and seed command handling for sandbox branches.

The generated entrypoint runs configured commands once the container starts,
before the application process. Commands are only accepted from validated
session overrides or ``.branchbox.yml``; they are bounded by a timeout and a
small retry count so a broken migration produces a clear failed state instead
of hanging the branch forever.
"""

from __future__ import annotations

import json
import logging
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

logger = logging.getLogger("branchbox.migrations")

MAX_COMMAND_LENGTH = 1024
MAX_TIMEOUT_SECONDS = 600
MAX_RETRIES = 5


def detect_staged_release_command(
    service_dir: Path,
    *,
    package_manager: str | None = None,
    explicit_override: str | None = None,
) -> str | None:
    """Resolve an explicit or auto-detected pre-cutover DB migration command for a service directory."""
    if explicit_override is not None:
        cleaned = explicit_override.strip()
        if len(cleaned) > MAX_COMMAND_LENGTH:
            raise ValueError(f"release_command exceeds {MAX_COMMAND_LENGTH} characters.")
        if "\x00" in cleaned:
            raise ValueError("release_command contains a NUL byte.")
        return cleaned or None

    if not service_dir.is_dir():
        return None

    # 1. Prisma migrations
    pkg_json_path = service_dir / "package.json"
    node_deps: set[str] = set()
    if pkg_json_path.is_file():
        try:
            loaded = json.loads(pkg_json_path.read_text(encoding="utf-8", errors="ignore"))
            if isinstance(loaded, dict):
                for sect in ("dependencies", "devDependencies"):
                    blk = loaded.get(sect)
                    if isinstance(blk, dict):
                        node_deps.update(str(k).lower() for k in blk.keys())
        except Exception:
            pass

    has_prisma_schema = (service_dir / "prisma" / "schema.prisma").is_file()
    has_prisma_migrations = (service_dir / "prisma" / "migrations").is_dir() and any(
        (service_dir / "prisma" / "migrations").iterdir()
    )
    if has_prisma_migrations or (has_prisma_schema and ("prisma" in node_deps or "@prisma/client" in node_deps)):
        pm = (package_manager or "").strip().lower()
        if not pm:
            if (service_dir / "pnpm-lock.yaml").is_file():
                pm = "pnpm"
            elif (service_dir / "bun.lockb").is_file() or (service_dir / "bun.lock").is_file():
                pm = "bun"
            elif (service_dir / "yarn.lock").is_file():
                pm = "yarn"
            else:
                pm = "npm"
        if pm == "pnpm":
            return "pnpm exec prisma migrate deploy"
        if pm == "bun":
            return "bunx prisma migrate deploy"
        if pm == "yarn":
            return "yarn prisma migrate deploy"
        return "npx prisma migrate deploy"

    # 2. Alembic (Python / SQLAlchemy / FastAPI)
    if (service_dir / "alembic.ini").is_file():
        return "alembic upgrade head"

    # 3. Django manage.py
    if (service_dir / "manage.py").is_file():
        py_text = ""
        for fname in ("requirements.txt", "pyproject.toml"):
            fp = service_dir / fname
            if fp.is_file():
                py_text += fp.read_text(encoding="utf-8", errors="ignore").lower()
        if "django" in py_text:
            return "python3 manage.py migrate --noinput"

    return None


@dataclass(frozen=True)
class MigrationPlan:
    migrate_cmd: str | None = None
    seed_cmd: str | None = None
    timeout_seconds: int = 120
    retries: int = 2

    @property
    def has_commands(self) -> bool:
        return bool(self.migrate_cmd or self.seed_cmd)


def build_migration_plan(
    stack: Any,
    *,
    timeout_seconds: int = 120,
    retries: int = 2,
) -> MigrationPlan:
    """Build a bounded migration plan from a detected stack."""
    migrate = getattr(stack, "migrate_cmd", None)
    seed = getattr(stack, "seed_cmd", None)
    if migrate is not None:
        migrate = str(migrate).strip() or None
    if seed is not None:
        seed = str(seed).strip() or None
    for label, command in (("migrate_cmd", migrate), ("seed_cmd", seed)):
        if command and len(command) > MAX_COMMAND_LENGTH:
            raise ValueError(f"{label} exceeds {MAX_COMMAND_LENGTH} characters.")
        if command and "\x00" in command:
            raise ValueError(f"{label} contains a NUL byte.")
    return MigrationPlan(
        migrate_cmd=migrate,
        seed_cmd=seed,
        timeout_seconds=max(5, min(int(timeout_seconds), MAX_TIMEOUT_SECONDS)),
        retries=max(0, min(int(retries), MAX_RETRIES)),
    )


def migration_env(plan: MigrationPlan) -> dict[str, str]:
    """Environment variables consumed by ``branchbox-entry.sh``."""
    if not plan.has_commands:
        return {}
    env: dict[str, str] = {
        "BRANCHBOX_MIGRATE_TIMEOUT": str(plan.timeout_seconds),
        "BRANCHBOX_MIGRATE_RETRIES": str(max(1, plan.retries)),
    }
    if plan.migrate_cmd:
        env["BRANCHBOX_MIGRATE_CMD"] = plan.migrate_cmd
    if plan.seed_cmd:
        env["BRANCHBOX_SEED_CMD"] = plan.seed_cmd
    return env


def run_migration_commands(
    container: Any,
    plan: MigrationPlan,
    *,
    log: Any | None = None,
) -> bool:
    """Run migration commands with ``docker exec``.

    Used for native Dockerfiles that do not use the generated entrypoint. The
    container must already be running; backing sidecars are started first.
    """
    if not plan.has_commands:
        return True
    for label, command in (("migrate", plan.migrate_cmd), ("seed", plan.seed_cmd)):
        if not command:
            continue
        for attempt in range(1, max(1, plan.retries) + 1):
            if log is not None:
                log(f"[branchbox] Running {label} command (attempt {attempt}/{plan.retries})")
            try:
                result = container.exec_run(
                    ["timeout", str(plan.timeout_seconds), "sh", "-c", command],
                    demux=False,
                )
            except Exception as exc:
                logger.warning("Migration exec failed: %s", exc)
                result = None
            if result is not None and getattr(result, "exit_code", 1) == 0:
                break
            if attempt >= max(1, plan.retries):
                if log is not None:
                    log(f"[branchbox] {label} command failed after {attempt} attempt(s)")
                return False
            time.sleep(2)
    return True
