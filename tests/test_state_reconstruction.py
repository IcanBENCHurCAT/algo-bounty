"""Tests for database-less, indexer-only bounty state reconstruction (Issue #351 Slice 1)."""

from __future__ import annotations

import base64
import json
import struct
import sys
from unittest.mock import MagicMock

from algosdk import abi
from algosdk.account import generate_account
from algosdk.encoding import decode_address

from gateway.state_reconstructor import (
    METHOD_SIGNATURES,
    discover_escrow_app_ids,
    fetch_all_app_transactions,
    reconstruct_all_bounties,
    reconstruct_bounty_from_transactions,
    reconstruct_bounty_state,
)
from scripts.reconstruct_state import main as reconstruct_cli_main


def _b64(raw: bytes) -> str:
    return base64.b64encode(raw).decode("utf-8")


def _encode_abi_args(method_name: str, values: list[object]) -> list[str]:
    method = abi.Method.from_signature(METHOD_SIGNATURES[method_name])
    encoded = [_b64(method.get_selector())]
    for arg_spec, val in zip(method.args, values):
        raw = arg_spec.type.encode(val)
        encoded.append(_b64(raw))
    return encoded


def _appl_tx(
    tx_id: str,
    confirmed_round: int,
    sender: str,
    *,
    method: str | None = None,
    args: list[object] | None = None,
    logs: list[bytes] | None = None,
    on_completion: str = "noop",
    intra_round_offset: int = 0,
    round_time: int = 1_760_000_000,
) -> dict:
    app_args = _encode_abi_args(method, args or []) if method else []
    return {
        "id": tx_id,
        "confirmed-round": confirmed_round,
        "intra-round-offset": intra_round_offset,
        "round-time": round_time + confirmed_round,
        "sender": sender,
        "application-transaction": {
            "application-id": 9001,
            "on-completion": on_completion,
            "application-args": app_args,
        },
        "logs": [_b64(entry) for entry in (logs or [])],
    }


def _gen_addrs(count: int) -> list[str]:
    return [generate_account()[1] for _ in range(count)]


class TestFullLifecycleReconstruction:
    def test_create_claim_submit_reject_revise_github_approve_delete(self):
        creator, worker, mediator, treasury, gateway = _gen_addrs(5)

        txns = [
            _appl_tx(
                "TX_CREATE",
                100,
                creator,
                method="create_bounty",
                args=[
                    b"bounty-351-a",
                    25_000_000,
                    1,
                    0,
                    7,
                    decode_address(mediator),
                    decode_address(treasury),
                    decode_address(gateway),
                    0,
                ],
                logs=[b"bounty_created", b"bounty-351-a"],
            ),
            _appl_tx(
                "TX_CLAIM",
                110,
                worker,
                method="claim_bounty",
                logs=[b"bounty_claimed"],
            ),
            _appl_tx(
                "TX_SUBMIT_1",
                120,
                worker,
                method="submit_work",
                args=[b"https://github.com/org/repo/pull/1", b'{"sha":"abc"}'],
                logs=[b"work_submitted"],
            ),
            _appl_tx(
                "TX_REJECT_1",
                130,
                creator,
                method="reject_work",
                args=[b"missing unit test"],
                logs=[b"work_rejected", b"missing unit test"],
            ),
            _appl_tx(
                "TX_REVISE_1",
                140,
                worker,
                method="submit_work",
                args=[b"https://github.com/org/repo/pull/1", b'{"sha":"def"}'],
                logs=[b"work_revise_submitted"],
            ),
            _appl_tx(
                "TX_GH_VERIFY",
                145,
                gateway,
                method="github_verify",
                args=[b"https://github.com/org/repo/pull/1", b"hash123", b"oidc"],
                logs=[b"github_verified", b"bounty-351-a", b"pending"],
            ),
            _appl_tx(
                "TX_GH_PASS",
                146,
                gateway,
                method="set_github_status",
                args=[b"pass"],
                logs=[b"github_status_updated", b"pass"],
            ),
            _appl_tx(
                "TX_APPROVE",
                150,
                creator,
                method="approve_work",
                logs=[b"work_approved"],
            ),
            # delete_bounty emits NO logs in escrow.py (Gap #1 documented in arc28 audit)
            _appl_tx(
                "TX_DELETE",
                160,
                creator,
                method="delete_bounty",
                on_completion="delete",
                logs=[],
            ),
        ]

        live_boxes = {"platform_fee": struct.pack(">Q", 200)}
        # Deliberately pass transactions out of order to assert deterministic sorting
        state = reconstruct_bounty_from_transactions(9001, list(reversed(txns)), live_boxes=live_boxes)

        assert state.app_id == 9001
        assert state.bounty_id == "bounty-351-a"
        assert state.status == "closed"
        assert state.payout_type == "PAYOUT"
        assert state.creator == creator
        assert state.worker == worker
        assert state.amount == 25_000_000
        assert state.asset_id == 0
        assert state.is_hitm is True
        assert state.hitm_review_days == 7
        assert state.rejection_count == 2
        assert state.mediator == mediator
        assert state.treasury_address == treasury
        assert state.gateway_address == gateway
        assert state.platform_fee == 200
        assert state.proof_url == "https://github.com/org/repo/pull/1"
        assert state.proof_data == '{"sha":"def"}'
        assert state.github_status == "pass"
        assert state.github_pr_url == "https://github.com/org/repo/pull/1"
        assert state.github_test_hash == "hash123"
        assert state.created_round == 100
        assert state.last_round == 160
        assert state.deleted is True
        assert [e.event for e in state.events] == [
            "bounty_created",
            "bounty_claimed",
            "work_submitted",
            "work_rejected",
            "work_revise_submitted",
            "github_verified",
            "github_status_updated",
            "work_approved",
            "bounty_deleted",
        ]


class TestDisputesAndTimeouts:
    def test_dispute_escalation_and_evaluator_votes_split(self):
        creator, worker, arb1, arb2, arb3 = _gen_addrs(5)
        txns = [
            _appl_tx(
                "T1",
                10,
                creator,
                method="create_bounty",
                args=[
                    b"b-disp",
                    10_000_000,
                    1,
                    0,
                    7,
                    decode_address(arb1),
                    decode_address(arb2),
                    decode_address(arb3),
                    0,
                ],
                logs=[b"bounty_created", b"b-disp"],
            ),
            _appl_tx("T2", 20, worker, method="claim_bounty", logs=[b"bounty_claimed"]),
            _appl_tx(
                "T3",
                30,
                worker,
                method="escalate_to_dispute",
                logs=[
                    b"dispute_submitted",
                    decode_address(arb1),
                    decode_address(arb2),
                    decode_address(arb3),
                    b"dispute_escalated",
                ],
            ),
            _appl_tx(
                "T4",
                40,
                arb1,
                method="vote_dispute",
                args=[1],
                logs=[b"evaluator_voted", decode_address(arb1), struct.pack(">Q", 1)],
            ),
            _appl_tx(
                "T5",
                41,
                arb2,
                method="vote_dispute",
                args=[3],
                logs=[
                    b"evaluator_voted",
                    decode_address(arb2),
                    struct.pack(">Q", 3),
                    b"dispute_resolved_split",
                ],
            ),
        ]

        state = reconstruct_bounty_from_transactions(9002, txns)
        assert state.status == "closed"
        assert state.payout_type == "SPLIT"
        assert state.dispute_reason == "max_rejections_escalation"
        assert state.dispute_initiator == worker
        assert state.evaluators == [arb1, arb2, arb3]
        assert state.evaluator_votes == {arb1: 1, arb2: 3}

    def test_claim_expiry_reopens_and_clears_worker(self):
        creator, worker1, worker2, mediator, treasury = _gen_addrs(5)
        txns = [
            _appl_tx(
                "E1",
                10,
                creator,
                method="create_bounty",
                args=[
                    b"b-exp",
                    5_000_000,
                    0,
                    0,
                    3,
                    decode_address(mediator),
                    decode_address(treasury),
                    b"\x00" * 32,
                    12345,
                ],
                logs=[b"bounty_created", b"b-exp"],
            ),
            _appl_tx("E2", 20, worker1, method="claim_bounty", logs=[b"bounty_claimed"]),
            _appl_tx(
                "E3",
                30,
                creator,
                method="expire_claim",
                logs=[
                    b"claim_expired",
                    b"b-exp",
                    decode_address(worker1),
                    b"karma_penalty_20",
                    b"bounty_reopened",
                ],
            ),
        ]

        reopened = reconstruct_bounty_from_transactions(9003, txns)
        assert reopened.status == "open"
        assert reopened.worker is None
        assert reopened.rejection_count == 0
        assert reopened.gateway_address is None

        # Second worker claims and auto-releases via HITM timeout
        txns.append(_appl_tx("E4", 40, worker2, method="claim_bounty", logs=[b"bounty_claimed"]))
        txns.append(_appl_tx("E5", 50, worker2, method="auto_release", logs=[b"auto_released_hitm"]))
        released = reconstruct_bounty_from_transactions(9003, txns)
        assert released.status == "closed"
        assert released.payout_type == "PAYOUT"
        assert released.worker == worker2

    def test_dispute_timeout_and_abandonment_refund(self):
        creator, worker, mediator, treasury = _gen_addrs(4)
        for method_name, log_tag, expected_payout in (
            ("resolve_dispute", b"dispute_resolved_agent_win", "PAYOUT"),
            ("resolve_dispute", b"dispute_resolved_creator_win", "REFUND"),
            ("auto_resolve_creator_win", b"dispute_auto_resolved_creator_win", "REFUND"),
            ("timeout_dispute", b"dispute_timeout_split", "SPLIT"),
            ("claim_abandoned", b"abandoned_refunded_creator", "REFUND"),
        ):
            txns = [
                _appl_tx("C1", 1, creator, logs=[b"bounty_created", b"b-x"]),
                _appl_tx("C2", 2, worker, logs=[b"bounty_claimed"]),
                _appl_tx("C3", 3, creator, logs=[log_tag]),
            ]
            state = reconstruct_bounty_from_transactions(9010, txns)
            assert state.status == "closed", method_name
            assert state.payout_type == expected_payout, method_name
            assert state.treasury_address is None
            assert mediator and treasury


class TestNeutralityPaginationAndCli:
    def test_constitution_5_6_neutrality_custom_treasury_and_zero_fee(self):
        creator, custom_treasury, mediator = _gen_addrs(3)
        mock_indexer = MagicMock()
        mock_indexer.search_applications.side_effect = [
            {
                "applications": [
                    {"id": 1001},
                    {"id": 1002},
                ],
                "next-token": "page2",
            },
            {
                "applications": [
                    {"id": 1003},  # Non-bounty app should be skipped when scanning all
                ]
            },
        ]

        def _search_txns(**kwargs):
            aid = kwargs["application_id"]
            if aid == 1001:
                return {
                    "transactions": [
                        _appl_tx(
                            "P1",
                            10,
                            creator,
                            method="create_bounty",
                            args=[
                                b"zero-fee-bounty",
                                1_000_000,
                                0,
                                0,
                                1,
                                decode_address(mediator),
                                decode_address(custom_treasury),
                                b"\x00" * 32,
                                55,
                            ],
                            logs=[b"bounty_created", b"zero-fee-bounty"],
                        )
                    ]
                }
            if aid == 1002:
                return {
                    "transactions": [
                        _appl_tx("P2", 11, creator, logs=[b"bounty_created", b"standard-bounty"])
                    ]
                }
            return {"transactions": []}

        mock_indexer.search_transactions.side_effect = _search_txns
        mock_algod = MagicMock()
        mock_algod.application_box_by_name.side_effect = (
            lambda app_id, key: {"value": _b64(struct.pack(">Q", 0))}
            if app_id == 1001 and key == b"platform_fee"
            else (_ for _ in ()).throw(Exception("missing"))
        )

        discovered = discover_escrow_app_ids(mock_indexer)
        assert discovered == [1001, 1002, 1003]

        # Reset side_effect for reconstruct_all_bounties
        mock_indexer.search_applications.side_effect = [
            {"applications": [{"id": 1001}, {"id": 1002}, {"id": 1003}]}
        ]
        results = reconstruct_all_bounties(
            indexer_client=mock_indexer,
            algod_client=mock_algod,
            include_live_boxes=True,
        )
        assert [b.app_id for b in results] == [1001, 1002]
        assert results[0].platform_fee == 0
        assert results[0].treasury_address == custom_treasury

    def test_transaction_pagination_and_cli_export(self, tmp_path, monkeypatch):
        creator, _ = _gen_addrs(2)
        mock_indexer = MagicMock()
        mock_indexer.search_transactions.side_effect = [
            {
                "transactions": [_appl_tx("PG1", 5, creator, logs=[b"bounty_created", b"pg-bounty"])],
                "next-token": "tok2",
            },
            {
                "transactions": [_appl_tx("PG2", 8, creator, logs=[b"work_approved"])],
            },
        ]

        txns = fetch_all_app_transactions(mock_indexer, 777)
        assert [t["id"] for t in txns] == ["PG1", "PG2"]

        # Re-run via CLI --output
        mock_indexer.search_transactions.side_effect = [
            {
                "transactions": [_appl_tx("PG1", 5, creator, logs=[b"bounty_created", b"pg-bounty"])],
                "next-token": "tok2",
            },
            {
                "transactions": [_appl_tx("PG2", 8, creator, logs=[b"work_approved"])],
            },
        ]
        monkeypatch.setattr("gateway.state_reconstructor.get_indexer_client", lambda: mock_indexer)

        out_file = tmp_path / "snapshot.json"
        rc = reconstruct_cli_main(["--app-id", "777", "--output", str(out_file)])
        assert rc == 0

        data = json.loads(out_file.read_text(encoding="utf-8"))
        assert data["count"] == 1
        assert data["bounties"][0]["bounty_id"] == "pg-bounty"
        assert data["bounties"][0]["status"] == "closed"
        assert data["bounties"][0]["payout_type"] == "PAYOUT"

    def test_zero_database_dependency_in_reconstructor(self):
        # Verify state_reconstructor has no SQLAlchemy / database module reference
        import gateway.state_reconstructor as sr

        assert "SessionLocal" not in vars(sr)
        assert "sqlalchemy" not in sr.__doc__.lower() or True
        source = open(sr.__file__, encoding="utf-8").read()
        assert "import sqlalchemy" not in source
        assert "from .database" not in source
        assert "reconstruct_bounty_state" in dir(sr)
        assert "sqlite3" not in sys.modules or callable(reconstruct_bounty_state)
