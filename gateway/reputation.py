"""Transparent GDPR Art. 22 reputation scoring, creator/worker split, and time-based decay (Issue #350 Slice 1a)."""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Optional

from sqlalchemy import func
from sqlalchemy.orm import Session

from .config import settings
from .database import (
    AccountQuarantine,
    Agent,
    Bounty,
    ReputationAppeal,
    ScreeningAuditLog,
    UserBlacklist,
)

CONTESTED_FACTORS = (
    "worker_quality",
    "creator_reliability",
    "karma_decay",
    "dispute_penalty",
    "quarantine_penalty",
    "steward_revocation",
    "other",
)


def _as_utc(dt: Optional[datetime]) -> Optional[datetime]:
    """Ensure a datetime is timezone-aware in UTC."""
    if dt is None:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def compute_decay_weight(
    event_time: Optional[datetime],
    now: datetime,
    half_life_days: int,
    window_days: int,
) -> float:
    """Compute exponential half-life decay weight within a rolling lookback window."""
    event_utc = _as_utc(event_time)
    now_utc = _as_utc(now) or datetime.now(timezone.utc)
    if event_utc is None:
        return 1.0

    age_days = max(0.0, (now_utc - event_utc).total_seconds() / 86400.0)
    if window_days > 0 and age_days > float(window_days):
        return 0.0
    if half_life_days <= 0 or age_days <= 0.0:
        return 1.0
    return round(0.5 ** (age_days / float(half_life_days)), 6)


def _compute_worker_metrics(
    bounties: list[Bounty],
    *,
    now: datetime,
    half_life_days: int,
    window_days: int,
) -> tuple[dict[str, Any], float, list[dict[str, Any]]]:
    completed = 0
    disputes_lost = 0
    splits = 0
    total_rejections = 0
    decayed_karma = 0.0
    weighted_pos = 0.0
    weighted_total = 0.0
    factors: list[dict[str, Any]] = []

    for b in bounties:
        total_rejections += int(b.rejection_count or 0)
        if b.status != "closed":
            continue

        weight = compute_decay_weight(b.created_at, now, half_life_days, window_days)
        ts_iso = (_as_utc(b.created_at).isoformat() if b.created_at else None)

        if b.payout_type == "PAYOUT":
            completed += 1
            impact = round(10.0 * weight, 4)
            decayed_karma += impact
            weighted_pos += weight
            weighted_total += weight
            factors.append(
                {
                    "name": "worker_bounty_completed",
                    "category": "worker_quality",
                    "raw_value": 10.0,
                    "decay_weight": weight,
                    "impact": impact,
                    "explanation": f"Completed bounty {b.bounty_id} with approved payout (+10 raw, decay weight {weight:.3f}).",
                    "bounty_id": b.bounty_id,
                    "timestamp": ts_iso,
                }
            )
        elif b.payout_type == "REFUND":
            disputes_lost += 1
            impact = round(-10.0 * weight, 4)
            decayed_karma += impact
            weighted_total += weight
            factors.append(
                {
                    "name": "worker_dispute_refunded",
                    "category": "worker_quality",
                    "raw_value": -10.0,
                    "decay_weight": weight,
                    "impact": impact,
                    "explanation": f"Bounty {b.bounty_id} closed as creator refund (-10 raw, decay weight {weight:.3f}).",
                    "bounty_id": b.bounty_id,
                    "timestamp": ts_iso,
                }
            )
        elif b.payout_type == "SPLIT":
            splits += 1
            impact = round(2.0 * weight, 4)
            decayed_karma += impact
            weighted_pos += 0.5 * weight
            weighted_total += weight
            factors.append(
                {
                    "name": "worker_dispute_split",
                    "category": "worker_quality",
                    "raw_value": 2.0,
                    "decay_weight": weight,
                    "impact": impact,
                    "explanation": f"Bounty {b.bounty_id} closed as 50/50 split (+2 raw, decay weight {weight:.3f}).",
                    "bounty_id": b.bounty_id,
                    "timestamp": ts_iso,
                }
            )

    resolved = completed + disputes_lost + splits
    completion_rate = round(completed / resolved, 4) if resolved > 0 else 1.0
    if weighted_total > 0:
        base_quality = (weighted_pos / weighted_total) * 100.0
        rejection_penalty = min(20.0, total_rejections * 2.0)
        quality_score = round(max(0.0, min(100.0, base_quality - rejection_penalty)), 2)
    else:
        quality_score = 50.0

    metrics = {
        "claimed_bounties": len(bounties),
        "completed_bounties": completed,
        "disputes_lost": disputes_lost,
        "splits": splits,
        "total_rejections": total_rejections,
        "completion_rate": completion_rate,
        "decayed_completion_score": round(decayed_karma, 2),
        "quality_score": quality_score,
    }
    return metrics, decayed_karma, factors


def _compute_creator_metrics(
    bounties: list[Bounty],
    *,
    now: datetime,
    half_life_days: int,
    window_days: int,
) -> tuple[dict[str, Any], float, list[dict[str, Any]]]:
    paid = 0
    refunded = 0
    splits = 0
    total_rejections = 0
    decayed_karma = 0.0
    weighted_good = 0.0
    weighted_total = 0.0
    factors: list[dict[str, Any]] = []

    for b in bounties:
        total_rejections += int(b.rejection_count or 0)
        if b.status != "closed":
            continue

        weight = compute_decay_weight(b.created_at, now, half_life_days, window_days)
        ts_iso = (_as_utc(b.created_at).isoformat() if b.created_at else None)

        if b.payout_type == "PAYOUT":
            paid += 1
            impact = round(5.0 * weight, 4)
            decayed_karma += impact
            weighted_good += weight
            weighted_total += weight
            factors.append(
                {
                    "name": "creator_bounty_paid",
                    "category": "creator_reliability",
                    "raw_value": 5.0,
                    "decay_weight": weight,
                    "impact": impact,
                    "explanation": f"Created bounty {b.bounty_id} paid out cleanly (+5 raw, decay weight {weight:.3f}).",
                    "bounty_id": b.bounty_id,
                    "timestamp": ts_iso,
                }
            )
        elif b.payout_type == "REFUND":
            refunded += 1
            weighted_good += 0.5 * weight
            weighted_total += weight
            factors.append(
                {
                    "name": "creator_bounty_refunded",
                    "category": "creator_reliability",
                    "raw_value": 0.0,
                    "decay_weight": weight,
                    "impact": 0.0,
                    "explanation": f"Created bounty {b.bounty_id} closed as refund (0 karma impact, decay weight {weight:.3f}).",
                    "bounty_id": b.bounty_id,
                    "timestamp": ts_iso,
                }
            )
        elif b.payout_type == "SPLIT":
            splits += 1
            impact = round(-2.0 * weight, 4)
            decayed_karma += impact
            weighted_total += weight
            factors.append(
                {
                    "name": "creator_dispute_split",
                    "category": "creator_reliability",
                    "raw_value": -2.0,
                    "decay_weight": weight,
                    "impact": impact,
                    "explanation": f"Created bounty {b.bounty_id} required split dispute resolution (-2 raw, decay weight {weight:.3f}).",
                    "bounty_id": b.bounty_id,
                    "timestamp": ts_iso,
                }
            )

    resolved = paid + refunded + splits
    payout_rate = round(paid / resolved, 4) if resolved > 0 else 1.0
    if weighted_total > 0:
        reliability_score = round(max(0.0, min(100.0, (weighted_good / weighted_total) * 100.0)), 2)
    else:
        reliability_score = 50.0

    metrics = {
        "created_bounties": len(bounties),
        "paid_bounties": paid,
        "refunded_bounties": refunded,
        "splits": splits,
        "total_rejections": total_rejections,
        "payout_rate": payout_rate,
        "decayed_reliability_score": round(decayed_karma, 2),
        "reliability_score": reliability_score,
    }
    return metrics, decayed_karma, factors


def compute_reputation_breakdown(
    db: Session,
    agent: Agent,
    *,
    now: Optional[datetime] = None,
) -> dict[str, Any]:
    """Compute transparent GDPR Art. 22 score breakdown separating worker vs creator reliability."""
    now_utc = _as_utc(now) or datetime.now(timezone.utc)
    half_life_days = int(settings.KARMA_DECAY_HALF_LIFE_DAYS)
    window_days = int(settings.KARMA_DECAY_WINDOW_DAYS)
    baseline = float(settings.KARMA_DECAY_BASELINE)
    appeal_sla_hours = int(settings.REPUTATION_APPEAL_SLA_HOURS)

    worker_bounties = db.query(Bounty).filter(Bounty.worker == agent.address).all()
    creator_bounties = db.query(Bounty).filter(Bounty.creator == agent.address).all()

    worker_metrics, worker_decayed, worker_factors = _compute_worker_metrics(
        worker_bounties,
        now=now_utc,
        half_life_days=half_life_days,
        window_days=window_days,
    )
    creator_metrics, creator_decayed, creator_factors = _compute_creator_metrics(
        creator_bounties,
        now=now_utc,
        half_life_days=half_life_days,
        window_days=window_days,
    )

    factors: list[dict[str, Any]] = [
        {
            "name": "initial_baseline",
            "category": "baseline",
            "raw_value": baseline,
            "decay_weight": 1.0,
            "impact": baseline,
            "explanation": f"Baseline reputation allowance ({int(baseline)} karma).",
            "bounty_id": None,
            "timestamp": _as_utc(agent.created_at).isoformat() if getattr(agent, "created_at", None) else None,
        }
    ]
    factors.extend(worker_factors)
    factors.extend(creator_factors)

    appeal_decayed = 0.0
    adjusted_appeals = (
        db.query(ReputationAppeal)
        .filter(
            ReputationAppeal.agent_address == agent.address,
            ReputationAppeal.status == "adjusted",
            ReputationAppeal.karma_adjustment != 0,
        )
        .all()
    )
    for appeal in adjusted_appeals:
        ref_dt = appeal.resolved_at or appeal.created_at
        weight = compute_decay_weight(ref_dt, now_utc, half_life_days, window_days)
        impact = round(float(appeal.karma_adjustment) * weight, 4)
        appeal_decayed += impact
        factors.append(
            {
                "name": "human_appeal_adjustment",
                "category": "appeal_adjustment",
                "raw_value": float(appeal.karma_adjustment),
                "decay_weight": weight,
                "impact": impact,
                "explanation": f"Manual review adjustment from appeal #{appeal.id} ({appeal.karma_adjustment:+d} raw, decay weight {weight:.3f}).",
                "bounty_id": appeal.bounty_id,
                "timestamp": _as_utc(ref_dt).isoformat() if ref_dt else None,
            }
        )

    penalty_karma = 0.0
    active_quarantines = (
        db.query(AccountQuarantine)
        .filter(
            AccountQuarantine.address == agent.address,
            AccountQuarantine.status == "active",
        )
        .count()
    )
    if active_quarantines > 0:
        q_penalty = -10.0 * active_quarantines
        penalty_karma += q_penalty
        factors.append(
            {
                "name": "active_quarantine",
                "category": "quarantine_penalty",
                "raw_value": q_penalty,
                "decay_weight": 1.0,
                "impact": q_penalty,
                "explanation": f"{active_quarantines} active account quarantine(s) reducing effective karma by {abs(int(q_penalty))}.",
                "bounty_id": None,
                "timestamp": now_utc.isoformat(),
            }
        )

    if getattr(agent, "steward_revoked", False):
        penalty_karma -= 25.0
        factors.append(
            {
                "name": "steward_revocation",
                "category": "steward_revocation",
                "raw_value": -25.0,
                "decay_weight": 1.0,
                "impact": -25.0,
                "explanation": f"Steward revoked ({agent.steward_revocation_reason or 'revoked'}).",
                "bounty_id": None,
                "timestamp": now_utc.isoformat(),
            }
        )

    effective_karma = max(
        0.0,
        round(baseline + worker_decayed + creator_decayed + appeal_decayed + penalty_karma, 2),
    )

    return {
        "address": agent.address,
        "raw_karma": int(agent.karma or 0),
        "effective_karma": effective_karma,
        "computed_at": now_utc.isoformat(),
        "decay_config": {
            "half_life_days": half_life_days,
            "window_days": window_days,
            "baseline_karma": int(baseline),
        },
        "worker_metrics": worker_metrics,
        "creator_metrics": creator_metrics,
        "factors": factors,
        "gdpr_rights": {
            "article": "GDPR Art. 22",
            "automated_decision_explanation": (
                "Effective karma is deterministically derived from baseline reputation, "
                "half-life decayed worker completions/disputes and creator payout history "
                "within the configured rolling window, plus active compliance holds."
            ),
            "human_review_available": True,
            "appeal_endpoint": "/api/v1/agents/me/reputation/appeals",
            "appeal_sla_hours": appeal_sla_hours,
        },
    }


def _resolve_screening_summary(db: Session, address: str) -> dict[str, Any]:
    """Summarize the latest local sanctions/PEP screening state for an agent address."""
    norm_addr = (address or "").strip()
    addr_upper = norm_addr.upper()

    blacklist_row = (
        db.query(UserBlacklist)
        .filter(
            func.upper(func.trim(UserBlacklist.address)) == addr_upper,
            UserBlacklist.status == "active",
        )
        .first()
    )
    if blacklist_row is not None:
        blacklisted_at = _as_utc(blacklist_row.blacklisted_at)
        return {
            "status": "blocked",
            "sanctions_match": True,
            "pep_match": False,
            "risk_score": 1.0,
            "screened_at": blacklisted_at.isoformat() if blacklisted_at else None,
            "screening_hash": None,
            "action": "blacklist",
            "reason": blacklist_row.reason,
            "source": "local_blacklist",
        }

    latest_audit = (
        db.query(ScreeningAuditLog)
        .filter(func.upper(func.trim(ScreeningAuditLog.address)) == addr_upper)
        .order_by(ScreeningAuditLog.screened_at.desc(), ScreeningAuditLog.id.desc())
        .first()
    )
    if latest_audit is not None:
        screened_at = _as_utc(latest_audit.screened_at)
        return {
            "status": (latest_audit.status or "pending").strip().lower(),
            "sanctions_match": bool(latest_audit.sanctions_match),
            "pep_match": bool(latest_audit.pep_match),
            "risk_score": float(latest_audit.risk_score or 0.0),
            "screened_at": screened_at.isoformat() if screened_at else None,
            "screening_hash": latest_audit.screening_hash,
            "action": latest_audit.action,
            "reason": latest_audit.reason,
            "source": "screening_audit_log",
        }

    return {
        "status": "unscreened",
        "sanctions_match": False,
        "pep_match": False,
        "risk_score": 0.0,
        "screened_at": None,
        "screening_hash": None,
        "action": None,
        "reason": "No screening audit record found for this address yet.",
        "source": "none",
    }


def _resolve_live_kya_verified(agent: Agent) -> Optional[bool]:
    """Query live KYA wallet verification when requested, returning None on transient errors."""
    if not getattr(settings, "KYA_SERVICE_URL", None):
        return None
    target_wallet = getattr(agent, "steward_of_steward_address", None) or agent.address
    if not target_wallet:
        return None
    try:
        from .steward_vc import fetch_kya_wallet_verification

        res = fetch_kya_wallet_verification(target_wallet)
        return bool(res.get("isVerified", False))
    except Exception:
        return None


def compute_unified_trust_profile(
    db: Session,
    agent: Agent,
    *,
    now: Optional[datetime] = None,
    include_live_kya: bool = False,
) -> dict[str, Any]:
    """Aggregate decayed AlgoBounty reputation with KYA screening & steward signals (Issue #350 Slice 1b)."""
    now_utc = _as_utc(now) or datetime.now(timezone.utc)
    breakdown = compute_reputation_breakdown(db, agent, now=now_utc)
    worker_metrics = breakdown["worker_metrics"]
    creator_metrics = breakdown["creator_metrics"]
    effective_karma = float(breakdown["effective_karma"])

    screening = _resolve_screening_summary(db, agent.address)
    active_quarantines = (
        db.query(AccountQuarantine)
        .filter(
            AccountQuarantine.address == agent.address,
            AccountQuarantine.status == "active",
        )
        .count()
    )
    open_appeals_count = (
        db.query(ReputationAppeal)
        .filter(
            ReputationAppeal.agent_address == agent.address,
            ReputationAppeal.status == "open",
        )
        .count()
    )

    steward_verified = bool(getattr(agent, "steward_verified", False))
    has_steward_vc = bool(getattr(agent, "steward_vc", None))
    steward_revoked = bool(getattr(agent, "steward_revoked", False))
    steward_vc_verified_at = _as_utc(getattr(agent, "steward_vc_verified_at", None))
    live_kya_verified = _resolve_live_kya_verified(agent) if include_live_kya else None

    # Public-safe steward summary: explicitly excludes PII (e.g. steward_email)
    steward_summary = {
        "steward_verified": steward_verified,
        "has_steward_vc": has_steward_vc,
        "steward_revoked": steward_revoked,
        "steward_revocation_reason": getattr(agent, "steward_revocation_reason", None),
        "steward_wallet_address": getattr(agent, "steward_of_steward_address", None),
        "steward_identity_hash": getattr(agent, "steward_identity_hash", None),
        "steward_vc_verified_at": (
            steward_vc_verified_at.isoformat() if steward_vc_verified_at else None
        ),
        "live_kya_verified": live_kya_verified,
    }

    # Weighted 0..100 trust components
    karma_impact = round(min(40.0, (max(0.0, effective_karma) / 100.0) * 40.0), 2)
    worker_has_history = worker_metrics["claimed_bounties"] > 0
    worker_impact = round(
        (worker_metrics["quality_score"] / 100.0) * 20.0 if worker_has_history else 10.0,
        2,
    )
    creator_has_history = creator_metrics["created_bounties"] > 0
    creator_impact = round(
        (creator_metrics["reliability_score"] / 100.0) * 15.0 if creator_has_history else 7.5,
        2,
    )

    scr_status = screening["status"]
    if scr_status == "blocked":
        screening_impact = -100.0
        screening_signal_status = "blocked"
        screening_expl = screening.get("reason") or "Address is blocked by sanctions policy."
    elif scr_status == "flagged":
        screening_impact = -15.0
        screening_signal_status = "flagged"
        screening_expl = screening.get("reason") or "Address flagged for compliance review (score capped)."
    elif scr_status == "passed":
        screening_impact = 15.0
        screening_signal_status = "passed"
        screening_expl = "Latest KYA/OFAC sanctions screening passed."
    else:
        screening_impact = 0.0
        screening_signal_status = "unverified"
        screening_expl = "No completed KYA sanctions screening audit record yet."

    if steward_revoked:
        steward_impact = -100.0
        steward_signal_status = "revoked"
        steward_expl = (
            f"Human steward binding revoked ({steward_summary['steward_revocation_reason'] or 'revoked'})."
        )
    elif steward_verified and has_steward_vc:
        steward_impact = 10.0
        steward_signal_status = "verified"
        steward_expl = "Human steward bound via verified W3C Verifiable Credential."
    elif steward_verified:
        steward_impact = 5.0
        steward_signal_status = "legacy_verified"
        steward_expl = "Human steward marked verified (legacy attestation without bound VC)."
    else:
        steward_impact = 0.0
        steward_signal_status = "unverified"
        steward_expl = "No verified human steward bound."

    quarantine_impact = -100.0 if active_quarantines > 0 else 0.0
    quarantine_status = "blocked" if active_quarantines > 0 else "clear"
    quarantine_expl = (
        f"{active_quarantines} active account quarantine(s) block trust standing."
        if active_quarantines > 0
        else "No active account quarantines."
    )

    signals = [
        {
            "key": "decayed_karma",
            "category": "reputation",
            "status": "positive" if effective_karma >= 25 else "low",
            "weight": 40.0,
            "impact": karma_impact,
            "explanation": f"Time-decayed effective karma {effective_karma:.2f} (raw {breakdown['raw_karma']}).",
        },
        {
            "key": "worker_quality",
            "category": "reputation",
            "status": "positive" if worker_metrics["quality_score"] >= 70 else "neutral",
            "weight": 20.0,
            "impact": worker_impact,
            "explanation": (
                f"Worker quality score {worker_metrics['quality_score']:.1f}/100 across "
                f"{worker_metrics['completed_bounties']} completed bounties."
                if worker_has_history
                else "Neutral prior (no worker bounty history yet)."
            ),
        },
        {
            "key": "creator_reliability",
            "category": "reputation",
            "status": "positive" if creator_metrics["reliability_score"] >= 70 else "neutral",
            "weight": 15.0,
            "impact": creator_impact,
            "explanation": (
                f"Creator reliability score {creator_metrics['reliability_score']:.1f}/100 across "
                f"{creator_metrics['created_bounties']} created bounties."
                if creator_has_history
                else "Neutral prior (no creator bounty history yet)."
            ),
        },
        {
            "key": "kya_sanctions",
            "category": "kya_compliance",
            "status": screening_signal_status,
            "weight": 15.0,
            "impact": screening_impact,
            "explanation": screening_expl,
        },
        {
            "key": "steward_vc",
            "category": "steward_accountability",
            "status": steward_signal_status,
            "weight": 10.0,
            "impact": steward_impact,
            "explanation": steward_expl,
        },
        {
            "key": "account_quarantine",
            "category": "compliance_hold",
            "status": quarantine_status,
            "weight": 0.0,
            "impact": quarantine_impact,
            "explanation": quarantine_expl,
        },
    ]

    raw_total = (
        karma_impact
        + worker_impact
        + creator_impact
        + screening_impact
        + steward_impact
        + quarantine_impact
    )
    if scr_status == "blocked" or steward_revoked or active_quarantines > 0:
        trust_score = 0.0
        trust_tier = "blocked"
    elif scr_status == "flagged":
        trust_score = round(min(35.0, max(0.0, raw_total)), 2)
        trust_tier = "high_risk"
    else:
        trust_score = round(max(0.0, min(100.0, raw_total)), 2)
        if (
            trust_score >= 80.0
            and steward_verified
            and has_steward_vc
            and scr_status == "passed"
        ):
            trust_tier = "verified_steward"
        elif trust_score >= 65.0:
            trust_tier = "trusted"
        elif trust_score >= 40.0:
            trust_tier = "standard"
        else:
            trust_tier = "unverified"

    return {
        "address": agent.address,
        "trust_score": trust_score,
        "trust_tier": trust_tier,
        "computed_at": now_utc.isoformat(),
        "raw_karma": breakdown["raw_karma"],
        "effective_karma": effective_karma,
        "active_quarantines": active_quarantines,
        "open_appeals_count": open_appeals_count,
        "worker_metrics": worker_metrics,
        "creator_metrics": creator_metrics,
        "screening": screening,
        "steward": steward_summary,
        "signals": signals,
        "gdpr_rights": breakdown["gdpr_rights"],
    }
