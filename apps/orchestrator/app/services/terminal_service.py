from __future__ import annotations

import asyncio
import logging
from datetime import UTC, datetime
from typing import TYPE_CHECKING

from fastapi import WebSocket

if TYPE_CHECKING:
    from app.services.sandbox_manager import SandboxManager
    from app.services.session_orchestrator import SessionOrchestrator

logger = logging.getLogger(__name__)


async def handle_terminal_connection(
    websocket: WebSocket,
    *,
    session_id: str,
    instance_id: str | None,
    branch: str | None,
    cols: int,
    rows: int,
) -> None:
    orchestrator: SessionOrchestrator = websocket.app.state.orchestrator
    sandbox_manager: SandboxManager = websocket.app.state.sandbox_manager

    session = await orchestrator.get_session(session_id)
    if session is None:
        await websocket.accept()
        await websocket.send_text(
            f"\r\n\x1b[31m[BranchBox Terminal] Error: Session '{session_id}' not found.\x1b[0m\r\n"
        )
        await websocket.close(code=4404)
        return

    target_instance = None
    if instance_id:
        target_instance = next((inst for inst in session.instances if inst.instance_id == instance_id), None)
    elif branch:
        target_instance = next(
            (inst for inst in session.instances if inst.branch_name == branch or inst.branch_slug == branch),
            None,
        )

    if target_instance is None:
        target_instance = next((inst for inst in session.instances if inst.status == "running"), None)
        if target_instance is None and session.instances:
            target_instance = session.instances[0]

    await websocket.accept()

    if target_instance is None:
        await websocket.send_text(
            "\r\n\x1b[31m[BranchBox Terminal] Error: No sandbox instances available for this session.\x1b[0m\r\n"
        )
        await websocket.close(code=4404)
        return

    candidate_names: list[str] = []
    if target_instance.container_id:
        candidate_names.append(target_instance.container_id)
    candidate_names.append(sandbox_manager.container_name(target_instance.instance_id))
    candidate_names.append(f"branchbox-{session_id}")

    container = None
    for name in candidate_names:
        try:
            c = await asyncio.to_thread(sandbox_manager.docker.containers.get, name)
            c.reload()
            if c.status == "running":
                container = c
                break
        except Exception as exc:
            logger.debug("Terminal container lookup failed for %s: %s", name, exc)
            continue

    if container is None:
        await websocket.send_text(
            f"\r\n\x1b[33m[BranchBox Terminal] Sandbox container for branch '{target_instance.branch_name}' "
            f"is not running (status: {target_instance.status}).\x1b[0m\r\n"
            "\x1b[90m(If the build is still in progress, the terminal will be ready once the container starts.)\x1b[0m\r\n"
        )
        await websocket.close(code=4400)
        return

    await websocket.send_text(
        f"\x1b[36mConnected to BranchBox sandbox container [{container.name}]\x1b[0m\r\n"
        f"\x1b[90mBranch: {target_instance.branch_name} | Session: {session_id}\x1b[0m\r\n\r\n"
    )

    is_persistent = bool(session.persistent_project_id or target_instance.persistent_project_id)
    project_service = getattr(websocket.app.state, "project_service", None)

    async def _touch_pty_activity() -> None:
        await orchestrator.redis.set(
            orchestrator.activity_key(session_id),
            datetime.now(UTC).isoformat(),
            ex=orchestrator.settings.session_redis_ttl_seconds,
        )
        if is_persistent and session.persistent_project_id and project_service is not None:
            await project_service.touch_project_activity(session.persistent_project_id)

    await _touch_pty_activity()
    await sandbox_manager.stream_container_pty(
        container=container,
        websocket=websocket,
        initial_cols=cols,
        initial_rows=rows,
        on_activity=_touch_pty_activity,
        persistent_workspace=is_persistent,
    )
