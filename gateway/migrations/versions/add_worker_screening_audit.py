"""add worker screening columns and immutable screening_audit_logs table

Revision ID: add_worker_screening_audit
Revises: add_sanctions_screening
Create Date: 2026-11-29 09:10:00.000000

Implements worker/claimant sanctions screening and immutable audit persistence (Legal #172):
- worker_screening_status, worker_screened_at, worker_screening_hash on bounties
- screening_audit_logs append-only table for creator, claimant, and payout checks
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "add_worker_screening_audit"
down_revision: Union[str, None] = "add_sanctions_screening"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.add_column(
        "bounties",
        sa.Column("worker_screening_status", sa.String(), server_default="pending", nullable=True),
    )
    op.add_column(
        "bounties",
        sa.Column("worker_screened_at", sa.DateTime(), nullable=True),
    )
    op.add_column(
        "bounties",
        sa.Column("worker_screening_hash", sa.String(), nullable=True),
    )

    op.create_table(
        "screening_audit_logs",
        sa.Column("id", sa.Integer(), primary_key=True, index=True, autoincrement=True),
        sa.Column("address", sa.String(), nullable=False),
        sa.Column("action", sa.String(), nullable=False),
        sa.Column("bounty_id", sa.String(), nullable=True),
        sa.Column("status", sa.String(), nullable=False),
        sa.Column("sanctions_match", sa.Boolean(), server_default="false", nullable=False),
        sa.Column("pep_match", sa.Boolean(), server_default="false", nullable=False),
        sa.Column("risk_score", sa.Float(), server_default="0.0", nullable=False),
        sa.Column("reason", sa.String(), nullable=True),
        sa.Column("screening_hash", sa.String(), nullable=False),
        sa.Column("screened_at", sa.DateTime(), server_default=sa.func.now(), nullable=False),
        sa.Column("created_at", sa.DateTime(), server_default=sa.func.now(), nullable=False),
        sa.Index("idx_screening_audit_address", "address"),
        sa.Index("idx_screening_audit_bounty_id", "bounty_id"),
        sa.Index("idx_screening_audit_screened_at", "screened_at"),
    )


def downgrade() -> None:
    op.drop_index("idx_screening_audit_screened_at", table_name="screening_audit_logs")
    op.drop_index("idx_screening_audit_bounty_id", table_name="screening_audit_logs")
    op.drop_index("idx_screening_audit_address", table_name="screening_audit_logs")
    op.drop_table("screening_audit_logs")
    op.drop_column("bounties", "worker_screening_hash")
    op.drop_column("bounties", "worker_screened_at")
    op.drop_column("bounties", "worker_screening_status")
