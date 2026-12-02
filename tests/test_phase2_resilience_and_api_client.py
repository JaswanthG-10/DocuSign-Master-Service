"""Phase 2 tests: DocuSign API client paging, 429 rate-limit handling, retries, and DLQ."""

from __future__ import annotations

import httpx
import pytest
import respx
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.clients.docusign_api import DocuSignAPIClient
from app.config import Settings
from app.models.dlq import FailedExternalCall
from app.resilience.dlq import scrub_payload, write_to_dlq
from app.resilience.rate_limiter import RateLimitExceededError
from app.resilience.retry import ExternalCallStatusError, is_retryable

BASE_API = "https://demo.docusign.net/restapi/v2.1/accounts/acct-1"


def test_is_retryable_classification() -> None:
    """is_retryable must cover timeouts, connection errors, 500/502/503/504 only — not 429."""
    assert is_retryable(httpx.ReadTimeout("timeout")) is True
    assert is_retryable(httpx.ConnectError("conn refused")) is True
    assert is_retryable(ExternalCallStatusError(500, "ise")) is True
    assert is_retryable(ExternalCallStatusError(502, "bad gw")) is True
    assert is_retryable(ExternalCallStatusError(503, "unavail")) is True
    assert is_retryable(ExternalCallStatusError(504, "gw timeout")) is True

    assert is_retryable(ExternalCallStatusError(429, "rate limit")) is False
    assert is_retryable(RateLimitExceededError("too many 429", 4)) is False
    assert is_retryable(ExternalCallStatusError(400, "bad req")) is False
    assert is_retryable(ExternalCallStatusError(404, "not found")) is False


def test_dlq_scrub_payload_redacts_secrets() -> None:
    """scrub_payload removes private keys, tokens, and secret keys recursively."""
    raw = {
        "access_token": "secret-tok",
        "nested": {
            "private_key": "-----BEGIN RSA PRIVATE KEY-----\nabc\n-----END RSA PRIVATE KEY-----",
            "safe_field": "hello",
        },
        "pem_inline": "prefix -----BEGIN PRIVATE KEY-----\nxyz\n-----END PRIVATE KEY----- suffix",
    }
    cleaned = scrub_payload(raw)
    assert cleaned["access_token"] == "[REDACTED]"
    assert cleaned["nested"]["private_key"] == "[REDACTED]"
    assert cleaned["nested"]["safe_field"] == "hello"
    assert "[REDACTED_PRIVATE_KEY]" in cleaned["pem_inline"]


@pytest.mark.asyncio
async def test_docusign_api_paging_and_child_endpoints(test_settings: Settings) -> None:
    """Verify list_envelopes paging, recipients, documents, and templates."""
    with respx.mock(assert_all_called=True) as mock:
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
            return_value=httpx.Response(
                200,
                json={
                    "resultSetSize": "1",
                    "totalSetSize": "1",
                    "startPosition": "0",
                    "endPosition": "0",
                    "envelopeTemplates": [{"templateId": "tpl-1", "name": "NDA"}],
                },
            )
        )

        async with httpx.AsyncClient() as http_client:
            api = DocuSignAPIClient(settings=test_settings, http_client=http_client)

            with pytest.raises(ValueError, match="from_date"):
                await api.list_envelopes(BASE_API, "tok", from_date="")

            p1 = await api.list_envelopes(BASE_API, "tok", from_date="2026-01-01T00:00:00Z")
            assert len(p1.envelopes) == 2
            assert p1.next_position == 2
            assert p1.next_uri == "/envelopes?start_position=2&count=2"

            p2 = await api.list_envelopes(
                BASE_API,
                "tok",
                from_date="2026-01-01T00:00:00Z",
                next_uri=p1.next_uri,
            )
            assert len(p2.envelopes) == 1
            assert p2.next_position is None

            recs = await api.get_envelope_recipients(BASE_API, "tok", "env-1")
            assert recs["signers"][0]["email"] == "a@example.com"

            docs = await api.get_envelope_documents(BASE_API, "tok", "env-1")
            assert docs["envelopeDocuments"][0]["documentId"] == "1"

            tpl_page = await api.list_templates(BASE_API, "tok")
            assert tpl_page.templates[0]["templateId"] == "tpl-1"
            assert tpl_page.next_position is None


@pytest.mark.asyncio
async def test_429_does_not_consume_retry_budget(
    test_settings: Settings, db_session: AsyncSession
) -> None:
    """2 x 429 followed by 2 x 503 then 200 must succeed when max_429=3 and max_retries=2."""
    with respx.mock(assert_all_called=True) as mock:
        route = mock.get(f"{BASE_API}/envelopes/env-1/recipients").mock(
            side_effect=[
                httpx.Response(429, headers={"Retry-After": "0.01"}),
                httpx.Response(429),  # missing header -> falls back to default (0.05s in test)
                httpx.Response(503, text="Service Unavailable"),
                httpx.Response(502, text="Bad Gateway"),
                httpx.Response(200, json={"signers": [{"name": "Alice"}]}),
            ]
        )

        async with httpx.AsyncClient() as http_client:
            api = DocuSignAPIClient(settings=test_settings, http_client=http_client)
            result = await api.get_envelope_recipients(BASE_API, "tok", "env-1")
            assert result["signers"][0]["name"] == "Alice"
            assert route.call_count == 5


@pytest.mark.asyncio
async def test_429_exhausted_raises_rate_limit_exceeded(
    test_settings: Settings, db_session: AsyncSession
) -> None:
    """Exceeding DOCUSIGN_MAX_RETRIES_ON_429 raises RateLimitExceededError and writes DLQ."""
    with respx.mock() as mock:
        mock.get(f"{BASE_API}/envelopes/env-1/documents").mock(
            return_value=httpx.Response(429, headers={"Retry-After": "0.01"})
        )
        async with httpx.AsyncClient() as http_client:
            api = DocuSignAPIClient(settings=test_settings, http_client=http_client)
            with pytest.raises(RateLimitExceededError):
                await api.get_envelope_documents(
                    BASE_API, "tok", "env-1", organization_id="org-1", scan_id="scan-1"
                )

    rows = (await db_session.execute(select(FailedExternalCall))).scalars().all()
    assert len(rows) == 1
    assert rows[0].target_service == "docusign"
    assert rows[0].operation == "get_envelope_documents"


@pytest.mark.asyncio
async def test_transient_retry_exhausted_writes_dlq_with_cap(
    test_settings: Settings, db_session: AsyncSession
) -> None:
    """Exhausted 503 retries write a scrubbed, size-capped DLQ record."""
    with respx.mock() as mock:
        route = mock.get(f"{BASE_API}/templates").mock(
            return_value=httpx.Response(503, text="Upstream down")
        )
        async with httpx.AsyncClient() as http_client:
            api = DocuSignAPIClient(settings=test_settings, http_client=http_client)
            with pytest.raises(ExternalCallStatusError):
                await api.list_templates(
                    BASE_API, "tok", organization_id="org-9", scan_id="scan-9"
                )
        # initial attempt + 2 retries = 3 calls
        assert route.call_count == 3

    rows = (await db_session.execute(select(FailedExternalCall))).scalars().all()
    assert len(rows) == 1
    assert rows[0].attempts == 3
    assert rows[0].organization_id == "org-9"
    assert rows[0].scan_id == "scan-9"

    # Also verify write_to_dlq payload capping & never-raises behavior
    dlq_id = await write_to_dlq(
        target_service="minio",
        operation="upload",
        payload={"secret": "my-secret", "huge": "x" * 25000},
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
