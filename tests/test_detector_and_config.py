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
