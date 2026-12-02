"""Audit log query and aggregation endpoints (/api/audit/*)."""

from __future__ import annotations

from datetime import datetime

from fastapi import APIRouter, Depends, Query

from app.dependencies import get_audit_service
from app.schemas.audit import AuditLogItem, AuditLogsResponse, AuditStatsResponse
from app.security.hmac_auth import hmac_auth_required
from app.services.audit_service import AuditService

router = APIRouter(
    prefix="/audit",
    tags=["audit"],
    dependencies=[Depends(hmac_auth_required)],
)


@router.get("/logs", response_model=AuditLogsResponse)
async def get_audit_logs(
    org_id: str | None = Query(default=None),
    event_category: str | None = Query(default=None),
    event_type: str | None = Query(default=None),
    outcome: str | None = Query(default=None),
    from_date: datetime | None = Query(default=None),
    to_date: datetime | None = Query(default=None),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20, ge=1, le=100),
    audit_service: AuditService = Depends(get_audit_service),
) -> AuditLogsResponse:
    """Query paginated audit logs with filters."""
    items, pagination = await audit_service.get_audit_logs(
        org_id=org_id,
        event_category=event_category,
        event_type=event_type,
        outcome=outcome,
        from_date=from_date,
        to_date=to_date,
        page=page,
        page_size=page_size,
    )
    return AuditLogsResponse(
        items=[AuditLogItem.model_validate(item, from_attributes=True) for item in items],
        pagination=pagination,
    )


@router.get("/stats", response_model=AuditStatsResponse)
async def get_audit_stats(
    window_minutes: int = Query(default=60, ge=1, le=10080),
    audit_service: AuditService = Depends(get_audit_service),
) -> AuditStatsResponse:
    """Return rolling-window audit aggregates."""
    stats = await audit_service.get_audit_stats(window_minutes=window_minutes)
    return AuditStatsResponse(**stats)
