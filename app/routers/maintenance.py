"""Maintenance endpoints (/api/maintenance/*)."""

from __future__ import annotations

from fastapi import APIRouter, Depends, Query

from app.dependencies import get_audit_service, get_job_service
from app.security.hmac_auth import AuthenticatedClient, hmac_auth_required
from app.services.audit_service import AuditService
from app.services.job_service import JobService

router = APIRouter(
    prefix="/maintenance",
    tags=["maintenance"],
    dependencies=[Depends(hmac_auth_required)],
)


@router.post("/cleanup")
async def cleanup_old_scans(
    days_old: int = Query(default=30, ge=0),
    caller: AuthenticatedClient = Depends(hmac_auth_required),
    job_service: JobService = Depends(get_job_service),
    audit_service: AuditService = Depends(get_audit_service),
) -> dict[str, int]:
    """Delete scan jobs and local files older than N days."""
    deleted = await job_service.cleanup_old_jobs(days_old=days_old)
    audit_service.write_audit(
        event_category="maintenance",
        event_type="cleanup_old_scans",
        actor_client_id=caller.client_id,
        actor_role=caller.role,
        http_method="POST",
        endpoint="/api/maintenance/cleanup",
        status_code=200,
        outcome="SUCCESS",
        extra_metadata={"days_old": days_old, "deleted_jobs": deleted},
    )
    return {"deleted_jobs": deleted, "days_old": days_old}


@router.post("/detect-crashed")
async def detect_crashed_jobs(
    timeout_minutes: int | None = Query(default=None, ge=1),
    caller: AuthenticatedClient = Depends(hmac_auth_required),
    job_service: JobService = Depends(get_job_service),
    audit_service: AuditService = Depends(get_audit_service),
) -> dict[str, object]:
    """Flag active jobs whose heartbeat is older than timeout_minutes as CRASHED."""
    crashed_ids = await job_service.detect_crashed_jobs(timeout_minutes=timeout_minutes)
    audit_service.write_audit(
        event_category="maintenance",
        event_type="detect_crashed_jobs",
        actor_client_id=caller.client_id,
        actor_role=caller.role,
        http_method="POST",
        endpoint="/api/maintenance/detect-crashed",
        status_code=200,
        outcome="SUCCESS",
        extra_metadata={"crashed_count": len(crashed_ids), "crashed_job_ids": crashed_ids},
    )
    return {"crashed_count": len(crashed_ids), "crashed_job_ids": crashed_ids}
