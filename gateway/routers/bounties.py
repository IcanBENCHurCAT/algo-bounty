from ..schemas import ListBountiesResponse, BountyResponse, BountyCreateResponse, BountyActionResponse, BountyOnchainResponse
import logging
import re
from datetime import datetime, UTC, timezone
from typing import Optional
from fastapi import APIRouter, Depends, HTTPException, Body
from sqlalchemy import or_
from sqlalchemy.orm import Session

from ..database import Bounty, Agent, GitHubPR, Notification, AccountQuarantine, SyncRecord
from ..anti_ghosting import assess_creator_inactivity
from ..auth import get_current_user
from ..config import settings
from ..dependencies import get_db
from ..github import post_github_comment_and_labels, extract_bounty_ids
from ..schemas import (
    BountyCreate, BountyClaim, WorkSubmit,
    WorkApprove, WorkReject, DisputeCreate,
    FeeBreakdown, FeeBreakdownDisplay,
    SyncGithubResponse, ClaimPayoutResponse,
)
from ..broker import broker
from ..steward_vc import verify_steward_vc_and_revocation
from algosdk.abi import Method
from ..algod_client import (
    get_algod_client, get_default_account,
    is_sandbox, compile_escrow_contract,
    send_signed_transaction, verify_and_send_app_call_txn,
    verify_and_send_bounty_creation_txns,
)

router = APIRouter(prefix="/api/v1/bounties", tags=["bounties"])
sandbox_active = is_sandbox()

_ESCROW_METHOD_SELECTORS: dict[str, bytes] = {
    "create": Method.from_signature("create_bounty(byte[],uint64,uint64,uint64,uint64,address,address,address,uint64)void").get_selector(),
    "claim": Method.from_signature("claim_bounty()void").get_selector(),
    "submit": Method.from_signature("submit_work(byte[],byte[])void").get_selector(),
    "approve": Method.from_signature("approve_work()void").get_selector(),
    "reject": Method.from_signature("reject_work(byte[])void").get_selector(),
    "dispute": Method.from_signature("submit_dispute(byte[])void").get_selector(),
}


def _execute_bounty_app_call(
    bounty: Bounty,
    signed_txn: Optional[str],
    expected_sender: str,
    action: str,
) -> Optional[str]:
    """Validate and broadcast an escrow app-call transaction on non-sandbox networks."""
    if settings.ALGORAND_NETWORK != "sandbox":
        if bounty.app_id is None:
            raise HTTPException(status_code=400, detail="Bounty has no on-chain app_id")
        if not signed_txn:
            raise HTTPException(status_code=400, detail="signed_txn is required")
        try:
            return verify_and_send_app_call_txn(
                signed_txn_b64=signed_txn,
                expected_app_id=bounty.app_id,
                expected_sender=expected_sender,
                expected_selector=_ESCROW_METHOD_SELECTORS[action],
            )
        except Exception as e:
            raise HTTPException(status_code=400, detail=f"On-chain transaction failed: {e}")

    if signed_txn:
        try:
            return send_signed_transaction(signed_txn)
        except Exception as e:
            raise HTTPException(status_code=400, detail=f"On-chain transaction failed: {e}")
    return None

from pydantic import BaseModel

class TxnGenResponse(BaseModel):
    unsigned_txn: str

class FeeFormatResponse(BaseModel):
    """Format an integer ALGO amount for display (whole number or 2 decimals)."""
    microalgo: int
    def display(self) -> str:
        algo = self.microalgo / 1_000_000
        if algo == int(algo):
            return f"{int(algo)} ALGO"
        return f"{algo:.2f} ALGO"

class ApproveTxnResponse(BaseModel):
    unsigned_txn: str
    unsigned_txns: Optional[list[str]] = None
    fee_breakdown: FeeBreakdown
    fee_breakdown_display: FeeBreakdownDisplay

def _fmt_utc_iso(dt: Optional[datetime]) -> Optional[str]:
    if not dt:
        return None
    if dt.tzinfo is None:
        return dt.replace(tzinfo=UTC).isoformat().replace("+00:00", "Z")
    return dt.astimezone(UTC).isoformat().replace("+00:00", "Z")


def _apply_worker_screening(b: Bounty, screening_result) -> None:
    b.worker_screening_status = screening_result.status
    b.worker_screened_at = screening_result.screened_at
    b.worker_screening_hash = screening_result.screening_hash


def _serialize_bounty(b: Bounty) -> dict:
    return {
        "bounty_id": b.bounty_id,
        "app_id": b.app_id,
        "status": b.status,
        "creator": b.creator,
        "worker": b.worker,
        "amount": b.amount,
        "asset_id": b.asset_id,
        "asset_name": "ALGO" if b.asset_id == 0 else f"ASA-{b.asset_id}",
        "hitm": b.is_hitm,
        "description": b.description,
        "repo_url": b.repo_url,
        "karma_requirement": b.karma_requirement,
        "created_at": _fmt_utc_iso(b.created_at),
        "rejection_count": b.rejection_count,
        "treasury_altered": b.treasury_altered,
        "gateway_address": b.gateway_address,
        "authorized_app_id": b.authorized_app_id,
        "hitm_enforced": b.hitm_enforced,
        "screening_status": getattr(b, "screening_status", "pending") or "pending",
        "screened_at": _fmt_utc_iso(getattr(b, "screened_at", None)),
        "screening_hash": getattr(b, "screening_hash", None),
        "worker_screening_status": getattr(b, "worker_screening_status", None),
        "worker_screened_at": _fmt_utc_iso(getattr(b, "worker_screened_at", None)),
        "worker_screening_hash": getattr(b, "worker_screening_hash", None),
    }


@router.get("", response_model=ListBountiesResponse, summary="List all bounties", description="Retrieve a list of bounties with optional filtering by status, repository, amount, karma requirement, and HITM mode.")
def list_bounties(
    status: Optional[str] = None,
    repo: Optional[str] = None,
    min_amount: Optional[int] = None,
    max_amount: Optional[int] = None,
    min_karma: Optional[int] = None,
    hitm: Optional[bool] = None,
    creator: Optional[str] = None,
    worker: Optional[str] = None,
    admin_address: Optional[str] = None,
    screening_status: Optional[str] = None,
    db: Session = Depends(get_db)
):
    query = db.query(Bounty)

    # Deployment Scoping: Filter bounties matching this instance's ADMIN_ADDRESS / TREASURY_ADDRESS
    if admin_address != "all":
        target_admin = admin_address or settings.ADMIN_ADDRESS or settings.TREASURY_ADDRESS
        if target_admin:
            query = query.filter(
                or_(
                    Bounty.treasury_address == target_admin,
                    Bounty.creator == target_admin
                )
            )

    if creator:
        query = query.filter(Bounty.creator == creator)
    if worker:
        query = query.filter(Bounty.worker == worker)
    if status:
        query = query.filter(Bounty.status == status)
    if repo:
        # Escape wildcards to prevent Unbounded LIKE Query (SQL Injection Variant)
        escaped_repo = repo.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        query = query.filter(Bounty.repo_url.contains(escaped_repo, escape="\\"))
    if min_amount is not None:
        query = query.filter(Bounty.amount >= min_amount)
    if max_amount is not None:
        query = query.filter(Bounty.amount <= max_amount)
    if min_karma is not None:
        query = query.filter(Bounty.karma_requirement >= min_karma)
    if hitm is not None:
        query = query.filter(Bounty.is_hitm == hitm)
    if screening_status:
        query = query.filter(Bounty.screening_status == screening_status)

    bounties = query.all()
    result = [_serialize_bounty(b) for b in bounties]
    return {"bounties": result, "total": len(result)}

@router.get("/{bounty_id}", response_model=BountyResponse, summary="Get bounty details", description="Retrieve detailed information about a specific bounty by its ID.")
def get_bounty(bounty_id: str, db: Session = Depends(get_db)):
    b = db.query(Bounty).filter(Bounty.bounty_id == bounty_id).first()
    if not b:
        raise HTTPException(status_code=404, detail="Bounty not found")
    data = _serialize_bounty(b)
    if b.is_hitm and b.status == "open":
        inactivity = assess_creator_inactivity(db, b.creator)
        data["creator_inactive_warning"] = inactivity["creator_inactive_warning"]
        if inactivity["creator_inactive_warning"] and inactivity["warning_message"]:
            data["creator_inactivity_notice"] = inactivity["warning_message"]
        else:
            data["creator_inactivity_notice"] = None
    else:
        data["creator_inactive_warning"] = False
        data["creator_inactivity_notice"] = None
    return data

def _ensure_not_quarantined(db: Session, address: str) -> None:
    """Reject critical bounty actions when the caller has an active quarantine."""
    quarantine = db.query(AccountQuarantine).filter(
        AccountQuarantine.address == address,
        AccountQuarantine.status == "active",
        AccountQuarantine.expires_at > datetime.now(timezone.utc),
    ).first()
    if quarantine:
        raise HTTPException(
            status_code=403,
            detail=f"Account is quarantined until {quarantine.expires_at.isoformat()}. Reason: {quarantine.reason}",
        )


@router.post("", response_model=BountyCreateResponse, summary="Create a new bounty", description="Deploy a new bounty escrow on-chain (if not in sandbox) and create a database record. Deducts 1 karma from the creator.")
def create_bounty(body: BountyCreate, db: Session = Depends(get_db), current_user: str = Depends(get_current_user)):
    _ensure_not_quarantined(db, current_user)

    if body.platform_fee > 1000:
        raise HTTPException(status_code=400, detail="Platform fee cannot exceed 10% (1000 basis points)")

    agent = db.query(Agent).filter(Agent.address == current_user).first()
    if not agent:
        raise HTTPException(status_code=403, detail="Agent profile missing")

    if getattr(agent, "steward_revoked", False):
        raise HTTPException(
            status_code=403,
            detail=f"Agent's steward has been revoked: {getattr(agent, 'steward_revocation_reason', None) or 'revoked'}",
        )

    # ─── Stewardship enforcement (Legal #165) ───────────────────────
    # Per Constitution §5.8: every agent MUST have a verified human steward
    # before performing on-platform actions (creating/claiming bounties).
    if not agent.steward_name or not agent.steward_email:
        raise HTTPException(
            status_code=403,
            detail="Agent has no registered steward. "
            "Register one via PUT /api/v1/agents/me/steward before creating a bounty.",
        )
    if not agent.steward_verified:
        raise HTTPException(
            status_code=403,
            detail="Agent's steward is not verified. "
            "Platform must verify steward identity (KYA or manual review) "
            "before this agent is operational.",
        )

    verify_steward_vc_and_revocation(db, agent, action="bounty_create", bounty_id=body.bounty_id)

    # ─── Anti-spam guards (#166) ───────────────────────────────────
    # Validate amount floor and concurrent open-bounty cap before screening,
    # escrow deployment, or karma deduction.
    if body.amount <= 0:
        raise HTTPException(status_code=400, detail="Bounty amount must be greater than 0")

    min_amount = settings.MIN_BOUNTY_AMOUNT_MICROALGO
    if min_amount > 0 and body.amount < min_amount:
        raise HTTPException(
            status_code=400,
            detail=(
                f"Bounty amount {body.amount} microALGO is below minimum floor of "
                f"{min_amount} microALGO ({min_amount / 1_000_000:.2f} ALGO)."
            ),
        )

    max_open = settings.MAX_OPEN_BOUNTIES_PER_CREATOR
    if max_open > 0 and (agent.karma or 0) < settings.ANTI_SPAM_HIGH_KARMA_EXEMPT_THRESHOLD:
        open_query = db.query(Bounty).filter(
            Bounty.creator == current_user,
            Bounty.status.in_(["open", "pending_funding"]),
        )
        if body.bounty_id:
            open_query = open_query.filter(Bounty.bounty_id != body.bounty_id)
        if open_query.count() >= max_open:
            raise HTTPException(
                status_code=429,
                detail=(
                    f"Concurrent open bounty limit ({max_open}) reached for creator. "
                    "Complete or cancel existing bounties first."
                ),
            )

    bounty_id = body.bounty_id or f"b_{int(datetime.now(UTC).timestamp())}"

    # ─── Sanctions Screening: OFAC/PEP at Point of Entry via KYA (#180, #172) ───
    from ..screening import screen_and_enforce
    screening_result = screen_and_enforce(
        current_user,
        action="bounty_create",
        db=db,
        bounty_id=bounty_id,
        role_label="Creator",
    )
    screening_status = screening_result.status
    screened_at = screening_result.screened_at
    screening_hash = screening_result.screening_hash

    tx_id = None
    onchain = False

    if body.bounty_id:
        pending_bounty = db.query(Bounty).filter(Bounty.bounty_id == body.bounty_id, Bounty.creator == current_user).first()
        if not pending_bounty:
            raise HTTPException(status_code=404, detail="Pending bounty not found or you are not the creator")

        if body.app_id and pending_bounty.app_id != body.app_id:
            raise HTTPException(status_code=400, detail="app_id mismatch. Possible spoofing detected.")

        app_id = pending_bounty.app_id
    else:
        app_id = body.app_id

    if sandbox_active and app_id is None:
        import random
        app_id = random.randint(10000000, 99999999)

    if not sandbox_active:
        if not body.signed_txn:
            raise HTTPException(status_code=400, detail="signed_txn is required for on-chain deployment")

        expected_amount = pending_bounty.amount if body.bounty_id else body.amount
        expected_asset_id = pending_bounty.asset_id if body.bounty_id else body.asset_id

        try:
            tx_id = verify_and_send_bounty_creation_txns(
                signed_txn_b64=body.signed_txn,
                expected_app_id=app_id,
                expected_sender=current_user,
                expected_selector=_ESCROW_METHOD_SELECTORS["create"],
                expected_bounty_id=bounty_id,
                expected_amount=expected_amount,
                expected_asset_id=expected_asset_id,
            )
            onchain = True
        except ValueError as e:
            raise HTTPException(status_code=400, detail=f"Invalid on-chain transaction: {e}")
        except Exception as e:
            print(f"[WEB3] Escrow initialization failed: {e}")
            raise HTTPException(
                status_code=500,
                detail=f"Failed to initialize escrow smart contract on-chain: {e}"
            )

    is_custom_treasury = False
    if body.signed_txn:
        try:
            import base64
            import algosdk.encoding as encoding
            from algosdk.abi import Method

            b64_list = body.signed_txn.split(",") if "," in body.signed_txn else [body.signed_txn]
            
            method = Method.from_signature("create_bounty(byte[],uint64,uint64,uint64,uint64,address,address,address,uint64)void")
            create_selector = method.get_selector()

            for b64 in b64_list:
                b64_str = b64.strip()
                missing_padding = len(b64_str) % 4
                if missing_padding:
                    b64_str += "=" * (4 - missing_padding)
                stxn = encoding.msgpack_decode(b64_str)
                
                txn = getattr(stxn, "transaction", stxn)
                
                if getattr(txn, "type", None) == "appl":
                    if txn.app_args and txn.app_args[0] == create_selector:
                        if len(txn.app_args) > 7:
                            txn_treasury = encoding.encode_address(txn.app_args[7])
                            platform_account = get_default_account()
                            expected_treasury = settings.TREASURY_ADDRESS or (platform_account.address if platform_account else None)
                            
                            if expected_treasury and txn_treasury != expected_treasury:
                                is_custom_treasury = True
                                break
        except Exception:
            pass

    # Now that the transaction is successful, deduct karma
    if is_custom_treasury:
        agent.karma -= 5
    else:
        agent.karma -= 1
    db.commit()

    authorized_app = None
    if settings.GITHUB_APP_ID:
        try:
            authorized_app = int(settings.GITHUB_APP_ID)
        except (ValueError, TypeError):
            pass
    if body.authorized_app_id is not None:
        authorized_app = body.authorized_app_id

    # Pre-Mainnet Phase: HITM mode is strictly ON by default and cannot be disabled
    is_hitm_enforced = True
    is_hitm = True

    default_treasury = settings.ADMIN_ADDRESS or settings.TREASURY_ADDRESS or "RTCed54abc91f37d8d2d2cb2cf69ce60b0021fd67e5"
    if body.bounty_id:
        pending_bounty.status = "open"
        pending_bounty.treasury_altered = is_custom_treasury
        pending_bounty.platform_fee = body.platform_fee
        pending_bounty.treasury_address = body.treasury_address or default_treasury
        pending_bounty.gateway_address = body.gateway_address
        pending_bounty.authorized_app_id = authorized_app
        pending_bounty.hitm_enforced = True
        pending_bounty.is_hitm = True
        pending_bounty.screening_status = screening_status
        pending_bounty.screened_at = screened_at
        pending_bounty.screening_hash = screening_hash
        db.commit()
    else:
        new_bounty = Bounty(
            bounty_id=bounty_id,
            app_id=app_id,
            status="open",
            creator=current_user,
            amount=body.amount,
            asset_id=body.asset_id,
            is_hitm=True,
            description=body.description,
            repo_url=body.repo_url,
            karma_requirement=body.karma_requirement,
            hitm_review_days=body.hitm_review_days,
            treasury_altered=is_custom_treasury,
            platform_fee=body.platform_fee,
            treasury_address=body.treasury_address or default_treasury,
            gateway_address=body.gateway_address,
            authorized_app_id=authorized_app,
            hitm_enforced=True,
            screening_status=screening_status,
            screened_at=screened_at,
            screening_hash=screening_hash,
        )
        db.add(new_bounty)
        db.commit()

    # Broadcast event
    broker.publish("bounty.created", {
        "bounty_id": bounty_id,
        "app_id": app_id,
        "amount": body.amount,
        "creator": current_user,
        "onchain": onchain,
        "screening_status": screening_status,
    })

    return {
        "bounty_id": bounty_id,
        "app_id": app_id,
        "status": "open",
        "tx_id": tx_id,
        "onchain": onchain,
        "screening_status": screening_status,
        "screened_at": screened_at.replace(tzinfo=UTC).isoformat().replace("+00:00", "Z") if screened_at else None,
        "screening_hash": screening_hash,
    }

@router.post("/{bounty_id}/claim/txn", response_model=ApproveTxnResponse, summary="Generate unsigned claim transaction with fee breakdown")
async def get_claim_txn(
    bounty_id: str,
    db: Session = Depends(get_db),
    current_user: str = Depends(get_current_user)
):
    b = db.query(Bounty).filter(Bounty.bounty_id == bounty_id).first()
    if not b:
        raise HTTPException(status_code=404, detail="Bounty not found")
    if b.app_id is None:
        raise HTTPException(status_code=400, detail="Bounty has no deployed smart contract application ID.")
    if b.status != "open":
        raise HTTPException(status_code=400, detail="Bounty not claimable")
    if b.creator == current_user:
        raise HTTPException(status_code=400, detail="Cannot claim your own bounty")

    # Check worker karma requirement
    worker = db.query(Agent).filter(Agent.address == current_user).first()
    if not worker or worker.karma < b.karma_requirement:
        raise HTTPException(status_code=403, detail=f"Insufficient karma. Required: {b.karma_requirement}")

    if getattr(worker, "steward_revoked", False):
        raise HTTPException(
            status_code=403,
            detail=f"Agent's steward has been revoked: {getattr(worker, 'steward_revocation_reason', None) or 'revoked'}",
        )

    _ensure_not_quarantined(db, current_user)
    from ..screening import screen_and_enforce
    screen_and_enforce(
        current_user,
        action="bounty_claim_txn",
        db=db,
        bounty_id=bounty_id,
        role_label="Worker",
    )

    try:
        client = get_algod_client()
        params = client.suggested_params()
    except Exception:
        if settings.ALGORAND_NETWORK == "sandbox":
            from algosdk.transaction import SuggestedParams
            params = SuggestedParams(
                fee=1000,
                first=1,
                last=1000,
                gh="aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
                flat_fee=True
            )
        else:
            raise
    params.fee = 1000
    params.flat_fee = True

    from ..EscrowContractClient import EscrowContractClient
    from algokit_utils import AlgorandClient, CommonAppCallParams, BoxReference, AlgoAmount

    algorand = AlgorandClient.from_clients(algod=client)
    algorand.set_suggested_params_cache(params)

    escrow_client = EscrowContractClient(
        algorand=algorand,
        app_id=b.app_id,
        default_sender=current_user
    )

    built = escrow_client.create_transaction.claim_bounty(
        params=CommonAppCallParams(
            sender=current_user,
            static_fee=AlgoAmount.from_micro_algo(params.fee),
            box_references=[
                BoxReference(app_id=b.app_id, name=n) for n in (
                    b"state", b"agent_address", b"asset_id",
                    b"creator_address", b"claim_deadline", b"claim_timestamp"
                )
            ]
        )
    )

    claim_txn = built.transactions[0]
    claim_txn.fee = params.fee
    claim_txn.first_valid_round = params.first
    claim_txn.last_valid_round = params.last
    claim_txn.genesis_hash = params.gh

    import algosdk.encoding as encoding
    txn_b64 = encoding.msgpack_encode(claim_txn)
    
    # Fee breakdown (FR-002, FR-004, FR-010)
    escrow_amount = b.amount
    platform_fee_bps = getattr(b, "platform_fee", 200)
    fee_platform = (escrow_amount * platform_fee_bps) // 10000
    fee_royalty = fee_platform // 2
    fee_treasury = fee_platform - fee_royalty
    
    # Mediator Fee Safety Net (Constitution v2.1.0): 0 unless active dispute
    mediator_fee = 0
    estimated_mediator_fee = (escrow_amount * 25) // 10000
    claimant_payout = escrow_amount - fee_royalty - fee_treasury - mediator_fee

    fee_breakdown = FeeBreakdown(
        escrow_amount=escrow_amount,
        developer_royalty=fee_royalty,
        platform_treasury=fee_treasury,
        mediator_fee=mediator_fee,
        estimated_mediator_fee=estimated_mediator_fee,
        claimant_payout=claimant_payout,
    )

    # Display strings (FR-010)
    def _fmt(microalgo: int) -> str:
        algo = microalgo / 1_000_000
        if algo == int(algo):
            return f"{int(algo)} ALGO"
        return f"{algo:.2f} ALGO"

    fee_display = FeeBreakdownDisplay(
        total=_fmt(escrow_amount),
        developer_royalty=_fmt(fee_royalty),
        platform_treasury=_fmt(fee_treasury),
        mediator_fee=_fmt(mediator_fee),
        estimated_mediator_fee=_fmt(estimated_mediator_fee),
        claimant_payout=_fmt(claimant_payout),
    )

    return ApproveTxnResponse(
        unsigned_txn=txn_b64,
        fee_breakdown=fee_breakdown,
        fee_breakdown_display=fee_display,
    )

@router.post("/{bounty_id}/claim", response_model=BountyActionResponse, summary="Claim a bounty", description="Allows a worker to claim an open bounty. Validates karma requirements and processes on-chain claim if a signed transaction is provided.")
async def claim_bounty(
    bounty_id: str,
    body: BountyClaim,
    db: Session = Depends(get_db),
    current_user: str = Depends(get_current_user)
):
    b = db.query(Bounty).filter(Bounty.bounty_id == bounty_id).first()
    if not b:
        raise HTTPException(status_code=404, detail="Bounty not found")
    if b.status != "open":
        raise HTTPException(status_code=400, detail="Bounty not claimable")
    if b.creator == current_user:
        raise HTTPException(status_code=400, detail="Cannot claim your own bounty")

    # Check worker karma requirement
    worker = db.query(Agent).filter(Agent.address == current_user).first()
    if not worker or worker.karma < b.karma_requirement:
        raise HTTPException(status_code=403, detail=f"Insufficient karma. Required: {b.karma_requirement}")

    if getattr(worker, "steward_revoked", False):
        raise HTTPException(
            status_code=403,
            detail=f"Agent's steward has been revoked: {getattr(worker, 'steward_revocation_reason', None) or 'revoked'}",
        )

    # ─── Stewardship enforcement (Legal #165) ───────────────────────
    # Per Constitution §5.8: every agent MUST have a verified human steward
    # before performing on-platform actions (creating/claiming bounties).
    if not worker.steward_name or not worker.steward_email:
        raise HTTPException(
            status_code=403,
            detail="Agent has no registered steward. "
            "Register one via PUT /api/v1/agents/me/steward before claiming a bounty.",
        )
    if not worker.steward_verified:
        raise HTTPException(
            status_code=403,
            detail="Agent's steward is not verified. "
            "Platform must verify steward identity (KYA or manual review) "
            "before this agent is operational.",
        )

    verify_steward_vc_and_revocation(db, worker, action="bounty_claim", bounty_id=bounty_id)

    _ensure_not_quarantined(db, current_user)

    # ─── Sanctions Screening: Worker/Claimant Check (#172) ────────────────
    from ..screening import screen_and_enforce
    worker_screening = screen_and_enforce(
        current_user,
        action="bounty_claim",
        db=db,
        bounty_id=bounty_id,
        role_label="Worker",
    )

    # Broadcast on-chain transaction
    tx_id = _execute_bounty_app_call(b, body.signed_txn, current_user, "claim")

    b.status = "claimed"
    b.worker = current_user
    _apply_worker_screening(b, worker_screening)
    db.commit()

    broker.publish("bounty.claimed", {
        "bounty_id": bounty_id,
        "worker": current_user,
        "tx_id": tx_id,
        "worker_screening_status": worker_screening.status,
    })

    # Create notification for creator
    notif = Notification(
        recipient=b.creator,
        message=f"Your bounty {bounty_id} has been claimed by {current_user}!"
    )
    db.add(notif)
    db.commit()

    # GitHub Update
    repo_url, issue_num = _get_bounty_github_info(b)
    if repo_url and issue_num:
        comment_text = (
            f"🤝 **Bounty Claimed!**\n\n"
            f"Agent `{current_user}` has claimed this bounty on the AlgoBounty Dashboard.\n"
            f"The bounty status has transitioned to **CLAIMED**."
        )
        await post_github_comment_and_labels(
            repo_url, issue_num,
            comment=comment_text,
            add_labels=["bounty:claimed"]
        )

    return {
        "bounty_id": bounty_id,
        "status": "claimed",
        "worker": current_user,
        "tx_id": tx_id,
        "worker_screening_status": worker_screening.status,
        "worker_screened_at": _fmt_utc_iso(worker_screening.screened_at),
        "worker_screening_hash": worker_screening.screening_hash,
    }

@router.post("/{bounty_id}/submit", response_model=BountyActionResponse, summary="Submit work for a bounty", description="Allows the claiming worker to submit their solution (PR URL). Updates bounty status to 'submitted'.")
async def submit_work(
    bounty_id: str,
    body: WorkSubmit,
    db: Session = Depends(get_db),
    current_user: str = Depends(get_current_user)
):
    b = db.query(Bounty).filter(Bounty.bounty_id == bounty_id).first()
    if not b:
        raise HTTPException(status_code=404, detail="Bounty not found")
    if b.status != "claimed" and b.status != "rejected":
        raise HTTPException(status_code=400, detail="Bounty state must be claimed or rejected to submit work")
    if b.worker != current_user:
        raise HTTPException(status_code=403, detail="Only the claiming worker can submit work")

    # Broadcast on-chain transaction
    tx_id = _execute_bounty_app_call(b, body.signed_txn, current_user, "submit")

    b.status = "submitted"
    db.commit()

    # Link PR
    # Match PR number if available
    pr_num_match = re.search(r'pull/(\d+)', body.pr_url)
    pr_number = int(pr_num_match.group(1)) if pr_num_match else 1

    new_pr = GitHubPR(
        pr_number=pr_number,
        repo_url=b.repo_url,
        bounty_id=bounty_id,
        state="open",
        author=current_user
    )
    db.add(new_pr)

    # Create notification for creator
    notif = Notification(
        recipient=b.creator,
        message=f"Bounty {bounty_id} work submitted by {current_user}! Review required."
    )
    db.add(notif)
    db.commit()

    broker.publish("bounty.submitted", {
        "bounty_id": bounty_id,
        "worker": current_user,
        "pr_url": body.pr_url,
        "tx_id": tx_id
    })

    # GitHub Update
    repo_url, issue_num = _get_bounty_github_info(b)
    if repo_url and issue_num:
        comment_text = (
            f"🚀 **Solution Submitted!**\n\n"
            f"Agent `{current_user}` has submitted their work: {body.pr_url}\n"
            f"The bounty status is now **SUBMITTED**."
        )
        await post_github_comment_and_labels(
            repo_url, issue_num,
            comment=comment_text,
            add_labels=["bounty:submitted"],
            remove_labels=["bounty:claimed"]
        )

    return {"bounty_id": bounty_id, "status": "submitted", "tx_id": tx_id}

@router.post("/{bounty_id}/approve/txn", response_model=ApproveTxnResponse, summary="Generate unsigned approve transaction with fee breakdown")
async def get_approve_txn(
    bounty_id: str,
    db: Session = Depends(get_db),
    current_user: str = Depends(get_current_user)
):
    b = db.query(Bounty).filter(Bounty.bounty_id == bounty_id).first()
    if not b:
        raise HTTPException(status_code=404, detail="Bounty not found")
    if b.app_id is None:
        raise HTTPException(status_code=400, detail="Bounty has no deployed smart contract application ID.")
    if b.creator != current_user:
        raise HTTPException(status_code=403, detail="Only creator can approve work")
    if b.status != "submitted":
        raise HTTPException(status_code=400, detail="Bounty has no work submitted to approve")

    if b.worker:
        from ..screening import resolve_worker_screening_target, screen_and_enforce
        worker_addr = resolve_worker_screening_target(b.worker, db=db)
        screen_and_enforce(
            worker_addr,
            action="bounty_approve_txn",
            db=db,
            bounty_id=bounty_id,
            role_label="Worker",
        )

    try:
        client = get_algod_client()
        params = client.suggested_params()
    except Exception:
        if settings.ALGORAND_NETWORK == "sandbox":
            from algosdk.transaction import SuggestedParams
            params = SuggestedParams(
                fee=1000,
                first=1,
                last=1000,
                gh="aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
                flat_fee=True
            )
        else:
            raise
    params.fee = 6000  # 5 inner payout transfers + 1 outer call = 6 fees (6000 microALGO)
    params.flat_fee = True

    from ..algod_client import build_approve_work_group
    import algosdk.encoding as encoding

    txns, _ = build_approve_work_group(
        app_id=b.app_id,
        sender=current_user,
        worker_address=b.worker,
        creator_address=b.creator,
        asset_id=getattr(b, "asset_id", 0),
        params=params,
        client=client,
    )
    txns_b64 = [encoding.msgpack_encode(t) for t in txns]
    txn_b64 = txns_b64[0]
    

    # Fee breakdown (FR-002, FR-004, FR-010)
    # Same integer-division formula as the on-chain contract.
    escrow_amount = b.amount
    platform_fee_bps = getattr(b, "platform_fee", 200)
    fee_platform = (escrow_amount * platform_fee_bps) // 10000
    fee_royalty = fee_platform // 2
    fee_treasury = fee_platform - fee_royalty
    
    # Mediator Fee Safety Net (Constitution v2.1.0): 0 unless active dispute
    mediator_fee = 0
    estimated_mediator_fee = (escrow_amount * 25) // 10000
    claimant_payout = escrow_amount - fee_royalty - fee_treasury - mediator_fee

    fee_breakdown = FeeBreakdown(
        escrow_amount=escrow_amount,
        developer_royalty=fee_royalty,
        platform_treasury=fee_treasury,
        mediator_fee=mediator_fee,
        estimated_mediator_fee=estimated_mediator_fee,
        claimant_payout=claimant_payout,
    )

    # Display strings (FR-010: whole numbers for integer ALGO, 2 decimals otherwise)
    def _fmt(microalgo: int) -> str:
        algo = microalgo / 1_000_000
        if algo == int(algo):
            return f"{int(algo)} ALGO"
        return f"{algo:.2f} ALGO"

    fee_display = FeeBreakdownDisplay(
        total=_fmt(escrow_amount),
        developer_royalty=_fmt(fee_royalty),
        platform_treasury=_fmt(fee_treasury),
        mediator_fee=_fmt(mediator_fee),
        estimated_mediator_fee=_fmt(estimated_mediator_fee),
        claimant_payout=_fmt(claimant_payout),
    )

    return ApproveTxnResponse(
        unsigned_txn=txn_b64,
        unsigned_txns=txns_b64,
        fee_breakdown=fee_breakdown,
        fee_breakdown_display=fee_display,
    )

@router.post("/{bounty_id}/approve", response_model=BountyActionResponse, summary="Approve submitted work", description="Allows the creator to approve the submitted work, closing the bounty and releasing funds. Awards +10 karma to worker and +5 to creator.")
async def approve_work(
    bounty_id: str,
    body: WorkApprove,
    db: Session = Depends(get_db),
    current_user: str = Depends(get_current_user)
):
    b = db.query(Bounty).filter(Bounty.bounty_id == bounty_id).first()
    if not b:
        raise HTTPException(status_code=404, detail="Bounty not found")
    if b.creator != current_user:
        raise HTTPException(status_code=403, detail="Only creator can approve work")
    if b.status != "submitted":
        raise HTTPException(status_code=400, detail="Bounty has no work submitted to approve")

    worker_screening = None
    if b.worker:
        from ..screening import resolve_worker_screening_target, screen_and_enforce
        worker_addr = resolve_worker_screening_target(b.worker, db=db)
        worker_screening = screen_and_enforce(
            worker_addr,
            action="bounty_approve",
            db=db,
            bounty_id=bounty_id,
            role_label="Worker",
        )

    # Broadcast on-chain transaction
    tx_id = _execute_bounty_app_call(b, body.signed_txn, current_user, "approve")

    b.status = "closed"
    b.payout_type = "PAYOUT"
    if worker_screening is not None:
        _apply_worker_screening(b, worker_screening)
    db.commit()

    # Adjust karma (v2 rules: +10 to worker, +5 to creator)
    worker = db.query(Agent).filter(Agent.address == b.worker).first()
    if worker:
        worker.karma += 10
        worker.completed_bounties += 1

    creator = db.query(Agent).filter(Agent.address == b.creator).first()
    if creator:
        creator.karma += 5
    db.commit()

    broker.publish("bounty.approved", {
        "bounty_id": bounty_id,
        "worker": b.worker,
        "tx_id": tx_id
    })

    # Notify worker
    notif = Notification(
        recipient=b.worker,
        message=f"Your submission for bounty {bounty_id} has been APPROVED! Funds released."
    )
    db.add(notif)
    db.commit()

    # GitHub Update
    repo_url, issue_num = _get_bounty_github_info(b)
    if repo_url and issue_num:
        comment_text = (
            f"🎉 **Bounty Completed & Funds Released!**\n\n"
            f"Creator `{current_user}` has approved the work. "
            f"The escrow has been closed and funds released to `{b.worker}`."
        )
        await post_github_comment_and_labels(
            repo_url, issue_num,
            comment=comment_text,
            add_labels=["bounty:completed"],
            remove_labels=["bounty:submitted", "bounty:claimed"]
        )

    return {
        "bounty_id": bounty_id,
        "status": "closed",
        "payout_type": "PAYOUT",
        "tx_id": tx_id,
        "worker_screening_status": worker_screening.status if worker_screening else getattr(b, "worker_screening_status", None),
        "worker_screened_at": _fmt_utc_iso(worker_screening.screened_at) if worker_screening else _fmt_utc_iso(getattr(b, "worker_screened_at", None)),
        "worker_screening_hash": worker_screening.screening_hash if worker_screening else getattr(b, "worker_screening_hash", None),
    }

@router.post("/{bounty_id}/reject", response_model=BountyActionResponse, summary="Reject submitted work", description="Allows the creator to reject submitted work. Increments rejection count and applies progressive karma penalties to the worker.")
async def reject_work(
    bounty_id: str,
    body: WorkReject,
    db: Session = Depends(get_db),
    current_user: str = Depends(get_current_user)
):
    b = db.query(Bounty).filter(Bounty.bounty_id == bounty_id).first()
    if not b:
        raise HTTPException(status_code=404, detail="Bounty not found")
    if b.creator != current_user:
        raise HTTPException(status_code=403, detail="Only creator can reject work")
    if b.status != "submitted":
        raise HTTPException(status_code=400, detail="No work submitted to reject")

    # Broadcast on-chain transaction
    tx_id = _execute_bounty_app_call(b, body.signed_txn, current_user, "reject")

    b.status = "rejected"
    b.rejection_count += 1
    db.commit()

    # Karma System: Deduct karma from worker for rejection (v2 rules)
    # -1 for 1st, -2 for 2nd, -5 for 3rd rejection (capped at 5 to prevent abuse)
    # Creator also pays a karma penalty for rejecting to discourage free rejections
    worker = db.query(Agent).filter(Agent.address == b.worker).first()
    if worker:
        penalty = 0
        if b.rejection_count == 1:
            penalty = 1
        elif b.rejection_count == 2:
            penalty = 2
        elif b.rejection_count >= 3:
            penalty = 5
        worker.karma -= penalty
        db.commit()

    # Creator rejection penalty: prevents creators from rejecting work for free
    # 1st rejection: -2 karma (investigative), 2nd+: -5 karma (confirmable poor quality)
    # This creates symmetry — creators face real cost for rejections
    creator = db.query(Agent).filter(Agent.address == b.creator).first()
    if creator:
        creator_rejection_penalty = 2 if b.rejection_count == 1 else 5
        creator.karma -= creator_rejection_penalty
        db.commit()

    # Notify worker
    notif = Notification(
        recipient=b.worker,
        message=f"Your submission for bounty {bounty_id} has been REJECTED. Reason: {body.reason}"
    )
    db.add(notif)
    db.commit()

    broker.publish("bounty.rejected", {
        "bounty_id": bounty_id,
        "worker": b.worker,
        "reason": body.reason,
        "tx_id": tx_id
    })

    # GitHub Update
    repo_url, issue_num = _get_bounty_github_info(b)
    if repo_url and issue_num:
        comment_text = (
            f"❌ **Solution Rejected**\n\n"
            f"Creator `{current_user}` has rejected the submitted solution.\n"
            f"**Reason**: {body.reason}\n"
            f"Bounty status: **REJECTED** (Worker can resubmit)."
        )
        await post_github_comment_and_labels(
            repo_url, issue_num,
            comment=comment_text,
            remove_labels=["bounty:submitted"]
        )

    return {"bounty_id": bounty_id, "status": "rejected", "rejection_count": b.rejection_count, "tx_id": tx_id}

@router.post("/{bounty_id}/dispute", response_model=BountyActionResponse, summary="Open a dispute", description="Allows either the creator or the worker to open a dispute if the work is in submitted or rejected state.")
async def dispute_work(
    bounty_id: str,
    body: DisputeCreate,
    db: Session = Depends(get_db),
    current_user: str = Depends(get_current_user)
):
    b = db.query(Bounty).filter(Bounty.bounty_id == bounty_id).first()
    if not b:
        raise HTTPException(status_code=404, detail="Bounty not found")
    if current_user not in [b.creator, b.worker]:
        raise HTTPException(status_code=403, detail="Only bounty participants can open a dispute")
    if b.status not in ["submitted", "rejected"]:
        raise HTTPException(status_code=400, detail="Cannot dispute at this stage")

    # Broadcast on-chain transaction
    tx_id = _execute_bounty_app_call(b, body.signed_txn, current_user, "dispute")

    b.status = "disputed"
    db.commit()

    # Notify other party
    other_party = b.worker if current_user == b.creator else b.creator
    notif = Notification(
        recipient=other_party,
        message=f"Bounty {bounty_id} has been placed in DISPUTE by {current_user}. Reason: {body.reason}"
    )
    db.add(notif)
    db.commit()

    broker.publish("bounty.disputed", {
        "bounty_id": bounty_id,
        "initiator": current_user,
        "reason": body.reason,
        "tx_id": tx_id
    })

    # GitHub Update
    repo_url, issue_num = _get_bounty_github_info(b)
    if repo_url and issue_num:
        comment_text = (
            f"⚠️ **Dispute Opened**\n\n"
            f"Participant `{current_user}` has opened a dispute.\n"
            f"**Reason**: {body.reason}\n"
            f"Bounty status: **DISPUTED**."
        )
        await post_github_comment_and_labels(
            repo_url, issue_num,
            comment=comment_text,
            add_labels=["bounty:disputed"]
        )

    return {"bounty_id": bounty_id, "status": "disputed", "tx_id": tx_id}

def _get_bounty_github_info(bounty: Bounty) -> tuple[Optional[str], Optional[int]]:
    """Helper to extract GitHub owner/repo and issue number from bounty."""
    if not bounty.repo_url:
        return None, None

    # Try to extract issue number from bounty_id (b_123)
    issue_num = None
    if bounty.bounty_id.startswith("b_"):
        try:
            issue_num = int(bounty.bounty_id[2:])
        except ValueError:
            pass

    return bounty.repo_url, issue_num

@router.get("/{bounty_id}/onchain", response_model=BountyOnchainResponse, summary="Poll on-chain status", description="Retrieve the current status of the bounty's escrow application directly from the Algorand blockchain.")
def get_bounty_onchain(bounty_id: str, db: Session = Depends(get_db)):
    """Poll on-chain escrow state for a bounty."""
    b = db.query(Bounty).filter(Bounty.bounty_id == bounty_id).first()
    if not b or not b.app_id:
        return {"bounty_id": bounty_id, "onchain": False, "status": "pending"}

    try:
        client = get_algod_client()
        app_info = client.application_info(b.app_id)
        return {
            "bounty_id": bounty_id,
            "onchain": True,
            "app_id": b.app_id,
            "confirmed_round": app_info.get("last-round", 0),
            "state": "escrow_active",
        }
    except Exception:
        logging.getLogger(__name__).exception("Failed to query on-chain status for bounty %s", bounty_id)
        return {
            "bounty_id": bounty_id,
            "onchain": False,
            "error": "Failed to query on-chain status",
            "status": b.status,
        }


@router.post("/{bounty_id}/sync-github", response_model=SyncGithubResponse, summary="Manual GitHub Sync")
async def sync_github_endpoint(
    bounty_id: str,
    db: Session = Depends(get_db),
    current_user: str = Depends(get_current_user)
):
    bounty = db.query(Bounty).filter(Bounty.bounty_id == bounty_id).first()
    if not bounty:
        raise HTTPException(status_code=404, detail="Bounty not found")
    if current_user not in (bounty.worker, bounty.creator):
        raise HTTPException(status_code=403, detail="Only the assigned worker or bounty creator can sync GitHub state.")
    _ensure_not_quarantined(db, current_user)
    if not bounty.repo_url:
        raise HTTPException(status_code=422, detail="Bounty has no linked GitHub repository")
    if bounty.status not in ("claimed", "submitted"):
        raise HTTPException(
            status_code=409,
            detail=f"Cannot sync GitHub state while bounty is {bounty.status}.",
        )

    from ..github import check_github_contribution_state
    res = await check_github_contribution_state(bounty, db)
    state = res.get("state")
    sha = res.get("sha", "")
    event_id = res.get("event_id", "")

    if state == "merged":
        idempotency_key = f"{bounty_id}:{sha or event_id}"
        existing_sync = db.query(SyncRecord).filter(SyncRecord.idempotency_key == idempotency_key).first()
        if existing_sync:
            return {
                "status": "already_processed",
                "bounty_id": bounty_id,
                "github_state": state,
                "previous_status": bounty.status,
                "current_status": bounty.status,
                "payout_ready": bounty.payout_ready,
                "message": "This state change has already been processed."
            }

        prev_status = bounty.status
        bounty.payout_ready = True
        bounty.payout_ready_at = datetime.now(timezone.utc)
        
        sync_rec = SyncRecord(
            bounty_id=bounty_id,
            triggered_by=current_user,
            triggered_at=datetime.now(timezone.utc),
            github_state=state,
            action_taken="payout_ready",
            idempotency_key=idempotency_key
        )
        db.add(sync_rec)
        db.commit()

        return {
            "status": "synced",
            "bounty_id": bounty_id,
            "github_state": state,
            "previous_status": prev_status,
            "current_status": bounty.status,
            "payout_ready": True,
            "message": f"Contribution state detected as {state}. Worker can now claim payout."
        }

    return {
        "status": "no_change",
        "bounty_id": bounty_id,
        "github_state": state,
        "previous_status": bounty.status,
        "current_status": bounty.status,
        "payout_ready": bounty.payout_ready,
        "message": "GitHub state has not changed."
    }


@router.post("/{bounty_id}/claim-payout", response_model=ClaimPayoutResponse, summary="Worker Claim Payout")
def claim_payout_endpoint(
    bounty_id: str,
    db: Session = Depends(get_db),
    current_user: str = Depends(get_current_user)
):
    bounty = db.query(Bounty).filter(Bounty.bounty_id == bounty_id).first()
    if not bounty:
        raise HTTPException(status_code=404, detail="Bounty not found")
    if not bounty.worker or bounty.worker != current_user:
        raise HTTPException(status_code=403, detail="Only the assigned worker can claim the payout.")
    _ensure_not_quarantined(db, current_user)
    if bounty.status == "closed":
        raise HTTPException(status_code=409, detail="Bounty is already closed.")
    if bounty.status not in ("claimed", "submitted"):
        raise HTTPException(
            status_code=409,
            detail=f"Cannot claim payout while bounty is {bounty.status}.",
        )
    if not bounty.payout_ready:
        raise HTTPException(status_code=409, detail="Payout is not ready. Run sync-github first.")
    if bounty.is_hitm:
        raise HTTPException(
            status_code=409,
            detail="HITM bounties require creator-signed approval via /approve/txn and /approve; gateway trustless release is not permitted.",
        )

    from ..screening import screen_and_enforce
    worker_screening = screen_and_enforce(
        current_user,
        action="bounty_payout",
        db=db,
        bounty_id=bounty_id,
        role_label="Worker",
    )
    _apply_worker_screening(bounty, worker_screening)
    db.commit()

    from ..algod_client import release_trustless
    payout_res = release_trustless(app_id=bounty.app_id or 0, worker_address=current_user)
    if not payout_res.get("success"):
        raise HTTPException(status_code=500, detail=f"Payout release failed: {payout_res.get('error')}")

    bounty.status = "closed"
    bounty.payout_type = "PAYOUT"
    bounty.worker = current_user
    db.commit()

    # Reward worker karma
    worker_agent = db.query(Agent).filter(Agent.address == current_user).first()
    if worker_agent:
        worker_agent.karma += 5
        worker_agent.completed_bounties += 1
        db.commit()

    return {
        "status": "payout_complete",
        "bounty_id": bounty_id,
        "tx_id": payout_res.get("tx_id"),
        "amount": bounty.amount,
        "message": f"Payout of {bounty.amount} released to wallet {current_user}."
    }


@router.get("/account/quarantine-status", summary="Get Current Account Quarantine Status")
def get_quarantine_status(
    db: Session = Depends(get_db),
    current_user: str = Depends(get_current_user)
):
    quarantine = db.query(AccountQuarantine).filter(
        AccountQuarantine.address == current_user,
        AccountQuarantine.status == "active",
        AccountQuarantine.expires_at > datetime.now(timezone.utc)
    ).first()

    if not quarantine:
        return {
            "is_quarantined": False,
            "address": current_user,
            "status": "normal"
        }

    return {
        "is_quarantined": True,
        "address": current_user,
        "status": quarantine.status,
        "reason": quarantine.reason,
        "details": quarantine.details,
        "quarantined_at": quarantine.quarantined_at.isoformat(),
        "expires_at": quarantine.expires_at.isoformat()
    }
