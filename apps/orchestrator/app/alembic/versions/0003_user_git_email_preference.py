"""Add verified public email and opt-in Git author preference to users table.

Revision ID: 0003_user_git_email_preference
Revises: 0002_project_runtime_fields
Create Date: 2026-12-09 17:15:00.000000+00:00
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0003_user_git_email_preference"
down_revision = "0002_project_runtime_fields"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table("users") as batch_op:
        batch_op.add_column(sa.Column("public_email", sa.String(length=320), nullable=True))
        batch_op.add_column(
            sa.Column(
                "prefer_public_git_email",
                sa.Boolean(),
                nullable=False,
                server_default=sa.false(),
            )
        )


def downgrade() -> None:
    with op.batch_alter_table("users") as batch_op:
        batch_op.drop_column("prefer_public_git_email")
        batch_op.drop_column("public_email")
