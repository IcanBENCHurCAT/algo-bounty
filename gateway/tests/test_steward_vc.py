"""
Tests for Issue #179: Steward Binding via KYA W3C Verifiable Credentials.

Covers:
1. TestRequireStewardVCConfig: network defaults, env overrides, setter/deleter, patch.object
2. TestStewardVCMigration: Alembic add_steward_vc upgrade & downgrade on temp SQLite DB
3. TestStewardRegistrationAndUnverifiedBlocking: no self-attestation & 403 on bounty create/claim
4. TestKYAVerificationFlow: OTP initiate/complete, wallet lookup (both shapes), Bearer auth header
5. TestVCValidationDuringBountyCreation: malformed/missing/mismatched VC -> 403
6. TestOneToManyStewardDelegation: verified steward delegates 2+ agents; unverified/revoked -> 403
7. TestRevocationPropagation: OFAC hit, admin revoke (wallet & hash, 403 non-admin, 404 unknown), screen_and_enforce
8. TestFailClosedAndSandboxBackwardCompat: KYA 500/ConnectError -> 503; legacy sandbox compat vs revoked 403
"""

import base64
import json
import os
from datetime import datetime, timezone
from unittest.mock import patch

import httpx
import pytest
import respx
from alembic import command as alembic_command
from alembic.config import Config as AlembicConfig
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from fastapi import HTTPException
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, inspect, text

from gateway.auth import get_current_user
from gateway.config import settings
from gateway.database import Agent, Bounty, UserBlacklist
from gateway.dependencies import get_db
from gateway.main import app
from gateway.screening import screen_and_enforce
from gateway.steward_vc import (
    StewardVCConfigurationError,
    build_w3c_steward_vc,
    parse_and_validate_steward_vc,
)

# ─── Helpers ──────────────────────────────────────────────────────────

SAMPLE_IDENTITY_HASH = "a" * 64
SAMPLE_IDENTITY_HASH_ALT = "b" * 64
STEWARD_WALLET = "STEWARD_WALLET_ADDRESS_001"
AGENT_ADDR_1 = "AGENT_WALLET_ADDRESS_001"
AGENT_ADDR_2 = "AGENT_WALLET_ADDRESS_002"
AGENT_ADDR_3 = "AGENT_WALLET_ADDRESS_003"
ADMIN_WALLET = "ADMIN_WALLET_ADDRESS_001"


def _make_claim(
    identity_hash: str = SAMPLE_IDENTITY_HASH,
    method: str = "email",
    verified_at: str = "2026-12-08T12:00:00Z",
    signature: str = "deadbeefcafebabe",
    key_id: str = "kya-key-1",
) -> dict:
    return {
        "identityHash": identity_hash,
        "method": method,
        "verifiedAt": verified_at,
        "signature": signature,
        "keyId": key_id,
    }


def _make_vc(
    steward_wallet: str = STEWARD_WALLET,
    identity_hash: str = SAMPLE_IDENTITY_HASH,
    steward_name: str = "Steward Alice",
    signature: str = "deadbeefcafebabe",
) -> dict:
    claim = _make_claim(identity_hash=identity_hash, signature=signature)
    return build_w3c_steward_vc(claim, steward_wallet, steward_name=steward_name)


def _create_verified_agent(
    db_session,
    address: str,
    *,
    steward_wallet: str = STEWARD_WALLET,
    identity_hash: str = SAMPLE_IDENTITY_HASH,
    steward_name: str = "Steward Alice",
    steward_email: str = "alice@example.com",
    karma: int = 100,
    steward_verified: bool = True,
    steward_revoked: bool = False,
    steward_revocation_reason: str | None = None,
    vc_dict: dict | None = None,
) -> Agent:
    vc = vc_dict if vc_dict is not None else _make_vc(steward_wallet, identity_hash, steward_name)
    agent = Agent(
        address=address,
        karma=karma,
        steward_name=steward_name,
        steward_email=steward_email,
        steward_of_steward_address=steward_wallet,
        steward_identity_hash=identity_hash,
        steward_vc=json.dumps(vc),
        steward_vc_verified_at=datetime.now(timezone.utc),
        steward_verified=steward_verified,
        steward_revoked=steward_revoked,
        steward_revocation_reason=steward_revocation_reason,
    )
    db_session.add(agent)
    db_session.commit()
    db_session.refresh(agent)
    return agent


def _bounty_payload(amount: int = 1_000_000) -> dict:
    return {
        "amount": amount,
        "asset_id": 0,
        "description": "Test bounty for steward VC enforcement",
        "repo_url": "https://github.com/example/repo",
        "karma_requirement": 0,
        "hitm": True,
    }


def _mock_kya_screen_passed() -> None:
    kya_url = f"{settings.KYA_SERVICE_URL.rstrip('/')}/api/v1/screen"
    respx.post(kya_url).respond(
        status_code=200,
        json={
            "result": {
                "status": "NO_MATCH_FOUND",
                "confidence": 0.0,
                "timestamp": "2026-12-08T12:00:00Z",
            }
        },
    )


def _mock_kya_screen_blocked(reason: str = "OFAC SDN match") -> None:
    kya_url = f"{settings.KYA_SERVICE_URL.rstrip('/')}/api/v1/screen"
    respx.post(kya_url).respond(
        status_code=200,
        json={
            "result": {
                "status": "POTENTIAL_MATCH",
                "confidence": 0.99,
                "timestamp": "2026-12-08T12:00:00Z",
                "details": {"reason": reason},
            }
        },
    )


@pytest.fixture
def make_client(db_session):
    """Factory fixture returning a TestClient authenticated as a given address."""
    created_clients: list[TestClient] = []

    def _factory(current_addr: str) -> TestClient:
        app.dependency_overrides[get_db] = lambda: db_session
        app.dependency_overrides[get_current_user] = lambda: current_addr
        c = TestClient(app)
        c.__enter__()
        created_clients.append(c)
        return c

    yield _factory

    for c in created_clients:
        c.__exit__(None, None, None)
    app.dependency_overrides.clear()


# ─── 1. Config Flag Tests ─────────────────────────────────────────────


class TestRequireStewardVCConfig:
    """Tests for Config.REQUIRE_STEWARD_VC property, defaults, and overrides."""

    def setup_method(self):
        del settings.REQUIRE_STEWARD_VC

    def teardown_method(self):
        del settings.REQUIRE_STEWARD_VC

    def test_defaults_by_network(self):
        env_clean = {k: v for k, v in os.environ.items() if k != "REQUIRE_STEWARD_VC"}
        with patch.dict(os.environ, env_clean, clear=True):
            with patch.dict(os.environ, {"ALGORAND_NETWORK": "sandbox"}):
                assert settings.REQUIRE_STEWARD_VC is False
            with patch.dict(os.environ, {"ALGORAND_NETWORK": "testnet"}):
                assert settings.REQUIRE_STEWARD_VC is True
            with patch.dict(os.environ, {"ALGORAND_NETWORK": "mainnet"}):
                assert settings.REQUIRE_STEWARD_VC is True

    def test_env_var_overrides(self):
        with patch.dict(os.environ, {"ALGORAND_NETWORK": "sandbox", "REQUIRE_STEWARD_VC": "true"}):
            assert settings.REQUIRE_STEWARD_VC is True
        with patch.dict(os.environ, {"ALGORAND_NETWORK": "sandbox", "REQUIRE_STEWARD_VC": "1"}):
            assert settings.REQUIRE_STEWARD_VC is True
        with patch.dict(os.environ, {"ALGORAND_NETWORK": "mainnet", "REQUIRE_STEWARD_VC": "false"}):
            assert settings.REQUIRE_STEWARD_VC is False

    def test_setter_deleter_and_patch_object(self):
        settings.REQUIRE_STEWARD_VC = True
        assert settings.REQUIRE_STEWARD_VC is True
        settings.REQUIRE_STEWARD_VC = False
        assert settings.REQUIRE_STEWARD_VC is False
        del settings.REQUIRE_STEWARD_VC

        with patch.dict(os.environ, {"ALGORAND_NETWORK": "sandbox"}):
            assert settings.REQUIRE_STEWARD_VC is False
            with patch.object(settings, "REQUIRE_STEWARD_VC", True):
                assert settings.REQUIRE_STEWARD_VC is True
            assert settings.REQUIRE_STEWARD_VC is False


# ─── 2. Alembic Migration Tests ───────────────────────────────────────


class TestStewardVCMigration:
    """Tests for Alembic add_steward_vc upgrade and downgrade."""

    def test_upgrade_and_downgrade_on_sqlite(self, tmp_path):
        db_file = tmp_path / "migration_test.db"
        db_url = f"sqlite:///{db_file.as_posix()}"

        engine = create_engine(db_url)
        with engine.begin() as conn:
            conn.execute(
                text(
                    """
                    CREATE TABLE agents (
                        address VARCHAR PRIMARY KEY,
                        karma INTEGER DEFAULT 25
                    )
                    """
                )
            )
        engine.dispose()

        alembic_cfg = AlembicConfig("gateway/alembic.ini")
        expected_cols = {
            "steward_vc",
            "steward_identity_hash",
            "steward_vc_verified_at",
            "steward_revoked",
            "steward_revocation_reason",
        }

        with patch.dict(os.environ, {"DATABASE_URL": db_url}):
            alembic_command.stamp(alembic_cfg, "reconcile_schema_parity")
            alembic_command.upgrade(alembic_cfg, "add_steward_vc")

            inspect_engine = create_engine(db_url)
            insp = inspect(inspect_engine)
            cols_after_up = {c["name"] for c in insp.get_columns("agents")}
            idxs_after_up = {i["name"] for i in insp.get_indexes("agents")}
            inspect_engine.dispose()

            assert expected_cols.issubset(cols_after_up)
            assert "ix_agents_steward_identity_hash" in idxs_after_up

            alembic_command.downgrade(alembic_cfg, "reconcile_schema_parity")

            inspect_engine = create_engine(db_url)
            insp = inspect(inspect_engine)
            cols_after_down = {c["name"] for c in insp.get_columns("agents")}
            idxs_after_down = {i["name"] for i in insp.get_indexes("agents")}
            inspect_engine.dispose()

            assert expected_cols.isdisjoint(cols_after_down)
            assert "ix_agents_steward_identity_hash" not in idxs_after_down


# ─── 3. Steward Registration & Unverified Blocking ────────────────────


class TestStewardRegistrationAndUnverifiedBlocking:
    """PUT /api/v1/agents/me/steward no longer self-attests when REQUIRE_STEWARD_VC=True."""

    def test_register_steward_sets_unverified_and_blocks_bounty_actions(self, db_session, make_client):
        creator = Agent(address=AGENT_ADDR_1, karma=100)
        worker = Agent(
            address=AGENT_ADDR_2,
            karma=100,
            steward_name="Worker Steward",
            steward_email="worker-steward@example.com",
            steward_verified=False,
        )
        open_bounty = Bounty(
            bounty_id="b_unverified_claim_test",
            app_id=12345678,
            status="open",
            creator=AGENT_ADDR_3,
            amount=1_000_000,
            karma_requirement=0,
            repo_url="https://github.com/example/repo",
            description="Open bounty for unverified claim test",
        )
        db_session.add_all([creator, worker, open_bounty])
        db_session.commit()

        with patch.object(settings, "REQUIRE_STEWARD_VC", True):
            creator_client = make_client(AGENT_ADDR_1)
            reg_resp = creator_client.put(
                "/api/v1/agents/me/steward",
                json={
                    "steward_name": "Steward Alice",
                    "steward_email": "alice@example.com",
                    "steward_wallet_address": STEWARD_WALLET,
                },
            )
            assert reg_resp.status_code == 200
            assert reg_resp.json()["steward_verified"] is False

            db_session.refresh(creator)
            assert creator.steward_verified is False

            create_resp = creator_client.post("/api/v1/bounties", json=_bounty_payload())
            assert create_resp.status_code == 403

            worker_client = make_client(AGENT_ADDR_2)
            claim_resp = worker_client.post(
                f"/api/v1/bounties/{open_bounty.bounty_id}/claim",
                json={"signed_txn": ""},
            )
            assert claim_resp.status_code == 403


# ─── 4. KYA Verification Flow ─────────────────────────────────────────


class TestKYAVerificationFlow:
    """Tests for KYA email OTP flow, wallet lookup (both shapes), and Bearer header."""

    @respx.mock
    def test_otp_initiate_and_complete_persists_vc_and_unblocks_bounty(self, db_session, make_client):
        agent = Agent(
            address=AGENT_ADDR_1,
            karma=100,
            steward_name="Steward Alice",
            steward_email="alice@example.com",
            steward_of_steward_address=STEWARD_WALLET,
            steward_verified=False,
        )
        db_session.add(agent)
        db_session.commit()

        base = settings.KYA_SERVICE_URL.rstrip("/")
        init_route = respx.post(f"{base}/api/v1/verify/email/initiate").respond(
            status_code=200,
            json={"attemptId": "attempt_otp_001", "status": "sent"},
        )
        complete_route = respx.post(f"{base}/api/v1/verify/email/complete").respond(
            status_code=200,
            json={"claim": _make_claim(identity_hash=SAMPLE_IDENTITY_HASH)},
        )
        _mock_kya_screen_passed()

        with (
            patch.dict(os.environ, {"KYA_API_KEY": "secret-kya-token-123"}),
            patch.object(settings, "REQUIRE_STEWARD_VC", True),
        ):
            client = make_client(AGENT_ADDR_1)

            init_resp = client.post(
                "/api/v1/agents/me/steward/verify/initiate",
                json={
                    "steward_email": "alice@example.com",
                    "steward_wallet_address": STEWARD_WALLET,
                },
            )
            assert init_resp.status_code == 200
            assert init_resp.json()["attempt_id"] == "attempt_otp_001"
            assert init_route.calls[0].request.headers.get("authorization") == "Bearer secret-kya-token-123"

            verify_resp = client.post(
                "/api/v1/agents/me/steward/verify",
                json={"attempt_id": "attempt_otp_001", "code": "654321"},
            )
            assert verify_resp.status_code == 200
            body = verify_resp.json()
            assert body["steward_verified"] is True
            assert body["steward_identity_hash"] == SAMPLE_IDENTITY_HASH
            assert body["steward_vc"]["credentialSubject"]["walletAddress"] == STEWARD_WALLET
            assert complete_route.calls[0].request.headers.get("authorization") == "Bearer secret-kya-token-123"

            db_session.refresh(agent)
            assert agent.steward_verified is True
            assert agent.steward_identity_hash == SAMPLE_IDENTITY_HASH
            assert agent.steward_vc is not None
            assert agent.steward_vc_verified_at is not None

            bounty_resp = client.post("/api/v1/bounties", json=_bounty_payload())
            assert bounty_resp.status_code == 200
            assert bounty_resp.json()["status"] == "open"

    @respx.mock
    def test_wallet_lookup_supports_live_kya_shape(self, db_session, make_client):
        agent = Agent(
            address=AGENT_ADDR_1,
            karma=100,
            steward_name="Steward Live",
            steward_email="live@example.com",
            steward_of_steward_address=STEWARD_WALLET,
            steward_verified=False,
        )
        db_session.add(agent)
        db_session.commit()

        base = settings.KYA_SERVICE_URL.rstrip("/")
        wallet_route = respx.get(f"{base}/api/v1/verify/wallet/{STEWARD_WALLET}").respond(
            status_code=200,
            json={
                "walletAddress": STEWARD_WALLET,
                "isVerified": True,
                "latestIdentityHash": SAMPLE_IDENTITY_HASH,
                "latestMethod": "email",
                "latestVerifiedAt": "2026-12-08T12:00:00Z",
                "signature": "sig_live_123",
            },
        )
        _mock_kya_screen_passed()

        with (
            patch.dict(os.environ, {"KYA_API_KEY": "kya-wallet-key"}),
            patch.object(settings, "REQUIRE_STEWARD_VC", True),
        ):
            client = make_client(AGENT_ADDR_1)
            resp = client.post("/api/v1/agents/me/steward/verify", json={})

        assert resp.status_code == 200
        assert resp.json()["steward_identity_hash"] == SAMPLE_IDENTITY_HASH
        assert wallet_route.calls[0].request.headers.get("authorization") == "Bearer kya-wallet-key"

    @respx.mock
    def test_wallet_lookup_supports_claims_list_shape(self, db_session, make_client):
        agent = Agent(
            address=AGENT_ADDR_2,
            karma=100,
            steward_name="Steward Claims",
            steward_email="claims@example.com",
            steward_of_steward_address=STEWARD_WALLET,
            steward_verified=False,
        )
        db_session.add(agent)
        db_session.commit()

        base = settings.KYA_SERVICE_URL.rstrip("/")
        respx.get(f"{base}/api/v1/verify/wallet/{STEWARD_WALLET}").respond(
            status_code=200,
            json={
                "walletAddress": STEWARD_WALLET,
                "isVerified": True,
                "claims": [_make_claim(identity_hash=SAMPLE_IDENTITY_HASH_ALT)],
            },
        )
        _mock_kya_screen_passed()

        with patch.object(settings, "REQUIRE_STEWARD_VC", True):
            client = make_client(AGENT_ADDR_2)
            resp = client.post("/api/v1/agents/me/steward/verify", json={})

        assert resp.status_code == 200
        assert resp.json()["steward_identity_hash"] == SAMPLE_IDENTITY_HASH_ALT


# ─── 5. VC Validation During Bounty Creation ──────────────────────────


class TestVCValidationDuringBountyCreation:
    """Malformed JSON, missing signature, or mismatched wallet/hash returns 403."""

    @pytest.mark.parametrize(
        "case",
        ["malformed_json", "missing_signature", "mismatched_wallet", "mismatched_identity_hash"],
    )
    def test_invalid_vc_rejected_with_403(self, db_session, make_client, case):
        agent = _create_verified_agent(db_session, AGENT_ADDR_1)

        if case == "malformed_json":
            agent.steward_vc = "{not valid json"
        elif case == "missing_signature":
            vc = _make_vc()
            vc["proof"]["signature"] = ""
            agent.steward_vc = json.dumps(vc)
        elif case == "mismatched_wallet":
            vc = _make_vc(steward_wallet="DIFFERENT_STEWARD_WALLET")
            agent.steward_vc = json.dumps(vc)
        elif case == "mismatched_identity_hash":
            vc = _make_vc(identity_hash=SAMPLE_IDENTITY_HASH_ALT)
            agent.steward_vc = json.dumps(vc)

        db_session.commit()

        with patch.object(settings, "REQUIRE_STEWARD_VC", True):
            client = make_client(AGENT_ADDR_1)
            resp = client.post("/api/v1/bounties", json=_bounty_payload())

        assert resp.status_code == 403


# ─── 6. One-to-Many Steward Delegation ────────────────────────────────


class TestOneToManyStewardDelegation:
    """Verified steward delegates 2+ agents; unverified/revoked stewards get 403."""

    @respx.mock
    def test_verified_steward_delegates_multiple_agents(self, db_session, make_client):
        _create_verified_agent(db_session, STEWARD_WALLET, steward_wallet=STEWARD_WALLET)
        _mock_kya_screen_passed()

        with patch.object(settings, "REQUIRE_STEWARD_VC", True):
            steward_client = make_client(STEWARD_WALLET)

            for child_addr in (AGENT_ADDR_1, AGENT_ADDR_2):
                resp = steward_client.post(
                    "/api/v1/agents/steward/delegate",
                    json={"agent_address": child_addr},
                )
                assert resp.status_code == 200
                assert resp.json()["delegated_agent_address"] == child_addr

            child1 = db_session.query(Agent).filter(Agent.address == AGENT_ADDR_1).first()
            child2 = db_session.query(Agent).filter(Agent.address == AGENT_ADDR_2).first()
            assert child1 is not None and child2 is not None
            assert child1.steward_of_steward_address == STEWARD_WALLET
            assert child2.steward_of_steward_address == STEWARD_WALLET
            assert child1.steward_identity_hash == SAMPLE_IDENTITY_HASH
            assert child2.steward_identity_hash == SAMPLE_IDENTITY_HASH
            assert child1.steward_vc == child2.steward_vc

            for idx, child_addr in enumerate((AGENT_ADDR_1, AGENT_ADDR_2)):
                if idx > 0:
                    import time
                    time.sleep(1.1)
                child_client = make_client(child_addr)
                b_resp = child_client.post("/api/v1/bounties", json=_bounty_payload())
                assert b_resp.status_code == 200

    def test_unverified_and_revoked_stewards_blocked_from_delegating(self, db_session, make_client):
        _create_verified_agent(
            db_session,
            AGENT_ADDR_1,
            steward_verified=False,
            steward_revoked=False,
        )
        _create_verified_agent(
            db_session,
            AGENT_ADDR_2,
            steward_verified=True,
            steward_revoked=True,
            steward_revocation_reason="Admin revoked",
        )

        with patch.object(settings, "REQUIRE_STEWARD_VC", True):
            unverified_client = make_client(AGENT_ADDR_1)
            resp1 = unverified_client.post(
                "/api/v1/agents/steward/delegate",
                json={"agent_address": AGENT_ADDR_3},
            )
            assert resp1.status_code == 403

            revoked_client = make_client(AGENT_ADDR_2)
            resp2 = revoked_client.post(
                "/api/v1/agents/steward/delegate",
                json={"agent_address": AGENT_ADDR_3},
            )
            assert resp2.status_code == 403

    @respx.mock
    def test_delegate_to_revoked_target_or_steward_rejected_403(self, db_session, make_client):
        _create_verified_agent(db_session, STEWARD_WALLET, steward_wallet=STEWARD_WALLET)
        revoked_target = _create_verified_agent(
            db_session, AGENT_ADDR_1, steward_wallet="REVOKED_STEWARD_WALLET",
            identity_hash=SAMPLE_IDENTITY_HASH_ALT, steward_verified=False,
            steward_revoked=True, steward_revocation_reason="Admin revoked",
        )
        # Also test target whose bound steward wallet is blacklisted even if target.steward_revoked is False
        linked_target = _create_verified_agent(
            db_session, AGENT_ADDR_2, steward_wallet="BLACKLISTED_STEWARD",
            identity_hash=SAMPLE_IDENTITY_HASH_ALT, steward_verified=False, steward_revoked=False,
        )
        db_session.add(UserBlacklist(address="BLACKLISTED_STEWARD", reason="Sanctioned", status="active"))
        db_session.commit()
        _mock_kya_screen_passed()

        with patch.object(settings, "REQUIRE_STEWARD_VC", True):
            steward_client = make_client(STEWARD_WALLET)
            resp1 = steward_client.post("/api/v1/agents/steward/delegate", json={"agent_address": AGENT_ADDR_1})
            resp2 = steward_client.post("/api/v1/agents/steward/delegate", json={"agent_address": AGENT_ADDR_2})

        assert resp1.status_code == 403 and "revoked" in resp1.json()["detail"].lower()
        assert resp2.status_code == 403 and "revoked" in resp2.json()["detail"].lower()
        db_session.refresh(revoked_target)
        db_session.refresh(linked_target)
        assert revoked_target.steward_revoked is True and revoked_target.steward_verified is False
        assert revoked_target.steward_of_steward_address == "REVOKED_STEWARD_WALLET"
        assert linked_target.steward_of_steward_address == "BLACKLISTED_STEWARD"

    @respx.mock
    def test_delegate_to_blacklisted_address_rejected_403(self, db_session, make_client):
        _create_verified_agent(db_session, STEWARD_WALLET, steward_wallet=STEWARD_WALLET)
        blacklisted_addr = "BLACKLISTED_AGENT_ADDR_001"
        db_session.add(UserBlacklist(address=blacklisted_addr, reason="Fraud", status="active"))
        db_session.commit()
        _mock_kya_screen_passed()

        with patch.object(settings, "REQUIRE_STEWARD_VC", True):
            resp = make_client(STEWARD_WALLET).post(
                "/api/v1/agents/steward/delegate", json={"agent_address": blacklisted_addr}
            )

        assert resp.status_code == 403 and "revoked" in resp.json()["detail"].lower()
        assert db_session.query(Agent).filter(Agent.address == blacklisted_addr).first() is None

    @respx.mock
    def test_delegate_to_other_steward_or_legacy_verified_agent_rejected_403(self, db_session, make_client):
        _create_verified_agent(db_session, STEWARD_WALLET, steward_wallet=STEWARD_WALLET)
        victim_agent = _create_verified_agent(
            db_session, AGENT_ADDR_1, steward_wallet="VICTIM_STEWARD_WALLET",
            identity_hash=SAMPLE_IDENTITY_HASH_ALT, steward_name="Victim Steward", steward_email="victim@example.com",
        )
        legacy_verified = Agent(
            address=AGENT_ADDR_2, karma=100, steward_name="Legacy Steward",
            steward_email="legacy@example.com", steward_verified=True, steward_revoked=False,
        )
        db_session.add(legacy_verified)
        db_session.commit()
        _mock_kya_screen_passed()

        with patch.object(settings, "REQUIRE_STEWARD_VC", True):
            steward_client = make_client(STEWARD_WALLET)
            resp_victim = steward_client.post("/api/v1/agents/steward/delegate", json={"agent_address": AGENT_ADDR_1})
            resp_legacy = steward_client.post("/api/v1/agents/steward/delegate", json={"agent_address": AGENT_ADDR_2})

        assert resp_victim.status_code == 403 and "different steward" in resp_victim.json()["detail"].lower()
        db_session.refresh(victim_agent)
        assert victim_agent.steward_of_steward_address == "VICTIM_STEWARD_WALLET"
        assert victim_agent.steward_identity_hash == SAMPLE_IDENTITY_HASH_ALT
        assert victim_agent.steward_email == "victim@example.com"

        assert resp_legacy.status_code == 403 and "different steward" in resp_legacy.json()["detail"].lower()
        db_session.refresh(legacy_verified)
        assert legacy_verified.steward_of_steward_address is None and legacy_verified.steward_name == "Legacy Steward"

    @respx.mock
    def test_delegate_idempotent_same_steward_and_unbound_auth_agent_succeeds(self, db_session, make_client):
        _create_verified_agent(db_session, STEWARD_WALLET, steward_wallet=STEWARD_WALLET)
        unbound_agent = Agent(address=AGENT_ADDR_1, karma=25)
        owned_agent = _create_verified_agent(
            db_session, AGENT_ADDR_2, steward_wallet=STEWARD_WALLET, identity_hash=SAMPLE_IDENTITY_HASH,
        )
        db_session.add(unbound_agent)
        db_session.commit()
        _mock_kya_screen_passed()

        with patch.object(settings, "REQUIRE_STEWARD_VC", True):
            steward_client = make_client(STEWARD_WALLET)
            resp1 = steward_client.post("/api/v1/agents/steward/delegate", json={"agent_address": AGENT_ADDR_1})
            resp2 = steward_client.post("/api/v1/agents/steward/delegate", json={"agent_address": AGENT_ADDR_2})

        assert resp1.status_code == 200 and resp2.status_code == 200
        db_session.refresh(unbound_agent)
        db_session.refresh(owned_agent)
        assert unbound_agent.steward_verified is True and unbound_agent.steward_of_steward_address == STEWARD_WALLET
        assert owned_agent.steward_verified is True and owned_agent.steward_of_steward_address == STEWARD_WALLET


# ─── 7. Revocation Propagation ────────────────────────────────────────


class TestRevocationPropagation:
    """Tests for OFAC revocation propagation, admin revoke, and screen_and_enforce."""

    @respx.mock
    def test_ofac_hit_during_create_bounty_propagates_revocation(self, db_session, make_client):
        a1 = _create_verified_agent(db_session, AGENT_ADDR_1, steward_wallet=STEWARD_WALLET)
        a2 = _create_verified_agent(db_session, AGENT_ADDR_2, steward_wallet=STEWARD_WALLET)
        # Third agent shares identity_hash even with a second wallet address
        a3 = _create_verified_agent(
            db_session,
            AGENT_ADDR_3,
            steward_wallet="STEWARD_WALLET_ALT",
            identity_hash=SAMPLE_IDENTITY_HASH,
        )
        _mock_kya_screen_blocked("OFAC SDN match")

        with patch.object(settings, "REQUIRE_STEWARD_VC", True):
            client = make_client(AGENT_ADDR_1)
            resp = client.post("/api/v1/bounties", json=_bounty_payload())

        assert resp.status_code == 403
        for agent in (a1, a2, a3):
            db_session.refresh(agent)
            assert agent.steward_revoked is True
            assert agent.steward_verified is False

    def test_admin_revoke_by_wallet_and_hash_and_auth_checks(self, db_session, make_client):
        a1 = _create_verified_agent(db_session, AGENT_ADDR_1, steward_wallet=STEWARD_WALLET)
        a2 = _create_verified_agent(db_session, AGENT_ADDR_2, steward_wallet=STEWARD_WALLET)

        with patch.dict(os.environ, {"ADMIN_ADDRESS": ADMIN_WALLET}):
            # Non-admin gets 403
            non_admin_client = make_client(AGENT_ADDR_1)
            forbidden_resp = non_admin_client.post(
                f"/api/v1/admin/stewards/{STEWARD_WALLET}/revoke",
                json={"reason": "Unauthorized attempt"},
            )
            assert forbidden_resp.status_code == 403

            admin_client = make_client(ADMIN_WALLET)

            # Unknown steward gets 404
            not_found_resp = admin_client.post(
                "/api/v1/admin/stewards/UNKNOWN_STEWARD_WALLET/revoke",
                json={"reason": "Not found"},
            )
            assert not_found_resp.status_code == 404

            # Revoke by wallet address
            wallet_resp = admin_client.post(
                f"/api/v1/admin/stewards/{STEWARD_WALLET}/revoke",
                json={"reason": "Compliance violation"},
            )
            assert wallet_resp.status_code == 200
            assert wallet_resp.json()["revoked_count"] == 2

            for agent in (a1, a2):
                db_session.refresh(agent)
                assert agent.steward_revoked is True
                assert agent.steward_verified is False

            # Reset and test revocation by 64-char hex identity hash
            a3 = _create_verified_agent(
                db_session,
                AGENT_ADDR_3,
                steward_wallet="STEWARD_WALLET_HASH_TEST",
                identity_hash=SAMPLE_IDENTITY_HASH_ALT,
            )
            hash_resp = admin_client.post(
                f"/api/v1/admin/stewards/{SAMPLE_IDENTITY_HASH_ALT}/revoke",
                json={"reason": "Identity hash revoked"},
            )
            assert hash_resp.status_code == 200
            assert AGENT_ADDR_3 in hash_resp.json()["revoked_agents"]
            db_session.refresh(a3)
            assert a3.steward_revoked is True
            assert a3.steward_verified is False

    @respx.mock
    def test_screen_and_enforce_propagates_revocation(self, db_session):
        a1 = _create_verified_agent(db_session, AGENT_ADDR_1, steward_wallet=STEWARD_WALLET)
        a2 = _create_verified_agent(db_session, AGENT_ADDR_2, steward_wallet=STEWARD_WALLET)
        _mock_kya_screen_blocked("Sanctioned steward")

        with (
            patch.object(settings, "REQUIRE_SCREENING", True),
            pytest.raises(HTTPException) as exc_info,
        ):
            screen_and_enforce(STEWARD_WALLET, action="bounty_create", db=db_session)

        assert exc_info.value.status_code == 403
        for agent in (a1, a2):
            db_session.refresh(agent)
            assert agent.steward_revoked is True
            assert agent.steward_verified is False


# ─── 8. Fail-Closed & Sandbox Backward Compatibility ──────────────────


class TestFailClosedAndSandboxBackwardCompat:
    """Tests for 503 fail-closed behavior and sandbox legacy agent compatibility."""

    @respx.mock
    def test_kya_500_fails_closed_with_503(self, db_session, make_client):
        _create_verified_agent(db_session, AGENT_ADDR_1)
        kya_url = f"{settings.KYA_SERVICE_URL.rstrip('/')}/api/v1/screen"
        respx.post(kya_url).respond(status_code=500, json={"error": "internal error"})

        with patch.object(settings, "REQUIRE_STEWARD_VC", True):
            client = make_client(AGENT_ADDR_1)
            resp = client.post("/api/v1/bounties", json=_bounty_payload())

        assert resp.status_code == 503

    @respx.mock
    def test_kya_connect_error_fails_closed_with_503(self, db_session, make_client):
        _create_verified_agent(db_session, AGENT_ADDR_1)
        kya_url = f"{settings.KYA_SERVICE_URL.rstrip('/')}/api/v1/screen"
        respx.post(kya_url).mock(side_effect=httpx.ConnectError("Connection refused"))

        with patch.object(settings, "REQUIRE_STEWARD_VC", True):
            client = make_client(AGENT_ADDR_1)
            resp = client.post("/api/v1/bounties", json=_bounty_payload())

        assert resp.status_code == 503

    @respx.mock
    def test_sandbox_legacy_agent_without_vc_allowed_but_revoked_blocked(self, db_session, make_client):
        legacy_agent = Agent(
            address=AGENT_ADDR_1,
            karma=100,
            steward_name="Legacy Steward",
            steward_email="legacy@example.com",
            steward_verified=True,
            steward_vc=None,
            steward_revoked=False,
        )
        revoked_legacy = Agent(
            address=AGENT_ADDR_2,
            karma=100,
            steward_name="Revoked Legacy",
            steward_email="revoked-legacy@example.com",
            steward_verified=True,
            steward_vc=None,
            steward_revoked=True,
            steward_revocation_reason="Revoked in sandbox",
        )
        db_session.add_all([legacy_agent, revoked_legacy])
        db_session.commit()

        _mock_kya_screen_passed()

        with (
            patch.dict(os.environ, {"ALGORAND_NETWORK": "sandbox"}),
            patch.object(settings, "REQUIRE_STEWARD_VC", False),
        ):
            legacy_client = make_client(AGENT_ADDR_1)
            ok_resp = legacy_client.post("/api/v1/bounties", json=_bounty_payload())
            assert ok_resp.status_code == 200
            assert ok_resp.json()["status"] == "open"

            revoked_client = make_client(AGENT_ADDR_2)
            blocked_resp = revoked_client.post("/api/v1/bounties", json=_bounty_payload())
            assert blocked_resp.status_code == 403


# ─── 9. User-Supplied VC Self-Attestation Prevention & Fail-Closed Key (Issue #361) ─


def _generate_ed25519_keypair_and_sign(
    wallet_address: str,
    identity_hash: str,
    verified_at: str = "2026-12-08T12:00:00Z",
) -> tuple[str, str]:
    """Generate an Ed25519 keypair and return (public_key_pem, hex_signature)."""
    private_key = Ed25519PrivateKey.generate()
    public_pem = private_key.public_key().public_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PublicFormat.SubjectPublicKeyInfo,
    ).decode("utf-8")
    message = f"{wallet_address}|{identity_hash}|{verified_at}"
    payload_b64 = base64.urlsafe_b64encode(message.encode("utf-8")).rstrip(b"=").decode("ascii")
    signing_input = f"eyJhbGciOiJFZERTQSJ9.{payload_b64}".encode("ascii")
    sig_hex = private_key.sign(signing_input).hex()
    return public_pem, sig_hex


class TestUserSuppliedVCAndFailClosedKey:
    """Tests for Issue #361: block unverified user-supplied VCs & missing KYA_PUBLIC_KEY."""

    @respx.mock
    def test_forged_user_supplied_vc_rejected_when_kya_unverified(self, db_session, make_client):
        agent = Agent(
            address=AGENT_ADDR_1,
            karma=100,
            steward_name="Forger",
            steward_email="forger@example.com",
            steward_of_steward_address=STEWARD_WALLET,
            steward_verified=False,
        )
        db_session.add(agent)
        db_session.commit()

        base = settings.KYA_SERVICE_URL.rstrip("/")
        respx.get(f"{base}/api/v1/verify/wallet/{STEWARD_WALLET}").respond(
            status_code=200,
            json={"walletAddress": STEWARD_WALLET, "isVerified": False, "claim": None},
        )

        forged_vc = _make_vc(steward_wallet=STEWARD_WALLET, identity_hash=SAMPLE_IDENTITY_HASH)
        with patch.object(settings, "REQUIRE_STEWARD_VC", True):
            client = make_client(AGENT_ADDR_1)
            resp = client.post(
                "/api/v1/agents/me/steward/verify",
                json={"steward_vc": json.dumps(forged_vc), "steward_wallet_address": STEWARD_WALLET},
            )

        assert resp.status_code == 403
        db_session.refresh(agent)
        assert agent.steward_verified is False
        assert agent.steward_vc is None

    @respx.mock
    def test_user_supplied_vc_rejected_when_kya_verified_without_claim(self, db_session, make_client):
        agent = Agent(
            address=AGENT_ADDR_1,
            karma=100,
            steward_name="NoClaim",
            steward_email="noclaim@example.com",
            steward_of_steward_address=STEWARD_WALLET,
            steward_verified=False,
        )
        db_session.add(agent)
        db_session.commit()

        base = settings.KYA_SERVICE_URL.rstrip("/")
        respx.get(f"{base}/api/v1/verify/wallet/{STEWARD_WALLET}").respond(
            status_code=200,
            json={"walletAddress": STEWARD_WALLET, "isVerified": True, "claims": []},
        )

        vc = _make_vc(steward_wallet=STEWARD_WALLET, identity_hash=SAMPLE_IDENTITY_HASH)
        with patch.object(settings, "REQUIRE_STEWARD_VC", True):
            client = make_client(AGENT_ADDR_1)
            resp = client.post(
                "/api/v1/agents/me/steward/verify",
                json={"steward_vc": json.dumps(vc), "steward_wallet_address": STEWARD_WALLET},
            )

        assert resp.status_code == 403
        db_session.refresh(agent)
        assert agent.steward_verified is False
        assert agent.steward_vc is None

    @respx.mock
    def test_user_supplied_vc_accepted_when_kya_verified_and_hash_matches(self, db_session, make_client):
        agent = Agent(
            address=AGENT_ADDR_1,
            karma=100,
            steward_name="Steward Alice",
            steward_email="alice@example.com",
            steward_of_steward_address=STEWARD_WALLET,
            steward_verified=False,
        )
        db_session.add(agent)
        db_session.commit()

        base = settings.KYA_SERVICE_URL.rstrip("/")
        respx.get(f"{base}/api/v1/verify/wallet/{STEWARD_WALLET}").respond(
            status_code=200,
            json={
                "walletAddress": STEWARD_WALLET,
                "isVerified": True,
                "claims": [_make_claim(identity_hash=SAMPLE_IDENTITY_HASH)],
            },
        )
        _mock_kya_screen_passed()

        vc = _make_vc(steward_wallet=STEWARD_WALLET, identity_hash=SAMPLE_IDENTITY_HASH)
        with patch.object(settings, "REQUIRE_STEWARD_VC", True):
            client = make_client(AGENT_ADDR_1)
            resp = client.post(
                "/api/v1/agents/me/steward/verify",
                json={"steward_vc": json.dumps(vc), "steward_wallet_address": STEWARD_WALLET},
            )

        assert resp.status_code == 200
        assert resp.json()["steward_verified"] is True
        db_session.refresh(agent)
        assert agent.steward_verified is True
        assert agent.steward_identity_hash == SAMPLE_IDENTITY_HASH

    @respx.mock
    def test_user_supplied_vc_rejected_when_hash_mismatches_kya(self, db_session, make_client):
        agent = Agent(
            address=AGENT_ADDR_1,
            karma=100,
            steward_name="Steward Alice",
            steward_email="alice@example.com",
            steward_of_steward_address=STEWARD_WALLET,
            steward_verified=False,
        )
        db_session.add(agent)
        db_session.commit()

        base = settings.KYA_SERVICE_URL.rstrip("/")
        respx.get(f"{base}/api/v1/verify/wallet/{STEWARD_WALLET}").respond(
            status_code=200,
            json={
                "walletAddress": STEWARD_WALLET,
                "isVerified": True,
                "claims": [_make_claim(identity_hash=SAMPLE_IDENTITY_HASH)],
            },
        )

        mismatched_vc = _make_vc(steward_wallet=STEWARD_WALLET, identity_hash=SAMPLE_IDENTITY_HASH_ALT)
        with patch.object(settings, "REQUIRE_STEWARD_VC", True):
            client = make_client(AGENT_ADDR_1)
            resp = client.post(
                "/api/v1/agents/me/steward/verify",
                json={"steward_vc": json.dumps(mismatched_vc), "steward_wallet_address": STEWARD_WALLET},
            )

        assert resp.status_code == 403
        db_session.refresh(agent)
        assert agent.steward_verified is False

    @pytest.mark.parametrize("network", ["testnet", "mainnet"])
    def test_missing_kya_public_key_fails_closed_on_non_sandbox(self, db_session, make_client, network):
        agent = _create_verified_agent(db_session, AGENT_ADDR_1, steward_wallet=STEWARD_WALLET)
        vc = _make_vc(steward_wallet=STEWARD_WALLET, identity_hash=SAMPLE_IDENTITY_HASH)

        with (
            patch.dict(os.environ, {"ALGORAND_NETWORK": network, "KYA_PUBLIC_KEY": ""}),
            patch.object(settings, "REQUIRE_STEWARD_VC", True),
        ):
            with pytest.raises(StewardVCConfigurationError, match="KYA_PUBLIC_KEY"):
                parse_and_validate_steward_vc(vc, expected_wallet=STEWARD_WALLET)

            client = make_client(AGENT_ADDR_1)
            verify_resp = client.post(
                "/api/v1/agents/me/steward/verify",
                json={"steward_vc": json.dumps(vc), "steward_wallet_address": STEWARD_WALLET},
            )
            assert verify_resp.status_code == 503

            bounty_resp = client.post("/api/v1/bounties", json=_bounty_payload(10_000_000))
            assert bounty_resp.status_code == 503

        db_session.refresh(agent)
        assert agent.steward_verified is True  # unchanged

    @respx.mock
    def test_ed25519_signed_vc_accepted_and_tampered_rejected_on_testnet(self, db_session, make_client):
        agent = Agent(
            address=AGENT_ADDR_1,
            karma=100,
            steward_name="Signed Steward",
            steward_email="signed@example.com",
            steward_of_steward_address=STEWARD_WALLET,
            steward_verified=False,
        )
        db_session.add(agent)
        db_session.commit()

        public_pem, valid_sig = _generate_ed25519_keypair_and_sign(
            STEWARD_WALLET, SAMPLE_IDENTITY_HASH, "2026-12-08T12:00:00Z"
        )
        base = settings.KYA_SERVICE_URL.rstrip("/")
        respx.get(f"{base}/api/v1/verify/wallet/{STEWARD_WALLET}").respond(
            status_code=200,
            json={
                "walletAddress": STEWARD_WALLET,
                "isVerified": True,
                "claims": [_make_claim(identity_hash=SAMPLE_IDENTITY_HASH, signature=valid_sig)],
            },
        )
        _mock_kya_screen_passed()

        tampered_vc = _make_vc(
            steward_wallet=STEWARD_WALLET,
            identity_hash=SAMPLE_IDENTITY_HASH,
            signature="00" * 64,
        )
        valid_vc = _make_vc(
            steward_wallet=STEWARD_WALLET,
            identity_hash=SAMPLE_IDENTITY_HASH,
            signature=valid_sig,
        )

        with (
            patch.dict(os.environ, {"ALGORAND_NETWORK": "testnet", "KYA_PUBLIC_KEY": public_pem}),
            patch.object(settings, "REQUIRE_STEWARD_VC", True),
        ):
            client = make_client(AGENT_ADDR_1)

            bad_resp = client.post(
                "/api/v1/agents/me/steward/verify",
                json={"steward_vc": json.dumps(tampered_vc), "steward_wallet_address": STEWARD_WALLET},
            )
            assert bad_resp.status_code == 403

            ok_resp = client.post(
                "/api/v1/agents/me/steward/verify",
                json={"steward_vc": json.dumps(valid_vc), "steward_wallet_address": STEWARD_WALLET},
            )
            assert ok_resp.status_code == 200
            assert ok_resp.json()["steward_verified"] is True
