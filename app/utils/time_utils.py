"""Datetime and duration calculation helpers."""

from __future__ import annotations

from datetime import datetime, timezone


def _parse_dt(value: datetime | str | None) -> datetime | None:
    if value is None:
        return None
    if isinstance(value, str):
        normalized = value.strip()
        if normalized.endswith("Z"):
            normalized = normalized[:-1] + "+00:00"
        dt = datetime.fromisoformat(normalized)
    else:
        dt = value
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


def calculate_duration(
    start: datetime | str | None,
    end: datetime | str | None,
) -> float | None:
    """Return elapsed duration in seconds between two datetimes or ISO-8601 strings."""
    start_dt = _parse_dt(start)
    end_dt = _parse_dt(end)
    if start_dt is None or end_dt is None:
        return None
    return max(0.0, round((end_dt - start_dt).total_seconds(), 3))
