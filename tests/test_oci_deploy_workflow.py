"""Tests for OCI E2.1.Micro deployment bundle, GHCR workflow, and dynamic Supabase CSP."""

import os
from pathlib import Path
import re
from unittest.mock import patch

from fastapi import FastAPI
from fastapi.testclient import TestClient
import yaml

from gateway.middleware import SecurityHeadersMiddleware


REPO_ROOT = Path(__file__).resolve().parent.parent
OCI_WORKFLOW_PATH = REPO_ROOT / ".github" / "workflows" / "deploy-oci.yml"
LEGACY_WORKFLOW_PATH = REPO_ROOT / ".github" / "workflows" / "deploy.yml"
COMPOSE_PATH = REPO_ROOT / "deploy" / "oci-e2-micro" / "docker-compose.yml"
CADDYFILE_PATH = REPO_ROOT / "deploy" / "oci-e2-micro" / "Caddyfile"
ENV_EXAMPLE_PATH = REPO_ROOT / "deploy" / "oci-e2-micro" / ".env.gateway.example"
README_PATH = REPO_ROOT / "deploy" / "oci-e2-micro" / "README.md"
MIDDLEWARE_PATH = REPO_ROOT / "gateway" / "middleware" / "middleware.py"


def test_oci_deploy_workflow_structure():
    assert OCI_WORKFLOW_PATH.is_file(), f"Missing {OCI_WORKFLOW_PATH}"
    assert LEGACY_WORKFLOW_PATH.is_file(), "Existing Cloud Run deploy.yml must remain intact"

    raw = OCI_WORKFLOW_PATH.read_text(encoding="utf-8")
    workflow = yaml.safe_load(raw)

    assert "on" in workflow or True in workflow
    assert workflow["permissions"] == {"contents": "read", "packages": "write"}
    assert workflow["env"]["REGISTRY"] == "ghcr.io"
    assert workflow["env"]["IMAGE_NAME"] == "icanbenchurcat/algo-bounty-gateway"

    jobs = workflow["jobs"]
    assert {"test", "build-and-push", "deploy", "notify"}.issubset(jobs.keys())
    assert "git ls-remote origin refs/heads/main" in raw
    assert "linux/amd64" in raw
    assert "gateway/Dockerfile" in raw
    assert "DEPLOY_HOST" in raw
    assert "DEPLOY_SSH_KEY" in raw
    assert "DEPLOY_USER" in raw
    assert "OCI_BOUNTY_VM_HOST" not in raw
    assert "OCI_VM_SSH_KEY" not in raw
    assert "::warning::SSH deployment skipped" in raw
    assert "::notice::Skipping SSH deploy" not in raw


def test_oci_env_example_documents_testnet_defaults():
    assert ENV_EXAMPLE_PATH.is_file(), f"Missing {ENV_EXAMPLE_PATH}"
    env_example = ENV_EXAMPLE_PATH.read_text(encoding="utf-8")

    assert "ALGORAND_NETWORK=testnet" in env_example
    assert "gateway/deploy_escrow.py" in env_example
    assert "ESCROW_TEMPLATE_APP_ID=" in env_example
    assert "REQUIRE_STEWARD_VC=true" in env_example
    assert "KYA_PUBLIC_KEY=" in env_example


def test_oci_compose_limits_and_internal_kya_wiring():
    assert COMPOSE_PATH.is_file(), f"Missing {COMPOSE_PATH}"
    compose = yaml.safe_load(COMPOSE_PATH.read_text(encoding="utf-8"))
    services = compose["services"]

    assert {"gateway", "kya", "caddy", "watchtower"}.issubset(services.keys())
    assert services["gateway"]["mem_limit"] == "320m"
    assert services["kya"]["mem_limit"] == "192m"
    assert services["caddy"]["mem_limit"] == "64m"
    assert services["watchtower"]["mem_limit"] == "32m"

    gw_cmd = " ".join(str(x) for x in services["gateway"]["command"])
    assert "-w 1" in gw_cmd

    gw_env = services["gateway"]["environment"]
    assert "KYA_SERVICE_URL=http://kya:3000" in gw_env
    assert "RUN_INDEXER=true" in gw_env


def test_oci_caddyfile_routes_and_security():
    assert CADDYFILE_PATH.is_file(), f"Missing {CADDYFILE_PATH}"
    caddy = CADDYFILE_PATH.read_text(encoding="utf-8")
    assert "admin off" in caddy
    assert re.search(r"^algo-bounty\.duckdns\.org\s*\{", caddy, re.MULTILINE)
    assert "reverse_proxy gateway:8080" in caddy
    assert re.search(r"^kya-service\.duckdns\.org\s*\{", caddy, re.MULTILINE)
    assert "reverse_proxy kya:3000" in caddy


def test_oci_bundle_has_no_hardcoded_secrets():
    secret_patterns = [
        re.compile(r"BEGIN [A-Z ]*PRIVATE KEY"),
        re.compile(r"sb_secret_[A-Za-z0-9_-]{8,}"),
        re.compile(r"eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}"),
        re.compile(r"DUCKDNS_TOKEN=[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}", re.I),
    ]
    for path in (OCI_WORKFLOW_PATH, COMPOSE_PATH, CADDYFILE_PATH, ENV_EXAMPLE_PATH, README_PATH):
        assert path.is_file(), f"Missing {path}"
        content = path.read_text(encoding="utf-8")
        for pattern in secret_patterns:
            assert not pattern.search(content), f"Potential secret matched {pattern.pattern} in {path}"


def test_security_headers_csp_derives_supabase_origin_dynamically():
    middleware_src = MIDDLEWARE_PATH.read_text(encoding="utf-8")
    assert "mtivcwposaunlsiefwre.supabase.co" not in middleware_src

    app = FastAPI()
    app.add_middleware(SecurityHeadersMiddleware)

    @app.get("/")
    def index():
        return {"status": "ok"}

    client = TestClient(app)

    with patch.dict(os.environ, {"SUPABASE_URL": "https://psbglalqguywiiqikrvw.supabase.co/rest/v1"}):
        res = client.get("/")
        assert res.status_code == 200
        csp = res.headers["Content-Security-Policy"]
        assert "connect-src 'self' https://psbglalqguywiiqikrvw.supabase.co;" in csp

    with patch.dict(os.environ, {"SUPABASE_URL": ""}):
        res_empty = client.get("/")
        assert res_empty.status_code == 200
        assert "connect-src 'self' https://*.supabase.co;" in res_empty.headers["Content-Security-Policy"]

    with patch.dict(os.environ, {"SUPABASE_URL": "not-a-valid-url"}):
        res_invalid = client.get("/")
        assert res_invalid.status_code == 200
        assert "connect-src 'self' https://*.supabase.co;" in res_invalid.headers["Content-Security-Policy"]
