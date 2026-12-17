# Implementation Plan: VRF / Commit-Reveal Evaluator Selection, Minimum Pool & Stake-Slashing

**Branch**: `docs/issue-349-vrf-evaluator-selection-spec` -> implementation branch after owner approval  
**Date**: 2026-12-17  
**Spec**: [spec.md](./spec.md) | **Issue**: [#349](https://github.com/IcanBENCHurCAT/algo-bounty/issues/349) (Slice 3)

## Summary

Replace the predictable `_select_evaluators()` (`Txn.tx_id` + `Global.latest_timestamp`) and conflicted `treasury_address` fallback in `escrow.py:434-495` with a future-round VRF randomness selection protocol (AVM-12 `op.Block.blk_seed` / beacon or commit-reveal), enforce a minimum evaluator pool size with clean mediator escalation fallback, add bounded evaluator ALGO staking, cooldowns, and absenteeism stake-slashing, regenerate typed ABI clients, and wire `gateway/routers/evaluators.py` + `dashboard/` while keeping Phase 1 gating (`ENABLE_COMMUNITY_EVALUATORS`) safe until rollout.

## Technical Context

- **Contract Language**: Algorand Python (`algopy`) compiled via `puyapy` targeting AVM 12 (`artifacts/escrow_*.arc56.json`, `artifacts/escrow_*.teal`)
- **Typed Clients**: Regenerated with `algokit-client-generator` (`gateway/EscrowContractClient.py`, `dashboard/src/lib/EscrowContractClient.ts`)
- **Gateway / Worker / Indexer**: Python 3.12+ FastAPI (`gateway/routers/evaluators.py`, `gateway/algod_client.py`, `gateway/worker.py`, `gateway/state_reconstructor.py`)
- **Constraints**:
  - `MIN_EVALUATOR_POOL` / `MAX_EVALUATOR_POOL` bounded storage + user-funded MBR (Constitution §2.4).
  - Never assign `treasury_address` as default evaluator.
  - `.maybe()` backward compatibility for legacy contracts lacking VRF/stake boxes (Constitution §5.4).
  - No TestNet or MainNet deployment until ratified and executed under #319 (Constitution §9.3).

## Planned Architecture Changes

### 1. Smart Contract (`escrow.py`)
- Add ratified constants / TemplateVars:
  - `VRF_ROUND_DELAY` (e.g., `5` rounds) & `BLK_SEED_LOOKBACK_LIMIT = 1000`
  - `MIN_EVALUATOR_POOL` (ratified, e.g. `5`) & `MAX_EVALUATOR_POOL` (ratified, e.g. `64`)
  - `MIN_EVALUATOR_STAKE` (ratified, e.g. `10_000_000` microALGO = 10 ALGO)
  - `EVALUATOR_ABSENT_SLASH_BPS` (ratified, e.g. `2500` = 25% of stake)
  - `EVALUATOR_SELECTION_COOLDOWN_SECONDS` (e.g. `86400`), `EVALUATOR_SLASH_COOLDOWN_SECONDS` (e.g. `604800`), `EVALUATOR_VOTE_DEADLINE_SECONDS` (e.g. `259200`)
- Add bounded fixed-size storage:
  - Per-dispute boxes: `dispute_seed_round: Box(UInt64)`, `selection_mode: Box(UInt64)` (`0=NONE`, `1=SEED_COMMITTED`, `2=VRF_SELECTED`, `3=MEDIATOR_ONLY`), `vote_deadline: Box(UInt64)`.
  - Per-evaluator fixed-size `EvaluatorRecord` (`arc4.Struct`: `stake_amount: arc4.UInt64`, `cooldown_until: arc4.UInt64`, `slash_count: arc4.UInt64`, `active_disputes: arc4.UInt64`, `kya_verified: arc4.UInt64`) in `BoxMap` keyed by `b"eval_rec_" + address.bytes` (capped at `MAX_EVALUATOR_POOL` and self-funded MBR).
- Replace `_select_evaluators()` (`escrow.py:434-495`):
  - `submit_dispute()` and `escalate_to_dispute()` transition state to `DISPUTED`, set `selection_mode = 1 (SEED_COMMITTED)`, record `dispute_seed_round = Global.round + VRF_ROUND_DELAY`, and emit `DisputeSeedCommitted`.
  - Add `@arc4.abimethod finalize_evaluator_selection() -> None`:
    - Asserts `Txn.rekey_to == zero`, `state == DISPUTED`, `selection_mode == 1 (SEED_COMMITTED)`, and `Global.round >= dispute_seed_round`.
    - If `Global.round - dispute_seed_round > 1000` (past `blk_seed` availability window), resets `dispute_seed_round = Global.round + VRF_ROUND_DELAY` and returns cleanly so disputes never brick.
    - Reads `vrf_seed = op.Block.blk_seed(dispute_seed_round)` (or beacon output if Option C is chosen).
    - Scans bounded pool for eligible evaluators (`!= creator`, `!= worker`, `stake >= MIN_EVALUATOR_STAKE`, `Global.latest_timestamp >= cooldown_until`, `kya_verified == 1`).
    - If `eligible_count < MIN_EVALUATOR_POOL` (or `< 3`): sets `selection_mode = 3 (MEDIATOR_ONLY)`, leaves `evaluator_1..3` as `zero_address` (removing `treasury_address` fallback completely), and emits `DisputeEscalatedToMediator`.
    - Otherwise draws 3 distinct evaluators deterministically using `op.sha256(vrf_seed + bounty_id + op.itob(draw_idx))`, increments `active_disputes`, sets `cooldown_until`, sets `vote_deadline`, sets `selection_mode = 2 (VRF_SELECTED)`, and emits `EvaluatorsSelected`.
- Update `register_evaluator()` & `deregister_evaluator()` (`escrow.py:897-953`):
  - Verify atomic payment txn covering `MIN_EVALUATOR_STAKE` + box MBR and `candidate_count < MAX_EVALUATOR_POOL`.
  - Enforce `active_disputes == 0` and cooldown/unbonding check in `deregister_evaluator()`, refunding remaining `stake_amount` via inner payment txn and deleting boxes.
- Update `vote_dispute()`, `_execute_arbitration_payout()`, and add `slash_absent_evaluator()`:
  - Check `selection_mode.maybe()`: if `MEDIATOR_ONLY` or `SEED_COMMITTED`, reject `vote_dispute()`; if legacy contract (`not exists`), preserve `.maybe()` legacy handling (Constitution §5.4).
  - Decrement `active_disputes` upon vote/settlement; slash absent evaluators after `vote_deadline` or settlement if their `evaluator_i_vote == 0`, transferring slashed amount to `treasury_address` (never exceeding `stake_amount`) and setting `EvaluatorSlashed` log/event.

### 2. Typed Clients & Artifacts
- Compile `escrow.py` via `puyapy` (AVM 12) and regenerate `artifacts/`, `gateway/EscrowContractClient.py`, and `dashboard/src/lib/EscrowContractClient.ts`.

### 3. Gateway, Worker & Dashboard Wiring
- `gateway/routers/evaluators.py` & `gateway/algod_client.py`:
  - Add unsigned transaction builders for staked `register_evaluator()`, `deregister_evaluator()`, and permissionless `finalize_evaluator_selection()`.
  - Gate registration on KYA screening (`screening.status == "passed"` and not quarantined/blacklisted) and `karma >= 50` (already partially checked at `gateway/routers/evaluators.py:76`).
  - Surface `dispute_seed_round`, `selection_mode` (`SEED_COMMITTED` / `VRF_SELECTED` / `MEDIATOR_ONLY`), `vote_deadline`, and stake/slash status in API responses.
- `gateway/worker.py` & `gateway/state_reconstructor.py`:
  - Auto-trigger or index `finalize_evaluator_selection()` once `VRF_ROUND_DELAY` elapses and decode new ARC-28 / log events (`DisputeSeedCommitted`, `EvaluatorsSelected`, `DisputeEscalatedToMediator`, `EvaluatorSlashed`, `EvaluatorStakeRefunded`).
- `dashboard/`:
  - Display pre-sign stake amount, slashing rules, cooldown window, VRF round countdown, and mediator escalation status cleanly (Constitution §6.1 & §10.1).

### 4. Verification & Rollback Plan
- Add unit & sandbox tests covering: VRF `blk_seed` round delay & lookback refresh, impossibility of `treasury_address` assignment, `MIN_EVALUATOR_POOL` threshold triggering `MEDIATOR_ONLY`, `MAX_EVALUATOR_POOL` rejection, stake deposit & clean deregistration refund, absenteeism slash & cooldown enforcement, stake conservation invariant, and `.maybe()` legacy compatibility.
- **Rollback**: Keep `ENABLE_COMMUNITY_EVALUATORS=false` in Phase 1 (Constitution §16.1) and keep `ESCROW_TEMPLATE_APP_ID` pointed at the prior verified template App ID until owner approval and sandbox verification complete.
