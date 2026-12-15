"""Tests for Unified Agent Profile / Trust Score endpoint & aggregation (Issue #350 Slice 1b)."""

from __future__ import annotations

import json
import os
from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock, patch

import pytest

from gateway.database import (
    AccountQuarantine,
    Agent,
    Bounty,
    ReputationAppeal,
    ScreeningAuditLog,
    UserBlacklist,
)
from tests.conftest import get_auth_token


def _seed_agent(
    db_session,
    address: str,
    *,
    karma: int = 25,
    steward_verified: bool = False,
    has_vc: bool = False,
    steward_revoked: bool = False,
    steward_revocation_reason: str | None = None,
) -> Agent:
    now = datetime.now(timezone.utc)
    vc_json = (
        json.dumps(
            {
                "@context": ["https://www.w3.org/2018/credentials/v1"],
                "type": ["VerifiableCredential", "KYAStewardCredential"],
                "credentialSubject": {"walletAddress": f"STEWARD_{address}"},
            }
        )
        if has_vc
        else None
    )
    agent = Agent(
        address=address,
        karma=karma,
        steward_name=f"Steward {address}" if steward_verified else None,
        steward_email=f"private-{address.lower()}@example.com",
        steward_verified=steward_verified,
        steward_of_steward_address=f"STEWARD_{address}" if steward_verified else None,
        steward_identity_hash=("a" * 64) if has_vc else None,
        steward_vc=vc_json,
        steward_vc_verified_at=now if has_vc else None,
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
    worker: str,
    *,
    payout_type: str = "PAYOUT",
    app_id: int = 1,
) -> Bounty:
    bounty = Bounty(
        bounty_id=bounty_id,
        app_id=app_id,
        status="closed",
        creator=creator,
        worker=worker,
        amount=10_000_000,
        payout_type=payout_type,
        repo_url="https://github.com/IcanBENCHurCAT/algo-bounty",
        description=f"Bounty {bounty_id}",
        created_at=datetime.now(timezone.utc),
    )
    db_session.add(bounty)
    db_session.commit()
    return bounty


def _seed_screening(
    db_session,
    address: str,
    status: str,
    *,
    sanctions_match: bool = False,
    pep_match: bool = False,
    risk_score: float = 0.0,
    reason: str | None = None,
) -> ScreeningAuditLog:
    row = ScreeningAuditLog(
        address=address,
        action="bounty_create",
        status=status,
        sanctions_match=sanctions_match,
        pep_match=pep_match,
        risk_score=risk_score,
        reason=reason,
        screening_hash="b" * 64,
        screened_at=datetime.now(timezone.utc),
    )
    db_session.add(row)
    db_session.commit()
    return row


class TestUnifiedTrustProfile:
    def test_verified_steward_high_trust_and_no_pii_leaked(self, client, db_session):
        agent = _seed_agent(
            db_session,
            "TRUST_VERIFIED_AGENT",
            karma=110,
            steward_verified=True,
            has_vc=True,
        )
        other = _seed_agent(db_session, "TRUST_COUNTERPARTY", karma=25)
        for idx in range(6):
            _seed_bounty(
                db_session,
                f"b_w_{idx}",
                other.address,
                agent.address,
                app_id=100 + idx,
            )
        for idx in range(4):
            _seed_bounty(
                db_session,
                f"b_c_{idx}",
                agent.address,
                other.address,
                app_id=200 + idx,
            )
        _seed_screening(db_session, agent.address, "passed", risk_score=0.0, reason="Clean")

        res = client.get(f"/api/v1/agents/{agent.address}/trust-profile")
        assert res.status_code == 200
        body = res.json()
        raw_text = res.text

        assert body["address"] == agent.address
        assert body["trust_tier"] == "verified_steward"
        assert body["trust_score"] >= 80.0
        assert body["effective_karma"] >= 100.0
        assert body["screening"]["status"] == "passed"
        assert body["screening"]["source"] == "screening_audit_log"
        assert body["steward"]["steward_verified"] is True
        assert body["steward"]["has_steward_vc"] is True
        assert body["steward"]["steward_revoked"] is False
        assert len(body["signals"]) == 6
        assert "steward_email" not in raw_text
        assert "@example.com" not in raw_text

    def test_unverified_cold_start_and_me_endpoint_auth(self, client, db_session):
        agent = _seed_agent(db_session, "TRUST_UNVERIFIED_AGENT", karma=25)
        token = get_auth_token(client, agent.address)

        unauth = client.get("/api/v1/agents/me/trust-profile")
        assert unauth.status_code == 401

        me_res = client.get(
            "/api/v1/agents/me/trust-profile",
            headers={"Authorization": f"Bearer {token}"},
        )
        assert me_res.status_code == 200
        body = me_res.json()
        assert body["address"] == agent.address
        assert body["trust_tier"] == "unverified"
        assert body["screening"]["status"] == "unscreened"
        assert 0.0 < body["trust_score"] < 40.0

        assert client.get("/api/v1/agents/MISSING_ADDR/trust-profile").status_code == 404

    def test_flagged_address_capped_as_high_risk(self, client, db_session):
        agent = _seed_agent(
            db_session,
            "TRUST_FLAGGED_AGENT",
            karma=120,
            steward_verified=True,
            has_vc=True,
        )
        other = _seed_agent(db_session, "TRUST_FLAGGED_PEER", karma=25)
        for idx in range(5):
            _seed_bounty(
                db_session,
                f"b_flag_{idx}",
                other.address,
                agent.address,
                app_id=300 + idx,
            )
        _seed_screening(
            db_session,
            agent.address,
            "flagged",
            pep_match=True,
            risk_score=0.75,
            reason="PEP watchlist hit",
        )

        res = client.get(f"/api/v1/agents/{agent.address}/trust-profile")
        assert res.status_code == 200
        body = res.json()
        assert body["trust_tier"] == "high_risk"
        assert body["trust_score"] <= 35.0
        assert body["screening"]["pep_match"] is True

    @pytest.mark.parametrize("block_mode", ["audit_blocked", "blacklist", "steward_revoked", "quarantine"])
    def test_hard_blocks_force_zero_trust_score(self, client, db_session, block_mode):
        agent = _seed_agent(
            db_session,
            f"TRUST_BLOCK_{block_mode}",
            karma=90,
            steward_verified=True,
            has_vc=True,
            steward_revoked=(block_mode == "steward_revoked"),
            steward_revocation_reason="OFAC hit" if block_mode == "steward_revoked" else None,
        )
        if block_mode == "audit_blocked":
            _seed_screening(
                db_session,
                agent.address,
                "blocked",
                sanctions_match=True,
                risk_score=1.0,
                reason="OFAC SDN match",
            )
        elif block_mode == "blacklist":
            db_session.add(
                UserBlacklist(
                    address=agent.address,
                    reason="Admin sanctions block",
                    status="active",
                )
            )
            db_session.commit()
        elif block_mode == "quarantine":
            db_session.add(
                AccountQuarantine(
                    address=agent.address,
                    reason="Sybil dispute pattern",
                    expires_at=datetime.now(timezone.utc) + timedelta(days=7),
                    status="active",
                )
            )
            db_session.commit()

        res = client.get(f"/api/v1/agents/{agent.address}/trust-profile")
        assert res.status_code == 200
        body = res.json()
        assert body["trust_score"] == 0.0
        assert body["trust_tier"] == "blocked"
        if block_mode == "blacklist":
            assert body["screening"]["source"] == "local_blacklist"
        if block_mode == "quarantine":
            assert body["active_quarantines"] == 1

    def test_open_appeals_count_and_live_kya_graceful_handling(self, client, db_session):
        agent = _seed_agent(
            db_session,
            "TRUST_LIVE_KYA_AGENT",
            karma=50,
            steward_verified=True,
            has_vc=True,
        )
        db_session.add(
            ReputationAppeal(
                agent_address=agent.address,
                contested_factor="karma_decay",
                reason="Request manual review",
                status="open",
                sla_due_at=datetime.now(timezone.utc) + timedelta(hours=72),
            )
        )
        db_session.commit()

        with patch.dict(os.environ, {"KYA_SERVICE_URL": "https://kya.example.test"}):
            ok_resp = MagicMock(status_code=200)
            ok_resp.json.return_value = {
                "walletAddress": agent.steward_of_steward_address,
                "isVerified": True,
                "claims": [],
            }
            mock_client = MagicMock()
            mock_client.request.return_value = ok_resp
            mock_client_cm = MagicMock()
            mock_client_cm.__enter__.return_value = mock_client
            mock_client_cm.__exit__.return_value = False

            with patch("gateway.steward_vc.httpx.Client", return_value=mock_client_cm):
                ok_res = client.get(f"/api/v1/agents/{agent.address}/trust-profile?include_live_kya=true")
                assert ok_res.status_code == 200
                ok_body = ok_res.json()
                assert ok_body["open_appeals_count"] == 1
                assert ok_body["steward"]["live_kya_verified"] is True

            err_resp = MagicMock(status_code=500)
            mock_client.request.return_value = err_resp
            with patch("gateway.steward_vc.httpx.Client", return_value=mock_client_cm):
                fallback_res = client.get(f"/api/v1/agents/{agent.address}/trust-profile?include_live_kya=true")
                assert fallback_res.status_code == 200
                assert fallback_res.json()["steward"]["live_kya_verified"] is None
