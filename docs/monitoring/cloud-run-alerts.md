# AlgoBounty Cloud Run Deployment & Production Alerting Runbook

This runbook documents the Phase 1 vs Phase 2 Cloud Run topology, required GitHub environment variables and GCP Secret Manager secrets for TestNet and MainNet, and the four production alerting policies provisioned by [`scripts/setup_gcp_monitoring.sh`](../../scripts/setup_gcp_monitoring.sh).

---

## 1. Phase 1 Singleton Indexer vs Phase 2 Worker Split

### Phase 1 (Current): Embedded Indexer Inside Gateway (`RUN_INDEXER=true`)

In [`gateway/main.py`](../../gateway/main.py), the FastAPI `lifespan()` context manager reads `RUN_INDEXER` (default `"true"`) and starts `asyncio.create_task(indexer_worker())` from [`gateway/worker.py`](../../gateway/worker.py).

Because `indexer_worker()` runs inside the Cloud Run gateway container:

- **`--max-instances=1` is mandatory** on both `algo-bounty-gateway` (TestNet) and `algo-bounty-gateway-mainnet` (MainNet). Allowing Cloud Run to scale beyond 1 instance while `RUN_INDEXER=true` would start multiple concurrent `indexer_worker()` loops polling the same Algorand indexer rounds and writing competing state transitions/karma updates to the database.
- **`--min-instances=1` and `--no-cpu-throttling` are required** so Cloud Run keeps the container warm and continues allocating CPU to the background `indexer_worker()` polling loop (10-second cadence) when no HTTP requests are in flight.

### Phase 2 (Planned): Standalone `gateway/worker.py` Service (`RUN_INDEXER=false`)

When horizontal scaling of the HTTP API is needed:

1. Deploy [`gateway/worker.py`](../../gateway/worker.py) (`worker_app` + `indexer_worker()`) as a dedicated singleton Cloud Run service (`algo-bounty-indexer` / `algo-bounty-indexer-mainnet`) with `--command=python`, `--args=gateway/worker.py`, `--min-instances=1`, `--max-instances=1`, and `--no-cpu-throttling`.
2. Set `RUN_INDEXER=false` on the HTTP gateway service (`algo-bounty-gateway` / `algo-bounty-gateway-mainnet`).
3. Raise `--max-instances` on the HTTP gateway service to scale API/webhook traffic independently while keeping the chain indexer strictly single-instance.

---

## 2. GitHub Environment Variables & GCP Secret Manager Mapping

Workflow [`.github/workflows/deploy.yml`](../../.github/workflows/deploy.yml) supports manual dispatch (`workflow_dispatch.inputs.target`: `testnet` or `mainnet`) and reusable `workflow_call` (TestNet only).

### 2.1 GitHub Environments

| Environment | Job | Gateway Service | Frontend Service | Trigger Condition |
|---|---|---|---|---|
| `deployment` | `deploy-testnet` | `algo-bounty-gateway` | `algo-bounty-frontend` | `workflow_call` or `inputs.target == 'testnet'` |
| `mainnet` | `deploy-mainnet` | `algo-bounty-gateway-mainnet` | `algo-bounty-frontend-mainnet` | `workflow_dispatch` with `inputs.target == 'mainnet'` |

#### `deployment` (TestNet) Environment Variables & Secrets

- **GitHub Variables (`vars.*`, optional overrides)**:
  - `TESTNET_ESCROW_TEMPLATE_APP_ID` (defaults to workflow `env.ESCROW_TEMPLATE_APP_ID` = `"766298802"`)
  - `TESTNET_KYA_SERVICE_URL` (defaults to `'http://localhost:8001'`)
  - `TESTNET_ADMIN_ADDRESS` (defaults to `''`; falls back to `TREASURY_ADDRESS` in `gateway/config.py`)
  - `TESTNET_TREASURY_ADDRESS` (defaults to `''`; falls back to `PLATFORM_PRIVATE_KEY` address in `gateway/config.py`)
- **GitHub Secrets**:
  - `GCP_SA_KEY`

#### `mainnet` Environment Variables & Secrets

The `Validate MainNet Prerequisites` step in `deploy-mainnet` fails fast unless every required `vars.*` value below is populated and `MAINNET_ESCROW_TEMPLATE_APP_ID` is a positive integer distinct from the TestNet App ID (`766298802`):

- **GitHub Variables (`vars.*`, all required)**:
  - `MAINNET_ESCROW_TEMPLATE_APP_ID` (non-empty positive integer, `!= 766298802`)
  - `MAINNET_ADMIN_ADDRESS`
  - `MAINNET_TREASURY_ADDRESS`
  - `MAINNET_KYA_SERVICE_URL`
  - `MAINNET_ALGOD_URL`
  - `MAINNET_INDEXER_URL`
- **GitHub Secrets**:
  - `GCP_MAINNET_SA_KEY` (falls back to `GCP_SA_KEY` if `GCP_MAINNET_SA_KEY` is not set)

### 2.2 GCP Secret Manager Secrets (11 Required Per Network)

All 11 runtime secrets are injected via `--set-secrets` in `deploy.yml` for both TestNet and MainNet (isolated into `algobounty-mainnet-*` on MainNet):

| Gateway Env Var | TestNet GCP Secret Name | MainNet GCP Secret Name |
|---|---|---|
| `SUPABASE_URL` | `algobounty-supabase-url` | `algobounty-mainnet-supabase-url` |
| `DATABASE_URL` | `algobounty-db-url` | `algobounty-mainnet-db-url` |
| `SECRET_KEY` | `algobounty-jwt-secret` | `algobounty-mainnet-jwt-secret` |
| `PLATFORM_PRIVATE_KEY` | `algobounty_platform_private_key` | `algobounty-mainnet-platform-private-key` |
| `GITHUB_WEBHOOK_SECRET` | `algobounty-github-webhook-secret` | `algobounty-mainnet-github-webhook-secret` |
| `SUPABASE_SERVICE_ROLE_KEY` | `algobounty_supabase_service_role_key` | `algobounty-mainnet-supabase-service-role-key` |
| `GITHUB_PRIVATE_KEY` | `algobounty-github-private-key` | `algobounty-mainnet-github-private-key` |
| `GITHUB_APP_ID` | `algobounty-github-app-id` | `algobounty-mainnet-github-app-id` |
| `GITHUB_TOKEN` | `algobounty-github-token` | `algobounty-mainnet-github-token` |
| `WEBHOOK_API_KEY` | `algobounty-webhook-api-key` | `algobounty-mainnet-webhook-api-key` |
| `KYA_API_KEY` | `algobounty-kya-api-key` | `algobounty-mainnet-kya-api-key` |

---

## 3. Production Alerting Policies

Use [`scripts/setup_gcp_monitoring.sh`](../../scripts/setup_gcp_monitoring.sh) to provision the four Cloud Monitoring policies below against a deployed Cloud Run gateway service.

### Policy 1: `/health` Uptime Check

- **Target**: `GET https://<GATEWAY_HOST>/health` (implemented in [`gateway/main.py`](../../gateway/main.py)).
- **Behavior**: `/health` executes `SELECT 1` against `async_engine` and returns HTTP `200` with `"status": "healthy"` and `"db": "ok"`, or HTTP `503` with `"status": "degraded"` and `"db": "down"` if the database is unreachable.
- **Check configuration**:
  - Protocol: `HTTPS`, path `/health`, period `60s`, timeout `10s`.
  - Expect HTTP `200` and JSON body match `"db": "ok"`.
- **Alert condition**: Uptime check fails from multiple probe regions for `>= 2 minutes`.
- **Triage**: Inspect Cloud Run revisions, Cloud Logging for DB connection errors (`DATABASE_URL` / Supabase pooler exhaustion), and verify `--min-instances=1` container readiness.

### Policy 2: Embedded Indexer Liveness & Error Rate

- **Target**: Logs emitted by `gateway/main.py` (`[INDEXER]`) and `gateway/worker.py` (`[WORKER]`) for the target Cloud Run service.
- **Signals**:
  - **Error rate metric**: Log-based counter matching `[WORKER] Polling error:`, `[WORKER] Fatal error:`, or `[WORKER] Indexer polling worker stopped.`
  - **Liveness / heartbeat absence**: When `RUN_INDEXER=true` and `min-instances=1`, monitor for sudden container restarts/OOMs or sustained polling errors across consecutive 10-second poll intervals (`threshold > 3 errors / 5 min`).
- **Triage**: Check Algorand Indexer connectivity (`TESTNET_INDEXER_URL` / `MAINNET_INDEXER_URL`), DB session failures inside `indexer_worker()`, and container memory utilization (`512Mi` limit).

### Policy 3: KYA Fail-Closed HTTP 503 Rate & p95 Latency

- **Context**: In [`gateway/screening.py`](../../gateway/screening.py), `_should_fail_closed()` returns `True` whenever `REQUIRE_SCREENING=true` and `ALGORAND_NETWORK` is `"testnet"` or `"mainnet"`. Any KYA upstream failure, timeout, invalid JSON, or non-200/403 status raises `HTTPException(status_code=503, detail="Sanctions screening service unavailable")` and logs `failing closed (network=...)`.
- **Signals**:
  - **Fail-closed HTTP 503 rate**: Log-based metric matching `failing closed` or `Sanctions screening service unavailable` (plus Cloud Run `run.googleapis.com/request_count` with `response_code=503`), alerting when `> 0` sustained over `5 minutes` or spikes above threshold.
  - **Gateway p95 latency**: Cloud Run metric `run.googleapis.com/request_latencies` (`ALIGN_PERCENTILE_95`) alerting when p95 exceeds `2000 ms` over `5 minutes` (early warning for slow `KYA_SERVICE_URL/api/v1/screen` responses before timeouts trigger fail-closed 503s).
- **Triage**: Verify `KYA_SERVICE_URL` reachability, `KYA_API_KEY` validity, and KYA service health. Never disable `REQUIRE_SCREENING` in MainNet as a workaround.

### Policy 4: Platform Hot-Wallet ALGO Balance & MainNet Algorand RPC/Indexer Error Rate

- **Context**: The platform wallet (`PLATFORM_PRIVATE_KEY` -> `get_default_account()` in [`gateway/algod_client.py`](../../gateway/algod_client.py)) signs on-chain transactions and funds minimum balance / transaction fees; MainNet operations depend on `MAINNET_ALGOD_URL` and `MAINNET_INDEXER_URL`.
- **Signals**:
  - **Hot-wallet ALGO balance**: Alert when the platform wallet (`ADMIN_ADDRESS` / `TREASURY_ADDRESS` / `get_default_account().address`) balance drops below operational threshold (e.g., `< 50 ALGO` warning, `< 10 ALGO` critical) or on-chain transaction logs indicate insufficient balance / overspend (`overspend`, `below min`, `insufficient`).
  - **Algorand RPC / Indexer error rate**: Log-based metric tracking Algod/Indexer failures (`algod`, `indexer`, `429`, `502`, `503`, `504`, `timeout`, `URLError`, `AlgodHTTPError`, `IndexerHTTPError`) across gateway and worker logs, alerting when error rate exceeds threshold over `5 minutes`.
- **Triage**: Top up the platform hot wallet immediately if balance is low; if Nodely or configured `MAINNET_ALGOD_URL` / `MAINNET_INDEXER_URL` is rate-limiting or degraded, rotate to a dedicated/paid Algorand RPC endpoint via GitHub `mainnet` environment variables and redeploy.

---

## 4. Provisioning Commands

Preview all `gcloud` commands and policy payloads without mutating GCP resources:

```bash
./scripts/setup_gcp_monitoring.sh \
  --project soul-seeker-500816 \
  --region us-central1 \
  --service algo-bounty-gateway-mainnet \
  --gateway-url https://algo-bounty-gateway-mainnet-xxxx-uc.a.run.app \
  --notification-channel projects/soul-seeker-500816/notificationChannels/<CHANNEL_ID> \
  --dry-run
```

Run without `--dry-run` once MainNet is deployed and your `gcloud` identity has `roles/monitoring.editor` and `roles/logging.configWriter`.
