from __future__ import annotations

from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator

from app.schemas import (
    SUPPORTED_APT_ALLOWLIST,
    BackingServiceConfig,
    BackingServiceKind,
    HealthcheckConfig,
    PreviewMode,
    ResourceProfile,
    validate_safe_relpath,
)


class BranchboxConfigError(ValueError):
    """Raised when .branchbox.yml violates strict schema rules."""


class BranchboxYmlBuild(BaseModel):
    model_config = ConfigDict(extra="forbid")

    dockerfile: str | None = Field(default=None, max_length=256)
    build_cmd: str | None = Field(default=None, max_length=1024)
    start_cmd: str | None = Field(default=None, max_length=1024)
    root_subdir: str | None = Field(default=None, max_length=256)
    apt_pkgs: list[str] = Field(default_factory=list, max_length=16)
    setup_cmd: str | None = Field(default=None, max_length=1024)

    @field_validator("dockerfile", "root_subdir")
    @classmethod
    def _validate_paths(cls, value: str | None, info: object) -> str | None:
        fname = getattr(info, "field_name", "path")
        return validate_safe_relpath(value, field_name=fname, allow_dot=(fname == "root_subdir"))

    @field_validator("apt_pkgs")
    @classmethod
    def _validate_apt(cls, values: list[str]) -> list[str]:
        cleaned: list[str] = []
        for pkg in values:
            p = pkg.strip().lower()
            if p not in SUPPORTED_APT_ALLOWLIST:
                raise ValueError(f"Package '{pkg}' is not in BranchBox apt_pkgs allowlist.")
            if p not in cleaned:
                cleaned.append(p)
        return cleaned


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
    healthcheck: HealthcheckConfig | None = None

    @field_validator("cwd")
    @classmethod
    def _validate_cwd(cls, value: str) -> str:
        raw = value.strip()
        if raw == "/app" or raw.startswith("/app/"):
            rel = raw.removeprefix("/app").lstrip("/")
            if rel:
                validate_safe_relpath(rel, field_name="service.cwd", allow_dot=True)
            return raw
        norm = validate_safe_relpath(raw, field_name="service.cwd", allow_dot=True)
        return "/app" if not norm or norm == "." else f"/app/{norm}"


class BranchboxYmlConfigV1(BaseModel):
    model_config = ConfigDict(extra="forbid")

    version: Literal[1] = 1
    services: list[BranchboxYmlService] = Field(..., min_length=1)
    resource_profile: ResourceProfile | None = None


class BranchboxYmlConfig(BaseModel):
    """Unified `.branchbox.yml` config supporting v1 and v2 schemas."""

    model_config = ConfigDict(extra="forbid")

    version: Literal[1, 2] = 2
    build: BranchboxYmlBuild | None = None
    services: list[BranchboxYmlService] = Field(default_factory=list)
    resource_profile: ResourceProfile | None = None
    preview_mode: PreviewMode | None = None
    backing_services: list[BackingServiceKind | BackingServiceConfig] = Field(default_factory=list, max_length=6)
    healthcheck: HealthcheckConfig | None = None
    migrate_cmd: str | None = Field(default=None, max_length=1024)
    seed_cmd: str | None = Field(default=None, max_length=1024)
    setup_cmd: str | None = Field(default=None, max_length=1024)
    apt_pkgs: list[str] = Field(default_factory=list, max_length=16)
    root_subdir: str | None = Field(default=None, max_length=256)
    build_cmd: str | None = Field(default=None, max_length=1024)
    start_cmd: str | None = Field(default=None, max_length=1024)
    port: int | None = Field(default=None, ge=1, le=65535)
    startup_timeout_seconds: int | None = Field(default=None, ge=10, le=600)
    loopback_forwarder: bool = True
    env: dict[str, str] = Field(default_factory=dict)

    @field_validator("root_subdir")
    @classmethod
    def _validate_root_subdir(cls, value: str | None) -> str | None:
        return validate_safe_relpath(value, field_name="root_subdir", allow_dot=True)

    @field_validator("apt_pkgs")
    @classmethod
    def _validate_apt(cls, values: list[str]) -> list[str]:
        cleaned: list[str] = []
        for pkg in values:
            p = pkg.strip().lower()
            if p not in SUPPORTED_APT_ALLOWLIST:
                raise ValueError(f"Package '{pkg}' is not in BranchBox apt_pkgs allowlist.")
            if p not in cleaned:
                cleaned.append(p)
        return cleaned

    @model_validator(mode="after")
    def _ensure_actionable_v2(self) -> BranchboxYmlConfig:
        if not self.services and not (self.build and (self.build.start_cmd or self.build.dockerfile or self.build.root_subdir)) and not (
            self.start_cmd or self.root_subdir or self.backing_services or self.preview_mode
        ):
            raise ValueError(".branchbox.yml version 2 must define 'services', 'build', 'start_cmd', 'root_subdir', 'backing_services', or 'preview_mode'.")
        return self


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
        raise BranchboxConfigError(f"{yml_path.name} must be a YAML mapping.")

    try:
        version = raw.get("version")
        if version == 2:
            return BranchboxYmlConfig.model_validate(raw)
        v1 = BranchboxYmlConfigV1.model_validate(raw)
        return BranchboxYmlConfig(
            version=1,
            services=v1.services,
            resource_profile=v1.resource_profile,
        )
    except ValidationError as exc:
        problems: list[str] = []
        for err in exc.errors():
            loc = ".".join(str(p) for p in err.get("loc", ()))
            msg = err.get("msg", "invalid value")
            problems.append(f"{loc}: {msg}" if loc else msg)
        raise BranchboxConfigError(
            f"Unsupported or invalid configuration in {yml_path.name}: {'; '.join(problems)}"
        ) from exc
