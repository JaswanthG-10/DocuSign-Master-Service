"""Shared flattening, snake_case, and typed coercion utilities for DocuSign normalizers."""

from __future__ import annotations

import json
import re
from abc import ABC, abstractmethod
from datetime import datetime, timezone
from typing import Any

from app.utils.serialization import deep_serialize

_CAMEL_1 = re.compile(r"(.)([A-Z][a-z]+)")
_CAMEL_2 = re.compile(r"([a-z0-9])([A-Z])")
_NON_ALNUM = re.compile(r"[^a-zA-Z0-9]+")


def to_snake_case(name: str) -> str:
    """Convert camelCase, PascalCase, or hyphenated names to consistent snake_case."""
    s1 = _CAMEL_1.sub(r"\1_\2", name)
    s2 = _CAMEL_2.sub(r"\1_\2", s1)
    s3 = _NON_ALNUM.sub("_", s2)
    return re.sub(r"_+", "_", s3).strip("_").lower()


def clean_scalar(value: Any) -> Any:
    """Normalize missing or literal 'None' strings to real None."""
    if value is None:
        return None
    if isinstance(value, str) and value.strip() in {"", "None", "null"}:
        return None
    return value


def parse_utc_datetime(value: Any) -> datetime | None:
    """Parse an ISO-8601 datetime string or datetime object into timezone-aware UTC datetime."""
    cleaned = clean_scalar(value)
    if cleaned is None:
        return None
    if isinstance(cleaned, datetime):
        return cleaned.astimezone(timezone.utc) if cleaned.tzinfo else cleaned.replace(tzinfo=timezone.utc)
    if isinstance(cleaned, str):
        raw = cleaned.strip()
        if raw.endswith("Z"):
            raw = raw[:-1] + "+00:00"
        try:
            dt = datetime.fromisoformat(raw)
        except ValueError:
            return None
        return dt.astimezone(timezone.utc) if dt.tzinfo else dt.replace(tzinfo=timezone.utc)
    return None


def parse_int(value: Any) -> int | None:
    """Parse integer values safely, returning None when absent or unparseable."""
    cleaned = clean_scalar(value)
    if cleaned is None or isinstance(cleaned, bool):
        return None
    try:
        return int(cleaned)
    except (TypeError, ValueError):
        return None


def parse_bool(value: Any) -> bool | None:
    """Parse boolean values safely, returning None when absent."""
    cleaned = clean_scalar(value)
    if cleaned is None:
        return None
    if isinstance(cleaned, bool):
        return cleaned
    if isinstance(cleaned, str):
        lowered = cleaned.strip().lower()
        if lowered in {"true", "1", "yes"}:
            return True
        if lowered in {"false", "0", "no"}:
            return False
        return None
    return bool(cleaned)


def to_json_string(value: Any) -> str | None:
    """Serialize nested dict/list values to JSON string or None if absent/empty."""
    if value is None:
        return None
    if isinstance(value, str):
        return clean_scalar(value)
    return json.dumps(deep_serialize(value), sort_keys=True)


def flatten_dict(
    obj: dict[str, Any],
    parent_key: str = "",
    sep: str = "_",
) -> dict[str, Any]:
    """Recursively flatten nested dicts into snake_case keys.

    Lists/arrays and non-primitive objects are converted to JSON-safe values
    (with lists serialized as JSON strings so Parquet columns remain flat).
    """
    items: dict[str, Any] = {}
    for raw_key, value in obj.items():
        snake_key = to_snake_case(str(raw_key))
        new_key = f"{parent_key}{sep}{snake_key}" if parent_key else snake_key
        if isinstance(value, dict):
            if value:
                items.update(flatten_dict(value, parent_key=new_key, sep=sep))
            else:
                items[new_key] = None
        elif isinstance(value, (list, tuple)):
            items[new_key] = json.dumps(deep_serialize(value), sort_keys=True)
        else:
            serialized = deep_serialize(value)
            items[new_key] = None if serialized == "None" else serialized
    return items


class BaseNormalizer(ABC):
    """Abstract base class for DocuSign record normalizers."""

    table_name: str

    @abstractmethod
    def normalize(self, records: list[dict[str, Any]]) -> dict[str, list[dict[str, Any]]]:
        """Normalize raw DocuSign records into {table_name: [flat_row, ...]}."""
