"""Migration and seed command handling for sandbox branches.

The generated entrypoint runs configured commands once the container starts,
before the application process. Commands are only accepted from validated
session overrides or ``.branchbox.yml``; they are bounded by a timeout and a
small retry count so a broken migration produces a clear failed state instead
of hanging the branch forever.
"""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass
from typing import Any

logger = logging.getLogger("branchbox.migrations")

MAX_COMMAND_LENGTH = 1024
MAX_TIMEOUT_SECONDS = 600
MAX_RETRIES = 5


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
