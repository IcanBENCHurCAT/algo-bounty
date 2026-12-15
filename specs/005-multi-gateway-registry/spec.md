# Feature Specification: Multi-Gateway Registry & ARC-28 Event Upgrades

**Feature Branch**: `feat/issue-351-multi-gateway-registry-spec`  
**Created**: 2026-12-15  
**Status**: Draft — Pending Owner Approval (`needs-human-review`)  
**Issue**: [#351](https://github.com/IcanBENCHurCAT/algo-bounty/issues/351) (Slice 2; Slice 1 indexer state reconstruction & ARC-28 audit merged in PR [#366](https://github.com/IcanBENCHurCAT/algo-bounty/pull/366))

## Context & Problem Statement

Slice 1 (PR #366) delivered `gateway/state_reconstructor.py` and `docs/architecture/arc28-state-audit.md` so on-chain bounty state can be reconstructed directly from Algorand Indexer transactions without PostgreSQL. However, `EscrowContract` (`escrow.py`) still hard-binds each bounty to a single `self.gateway_address` box (lines 81, 169, 260, 845, 873), preventing third-party or backup gateways from rotating keys, handling failover for `github_verify()` / `set_github_status()`, or operating a decentralized multi-gateway network.

Additionally, `docs/architecture/arc28-state-audit.md` identified 3 contract observability gaps in `escrow.py` that prevent 100% self-contained ARC-28 log-only reconstruction once a bounty contract is deleted:
1. `delete_bounty()` (`escrow.py:955-969`) emits no log event prior to closing out.
2. Contract transitions emit untyped raw `log(Bytes(...))` tags rather than typed ARC-28 `arc4.emit(...)` event structs.
3. `platform_fee` (`TemplateVar`) is stored only in `self.platform_fee` box storage and is not logged at `create_bounty()` time.

Per Constitution §2.5 and §9.3, modifying `escrow.py` requires an approved SpecKit specification (`spec.md` -> `plan.md` -> `tasks.md`) and explicit human owner approval before implementation and before any TestNet/MainNet deployment (deferred to #319).

---

## Owner Parameter & Governance Decisions Required (`HUMAN REVIEW REQUIRED`)

Before implementing `escrow.py`, owner ratification is required on the following governance, registry, and ABI parameters:

| Parameter / Decision | Proposed Default | Alternatives / Notes |
| :--- | :--- | :--- |
| **Registry Authority (`register_gateway` / `revoke_gateway`)** | Phase 1: `mediator_data.address` (or dedicated `registry_admin` `TemplateVar` / multisig); Phase 2/3: governance DAO application address per Constitution §5.2 & §5.5 | Separate `GATEWAY_REGISTRY_ADMIN` `TemplateVar` vs reusing `mediator` box address |
| **Bounded Registry Capacity (`MAX_REGISTERED_GATEWAYS`)** | `16` active entries (`BoxMap[Account, UInt64]` + bounded active count `gateway_count: UInt64`) | `8` or `32` entries; bounded cap required by Constitution §2.4 to prevent DoS / MBR exhaustion |
| **Gateway Status & Revocation Semantics** | `0 = UNREGISTERED`, `1 = ACTIVE`, `2 = REVOKED`; `revoke_gateway()` immediately blocks `github_verify()` / `set_github_status()` and suppresses gateway fee share (`fee_gateway -> fee_treasury`), while active bounties remain payable/completable via HITM or direct-to-chain fallback (Constitution §5.11) | Also allow creator/mediator emergency gateway reassignment on live bounties vs registry-wide authorization |
| **Gateway Fee Routing (`_send_fee_split`)** | If `gateway_address != zero` AND gateway is `ACTIVE` in registry -> 25% of `platform_fee` to `gateway_address`; if `REVOKED` -> redirect `fee_gateway` share to `treasury_address` | Keep original bounty `gateway_address` fee immutable at creation unless explicitly slashed |
| **ARC-28 Event Migration Strategy** | Dual-emit typed `arc4.emit(...)` events alongside existing legacy `log(Bytes(...))` tags for one transition cycle, add `bounty_deleted` log in `delete_bounty()`, and include `platform_fee` in `BountyCreated` event | Pure ARC-28 `arc4.emit(...)` only (breaking change for legacy log parsers) |
| **Dedicated Registry App vs In-Contract Registry** | Support both: optional global `GatewayRegistry` app lookup via `gateway_registry_app_id` box/TemplateVar OR per-app bounded registry with `.maybe()` fallback to legacy `self.gateway_address` (Constitution §5.4) | Per-app `BoxMap` only vs singleton global `GatewayRegistry` contract |

---

## User Scenarios & Testing *(mandatory)*

### User Story 1 - Governance Registration & Immediate Revocation of Gateways (Priority: P1)

As the AlgoBounty governance/admin key, I want to register authorized gateway operator addresses up to a bounded cap (`MAX_REGISTERED_GATEWAYS`) and revoke a compromised or misbehaving gateway immediately so no single gateway represents a centralized bottleneck or unrevokable privileged key.

**Acceptance Scenarios**:

1. **Given** an authorized admin/governance caller and fewer than `MAX_REGISTERED_GATEWAYS` entries, **When** `register_gateway(gateway, metadata_hash)` is invoked, **Then** the contract validates `Txn.rekey_to == zero` and `gateway != zero`, records status `1 (ACTIVE)` in bounded box storage, increments `gateway_count`, and emits `GatewayRegistered(gateway, metadata_hash)`.
2. **Given** `gateway_count == MAX_REGISTERED_GATEWAYS`, **When** `register_gateway(...)` is called for a new address, **Then** the transaction fails with an assertion (`Gateway registry capacity reached`) without bloating box storage.
3. **Given** an `ACTIVE` gateway and an unauthorized non-admin caller, **When** `register_gateway` or `revoke_gateway` is called, **Then** the assertion fails immediately (`Unauthorized registry operation`).
4. **Given** a `REVOKED` gateway, **When** that gateway calls `github_verify()` or `set_github_status()`, **Then** the call is rejected immediately even if the bounty was created prior to revocation.

### User Story 2 - Failover & Multi-Gateway Verification Without Locking Active Bounties (Priority: P1)

As a bounty creator or contributor, I want any active registered gateway (or fallback HITM / direct-to-chain path per Constitution §5.11) to remain available if a primary gateway goes offline or is revoked, so funds in escrow are never stranded.

**Acceptance Scenarios**:

1. **Given** a bounty created with gateway `G1` while `G2` is also `ACTIVE` in the registry, **When** `G1` is revoked or offline, **Then** `G2` (when registry-authorized) can execute `github_verify()` / `set_github_status()`, or the creator/worker can complete/dispute via HITM without gateway lock-in.
2. **Given** a legacy bounty instance deployed prior to this upgrade (no `gateway_registry` box present), **When** `_is_authorized_gateway()` or `_send_fee_split()` runs, **Then** `.maybe()` falls back cleanly to `self.gateway_address` (Constitution §5.4).

### User Story 3 - Complete ARC-28 Self-Contained Event Logging (Priority: P2)

As an indexer operator running `gateway/state_reconstructor.py`, I want `delete_bounty()` to emit a deletion event, `create_bounty()` to log `platform_fee`, and lifecycle methods to emit typed ARC-28 `arc4.emit(...)` structs so full bounty telemetry survives contract deletion without box queries (Constitution Rule 7.1).

**Acceptance Scenarios**:

1. **Given** a closed bounty, **When** `delete_bounty()` executes, **Then** the contract emits `bounty_deleted` / `BountyDeleted(bounty_id, creator)` before sweeping remaining ALGO to `creator_address`.
2. **Given** a newly created bounty with `PLATFORM_FEE = 200`, **When** `create_bounty()` succeeds, **Then** the emitted `BountyCreated` ARC-28 event includes `bounty_id`, `escrow_amount`, `platform_fee`, `treasury_address`, and `gateway_address`.
3. **Given** `gateway/state_reconstructor.py` parsing transactions from the upgraded contract, **When** reconstructing an application after `delete_bounty()`, **Then** `platform_fee` and deletion metadata are 100% reconstructed from transaction logs alone with zero SQLAlchemy/PostgreSQL dependency.

---

## Constitution Review Checklist

- [x] **Rule 1.1 / 1.2**: Supports revoking sanctioned/compromised gateway operators immediately without bypassing KYC/AML checks.
- [x] **Rule 2.1 / 2.2 / 2.3**: Algorand Python (`escrow.py`) targeting AVM 12+; every method asserts `Txn.rekey_to == zero`, `OnCompleteAction`, and strict caller authorization.
- [x] **Rule 2.4**: Strict `MAX_REGISTERED_GATEWAYS` cap prevents unbounded box allocation / MBR DoS.
- [x] **Rule 2.5**: SpecKit `spec.md`, `plan.md`, and `tasks.md` submitted prior to contract changes.
- [x] **Rule 3.1 / 3.2 / 3.3**: Explicit gateway state transitions (`0 = UNREGISTERED`, `1 = ACTIVE`, `2 = REVOKED`) verified prior to privileged verification or fee splits.
- [x] **Rule 4.1 / 4.2**: Typed ARC-4 ABI methods and ARC-28 structs compiled with `puyapy` and regenerated via `algokit-client-generator`.
- [x] **Rule 5.2 / 5.4 / 5.5**: Registry administration restricted to authorized governance/mediator key with `.maybe()` backward compatibility for legacy contracts.
- [x] **Rule 5.6 / 5.11**: Indexer reconstruction remains database-less and fee-neutral; revoked/offline gateways never strand direct-to-chain user custody.
- [x] **Rule 7.1**: Closes all 3 `arc28-state-audit.md` observability gaps (`delete_bounty`, `platform_fee` creation log, typed `arc4.emit`).
- [x] **Rule 9.3**: Contract edits and deployment strictly gated behind human owner review (`needs-human-review`), with TestNet/MainNet deployment deferred to #319.
