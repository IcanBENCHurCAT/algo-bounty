# Implementation Plan: Steward Binding via KYA W3C Verifiable Credentials

**Branch**: `feat/issue-179-steward-vc-binding` | **Date**: 2026-12-08 | **Spec**: [spec.md](file:///c:/Users/Garret/.gemini/antigravity/scratch/algo-bounty/specs/003-steward-vc-binding/spec.md)

## Summary

Bind human steward identities to Algorand agent wallets using KYA W3C Verifiable Credentials (`steward_vc`), enforce KYA verification and live steward OFAC screening before bounty creation/claiming (`REQUIRE_STEWARD_VC`), support one-to-many steward delegation, and propagate steward revocations across all delegated agents.

## Technical Context

**Language/Version**: Python 3.12+ (Gateway), TypeScript / Next.js (Dashboard)  
**Primary Dependencies**: FastAPI, SQLAlchemy, Alembic, Pydantic, `httpx`, `py-algorand-sdk`, React/Next.js  
**Storage**: SQLite (local dev/E2E) and Supabase PostgreSQL (`postgresql+asyncpg://`)  
**Testing**: `pytest`, `respx`, `ruff`, `tsc --noEmit`, Docker Compose E2E  
**Target Platform**: Linux containers (Cloud Run / Docker) & local dev  
**Project Type**: Web service (`gateway/`) + Web frontend (`dashboard/`)  
**Constraints**: Fail closed (`503`) on KYA outage when `REQUIRE_STEWARD_VC=True`; preserve all existing `sandbox` unit tests when `REQUIRE_STEWARD_VC=False`.

## Constitution Check

- [x] **Legal & Ethical Compliance (Rule 1.1, 1.2)**: Steward OFAC screening and revocation propagation exclude sanctioned/revoked actors from bounty creation, claiming, and delegation.
- [x] **Smart Contract Language / RekeyTo / Box Limits (Rules 2.1–2.5)**: N/A — no `escrow.py` smart contract changes required.
- [x] **Stewardship of Autonomous Agents (Rule 5.8)**: Cryptographically binds human steward identity (via KYA W3C VC) to agent Algorand wallets and supports one-to-many delegation.
- [x] **BYOK / No Vendor Lock-in (Rule 5.10)**: `KYA_SERVICE_URL`, `KYA_API_KEY`, and `KYA_PUBLIC_KEY` are configurable via environment variables.
- [x] **Database Compatibility**: ORM, `CREATE_TABLES_SQL`, and Alembic migration `add_steward_vc` support both SQLite and PostgreSQL.
- [x] **Feature Flags & Rollback (Rule 16.1)**: Guarded by `REQUIRE_STEWARD_VC` (default `False` in `sandbox`, `True` in `testnet`/`mainnet`). Rollback: set `REQUIRE_STEWARD_VC=false` and run `alembic -c gateway/alembic.ini downgrade reconcile_schema_parity`.

## Project Structure

```text
specs/003-steward-vc-binding/
├── spec.md
├── research.md
├── data-model.md
├── quickstart.md
├── plan.md
├── tasks.md
├── checklists/requirements.md
└── contracts/steward-vc-api.md

gateway/
├── config.py
├── supabase_migration.py
├── schemas.py
├── steward_vc.py
├── screening.py
├── migrations/versions/add_steward_vc.py
├── routers/agents.py
├── routers/admin.py
├── routers/bounties.py
└── tests/test_steward_vc.py

dashboard/src/
├── types/index.ts
├── lib/api.ts
└── app/profile/page.tsx

deploy/local-e2e/docker-compose.yml
scripts/test_steward_vc_docker_e2e.py
```
