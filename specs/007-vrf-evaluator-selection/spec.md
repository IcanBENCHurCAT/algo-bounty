# Feature Specification: VRF / Commit-Reveal Evaluator Selection, Minimum Pool & Stake-Slashing

**Feature Branch**: `docs/issue-349-vrf-evaluator-selection-spec`  
**Created**: 2026-12-17  
**Status**: Draft — Pending Owner Approval (`needs-human-review`)  
**Issue**: [#349](https://github.com/IcanBENCHurCAT/algo-bounty/issues/349) (Slice 3; consolidates [#167](https://github.com/IcanBENCHurCAT/algo-bounty/issues/167); Slice 1 anti-sybil karma cap merged in PR [#364](https://github.com/IcanBENCHurCAT/algo-bounty/pull/364); Slice 2 creation bond spec in `specs/006`/`004`)

## Context & Problem Statement

Phase 1 community evaluator endpoints in `gateway/routers/evaluators.py` are currently disabled behind `ENABLE_COMMUNITY_EVALUATORS` (`gateway/routers/evaluators.py:25-27`) while disputes route to `/admin`. Before Phase 2 community arbitration can safely be enabled on-chain, `escrow.py` has four critical dispute-manipulation vulnerabilities identified in `#167`:

1. **Predictable selection (`escrow.py:446`)**: `_select_evaluators()` (`escrow.py:434-495`) derives its selection seed from `op.sha256(Txn.tx_id + op.itob(Global.latest_timestamp))`. An attacker initiating `submit_dispute()` or `escalate_to_dispute()` can precompute or grind transaction IDs / timestamps to predict or steer which 3 evaluators are drawn.
2. **Treasury default fallback (`escrow.py:437-443`)**: `_select_evaluators()` initializes `arb1 = treasury; arb2 = treasury; arb3 = treasury`. Whenever the pool is empty or has fewer than 3 eligible non-party candidates, `treasury_address` silently becomes the arbitrator—creating a centralized single point of failure and a direct financial conflict of interest (platform fee collector deciding dispute outcomes).
3. **No minimum pool size or Sybil/cooldown protection (`escrow.py:897-953`)**: `register_evaluator()` requires zero ALGO stake, zero KYA eligibility verification, zero cooldown between selections or deregistrations, and no pool cap (`MAX_EVALUATOR_POOL`) to prevent box-storage bloat (Constitution §2.4).
4. **No stake-slashing for absenteeism or collusion (`escrow.py:515-643`)**: Assigned evaluators who fail to vote (`evaluator_i_vote == 0`) or engage in confirmed malicious behavior suffer zero on-chain economic penalty.

Per Constitution §2.5 and §9.3, modifying `escrow.py` requires an approved SpecKit specification (`spec.md` -> `plan.md` -> `tasks.md`) and explicit human owner approval before implementation and before any TestNet/MainNet deployment (deferred to #319).

---

## Owner Economic & Governance Decisions Required (`HUMAN REVIEW REQUIRED`)

Before implementing `escrow.py`, owner ratification is required on the following randomness, economic, and governance parameters:

| Parameter / Governance Decision | Proposed Default | Alternatives / Notes |
| :--- | :--- | :--- |
| **Randomness Mechanism Choice** | **Option A (Recommended — Algorand VRF Randomness Beacon + `N`-Round Commit Delay)**: `submit_dispute()` / `escalate_to_dispute()` records `dispute_seed_round = Global.round + VRF_ROUND_DELAY` (e.g., `5` rounds / ~15s) without assigning evaluators yet; a permissionless `finalize_evaluator_selection()` call after `Global.round >= dispute_seed_round` reads AVM-12 `op.Block.blk_seed(dispute_seed_round)` (or queries the official Algorand Randomness Beacon app) + `bounty_id` to select 3 distinct non-party evaluators via Fisher-Yates / multi-round hash (`sha256(vrf_seed || round || i)`) | **Option B (2-Phase Commit-Reveal)**: Initiator + counterparty (or gateway) commit `sha256(nonce)` and reveal within `REVEAL_WINDOW` rounds; requires fallback if one party refuses to reveal.<br>**Option C (Beacon App Only)**: Mandatory external Algorand VRF Beacon app call (`authorized_app_id` / `VRF_BEACON_APP_ID`). |
| **Minimum & Maximum Evaluator Pool Size** | `MIN_EVALUATOR_POOL = 5` eligible active evaluators (requiring `>= 5` total active candidates excluding `creator` and `worker`, or `>= 3` eligible after excluding parties and cooldown accounts); `MAX_EVALUATOR_POOL = 64` (bounded box cap per Constitution §2.4) | `MIN_EVALUATOR_POOL = 3` (bare minimum for 3 distinct arbitrators) vs `5` or `7` for stronger anti-capture entropy; `MAX_EVALUATOR_POOL = 64` vs `128`. |
| **Minimum Evaluator Stake Amount** | `MIN_EVALUATOR_STAKE = 10_000_000` microALGO (**10 ALGO**), paid atomically in `register_evaluator()` (plus box MBR coverage) and held until clean `deregister_evaluator()` after unbonding cooldown | `5_000_000` (5 ALGO) or `25_000_000` (25 ALGO); Option: scale minimum stake or allow `TemplateVar` override per network. |
| **Slashing Percentage (Absenteeism & Minority Votes)** | • **Absenteeism (non-voting past `EVALUATOR_VOTE_DEADLINE`)**: **25% slash** of `MIN_EVALUATOR_STAKE` (2.5 ALGO) when `finalize_absentee_slash()` / `timeout_dispute()` / consensus closes without `evaluator_i_vote`, transferred to `treasury_address` (or split `treasury` + replacement pool).<br>• **Minority vote**: **0% slash** for honest 2–1 split dissent (avoids chilling sincere minority judgment); reserve **50%–100% slash** only for proven double-signing / mediator-attested collusion if ratified. | `50%` slash for absenteeism, or `10%` minority slash (note: minority slashing risks herding behavior where evaluators guess the crowd rather than judging merits). |
| **Cooldown Duration & Unbonding Window** | • **Post-selection cooldown**: `EVALUATOR_SELECTION_COOLDOWN_SECONDS = 86400` (24 hours) after selection before the same evaluator can be drawn again (prevents repeat cartel selection).<br>• **Post-slash cooldown**: `EVALUATOR_SLASH_COOLDOWN_SECONDS = 604800` (7 days) suspension after any slash.<br>• **Deregistration unbonding delay**: `EVALUATOR_UNBONDING_SECONDS = 259200` (3 days) or require zero active dispute assignments before withdrawing stake. | `43200`s (12h) selection cooldown vs `86400`s (24h); immediate deregister when not assigned to any open dispute vs fixed unbonding delay. |
| **Fallback Behavior When Pool < Minimum** | **Escalate to Bonded Mediator / HITM (Never `treasury_address`)**: Remove `arb1 = treasury; arb2 = treasury; arb3 = treasury` completely. If fewer than `MIN_EVALUATOR_POOL` eligible evaluators exist at selection time, set `selection_mode = MEDIATOR_ONLY` (leaving `evaluator_1..3` = `zero_address`), emit `DisputeEscalatedToMediator`, and require `resolve_dispute(resolution, mediator_signature)` via the bonded `mediator_data.address` (or `auto_resolve_creator_win` / `timeout_dispute`). | **Alternative (Fail-Closed Rejection)**: Assert `eligible_count >= MIN_EVALUATOR_POOL` inside `submit_dispute()` (warning: would block disputes entirely if pool temporarily drops below minimum, stranding workers/creators—mediator escalation avoids stranding funds). |

---

## User Scenarios & Testing *(mandatory)*

### User Story 1 - Unpredictable VRF / Delayed-Beacon Evaluator Selection (Priority: P1)

As a bounty creator or contributor entering a dispute, I want the 3 assigned evaluators to be chosen using future-block VRF randomness (`op.Block.blk_seed` after `VRF_ROUND_DELAY` or commit-reveal) rather than `Txn.tx_id + Global.latest_timestamp`, so neither party can predict, grind, or bribe evaluators in advance.

**Acceptance Scenarios**:

1. **Given** a bounty in `SUBMITTED` or `REJECTED` state and a pool meeting `MIN_EVALUATOR_POOL`, **When** `submit_dispute()` or `escalate_to_dispute()` executes at round `R`, **Then** the contract transitions to `DISPUTED`, records `dispute_seed_round = R + VRF_ROUND_DELAY`, leaves `evaluator_1..3` unassigned (`zero_address`), and emits `DisputeSeedCommitted(bounty_id, dispute_seed_round)`.
2. **Given** `Global.round >= dispute_seed_round` (and within Algorand's 1000-round `blk_seed` lookback window; if expired beyond 1000 rounds, advances `dispute_seed_round = Global.round + VRF_ROUND_DELAY`), **When** `finalize_evaluator_selection()` is called, **Then** the contract derives randomness from `op.Block.blk_seed(dispute_seed_round)` (or VRF beacon output) + `bounty_id`, selects 3 distinct eligible evaluators (`!= creator`, `!= worker`, `not in cooldown`, `stake >= MIN_EVALUATOR_STAKE`), stores them in `evaluator_1..3`, sets `vote_deadline`, and emits `EvaluatorsSelected`.

### User Story 2 - Removal of `treasury_address` Fallback & Minimum Pool Enforcement (Priority: P1)

As a decentralized platform participant, I want the contract to never fall back to `treasury_address` as a default dispute evaluator, and instead enforce `MIN_EVALUATOR_POOL` or escalate cleanly to the bonded mediator (`mediator_data.address`) so treasury conflict of interest is eliminated while funds never become stranded.

**Acceptance Scenarios**:

1. **Given** an active evaluator pool with fewer than `MIN_EVALUATOR_POOL` eligible non-party, non-cooldown evaluators, **When** `finalize_evaluator_selection()` runs, **Then** `evaluator_1..3` remain `zero_address` (never `treasury_address`), `selection_mode` is set to `MEDIATOR_ONLY`, and `DisputeEscalatedToMediator` is emitted so resolution proceeds through `resolve_dispute()`.
2. **Given** a bounty in `MEDIATOR_ONLY` dispute mode, **When** any address (including `treasury_address`) attempts to call `vote_dispute()`, **Then** the assertion fails immediately (`Community arbitration not active for this dispute`).
3. **Given** a legacy bounty instance deployed prior to this upgrade (lacking `dispute_seed_round` / `selection_mode` boxes), **When** `vote_dispute()` or `resolve_dispute()` runs, **Then** `.maybe()` preserves existing behavior cleanly (Constitution §5.4).

### User Story 3 - Bounded Evaluator Staking, Cooldowns, KYA Gating & Slashing (Priority: P1)

As the AlgoBounty protocol, I want evaluators to lock a refundable ALGO stake, pass KYA eligibility, obey bounded pool capacity (`MAX_EVALUATOR_POOL`), respect selection/deregistration cooldowns, and face deterministic stake-slashing for failing to vote within `EVALUATOR_VOTE_DEADLINE`.

**Acceptance Scenarios**:

1. **Given** an eligible KYA-verified address and `candidate_count < MAX_EVALUATOR_POOL`, **When** `register_evaluator()` executes with an atomic payment covering `MIN_EVALUATOR_STAKE` + box MBR, **Then** `EscrowContract` stores a fixed-size `EvaluatorRecord` (`stake_amount`, `cooldown_until`, `slash_count`, `active_disputes`) and adds the evaluator to the pool.
2. **Given** an assigned evaluator who fails to submit `vote_dispute()` before `EVALUATOR_VOTE_DEADLINE` (or when consensus closes 2–0 without the 3rd evaluator voting after deadline), **When** settlement or `slash_absent_evaluator()` runs, **Then** the ratified slash percentage is deducted from that evaluator's `stake_amount`, `cooldown_until` is set to `Global.latest_timestamp + EVALUATOR_SLASH_COOLDOWN_SECONDS`, and if remaining `stake_amount < MIN_EVALUATOR_STAKE` the evaluator is deactivated from future draws until topped up.
3. **Given** an honest evaluator with `active_disputes == 0` past any unbonding/cooldown period, **When** `deregister_evaluator()` executes, **Then** their remaining `stake_amount` is refunded cleanly in an inner payment transaction and their bounded boxes are deleted to reclaim MBR.

### User Story 4 - Gateway & Pre-Sign Transparency (Priority: P2)

As a dispute participant or evaluator using the gateway (`gateway/routers/evaluators.py`) and dashboard, I want clear status visibility for VRF selection round countdown, assigned evaluators (or `MEDIATOR_ONLY` escalation), voting deadline, stake balance, and slash/cooldown penalties prior to signing any transaction (Constitution §6.1 & §10.1).

---

## Constitution Review Checklist

- [x] **Rule 1.1 / 1.2**: Requires KYA screening/eligibility before evaluator pool participation and excludes bad/absentee actors via stake-slashing and cooldowns.
- [x] **Rule 2.1 / 2.2 / 2.3**: Algorand Python (`escrow.py`) targeting AVM 12+ (`op.Block.blk_seed`); every state-modifying method asserts `Txn.rekey_to == zero`, `OnCompleteAction.NoOp`, and strict payment/sender checks.
- [x] **Rule 2.4**: `MAX_EVALUATOR_POOL` cap, fixed-size `EvaluatorRecord` struct, and user-paid box MBR prevent DoS and memory bloating.
- [x] **Rule 2.5**: SpecKit `spec.md`, `plan.md`, and `tasks.md` submitted prior to any `escrow.py` edit.
- [x] **Rule 3.1 / 3.2 / 3.3**: Explicit selection state machine (`NONE -> SEED_COMMITTED -> SELECTED | MEDIATOR_ONLY -> CLOSED`) and strict stake conservation invariant (total refunded + slashed stakes <= total deposited evaluator stakes).
- [x] **Rule 4.1 / 4.2**: Typed ARC-4 ABI methods and ARC-28 events compiled with `puyapy` and regenerated into `gateway/EscrowContractClient.py` and `dashboard/src/lib/EscrowContractClient.ts`.
- [x] **Rule 5.2 / 5.4 / 5.5**: Eliminates `treasury_address` conflict of interest in disputes while keeping `.maybe()` backward compatibility for live legacy bounties and advancing Phase 2 governance readiness.
- [x] **Rule 6.1 / 6.2**: Pre-sign disclosures show exact stake, cooldown, and vote payloads; payouts remain cryptographically gated by VRF-selected quorum or ed25519 mediator signature.
- [x] **Rule 7.1**: Emits deterministic logs / ARC-28 events (`DisputeSeedCommitted`, `EvaluatorsSelected`, `DisputeEscalatedToMediator`, `EvaluatorSlashed`, `EvaluatorStakeRefunded`).
- [x] **Rule 9.3**: Contract edits and TestNet/MainNet deployment strictly gated behind human owner approval (`needs-human-review`, deployment deferred to #319).
