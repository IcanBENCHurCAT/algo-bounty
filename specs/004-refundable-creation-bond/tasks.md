# Tasks: On-Chain Refundable Bounty Creation Bond

**Input**: Design documents from `/specs/004-refundable-creation-bond/`  
**Issue**: [#349](https://github.com/IcanBENCHurCAT/algo-bounty/issues/349) (Slice 2)

## Phase 1: Specification & Owner Ratification (`needs-human-review`)

- [x] T001 Draft `spec.md`, `plan.md`, and `tasks.md` in `specs/004-refundable-creation-bond/`
- [ ] T002 Owner approves economic & ABI parameters (`CREATION_BOND_BPS`, `MIN_CREATION_BOND`, `MAX_CREATION_BOND`, ASA ALGO denomination, forfeiture triggers/recipient)

## Phase 2: Smart Contract (`escrow.py`) & Artifacts

- [ ] T003 Add `creation_bond` and `bond_status` boxes plus TemplateVars / ABI inputs in `escrow.py`
- [ ] T004 Implement `_verify_creation_bond_funding` in `create_bounty` (ALGO and ASA atomic group handling)
- [ ] T005 Implement idempotent `_settle_creation_bond` helper across all terminal exit paths (`approve_work`, `resolve_dispute`, `vote_dispute`, `auto_release`, `claim_abandoned`, `auto_resolve_creator_win`, `timeout_dispute`) with deterministic log events
- [ ] T006 Compile `escrow.py` with `puyapy` (AVM 12) and regenerate `artifacts/`, `gateway/EscrowContractClient.py`, and `dashboard/src/lib/EscrowContractClient.ts`

## Phase 3: Gateway & Dashboard Wiring

- [ ] T007 Update gateway unsigned-transaction builders, fee padding, and `FeeBreakdown` schema (`gateway/algod_client.py`, `gateway/routers/bounties.py`, `gateway/schemas.py`)
- [ ] T008 Surface `creation_bond` amount and forfeiture rules in dashboard pre-sign modal (Constitution Rule 6.1)
- [ ] T009 Add `creation_bond_*` event handlers to `gateway/state_reconstructor.py`

## Phase 4: Verification & Gated Deployment

- [ ] T010 Write unit & sandbox contract tests covering bond lock, underfunding rejection, refund paths, forfeiture paths, and legacy `.maybe()` compatibility
- [ ] T011 Run `pytest tests/ -q`, `pytest gateway/tests/ -q`, and `dashboard/` typecheck/lint/test/build
- [ ] T012 Defer TestNet/MainNet contract deployment to #319 / owner-authorized release workflow (Constitution §9.3)
