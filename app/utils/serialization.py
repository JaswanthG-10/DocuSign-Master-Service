"""Recursive JSON-safe serialization helper."""

from __future__ import annotations

import base64
from datetime import date, datetime
from decimal import Decimal
from enum import Enum
from typing import Any
from uuid import UUID


def deep_serialize(obj: Any) -> Any:
    """Recursively convert Decimals, UUIDs, Enums, datetimes, bytes, and sets to JSON-safe types."""
    if obj is None or isinstance(obj, (bool, int, float, str)):
        return obj
    if isinstance(obj, Decimal):
        return float(obj)
    if isinstance(obj, UUID):
        return str(obj)
    if isinstance(obj, Enum):
        return deep_serialize(obj.value)
    if isinstance(obj, (datetime, date)):
        return obj.isoformat()
    if isinstance(obj, bytes):
        return base64.b64encode(obj).decode("ascii")
    if isinstance(obj, dict):
        return {str(k): deep_serialize(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple, set, frozenset)):
        return [deep_serialize(item) for item in obj]
    if hasattr(obj, "model_dump") and callable(obj.model_dump):
        return deep_serialize(obj.model_dump())
    return str(obj)
