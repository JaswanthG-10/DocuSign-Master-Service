"""Scan lifecycle endpoints (/api/scan/*)."""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Query, status

from app.dependencies import get_audit_service, get_extraction_service, get_job_service
from app.models.job import Job
from app.schemas.scan import (
    CheckpointInfo,
    ScanListResponse,
    ScanResumeRequest,
    ScanStartRequest,
    ScanStartResponse,
    ScanStatisticsResponse,
    ScanStatusResponse,
)
from app.security.hmac_auth import AuthenticatedClient, hmac_auth_required
from app.services.audit_service import AuditService
from app.services.extraction_service import (
    ExtractionService,
    ScanConflictError,
    ScanNotFoundError,
)
from app.services.job_service import JobService
from app.utils.serialization import deep_serialize
from app.utils.time_utils import calculate_duration

router = APIRouter(
    prefix="/scan",
    tags=["scan"],
    dependencies=[Depends(hmac_auth_required)],
)


def _job_to_status_response(job: Job) -> ScanStatusResponse:
    latest_cp = None
    if job.checkpoints:
        last = max(job.checkpoints, key=lambda c: (c.last_updated_at, c.id))
        latest_cp = CheckpointInfo(
            stage=last.stage,
            cursor_position=last.cursor_position,
            records_processed=last.records_processed,
            checkpoint_data=last.checkpoint_data,
            last_updated_at=last.last_updated_at,
        )
    # Strip internal metadata keys (prefixed with _) from public counts map
    public_counts = {
        k: v for k, v in (job.entity_record_counts or {}).items() if not str(k).startswith("_")
    }
    return ScanStatusResponse(
        scan_id=job.id,
        organization_id=job.organization_id,
        status=job.status,
        date_range_from=job.date_range_from,
        date_range_to=job.date_range_to,
        entity_record_counts=deep_serialize(public_counts),
        error_message=job.error_message,
        started_at=job.started_at,
        completed_at=job.completed_at,
        normalized_at=job.normalized_at,
        minio_uploaded_at=job.minio_uploaded_at,
        last_heartbeat=job.last_heartbeat,
        duration_seconds=calculate_duration(job.started_at, job.completed_at),
        latest_checkpoint=latest_cp,
        created_at=job.created_at,
        updated_at=job.updated_at,
    )


@router.post("/start", response_model=ScanStartResponse, status_code=status.HTTP_202_ACCEPTED)
async def start_scan(
    request: ScanStartRequest,
    caller: AuthenticatedClient = Depends(hmac_auth_required),
    extraction_service: ExtractionService = Depends(get_extraction_service),
    audit_service: AuditService = Depends(get_audit_service),
) -> ScanStartResponse:
    """Validate payload, create job, kick off background extraction, and return 202."""
    job = await extraction_service.start_scan(request)
    audit_service.write_audit(
        event_category="scan",
        event_type="scan_started",
        actor_client_id=caller.client_id,
        actor_role=caller.role,
        organization_id=job.organization_id,
        resource_type="job",
        resource_id=job.id,
        http_method="POST",
        endpoint="/api/scan/start",
        status_code=202,
        outcome="SUCCESS",
    )
    return ScanStartResponse(
        scan_id=job.id,
        organization_id=job.organization_id,
        status=job.status,
        message="Scan job accepted and started in background.",
    )


@router.get("/list", response_model=ScanListResponse)
async def list_scans(
    organization_id: str | None = Query(default=None),
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20, ge=1, le=100),
    job_service: JobService = Depends(get_job_service),
) -> ScanListResponse:
    """List past and active scans with optional organization_id filter and pagination."""
    items, pagination = await job_service.list_jobs(
        organization_id=organization_id,
        page=page,
        page_size=page_size,
    )
    return ScanListResponse(
        items=[_job_to_status_response(j) for j in items],
        pagination=pagination,
    )


@router.get("/statistics", response_model=ScanStatisticsResponse)
async def get_scan_statistics(
    extraction_service: ExtractionService = Depends(get_extraction_service),
) -> ScanStatisticsResponse:
    """Return aggregate scan job counts by status."""
    stats = await extraction_service.get_scan_statistics()
    return ScanStatisticsResponse(**stats)


@router.get("/{scan_id}/status", response_model=ScanStatusResponse)
async def get_scan_status(
    scan_id: str,
    extraction_service: ExtractionService = Depends(get_extraction_service),
) -> ScanStatusResponse:
    """Return current status and checkpoint progress for a scan."""
    try:
        job = await extraction_service.get_scan_status(scan_id)
    except ScanNotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    return _job_to_status_response(job)


@router.post("/{scan_id}/cancel", response_model=ScanStatusResponse)
async def cancel_scan(
    scan_id: str,
    caller: AuthenticatedClient = Depends(hmac_auth_required),
    extraction_service: ExtractionService = Depends(get_extraction_service),
    audit_service: AuditService = Depends(get_audit_service),
) -> ScanStatusResponse:
    """Cancel an active scan job."""
    try:
        job = await extraction_service.cancel_scan(scan_id)
    except ScanNotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    audit_service.write_audit(
        event_category="scan",
        event_type="scan_cancelled",
        actor_client_id=caller.client_id,
        actor_role=caller.role,
        organization_id=job.organization_id,
        resource_type="job",
        resource_id=job.id,
        http_method="POST",
        endpoint=f"/api/scan/{scan_id}/cancel",
        status_code=200,
        outcome="SUCCESS",
    )
    return _job_to_status_response(job)


@router.post("/{scan_id}/resume", response_model=ScanStartResponse, status_code=status.HTTP_202_ACCEPTED)
async def resume_scan(
    scan_id: str,
    body: ScanResumeRequest | None = None,
    caller: AuthenticatedClient = Depends(hmac_auth_required),
    extraction_service: ExtractionService = Depends(get_extraction_service),
    audit_service: AuditService = Depends(get_audit_service),
) -> ScanStartResponse:
    """Resume a failed, cancelled, or crashed scan from its last checkpoint."""
    try:
        creds = body.credentials if body else None
        job = await extraction_service.resume_scan(scan_id, credentials=creds)
    except ScanNotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except ScanConflictError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    audit_service.write_audit(
        event_category="scan",
        event_type="scan_resumed",
        actor_client_id=caller.client_id,
        actor_role=caller.role,
        organization_id=job.organization_id,
        resource_type="job",
        resource_id=job.id,
        http_method="POST",
        endpoint=f"/api/scan/{scan_id}/resume",
        status_code=202,
        outcome="SUCCESS",
    )
    return ScanStartResponse(
        scan_id=job.id,
        organization_id=job.organization_id,
        status=job.status,
        message="Scan job resumed from last checkpoint.",
    )


@router.delete("/{scan_id}/remove")
async def remove_scan(
    scan_id: str,
    caller: AuthenticatedClient = Depends(hmac_auth_required),
    extraction_service: ExtractionService = Depends(get_extraction_service),
    audit_service: AuditService = Depends(get_audit_service),
) -> dict[str, object]:
    """Delete a scan record and local files (blocked while active)."""
    try:
        await extraction_service.remove_scan(scan_id)
    except ScanNotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except ScanConflictError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    audit_service.write_audit(
        event_category="scan",
        event_type="scan_removed",
        actor_client_id=caller.client_id,
        actor_role=caller.role,
        resource_type="job",
        resource_id=scan_id,
        http_method="DELETE",
        endpoint=f"/api/scan/{scan_id}/remove",
        status_code=200,
        outcome="SUCCESS",
    )
    return {"deleted": True, "scan_id": scan_id}
