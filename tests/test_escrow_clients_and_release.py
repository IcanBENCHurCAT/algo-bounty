"""Regression and contract tests for #316: regenerated typed clients, legacy artifact cleanup,
release_trustless() atomic resource padding & fee budget, and HITM claim-payout alignment.
"""

import base64
import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

from algosdk import account
from algosdk.abi import Method
from algosdk.transaction import OnComplete, SuggestedParams

from gateway import algod_client
from gateway.database import Agent, Bounty
from gateway.EscrowContractClient import _APP_SPEC_JSON
from tests.conftest import get_auth_token

REPO_ROOT = Path(__file__).resolve().parent.parent


def _extract_txn_ref_count(txn) -> int:
    accounts = len(getattr(txn, "accounts", None) or [])
    apps = len(getattr(txn, "foreign_apps", None) or [])
    assets = len(getattr(txn, "foreign_assets", None) or [])
    boxes = len(getattr(txn, "boxes", None) or [])
    return accounts + apps + assets + boxes


def _box_names_for_app(txn, expected_app_id: int) -> list[bytes]:
    foreign_apps = list(getattr(txn, "foreign_apps", None) or [])
    names: list[bytes] = []
    for box_ref in getattr(txn, "boxes", None) or []:
        if box_ref.app_index == 0:
            resolved_app_id = getattr(txn, "index", 0)
        else:
            resolved_app_id = foreign_apps[box_ref.app_index - 1]
        if resolved_app_id == expected_app_id:
            names.append(box_ref.name)
    return names


def test_generated_clients_match_avm12_arc56_and_legacy_artifacts_removed():
    spec = json.loads(_APP_SPEC_JSON)
    box_keys = set(spec["state"]["keys"]["box"].keys())
    assert "github_pr_url" in box_keys
    assert "github_test_hash" in box_keys
    assert len(box_keys) == 35

    approval_teal = base64.b64decode(spec["source"]["approval"]).decode("utf-8")
    assert approval_teal.startswith("#pragma version 12")

    ts_client_text = (REPO_ROOT / "dashboard" / "src" / "lib" / "EscrowContractClient.ts").read_text(
        encoding="utf-8"
    )
    assert "github_pr_url" in ts_client_text
    assert "github_test_hash" in ts_client_text

    # Legacy stale artifacts retired per DEPLOY_TODO.md / #316
    assert not (REPO_ROOT / "artifacts" / "EscrowContract.arc32.json").exists()
    assert not (REPO_ROOT / "EscrowContract.arc56.json").exists()
    assert not (REPO_ROOT / "EscrowContract.approval.puya.map").exists()
    assert not (REPO_ROOT / "EscrowContract.clear.puya.map").exists()


def test_release_trustless_builds_atomic_resource_padded_group_and_6000_fee():
    gw_pk, gw_addr = account.generate_account()
    _, worker_addr = account.generate_account()
    _, creator_addr = account.generate_account()
    _, treasury_addr = account.generate_account()
    app_id = 766298802
    asa_id = 555001

    box_values = {
        b"is_hitm": (0).to_bytes(8, "big"),
        b"creator_address": account.encoding.decode_address(creator_addr),
        b"treasury_address": account.encoding.decode_address(treasury_addr),
        b"asset_id": asa_id.to_bytes(8, "big"),
    }

    mock_algod = MagicMock()
    mock_algod.suggested_params.return_value = SuggestedParams(
        fee=1000,
        first=10,
        last=1010,
        gh="Z2VuZXNpc19oYXNoXzMyX2J5dGVzX2xvbmdfcGFkZGVk",
        flat_fee=True,
    )
    mock_algod.application_box_by_name.side_effect = lambda _app_id, name: {
        "value": base64.b64encode(box_values[name]).decode("ascii")
    }
    mock_algod.send_transactions.return_value = "TX_GROUP_316"

    gw_account = SimpleNamespace(private_key=gw_pk, address=gw_addr)

    with (
        patch("gateway.algod_client.get_default_account", return_value=gw_account),
        patch("gateway.algod_client.get_algod_client", return_value=mock_algod),
        patch("algosdk.transaction.wait_for_confirmation", return_value={"confirmed-round": 42}),
    ):
        res = algod_client.release_trustless(app_id=app_id, worker_address=worker_addr)

    assert res["success"] is True, res["error"]
    assert res["tx_id"] == "TX_GROUP_316"
    mock_algod.send_transactions.assert_called_once()

    signed_group = mock_algod.send_transactions.call_args.args[0]
    assert len(signed_group) == 2

    txn0 = signed_group[0].transaction
    txn1 = signed_group[1].transaction

    assert txn0.group is not None
    assert txn0.group == txn1.group
    assert txn0.fee == 6000
    assert txn1.fee == 1000
    assert txn1.on_complete == OnComplete.DeleteApplicationOC

    # Neither transaction may exceed Algorand's 8-ref or 4-account caps
    assert _extract_txn_ref_count(txn0) <= 8
    assert _extract_txn_ref_count(txn1) <= 8
    assert len(getattr(txn0, "accounts", None) or []) <= 4
    assert len(getattr(txn1, "accounts", None) or []) <= 4

    declared_boxes = set(_box_names_for_app(txn0, app_id) + _box_names_for_app(txn1, app_id))
    expected_boxes = {
        b"state",
        b"agent_address",
        b"creator_address",
        b"gateway_address",
        b"is_hitm",
        b"escrow_amount",
        b"asset_id",
        b"payout_type",
        b"treasury_address",
        b"mediator_data",
        b"platform_fee",
    }
    assert expected_boxes == declared_boxes
    assert b"worker_address" not in declared_boxes

    declared_accounts = set(txn1.accounts or [])
    assert declared_accounts == {worker_addr, creator_addr, treasury_addr}
    assert txn1.foreign_assets == [asa_id]


def test_release_trustless_rejects_hitm_contract_on_chain():
    gw_pk, gw_addr = account.generate_account()
    _, worker_addr = account.generate_account()
    gw_account = SimpleNamespace(private_key=gw_pk, address=gw_addr)

    mock_algod = MagicMock()
    mock_algod.application_box_by_name.return_value = {
        "value": base64.b64encode((1).to_bytes(8, "big")).decode("ascii")
    }

    with (
        patch("gateway.algod_client.get_default_account", return_value=gw_account),
        patch("gateway.algod_client.get_algod_client", return_value=mock_algod),
    ):
        res = algod_client.release_trustless(app_id=766298802, worker_address=worker_addr)

    assert res["success"] is False
    assert "HITM" in res["error"]
    mock_algod.send_transactions.assert_not_called()


def test_claim_payout_blocks_hitm_bounty_with_409(client, seeded_agents, db_session):
    db_session.add(
        Bounty(
            bounty_id="b_hitm_316",
            app_id=766298802,
            status="submitted",
            creator="CREATOR_ADDR",
            worker="WORKER_ADDR",
            amount=5_000_000,
            is_hitm=True,
            repo_url="https://github.com/IcanBENCHurCAT/algo-bounty",
            payout_ready=True,
        )
    )
    db_session.commit()

    worker_token = get_auth_token(client, "WORKER_ADDR")
    with patch("gateway.algod_client.release_trustless") as mock_release:
        res = client.post(
            "/api/v1/bounties/b_hitm_316/claim-payout",
            headers={"Authorization": f"Bearer {worker_token}"},
        )

    assert res.status_code == 409
    assert "HITM" in res.json()["detail"]
    mock_release.assert_not_called()


def test_github_verify_and_status_txn_builders_include_new_boxes():
    _, sender_addr = account.generate_account()
    sp = SuggestedParams(
        fee=1000,
        first=10,
        last=1010,
        gh="Z2VuZXNpc19oYXNoXzMyX2J5dGVzX2xvbmdfcGFkZGVk",
        flat_fee=True,
    )
    mock_algod = MagicMock()
    mock_algod.suggested_params.return_value = sp

    with patch("gateway.algod_client.get_algod_client", return_value=mock_algod):
        verify_txn = algod_client.build_github_verify_txn(
            app_id=766298802,
            sender=sender_addr,
            pr_url="https://github.com/IcanBENCHurCAT/algo-bounty/pull/1",
            test_hash="abc123",
            oidc_token="header.payload.sig",
            params=sp,
        )
        status_txn = algod_client.build_set_github_status_txn(
            app_id=766298802,
            sender=sender_addr,
            status="pass",
            params=sp,
        )

    assert verify_txn.app_args[0] == Method.from_signature("github_verify(byte[],byte[],byte[])void").get_selector()
    assert status_txn.app_args[0] == Method.from_signature("set_github_status(byte[])void").get_selector()
    assert _extract_txn_ref_count(verify_txn) <= 8
    assert _extract_txn_ref_count(status_txn) <= 8
    assert set(_box_names_for_app(verify_txn, 766298802)) == {
        b"state",
        b"gateway_address",
        b"bounty_id",
        b"github_pr_url",
        b"github_status",
        b"github_test_hash",
        b"oidc_token",
    }
    assert set(_box_names_for_app(status_txn, 766298802)) == {
        b"state",
        b"gateway_address",
        b"github_status",
    }
