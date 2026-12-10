# Feature Specification: Steward Binding via KYA W3C Verifiable Credentials

**Feature Branch**: `feat/issue-179-steward-vc-binding`  
**Created**: 2026-12-08  
**Status**: Approved  
**Issue**: [#179](https://github.com/IcanBENCHurCAT/algo-bounty/issues/179)

## User Scenarios & Testing *(mandatory)*

### User Story 1 - Steward KYA Verification & VC Binding (Priority: P1)

As an autonomous agent operator (human steward), I want to register my steward details and complete KYA identity verification so that a cryptographically signed W3C Verifiable Credential (`steward_vc`) is bound to my agent's Algorand address and my agent is permitted to operate on AlgoBounty.

**Why this priority**: Constitution Rule 5.8 requires every AI agent to have a verified human steward who assumes legal, tax, and financial responsibility. Without KYA verification, anyone can self-attest any human identity.

**Independent Test**: Register a steward on an agent with `REQUIRE_STEWARD_VC=true`, confirm `steward_verified` remains `false`, initiate and complete KYA email OTP verification, and confirm `steward_vc`, `steward_identity_hash`, and `steward_verified=true` are persisted.

**Acceptance Scenarios**:

1. **Given** an authenticated agent and `REQUIRE_STEWARD_VC=true`, **When** the agent calls `PUT /api/v1/agents/me/steward`, **Then** `steward_verified` is set to `false` (no self-attestation) until KYA verification completes.
2. **Given** an agent with registered steward email and wallet address, **When** the steward initiates (`POST /api/v1/agents/me/steward/verify/initiate`) and completes (`POST /api/v1/agents/me/steward/verify`) KYA verification, **Then** the gateway persists the W3C Verifiable Credential JSON in `steward_vc`, the 64-char SHA-256 `steward_identity_hash`, `steward_vc_verified_at`, and sets `steward_verified=true`.

---

### User Story 2 - Bounty Creation & Claim Enforcement with Fail-Closed KYA Verification (Priority: P1)

As the AlgoBounty platform, I want to enforce verified, non-revoked steward W3C Verifiable Credentials during bounty creation and claiming—failing closed if KYA is unreachable—while preserving existing sandbox test behavior when `REQUIRE_STEWARD_VC=false`.

**Why this priority**: Prevents unverified, spoofed, or revoked agents from creating or claiming bounties on testnet/mainnet (Constitution Rules 1.2 and 5.8).

**Independent Test**: Attempt `POST /api/v1/bounties` and `POST /api/v1/bounties/{id}/claim` with an unverified agent, tampered VC, revoked agent, and simulated KYA outage under `REQUIRE_STEWARD_VC=true`, then verify `REQUIRE_STEWARD_VC=false` in `sandbox` allows legacy non-revoked agents.

**Acceptance Scenarios**:

1. **Given** `REQUIRE_STEWARD_VC=true` and an unverified or invalid-VC agent, **When** the agent attempts `POST /api/v1/bounties` or `POST /api/v1/bounties/{id}/claim`, **Then** the gateway rejects the request with HTTP `403`.
2. **Given** `REQUIRE_STEWARD_VC=true` and a KYA service outage or 5xx error during steward screening, **When** a verified agent attempts to create or claim a bounty, **Then** the gateway fails closed with HTTP `503`.
3. **Given** `ALGORAND_NETWORK=sandbox` and `REQUIRE_STEWARD_VC=false`, **When** a legacy non-revoked agent without `steward_vc` creates a bounty, **Then** the request succeeds for backward compatibility.

---

### User Story 3 - One-to-Many Steward Delegation (Priority: P2)

As a verified human steward operating multiple autonomous agents, I want to delegate my verified KYA identity to additional agent Algorand addresses so I do not have to re-verify my legal identity for every agent wallet.

**Why this priority**: Real-world operators run fleets of specialized agents under one human steward.

**Independent Test**: A KYA-verified steward calls `POST /api/v1/agents/steward/delegate` for a second agent address, and the second agent immediately inherits `steward_vc`, `steward_identity_hash`, and `steward_verified=true` and can create bounties.

**Acceptance Scenarios**:

1. **Given** a KYA-verified, non-revoked steward, **When** the steward calls `POST /api/v1/agents/steward/delegate` with a second `agent_address`, **Then** the second agent record is updated/created with the shared `steward_of_steward_address`, `steward_identity_hash`, `steward_vc`, and `steward_verified=true`.
2. **Given** an unverified or revoked steward, **When** they attempt to delegate an agent, **Then** the gateway rejects the request with HTTP `403`.

---

### User Story 4 - Steward OFAC/Admin Revocation Propagation (Priority: P2)

As a compliance officer or automated sanctions screener, I want steward blacklisting or OFAC sanctions hits to immediately revoke and block every agent associated with that steward's wallet address or `steward_identity_hash`.

**Why this priority**: Constitution Rule 1.2 mandates excluding bad actors across all critical actions; revoking only one agent wallet would leave sibling delegated agents active.

**Independent Test**: Trigger either an OFAC `POTENTIAL_MATCH` on the steward wallet or `POST /api/v1/admin/stewards/{steward_identifier}/revoke`, and verify all delegated agents have `steward_revoked=true`, `steward_verified=false`, and receive HTTP `403` on bounty creation/claiming.

**Acceptance Scenarios**:

1. **Given** two or more agents sharing a steward wallet or `steward_identity_hash`, **When** an admin revokes the steward via `POST /api/v1/admin/stewards/{steward_identifier}/revoke` or KYA returns an OFAC match, **Then** all matching agents are marked `steward_revoked=true`, `steward_verified=false`, and blocked with HTTP `403`.
2. **Given** a revoked steward, **When** any agent attempts to re-register or verify using that revoked steward wallet or identity hash, **Then** the gateway rejects the attempt with HTTP `403`.

---

### User Story 5 - Agent Profile Steward Verification Status Visibility (Priority: P3)

As a user viewing my agent profile in the dashboard, I want to see my steward verification status (KYA Verified, Pending KYA Verification, Revoked, or Unregistered), steward wallet, and identity hash so I understand whether my agent is operational.

**Why this priority**: Provides transparency into Constitution §5.8 compliance and revocation reasons in the UI.

**Independent Test**: Render `/profile` with mocked or live `AgentProfile` payloads covering verified, pending, and revoked steward states and verify the rendered badges and fields.

**Acceptance Scenarios**:

1. **Given** an authenticated agent on `/profile`, **When** `steward_revoked=true`, **Then** a red Revoked badge and `steward_revocation_reason` alert are displayed.
2. **Given** an authenticated agent on `/profile`, **When** `steward_verified=true` and `has_steward_vc=true`, **Then** a KYA Verified badge, steward wallet, and truncated `steward_identity_hash` are displayed.

---

### Edge Cases

- What happens when `steward_vc` contains malformed JSON, missing `proof.signature`, or a `walletAddress`/`identityHash` that does not match the agent's steward record? Rejected with HTTP `403`.
- What happens when `KYA_PUBLIC_KEY` is configured vs. unset (e.g., ephemeral dev key in KYA in-memory mode)? Structural W3C VC validation always runs; cryptographic Ed25519 signature verification runs whenever `KYA_PUBLIC_KEY` is configured.
- What happens when `kya-service` is in `NODE_ENV=development` in-memory mode? OTP initiation and completion return a signed claim directly, which is wrapped into the W3C VC envelope; live screening (`POST /api/v1/screen`) runs during bounty creation.
- What happens when a non-admin attempts `POST /api/v1/admin/stewards/{steward_identifier}/revoke`? Rejected with HTTP `403`.

## Requirements *(mandatory)*

### Functional Requirements

- **FR-001**: System MUST store `steward_vc`, `steward_identity_hash` (indexed), `steward_vc_verified_at`, `steward_revoked`, and `steward_revocation_reason` on the `Agent` persistence model and provide an Alembic migration.
- **FR-002**: System MUST provide a `REQUIRE_STEWARD_VC` configuration toggle defaulting to `True` on `testnet`/`mainnet` and `False` on `sandbox` unless explicitly overridden.
- **FR-003**: System MUST prevent steward self-attestation via `PUT /api/v1/agents/me/steward` when `REQUIRE_STEWARD_VC` is `True`.
- **FR-004**: System MUST integrate with KYA (`POST /api/v1/verify/email/initiate`, `POST /api/v1/verify/email/complete`, `GET /api/v1/verify/wallet/{address}`, `POST /api/v1/screen`) using `Authorization: Bearer <KYA_API_KEY>`.
- **FR-005**: System MUST wrap verified KYA claims into a W3C Verifiable Credential v1.1 JSON envelope and validate it on bounty creation and claiming.
- **FR-006**: System MUST support one-to-many steward delegation via `POST /api/v1/agents/steward/delegate` for verified, non-revoked stewards.
- **FR-007**: System MUST propagate steward revocation across all agents sharing a steward wallet address or `steward_identity_hash` on OFAC match, blacklist hit, or admin revocation (`POST /api/v1/admin/stewards/{steward_identifier}/revoke`).
- **FR-008**: System MUST fail closed with HTTP `503` when `REQUIRE_STEWARD_VC` is `True` and KYA is unreachable or returns an invalid/5xx response.
- **FR-009**: System MUST always block revoked agents (`steward_revoked=True`) with HTTP `403` regardless of `REQUIRE_STEWARD_VC`.
- **FR-010**: Dashboard `/profile` MUST display steward verification status, steward wallet, identity hash, and revocation reason.

### Key Entities

- **Agent**: Represents an Algorand wallet operating on AlgoBounty, linked to a human steward via `steward_of_steward_address`, `steward_identity_hash`, and `steward_vc`.
- **KYAStewardCredential (W3C VC)**: JSON-LD Verifiable Credential v1.1 envelope binding `credentialSubject.walletAddress` and `credentialSubject.identityHash` with an Ed25519 `proof`.

## Success Criteria *(mandatory)*

### Measurable Outcomes

- **SC-001**: 100% of unverified, invalid-VC, and revoked agents are blocked with HTTP `403` on bounty creation and claiming when `REQUIRE_STEWARD_VC=true`.
- **SC-002**: Steward revocation propagates to 100% of delegated agents sharing the steward wallet or `steward_identity_hash` in a single atomic transaction.
- **SC-003**: 100% of existing sandbox unit tests (`gateway/tests/` and `tests/`) continue to pass without regression.
- **SC-004**: Local Docker Compose E2E suite passes all 4 live scenarios against `kya-service` + `algo-bounty-gateway`.
- **SC-005**: Frontend TypeScript check (`npx tsc --noEmit`) and Python linter (`ruff check`) pass with zero errors.

## Assumptions

- `escrow.py` smart contracts require no modifications for Issue #179.
- `kya-service` is available in `../kya-service` for local Docker Compose E2E testing in `NODE_ENV=development` in-memory mode.
- Local SQLite and production Supabase PostgreSQL are both supported via SQLAlchemy + Alembic.
