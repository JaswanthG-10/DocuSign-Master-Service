"""Pydantic schemas for audit logs and audit statistics."""

from __future__ import annotations

from datetime import datetime
from typing import Any

from pydantic import BaseModel, Field


class AuditLogItem(BaseModel):
    """Serialized audit log record."""

    id: int
    event_category: str
    event_type: str
    actor_client_id: str | None = None
    actor_role: str | None = None
    organization_id: str | None = None
    entity_type: str | None = None
    resource_type: str | None = None
    resource_id: str | None = None
    http_method: str | None = None
    endpoint: str | None = None
    request_ip: str | None = None
    status_code: int | None = None
    outcome: str
    severity: str
    error_detail: str | None = None
    extra_metadata: dict[str, Any] | None = None
    created_at: datetime


class AuditLogsResponse(BaseModel):
    """Paginated audit logs response."""

    items: list[AuditLogItem]
    pagination: dict[str, Any]


class AuditStatsResponse(BaseModel):
    """Rolling-window audit aggregates."""

    window_minutes: int
    total: int
    by_outcome: dict[str, int] = Field(default_factory=dict)
    by_category: dict[str, int] = Field(default_factory=dict)
    by_event_type: dict[str, int] = Field(default_factory=dict)
