"""Database-less, indexer-only on-chain bounty state reconstruction engine (Issue #351 Slice 1).

Reconstructs full bounty lifecycle state directly from Algorand Indexer `appl`
transactions (logs + ARC-4 ABI arguments), optionally enriched with live box
storage reads, with ZERO PostgreSQL/SQLAlchemy dependency.

Complies with:
- Constitution Rule 5.6 (Hosted Indexer Neutrality): never filters or penalizes
  deployments based on custom fee percentages (including 0%) or custom treasury
  addresses.
- Constitution Rule 5.11: enables database-less reconstruction of on-chain escrow state.
- Constitution Rule 7.1: parses all deterministic state-transition logs emitted by
  ``escrow.py``.
"""

from __future__ import annotations

import base64
import struct
from dataclasses import asdict, dataclass, field
from typing import Any, Optional

from algosdk import abi
from algosdk.encoding import encode_address

from .algod_client import get_algod_client, get_indexer_client

# Numeric state enum mirroring escrow.py lines 21-28
STATE_CODE_TO_STATUS: dict[int, str] = {
    0: "open",
    1: "claimed",
    2: "submitted",
    3: "rejected",
    4: "disputed",
    5: "closed",
    6: "disputed_timeout",
    7: "claim_expired",
}

ZERO_ADDR_BYTES = b"\x00" * 32
ZERO_ADDRESS = encode_address(ZERO_ADDR_BYTES)

# Deterministic ARC-4 4-byte method selectors derived from escrow.py @arc4.abimethod signatures
METHOD_SIGNATURES: dict[str, str] = {
    "create_bounty": "create_bounty(byte[],uint64,uint64,uint64,uint64,address,address,address,uint64)void",
    "claim_bounty": "claim_bounty()void",
    "submit_work": "submit_work(byte[],byte[])void",
    "approve_work": "approve_work()void",
    "reject_work": "reject_work(byte[])void",
    "submit_dispute": "submit_dispute(byte[])void",
    "escalate_to_dispute": "escalate_to_dispute()void",
    "vote_dispute": "vote_dispute(uint64)void",
    "resolve_dispute": "resolve_dispute(byte[],byte[])void",
    "auto_resolve_creator_win": "auto_resolve_creator_win()void",
    "timeout_dispute": "timeout_dispute()void",
    "auto_release": "auto_release()void",
    "claim_abandoned": "claim_abandoned()void",
    "expire_claim": "expire_claim()void",
    "github_verify": "github_verify(byte[],byte[],byte[])void",
    "set_github_status": "set_github_status(byte[])void",
    "get_bounty_info": "get_bounty_info()void",
    "register_evaluator": "register_evaluator(address)void",
    "deregister_evaluator": "deregister_evaluator(address)void",
    "delete_bounty": "delete_bounty()void",
}

SELECTOR_TO_METHOD: dict[bytes, str] = {
    abi.Method.from_signature(sig).get_selector(): name
    for name, sig in METHOD_SIGNATURES.items()
}


@dataclass
class ReconstructedEvent:
    """Normalized chronological event decoded from an Indexer transaction."""

    tx_id: str
    round: int
    round_time: Optional[int]
    event: str
    sender: Optional[str] = None
    details: dict[str, Any] = field(default_factory=dict)


@dataclass
class ReconstructedBounty:
    """Full on-chain bounty state reconstructed purely from Indexer data."""

    app_id: int
    bounty_id: Optional[str] = None
    status: str = "unknown"
    payout_type: Optional[str] = None
    creator: Optional[str] = None
    worker: Optional[str] = None
    amount: Optional[int] = None
    asset_id: int = 0
    is_hitm: bool = False
    hitm_review_days: int = 0
    rejection_count: int = 0
    mediator: Optional[str] = None
    treasury_address: Optional[str] = None
    gateway_address: Optional[str] = None
    authorized_app_id: int = 0
    platform_fee: Optional[int] = None
    proof_url: Optional[str] = None
    proof_data: Optional[str] = None
    dispute_reason: Optional[str] = None
    dispute_initiator: Optional[str] = None
    evaluators: list[str] = field(default_factory=list)
    evaluator_votes: dict[str, int] = field(default_factory=dict)
    github_status: Optional[str] = None
    github_pr_url: Optional[str] = None
    github_test_hash: Optional[str] = None
    created_round: Optional[int] = None
    last_round: Optional[int] = None
    deleted: bool = False
    events: list[ReconstructedEvent] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        """Serialize the reconstructed state and event log to plain JSON-safe types."""
        return asdict(self)


def _b64_decode(val: Any) -> bytes:
    """Decode a base64-encoded string or pass through raw bytes."""
    if val is None:
        return b""
    if isinstance(val, (bytes, bytearray)):
        return bytes(val)
    if isinstance(val, str):
        return base64.b64decode(val)
    raise TypeError(f"Expected base64 string or bytes, got {type(val).__name__}")


def _safe_utf8(raw: bytes) -> str:
    """Decode bytes as UTF-8, falling back to lowercase hex if binary."""
    try:
        return raw.decode("utf-8")
    except UnicodeDecodeError:
        return raw.hex()


def decode_abi_bytes(raw: bytes) -> bytes:
    """Decode an ARC-4 dynamic ``byte[]`` argument (2-byte big-endian length prefix)."""
    if len(raw) < 2:
        return raw
    length = struct.unpack(">H", raw[:2])[0]
    if len(raw) >= 2 + length:
        return raw[2 : 2 + length]
    return raw[2:]


def decode_abi_uint64(raw: bytes) -> int:
    """Decode an ARC-4 ``uint64`` argument (8-byte big-endian unsigned int)."""
    if len(raw) != 8:
        raise ValueError(f"Expected 8 bytes for uint64, got {len(raw)}")
    return struct.unpack(">Q", raw)[0]


def decode_abi_address(raw: bytes) -> Optional[str]:
    """Decode an ARC-4 32-byte ``address`` argument; return None for the zero address."""
    if len(raw) != 32:
        raise ValueError(f"Expected 32 bytes for address, got {len(raw)}")
    if raw == ZERO_ADDR_BYTES:
        return None
    return encode_address(raw)


def _decode_raw_address(raw: bytes) -> Optional[str]:
    """Decode raw 32-byte address emitted in logs or box storage."""
    if len(raw) != 32 or raw == ZERO_ADDR_BYTES:
        return None
    return encode_address(raw)


def fetch_all_app_transactions(
    indexer_client: Any,
    app_id: int,
    min_round: int = 0,
    max_round: Optional[int] = None,
) -> list[dict[str, Any]]:
    """Paginate through all ``appl`` transactions for ``app_id`` in chronological order."""
    all_txns: list[dict[str, Any]] = []
    next_token: Optional[str] = None

    while True:
        kwargs: dict[str, Any] = {
            "application_id": app_id,
            "txn_type": "appl",
        }
        if min_round > 0:
            kwargs["min_round"] = min_round
        if max_round is not None:
            kwargs["max_round"] = max_round
        if next_token:
            kwargs["next_page"] = next_token

        response = indexer_client.search_transactions(**kwargs)
        txns = response.get("transactions") or []
        all_txns.extend(txns)

        next_token = response.get("next-token")
        if not next_token or not txns:
            break

    all_txns.sort(
        key=lambda tx: (
            int(tx.get("confirmed-round") or 0),
            int(tx.get("intra-round-offset") or 0),
            str(tx.get("id") or ""),
        )
    )
    return all_txns


def _record_event(
    bounty: ReconstructedBounty,
    *,
    tx_id: str,
    confirmed_round: int,
    round_time: Optional[int],
    event: str,
    sender: Optional[str],
    details: Optional[dict[str, Any]] = None,
) -> None:
    bounty.events.append(
        ReconstructedEvent(
            tx_id=tx_id,
            round=confirmed_round,
            round_time=round_time,
            event=event,
            sender=sender,
            details=details or {},
        )
    )


def _apply_create_bounty_args(
    bounty: ReconstructedBounty,
    decoded_args: list[bytes],
    sender: Optional[str],
) -> None:
    """Populate bounty metadata from ``create_bounty`` ARC-4 application args."""
    if sender:
        bounty.creator = sender
    # decoded_args[0] is the 4-byte ARC-4 method selector
    if len(decoded_args) >= 10:
        bounty.bounty_id = _safe_utf8(decode_abi_bytes(decoded_args[1]))
        bounty.amount = decode_abi_uint64(decoded_args[2])
        bounty.is_hitm = decode_abi_uint64(decoded_args[3]) == 1
        bounty.asset_id = decode_abi_uint64(decoded_args[4])
        bounty.hitm_review_days = decode_abi_uint64(decoded_args[5])
        bounty.mediator = decode_abi_address(decoded_args[6])
        bounty.treasury_address = decode_abi_address(decoded_args[7])
        bounty.gateway_address = decode_abi_address(decoded_args[8])
        bounty.authorized_app_id = decode_abi_uint64(decoded_args[9])
        if bounty.authorized_app_id == 0:
            bounty.is_hitm = True


def _apply_transaction(bounty: ReconstructedBounty, tx: dict[str, Any]) -> None:
    """Apply a single chronologically ordered ``appl`` transaction to ``bounty``."""
    tx_id = str(tx.get("id") or "")
    confirmed_round = int(tx.get("confirmed-round") or 0)
    round_time = tx.get("round-time")
    sender = tx.get("sender")

    if confirmed_round > 0:
        if bounty.created_round is None:
            bounty.created_round = confirmed_round
        bounty.last_round = confirmed_round

    app_tx = tx.get("application-transaction") or {}
    on_completion = str(app_tx.get("on-completion") or "noop").lower()
    raw_args = app_tx.get("application-args") or []
    decoded_args = [_b64_decode(a) for a in raw_args]
    method_name = SELECTOR_TO_METHOD.get(decoded_args[0]) if decoded_args else None

    raw_logs = tx.get("logs") or []
    decoded_logs = [_b64_decode(entry) for entry in raw_logs]

    if method_name == "create_bounty":
        _apply_create_bounty_args(bounty, decoded_args, sender)

    # Apply deterministic log events (Constitution Rule 7.1)
    idx = 0
    matched_lifecycle_log = False
    while idx < len(decoded_logs):
        tag_bytes = decoded_logs[idx]
        tag = _safe_utf8(tag_bytes)

        if tag == "bounty_created":
            matched_lifecycle_log = True
            bounty.status = "open"
            if bounty.creator is None and sender:
                bounty.creator = sender
            if idx + 1 < len(decoded_logs) and not bounty.bounty_id:
                bounty.bounty_id = _safe_utf8(decoded_logs[idx + 1])
            _record_event(
                bounty,
                tx_id=tx_id,
                confirmed_round=confirmed_round,
                round_time=round_time,
                event=tag,
                sender=sender,
                details={
                    "bounty_id": bounty.bounty_id,
                    "amount": bounty.amount,
                    "asset_id": bounty.asset_id,
                    "treasury_address": bounty.treasury_address,
                },
            )
            idx += 2
            continue

        if tag == "bounty_claimed":
            matched_lifecycle_log = True
            bounty.status = "claimed"
            if sender:
                bounty.worker = sender
            _record_event(
                bounty,
                tx_id=tx_id,
                confirmed_round=confirmed_round,
                round_time=round_time,
                event=tag,
                sender=sender,
                details={"worker": bounty.worker},
            )
            idx += 1
            continue

        if tag in ("work_submitted", "work_revise_submitted"):
            matched_lifecycle_log = True
            if tag == "work_revise_submitted":
                bounty.rejection_count += 1
            bounty.status = "submitted"
            if sender and bounty.worker is None:
                bounty.worker = sender
            if method_name == "submit_work" and len(decoded_args) >= 3:
                bounty.proof_url = _safe_utf8(decode_abi_bytes(decoded_args[1]))
                bounty.proof_data = _safe_utf8(decode_abi_bytes(decoded_args[2]))
            _record_event(
                bounty,
                tx_id=tx_id,
                confirmed_round=confirmed_round,
                round_time=round_time,
                event=tag,
                sender=sender,
                details={
                    "proof_url": bounty.proof_url,
                    "rejection_count": bounty.rejection_count,
                },
            )
            idx += 1
            continue

        if tag == "work_approved":
            matched_lifecycle_log = True
            bounty.status = "closed"
            bounty.payout_type = "PAYOUT"
            _record_event(
                bounty,
                tx_id=tx_id,
                confirmed_round=confirmed_round,
                round_time=round_time,
                event=tag,
                sender=sender,
                details={"payout_type": "PAYOUT"},
            )
            idx += 1
            continue

        if tag == "work_rejected":
            matched_lifecycle_log = True
            bounty.status = "rejected"
            bounty.rejection_count += 1
            reason_val: Optional[str] = None
            if idx + 1 < len(decoded_logs):
                reason_val = _safe_utf8(decoded_logs[idx + 1])
            elif method_name == "reject_work" and len(decoded_args) >= 2:
                reason_val = _safe_utf8(decode_abi_bytes(decoded_args[1]))
            _record_event(
                bounty,
                tx_id=tx_id,
                confirmed_round=confirmed_round,
                round_time=round_time,
                event=tag,
                sender=sender,
                details={"reason": reason_val, "rejection_count": bounty.rejection_count},
            )
            idx += 2
            continue

        if tag == "dispute_submitted":
            matched_lifecycle_log = True
            bounty.status = "disputed"
            if sender:
                bounty.dispute_initiator = sender
            if method_name == "submit_dispute" and len(decoded_args) >= 2:
                bounty.dispute_reason = _safe_utf8(decode_abi_bytes(decoded_args[1]))
            elif method_name == "escalate_to_dispute":
                bounty.dispute_reason = "max_rejections_escalation"
            evaluators: list[str] = []
            for offset in (1, 2, 3):
                if idx + offset < len(decoded_logs):
                    addr = _decode_raw_address(decoded_logs[idx + offset])
                    if addr:
                        evaluators.append(addr)
            if evaluators:
                bounty.evaluators = evaluators
                bounty.evaluator_votes = {}
            _record_event(
                bounty,
                tx_id=tx_id,
                confirmed_round=confirmed_round,
                round_time=round_time,
                event=tag,
                sender=sender,
                details={
                    "dispute_reason": bounty.dispute_reason,
                    "evaluators": evaluators,
                },
            )
            idx += 4
            continue

        if tag == "dispute_escalated":
            matched_lifecycle_log = True
            bounty.status = "disputed"
            bounty.dispute_reason = "max_rejections_escalation"
            if sender:
                bounty.dispute_initiator = sender
            _record_event(
                bounty,
                tx_id=tx_id,
                confirmed_round=confirmed_round,
                round_time=round_time,
                event=tag,
                sender=sender,
            )
            idx += 1
            continue

        if tag == "evaluator_voted":
            matched_lifecycle_log = True
            voter: Optional[str] = sender
            vote_opt: Optional[int] = None
            if idx + 1 < len(decoded_logs):
                decoded_voter = _decode_raw_address(decoded_logs[idx + 1])
                if decoded_voter:
                    voter = decoded_voter
            if idx + 2 < len(decoded_logs) and len(decoded_logs[idx + 2]) == 8:
                vote_opt = decode_abi_uint64(decoded_logs[idx + 2])
            if voter and vote_opt is not None:
                bounty.evaluator_votes[voter] = vote_opt
            _record_event(
                bounty,
                tx_id=tx_id,
                confirmed_round=confirmed_round,
                round_time=round_time,
                event=tag,
                sender=sender,
                details={"voter": voter, "vote_option": vote_opt},
            )
            idx += 3
            continue

        if tag in ("dispute_resolved_agent_win", "dispute_resolved_creator_win", "dispute_resolved_split"):
            matched_lifecycle_log = True
            bounty.status = "closed"
            if tag == "dispute_resolved_agent_win":
                bounty.payout_type = "PAYOUT"
            elif tag == "dispute_resolved_creator_win":
                bounty.payout_type = "REFUND"
            else:
                bounty.payout_type = "SPLIT"
            _record_event(
                bounty,
                tx_id=tx_id,
                confirmed_round=confirmed_round,
                round_time=round_time,
                event=tag,
                sender=sender,
                details={"payout_type": bounty.payout_type},
            )
            idx += 1
            continue

        if tag == "dispute_auto_resolved_creator_win":
            matched_lifecycle_log = True
            bounty.status = "closed"
            bounty.payout_type = "REFUND"
            _record_event(
                bounty,
                tx_id=tx_id,
                confirmed_round=confirmed_round,
                round_time=round_time,
                event=tag,
                sender=sender,
                details={"payout_type": "REFUND"},
            )
            idx += 1
            continue

        if tag == "dispute_timeout_split":
            matched_lifecycle_log = True
            bounty.status = "closed"
            bounty.payout_type = "SPLIT"
            _record_event(
                bounty,
                tx_id=tx_id,
                confirmed_round=confirmed_round,
                round_time=round_time,
                event=tag,
                sender=sender,
                details={"payout_type": "SPLIT"},
            )
            idx += 1
            continue

        if tag == "auto_released_hitm":
            matched_lifecycle_log = True
            bounty.status = "closed"
            bounty.payout_type = "PAYOUT"
            _record_event(
                bounty,
                tx_id=tx_id,
                confirmed_round=confirmed_round,
                round_time=round_time,
                event=tag,
                sender=sender,
                details={"payout_type": "PAYOUT"},
            )
            idx += 1
            continue

        if tag == "abandoned_refunded_creator":
            matched_lifecycle_log = True
            bounty.status = "closed"
            bounty.payout_type = "REFUND"
            _record_event(
                bounty,
                tx_id=tx_id,
                confirmed_round=confirmed_round,
                round_time=round_time,
                event=tag,
                sender=sender,
                details={"payout_type": "REFUND"},
            )
            idx += 1
            continue

        if tag == "claim_expired":
            matched_lifecycle_log = True
            expired_worker: Optional[str] = None
            if idx + 2 < len(decoded_logs):
                expired_worker = _decode_raw_address(decoded_logs[idx + 2])
            bounty.status = "claim_expired"
            _record_event(
                bounty,
                tx_id=tx_id,
                confirmed_round=confirmed_round,
                round_time=round_time,
                event=tag,
                sender=sender,
                details={"expired_worker": expired_worker},
            )
            idx += 4
            continue

        if tag == "bounty_reopened":
            matched_lifecycle_log = True
            bounty.status = "open"
            bounty.worker = None
            bounty.rejection_count = 0
            _record_event(
                bounty,
                tx_id=tx_id,
                confirmed_round=confirmed_round,
                round_time=round_time,
                event=tag,
                sender=sender,
            )
            idx += 1
            continue

        if tag == "github_verified":
            matched_lifecycle_log = True
            bounty.github_status = (
                _safe_utf8(decoded_logs[idx + 2]) if idx + 2 < len(decoded_logs) else "pending"
            )
            if method_name == "github_verify" and len(decoded_args) >= 3:
                bounty.github_pr_url = _safe_utf8(decode_abi_bytes(decoded_args[1]))
                bounty.github_test_hash = _safe_utf8(decode_abi_bytes(decoded_args[2]))
            _record_event(
                bounty,
                tx_id=tx_id,
                confirmed_round=confirmed_round,
                round_time=round_time,
                event=tag,
                sender=sender,
                details={
                    "github_status": bounty.github_status,
                    "github_pr_url": bounty.github_pr_url,
                },
            )
            idx += 3
            continue

        if tag == "github_status_updated":
            matched_lifecycle_log = True
            if idx + 1 < len(decoded_logs):
                bounty.github_status = _safe_utf8(decoded_logs[idx + 1])
            elif method_name == "set_github_status" and len(decoded_args) >= 2:
                bounty.github_status = _safe_utf8(decode_abi_bytes(decoded_args[1]))
            _record_event(
                bounty,
                tx_id=tx_id,
                confirmed_round=confirmed_round,
                round_time=round_time,
                event=tag,
                sender=sender,
                details={"github_status": bounty.github_status},
            )
            idx += 2
            continue

        idx += 1

    # Fallback when logs are absent (e.g., delete_bounty currently emits no logs in escrow.py)
    if on_completion == "delete" or method_name == "delete_bounty":
        bounty.deleted = True
        if bounty.status == "unknown":
            bounty.status = "closed"
        _record_event(
            bounty,
            tx_id=tx_id,
            confirmed_round=confirmed_round,
            round_time=round_time,
            event="bounty_deleted",
            sender=sender,
        )
    elif not matched_lifecycle_log and method_name == "claim_bounty":
        bounty.status = "claimed"
        bounty.worker = sender
        _record_event(
            bounty,
            tx_id=tx_id,
            confirmed_round=confirmed_round,
            round_time=round_time,
            event="bounty_claimed",
            sender=sender,
            details={"worker": sender, "inferred_from_arg": True},
        )
    elif not matched_lifecycle_log and method_name == "approve_work":
        bounty.status = "closed"
        bounty.payout_type = "PAYOUT"
        _record_event(
            bounty,
            tx_id=tx_id,
            confirmed_round=confirmed_round,
            round_time=round_time,
            event="work_approved",
            sender=sender,
            details={"payout_type": "PAYOUT", "inferred_from_arg": True},
        )


def _enrich_from_live_boxes(bounty: ReconstructedBounty, live_boxes: dict[str, bytes]) -> None:
    """Enrich reconstructed state with live application box values (e.g. ``platform_fee``)."""
    if "platform_fee" in live_boxes and len(live_boxes["platform_fee"]) == 8:
        bounty.platform_fee = struct.unpack(">Q", live_boxes["platform_fee"])[0]
    if "escrow_amount" in live_boxes and len(live_boxes["escrow_amount"]) == 8 and bounty.amount is None:
        bounty.amount = struct.unpack(">Q", live_boxes["escrow_amount"])[0]
    if "treasury_address" in live_boxes and bounty.treasury_address is None:
        bounty.treasury_address = _decode_raw_address(live_boxes["treasury_address"])
    if "gateway_address" in live_boxes and bounty.gateway_address is None:
        bounty.gateway_address = _decode_raw_address(live_boxes["gateway_address"])
    if "state" in live_boxes and len(live_boxes["state"]) == 8 and bounty.status == "unknown":
        state_code = struct.unpack(">Q", live_boxes["state"])[0]
        bounty.status = STATE_CODE_TO_STATUS.get(state_code, bounty.status)
    if "payout_type" in live_boxes and bounty.payout_type is None:
        bounty.payout_type = _safe_utf8(live_boxes["payout_type"])


def reconstruct_bounty_from_transactions(
    app_id: int,
    transactions: list[dict[str, Any]],
    live_boxes: Optional[dict[str, bytes]] = None,
) -> ReconstructedBounty:
    """Reconstruct a ``ReconstructedBounty`` deterministically from Indexer transactions."""
    bounty = ReconstructedBounty(app_id=app_id)
    ordered = sorted(
        transactions,
        key=lambda tx: (
            int(tx.get("confirmed-round") or 0),
            int(tx.get("intra-round-offset") or 0),
            str(tx.get("id") or ""),
        ),
    )
    for tx in ordered:
        _apply_transaction(bounty, tx)
    if live_boxes:
        _enrich_from_live_boxes(bounty, live_boxes)
    return bounty


def _fetch_live_boxes_map(algod_client: Any, app_id: int) -> dict[str, bytes]:
    """Read known box keys for ``app_id`` from algod without failing if deleted."""
    box_map: dict[str, bytes] = {}
    keys = (
        "platform_fee",
        "escrow_amount",
        "treasury_address",
        "gateway_address",
        "state",
        "payout_type",
    )
    for key in keys:
        try:
            resp = algod_client.application_box_by_name(app_id, key.encode("utf-8"))
            raw_val = resp.get("value")
            if raw_val:
                box_map[key] = base64.b64decode(raw_val)
        except Exception:
            continue
    return box_map


def reconstruct_bounty_state(
    app_id: int,
    indexer_client: Any = None,
    algod_client: Any = None,
    min_round: int = 0,
    max_round: Optional[int] = None,
    include_live_boxes: bool = False,
) -> ReconstructedBounty:
    """Fetch on-chain transactions via Indexer and reconstruct full state for ``app_id``."""
    client = indexer_client or get_indexer_client()
    txns = fetch_all_app_transactions(client, app_id, min_round=min_round, max_round=max_round)
    live_boxes: Optional[dict[str, bytes]] = None
    if include_live_boxes:
        a_client = algod_client or get_algod_client()
        live_boxes = _fetch_live_boxes_map(a_client, app_id)
    return reconstruct_bounty_from_transactions(app_id, txns, live_boxes=live_boxes)


def discover_escrow_app_ids(
    indexer_client: Any,
    *,
    limit: int = 100,
    include_deleted: bool = True,
) -> list[int]:
    """Discover all application IDs from Indexer neutrally (Constitution Rule 5.6).

    Does NOT filter by treasury address, fee rate, or 0% fee overrides.
    """
    app_ids: list[int] = []
    seen: set[int] = set()
    next_token: Optional[str] = None

    while True:
        kwargs: dict[str, Any] = {"limit": limit}
        if include_deleted:
            kwargs["include_all"] = True
        if next_token:
            kwargs["next_page"] = next_token

        try:
            resp = indexer_client.search_applications(**kwargs)
        except TypeError:
            kwargs.pop("include_all", None)
            resp = indexer_client.search_applications(**kwargs)

        apps = resp.get("applications") or resp.get("apps") or []
        for app in apps:
            aid = app.get("id")
            if isinstance(aid, int) and aid > 0 and aid not in seen:
                seen.add(aid)
                app_ids.append(aid)

        next_token = resp.get("next-token")
        if not next_token or not apps:
            break

    return app_ids


def reconstruct_all_bounties(
    indexer_client: Any = None,
    algod_client: Any = None,
    app_ids: Optional[list[int]] = None,
    min_round: int = 0,
    max_round: Optional[int] = None,
    include_live_boxes: bool = False,
) -> list[ReconstructedBounty]:
    """Reconstruct state across all discovered (or explicitly specified) escrow apps."""
    client = indexer_client or get_indexer_client()
    target_ids = list(app_ids) if app_ids is not None else discover_escrow_app_ids(client)
    results: list[ReconstructedBounty] = []
    for aid in target_ids:
        bounty = reconstruct_bounty_state(
            aid,
            indexer_client=client,
            algod_client=algod_client,
            min_round=min_round,
            max_round=max_round,
            include_live_boxes=include_live_boxes,
        )
        # Only return apps that actually look like AlgoBounty escrows (had bounty events/id)
        if app_ids is not None or bounty.bounty_id is not None or bounty.events:
            results.append(bounty)
    return results
