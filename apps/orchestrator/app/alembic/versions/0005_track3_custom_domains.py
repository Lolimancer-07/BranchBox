"""Add custom_domains table for Track 3 Phase 2.

Revision ID: 0005_track3_custom_domains
Revises: 0004_track3_deployments
Create Date: 2026-12-09 22:15:00.000000+00:00
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0005_track3_custom_domains"
down_revision = "0004_track3_deployments"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "custom_domains",
        sa.Column("id", sa.String(length=64), primary_key=True),
        sa.Column(
            "project_id",
            sa.String(length=64),
            sa.ForeignKey("projects.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("domain", sa.String(length=255), nullable=False),
        sa.Column("verification_token", sa.String(length=128), nullable=False),
        sa.Column(
            "verified",
            sa.Boolean(),
            nullable=False,
            server_default=sa.false(),
        ),
        sa.Column("verified_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_checked_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_error", sa.Text(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("domain", name="uq_custom_domains_domain"),
    )
    op.create_index("ix_custom_domains_project_id", "custom_domains", ["project_id"])
    op.create_index(
        "idx_custom_domains_project_created",
        "custom_domains",
        ["project_id", "created_at"],
    )


def downgrade() -> None:
    op.drop_index("idx_custom_domains_project_created", table_name="custom_domains")
    op.drop_index("ix_custom_domains_project_id", table_name="custom_domains")
    op.drop_table("custom_domains")
