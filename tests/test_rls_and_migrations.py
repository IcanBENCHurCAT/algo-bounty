"""Tests for Supabase RLS coverage and Alembic schema parity (Issue #317)."""

import os
import re
import subprocess
import sys
from pathlib import Path

import sqlalchemy as sa

from gateway.supabase_migration import Base

REPO_ROOT = Path(__file__).resolve().parent.parent
RLS_SQL_PATH = REPO_ROOT / "supabase" / "rls_policies.sql"
ALEMBIC_INI_PATH = REPO_ROOT / "gateway" / "alembic.ini"


def _read_rls_sql() -> str:
    return RLS_SQL_PATH.read_text(encoding="utf-8")


class TestSupabaseRLSPolicies:
    def test_every_orm_table_has_rls_enabled(self):
        sql = _read_rls_sql()
        enabled_tables = set(
            re.findall(
                r"ALTER\s+TABLE\s+([a-zA-Z0-9_]+)\s+ENABLE\s+ROW\s+LEVEL\s+SECURITY\s*;",
                sql,
                flags=re.IGNORECASE,
            )
        )
        expected_tables = set(Base.metadata.tables.keys())
        missing = sorted(expected_tables - enabled_tables)
        assert not missing, f"Tables missing ENABLE ROW LEVEL SECURITY: {missing}"

    def test_every_orm_table_has_service_role_and_authenticated_policies(self):
        sql = _read_rls_sql()
        policy_pattern = re.compile(
            r'CREATE\s+POLICY\s+"[^"]+"\s+ON\s+([a-zA-Z0-9_]+)\s+FOR\s+(ALL|SELECT|INSERT|UPDATE|DELETE)\s+TO\s+([a-zA-Z0-9_]+)(.*?);',
            flags=re.IGNORECASE | re.DOTALL,
        )
        policies_by_table: dict[str, list[tuple[str, str, str]]] = {}
        for table, action, role, body in policy_pattern.findall(sql):
            policies_by_table.setdefault(table, []).append(
                (action.upper(), role.lower(), body.strip())
            )

        expected_tables = set(Base.metadata.tables.keys())
        for table in sorted(expected_tables):
            entries = policies_by_table.get(table, [])
            assert entries, f"Table {table!r} has no CREATE POLICY statements"
            service_policies = [e for e in entries if e[1] == "service_role" and e[0] == "ALL"]
            auth_policies = [e for e in entries if e[1] == "authenticated"]
            assert service_policies, f"Table {table!r} missing service_role FOR ALL policy"
            assert auth_policies, f"Table {table!r} missing authenticated least-privilege policy"

    def test_sensitive_tables_do_not_expose_unscoped_authenticated_reads(self):
        sql = _read_rls_sql()
        policy_pattern = re.compile(
            r'CREATE\s+POLICY\s+"([^"]+)"\s+ON\s+([a-zA-Z0-9_]+)\s+FOR\s+(ALL|SELECT|INSERT|UPDATE|DELETE)\s+TO\s+authenticated\s+(.*?);',
            flags=re.IGNORECASE | re.DOTALL,
        )
        restricted_tables = {
            "notifications",
            "screening_audit_logs",
            "account_quarantines",
            "user_blacklist",
            "dispute_evaluators",
            "sync_records",
            "webhook_delivery_records",
            "collateral_deposits",
            "vouches",
            "user_terms_acceptance",
            "reputation_appeals",
        }
        for policy_name, table, action, body in policy_pattern.findall(sql):
            if table in restricted_tables and action in ("ALL", "SELECT", "UPDATE", "DELETE"):
                assert not re.search(r"\bUSING\s*\(\s*true\s*\)", body, flags=re.IGNORECASE), (
                    f"Sensitive policy {policy_name!r} on {table!r} must not use USING (true)"
                )

    def test_reputation_appeals_insert_policy_blocks_self_resolution(self):
        sql = _read_rls_sql()
        match = re.search(
            r'CREATE\s+POLICY\s+"reputation_appeals_insert_own"\s+ON\s+reputation_appeals\s+FOR\s+INSERT\s+TO\s+authenticated\s+(.*?);',
            sql,
            flags=re.IGNORECASE | re.DOTALL,
        )
        assert match is not None, "Missing reputation_appeals_insert_own INSERT policy"
        body = match.group(1)
        required_checks = [
            r"agent_address\s*=\s*auth\.uid\(\)::text",
            r"status\s*=\s*'open'",
            r"karma_adjustment\s*=\s*0\b",
            r"resolved_by\s+IS\s+NULL",
            r"resolved_at\s+IS\s+NULL",
            r"resolution_note\s+IS\s+NULL",
        ]
        for pattern in required_checks:
            assert re.search(pattern, body, flags=re.IGNORECASE), (
                f"reputation_appeals_insert_own WITH CHECK must enforce /{pattern}/"
            )


class TestAlembicMigrationsParity:
    def test_clean_sqlite_upgrade_head_matches_orm_metadata(self, tmp_path):
        db_file = tmp_path / "clean_alembic.db"
        env = os.environ.copy()
        env["ALGORAND_NETWORK"] = "sandbox"
        env["DATABASE_URL"] = f"sqlite:///{db_file}"

        proc = subprocess.run(
            [sys.executable, "-m", "alembic", "-c", str(ALEMBIC_INI_PATH), "upgrade", "head"],
            cwd=str(REPO_ROOT),
            env=env,
            capture_output=True,
            text=True,
        )
        assert proc.returncode == 0, f"alembic upgrade head failed:\n{proc.stdout}\n{proc.stderr}"

        engine = sa.create_engine(f"sqlite:///{db_file}")
        try:
            inspector = sa.inspect(engine)
            migrated_tables = set(inspector.get_table_names())
            expected_tables = set(Base.metadata.tables.keys())

            missing_tables = sorted(expected_tables - migrated_tables)
            assert not missing_tables, f"Tables missing after alembic upgrade head: {missing_tables}"

            for table_name in sorted(expected_tables):
                migrated_cols = {c["name"] for c in inspector.get_columns(table_name)}
                expected_cols = {c.name for c in Base.metadata.tables[table_name].columns}
                missing_cols = sorted(expected_cols - migrated_cols)
                extra_cols = sorted(migrated_cols - expected_cols)
                assert not missing_cols, f"{table_name} missing columns after upgrade: {missing_cols}"
                assert not extra_cols, f"{table_name} has unexpected extra columns: {extra_cols}"
        finally:
            engine.dispose()

    def test_postgresql_offline_sql_generation_succeeds(self):
        env = os.environ.copy()
        env["ALGORAND_NETWORK"] = "sandbox"
        env["DATABASE_URL"] = "postgresql://algobounty:password@localhost/algobounty"

        proc = subprocess.run(
            [sys.executable, "-m", "alembic", "-c", str(ALEMBIC_INI_PATH), "upgrade", "head", "--sql"],
            cwd=str(REPO_ROOT),
            env=env,
            capture_output=True,
            text=True,
        )
        assert proc.returncode == 0, f"alembic --sql failed:\n{proc.stdout}\n{proc.stderr}"
        sql_out = proc.stdout
        for table_name in sorted(Base.metadata.tables.keys()):
            assert f"CREATE TABLE {table_name}" in sql_out, (
                f"PostgreSQL DDL output missing CREATE TABLE {table_name}"
            )
