"""DocuSign eSignature REST API v2.1 client with rate-limit and retry support."""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime
from typing import Any
from urllib.parse import parse_qs, urlparse

import httpx

from app.clients.docusign_auth import DocuSignAuthClient
from app.config import Settings, get_settings
from app.resilience.rate_limiter import RateLimitExceededError, handle_rate_limit_response
from app.resilience.retry import ExternalCallStatusError, retry_call

logger = logging.getLogger(__name__)


@dataclass
class EnvelopePage:
    """Single page of DocuSign envelopes with pagination cursor."""

    envelopes: list[dict[str, Any]]
    start_position: int
    end_position: int | None
    result_set_size: int
    total_set_size: int | None
    next_uri: str | None
    next_position: int | None


@dataclass
class TemplatePage:
    """Single page of DocuSign templates with pagination cursor."""

    templates: list[dict[str, Any]]
    start_position: int
    end_position: int | None
    result_set_size: int
    total_set_size: int | None
    next_uri: str | None
    next_position: int | None


def _format_iso_date(value: datetime | str) -> str:
    if isinstance(value, datetime):
        return value.isoformat()
    return value


def _extract_next_position(
    data: dict[str, Any],
    items_count: int,
    current_start: int,
) -> tuple[str | None, int | None]:
    """Compute next_uri and next start_position from a DocuSign paged response."""
    next_uri = data.get("nextUri") or None
    if next_uri:
        parsed = urlparse(next_uri)
        qs = parse_qs(parsed.query)
        if "start_position" in qs and qs["start_position"]:
            try:
                return next_uri, int(qs["start_position"][0])
            except ValueError:
                pass
        return next_uri, current_start + items_count

    total_raw = data.get("totalSetSize")
    end_raw = data.get("endPosition")
    if total_raw is not None and end_raw is not None:
        try:
            total = int(total_raw)
            end_pos = int(end_raw)
            if items_count > 0 and (end_pos + 1) < total:
                return None, end_pos + 1
        except ValueError:
            pass
    return None, None


class DocuSignAPIClient:
    """Async client for DocuSign eSignature REST API v2.1."""

    def __init__(
        self,
        settings: Settings | None = None,
        http_client: httpx.AsyncClient | None = None,
        auth_client: DocuSignAuthClient | None = None,
    ) -> None:
        self._settings = settings or get_settings()
        self._http_client = http_client
        self._auth_client = auth_client

    def _build_url(self, api_base_url: str, path_or_uri: str) -> str:
        base = api_base_url.rstrip("/")
        if path_or_uri.startswith("http://") or path_or_uri.startswith("https://"):
            return path_or_uri
        # DocuSign nextUri can look like "/envelopes?start_position=100" or "/restapi/v2.1/accounts/{id}/envelopes?..."
        if "/restapi/" in path_or_uri:
            root = base.split("/restapi/")[0]
            return f"{root}/{path_or_uri.lstrip('/')}"
        return f"{base}/{path_or_uri.lstrip('/')}"

    async def _get_json(
        self,
        api_base_url: str,
        access_token: str,
        path_or_uri: str,
        op_label: str,
        params: dict[str, Any] | None = None,
        organization_id: str | None = None,
        scan_id: str | None = None,
    ) -> dict[str, Any]:
        """Execute a GET request through rate-limiter first, then bounded retry + DLQ."""
        url = self._build_url(api_base_url, path_or_uri)
        headers = {
            "Authorization": f"Bearer {access_token}",
            "Accept": "application/json",
        }
        max_429_retries = self._settings.DOCUSIGN_MAX_RETRIES_ON_429
        default_429_delay = self._settings.DOCUSIGN_DEFAULT_RETRY_AFTER_SECONDS

        async def _execute_once_with_rate_limit() -> dict[str, Any]:
            rate_limit_attempts = 0
            close_client = False
            client = self._http_client
            if client is None:
                client = httpx.AsyncClient(timeout=self._settings.DOCUSIGN_REQUEST_TIMEOUT)
                close_client = True

            try:
                while True:
                    response = await client.get(url, headers=headers, params=params)
                    was_rate_limited = await handle_rate_limit_response(
                        response, default_delay=default_429_delay
                    )
                    if was_rate_limited:
                        rate_limit_attempts += 1
                        if rate_limit_attempts > max_429_retries:
                            raise RateLimitExceededError(
                                f"DocuSign rate limit exceeded after {rate_limit_attempts - 1} retries on {op_label}",
                                attempts=rate_limit_attempts,
                            )
                        continue

                    if response.status_code >= 400:
                        raise ExternalCallStatusError(
                            status_code=response.status_code,
                            message=f"DocuSign API {op_label} failed with HTTP {response.status_code}: {response.text[:500]}",
                            response=response,
                        )
                    return response.json()
            finally:
                if close_client:
                    await client.aclose()

        return await retry_call(
            _execute_once_with_rate_limit,
            max_retries=self._settings.EXTERNAL_CALL_MAX_RETRIES,
            delays=self._settings.EXTERNAL_CALL_RETRY_DELAYS,
            jitter=self._settings.EXTERNAL_CALL_JITTER,
            op_label=op_label,
            dlq_target_service="docusign",
            dlq_payload={"url": url, "params": params or {}},
            dlq_organization_id=organization_id,
            dlq_scan_id=scan_id,
        )

    async def list_envelopes(
        self,
        api_base_url: str,
        access_token: str,
        from_date: datetime | str,
        to_date: datetime | str | None = None,
        start_position: int = 0,
        count: int | None = None,
        next_uri: str | None = None,
        include: str = "custom_fields,folders",
        organization_id: str | None = None,
        scan_id: str | None = None,
    ) -> EnvelopePage:
        """Fetch a single page of envelopes using start_position/count or next_uri."""
        if not from_date:
            raise ValueError("DocuSign list_envelopes requires a 'from_date'.")

        page_size = count or self._settings.DOCUSIGN_DEFAULT_PAGE_SIZE
        if next_uri:
            data = await self._get_json(
                api_base_url=api_base_url,
                access_token=access_token,
                path_or_uri=next_uri,
                op_label="list_envelopes",
                organization_id=organization_id,
                scan_id=scan_id,
            )
        else:
            params: dict[str, Any] = {
                "from_date": _format_iso_date(from_date),
                "start_position": str(start_position),
                "count": str(page_size),
                "include": include,
            }
            if to_date is not None:
                params["to_date"] = _format_iso_date(to_date)
            data = await self._get_json(
                api_base_url=api_base_url,
                access_token=access_token,
                path_or_uri="/envelopes",
                params=params,
                op_label="list_envelopes",
                organization_id=organization_id,
                scan_id=scan_id,
            )

        envelopes = list(data.get("envelopes", []))
        resolved_start = int(data.get("startPosition", start_position))
        end_pos = int(data["endPosition"]) if data.get("endPosition") is not None else None
        result_size = int(data.get("resultSetSize", len(envelopes)))
        total_size = int(data["totalSetSize"]) if data.get("totalSetSize") is not None else None
        resp_next_uri, next_position = _extract_next_position(data, len(envelopes), resolved_start)

        return EnvelopePage(
            envelopes=envelopes,
            start_position=resolved_start,
            end_position=end_pos,
            result_set_size=result_size,
            total_set_size=total_size,
            next_uri=resp_next_uri,
            next_position=next_position,
        )

    async def get_envelope_recipients(
        self,
        api_base_url: str,
        access_token: str,
        envelope_id: str,
        organization_id: str | None = None,
        scan_id: str | None = None,
    ) -> dict[str, Any]:
        """Fetch recipients for a specific envelope."""
        return await self._get_json(
            api_base_url=api_base_url,
            access_token=access_token,
            path_or_uri=f"/envelopes/{envelope_id}/recipients",
            op_label="get_envelope_recipients",
            organization_id=organization_id,
            scan_id=scan_id,
        )

    async def get_envelope_documents(
        self,
        api_base_url: str,
        access_token: str,
        envelope_id: str,
        organization_id: str | None = None,
        scan_id: str | None = None,
    ) -> dict[str, Any]:
        """Fetch document metadata list for a specific envelope."""
        return await self._get_json(
            api_base_url=api_base_url,
            access_token=access_token,
            path_or_uri=f"/envelopes/{envelope_id}/documents",
            op_label="get_envelope_documents",
            organization_id=organization_id,
            scan_id=scan_id,
        )

    async def list_templates(
        self,
        api_base_url: str,
        access_token: str,
        start_position: int = 0,
        count: int | None = None,
        next_uri: str | None = None,
        organization_id: str | None = None,
        scan_id: str | None = None,
    ) -> TemplatePage:
        """Fetch a single page of templates."""
        page_size = count or self._settings.DOCUSIGN_DEFAULT_PAGE_SIZE
        if next_uri:
            data = await self._get_json(
                api_base_url=api_base_url,
                access_token=access_token,
                path_or_uri=next_uri,
                op_label="list_templates",
                organization_id=organization_id,
                scan_id=scan_id,
            )
        else:
            params = {
                "start_position": str(start_position),
                "count": str(page_size),
            }
            data = await self._get_json(
                api_base_url=api_base_url,
                access_token=access_token,
                path_or_uri="/templates",
                params=params,
                op_label="list_templates",
                organization_id=organization_id,
                scan_id=scan_id,
            )

        templates = list(data.get("envelopeTemplates", data.get("templates", [])))
        resolved_start = int(data.get("startPosition", start_position))
        end_pos = int(data["endPosition"]) if data.get("endPosition") is not None else None
        result_size = int(data.get("resultSetSize", len(templates)))
        total_size = int(data["totalSetSize"]) if data.get("totalSetSize") is not None else None
        resp_next_uri, next_position = _extract_next_position(data, len(templates), resolved_start)

        return TemplatePage(
            templates=templates,
            start_position=resolved_start,
            end_position=end_pos,
            result_set_size=result_size,
            total_set_size=total_size,
            next_uri=resp_next_uri,
            next_position=next_position,
        )
