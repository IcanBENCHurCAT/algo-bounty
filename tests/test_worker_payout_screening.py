"""
Tests for Issue #172: Worker/claimant & payout sanctions screening and immutable audit logs.
"""

from datetime import datetime, timezone
from unittest.mock import AsyncMock, patch

import pytest

from gateway.config import settings
from gateway.database import Agent, Bounty, GitHubPR, ScreeningAuditLog
from gateway.github import handle_pr_event
from gateway.screening import (
    SCREENING_STATUS_BLOCKED,
    SCREENING_STATUS_FLAGGED,
    SCREENING_STATUS_PASSED,
    ScreeningResult,
    compute_screening_hash,
)
from tests.conftest import get_auth_token


@pytest.fixture(autouse=True)
def reset_rate_limit():
    from gateway.rate_limiter import _lock, _request_log

    with _lock:
        _request_log.clear()


def _make_result(
    address: str,
    status: str,
    *,
    reason: str | None = None,
    sanctions_match: bool = False,
    pep_match: bool = False,
    risk_score: float = 0.0,
) -> ScreeningResult:
    now = datetime.now(timezone.utc)
    return ScreeningResult(
        status=status,
        address=address.strip(),
        screened_at=now,
        screening_hash=compute_screening_hash(address, status, now),
        sanctions_match=sanctions_match,
        pep_match=pep_match,
        risk_score=risk_score,
        reason=reason,
    )


def test_claim_screens_clean_worker_and_persists_audit(client, seeded_agents, db_session):
    creator_token = get_auth_token(client, "CREATOR_ADDR")
    worker_token = get_auth_token(client, "WORKER_ADDR")

    def fake_screen(address, db=None, **kwargs):
        return _make_result(address, SCREENING_STATUS_PASSED, reason="Clean")

    with patch("gateway.screening.screen_address", side_effect=fake_screen):
        create_res = client.post(
            "/api/v1/bounties",
            json={
                "description": "Worker screening test",
                "amount": 1_000_000,
                "repo_url": "https://github.com/IcanBENCHurCAT/algo-bounty",
            },
            headers={"Authorization": f"Bearer {creator_token}"},
        )
        assert create_res.status_code == 200
        bounty_id = create_res.json()["bounty_id"]

        claim_res = client.post(
            f"/api/v1/bounties/{bounty_id}/claim",
            json={"signed_txn": ""},
            headers={"Authorization": f"Bearer {worker_token}"},
        )

    assert claim_res.status_code == 200
    claim_data = claim_res.json()
    assert claim_data["worker_screening_status"] == SCREENING_STATUS_PASSED
    assert claim_data["worker_screened_at"] is not None
    assert claim_data["worker_screening_hash"] is not None

    bounty = db_session.query(Bounty).filter(Bounty.bounty_id == bounty_id).first()
    assert bounty.worker == "WORKER_ADDR"
    assert bounty.worker_screening_status == SCREENING_STATUS_PASSED
    assert bounty.worker_screened_at is not None
    assert bounty.worker_screening_hash == claim_data["worker_screening_hash"]

    get_res = client.get(f"/api/v1/bounties/{bounty_id}")
    assert get_res.status_code == 200
    assert get_res.json()["worker_screening_status"] == SCREENING_STATUS_PASSED

    list_res = client.get("/api/v1/bounties")
    assert list_res.status_code == 200
    matched = [b for b in list_res.json()["bounties"] if b["bounty_id"] == bounty_id]
    assert len(matched) == 1
    assert matched[0]["worker_screening_status"] == SCREENING_STATUS_PASSED

    audit_rows = (
        db_session.query(ScreeningAuditLog)
        .filter(ScreeningAuditLog.bounty_id == bounty_id)
        .order_by(ScreeningAuditLog.id.asc())
        .all()
    )
    assert [(r.action, r.address, r.status) for r in audit_rows] == [
        ("bounty_create", "CREATOR_ADDR", SCREENING_STATUS_PASSED),
        ("bounty_claim", "WORKER_ADDR", SCREENING_STATUS_PASSED),
    ]


def test_claim_blocked_worker_rejected_when_require_screening_true(client, seeded_agents, db_session):
    creator_token = get_auth_token(client, "CREATOR_ADDR")
    worker_token = get_auth_token(client, "WORKER_ADDR")

    def fake_screen(address, db=None, **kwargs):
        if address == "WORKER_ADDR":
            return _make_result(
                address,
                SCREENING_STATUS_BLOCKED,
                reason="OFAC SDN worker match",
                sanctions_match=True,
                risk_score=1.0,
            )
        return _make_result(address, SCREENING_STATUS_PASSED)

    with patch.object(settings, "REQUIRE_SCREENING", True), patch(
        "gateway.screening.screen_address", side_effect=fake_screen
    ):
        create_res = client.post(
            "/api/v1/bounties",
            json={
                "description": "Blocked worker claim test",
                "amount": 1_000_000,
                "repo_url": "https://github.com/IcanBENCHurCAT/algo-bounty",
            },
            headers={"Authorization": f"Bearer {creator_token}"},
        )
        assert create_res.status_code == 200
        bounty_id = create_res.json()["bounty_id"]

        claim_res = client.post(
            f"/api/v1/bounties/{bounty_id}/claim",
            json={"signed_txn": ""},
            headers={"Authorization": f"Bearer {worker_token}"},
        )

    assert claim_res.status_code == 403
    assert "OFAC SDN worker match" in claim_res.json()["detail"]

    bounty = db_session.query(Bounty).filter(Bounty.bounty_id == bounty_id).first()
    assert bounty.status == "open"
    assert bounty.worker is None

    blocked_audit = (
        db_session.query(ScreeningAuditLog)
        .filter(
            ScreeningAuditLog.bounty_id == bounty_id,
            ScreeningAuditLog.action == "bounty_claim",
        )
        .first()
    )
    assert blocked_audit is not None
    assert blocked_audit.address == "WORKER_ADDR"
    assert blocked_audit.status == SCREENING_STATUS_BLOCKED
    assert blocked_audit.sanctions_match is True


def test_claim_flagged_worker_allowed_when_require_screening_true(client, seeded_agents, db_session):
    creator_token = get_auth_token(client, "CREATOR_ADDR")
    worker_token = get_auth_token(client, "WORKER_ADDR")

    with patch.object(settings, "REQUIRE_SCREENING", True), patch(
        "gateway.screening.screen_address",
        side_effect=lambda addr, **kw: _make_result(
            addr,
            SCREENING_STATUS_FLAGGED if addr == "WORKER_ADDR" else SCREENING_STATUS_PASSED,
            pep_match=(addr == "WORKER_ADDR"),
            risk_score=0.75 if addr == "WORKER_ADDR" else 0.0,
            reason="PEP watch" if addr == "WORKER_ADDR" else "Clean",
        ),
    ):
        r1 = client.post(
            "/api/v1/bounties",
            json={"description": "Flagged test", "amount": 500_000, "repo_url": "https://github.com/a/b"},
            headers={"Authorization": f"Bearer {creator_token}"},
        )
        b1_id = r1.json()["bounty_id"]
        c1 = client.post(
            f"/api/v1/bounties/{b1_id}/claim",
            json={"signed_txn": ""},
            headers={"Authorization": f"Bearer {worker_token}"},
        )
    assert c1.status_code == 200
    assert c1.json()["worker_screening_status"] == SCREENING_STATUS_FLAGGED


def test_claim_blocked_worker_allowed_when_require_screening_false(client, seeded_agents, db_session):
    db_session.add(
        Bounty(
            bounty_id="b_audit_only_172",
            app_id=999001,
            status="open",
            creator="CREATOR_ADDR",
            amount=500_000,
            repo_url="https://github.com/a/b",
        )
    )
    db_session.commit()

    worker_token = get_auth_token(client, "WORKER_ADDR")
    with patch.object(settings, "REQUIRE_SCREENING", False), patch(
        "gateway.screening.screen_address",
        return_value=_make_result(
            "WORKER_ADDR",
            SCREENING_STATUS_BLOCKED,
            sanctions_match=True,
            risk_score=1.0,
            reason="OFAC match",
        ),
    ):
        res = client.post(
            "/api/v1/bounties/b_audit_only_172/claim",
            json={"signed_txn": ""},
            headers={"Authorization": f"Bearer {worker_token}"},
        )
    assert res.status_code == 200
    assert res.json()["worker_screening_status"] == SCREENING_STATUS_BLOCKED


def test_claim_txn_rejects_blocked_worker_when_require_screening_true(client, seeded_agents, db_session):
    db_session.add(
        Bounty(
            bounty_id="b_claim_txn_172",
            app_id=999111,
            status="open",
            creator="CREATOR_ADDR",
            amount=1_000_000,
            repo_url="https://github.com/IcanBENCHurCAT/algo-bounty",
        )
    )
    db_session.commit()

    worker_token = get_auth_token(client, "WORKER_ADDR")
    with patch.object(settings, "REQUIRE_SCREENING", True), patch(
        "gateway.screening.screen_address",
        return_value=_make_result(
            "WORKER_ADDR",
            SCREENING_STATUS_BLOCKED,
            sanctions_match=True,
            reason="Sanctioned claimant",
        ),
    ):
        res = client.post(
            "/api/v1/bounties/b_claim_txn_172/claim/txn",
            headers={"Authorization": f"Bearer {worker_token}"},
        )

    assert res.status_code == 403
    assert "Sanctioned claimant" in res.json()["detail"]
    audit = (
        db_session.query(ScreeningAuditLog)
        .filter(
            ScreeningAuditLog.bounty_id == "b_claim_txn_172",
            ScreeningAuditLog.action == "bounty_claim_txn",
        )
        .first()
    )
    assert audit is not None
    assert audit.status == SCREENING_STATUS_BLOCKED


def test_approve_and_approve_txn_rescreen_worker(client, seeded_agents, db_session):
    db_session.add(
        Bounty(
            bounty_id="b_approve_172",
            app_id=999222,
            status="submitted",
            creator="CREATOR_ADDR",
            worker="WORKER_ADDR",
            amount=1_000_000,
            repo_url="https://github.com/IcanBENCHurCAT/algo-bounty",
            worker_screening_status="passed",
        )
    )
    db_session.commit()

    creator_token = get_auth_token(client, "CREATOR_ADDR")

    with patch.object(settings, "REQUIRE_SCREENING", True), patch(
        "gateway.screening.screen_address",
        return_value=_make_result(
            "WORKER_ADDR",
            SCREENING_STATUS_BLOCKED,
            sanctions_match=True,
            reason="Sanctioned post-claim",
        ),
    ):
        txn_res = client.post(
            "/api/v1/bounties/b_approve_172/approve/txn",
            headers={"Authorization": f"Bearer {creator_token}"},
        )
        assert txn_res.status_code == 403
        assert "Sanctioned post-claim" in txn_res.json()["detail"]

        approve_res = client.post(
            "/api/v1/bounties/b_approve_172/approve",
            json={"signed_txn": ""},
            headers={"Authorization": f"Bearer {creator_token}"},
        )
        assert approve_res.status_code == 403
        assert "Sanctioned post-claim" in approve_res.json()["detail"]

    bounty = db_session.query(Bounty).filter(Bounty.bounty_id == "b_approve_172").first()
    assert bounty.status == "submitted"

    with patch.object(settings, "REQUIRE_SCREENING", True), patch(
        "gateway.screening.screen_address",
        return_value=_make_result("WORKER_ADDR", SCREENING_STATUS_PASSED, reason="Cleared"),
    ):
        ok_res = client.post(
            "/api/v1/bounties/b_approve_172/approve",
            json={"signed_txn": ""},
            headers={"Authorization": f"Bearer {creator_token}"},
        )
    assert ok_res.status_code == 200
    assert ok_res.json()["status"] == "closed"
    assert ok_res.json()["worker_screening_status"] == SCREENING_STATUS_PASSED

    actions = [
        r.action
        for r in db_session.query(ScreeningAuditLog)
        .filter(ScreeningAuditLog.bounty_id == "b_approve_172")
        .order_by(ScreeningAuditLog.id.asc())
        .all()
    ]
    assert actions == ["bounty_approve_txn", "bounty_approve", "bounty_approve"]


def test_claim_payout_rescreens_worker_before_release_trustless(client, seeded_agents, db_session):
    db_session.add(
        Bounty(
            bounty_id="b_payout_172",
            app_id=999333,
            status="submitted",
            creator="CREATOR_ADDR",
            worker="WORKER_ADDR",
            amount=2_000_000,
            repo_url="https://github.com/IcanBENCHurCAT/algo-bounty",
            payout_ready=True,
        )
    )
    db_session.commit()

    worker_token = get_auth_token(client, "WORKER_ADDR")

    with patch.object(settings, "REQUIRE_SCREENING", True), patch(
        "gateway.screening.screen_address",
        return_value=_make_result(
            "WORKER_ADDR",
            SCREENING_STATUS_BLOCKED,
            sanctions_match=True,
            reason="Sanctioned at payout",
        ),
    ), patch("gateway.algod_client.release_trustless") as mock_release:
        blocked_res = client.post(
            "/api/v1/bounties/b_payout_172/claim-payout",
            headers={"Authorization": f"Bearer {worker_token}"},
        )

    assert blocked_res.status_code == 403
    assert "Sanctioned at payout" in blocked_res.json()["detail"]
    mock_release.assert_not_called()

    bounty = db_session.query(Bounty).filter(Bounty.bounty_id == "b_payout_172").first()
    assert bounty.status == "submitted"

    with patch.object(settings, "REQUIRE_SCREENING", True), patch(
        "gateway.screening.screen_address",
        return_value=_make_result("WORKER_ADDR", SCREENING_STATUS_PASSED, reason="Cleared"),
    ), patch(
        "gateway.algod_client.release_trustless",
        return_value={"success": True, "tx_id": "TX_CLEARED_172"},
    ) as mock_release:
        ok_res = client.post(
            "/api/v1/bounties/b_payout_172/claim-payout",
            headers={"Authorization": f"Bearer {worker_token}"},
        )

    assert ok_res.status_code == 200
    assert ok_res.json()["tx_id"] == "TX_CLEARED_172"
    mock_release.assert_called_once_with(app_id=999333, worker_address="WORKER_ADDR")


@pytest.mark.asyncio
async def test_webhook_trustless_payout_blocks_sanctioned_worker(db_session):
    db_session.add(
        Agent(
            address="SANCTIONED_WORKER_172",
            github_username="sanctioned-gh",
            karma=40,
            steward_name="Steward",
            steward_email="s@example.com",
            steward_verified=True,
        )
    )
    db_session.add(
        Bounty(
            bounty_id="b_777",
            app_id=777111,
            status="submitted",
            creator="CREATOR_ADDR",
            worker="SANCTIONED_WORKER_172",
            amount=1_000_000,
            is_hitm=False,
            repo_url="https://github.com/owner/repo",
        )
    )
    db_session.commit()

    payload = {
        "action": "closed",
        "pull_request": {
            "number": 77,
            "title": "Fix ALGO-777",
            "body": "Fixes ALGO-777",
            "merged": True,
            "state": "closed",
            "user": {"login": "sanctioned-gh"},
        },
        "repository": {"html_url": "https://github.com/owner/repo"},
    }

    with patch.object(settings, "REQUIRE_SCREENING", True), patch(
        "gateway.screening.screen_address",
        return_value=_make_result(
            "SANCTIONED_WORKER_172",
            SCREENING_STATUS_BLOCKED,
            sanctions_match=True,
            reason="OFAC SDN match",
        ),
    ), patch("gateway.github.release_trustless") as mock_release, patch(
        "gateway.github.post_github_comment_and_labels", new_callable=AsyncMock
    ) as mock_comment:
        await handle_pr_event(db_session, payload)

    mock_release.assert_not_called()
    mock_comment.assert_awaited_once()
    assert "Sanctions Screening" in mock_comment.await_args.kwargs["comment"]

    bounty = db_session.query(Bounty).filter(Bounty.bounty_id == "b_777").first()
    assert bounty.status == "submitted"
    assert bounty.payout_type is None
    assert bounty.worker_screening_status == SCREENING_STATUS_BLOCKED

    audit = (
        db_session.query(ScreeningAuditLog)
        .filter(
            ScreeningAuditLog.bounty_id == "b_777",
            ScreeningAuditLog.action == "webhook_payout",
        )
        .first()
    )
    assert audit is not None
    assert audit.address == "SANCTIONED_WORKER_172"
    assert audit.status == SCREENING_STATUS_BLOCKED


def test_screening_audit_history_endpoint_preserves_immutable_trail(client, db_session):
    with patch(
        "gateway.screening.screen_address",
        side_effect=[
            _make_result("Test_Audit_Addr", SCREENING_STATUS_PASSED, reason="Initial check"),
            _make_result(
                "Test_Audit_Addr",
                SCREENING_STATUS_BLOCKED,
                sanctions_match=True,
                risk_score=1.0,
                reason="Added to OFAC list",
            ),
        ],
    ):
        r1 = client.post("/api/v1/screening/screen", json={"address": "  Test_Audit_Addr  "})
        r2 = client.post("/api/v1/screening/screen", json={"address": "Test_Audit_Addr"})
        assert r1.status_code == 200
        assert r2.status_code == 200

    history_res = client.get("/api/v1/screening/audit/test_audit_addr")
    assert history_res.status_code == 200
    data = history_res.json()
    assert data["address"] == "test_audit_addr"
    assert data["total"] == 2
    assert [r["status"] for r in data["records"]] == [
        SCREENING_STATUS_BLOCKED,
        SCREENING_STATUS_PASSED,
    ]
    assert [r["action"] for r in data["records"]] == ["manual_screen", "manual_screen"]

    # Ensure existing GET /api/v1/screening/{address} route remains unaffected
    with patch(
        "gateway.screening.screen_address",
        return_value=_make_result("CLEAN_WALLET_123", SCREENING_STATUS_PASSED),
    ):
        lookup_res = client.get("/api/v1/screening/CLEAN_WALLET_123")
    assert lookup_res.status_code == 200
    assert lookup_res.json()["status"] == SCREENING_STATUS_PASSED


@pytest.mark.asyncio
async def test_webhook_auto_claim_blocks_sanctioned_linked_worker(db_session):
    db_session.add(
        Agent(
            address="SANCTIONED_WORKER_172",
            github_username="Clean-GH",
            karma=40,
            steward_name="Steward",
            steward_email="s@example.com",
            steward_verified=True,
        )
    )
    db_session.add(
        Bounty(
            bounty_id="b_888",
            app_id=888111,
            status="open",
            creator="CREATOR_ADDR",
            amount=1_000_000,
            repo_url="https://github.com/owner/repo",
        )
    )
    db_session.commit()

    payload = {
        "action": "opened",
        "pull_request": {
            "number": 88,
            "title": "Fix ALGO-888",
            "body": "Fixes ALGO-888",
            "state": "open",
            "user": {"login": "clean-gh"},
            "head": {"sha": "abc1234", "repo": {"html_url": "https://github.com/owner/repo"}},
        },
        "repository": {"html_url": "https://github.com/owner/repo"},
    }

    def fake_screen(address, db=None, **kwargs):
        if address == "SANCTIONED_WORKER_172":
            return _make_result(
                address,
                SCREENING_STATUS_BLOCKED,
                sanctions_match=True,
                risk_score=1.0,
                reason="OFAC SDN linked wallet match",
            )
        return _make_result(address, SCREENING_STATUS_PASSED)

    with patch.object(settings, "REQUIRE_SCREENING", True), patch(
        "gateway.screening.screen_address", side_effect=fake_screen
    ), patch(
        "gateway.github.post_github_comment_and_labels", new_callable=AsyncMock
    ) as mock_comment:
        await handle_pr_event(db_session, payload)

    mock_comment.assert_awaited_once()
    assert "Sanctions Screening" in mock_comment.await_args.kwargs["comment"]

    bounty = db_session.query(Bounty).filter(Bounty.bounty_id == "b_888").first()
    assert bounty.status == "open"
    assert bounty.worker is None

    linked_pr = db_session.query(GitHubPR).filter(GitHubPR.bounty_id == "b_888").first()
    assert linked_pr is None

    audit = (
        db_session.query(ScreeningAuditLog)
        .filter(
            ScreeningAuditLog.bounty_id == "b_888",
            ScreeningAuditLog.action == "webhook_claim",
        )
        .first()
    )
    assert audit is not None
    assert audit.address == "SANCTIONED_WORKER_172"
    assert audit.status == SCREENING_STATUS_BLOCKED


@pytest.mark.asyncio
async def test_webhook_auto_claim_stores_resolved_wallet_for_clean_linked_worker(db_session):
    db_session.add(
        Agent(
            address="CLEAN_LINKED_WALLET",
            github_username="clean-dev",
            karma=40,
            steward_name="Steward",
            steward_email="s@example.com",
            steward_verified=True,
        )
    )
    db_session.add(
        Bounty(
            bounty_id="b_890",
            app_id=890111,
            status="open",
            creator="CREATOR_ADDR",
            amount=1_000_000,
            repo_url="https://github.com/owner/repo",
        )
    )
    db_session.commit()

    payload = {
        "action": "opened",
        "pull_request": {
            "number": 90,
            "title": "Fix ALGO-890",
            "body": "Fixes ALGO-890",
            "state": "open",
            "user": {"login": "clean-dev"},
            "head": {"sha": "def5678", "repo": {"html_url": "https://github.com/owner/repo"}},
        },
        "repository": {"html_url": "https://github.com/owner/repo"},
    }

    with patch.object(settings, "REQUIRE_SCREENING", True), patch(
        "gateway.screening.screen_address",
        side_effect=lambda addr, **kw: _make_result(addr, SCREENING_STATUS_PASSED, reason="Clean"),
    ), patch(
        "gateway.github.post_github_comment_and_labels", new_callable=AsyncMock
    ), patch(
        "gateway.github._set_commit_status", new_callable=AsyncMock
    ):
        await handle_pr_event(db_session, payload)

    bounty = db_session.query(Bounty).filter(Bounty.bounty_id == "b_890").first()
    assert bounty.status == "claimed"
    assert bounty.worker == "CLEAN_LINKED_WALLET"
    assert bounty.worker_screening_status == SCREENING_STATUS_PASSED

    audit = (
        db_session.query(ScreeningAuditLog)
        .filter(
            ScreeningAuditLog.bounty_id == "b_890",
            ScreeningAuditLog.action == "webhook_claim",
        )
        .first()
    )
    assert audit is not None
    assert audit.address == "CLEAN_LINKED_WALLET"
    assert audit.status == SCREENING_STATUS_PASSED


def test_approve_and_approve_txn_block_sanctioned_worker_stored_as_github_username(client, db_session):
    db_session.add(
        Agent(
            address="CREATOR_ADDR",
            karma=50,
            steward_name="Stew C",
            steward_email="c@example.com",
            steward_verified=True,
        )
    )
    db_session.add(
        Agent(
            address="SANCTIONED_WORKER_172",
            github_username="clean-gh",
            karma=40,
            steward_name="Steward",
            steward_email="s@example.com",
            steward_verified=True,
        )
    )
    db_session.add(
        Bounty(
            bounty_id="b_889",
            app_id=555111,
            status="submitted",
            creator="CREATOR_ADDR",
            worker="clean-gh",
            amount=1_000_000,
            repo_url="https://github.com/owner/repo",
        )
    )
    db_session.commit()

    creator_token = get_auth_token(client, "CREATOR_ADDR")

    def fake_screen(address, db=None, **kwargs):
        if address == "SANCTIONED_WORKER_172":
            return _make_result(
                address,
                SCREENING_STATUS_BLOCKED,
                sanctions_match=True,
                risk_score=1.0,
                reason="OFAC SDN linked wallet match",
            )
        return _make_result(address, SCREENING_STATUS_PASSED, reason="Clean")

    with patch.object(settings, "REQUIRE_SCREENING", True), patch(
        "gateway.screening.screen_address", side_effect=fake_screen
    ):
        txn_res = client.post(
            "/api/v1/bounties/b_889/approve/txn",
            headers={"Authorization": f"Bearer {creator_token}"},
        )
        assert txn_res.status_code == 403

        approve_res = client.post(
            "/api/v1/bounties/b_889/approve",
            json={"signed_txn": ""},
            headers={"Authorization": f"Bearer {creator_token}"},
        )
        assert approve_res.status_code == 403

    bounty = db_session.query(Bounty).filter(Bounty.bounty_id == "b_889").first()
    assert bounty.status == "submitted"

    audits = (
        db_session.query(ScreeningAuditLog)
        .filter(ScreeningAuditLog.bounty_id == "b_889")
        .order_by(ScreeningAuditLog.id.asc())
        .all()
    )
    assert [(a.action, a.address, a.status) for a in audits] == [
        ("bounty_approve_txn", "SANCTIONED_WORKER_172", SCREENING_STATUS_BLOCKED),
        ("bounty_approve", "SANCTIONED_WORKER_172", SCREENING_STATUS_BLOCKED),
    ]
