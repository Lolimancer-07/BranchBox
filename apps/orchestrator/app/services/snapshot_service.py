from datetime import datetime, timezone
import json
from pathlib import Path
import secrets

import aiosqlite

from app.schemas import (
    DetectedStack,
    DiffResponse,
    RuntimeDeltaEvent,
    SandboxSession,
    ServiceHealth,
    SnapshotRecord,
)


CREATE_SNAPSHOTS_TABLE_SQL = """
CREATE TABLE IF NOT EXISTS snapshots (
    snapshot_id TEXT PRIMARY KEY,
    session_id TEXT NOT NULL,
    repo_url TEXT NOT NULL,
    owner TEXT NOT NULL,
    repo_name TEXT NOT NULL,
    base_branch TEXT NOT NULL,
    compare_branch TEXT,
    base_sha TEXT,
    compare_sha TEXT,
    detected_stack_json TEXT,
    diff_summary_json TEXT,
    deltas_json TEXT,
    services_json TEXT,
    created_at TEXT NOT NULL
);
"""

CREATE_SNAPSHOTS_INDEX_SQL = """
CREATE INDEX IF NOT EXISTS idx_snapshots_created_at ON snapshots(created_at DESC);
"""


class SnapshotService:
    """Async SQLite persistence for permanent read-only BranchBox session snapshots."""

    def __init__(self, db_path: Path, fallback_dir: Path) -> None:
        self._requested_db_path = db_path
        self._fallback_dir = fallback_dir
        self.db_path = db_path
        self._initialized = False

    async def init_db(self) -> None:
        if self._initialized:
            return
        target = self._requested_db_path
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
        except OSError:
            target = self._fallback_dir / "branchbox.db"
            target.parent.mkdir(parents=True, exist_ok=True)
        self.db_path = target

        async with aiosqlite.connect(self.db_path) as db:
            await db.execute("PRAGMA journal_mode=WAL;")
            await db.execute(CREATE_SNAPSHOTS_TABLE_SQL)
            await db.execute(CREATE_SNAPSHOTS_INDEX_SQL)
            await db.commit()
        self._initialized = True

    async def create_snapshot(
        self,
        *,
        session: SandboxSession,
        diff_summary: DiffResponse | None,
        deltas: list[RuntimeDeltaEvent],
    ) -> SnapshotRecord:
        await self.init_db()

        base_inst = next(
            (i for i in session.instances if i.branch_name == session.base_branch),
            session.instances[0] if session.instances else None,
        )
        compare_name = session.compare_branch or (
            session.instances[1].branch_name if len(session.instances) > 1 else None
        )
        compare_inst = (
            next((i for i in session.instances if i.branch_name == compare_name), None)
            if compare_name
            else None
        )

        base_sha = base_inst.commit_sha if base_inst else None
        compare_sha = compare_inst.commit_sha if compare_inst else None
        detected_stack = base_inst.detected_stack if base_inst else None

        # Aggregate services cleanly across instances (base first, then any additional named services)
        services_by_name: dict[str, ServiceHealth] = {}
        for inst in session.instances:
            for svc in inst.services:
                if svc.name not in services_by_name:
                    services_by_name[svc.name] = svc
        services = list(services_by_name.values())

        snapshot_id = secrets.token_hex(5)
        created_at = datetime.now(timezone.utc).isoformat()

        record = SnapshotRecord(
            snapshot_id=snapshot_id,
            session_id=session.session_id,
            repo_url=session.repo_url,
            owner=session.owner,
            repo_name=session.repo_name,
            base_branch=session.base_branch,
            compare_branch=compare_name,
            base_sha=base_sha,
            compare_sha=compare_sha,
            detected_stack=detected_stack,
            diff_summary=diff_summary,
            deltas=deltas,
            services=services,
            created_at=created_at,
        )

        async with aiosqlite.connect(self.db_path) as db:
            await db.execute(
                """
                INSERT INTO snapshots (
                    snapshot_id, session_id, repo_url, owner, repo_name,
                    base_branch, compare_branch, base_sha, compare_sha,
                    detected_stack_json, diff_summary_json, deltas_json,
                    services_json, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    record.snapshot_id,
                    record.session_id,
                    record.repo_url,
                    record.owner,
                    record.repo_name,
                    record.base_branch,
                    record.compare_branch,
                    record.base_sha,
                    record.compare_sha,
                    record.detected_stack.model_dump_json() if record.detected_stack else None,
                    record.diff_summary.model_dump_json() if record.diff_summary else None,
                    json.dumps([d.model_dump() for d in record.deltas]),
                    json.dumps([s.model_dump() for s in record.services]),
                    record.created_at,
                ),
            )
            await db.commit()

        return record

    async def get_snapshot(self, snapshot_id: str) -> SnapshotRecord | None:
        await self.init_db()
        clean_id = snapshot_id.strip()
        if not clean_id:
            return None

        async with aiosqlite.connect(self.db_path) as db:
            db.row_factory = aiosqlite.Row
            async with db.execute(
                "SELECT * FROM snapshots WHERE snapshot_id = ?",
                (clean_id,),
            ) as cursor:
                row = await cursor.fetchone()

        if row is None:
            return None

        detected_stack: DetectedStack | None = None
        if row["detected_stack_json"]:
            try:
                detected_stack = DetectedStack.model_validate_json(row["detected_stack_json"])
            except Exception:
                detected_stack = None

        diff_summary: DiffResponse | None = None
        if row["diff_summary_json"]:
            try:
                diff_summary = DiffResponse.model_validate_json(row["diff_summary_json"])
            except Exception:
                diff_summary = None

        deltas: list[RuntimeDeltaEvent] = []
        if row["deltas_json"]:
            try:
                deltas = [
                    RuntimeDeltaEvent.model_validate(item)
                    for item in json.loads(row["deltas_json"])
                ]
            except Exception:
                deltas = []

        services: list[ServiceHealth] = []
        if row["services_json"]:
            try:
                services = [
                    ServiceHealth.model_validate(item)
                    for item in json.loads(row["services_json"])
                ]
            except Exception:
                services = []

        return SnapshotRecord(
            snapshot_id=str(row["snapshot_id"]),
            session_id=str(row["session_id"]),
            repo_url=str(row["repo_url"]),
            owner=str(row["owner"]),
            repo_name=str(row["repo_name"]),
            base_branch=str(row["base_branch"]),
            compare_branch=row["compare_branch"],
            base_sha=row["base_sha"],
            compare_sha=row["compare_sha"],
            detected_stack=detected_stack,
            diff_summary=diff_summary,
            deltas=deltas,
            services=services,
            created_at=str(row["created_at"]),
        )
