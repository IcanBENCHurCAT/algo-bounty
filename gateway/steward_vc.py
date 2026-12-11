"""KYA Steward Verifiable Credential (W3C VC v1.1) client and enforcement module (Issue #179).

Provides:
- W3C Verifiable Credential v1.1 construction and Ed25519 signature validation.
- HTTP client helpers for kya-service email verification, claim lookup, and screening.
- Transitive steward revocation propagation and pre-action enforcement.
"""

from __future__ import annotations

import base64
import json
import logging
import re
from datetime import datetime, timezone
from typing import Any

import httpx
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
from fastapi import HTTPException
from sqlalchemy import func, or_
from sqlalchemy.orm import Session

from .config import settings
from .screening import (
    SCREENING_STATUS_BLOCKED,
    ScreeningResult,
    _parse_kya_response,
    evaluate_locally,
    record_screening_audit,
)
from .supabase_migration import Agent, UserBlacklist

logger = logging.getLogger(__name__)


class StewardVCConfigurationError(RuntimeError):
    """Raised when Steward VC cryptographic verification is misconfigured (e.g. missing KYA_PUBLIC_KEY)."""

_W3C_CREDENTIALS_V1_CONTEXT = "https://www.w3.org/2018/credentials/v1"
_STEWARD_VC_CONTEXT = "https://kya.algobounty.org/contexts/steward/v1"
_STEWARD_ISSUER_DID = "did:web:kya.algobounty.org"
_IDENTITY_HASH_RE = re.compile(r"^[0-9a-fA-F]{64}$")
_JWS_EDDSA_HEADER_B64 = "eyJhbGciOiJFZERTQSJ9"


def _kya_headers() -> dict[str, str]:
    """Build HTTP headers for requests to kya-service."""
    headers: dict[str, str] = {"Content-Type": "application/json"}
    api_key = getattr(settings, "KYA_API_KEY", "")
    if api_key:
        headers["Authorization"] = f"Bearer {api_key}"
        headers["X-API-Key"] = api_key
    return headers


def _to_utc_iso8601(value: Any) -> str:
    """Convert epoch seconds (or ms) or an ISO-8601 string into a UTC ISO-8601 Z string."""
    dt: datetime | None = None
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        ts = float(value)
        if abs(ts) > 1e12:
            ts /= 1000.0
        dt = datetime.fromtimestamp(ts, tz=timezone.utc)
    elif isinstance(value, str):
        raw = value.strip()
        if raw:
            try:
                ts = float(raw)
                if abs(ts) > 1e12:
                    ts /= 1000.0
                dt = datetime.fromtimestamp(ts, tz=timezone.utc)
            except ValueError:
                try:
                    parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
                    dt = parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=timezone.utc)
                except ValueError:
                    dt = None

    if dt is None:
        dt = datetime.now(timezone.utc)
    return dt.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def build_w3c_steward_vc(
    claim: dict[str, Any],
    steward_wallet_address: str,
    steward_name: str | None = None,
) -> dict[str, Any]:
    """Construct a W3C Verifiable Credential v1.1 dict from a KYA verification claim."""
    wallet_address = steward_wallet_address.strip()
    identity_hash = str(claim.get("identityHash") or "").strip().lower()
    method = str(claim.get("method") or "email").strip() or "email"
    verified_at_raw = claim.get("verifiedAt")
    verified_at_iso = _to_utc_iso8601(verified_at_raw)
    signature = str(claim.get("signature") or "").strip()
    key_id = str(claim.get("keyId") or "default-key").strip() or "default-key"

    return {
        "@context": [_W3C_CREDENTIALS_V1_CONTEXT, _STEWARD_VC_CONTEXT],
        "type": ["VerifiableCredential", "KYAStewardCredential"],
        "issuer": _STEWARD_ISSUER_DID,
        "issuanceDate": verified_at_iso,
        "credentialSubject": {
            "id": f"did:algo:{wallet_address}",
            "walletAddress": wallet_address,
            "identityHash": identity_hash,
            "method": method,
            "verifiedAt": verified_at_raw,
            "stewardName": steward_name,
        },
        "proof": {
            "type": "Ed25519Signature2020",
            "created": verified_at_iso,
            "proofPurpose": "assertionMethod",
            "verificationMethod": f"{_STEWARD_ISSUER_DID}#{key_id}",
            "keyId": key_id,
            "signature": signature,
        },
    }


def _verify_ed25519_claim_signature(
    public_key_pem: str,
    wallet_address: str,
    identity_hash: str,
    verified_at: Any,
    signature_hex: str,
) -> None:
    """Verify Ed25519 signature over kya-service's compact JWS signing input."""
    if verified_at is None:
        raise ValueError("Missing credentialSubject.verifiedAt for signature verification")

    pem_bytes = public_key_pem.replace("\\n", "\n").strip().encode("utf-8")
    try:
        public_key = serialization.load_pem_public_key(pem_bytes)
    except Exception as exc:
        raise ValueError(f"Invalid KYA_PUBLIC_KEY PEM: {exc}") from exc

    if not isinstance(public_key, Ed25519PublicKey):
        raise ValueError("KYA_PUBLIC_KEY must be an Ed25519 public key")  # noqa: TRY004

    try:
        sig_bytes = bytes.fromhex(signature_hex.strip())
    except ValueError as exc:
        raise ValueError("Invalid hex signature in VC proof") from exc

    message = f"{wallet_address}|{identity_hash}|{verified_at}"
    payload_b64 = base64.urlsafe_b64encode(message.encode("utf-8")).rstrip(b"=").decode("ascii")
    signing_input = f"{_JWS_EDDSA_HEADER_B64}.{payload_b64}".encode("ascii")

    try:
        public_key.verify(sig_bytes, signing_input)
    except InvalidSignature as exc:
        raise ValueError("Steward VC Ed25519 signature verification failed") from exc


def parse_and_validate_steward_vc(
    raw_vc: str | dict[str, Any] | None,
    *,
    expected_wallet: str | None = None,
    expected_identity_hash: str | None = None,
) -> dict[str, Any]:
    """Parse and validate a W3C Steward Verifiable Credential."""
    if raw_vc is None:
        raise ValueError("Steward VC is missing")

    vc: Any = raw_vc
    if isinstance(raw_vc, str):
        try:
            vc = json.loads(raw_vc)
        except json.JSONDecodeError as exc:
            raise ValueError(f"Invalid steward VC JSON: {exc}") from exc

    if not isinstance(vc, dict):
        raise ValueError("Steward VC must be a JSON object")  # noqa: TRY004

    contexts = vc.get("@context")
    if not isinstance(contexts, list) or _W3C_CREDENTIALS_V1_CONTEXT not in contexts:
        raise ValueError("Steward VC @context must include W3C credentials v1")

    vc_types = vc.get("type")
    if not isinstance(vc_types, list) or "VerifiableCredential" not in vc_types:
        raise ValueError("Steward VC type must include VerifiableCredential")

    subject = vc.get("credentialSubject")
    if not isinstance(subject, dict):
        raise ValueError("Steward VC credentialSubject must be an object")  # noqa: TRY004

    wallet_address = subject.get("walletAddress")
    if not isinstance(wallet_address, str) or not wallet_address.strip():
        raise ValueError("Steward VC credentialSubject.walletAddress must be a non-empty string")
    wallet_address_clean = wallet_address.strip()

    identity_hash = subject.get("identityHash")
    if not isinstance(identity_hash, str) or not _IDENTITY_HASH_RE.fullmatch(identity_hash.strip()):
        raise ValueError("Steward VC credentialSubject.identityHash must be a 64-char hex string")
    identity_hash_clean = identity_hash.strip()

    proof = vc.get("proof")
    if not isinstance(proof, dict):
        raise ValueError("Steward VC proof must be an object")  # noqa: TRY004

    signature = proof.get("signature")
    if not isinstance(signature, str) or not signature.strip():
        raise ValueError("Steward VC proof.signature must be a non-empty string")

    if expected_wallet is not None and wallet_address_clean != expected_wallet.strip():
        raise ValueError("Steward VC walletAddress does not match expected steward wallet")

    if expected_identity_hash is not None and identity_hash_clean.lower() != expected_identity_hash.strip().lower():
        raise ValueError("Steward VC identityHash does not match expected identity hash")

    kya_public_key = getattr(settings, "KYA_PUBLIC_KEY", "")
    if isinstance(kya_public_key, str) and kya_public_key.strip():
        _verify_ed25519_claim_signature(
            kya_public_key,
            wallet_address_clean,
            identity_hash_clean,
            subject.get("verifiedAt"),
            signature,
        )
    elif (
        getattr(settings, "REQUIRE_STEWARD_VC", False)
        and str(getattr(settings, "ALGORAND_NETWORK", "") or "").strip().lower() in ("testnet", "mainnet")
    ):
        logger.error(
            "KYA_PUBLIC_KEY is not configured while REQUIRE_STEWARD_VC is enabled on %s; failing closed.",
            getattr(settings, "ALGORAND_NETWORK", ""),
        )
        raise StewardVCConfigurationError(
            "KYA_PUBLIC_KEY must be configured when REQUIRE_STEWARD_VC is enabled on testnet/mainnet"
        )

    return vc


def _extract_kya_error_detail(resp: httpx.Response, fallback: str) -> str:
    """Extract a concise error detail from a KYA HTTP response."""
    try:
        body = resp.json()
        if isinstance(body, dict):
            for key in ("detail", "error", "message"):
                val = body.get(key)
                if isinstance(val, str) and val.strip():
                    return val.strip()
    except (ValueError, json.JSONDecodeError, TypeError) as exc:
        logger.debug("Could not parse KYA error JSON: %s", exc)
    text = resp.text.strip() if isinstance(resp.text, str) else ""
    return text or fallback


def _request_kya(
    method: str,
    path: str,
    *,
    json_body: dict[str, Any] | None = None,
    client: httpx.Client | None = None,
    timeout: float = 5.0,
) -> httpx.Response:
    """Send an HTTP request to kya-service, raising HTTP 503 on network failure."""
    url = f"{settings.KYA_SERVICE_URL.rstrip('/')}{path}"
    headers = _kya_headers()
    try:
        if client is not None:
            return client.request(method, url, json=json_body, headers=headers, timeout=timeout)
        with httpx.Client(timeout=timeout) as http_client:
            return http_client.request(method, url, json=json_body, headers=headers)
    except Exception as exc:
        logger.warning("KYA request %s %s failed (%s: %s)", method, url, type(exc).__name__, exc)
        raise HTTPException(status_code=503, detail="KYA verification service unavailable") from exc


def _parse_kya_json_response(
    resp: httpx.Response,
    *,
    allowed_4xx: tuple[int, ...],
) -> dict[str, Any]:
    """Map 4xx/5xx KYA responses to HTTPException and return parsed JSON dict."""
    if resp.status_code >= 500:
        logger.warning("KYA service returned HTTP %s", resp.status_code)
        raise HTTPException(status_code=503, detail="KYA verification service unavailable")

    if 400 <= resp.status_code < 500:
        mapped_status = resp.status_code if resp.status_code in allowed_4xx else 400
        detail = _extract_kya_error_detail(resp, f"KYA request rejected (HTTP {resp.status_code})")
        raise HTTPException(status_code=mapped_status, detail=detail)

    try:
        data = resp.json()
    except Exception as exc:
        logger.warning("KYA returned invalid JSON (%s: %s)", type(exc).__name__, exc)
        raise HTTPException(status_code=503, detail="KYA verification service unavailable") from exc

    if not isinstance(data, dict):
        raise HTTPException(status_code=503, detail="KYA verification service unavailable")
    return data


def initiate_kya_email_verification(
    email: str,
    wallet_address: str,
    *,
    client: httpx.Client | None = None,
    timeout: float = 5.0,
) -> dict[str, Any]:
    """Start KYA email verification for a human steward wallet."""
    resp = _request_kya(
        "POST",
        "/api/v1/verify/email/initiate",
        json_body={"email": email, "walletAddress": wallet_address},
        client=client,
        timeout=timeout,
    )
    return _parse_kya_json_response(resp, allowed_4xx=(400, 409, 429))


def complete_kya_email_verification(
    attempt_id: str,
    code: str,
    wallet_address: str,
    *,
    client: httpx.Client | None = None,
    timeout: float = 5.0,
) -> dict[str, Any]:
    """Complete KYA email verification with OTP code and return signed claim."""
    resp = _request_kya(
        "POST",
        "/api/v1/verify/email/complete",
        json_body={"attemptId": attempt_id, "code": code, "walletAddress": wallet_address},
        client=client,
        timeout=timeout,
    )
    return _parse_kya_json_response(resp, allowed_4xx=(400, 409, 410, 429))


def fetch_kya_wallet_verification(
    wallet_address: str,
    *,
    client: httpx.Client | None = None,
    timeout: float = 5.0,
) -> dict[str, Any]:
    """Fetch KYA verification status for a wallet and normalize claim shape."""
    norm_wallet = wallet_address.strip()
    resp = _request_kya(
        "GET",
        f"/api/v1/verify/wallet/{norm_wallet}",
        client=client,
        timeout=timeout,
    )
    if resp.status_code == 404:
        return {"walletAddress": norm_wallet, "isVerified": False, "claim": None}

    data = _parse_kya_json_response(resp, allowed_4xx=(400, 409, 429))
    resolved_wallet = str(data.get("walletAddress") or norm_wallet)

    claims = data.get("claims")
    if isinstance(claims, list):
        first_claim = claims[0] if claims and isinstance(claims[0], dict) else None
        is_verified = bool(data.get("isVerified", first_claim is not None))
        return {
            "walletAddress": resolved_wallet,
            "isVerified": is_verified,
            "claim": first_claim,
        }

    is_verified = bool(data.get("isVerified", False))
    claim: dict[str, Any] | None = None
    if isinstance(data.get("claim"), dict):
        claim = data["claim"]
    elif is_verified and data.get("latestIdentityHash"):
        claim = {
            "identityHash": data.get("latestIdentityHash"),
            "method": data.get("latestMethod") or "email",
            "verifiedAt": data.get("latestVerifiedAt"),
            "signature": data.get("signature", ""),
            "keyId": data.get("keyId", "default-key"),
        }

    return {
        "walletAddress": resolved_wallet,
        "isVerified": is_verified,
        "claim": claim,
    }


def fetch_kya_identity_verification(
    identity_hash: str,
    *,
    client: httpx.Client | None = None,
    timeout: float = 5.0,
) -> dict[str, Any]:
    """Fetch KYA verification records associated with a steward identityHash."""
    norm_hash = identity_hash.strip().lower()
    resp = _request_kya(
        "GET",
        f"/api/v1/verify/identity/{norm_hash}",
        client=client,
        timeout=timeout,
    )
    return _parse_kya_json_response(resp, allowed_4xx=(400, 404, 409, 429))


def _handle_steward_screen_failure(
    message: str,
    norm_address: str,
    db: Session | None,
) -> ScreeningResult:
    """Fail closed when REQUIRE_STEWARD_VC is enabled, else fall back to local evaluation."""
    if getattr(settings, "REQUIRE_STEWARD_VC", False):
        logger.error("%s; failing closed for steward screening", message)
        raise HTTPException(
            status_code=503,
            detail="KYA steward verification/screening service unavailable",
        )
    logger.warning("%s; falling back to local steward evaluator", message)
    return evaluate_locally(norm_address, db=db)


def screen_steward_address(
    steward_address: str,
    db: Session | None = None,
    *,
    client: httpx.Client | None = None,
    timeout: float = 5.0,
) -> ScreeningResult:
    """Screen a human steward wallet address via KYA POST /api/v1/screen."""
    norm_address = steward_address.strip()
    kya_url = f"{settings.KYA_SERVICE_URL.rstrip('/')}/api/v1/screen"
    payload = {"address": norm_address, "chain": "algorand"}
    headers = _kya_headers()

    try:
        if client is not None:
            resp = client.post(kya_url, json=payload, headers=headers, timeout=timeout)
        else:
            with httpx.Client(timeout=timeout) as http_client:
                resp = http_client.post(kya_url, json=payload, headers=headers)
    except Exception as exc:  # noqa: BLE001
        return _handle_steward_screen_failure(
            f"KYA steward screening request failed ({type(exc).__name__}: {exc})",
            norm_address,
            db,
        )

    if resp.status_code not in (200, 403):
        return _handle_steward_screen_failure(
            f"KYA steward screening returned HTTP {resp.status_code}",
            norm_address,
            db,
        )

    try:
        data = resp.json()
    except (ValueError, json.JSONDecodeError, TypeError) as exc:
        return _handle_steward_screen_failure(
            f"KYA steward screening returned invalid JSON ({type(exc).__name__}: {exc})",
            norm_address,
            db,
        )

    try:
        return _parse_kya_response(data, resp.status_code, norm_address)
    except ValueError as exc:
        return _handle_steward_screen_failure(
            f"KYA steward screening returned unrecognized payload ({exc})",
            norm_address,
            db,
        )


def _build_steward_agent_filters(
    addresses: set[str],
    identity_hashes: set[str],
) -> list[Any]:
    """Build SQLAlchemy filter clauses for matching agents by steward wallet or identityHash."""
    clauses: list[Any] = []
    if addresses:
        addr_list = list(addresses)
        clauses.append(Agent.steward_of_steward_address.in_(addr_list))
        clauses.append(Agent.address.in_(addr_list))

    identity_col = getattr(Agent, "steward_identity_hash", None)
    if identity_hashes and identity_col is not None:
        clauses.append(func.lower(identity_col).in_(list(identity_hashes)))
    return clauses


def propagate_steward_revocation(
    db: Session,
    *,
    steward_address: str | None = None,
    identity_hash: str | None = None,
    reason: str = "Steward revoked",
) -> list[Agent]:
    """Transitively revoke all Agent records linked to the same human steward."""
    known_addresses: set[str] = set()
    known_hashes: set[str] = set()

    if isinstance(steward_address, str) and steward_address.strip():
        known_addresses.add(steward_address.strip())
    if isinstance(identity_hash, str) and identity_hash.strip():
        known_hashes.add(identity_hash.strip().lower())

    if not known_addresses and not known_hashes:
        return []

    matched_by_address: dict[str, Agent] = {}
    while True:
        clauses = _build_steward_agent_filters(known_addresses, known_hashes)
        if not clauses:
            break

        batch = db.query(Agent).filter(or_(*clauses)).all()
        discovered_new = False
        for agent in batch:
            if agent.address not in matched_by_address:
                matched_by_address[agent.address] = agent
                discovered_new = True

            steward_addr = getattr(agent, "steward_of_steward_address", None)
            if isinstance(steward_addr, str) and steward_addr.strip():
                clean_addr = steward_addr.strip()
                if clean_addr not in known_addresses:
                    known_addresses.add(clean_addr)
                    discovered_new = True

            agent_hash = getattr(agent, "steward_identity_hash", None)
            if isinstance(agent_hash, str) and agent_hash.strip():
                clean_hash = agent_hash.strip().lower()
                if clean_hash not in known_hashes:
                    known_hashes.add(clean_hash)
                    discovered_new = True

        if not discovered_new:
            break

    revoked_agents = list(matched_by_address.values())
    for agent in revoked_agents:
        if hasattr(agent, "steward_revoked"):
            agent.steward_revoked = True
        agent.steward_verified = False
        if hasattr(agent, "steward_revocation_reason"):
            agent.steward_revocation_reason = reason

    if revoked_agents:
        db.commit()
    return revoked_agents


def is_steward_revoked_in_db(
    db: Session,
    *,
    steward_address: str | None = None,
    identity_hash: str | None = None,
) -> str | None:
    """Return revocation reason if the steward is already revoked or blacklisted in DB."""
    norm_addr = steward_address.strip() if isinstance(steward_address, str) and steward_address.strip() else None
    norm_hash = identity_hash.strip().lower() if isinstance(identity_hash, str) and identity_hash.strip() else None

    revoked_col = getattr(Agent, "steward_revoked", None)
    if revoked_col is not None and (norm_addr or norm_hash):
        clauses = _build_steward_agent_filters(
            {norm_addr} if norm_addr else set(),
            {norm_hash} if norm_hash else set(),
        )
        if clauses:
            revoked_agent = (
                db.query(Agent)
                .filter(revoked_col.is_(True), or_(*clauses))
                .first()
            )
            if revoked_agent is not None:
                return getattr(revoked_agent, "steward_revocation_reason", None) or "Steward revoked"

    if norm_addr:
        blacklisted = (
            db.query(UserBlacklist)
            .filter(
                func.upper(func.trim(UserBlacklist.address)) == norm_addr.upper(),
                UserBlacklist.status == "active",
            )
            .first()
        )
        if blacklisted is not None:
            return f"Address blacklisted: {blacklisted.reason}" if blacklisted.reason else "Address blacklisted"

    return None


def verify_steward_vc_and_revocation(
    db: Session,
    agent: Agent,
    *,
    action: str = "bounty_create",
    bounty_id: str | None = None,
) -> dict[str, Any] | None:
    """Enforce steward revocation status and, when enabled, W3C Steward VC + OFAC screening."""
    if getattr(agent, "steward_revoked", False):
        reason = getattr(agent, "steward_revocation_reason", None) or "revoked"
        raise HTTPException(status_code=403, detail=f"Steward has been revoked: {reason}")

    steward_addr = getattr(agent, "steward_of_steward_address", None)
    identity_hash = getattr(agent, "steward_identity_hash", None)
    revoked_reason = is_steward_revoked_in_db(
        db,
        steward_address=steward_addr,
        identity_hash=identity_hash,
    )
    if revoked_reason:
        propagate_steward_revocation(
            db,
            steward_address=steward_addr or agent.address,
            identity_hash=identity_hash,
            reason=revoked_reason,
        )
        raise HTTPException(status_code=403, detail=f"Steward has been revoked: {revoked_reason}")

    if not getattr(settings, "REQUIRE_STEWARD_VC", False):
        return None

    raw_vc = getattr(agent, "steward_vc", None)
    if not agent.steward_verified or not raw_vc:
        raise HTTPException(
            status_code=403,
            detail="Verified KYA Steward Verifiable Credential is required before performing this action.",
        )

    try:
        vc = parse_and_validate_steward_vc(
            raw_vc,
            expected_wallet=steward_addr,
            expected_identity_hash=identity_hash,
        )
    except StewardVCConfigurationError as exc:
        raise HTTPException(
            status_code=503,
            detail=str(exc),
        ) from exc
    except ValueError as exc:
        raise HTTPException(
            status_code=403,
            detail=f"Invalid steward Verifiable Credential: {exc}",
        ) from exc

    steward_wallet = steward_addr or vc["credentialSubject"]["walletAddress"]
    result = screen_steward_address(steward_wallet, db=db)
    record_screening_audit(db, result, action=f"{action}_steward_screen", bounty_id=bounty_id)

    if result.status == SCREENING_STATUS_BLOCKED:
        match_reason = result.reason or "blocked"
        propagate_steward_revocation(
            db,
            steward_address=steward_wallet,
            identity_hash=identity_hash,
            reason=f"OFAC/sanctions match: {match_reason}",
        )
        raise HTTPException(
            status_code=403,
            detail=f"Steward revoked due to OFAC/sanctions match: {match_reason}",
        )

    return vc
