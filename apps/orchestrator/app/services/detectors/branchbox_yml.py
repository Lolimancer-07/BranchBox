from __future__ import annotations

from pathlib import Path

import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from app.schemas import ResourceProfile


class BranchboxConfigError(ValueError):
    """Raised when .branchbox.yml violates strict schema rules."""


class BranchboxYmlService(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(..., min_length=1, max_length=64)
    cmd: str = Field(..., min_length=1)
    cwd: str = "/app"
    build_cmd: str | None = None
    port: int | None = Field(default=None, ge=1, le=65535)
    secondary_ports: list[int] = Field(default_factory=list)
    priority: int = Field(default=30, ge=1, le=999)
    is_primary_web: bool = False
    requires_broker: bool = False
    resource_profile: ResourceProfile | None = None
    env: dict[str, str] = Field(default_factory=dict)


class BranchboxYmlConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")

    services: list[BranchboxYmlService] = Field(..., min_length=1)
    resource_profile: ResourceProfile | None = None


def load_branchbox_yml_config(yml_path: Path) -> BranchboxYmlConfig:
    try:
        raw_text = yml_path.read_text(encoding="utf-8", errors="ignore")
    except OSError as exc:
        raise BranchboxConfigError(f"Unable to read {yml_path.name}: {exc}") from exc

    try:
        raw = yaml.safe_load(raw_text)
    except yaml.YAMLError as exc:
        raise BranchboxConfigError(f"Invalid YAML in {yml_path.name}: {exc}") from exc

    if not isinstance(raw, dict):
        raise BranchboxConfigError(f"{yml_path.name} must be a YAML mapping containing 'services'.")

    try:
        return BranchboxYmlConfig.model_validate(raw)
    except ValidationError as exc:
        problems: list[str] = []
        for err in exc.errors():
            loc = ".".join(str(p) for p in err.get("loc", ()))
            msg = err.get("msg", "invalid value")
            problems.append(f"{loc}: {msg}" if loc else msg)
        raise BranchboxConfigError(
            f"Unsupported or invalid configuration in {yml_path.name}: {'; '.join(problems)}"
        ) from exc
