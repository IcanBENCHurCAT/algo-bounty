"""add reputation_appeals table for GDPR Art. 22 appeals

Revision ID: add_reputation_appeals
Revises: add_steward_vc
Create Date: 2026-12-12 09:15:00.000000

Adds reputation_appeals table and indexes for Issue #350 Slice 1a.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "add_reputation_appeals"
down_revision: str | None = "add_steward_vc"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    if op.get_context().as_sql:
        existing_tables: set[str] = set()
    else:
        bind = op.get_bind()
        inspector = sa.inspect(bind)
        existing_tables = set(inspector.get_table_names())

    if "reputation_appeals" not in existing_tables:
        op.create_table(
            "reputation_appeals",
            sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
            sa.Column(
                "agent_address",
                sa.String(),
                sa.ForeignKey("agents.address", ondelete="CASCADE"),
                nullable=False,
            ),
            sa.Column(
                "bounty_id",
                sa.String(),
                sa.ForeignKey("bounties.bounty_id", ondelete="SET NULL"),
                nullable=True,
            ),
            sa.Column("contested_factor", sa.String(), nullable=True),
            sa.Column("reason", sa.Text(), nullable=False),
            sa.Column("evidence", sa.Text(), nullable=True),
            sa.Column("status", sa.String(), server_default="open", nullable=False),
            sa.Column("karma_adjustment", sa.Integer(), server_default="0", nullable=False),
            sa.Column("sla_due_at", sa.DateTime(), nullable=False),
            sa.Column(
                "created_at",
                sa.DateTime(),
                server_default=sa.func.now(),
                nullable=False,
            ),
            sa.Column("resolved_by", sa.String(), nullable=True),
            sa.Column("resolved_at", sa.DateTime(), nullable=True),
            sa.Column("resolution_note", sa.Text(), nullable=True),
        )
        op.create_index(
            "ix_reputation_appeals_id",
            "reputation_appeals",
            ["id"],
            unique=False,
        )
        op.create_index(
            "ix_reputation_appeals_agent_address",
            "reputation_appeals",
            ["agent_address"],
            unique=False,
        )
        op.create_index(
            "ix_reputation_appeals_status",
            "reputation_appeals",
            ["status"],
            unique=False,
        )


def downgrade() -> None:
    op.drop_index("ix_reputation_appeals_status", table_name="reputation_appeals")
    op.drop_index("ix_reputation_appeals_agent_address", table_name="reputation_appeals")
    op.drop_index("ix_reputation_appeals_id", table_name="reputation_appeals")
    op.drop_table("reputation_appeals")
