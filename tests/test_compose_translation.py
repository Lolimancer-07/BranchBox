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


def test_compose_partial_dev_bind_falls_back_to_full_stack_and_clean_compose_attaches_vite(tmp_path: Path) -> None:
    (tmp_path / "backend").mkdir()
    (tmp_path / "backend" / "requirements.txt").write_text(
        "fastapi==0.115.0\ngeopandas==1.0.1\n",
        encoding="utf-8",
    )
    (tmp_path / "backend" / "main.py").write_text(
        "from fastapi import FastAPI\napp = FastAPI()\n",
        encoding="utf-8",
    )
    (tmp_path / "frontend").mkdir()
    (tmp_path / "frontend" / "package.json").write_text(
        '{"scripts": {"dev": "vite", "build": "vite build"}, "dependencies": {"react": "18.3.1", "vite": "5.4.8"}}',
        encoding="utf-8",
    )
    (tmp_path / "docker-compose.yml").write_text(
        "services:\n"
        "  db:\n"
        "    image: postgis/postgis:16-3.4\n"
        "  backend:\n"
        "    build:\n"
        "      context: ./backend\n"
        "    ports:\n"
        "      - \"8000:8000\"\n"
        "    volumes:\n"
        "      - ./backend:/app\n"
        "  webhook:\n"
        "    image: python:3.11-slim\n"
        "    ports:\n"
        "      - \"9000:9000\"\n",
        encoding="utf-8",
    )

    # Partial compose rejecting dev bind-mounted backend falls back cleanly to heuristic full-stack (frontend + backend)
    fallback = detect_stack(tmp_path)
    assert fallback.source == "heuristic"
    assert fallback.mode == "polyglot_supervisor"
    assert fallback.resource_profile == "polyglot_ml"
    assert fallback.has_ml is True
    assert fallback.primary_web_port == 3000
    assert fallback.secondary_http_port == 8000
    fb_by_name = {svc.name: svc for svc in fallback.services}
    assert fb_by_name["web"].is_primary_web is True
    assert fb_by_name["web"].cwd == "/app/frontend"
    assert fb_by_name["main"].port == 8000
    assert fb_by_name["main"].env["PORT"] == "8000"

    # Clean compose without host bind mounts runs compose services + attached Vite frontend + strips @db URL
    (tmp_path / "docker-compose.yml").write_text(
        "services:\n"
        "  db:\n"
        "    image: postgis/postgis:16-3.4\n"
        "  backend:\n"
        "    build:\n"
        "      context: ./backend\n"
        "    ports:\n"
        "      - \"8000:8000\"\n"
        "    environment:\n"
        "      DATABASE_URL: postgresql://user:pass@db:5432/app\n"
        "      CUSTOM_FLAG: enabled\n"
        "  webhook:\n"
        "    image: python:3.11-slim\n"
        "    ports:\n"
        "      - \"9000:9000\"\n",
        encoding="utf-8",
    )
    clean_stack = detect_stack(tmp_path)
    assert clean_stack.source == "compose"
    assert clean_stack.resource_profile == "polyglot_ml"
    assert clean_stack.primary_web_port == 3000
    assert clean_stack.secondary_http_port == 8000
    by_name = {svc.name: svc for svc in clean_stack.services}
    assert set(by_name) == {"backend", "webhook", "web"}
    assert by_name["web"].is_primary_web is True
    assert "DATABASE_URL" not in by_name["backend"].env
    assert by_name["backend"].env["CUSTOM_FLAG"] == "enabled"
    assert by_name["webhook"].is_primary_web is False


def test_compose_external_host_bind_mount_still_blocked(tmp_path: Path) -> None:
    reasons_abs = compose_unsupported_reasons("web", {"volumes": ["/etc:/app"]})
    reasons_rel = compose_unsupported_reasons("web", {"volumes": ["./data:/app"]})
    assert any("binds host path '/etc'" in r for r in reasons_abs)
    assert any("binds host path './data'" in r for r in reasons_rel)
