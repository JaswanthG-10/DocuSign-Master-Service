"""Standard pagination metadata builder."""

from __future__ import annotations

import math
from typing import Any


def build_pagination_info(page: int, page_size: int, total: int) -> dict[str, Any]:
    """Build standard pagination metadata dictionary."""
    safe_page = max(1, page)
    safe_size = max(1, page_size)
    safe_total = max(0, total)
    total_pages = math.ceil(safe_total / safe_size) if safe_total > 0 else 0
    return {
        "page": safe_page,
        "page_size": safe_size,
        "total": safe_total,
        "total_pages": total_pages,
        "has_next": safe_page < total_pages,
        "has_prev": safe_page > 1 and total_pages > 0,
    }
