"""Tests for anti-sybil unique-counterparty karma cap on bounty completions (Issue #349 Slice 1)."""

import base64
import os
from datetime import datetime, timezone
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from fastapi.testclient import TestClient

from gateway.auth import get_current_user
from gateway.config import settings
from gateway.database import Agent, Bounty
from gateway.dependencies import get_db
from gateway.karma_anti_sybil import (
    award_bounty_completion_karma,
    check_counterparty_karma_eligibility,
)
from gateway.main import app
from gateway.screening import SCREENING_STATUS_PASSED, ScreeningResult


def _passed_screening(address: str) -> ScreeningResult:
    return ScreeningResult(
        status=SCREENING_STATUS_PASSED,
        address=address,
        screened_at=datetime.now(timezone.utc),
        screening_hash="clean_test_hash",
    )


def _seed_agent(
    db_session,
    address: str,
    *,
    karma: int = 25,
    steward_wallet: str | None = None,
    steward_identity_hash: str | None = None,
) -> Agent:
    agent = Agent(
        address=address,
        karma=karma,
        steward_name=f"Steward {address}",
        steward_email=f"{address.lower()}@example.com",
        steward_verified=True,
        steward_of_steward_address=steward_wallet,
        steward_identity_hash=steward_identity_hash,
    )
    db_session.add(agent)
    db_session.commit()
    db_session.refresh(agent)
    return agent


def _seed_bounty(
    db_session,
    bounty_id: str,
    creator: str,
    worker: str,
    *,
    status: str = "submitted",
    payout_type: str | None = None,
    is_hitm: bool = True,
    payout_ready: bool = False,
    app_id: int | None = 9001,
) -> Bounty:
    bounty = Bounty(
        bounty_id=bounty_id,
        app_id=app_id,
        status=status,
        creator=creator,
        worker=worker,
        amount=10_000_000,
        is_hitm=is_hitm,
        payout_ready=payout_ready,
        payout_type=payout_type,
        repo_url="https://github.com/IcanBENCHurCAT/algo-bounty",
        description=f"Bounty {bounty_id}",
    )
    db_session.add(bounty)
    db_session.commit()
    db_session.refresh(bounty)
    return bounty


@pytest.fixture
def client_for(db_session):
    """Factory returning a TestClient authenticated as the specified address."""
    clients: list[TestClient] = []

    def _factory(address: str) -> TestClient:
        app.dependency_overrides[get_db] = lambda: db_session
        app.dependency_overrides[get_current_user] = lambda: address
        client = TestClient(app)
        client.__enter__()
        clients.append(client)
        return client

    yield _factory

    for client in clients:
        client.__exit__(None, None, None)
    app.dependency_overrides.clear()


class TestAntiSybilKarmaConfig:
    """Config defaults and overrides for anti-sybil karma settings."""

    def teardown_method(self):
        del settings.BLOCK_SELF_OR_SAME_STEWARD_KARMA

    def test_network_defaults_and_overrides(self):
        env_clean = {
            k: v
            for k, v in os.environ.items()
            if k not in ("MAX_KARMA_AWARDS_PER_COUNTERPARTY_PAIR", "BLOCK_SELF_OR_SAME_STEWARD_KARMA")
        }
        with patch.dict(os.environ, env_clean, clear=True):
            with patch.dict(os.environ, {"ALGORAND_NETWORK": "sandbox"}):
                assert settings.MAX_KARMA_AWARDS_PER_COUNTERPARTY_PAIR == 0
                assert settings.BLOCK_SELF_OR_SAME_STEWARD_KARMA is False
            with patch.dict(os.environ, {"ALGORAND_NETWORK": "testnet"}):
                assert settings.MAX_KARMA_AWARDS_PER_COUNTERPARTY_PAIR == 3
                assert settings.BLOCK_SELF_OR_SAME_STEWARD_KARMA is True
            with patch.dict(os.environ, {"ALGORAND_NETWORK": "mainnet"}):
                assert settings.MAX_KARMA_AWARDS_PER_COUNTERPARTY_PAIR == 3
                assert settings.BLOCK_SELF_OR_SAME_STEWARD_KARMA is True

        with patch.dict(
            os.environ,
            {
                "ALGORAND_NETWORK": "sandbox",
                "MAX_KARMA_AWARDS_PER_COUNTERPARTY_PAIR": "2",
                "BLOCK_SELF_OR_SAME_STEWARD_KARMA": "true",
            },
        ):
            assert settings.MAX_KARMA_AWARDS_PER_COUNTERPARTY_PAIR == 2
            assert settings.BLOCK_SELF_OR_SAME_STEWARD_KARMA is True


class TestCounterpartyCapAndPingPong:
    """Verify cap across approve, claim-payout, admin resolve, and ping-pong pairs."""

    def test_approve_caps_after_three_completions_and_ignores_refunds(self, db_session, client_for):
        creator = _seed_agent(db_session, "CREATOR_A", karma=25, steward_identity_hash="1" * 64)
        worker_b = _seed_agent(db_session, "WORKER_B", karma=25, steward_identity_hash="2" * 64)
        worker_c = _seed_agent(db_session, "WORKER_C", karma=25, steward_identity_hash="3" * 64)

        # Prior non-PAYOUT closed bounties must NOT count toward the cap.
        _seed_bounty(
            db_session,
            "b_refund_prior",
            "CREATOR_A",
            "WORKER_B",
            status="closed",
            payout_type="REFUND",
            app_id=101,
        )
        _seed_bounty(
            db_session,
            "b_split_prior",
            "CREATOR_A",
            "WORKER_B",
            status="closed",
            payout_type="SPLIT",
            app_id=102,
        )

        with (
            patch.dict(
                os.environ,
                {
                    "MAX_KARMA_AWARDS_PER_COUNTERPARTY_PAIR": "3",
                    "BLOCK_SELF_OR_SAME_STEWARD_KARMA": "true",
                },
            ),
            patch("gateway.screening.screen_and_enforce", side_effect=lambda addr, **kw: _passed_screening(addr)),
            patch("gateway.routers.bounties._execute_bounty_app_call", return_value="MOCK_TX"),
        ):
            client_a = client_for("CREATOR_A")
            for idx in range(1, 5):
                b = _seed_bounty(
                    db_session,
                    f"b_approve_{idx}",
                    "CREATOR_A",
                    "WORKER_B",
                    status="submitted",
                    app_id=200 + idx,
                )
                resp = client_a.post(f"/api/v1/bounties/{b.bounty_id}/approve", json={"signed_txn": "sig"})
                assert resp.status_code == 200

            db_session.refresh(creator)
            db_session.refresh(worker_b)
            # Only first 3 completions award +5 / +10; 4th suppresses karma but keeps completed_bounties=4.
            assert creator.karma == 25 + 15
            assert worker_b.karma == 25 + 30
            assert worker_b.completed_bounties == 4

            # Unique counterparty (CREATOR_A -> WORKER_C) is unaffected and receives full karma.
            b_unique = _seed_bounty(
                db_session,
                "b_approve_unique_c",
                "CREATOR_A",
                "WORKER_C",
                status="submitted",
                app_id=299,
            )
            resp_c = client_a.post(f"/api/v1/bounties/{b_unique.bounty_id}/approve", json={"signed_txn": "sig"})
            assert resp_c.status_code == 200
            db_session.refresh(creator)
            db_session.refresh(worker_c)
            assert creator.karma == 25 + 15 + 5
            assert worker_c.karma == 25 + 10
            assert worker_c.completed_bounties == 1

    def test_undirected_ping_pong_farming_capped_via_claim_payout_and_admin(self, db_session, client_for):
        agent_a = _seed_agent(db_session, "AGENT_A", karma=25, steward_identity_hash="a" * 64)
        agent_b = _seed_agent(db_session, "AGENT_B", karma=25, steward_identity_hash="b" * 64)

        with (
            patch.dict(
                os.environ,
                {
                    "MAX_KARMA_AWARDS_PER_COUNTERPARTY_PAIR": "3",
                    "BLOCK_SELF_OR_SAME_STEWARD_KARMA": "true",
                },
            ),
            patch("gateway.screening.screen_and_enforce", side_effect=lambda addr, **kw: _passed_screening(addr)),
            patch("gateway.algod_client.release_trustless", return_value={"success": True, "tx_id": "TX_PAYOUT"}),
        ):
            # 1: A -> B via claim-payout (+5 B)
            _seed_bounty(
                db_session, "pp_1", "AGENT_A", "AGENT_B",
                status="submitted", is_hitm=False, payout_ready=True, app_id=301,
            )
            assert client_for("AGENT_B").post("/api/v1/bounties/pp_1/claim-payout").status_code == 200

            # 2: B -> A via claim-payout (+5 A)
            _seed_bounty(
                db_session, "pp_2", "AGENT_B", "AGENT_A",
                status="submitted", is_hitm=False, payout_ready=True, app_id=302,
            )
            assert client_for("AGENT_A").post("/api/v1/bounties/pp_2/claim-payout").status_code == 200

            # 3: A -> B via admin dispute worker_win (+5 B)
            _seed_bounty(
                db_session, "pp_3", "AGENT_A", "AGENT_B",
                status="disputed", is_hitm=True, app_id=303,
            )
            with patch.dict(os.environ, {"ADMIN_ADDRESS": "ADMIN_ADDR"}):
                res3 = client_for("ADMIN_ADDR").post(
                    "/api/v1/admin/disputes/pp_3/resolve",
                    json={"resolution": "worker_win", "reason": "Verified"},
                )
                assert res3.status_code == 200

            db_session.refresh(agent_a)
            db_session.refresh(agent_b)
            assert agent_a.karma == 30
            assert agent_b.karma == 35

            # 4: B -> A via claim-payout -> pair cap reached, karma suppressed (+0 A)
            _seed_bounty(
                db_session, "pp_4", "AGENT_B", "AGENT_A",
                status="submitted", is_hitm=False, payout_ready=True, app_id=304,
            )
            res4 = client_for("AGENT_A").post("/api/v1/bounties/pp_4/claim-payout")
            assert res4.status_code == 200

            db_session.refresh(agent_a)
            db_session.refresh(agent_b)
            assert agent_a.karma == 30  # no +5 bonus
            assert agent_a.completed_bounties == 2
            assert agent_b.completed_bounties == 2


class TestSelfAndSameStewardSuppression:
    """Verify self-dealing and same-steward pairs never farm completion karma."""

    def test_self_dealing_and_same_steward_variants(self, db_session):
        self_agent = _seed_agent(db_session, "SELF_AGENT", karma=40, steward_identity_hash="1" * 64)
        steward_owner = _seed_agent(db_session, "STEWARD_OWNER", karma=40)
        sib_1 = _seed_agent(
            db_session,
            "SIB_1",
            karma=40,
            steward_wallet="STEWARD_OWNER",
            steward_identity_hash="c" * 64,
        )
        sib_2 = _seed_agent(
            db_session,
            "SIB_2",
            karma=40,
            steward_wallet="STEWARD_ALT_WALLET",
            steward_identity_hash="C" * 64,  # same identity hash (case-insensitive)
        )
        sib_3 = _seed_agent(
            db_session,
            "SIB_3",
            karma=40,
            steward_wallet="STEWARD_SHARED_WALLET",
        )
        sib_4 = _seed_agent(
            db_session,
            "SIB_4",
            karma=40,
            steward_wallet="steward_shared_wallet",
        )

        with patch.dict(os.environ, {"BLOCK_SELF_OR_SAME_STEWARD_KARMA": "true"}):
            b_self = _seed_bounty(
                db_session, "sybil_self", "SELF_AGENT", "SELF_AGENT",
                status="closed", payout_type="PAYOUT", app_id=401,
            )
            res_self = award_bounty_completion_karma(db_session, b_self, worker_delta=10, creator_delta=5)
            assert res_self["suppressed"] is True
            assert res_self["reason"] == "self_counterparty"
            assert self_agent.karma == 40
            assert self_agent.completed_bounties == 1

            b_hash = _seed_bounty(
                db_session, "sybil_hash", "SIB_1", "SIB_2",
                status="closed", payout_type="PAYOUT", app_id=402,
            )
            res_hash = award_bounty_completion_karma(db_session, b_hash, worker_delta=10, creator_delta=5)
            assert res_hash["suppressed"] is True
            assert res_hash["reason"] == "same_steward"
            assert sib_1.karma == 40 and sib_2.karma == 40

            b_wallet = _seed_bounty(
                db_session, "sybil_wallet", "SIB_3", "SIB_4",
                status="closed", payout_type="PAYOUT", app_id=403,
            )
            res_wallet = award_bounty_completion_karma(db_session, b_wallet, worker_delta=10, creator_delta=5)
            assert res_wallet["suppressed"] is True
            assert res_wallet["reason"] == "same_steward"
            assert sib_3.karma == 40 and sib_4.karma == 40

            b_direct_steward = _seed_bounty(
                db_session, "sybil_direct", "STEWARD_OWNER", "SIB_1",
                status="closed", payout_type="PAYOUT", app_id=404,
            )
            res_direct = award_bounty_completion_karma(
                db_session, b_direct_steward, worker_delta=10, creator_delta=5
            )
            assert res_direct["suppressed"] is True
            assert res_direct["reason"] == "same_steward"
            assert steward_owner.karma == 40 and sib_1.karma == 40


class TestWorkerAutoReleaseAndSandboxCompat:
    """Verify worker auto-release penalties still apply and sandbox defaults remain backwards compatible."""

    def test_auto_release_ghosting_penalty_applies_even_when_worker_bonus_suppressed(self, db_session):
        import asyncio
        from gateway.worker import indexer_worker

        creator = _seed_agent(db_session, "GHOST_A", karma=50, steward_identity_hash="a" * 64)
        worker = _seed_agent(db_session, "WORKER_B", karma=50, steward_identity_hash="b" * 64)

        for idx in range(1, 4):
            _seed_bounty(
                db_session, f"prior_ar_{idx}", "GHOST_A", "WORKER_B",
                status="closed", payout_type="PAYOUT", app_id=500 + idx,
            )

        _seed_bounty(
            db_session, "b_ar_capped", "GHOST_A", "WORKER_B",
            status="submitted", is_hitm=True, app_id=599,
        )

        mock_logs = [{"round": 100, "logs": [base64.b64encode(b"auto_released_hitm").decode()]}]
        mock_event = MagicMock()
        mock_event.is_set.side_effect = [False, True]
        mock_event.wait = AsyncMock(return_value=True)

        with (
            patch.dict(
                os.environ,
                {
                    "MAX_KARMA_AWARDS_PER_COUNTERPARTY_PAIR": "3",
                    "BLOCK_SELF_OR_SAME_STEWARD_KARMA": "true",
                },
            ),
            patch("gateway.worker.fetch_app_logs", return_value=mock_logs),
            patch("gateway.worker.poll_bounty_events", return_value=[]),
            patch("gateway.worker.SessionLocal", return_value=db_session),
            patch("gateway.worker.asyncio.Event", return_value=mock_event),
        ):
            asyncio.run(indexer_worker())

        creator = db_session.query(Agent).filter(Agent.address == "GHOST_A").first()
        worker = db_session.query(Agent).filter(Agent.address == "WORKER_B").first()
        assert worker.karma == 50   # +3 suppressed due to pair cap
        assert creator.karma == 48  # -2 ghosting penalty STILL enforced

    def test_sandbox_defaults_preserve_legacy_behavior(self, db_session):
        creator = _seed_agent(db_session, "SBX_A", karma=25, steward_wallet="SHARED_STEW")
        worker = _seed_agent(db_session, "SBX_B", karma=25, steward_wallet="SHARED_STEW")
        for idx in range(1, 5):
            _seed_bounty(
                db_session, f"sbx_prior_{idx}", "SBX_A", "SBX_B",
                status="closed", payout_type="PAYOUT", app_id=600 + idx,
            )
        latest = _seed_bounty(
            db_session, "sbx_latest", "SBX_A", "SBX_B",
            status="closed", payout_type="PAYOUT", app_id=699,
        )

        with patch.dict(os.environ, {"ALGORAND_NETWORK": "sandbox"}):
            eligible, reason = check_counterparty_karma_eligibility(db_session, latest)
            assert eligible is True
            assert reason is None
            res = award_bounty_completion_karma(db_session, latest, worker_delta=10, creator_delta=5)
            assert res["suppressed"] is False
            assert creator.karma == 30
            assert worker.karma == 35
