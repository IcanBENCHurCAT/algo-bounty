# Implementation Plan: On-Chain KYA Box Storage & Dynamic Fee Tiers

**Branch**: `docs/issue-350-kya-box-storage-dynamic-fees-spec` -> implementation branch after owner approval  
**Date**: 2026-12-17  
**Spec**: [spec.md](./spec.md) | **Issue**: [#350](https://github.com/IcanBENCHurCAT/algo-bounty/issues/350) (Slice 2)

## Summary

Implement on-chain KYA trust-tier storage/attestation verification and karma-based dynamic platform fee tiers in `escrow.py`, regenerate typed ABI clients (`gateway/EscrowContractClient.py`, `dashboard/src/lib/EscrowContractClient.ts`), wire dynamic fee calculation and `FeeBreakdown` pre-sign disclosures in `gateway/` and `dashboard/`, and coordinate the `IcanBENCHurCAT/kya` attestation payload contract before any TestNet/MainNet deployment (#319).

## Technical Context

- **Contract Language**: Algorand Python (`algopy`) compiled via `puyapy` targeting AVM 12 (`artifacts/escrow_*.arc56.json`, `artifacts/escrow_*.teal`)
- **Typed Clients**: Regenerated with `algokit-client-generator` (`gateway/EscrowContractClient.py`, `dashboard/src/lib/EscrowContractClient.ts`)
- **Gateway / Reputation**: Python 3.12+ FastAPI (`gateway/reputation.py`, `gateway/steward_vc.py`, `gateway/algod_client.py`, `gateway/routers/bounties.py`, `gateway/schemas.py`, `gateway/worker.py`)
- **Cross-Repo Dependency**: `IcanBENCHurCAT/kya` attestation/signing schema (Ed25519 key rotation via `KYA_PUBLIC_KEY` / `keyId`)
- **Constraints**:
  - Bounded fixed-size boxes / self-funded MBR (Constitution §2.4).
  - `.maybe()` backward compatibility for legacy contracts lacking KYA boxes (Constitution §5.4).
  - Hard 10% (`1000` bps) on-chain ceiling and ratified fee floor (preserve `0%` self-hosted override per Constitution §5.6).
  - No TestNet or MainNet deployment until ratified and executed under #319 (Constitution §9.3).

## Planned Architecture Changes

### 1. Smart Contract (`escrow.py`)
- Define bounded fixed-size KYA types and constants (exact values per owner ratification):
  - `KYA_TIER_UNVERIFIED = 0`, `KYA_TIER_STANDARD = 1`, `KYA_TIER_TRUSTED = 2`, `KYA_TIER_VERIFIED_STEWARD = 3`
  - `MIN_PLATFORM_FEE_BPS` (ratified floor, e.g. `100` or `50`, bypassed only when `TemplateVar("PLATFORM_FEE") == 0`)
  - `MAX_DYNAMIC_FEE_BPS` (ratified ceiling, e.g. `300`, always asserted `<= 1000`)
  - `KYA_ATTESTATION_TTL_SECONDS` (ratified TTL, e.g. `86400`)
  - Fixed-size box `self.kya_tier = Box(UInt64, key="kya_tier")` and/or `KyaAttestation` `arc4.Struct` (`tier: arc4.UInt64`, `kya_score: arc4.UInt64`, `attested_at: arc4.UInt64`, `fee_bps: arc4.UInt64`), keeping per-bounty box growth strictly O(1).
- Update `create_bounty()` (`escrow.py:205-275`):
  - Accept ratified KYA attestation / cross-app `authorized_app_id` proof parameter(s).
  - Verify `Txn.rekey_to == zero`, verify attestation signature (via `op.ed25519verify` against ratified `KYA_ATTESTER_PUBKEY` `TemplateVar`) or cross-app registry lookup, and assert `Global.latest_timestamp <= attested_at + KYA_ATTESTATION_TTL_SECONDS` when claiming any tier above `UNVERIFIED`.
  - Compute/validate `effective_fee_bps` from the ratified tier table, assert `effective_fee_bps <= UInt64(1000)` (and `>= MIN_PLATFORM_FEE_BPS` when `TemplateVar("PLATFORM_FEE") > 0`), and persist `self.platform_fee.value = effective_fee_bps` and `self.kya_tier.value = tier`.
  - Emit deterministic log/event recording `effective_fee_bps` and `kya_tier` alongside `bounty_created`.
- Verify `_send_fee_split()` (`escrow.py:150-199`):
  - Continue reading `pf_val, pf_exists = self.platform_fee.maybe()` with `TemplateVar[UInt64]("PLATFORM_FEE")` fallback so legacy contracts remain 100% compatible (Constitution §5.4).
  - Preserve `fee_creator = fee_platform // 2`, `fee_gateway = fee_platform // 4` (when active `gateway_address != zero`), `fee_treasury = fee_platform - fee_creator - fee_gateway`, and `fee_mediator = escrow_amount * 25 // 10000`.
- Optional singleton `KyaReputationRegistry` (if Owner selects Option B over Option A/C):
  - Fixed-width `BoxMap(Account, KyaRecord, key_prefix=b"kya_")` with atomic user-paid box MBR, admin/oracle update guard, and `revoke_kya_record()` method.

### 2. Typed Clients & Artifacts
- Compile `escrow.py` with `puyapy` targeting AVM 12 (`gateway/algod_client.py:compile_escrow_contract` + `artifacts/`).
- Regenerate `gateway/EscrowContractClient.py` and `dashboard/src/lib/EscrowContractClient.ts`.

### 3. Gateway, Worker & Cross-Repo KYA Wiring
- `gateway/reputation.py`:
  - Add `resolve_kya_fee_tier(db, agent)` mapping `compute_unified_trust_profile()` output (`trust_tier`, `trust_score`, `screening`, `steward`, `AccountQuarantine`, `UserBlacklist`) to `(kya_tier, effective_fee_bps)`.
  - Enforce fail-closed rejection when `UserBlacklist(status="active")`, `AccountQuarantine(status="active")`, `screening.status == "blocked"`, or `steward_revoked == True`.
- `gateway/steward_vc.py` & `IcanBENCHurCAT/kya`:
  - Add signed KYA attestation fetcher/verifier with `keyId` support and `KYA_ATTESTATION_TTL_SECONDS` enforcement.
- `gateway/routers/bounties.py` & `gateway/schemas.py`:
  - Replace hardcoded `200` bps assumptions (`lines 558, 834`) with the resolved `effective_platform_fee_bps`.
  - Extend `FeeBreakdown` and `FeeBreakdownDisplay` to include `platform_fee_bps`, `kya_tier`, and `fee_tier_label` so users see exact pre-sign fees (Constitution §5.3 & §6.1).
- `gateway/algod_client.py` & `gateway/worker.py`:
  - Include `kya_tier` box reference where needed in box-ref lists and sync `kya_tier` alongside `read_box_uint64(app_id, "platform_fee")` in `gateway/worker.py:117`.
- `gateway/state_reconstructor.py`:
  - Decode `platform_fee` and `kya_tier` creation logs/events cleanly.

### 4. Dashboard Pre-Sign & Profile UX
- Update bounty creation form and pre-sign transaction confirmation modal in `dashboard/` to display the creator's KYA trust tier, effective fee bps vs standard 2.0% baseline, and exact microALGO splits prior to wallet signing (Constitution §6.1).

### 5. Verification & Rollback Plan
- Compile `escrow.py` via `puyapy` (AVM 12) and verify opcode/byte budgets.
- Add unit & sandbox contract tests covering: each fee tier (`150/200/250/300` bps), hard `1000` bps ceiling assertion, `0%` self-hoster override, expired/invalid attestation rejection or fallback, `UserBlacklist`/`AccountQuarantine` blocking, fee-split conservation invariant, and legacy `.maybe()` compatibility.
- **Rollback**: Existing deployed bounties are immutable and keep their stored `self.platform_fee` box; rolling back only requires keeping `ESCROW_TEMPLATE_APP_ID` pointed at the prior verified template App ID and disabling the feature flag (`ENABLE_DYNAMIC_KYA_FEES=false`) in gateway config (Constitution §16.1).
