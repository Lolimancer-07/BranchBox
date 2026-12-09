"""Expand deployments table and add deployment_releases for Track 3 Phase 1.

Revision ID: 0004_track3_deployments
Revises: 0003_user_git_email_preference
Create Date: 2026-12-09 21:45:00.000000+00:00
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0004_track3_deployments"
down_revision = "0003_user_git_email_preference"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table("deployments") as batch_op:
        batch_op.add_column(sa.Column("subdomain", sa.String(length=128), nullable=False, server_default=""))
        batch_op.add_column(sa.Column("active_release_id", sa.String(length=64), nullable=True))
        batch_op.add_column(
            sa.Column(
                "scale_to_zero",
                sa.Boolean(),
                nullable=False,
                server_default=sa.true(),
            )
        )
        batch_op.add_column(
            sa.Column(
                "idle_timeout_seconds",
                sa.Integer(),
                nullable=False,
                server_default="900",
            )
        )
        batch_op.add_column(
            sa.Column(
                "memory_limit_mb",
                sa.Integer(),
                nullable=False,
                server_default="512",
            )
        )
        batch_op.add_column(
            sa.Column(
                "cpu_limit",
                sa.Float(),
                nullable=False,
                server_default="1.0",
            )
        )
        batch_op.add_column(sa.Column("data_volume_name", sa.String(length=128), nullable=True))
        batch_op.add_column(sa.Column("detected_port", sa.Integer(), nullable=True))
        batch_op.add_column(sa.Column("last_error", sa.Text(), nullable=True))
        batch_op.add_column(
            sa.Column(
                "updated_at",
                sa.DateTime(timezone=True),
                nullable=False,
                server_default=sa.text("CURRENT_TIMESTAMP"),
            )
        )

    op.execute(sa.text("UPDATE deployments SET subdomain = id WHERE subdomain IS NULL OR subdomain = ''"))

    with op.batch_alter_table("deployments") as batch_op:
        batch_op.create_check_constraint(
            "ck_deployments_status",
            "status IN ('pending', 'building', 'starting', 'live', 'sleeping', 'stopped', 'failed')",
        )
        batch_op.create_unique_constraint("uq_deployments_project_id", ["project_id"])
        batch_op.create_unique_constraint("uq_deployments_subdomain", ["subdomain"])
        batch_op.create_index(op.f("ix_deployments_active_release_id"), ["active_release_id"], unique=False)

    op.create_table(
        "deployment_releases",
        sa.Column("id", sa.String(length=64), nullable=False),
        sa.Column("deployment_id", sa.String(length=64), nullable=False),
        sa.Column("project_id", sa.String(length=64), nullable=False),
        sa.Column("version", sa.Integer(), nullable=False),
        sa.Column("commit_sha", sa.String(length=64), nullable=True),
        sa.Column("image_ref", sa.Text(), nullable=False),
        sa.Column("status", sa.String(length=32), nullable=False),
        sa.Column("container_id", sa.String(length=128), nullable=True),
        sa.Column("container_name", sa.String(length=128), nullable=True),
        sa.Column("tap_container_id", sa.String(length=128), nullable=True),
        sa.Column("tap_container_name", sa.String(length=128), nullable=True),
        sa.Column("network_name", sa.String(length=128), nullable=True),
        sa.Column("port", sa.Integer(), nullable=True),
        sa.Column("build_duration_ms", sa.Float(), nullable=True),
        sa.Column("diagnostic_json", sa.Text(), nullable=True),
        sa.Column("error", sa.Text(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("deployed_at", sa.DateTime(timezone=True), nullable=True),
        sa.CheckConstraint(
            "status IN ('building', 'starting', 'live', 'superseded', 'stopped', 'failed')",
            name="ck_deployment_releases_status",
        ),
        sa.ForeignKeyConstraint(["deployment_id"], ["deployments.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["project_id"], ["projects.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("deployment_id", "version", name="uq_deployment_releases_dep_version"),
    )
    op.create_index("idx_deployment_releases_dep_ver", "deployment_releases", ["deployment_id", "version"], unique=False)
    op.create_index(op.f("ix_deployment_releases_deployment_id"), "deployment_releases", ["deployment_id"], unique=False)
    op.create_index(op.f("ix_deployment_releases_project_id"), "deployment_releases", ["project_id"], unique=False)


def downgrade() -> None:
    op.drop_index(op.f("ix_deployment_releases_project_id"), table_name="deployment_releases")
    op.drop_index(op.f("ix_deployment_releases_deployment_id"), table_name="deployment_releases")
    op.drop_index("idx_deployment_releases_dep_ver", table_name="deployment_releases")
    op.drop_table("deployment_releases")

    with op.batch_alter_table("deployments") as batch_op:
        batch_op.drop_index(op.f("ix_deployments_active_release_id"))
        batch_op.drop_constraint("uq_deployments_subdomain", type_="unique")
        batch_op.drop_constraint("uq_deployments_project_id", type_="unique")
        batch_op.drop_constraint("ck_deployments_status", type_="check")
        batch_op.drop_column("updated_at")
        batch_op.drop_column("last_error")
        batch_op.drop_column("detected_port")
        batch_op.drop_column("data_volume_name")
        batch_op.drop_column("cpu_limit")
        batch_op.drop_column("memory_limit_mb")
        batch_op.drop_column("idle_timeout_seconds")
        batch_op.drop_column("scale_to_zero")
        batch_op.drop_column("active_release_id")
        batch_op.drop_column("subdomain")
