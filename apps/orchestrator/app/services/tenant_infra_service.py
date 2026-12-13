from __future__ import annotations

import logging
import re
import secrets
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlparse

import asyncpg
from fastapi import HTTPException, status
from redis.asyncio import Redis as AsyncRedis
from sqlalchemy import select

from app.config import Settings
from app.db import DatabaseManager
from app.models import Project, ProjectSecret, utcnow
from app.services.crypto_service import CryptoService

logger = logging.getLogger("branchbox.tenant_infra")

TENANT_IDENT_RE = re.compile(r"^proj_[a-z0-9_]{4,32}$")
_SAFE_PASSWORD_RE = re.compile(r"^[A-Za-z0-9_-]{8,128}$")


def short_tenant_ident(project_id: str) -> str:
    """Derive a collision-safe, strict SQL/ACL identifier `proj_<short_id>` from project_id."""
    raw = (project_id or "").strip().lower()
    if raw.startswith("proj-"):
        raw = raw[5:]
    elif raw.startswith("proj_"):
        raw = raw[5:]
    cleaned = re.sub(r"[^a-z0-9]+", "_", raw).strip("_")[:24]
    if len(cleaned) < 4:
        raise ValueError(f"Cannot derive safe tenant identifier from project_id '{project_id}'.")
    ident = f"proj_{cleaned}"
    if not TENANT_IDENT_RE.match(ident):
        raise ValueError(f"Derived tenant identifier '{ident}' failed strict policy.")
    return ident


def _validate_ident_and_password(ident: str, password: str) -> None:
    if not TENANT_IDENT_RE.match(ident):
        raise ValueError(f"Invalid tenant identifier '{ident}'.")
    if not _SAFE_PASSWORD_RE.match(password):
        raise ValueError("Generated tenant secret contains disallowed characters.")


@dataclass(frozen=True)
class PostgresProvisionPlan:
    ident: str
    connection_limit: int
    role_sql: str
    check_db_sql: str
    create_db_sql: str
    hardening_sqls: tuple[str, ...]


def build_postgres_provision_sql(
    ident: str,
    password: str,
    *,
    connection_limit: int = 15,
) -> PostgresProvisionPlan:
    """Build strictly validated DDL statements for an isolated Postgres role + database."""
    _validate_ident_and_password(ident, password)
    limit = max(1, min(int(connection_limit), 100))
    role_sql = (
        "DO $$ BEGIN "
        f"IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = '{ident}') THEN "
        f'CREATE ROLE "{ident}" LOGIN PASSWORD \'{password}\' CONNECTION LIMIT {limit}; '
        "ELSE "
        f'ALTER ROLE "{ident}" WITH LOGIN PASSWORD \'{password}\' CONNECTION LIMIT {limit}; '
        "END IF; "
        "END $$;"
    )
    check_db_sql = "SELECT 1 FROM pg_database WHERE datname = $1"
    create_db_sql = f'CREATE DATABASE "{ident}" OWNER "{ident}";'
    hardening_sqls = (
        f'REVOKE ALL ON DATABASE "{ident}" FROM PUBLIC;',
        f'GRANT ALL ON DATABASE "{ident}" TO "{ident}";',
    )
    return PostgresProvisionPlan(
        ident=ident,
        connection_limit=limit,
        role_sql=role_sql,
        check_db_sql=check_db_sql,
        create_db_sql=create_db_sql,
        hardening_sqls=hardening_sqls,
    )


def build_postgres_deprovision_sql(ident: str) -> tuple[str, tuple[str, ...]]:
    """Return parameterized session-termination query and strict DROP statements."""
    if not TENANT_IDENT_RE.match(ident):
        raise ValueError(f"Invalid tenant identifier '{ident}'.")
    terminate_sql = (
        "SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
        "WHERE datname = $1 AND pid <> pg_backend_pid();"
    )
    drop_sqls = (
        f'DROP DATABASE IF EXISTS "{ident}";',
        f'DROP ROLE IF EXISTS "{ident}";',
    )
    return terminate_sql, drop_sqls


def build_redis_acl_command(ident: str, password: str) -> tuple[str, ...]:
    """Build keyspace-scoped non-dangerous Redis ACL SETUSER command."""
    _validate_ident_and_password(ident, password)
    return ("ACL", "SETUSER", ident, "on", f">{password}", f"~{ident}:*", "+@all", "-@dangerous")


def build_redis_deluser_command(ident: str) -> tuple[str, ...]:
    if not TENANT_IDENT_RE.match(ident):
        raise ValueError(f"Invalid tenant identifier '{ident}'.")
    return ("ACL", "DELUSER", ident)


class TenantInfraService:
    """Provisions isolated per-project PostgreSQL databases (via PgBouncer) and Redis ACLs."""

    def __init__(
        self,
        *,
        settings: Settings,
        db: DatabaseManager,
        crypto: CryptoService,
        pg_connect_fn: Callable[..., Awaitable[Any]] | None = None,
        redis_factory: Callable[[], Any] | None = None,
    ) -> None:
        self.settings = settings
        self.db = db
        self.crypto = crypto
        self._pg_connect_fn = pg_connect_fn or asyncpg.connect
        self._redis_factory = redis_factory

    def _pg_admin_configured(self) -> bool:
        return bool(self.settings.tenant_pg_admin_password.strip() or self._redis_factory)

    async def _connect_pg_admin(self) -> Any:
        pwd = self.settings.tenant_pg_admin_password.strip()
        if not pwd and self._pg_connect_fn is asyncpg.connect:
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="Managed tenant Postgres is not configured (TENANT_PG_ADMIN_PASSWORD is unset).",
            )
        return await self._pg_connect_fn(
            host=self.settings.tenant_pg_host,
            port=self.settings.tenant_pg_port,
            user=self.settings.tenant_pg_admin_user,
            password=pwd,
            database="postgres",
            timeout=10.0,
        )

    def _connect_redis_admin(self) -> Any:
        if self._redis_factory is not None:
            return self._redis_factory()
        pwd = self.settings.tenant_redis_admin_password.strip()
        if not pwd:
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="Managed tenant Redis is not configured (TENANT_REDIS_ADMIN_PASSWORD is unset).",
            )
        return AsyncRedis(
            host=self.settings.tenant_redis_host,
            port=self.settings.tenant_redis_port,
            username="admin",
            password=pwd,
            decode_responses=True,
            socket_connect_timeout=5.0,
            socket_timeout=5.0,
        )

    async def _get_decrypted_secret(self, project_id: str, key: str) -> str | None:
        async with self.db.session() as db_session:
            row = (
                await db_session.execute(
                    select(ProjectSecret).where(
                        ProjectSecret.project_id == project_id,
                        ProjectSecret.key == key,
                    )
                )
            ).scalar_one_or_none()
        if row is None:
            return None
        try:
            return self.crypto.decrypt(row.value_enc)
        except Exception:
            return None

    async def _upsert_project_secret(self, project_id: str, key: str, value: str) -> None:
        now = utcnow()
        enc = self.crypto.encrypt(value)
        async with self.db.session() as db_session:
            async with db_session.begin():
                row = (
                    await db_session.execute(
                        select(ProjectSecret).where(
                            ProjectSecret.project_id == project_id,
                            ProjectSecret.key == key,
                        )
                    )
                ).scalar_one_or_none()
                if row is not None:
                    row.value_enc = enc
                    row.updated_at = now
                else:
                    db_session.add(
                        ProjectSecret(
                            id=f"sec_{secrets.token_hex(8)}",
                            project_id=project_id,
                            key=key,
                            value_enc=enc,
                            updated_at=now,
                        )
                    )

    @staticmethod
    def _extract_matching_password(url_val: str | None, *, expected_user: str, expected_host: str) -> str | None:
        if not url_val:
            return None
        try:
            parsed = urlparse(url_val)
            if (
                parsed.username == expected_user
                and (parsed.hostname or "").lower() == expected_host.lower()
                and parsed.password
                and _SAFE_PASSWORD_RE.match(parsed.password)
            ):
                return parsed.password
        except Exception:
            return None
        return None

    async def ensure_project_postgres(self, project_id: str) -> str:
        """Idempotently provision an isolated role/database on tenant-postgres and return PgBouncer DATABASE_URL."""
        ident = short_tenant_ident(project_id)
        existing_url = await self._get_decrypted_secret(project_id, "DATABASE_URL")
        password = (
            self._extract_matching_password(
                existing_url,
                expected_user=ident,
                expected_host=self.settings.tenant_pgbouncer_host,
            )
            or secrets.token_hex(24)
        )
        plan = build_postgres_provision_sql(
            ident,
            password,
            connection_limit=self.settings.tenant_pg_connection_limit,
        )

        conn = await self._connect_pg_admin()
        try:
            await conn.execute(plan.role_sql)
            exists = await conn.fetchval(plan.check_db_sql, ident)
            if not exists:
                await conn.execute(plan.create_db_sql)
            for sql_stmt in plan.hardening_sqls:
                await conn.execute(sql_stmt)
        finally:
            await conn.close()

        conn_url = (
            f"postgresql://{ident}:{password}"
            f"@{self.settings.tenant_pgbouncer_host}:{self.settings.tenant_pgbouncer_port}/{ident}"
        )
        await self._upsert_project_secret(project_id, "DATABASE_URL", conn_url)
        async with self.db.session() as db_session:
            async with db_session.begin():
                proj = await db_session.get(Project, project_id)
                if proj is not None:
                    proj.managed_pg_enabled = True
                    proj.managed_pg_role = ident
                    proj.managed_pg_db = ident
        return conn_url

    async def ensure_project_redis(self, project_id: str) -> str:
        """Idempotently provision a keyspace-scoped ACL user on tenant-redis and return REDIS_URL."""
        ident = short_tenant_ident(project_id)
        existing_url = await self._get_decrypted_secret(project_id, "REDIS_URL")
        password = (
            self._extract_matching_password(
                existing_url,
                expected_user=ident,
                expected_host=self.settings.tenant_redis_host,
            )
            or secrets.token_hex(24)
        )
        acl_cmd = build_redis_acl_command(ident, password)

        r = self._connect_redis_admin()
        try:
            await r.execute_command(*acl_cmd)
            try:
                await r.execute_command("ACL", "SAVE")
            except Exception as save_exc:
                logger.debug("Redis ACL SAVE skipped/failed for %s: %s", ident, save_exc)
        finally:
            aclose = getattr(r, "aclose", None)
            if callable(aclose):
                await aclose()

        redis_url = (
            f"redis://{ident}:{password}"
            f"@{self.settings.tenant_redis_host}:{self.settings.tenant_redis_port}/0"
        )
        await self._upsert_project_secret(project_id, "REDIS_URL", redis_url)
        async with self.db.session() as db_session:
            async with db_session.begin():
                proj = await db_session.get(Project, project_id)
                if proj is not None:
                    proj.managed_redis_enabled = True
                    proj.managed_redis_user = ident
        return redis_url

    async def deprovision_project_resources(self, project: Project) -> dict[str, bool]:
        """Drop tenant Postgres role/database and Redis ACL when a project is deleted."""
        removed = {"postgres": False, "redis": False}
        pg_ident = project.managed_pg_role or project.managed_pg_db
        if project.managed_pg_enabled or pg_ident:
            ident = pg_ident or short_tenant_ident(project.id)
            if self.settings.tenant_pg_admin_password.strip() or self._pg_connect_fn is not asyncpg.connect:
                try:
                    terminate_sql, drop_sqls = build_postgres_deprovision_sql(ident)
                    conn = await self._connect_pg_admin()
                    try:
                        await conn.execute(terminate_sql, ident)
                        for drop_stmt in drop_sqls:
                            await conn.execute(drop_stmt)
                        removed["postgres"] = True
                    finally:
                        await conn.close()
                except Exception as exc:
                    logger.warning("Failed to deprovision tenant Postgres for %s: %s", project.id, exc)

        redis_ident = project.managed_redis_user
        if project.managed_redis_enabled or redis_ident:
            ident = redis_ident or short_tenant_ident(project.id)
            if self.settings.tenant_redis_admin_password.strip() or self._redis_factory is not None:
                try:
                    r = self._connect_redis_admin()
                    try:
                        await r.execute_command(*build_redis_deluser_command(ident))
                        try:
                            await r.execute_command("ACL", "SAVE")
                        except Exception:
                            pass
                        removed["redis"] = True
                    finally:
                        aclose = getattr(r, "aclose", None)
                        if callable(aclose):
                            await aclose()
                except Exception as exc:
                    logger.warning("Failed to deprovision tenant Redis ACL for %s: %s", project.id, exc)

        return removed
