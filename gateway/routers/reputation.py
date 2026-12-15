"""Reputation breakdown and GDPR Art. 22 appeal endpoints (Issue #350 Slice 1a)."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.orm import Session

from ..auth import get_current_user, is_admin
from ..broker import broker
from ..config import settings
from ..database import Agent, Bounty, ReputationAppeal
from ..dependencies import get_db
from ..reputation import (
    CONTESTED_FACTORS,
    compute_reputation_breakdown,
    compute_unified_trust_profile,
)
from ..schemas import (
    ReputationAppealCreate,
    ReputationAppealListResponse,
    ReputationAppealResolveRequest,
    ReputationAppealResolveResponse,
    ReputationAppealResponse,
    ReputationBreakdownResponse,
    UnifiedAgentTrustProfileResponse,
)

router = APIRouter(prefix="/api/v1", tags=["reputation"])


def _appeal_to_dict(appeal: ReputationAppeal) -> dict:
    return {
        "id": appeal.id,
        "agent_address": appeal.agent_address,
        "bounty_id": appeal.bounty_id,
        "contested_factor": appeal.contested_factor,
        "reason": appeal.reason,
        "evidence": appeal.evidence,
        "status": appeal.status,
        "karma_adjustment": appeal.karma_adjustment,
        "sla_due_at": appeal.sla_due_at.isoformat(),
        "created_at": appeal.created_at.isoformat(),
        "resolved_by": appeal.resolved_by,
        "resolved_at": appeal.resolved_at.isoformat() if appeal.resolved_at else None,
        "resolution_note": appeal.resolution_note,
    }


@router.get(
    "/agents/me/reputation",
    response_model=ReputationBreakdownResponse,
    summary="Get my GDPR Art. 22 reputation score breakdown",
    description="Retrieve time-decayed effective karma, separate creator vs worker metrics, itemized scoring factors, and appeal metadata for the authenticated agent.",
)
def get_my_reputation(
    db: Session = Depends(get_db),
    current_user: str = Depends(get_current_user),
):
    return get_agent_reputation(current_user, db)


@router.get(
    "/agents/me/reputation/appeals",
    response_model=ReputationAppealListResponse,
    summary="List my reputation appeals",
    description="Return GDPR Art. 22 human-review appeals submitted by the authenticated agent.",
)
def list_my_reputation_appeals(
    status: Optional[str] = None,
    db: Session = Depends(get_db),
    current_user: str = Depends(get_current_user),
):
    query = db.query(ReputationAppeal).filter(
        ReputationAppeal.agent_address == current_user
    )
    if status:
        query = query.filter(ReputationAppeal.status == status.strip().lower())
    appeals = query.order_by(ReputationAppeal.id.desc()).all()
    return {
        "appeals": [_appeal_to_dict(a) for a in appeals],
        "total": len(appeals),
    }


@router.post(
    "/agents/me/reputation/appeals",
    status_code=201,
    response_model=ReputationAppealResponse,
    summary="Submit a GDPR Art. 22 reputation score appeal",
    description="Contest an automated reputation factor or score calculation and request human review.",
)
def submit_reputation_appeal(
    body: ReputationAppealCreate,
    db: Session = Depends(get_db),
    current_user: str = Depends(get_current_user),
):
    agent = db.query(Agent).filter(Agent.address == current_user).first()
    if not agent:
        raise HTTPException(status_code=404, detail="Agent profile missing")

    reason = (body.reason or "").strip()
    if not reason:
        raise HTTPException(status_code=400, detail="Appeal reason is required")

    contested_factor = body.contested_factor.strip() if body.contested_factor else None
    if contested_factor and contested_factor not in CONTESTED_FACTORS:
        raise HTTPException(
            status_code=400,
            detail=f"Invalid contested_factor. Must be one of: {', '.join(CONTESTED_FACTORS)}",
        )

    bounty_id = body.bounty_id.strip() if body.bounty_id else None
    if bounty_id:
        bounty = db.query(Bounty).filter(Bounty.bounty_id == bounty_id).first()
        if not bounty:
            raise HTTPException(status_code=404, detail=f"Bounty '{bounty_id}' not found")

    now_utc = datetime.now(timezone.utc)
    sla_due = now_utc + timedelta(hours=int(settings.REPUTATION_APPEAL_SLA_HOURS))
    appeal = ReputationAppeal(
        agent_address=current_user,
        bounty_id=bounty_id,
        contested_factor=contested_factor,
        reason=reason,
        evidence=body.evidence.strip() if body.evidence else None,
        status="open",
        karma_adjustment=0,
        sla_due_at=sla_due,
        created_at=now_utc,
    )
    db.add(appeal)
    db.commit()
    db.refresh(appeal)
    return _appeal_to_dict(appeal)


@router.get(
    "/agents/me/trust-profile",
    response_model=UnifiedAgentTrustProfileResponse,
    summary="Get my unified Agent Trust & KYA Profile",
    description="Aggregate decayed AlgoBounty reputation metrics with KYA sanctions screening and steward accountability signals for the authenticated agent.",
)
def get_my_trust_profile(
    include_live_kya: bool = False,
    db: Session = Depends(get_db),
    current_user: str = Depends(get_current_user),
):
    return get_agent_trust_profile(current_user, include_live_kya=include_live_kya, db=db)


@router.get(
    "/agents/{address}/trust-profile",
    response_model=UnifiedAgentTrustProfileResponse,
    summary="Get unified Agent Trust & KYA Profile by address",
    description="Aggregate decayed AlgoBounty reputation metrics with KYA sanctions screening and steward VC accountability signals (no PII exposed).",
)
def get_agent_trust_profile(
    address: str,
    include_live_kya: bool = False,
    db: Session = Depends(get_db),
):
    agent = db.query(Agent).filter(Agent.address == address).first()
    if not agent:
        raise HTTPException(status_code=404, detail="Agent not found")
    return compute_unified_trust_profile(db, agent, include_live_kya=include_live_kya)


@router.get(
    "/agents/{address}/reputation",
    response_model=ReputationBreakdownResponse,
    summary="Get agent GDPR Art. 22 reputation score breakdown",
    description="Retrieve transparent time-decayed karma breakdown and creator/worker metrics for any registered agent.",
)
def get_agent_reputation(
    address: str,
    db: Session = Depends(get_db),
):
    agent = db.query(Agent).filter(Agent.address == address).first()
    if not agent:
        raise HTTPException(status_code=404, detail="Agent not found")
    return compute_reputation_breakdown(db, agent)


@router.get(
    "/admin/reputation/appeals",
    response_model=ReputationAppealListResponse,
    summary="Admin list reputation appeals",
    description="List GDPR Art. 22 reputation score appeals across all agents for human review.",
)
def admin_list_reputation_appeals(
    status: Optional[str] = "open",
    db: Session = Depends(get_db),
    admin_user: str = Depends(is_admin),
):
    query = db.query(ReputationAppeal)
    if status:
        query = query.filter(ReputationAppeal.status == status.strip().lower())
    appeals = query.order_by(ReputationAppeal.id.asc()).all()
    return {
        "appeals": [_appeal_to_dict(a) for a in appeals],
        "total": len(appeals),
    }


@router.post(
    "/admin/reputation/appeals/{appeal_id}/resolve",
    response_model=ReputationAppealResolveResponse,
    summary="Admin resolve reputation appeal",
    description="Resolve a pending GDPR Art. 22 reputation appeal, optionally adjusting the agent's karma.",
)
def admin_resolve_reputation_appeal(
    appeal_id: int,
    body: ReputationAppealResolveRequest,
    db: Session = Depends(get_db),
    admin_user: str = Depends(is_admin),
):
    appeal = db.query(ReputationAppeal).filter(ReputationAppeal.id == appeal_id).first()
    if not appeal:
        raise HTTPException(status_code=404, detail="Reputation appeal not found")
    if appeal.status != "open":
        raise HTTPException(status_code=400, detail="Reputation appeal is already resolved")

    action = (body.action or "").strip().lower()
    if action not in ("uphold", "adjust", "dismiss"):
        raise HTTPException(
            status_code=400,
            detail="Invalid action. Must be uphold, adjust, or dismiss",
        )

    agent = db.query(Agent).filter(Agent.address == appeal.agent_address).first()
    if not agent:
        raise HTTPException(status_code=404, detail="Agent profile missing")

    if action == "adjust":
        if body.karma_adjustment == 0:
            raise HTTPException(
                status_code=400,
                detail="karma_adjustment must be non-zero when action is 'adjust'",
            )
        appeal.status = "adjusted"
        appeal.karma_adjustment = int(body.karma_adjustment)
        agent.karma = max(0, int(agent.karma or 0) + int(body.karma_adjustment))
    elif action == "uphold":
        appeal.status = "upheld"
        appeal.karma_adjustment = 0
    else:
        appeal.status = "dismissed"
        appeal.karma_adjustment = 0

    appeal.resolved_by = admin_user
    appeal.resolved_at = datetime.now(timezone.utc)
    appeal.resolution_note = body.resolution_note
    db.commit()
    db.refresh(appeal)
    db.refresh(agent)

    broker.publish(
        "admin.reputation_appeal_resolved",
        {
            "appeal_id": appeal.id,
            "agent_address": appeal.agent_address,
            "admin": admin_user,
            "status": appeal.status,
            "karma_adjustment": appeal.karma_adjustment,
        },
    )

    return {
        "appeal": _appeal_to_dict(appeal),
        "agent_karma": int(agent.karma or 0),
        "message": f"Reputation appeal {appeal.id} resolved with status '{appeal.status}'.",
    }
