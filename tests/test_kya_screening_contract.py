"""Contract and fail-closed tests for KYA screening integration (Issue #315)."""

import json
import os
from datetime import datetime, timezone
from unittest.mock import patch

import httpx
import pytest
from fastapi import HTTPException

from gateway.config import settings
from gateway.screening import (
    SCREENING_STATUS_BLOCKED,
    SCREENING_STATUS_FLAGGED,
    SCREENING_STATUS_PASSED,
    _parse_kya_response,
    _should_fail_closed,
    screen_address,
    screen_address_async,
)
from tests.conftest import get_auth_token


def _mock_sync_client(handler):
    return httpx.Client(transport=httpx.MockTransport(handler))


def _mock_async_client(handler):
    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


class TestRequireScreeningNetworkDefaults:
    def test_mainnet_defaults_require_screening_true_when_unset(self, monkeypatch):
        del settings.REQUIRE_SCREENING
        monkeypatch.delenv("REQUIRE_SCREENING", raising=False)
        monkeypatch.setenv("ALGORAND_NETWORK", "mainnet")
        assert settings.REQUIRE_SCREENING is True

    def test_mainnet_explicit_false_overrides_default(self, monkeypatch):
        del settings.REQUIRE_SCREENING
        monkeypatch.setenv("ALGORAND_NETWORK", "mainnet")
        monkeypatch.setenv("REQUIRE_SCREENING", "false")
        assert settings.REQUIRE_SCREENING is False

    def test_testnet_and_sandbox_default_require_screening_false_when_unset(self, monkeypatch):
        del settings.REQUIRE_SCREENING
        monkeypatch.delenv("REQUIRE_SCREENING", raising=False)
        monkeypatch.setenv("ALGORAND_NETWORK", "testnet")
        assert settings.REQUIRE_SCREENING is False
        monkeypatch.setenv("ALGORAND_NETWORK", "sandbox")
        assert settings.REQUIRE_SCREENING is False

    def test_should_fail_closed_matrix(self, monkeypatch):
        del settings.REQUIRE_SCREENING
        monkeypatch.setenv("ALGORAND_NETWORK", "mainnet")
        monkeypatch.delenv("REQUIRE_SCREENING", raising=False)
        assert _should_fail_closed() is True

        monkeypatch.setenv("ALGORAND_NETWORK", "testnet")
        monkeypatch.setenv("REQUIRE_SCREENING", "true")
        assert _should_fail_closed() is True

        monkeypatch.setenv("REQUIRE_SCREENING", "false")
        assert _should_fail_closed() is False

        monkeypatch.setenv("ALGORAND_NETWORK", "sandbox")
        monkeypatch.setenv("REQUIRE_SCREENING", "true")
        assert _should_fail_closed() is False


class TestKYAServiceNestedContract:
    @pytest.mark.parametrize(
        "kya_status,expected_status,expected_sanctions,expected_pep,confidence",
        [
            ("NO_MATCH_FOUND", SCREENING_STATUS_PASSED, False, False, 0.05),
            ("MATCH_REQUIRES_REVIEW", SCREENING_STATUS_FLAGGED, False, True, 0.68),
            ("POTENTIAL_MATCH", SCREENING_STATUS_BLOCKED, True, False, 0.97),
        ],
    )
    def test_sync_nested_kya_statuses(
        self, kya_status, expected_status, expected_sanctions, expected_pep, confidence
    ):
        ts = "2026-11-30T14:00:00Z"

        def handler(request: httpx.Request) -> httpx.Response:
            body = json.loads(request.content.decode())
            assert body == {"address": "ALGO_ADDR_123", "chain": "algorand"}
            return httpx.Response(
                200,
                json={
                    "success": True,
                    "result": {
                        "status": kya_status,
                        "confidence": confidence,
                        "timestamp": ts,
                        "details": "fallback details",
                    },
                    "screeningResult": {
                        "status": kya_status,
                        "recommendation": "REVIEW",
                        "reason": f"Reason for {kya_status}",
                    },
                },
            )

        with _mock_sync_client(handler) as client:
            res = screen_address("  ALGO_ADDR_123  ", client=client)

        assert res.address == "ALGO_ADDR_123"
        assert res.status == expected_status
        assert res.sanctions_match is expected_sanctions
        assert res.pep_match is expected_pep
        assert res.risk_score == pytest.approx(confidence)
        assert res.reason == f"Reason for {kya_status}"
        assert res.screened_at == datetime(2026, 11, 30, 14, 0, 0, tzinfo=timezone.utc)

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "kya_status,expected_status,expected_sanctions,expected_pep,confidence",
        [
            ("NO_MATCH_FOUND", SCREENING_STATUS_PASSED, False, False, 0.0),
            ("MATCH_REQUIRES_REVIEW", SCREENING_STATUS_FLAGGED, False, True, 0.72),
            ("POTENTIAL_MATCH", SCREENING_STATUS_BLOCKED, True, False, 0.99),
        ],
    )
    async def test_async_nested_kya_statuses(
        self, kya_status, expected_status, expected_sanctions, expected_pep, confidence
    ):
        ts = "2026-11-30T15:30:00Z"

        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(
                200,
                json={
                    "success": True,
                    "result": {
                        "status": kya_status,
                        "confidence": confidence,
                        "timestamp": ts,
                        "details": f"Details for {kya_status}",
                    },
                    "screeningResult": {
                        "status": kya_status,
                        "recommendation": "CHECK",
                    },
                },
            )

        async with _mock_async_client(handler) as client:
            res = await screen_address_async("ALGO_ASYNC_123", client=client)

        assert res.status == expected_status
        assert res.sanctions_match is expected_sanctions
        assert res.pep_match is expected_pep
        assert res.risk_score == pytest.approx(confidence)
        assert res.reason == f"Details for {kya_status}"
        assert res.screened_at == datetime(2026, 11, 30, 15, 30, 0, tzinfo=timezone.utc)

    def test_flat_schema_backward_compatibility(self):
        res_passed = _parse_kya_response({"status": "passed", "risk_score": 0.1}, 200, "ADDR1")
        assert res_passed.status == SCREENING_STATUS_PASSED
        assert res_passed.risk_score == pytest.approx(0.1)

        res_flagged = _parse_kya_response({"pep_match": True, "risk_score": 0.8}, 200, "ADDR2")
        assert res_flagged.status == SCREENING_STATUS_FLAGGED
        assert res_flagged.pep_match is True

        res_blocked = _parse_kya_response({"blocked": True}, 403, "ADDR3")
        assert res_blocked.status == SCREENING_STATUS_BLOCKED
        assert res_blocked.sanctions_match is True

    def test_authorization_bearer_header_sent_when_kya_api_key_set(self, monkeypatch):
        captured_headers = {}

        def handler(request: httpx.Request) -> httpx.Response:
            captured_headers.update(dict(request.headers))
            return httpx.Response(
                200,
                json={
                    "success": True,
                    "result": {"status": "NO_MATCH_FOUND", "confidence": 0.0},
                    "screeningResult": {"reason": "Clean"},
                },
            )

        monkeypatch.setenv("KYA_API_KEY", "kya-secret-token-xyz")
        with _mock_sync_client(handler) as client:
            res = screen_address("ADDR_AUTH_TEST", client=client)

        assert res.status == SCREENING_STATUS_PASSED
        assert captured_headers.get("authorization") == "Bearer kya-secret-token-xyz"

    @pytest.mark.asyncio
    async def test_async_authorization_bearer_header_sent(self, monkeypatch):
        captured_headers = {}

        def handler(request: httpx.Request) -> httpx.Response:
            captured_headers.update(dict(request.headers))
            return httpx.Response(
                200,
                json={
                    "success": True,
                    "result": {"status": "NO_MATCH_FOUND", "confidence": 0.0},
                    "screeningResult": {"reason": "Clean"},
                },
            )

        monkeypatch.setenv("KYA_API_KEY", "kya-async-key")
        async with _mock_async_client(handler) as client:
            res = await screen_address_async("ADDR_ASYNC_AUTH", client=client)

        assert res.status == SCREENING_STATUS_PASSED
        assert captured_headers.get("authorization") == "Bearer kya-async-key"


class TestKYAFailClosedBehavior:
    @pytest.mark.parametrize("network", ["testnet", "mainnet"])
    @pytest.mark.parametrize("status_code", [401, 402, 500, 503])
    def test_sync_http_error_fails_closed_503(self, monkeypatch, network, status_code):
        monkeypatch.setenv("ALGORAND_NETWORK", network)
        monkeypatch.setenv("REQUIRE_SCREENING", "true")

        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(status_code, json={"error": "upstream error"})

        with _mock_sync_client(handler) as client:
            with pytest.raises(HTTPException) as exc_info:
                screen_address("REAL_ALGO_WALLET", client=client)
        assert exc_info.value.status_code == 503
        assert "unavailable" in exc_info.value.detail.lower()

    @pytest.mark.asyncio
    @pytest.mark.parametrize("network", ["testnet", "mainnet"])
    @pytest.mark.parametrize("status_code", [402, 500, 503])
    async def test_async_http_error_fails_closed_503(self, monkeypatch, network, status_code):
        monkeypatch.setenv("ALGORAND_NETWORK", network)
        monkeypatch.setenv("REQUIRE_SCREENING", "true")

        def handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(status_code, json={"error": "upstream error"})

        async with _mock_async_client(handler) as client:
            with pytest.raises(HTTPException) as exc_info:
                await screen_address_async("REAL_ALGO_WALLET", client=client)
        assert exc_info.value.status_code == 503

    @pytest.mark.parametrize("network", ["testnet", "mainnet"])
    def test_sync_timeout_and_invalid_json_fail_closed_503(self, monkeypatch, network):
        monkeypatch.setenv("ALGORAND_NETWORK", network)
        monkeypatch.setenv("REQUIRE_SCREENING", "true")

        def timeout_handler(request: httpx.Request) -> httpx.Response:
            raise httpx.ReadTimeout("timed out", request=request)

        with _mock_sync_client(timeout_handler) as client:
            with pytest.raises(HTTPException) as exc_timeout:
                screen_address("REAL_ALGO_WALLET", client=client)
        assert exc_timeout.value.status_code == 503

        def bad_json_handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, content=b"not-valid-json{{{")

        with _mock_sync_client(bad_json_handler) as client:
            with pytest.raises(HTTPException) as exc_json:
                screen_address("REAL_ALGO_WALLET", client=client)
        assert exc_json.value.status_code == 503

        def unknown_schema_handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, json={"unexpected": "field"})

        with _mock_sync_client(unknown_schema_handler) as client:
            with pytest.raises(HTTPException) as exc_schema:
                screen_address("REAL_ALGO_WALLET", client=client)
        assert exc_schema.value.status_code == 503

    @pytest.mark.asyncio
    async def test_async_timeout_and_invalid_json_fail_closed_503(self, monkeypatch):
        monkeypatch.setenv("ALGORAND_NETWORK", "mainnet")
        monkeypatch.delenv("REQUIRE_SCREENING", raising=False)

        def timeout_handler(request: httpx.Request) -> httpx.Response:
            raise httpx.ConnectTimeout("connect timed out", request=request)

        async with _mock_async_client(timeout_handler) as client:
            with pytest.raises(HTTPException) as exc_timeout:
                await screen_address_async("REAL_ALGO_WALLET", client=client)
        assert exc_timeout.value.status_code == 503

        def bad_json_handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, content=b"{bad")

        async with _mock_async_client(bad_json_handler) as client:
            with pytest.raises(HTTPException) as exc_json:
                await screen_address_async("REAL_ALGO_WALLET", client=client)
        assert exc_json.value.status_code == 503

    def test_sandbox_falls_back_to_local_even_when_require_screening_true(self, monkeypatch):
        monkeypatch.setenv("ALGORAND_NETWORK", "sandbox")
        monkeypatch.setenv("REQUIRE_SCREENING", "true")

        def err_handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(503, json={"error": "down"})

        with _mock_sync_client(err_handler) as client:
            clean = screen_address("CLEAN_SANDBOX_WALLET", client=client)
            blocked = screen_address("OFAC_BLOCKED_ADDRESS", client=client)

        assert clean.status == SCREENING_STATUS_PASSED
        assert blocked.status == SCREENING_STATUS_BLOCKED

    @pytest.mark.asyncio
    async def test_async_sandbox_falls_back_to_local(self, monkeypatch):
        monkeypatch.setenv("ALGORAND_NETWORK", "sandbox")
        monkeypatch.setenv("REQUIRE_SCREENING", "true")

        def err_handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(402, json={"error": "payment required"})

        async with _mock_async_client(err_handler) as client:
            res = await screen_address_async("CLEAN_SANDBOX_WALLET", client=client)

        assert res.status == SCREENING_STATUS_PASSED

    def test_bounty_creation_returns_503_when_kya_fails_closed(
        self, client, seeded_agents, monkeypatch
    ):
        monkeypatch.setenv("ALGORAND_NETWORK", "testnet")
        monkeypatch.setenv("REQUIRE_SCREENING", "true")
        token = get_auth_token(client, "CREATOR_ADDR")

        def err_handler(request: httpx.Request) -> httpx.Response:
            return httpx.Response(402, json={"error": "x402 required"})

        mock_client = _mock_sync_client(err_handler)
        with patch("gateway.screening.httpx.Client", return_value=mock_client):
            resp = client.post(
                "/api/v1/bounties",
                json={
                    "description": "Fail closed screening test",
                    "amount": 10_000_000,
                    "repo_url": "https://github.com/IcanBENCHurCAT/algo-bounty",
                },
                headers={"Authorization": f"Bearer {token}"},
            )

        assert resp.status_code == 503
        assert "unavailable" in resp.json()["detail"].lower()
