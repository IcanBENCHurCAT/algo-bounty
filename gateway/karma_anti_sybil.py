"""Anti-sybil unique-counterparty karma cap helpers for bounty completions (Issue #349 Slice 1).

Prevents sybil rings and self-dealing wallets from farming unlimited karma by:
1. Suppressing positive completion karma bonuses when creator and worker are the same
   address or share a verified human steward (``steward_identity_hash`` or
   ``steward_of_steward_address``).
2. Capping how many completed, paid bounties between the same undirected
   ``(creator, worker)`` counterparty pair grant positive karma bonuses.

Penalties (negative karma deltas, e.g. creator ghosting) are never suppressed.
"""

from __future__ import annotations

import logging
from typing import Optional

from sqlalchemy import and_, or_
from sqlalchemy.orm import Session

from .config import settings
from .database import Agent, Bounty

logger = logging.getLogger(__name__)


def _norm(value: Optional[str]) -> str:
    """Return a stripped lowercase identifier, or empty string when missing."""
    return value.strip().lower() if isinstance(value, str) else ""


def _resolve_agents(
    db: Session,
    bounty: Bounty,
    worker_agent: Optional[Agent],
    creator_agent: Optional[Agent],
) -> tuple[Optional[Agent], Optional[Agent]]:
    """Fetch worker and creator Agent rows when addresses exist and objects were not provided."""
    if worker_agent is None and getattr(bounty, "worker", None):
        worker_agent = db.query(Agent).filter(Agent.address == bounty.worker).first()
    if creator_agent is None and getattr(bounty, "creator", None):
        creator_agent = db.query(Agent).filter(Agent.address == bounty.creator).first()
    return worker_agent, creator_agent


def _share_steward_identity(
    creator_norm: str,
    worker_norm: str,
    creator_agent: Optional[Agent],
    worker_agent: Optional[Agent],
) -> bool:
    """Return True if creator and worker share a verified steward identity or steward wallet."""
    c_hash = _norm(getattr(creator_agent, "steward_identity_hash", None))
    w_hash = _norm(getattr(worker_agent, "steward_identity_hash", None))
    if c_hash and w_hash and c_hash == w_hash:
        return True

    c_steward = _norm(getattr(creator_agent, "steward_of_steward_address", None))
    w_steward = _norm(getattr(worker_agent, "steward_of_steward_address", None))
    if c_steward and w_steward and c_steward == w_steward:
        return True
    if w_steward and creator_norm and w_steward == creator_norm:
        return True
    if c_steward and worker_norm and c_steward == worker_norm:
        return True
    return False


def check_counterparty_karma_eligibility(
    db: Session,
    bounty: Bounty,
    *,
    worker_agent: Optional[Agent] = None,
    creator_agent: Optional[Agent] = None,
) -> tuple[bool, Optional[str]]:
    """Determine whether positive completion karma may be awarded for ``bounty``.

    Returns ``(True, None)`` when eligible, or ``(False, reason)`` when suppressed.
    """
    creator_raw = bounty.creator.strip() if isinstance(bounty.creator, str) else ""
    worker_raw = bounty.worker.strip() if isinstance(bounty.worker, str) else ""
    creator_norm = creator_raw.lower()
    worker_norm = worker_raw.lower()

    if getattr(settings, "BLOCK_SELF_OR_SAME_STEWARD_KARMA", False):
        if creator_norm and worker_norm and creator_norm == worker_norm:
            return False, "self_counterparty"
        worker_agent, creator_agent = _resolve_agents(db, bounty, worker_agent, creator_agent)
        if _share_steward_identity(creator_norm, worker_norm, creator_agent, worker_agent):
            return False, "same_steward"

    cap = getattr(settings, "MAX_KARMA_AWARDS_PER_COUNTERPARTY_PAIR", 0)
    if cap > 0 and creator_raw and worker_raw:
        prior_count = (
            db.query(Bounty)
            .filter(
                Bounty.bounty_id != bounty.bounty_id,
                Bounty.status == "closed",
                Bounty.payout_type == "PAYOUT",
                or_(
                    and_(Bounty.creator == creator_raw, Bounty.worker == worker_raw),
                    and_(Bounty.creator == worker_raw, Bounty.worker == creator_raw),
                ),
            )
            .count()
        )
        if prior_count >= cap:
            return False, "counterparty_pair_cap"

    return True, None


def award_bounty_completion_karma(
    db: Session,
    bounty: Bounty,
    *,
    worker_delta: int = 0,
    creator_delta: int = 0,
    increment_completed: bool = True,
    worker_agent: Optional[Agent] = None,
    creator_agent: Optional[Agent] = None,
) -> dict[str, object]:
    """Apply bounty completion karma and ``completed_bounties`` updates with anti-sybil guards.

    Negative karma deltas (penalties) always apply. Positive deltas are suppressed to 0
    when ``check_counterparty_karma_eligibility`` flags self-dealing, shared stewardship,
    or a saturated counterparty pair. Caller is responsible for ``db.commit()``.
    """
    worker_agent, creator_agent = _resolve_agents(db, bounty, worker_agent, creator_agent)

    if increment_completed and worker_agent is not None:
        worker_agent.completed_bounties += 1

    eligible = True
    reason: Optional[str] = None
    if worker_delta > 0 or creator_delta > 0:
        eligible, reason = check_counterparty_karma_eligibility(
            db,
            bounty,
            worker_agent=worker_agent,
            creator_agent=creator_agent,
        )

    applied_worker_delta = worker_delta if (worker_delta < 0 or eligible) else 0
    applied_creator_delta = creator_delta if (creator_delta < 0 or eligible) else 0

    if worker_agent is not None and applied_worker_delta != 0:
        worker_agent.karma += applied_worker_delta
    if creator_agent is not None and applied_creator_delta != 0:
        creator_agent.karma += applied_creator_delta

    if not eligible:
        logger.warning(
            "karma_bonus_suppressed bounty_id=%s creator=%s worker=%s reason=%s",
            bounty.bounty_id,
            bounty.creator,
            bounty.worker,
            reason,
        )

    return {
        "worker_karma_awarded": applied_worker_delta if worker_agent is not None else 0,
        "creator_karma_awarded": applied_creator_delta if creator_agent is not None else 0,
        "suppressed": not eligible,
        "reason": reason,
    }
