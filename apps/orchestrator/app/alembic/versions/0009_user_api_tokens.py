"""Add user_api_tokens table for PAT authentication.

Revision ID: 0009_user_api_tokens
Revises: 0008_sprint3_tenants_migrations_multiservice
Create Date: 2026-12-13 00:00:00.000000
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0009_user_api_tokens"
down_revision = "0008_sprint3_tenants_migrations_multiservice"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "user_api_tokens",
        sa.Column("id", sa.String(64), primary_key=True, nullable=False),
        sa.Column("user_id", sa.String(64), nullable=False),
        sa.Column("name", sa.String(128), nullable=False),
        sa.Column("token_hash", sa.String(64), nullable=False),
        sa.Column("prefix", sa.String(8), nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, default=sa.text("CURRENT_TIMESTAMP")),
        sa.Column("last_used_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("is_revoked", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.ForeignKeyConstraint(["user_id"], ["users.id"], ondelete="CASCADE"),
    )
    op.create_index(
        op.f("ix_user_api_tokens_user_id"), "user_api_tokens", ["user_id"], unique=False
    )
    op.create_index(
        op.f("ix_user_api_tokens_prefix"), "user_api_tokens", ["prefix"], unique=False
    )
    op.create_index(
        op.f("ix_user_api_tokens_token_hash"), "user_api_tokens", ["token_hash"], unique=True
    )


def downgrade() -> None:
    op.drop_index(op.f("ix_user_api_tokens_token_hash"), table_name="user_api_tokens")
    op.drop_index(op.f("ix_user_api_tokens_prefix"), table_name="user_api_tokens")
    op.drop_index(op.f("ix_user_api_tokens_user_id"), table_name="user_api_tokens")
    op.drop_table("user_api_tokens")
