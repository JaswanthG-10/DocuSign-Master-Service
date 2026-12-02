"""Normalization endpoints (/api/normalization/*)."""

from __future__ import annotations

from fastapi import APIRouter, Body, Depends, HTTPException, Query, status

from app.dependencies import get_audit_service, get_normalization_service
from app.models.job import InvalidStateTransitionError
from app.schemas.normalization import (
    NormalizedTableInfo,
    NormalizeRequest,
    NormalizeResponse,
    SupportedObjectInfo,
    SupportedObjectsResponse,
)
from app.security.hmac_auth import AuthenticatedClient, hmac_auth_required
from app.services.audit_service import AuditService
from app.services.extraction_service import ScanNotFoundError
from app.services.normalization_service import NormalizationService

router = APIRouter(
    prefix="/normalization",
    tags=["normalization"],
    dependencies=[Depends(hmac_auth_required)],
)


@router.get("/supported-objects", response_model=SupportedObjectsResponse)
async def get_supported_objects(
    normalization_service: NormalizationService = Depends(get_normalization_service),
) -> SupportedObjectsResponse:
    """Return static catalog of supported DocuSign objects and their output tables."""
    objects = [SupportedObjectInfo(**item) for item in normalization_service.get_supported_objects()]
    return SupportedObjectsResponse(objects=objects)


@router.post("/{scan_id}/normalize", response_model=NormalizeResponse)
async def normalize_scan(
    scan_id: str,
    format: str = Query(default="parquet", pattern="^(parquet|json)$"),
    save_to_disk: bool = Query(default=True),
    upload_to_minio: bool = Query(default=True),
    body: NormalizeRequest | None = Body(default=None),
    caller: AuthenticatedClient = Depends(hmac_auth_required),
    normalization_service: NormalizationService = Depends(get_normalization_service),
    audit_service: AuditService = Depends(get_audit_service),
) -> NormalizeResponse:
    """Run normalizers on a scan's raw files, write output, and optionally upload to MinIO."""
    effective_format = body.format if body is not None else format
    effective_save = body.save_to_disk if body is not None else save_to_disk
    effective_upload = body.upload_to_minio if body is not None else upload_to_minio
    try:
        res = await normalization_service.normalize_scan(
            scan_id=scan_id,
            output_format=effective_format,
            save_to_disk=effective_save,
            upload_to_minio=effective_upload,
        )
    except ScanNotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except InvalidStateTransitionError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail=str(exc)) from exc
    except Exception as exc:
        audit_service.write_audit(
            event_category="normalization",
            event_type="scan_normalized",
            actor_client_id=caller.client_id,
            actor_role=caller.role,
            resource_type="job",
            resource_id=scan_id,
            http_method="POST",
            endpoint=f"/api/normalization/{scan_id}/normalize",
            status_code=500,
            outcome="FAILURE",
            severity="ERROR",
            error_detail=str(exc),
        )
        raise HTTPException(
            status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
            detail=f"Normalization failed: {exc}",
        ) from exc

    audit_service.write_audit(
        event_category="normalization",
        event_type="scan_normalized",
        actor_client_id=caller.client_id,
        actor_role=caller.role,
        organization_id=res["organization_id"],
        resource_type="job",
        resource_id=scan_id,
        http_method="POST",
        endpoint=f"/api/normalization/{scan_id}/normalize",
        status_code=200,
        outcome="SUCCESS",
        extra_metadata={"format": res["format"], "table_counts": res["table_counts"]},
    )
    return NormalizeResponse(
        scan_id=res["scan_id"],
        organization_id=res["organization_id"],
        format=res["format"],
        table_counts=res["table_counts"],
        tables=[NormalizedTableInfo(**t) for t in res["tables"]],
        uploaded_to_minio=res["uploaded_to_minio"],
        message="Normalization completed successfully.",
    )


@router.get("/{scan_id}/tables", response_model=list[NormalizedTableInfo])
async def list_normalized_tables(
    scan_id: str,
    normalization_service: NormalizationService = Depends(get_normalization_service),
) -> list[NormalizedTableInfo]:
    """List normalized table files produced for a scan."""
    try:
        tables = await normalization_service.list_normalized_tables(scan_id)
    except ScanNotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    return [NormalizedTableInfo(**t) for t in tables]
