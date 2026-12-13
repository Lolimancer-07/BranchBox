"""Add Sprint 2 service_type, static_path columns and constraints.

Revision ID: 0007_sprint2_static_workers_preflight
Revises: 0006_vercel_deploy_pipeline
Create Date: 2026-12-12 21:30:00.000000
"""
from __future__ import annotations

import sqlalchemy as sa
from alembic import op

revision = "0007_sprint2_static_workers_preflight"
down_revision = "0006_vercel_deploy_pipeline"
branch_labels = None
depends_on = None


def upgrade() -> None:
    with op.batch_alter_table("deployments") as batch_op:
        batch_op.add_column(
            sa.Column("service_type", sa.String(length=16), nullable=False, server_default="web")
        )
    with op.batch_alter_table("deployments") as batch_op:
        batch_op.create_check_constraint(
            "ck_deployments_service_type",
            "service_type IN ('web', 'static', 'worker')",
        )
    with op.batch_alter_table("deployment_releases") as batch_op:
        batch_op.add_column(sa.Column("static_path", sa.Text(), nullable=True))


def downgrade() -> None:
    with op.batch_alter_table("deployment_releases") as batch_op:
        batch_op.drop_column("static_path")
    with op.batch_alter_table("deployments") as batch_op:
        batch_op.drop_constraint("ck_deployments_service_type", type_="check")
        batch_op.drop_column("service_type")
