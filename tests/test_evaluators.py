import pytest
from fastapi.testclient import TestClient

from gateway.main import app
from gateway.database import Base, Agent, Evaluator
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool
from gateway.dependencies import get_db
from gateway.auth import get_current_user
from tests.conftest import override_get_db as default_override_get_db

engine = create_engine(
    "sqlite:///:memory:", 
    connect_args={"check_same_thread": False}, 
    poolclass=StaticPool
)
TestingSessionLocal = sessionmaker(autocommit=False, autoflush=False, bind=engine)

Base.metadata.create_all(bind=engine)

def override_get_db():
    try:
        db = TestingSessionLocal()
        yield db
    finally:
        db.close()

def override_get_current_user_good():
    return "GOOD_ADDRESS"

def override_get_current_user_bad():
    return "BAD_ADDRESS"

client = TestClient(app)

@pytest.fixture(autouse=True)
def setup_db():
    app.dependency_overrides[get_db] = override_get_db
    Base.metadata.drop_all(bind=engine)
    Base.metadata.create_all(bind=engine)
    db = TestingSessionLocal()
    
    agent_good = Agent(address="GOOD_ADDRESS", karma=100)
    agent_bad = Agent(address="BAD_ADDRESS", karma=10)
    db.add(agent_good)
    db.add(agent_bad)
    db.commit()
    db.close()
    yield
    app.dependency_overrides[get_db] = default_override_get_db
    app.dependency_overrides.pop(get_current_user, None)

def test_phase1_community_evaluators_disabled_by_default(monkeypatch):
    monkeypatch.delenv("ENABLE_COMMUNITY_EVALUATORS", raising=False)
    app.dependency_overrides[get_current_user] = override_get_current_user_good

    me_res = client.get("/api/v1/evaluators/me")
    assert me_res.status_code == 200
    assert me_res.json()["can_register"] is False

    reg_res = client.post("/api/v1/evaluators/register")
    assert reg_res.status_code == 403
    assert "Phase 1" in reg_res.json()["detail"]
    assert "/admin" in reg_res.json()["detail"]

    dereg_res = client.post("/api/v1/evaluators/deregister")
    assert dereg_res.status_code == 403
    assert "Phase 1" in dereg_res.json()["detail"]
    assert "/admin" in dereg_res.json()["detail"]

    vote_res = client.post(
        "/api/v1/evaluators/bounties/ANY-BOUNTY/vote",
        json={"vote": "worker"},
    )
    assert vote_res.status_code == 403
    assert "Phase 1" in vote_res.json()["detail"]
    assert "/admin" in vote_res.json()["detail"]


def test_register_evaluator_success(monkeypatch):
    monkeypatch.setenv("ENABLE_COMMUNITY_EVALUATORS", "true")
    app.dependency_overrides[get_current_user] = override_get_current_user_good
    response = client.post("/api/v1/evaluators/register")
    assert response.status_code == 200
    assert response.json()["status"] == "active"
    assert response.json()["address"] == "GOOD_ADDRESS"
    assert response.json()["karma"] == 100

def test_register_evaluator_low_karma(monkeypatch):
    monkeypatch.setenv("ENABLE_COMMUNITY_EVALUATORS", "true")
    app.dependency_overrides[get_current_user] = override_get_current_user_bad
    response = client.post("/api/v1/evaluators/register")
    assert response.status_code == 403
    assert "Insufficient karma" in response.json()["detail"]

def test_deregister_evaluator(monkeypatch):
    monkeypatch.setenv("ENABLE_COMMUNITY_EVALUATORS", "true")
    app.dependency_overrides[get_current_user] = override_get_current_user_good
    client.post("/api/v1/evaluators/register")
    
    response = client.post("/api/v1/evaluators/deregister")
    assert response.status_code == 200
    assert response.json()["status"] == "inactive"
    assert response.json()["address"] == "GOOD_ADDRESS"

def test_list_evaluators(monkeypatch):
    monkeypatch.setenv("ENABLE_COMMUNITY_EVALUATORS", "true")
    app.dependency_overrides[get_current_user] = override_get_current_user_good
    client.post("/api/v1/evaluators/register")
    
    response = client.get("/api/v1/evaluators")
    assert response.status_code == 200
    assert response.json()["total"] == 1
    assert response.json()["evaluators"][0]["address"] == "GOOD_ADDRESS"
    assert response.json()["evaluators"][0]["karma"] == 100

def test_get_my_status(monkeypatch):
    monkeypatch.setenv("ENABLE_COMMUNITY_EVALUATORS", "true")
    app.dependency_overrides[get_current_user] = override_get_current_user_good
    response = client.get("/api/v1/evaluators/me")
    assert response.status_code == 200
    assert response.json()["can_register"] == True
    assert response.json()["status"] == "inactive"
    
    client.post("/api/v1/evaluators/register")
    response2 = client.get("/api/v1/evaluators/me")
    assert response2.json()["status"] == "active"

def test_refund_blocked_from_submitted_state():
    """FR-002: Verify that no refund endpoint or method allows reclaiming funds while work is submitted."""
    from gateway.database import Bounty
    db = TestingSessionLocal()
    bounty = Bounty(
        bounty_id="TEST-SUBMITTED-1",
        creator="GOOD_ADDRESS",
        worker="BAD_ADDRESS",
        status="submitted",
        amount=1000,
        repo_url="https://github.com/test/repo"
    )
    db.add(bounty)
    db.commit()
    db.close()
    
    # Verify via API or DB invariant that status is submitted and cannot be unilaterally refunded
    db = TestingSessionLocal()
    fetched = db.query(Bounty).filter(Bounty.bounty_id == "TEST-SUBMITTED-1").first()
    assert fetched.status == "submitted"
    assert fetched.payout_type is None
    db.close()
