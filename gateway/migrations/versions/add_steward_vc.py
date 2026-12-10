"""add steward vc columns to agents table

Revision ID: add_steward_vc
Revises: reconcile_schema_parity
Create Date: 2026-12-08 16:00:00.000000

Adds KYA W3C Verifiable Credential steward binding columns and index to agents.
"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op

revision: str = "add_steward_vc"
down_revision: str | None = "reconcile_schema_parity"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def _existing_columns(inspector: sa.Inspector, table_name: str) -> set[str]:
    return {col["name"] for col in inspector.get_columns(table_name)}


def _existing_indexes(inspector: sa.Inspector, table_name: str) -> set[str]:
    return {idx["name"] for idx in inspector.get_indexes(table_name)}


def upgrade() -> None:
    if op.get_context().as_sql:
        existing_tables: set[str] = {"agents"}
        inspector = None
    else:
        bind = op.get_bind()
        inspector = sa.inspect(bind)
        existing_tables = set(inspector.get_table_names())

    if "agents" in existing_tables:
        agent_cols = _existing_columns(inspector, "agents") if inspector else set()
        agent_indexes = _existing_indexes(inspector, "agents") if inspector else set()

        new_cols = [
            ("steward_vc", sa.Column("steward_vc", sa.Text(), nullable=True)),
            (
                "steward_identity_hash",
                sa.Column("steward_identity_hash", sa.String(length=64), nullable=True),
            ),
            (
                "steward_vc_verified_at",
                sa.Column("steward_vc_verified_at", sa.DateTime(), nullable=True),
            ),
            (
                "steward_revoked",
                sa.Column(
                    "steward_revoked",
                    sa.Boolean(),
                    server_default=sa.false(),
                    nullable=False,
                ),
            ),
            (
                "steward_revocation_reason",
                sa.Column("steward_revocation_reason", sa.String(), nullable=True),
            ),
        ]
        for col_name, col_def in new_cols:
            if col_name not in agent_cols:
                op.add_column("agents", col_def)

        if "ix_agents_steward_identity_hash" not in agent_indexes:
            op.create_index(
                "ix_agents_steward_identity_hash",
                "agents",
                ["steward_identity_hash"],
                unique=False,
            )


def downgrade() -> None:
    op.drop_index("ix_agents_steward_identity_hash", table_name="agents")
    for col in (
        "steward_revocation_reason",
        "steward_revoked",
        "steward_vc_verified_at",
        "steward_identity_hash",
        "steward_vc",
    ):
        op.drop_column("agents", col)
