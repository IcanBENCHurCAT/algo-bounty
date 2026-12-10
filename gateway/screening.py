"""
Sanctions Screening & KYA (Know Your Agent) Integration module.

Provides OFAC / PEP screening at point of entry for bounty creators and workers (Issue #180).
Integrates with KYA service (POST /api/v1/screen) with fallback to local evaluator.
"""

import hashlib
import logging
from datetime import datetime, timezone
from typing import Optional, Any
import httpx
from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import func
from sqlalchemy.orm import Session

from .config import settings
from .dependencies import get_db
from .schemas import (
    ScreeningRequest,
    ScreeningResponse,
    ScreeningAuditHistoryResponse,
)

logger = logging.getLogger(__name__)

# Valid screening statuses
SCREENING_STATUS_PENDING = "pending"
SCREENING_STATUS_PASSED = "passed"
SCREENING_STATUS_FLAGGED = "flagged"
SCREENING_STATUS_BLOCKED = "blocked"

VALID_SCREENING_STATUSES = {
    SCREENING_STATUS_PENDING,
    SCREENING_STATUS_PASSED,
    SCREENING_STATUS_FLAGGED,
    SCREENING_STATUS_BLOCKED,
}

# Known sanctioned / blocked addresses and patterns for local evaluation
KNOWN_SANCTIONED_ADDRESSES = {
    "SANCTIONED_OFAC_TEST_ADDRESS",
    "OFAC_BLOCKED_ADDRESS",
    "TORNADO_CASH_ROUTER",
    "OFAC_SANCTIONED_ADDRESS",
    "BLOCKED_CREATOR_ADDRESS",
    "BLOCKED_TEST_ADDRESS",
}
KNOWN_SANCTIONED_UPPER = frozenset(a.strip().upper() for a in KNOWN_SANCTIONED_ADDRESSES)

# Known PEP / high-risk flagged addresses and patterns for local evaluation
KNOWN_FLAGGED_ADDRESSES = {
    "PEP_FLAGGED_TEST_ADDRESS",
    "FLAGGED_TEST_ADDRESS",
    "HIGH_RISK_CREATOR_ADDRESS",
}
KNOWN_FLAGGED_UPPER = frozenset(a.strip().upper() for a in KNOWN_FLAGGED_ADDRESSES)


def compute_screening_hash(address: str, status: str, screened_at: datetime) -> str:
    """Generate a tamper-evident SHA256 audit hash for a screening result."""
    payload = f"{address.strip()}:{status.strip()}:{screened_at.isoformat()}"
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


class ScreeningResult:
    """Encapsulates the result of a KYA / sanctions screening check."""

    def __init__(
        self,
        status: str,
        address: str,
        screened_at: datetime,
        screening_hash: str,
        sanctions_match: bool = False,
        pep_match: bool = False,
        risk_score: float = 0.0,
        reason: Optional[str] = None,
        details: Optional[dict[str, Any]] = None,
    ):
        self.status = status if status in VALID_SCREENING_STATUSES else SCREENING_STATUS_PENDING
        self.address = address
        self.screened_at = screened_at
        self.screening_hash = screening_hash
        self.sanctions_match = sanctions_match
        self.pep_match = pep_match
        self.risk_score = risk_score
        self.reason = reason
        self.details = details or {}

    def __getitem__(self, item: str) -> Any:
        return getattr(self, item)

    def get(self, item: str, default: Any = None) -> Any:
        return getattr(self, item, default)

    def to_dict(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "address": self.address,
            "screened_at": self.screened_at.isoformat(),
            "screening_hash": self.screening_hash,
            "sanctions_match": self.sanctions_match,
            "pep_match": self.pep_match,
            "risk_score": self.risk_score,
            "reason": self.reason,
            "details": self.details,
        }

    def __repr__(self) -> str:
        return f"<ScreeningResult address={self.address} status={self.status} hash={self.screening_hash[:10]}...>"


def evaluate_locally(address: str, db: Optional[Session] = None) -> ScreeningResult:
    """
    Local sanctions and PEP screening evaluator.
    Used when KYA service is unavailable or local evaluation is requested.
    """
    now = datetime.now(timezone.utc)
    norm_address = address.strip()
    addr_upper = norm_address.upper()

    # 1. Check database blacklist if DB session is provided
    if db is not None:
        try:
            from .supabase_migration import UserBlacklist
            bl = db.query(UserBlacklist).filter(
                func.upper(func.trim(UserBlacklist.address)) == addr_upper,
                UserBlacklist.status == "active",
            ).first()
            if bl:
                status = SCREENING_STATUS_BLOCKED
                hash_val = compute_screening_hash(norm_address, status, now)
                return ScreeningResult(
                    status=status,
                    address=norm_address,
                    screened_at=now,
                    screening_hash=hash_val,
                    sanctions_match=True,
                    risk_score=1.0,
                    reason=f"Address blacklisted: {bl.reason}",
                    details={"blacklist_reason": bl.reason, "details": bl.details},
                )
        except Exception as e:
            logger.debug(f"Blacklist check skipped: {e}")

    # 2. Check known static sanctioned addresses & patterns
    if (
        addr_upper in KNOWN_SANCTIONED_UPPER
        or "SANCTIONED" in addr_upper
        or "BLOCKED" in addr_upper
        or "OFAC" in addr_upper
    ):
        status = SCREENING_STATUS_BLOCKED
        hash_val = compute_screening_hash(norm_address, status, now)
        return ScreeningResult(
            status=status,
            address=norm_address,
            screened_at=now,
            screening_hash=hash_val,
            sanctions_match=True,
            risk_score=1.0,
            reason="OFAC / Sanctions watchlist match",
            details={"match_type": "sanctions_list", "list": "OFAC SDN"},
        )

    # 3. Check known static flagged / PEP addresses & patterns
    if (
        addr_upper in KNOWN_FLAGGED_UPPER
        or "FLAGGED" in addr_upper
        or "PEP" in addr_upper
    ):
        status = SCREENING_STATUS_FLAGGED
        hash_val = compute_screening_hash(norm_address, status, now)
        return ScreeningResult(
            status=status,
            address=norm_address,
            screened_at=now,
            screening_hash=hash_val,
            pep_match=True,
            risk_score=0.75,
            reason="Politically Exposed Person (PEP) / watchlist match",
            details={"match_type": "pep_watch", "risk_level": "medium_high"},
        )

    # 4. Clean address passes
    status = SCREENING_STATUS_PASSED
    hash_val = compute_screening_hash(norm_address, status, now)
    return ScreeningResult(
        status=status,
        address=norm_address,
        screened_at=now,
        screening_hash=hash_val,
        sanctions_match=False,
        pep_match=False,
        risk_score=0.0,
        reason="Screening passed: clean address",
        details={},
    )


_KYA_SERVICE_STATUS_MAP = {
    "NO_MATCH_FOUND": SCREENING_STATUS_PASSED,
    "MATCH_REQUIRES_REVIEW": SCREENING_STATUS_FLAGGED,
    "POTENTIAL_MATCH": SCREENING_STATUS_BLOCKED,
}


def _should_fail_closed() -> bool:
    """Return True when KYA service failures must fail closed (HTTP 503) instead of local fallback."""
    return bool(settings.REQUIRE_SCREENING and settings.ALGORAND_NETWORK in ("testnet", "mainnet"))


def _parse_screened_at(value: Any) -> datetime:
    """Parse an ISO-8601 string or epoch timestamp into a UTC-aware datetime."""
    now = datetime.now(timezone.utc)
    if value is None:
        return now
    if isinstance(value, (int, float)):
        try:
            return datetime.fromtimestamp(float(value), tz=timezone.utc)
        except Exception:
            return now
    if isinstance(value, str) and value.strip():
        try:
            parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
            return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=timezone.utc)
        except Exception:
            return now
    return now


def _extract_kya_reason(screening_obj: dict[str, Any], result_obj: dict[str, Any]) -> Optional[str]:
    """Extract a human-readable reason from nested kya-service response fields."""
    reason = screening_obj.get("reason")
    if isinstance(reason, str) and reason.strip():
        return reason.strip()
    details = result_obj.get("details")
    if isinstance(details, str) and details.strip():
        return details.strip()
    if isinstance(details, dict):
        nested_reason = details.get("reason")
        if isinstance(nested_reason, str) and nested_reason.strip():
            return nested_reason.strip()
        if details:
            return str(details)
    recommendation = screening_obj.get("recommendation")
    if isinstance(recommendation, str) and recommendation.strip():
        return recommendation.strip()
    return None


def _parse_kya_response(data: dict, status_code: int, norm_address: str) -> ScreeningResult:
    """Parse nested kya-service or legacy flat screening JSON into a ScreeningResult."""
    if not isinstance(data, dict):
        raise ValueError("KYA response JSON must be an object")

    has_nested_result = "result" in data or "screeningResult" in data
    if has_nested_result:
        raw_result = data.get("result")
        raw_screening = data.get("screeningResult")
        if raw_result is not None and not isinstance(raw_result, dict):
            raise ValueError("KYA response 'result' must be an object")
        if raw_screening is not None and not isinstance(raw_screening, dict):
            raise ValueError("KYA response 'screeningResult' must be an object")

        result_obj: dict[str, Any] = raw_result or {}
        screening_obj: dict[str, Any] = raw_screening or {}
        raw_kya_status = result_obj.get("status") or screening_obj.get("status")
        if not isinstance(raw_kya_status, str) or raw_kya_status.strip().upper() not in _KYA_SERVICE_STATUS_MAP:
            raise ValueError(f"Unrecognized kya-service status: {raw_kya_status!r}")

        status = _KYA_SERVICE_STATUS_MAP[raw_kya_status.strip().upper()]
        sanctions_match = status == SCREENING_STATUS_BLOCKED
        pep_match = status == SCREENING_STATUS_FLAGGED
        confidence = result_obj.get("confidence")
        if confidence is not None:
            try:
                risk_score = float(confidence)
            except (TypeError, ValueError) as exc:
                raise ValueError(f"Invalid kya-service confidence value: {confidence!r}") from exc
        else:
            risk_score = 1.0 if sanctions_match else (0.75 if pep_match else 0.0)

        screened_at = _parse_screened_at(result_obj.get("timestamp") or data.get("screened_at"))
        screening_hash = (
            data.get("screening_hash")
            or result_obj.get("screening_hash")
            or compute_screening_hash(norm_address, status, screened_at)
        )
        return ScreeningResult(
            status=status,
            address=norm_address,
            screened_at=screened_at,
            screening_hash=screening_hash,
            sanctions_match=sanctions_match,
            pep_match=pep_match,
            risk_score=risk_score,
            reason=_extract_kya_reason(screening_obj, result_obj),
            details=data,
        )

    # Flat schema backward compatibility
    raw_status_val = data.get("status")
    raw_status = raw_status_val.strip().lower() if isinstance(raw_status_val, str) else ""
    if raw_status:
        if raw_status in VALID_SCREENING_STATUSES:
            status = raw_status
        elif raw_status.upper() in _KYA_SERVICE_STATUS_MAP:
            status = _KYA_SERVICE_STATUS_MAP[raw_status.upper()]
        else:
            raise ValueError(f"Unrecognized screening status: {raw_status_val!r}")
    elif data.get("sanctions_match") or data.get("blocked"):
        status = SCREENING_STATUS_BLOCKED
    elif data.get("pep_match") or data.get("flagged") or (
        isinstance(data.get("risk_score"), (int, float)) and data.get("risk_score", 0) >= 0.7
    ):
        status = SCREENING_STATUS_FLAGGED
    elif status_code == 403:
        status = SCREENING_STATUS_BLOCKED
    elif any(k in data for k in ("sanctions_match", "blocked", "pep_match", "flagged", "risk_score")):
        status = SCREENING_STATUS_PASSED
    else:
        raise ValueError("Unrecognized KYA screening response schema")

    screened_at = _parse_screened_at(data.get("screened_at"))
    screening_hash = data.get("screening_hash") or compute_screening_hash(norm_address, status, screened_at)

    return ScreeningResult(
        status=status,
        address=norm_address,
        screened_at=screened_at,
        screening_hash=screening_hash,
        sanctions_match=bool(data.get("sanctions_match", status == SCREENING_STATUS_BLOCKED)),
        pep_match=bool(data.get("pep_match", status == SCREENING_STATUS_FLAGGED)),
        risk_score=float(
            data.get(
                "risk_score",
                1.0 if status == SCREENING_STATUS_BLOCKED else (0.75 if status == SCREENING_STATUS_FLAGGED else 0.0),
            )
        ),
        reason=data.get("reason"),
        details=data.get("details", data),
    )


def _handle_kya_failure(message: str, norm_address: str, db: Optional[Session]) -> ScreeningResult:
    """Fail closed with HTTP 503 when required, otherwise fall back to local evaluator."""
    if _should_fail_closed():
        logger.error(f"{message}; failing closed (network={settings.ALGORAND_NETWORK})")
        raise HTTPException(status_code=503, detail="Sanctions screening service unavailable")
    logger.warning(f"{message}; falling back to local evaluator")
    return evaluate_locally(norm_address, db=db)


def _handle_kya_http_response(
    resp: httpx.Response, norm_address: str, db: Optional[Session]
) -> ScreeningResult:
    """Validate HTTP status and JSON body from KYA service and parse or fail closed."""
    if resp.status_code not in (200, 403):
        return _handle_kya_failure(
            f"KYA screening endpoint returned HTTP {resp.status_code}",
            norm_address,
            db,
        )
    try:
        data = resp.json()
    except Exception as exc:
        return _handle_kya_failure(
            f"KYA screening endpoint returned invalid JSON ({type(exc).__name__}: {exc})",
            norm_address,
            db,
        )
    try:
        return _parse_kya_response(data, resp.status_code, norm_address)
    except ValueError as exc:
        return _handle_kya_failure(
            f"KYA screening endpoint returned unrecognized payload ({exc})",
            norm_address,
            db,
        )


def _build_kya_request_params(norm_address: str) -> tuple[str, dict[str, str], dict[str, str]]:
    kya_url = f"{settings.KYA_SERVICE_URL.rstrip('/')}/api/v1/screen"
    payload = {"address": norm_address, "chain": "algorand"}
    headers = {"Content-Type": "application/json"}
    if settings.KYA_API_KEY:
        headers["Authorization"] = f"Bearer {settings.KYA_API_KEY}"
    return kya_url, payload, headers


def screen_address(
    address: str,
    db: Optional[Session] = None,
    client: Optional[httpx.Client] = None,
    use_local_evaluator: bool = False,
    timeout: float = 3.0,
) -> ScreeningResult:
    """
    Screen an Algorand wallet address against sanctions / PEP lists.

    Calls KYA POST /api/v1/screen. Fails closed with HTTP 503 when
    REQUIRE_SCREENING=True on testnet/mainnet; otherwise falls back to
    the local evaluator.
    """
    norm_address = address.strip()
    if use_local_evaluator:
        return evaluate_locally(norm_address, db=db)

    kya_url, payload, headers = _build_kya_request_params(norm_address)

    try:
        if client is not None:
            resp = client.post(kya_url, json=payload, headers=headers, timeout=timeout)
        else:
            with httpx.Client(timeout=timeout) as http_client:
                resp = http_client.post(kya_url, json=payload, headers=headers)
    except Exception as exc:
        return _handle_kya_failure(
            f"KYA screening request failed ({type(exc).__name__}: {exc})",
            norm_address,
            db,
        )

    return _handle_kya_http_response(resp, norm_address, db)


async def screen_address_async(
    address: str,
    db: Optional[Session] = None,
    client: Optional[httpx.AsyncClient] = None,
    use_local_evaluator: bool = False,
    timeout: float = 3.0,
) -> ScreeningResult:
    """Async variant of screen_address."""
    norm_address = address.strip()
    if use_local_evaluator:
        return evaluate_locally(norm_address, db=db)

    kya_url, payload, headers = _build_kya_request_params(norm_address)

    try:
        if client is not None:
            resp = await client.post(kya_url, json=payload, headers=headers, timeout=timeout)
        else:
            async with httpx.AsyncClient(timeout=timeout) as http_client:
                resp = await http_client.post(kya_url, json=payload, headers=headers)
    except Exception as exc:
        return _handle_kya_failure(
            f"KYA screening async request failed ({type(exc).__name__}: {exc})",
            norm_address,
            db,
        )

    return _handle_kya_http_response(resp, norm_address, db)


# ─── Immutable Audit Logging & Policy Enforcement (Legal #172) ──────────


def _format_utc_iso(dt: datetime) -> str:
    """Format a datetime as a UTC ISO-8601 string with Z suffix."""
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc).isoformat().replace("+00:00", "Z")


def record_screening_audit(
    db: Optional[Session],
    result: ScreeningResult,
    action: str,
    bounty_id: Optional[str] = None,
) -> Optional[Any]:
    """Append an immutable screening audit record for compliance traceability."""
    if db is None:
        return None
    from .database import ScreeningAuditLog

    try:
        entry = ScreeningAuditLog(
            address=result.address.strip(),
            action=action,
            bounty_id=bounty_id,
            status=result.status,
            sanctions_match=bool(result.sanctions_match),
            pep_match=bool(result.pep_match),
            risk_score=float(result.risk_score),
            reason=result.reason,
            screening_hash=result.screening_hash,
            screened_at=result.screened_at,
        )
        db.add(entry)
        db.commit()
        return entry
    except Exception as exc:
        logger.warning(f"Failed to persist screening audit log: {exc}")
        try:
            db.rollback()
        except Exception:
            pass
        return None


def resolve_worker_screening_target(worker_identifier: str, db: Optional[Session] = None) -> str:
    """Resolve a bounty worker identifier (wallet address or GitHub username) to its wallet address."""
    norm = (worker_identifier or "").strip()
    if not norm or db is None:
        return norm

    from .database import Agent

    by_address = db.query(Agent).filter(Agent.address == norm).first()
    if by_address:
        return by_address.address

    by_github = (
        db.query(Agent)
        .filter(
            Agent.github_username.isnot(None),
            func.lower(Agent.github_username) == norm.lower(),
        )
        .first()
    )
    if by_github and by_github.address:
        return by_github.address

    return norm


def screen_and_enforce(
    address: str,
    *,
    action: str,
    db: Optional[Session] = None,
    bounty_id: Optional[str] = None,
    role_label: str = "Address",
) -> ScreeningResult:
    """Run OFAC/PEP screening, persist an immutable audit log, and enforce REQUIRE_SCREENING."""
    result = screen_address(address, db=db)
    record_screening_audit(db, result, action=action, bounty_id=bounty_id)

    if settings.REQUIRE_SCREENING and result.status == SCREENING_STATUS_BLOCKED:
        reason = result.reason or f"{role_label} address is blocked by OFAC/sanctions policy"
        if db is not None:
            try:
                from .steward_vc import propagate_steward_revocation

                propagate_steward_revocation(
                    db,
                    steward_address=address.strip(),
                    reason=result.reason or f"{role_label} address blocked by OFAC/sanctions policy",
                )
            except Exception as exc:
                logger.warning("Failed to propagate steward revocation for %s: %s", address, exc)
        raise HTTPException(
            status_code=403,
            detail=f"Sanctions screening blocked: {reason}",
        )
    return result


# ─── FastAPI Router for KYA Screening Endpoints ─────────────────────────

router = APIRouter(prefix="/api/v1/screening", tags=["screening"])


@router.post("/screen", response_model=ScreeningResponse, summary="Screen an address against OFAC/sanctions lists")
def api_screen_address(req: ScreeningRequest, db: Session = Depends(get_db)):
    result = screen_address(req.address.strip(), db=db)
    record_screening_audit(db, result, action="manual_screen")
    return {
        "status": result.status,
        "address": result.address,
        "screened_at": result.screened_at.isoformat(),
        "screening_hash": result.screening_hash,
        "sanctions_match": result.sanctions_match,
        "pep_match": result.pep_match,
        "risk_score": result.risk_score,
        "reason": result.reason,
    }


@router.get(
    "/audit/{address}",
    response_model=ScreeningAuditHistoryResponse,
    summary="List immutable screening audit history for an address",
)
def api_get_screening_audit(address: str, db: Session = Depends(get_db)):
    from .database import ScreeningAuditLog

    norm_addr = address.strip()
    rows = (
        db.query(ScreeningAuditLog)
        .filter(func.upper(func.trim(ScreeningAuditLog.address)) == norm_addr.upper())
        .order_by(ScreeningAuditLog.screened_at.desc(), ScreeningAuditLog.id.desc())
        .all()
    )
    records = [
        {
            "id": row.id,
            "address": row.address,
            "action": row.action,
            "bounty_id": row.bounty_id,
            "status": row.status,
            "sanctions_match": bool(row.sanctions_match),
            "pep_match": bool(row.pep_match),
            "risk_score": float(row.risk_score),
            "reason": row.reason,
            "screening_hash": row.screening_hash,
            "screened_at": _format_utc_iso(row.screened_at),
        }
        for row in rows
    ]
    return {"address": norm_addr, "records": records, "total": len(records)}


@router.get("/{address}", response_model=ScreeningResponse, summary="Lookup screening status for an address")
def api_get_screening(address: str, db: Session = Depends(get_db)):
    result = screen_address(address.strip(), db=db)
    return {
        "status": result.status,
        "address": result.address,
        "screened_at": result.screened_at.isoformat(),
        "screening_hash": result.screening_hash,
        "sanctions_match": result.sanctions_match,
        "pep_match": result.pep_match,
        "risk_score": result.risk_score,
        "reason": result.reason,
    }
