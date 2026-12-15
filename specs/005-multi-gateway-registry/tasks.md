# Tasks: Multi-Gateway Registry & ARC-28 Event Upgrades

**Input**: Design documents from `/specs/005-multi-gateway-registry/`  
**Issue**: [#351](https://github.com/IcanBENCHurCAT/algo-bounty/issues/351) (Slice 2)

## Phase 1: Specification & Owner Ratification (`needs-human-review`)

- [x] T001 Draft `spec.md`, `plan.md`, and `tasks.md` in `specs/005-multi-gateway-registry/`
- [ ] T002 Owner approves registry governance authority, `MAX_REGISTERED_GATEWAYS` cap, revocation fee-routing policy, and dual-emit ARC-28 strategy

## Phase 2: Smart Contract (`escrow.py`) & Artifacts

- [ ] T003 Add bounded `gateway_registry` (`BoxMap`) and `gateway_count` storage plus `register_gateway` / `revoke_gateway` ABI methods with `Txn.rekey_to == zero` guards in `escrow.py`
- [ ] T004 Update `_is_gateway_authorized`, `create_bounty`, `github_verify`, `set_github_status`, and `_send_fee_split` with active-registry checks and legacy `.maybe()` fallback
- [ ] T005 Emit `BountyCreated` (including `platform_fee`) and `BountyDeleted` / `b"bounty_deleted"` (closing `arc28-state-audit.md` gaps #1–#3)
- [ ] T006 Compile `escrow.py` with `puyapy` (AVM 12) and regenerate `artifacts/`, `gateway/EscrowContractClient.py`, and `dashboard/src/lib/EscrowContractClient.ts`

## Phase 3: Reconstructor & Gateway Wiring

- [ ] T007 Add ARC-28 event decoders (`BountyCreated`, `BountyDeleted`, `GatewayRegistered`, `GatewayRevoked`) and updated ABI selectors to `gateway/state_reconstructor.py`
- [ ] T008 Update gateway unsigned-transaction helpers (`gateway/algod_client.py`) for multi-gateway registry box references and fees

## Phase 4: Verification & Gated Deployment

- [ ] T009 Write unit & sandbox contract tests covering registry cap, non-admin rejection, immediate revocation, fee redirection, legacy `.maybe()` fallback, and post-delete log-only reconstruction
- [ ] T010 Run `pytest tests/ -q`, `pytest gateway/tests/ -q`, and `dashboard/` typecheck/lint/test/build
- [ ] T011 Defer TestNet/MainNet contract deployment to #319 / owner-authorized release workflow (Constitution §9.3)
