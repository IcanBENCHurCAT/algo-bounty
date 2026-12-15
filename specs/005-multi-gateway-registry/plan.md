# Implementation Plan: Multi-Gateway Registry & ARC-28 Event Upgrades

**Branch**: `feat/issue-351-multi-gateway-registry-spec` -> implementation branch after owner approval  
**Date**: 2026-12-15  
**Spec**: [spec.md](./spec.md) | **Issue**: [#351](https://github.com/IcanBENCHurCAT/algo-bounty/issues/351)

## Summary

Replace the single `gateway_address` trust bottleneck in `escrow.py` with a bounded, governance-controlled `gateway_registry`, close all 3 ARC-28 observability gaps from `docs/architecture/arc28-state-audit.md`, regenerate typed ABI clients (`EscrowContractClient.py` / `EscrowContractClient.ts`), and extend `gateway/state_reconstructor.py` to decode typed ARC-28 events while preserving backward compatibility for legacy applications.

## Technical Context

- **Contract Language**: Algorand Python (`algopy`) compiled via `puyapy` targeting AVM 12 (`artifacts/escrow_*.arc56.json`, `artifacts/escrow_*.teal`)
- **Typed Clients**: Regenerated with `algokit-client-generator` (`gateway/EscrowContractClient.py`, `dashboard/src/lib/EscrowContractClient.ts`)
- **State Reconstruction**: Database-less `gateway/state_reconstructor.py` (`algosdk.abi` + Algorand Indexer, zero SQLAlchemy dependency per Rule 5.6 & Rule 5.11)
- **Constraints**:
  - Bounded `MAX_REGISTERED_GATEWAYS = 16` (or ratified cap) to obey Constitution §2.4.
  - `.maybe()` fallback for legacy contracts lacking `gateway_registry` boxes (Constitution §5.4).
  - No TestNet or MainNet deployment until ratified and executed under #319 (Constitution §9.3).

## Planned Architecture Changes

### 1. Smart Contract (`escrow.py`)
- Add constants and bounded storage:
  - `MAX_REGISTERED_GATEWAYS = 16`
  - `GATEWAY_UNREGISTERED = 0`, `GATEWAY_ACTIVE = 1`, `GATEWAY_REVOKED = 2`
  - `self.gateway_count = Box(UInt64, key="gateway_count")`
  - `self.gateway_registry = BoxMap(Account, UInt64, key_prefix=b"gw_reg_")`
- Add ARC-28 event structs (`arc4.Struct`) for core transitions, starting with:
  - `GatewayRegistered(gateway: arc4.Address, metadata_hash: arc4.DynamicBytes)`
  - `GatewayRevoked(gateway: arc4.Address)`
  - `BountyCreated(bounty_id: arc4.DynamicBytes, escrow_amount: arc4.UInt64, platform_fee: arc4.UInt64, treasury_address: arc4.Address, gateway_address: arc4.Address)`
  - `BountyDeleted(bounty_id: arc4.DynamicBytes, creator: arc4.Address)`
- Add `@arc4.abimethod` governance endpoints:
  - `register_gateway(gateway: Account, metadata_hash: Bytes) -> None`: asserts `Txn.rekey_to == zero`, caller == ratified governance/mediator key, `gateway != zero`, `metadata_hash.length <= 64`, `gateway_count < MAX_REGISTERED_GATEWAYS` (when inserting new key), sets `gateway_registry[gateway] = GATEWAY_ACTIVE`, emits `GatewayRegistered`.
  - `revoke_gateway(gateway: Account) -> None`: asserts `Txn.rekey_to == zero`, caller == ratified governance/mediator key, `gateway in gateway_registry`, sets `gateway_registry[gateway] = GATEWAY_REVOKED`, emits `GatewayRevoked`.
- Add helper `_is_gateway_authorized(sender: Account) -> bool`:
  - Checks `gateway_registry.maybe(sender)` == `GATEWAY_ACTIVE`; if `gateway_count` is absent (legacy contract), falls back via `.maybe()` to `sender == self.gateway_address` (unless revoked).
- Update `create_bounty()`, `github_verify()`, `set_github_status()`, `_send_fee_split()`, and `delete_bounty()`:
  - Require active registry status when `gateway_address != zero`; redirect `fee_gateway` to `treasury_address` if revoked.
  - Emit `BountyCreated` (including `platform_fee`) and `BountyDeleted` + `bounty_deleted` tag before close-out.

### 2. Typed Clients & Artifacts
- Compile `escrow.py` via `puyapy` targeting AVM 12 to regenerate `artifacts/` TEAL and ARC-56 JSON.
- Regenerate `gateway/EscrowContractClient.py` and `dashboard/src/lib/EscrowContractClient.ts`.

### 3. Indexer Reconstructor & Gateway Integration
- Update `gateway/state_reconstructor.py` (`METHOD_SIGNATURES` and ARC-28 event decoders) to parse `BountyCreated`, `BountyDeleted`, `GatewayRegistered`, and `GatewayRevoked` events while continuing to support legacy raw log tags (`b"bounty_created"`, etc.) for historical apps.
- Update `gateway/routers/admin.py` / `gateway/algod_client.py` (unsigned transaction helpers) if owner chooses per-contract vs shared registry management.

### 4. Verification & Rollback Plan
- Compile `escrow.py` with `puyapy` cleanly (zero warnings/errors, AVM 12 opcode budget check).
- Add unit and sandbox tests covering: registry capacity cap, unauthorized registration rejection, immediate revocation blocking `github_verify`/`set_github_status`, revoked fee redirect to treasury, legacy `.maybe()` compatibility, and log-only `state_reconstructor.py` recovery post-`delete_bounty()`.
- **Rollback**: Because existing deployed contracts are immutable and legacy `.maybe()` fallbacks remain preserved, rolling back only requires keeping `ESCROW_TEMPLATE_APP_ID` pointed at the prior verified template App ID without touching active escrows.
