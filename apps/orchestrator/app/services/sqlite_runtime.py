from __future__ import annotations

from app.schemas import DetectedStack

SQLITE_DATA_PATH = "/data/app.db"
# Prisma (and libSQL) expect a file: URL for SQLite databases.
SQLITE_FILE_URL = f"file:{SQLITE_DATA_PATH}"
# SQLAlchemy rejects file: URLs; absolute SQLite paths need four slashes.
SQLITE_SQLALCHEMY_URL = f"sqlite:///{SQLITE_DATA_PATH}"


def default_sqlite_database_url(stack: DetectedStack | None = None) -> str:
    """Return a SQLite DATABASE_URL that the detected stack can parse.

    Prisma mandates ``file:`` URLs, while Python ORMs (SQLAlchemy, Django,
    Tortoise) expect a SQLAlchemy-style DSN. Everything else keeps the
    historical ``file:`` form.
    """
    if stack is None:
        return SQLITE_FILE_URL
    if stack.has_prisma:
        return SQLITE_FILE_URL
    if stack.has_python:
        return SQLITE_SQLALCHEMY_URL
    return SQLITE_FILE_URL
