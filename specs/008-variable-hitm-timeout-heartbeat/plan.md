# Implementation Plan: On-Chain Variable HITM Timeout, Creator Heartbeat & High-Value Escalation

**Branch**: `docs/issue-349-variable-hitm-timeout-heartbeat-spec` -> implementation branch after owner approval  
**Date**: 2026-12-18  
**Spec**: [spec.md](./spec.md) | **Issue**: [#349](https://github.com/IcanBENCHurCAT/algo-bounty/issues/349) (Slice 4; from [#174](https://github.com/IcanBENCHurCAT/algo-bounty/issues/174) Phase 2)

## Summary

Harden `escrow.py` against HITM review-window manipulation and high-value ghosting auto-releases by moving Phase 1 protections from `gateway/anti_ghosting.py` and `gateway/worker.py` onto the blockchain: enforce value-scaled `review_days` floors (`>= 3d / 7d / 14d`, max `90d`) inside `create_bounty()` (`escrow.py:206-276`), eliminate the `0`-day default in `submit_work()` (`escrow.py:304-360`), add creator-only `creator_heartbeat()` and bounded `extend_review_window()` ABI methods, block unconditional `auto_release()` (`escrow.py:749-777`) for bounties `>= HIGH_VALUE_HITM_THRESHOLD` (`100 ALGO`) in favor of `escalate_hitm_timeout_to_dispute()` (`SUBMITTED -> DISPUTED`), regenerate typed ABI clients, and wire gateway/worker/indexer/dashboard support.

## Technical Context

- **Contract Language**: Algorand Python (`algopy`) compiled via `puyapy` targeting AVM 12 (`artifacts/escrow_*.arc56.json`, `artifacts/escrow_*.teal`)
- **Typed Clients**: Regenerated with `algokit-client-generator` (`gateway/EscrowContractClient.py`, `dashboard/src/lib/EscrowContractClient.ts`)
- **Gateway / Worker / Indexer**: Python 3.12+ FastAPI (`gateway/anti_ghosting.py`, `gateway/schemas.py`, `gateway/routers/bounties.py`, `gateway/algod_client.py`, `gateway/worker.py`, `gateway/state_reconstructor.py`)
- **Dashboard**: Next.js TypeScript frontend (`dashboard/src/app/create/page.tsx`, bounty detail / review views, `dashboard/src/lib/EscrowContractClient.ts`)
- **Constraints**:
  - Bounded fixed-size boxes only (`last_creator_heartbeat`, `review_extension_count`) with creator/caller-covered MBR (Constitution §2.4).
  - `.maybe()` box reads for legacy bounty compatibility (Constitution §5.4).
  - Coordinate with `specs/007-vrf-evaluator-selection/` so `escalate_hitm_timeout_to_dispute()` routes cleanly into VRF/mediator dispute resolution without touching `treasury_address` fallback.
  - No `escrow.py` edits until owner ratification; no TestNet/MainNet deployment until #319 (Constitution §2.5 & §9.3).

## Planned Architecture Changes

### 1. Smart Contract (`escrow.py`) — Post-Approval Phase

- **Ratified Constants / TemplateVars**:
  - `HIGH_VALUE_HITM_THRESHOLD` (proposed `100_000_000` microALGO = 100 ALGO)
  - `VERY_HIGH_VALUE_HITM_THRESHOLD` (`1_000_000_000` microALGO = 1,000 ALGO)
  - `MIN_HITM_REVIEW_DAYS_DEFAULT = 3`, `MIN_HITM_REVIEW_DAYS_100_ALGO = 7`, `MIN_HITM_REVIEW_DAYS_1000_ALGO = 14`, `ASA_MIN_REVIEW_DAYS = 7` (subject to owner decision), `MAX_HITM_REVIEW_DAYS = 90`
  - `MAX_REVIEW_EXTENSIONS = 1`, `REVIEW_EXTENSION_SECONDS = 7 * 86400` (`604_800`s)
- **Bounded Boxes (`__init__`)**:
  - `self.last_creator_heartbeat = Box(UInt64, key="last_creator_heartbeat")`
  - `self.review_extension_count = Box(UInt64, key="review_extension_count")`
  - Helper `_min_review_days_for_bounty(escrow_amount: UInt64, asset_id: UInt64) -> UInt64` and `.maybe()` getters `_get_last_creator_heartbeat()` / `_get_review_extension_count()` (Constitution §5.4).
- **Update `create_bounty()` (`escrow.py:206-276`)**:
  - After computing `effective_hitm` (`lines 263-265`), when `effective_hitm == 1`:
    - Assert `review_days >= self._min_review_days_for_bounty(escrow_amount, asset_id)`
    - Assert `review_days <= MAX_HITM_REVIEW_DAYS`
    - Always persist `self.review_days.value = review_days` (never skipping when `0`).
  - Initialize `self.last_creator_heartbeat.value = Global.latest_timestamp` and `self.review_extension_count.value = UInt64(0)`.
- **Update `submit_work()` (`escrow.py:304-360`)**:
  - In both `CLAIMED` (`lines 323-327`) and `REJECTED` (`lines 350-354`), when `hitm_exists and is_hitm_val == 1`, fallback defensively via `.maybe()` to `MIN_HITM_REVIEW_DAYS_DEFAULT` (`3`) if a legacy app lacks `review_days`, preventing `0`-second deadlines even on migrated instances.
- **Add `@arc4.abimethod creator_heartbeat() -> None`**:
  - Assert `ApplicationCall`, `NoOp`, `Txn.rekey_to == zero`.
  - Assert `Txn.sender == self.creator_address.value`.
  - Assert `state_box` is active (`OPEN`, `CLAIMED`, `SUBMITTED`, or `REJECTED`) and `_get_is_hitm() == 1`.
  - Set `self.last_creator_heartbeat.value = Global.latest_timestamp`.
  - Emit `CreatorHeartbeatRecorded` (`bounty_id`, `creator`, `timestamp`).
- **Add `@arc4.abimethod extend_review_window() -> None`**:
  - Assert `ApplicationCall`, `NoOp`, `Txn.rekey_to == zero`.
  - Assert `Txn.sender == self.creator_address.value`.
  - Assert `self.state_box.value == SUBMITTED` and `self._get_is_hitm() == 1`.
  - Assert `Global.latest_timestamp < self.review_deadline.value` (must extend before expiration).
  - Read `ext_count = self._get_review_extension_count()`; assert `ext_count < MAX_REVIEW_EXTENSIONS`.
  - Update `new_deadline = self.review_deadline.value + REVIEW_EXTENSION_SECONDS`; store `self.review_deadline.value = new_deadline`, `self.review_extension_count.value = ext_count + 1`, `self.last_creator_heartbeat.value = Global.latest_timestamp`.
  - Emit `HitmReviewExtended` (`bounty_id`, `creator`, `new_deadline`, `ext_count + 1`).
- **Update `auto_release()` (`escrow.py:749-777`) & Add `@arc4.abimethod escalate_hitm_timeout_to_dispute() -> None`**:
  - In `auto_release()`: add guard `assert not self._is_high_value_hitm(escrow_amount, asset_id), "High-value HITM timeout must escalate to dispute"`. Keep fee split, `PAYOUT` -> `CLOSED`, and `AutoReleasedHitm` / `b"auto_released_hitm"` log emission for low-value bounties.
  - In `escalate_hitm_timeout_to_dispute()`:
    - Assert `ApplicationCall`, `NoOp`, `Txn.rekey_to == zero`.
    - Assert `self.state_box.value == SUBMITTED` and `self._get_is_hitm() == 1`.
    - Assert `Global.latest_timestamp >= self.review_deadline.value`.
    - Assert `self._is_high_value_hitm(self.escrow_amount.value, self._get_asset_id())`.
    - Set `self.dispute_reason.value = Bytes(b"hitm_review_timeout_escalation")`, `self.dispute_initiator.value = Txn.sender`, `self.dispute_timestamp.value = Global.latest_timestamp`, `self.state_box.value = UInt64(DISPUTED)`.
    - Invoke `_select_evaluators()` (or `specs/007` VRF commit/mediator escalation once Slice 3 lands).
    - Emit `HitmTimeoutEscalatedToDispute`.

### 2. Typed Clients & Artifacts

- Compile `escrow.py` via `puyapy` targeting AVM 12 and regenerate `artifacts/`, `gateway/EscrowContractClient.py`, and `dashboard/src/lib/EscrowContractClient.ts`.

### 3. Gateway, Worker, Indexer & Dashboard Wiring

- **`gateway/anti_ghosting.py` & `gateway/schemas.py`**:
  - Mirror ratified ASA tier floor and extension constants (`REVIEW_EXTENSION_DAYS = 7`, `MAX_REVIEW_EXTENSIONS = 1`, `HIGH_VALUE_HITM_THRESHOLD`).
- **`gateway/algod_client.py` & `gateway/routers/bounties.py`**:
  - Add unsigned transaction builders (`build_creator_heartbeat_txn`, `build_extend_review_window_txn`, `build_escalate_hitm_timeout_txn`) returning user-custody unsigned transactions + pre-sign fee/deadline disclosures (Constitution §5.11 & §6.1).
  - Expose `last_creator_heartbeat`, `review_extension_count`, `can_extend_review`, and `timeout_action` (`"auto_release"` vs `"escalate_to_dispute"`) on `BountyResponse`.
- **`gateway/worker.py` & `gateway/state_reconstructor.py`**:
  - Register new method signatures (`creator_heartbeat()void`, `extend_review_window()void`, `escalate_hitm_timeout_to_dispute()void`) in `METHOD_SIGNATURES` (`gateway/state_reconstructor.py:44-65`).
  - Handle `CreatorHeartbeatRecorded`, `HitmReviewExtended`, `HitmTimeoutEscalatedToDispute`, and `AutoReleasedHitm` logs in `worker.py` and `state_reconstructor.py`.
- **`dashboard/`**:
  - Update bounty creation form (`dashboard/src/app/create/page.tsx`) with ratified ASA/ALGO floor hints.
  - Add Creator Heartbeat button, one-time `+7d` Review Extension button (with remaining extension count and new deadline preview before signing), and clear countdown badge showing whether expiration triggers `Auto-Release` (`< 100 ALGO`) or `Auto-Dispute Escalation` (`>= 100 ALGO`) (Constitution §6.1 & §10.1).

### 4. Verification & Rollback Plan

- **Unit & Sandbox Tests**:
  - Keep and extend `gateway/tests/test_auto_release_safeguards.py` for gateway parity.
  - Add contract tests in `tests/` covering: `review_days == 0` rejection, value-scaled floor enforcement across `<100`, `100..999`, `>=1000` ALGO and ASA tiers, `>90d` rejection, `creator_heartbeat()` creator-only & state checks, `extend_review_window()` single-use `+7d` cap & expired-window rejection, `auto_release()` rejection on `>= 100 ALGO`, `escalate_hitm_timeout_to_dispute()` `SUBMITTED -> DISPUTED` transition, and `.maybe()` legacy compatibility.
- **Rollback**:
  - Keep `ESCROW_TEMPLATE_APP_ID` pointed at the prior verified template App ID until owner approval and TestNet rehearsal (#360) pass.
  - Feature-flag dashboard heartbeat/extension UI and gateway escalation endpoints behind configuration flags if phased rollout is needed (Constitution §16.1).
