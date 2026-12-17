from __future__ import annotations

from datetime import UTC, datetime

from sqlalchemy import (
    BigInteger,
    Boolean,
    CheckConstraint,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    false,
    true,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship


def utcnow() -> datetime:
    return datetime.now(UTC)


def ensure_utc(dt: datetime | None) -> datetime | None:
    if dt is None:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


class Base(DeclarativeBase):
    pass


class User(Base):
    __tablename__ = "users"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    github_id: Mapped[int] = mapped_column(BigInteger, unique=True, nullable=False, index=True)
    username: Mapped[str] = mapped_column(String(128), nullable=False)
    email: Mapped[str | None] = mapped_column(String(320), nullable=True)
    public_email: Mapped[str | None] = mapped_column(String(320), nullable=True)
    prefer_public_git_email: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        default=False,
        server_default=false(),
    )
    display_name: Mapped[str | None] = mapped_column(String(255), nullable=True)
    avatar_url: Mapped[str | None] = mapped_column(String(1024), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utcnow)

    oauth_tokens: Mapped[list[OAuthToken]] = relationship(
        back_populates="user",
        cascade="all, delete-orphan",
        passive_deletes=True,
    )
    projects: Mapped[list[Project]] = relationship(
        back_populates="user",
        cascade="all, delete-orphan",
        passive_deletes=True,
    )
    api_tokens: Mapped[list[UserApiToken]] = relationship(
        back_populates="user",
        cascade="all, delete-orphan",
        passive_deletes=True,
    )


class OAuthToken(Base):
    __tablename__ = "oauth_tokens"

    user_id: Mapped[str] = mapped_column(
        String(64),
        ForeignKey("users.id", ondelete="CASCADE"),
        primary_key=True,
    )
    provider: Mapped[str] = mapped_column(String(32), primary_key=True, default="github")
    access_token_enc: Mapped[str] = mapped_column(Text, nullable=False)
    refresh_token_enc: Mapped[str | None] = mapped_column(Text, nullable=True)
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    refresh_expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utcnow)

    user: Mapped[User] = relationship(back_populates="oauth_tokens")


class Project(Base):
    __tablename__ = "projects"
    __table_args__ = (
        CheckConstraint("source_type IN ('git', 'upload')", name="ck_projects_source_type"),
        CheckConstraint(
            "workspace_status IN ('stopped', 'starting', 'running', 'sleeping', 'error')",
            name="ck_projects_workspace_status",
        ),
        Index("idx_projects_user_last_active", "user_id", "last_active_at"),
    )

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    user_id: Mapped[str] = mapped_column(
        String(64),
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    name: Mapped[str] = mapped_column(String(255), nullable=False)
    slug: Mapped[str] = mapped_column(String(128), unique=True, nullable=False)
    source_type: Mapped[str] = mapped_column(String(16), nullable=False, default="git")
    repo_url: Mapped[str | None] = mapped_column(Text, nullable=True)
    default_branch: Mapped[str] = mapped_column(String(255), nullable=False, default="main")
    workspace_volume_name: Mapped[str] = mapped_column(String(128), nullable=False)
    workspace_status: Mapped[str] = mapped_column(String(32), nullable=False, default="stopped")
    active_session_id: Mapped[str | None] = mapped_column(String(64), nullable=True, index=True)
    preview_url: Mapped[str | None] = mapped_column(Text, nullable=True)
    runtime_image: Mapped[str | None] = mapped_column(String(255), nullable=True)
    workspace_disk_mb: Mapped[float | None] = mapped_column(Float, nullable=True)
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    last_active_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utcnow)
    settings_json: Mapped[str] = mapped_column(Text, nullable=False, default="{}")
    managed_pg_enabled: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        default=False,
        server_default=false(),
    )
    managed_pg_role: Mapped[str | None] = mapped_column(String(64), nullable=True)
    managed_pg_db: Mapped[str | None] = mapped_column(String(64), nullable=True)
    managed_redis_enabled: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        default=False,
        server_default=false(),
    )
    managed_redis_user: Mapped[str | None] = mapped_column(String(64), nullable=True)
    deploy_mode: Mapped[str] = mapped_column(
        String(16),
        nullable=False,
        default="manual",
        server_default="manual",
    )
    auto_deploy_on_push: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        default=False,
        server_default=false(),
    )
    runtime: Mapped[str] = mapped_column(
        String(24),
        nullable=False,
        default="node20",
        server_default="node20",
    )
    root_directory: Mapped[str] = mapped_column(
        String(255),
        nullable=False,
        default=".",
        server_default=".",
    )
    install_command: Mapped[str | None] = mapped_column(Text, nullable=True)
    build_command: Mapped[str | None] = mapped_column(Text, nullable=True)
    start_command: Mapped[str | None] = mapped_column(Text, nullable=True)
    output_directory: Mapped[str | None] = mapped_column(String(255), nullable=True)
    dockerfile_path: Mapped[str | None] = mapped_column(
        String(255),
        nullable=True,
        default="Dockerfile",
        server_default="Dockerfile",
    )
    app_port: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        default=3000,
        server_default="3000",
    )
    healthcheck_path: Mapped[str] = mapped_column(
        String(255),
        nullable=False,
        default="/",
        server_default="/",
    )
    source_mode: Mapped[str] = mapped_column(
        String(16),
        nullable=False,
        default="git",
        server_default="git",
    )
    hosting_mode: Mapped[str] = mapped_column(
        String(24),
        nullable=False,
        default="scale_to_zero",
        server_default="scale_to_zero",
    )
    idle_sleep_minutes: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        default=15,
        server_default="15",
    )
    latest_commit_sha: Mapped[str | None] = mapped_column(String(64), nullable=True)
    latest_commit_message: Mapped[str | None] = mapped_column(String(500), nullable=True)
    latest_commit_branch: Mapped[str | None] = mapped_column(String(255), nullable=True)
    latest_commit_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    source_mode: Mapped[str] = mapped_column(
        String(16),
        nullable=False,
        default="git",
        server_default="git",
    )
    hosting_mode: Mapped[str] = mapped_column(
        String(24),
        nullable=False,
        default="scale_to_zero",
        server_default="scale_to_zero",
    )
    idle_sleep_minutes: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        default=15,
        server_default="15",
    )

    @property
    def latest_remote_sha(self) -> str | None:
        return self.latest_commit_sha

    @latest_remote_sha.setter
    def latest_remote_sha(self, value: str | None) -> None:
        self.latest_commit_sha = value

    @property
    def latest_remote_commit_msg(self) -> str | None:
        return self.latest_commit_message

    @latest_remote_commit_msg.setter
    def latest_remote_commit_msg(self, value: str | None) -> None:
        self.latest_commit_message = value
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utcnow)

    user: Mapped[User] = relationship(back_populates="projects")
    secrets: Mapped[list[ProjectSecret]] = relationship(
        back_populates="project",
        cascade="all, delete-orphan",
        passive_deletes=True,
    )
    services: Mapped[list[ProjectService]] = relationship(
        back_populates="project",
        cascade="all, delete-orphan",
        passive_deletes=True,
        order_by="ProjectService.sort_order.asc()",
    )
    deployments: Mapped[list[Deployment]] = relationship(
        back_populates="project",
        cascade="all, delete-orphan",
        passive_deletes=True,
    )
    custom_domains: Mapped[list[CustomDomain]] = relationship(
        back_populates="project",
        cascade="all, delete-orphan",
        passive_deletes=True,
    )


class ProjectService(Base):
    __tablename__ = "project_services"
    __table_args__ = (
        CheckConstraint(
            "service_type IN ('web', 'static', 'worker')",
            name="ck_project_services_type",
        ),
        UniqueConstraint("project_id", "name", name="uq_project_services_project_name"),
        Index("idx_project_services_project_order", "project_id", "sort_order"),
    )

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    project_id: Mapped[str] = mapped_column(
        String(64),
        ForeignKey("projects.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    name: Mapped[str] = mapped_column(String(64), nullable=False)
    root_dir: Mapped[str] = mapped_column(
        String(255),
        nullable=False,
        default=".",
        server_default=".",
    )
    service_type: Mapped[str] = mapped_column(
        String(16),
        nullable=False,
        default="web",
        server_default="web",
    )
    route_prefix: Mapped[str | None] = mapped_column(String(128), nullable=True)
    framework_preset: Mapped[str | None] = mapped_column(String(64), nullable=True)
    install_cmd: Mapped[str | None] = mapped_column(Text, nullable=True)
    build_cmd: Mapped[str | None] = mapped_column(Text, nullable=True)
    start_cmd: Mapped[str | None] = mapped_column(Text, nullable=True)
    output_dir: Mapped[str | None] = mapped_column(String(255), nullable=True)
    release_command: Mapped[str | None] = mapped_column(Text, nullable=True)
    detected_port: Mapped[int | None] = mapped_column(Integer, nullable=True)
    sort_order: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utcnow)

    project: Mapped[Project] = relationship(back_populates="services")


class ProjectSecret(Base):
    __tablename__ = "project_secrets"
    __table_args__ = (
        UniqueConstraint("project_id", "key", name="uq_project_secrets_project_key"),
    )

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    project_id: Mapped[str] = mapped_column(
        String(64),
        ForeignKey("projects.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    key: Mapped[str] = mapped_column(String(255), nullable=False)
    value_enc: Mapped[str] = mapped_column(Text, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utcnow)

    project: Mapped[Project] = relationship(back_populates="secrets")


class Deployment(Base):
    __tablename__ = "deployments"
    __table_args__ = (
        CheckConstraint(
            "status IN ('pending', 'building', 'starting', 'live', 'sleeping', 'stopped', 'failed')",
            name="ck_deployments_status",
        ),
        CheckConstraint(
            "service_type IN ('web', 'static', 'worker')",
            name="ck_deployments_service_type",
        ),
        UniqueConstraint("project_id", name="uq_deployments_project_id"),
        UniqueConstraint("subdomain", name="uq_deployments_subdomain"),
        Index("idx_deployments_project_created", "project_id", "created_at"),
    )

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    project_id: Mapped[str] = mapped_column(
        String(64),
        ForeignKey("projects.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    subdomain: Mapped[str] = mapped_column(String(128), nullable=False)
    service_type: Mapped[str] = mapped_column(
        String(16),
        nullable=False,
        default="web",
        server_default="web",
    )
    image_ref: Mapped[str] = mapped_column(Text, nullable=False, default="")
    domain: Mapped[str | None] = mapped_column(String(255), nullable=True)
    status: Mapped[str] = mapped_column(String(32), nullable=False, default="pending")
    active_release_id: Mapped[str | None] = mapped_column(String(64), nullable=True, index=True)
    scale_to_zero: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        default=True,
        server_default=true(),
    )
    idle_timeout_seconds: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        default=900,
        server_default="900",
    )
    memory_limit_mb: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        default=512,
        server_default="512",
    )
    cpu_limit: Mapped[float] = mapped_column(
        Float,
        nullable=False,
        default=1.0,
        server_default="1.0",
    )
    data_volume_name: Mapped[str | None] = mapped_column(String(128), nullable=True)
    detected_port: Mapped[int | None] = mapped_column(Integer, nullable=True)
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    auto_deploy: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        default=False,
        server_default=false(),
    )
    branch: Mapped[str | None] = mapped_column(String(255), nullable=True)
    root_dir: Mapped[str] = mapped_column(
        String(255),
        nullable=False,
        default=".",
        server_default=".",
    )
    framework_preset: Mapped[str | None] = mapped_column(String(64), nullable=True)
    install_cmd: Mapped[str | None] = mapped_column(Text, nullable=True)
    build_cmd: Mapped[str | None] = mapped_column(Text, nullable=True)
    start_cmd: Mapped[str | None] = mapped_column(Text, nullable=True)
    output_dir: Mapped[str | None] = mapped_column(String(255), nullable=True)
    release_command: Mapped[str | None] = mapped_column(Text, nullable=True)
    deploy_mode: Mapped[str] = mapped_column(
        String(16),
        nullable=False,
        default="manual",
        server_default="manual",
    )
    runtime: Mapped[str] = mapped_column(
        String(24),
        nullable=False,
        default="node20",
        server_default="node20",
    )
    dockerfile_path: Mapped[str | None] = mapped_column(
        String(255),
        nullable=True,
        default="Dockerfile",
        server_default="Dockerfile",
    )
    app_port: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        default=3000,
        server_default="3000",
    )
    healthcheck_path: Mapped[str] = mapped_column(
        String(255),
        nullable=False,
        default="/",
        server_default="/",
    )
    source_mode: Mapped[str] = mapped_column(
        String(16),
        nullable=False,
        default="git",
        server_default="git",
    )
    hosting_mode: Mapped[str] = mapped_column(
        String(24),
        nullable=False,
        default="scale_to_zero",
        server_default="scale_to_zero",
    )
    idle_sleep_minutes: Mapped[int] = mapped_column(
        Integer,
        nullable=False,
        default=15,
        server_default="15",
    )
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utcnow)

    project: Mapped[Project] = relationship(back_populates="deployments")
    releases: Mapped[list[DeploymentRelease]] = relationship(
        back_populates="deployment",
        cascade="all, delete-orphan",
        passive_deletes=True,
        order_by="DeploymentRelease.version.desc()",
    )


class DeploymentRelease(Base):
    __tablename__ = "deployment_releases"
    __table_args__ = (
        CheckConstraint(
            "status IN ('building', 'starting', 'live', 'superseded', 'stopped', 'failed')",
            name="ck_deployment_releases_status",
        ),
        UniqueConstraint("deployment_id", "version", name="uq_deployment_releases_dep_version"),
        Index("idx_deployment_releases_dep_ver", "deployment_id", "version"),
    )

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    deployment_id: Mapped[str] = mapped_column(
        String(64),
        ForeignKey("deployments.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    project_id: Mapped[str] = mapped_column(
        String(64),
        ForeignKey("projects.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    version: Mapped[int] = mapped_column(Integer, nullable=False)
    commit_sha: Mapped[str | None] = mapped_column(String(64), nullable=True)
    image_ref: Mapped[str] = mapped_column(Text, nullable=False)
    static_path: Mapped[str | None] = mapped_column(Text, nullable=True)
    status: Mapped[str] = mapped_column(String(32), nullable=False, default="building")
    container_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    container_name: Mapped[str | None] = mapped_column(String(128), nullable=True)
    tap_container_id: Mapped[str | None] = mapped_column(String(128), nullable=True)
    tap_container_name: Mapped[str | None] = mapped_column(String(128), nullable=True)
    network_name: Mapped[str | None] = mapped_column(String(128), nullable=True)
    port: Mapped[int | None] = mapped_column(Integer, nullable=True)
    build_duration_ms: Mapped[float | None] = mapped_column(Float, nullable=True)
    diagnostic_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    error: Mapped[str | None] = mapped_column(Text, nullable=True)
    branch: Mapped[str | None] = mapped_column(String(255), nullable=True)
    commit_message: Mapped[str | None] = mapped_column(Text, nullable=True)
    trigger_type: Mapped[str] = mapped_column(
        String(32),
        nullable=False,
        default="manual",
        server_default="manual",
    )
    build_stage: Mapped[str] = mapped_column(
        String(32),
        nullable=False,
        default="queued",
        server_default="queued",
    )
    logs_text: Mapped[str | None] = mapped_column(Text, nullable=True)
    stack_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    service_states_json: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utcnow)
    deployed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    deployment: Mapped[Deployment] = relationship(back_populates="releases")


class CustomDomain(Base):
    __tablename__ = "custom_domains"
    __table_args__ = (
        UniqueConstraint("domain", name="uq_custom_domains_domain"),
        Index("idx_custom_domains_project_created", "project_id", "created_at"),
    )

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    project_id: Mapped[str] = mapped_column(
        String(64),
        ForeignKey("projects.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    domain: Mapped[str] = mapped_column(String(255), nullable=False)
    verification_token: Mapped[str] = mapped_column(String(128), nullable=False)
    verified: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        default=False,
        server_default=false(),
    )
    verified_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_checked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utcnow)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utcnow)

    project: Mapped[Project] = relationship(back_populates="custom_domains")


class UserApiToken(Base):
    __tablename__ = "user_api_tokens"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    user_id: Mapped[str] = mapped_column(
        String(64),
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    name: Mapped[str] = mapped_column(String(128), nullable=False)
    token_hash: Mapped[str] = mapped_column(String(64), unique=True, nullable=False, index=True)
    prefix: Mapped[str] = mapped_column(String(8), nullable=False, index=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False, default=utcnow)
    last_used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    is_revoked: Mapped[bool] = mapped_column(
        Boolean,
        nullable=False,
        default=False,
        server_default=false(),
    )

    user: Mapped[User] = relationship(back_populates="api_tokens")
