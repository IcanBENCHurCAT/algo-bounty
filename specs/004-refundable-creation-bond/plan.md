# Implementation Plan: On-Chain Refundable Bounty Creation Bond

**Branch**: `feat/issue-349-creation-bond-spec` -> implementation branch after approval  
**Date**: 2026-12-12  
**Spec**: [spec.md](./spec.md) | **Issue**: [#349](https://github.com/IcanBENCHurCAT/algo-bounty/issues/349)

## Summary

Add an on-chain refundable ALGO creation bond to `escrow.py` to harden bounty creation and HITM review against spam and creator abuse, regenerate typed ABI clients (`EscrowContractClient.py` / `EscrowContractClient.ts`), update gateway unsigned-transaction builders and pre-sign disclosures, and verify locally in Algorand sandbox before any TestNet/MainNet deployment (#319).

## Technical Context

- **Contract Language**: Algorand Python (`algopy`) compiled via `puyapy` targeting AVM 12 (`artifacts/escrow_*.arc56.json`, `artifacts/escrow_*.teal`)
- **Typed Clients**: Regenerated with `algokit-client-generator` (`gateway/EscrowContractClient.py`, `dashboard/src/lib/EscrowContractClient.ts`)
- **Gateway / Frontend**: Python 3.12+ FastAPI (`gateway/algod_client.py`, `gateway/routers/bounties.py`, `gateway/schemas.py`) and Next.js (`dashboard/src/`)
- **Constraints**:
  - Must maintain backward compatibility via `.maybe()` for legacy contracts lacking `creation_bond` boxes (Rule 5.4).
  - Must cover inner-transaction fees (`fee=0` inner txns funded by caller group budget).
  - No TestNet or MainNet deployment until ratified and executed under #319 (Rule 9.3).

## Planned Architecture Changes

### 1. Smart Contract (`escrow.py`)
- Add template variables (or explicit ABI parameters, pending owner approval):
  - `CREATION_BOND_BPS` (default `1000` = 10%)
  - `MIN_CREATION_BOND` (default `2_000_000` microALGO = 2 ALGO)
  - `MAX_CREATION_BOND` (default `50_000_000` microALGO = 50 ALGO)
- Add bounded box storage:
  - `self.creation_bond = Box(UInt64, key="creation_bond")`
  - `self.bond_status = Box(UInt64, key="bond_status")` (`0=NONE`, `1=LOCKED`, `2=REFUNDED`, `3=FORFEITED`)
- Add helper `_compute_required_bond(escrow_amount: UInt64) -> UInt64` and `_verify_creation_bond_funding(...)`:
  - Verify atomic funding covers `escrow_amount + creation_bond` (single `pay` txn for ALGO bounties, or `pay` + `axfer` for ASA bounties) with strict receiver and amount assertions.
- Add idempotent settlement helper `_settle_creation_bond(forfeit: bool)`:
  - Guard with `bond_val, exists = self.creation_bond.maybe()` and `status == UInt64(1)` so legacy bounties (`not exists`) remain unaffected and double-payout is impossible.
  - Refund to `creator_address` (`bond_status = 2`, log `creation_bond_refunded`) on `approve_work`, `claim_abandoned`, `auto_resolve_creator_win`, `resolve_dispute("creator_win")`, `vote_dispute` consensus `2`, and (if ratified) `timeout_dispute` / `SPLIT`.
  - Forfeit to ratified recipient (`bond_status = 3`, log `creation_bond_forfeited`) on `resolve_dispute("agent_win")`, `vote_dispute` consensus `1`, and `auto_release()`.

### 2. Typed Clients & Artifacts
- Compile `escrow.py` via `puyapy` to regenerate `artifacts/` TEAL and ARC-56 JSON.
- Regenerate `gateway/EscrowContractClient.py` and `dashboard/src/lib/EscrowContractClient.ts`.

### 3. Gateway & Dashboard Integration
- Update `gateway/algod_client.py` and `gateway/routers/bounties.py` transaction builders to include `creation_bond` in unsigned group payloads and increase caller fee padding for the extra inner payment transaction.
- Extend pre-sign `FeeBreakdown` / `FeeBreakdownDisplay` in `gateway/schemas.py` and `dashboard/src/` to display `creation_bond` and refund/forfeiture terms explicitly prior to wallet signing (Constitution Rule 6.1).
- Update `gateway/state_reconstructor.py` (from #351) to decode `creation_bond_locked`, `creation_bond_refunded`, and `creation_bond_forfeited` logs.

### 4. Verification Plan
- Compile with `puyapy` cleanly (zero compiler warnings/errors, AVM opcode budget check).
- Add AVM/unit tests covering: bond calculation bounds, ALGO + ASA funding rejection when bond is short, full refund paths, forfeiture paths, idempotent double-settle guard, and legacy `.maybe()` compatibility.
- Verify `gateway` and `dashboard` test suites pass locally in `sandbox` before requesting final deployment under #319.
