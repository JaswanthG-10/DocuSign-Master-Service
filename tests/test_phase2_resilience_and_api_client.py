"""Phase 2 tests: DocuSign API client paging, 401 refresh, 429 rate-limit, retries, and DLQ."""

from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock

import httpx
import pytest
import respx
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.clients.docusign_api import DocuSignAPIClient
from app.clients.docusign_auth import DocuSignAuthClient
from app.config import Settings
from app.models.dlq import FailedExternalCall
from app.resilience.dlq import scrub_payload, write_to_dlq
from app.resilience.rate_limiter import RateLimitExceededError
from app.resilience.retry import ExternalCallStatusError, is_retryable

BASE_API = "https://demo.docusign.net/restapi/v2.1/accounts/acct-1"


def _mock_auth_endpoints(mock: respx.MockRouter, tokens: list[str] | None = None) -> tuple[respx.Route, respx.Route]:
    token_values = tokens or ["tok-initial"]
    idx = {"i": 0}

    def _token_resp(_request: httpx.Request) -> httpx.Response:
        tok = token_values[min(idx["i"], len(token_values) - 1)]
        idx["i"] += 1
        return httpx.Response(200, json={"access_token": tok, "expires_in": 3600})

    tok_route = mock.post("https://account-d.docusign.com/oauth/token").mock(side_effect=_token_resp)
    ui_route = mock.get("https://account-d.docusign.com/oauth/userinfo").mock(
        return_value=httpx.Response(
            200,
            json={
                "accounts": [
                    {
                        "account_id": "acct-1",
                        "account_name": "Sandbox",
                        "base_uri": "https://demo.docusign.net",
                        "is_default": True,
                    }
                ]
            },
        )
    )
    return tok_route, ui_route


def test_is_retryable_classification() -> None:
    """is_retryable covers timeouts, connection errors, 500/502/503/504 only — not 429."""
    assert is_retryable(httpx.ReadTimeout("timeout")) is True
    assert is_retryable(httpx.ConnectError("conn refused")) is True
    assert is_retryable(ExternalCallStatusError(500, "ise")) is True
    assert is_retryable(ExternalCallStatusError(502, "bad gw")) is True
    assert is_retryable(ExternalCallStatusError(503, "unavail")) is True
    assert is_retryable(ExternalCallStatusError(504, "gw timeout")) is True

    assert is_retryable(ExternalCallStatusError(429, "rate limit")) is False
    assert is_retryable(RateLimitExceededError("too many 429", 4)) is False
    assert is_retryable(ExternalCallStatusError(400, "bad req")) is False
    assert is_retryable(ExternalCallStatusError(401, "unauth")) is False
    assert is_retryable(ExternalCallStatusError(404, "not found")) is False


def test_scrub_payload_redacts_sensitive_keys() -> None:
    """scrub_payload redacts tokens, secrets, private keys, and Authorization headers."""
    raw = {
        "access_token": "secret-tok",
        "refreshToken": "refresh-tok",
        "Authorization": "Bearer abc.def.ghi",
        "client_secret": "shhh",
        "nested": {
            "private_key": "-----BEGIN RSA PRIVATE KEY-----\nabc\n-----END RSA PRIVATE KEY-----",
            "safe_field": "hello",
        },
        "pem_inline": "prefix -----BEGIN PRIVATE KEY-----\nxyz\n-----END PRIVATE KEY----- suffix",
    }
    cleaned = scrub_payload(raw)
    assert cleaned["access_token"] == "[REDACTED]"
    assert cleaned["refreshToken"] == "[REDACTED]"
    assert cleaned["Authorization"] == "[REDACTED]"
    assert cleaned["client_secret"] == "[REDACTED]"
    assert cleaned["nested"]["private_key"] == "[REDACTED]"
    assert cleaned["nested"]["safe_field"] == "hello"
    assert "[REDACTED_PRIVATE_KEY]" in cleaned["pem_inline"]


@pytest.mark.asyncio
async def test_envelope_and_template_paging_ends_with_none(test_settings: Settings) -> None:
    """Envelope and template paging across multiple pages ends with next_position=None."""
    with respx.mock(assert_all_called=True) as mock:
        _mock_auth_endpoints(mock)
        mock.get(f"{BASE_API}/envelopes").mock(
            side_effect=[
                httpx.Response(
                    200,
                    json={
                        "resultSetSize": "2",
                        "totalSetSize": "3",
                        "startPosition": "0",
                        "endPosition": "1",
                        "nextUri": "/envelopes?start_position=2&count=2",
                        "envelopes": [{"envelopeId": "env-1"}, {"envelopeId": "env-2"}],
                    },
                ),
                httpx.Response(
                    200,
                    json={
                        "resultSetSize": "1",
                        "totalSetSize": "3",
                        "startPosition": "2",
                        "endPosition": "2",
                        "nextUri": "",
                        "envelopes": [{"envelopeId": "env-3"}],
                    },
                ),
            ]
        )
        mock.get(f"{BASE_API}/envelopes/env-1/recipients").mock(
            return_value=httpx.Response(200, json={"signers": [{"email": "a@example.com"}]})
        )
        mock.get(f"{BASE_API}/envelopes/env-1/documents").mock(
            return_value=httpx.Response(200, json={"envelopeDocuments": [{"documentId": "1"}]})
        )
        mock.get(f"{BASE_API}/templates").mock(
            side_effect=[
                httpx.Response(
                    200,
                    json={
                        "resultSetSize": "1",
                        "totalSetSize": "2",
                        "startPosition": "0",
                        "endPosition": "0",
                        "nextUri": "/templates?start_position=1&count=2",
                        "envelopeTemplates": [{"templateId": "tpl-1"}],
                    },
                ),
                httpx.Response(
                    200,
                    json={
                        "resultSetSize": "1",
                        "totalSetSize": "2",
                        "startPosition": "1",
                        "endPosition": "1",
                        "envelopeTemplates": [{"templateId": "tpl-2"}],
                    },
                ),
            ]
        )

        async with httpx.AsyncClient() as http_client:
            auth = DocuSignAuthClient(settings=test_settings, http_client=http_client)
            api = DocuSignAPIClient(settings=test_settings, http_client=http_client, auth_client=auth)

            with pytest.raises(ValueError, match="from_date"):
                await api.list_envelopes(from_date="")

            # Tuple unpacking: records, next_position
            records_1, next_pos_1 = await api.list_envelopes(
                from_date="2026-01-01T00:00:00Z", start_position=0
            )
            assert [r["envelopeId"] for r in records_1] == ["env-1", "env-2"]
            assert next_pos_1 == 2

            records_2, next_pos_2 = await api.list_envelopes(
                from_date="2026-01-01T00:00:00Z", start_position=next_pos_1
            )
            assert [r["envelopeId"] for r in records_2] == ["env-3"]
            assert next_pos_2 is None
            assert api.account_id == "acct-1"

            recs = await api.get_envelope_recipients("env-1")
            assert recs["signers"][0]["email"] == "a@example.com"

            docs = await api.get_envelope_documents("env-1")
            assert docs["envelopeDocuments"][0]["documentId"] == "1"

            tpl_1, tpl_next_1 = await api.list_templates(start_position=0)
            assert tpl_1[0]["templateId"] == "tpl-1"
            assert tpl_next_1 == 1

            tpl_2, tpl_next_2 = await api.list_templates(start_position=tpl_next_1)
            assert tpl_2[0]["templateId"] == "tpl-2"
            assert tpl_next_2 is None


@pytest.mark.asyncio
async def test_429_retry_after_and_default_fallback_without_consuming_retry_budget(
    test_settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    """429 uses Retry-After or configured default, sleeps, and never consumes generic retry budget."""
    sleep_calls: list[float] = []

    async def fake_sleep(seconds: float) -> None:
        sleep_calls.append(seconds)

    monkeypatch.setattr("app.resilience.rate_limiter.asyncio.sleep", fake_sleep)
    monkeypatch.setattr("app.resilience.retry.asyncio.sleep", fake_sleep)

    with respx.mock(assert_all_called=True) as mock:
        _mock_auth_endpoints(mock)
        # 2 x 429 (one with Retry-After: 12, one with no header -> default) + 2 x 503 + 200
        # max_429=3, max_retries=2 -> succeeds only if 429s do not consume retry budget!
        route = mock.get(f"{BASE_API}/envelopes/env-1/recipients").mock(
            side_effect=[
                httpx.Response(429, headers={"Retry-After": "12"}),
                httpx.Response(429),
                httpx.Response(503, text="Service Unavailable"),
                httpx.Response(503, text="Service Unavailable"),
                httpx.Response(200, json={"signers": [{"name": "Alice"}]}),
            ]
        )

        async with httpx.AsyncClient() as http_client:
            auth = DocuSignAuthClient(settings=test_settings, http_client=http_client)
            api = DocuSignAPIClient(settings=test_settings, http_client=http_client, auth_client=auth)
            result = await api.get_envelope_recipients("env-1")
            assert result["signers"][0]["name"] == "Alice"
            assert route.call_count == 5

    assert sleep_calls[0] == 12.0
    assert sleep_calls[1] == test_settings.DOCUSIGN_DEFAULT_RETRY_AFTER_SECONDS
    assert len(sleep_calls) == 4


@pytest.mark.asyncio
async def test_429_exceeding_cap_raises(
    test_settings: Settings, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Exceeding DOCUSIGN_MAX_RETRIES_ON_429 raises RateLimitExceededError."""
    monkeypatch.setattr("app.resilience.rate_limiter.asyncio.sleep", AsyncMock())

    with respx.mock() as mock:
        _mock_auth_endpoints(mock)
        route = mock.get(f"{BASE_API}/envelopes/env-1/documents").mock(
            return_value=httpx.Response(429, headers={"Retry-After": "5"})
        )
        async with httpx.AsyncClient() as http_client:
            auth = DocuSignAuthClient(settings=test_settings, http_client=http_client)
            api = DocuSignAPIClient(settings=test_settings, http_client=http_client, auth_client=auth)
            with pytest.raises(RateLimitExceededError):
                await api.get_envelope_documents(
                    "env-1", organization_id="org-1", scan_id="scan-1"
                )
        # 1 initial + DOCUSIGN_MAX_RETRIES_ON_429 (3) = 4 attempts
        assert route.call_count == test_settings.DOCUSIGN_MAX_RETRIES_ON_429 + 1


@pytest.mark.asyncio
async def test_503_retry_then_success_and_permanent_503_writes_dlq(
    test_settings: Settings, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Transient 503 retries and succeeds; permanent 503 exhausts retries and writes DLQ."""
    monkeypatch.setattr("app.resilience.retry.asyncio.sleep", AsyncMock())

    with respx.mock() as mock:
        _mock_auth_endpoints(mock)
        # 503 then 200 -> succeeds
        ok_route = mock.get(f"{BASE_API}/envelopes/env-1/recipients").mock(
            side_effect=[
                httpx.Response(503, text="Busy"),
                httpx.Response(200, json={"signers": []}),
            ]
        )
        # Permanent 503 -> DLQ
        fail_route = mock.get(f"{BASE_API}/templates").mock(
            return_value=httpx.Response(503, text="Upstream down")
        )
        async with httpx.AsyncClient() as http_client:
            auth = DocuSignAuthClient(settings=test_settings, http_client=http_client)
            api = DocuSignAPIClient(settings=test_settings, http_client=http_client, auth_client=auth)

            res = await api.get_envelope_recipients("env-1")
            assert res == {"signers": []}
            assert ok_route.call_count == 2

            with pytest.raises(ExternalCallStatusError):
                await api.list_templates(
                    start_position=0, organization_id="org-9", scan_id="scan-9"
                )
            assert fail_route.call_count == test_settings.EXTERNAL_CALL_MAX_RETRIES + 1

    rows = (await db_session.execute(select(FailedExternalCall))).scalars().all()
    assert len(rows) == 1
    assert rows[0].target_service == "docusign"
    assert rows[0].attempts == 3
    assert rows[0].organization_id == "org-9"
    assert rows[0].scan_id == "scan-9"


@pytest.mark.asyncio
async def test_401_triggers_single_token_refresh(test_settings: Settings) -> None:
    """HTTP 401 triggers one automatic token refresh; a second 401 raises without looping."""
    with respx.mock(assert_all_called=True) as mock:
        tok_route, _ = _mock_auth_endpoints(mock, tokens=["tok-expired", "tok-fresh"])

        seen_auth_headers: list[str] = []

        def _recipient_handler(request: httpx.Request) -> httpx.Response:
            auth_hdr = request.headers.get("Authorization", "")
            seen_auth_headers.append(auth_hdr)
            if auth_hdr == "Bearer tok-expired":
                return httpx.Response(401, json={"errorCode": "USER_AUTHENTICATION_FAILED"})
            return httpx.Response(200, json={"signers": [{"email": "refreshed@example.com"}]})

        mock.get(f"{BASE_API}/envelopes/env-1/recipients").mock(side_effect=_recipient_handler)

        async with httpx.AsyncClient() as http_client:
            auth = DocuSignAuthClient(settings=test_settings, http_client=http_client)
            api = DocuSignAPIClient(settings=test_settings, http_client=http_client, auth_client=auth)
            result = await api.get_envelope_recipients("env-1")

        assert result["signers"][0]["email"] == "refreshed@example.com"
        assert tok_route.call_count == 2
        assert seen_auth_headers == ["Bearer tok-expired", "Bearer tok-fresh"]

    # Also verify a persistent 401 only refreshes once and then raises
    with respx.mock(assert_all_called=True) as mock:
        tok_route2, _ = _mock_auth_endpoints(mock, tokens=["tok-1", "tok-2"])
        doc_route = mock.get(f"{BASE_API}/envelopes/env-2/documents").mock(
            return_value=httpx.Response(401, text="Unauthorized")
        )
        async with httpx.AsyncClient() as http_client:
            auth = DocuSignAuthClient(settings=test_settings, http_client=http_client)
            api = DocuSignAPIClient(settings=test_settings, http_client=http_client, auth_client=auth)
            with pytest.raises(ExternalCallStatusError) as exc_info:
                await api.get_envelope_documents("env-2")
            assert exc_info.value.status_code == 401
        assert tok_route2.call_count == 2
        assert doc_route.call_count == 2


@pytest.mark.asyncio
async def test_oversized_dlq_payload_is_truncated_and_never_raises(
    test_settings: Settings, db_session: AsyncSession
) -> None:
    """Oversized DLQ payloads are truncated at DLQ_PAYLOAD_MAX_BYTES; write_to_dlq never raises."""
    dlq_id = await write_to_dlq(
        target_service="minio",
        operation="upload",
        payload={"secret": "my-secret", "Authorization": "Bearer xyz", "huge": "x" * 25000},
        attempts=3,
        error="timeout",
        session=db_session,
        max_bytes=test_settings.DLQ_PAYLOAD_MAX_BYTES,
    )
    assert dlq_id is not None
    capped = await db_session.get(FailedExternalCall, dlq_id)
    assert capped is not None
    assert capped.payload is not None
    assert capped.payload.get("_truncated") is True
    assert "my-secret" not in str(capped.payload)
    assert "Bearer xyz" not in str(capped.payload)

    # Passing a broken session must not raise
    broken_id = await write_to_dlq(
        target_service="docusign",
        operation="op",
        payload={"a": 1},
        attempts=1,
        error="boom",
        session=object(),  # type: ignore[arg-type]
    )
    assert broken_id is None
