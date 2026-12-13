"""Add deployment build config, release streaming logs, and auto-deploy columns.

Revision ID: 0006_vercel_deploy_pipeline
Revises: 0005_track3_custom_domains
Create Date: 2026-12-12 20:30:00.000000
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0006_vercel_deploy_pipeline"
down_revision = "0005_track3_custom_domains"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("deployment_releases", sa.Column("stack_json", sa.Text(), nullable=True))
    op.add_column(
        "deployments",
        sa.Column("auto_deploy", sa.Boolean(), nullable=False, server_default=sa.false()),
    )
    op.add_column(
        "deployments",
        sa.Column("branch", sa.String(length=255), nullable=True),
    )
    op.add_column(
        "deployments",
        sa.Column("root_dir", sa.String(length=255), nullable=False, server_default="."),
    )
    op.add_column(
        "deployments",
        sa.Column("framework_preset", sa.String(length=64), nullable=True),
    )
    op.add_column(
        "deployments",
        sa.Column("install_cmd", sa.Text(), nullable=True),
    )
    op.add_column(
        "deployments",
        sa.Column("build_cmd", sa.Text(), nullable=True),
    )
    op.add_column(
        "deployments",
        sa.Column("start_cmd", sa.Text(), nullable=True),
    )
    op.add_column(
        "deployments",
        sa.Column("output_dir", sa.String(length=255), nullable=True),
    )

    op.add_column(
        "deployment_releases",
        sa.Column("branch", sa.String(length=255), nullable=True),
    )
    op.add_column(
        "deployment_releases",
        sa.Column("commit_message", sa.Text(), nullable=True),
    )
    op.add_column(
        "deployment_releases",
        sa.Column("trigger_type", sa.String(length=32), nullable=False, server_default="manual"),
    )
    op.add_column(
        "deployment_releases",
        sa.Column("build_stage", sa.String(length=32), nullable=False, server_default="queued"),
    )
    op.add_column(
        "deployment_releases",
        sa.Column("logs_text", sa.Text(), nullable=True),
    )


def downgrade() -> None:
    op.drop_column("deployment_releases", "stack_json")
    op.drop_column("deployment_releases", "logs_text")
    op.drop_column("deployment_releases", "build_stage")
    op.drop_column("deployment_releases", "trigger_type")
    op.drop_column("deployment_releases", "commit_message")
    op.drop_column("deployment_releases", "branch")

    op.drop_column("deployments", "output_dir")
    op.drop_column("deployments", "start_cmd")
    op.drop_column("deployments", "build_cmd")
    op.drop_column("deployments", "install_cmd")
    op.drop_column("deployments", "framework_preset")
    op.drop_column("deployments", "root_dir")
    op.drop_column("deployments", "branch")
    op.drop_column("deployments", "auto_deploy")
