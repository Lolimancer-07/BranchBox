from __future__ import annotations

import asyncio
import json
import logging
import re
import secrets
import sqlite3
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import aiosqlite

from app.schemas import (
    DetectedStack,
    DiffResponse,
    PaginatedSnapshotsResponse,
    RuntimeDeltaEvent,
    SandboxSession,
    ServiceHealth,
    SnapshotRecord,
    SnapshotSummary,
)

logger = logging.getLogger(__name__)

CREATE_SNAPSHOTS_TABLE_SQL = """
CREATE TABLE IF NOT EXISTS snapshots (
    snapshot_id TEXT PRIMARY KEY,
    session_id TEXT NOT NULL,
    owner_id TEXT NOT NULL DEFAULT 'system',
    is_public INTEGER NOT NULL DEFAULT 0,
    share_token TEXT,
    expires_at TEXT,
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

CREATE_SNAPSHOTS_OWNER_INDEX_SQL = """
CREATE INDEX IF NOT EXISTS idx_snapshots_owner_created ON snapshots(owner_id, created_at DESC);
"""

SENSITIVE_KEY_RE = re.compile(
    r"(?:password|passwd|secret|token|api[-_]?key|private[-_]?key|authorization|cookie|set-cookie|jwt|session[-_]?id|bearer|credential|ssn|credit[-_]?card)",
    re.IGNORECASE,
)
BEARER_TEXT_RE = re.compile(r"(Bearer\s+|Basic\s+)[A-Za-z0-9._\-+=]+", re.IGNORECASE)
QUERY_TOKEN_RE = re.compile(
    r"([?&](?:token|api[-_]?key|key|secret|client_secret|access_token|auth|password|passwd|code)=)[^&#\s]+",
    re.IGNORECASE,
)


def redact_sensitive_value(value: Any, *, key_hint: str = "") -> Any:
    if key_hint and SENSITIVE_KEY_RE.search(key_hint):
        return "***REDACTED***"
    if isinstance(value, dict):
        return {k: redact_sensitive_value(v, key_hint=str(k)) for k, v in value.items()}
    if isinstance(value, list):
        return [redact_sensitive_value(item) for item in value]
    if isinstance(value, str):
        masked = BEARER_TEXT_RE.sub(r"\1***REDACTED***", value)
        masked = QUERY_TOKEN_RE.sub(r"\1***REDACTED***", masked)
        return masked
    return value


def redact_delta_event(delta: RuntimeDeltaEvent) -> RuntimeDeltaEvent:
    clean_endpoint = str(redact_sensitive_value(delta.endpoint))
    clean_base_text = str(redact_sensitive_value(delta.base_text)) if delta.base_text is not None else None
    clean_cmp_text = str(redact_sensitive_value(delta.compare_text)) if delta.compare_text is not None else None
    clean_base_payload = redact_sensitive_value(delta.base_payload)
    clean_cmp_payload = redact_sensitive_value(delta.compare_payload)
    clean_diffs = [
        d.model_copy(
            update={
                "base_value": redact_sensitive_value(d.base_value, key_hint=d.path),
                "compare_value": redact_sensitive_value(d.compare_value, key_hint=d.path),
            }
        )
        for d in delta.diffs
    ]
    return delta.model_copy(
        update={
            "endpoint": clean_endpoint,
            "base_text": clean_base_text,
            "compare_text": clean_cmp_text,
            "base_payload": clean_base_payload,
            "compare_payload": clean_cmp_payload,
            "diffs": clean_diffs,
        }
    )


class SnapshotService:
    """Async SQLite persistence for owner-scoped, redacted BranchBox session snapshots."""

    def __init__(
        self,
        db_path: Path,
        fallback_dir: Path,
        *,
        max_ttl_days: int = 30,
        max_total: int = 500,
        max_per_user: int = 50,
    ) -> None:
        self._requested_db_path = db_path
        self._fallback_dir = fallback_dir
        self.db_path = db_path
        self.max_ttl_days = max_ttl_days
        self.max_total = max_total
        self.max_per_user = max_per_user
        self._initialized = False
        self._write_lock = asyncio.Lock()

    async def _open_db(self) -> aiosqlite.Connection:
        db = await aiosqlite.connect(self.db_path, timeout=10.0)
        await db.execute("PRAGMA busy_timeout=5000;")
        return db

    async def _init_db_at(self, db_path: Path) -> None:
        db_path.parent.mkdir(parents=True, exist_ok=True)
        async with aiosqlite.connect(db_path, timeout=10.0) as db:
            await db.execute("PRAGMA busy_timeout=5000;")
            await db.execute("PRAGMA journal_mode=WAL;")
            await db.execute(CREATE_SNAPSHOTS_TABLE_SQL)
            # Migrate legacy snapshot tables seamlessly if new columns are absent
            async with db.execute("PRAGMA table_info(snapshots)") as cur:
                cols = {row[1] for row in await cur.fetchall()}
            for col_def in (
                ("owner_id", "TEXT NOT NULL DEFAULT 'system'"),
                ("is_public", "INTEGER NOT NULL DEFAULT 0"),
                ("share_token", "TEXT"),
                ("expires_at", "TEXT"),
            ):
                if col_def[0] not in cols:
                    await db.execute(f"ALTER TABLE snapshots ADD COLUMN {col_def[0]} {col_def[1]}")
            await db.execute(CREATE_SNAPSHOTS_INDEX_SQL)
            await db.execute(CREATE_SNAPSHOTS_OWNER_INDEX_SQL)
            await db.commit()

    async def init_db(self) -> None:
        if self._initialized:
            return
        async with self._write_lock:
            if self._initialized:
                return
            target = self._requested_db_path
            fallback_target = self._fallback_dir / "branchbox.db"
            try:
                await self._init_db_at(target)
                self.db_path = target
            except (OSError, sqlite3.Error) as exc:
                if target == fallback_target:
                    raise
                logger.warning(
                    "Snapshot DB at %s is not writable (%s); falling back to %s",
                    target,
                    exc,
                    fallback_target,
                )
                await self._init_db_at(fallback_target)
                self.db_path = fallback_target
            self._initialized = True

    async def purge_expired(self) -> int:
        await self.init_db()
        now_iso = datetime.now(UTC).isoformat()
        async with self._write_lock:
            db = await self._open_db()
            try:
                cur = await db.execute(
                    "DELETE FROM snapshots WHERE expires_at IS NOT NULL AND expires_at != '' AND expires_at <= ?",
                    (now_iso,),
                )
                await db.commit()
                return cur.rowcount or 0
            finally:
                await db.close()

    async def create_snapshot(
        self,
        *,
        session: SandboxSession,
        diff_summary: DiffResponse | None,
        deltas: list[RuntimeDeltaEvent],
        owner_id: str | None = None,
        is_public: bool = False,
    ) -> SnapshotRecord:
        await self.init_db()

        effective_owner = (owner_id or session.owner_id or "system").strip() or "system"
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

        services_by_name: dict[str, ServiceHealth] = {}
        for inst in session.instances:
            for svc in inst.services:
                if svc.name not in services_by_name:
                    services_by_name[svc.name] = svc
        services = list(services_by_name.values())

        redacted_deltas = [redact_delta_event(d) for d in deltas]

        snapshot_id = secrets.token_urlsafe(16)
        share_token = secrets.token_urlsafe(16) if is_public else None
        now_dt = datetime.now(UTC)
        created_at = now_dt.isoformat()
        expires_at = (now_dt + timedelta(days=self.max_ttl_days)).isoformat()

        record = SnapshotRecord(
            snapshot_id=snapshot_id,
            session_id=session.session_id,
            owner_id=effective_owner,
            is_public=bool(is_public),
            share_token=share_token,
            expires_at=expires_at,
            repo_url=session.repo_url,
            owner=session.owner,
            repo_name=session.repo_name,
            base_branch=session.base_branch,
            compare_branch=compare_name,
            base_sha=base_sha,
            compare_sha=compare_sha,
            detected_stack=detected_stack,
            diff_summary=diff_summary,
            deltas=redacted_deltas,
            services=services,
            created_at=created_at,
        )

        async with self._write_lock:
            db = await self._open_db()
            try:
                await db.execute(
                    "DELETE FROM snapshots WHERE expires_at IS NOT NULL AND expires_at != '' AND expires_at <= ?",
                    (created_at,),
                )
                # Enforce per-user quota (prune oldest for owner if exceeded)
                async with db.execute(
                    "SELECT COUNT(*) FROM snapshots WHERE owner_id = ?",
                    (effective_owner,),
                ) as cur:
                    row = await cur.fetchone()
                    user_count = int(row[0]) if row else 0
                if user_count >= self.max_per_user:
                    excess = (user_count - self.max_per_user) + 1
                    await db.execute(
                        """
                        DELETE FROM snapshots WHERE snapshot_id IN (
                            SELECT snapshot_id FROM snapshots WHERE owner_id = ?
                            ORDER BY created_at ASC LIMIT ?
                        )
                        """,
                        (effective_owner, excess),
                    )
                # Enforce global storage quota
                async with db.execute("SELECT COUNT(*) FROM snapshots") as cur:
                    row = await cur.fetchone()
                    total_count = int(row[0]) if row else 0
                if total_count >= self.max_total:
                    excess = (total_count - self.max_total) + 1
                    await db.execute(
                        """
                        DELETE FROM snapshots WHERE snapshot_id IN (
                            SELECT snapshot_id FROM snapshots ORDER BY created_at ASC LIMIT ?
                        )
                        """,
                        (excess,),
                    )

                await db.execute(
                    """
                    INSERT INTO snapshots (
                        snapshot_id, session_id, owner_id, is_public, share_token, expires_at,
                        repo_url, owner, repo_name, base_branch, compare_branch, base_sha, compare_sha,
                        detected_stack_json, diff_summary_json, deltas_json, services_json, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        record.snapshot_id,
                        record.session_id,
                        record.owner_id,
                        1 if record.is_public else 0,
                        record.share_token,
                        record.expires_at,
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
            finally:
                await db.close()

        return record

    def _row_to_record(self, row: aiosqlite.Row) -> SnapshotRecord:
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
                deltas = [RuntimeDeltaEvent.model_validate(item) for item in json.loads(row["deltas_json"])]
            except Exception:
                deltas = []

        services: list[ServiceHealth] = []
        if row["services_json"]:
            try:
                services = [ServiceHealth.model_validate(item) for item in json.loads(row["services_json"])]
            except Exception:
                services = []

        return SnapshotRecord(
            snapshot_id=str(row["snapshot_id"]),
            session_id=str(row["session_id"]),
            owner_id=str(row["owner_id"] or "system"),
            is_public=bool(row["is_public"]),
            share_token=row["share_token"],
            expires_at=row["expires_at"],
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

    async def get_snapshot(self, snapshot_id: str) -> SnapshotRecord | None:
        await self.init_db()
        clean_id = snapshot_id.strip()
        if not clean_id:
            return None

        db = await self._open_db()
        try:
            db.row_factory = aiosqlite.Row
            async with db.execute(
                "SELECT * FROM snapshots WHERE snapshot_id = ?",
                (clean_id,),
            ) as cursor:
                row = await cursor.fetchone()
        finally:
            await db.close()

        if row is None:
            return None
        record = self._row_to_record(row)
        if record.expires_at and record.expires_at <= datetime.now(UTC).isoformat():
            await self.delete_snapshot(record.snapshot_id)
            return None
        return record

    async def list_snapshots(
        self,
        *,
        owner_id: str | None = None,
        limit: int = 20,
        offset: int = 0,
    ) -> PaginatedSnapshotsResponse:
        await self.init_db()
        safe_limit = max(1, min(limit, 100))
        safe_offset = max(0, offset)
        now_iso = datetime.now(UTC).isoformat()

        db = await self._open_db()
        try:
            db.row_factory = aiosqlite.Row
            if owner_id is not None:
                async with db.execute(
                    "SELECT COUNT(*) FROM snapshots WHERE (expires_at IS NULL OR expires_at = '' OR expires_at > ?) AND owner_id = ?",
                    (now_iso, owner_id),
                ) as cur:
                    row = await cur.fetchone()
                    total = int(row[0]) if row else 0
                async with db.execute(
                    """
                    SELECT snapshot_id, session_id, repo_url, owner, repo_name, base_branch, compare_branch, is_public, expires_at, created_at
                    FROM snapshots
                    WHERE (expires_at IS NULL OR expires_at = '' OR expires_at > ?) AND owner_id = ?
                    ORDER BY created_at DESC LIMIT ? OFFSET ?
                    """,
                    (now_iso, owner_id, safe_limit, safe_offset),
                ) as cur:
                    rows = await cur.fetchall()
            else:
                async with db.execute(
                    "SELECT COUNT(*) FROM snapshots WHERE (expires_at IS NULL OR expires_at = '' OR expires_at > ?)",
                    (now_iso,),
                ) as cur:
                    row = await cur.fetchone()
                    total = int(row[0]) if row else 0
                async with db.execute(
                    """
                    SELECT snapshot_id, session_id, repo_url, owner, repo_name, base_branch, compare_branch, is_public, expires_at, created_at
                    FROM snapshots
                    WHERE (expires_at IS NULL OR expires_at = '' OR expires_at > ?)
                    ORDER BY created_at DESC LIMIT ? OFFSET ?
                    """,
                    (now_iso, safe_limit, safe_offset),
                ) as cur:
                    rows = await cur.fetchall()
        finally:
            await db.close()

        items = [
            SnapshotSummary(
                snapshot_id=str(r["snapshot_id"]),
                session_id=str(r["session_id"]),
                repo_url=str(r["repo_url"]),
                owner=str(r["owner"]),
                repo_name=str(r["repo_name"]),
                base_branch=str(r["base_branch"]),
                compare_branch=r["compare_branch"],
                is_public=bool(r["is_public"]),
                expires_at=r["expires_at"],
                created_at=str(r["created_at"]),
            )
            for r in rows
        ]
        return PaginatedSnapshotsResponse(items=items, total=total, limit=safe_limit, offset=safe_offset)

    async def delete_snapshot(self, snapshot_id: str) -> bool:
        await self.init_db()
        clean_id = snapshot_id.strip()
        if not clean_id:
            return False
        async with self._write_lock:
            db = await self._open_db()
            try:
                cur = await db.execute("DELETE FROM snapshots WHERE snapshot_id = ?", (clean_id,))
                await db.commit()
                return (cur.rowcount or 0) > 0
            finally:
                await db.close()
