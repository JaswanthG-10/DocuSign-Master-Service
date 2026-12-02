"""Bounded retry logic for transient external call failures."""

from __future__ import annotations

import asyncio
import inspect
import logging
import random
from collections.abc import Awaitable, Callable
from typing import Any, TypeVar

import httpx
from urllib3.exceptions import HTTPError as Urllib3HTTPError

from app.resilience.dlq import write_to_dlq
from app.resilience.rate_limiter import RateLimitExceededError

logger = logging.getLogger(__name__)

T = TypeVar("T")

RETRYABLE_STATUS_CODES = frozenset({500, 502, 503, 504})


class ExternalCallStatusError(Exception):
    """Represents a non-2xx HTTP response from an external service."""

    def __init__(
        self,
        status_code: int,
        message: str,
        response: httpx.Response | None = None,
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.response = response


def is_retryable(exc: BaseException) -> bool:
    """Classify transient failures (timeouts, connection errors, 500/502/503/504).

    HTTP 429 is handled separately by rate_limiter.py and is NOT considered
    a generic retryable error here.
    """
    if isinstance(exc, RateLimitExceededError):
        return False

    if isinstance(exc, ExternalCallStatusError):
        return exc.status_code in RETRYABLE_STATUS_CODES

    if isinstance(exc, httpx.HTTPStatusError):
        return exc.response.status_code in RETRYABLE_STATUS_CODES

    if isinstance(
        exc,
        (
            httpx.TimeoutException,
            httpx.ConnectError,
            httpx.NetworkError,
            httpx.RemoteProtocolError,
            TimeoutError,
            ConnectionError,
            Urllib3HTTPError,
        ),
    ):
        return True

    if any(cls.__name__ == "S3Error" for cls in type(exc).__mro__):
        try:
            code = int(getattr(exc, "response", None).status)  # type: ignore[union-attr]
            return code in RETRYABLE_STATUS_CODES
        except Exception:
            return getattr(exc, "code", None) in {
                "InternalError",
                "ServiceUnavailable",
                "SlowDown",
                "RequestTimeout",
            }

    return False


async def retry_call(
    fn: Callable[[], Awaitable[T] | T],
    max_retries: int = 3,
    delays: list[float] | None = None,
    jitter: float = 0.25,
    op_label: str = "external_call",
    dlq_target_service: str | None = None,
    dlq_payload: Any = None,
    dlq_organization_id: str | None = None,
    dlq_scan_id: str | None = None,
) -> T:
    """Execute an external call with bounded exponential/list backoff and optional DLQ persistence."""
    retry_delays = delays if delays else [1.0, 2.0, 4.0]
    attempt = 0

    while True:
        attempt += 1
        try:
            result = fn()
            if inspect.isawaitable(result):
                return await result
            return result
        except Exception as exc:
            can_retry = is_retryable(exc) and attempt <= max_retries
            if can_retry:
                base_delay = retry_delays[min(attempt - 1, len(retry_delays) - 1)]
                jitter_offset = random.uniform(0.0, jitter * base_delay) if jitter > 0 else 0.0
                sleep_seconds = max(0.0, base_delay + jitter_offset)
                logger.warning(
                    "Transient error in %s (attempt %d/%d): %s. Retrying in %.2fs",
                    op_label,
                    attempt,
                    max_retries + 1,
                    exc,
                    sleep_seconds,
                )
                if sleep_seconds > 0:
                    await asyncio.sleep(sleep_seconds)
                continue

            if dlq_target_service:
                await write_to_dlq(
                    target_service=dlq_target_service,
                    operation=op_label,
                    payload=dlq_payload,
                    attempts=attempt,
                    error=exc,
                    organization_id=dlq_organization_id,
                    scan_id=dlq_scan_id,
                )
            raise
