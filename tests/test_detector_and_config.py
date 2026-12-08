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
