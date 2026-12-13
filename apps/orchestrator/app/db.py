from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from alembic import command
from alembic.config import Config as AlembicConfig
from sqlalchemy import event, text
from sqlalchemy.engine import Connection
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)
from sqlalchemy.pool import NullPool

APP_DIR = Path(__file__).resolve().parent
ALEMBIC_INI_PATH = APP_DIR.parent / "alembic.ini"
ALEMBIC_SCRIPT_LOCATION = APP_DIR / "alembic"


def normalize_async_database_url(raw_url: str) -> str:
    url = (raw_url or "").strip()
    if not url:
        raise ValueError("DATABASE_URL cannot be empty.")
    if url.startswith("postgres://"):
        return "postgresql+asyncpg://" + url[len("postgres://") :]
    if url.startswith("postgresql://"):
        return "postgresql+asyncpg://" + url[len("postgresql://") :]
    if url.startswith("sqlite:///"):
        return "sqlite+aiosqlite:///" + url[len("sqlite:///") :]
    if url == "sqlite:///:memory:":
        return "sqlite+aiosqlite:///:memory:"
    return url


def _ensure_sqlite_parent_dir(async_url: str) -> None:
    if not async_url.startswith("sqlite"):
        return
    if ":memory:" in async_url:
        return
    prefix = "sqlite+aiosqlite:///"
    if async_url.startswith(prefix):
        db_file = Path(async_url[len(prefix) :].split("?", 1)[0])
        db_file.parent.mkdir(parents=True, exist_ok=True)


def ensure_alembic_version_column_width(sync_conn: Connection, min_width: int = 128) -> None:
    """Widen PostgreSQL alembic_version.version_num beyond Alembic's 32-char default."""
    if sync_conn.dialect.name != "postgresql":
        return
    table_exists = sync_conn.execute(
        text(
            "SELECT 1 FROM information_schema.tables "
            "WHERE table_schema = current_schema() AND table_name = 'alembic_version'"
        )
    ).scalar_one_or_none()
    if table_exists is None:
        sync_conn.execute(
            text(
                f"CREATE TABLE alembic_version ("
                f"version_num VARCHAR({min_width}) NOT NULL, "
                f"CONSTRAINT alembic_version_pkc PRIMARY KEY (version_num))"
            )
        )
        return
    max_len = sync_conn.execute(
        text(
            "SELECT character_maximum_length "
            "FROM information_schema.columns "
            "WHERE table_schema = current_schema() "
            "AND table_name = 'alembic_version' "
            "AND column_name = 'version_num'"
        )
    ).scalar_one_or_none()
    if max_len is not None and int(max_len) < min_width:
        sync_conn.execute(
            text(f"ALTER TABLE alembic_version ALTER COLUMN version_num TYPE VARCHAR({min_width})")
        )


def _run_alembic_upgrade(sync_conn: Connection, database_url: str) -> None:
    ensure_alembic_version_column_width(sync_conn)
    cfg = AlembicConfig(str(ALEMBIC_INI_PATH) if ALEMBIC_INI_PATH.exists() else None)
    cfg.set_main_option("path_separator", "os")
    cfg.set_main_option("script_location", str(ALEMBIC_SCRIPT_LOCATION))
    cfg.set_main_option("sqlalchemy.url", database_url)
    cfg.attributes["connection"] = sync_conn
    command.upgrade(cfg, "head")


class DatabaseManager:
    """Async SQLAlchemy 2.0 + Alembic database manager for PostgreSQL & SQLite."""

    def __init__(self, database_url: str) -> None:
        self.database_url = normalize_async_database_url(database_url)
        self.is_sqlite = self.database_url.startswith("sqlite")
        _ensure_sqlite_parent_dir(self.database_url)

        engine_kwargs: dict[str, Any] = {"echo": False}
        if self.is_sqlite:
            engine_kwargs["poolclass"] = NullPool
            engine_kwargs["connect_args"] = {"check_same_thread": False}
        else:
            engine_kwargs["pool_size"] = 5
            engine_kwargs["max_overflow"] = 10
            engine_kwargs["pool_pre_ping"] = True

        self.engine: AsyncEngine = create_async_engine(self.database_url, **engine_kwargs)
        if self.is_sqlite:

            @event.listens_for(self.engine.sync_engine, "connect")
            def _configure_sqlite(dbapi_conn: Any, _record: Any) -> None:
                cursor = dbapi_conn.cursor()
                cursor.execute("PRAGMA foreign_keys=ON")
                cursor.execute("PRAGMA busy_timeout=5000")
                cursor.close()

        self.session_factory: async_sessionmaker[AsyncSession] = async_sessionmaker(
            self.engine,
            expire_on_commit=False,
        )
        self._init_lock = asyncio.Lock()
        self._initialized = False

    async def init_db(self) -> None:
        async with self._init_lock:
            if self._initialized:
                return
            async with self.engine.begin() as conn:
                await conn.run_sync(_run_alembic_upgrade, self.database_url)
            self._initialized = True

    async def ensure_initialized(self) -> None:
        if not self._initialized:
            await self.init_db()

    @asynccontextmanager
    async def session(self) -> AsyncIterator[AsyncSession]:
        await self.ensure_initialized()
        async with self.session_factory() as db_session:
            yield db_session

    async def ping(self) -> None:
        await self.ensure_initialized()
        async with self.engine.connect() as conn:
            await conn.execute(text("SELECT 1"))

    async def close(self) -> None:
        await self.engine.dispose()
