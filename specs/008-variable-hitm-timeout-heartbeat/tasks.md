# Tasks: On-Chain Variable HITM Timeout, Creator Heartbeat & High-Value Escalation

**Input**: Design documents from `/specs/008-variable-hitm-timeout-heartbeat/`  
**Issue**: [#349](https://github.com/IcanBENCHurCAT/algo-bounty/issues/349) (Slice 4; consolidates [#174](https://github.com/IcanBENCHurCAT/algo-bounty/issues/174) Phase 2)

## Phase 1: Specification & Owner Ratification (`needs-human-review`)

- [x] T001 Draft `spec.md`, `plan.md`, and `tasks.md` in `specs/008-variable-hitm-timeout-heartbeat/`
- [ ] T002 Owner ratifies value-scaled `review_days` floors (ALGO & ASA/USDCa policy), creator heartbeat / `extend_review_window()` limits (`MAX_REVIEW_EXTENSIONS`, `+7d`), `HIGH_VALUE_HITM_THRESHOLD` (`100 ALGO` default), `.maybe()` legacy compatibility rules, and ARC-28 event schema

## Phase 2: Smart Contract (`escrow.py`) & Artifacts

- [ ] T003 Add bounded `last_creator_heartbeat` and `review_extension_count` boxes and `.maybe()` legacy getters in `escrow.py` (Constitution §2.4 & §5.4)
- [ ] T004 Enforce on-chain value-scaled `review_days` floors (`>= 3d / 7d / 14d`, ASA floor, `<= 90d`) in `create_bounty()` (`escrow.py:206-276`) and defensive `.maybe()` floor fallback in `submit_work()` (`escrow.py:304-360`)
- [ ] T005 Implement creator-only `creator_heartbeat()` and bounded one-time `extend_review_window()` ABI methods with `Txn.rekey_to == zero` guards and `CreatorHeartbeatRecorded` / `HitmReviewExtended` events
- [ ] T006 Gate `auto_release()` (`escrow.py:749-777`) below `HIGH_VALUE_HITM_THRESHOLD` and implement permissionless `escalate_hitm_timeout_to_dispute()` (`SUBMITTED -> DISPUTED`, integrating with `specs/007` VRF/mediator flow) emitting `HitmTimeoutEscalatedToDispute` / `AutoReleasedHitm`
- [ ] T007 Compile `escrow.py` with `puyapy` (AVM 12) and regenerate `artifacts/`, `gateway/EscrowContractClient.py`, and `dashboard/src/lib/EscrowContractClient.ts`

## Phase 3: Gateway, Worker, Indexer & Dashboard Integration

- [ ] T008 Update `gateway/anti_ghosting.py`, `gateway/schemas.py`, `gateway/algod_client.py`, and `gateway/routers/bounties.py` to mirror ratified ASA/threshold constants, build unsigned heartbeat/extension/escalation txns, and expose heartbeat/extension/timeout-action metadata
- [ ] T009 Update `gateway/worker.py` and `gateway/state_reconstructor.py` with new `METHOD_SIGNATURES` and event decoders for `CreatorHeartbeatRecorded`, `HitmReviewExtended`, `HitmTimeoutEscalatedToDispute`, and `AutoReleasedHitm`
- [ ] T010 Surface live creator heartbeat timestamp, one-time `+7d` extension control with pre-sign disclosure, and `auto_release` vs `auto-dispute escalation` countdown status in `dashboard/` (Constitution §6.1 & §10.1)

## Phase 4: Verification & Gated Deployment

- [ ] T011 Write unit & sandbox contract tests covering `review_days == 0` rejection, ALGO/ASA tier floors, `>90d` rejection, `creator_heartbeat()`, single-use `extend_review_window()`, `auto_release()` rejection for `>= HIGH_VALUE_HITM_THRESHOLD`, `escalate_hitm_timeout_to_dispute()`, and `.maybe()` legacy compatibility
- [ ] T012 Run `pytest tests/ -q`, `pytest gateway/tests/ -q` (including `test_auto_release_safeguards.py`), and `dashboard/` typecheck/lint/test/build
- [ ] T013 Defer TestNet/MainNet contract deployment to #319 / owner-authorized release workflow (Constitution §9.3)
