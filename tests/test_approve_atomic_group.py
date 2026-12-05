"""Regression tests for #339: creator-signed HITM /approve/txn & /approve atomic resource-padding group."""

import base64
from unittest.mock import MagicMock, patch

import pytest
from algosdk import account, encoding
from algosdk.abi import Method
from algosdk.transaction import OnComplete, SuggestedParams

from gateway import algod_client
from gateway.database import Bounty
from tests.conftest import get_auth_token


def _extract_txn_ref_count(txn) -> int:
    accounts = len(getattr(txn, "accounts", None) or [])
    apps = len(getattr(txn, "foreign_apps", None) or [])
    assets = len(getattr(txn, "foreign_assets", None) or [])
    boxes = len(getattr(txn, "boxes", None) or [])
    return accounts + apps + assets + boxes


def test_approve_txn_returns_atomic_resource_padded_group_with_asa(client, db_session, seeded_agents):
    _, creator_addr = account.generate_account()
    _, worker_addr = account.generate_account()
    _, treasury_addr = account.generate_account()
    _, gateway_addr = account.generate_account()
    app_id = 766298901
    asa_id = 888001

    db_session.add(
        Bounty(
            bounty_id="b_hitm_339",
            app_id=app_id,
            status="submitted",
            creator=creator_addr,
            worker=worker_addr,
            amount=5_000_000,
            asset_id=asa_id,
            repo_url="https://github.com/test/repo",
        )
    )
    db_session.commit()

    box_values = {
        b"creator_address": encoding.decode_address(creator_addr),
        b"treasury_address": encoding.decode_address(treasury_addr),
        b"gateway_address": encoding.decode_address(gateway_addr),
        b"asset_id": asa_id.to_bytes(8, "big"),
    }

    mock_algod = MagicMock()
    mock_algod.suggested_params.return_value = SuggestedParams(
        fee=1000,
        first=20,
        last=1020,
        gh="Z2VuZXNpc19oYXNoXzMyX2J5dGVzX2xvbmdfcGFkZGVk",
        flat_fee=True,
    )
    mock_algod.application_box_by_name.side_effect = lambda _app_id, name: {
        "value": base64.b64encode(box_values[name]).decode("ascii")
    }

    creator_token = get_auth_token(client, creator_addr)
    with patch("gateway.routers.bounties.get_algod_client", return_value=mock_algod):
        res = client.post(
            "/api/v1/bounties/b_hitm_339/approve/txn",
            headers={"Authorization": f"Bearer {creator_token}"},
        )

    assert res.status_code == 200, res.text
    data = res.json()
    assert data["unsigned_txns"] is not None
    assert len(data["unsigned_txns"]) == 2
    assert data["unsigned_txn"] == data["unsigned_txns"][0]

    txn0 = encoding.msgpack_decode(data["unsigned_txns"][0])
    txn1 = encoding.msgpack_decode(data["unsigned_txns"][1])

    assert txn0.group is not None
    assert txn0.group == txn1.group
    assert txn0.fee == algod_client.APPROVE_WORK_FEE_MICROALGO
    assert txn1.fee == 1000
    assert txn1.on_complete == OnComplete.DeleteApplicationOC

    assert _extract_txn_ref_count(txn0) == 8
    assert _extract_txn_ref_count(txn1) <= 8
    assert set(txn1.accounts or []) == {worker_addr, treasury_addr, gateway_addr}
    assert creator_addr not in (txn1.accounts or [])
    assert list(txn1.foreign_assets or []) == [asa_id]
    assert list(txn1.foreign_apps or []) == [app_id]


def test_verify_and_send_app_call_txn_handles_atomic_group_and_guards():
    creator_pk, creator_addr = account.generate_account()
    _, worker_addr = account.generate_account()
    _, treasury_addr = account.generate_account()
    _, gateway_addr = account.generate_account()
    _, rekey_addr = account.generate_account()
    app_id = 766298902

    mock_algod = MagicMock()
    mock_algod.suggested_params.return_value = SuggestedParams(
        fee=1000,
        first=30,
        last=1030,
        gh="Z2VuZXNpc19oYXNoXzMyX2J5dGVzX2xvbmdfcGFkZGVk",
        flat_fee=True,
    )
    mock_algod.send_transactions.return_value = "TX_GROUP_339"

    txns, _ = algod_client.build_approve_work_group(
        app_id=app_id,
        sender=creator_addr,
        worker_address=worker_addr,
        creator_address=creator_addr,
        treasury_address=treasury_addr,
        gateway_address=gateway_addr,
        asset_id=0,
        client=mock_algod,
    )
    signed_b64 = ",".join(encoding.msgpack_encode(t.sign(creator_pk)) for t in txns)
    selector = Method.from_signature("approve_work()void").get_selector()

    with (
        patch("gateway.algod_client.get_algod_client", return_value=mock_algod),
        patch("algosdk.transaction.wait_for_confirmation", return_value={"confirmed-round": 55}),
    ):
        tx_id = algod_client.verify_and_send_app_call_txn(
            signed_txn_b64=signed_b64,
            expected_app_id=app_id,
            expected_sender=creator_addr,
            expected_selector=selector,
        )

    assert tx_id == "TX_GROUP_339"
    mock_algod.send_transactions.assert_called_once()
    assert len(mock_algod.send_transactions.call_args.args[0]) == 2

    # Reject rekey_to on any transaction in the group
    txns[1].rekey_to = rekey_addr
    rekeyed_b64 = ",".join(encoding.msgpack_encode(t.sign(creator_pk)) for t in txns)
    with pytest.raises(ValueError, match="rekey_to"):
        algod_client.verify_and_send_app_call_txn(
            signed_txn_b64=rekeyed_b64,
            expected_app_id=app_id,
            expected_sender=creator_addr,
            expected_selector=selector,
        )

    # Reject mismatched group IDs
    txns[1].rekey_to = None
    txns[1].group = None
    unmatched_b64 = ",".join(encoding.msgpack_encode(t.sign(creator_pk)) for t in txns)
    with pytest.raises(ValueError, match="group ID"):
        algod_client.verify_and_send_app_call_txn(
            signed_txn_b64=unmatched_b64,
            expected_app_id=app_id,
            expected_sender=creator_addr,
            expected_selector=selector,
        )
