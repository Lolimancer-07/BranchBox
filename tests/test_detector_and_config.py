from __future__ import annotations

from pathlib import Path

import pytest
from app.config import validate_mem_limit_spec
from app.services.detector import BranchboxConfigError, detect_stack
from app.services.security_policy import (
    SecurityPolicyError,
    parse_mem_limit_bytes,
    validate_writable_relative_path,
)


@pytest.mark.parametrize("server", ["gunicorn", "uvicorn"])
def test_procfile_resolves_self_importing_python_wrapper(tmp_path: Path, server: str) -> None:
    (tmp_path / "Procfile").write_text(f"web: {server} --workers 2 app:app\n")
    (tmp_path / "requirements.txt").write_text(f"Flask\n{server}\n")
    (tmp_path / "app.py").write_text(
        "import sys\nimport os\nsys.path.insert(0, os.path.join(os.path.dirname(__file__), 'inventory_app'))\n"
        "from app import app\n"
    )
    (tmp_path / "inventory_app").mkdir()
    (tmp_path / "inventory_app/app.py").write_text("from flask import Flask\napp = Flask(__name__)\n")
    stack = detect_stack(tmp_path)
    assert stack.source == "procfile"
    assert stack.services[0].cmd == f"{server} --workers 2 inventory_app.app:app"


@pytest.mark.parametrize("wrapper", [
    "from app import app\n",
    "import sys\nimport os\nsys.path.insert(0, os.path.join(os.path.dirname(__file__), '../outside'))\nfrom app import app\n",
    "import sys\nimport os\nsys.path.insert(0, os.path.join(os.path.dirname(__file__), 'inventory_app'))\nfrom app import app\napp.config['DEBUG'] = True\n",
])
def test_python_wrapper_recovery_preserves_ambiguous_or_custom_entrypoints(tmp_path: Path, wrapper: str) -> None:
    from app.services.detector import _resolve_python_wrapper_target

    (tmp_path / "app.py").write_text(wrapper)
    (tmp_path / "inventory_app").mkdir()
    (tmp_path / "inventory_app/app.py").write_text("from flask import Flask\napp = Flask(__name__)\n")
    assert _resolve_python_wrapper_target("gunicorn app:app", tmp_path) == "gunicorn app:app"


def test_branchbox_yml_strict_schema_rejects_unknown_keys(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / ".branchbox.yml").write_text(
        "resource_profile: standard\nbacking_services:\n  - postgres\n",
        encoding="utf-8",
    )
    with pytest.raises(BranchboxConfigError, match="extra_forbidden|Extra inputs|unsupported"):
        detect_stack(repo)


def test_branchbox_yml_valid_configuration_loads_cleanly(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    (repo / ".branchbox.yml").write_text(
        "\n".join(
            [
                "resource_profile: polyglot_ml",
                "services:",
                "  - name: api",
                "    cmd: uvicorn app:app --host 0.0.0.0 --port 8000",
                "    port: 8000",
                "    priority: 30",
                "    is_primary_web: true",
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    stack = detect_stack(repo)
    assert stack.resource_profile == "polyglot_ml"
    assert stack.primary_web_port == 8000


def test_mem_limit_and_writable_path_validation() -> None:
    assert validate_mem_limit_spec("512m", field_name="SANDBOX_MEM_LIMIT") == "512m"
    assert parse_mem_limit_bytes("2g") == 2 * (1024**3)

    with pytest.raises(ValueError):
        validate_mem_limit_spec("8m", field_name="SANDBOX_MEM_LIMIT")
    with pytest.raises(SecurityPolicyError):
        parse_mem_limit_bytes("unlimited")

    assert validate_writable_relative_path("tmp/cache") == "tmp/cache"
    assert validate_writable_relative_path("../etc") is None
    assert validate_writable_relative_path("/var/run") is None


def test_detector_routes_standard_python_ml_polyglot_away_from_nixpacks(tmp_path: Path) -> None:
    from app.services.builder import can_use_fast_standard

    # 1. Single-service Node/Next.js defaults to standard (not nixpacks)
    node_repo = tmp_path / "node-app"
    node_repo.mkdir()
    (node_repo / "package.json").write_text(
        '{"name":"web","dependencies":{"next":"15.0.0","react":"19.0.0"},"scripts":{"dev":"next dev","build":"next build","start":"next start"}}',
        encoding="utf-8",
    )
    node_stack = detect_stack(node_repo)
    assert node_stack.mode == "standard"
    assert can_use_fast_standard(node_repo, node_stack) is True

    # 2. Single-service Python/ML (requirements.txt script/worker or FastAPI) stays off nixpacks
    py_worker_repo = tmp_path / "py-ml"
    py_worker_repo.mkdir()
    (py_worker_repo / "requirements.txt").write_text("numpy\npandas\ntensorflow-cpu\n", encoding="utf-8")
    (py_worker_repo / "serve.py").write_text("import numpy\nprint('ready')\n", encoding="utf-8")
    py_stack = detect_stack(py_worker_repo)
    assert py_stack.mode in {"standard", "recipe"}
    assert py_stack.mode != "nixpacks"

    # 3. Polyglot (C + Mosquitto + Python ML + Next.js) with Python-only root Dockerfile uses polyglot_supervisor
    poly_repo = tmp_path / "poly-uav"
    poly_repo.mkdir()
    (poly_repo / "Dockerfile").write_text("FROM python:3.12-slim\nCMD [\"python3\", \"backend/inference.py\"]\n", encoding="utf-8")
    (poly_repo / "requirements.txt").write_text("fastapi\nuvicorn\ntensorflow-cpu\npaho-mqtt\n", encoding="utf-8")
    (poly_repo / "backend").mkdir()
    (poly_repo / "backend" / "inference.py").write_text("print('infer')\n", encoding="utf-8")
    (poly_repo / "mosquitto.conf").write_text("listener 1883\n", encoding="utf-8")
    (poly_repo / "ecu.c").write_text("int main(void) { return 0; }\n", encoding="utf-8")
    (poly_repo / "frontend").mkdir()
    (poly_repo / "frontend" / "package.json").write_text(
        '{"name":"ui","packageManager":"pnpm@10.0.0","dependencies":{"next":"15.0.0","react":"19.0.0"},"scripts":{"dev":"next dev","build":"next build","start":"next start"}}',
        encoding="utf-8",
    )
    poly_stack = detect_stack(poly_repo)
    assert poly_stack.mode == "polyglot_supervisor"

    # Root Dockerfile does NOT block standard fallback when allow_native_dockerfile=False
    df_node_repo = tmp_path / "df-node"
    df_node_repo.mkdir()
    (df_node_repo / "Dockerfile").write_text("FROM node:22-slim\nCMD [\"node\", \"index.js\"]\n", encoding="utf-8")
    (df_node_repo / "package.json").write_text(
        '{"name":"api","dependencies":{"express":"4.21.0"},"scripts":{"start":"node index.js"}}',
        encoding="utf-8",
    )
    (df_node_repo / "index.js").write_text("console.log('ok')\n", encoding="utf-8")
    fb_node_stack = detect_stack(df_node_repo, allow_native_dockerfile=False)
    assert fb_node_stack.mode == "standard"
    assert can_use_fast_standard(df_node_repo, fb_node_stack) is True

    # 4. Explicit nixpacks.toml preserves nixpacks mode and skips fast_standard override
    nix_repo = tmp_path / "explicit-nix"
    nix_repo.mkdir()
    (nix_repo / "package.json").write_text('{"name":"nix-app","scripts":{"start":"node index.js"}}', encoding="utf-8")
    (nix_repo / "nixpacks.toml").write_text('[phases.setup]\nnixPkgs = ["nodejs_22"]\n', encoding="utf-8")
    nix_stack = detect_stack(nix_repo)
    assert nix_stack.mode == "nixpacks"
    assert can_use_fast_standard(nix_repo, nix_stack) is False


def test_build_egress_allowlist_entrypoints_and_builder_signatures(tmp_path: Path) -> None:
    import importlib.util
    import inspect
    import sys

    from app.services import builder as builder_mod

    # 1. Verify Mise & toolchain domains exist in apps/build-egress-proxy DEFAULT_ALLOWLIST
    proxy_path = Path(__file__).resolve().parents[1] / "apps" / "build-egress-proxy" / "proxy.py"
    spec = importlib.util.spec_from_file_location("bb_build_egress_proxy_test", proxy_path)
    assert spec and spec.loader
    proxy_mod = importlib.util.module_from_spec(spec)
    sys.modules["bb_build_egress_proxy_test"] = proxy_mod
    spec.loader.exec_module(proxy_mod)

    allowed = proxy_mod.parse_allowlist()
    for host in (
        "mise.jdx.dev",
        "mise-versions.jdx.dev",
        "github.com",
        "objects.githubusercontent.com",
        "registry.npmjs.org",
        "pypi.org",
        "files.pythonhosted.org",
        "ghcr.io",
    ):
        assert host in allowed

    # 2. Verify wsgi.py (gunicorn), asgi.py (uvicorn), and Next/Vite Node start commands bind 0.0.0.0 & ${PORT:-3000}
    wsgi_repo = tmp_path / "flask-wsgi"
    wsgi_repo.mkdir()
    (wsgi_repo / "requirements.txt").write_text("flask\ngunicorn\n", encoding="utf-8")
    (wsgi_repo / "wsgi.py").write_text("from app_pkg import create_app\napplication = create_app()\n", encoding="utf-8")
    wsgi_stack = detect_stack(wsgi_repo)
    assert "gunicorn" in wsgi_stack.services[0].cmd
    assert "0.0.0.0:${PORT:-" in wsgi_stack.services[0].cmd
    assert "wsgi:application" in wsgi_stack.services[0].cmd

    asgi_repo = tmp_path / "fastapi-asgi"
    asgi_repo.mkdir()
    (asgi_repo / "requirements.txt").write_text("fastapi\nuvicorn\n", encoding="utf-8")
    (asgi_repo / "asgi.py").write_text("from api import app\n", encoding="utf-8")
    asgi_stack = detect_stack(asgi_repo)
    assert "uvicorn asgi:app --host 0.0.0.0 --port ${PORT:-" in asgi_stack.services[0].cmd

    vite_repo = tmp_path / "vite-node"
    vite_repo.mkdir()
    (vite_repo / "package.json").write_text(
        '{"name":"vite-web","dependencies":{"vite":"6.0.0"},"scripts":{"build":"vite build"}}',
        encoding="utf-8",
    )
    vite_stack = detect_stack(vite_repo)
    assert "--host 0.0.0.0 --port ${PORT:-3000}" in vite_stack.services[0].cmd

    # 3. Verify uniform static_export_only / root_subdir signatures across builders
    for fn_name in (
        "prepare_fast_standard_artifacts",
        "build_fast_standard_image",
        "prepare_polyglot_artifacts",
        "build_polyglot_image",
        "build_recipe_image",
    ):
        sig = inspect.signature(getattr(builder_mod, fn_name))
        assert "static_export_only" in sig.parameters
    assert "root_subdir" in inspect.signature(builder_mod.build_with_railpack).parameters
