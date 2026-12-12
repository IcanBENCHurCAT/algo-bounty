# Feature Specification: On-Chain Refundable Bounty Creation Bond

**Feature Branch**: `feat/issue-349-creation-bond-spec`  
**Created**: 2026-12-12  
**Status**: Draft — Pending Owner Approval (`needs-human-review`)  
**Issue**: [#349](https://github.com/IcanBENCHurCAT/algo-bounty/issues/349) (Slice 2; Slice 1 anti-sybil karma cap merged in PR [#364](https://github.com/IcanBENCHurCAT/algo-bounty/pull/364))

## Context & Problem Statement

Slice 1 (PR #364) and Phase 1 gateway anti-spam checks (PR #342) mitigate off-chain spam, but an adversary interacting directly with `EscrowContract` on-chain can still create zero-cost or spam bounties, abandon claimants after repeated rejections, or force HITM disputes without skin in the game.

Per Constitution §2.5 and §9.3, modifying `escrow.py` requires an approved SpecKit specification (`spec.md` -> `plan.md` -> `tasks.md`) and explicit human owner approval before implementation and before any TestNet/MainNet deployment (deferred to #319).

---

## Owner Parameter Decisions Required (`HUMAN REVIEW REQUIRED`)

Before implementing `escrow.py`, owner ratification is required on the following economic and governance parameters:

| Parameter | Proposed Default | Alternatives / Notes |
| :--- | :--- | :--- |
| **Bond Calculation Formula** | `clamp(escrow_amount * CREATION_BOND_BPS // 10000, MIN_CREATION_BOND, MAX_CREATION_BOND)` with defaults `CREATION_BOND_BPS = 1000` (10%), `MIN_CREATION_BOND = 2_000_000` (2 ALGO), `MAX_CREATION_BOND = 50_000_000` (50 ALGO) | Fixed flat bond (e.g., 5 ALGO) or `TemplateVar` overrides per deployment |
| **ASA Bounty Bond Denomination** | Always paid in **ALGO** (`asset_id == 0`), even when `escrow_amount` is an ASA | Prevents worthless ASA spam and guarantees box MBR coverage |
| **Forfeiture Conditions** | Bond forfeited on: (a) `resolve_dispute("agent_win")` or `vote_dispute` consensus `1` (`agent_win`), (b) `auto_release()` (HITM creator ghosting past `review_deadline`) | Option: also forfeit on `timeout_dispute` (30d stalemate) or keep refund on `SPLIT` |
| **Forfeiture Recipient** | 100% to `treasury_address` (or 50% `treasury_address` / 50% `agent_address` on HITM ghosting) | Must align with Constitution §5.3 fee/treasury rules |
| **High-Karma / Verified Creator Exemption** | Off-chain gateway may waive/subsidize only if on-chain `MIN_CREATION_BOND` TemplateVar is 0; otherwise enforced uniformly on-chain | Uniform on-chain enforcement prevents direct-contract bypass |

---

## User Scenarios & Testing *(mandatory)*

### User Story 1 - Locked Creation Bond on Bounty Creation (Priority: P1)

As the AlgoBounty protocol, I want every creator calling `create_bounty` on-chain to lock a refundable ALGO creation bond alongside escrow funding so spam or abusive bounty creation carries an economic deterrent.

**Acceptance Scenarios**:

1. **Given** an ALGO bounty of `100 ALGO`, **When** the creator executes the atomic creation group, **Then** the payment transaction covers `escrow_amount + creation_bond` (verified inside `EscrowContract.create_bounty`), storing `creation_bond` and `bond_status = 1 (LOCKED)` in bounded box storage and emitting `creation_bond_locked`.
2. **Given** an ASA bounty (`asset_id > 0`), **When** the creator creates the bounty, **Then** the atomic group supplies both the ASA funding transfer (`escrow_amount`) and the ALGO bond payment (`creation_bond`), failing the assertion if either leg is short.

### User Story 2 - Full Bond Refund on Legitimate Completion or Creator-Won Dispute (Priority: P1)

As an honest bounty creator, I want my full creation bond refunded automatically in the closing inner transactions when the bounty completes normally, times out via creator-win, or resolves in my favor.

**Acceptance Scenarios**:

1. **Given** a locked creation bond, **When** `approve_work()` closes the bounty cleanly, **Then** the contract refunds 100% of `creation_bond` to `creator_address`, sets `bond_status = 2 (REFUNDED)`, and emits `creation_bond_refunded`.
2. **Given** a disputed or abandoned bounty resolved via `claim_abandoned()`, `auto_resolve_creator_win()`, `resolve_dispute("creator_win")`, or `vote_dispute` consensus `2` (`creator_win`), **When** the closing payout executes, **Then** `creation_bond` is returned in full to `creator_address`.

### User Story 3 - Bond Forfeiture on Creator Abuse or Ghosting (Priority: P1)

As a contributor and platform operator, I want a malicious or ghosting creator's creation bond to be forfeited when they lose an agent-win dispute or abandon HITM review until `auto_release()` fires.

**Acceptance Scenarios**:

1. **Given** a disputed bounty resolved in favor of the worker (`resolve_dispute("agent_win")` or `vote_dispute` consensus `1`), **When** settlement completes, **Then** `creation_bond` is transferred to the ratified forfeiture recipient (`treasury_address` or split), `bond_status = 3 (FORFEITED)`, and `creation_bond_forfeited` is logged.
2. **Given** an HITM bounty where the creator fails to review before `review_deadline` and `auto_release()` executes, **When** payout executes, **Then** `creation_bond` is forfeited instead of refunded.

### User Story 4 - Pre-Sign Fee & Bond Disclosure (Priority: P2)

As a user signing a bounty creation transaction in the dashboard, I want to see the exact escrow amount, refundable bond amount, and forfeiture conditions before signing in my wallet (Constitution Rule 6.1).

---

## Constitution Review Checklist

- [x] **Rule 1.1 / 1.2**: Excludes abusive spam/ghosting actors without bypassing KYC/AML checks.
- [x] **Rule 2.1 / 2.2 / 2.3**: Algorand Python (`escrow.py`) targeting AVM 12+; asserts `Txn.rekey_to == zero`, `OnCompleteAction.NoOp`, group sizes, and atomic payment receivers.
- [x] **Rule 2.4**: Uses bounded fixed-size boxes (`creation_bond: UInt64`, `bond_status: UInt64`).
- [x] **Rule 2.5**: SpecKit `spec.md`, `plan.md`, and `tasks.md` submitted prior to contract changes.
- [x] **Rule 3.1 / 3.2 / 3.3**: Explicit bond state machine (`0 = NONE`, `1 = LOCKED`, `2 = REFUNDED`, `3 = FORFEITED`) checked before inner transfers so bonds cannot be double-claimed.
- [x] **Rule 4.1 / 4.2**: Typed ABI methods compiled with `puyapy` and regenerated via `algokit-client-generator`.
- [x] **Rule 5.3 / 6.1**: Pre-sign transaction disclosure in `gateway` + `dashboard` clearly separates `escrow_amount` and refundable `creation_bond`.
- [x] **Rule 5.4**: Existing deployed `escrow.py` instances without a `creation_bond` box default safely (`bond == 0`) via `.maybe()`, preserving backward compatibility for live bounties.
- [x] **Rule 7.1**: Emits deterministic logs (`creation_bond_locked`, `creation_bond_refunded`, `creation_bond_forfeited`).
- [x] **Rule 9.3**: Contract edit and deployment strictly gated behind human owner review (`needs-human-review`), with TestNet/MainNet deployment deferred to #319.
