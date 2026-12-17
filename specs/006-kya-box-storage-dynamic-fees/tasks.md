# Tasks: On-Chain KYA Box Storage & Dynamic Fee Tiers

**Input**: Design documents from `/specs/006-kya-box-storage-dynamic-fees/`  
**Issue**: [#350](https://github.com/IcanBENCHurCAT/algo-bounty/issues/350) (Slice 2; consolidates #178 & #181)

## Phase 1: Specification & Owner Ratification (`needs-human-review`)

- [x] T001 Draft `spec.md`, `plan.md`, and `tasks.md` in `specs/006-kya-box-storage-dynamic-fees/`
- [ ] T002 Owner ratifies fee tier thresholds/bps schedule, minimum fee floor, box storage authority & MBR model, stale TTL / quarantine revocation policy, and `IcanBENCHurCAT/kya` attestation schema

## Phase 2: Cross-Repo `kya-service` & Smart Contract (`escrow.py`)

- [ ] T003 Coordinate `IcanBENCHurCAT/kya` signed attestation endpoint/schema (`wallet_address`, `kya_score`, `trust_tier`, `issued_at`, `expires_at`, `keyId`, Ed25519 signature)
- [ ] T004 Add bounded fixed-size KYA box storage (`kya_tier` / `KyaAttestation` struct) and TTL/signature or cross-app registry verification in `escrow.py:create_bounty()` with `Txn.rekey_to == zero` guards
- [ ] T005 Enforce ratified dynamic fee bounds (`MIN_PLATFORM_FEE_BPS <= effective_fee_bps <= MAX_DYNAMIC_FEE_BPS <= 1000`, preserving `0%` when `PLATFORM_FEE == 0`) and `.maybe()` legacy fallback in `escrow.py:_send_fee_split()`
- [ ] T006 Compile `escrow.py` with `puyapy` (AVM 12) and regenerate `artifacts/`, `gateway/EscrowContractClient.py`, and `dashboard/src/lib/EscrowContractClient.ts`

## Phase 3: Gateway, Worker & Dashboard Integration

- [ ] T007 Add `resolve_kya_fee_tier()` in `gateway/reputation.py` enforcing `UserBlacklist`, `AccountQuarantine`, `steward_revoked`, and screening blocks before issuing or applying fee discounts
- [ ] T008 Update `gateway/routers/bounties.py`, `gateway/schemas.py`, and `gateway/algod_client.py` to compute tier-adjusted `platform_fee`, populate `FeeBreakdown` / `FeeBreakdownDisplay`, and attach KYA attestation args/boxes
- [ ] T009 Sync `kya_tier` and `platform_fee` in `gateway/worker.py` and `gateway/state_reconstructor.py`
- [ ] T010 Surface KYA tier, effective fee bps, and exact split breakdown in `dashboard/` pre-sign confirmation modal (Constitution §5.3 & §6.1)

## Phase 4: Verification & Gated Deployment

- [ ] T011 Write unit & sandbox contract tests covering all fee tiers, 1000 bps cap, `0%` self-hoster override, expired/forged attestations, blacklist/quarantine rejection, split conservation, and legacy `.maybe()` fallback
- [ ] T012 Run `pytest tests/ -q`, `pytest gateway/tests/ -q`, and `dashboard/` typecheck/lint/test/build
- [ ] T013 Defer TestNet/MainNet contract deployment and `IcanBENCHurCAT/kya` production rollout to #319 / owner-authorized release workflow (Constitution §9.3)
