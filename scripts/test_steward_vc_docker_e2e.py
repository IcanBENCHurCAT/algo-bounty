"""Docker E2E verification for Issue #179 (Steward Binding via KYA W3C VCs)."""

from __future__ import annotations

import argparse
import os
import re
import subprocess
import sys
import time
from collections.abc import Callable
from dataclasses import dataclass

import httpx
from algosdk import account, util

DEFAULT_COMPOSE_FILE = "deploy/local-e2e/docker-compose.yml"
DEFAULT_GATEWAY_URL = "http://localhost:8080"
DEFAULT_KYA_URL = "http://localhost:3000"
OTP_PATTERN = re.compile(r"Your verification code is:\s*(\d{6})")


@dataclass
class ScenarioResult:
    name: str
    passed: bool
    detail: str = ""


def wait_for_health(
    client: httpx.Client,
    url: str,
    name: str,
    timeout_seconds: float = 120.0,
) -> None:
    """Poll a service health endpoint until it returns HTTP 200 or times out."""
    deadline = time.monotonic() + timeout_seconds
    last_error = "no response"
    while time.monotonic() < deadline:
        try:
            resp = client.get(url, timeout=5.0)
            if resp.status_code == 200:
                print(f"[health] {name} healthy at {url}")
                return
            last_error = f"HTTP {resp.status_code}"
        except httpx.HTTPError as exc:
            last_error = str(exc)
        time.sleep(2.0)
    raise TimeoutError(f"{name} did not become healthy at {url}: {last_error}")


def authenticate_wallet(
    client: httpx.Client,
    gateway_url: str,
    private_key: str,
    address: str,
) -> str:
    """Authenticate an Algorand wallet against the Gateway challenge-response flow."""
    req_resp = client.post(
        f"{gateway_url}/api/v1/auth/request",
        json={"address": address},
    )
    req_resp.raise_for_status()
    challenge = req_resp.json()["challenge"]
    signature = util.sign_bytes(challenge.encode("utf-8"), private_key)

    verify_resp = client.post(
        f"{gateway_url}/api/v1/auth/verify",
        json={"address": address, "signature": signature, "challenge": challenge},
    )
    verify_resp.raise_for_status()
    return str(verify_resp.json()["jwt"])


def auth_headers(token: str) -> dict[str, str]:
    """Return Bearer authorization headers for a JWT token."""
    return {"Authorization": f"Bearer {token}"}


def create_bounty(
    client: httpx.Client,
    gateway_url: str,
    token: str,
    description: str,
) -> httpx.Response:
    """Attempt to create a sandbox bounty as the authenticated agent."""
    payload = {
        "description": description,
        "amount": 1_000_000,
        "asset_id": 0,
        "hitm": True,
        "hitm_review_days": 7,
        "repo_url": "https://github.com/algobounty/e2e-steward-vc",
    }
    return client.post(
        f"{gateway_url}/api/v1/bounties",
        headers=auth_headers(token),
        json=payload,
    )


def poll_kya_otp(compose_file: str, timeout_seconds: float = 10.0) -> str:
    """Poll KYA container logs for the 6-digit email verification OTP."""
    deadline = time.monotonic() + timeout_seconds
    while time.monotonic() < deadline:
        proc = subprocess.run(
            ["docker", "compose", "-f", compose_file, "logs", "--no-color", "kya"],
            capture_output=True,
            text=True,
            check=False,
        )
        matches = OTP_PATTERN.findall(proc.stdout + "\n" + proc.stderr)
        if matches:
            return matches[-1]
        time.sleep(0.5)
    raise TimeoutError("Timed out waiting for KYA OTP in container logs")


def _execute_scenario(name: str, fn: Callable[[], str]) -> ScenarioResult:
    """Run a single scenario callable and capture pass/fail outcome."""
    try:
        detail = fn()
        return ScenarioResult(name, True, detail)
    except (
        AssertionError,
        httpx.HTTPError,
        KeyError,
        RuntimeError,
        TimeoutError,
        ValueError,
    ) as exc:
        return ScenarioResult(name, False, str(exc))


def run_scenarios(
    client: httpx.Client,
    gateway_url: str,
    compose_file: str,
    admin_sk: str | None,
    admin_addr: str | None,
) -> list[ScenarioResult]:
    """Execute all four Steward VC E2E scenarios."""
    agent1_sk, agent1_addr = account.generate_account()
    agent2_sk, agent2_addr = account.generate_account()

    agent1_jwt = authenticate_wallet(client, gateway_url, agent1_sk, agent1_addr)
    agent2_jwt = authenticate_wallet(client, gateway_url, agent2_sk, agent2_addr)
    admin_jwt = (
        authenticate_wallet(client, gateway_url, admin_sk, admin_addr)
        if admin_sk and admin_addr
        else None
    )

    verified_identity_hash = ""

    def scenario_1() -> str:
        reg_resp = client.put(
            f"{gateway_url}/api/v1/agents/me/steward",
            headers=auth_headers(agent1_jwt),
            json={
                "steward_name": "E2E Human Steward",
                "steward_email": "e2e-steward@example.com",
            },
        )
        reg_resp.raise_for_status()
        reg_data = reg_resp.json()
        assert reg_data.get("steward_verified") is False, (
            f"Expected steward_verified=False, got {reg_data}"
        )

        blocked_resp = create_bounty(
            client, gateway_url, agent1_jwt, "Scenario 1 unverified bounty"
        )
        assert blocked_resp.status_code == 403, (
            f"Expected 403 for unverified steward, got {blocked_resp.status_code}: "
            f"{blocked_resp.text}"
        )
        return "PUT steward unverified, POST bounty 403"

    def scenario_2() -> str:
        nonlocal verified_identity_hash
        init_resp = client.post(
            f"{gateway_url}/api/v1/agents/me/steward/verify/initiate",
            headers=auth_headers(agent1_jwt),
            json={"steward_email": "e2e-steward@example.com"},
        )
        init_resp.raise_for_status()
        attempt_id = init_resp.json()["attempt_id"]

        otp_code = poll_kya_otp(compose_file, timeout_seconds=10.0)
        verify_resp = client.post(
            f"{gateway_url}/api/v1/agents/me/steward/verify",
            headers=auth_headers(agent1_jwt),
            json={"attempt_id": attempt_id, "code": otp_code},
        )
        verify_resp.raise_for_status()
        verify_data = verify_resp.json()

        assert verify_data.get("steward_verified") is True, (
            f"Expected verified=True: {verify_data}"
        )
        verified_identity_hash = verify_data.get("steward_identity_hash", "")
        assert len(verified_identity_hash) == 64, (
            f"Expected 64-char steward_identity_hash, got {verified_identity_hash!r}"
        )
        proof_sig = verify_data.get("steward_vc", {}).get("proof", {}).get("signature", "")
        assert bool(proof_sig), f"Expected non-empty VC proof signature: {verify_data}"

        bounty_resp = create_bounty(
            client, gateway_url, agent1_jwt, "Scenario 2 verified steward bounty"
        )
        assert bounty_resp.status_code == 200, (
            f"Expected 200 after VC verification, got {bounty_resp.status_code}: "
            f"{bounty_resp.text}"
        )
        return f"OTP {otp_code} verified, hash={verified_identity_hash[:12]}..., bounty 200"

    def scenario_3() -> str:
        del_resp = client.post(
            f"{gateway_url}/api/v1/agents/steward/delegate",
            headers=auth_headers(agent1_jwt),
            json={"agent_address": agent2_addr},
        )
        del_resp.raise_for_status()

        me_resp = client.get(
            f"{gateway_url}/api/v1/agents/me",
            headers=auth_headers(agent2_jwt),
        )
        me_resp.raise_for_status()
        me_data = me_resp.json()
        assert me_data.get("steward_verified") is True, (
            f"Expected agent2 steward_verified=True, got {me_data}"
        )
        assert me_data.get("steward_identity_hash") == verified_identity_hash, (
            f"Identity hash mismatch: {me_data.get('steward_identity_hash')} "
            f"!= {verified_identity_hash}"
        )

        time.sleep(1.1)
        bounty2_resp = create_bounty(
            client, gateway_url, agent2_jwt, "Scenario 3 delegated agent2 bounty"
        )
        assert bounty2_resp.status_code == 200, (
            f"Expected 200 for delegated agent2, got {bounty2_resp.status_code}: "
            f"{bounty2_resp.text}"
        )
        return f"Delegated to {agent2_addr[:10]}..., bounty 200"

    def scenario_4() -> str:
        if not admin_jwt:
            raise RuntimeError(
                "Admin credentials required for Scenario 4 (pass --manage-compose or --admin-sk)"
            )
        revoke_resp = client.post(
            f"{gateway_url}/api/v1/admin/stewards/{agent1_addr}/revoke",
            headers=auth_headers(admin_jwt),
            json={"reason": "OFAC sanctions test revocation"},
        )
        revoke_resp.raise_for_status()
        revoke_data = revoke_resp.json()

        revoked_count = revoke_data.get("revoked_count", 0)
        revoked_agents = revoke_data.get("revoked_agents", [])
        assert revoked_count >= 2, f"Expected revoked_count >= 2, got {revoke_data}"
        assert agent1_addr in revoked_agents and agent2_addr in revoked_agents, (
            f"Expected both agents in revoked_agents, got {revoked_agents}"
        )

        b1_revoked = create_bounty(
            client, gateway_url, agent1_jwt, "Scenario 4 revoked agent1 bounty"
        )
        b2_revoked = create_bounty(
            client, gateway_url, agent2_jwt, "Scenario 4 revoked agent2 bounty"
        )
        assert b1_revoked.status_code == 403, (
            f"Expected 403 for revoked agent1, got {b1_revoked.status_code}: {b1_revoked.text}"
        )
        assert b2_revoked.status_code == 403, (
            f"Expected 403 for revoked agent2, got {b2_revoked.status_code}: {b2_revoked.text}"
        )
        return f"revoked_count={revoked_count}, both agents blocked with 403"

    return [
        _execute_scenario("1. Unverified Blocking (403)", scenario_1),
        _execute_scenario("2. Live KYA Email OTP Verification -> Bounty Created (200)", scenario_2),
        _execute_scenario("3. One-to-Many Steward Delegation", scenario_3),
        _execute_scenario("4. Admin Revocation Propagation", scenario_4),
    ]


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Docker E2E test for Steward Binding via KYA W3C Verifiable Credentials"
    )
    parser.add_argument(
        "--manage-compose",
        action="store_true",
        help="Start and tear down docker compose stack automatically with an ephemeral admin key",
    )
    parser.add_argument(
        "--compose-file",
        default=DEFAULT_COMPOSE_FILE,
        help=f"Path to docker-compose.yml (default: {DEFAULT_COMPOSE_FILE})",
    )
    parser.add_argument(
        "--gateway-url",
        default=DEFAULT_GATEWAY_URL,
        help=f"Gateway base URL (default: {DEFAULT_GATEWAY_URL})",
    )
    parser.add_argument(
        "--kya-url",
        default=DEFAULT_KYA_URL,
        help=f"KYA service base URL (default: {DEFAULT_KYA_URL})",
    )
    parser.add_argument(
        "--admin-sk",
        default=None,
        help="Base64 Algorand private key for ADMIN_ADDRESS when not using --manage-compose",
    )
    args = parser.parse_args()

    admin_sk: str | None = args.admin_sk
    admin_addr: str | None = (
        account.address_from_private_key(admin_sk) if admin_sk else None
    )

    compose_env = os.environ.copy()
    if args.manage_compose:
        admin_sk, admin_addr = account.generate_account()
        compose_env["E2E_ADMIN_ADDRESS"] = admin_addr
        print(f"[compose] Generated ephemeral E2E_ADMIN_ADDRESS={admin_addr}")
        subprocess.run(
            ["docker", "compose", "-f", args.compose_file, "up", "-d", "--build"],
            env=compose_env,
            check=True,
        )

    results: list[ScenarioResult] = []
    try:
        with httpx.Client(timeout=30.0) as client:
            wait_for_health(client, f"{args.kya_url}/", "kya")
            wait_for_health(client, f"{args.gateway_url}/health", "gateway")
            results = run_scenarios(
                client=client,
                gateway_url=args.gateway_url,
                compose_file=args.compose_file,
                admin_sk=admin_sk,
                admin_addr=admin_addr,
            )
    finally:
        if args.manage_compose:
            subprocess.run(
                ["docker", "compose", "-f", args.compose_file, "down", "-v"],
                env=compose_env,
                check=False,
            )

    print("\n=== Steward VC Docker E2E Summary ===")
    all_passed = bool(results)
    for res in results:
        status = "PASS" if res.passed else "FAIL"
        print(f"[{status}] {res.name}: {res.detail}")
        if not res.passed:
            all_passed = False

    return 0 if all_passed else 1


if __name__ == "__main__":
    sys.exit(main())
