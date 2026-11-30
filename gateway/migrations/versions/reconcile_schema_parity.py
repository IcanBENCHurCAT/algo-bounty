"""reconcile schema parity between Alembic migrations and ORM metadata

Revision ID: reconcile_schema_parity
Revises: add_worker_screening_audit
Create Date: 2026-11-30 14:30:00.000000

Adds tables and columns present in gateway/supabase_migration.py ORM models
that were previously missing from the Alembic migration chain:
- agents: github_username, stewardship, and tax compliance columns
- bounties: payout_ready, payout_ready_at, authorized_app_id, hitm_enforced
- tables: account_quarantines, sync_records, evaluators, dispute_evaluators,
          user_terms_acceptance, terms_history, user_blacklist
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


revision: str = "reconcile_schema_parity"
down_revision: Union[str, None] = "add_worker_screening_audit"
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def _existing_columns(inspector: sa.Inspector, table_name: str) -> set[str]:
    return {col["name"] for col in inspector.get_columns(table_name)}


def _existing_indexes(inspector: sa.Inspector, table_name: str) -> set[str]:
    return {idx["name"] for idx in inspector.get_indexes(table_name)}


def upgrade() -> None:
    if op.get_context().as_sql:
        existing_tables: set[str] = {"agents", "bounties"}
        inspector = None
    else:
        bind = op.get_bind()
        inspector = sa.inspect(bind)
        existing_tables = set(inspector.get_table_names())

    # ─── 1. Reconcile agents columns ───────────────────────────────────
    if "agents" in existing_tables:
        agent_cols = _existing_columns(inspector, "agents") if inspector else set()
        agent_indexes = _existing_indexes(inspector, "agents") if inspector else set()

        if "github_username" not in agent_cols:
            op.add_column("agents", sa.Column("github_username", sa.String(), nullable=True))
        if "ix_agents_github_username" not in agent_indexes:
            op.create_index("ix_agents_github_username", "agents", ["github_username"], unique=True)

        missing_agent_cols = [
            ("steward_name", sa.Column("steward_name", sa.String(), nullable=True)),
            ("steward_email", sa.Column("steward_email", sa.String(), nullable=True)),
            ("steward_verified", sa.Column("steward_verified", sa.Boolean(), server_default=sa.false(), nullable=True)),
            ("steward_stablecoin_address", sa.Column("steward_stablecoin_address", sa.String(length=58), nullable=True)),
            ("steward_of", sa.Column("steward_of", sa.String(), nullable=True)),
            ("steward_of_steward_address", sa.Column("steward_of_steward_address", sa.String(length=58), nullable=True)),
            ("tax_jurisdiction", sa.Column("tax_jurisdiction", sa.String(length=4), nullable=True)),
            ("tax_form_submitted", sa.Column("tax_form_submitted", sa.Boolean(), server_default=sa.false(), nullable=True)),
            ("tax_form_date", sa.Column("tax_form_date", sa.DateTime(), nullable=True)),
            ("cumulative_payouts_year", sa.Column("cumulative_payouts_year", sa.Float(), server_default="0.0", nullable=True)),
            ("tax_withhold_rate", sa.Column("tax_withhold_rate", sa.Float(), server_default="0.0", nullable=True)),
        ]
        for col_name, col_def in missing_agent_cols:
            if col_name not in agent_cols:
                op.add_column("agents", col_def)

    # ─── 2. Reconcile bounties columns ─────────────────────────────────
    if "bounties" in existing_tables:
        bounty_cols = _existing_columns(inspector, "bounties") if inspector else set()
        missing_bounty_cols = [
            ("payout_ready", sa.Column("payout_ready", sa.Boolean(), server_default=sa.false(), nullable=False)),
            ("payout_ready_at", sa.Column("payout_ready_at", sa.DateTime(), nullable=True)),
            ("authorized_app_id", sa.Column("authorized_app_id", sa.Integer(), nullable=True)),
            ("hitm_enforced", sa.Column("hitm_enforced", sa.Boolean(), server_default=sa.false(), nullable=False)),
        ]
        for col_name, col_def in missing_bounty_cols:
            if col_name not in bounty_cols:
                op.add_column("bounties", col_def)

    # ─── 3. Missing tables ─────────────────────────────────────────────
    if "account_quarantines" not in existing_tables:
        op.create_table(
            "account_quarantines",
            sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
            sa.Column("address", sa.String(), nullable=False),
            sa.Column("reason", sa.String(), nullable=False),
            sa.Column("details", sa.String(), nullable=True),
            sa.Column("quarantined_at", sa.DateTime(), server_default=sa.func.now(), nullable=False),
            sa.Column("expires_at", sa.DateTime(), nullable=False),
            sa.Column("status", sa.String(), server_default="active", nullable=False),
            sa.Column("resolved_by", sa.String(), nullable=True),
            sa.Column("resolved_at", sa.DateTime(), nullable=True),
            sa.Column("resolution_note", sa.String(), nullable=True),
            sa.Index("ix_account_quarantines_id", "id"),
            sa.Index("ix_account_quarantines_address", "address"),
        )

    if "sync_records" not in existing_tables:
        op.create_table(
            "sync_records",
            sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
            sa.Column("bounty_id", sa.String(), sa.ForeignKey("bounties.bounty_id", ondelete="CASCADE"), nullable=False),
            sa.Column("triggered_by", sa.String(), nullable=False),
            sa.Column("triggered_at", sa.DateTime(), server_default=sa.func.now(), nullable=False),
            sa.Column("github_state", sa.String(), nullable=False),
            sa.Column("action_taken", sa.String(), nullable=False),
            sa.Column("idempotency_key", sa.String(), nullable=False, unique=True),
            sa.Index("ix_sync_records_id", "id"),
            sa.Index("ix_sync_records_idempotency_key", "idempotency_key", unique=True),
        )

    if "evaluators" not in existing_tables:
        op.create_table(
            "evaluators",
            sa.Column("address", sa.String(), primary_key=True, nullable=False),
            sa.Column("status", sa.String(), server_default="active", nullable=False),
            sa.Column("registered_at", sa.DateTime(), server_default=sa.func.now(), nullable=False),
            sa.Index("ix_evaluators_address", "address"),
        )

    if "dispute_evaluators" not in existing_tables:
        op.create_table(
            "dispute_evaluators",
            sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
            sa.Column("bounty_id", sa.String(), sa.ForeignKey("bounties.bounty_id", ondelete="CASCADE"), nullable=False),
            sa.Column("evaluator_address", sa.String(), sa.ForeignKey("evaluators.address", ondelete="CASCADE"), nullable=False),
            sa.Column("vote", sa.String(), nullable=True),
            sa.Column("voted_at", sa.DateTime(), nullable=True),
            sa.Index("ix_dispute_evaluators_id", "id"),
        )

    if "user_terms_acceptance" not in existing_tables:
        op.create_table(
            "user_terms_acceptance",
            sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
            sa.Column("address", sa.String(), sa.ForeignKey("agents.address", ondelete="CASCADE"), nullable=False),
            sa.Column("terms_version", sa.String(), nullable=False),
            sa.Column("accepted_at", sa.DateTime(), server_default=sa.func.now(), nullable=True),
            sa.Column("accepted_ip_hash", sa.String(), nullable=True),
            sa.Column("user_agent_hash", sa.String(), nullable=True),
            sa.UniqueConstraint("address", "terms_version", name="uq_terms_address_version"),
            sa.Index("ix_user_terms_acceptance_id", "id"),
        )

    if "terms_history" not in existing_tables:
        op.create_table(
            "terms_history",
            sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
            sa.Column("version", sa.String(), nullable=False, unique=True),
            sa.Column("text", sa.Text(), nullable=False),
            sa.Column("sha256_hash", sa.String(), nullable=False, unique=True),
            sa.Column("effective_date", sa.DateTime(), server_default=sa.func.now(), nullable=True),
            sa.Column("is_active", sa.Boolean(), server_default=sa.true(), nullable=True),
            sa.Column("governing_law", sa.String(), nullable=True),
            sa.Column("arbitration_clause", sa.String(), nullable=True),
            sa.Index("ix_terms_history_id", "id"),
        )

    if "user_blacklist" not in existing_tables:
        op.create_table(
            "user_blacklist",
            sa.Column("id", sa.Integer(), primary_key=True, autoincrement=True),
            sa.Column("address", sa.String(), sa.ForeignKey("agents.address", ondelete="CASCADE"), nullable=False, unique=True),
            sa.Column("reason", sa.String(), nullable=False),
            sa.Column("details", sa.Text(), nullable=True),
            sa.Column("blacklisted_at", sa.DateTime(), server_default=sa.func.now(), nullable=True),
            sa.Column("blacklisted_by", sa.String(), sa.ForeignKey("agents.address", ondelete="SET NULL"), nullable=True),
            sa.Column("expires_at", sa.DateTime(), nullable=True),
            sa.Column("status", sa.String(), server_default="active", nullable=False),
            sa.Column("resolved_by", sa.String(), nullable=True),
            sa.Column("resolved_at", sa.DateTime(), nullable=True),
            sa.Column("resolution_note", sa.Text(), nullable=True),
            sa.Index("ix_user_blacklist_id", "id"),
        )


def downgrade() -> None:
    op.drop_table("user_blacklist")
    op.drop_table("terms_history")
    op.drop_table("user_terms_acceptance")
    op.drop_table("dispute_evaluators")
    op.drop_table("evaluators")
    op.drop_table("sync_records")
    op.drop_table("account_quarantines")

    for col in ("hitm_enforced", "authorized_app_id", "payout_ready_at", "payout_ready"):
        op.drop_column("bounties", col)

    for col in (
        "tax_withhold_rate",
        "cumulative_payouts_year",
        "tax_form_date",
        "tax_form_submitted",
        "tax_jurisdiction",
        "steward_of_steward_address",
        "steward_of",
        "steward_stablecoin_address",
        "steward_verified",
        "steward_email",
        "steward_name",
    ):
        op.drop_column("agents", col)

    op.drop_index("ix_agents_github_username", table_name="agents")
    op.drop_column("agents", "github_username")
