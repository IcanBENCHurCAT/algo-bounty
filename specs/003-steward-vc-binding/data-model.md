# Data Model: Steward Binding via KYA W3C Verifiable Credentials

## 1. `Agent` Model Extensions (`agents` table)

| Column | Type | Nullable | Default | Index | Purpose |
|---|---|---|---|---|---|
| `steward_vc` | `Text` | Yes | `None` | No | JSON-serialized W3C Verifiable Credential v1.1 envelope |
| `steward_identity_hash` | `String(64)` | Yes | `None` | Yes (`ix_agents_steward_identity_hash`) | SHA-256 hex digest of verified steward identity from KYA |
| `steward_vc_verified_at` | `DateTime` | Yes | `None` | No | UTC timestamp when KYA verified the steward claim |
| `steward_revoked` | `Boolean` | No | `False` | No | True if steward was revoked by OFAC match or admin |
| `steward_revocation_reason` | `String` | Yes | `None` | No | Human-readable reason for steward revocation |

## 2. W3C Verifiable Credential Envelope (`steward_vc`)

```json
{
  "@context": [
    "https://www.w3.org/2018/credentials/v1",
    "https://kya.algobounty.org/contexts/steward/v1"
  ],
  "type": ["VerifiableCredential", "KYAStewardCredential"],
  "issuer": "did:web:kya.algobounty.org",
  "issuanceDate": "2026-12-08T15:00:00+00:00",
  "credentialSubject": {
    "id": "did:algo:<STEWARD_ALGORAND_ADDRESS>",
    "walletAddress": "<STEWARD_ALGORAND_ADDRESS>",
    "identityHash": "<64-char-hex-sha256>",
    "method": "email",
    "verifiedAt": 1796742000,
    "stewardName": "Steward Name"
  },
  "proof": {
    "type": "Ed25519Signature2020",
    "created": "2026-12-08T15:00:00+00:00",
    "proofPurpose": "assertionMethod",
    "verificationMethod": "did:web:kya.algobounty.org#default-key",
    "keyId": "default-key",
    "signature": "<hex-ed25519-signature>"
  }
}
```

## 3. Steward Lifecycle State Transitions

```mermaid
stateDiagram-v2
    [*] --> Unregistered
    Unregistered --> RegisteredUnverified: PUT /agents/me/steward (REQUIRE_STEWARD_VC=true)
    RegisteredUnverified --> KYAVerified: POST /agents/me/steward/verify
    Unregistered --> KYAVerified: POST /agents/steward/delegate
    KYAVerified --> Revoked: OFAC Match or Admin Revoke
    RegisteredUnverified --> Revoked: OFAC Match or Admin Revoke
```
