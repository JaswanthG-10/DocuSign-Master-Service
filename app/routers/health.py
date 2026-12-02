"""Public unauthenticated endpoints (/api/health and /api/stats)."""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from fastapi import APIRouter, Depends, Response, status
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from app.clients.minio_client import MinIOClient
from app.config import Settings
from app.db import get_db
from app.dependencies import get_app_settings, get_job_service, get_minio_client
from app.models.dlq import FailedExternalCall
from app.services.job_service import JobService

router = APIRouter(tags=["public"])


@router.get("/health")
async def health(
    response: Response,
    db: AsyncSession = Depends(get_db),
    settings: Settings = Depends(get_app_settings),
    minio_client: MinIOClient = Depends(get_minio_client),
) -> dict[str, Any]:
    """Liveness/readiness probe checking PostgreSQL and MinIO reachability."""
    checks: dict[str, str] = {}
    healthy = True

    if settings.HEALTH_CHECK_DB:
        try:
            await db.execute(text("SELECT 1"))
            checks["database"] = "ok"
        except Exception as exc:
            checks["database"] = f"error: {exc}"
            healthy = False
    else:
        checks["database"] = "skipped"

    if settings.HEALTH_CHECK_MINIO:
        minio_ok = await minio_client.check_health()
        checks["minio"] = "ok" if minio_ok else "unreachable"
        if not minio_ok:
            healthy = False
    else:
        checks["minio"] = "skipped"

    if not healthy:
        response.status_code = status.HTTP_503_SERVICE_UNAVAILABLE

    return {
        "status": "healthy" if healthy else "unhealthy",
        "environment": settings.APP_ENV,
        "timestamp": datetime.now(timezone.utc).isoformat(),
        "checks": checks,
    }


@router.get("/stats")
async def service_stats(
    db: AsyncSession = Depends(get_db),
    job_service: JobService = Depends(get_job_service),
) -> dict[str, Any]:
    """Lightweight public service-level counters."""
    job_stats = await job_service.get_statistics(session=db)
    dlq_count = int(
        (await db.execute(select(func.count(FailedExternalCall.id)))).scalar_one() or 0
    )
    return {
        "jobs": job_stats,
        "dlq_failed_calls": dlq_count,
        "timestamp": datetime.now(timezone.utc).isoformat(),
    }
