#!/usr/bin/env bash
set -euo pipefail

# Provision GCP Cloud Monitoring uptime checks, log-based metrics, and alerting
# policies for AlgoBounty Cloud Run services (TestNet or MainNet).
#
# Usage:
#   PROJECT_ID=soul-seeker-500816 \
#   REGION=us-central1 \
#   SERVICE_NAME=algo-bounty-gateway-mainnet \
#   GATEWAY_URL=https://algo-bounty-gateway-mainnet-xxxx-uc.a.run.app \
#   NOTIFICATION_CHANNEL=projects/soul-seeker-500816/notificationChannels/123456 \
#   ./scripts/setup_gcp_monitoring.sh [--dry-run]

PROJECT_ID="${PROJECT_ID:-soul-seeker-500816}"
REGION="${REGION:-us-central1}"
SERVICE_NAME="${SERVICE_NAME:-algo-bounty-gateway-mainnet}"
GATEWAY_URL="${GATEWAY_URL:-}"
NOTIFICATION_CHANNEL="${NOTIFICATION_CHANNEL:-}"
DRY_RUN="false"

usage() {
  cat <<'EOF'
Usage: setup_gcp_monitoring.sh [options]

Options:
  --project ID                GCP project ID (env: PROJECT_ID, default: soul-seeker-500816)
  --region REGION             Cloud Run region (env: REGION, default: us-central1)
  --service NAME              Cloud Run gateway service name (env: SERVICE_NAME, default: algo-bounty-gateway-mainnet)
  --gateway-url URL           Public HTTPS base URL of the gateway (env: GATEWAY_URL)
  --notification-channel ID   Cloud Monitoring notification channel resource name (env: NOTIFICATION_CHANNEL)
  --dry-run                   Print gcloud commands and policy JSON without mutating GCP
  -h, --help                  Show this help message
EOF
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --project)
      PROJECT_ID="$2"
      shift 2
      ;;
    --region)
      REGION="$2"
      shift 2
      ;;
    --service)
      SERVICE_NAME="$2"
      shift 2
      ;;
    --gateway-url)
      GATEWAY_URL="$2"
      shift 2
      ;;
    --notification-channel)
      NOTIFICATION_CHANNEL="$2"
      shift 2
      ;;
    --dry-run)
      DRY_RUN="true"
      shift
      ;;
    -h|--help)
      usage
      exit 0
      ;;
    *)
      echo "ERROR: Unknown argument: $1" >&2
      usage >&2
      exit 1
      ;;
  esac
done

if [[ -z "${GATEWAY_URL}" ]]; then
  if [[ "${DRY_RUN}" == "true" ]]; then
    GATEWAY_URL="https://${SERVICE_NAME}-example-uc.a.run.app"
  else
    echo "ERROR: --gateway-url or GATEWAY_URL is required." >&2
    exit 1
  fi
fi

GATEWAY_HOST="${GATEWAY_URL#https://}"
GATEWAY_HOST="${GATEWAY_HOST#http://}"
GATEWAY_HOST="${GATEWAY_HOST%%/*}"

METRIC_PREFIX="${SERVICE_NAME//-/_}"
TMP_DIR="$(mktemp -d)"
trap 'rm -rf "${TMP_DIR}"' EXIT

run_cmd() {
  if [[ "${DRY_RUN}" == "true" ]]; then
    printf '[DRY-RUN]'
    printf ' %q' "$@"
    printf '\n'
  else
    "$@"
  fi
}

create_or_update_log_metric() {
  local metric_name="$1"
  local description="$2"
  local filter="$3"

  if [[ "${DRY_RUN}" == "true" ]]; then
    run_cmd gcloud logging metrics create "${metric_name}" \
      --project="${PROJECT_ID}" \
      --description="${description}" \
      --log-filter="${filter}"
    return 0
  fi

  if gcloud logging metrics describe "${metric_name}" --project="${PROJECT_ID}" >/dev/null 2>&1; then
    gcloud logging metrics update "${metric_name}" \
      --project="${PROJECT_ID}" \
      --description="${description}" \
      --log-filter="${filter}"
  else
    gcloud logging metrics create "${metric_name}" \
      --project="${PROJECT_ID}" \
      --description="${description}" \
      --log-filter="${filter}"
  fi
}

NOTIFICATION_CHANNELS_JSON="[]"
if [[ -n "${NOTIFICATION_CHANNEL}" ]]; then
  NOTIFICATION_CHANNELS_JSON="[\"${NOTIFICATION_CHANNEL}\"]"
fi

echo "=== AlgoBounty GCP Cloud Monitoring Setup ==="
echo "Project:              ${PROJECT_ID}"
echo "Region:               ${REGION}"
echo "Service:              ${SERVICE_NAME}"
echo "Gateway URL:          ${GATEWAY_URL} (host: ${GATEWAY_HOST})"
echo "Notification Channel: ${NOTIFICATION_CHANNEL:-<none>}"
echo "Dry Run:              ${DRY_RUN}"
echo

# ---------------------------------------------------------------------------
# 1. /health HTTPS Uptime Check
# ---------------------------------------------------------------------------
UPTIME_DISPLAY_NAME="${SERVICE_NAME}-health-uptime"
run_cmd gcloud monitoring uptime create "${UPTIME_DISPLAY_NAME}" \
  --project="${PROJECT_ID}" \
  --resource-type="uptime-url" \
  --resource-labels="host=${GATEWAY_HOST},project_id=${PROJECT_ID}" \
  --protocol="https" \
  --path="/health" \
  --port="443" \
  --period="1" \
  --timeout="10" \
  --status-classes="2xx" \
  --matcher-content='"db":"ok"' \
  --matcher-type="contains-string"

# ---------------------------------------------------------------------------
# 2. Log-Based Metrics (Indexer, KYA Fail-Closed 503, Hot-Wallet & RPC)
# ---------------------------------------------------------------------------
INDEXER_METRIC="${METRIC_PREFIX}_indexer_errors"
INDEXER_FILTER="resource.type=\"cloud_run_revision\" AND resource.labels.service_name=\"${SERVICE_NAME}\" AND resource.labels.location=\"${REGION}\" AND (textPayload:\"[WORKER] Polling error\" OR textPayload:\"[WORKER] Fatal error\" OR textPayload:\"[WORKER] Indexer polling worker stopped\" OR jsonPayload.message:\"[WORKER] Polling error\")"

KYA_METRIC="${METRIC_PREFIX}_kya_fail_closed_503"
KYA_FILTER="resource.type=\"cloud_run_revision\" AND resource.labels.service_name=\"${SERVICE_NAME}\" AND resource.labels.location=\"${REGION}\" AND (textPayload:\"failing closed\" OR textPayload:\"Sanctions screening service unavailable\" OR httpRequest.status=503)"

WALLET_RPC_METRIC="${METRIC_PREFIX}_algorand_rpc_wallet_errors"
WALLET_RPC_FILTER="resource.type=\"cloud_run_revision\" AND resource.labels.service_name=\"${SERVICE_NAME}\" AND resource.labels.location=\"${REGION}\" AND (textPayload:\"AlgodHTTPError\" OR textPayload:\"IndexerHTTPError\" OR textPayload:\"overspend\" OR textPayload:\"below min\" OR textPayload:\"insufficient\" OR (textPayload:\"algod\" AND severity>=ERROR) OR (textPayload:\"indexer\" AND severity>=ERROR))"

create_or_update_log_metric "${INDEXER_METRIC}" \
  "Embedded indexer worker polling/fatal errors for ${SERVICE_NAME}" \
  "${INDEXER_FILTER}"

create_or_update_log_metric "${KYA_METRIC}" \
  "KYA fail-closed HTTP 503 events for ${SERVICE_NAME}" \
  "${KYA_FILTER}"

create_or_update_log_metric "${WALLET_RPC_METRIC}" \
  "Platform hot-wallet balance and Algorand RPC/Indexer errors for ${SERVICE_NAME}" \
  "${WALLET_RPC_FILTER}"

# ---------------------------------------------------------------------------
# 3. Alert Policy JSON Definitions
# ---------------------------------------------------------------------------
cat > "${TMP_DIR}/policy-health-uptime.json" <<EOF
{
  "displayName": "[${SERVICE_NAME}] /health Uptime Check Failure",
  "combiner": "OR",
  "documentation": {
    "content": "Cloud Monitoring /health uptime check failed for ${SERVICE_NAME} (${GATEWAY_URL}/health). Verify Cloud Run container readiness (--min-instances=1) and Supabase DB connectivity.",
    "mimeType": "text/markdown"
  },
  "conditions": [
    {
      "displayName": "/health uptime check passed == false",
      "conditionThreshold": {
        "filter": "resource.type = \"uptime_url\" AND metric.type = \"monitoring.googleapis.com/uptime_check/check_passed\" AND resource.labels.host = \"${GATEWAY_HOST}\"",
        "aggregations": [
          {
            "alignmentPeriod": "60s",
            "crossSeriesReducer": "REDUCE_COUNT_FALSE",
            "perSeriesAligner": "ALIGN_NEXT_OLDER"
          }
        ],
        "comparison": "COMPARISON_GT",
        "thresholdValue": 1,
        "duration": "120s",
        "trigger": {
          "count": 1
        }
      }
    }
  ],
  "notificationChannels": ${NOTIFICATION_CHANNELS_JSON},
  "enabled": true
}
EOF

cat > "${TMP_DIR}/policy-indexer-liveness.json" <<EOF
{
  "displayName": "[${SERVICE_NAME}] Embedded Indexer Liveness & Error Rate",
  "combiner": "OR",
  "documentation": {
    "content": "Embedded indexer_worker() (RUN_INDEXER=true, --max-instances=1) logged repeated polling or fatal errors in ${SERVICE_NAME}. Check Algorand Indexer RPC, DB sessions, and container memory.",
    "mimeType": "text/markdown"
  },
  "conditions": [
    {
      "displayName": "Indexer worker error count > 3 in 5m",
      "conditionThreshold": {
        "filter": "resource.type = \"cloud_run_revision\" AND metric.type = \"logging.googleapis.com/user/${INDEXER_METRIC}\"",
        "aggregations": [
          {
            "alignmentPeriod": "300s",
            "crossSeriesReducer": "REDUCE_SUM",
            "perSeriesAligner": "ALIGN_DELTA"
          }
        ],
        "comparison": "COMPARISON_GT",
        "thresholdValue": 3,
        "duration": "60s",
        "trigger": {
          "count": 1
        }
      }
    }
  ],
  "notificationChannels": ${NOTIFICATION_CHANNELS_JSON},
  "enabled": true
}
EOF

cat > "${TMP_DIR}/policy-kya-screening.json" <<EOF
{
  "displayName": "[${SERVICE_NAME}] KYA Fail-Closed HTTP 503 Rate & p95 Latency",
  "combiner": "OR",
  "documentation": {
    "content": "KYA screening (REQUIRE_SCREENING=true) is failing closed with HTTP 503 or gateway p95 latency exceeded 2000ms. Verify KYA_SERVICE_URL and KYA_API_KEY.",
    "mimeType": "text/markdown"
  },
  "conditions": [
    {
      "displayName": "KYA fail-closed 503 count > 0 in 5m",
      "conditionThreshold": {
        "filter": "resource.type = \"cloud_run_revision\" AND metric.type = \"logging.googleapis.com/user/${KYA_METRIC}\"",
        "aggregations": [
          {
            "alignmentPeriod": "300s",
            "crossSeriesReducer": "REDUCE_SUM",
            "perSeriesAligner": "ALIGN_DELTA"
          }
        ],
        "comparison": "COMPARISON_GT",
        "thresholdValue": 0,
        "duration": "60s",
        "trigger": {
          "count": 1
        }
      }
    },
    {
      "displayName": "Cloud Run request p95 latency > 2000ms",
      "conditionThreshold": {
        "filter": "resource.type = \"cloud_run_revision\" AND resource.labels.service_name = \"${SERVICE_NAME}\" AND resource.labels.location = \"${REGION}\" AND metric.type = \"run.googleapis.com/request_latencies\"",
        "aggregations": [
          {
            "alignmentPeriod": "300s",
            "crossSeriesReducer": "REDUCE_PERCENTILE_95",
            "perSeriesAligner": "ALIGN_DELTA"
          }
        ],
        "comparison": "COMPARISON_GT",
        "thresholdValue": 2000,
        "duration": "300s",
        "trigger": {
          "count": 1
        }
      }
    }
  ],
  "notificationChannels": ${NOTIFICATION_CHANNELS_JSON},
  "enabled": true
}
EOF

cat > "${TMP_DIR}/policy-hotwallet-algorand-rpc.json" <<EOF
{
  "displayName": "[${SERVICE_NAME}] Hot-Wallet ALGO Balance & Algorand RPC/Indexer Errors",
  "combiner": "OR",
  "documentation": {
    "content": "Detected platform hot-wallet low-balance/overspend errors or Algorand RPC/Indexer failures in ${SERVICE_NAME}. Top up PLATFORM_PRIVATE_KEY wallet or verify MAINNET_ALGOD_URL / MAINNET_INDEXER_URL.",
    "mimeType": "text/markdown"
  },
  "conditions": [
    {
      "displayName": "Hot-wallet balance or Algorand RPC/Indexer error count > 2 in 5m",
      "conditionThreshold": {
        "filter": "resource.type = \"cloud_run_revision\" AND metric.type = \"logging.googleapis.com/user/${WALLET_RPC_METRIC}\"",
        "aggregations": [
          {
            "alignmentPeriod": "300s",
            "crossSeriesReducer": "REDUCE_SUM",
            "perSeriesAligner": "ALIGN_DELTA"
          }
        ],
        "comparison": "COMPARISON_GT",
        "thresholdValue": 2,
        "duration": "60s",
        "trigger": {
          "count": 1
        }
      }
    }
  ],
  "notificationChannels": ${NOTIFICATION_CHANNELS_JSON},
  "enabled": true
}
EOF

for policy_file in \
  "${TMP_DIR}/policy-health-uptime.json" \
  "${TMP_DIR}/policy-indexer-liveness.json" \
  "${TMP_DIR}/policy-kya-screening.json" \
  "${TMP_DIR}/policy-hotwallet-algorand-rpc.json"; do
  if [[ "${DRY_RUN}" == "true" ]]; then
    echo "--- Policy payload: $(basename "${policy_file}") ---"
    cat "${policy_file}"
  fi
  run_cmd gcloud monitoring policies create \
    --project="${PROJECT_ID}" \
    --policy-from-file="${policy_file}"
done

echo "Done."
