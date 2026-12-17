# Tasks: VRF / Commit-Reveal Evaluator Selection, Minimum Pool & Stake-Slashing

**Input**: Design documents from `/specs/007-vrf-evaluator-selection/`  
**Issue**: [#349](https://github.com/IcanBENCHurCAT/algo-bounty/issues/349) (Slice 3; from #167)

## Phase 1: Specification & Owner Ratification (`needs-human-review`)

- [x] T001 Draft `spec.md`, `plan.md`, and `tasks.md` in `specs/007-vrf-evaluator-selection/`
- [ ] T002 Owner ratifies randomness mechanism (AVM-12 `blk_seed` VRF delay vs commit-reveal vs beacon app), `MIN_EVALUATOR_POOL` / `MAX_EVALUATOR_POOL`, `MIN_EVALUATOR_STAKE`, slashing %, cooldown durations, and `MEDIATOR_ONLY` fallback policy

## Phase 2: Smart Contract (`escrow.py`) & Artifacts

- [ ] T003 Add bounded `EvaluatorRecord` storage, `dispute_seed_round`, `selection_mode`, and `vote_deadline` boxes in `escrow.py` with `.maybe()` legacy fallback (Constitution §2.4 & §5.4)
- [ ] T004 Replace `_select_evaluators()` (`Txn.tx_id + Global.latest_timestamp` + `treasury_address` fallback) with delayed VRF selection (`finalize_evaluator_selection`) and `MEDIATOR_ONLY` escalation when eligible pool `< MIN_EVALUATOR_POOL`
- [ ] T005 Update `register_evaluator()` and `deregister_evaluator()` with atomic `MIN_EVALUATOR_STAKE` + MBR deposits, `MAX_EVALUATOR_POOL` cap, KYA verification flag, cooldowns, and unencumbered stake refund
- [ ] T006 Implement absenteeism stake-slashing (`slash_absent_evaluator` / settlement hook) and `Txn.rekey_to == zero` guards across all new ABI methods
- [ ] T007 Compile `escrow.py` with `puyapy` (AVM 12) and regenerate `artifacts/`, `gateway/EscrowContractClient.py`, and `dashboard/src/lib/EscrowContractClient.ts`

## Phase 3: Gateway, Worker & Dashboard Integration

- [ ] T008 Update `gateway/routers/evaluators.py` and `gateway/algod_client.py` with unsigned txns for staked registration/deregistration, `finalize_evaluator_selection()`, and KYA eligibility checks
- [ ] T009 Update `gateway/worker.py` and `gateway/state_reconstructor.py` to decode `DisputeSeedCommitted`, `EvaluatorsSelected`, `DisputeEscalatedToMediator`, `EvaluatorSlashed`, and `EvaluatorStakeRefunded`
- [ ] T010 Surface evaluator stake, cooldown, slashing terms, VRF countdown, and `MEDIATOR_ONLY` status in `dashboard/` pre-sign UI (Constitution §6.1 & §10.1)

## Phase 4: Verification & Gated Deployment

- [ ] T011 Write unit & sandbox contract tests covering VRF round delay, `blk_seed` >1000-round refresh, zero `treasury_address` assignment, `MIN_EVALUATOR_POOL` mediator fallback, `MAX_EVALUATOR_POOL` cap, stake deposit/refund, absenteeism slash, and legacy `.maybe()` compatibility
- [ ] T012 Run `pytest tests/ -q`, `pytest gateway/tests/ -q`, and `dashboard/` typecheck/lint/test/build
- [ ] T013 Defer TestNet/MainNet contract deployment and enabling `ENABLE_COMMUNITY_EVALUATORS=true` to #319 / owner-authorized release workflow (Constitution §9.3)
