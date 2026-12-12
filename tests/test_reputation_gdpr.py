"""Tests for GDPR Art. 22 reputation breakdown, creator/worker split, decay, and appeals (Issue #350 Slice 1a)."""

from __future__ import annotations

import os
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

import pytest

from gateway.config import settings
from gateway.database import AccountQuarantine, Agent, Bounty
from gateway.reputation import compute_decay_weight, compute_reputation_breakdown
from tests.conftest import get_auth_token


def _seed_agent(
    db_session,
    address: str,
    *,
    karma: int = 25,
    steward_revoked: bool = False,
    steward_revocation_reason: str | None = None,
) -> Agent:
    agent = Agent(
        address=address,
        karma=karma,
        steward_name=f"Steward {address}",
        steward_email=f"{address.lower()}@example.com",
        steward_verified=True,
        steward_revoked=steward_revoked,
        steward_revocation_reason=steward_revocation_reason,
    )
    db_session.add(agent)
    db_session.commit()
    db_session.refresh(agent)
    return agent


def _seed_bounty(
    db_session,
    bounty_id: str,
    creator: str,
    worker: str | None,
    *,
    status: str = "closed",
    payout_type: str | None = "PAYOUT",
    rejection_count: int = 0,
    created_at: datetime | None = None,
    app_id: int | None = None,
) -> Bounty:
    bounty = Bounty(
        bounty_id=bounty_id,
        app_id=app_id,
        status=status,
        creator=creator,
        worker=worker,
        amount=10_000_000,
        payout_type=payout_type,
        rejection_count=rejection_count,
        repo_url="https://github.com/IcanBENCHurCAT/algo-bounty",
        description=f"Bounty {bounty_id}",
        created_at=created_at or datetime.now(timezone.utc),
    )
    db_session.add(bounty)
    db_session.commit()
    db_session.refresh(bounty)
    return bounty


class TestDecayMathAndConfig:
    def test_exponential_decay_and_rolling_window(self):
        now = datetime(2026, 12, 12, 12, 0, 0, tzinfo=timezone.utc)
        assert compute_decay_weight(now, now, half_life_days=90, window_days=365) == 1.0
        assert compute_decay_weight(
            now - timedelta(days=90), now, half_life_days=90, window_days=365
        ) == pytest.approx(0.5, rel=1e-4)
        assert compute_decay_weight(
            now - timedelta(days=180), now, half_life_days=90, window_days=365
        ) == pytest.approx(0.25, rel=1e-4)
        assert (
            compute_decay_weight(
                now - timedelta(days=366), now, half_life_days=90, window_days=365
            )
            == 0.0
        )
        # Naive datetime is normalized safely as UTC
        naive_90 = datetime(2026, 9, 13, 12, 0, 0)
        assert compute_decay_weight(
            naive_90, now, half_life_days=90, window_days=365
        ) == pytest.approx(0.5, rel=1e-4)

    def test_config_defaults_and_env_overrides(self):
        env_clean = {
            k: v
            for k, v in os.environ.items()
            if k
            not in (
                "KARMA_DECAY_HALF_LIFE_DAYS",
                "KARMA_DECAY_WINDOW_DAYS",
                "KARMA_DECAY_BASELINE",
                "REPUTATION_APPEAL_SLA_HOURS",
            )
        }
        with patch.dict(os.environ, env_clean, clear=True):
            assert settings.KARMA_DECAY_HALF_LIFE_DAYS == 90
            assert settings.KARMA_DECAY_WINDOW_DAYS == 365
            assert settings.KARMA_DECAY_BASELINE == 25
            assert settings.REPUTATION_APPEAL_SLA_HOURS == 72

        with patch.dict(
            os.environ,
            {
                "KARMA_DECAY_HALF_LIFE_DAYS": "30",
                "KARMA_DECAY_WINDOW_DAYS": "180",
                "KARMA_DECAY_BASELINE": "10",
                "REPUTATION_APPEAL_SLA_HOURS": "48",
            },
        ):
            assert settings.KARMA_DECAY_HALF_LIFE_DAYS == 30
            assert settings.KARMA_DECAY_WINDOW_DAYS == 180
            assert settings.KARMA_DECAY_BASELINE == 10
            assert settings.REPUTATION_APPEAL_SLA_HOURS == 48


class TestCreatorWorkerSplitAndBreakdown:
    def test_creator_and_worker_metrics_separated_with_decay_and_penalties(self, db_session):
        now = datetime(2026, 12, 12, 12, 0, 0, tzinfo=timezone.utc)
        dual_agent = _seed_agent(db_session, "DUAL_AGENT", karma=65)
        other_worker = _seed_agent(db_session, "OTHER_WORKER", karma=25)
        other_creator = _seed_agent(db_session, "OTHER_CREATOR", karma=25)

        # Worker bounties: 1 fresh payout (+10 * 1.0 = +10), 1 90-day-old payout (+10 * 0.5 = +5),
        # 1 expired-window (400 days ago -> weight 0.0)
        _seed_bounty(
            db_session,
            "w_fresh",
            other_creator.address,
            dual_agent.address,
            payout_type="PAYOUT",
            rejection_count=1,
            created_at=now,
            app_id=1,
        )
        _seed_bounty(
            db_session,
            "w_half",
            other_creator.address,
            dual_agent.address,
            payout_type="PAYOUT",
            created_at=now - timedelta(days=90),
            app_id=2,
        )
        _seed_bounty(
            db_session,
            "w_old",
            other_creator.address,
            dual_agent.address,
            payout_type="REFUND",
            created_at=now - timedelta(days=400),
            app_id=3,
        )

        # Creator bounties: 1 fresh payout (+5 * 1.0 = +5), 1 fresh split (-2 * 1.0 = -2)
        _seed_bounty(
            db_session,
            "c_paid",
            dual_agent.address,
            other_worker.address,
            payout_type="PAYOUT",
            created_at=now,
            app_id=4,
        )
        _seed_bounty(
            db_session,
            "c_split",
            dual_agent.address,
            other_worker.address,
            payout_type="SPLIT",
            created_at=now,
            app_id=5,
        )

        # Add an active quarantine (-10 penalty)
        db_session.add(
            AccountQuarantine(
                address=dual_agent.address,
                reason="review",
                expires_at=now + timedelta(days=7),
                status="active",
            )
        )
        db_session.commit()

        breakdown = compute_reputation_breakdown(db_session, dual_agent, now=now)
        assert breakdown["raw_karma"] == 65
        assert breakdown["worker_metrics"]["claimed_bounties"] == 3
        assert breakdown["worker_metrics"]["completed_bounties"] == 2
        assert breakdown["worker_metrics"]["disputes_lost"] == 1
        assert breakdown["worker_metrics"]["total_rejections"] == 1
        assert breakdown["worker_metrics"]["decayed_completion_score"] == 15.0

        assert breakdown["creator_metrics"]["created_bounties"] == 2
        assert breakdown["creator_metrics"]["paid_bounties"] == 1
        assert breakdown["creator_metrics"]["splits"] == 1
        assert breakdown["creator_metrics"]["decayed_reliability_score"] == 3.0

        # baseline(25) + worker(15) + creator(3) - quarantine(10) = 33.0
        assert breakdown["effective_karma"] == 33.0
        assert breakdown["gdpr_rights"]["article"] == "GDPR Art. 22"
        assert breakdown["gdpr_rights"]["human_review_available"] is True
        categories = {f["category"] for f in breakdown["factors"]}
        assert {"baseline", "worker_quality", "creator_reliability", "quarantine_penalty"} <= categories


class TestReputationEndpointsAndGdprAppeals:
    def test_public_and_me_reputation_endpoints(self, client, db_session):
        agent = _seed_agent(db_session, "REP_AGENT_1", karma=40)
        token = get_auth_token(client, agent.address)

        r_public = client.get(f"/api/v1/agents/{agent.address}/reputation")
        assert r_public.status_code == 200
        body = r_public.json()
        assert body["address"] == agent.address
        assert body["raw_karma"] == 40
        assert body["effective_karma"] == 25.0

        r_me = client.get(
            "/api/v1/agents/me/reputation",
            headers={"Authorization": f"Bearer {token}"},
        )
        assert r_me.status_code == 200
        assert r_me.json()["address"] == agent.address

        assert client.get("/api/v1/agents/UNKNOWN_ADDR/reputation").status_code == 404

    def test_gdpr_appeal_submit_list_and_admin_resolution(self, client, db_session):
        agent_a = _seed_agent(db_session, "APPEAL_AGENT_A", karma=25)
        agent_b = _seed_agent(db_session, "APPEAL_AGENT_B", karma=30)
        admin = _seed_agent(db_session, "ADMIN_REVIEWER", karma=100)
        bounty = _seed_bounty(
            db_session,
            "b_appeal_1",
            agent_b.address,
            agent_a.address,
            payout_type="REFUND",
            app_id=901,
        )

        token_a = get_auth_token(client, agent_a.address)
        token_b = get_auth_token(client, agent_b.address)
        token_admin = get_auth_token(client, admin.address)

        # Validation: empty reason or unknown factor/bounty rejected
        bad_reason = client.post(
            "/api/v1/agents/me/reputation/appeals",
            json={"reason": "   "},
            headers={"Authorization": f"Bearer {token_a}"},
        )
        assert bad_reason.status_code == 400

        bad_factor = client.post(
            "/api/v1/agents/me/reputation/appeals",
            json={"contested_factor": "bogus", "reason": "Contesting"},
            headers={"Authorization": f"Bearer {token_a}"},
        )
        assert bad_factor.status_code == 400

        # Valid appeal submission
        create_res = client.post(
            "/api/v1/agents/me/reputation/appeals",
            json={
                "bounty_id": bounty.bounty_id,
                "contested_factor": "worker_quality",
                "reason": "Automated dispute refund misclassified upstream outage.",
                "evidence": "https://github.com/IcanBENCHurCAT/algo-bounty/issues/350",
            },
            headers={"Authorization": f"Bearer {token_a}"},
        )
        assert create_res.status_code == 201
        created = create_res.json()
        assert created["status"] == "open"
        assert created["agent_address"] == agent_a.address
        assert created["bounty_id"] == bounty.bounty_id
        appeal_id = created["id"]

        # Agent A sees their appeal; Agent B sees none
        list_a = client.get(
            "/api/v1/agents/me/reputation/appeals",
            headers={"Authorization": f"Bearer {token_a}"},
        )
        assert list_a.status_code == 200
        assert list_a.json()["total"] == 1

        list_b = client.get(
            "/api/v1/agents/me/reputation/appeals",
            headers={"Authorization": f"Bearer {token_b}"},
        )
        assert list_b.status_code == 200
        assert list_b.json()["total"] == 0

        with patch.dict(os.environ, {"ADMIN_ADDRESS": admin.address}):
            # Non-admin blocked from admin appeal endpoints
            assert (
                client.get(
                    "/api/v1/admin/reputation/appeals",
                    headers={"Authorization": f"Bearer {token_a}"},
                ).status_code
                == 403
            )

            admin_list = client.get(
                "/api/v1/admin/reputation/appeals?status=open",
                headers={"Authorization": f"Bearer {token_admin}"},
            )
            assert admin_list.status_code == 200
            assert admin_list.json()["total"] == 1

            # Resolve with +10 karma adjustment
            resolve_res = client.post(
                f"/api/v1/admin/reputation/appeals/{appeal_id}/resolve",
                json={
                    "action": "adjust",
                    "karma_adjustment": 10,
                    "resolution_note": "Confirmed upstream outage; restored +10 karma.",
                },
                headers={"Authorization": f"Bearer {token_admin}"},
            )
            assert resolve_res.status_code == 200
            resolved_body = resolve_res.json()
            assert resolved_body["appeal"]["status"] == "adjusted"
            assert resolved_body["appeal"]["resolved_by"] == admin.address
            assert resolved_body["agent_karma"] == 35

            # Double resolution blocked
            second_try = client.post(
                f"/api/v1/admin/reputation/appeals/{appeal_id}/resolve",
                json={"action": "dismiss"},
                headers={"Authorization": f"Bearer {token_admin}"},
            )
            assert second_try.status_code == 400

        # Effective karma breakdown now reflects the human appeal adjustment
        after = client.get(f"/api/v1/agents/{agent_a.address}/reputation").json()
        assert after["raw_karma"] == 35
        assert any(f["name"] == "human_appeal_adjustment" for f in after["factors"])
