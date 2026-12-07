"""Tests for gateway CORS_ORIGINS configuration and static dashboard export readiness."""

from pathlib import Path
from fastapi import FastAPI
from fastapi.testclient import TestClient

from gateway.main import get_allowed_origins
from gateway.middleware import CORSAllowlistMiddleware


REPO_ROOT = Path(__file__).resolve().parent.parent
DASHBOARD_DIR = REPO_ROOT / "dashboard"


def test_get_allowed_origins_parses_static_frontend_origins():
    defaults = get_allowed_origins("")
    assert "http://localhost:3000" in defaults

    configured = get_allowed_origins(
        "https://algo-bounty.pages.dev, https://icanbenchurcat.github.io/ , https://*.algo-bounty.pages.dev"
    )
    assert "https://algo-bounty.pages.dev" in configured
    assert "https://icanbenchurcat.github.io" in configured
    assert "https://*.algo-bounty.pages.dev" in configured
    assert "http://localhost:3000" in configured


def test_cors_allowlist_middleware_accepts_cors_origins_env():
    allowed = get_allowed_origins(
        "https://algo-bounty.pages.dev,https://*.algo-bounty.pages.dev,https://icanbenchurcat.github.io"
    )
    app = FastAPI()
    app.add_middleware(CORSAllowlistMiddleware, allowed_origins=allowed)

    @app.get("/health")
    def health():
        return {"status": "healthy"}

    client = TestClient(app)

    for origin in (
        "https://algo-bounty.pages.dev",
        "https://preview-123.algo-bounty.pages.dev",
        "https://icanbenchurcat.github.io",
    ):
        res = client.get("/health", headers={"origin": origin})
        assert res.status_code == 200
        assert res.headers.get("access-control-allow-origin") == origin

        preflight = client.options(
            "/health",
            headers={
                "origin": origin,
                "access-control-request-method": "GET",
            },
        )
        assert preflight.status_code == 200
        assert preflight.headers.get("access-control-allow-origin") == origin

    disallowed = client.get("/health", headers={"origin": "https://evil.example.com"})
    assert disallowed.status_code == 200
    assert "access-control-allow-origin" not in disallowed.headers


def test_dashboard_static_export_config_and_docs():
    next_cfg = (DASHBOARD_DIR / "next.config.js").read_text(encoding="utf-8")
    assert "output: isStandalone ? 'standalone' : 'export'" in next_cfg
    assert "unoptimized: true" in next_cfg

    dockerfile = (DASHBOARD_DIR / "Dockerfile").read_text(encoding="utf-8")
    assert "NEXT_OUTPUT_MODE=standalone" in dockerfile

    redirects = (DASHBOARD_DIR / "public" / "_redirects").read_text(encoding="utf-8")
    assert "/bounties/* /bounties/_.html 200" in redirects
    assert "/agents/* /agents/_.html 200" in redirects

    vercel_cfg = (DASHBOARD_DIR / "vercel.json").read_text(encoding="utf-8")
    assert "/bounties/_.html" in vercel_cfg
    assert "/agents/_.html" in vercel_cfg

    import re

    deployment_doc = (DASHBOARD_DIR / "DEPLOYMENT.md").read_text(encoding="utf-8")
    assert "NEXT_PUBLIC_API_URL" in deployment_doc
    assert re.search(r"NEXT_PUBLIC_API_URL=https://algo-bounty\.duckdns\.org\b", deployment_doc)
    assert "CORS_ORIGINS" in deployment_doc
