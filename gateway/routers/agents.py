import json
from datetime import datetime, timezone
from ..schemas import (AgentProfileResponse, AgentLinkGitHub,
    StewardRegisterRequest, StewardRegisterResponse,
    StewardVerifyInitiateRequest, StewardVerifyInitiateResponse,
    StewardVerifyRequest, StewardVerifyResponse,
    StewardDelegateRequest, StewardDelegateResponse,
    TaxUpdateRequest, TaxUpdateResponse, PayoutSummaryResponse,
    WithholdingConfigResponse)
from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.orm import Session
from ..config import settings
from ..database import Agent
from ..auth import get_current_user
from ..dependencies import get_db
from ..screening import SCREENING_STATUS_BLOCKED
from ..steward_vc import (
    StewardVCConfigurationError,
    build_w3c_steward_vc,
    complete_kya_email_verification,
    fetch_kya_wallet_verification,
    initiate_kya_email_verification,
    is_steward_revoked_in_db,
    parse_and_validate_steward_vc,
    propagate_steward_revocation,
    screen_steward_address,
    verify_steward_vc_and_revocation,
)

# Tax withholding rates by jurisdiction (simplified schedule)
TAX_WITHHOLDING_SCHEDULE = {
    "US": {"rate": 0.24, "threshold_usd": 600.0, "form": "W-9",
           "desc": "24% federal backup withholding applies to payouts >$600/yr for US persons"},
    "DE": {"rate": 0.0, "threshold_usd": 600.0, "form": "W-8BEN",
           "desc": "No US withholding under US-Germany tax treaty; self-report in home jurisdiction"},
    "GB": {"rate": 0.0, "threshold_usd": 600.0, "form": "W-8BEN",
           "desc": "No US withholding under US-UK tax treaty"},
    "IN": {"rate": 0.25, "threshold_usd": 600.0, "form": "W-8BEN",
           "desc": "25% treaty rate applies for Indian residents with valid W-8BEN"},
    "CA": {"rate": 0.0, "threshold_usd": 600.0, "form": "W-8BEN",
           "desc": "No US withholding under US-Canada tax treaty"},
    "AU": {"rate": 0.0, "threshold_usd": 600.0, "form": "W-8BEN",
           "desc": "No US withholding under US-Australia tax treaty"},
}


def _determine_withholding(agent: Agent) -> WithholdingConfigResponse:
    """Determine the withholding configuration for an agent based on jurisdiction and form."""
    jur = (agent.tax_jurisdiction or "US").upper()
    schedule = TAX_WITHHOLDING_SCHEDULE.get(jur, {
        "rate": 0.0, "threshold_usd": 600.0, "form": "W-8BEN",
        "desc": f"Default 0% withholding for {jur}; agent self-responsible for tax compliance"
    })
    withhold = schedule["rate"]
    if agent.cumulative_payouts_year and agent.cumulative_payouts_year > schedule["threshold_usd"]:
        withhold = schedule["rate"]
    else:
        withhold = 0.0
    return WithholdingConfigResponse(
        tax_jurisdiction=jur,
        tax_form=agent.tax_form_submitted if agent.tax_form_submitted else "unsubmitted",
        tax_withhold_rate=withhold,
        treaty_benefit=getattr(agent, "_treaty_benefit", False),
        withholding_description=schedule["desc"],
    )


def _agent_to_dict(agent: Agent) -> dict:
    """Convert Agent ORM object to a dictionary with all fields for response models."""
    return {
        "address": agent.address,
        "github_username": agent.github_username,
        "karma": agent.karma,
        "completed_bounties": agent.completed_bounties,
        "disputes_lost": agent.disputes_lost,
        "steward_name": agent.steward_name,
        "steward_email": agent.steward_email,
        "steward_verified": agent.steward_verified,
        "steward_stablecoin_address": agent.steward_stablecoin_address,
        "steward_of": agent.steward_of,
        "steward_of_steward_address": agent.steward_of_steward_address,
        "steward_identity_hash": getattr(agent, "steward_identity_hash", None),
        "steward_vc_verified_at": (
            agent.steward_vc_verified_at.isoformat()
            if getattr(agent, "steward_vc_verified_at", None)
            else None
        ),
        "steward_revoked": bool(getattr(agent, "steward_revoked", False)),
        "steward_revocation_reason": getattr(agent, "steward_revocation_reason", None),
        "has_steward_vc": bool(getattr(agent, "steward_vc", None)),
        "tax_jurisdiction": agent.tax_jurisdiction,
        "tax_form_submitted": agent.tax_form_submitted,
        "tax_form_date": agent.tax_form_date.isoformat() if agent.tax_form_date else None,
        "cumulative_payouts_year": agent.cumulative_payouts_year,
        "tax_withhold_rate": agent.tax_withhold_rate,
    }


router = APIRouter(prefix="/api/v1/agents", tags=["agents"])

@router.get(
    "/me",
    response_model=AgentProfileResponse,
    summary="Get current agent profile",
    description="Retrieve the profile and reputation (karma) details of the currently authenticated agent."
)
def get_my_profile(db: Session = Depends(get_db), current_user: str = Depends(get_current_user)):
    return get_agent(current_user, db)

@router.get(
    "/{address}",
    response_model=AgentProfileResponse,
    summary="Get agent by address",
    description="Retrieve the profile and reputation (karma) details of any agent by their Algorand wallet address."
)
def get_agent(address: str, db: Session = Depends(get_db)):
    """
    Get the profile of an agent by their wallet address.
    """
    agent = db.query(Agent).filter(Agent.address == address).first()
    if not agent:
        raise HTTPException(status_code=404, detail="Agent not found")
    return _agent_to_dict(agent)

@router.put(
    "/me/github",
    response_model=AgentProfileResponse,
    summary="Link GitHub username to profile",
    description="Link a GitHub username to the currently authenticated agent's profile."
)
def link_github_username(body: AgentLinkGitHub, db: Session = Depends(get_db), current_user: str = Depends(get_current_user)):
    agent = db.query(Agent).filter(Agent.address == current_user).first()
    if not agent:
        raise HTTPException(status_code=404, detail="Agent profile missing")

    existing = db.query(Agent).filter(Agent.github_username == body.github_username, Agent.address != current_user).first()
    if existing:
        raise HTTPException(status_code=400, detail="GitHub username already linked to another wallet address")

    agent.github_username = body.github_username
    db.commit()
    db.refresh(agent)
    return _agent_to_dict(agent)

# ─── Stewardship endpoints (Legal #165) ────────────────────────────────

@router.put(
    "/me/steward",
    response_model=StewardRegisterResponse,
    summary="Register a human steward for this agent",
    description="Link a human steward (name, email, optional stablecoin address) to the authenticated agent's profile. "
    "The steward assumes full legal, tax, and financial responsibility per Constitution §5.8."
)
def register_steward(body: StewardRegisterRequest, db: Session = Depends(get_db), current_user: str = Depends(get_current_user)):
    agent = db.query(Agent).filter(Agent.address == current_user).first()
    if not agent:
        raise HTTPException(status_code=404, detail="Agent profile missing")

    if getattr(agent, "steward_revoked", False):
        raise HTTPException(
            status_code=403,
            detail=f"Steward has been revoked: {agent.steward_revocation_reason or 'revoked'}",
        )

    steward_wallet = (body.steward_wallet_address or "").strip() or agent.steward_of_steward_address or current_user
    rev_reason = is_steward_revoked_in_db(db, steward_address=steward_wallet)
    if rev_reason:
        propagate_steward_revocation(db, steward_address=steward_wallet, reason=rev_reason)
        raise HTTPException(status_code=403, detail=f"Steward has been revoked: {rev_reason}")

    agent.steward_name = body.steward_name
    agent.steward_email = body.steward_email
    agent.steward_stablecoin_address = body.steward_stablecoin_address
    agent.steward_of_steward_address = steward_wallet
    if settings.REQUIRE_STEWARD_VC:
        agent.steward_verified = False
    else:
        agent.steward_verified = True
    db.commit()
    db.refresh(agent)

    return {
        "status": "registered",
        "steward_name": agent.steward_name,
        "steward_email": agent.steward_email,
        "steward_verified": agent.steward_verified,
        "steward_wallet_address": agent.steward_of_steward_address,
        "steward_revoked": bool(agent.steward_revoked),
    }


@router.post(
    "/me/steward/verify/initiate",
    response_model=StewardVerifyInitiateResponse,
    summary="Initiate KYA email OTP verification for steward",
    description="Start KYA email verification for the authenticated agent's human steward wallet.",
)
def initiate_steward_verification(
    body: StewardVerifyInitiateRequest,
    db: Session = Depends(get_db),
    current_user: str = Depends(get_current_user),
):
    agent = db.query(Agent).filter(Agent.address == current_user).first()
    if not agent:
        raise HTTPException(status_code=404, detail="Agent profile missing")
    if getattr(agent, "steward_revoked", False):
        raise HTTPException(
            status_code=403,
            detail=f"Steward has been revoked: {agent.steward_revocation_reason or 'revoked'}",
        )

    email = (body.steward_email or agent.steward_email or "").strip()
    steward_wallet = (body.steward_wallet_address or agent.steward_of_steward_address or current_user).strip()
    if not email:
        raise HTTPException(status_code=400, detail="Steward email is required for verification")

    rev_reason = is_steward_revoked_in_db(db, steward_address=steward_wallet)
    if rev_reason:
        raise HTTPException(status_code=403, detail=f"Steward has been revoked: {rev_reason}")

    changed = False
    if agent.steward_email != email:
        agent.steward_email = email
        changed = True
    if agent.steward_of_steward_address != steward_wallet:
        agent.steward_of_steward_address = steward_wallet
        changed = True
    if changed:
        db.commit()

    res = initiate_kya_email_verification(email, steward_wallet)
    return {
        "status": "otp_sent",
        "attempt_id": res["attemptId"],
        "steward_wallet_address": steward_wallet,
        "steward_email": email,
    }


def _validate_steward_vc_http(raw_vc: str | dict, steward_wallet: str) -> dict:
    """Validate a Steward VC and translate validation or config errors into HTTP exceptions."""
    try:
        return parse_and_validate_steward_vc(raw_vc, expected_wallet=steward_wallet)
    except StewardVCConfigurationError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=403, detail=f"Invalid steward Verifiable Credential: {exc}") from exc


@router.post(
    "/me/steward/verify",
    response_model=StewardVerifyResponse,
    summary="Verify steward via KYA and bind W3C Verifiable Credential",
    description="Complete KYA email OTP verification, validate a provided W3C VC, or verify an already-verified KYA steward wallet.",
)
def verify_steward(
    body: StewardVerifyRequest,
    db: Session = Depends(get_db),
    current_user: str = Depends(get_current_user),
):
    agent = db.query(Agent).filter(Agent.address == current_user).first()
    if not agent:
        raise HTTPException(status_code=404, detail="Agent profile missing")
    if getattr(agent, "steward_revoked", False):
        raise HTTPException(
            status_code=403,
            detail=f"Steward has been revoked: {agent.steward_revocation_reason or 'revoked'}",
        )

    steward_wallet = (body.steward_wallet_address or agent.steward_of_steward_address or current_user).strip()

    if body.attempt_id and body.code:
        res = complete_kya_email_verification(body.attempt_id, body.code, steward_wallet)
        claim = res.get("claim")
        if not isinstance(claim, dict):
            raise HTTPException(status_code=403, detail="KYA did not return a valid verification claim")
        vc_dict = _validate_steward_vc_http(
            build_w3c_steward_vc(claim, steward_wallet, steward_name=agent.steward_name),
            steward_wallet,
        )
    elif body.steward_vc:
        vc_dict = _validate_steward_vc_http(body.steward_vc, steward_wallet)

        lookup = fetch_kya_wallet_verification(steward_wallet)
        lookup_claim = lookup.get("claim")
        if (
            not lookup.get("isVerified")
            or not isinstance(lookup_claim, dict)
            or not str(lookup_claim.get("identityHash") or "").strip()
        ):
            raise HTTPException(
                status_code=403,
                detail="Steward wallet is not verified in KYA",
            )
        expected_hash = str(lookup_claim["identityHash"]).strip().lower()
        vc_hash = str(vc_dict["credentialSubject"]["identityHash"]).strip().lower()
        if expected_hash != vc_hash:
            raise HTTPException(
                status_code=403,
                detail="Steward VC identityHash does not match KYA wallet verification",
            )
    else:
        lookup = fetch_kya_wallet_verification(steward_wallet)
        if not lookup.get("isVerified") or not lookup.get("claim"):
            raise HTTPException(status_code=403, detail="Steward wallet is not verified in KYA")
        vc_dict = _validate_steward_vc_http(
            build_w3c_steward_vc(lookup["claim"], steward_wallet, steward_name=agent.steward_name),
            steward_wallet,
        )

    identity_hash = vc_dict["credentialSubject"]["identityHash"].lower()
    rev_reason = is_steward_revoked_in_db(
        db,
        steward_address=steward_wallet,
        identity_hash=identity_hash,
    )
    if rev_reason:
        propagate_steward_revocation(
            db,
            steward_address=steward_wallet,
            identity_hash=identity_hash,
            reason=rev_reason,
        )
        raise HTTPException(status_code=403, detail=f"Steward has been revoked: {rev_reason}")

    result = screen_steward_address(steward_wallet, db=db)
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

    verified_dt = datetime.now(timezone.utc)
    issuance_raw = vc_dict.get("issuanceDate")
    if isinstance(issuance_raw, str) and issuance_raw.strip():
        try:
            parsed_dt = datetime.fromisoformat(issuance_raw.strip().replace("Z", "+00:00"))
            verified_dt = parsed_dt if parsed_dt.tzinfo is not None else parsed_dt.replace(tzinfo=timezone.utc)
        except ValueError:
            pass

    agent.steward_of_steward_address = steward_wallet
    agent.steward_vc = json.dumps(vc_dict)
    agent.steward_identity_hash = identity_hash
    agent.steward_vc_verified_at = verified_dt
    agent.steward_verified = True
    agent.steward_revoked = False
    agent.steward_revocation_reason = None
    db.commit()
    db.refresh(agent)

    return {
        "status": "verified",
        "steward_verified": True,
        "steward_wallet_address": steward_wallet,
        "steward_identity_hash": identity_hash,
        "steward_vc_verified_at": verified_dt.isoformat(),
        "steward_vc": vc_dict,
    }


@router.post(
    "/steward/delegate",
    response_model=StewardDelegateResponse,
    summary="Delegate steward verification to another agent wallet",
    description="Bind a target agent wallet to the authenticated steward's verified W3C Verifiable Credential.",
)
def delegate_steward_to_agent(
    body: StewardDelegateRequest,
    db: Session = Depends(get_db),
    current_user: str = Depends(get_current_user),
):
    caller = db.query(Agent).filter(Agent.address == current_user).first()
    if not caller or getattr(caller, "steward_revoked", False) or not caller.steward_verified:
        raise HTTPException(
            status_code=403,
            detail="Verified, non-revoked steward is required to delegate agents",
        )

    caller_steward_wallet = (caller.steward_of_steward_address or current_user).strip()
    if body.steward_wallet_address and body.steward_wallet_address.strip() != caller_steward_wallet:
        raise HTTPException(
            status_code=403,
            detail="Cannot delegate on behalf of a different steward wallet",
        )

    verify_steward_vc_and_revocation(db, caller, action="steward_delegate")

    target_addr = body.agent_address.strip()
    if not target_addr:
        raise HTTPException(status_code=400, detail="agent_address is required")

    target = db.query(Agent).filter(Agent.address == target_addr).first()
    if target is not None and getattr(target, "steward_revoked", False):
        rev_reason = getattr(target, "steward_revocation_reason", None) or "revoked"
        raise HTTPException(
            status_code=403,
            detail=f"Target agent or steward has been revoked: {rev_reason}",
        )

    target_hash = (getattr(target, "steward_identity_hash", None) or "").strip().lower() if target else ""
    target_steward = (getattr(target, "steward_of_steward_address", None) or "").strip() if target else ""

    rev_reason = is_steward_revoked_in_db(
        db,
        steward_address=target_addr,
        identity_hash=target_hash or None,
    )
    if not rev_reason and target_steward:
        rev_reason = is_steward_revoked_in_db(db, steward_address=target_steward)
    if rev_reason:
        raise HTTPException(
            status_code=403,
            detail=f"Target agent or steward has been revoked: {rev_reason}",
        )

    if target is not None:
        caller_hash = (caller.steward_identity_hash or "").strip().lower()
        target_vc = (getattr(target, "steward_vc", None) or "").strip()
        is_unbound = (
            not target.steward_verified
            and not target_steward
            and not target_hash
            and not target_vc
        )
        is_self = target.address == current_user or target.address == caller_steward_wallet
        same_steward_by_hash = bool(caller_hash and target_hash and target_hash == caller_hash)
        same_steward_by_wallet = bool(
            target_steward
            and target_steward == caller_steward_wallet
            and (not caller_hash or not target_hash or target_hash == caller_hash)
        )
        if not (is_unbound or is_self or same_steward_by_hash or same_steward_by_wallet):
            raise HTTPException(
                status_code=403,
                detail="Target agent is already bound to a different steward",
            )
    else:
        target = Agent(address=target_addr, karma=25)
        db.add(target)

    target.steward_name = caller.steward_name
    target.steward_email = caller.steward_email
    target.steward_stablecoin_address = caller.steward_stablecoin_address
    target.steward_of = caller.steward_of
    target.steward_of_steward_address = caller_steward_wallet
    target.steward_vc = caller.steward_vc
    target.steward_identity_hash = caller.steward_identity_hash
    target.steward_vc_verified_at = caller.steward_vc_verified_at
    target.steward_verified = True
    target.steward_revoked = False
    target.steward_revocation_reason = None
    db.commit()

    return {
        "status": "delegated",
        "steward_wallet_address": caller_steward_wallet,
        "steward_identity_hash": caller.steward_identity_hash or "",
        "delegated_agent_address": target_addr,
        "steward_verified": True,
    }

@router.get(
    "/steward/{steward_address}",
    response_model=list[AgentProfileResponse],
    summary="List all agents for a steward address",
    description="Return all agent profiles that reference the given steward wallet address via steward_of_steward_address."
)
def list_agents_for_steward(steward_address: str, db: Session = Depends(get_db)):
    agents = db.query(Agent).filter(
        Agent.steward_of_steward_address == steward_address
    ).all()
    result = []
    for a in agents:
        result.append(_agent_to_dict(a))
    return result

# ─── Tax compliance endpoints (Legal #170) ────────────────────────────────

@router.put(
    "/me/tax",
    response_model=TaxUpdateResponse,
    summary="Update tax jurisdiction and form",
    description="Set the agent's tax jurisdiction (ISO 3166-1 alpha-2), submit W-9 (US) or W-8BEN (non-US), "
    "and claim treaty benefits if applicable. This is used to determine 1099-K reporting obligations."
)
def update_tax_info(body: TaxUpdateRequest, db: Session = Depends(get_db),
                    current_user: str = Depends(get_current_user)):
    agent = db.query(Agent).filter(Agent.address == current_user).first()
    if not agent:
        raise HTTPException(status_code=404, detail="Agent profile missing")

    jur = body.tax_jurisdiction.upper()
    if len(jur) != 2 or not jur.isalpha():
        raise HTTPException(status_code=400, detail=f"Invalid tax jurisdiction: {body.tax_jurisdiction}")

    agent.tax_jurisdiction = jur
    schedule = TAX_WITHHOLDING_SCHEDULE.get(jur, {
        "rate": 0.0, "threshold_usd": 600.0, "form": "W-8BEN",
    })
    agent.tax_form_submitted = True
    agent.tax_form_date = datetime.now(timezone.utc)

    cum = agent.cumulative_payouts_year or 0.0
    exceeds = cum > schedule["threshold_usd"]
    needs_withholding = schedule["rate"] > 0 and exceeds
    withhold = schedule["rate"] if needs_withholding else 0.0

    agent.cumulative_payouts_year = cum
    agent.tax_withhold_rate = withhold

    db.commit()
    db.refresh(agent)

    return TaxUpdateResponse(
        status="updated",
        tax_jurisdiction=jur,
        tax_form=body.tax_form,
        tax_form_date=agent.tax_form_date.isoformat(),
        treaty_benefit=body.treaty_benefit,
        cumulative_payouts_year=agent.cumulative_payouts_year,
        tax_withhold_rate=agent.tax_withhold_rate,
        needs_withholding=needs_withholding,
    )

@router.get(
    "/me/tax/payouts",
    response_model=PayoutSummaryResponse,
    summary="Get cumulative payout summary",
    description="Returns the agent's year-to-date cumulative payouts and 1099-K threshold status."
)
def get_payout_summary(db: Session = Depends(get_db),
                       current_user: str = Depends(get_current_user)):
    agent = db.query(Agent).filter(Agent.address == current_user).first()
    if not agent:
        raise HTTPException(status_code=404, detail="Agent profile missing")

    cum = agent.cumulative_payouts_year or 0.0
    return PayoutSummaryResponse(
        agent_address=current_user,
        cumulative_payouts_year=cum,
        k_1099_threshold=600.0,
        exceeded=cum > 600.0,
        tax_jurisdiction=agent.tax_jurisdiction,
        tax_form_submitted=agent.tax_form_submitted,
        tax_withhold_rate=agent.tax_withhold_rate,
    )

@router.get(
    "/me/tax/withholding",
    response_model=WithholdingConfigResponse,
    summary="Get withholding configuration",
    description="Returns the withholding rate and description for the agent based on jurisdiction and form."
)
def get_withholding_config(db: Session = Depends(get_db),
                           current_user: str = Depends(get_current_user)):
    agent = db.query(Agent).filter(Agent.address == current_user).first()
    if not agent:
        raise HTTPException(status_code=404, detail="Agent profile missing")
    return _determine_withholding(agent)

@router.post(
    "/me/tax/record-payout",
    summary="Record a payout for cumulative tracking",
    description="Record a payout amount for the authenticated agent in USD. "
    "Called after each bounty completion to accumulate payouts for 1099-K threshold tracking."
)
def record_payout(db: Session = Depends(get_db),
                  current_user: str = Depends(get_current_user),
                  amount: float = 0.0):
    agent = db.query(Agent).filter(Agent.address == current_user).first()
    if not agent:
        raise HTTPException(status_code=404, detail="Agent profile missing")

    agent.cumulative_payouts_year = (agent.cumulative_payouts_year or 0.0) + amount

    jur = (agent.tax_jurisdiction or "US").upper()
    schedule = TAX_WITHHOLDING_SCHEDULE.get(jur, {"rate": 0.0, "threshold_usd": 600.0})
    exceeds = agent.cumulative_payouts_year > schedule["threshold_usd"]
    withhold = schedule["rate"] if exceeds and schedule["rate"] > 0 else 0.0
    agent.tax_withhold_rate = withhold

    db.commit()
    db.refresh(agent)

    return {"status": "recorded", "cumulative": agent.cumulative_payouts_year,
            "exceeds_threshold": exceeds, "withhold_rate": withhold}
