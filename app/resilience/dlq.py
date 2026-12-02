"""Dead-letter queue (DLQ) persistence for exhausted external calls."""

from __future__ import annotations

import json
import logging
import re
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.db import get_session_factory
from app.models.dlq import FailedExternalCall
from app.utils.serialization import deep_serialize

logger = logging.getLogger(__name__)

_SENSITIVE_KEY_EXACT = frozenset(
    {
        "private_key",
        "access_token",
        "refresh_token",
        "id_token",
        "secret",
        "secret_key",
        "access_key",
        "password",
        "hmac_secret",
        "hmac_secret_key_core",
        "hmac_secret_key_engineer",
        "signature",
        "x-ds-signature",
        "assertion",
        "authorization",
        "encrypted_credentials",
        "client_secret",
    }
)

_PEM_REGEX = re.compile(
    r"-----BEGIN [A-Z ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z ]*PRIVATE KEY-----"
)


def scrub_payload(payload: Any) -> Any:
    """Recursively redact sensitive fields and PEM blocks from a DLQ payload."""
    if payload is None:
        return None
    if isinstance(payload, str):
        return _PEM_REGEX.sub("[REDACTED_PRIVATE_KEY]", payload)
    if isinstance(payload, dict):
        cleaned: dict[str, Any] = {}
        for k, v in payload.items():
            key_str = str(k)
            lowered = key_str.lower()
            if lowered in _SENSITIVE_KEY_EXACT or any(
                token in lowered
                for token in (
                    "private_key",
                    "secret",
                    "password",
                    "token",
                    "authorization",
                    "api_key",
                )
            ):
                cleaned[key_str] = "[REDACTED]"
            else:
                cleaned[key_str] = scrub_payload(v)
        return cleaned
    if isinstance(payload, (list, tuple)):
        return [scrub_payload(item) for item in payload]
    return deep_serialize(payload)


def _cap_payload(payload: Any, max_bytes: int) -> dict[str, Any] | None:
    """Ensure serialized payload stays within max_bytes."""
    if payload is None:
        return None
    scrubbed = scrub_payload(payload)
    if not isinstance(scrubbed, dict):
        scrubbed = {"value": scrubbed}
    encoded = json.dumps(scrubbed, default=str).encode("utf-8")
    if len(encoded) <= max_bytes:
        return scrubbed

    preview_limit = max(64, max_bytes - 128)
    preview = encoded[:preview_limit].decode("utf-8", errors="ignore")
    return {
        "_truncated": True,
        "_original_bytes": len(encoded),
        "preview": preview,
    }


async def write_to_dlq(
    target_service: str,
    operation: str,
    payload: Any,
    attempts: int,
    error: str | BaseException,
    organization_id: str | None = None,
    scan_id: str | None = None,
    session: AsyncSession | None = None,
    max_bytes: int | None = None,
) -> int | None:
    """Persist an exhausted external call into failed_external_calls. Never raises."""
    try:
        settings = get_settings()
        effective_max = max_bytes if max_bytes is not None else settings.DLQ_PAYLOAD_MAX_BYTES
        capped_payload = _cap_payload(payload, effective_max)
        record = FailedExternalCall(
            target_service=target_service,
            operation=operation,
            organization_id=organization_id,
            scan_id=scan_id,
            payload=capped_payload,
            attempts=max(1, int(attempts)),
            last_error=str(error)[:4000],
            status="FAILED",
        )
        if session is not None:
            session.add(record)
            await session.commit()
            await session.refresh(record)
            return record.id

        factory = get_session_factory()
        async with factory() as own_session:
            own_session.add(record)
            await own_session.commit()
            await own_session.refresh(record)
            return record.id
    except Exception as dlq_exc:
        logger.error("Failed to write entry to DLQ (%s/%s): %s", target_service, operation, dlq_exc)
        return None
