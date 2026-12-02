"""Pydantic schemas for normalization endpoints."""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field


class NormalizeRequest(BaseModel):
    """Optional request body for triggering normalization on a scan."""

    format: Literal["parquet", "json"] = "parquet"
    save_to_disk: bool = True
    upload_to_minio: bool = True


class NormalizedTableInfo(BaseModel):
    """Metadata for a single normalized output table."""

    table_name: str
    format: str
    row_count: int
    local_path: str | None = None
    minio_object_key: str | None = None
    size_bytes: int | None = None


class NormalizeResponse(BaseModel):
    """Result of normalizing a scan's extracted DocuSign data."""

    scan_id: str
    organization_id: str
    format: str
    table_counts: dict[str, int]
    tables: list[NormalizedTableInfo]
    uploaded_to_minio: bool
    message: str


class SupportedObjectInfo(BaseModel):
    """Static metadata describing a supported DocuSign object and output table."""

    object_type: str
    table_name: str
    foreign_key: str | None = None
    description: str


class SupportedObjectsResponse(BaseModel):
    """Catalog of supported DocuSign objects."""

    objects: list[SupportedObjectInfo] = Field(default_factory=list)
