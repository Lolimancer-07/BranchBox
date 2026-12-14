from __future__ import annotations

from app.schemas import DetectedStack

SQLITE_DATA_PATH = "/data/app.db"
# Prisma (and libSQL) expect a file: URL for SQLite databases.
SQLITE_FILE_URL = f"file:{SQLITE_DATA_PATH}"
# SQLAlchemy rejects file: URLs; absolute SQLite paths need four slashes.
SQLITE_SQLALCHEMY_URL = f"sqlite:///{SQLITE_DATA_PATH}"

_PYTHON_SERVICE_KINDS = frozenset({"python_web", "python_worker"})


def default_sqlite_database_url(stack: DetectedStack | None = None) -> str:
    """Return a SQLite DATABASE_URL that the detected stack can parse.

    Prisma mandates ``file:`` URLs, while Python ORMs (SQLAlchemy, Django,
    Tortoise) expect a SQLAlchemy-style DSN. Polyglot repos follow their
    primary service, and everything else keeps the historical ``file:`` form.
    """
    if stack is None:
        return SQLITE_FILE_URL
    if stack.has_prisma:
        return SQLITE_FILE_URL
    primary_service = stack.services[0] if stack.services else None
    if primary_service is not None:
        return (
            SQLITE_SQLALCHEMY_URL
            if primary_service.kind in _PYTHON_SERVICE_KINDS
            else SQLITE_FILE_URL
        )
    if stack.has_python and not (stack.has_go or stack.has_rust or stack.has_node):
        return SQLITE_SQLALCHEMY_URL
    return SQLITE_FILE_URL
