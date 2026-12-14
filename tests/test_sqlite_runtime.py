from __future__ import annotations

from pathlib import Path

from app.schemas import DetectedStack, ServiceSpec
from app.services.detector import detect_stack
from app.services.sqlite_runtime import default_sqlite_database_url


def test_sqlite_url_defaults_to_file_url_without_stack() -> None:
    assert default_sqlite_database_url() == "file:/data/app.db"


def test_sqlite_url_uses_sqlalchemy_dsn_for_python_stack() -> None:
    stack = DetectedStack(uses_sqlite=True, has_python=True)
    assert default_sqlite_database_url(stack) == "sqlite:////data/app.db"


def test_sqlite_url_keeps_file_url_for_node_and_prisma_stacks() -> None:
    assert default_sqlite_database_url(DetectedStack(uses_sqlite=True, has_node=True)) == "file:/data/app.db"
    assert (
        default_sqlite_database_url(DetectedStack(uses_sqlite=True, has_node=True, has_prisma=True))
        == "file:/data/app.db"
    )
    # Prisma needs file: even in polyglot repos that also contain Python.
    assert (
        default_sqlite_database_url(DetectedStack(uses_sqlite=True, has_python=True, has_prisma=True))
        == "file:/data/app.db"
    )


def test_sqlite_url_follows_primary_service_in_polyglot_repos() -> None:
    go_primary = DetectedStack(
        uses_sqlite=True,
        has_python=True,
        has_go=True,
        services=[ServiceSpec(name="server", cmd="/usr/local/bin/bb-go-app -port 3000", kind="go_web")],
    )
    assert default_sqlite_database_url(go_primary) == "file:/data/app.db"

    python_primary = DetectedStack(
        uses_sqlite=True,
        has_python=True,
        has_node=True,
        services=[ServiceSpec(name="web", cmd="gunicorn app:app", kind="python_web")],
    )
    assert default_sqlite_database_url(python_primary) == "sqlite:////data/app.db"


def test_detector_marks_prisma_sqlite_stack(tmp_path: Path) -> None:
    (tmp_path / "package.json").write_text(
        '{"name":"web","dependencies":{"@prisma/client":"5.0.0"}}',
        encoding="utf-8",
    )
    (tmp_path / "prisma").mkdir()
    (tmp_path / "prisma/schema.prisma").write_text(
        'datasource db {\n  provider = "sqlite"\n  url = env("DATABASE_URL")\n}\n',
        encoding="utf-8",
    )
    stack = detect_stack(tmp_path)
    assert stack.uses_sqlite is True
    assert stack.has_prisma is True
    assert default_sqlite_database_url(stack) == "file:/data/app.db"


def test_detector_python_sqlite_stack_uses_sqlalchemy_dsn(tmp_path: Path) -> None:
    (tmp_path / "requirements.txt").write_text("Flask\nSQLAlchemy\ngunicorn\n", encoding="utf-8")
    (tmp_path / "app.py").write_text("from flask import Flask\napp = Flask(__name__)\n", encoding="utf-8")
    (tmp_path / "inventory.db").write_text("", encoding="utf-8")
    stack = detect_stack(tmp_path)
    assert stack.uses_sqlite is True
    assert stack.has_python is True
    assert stack.has_prisma is False
    assert default_sqlite_database_url(stack) == "sqlite:////data/app.db"
