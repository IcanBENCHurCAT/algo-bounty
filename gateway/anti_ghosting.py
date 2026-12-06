"""
Phase 1 anti-ghosting safeguards for HITM bounties (Issue #174).

Provides:
- min_hitm_review_days_for_amount: scaled review-window floors by bounty amount.
- assess_creator_inactivity: computes creator inactivity from recorded DB activity.
"""

from datetime import datetime, timezone
from typing import Optional

from sqlalchemy import func
from sqlalchemy.orm import Session

from .database import Agent, Bounty

HIGH_VALUE_THRESHOLD_MICROALGO = 100_000_000        # 100 ALGO
VERY_HIGH_VALUE_THRESHOLD_MICROALGO = 1_000_000_000  # 1,000 ALGO

MIN_HITM_REVIEW_DAYS_DEFAULT = 3
MIN_HITM_REVIEW_DAYS_100_ALGO = 7
MIN_HITM_REVIEW_DAYS_1000_ALGO = 14
MAX_HITM_REVIEW_DAYS = 90
DEFAULT_INACTIVITY_THRESHOLD_DAYS = 14


def min_hitm_review_days_for_amount(amount_microalgo: int) -> int:
    """Return the minimum allowed HITM review window (days) for a bounty amount."""
    amount = amount_microalgo or 0
    if amount >= VERY_HIGH_VALUE_THRESHOLD_MICROALGO:
        return MIN_HITM_REVIEW_DAYS_1000_ALGO
    if amount >= HIGH_VALUE_THRESHOLD_MICROALGO:
        return MIN_HITM_REVIEW_DAYS_100_ALGO
    return MIN_HITM_REVIEW_DAYS_DEFAULT


def _ensure_utc(dt: Optional[datetime]) -> Optional[datetime]:
    """Normalize a datetime (or ISO string) to timezone-aware UTC."""
    if dt is None:
        return None
    if isinstance(dt, str):
        dt = datetime.fromisoformat(dt.replace("Z", "+00:00"))
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def assess_creator_inactivity(
    db: Session,
    creator_address: str,
    *,
    inactivity_threshold_days: int = DEFAULT_INACTIVITY_THRESHOLD_DAYS,
) -> dict:
    """Assess whether a bounty creator appears inactive from recorded platform timestamps.

    Checks the creator's most recent ``Bounty.created_at`` and ``Agent.created_at``
    timestamps. Returns a dict with:
      - ``creator_inactive_warning`` (bool)
      - ``creator_inactive_days`` (int | None)
      - ``warning_message`` (str | None)
    """
    if not creator_address or db is None:
        return {
            "creator_inactive_warning": False,
            "creator_inactive_days": None,
            "warning_message": None,
        }

    latest_bounty_ts = (
        db.query(func.max(Bounty.created_at))
        .filter(Bounty.creator == creator_address)
        .scalar()
    )
    agent_created_ts = (
        db.query(Agent.created_at)
        .filter(Agent.address == creator_address)
        .scalar()
    )

    candidates = [
        ts
        for ts in (_ensure_utc(latest_bounty_ts), _ensure_utc(agent_created_ts))
        if ts is not None
    ]
    if not candidates:
        return {
            "creator_inactive_warning": False,
            "creator_inactive_days": None,
            "warning_message": None,
        }

    latest_activity = max(candidates)
    now = datetime.now(timezone.utc)
    inactive_days = max(0, (now - latest_activity).days)
    warning = inactive_days >= inactivity_threshold_days
    warning_message = (
        f"Creator has had no recorded platform activity for {inactive_days} days "
        f"(threshold: {inactivity_threshold_days} days). HITM review or approval may be delayed."
        if warning
        else None
    )
    return {
        "creator_inactive_warning": warning,
        "creator_inactive_days": inactive_days,
        "warning_message": warning_message,
    }
