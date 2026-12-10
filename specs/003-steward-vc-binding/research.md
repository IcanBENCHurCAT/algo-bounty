# Research & Technical Decisions: Steward Binding via KYA W3C VCs

## 1. KYA Service Authentication (`x402PaymentGate`)
- **Decision**: Send `Authorization: Bearer <KYA_API_KEY>` (and `X-API-Key: <KYA_API_KEY>` for compatibility) on all outbound requests to `kya-service`.
- **Rationale**: Inspected `../kya-service/src/middleware/x402.ts` and `admin-auth.ts`. `x402PaymentGate` bypasses payment checks only when `hasValidServiceApiKey(authHeader, configuredApiKey)` matches the `Authorization: Bearer ...` header; otherwise it returns HTTP `402`.
- **Alternatives considered**: Sending only `X-API-Key` (rejected because `kya-service` would return HTTP `402`).

## 2. KYA Service `NODE_ENV=development` In-Memory Claim Store Behavior
- **Decision**: Wrap the signed claim returned by `POST /api/v1/verify/email/complete` directly into the persisted W3C VC envelope (`steward_vc`). During bounty creation/claiming, validate `steward_vc` structurally (and cryptographically if `KYA_PUBLIC_KEY` is configured) and run live `POST /api/v1/screen` against the steward wallet.
- **Rationale**: In `../kya-service/src/app.ts`, when Supabase env vars are absent, `EmailVerificationProvider` writes claims to `app.ts`'s `claimStore` while `VerificationService` creates its own `InMemoryClaimStore()`. Thus `POST /api/v1/verify/email/complete` returns the full signed claim, while `GET /api/v1/verify/wallet/:address` can return `isVerified: false` in in-memory mode.
- **Alternatives considered**: Modifying `../kya-service` (rejected to keep changes strictly within `algo-bounty`).

## 3. Wallet Lookup Response Normalization
- **Decision**: Support both `{ isVerified, latestIdentityHash, latestMethod, latestVerifiedAt }` (live `kya-service` shape) and `{ isVerified, claims: [...] }` (legacy/mock shape) in `fetch_kya_wallet_verification`.
- **Rationale**: Ensures compatibility with both the live `kya-service` TypeScript routes and unit test mocks.

## 4. Alembic Migration Chain
- **Decision**: Set `down_revision = "reconcile_schema_parity"` in `gateway/migrations/versions/add_steward_vc.py`.
- **Rationale**: `reconcile_schema_parity` is the current Alembic head in `gateway/migrations/versions/`.

## 5. Rollout & Backward Compatibility Toggle
- **Decision**: Add `Config.REQUIRE_STEWARD_VC` defaulting to `False` in `sandbox` and `True` in `testnet`/`mainnet`, with env var and attribute setter/deleter overrides.
- **Rationale**: Preserves all 77+ existing sandbox tests while enforcing KYA VCs on testnet/mainnet and when `REQUIRE_STEWARD_VC=true` is explicitly set (e.g. Docker E2E).
