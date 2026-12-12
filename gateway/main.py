from .schemas import HealthResponse
import os
from datetime import datetime, UTC
from contextlib import asynccontextmanager
from fastapi import FastAPI, Request, Response
from fastapi.staticfiles import StaticFiles
from sqlalchemy import text

from .database import init_db, async_engine
from .config import settings
from .rate_limiter import RateLimitMiddleware
from .algod_client import NODE_ENV, is_sandbox
# from .middleware.x402 import X402Middleware
from .middleware import (
    SecurityHeadersMiddleware,
    RequestSizeLimitMiddleware,
    CORSAllowlistMiddleware,
    WebhookApiKeyAuthMiddleware,
    GitHubWebhookSignatureMiddleware,
)
import asyncio
from .broker import broker
from .worker import indexer_worker
from .routers import (
    auth, bounties, algorand, agents,
    notifications, events, webhooks, oidc, evaluators, admin, terms, coldstart, reputation
)
from .screening import router as screening_router

# Initialize database
init_db()

# CORS origins allowlist – matches deployed frontend + local dev + vantage-labs domain
_BASE_ALLOWED_ORIGINS: list[str] = [
    "https://algo-bounty-frontend-*.us-central1.run.app",
    "https://algo-bounty-frontend-*.uc.a.run.app",
    "https://algo-bounty-frontend-*.a.run.app",
    "https://vantage-labs.com",
    "https://*.vantage-labs.com",
    "http://localhost:3000",
    "http://localhost:3001",
    "http://127.0.0.1:3000",
    "http://127.0.0.1:3001",
]


def get_allowed_origins(cors_origins_env: str | None = None) -> list[str]:
    """Combine default CORS origins with comma-separated entries from CORS_ORIGINS."""
    raw = (
        cors_origins_env
        if cors_origins_env is not None
        else os.environ.get("CORS_ORIGINS", "")
    )
    origins: list[str] = list(_BASE_ALLOWED_ORIGINS)
    seen = set(origins)
    for item in raw.split(","):
        origin = item.strip().rstrip("/")
        if origin and origin not in seen:
            origins.append(origin)
            seen.add(origin)
    return origins


ALLOWED_ORIGINS: list[str] = get_allowed_origins()

@asynccontextmanager
async def lifespan(app: FastAPI):
    # Verify GitHub App configuration
    if settings.ALGORAND_NETWORK != "sandbox" and not os.environ.get("TESTING") == "True":
        if not settings.GITHUB_APP_ID or not settings.GITHUB_PRIVATE_KEY:
            raise RuntimeError("GitHub App Configuration Error: GITHUB_APP_ID and GITHUB_PRIVATE_KEY must be set.")

    # Start SSE cleanup background task on app startup
    await broker.start_cleanup()
    print(f"[SSE] Started cleanup task (interval={broker.CLEANUP_INTERVAL_SECONDS}s, stale_timeout={broker.STALE_TIMEOUT_SECONDS}s)")

    # Start indexer polling background task inside gateway lifespan by default
    run_indexer = os.environ.get("RUN_INDEXER", "true")
    if run_indexer.lower() == "true":
        asyncio.create_task(indexer_worker())
        print("[INDEXER] Started background indexer polling task")
    else:
        print("[INDEXER] Background indexer polling task disabled")

    yield

app = FastAPI(title="AlgoBounty Gateway", version="1.0.0", lifespan=lifespan)

# ── Middleware (order matters: top to bottom, bottom to top) ──────

# 1. Request size limit (runs first on incoming requests, innermost base middleware)
app.add_middleware(RequestSizeLimitMiddleware)

# 2. Security headers (runs on outgoing responses)
app.add_middleware(SecurityHeadersMiddleware)

# 3. Webhook API key auth – protects webhook endpoints
app.add_middleware(WebhookApiKeyAuthMiddleware)

# 4.5. x402 Header Protocol Middleware (Enabled only for testing, disabled otherwise)
import os
if os.environ.get("TESTING") == "True":
    from .middleware.x402 import X402Middleware
    app.add_middleware(X402Middleware)

# 5. GitHub webhook signature verification
app.add_middleware(GitHubWebhookSignatureMiddleware)

# 5. Rate limiting – protects public endpoints from DDoS / spam
app.add_middleware(RateLimitMiddleware)

# 6. CORS with origin allowlist (MUST BE OUTERMOST so it catches RateLimit/Auth responses)
app.add_middleware(CORSAllowlistMiddleware, allowed_origins=ALLOWED_ORIGINS)

# Algorand network config
sandbox_active = is_sandbox()
print(f"[WEB3] Algorand network: {NODE_ENV} (sandbox={sandbox_active})")

# ── Health Check ─────────────────────────────────────────────────

@app.get("/health", response_model=HealthResponse)
async def health_check(response: Response):
    """Public health check endpoint for load balancers and monitoring."""
    status = "healthy"
    db_status = "ok"

    try:
        async with async_engine.connect() as conn:
            await conn.execute(text("SELECT 1"))
    except Exception as e:
        status = "degraded"
        db_status = "down"
        response.status_code = 503

    return {
        "status": status,
        "service": "algobounty-gateway",
        "timestamp": datetime.now(UTC).isoformat().replace("+00:00", "Z"),
        "version": app.version,
        "sandbox_active": sandbox_active,
        "node_env": NODE_ENV,
        "db": db_status,
    }

# ── Exception Handlers ───────────────────────────────────────────

import traceback
import sys
from fastapi.responses import JSONResponse

@app.exception_handler(Exception)
async def global_exception_handler(request: Request, exc: Exception):
    """Catch-all handler for unhandled exceptions to ensure they are logged and return CORS headers."""
    print(f"[ERROR] Unhandled exception: {exc}", file=sys.stderr)
    traceback.print_exc(file=sys.stderr)
    return JSONResponse(
        status_code=500,
        content={
            "detail": "Internal Server Error"
        }
    )

# ── API Routers ──────────────────────────────────────────────────

app.include_router(auth.router)
app.include_router(bounties.router)
app.include_router(algorand.router)
app.include_router(agents.router)
app.include_router(notifications.router)
app.include_router(events.router)
app.include_router(webhooks.router)
app.include_router(oidc.router)
app.include_router(evaluators.router)
app.include_router(admin.router)
app.include_router(terms.router)
app.include_router(coldstart.router)
app.include_router(reputation.router)
app.include_router(screening_router)

# Serve the frontend Dashboard directly under /dashboard
# Check if directory exists
if os.path.exists("dashboard"):
    app.mount("/dashboard", StaticFiles(directory="dashboard", html=True), name="dashboard")
    print("[SERVER] Mounted /dashboard static files.")

if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="0.0.0.0", port=8000)
