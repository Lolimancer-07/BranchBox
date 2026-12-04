from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from app.services.compose_translate import compose_to_services, compose_unsupported_reasons
from app.services.detector import detect_stack
from app.services.detectors.capabilities import _RepoCapabilities


def _write_node_app(root: Path, rel: str) -> None:
    target = root / rel
    target.mkdir(parents=True, exist_ok=True)
    pkg: dict[str, Any] = {
        "name": rel.strip("/").replace("/", "-"),
        "scripts": {"start": "next start", "dev": "next dev"},
        "dependencies": {"next": "14.2.0", "react": "18.3.0"},
    }
    (target / "package.json").write_text(json.dumps(pkg), encoding="utf-8")


def test_compose_node_app_with_postgres_translates_to_supervisor_stack(tmp_path: Path) -> None:
    (tmp_path / "web").mkdir()
    (tmp_path / "web" / "package.json").write_text(
        '{"scripts": {"start": "next start", "dev": "next dev"}, "dependencies": {"next": "14.2.0"}}',
        encoding="utf-8",
    )
    (tmp_path / "docker-compose.yml").write_text(
        "services:\n"
        "  web:\n"
        "    build: ./web\n"
        "    ports:\n"
        "      - \"3000:3000\"\n"
        "  db:\n"
        "    image: postgres:16\n",
        encoding="utf-8",
    )

    stack = detect_stack(tmp_path)

    assert stack.source == "compose"
    assert stack.mode == "polyglot_supervisor"
    assert len(stack.services) == 1
    svc = stack.services[0]
    assert svc.name == "web"
    assert svc.kind == "node_web"
    assert svc.port == 3000
    assert svc.cmd == "npm start"
    assert svc.is_primary_web is True
    assert svc.cwd == "/app/web"


def test_compose_node_monorepo_builds_named_services(tmp_path: Path) -> None:
    _write_node_app(tmp_path, "apps/web")
    _write_node_app(tmp_path, "apps/api")
    (tmp_path / "docker-compose.yml").write_text(
        "services:\n"
        "  frontend:\n"
        "    build: ./apps/web\n"
        "    ports:\n"
        "      - \"3000:3000\"\n"
        "  backend:\n"
        "    build: ./apps/api\n"
        "    ports:\n"
        "      - \"3001:3000\"\n",
        encoding="utf-8",
    )

    stack = detect_stack(tmp_path)

    assert stack.source == "compose"
    assert stack.mode == "polyglot_supervisor"
    assert len(stack.services) == 2
    by_name = {svc.name: svc for svc in stack.services}
    assert set(by_name) == {"frontend", "backend"}
    assert by_name["frontend"].cwd == "/app/apps/web"
    assert by_name["backend"].cwd == "/app/apps/api"
    assert by_name["frontend"].is_primary_web is True
    assert by_name["backend"].is_primary_web is False


def test_compose_command_environment_and_ports_are_translated(tmp_path: Path) -> None:
    (tmp_path / "web").mkdir()
    (tmp_path / "web" / "package.json").write_text(
        '{"scripts": {"start": "next start"}}',
        encoding="utf-8",
    )
    (tmp_path / "docker-compose.yml").write_text(
        "services:\n"
        "  web:\n"
        "    build: ./web\n"
        "    command: [\"npm\", \"start\"]\n"
        "    environment:\n"
        "      - PORT=4000\n"
        "    ports:\n"
        "      - \"8080:4000\"\n",
        encoding="utf-8",
    )

    stack = detect_stack(tmp_path)

    svc = stack.services[0]
    assert svc.cmd == "npm start"
    assert svc.env["PORT"] == "4000"
    assert svc.port == 4000


def test_compose_unsafe_feature_is_reported_and_skipped(tmp_path: Path) -> None:
    (tmp_path / "web").mkdir()
    (tmp_path / "web" / "package.json").write_text('{"scripts": {"start": "next start"}}', encoding="utf-8")
    (tmp_path / "docker-compose.yml").write_text(
        "services:\n"
        "  web:\n"
        "    build: ./web\n"
        "    privileged: true\n",
        encoding="utf-8",
    )

    stack = detect_stack(tmp_path)

    assert stack.source != "compose"
    assert compose_unsupported_reasons("web", {"build": {"context": "./web"}, "privileged": True})
    assert any("privileged" in reason for reason in compose_unsupported_reasons("web", {"privileged": True}))


def test_compose_dependency_on_app_service_is_unsupported(tmp_path: Path) -> None:
    services_map: dict[str, Any] = {
        "web": {
            "build": {"context": "./web"},
            "depends_on": ["api"],
        }
    }
    caps = _RepoCapabilities()
    caps.has_node = True
    services, reasons = compose_to_services(tmp_path, services_map=services_map, caps=caps)

    assert services == []
    assert any("depends_on" in reason for reason in reasons)


def test_compose_infra_only_file_falls_through_to_heuristic(tmp_path: Path) -> None:
    (tmp_path / "docker-compose.yml").write_text(
        "services:\n"
        "  db:\n"
        "    image: postgres:16\n",
        encoding="utf-8",
    )

    stack = detect_stack(tmp_path)

    assert stack.source != "compose"
    assert stack.has_compose_file is True
