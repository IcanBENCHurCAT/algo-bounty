# Tasks: Steward Binding via KYA W3C Verifiable Credentials

**Input**: Design documents from `/specs/003-steward-vc-binding/`  
**Prerequisites**: `plan.md`, `spec.md`, `research.md`, `data-model.md`, `contracts/steward-vc-api.md`

## Phase 1: Setup & Spec-Kit

- [X] T001 Create feature branch `feat/issue-179-steward-vc-binding` and set `.specify/feature.json`
- [X] T002 Create Spec-Kit artifacts in `specs/003-steward-vc-binding/`

## Phase 2: Foundational (Schema, Config, KYA Client)

- [X] T003 [P] Add `REQUIRE_STEWARD_VC` and `KYA_PUBLIC_KEY` to `gateway/config.py`
- [X] T004 [P] Add steward VC and revocation columns to `Agent` in `gateway/supabase_migration.py`
- [X] T005 [P] Create Alembic migration `gateway/migrations/versions/add_steward_vc.py`
- [X] T006 [P] Add steward VC, delegation, and revocation Pydantic schemas in `gateway/schemas.py`
- [X] T007 [P] Implement KYA verification, W3C VC validation, and revocation propagation client in `gateway/steward_vc.py`

## Phase 3: User Stories 1, 3 & 4 — Steward Verification, Delegation & Revocation APIs

- [X] T008 [P] [US1] Update `PUT /api/v1/agents/me/steward` and add `/me/steward/verify/initiate` and `/me/steward/verify` in `gateway/routers/agents.py`
- [X] T009 [P] [US3] Add `POST /api/v1/agents/steward/delegate` in `gateway/routers/agents.py`
- [X] T010 [P] [US4] Add `POST /api/v1/admin/stewards/{steward_identifier}/revoke` in `gateway/routers/admin.py`

## Phase 4: User Story 2 & 4 — Bounty Enforcement & Screening Propagation

- [X] T011 [P] [US2] Enforce steward VC and revocation checks in `create_bounty`, `claim_bounty`, and `get_claim_txn` in `gateway/routers/bounties.py`
- [X] T012 [P] [US4] Hook `propagate_steward_revocation` into `screen_and_enforce` in `gateway/screening.py`

## Phase 5: User Story 5 — Dashboard Profile UI

- [X] T013 [P] [US5] Add steward VC types in `dashboard/src/types/index.ts`
- [X] T014 [P] [US5] Add steward VC API helpers in `dashboard/src/lib/api.ts`
- [X] T015 [US5] Render Steward Identity & KYA Verification card in `dashboard/src/app/profile/page.tsx`

## Phase 6: Local Docker E2E & Unit Tests

- [X] T016 [P] Create local Docker Compose E2E stack in `deploy/local-e2e/docker-compose.yml`
- [X] T017 [P] Create end-to-end Docker verification script in `scripts/test_steward_vc_docker_e2e.py`
- [X] T018 Write comprehensive unit & migration tests in `gateway/tests/test_steward_vc.py`

## Phase 7: Verification & Polish

- [X] T019 Run `pytest gateway/tests/ -q` and `pytest tests/ -q`
- [X] T020 Run `ruff check` on all modified/created Python files and `npx tsc --noEmit` in `dashboard/`
- [X] T021 Run live Docker Compose E2E suite via `python scripts/test_steward_vc_docker_e2e.py --manage-compose`
