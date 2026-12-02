"""Pydantic schemas for scan jobs, checkpoints, and statistics."""

from __future__ import annotations

from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, Field

from app.schemas.credentials import DocuSignCredentials


class ScanStartRequest(BaseModel):
    """Request payload to start a DocuSign extraction scan."""

    organization_id: str = Field(..., min_length=1, max_length=128)
    date_range_from: datetime
    date_range_to: datetime | None = None
    include_templates: bool = True
    auto_normalize: bool = True
    upload_to_minio: bool = True
    output_format: Literal["parquet", "json"] = "parquet"
    credentials: DocuSignCredentials | None = None


class ScanResumeRequest(BaseModel):
    """Optional credentials payload when resuming a scan."""

    credentials: DocuSignCredentials | None = None


class CheckpointInfo(BaseModel):
    """Checkpoint status snapshot."""

    stage: str
    cursor_position: str | None = None
    records_processed: int = 0
    checkpoint_data: dict[str, Any] | None = None
    last_updated_at: datetime | None = None


class ScanStartResponse(BaseModel):
    """Immediate 202 response when a scan is started or resumed."""

    scan_id: str
    organization_id: str
    status: str
    message: str


class ScanStatusResponse(BaseModel):
    """Detailed job status and progress information."""

    scan_id: str
    organization_id: str
    status: str
    date_range_from: datetime
    date_range_to: datetime | None = None
    entity_record_counts: dict[str, Any] = Field(default_factory=dict)
    error_message: str | None = None
    started_at: datetime | None = None
    completed_at: datetime | None = None
    normalized_at: datetime | None = None
    minio_uploaded_at: datetime | None = None
    last_heartbeat: datetime | None = None
    duration_seconds: float | None = None
    latest_checkpoint: CheckpointInfo | None = None
    created_at: datetime | None = None
    updated_at: datetime | None = None


class ScanListResponse(BaseModel):
    """Paginated list of scan jobs."""

    items: list[ScanStatusResponse]
    pagination: dict[str, Any]


class ScanStatisticsResponse(BaseModel):
    """Aggregate job counts by status."""

    total: int
    by_status: dict[str, int]
