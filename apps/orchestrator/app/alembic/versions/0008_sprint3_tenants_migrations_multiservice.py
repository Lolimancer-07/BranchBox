"""Add Sprint 3 managed tenant Postgres/Redis flags, release_command, and multi-service project_services.

Revision ID: 0008_sprint3_tenants_migrations_multiservice
Revises: 0007_sprint2_static_workers_preflight
Create Date: 2026-12-12 22:00:00.000000
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0008_sprint3_tenants_migrations_multiservice"
down_revision = "0007_sprint2_static_workers_preflight"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table("projects") as batch_op:
        batch_op.add_column(
            sa.Column("managed_pg_enabled", sa.Boolean(), nullable=False, server_default=sa.text("false"))
        )
        batch_op.add_column(sa.Column("managed_pg_role", sa.String(length=64), nullable=True))
        batch_op.add_column(sa.Column("managed_pg_db", sa.String(length=64), nullable=True))
        batch_op.add_column(
            sa.Column("managed_redis_enabled", sa.Boolean(), nullable=False, server_default=sa.text("false"))
        )
        batch_op.add_column(sa.Column("managed_redis_user", sa.String(length=64), nullable=True))

    with op.batch_alter_table("deployments") as batch_op:
        batch_op.add_column(sa.Column("release_command", sa.Text(), nullable=True))

    with op.batch_alter_table("deployment_releases") as batch_op:
        batch_op.add_column(sa.Column("service_states_json", sa.Text(), nullable=True))

    op.create_table(
        "project_services",
        sa.Column("id", sa.String(length=64), primary_key=True),
        sa.Column(
            "project_id",
            sa.String(length=64),
            sa.ForeignKey("projects.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("name", sa.String(length=64), nullable=False),
        sa.Column("root_dir", sa.String(length=255), nullable=False, server_default="."),
        sa.Column("service_type", sa.String(length=16), nullable=False, server_default="web"),
        sa.Column("route_prefix", sa.String(length=128), nullable=True),
        sa.Column("framework_preset", sa.String(length=64), nullable=True),
        sa.Column("install_cmd", sa.Text(), nullable=True),
        sa.Column("build_cmd", sa.Text(), nullable=True),
        sa.Column("start_cmd", sa.Text(), nullable=True),
        sa.Column("output_dir", sa.String(length=255), nullable=True),
        sa.Column("release_command", sa.Text(), nullable=True),
        sa.Column("detected_port", sa.Integer(), nullable=True),
        sa.Column("sort_order", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.CheckConstraint("service_type IN ('web', 'static', 'worker')", name="ck_project_services_type"),
        sa.UniqueConstraint("project_id", "name", name="uq_project_services_project_name"),
    )
    op.create_index("ix_project_services_project_id", "project_services", ["project_id"])
    op.create_index("idx_project_services_project_order", "project_services", ["project_id", "sort_order"])


def downgrade() -> None:
    op.drop_index("idx_project_services_project_order", table_name="project_services")
    op.drop_index("ix_project_services_project_id", table_name="project_services")
    op.drop_table("project_services")

    with op.batch_alter_table("deployment_releases") as batch_op:
        batch_op.drop_column("service_states_json")

    with op.batch_alter_table("deployments") as batch_op:
        batch_op.drop_column("release_command")

    with op.batch_alter_table("projects") as batch_op:
        batch_op.drop_column("managed_redis_user")
        batch_op.drop_column("managed_redis_enabled")
        batch_op.drop_column("managed_pg_db")
        batch_op.drop_column("managed_pg_role")
        batch_op.drop_column("managed_pg_enabled")
