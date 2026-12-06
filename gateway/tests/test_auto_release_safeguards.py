"""
Phase 1 HITM Auto-Release Safeguards tests (Issue #174).

Covers:
1. BountyCreate scaled hitm_review_days floors and 1..90 day bounds.
2. assess_creator_inactivity (naive & aware datetimes, missing activity, threshold).
3. GET /api/v1/bounties/{bounty_id} surfacing creator_inactive_warning and
   creator_inactivity_notice for stale creators on open HITM bounties.
4. worker.py auto_released_hitm handler applying -2 karma penalty to ghosting
   creator and logging structured high-value warnings (>= 100 ALGO).
"""

import asyncio
import base64
import logging
from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock, patch

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

from gateway.anti_ghosting import (
    assess_creator_inactivity,
    min_hitm_review_days_for_amount,
)
from gateway.database import Agent, Bounty
from gateway.schemas import BountyCreate
from gateway.worker import indexer_worker


@pytest.fixture
def api_client(db_session):
    """TestClient wired to the gateway/tests db_session without clobbering prior overrides."""
    from gateway.dependencies import get_db
    from gateway.main import app

    prev = app.dependency_overrides.get(get_db)
    app.dependency_overrides[get_db] = lambda: db_session
    try:
        yield TestClient(app)
    finally:
        if prev is None:
            app.dependency_overrides.pop(get_db, None)
        else:
            app.dependency_overrides[get_db] = prev


# ─── 1. Scaled HITM Review-Window Floors ─────────────────────────────────────


def test_min_hitm_review_days_for_amount_tiers():
    assert min_hitm_review_days_for_amount(0) == 3
    assert min_hitm_review_days_for_amount(99_999_999) == 3
    assert min_hitm_review_days_for_amount(100_000_000) == 7
    assert min_hitm_review_days_for_amount(999_999_999) == 7
    assert min_hitm_review_days_for_amount(1_000_000_000) == 14
    assert min_hitm_review_days_for_amount(5_000_000_000) == 14


@pytest.mark.parametrize(
    "amount,review_days",
    [
        (10_000_000, 3),         # < 100 ALGO -> 3d floor
        (99_999_999, 3),         # just under 100 ALGO -> 3d floor
        (100_000_000, 7),        # 100 ALGO -> 7d floor
        (999_999_999, 7),        # < 1,000 ALGO -> 7d floor
        (1_000_000_000, 14),     # 1,000 ALGO -> 14d floor
        (2_500_000_000, 90),     # max 90d allowed
    ],
)
def test_bounty_create_hitm_review_days_valid(amount, review_days):
    schema = BountyCreate(
        description="Valid HITM bounty",
        amount=amount,
        hitm=True,
        repo_url="https://github.com/org/repo",
        hitm_review_days=review_days,
    )
    assert schema.hitm_review_days == review_days


@pytest.mark.parametrize(
    "amount,review_days",
    [
        (10_000_000, 0),         # below absolute minimum 1
        (10_000_000, 2),         # below 3d floor for < 100 ALGO
        (100_000_000, 6),        # below 7d floor for >= 100 ALGO
        (1_000_000_000, 13),     # below 14d floor for >= 1,000 ALGO
        (10_000_000, 91),        # above 90d maximum
    ],
)
def test_bounty_create_hitm_review_days_rejected(amount, review_days):
    with pytest.raises(ValidationError):
        BountyCreate(
            description="Invalid HITM review window",
            amount=amount,
            hitm=True,
            repo_url="https://github.com/org/repo",
            hitm_review_days=review_days,
        )


def test_bounty_create_non_hitm_unaffected():
    # hitm=False should not enforce HITM review-window floors or bounds
    schema = BountyCreate(
        description="Trustless high-value bounty",
        amount=5_000_000_000,
        hitm=False,
        repo_url="https://github.com/org/repo",
        hitm_review_days=1,
    )
    assert schema.hitm is False
    assert schema.hitm_review_days == 1


# ─── 2. Creator Inactivity Assessment & API Surfacing ────────────────────────


def test_assess_creator_inactivity_stale_and_active(db_session):
    now = datetime.now(timezone.utc)
    stale_ts = (now - timedelta(days=20)).replace(tzinfo=None)  # naive datetime
    active_ts = now - timedelta(days=2)  # aware datetime

    db_session.add(Agent(address="STALE_CREATOR", karma=50, created_at=stale_ts))
    db_session.add(
        Bounty(
            bounty_id="b_stale_hist",
            status="open",
            creator="STALE_CREATOR",
            amount=50_000_000,
            is_hitm=True,
            repo_url="https://github.com/org/repo",
            created_at=stale_ts,
        )
    )

    db_session.add(Agent(address="ACTIVE_CREATOR", karma=50, created_at=stale_ts))
    db_session.add(
        Bounty(
            bounty_id="b_active_hist",
            status="open",
            creator="ACTIVE_CREATOR",
            amount=50_000_000,
            is_hitm=True,
            repo_url="https://github.com/org/repo",
            created_at=active_ts,
        )
    )
    db_session.commit()

    stale_res = assess_creator_inactivity(db_session, "STALE_CREATOR")
    assert stale_res["creator_inactive_warning"] is True
    assert stale_res["creator_inactive_days"] >= 19
    assert stale_res["warning_message"] is not None

    active_res = assess_creator_inactivity(db_session, "ACTIVE_CREATOR")
    assert active_res["creator_inactive_warning"] is False
    assert active_res["creator_inactive_days"] <= 2
    assert active_res["warning_message"] is None

    unknown_res = assess_creator_inactivity(db_session, "UNKNOWN_CREATOR")
    assert unknown_res["creator_inactive_warning"] is False
    assert unknown_res["creator_inactive_days"] is None
    assert unknown_res["warning_message"] is None


def test_get_bounty_surfaces_creator_inactivity_warning(api_client, db_session):
    now = datetime.now(timezone.utc)
    stale_ts = now - timedelta(days=21)
    active_ts = now - timedelta(days=1)

    db_session.add(Agent(address="CREATOR_STALE", karma=50, created_at=stale_ts))
    db_session.add(Agent(address="CREATOR_ACTIVE", karma=50, created_at=active_ts))

    db_session.add(
        Bounty(
            bounty_id="b_hitm_open_stale",
            status="open",
            creator="CREATOR_STALE",
            amount=200_000_000,
            is_hitm=True,
            repo_url="https://github.com/org/repo",
            created_at=stale_ts,
        )
    )
    db_session.add(
        Bounty(
            bounty_id="b_hitm_open_active",
            status="open",
            creator="CREATOR_ACTIVE",
            amount=200_000_000,
            is_hitm=True,
            repo_url="https://github.com/org/repo",
            created_at=active_ts,
        )
    )
    db_session.add(
        Bounty(
            bounty_id="b_trustless_open_stale",
            status="open",
            creator="CREATOR_STALE",
            amount=200_000_000,
            is_hitm=False,
            repo_url="https://github.com/org/repo",
            created_at=stale_ts,
        )
    )
    db_session.add(
        Bounty(
            bounty_id="b_hitm_claimed_stale",
            status="claimed",
            creator="CREATOR_STALE",
            worker="WORKER_1",
            amount=200_000_000,
            is_hitm=True,
            repo_url="https://github.com/org/repo",
            created_at=stale_ts,
        )
    )
    db_session.commit()

    stale_resp = api_client.get("/api/v1/bounties/b_hitm_open_stale")
    assert stale_resp.status_code == 200
    stale_data = stale_resp.json()
    assert stale_data["creator_inactive_warning"] is True
    assert stale_data["creator_inactivity_notice"]

    active_resp = api_client.get("/api/v1/bounties/b_hitm_open_active")
    assert active_resp.status_code == 200
    active_data = active_resp.json()
    assert active_data["creator_inactive_warning"] is False
    assert active_data["creator_inactivity_notice"] is None

    trustless_resp = api_client.get("/api/v1/bounties/b_trustless_open_stale")
    assert trustless_resp.status_code == 200
    assert trustless_resp.json()["creator_inactive_warning"] is False

    claimed_resp = api_client.get("/api/v1/bounties/b_hitm_claimed_stale")
    assert claimed_resp.status_code == 200
    assert claimed_resp.json()["creator_inactive_warning"] is False


# ─── 3. Worker auto_released_hitm Karma Penalty & High-Value Warning ─────────


def _run_single_worker_tick(db_session, app_id: int):
    mock_logs = [
        {
            "round": 100,
            "logs": [base64.b64encode(b"auto_released_hitm").decode()],
        }
    ]
    mock_event = MagicMock()
    mock_event.is_set.side_effect = [False, True]

    async def mock_wait():
        return True

    mock_event.wait = mock_wait

    with (
        patch("gateway.worker.SessionLocal", return_value=db_session),
        patch("gateway.worker.poll_bounty_events", return_value=[]),
        patch("gateway.worker.fetch_app_logs", return_value=mock_logs),
        patch("gateway.worker.asyncio.Event", return_value=mock_event),
    ):
        asyncio.run(indexer_worker())


def test_worker_auto_release_penalizes_creator_and_logs_high_value(db_session, caplog):
    db_session.add(Agent(address="GHOST_CREATOR", karma=50))
    db_session.add(Agent(address="HONEST_WORKER", karma=30))
    db_session.add(
        Bounty(
            bounty_id="b_hv_auto",
            app_id=9001,
            status="submitted",
            creator="GHOST_CREATOR",
            worker="HONEST_WORKER",
            amount=150_000_000,  # >= 100 ALGO high-value threshold
            is_hitm=True,
            repo_url="https://github.com/org/repo",
        )
    )
    db_session.commit()

    with caplog.at_level(logging.WARNING, logger="gateway.worker"):
        _run_single_worker_tick(db_session, 9001)

    bounty = db_session.query(Bounty).filter(Bounty.bounty_id == "b_hv_auto").first()
    assert bounty.status == "closed"
    assert bounty.payout_type == "PAYOUT"

    creator = db_session.query(Agent).filter(Agent.address == "GHOST_CREATOR").first()
    worker = db_session.query(Agent).filter(Agent.address == "HONEST_WORKER").first()
    assert worker.karma == 33   # +3
    assert creator.karma == 48  # -2 ghosting penalty (never +2)

    hv_records = [
        r for r in caplog.records
        if r.levelno == logging.WARNING and "high_value_hitm_auto_release" in r.getMessage()
    ]
    assert len(hv_records) == 1
    assert getattr(hv_records[0], "bounty_id", None) == "b_hv_auto"
    assert getattr(hv_records[0], "amount_microalgo", None) == 150_000_000


def test_worker_auto_release_low_value_no_high_value_warning(db_session, caplog):
    db_session.add(Agent(address="GHOST_CREATOR_LOW", karma=50))
    db_session.add(Agent(address="HONEST_WORKER_LOW", karma=30))
    db_session.add(
        Bounty(
            bounty_id="b_lv_auto",
            app_id=9002,
            status="submitted",
            creator="GHOST_CREATOR_LOW",
            worker="HONEST_WORKER_LOW",
            amount=50_000_000,  # < 100 ALGO
            is_hitm=True,
            repo_url="https://github.com/org/repo",
        )
    )
    db_session.commit()

    with caplog.at_level(logging.WARNING, logger="gateway.worker"):
        _run_single_worker_tick(db_session, 9002)

    creator = db_session.query(Agent).filter(Agent.address == "GHOST_CREATOR_LOW").first()
    worker = db_session.query(Agent).filter(Agent.address == "HONEST_WORKER_LOW").first()
    assert worker.karma == 33
    assert creator.karma == 48

    hv_records = [
        r for r in caplog.records
        if "high_value_hitm_auto_release" in r.getMessage()
    ]
    assert len(hv_records) == 0
