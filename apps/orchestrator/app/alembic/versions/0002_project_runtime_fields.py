"""Add runtime status columns to persistent projects table.

Revision ID: 0002_project_runtime_fields
Revises: 0001_initial_track2_schema
Create Date: 2026-12-09 09:30:00.000000+00:00
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0002_project_runtime_fields"
down_revision = "0001_initial_track2_schema"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table("projects") as batch_op:
        batch_op.add_column(sa.Column("active_session_id", sa.String(length=64), nullable=True))
        batch_op.add_column(sa.Column("preview_url", sa.Text(), nullable=True))
        batch_op.add_column(sa.Column("runtime_image", sa.String(length=255), nullable=True))
        batch_op.add_column(sa.Column("workspace_disk_mb", sa.Float(), nullable=True))
        batch_op.add_column(sa.Column("last_error", sa.Text(), nullable=True))
    op.create_index(op.f("ix_projects_active_session_id"), "projects", ["active_session_id"], unique=False)


def downgrade() -> None:
    op.drop_index(op.f("ix_projects_active_session_id"), table_name="projects")
    with op.batch_alter_table("projects") as batch_op:
        batch_op.drop_column("last_error")
        batch_op.drop_column("workspace_disk_mb")
        batch_op.drop_column("runtime_image")
        batch_op.drop_column("preview_url")
        batch_op.drop_column("active_session_id")
