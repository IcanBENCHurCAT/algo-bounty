"""Tests for .github/workflows/deploy.yml, monitoring docs, and GCP alerting script."""

from pathlib import Path
import re
import yaml

REPO_ROOT = Path(__file__).resolve().parent.parent
DEPLOY_WORKFLOW_PATH = REPO_ROOT / ".github" / "workflows" / "deploy.yml"
ALERTS_DOC_PATH = REPO_ROOT / "docs" / "monitoring" / "cloud-run-alerts.md"
MONITORING_SCRIPT_PATH = REPO_ROOT / "scripts" / "setup_gcp_monitoring.sh"

REQUIRED_GATEWAY_VARS_AND_SECRETS = {
    "GITHUB_APP_ID",
    "GITHUB_PRIVATE_KEY",
    "GITHUB_TOKEN",
    "WEBHOOK_API_KEY",
    "SECRET_KEY",
    "PLATFORM_PRIVATE_KEY",
    "GITHUB_WEBHOOK_SECRET",
    "ADMIN_ADDRESS",
    "TREASURY_ADDRESS",
    "REQUIRE_SCREENING",
    "KYA_SERVICE_URL",
    "KYA_API_KEY",
    "ESCROW_TEMPLATE_APP_ID",
    "SUPABASE_URL",
    "DATABASE_URL",
    "SUPABASE_SERVICE_ROLE_KEY",
    "ALGORAND_NETWORK",
    "RUN_INDEXER",
}


def _load_deploy_workflow() -> dict:
    with DEPLOY_WORKFLOW_PATH.open("r", encoding="utf-8") as fh:
        return yaml.safe_load(fh)


def _find_step(job: dict, step_id: str) -> dict:
    for step in job.get("steps", []):
        if step.get("id") == step_id:
            return step
    raise AssertionError(f"Step with id={step_id!r} not found in job")


def _extract_kv_map(flags: str, flag_name: str) -> dict[str, str]:
    """Parse --set-env-vars=... or --set-secrets=... from Cloud Run flags block."""
    pattern = re.compile(rf"{re.escape(flag_name)}=([^\n]+)")
    match = pattern.search(flags)
    assert match, f"{flag_name} not found in flags:\n{flags}"
    entries = match.group(1).strip().split(",")
    result: dict[str, str] = {}
    for entry in entries:
        key, value = entry.split("=", 1)
        result[key.strip()] = value.strip()
    return result


def test_workflow_triggers_and_jobs_exist():
    workflow = _load_deploy_workflow()
    triggers = workflow.get("on") or workflow.get(True)
    assert isinstance(triggers, dict)
    assert "workflow_dispatch" in triggers
    assert "workflow_call" in triggers

    target_input = triggers["workflow_dispatch"]["inputs"]["target"]
    assert target_input["type"] == "choice"
    assert target_input["default"] == "testnet"
    assert set(target_input["options"]) == {"testnet", "mainnet"}

    jobs = workflow["jobs"]
    assert "deploy-testnet" in jobs
    assert "deploy-mainnet" in jobs


def test_deploy_environments_and_isolated_services():
    workflow = _load_deploy_workflow()
    env_vars = workflow.get("env", {})
    jobs = workflow["jobs"]

    testnet_job = jobs["deploy-testnet"]
    mainnet_job = jobs["deploy-mainnet"]

    assert testnet_job["environment"] == "deployment"
    assert mainnet_job["environment"] == "mainnet"

    testnet_gw = _find_step(testnet_job, "deploy_gateway")["with"]["service"]
    testnet_fe = _find_step(testnet_job, "deploy_frontend")["with"]["service"]
    mainnet_gw = _find_step(mainnet_job, "deploy_gateway_mainnet")["with"]["service"]
    mainnet_fe = _find_step(mainnet_job, "deploy_frontend_mainnet")["with"]["service"]

    resolved_testnet_gw = (
        env_vars["GATEWAY_SERVICE"] if "GATEWAY_SERVICE" in testnet_gw else testnet_gw
    )
    resolved_testnet_fe = (
        env_vars["FRONTEND_SERVICE"] if "FRONTEND_SERVICE" in testnet_fe else testnet_fe
    )
    resolved_mainnet_gw = (
        env_vars["MAINNET_GATEWAY_SERVICE"]
        if "MAINNET_GATEWAY_SERVICE" in mainnet_gw
        else mainnet_gw
    )
    resolved_mainnet_fe = (
        env_vars["MAINNET_FRONTEND_SERVICE"]
        if "MAINNET_FRONTEND_SERVICE" in mainnet_fe
        else mainnet_fe
    )

    assert resolved_testnet_gw == "algo-bounty-gateway"
    assert resolved_testnet_fe == "algo-bounty-frontend"
    assert resolved_mainnet_gw == "algo-bounty-gateway-mainnet"
    assert resolved_mainnet_fe == "algo-bounty-frontend-mainnet"
    assert resolved_testnet_gw != resolved_mainnet_gw
    assert resolved_testnet_fe != resolved_mainnet_fe


def test_mainnet_gating_and_prerequisite_validation():
    workflow = _load_deploy_workflow()
    jobs = workflow["jobs"]

    testnet_if = str(jobs["deploy-testnet"].get("if", ""))
    assert "workflow_call" in testnet_if
    assert "inputs.target == 'testnet'" in testnet_if

    mainnet_job = jobs["deploy-mainnet"]
    mainnet_if = str(mainnet_job.get("if", ""))
    assert "github.event_name == 'workflow_dispatch'" in mainnet_if
    assert "inputs.target == 'mainnet'" in mainnet_if

    prereq_steps = [
        s for s in mainnet_job["steps"] if "Validate MainNet Prerequisites" in s.get("name", "")
    ]
    assert prereq_steps, "deploy-mainnet must include a Validate MainNet Prerequisites step"
    prereq_run = prereq_steps[0]["run"]
    assert "MAINNET_ESCROW_TEMPLATE_APP_ID" in prereq_run
    assert "766298802" in prereq_run
    for required_var in (
        "MAINNET_ADMIN_ADDRESS",
        "MAINNET_TREASURY_ADDRESS",
        "MAINNET_KYA_SERVICE_URL",
        "MAINNET_ALGOD_URL",
        "MAINNET_INDEXER_URL",
    ):
        assert required_var in prereq_run


def test_required_env_vars_secrets_and_singleton_flags():
    workflow = _load_deploy_workflow()
    jobs = workflow["jobs"]

    for job_name, step_id, expected_network in (
        ("deploy-testnet", "deploy_gateway", "testnet"),
        ("deploy-mainnet", "deploy_gateway_mainnet", "mainnet"),
    ):
        flags = _find_step(jobs[job_name], step_id)["with"]["flags"]
        assert "--max-instances=1" in flags, f"{job_name} must enforce --max-instances=1"
        assert "--min-instances=1" in flags, f"{job_name} must enforce --min-instances=1"
        assert "--no-cpu-throttling" in flags, f"{job_name} must enforce --no-cpu-throttling"

        env_map = _extract_kv_map(flags, "--set-env-vars")
        secrets_map = _extract_kv_map(flags, "--set-secrets")

        assert env_map["ALGORAND_NETWORK"] == expected_network
        assert env_map["RUN_INDEXER"] == "true"
        assert env_map["REQUIRE_SCREENING"] == "true"

        combined_keys = set(env_map) | set(secrets_map)
        missing = REQUIRED_GATEWAY_VARS_AND_SECRETS - combined_keys
        assert not missing, f"{job_name} missing gateway config keys: {sorted(missing)}"

        if expected_network == "mainnet":
            assert "MAINNET_ALGOD_URL" in env_map
            assert "MAINNET_INDEXER_URL" in env_map
            for secret_name, secret_ref in secrets_map.items():
                assert "algobounty-mainnet-" in secret_ref, (
                    f"MainNet secret {secret_name} must use isolated algobounty-mainnet-* secret"
                )


def test_monitoring_docs_and_script_exist_and_cover_all_alerts():
    assert ALERTS_DOC_PATH.is_file(), f"Missing {ALERTS_DOC_PATH}"
    assert MONITORING_SCRIPT_PATH.is_file(), f"Missing {MONITORING_SCRIPT_PATH}"

    doc_text = ALERTS_DOC_PATH.read_text(encoding="utf-8")
    script_text = MONITORING_SCRIPT_PATH.read_text(encoding="utf-8")

    assert "set -euo pipefail" in script_text
    assert "--dry-run" in script_text

    for content_name, content in (("doc", doc_text), ("script", script_text)):
        lowered = content.lower()
        assert "/health" in content, f"{content_name} must reference /health"
        assert "indexer" in lowered, f"{content_name} must reference indexer alerting"
        assert "kya" in lowered, f"{content_name} must reference KYA screening alerting"
        assert "503" in content, f"{content_name} must reference HTTP 503 alerting"
        assert "hot-wallet" in lowered or "wallet" in lowered, (
            f"{content_name} must reference hot-wallet balance alerting"
        )
        assert "rpc" in lowered or "algod" in lowered, (
            f"{content_name} must reference Algorand RPC alerting"
        )

    assert "--max-instances=1" in doc_text
    assert "gateway/worker.py" in doc_text
    assert "RUN_INDEXER=false" in doc_text
