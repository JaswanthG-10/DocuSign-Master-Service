"""DocuSign HTTP 429 rate-limit detection and Retry-After handling."""

from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime

import httpx

logger = logging.getLogger(__name__)


class RateLimitExceededError(Exception):
    """Raised when consecutive HTTP 429 responses exceed the configured maximum."""

    def __init__(self, message: str, attempts: int) -> None:
        super().__init__(message)
        self.attempts = attempts


def parse_retry_after(response: httpx.Response, default_delay: float = 60.0) -> float:
    """Parse Retry-After header (seconds or HTTP-date), falling back to default_delay."""
    raw = response.headers.get("Retry-After")
    if raw is not None:
        raw_stripped = raw.strip()
        try:
            return max(0.0, float(raw_stripped))
        except ValueError:
            pass
        try:
            dt = parsedate_to_datetime(raw_stripped)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            delta = (dt - datetime.now(timezone.utc)).total_seconds()
            return max(0.0, delta)
        except Exception:
            pass

    return max(0.0, float(default_delay))


async def handle_rate_limit_response(
    response: httpx.Response,
    default_delay: float = 60.0,
) -> bool:
    """Detect HTTP 429, sleep for Retry-After (or default), and signal caller to retry.

    Returns True if the response was 429 and handled; False otherwise.
    This check runs before generic retry logic so 429s do not consume retry budget.
    """
    if response.status_code != 429:
        return False

    delay = parse_retry_after(response, default_delay=default_delay)
    logger.warning(
        "DocuSign rate limit (HTTP 429) hit; waiting %.2f seconds before retrying",
        delay,
    )
    if delay > 0:
        await asyncio.sleep(delay)
    return True
