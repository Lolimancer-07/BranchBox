from __future__ import annotations

from pathlib import Path
from typing import Any

from app.services.backing_services import (
    MONGO_IMAGE,
    MYSQL_IMAGE,
    BackingRequirements,
    compute_backing_env,
    detect_backing_requirements,
    start_backing_services,
)
from app.services.migrations import (
    build_migration_plan,
    migration_env,
    run_migration_commands,
)
from docker.errors import ImageNotFound, NotFound


class _FakeExecResult:
    exit_code = 0


class _FakeContainer:
    def __init__(self, name: str, image: str) -> None:
        self.id = f"id-{name}"
        self.name = name
        self.image = image
        self.status = "running"
        self.exec_calls: list[list[str]] = []
        self.exec_exit_codes: list[int] = []

    def reload(self) -> None:
        return None

    def exec_run(self, cmd: list[str], demux: bool = False) -> _FakeExecResult:
        self.exec_calls.append(cmd)
        result = _FakeExecResult()
        if self.exec_exit_codes:
            result.exit_code = self.exec_exit_codes.pop(0)
        return result

    def remove(self, force: bool = False) -> None:
        return None


class _FakeImages:
    def __init__(self, missing: set[str] | None = None) -> None:
        self.missing = missing or set()

    def get(self, name: str) -> None:
        if name in self.missing:
            raise ImageNotFound(name)


class _FakeContainers:
    def __init__(self, missing: set[str] | None = None) -> None:
        self.runs: list[dict[str, Any]] = []
        self.missing = missing or set()

    def list(self, all: bool = False, filters: dict[str, Any] | None = None) -> list[Any]:
        return []

    def get(self, name: str) -> Any:
        raise NotFound(name)

    def run(self, **kwargs: Any) -> _FakeContainer:
        self.runs.append(kwargs)
        return _FakeContainer(str(kwargs["name"]), str(kwargs["image"]))


class _FakeApi:
    def create_endpoint_config(self, aliases: list[str]) -> dict[str, Any]:
        return {"aliases": aliases}


class _FakeDocker:
    def __init__(self, missing: set[str] | None = None) -> None:
        self.images = _FakeImages(missing)
        self.containers = _FakeContainers(missing)
        self.api = _FakeApi()


def test_detects_mysql_and_mongo_from_python_node_and_prisma(tmp_path: Path) -> None:
    py_dir = tmp_path / "py"
    py_dir.mkdir()
    (py_dir / "requirements.txt").write_text("fastapi\npymysql\npymongo\n", encoding="utf-8")
    req = detect_backing_requirements(py_dir)
    assert req.needs_mysql is True
    assert req.needs_mongo is True
    assert "python:pymysql" in req.reasons
    assert "python:pymongo" in req.reasons

    node_dir = tmp_path / "node"
    node_dir.mkdir()
    (node_dir / "package.json").write_text(
        '{"dependencies": {"mysql2": "^3.0.0", "mongoose": "^8.0.0"}}',
        encoding="utf-8",
    )
    req = detect_backing_requirements(node_dir)
    assert req.needs_mysql is True
    assert req.needs_mongo is True

    prisma_dir = tmp_path / "prisma"
    prisma_dir.mkdir()
    (prisma_dir / "schema.prisma").write_text(
        'datasource db {\n  provider = "mysql"\n  url = env("DATABASE_URL")\n}\n',
        encoding="utf-8",
    )
    req = detect_backing_requirements(prisma_dir)
    assert req.needs_mysql is True
    assert "prisma:mysql" in req.reasons


def test_compose_mysql_and_mongo_images_are_detected(tmp_path: Path) -> None:
    (tmp_path / "docker-compose.yml").write_text(
        "services:\n"
        "  db:\n    image: mysql:8.4\n"
        "  cache:\n    image: redis:7-alpine\n"
        "  documents:\n    image: mongo:7\n",
        encoding="utf-8",
    )
    req = detect_backing_requirements(tmp_path)
    assert req.needs_mysql is True
    assert req.needs_redis is True
    assert req.needs_mongo is True


def test_compute_backing_env_rewrites_mysql_and_mongo_urls() -> None:
    env = compute_backing_env(
        {
            "DATABASE_URL": "mysql://dev:secret@localhost:3306/app",
            "MONGO_URL": "mongodb://localhost:27017/app",
        },
        postgres_creds=None,
        mysql_creds=("dev", "secret", "app"),
        redis_started=False,
        mongo_started=True,
        mongo_db="app",
    )
    assert env["MYSQL_HOST"] == "mysql"
    assert env["MYSQL_DATABASE"] == "app"
    assert env["DATABASE_URL"] == "mysql://dev:secret@mysql:3306/app"
    assert env["MONGO_HOST"] == "mongo"
    assert env["MONGO_URL"] == "mongodb://mongo:27017/app"
    assert env["MONGODB_URI"] == "mongodb://mongo:27017/app"


def test_start_backing_services_launches_isolated_mysql_and_mongo() -> None:
    docker = _FakeDocker()
    req = BackingRequirements(needs_mysql=True, needs_mongo=True)
    started = start_backing_services(
        docker,
        session_id="sess",
        instance_id="inst",
        net_name="branchbox-iso-inst",
        effective_runtime="runsc",
        requirements=req,
        hydrated_env={"MYSQL_USER": "app", "MYSQL_PASSWORD": "pw", "MYSQL_DATABASE": "app"},
    )
    assert started.mysql_running is True
    assert started.mongo_running is True
    assert started.mysql_container_id and started.mongo_container_id
    assert {status.kind for status in started.statuses} == {"mysql", "mongo"}
    assert all(status.ready for status in started.statuses)

    by_image = {run["image"]: run for run in docker.containers.runs}
    assert MYSQL_IMAGE in by_image and MONGO_IMAGE in by_image
    for run in by_image.values():
        assert run["network"] == "branchbox-iso-inst"
        assert run["read_only"] is True
        assert run["runtime"] == "runsc"
        assert "ports" not in run
        assert "volumes" not in run
        assert run["labels"]["branchbox.role"] == "backing"
        assert run["tmpfs"]
        assert run["cap_drop"] == ["ALL"]


def test_backing_capacity_limits_skip_sidecars() -> None:
    docker = _FakeDocker()
    req = BackingRequirements(needs_postgres=True, needs_mysql=True, needs_redis=True)
    started = start_backing_services(
        docker,
        session_id="sess",
        instance_id="inst",
        net_name="net",
        effective_runtime="runc",
        requirements=req,
        max_sidecars_per_branch=2,
    )
    assert len(docker.containers.runs) == 2
    assert any("capacity policy skipped" in note for note in started.notes)

    started = start_backing_services(
        docker,
        session_id="sess",
        instance_id="inst",
        net_name="net",
        effective_runtime="runc",
        requirements=BackingRequirements(needs_postgres=True),
        max_sidecars_total=0,
    )
    assert started.postgres_running is False
    assert any("capacity exhausted" in note for note in started.notes)


def test_uncached_backing_image_is_skipped_with_status() -> None:
    docker = _FakeDocker(missing={MYSQL_IMAGE})
    started = start_backing_services(
        docker,
        session_id="sess",
        instance_id="inst",
        net_name="net",
        effective_runtime="runc",
        requirements=BackingRequirements(needs_mysql=True),
    )
    assert started.mysql_running is False
    assert started.statuses[0].running is False
    assert "not cached locally" in started.statuses[0].detail


def test_migration_plan_and_env_are_bounded() -> None:
    class _Stack:
        migrate_cmd = "python manage.py migrate"
        seed_cmd = "python manage.py loaddata seed.json"

    plan = build_migration_plan(_Stack(), timeout_seconds=9999, retries=99)
    assert plan.timeout_seconds == 600
    assert plan.retries == 5
    env = migration_env(plan)
    assert env["BRANCHBOX_MIGRATE_CMD"] == "python manage.py migrate"
    assert env["BRANCHBOX_SEED_CMD"] == "python manage.py loaddata seed.json"
    assert env["BRANCHBOX_MIGRATE_TIMEOUT"] == "600"

    class _NoStack:
        pass

    assert build_migration_plan(_NoStack()).has_commands is False
    assert migration_env(build_migration_plan(_NoStack())) == {}


def test_run_migration_commands_retries_and_reports_failure(monkeypatch: Any) -> None:
    from app.services import migrations as migrations_mod

    monkeypatch.setattr(migrations_mod.time, "sleep", lambda _seconds: None)
    container = _FakeContainer("app", "image")
    container.exec_exit_codes = [1, 0]
    plan = build_migration_plan(
        type("_S", (), {"migrate_cmd": "true", "seed_cmd": None})(),
        retries=2,
    )
    assert run_migration_commands(container, plan) is True
    assert len(container.exec_calls) == 2

    failing = _FakeContainer("app2", "image")
    failing.exec_exit_codes = [1, 1]
    plan = build_migration_plan(
        type("_S", (), {"migrate_cmd": "false", "seed_cmd": None})(),
        retries=2,
    )
    assert run_migration_commands(failing, plan) is False
