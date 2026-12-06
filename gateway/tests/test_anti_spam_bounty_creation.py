"""
Tests for Phase 1 gateway anti-spam guards on bounty creation (Issue #166).

Covers:
1. Dynamic Config properties for MIN_BOUNTY_AMOUNT_MICROALGO,
   MAX_OPEN_BOUNTIES_PER_CREATOR, and ANTI_SPAM_HIGH_KARMA_EXEMPT_THRESHOLD.
2. Rejecting amount <= 0 with HTTP 400 in all networks.
3. Enforcing the 10 ALGO (10_000_000 microALGO) default floor on testnet/mainnet
   while keeping sandbox unrestricted by default (0) unless overridden via env.
4. Enforcing MAX_OPEN_BOUNTIES_PER_CREATOR with HTTP 429 for low-karma creators,
   allowing creation again after completed/cancelled transitions, excluding
   self when updating a pending bounty by bounty_id, and exempting high-karma
   creators (karma >= ANTI_SPAM_HIGH_KARMA_EXEMPT_THRESHOLD).
"""

from datetime import datetime, timezone
from unittest.mock import patch
import pytest
from fastapi.testclient import TestClient

from gateway.auth import get_current_user
from gateway.config import settings
from gateway.database import Agent, Bounty
from gateway.dependencies import get_db
from gateway.main import app
from gateway.screening import SCREENING_STATUS_PASSED, ScreeningResult


def _make_passed_screening(address: str) -> ScreeningResult:
    return ScreeningResult(
        status=SCREENING_STATUS_PASSED,
        address=address,
        screened_at=datetime.now(timezone.utc),
        screening_hash="test_clean_hash_123456",
    )


def _bounty_payload(amount: int, **extra) -> dict:
    payload = {
        "description": "Anti-spam test bounty",
        "amount": amount,
        "asset_id": 0,
        "repo_url": "https://github.com/IcanBENCHurCAT/algo-bounty",
        "karma_requirement": 0,
    }
    payload.update(extra)
    return payload


def _seed_agent(db_session, address: str, karma: int) -> Agent:
    agent = db_session.query(Agent).filter(Agent.address == address).first()
    if not agent:
        agent = Agent(
            address=address,
            karma=karma,
            steward_name="Steward Test",
            steward_email="steward@example.com",
            steward_verified=True,
        )
        db_session.add(agent)
    else:
        agent.karma = karma
        agent.steward_name = "Steward Test"
        agent.steward_email = "steward@example.com"
        agent.steward_verified = True
    db_session.commit()
    return agent


@pytest.fixture(autouse=True)
def reset_rate_limit():
    from gateway.rate_limiter import _lock, _request_log

    with _lock:
        _request_log.clear()


@pytest.fixture
def low_karma_creator(db_session):
    return _seed_agent(db_session, "LOW_KARMA_CREATOR_ADDR", karma=25)


@pytest.fixture
def high_karma_creator(db_session):
    return _seed_agent(db_session, "HIGH_KARMA_CREATOR_ADDR", karma=50)


@pytest.fixture
def client_for(db_session):
    """Factory returning a TestClient authenticated as the given address."""
    def _build(address: str) -> TestClient:
        app.dependency_overrides[get_db] = lambda: db_session
        app.dependency_overrides[get_current_user] = lambda: address
        return TestClient(app)

    yield _build
    app.dependency_overrides.clear()


class TestAntiSpamConfig:
    def test_sandbox_defaults(self, monkeypatch):
        monkeypatch.setenv("ALGORAND_NETWORK", "sandbox")
        monkeypatch.delenv("MIN_BOUNTY_AMOUNT_MICROALGO", raising=False)
        monkeypatch.delenv("MAX_OPEN_BOUNTIES_PER_CREATOR", raising=False)
        monkeypatch.delenv("ANTI_SPAM_HIGH_KARMA_EXEMPT_THRESHOLD", raising=False)

        assert settings.MIN_BOUNTY_AMOUNT_MICROALGO == 0
        assert settings.MAX_OPEN_BOUNTIES_PER_CREATOR == 0
        assert settings.ANTI_SPAM_HIGH_KARMA_EXEMPT_THRESHOLD == 50

    @pytest.mark.parametrize("network", ["testnet", "mainnet"])
    def test_non_sandbox_defaults(self, monkeypatch, network):
        monkeypatch.setenv("ALGORAND_NETWORK", network)
        monkeypatch.delenv("MIN_BOUNTY_AMOUNT_MICROALGO", raising=False)
        monkeypatch.delenv("MAX_OPEN_BOUNTIES_PER_CREATOR", raising=False)
        monkeypatch.delenv("ANTI_SPAM_HIGH_KARMA_EXEMPT_THRESHOLD", raising=False)

        assert settings.MIN_BOUNTY_AMOUNT_MICROALGO == 10_000_000
        assert settings.MAX_OPEN_BOUNTIES_PER_CREATOR == 5
        assert settings.ANTI_SPAM_HIGH_KARMA_EXEMPT_THRESHOLD == 50

    def test_env_overrides_and_invalid_values(self, monkeypatch):
        monkeypatch.setenv("ALGORAND_NETWORK", "sandbox")
        monkeypatch.setenv("MIN_BOUNTY_AMOUNT_MICROALGO", "2500000")
        monkeypatch.setenv("MAX_OPEN_BOUNTIES_PER_CREATOR", "3")
        monkeypatch.setenv("ANTI_SPAM_HIGH_KARMA_EXEMPT_THRESHOLD", "75")

        assert settings.MIN_BOUNTY_AMOUNT_MICROALGO == 2_500_000
        assert settings.MAX_OPEN_BOUNTIES_PER_CREATOR == 3
        assert settings.ANTI_SPAM_HIGH_KARMA_EXEMPT_THRESHOLD == 75

        monkeypatch.setenv("MIN_BOUNTY_AMOUNT_MICROALGO", "-1")
        monkeypatch.setenv("MAX_OPEN_BOUNTIES_PER_CREATOR", "not_an_int")
        assert settings.MIN_BOUNTY_AMOUNT_MICROALGO == 0
        assert settings.MAX_OPEN_BOUNTIES_PER_CREATOR == 0


class TestBountyAmountFloor:
    @pytest.mark.parametrize("bad_amount", [0, -1, -500])
    def test_zero_or_negative_amount_rejected_with_400(
        self, client_for, db_session, low_karma_creator, bad_amount
    ):
        client = client_for(low_karma_creator.address)
        with patch("gateway.screening.screen_and_enforce") as mock_screen:
            resp = client.post("/api/v1/bounties", json=_bounty_payload(bad_amount))

        assert resp.status_code == 400
        assert resp.json()["detail"] == "Bounty amount must be greater than 0"
        mock_screen.assert_not_called()
        db_session.refresh(low_karma_creator)
        assert low_karma_creator.karma == 25

    def test_testnet_default_10_algo_floor(
        self, monkeypatch, client_for, db_session, low_karma_creator
    ):
        monkeypatch.setenv("ALGORAND_NETWORK", "testnet")
        monkeypatch.setenv("ADMIN_ADDRESS", "TEST_ADMIN_TREASURY_ADDR")
        monkeypatch.delenv("MIN_BOUNTY_AMOUNT_MICROALGO", raising=False)
        client = client_for(low_karma_creator.address)

        with patch("gateway.screening.screen_and_enforce") as mock_screen:
            below_resp = client.post("/api/v1/bounties", json=_bounty_payload(100_000))
        assert below_resp.status_code == 400
        assert "below minimum floor of 10000000 microALGO (10.00 ALGO)" in below_resp.json()["detail"]
        mock_screen.assert_not_called()

        with patch(
            "gateway.screening.screen_and_enforce",
            return_value=_make_passed_screening(low_karma_creator.address),
        ):
            ok_resp = client.post("/api/v1/bounties", json=_bounty_payload(10_000_000))
        assert ok_resp.status_code == 200
        assert ok_resp.json()["status"] == "open"

    def test_env_override_enforces_floor_in_sandbox(
        self, monkeypatch, client_for, low_karma_creator
    ):
        monkeypatch.setenv("ALGORAND_NETWORK", "sandbox")
        monkeypatch.setenv("MIN_BOUNTY_AMOUNT_MICROALGO", "5000000")
        client = client_for(low_karma_creator.address)

        below_resp = client.post("/api/v1/bounties", json=_bounty_payload(4_999_999))
        assert below_resp.status_code == 400
        assert "5000000 microALGO (5.00 ALGO)" in below_resp.json()["detail"]

        with patch(
            "gateway.screening.screen_and_enforce",
            return_value=_make_passed_screening(low_karma_creator.address),
        ):
            ok_resp = client.post("/api/v1/bounties", json=_bounty_payload(5_000_000))
        assert ok_resp.status_code == 200


class TestConcurrentOpenBountyCap:
    def test_low_karma_cap_enforced_and_recovers_after_close(
        self, monkeypatch, client_for, db_session, low_karma_creator
    ):
        monkeypatch.setenv("ALGORAND_NETWORK", "testnet")
        monkeypatch.setenv("ADMIN_ADDRESS", "TEST_ADMIN_TREASURY_ADDR")
        monkeypatch.delenv("MAX_OPEN_BOUNTIES_PER_CREATOR", raising=False)
        monkeypatch.delenv("MIN_BOUNTY_AMOUNT_MICROALGO", raising=False)
        client = client_for(low_karma_creator.address)

        # Seed 4 'open' and 1 'pending_funding' bounties (5 total == default testnet cap)
        for i in range(4):
            db_session.add(
                Bounty(
                    bounty_id=f"b_open_{i}",
                    status="open",
                    creator=low_karma_creator.address,
                    amount=10_000_000,
                    repo_url="https://github.com/IcanBENCHurCAT/algo-bounty",
                )
            )
        pending = Bounty(
            bounty_id="b_pending_4",
            status="pending_funding",
            creator=low_karma_creator.address,
            amount=10_000_000,
            repo_url="https://github.com/IcanBENCHurCAT/algo-bounty",
        )
        db_session.add(pending)
        db_session.commit()

        # 6th concurrent open bounty is rejected with HTTP 429 before screening/karma
        with patch("gateway.screening.screen_and_enforce") as mock_screen:
            resp = client.post("/api/v1/bounties", json=_bounty_payload(10_000_000))

        assert resp.status_code == 429
        assert "Concurrent open bounty limit (5) reached" in resp.json()["detail"]
        mock_screen.assert_not_called()
        db_session.refresh(low_karma_creator)
        assert low_karma_creator.karma == 25

        # Transition one bounty to 'completed' -> creator can create again
        first_bounty = db_session.query(Bounty).filter(Bounty.bounty_id == "b_open_0").first()
        first_bounty.status = "completed"
        db_session.commit()

        with patch(
            "gateway.screening.screen_and_enforce",
            return_value=_make_passed_screening(low_karma_creator.address),
        ):
            ok_resp = client.post("/api/v1/bounties", json=_bounty_payload(10_000_000))
        assert ok_resp.status_code == 200

        # Next one hits cap (5) again until another transitions to 'cancelled'
        resp_at_cap = client.post("/api/v1/bounties", json=_bounty_payload(10_000_000))
        assert resp_at_cap.status_code == 429

        second_bounty = db_session.query(Bounty).filter(Bounty.bounty_id == "b_open_1").first()
        second_bounty.status = "cancelled"
        db_session.commit()

        # Updating existing pending_funding bounty by bounty_id excludes itself from count
        with patch(
            "gateway.screening.screen_and_enforce",
            return_value=_make_passed_screening(low_karma_creator.address),
        ):
            update_resp = client.post(
                "/api/v1/bounties",
                json=_bounty_payload(10_000_000, bounty_id="b_pending_4"),
            )
        assert update_resp.status_code == 200
        assert update_resp.json()["bounty_id"] == "b_pending_4"

    def test_updating_pending_bounty_at_exact_cap_excludes_self(
        self, monkeypatch, client_for, db_session, low_karma_creator
    ):
        monkeypatch.setenv("ALGORAND_NETWORK", "sandbox")
        monkeypatch.setenv("MAX_OPEN_BOUNTIES_PER_CREATOR", "2")
        client = client_for(low_karma_creator.address)

        db_session.add(
            Bounty(
                bounty_id="b_cap_1",
                status="open",
                creator=low_karma_creator.address,
                amount=1000,
                repo_url="https://github.com/IcanBENCHurCAT/algo-bounty",
            )
        )
        db_session.add(
            Bounty(
                bounty_id="b_cap_pending",
                status="pending_funding",
                creator=low_karma_creator.address,
                amount=1000,
                repo_url="https://github.com/IcanBENCHurCAT/algo-bounty",
            )
        )
        db_session.commit()

        # Creating a brand new 3rd bounty is blocked
        blocked = client.post("/api/v1/bounties", json=_bounty_payload(1000))
        assert blocked.status_code == 429

        # Finalizing the existing pending_funding bounty succeeds because it excludes itself
        with patch(
            "gateway.screening.screen_and_enforce",
            return_value=_make_passed_screening(low_karma_creator.address),
        ):
            allowed = client.post(
                "/api/v1/bounties",
                json=_bounty_payload(1000, bounty_id="b_cap_pending"),
            )
        assert allowed.status_code == 200
        assert allowed.json()["bounty_id"] == "b_cap_pending"

    def test_high_karma_creator_is_exempt_from_open_cap(
        self, monkeypatch, client_for, db_session, high_karma_creator
    ):
        monkeypatch.setenv("ALGORAND_NETWORK", "testnet")
        monkeypatch.setenv("ADMIN_ADDRESS", "TEST_ADMIN_TREASURY_ADDR")
        monkeypatch.delenv("MAX_OPEN_BOUNTIES_PER_CREATOR", raising=False)
        client = client_for(high_karma_creator.address)

        for i in range(6):
            db_session.add(
                Bounty(
                    bounty_id=f"b_hk_{i}",
                    status="open",
                    creator=high_karma_creator.address,
                    amount=10_000_000,
                    repo_url="https://github.com/IcanBENCHurCAT/algo-bounty",
                )
            )
        db_session.commit()

        with patch(
            "gateway.screening.screen_and_enforce",
            return_value=_make_passed_screening(high_karma_creator.address),
        ):
            resp = client.post("/api/v1/bounties", json=_bounty_payload(10_000_000))

        assert resp.status_code == 200
        assert resp.json()["status"] == "open"
