"""Add Manual Deploy Mode configuration columns to projects and deployments.

Revision ID: 0010_manual_deploy_mode
Revises: 0009_user_api_tokens
Create Date: 2026-12-16 22:00:00.000000
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0010_manual_deploy_mode"
down_revision = "0009_user_api_tokens"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table("projects") as batch_op:
        batch_op.add_column(
            sa.Column("deploy_mode", sa.String(length=16), nullable=False, server_default="manual")
        )
        batch_op.add_column(
            sa.Column("auto_deploy_on_push", sa.Boolean(), nullable=False, server_default=sa.text("false"))
        )
        batch_op.add_column(
            sa.Column("runtime", sa.String(length=24), nullable=False, server_default="node20")
        )
        batch_op.add_column(
            sa.Column("root_directory", sa.String(length=255), nullable=False, server_default=".")
        )
        batch_op.add_column(sa.Column("install_command", sa.Text(), nullable=True))
        batch_op.add_column(sa.Column("build_command", sa.Text(), nullable=True))
        batch_op.add_column(sa.Column("start_command", sa.Text(), nullable=True))
        batch_op.add_column(sa.Column("output_directory", sa.String(length=255), nullable=True))
        batch_op.add_column(
            sa.Column("dockerfile_path", sa.String(length=255), nullable=True, server_default="Dockerfile")
        )
        batch_op.add_column(
            sa.Column("app_port", sa.Integer(), nullable=False, server_default="3000")
        )
        batch_op.add_column(
            sa.Column("healthcheck_path", sa.String(length=255), nullable=False, server_default="/")
        )
        batch_op.add_column(sa.Column("latest_commit_sha", sa.String(length=64), nullable=True))
        batch_op.add_column(sa.Column("latest_commit_message", sa.String(length=500), nullable=True))
        batch_op.add_column(sa.Column("latest_commit_branch", sa.String(length=255), nullable=True))
        batch_op.add_column(sa.Column("latest_commit_at", sa.DateTime(timezone=True), nullable=True))
        batch_op.add_column(
            sa.Column("source_mode", sa.String(length=16), nullable=False, server_default="git")
        )
        batch_op.add_column(
            sa.Column("hosting_mode", sa.String(length=24), nullable=False, server_default="scale_to_zero")
        )
        batch_op.add_column(
            sa.Column("idle_sleep_minutes", sa.Integer(), nullable=False, server_default="15")
        )

    with op.batch_alter_table("deployments") as batch_op:
        batch_op.add_column(
            sa.Column("deploy_mode", sa.String(length=16), nullable=False, server_default="manual")
        )
        batch_op.add_column(
            sa.Column("runtime", sa.String(length=24), nullable=False, server_default="node20")
        )
        batch_op.add_column(
            sa.Column("dockerfile_path", sa.String(length=255), nullable=True, server_default="Dockerfile")
        )
        batch_op.add_column(
            sa.Column("app_port", sa.Integer(), nullable=False, server_default="3000")
        )
        batch_op.add_column(
            sa.Column("healthcheck_path", sa.String(length=255), nullable=False, server_default="/")
        )
        batch_op.add_column(
            sa.Column("source_mode", sa.String(length=16), nullable=False, server_default="git")
        )
        batch_op.add_column(
            sa.Column("hosting_mode", sa.String(length=24), nullable=False, server_default="scale_to_zero")
        )
        batch_op.add_column(
            sa.Column("idle_sleep_minutes", sa.Integer(), nullable=False, server_default="15")
        )


def downgrade() -> None:
    with op.batch_alter_table("deployments") as batch_op:
        batch_op.drop_column("idle_sleep_minutes")
        batch_op.drop_column("hosting_mode")
        batch_op.drop_column("source_mode")
        batch_op.drop_column("healthcheck_path")
        batch_op.drop_column("app_port")
        batch_op.drop_column("dockerfile_path")
        batch_op.drop_column("runtime")
        batch_op.drop_column("deploy_mode")

    with op.batch_alter_table("projects") as batch_op:
        batch_op.drop_column("idle_sleep_minutes")
        batch_op.drop_column("hosting_mode")
        batch_op.drop_column("source_mode")
        batch_op.drop_column("latest_commit_at")
        batch_op.drop_column("latest_commit_branch")
        batch_op.drop_column("latest_commit_message")
        batch_op.drop_column("latest_commit_sha")
        batch_op.drop_column("healthcheck_path")
        batch_op.drop_column("app_port")
        batch_op.drop_column("dockerfile_path")
        batch_op.drop_column("output_directory")
        batch_op.drop_column("start_command")
        batch_op.drop_column("build_command")
        batch_op.drop_column("install_command")
        batch_op.drop_column("root_directory")
        batch_op.drop_column("runtime")
        batch_op.drop_column("auto_deploy_on_push")
        batch_op.drop_column("deploy_mode")
