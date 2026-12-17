# Feature Specification: On-Chain KYA Box Storage & Dynamic Fee Tiers

**Feature Branch**: `docs/issue-350-kya-box-storage-dynamic-fees-spec`  
**Created**: 2026-12-17  
**Status**: Draft — Pending Owner Approval (`needs-human-review`)  
**Issue**: [#350](https://github.com/IcanBENCHurCAT/algo-bounty/issues/350) (Slice 2; consolidates [#178](https://github.com/IcanBENCHurCAT/algo-bounty/issues/178) & [#181](https://github.com/IcanBENCHurCAT/algo-bounty/issues/181); Slice 1a GDPR breakdown merged, Slice 1b unified trust profile in PR [#372](https://github.com/IcanBENCHurCAT/algo-bounty/pull/372))

## Context & Problem Statement

Slice 1a and Slice 1b (`gateway/reputation.py`, `gateway/routers/reputation.py`) established time-decayed creator/worker karma, GDPR Art. 22 score breakdowns/appeals, and `compute_unified_trust_profile()` (producing `trust_score` and `trust_tier`: `blocked`, `high_risk`, `unverified`, `standard`, `trusted`, `verified_steward`). However, two critical gaps remain between off-chain reputation/KYA state and on-chain enforcement:

1. **Off-chain siloed reputation (#178)**: `Agent.karma` and KYA trust tiers still live only in PostgreSQL/SQLite (`gateway/supabase_migration.py`). `escrow.py` stores `self.authorized_app_id` (`escrow.py:82`) and `self.platform_fee` (`escrow.py:80`), but does not read or verify KYA trust/reputation state on-chain. If the gateway DB is unavailable or a creator/worker calls `EscrowContract` directly per Constitution §5.11, on-chain fee calculation and eligibility checks have no KYA visibility.
2. **Flat platform fee without KYA tiering (#181)**: `escrow.py:create_bounty()` (`escrow.py:227-229`) hard-pins `self.platform_fee.value = TemplateVar[UInt64]("PLATFORM_FEE")` (currently `200` bps / 2% in `gateway/algod_client.py:292`), and `_send_fee_split()` (`escrow.py:150-199`) applies that flat rate identically to high-trust `verified_steward` actors and `unverified` accounts.

Per Constitution §2.5 and §9.3, modifying `escrow.py` or treasury/platform fee schedules requires an approved SpecKit specification (`spec.md` -> `plan.md` -> `tasks.md`) and explicit human owner approval before contract edits and before any TestNet/MainNet deployment (deferred to #319).

---

## Owner Parameter & Policy Decisions Required (`HUMAN REVIEW REQUIRED`)

Before implementing `escrow.py` or cross-repo `IcanBENCHurCAT/kya` changes, owner ratification is required on the following economic, storage, compliance, and cross-repo parameters:

| Parameter / Policy Decision | Proposed Default | Alternatives / Notes |
| :--- | :--- | :--- |
| **Karma / Trust Tier Thresholds & Fee Tiers (bps)** | Map `compute_unified_trust_profile()` `trust_tier` (derived from 0–100 `trust_score`, `steward_vc`, and `kya_sanctions`) to 4 bounded fee tiers:<br>• `verified_steward` (`trust_score >= 80` + verified W3C VC + KYA `passed`): **150 bps** (1.5%, 25% discount off 200 bps baseline)<br>• `trusted` (`trust_score >= 65`): **200 bps** (2.0% standard)<br>• `standard` (`trust_score >= 40`): **250 bps** (2.5%)<br>• `unverified` (`trust_score < 40` or no KYA attestation) / `high_risk`: **300 bps** (3.0%, capped well below the §2.2/contract 1000 bps = 10% ceiling)<br>• `blocked` (sanctions match, `steward_revoked`, active `AccountQuarantine`, or `UserBlacklist`): **Rejected** (creation/claim blocked) | Reconcile with #181 (`150/200/250/300` bps) and #178 (`0–1000` KYA scale = `trust_score * 10`). Alternative: discount only below 200 bps (`100/150/200` bps) without surcharge above 200 bps, or apply `high_risk` rejection instead of 300 bps. |
| **Minimum Fee Floor & Self-Hoster 0% Override** | `MIN_PLATFORM_FEE_BPS = 100` (1.0%) or `50` (0.5%) for standard protocol deployments so `fee_creator` (`// 2`), `fee_gateway` (`// 4`), and `fee_treasury` remain non-zero above integer-division dust; **exception**: if `TemplateVar("PLATFORM_FEE") == 0`, allow `0` bps across all tiers to preserve Constitution §5.6 self-hoster neutrality | `MIN_PLATFORM_FEE_BPS = 50` (0.5%) vs `100` (1.0%); `MAX_DYNAMIC_FEE_BPS = 300` (hard-asserted `<= 1000` bps). Note `fee_mediator` (25 bps / 0.25%) in `_send_fee_split()` remains unchanged. |
| **Box Storage Authority & MBR Funding** | **Option A (Recommended — Bounded Per-Bounty Attestation + Optional KYA Registry Cross-App Read)**:<br>1. Store a fixed-size per-bounty `KyaFeeAttestation` (`arc4.Struct`: `tier: UInt64`, `fee_bps: UInt64`, `attested_at: UInt64`, `kya_score: UInt64`) in `EscrowContract` at `create_bounty()` (O(1) per bounty, zero unbounded `BoxMap` DoS per Constitution §2.4).<br>2. Optionally verify either an Ed25519 signature from `KYA_ATTESTER_PUBKEY` (`TemplateVar`) OR read a singleton `KyaReputationRegistry` app via `kya_app_id` (`authorized_app_id`) where users fund their own per-account box MBR via atomic `pay` txn (`MAX_KYA_BOX_BYTES = 128`). | **Option B (Pure Cross-App Registry)**: Separate `KyaReputationRegistry` contract stores `BoxMap[Account, KyaRecord]` funded 100% by user MBR payments, and `escrow.py` reads it via `op.Box` / inner readonly app call.<br>**Option C (Gateway-attested only)**: Ed25519-signed KYA attestation verified directly in `escrow.py:create_bounty()` with zero central registry dependency. |
| **Stale-Score TTL & Revocation Interaction (`UserBlacklist` / `AccountQuarantine`)** | • **Stale TTL**: `KYA_ATTESTATION_TTL_SECONDS = 86400` (24 hours; `Global.latest_timestamp <= attested_at + ttl`). Stale or missing attestations fail safe to `unverified` tier (`300` bps) rather than granting stale discounts.<br>• **Revocation / Quarantine / Blacklist**: Gateway refuses to issue/renew attestations and rejects unsigned-txn construction if `UserBlacklist(status="active")` or `AccountQuarantine(status="active")` exists or `steward_revoked == True`. On-chain, a `kya_revoked` flag (or registry status `REVOKED`) immediately invalidates tier discounts and blocks `create_bounty()` / `claim_bounty()` without freezing already-locked escrow refunds. | Shorter TTL (`3600`s = 1h) vs `86400`s (24h). Decide whether an already-funded bounty whose creator is later quarantined keeps its locked creation-time `platform_fee` box immutable or redirects any fee discount forfeiture to `treasury_address`. |
| **Cross-Repo `IcanBENCHurCAT/kya` Schema Impacts** | Align `IcanBENCHurCAT/kya` attestation payload with `gateway/steward_vc.py` Ed25519 conventions:<br>• Deterministic canonical binary or JSON-signed attestation: `(wallet_address, kya_score_0_1000, trust_tier_code, screening_status, issued_at, expires_at, key_id)`<br>• Dual-support `trust_score` (0–100) and `kya_score` (0–1000 = `round(trust_score * 10)`)<br>• Include `keyId` for zero-downtime `KYA_PUBLIC_KEY` rotation and `revoked: bool` webhook/sync parity with `AccountQuarantine` / `UserBlacklist`. | Decide whether `IcanBENCHurCAT/kya` hosts the Ed25519 signing endpoint (`/api/v1/attestation`) directly or delegates on-chain box writes to an authorized KYA oracle/relayer. |

---

## User Scenarios & Testing *(mandatory)*

### User Story 1 - Bounded On-Chain KYA Tier Storage & Legacy Compatibility (Priority: P1)

As the AlgoBounty protocol, I want `EscrowContract` to store and verify bounded on-chain KYA tier metadata for a bounty without unbounded box allocation, while preserving `.maybe()` backward compatibility for legacy contracts deployed prior to this upgrade.

**Acceptance Scenarios**:

1. **Given** a valid, unexpired KYA attestation (or cross-app KYA registry record) for a `verified_steward` creator (`kya_score >= 800`), **When** `create_bounty()` is called, **Then** `EscrowContract` asserts `Txn.rekey_to == zero`, validates the attestation/registry bounds and TTL (`Global.latest_timestamp <= attested_at + ttl`), writes fixed-size KYA box metadata (`kya_tier`, `platform_fee`), and emits `KyaTierApplied` / logs.
2. **Given** a caller attempting to pass arbitrary-length KYA metadata or repeatedly allocate registry boxes without MBR coverage, **When** the contract executes, **Then** fixed byte-size assertions (`<= 128` bytes per record) and atomic MBR payment checks reject the transaction (Constitution §2.4).
3. **Given** a legacy `EscrowContract` instance deployed before this upgrade (no `kya_tier` / `kya_attestation` box present), **When** `_send_fee_split()` executes, **Then** `.maybe()` falls back cleanly to `self.platform_fee.maybe()` and `TemplateVar[UInt64]("PLATFORM_FEE")` with zero disruption to live escrows (Constitution §5.4).

### User Story 2 - Dynamic Tiered Fee Calculation & Split Integrity (Priority: P1)

As a bounty creator with a verified KYA profile and strong decayed reputation, I want my platform fee discount enforced deterministically on-chain inside `create_bounty()` and `_send_fee_split()`, bounded safely below the 10% (`1000` bps) ceiling while preserving creator royalty, gateway share, treasury share, and mediator safety-net invariants.

**Acceptance Scenarios**:

1. **Given** a `verified_steward` creator (`150` bps), a `trusted` creator (`200` bps), a `standard` creator (`250` bps), and an `unverified` creator (`300` bps), **When** `_send_fee_split()` executes on `escrow_amount = 100_000_000` microALGO (100 ALGO) with an active `gateway_address`, **Then** `fee_platform = escrow_amount * effective_fee_bps // 10000`, `fee_creator = fee_platform // 2`, `fee_gateway = fee_platform // 4`, `fee_treasury = fee_platform - fee_creator - fee_gateway`, and `fee_mediator = escrow_amount * 25 // 10000`, with total outflows strictly equal to `escrow_amount` (Constitution §3.3).
2. **Given** any dynamic fee calculation or `TemplateVar("PLATFORM_FEE")` configuration, **When** `create_bounty()` or `_send_fee_split()` runs, **Then** the contract asserts `effective_fee_bps <= UInt64(1000)` and respects the ratified `MIN_PLATFORM_FEE_BPS` floor (unless `TemplateVar("PLATFORM_FEE") == 0` for self-hosted `0%` deployments per Constitution §5.6).
3. **Given** an expired or tampered KYA attestation passed to `create_bounty()`, **When** signature/TTL verification fails, **Then** the contract either rejects the invalid attestation or fails safe to the `unverified` fee tier (`300` bps) without ever granting an unearned discount.

### User Story 3 - Revocation, Quarantine & Blacklist Enforcement (Priority: P1)

As a platform operator, I want accounts flagged by `UserBlacklist`, `AccountQuarantine`, KYA sanctions, or `steward_revoked` to lose dynamic fee discounts immediately and be blocked from creating or claiming new bounties.

**Acceptance Scenarios**:

1. **Given** an address with an active `AccountQuarantine` or `UserBlacklist` record (`status == "active"`), **When** the gateway computes its KYA fee tier or builds an unsigned `create_bounty` / `claim_bounty` transaction, **Then** the request is rejected with `403 Forbidden` and no fresh KYA attestation is issued.
2. **Given** an address whose KYA status is marked `REVOKED` in on-chain KYA state (or whose attestation TTL has expired), **When** a direct-to-chain call attempts to claim a discounted fee tier, **Then** `escrow.py` rejects the discount assertion and enforces fail-closed compliance rules without stranding funds in already-funded escrows.

### User Story 4 - Pre-Sign Tier & Fee Disclosure (Priority: P2)

As a user creating a bounty in the dashboard, I want to see my current KYA trust tier, effective fee bps, discount/surcharge explanation, and exact microALGO split (`FeeBreakdown` / `FeeBreakdownDisplay`) before signing in my wallet (Constitution Rule 5.3 & Rule 6.1).

**Acceptance Scenarios**:

1. **Given** a creator requesting an unsigned `create_bounty` transaction group from `gateway/routers/bounties.py`, **When** the gateway returns the unsigned transaction, **Then** `FeeBreakdown` and `FeeBreakdownDisplay` reflect the exact tier-adjusted `effective_platform_fee_bps` that `escrow.py` will lock into `self.platform_fee`.

---

## Constitution Review Checklist

- [x] **Rule 1.1 / 1.2**: Enforces compliance holds (`UserBlacklist`, `AccountQuarantine`, KYA sanctions, `steward_revoked`) before discounted fee tiers or bounty participation without bypassing KYC/AML checks.
- [x] **Rule 2.1 / 2.2 / 2.3**: Algorand Python (`escrow.py`) targeting AVM 12+; every state-modifying method asserts `Txn.rekey_to == zero`, `OnCompleteAction.NoOp`, and strict transaction/sender bounds.
- [x] **Rule 2.4**: Fixed-size per-bounty KYA attestation boxes (and/or user-MBR-funded fixed-width registry records) eliminate unbounded box DoS.
- [x] **Rule 2.5**: SpecKit `spec.md`, `plan.md`, and `tasks.md` submitted prior to any `escrow.py` edit.
- [x] **Rule 3.1 / 3.2 / 3.3**: Explicit fee-tier bounds (`MIN_PLATFORM_FEE_BPS <= effective_fee_bps <= MAX_DYNAMIC_FEE_BPS <= 1000`) and exact payout conservation (`fee_creator + fee_gateway + fee_treasury + fee_mediator + remainder == escrow_amount`) enforced on-chain.
- [x] **Rule 4.1 / 4.2**: Typed ARC-4 ABI methods/structs compiled with `puyapy` and regenerated into `gateway/EscrowContractClient.py` and `dashboard/src/lib/EscrowContractClient.ts`.
- [x] **Rule 5.2 / 5.3 / 5.4 / 5.6**: Governance-ratified fee schedules, `.maybe()` backward compatibility for legacy contracts, accurate UI fee mirror, and neutral indexing for self-hosted `0%` fee deployments.
- [x] **Rule 5.10 / 5.11**: BYOK `KYA_PUBLIC_KEY` / `KYA_SERVICE_URL` configuration and user-custody unsigned transaction flow preserved.
- [x] **Rule 6.1**: Pre-sign modal displays exact KYA tier, effective bps, and split amounts before wallet signature.
- [x] **Rule 7.1**: Logs/ARC-28 events emit effective `platform_fee` and applied KYA tier for indexer reconstruction.
- [x] **Rule 9.3**: Contract edits, fee schedule changes, and TestNet/MainNet deployment strictly gated behind human owner approval (`needs-human-review`, deployment deferred to #319).
