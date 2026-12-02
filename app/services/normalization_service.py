"""Normalization service: flattens raw DocuSign records into Parquet/JSON and uploads to MinIO."""

from __future__ import annotations

import asyncio
import json
import logging
import shutil
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import pandas as pd
import pyarrow as pa
import pyarrow.parquet as pq

from app.clients.minio_client import MinIOClient
from app.config import Settings, get_settings
from app.models.job import JobStatus
from app.normalizers import (
    DocumentNormalizer,
    EnvelopeNormalizer,
    RecipientNormalizer,
    TemplateNormalizer,
)
from app.services.extraction_service import ScanNotFoundError
from app.services.job_service import JobService

logger = logging.getLogger(__name__)

SUPPORTED_OBJECTS_CATALOG: list[dict[str, str]] = [
    {
        "object_type": "envelope",
        "table_name": "envelopes",
        "foreign_key": "envelope_id",
        "description": "Core DocuSign envelope signing transactions (status, dates, subject, sender, custom fields).",
    },
    {
        "object_type": "recipient",
        "table_name": "recipients",
        "foreign_key": "envelope_id",
        "description": "Envelope recipients (signers, carbon copies, agents, roles, signing status).",
    },
    {
        "object_type": "document",
        "table_name": "documents",
        "foreign_key": "envelope_id",
        "description": "Metadata for documents attached to each envelope.",
    },
    {
        "object_type": "template",
        "table_name": "templates",
        "foreign_key": "envelope_id",
        "description": "Reusable DocuSign envelope templates configured on the account.",
    },
]


def _read_json(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


def _serialize_rows_to_parquet_bytes(rows: list[dict[str, Any]]) -> bytes:
    """Convert flat row dicts to Parquet bytes using pandas + pyarrow."""
    if not rows:
        empty_table = pa.table({"envelope_id": pa.array([], type=pa.string())})
        buf = pa.BufferOutputStream()
        pq.write_table(empty_table, buf)
        return buf.getvalue().to_pybytes()

    df = pd.DataFrame(rows)
    if "envelope_id" not in df.columns:
        df["envelope_id"] = None
    # Ensure mixed object columns coerce cleanly for pyarrow Parquet writing
    for col in df.columns:
        if df[col].dtype == object:
            df[col] = df[col].where(df[col].notna(), None)
            df[col] = df[col].apply(
                lambda v: v if (v is None or isinstance(v, (str, int, float, bool))) else json.dumps(v, default=str)
            )
    buf = pa.BufferOutputStream()
    table = pa.Table.from_pandas(df, preserve_index=False)
    pq.write_table(table, buf)
    return buf.getvalue().to_pybytes()


def _serialize_rows_to_json_bytes(rows: list[dict[str, Any]]) -> bytes:
    return json.dumps(rows, indent=2, default=str).encode("utf-8")


class NormalizationService:
    """Runs DocuSign normalizers, writes Parquet/JSON, and publishes to MinIO."""

    def __init__(
        self,
        settings: Settings | None = None,
        job_service: JobService | None = None,
        minio_client: MinIOClient | None = None,
    ) -> None:
        self._settings = settings or get_settings()
        self._job_service = job_service or JobService(settings=self._settings)
        self._minio_client = minio_client or MinIOClient(settings=self._settings)
        self._envelope_normalizer = EnvelopeNormalizer()
        self._recipient_normalizer = RecipientNormalizer()
        self._document_normalizer = DocumentNormalizer()
        self._template_normalizer = TemplateNormalizer()

    def _scan_dir(self, scan_id: str) -> Path:
        return Path(self._settings.DATA_DIR) / "scans" / scan_id

    def _normalized_dir(self, scan_id: str) -> Path:
        return self._scan_dir(scan_id) / "normalized"

    def _load_raw_records(self, scan_id: str) -> dict[str, list[dict[str, Any]]]:
        """Load raw extracted JSON pages from local disk synchronously (called via to_thread)."""
        raw_dir = self._scan_dir(scan_id) / "raw"
        envelopes: list[dict[str, Any]] = []
        recipients: list[dict[str, Any]] = []
        documents: list[dict[str, Any]] = []
        templates: list[dict[str, Any]] = []

        env_dir = raw_dir / "envelopes"
        if env_dir.exists():
            for p in sorted(env_dir.glob("page_*.json")):
                data = _read_json(p)
                if isinstance(data, list):
                    envelopes.extend(data)

        details_dir = raw_dir / "details"
        if details_dir.exists():
            for p in sorted(details_dir.glob("*_recipients.json")):
                recipients.append(_read_json(p))
            for p in sorted(details_dir.glob("*_documents.json")):
                documents.append(_read_json(p))

        tpl_dir = raw_dir / "templates"
        if tpl_dir.exists():
            for p in sorted(tpl_dir.glob("page_*.json")):
                data = _read_json(p)
                if isinstance(data, list):
                    templates.extend(data)

        return {
            "envelopes": envelopes,
            "recipients": recipients,
            "documents": documents,
            "templates": templates,
        }

    async def normalize_scan(
        self,
        scan_id: str,
        output_format: str = "parquet",
        save_to_disk: bool = True,
        upload_to_minio: bool = True,
    ) -> dict[str, Any]:
        """Normalize raw scan records, write Parquet/JSON, upload to MinIO, and clean up."""
        fmt = output_format.lower().strip()
        if fmt not in {"parquet", "json"}:
            raise ValueError(f"Unsupported output format '{output_format}'. Must be 'parquet' or 'json'.")

        job = await self._job_service.get_job(scan_id)
        if job is None:
            raise ScanNotFoundError(f"Scan '{scan_id}' not found.")

        await self._job_service.update_job_status(scan_id, JobStatus.NORMALIZING)
        raw_records = await asyncio.to_thread(self._load_raw_records, scan_id)

        normalized_tables: dict[str, list[dict[str, Any]]] = {}
        normalized_tables.update(self._envelope_normalizer.normalize(raw_records["envelopes"]))
        normalized_tables.update(self._recipient_normalizer.normalize(raw_records["recipients"]))
        normalized_tables.update(self._document_normalizer.normalize(raw_records["documents"]))
        normalized_tables.update(self._template_normalizer.normalize(raw_records["templates"]))

        table_counts = {name: len(rows) for name, rows in normalized_tables.items()}

        def _render_and_save() -> tuple[dict[str, bytes], dict[str, Path]]:
            payload_bytes: dict[str, bytes] = {}
            saved_paths: dict[str, Path] = {}
            norm_dir = self._normalized_dir(scan_id)
            if save_to_disk:
                norm_dir.mkdir(parents=True, exist_ok=True)
            for table_name, rows in normalized_tables.items():
                data = (
                    _serialize_rows_to_parquet_bytes(rows)
                    if fmt == "parquet"
                    else _serialize_rows_to_json_bytes(rows)
                )
                payload_bytes[table_name] = data
                if save_to_disk:
                    out_path = norm_dir / f"{table_name}.{fmt}"
                    out_path.write_bytes(data)
                    saved_paths[table_name] = out_path
            return payload_bytes, saved_paths

        payload_bytes, saved_paths = await asyncio.to_thread(_render_and_save)
        now = datetime.now(timezone.utc)
        await self._job_service.update_entity_counts(
            scan_id,
            counts=table_counts,
            normalized_at=now,
        )

        uploaded_keys: dict[str, str] = {}
        minio_uploaded_at: datetime | None = None
        if upload_to_minio:
            await self._job_service.update_job_status(scan_id, JobStatus.UPLOADING_TO_MINIO)
            upload_sources: dict[str, Path | bytes] = (
                {k: v for k, v in saved_paths.items()} if save_to_disk else dict(payload_bytes)
            )
            uploaded_keys = await self._minio_client.upload_normalized_data(
                scan_id=scan_id,
                organization_id=job.organization_id,
                processing_date=now.date(),
                tables=upload_sources,
                ext=fmt,
            )
            minio_uploaded_at = datetime.now(timezone.utc)
            await self._job_service.update_entity_counts(
                scan_id,
                counts={"_uploaded_keys": uploaded_keys},
                minio_uploaded_at=minio_uploaded_at,
            )

        tables_metadata = [
            {
                "table_name": name,
                "format": fmt,
                "row_count": table_counts[name],
                "local_path": str(saved_paths[name]) if (name in saved_paths and not upload_to_minio) else None,
                "minio_object_key": uploaded_keys.get(name),
                "size_bytes": len(payload_bytes[name]),
            }
            for name in normalized_tables
        ]
        await self._job_service.update_entity_counts(
            scan_id,
            counts={"_tables": tables_metadata},
        )

        # Clean up local raw/scan data on success
        def _cleanup_local() -> None:
            scan_dir = self._scan_dir(scan_id)
            raw_dir = scan_dir / "raw"
            if raw_dir.exists():
                shutil.rmtree(raw_dir, ignore_errors=True)
            if upload_to_minio and scan_dir.exists():
                shutil.rmtree(scan_dir, ignore_errors=True)

        await asyncio.to_thread(_cleanup_local)

        return {
            "scan_id": scan_id,
            "organization_id": job.organization_id,
            "format": fmt,
            "table_counts": table_counts,
            "tables": tables_metadata,
            "uploaded_to_minio": upload_to_minio,
        }

    async def list_normalized_tables(self, scan_id: str) -> list[dict[str, Any]]:
        """List normalized tables produced for a scan (from local disk or job metadata)."""
        job = await self._job_service.get_job(scan_id)
        if job is None:
            raise ScanNotFoundError(f"Scan '{scan_id}' not found.")

        counts = job.entity_record_counts or {}
        if isinstance(counts.get("_tables"), list):
            return list(counts["_tables"])

        norm_dir = self._normalized_dir(scan_id)
        if not norm_dir.exists():
            return []

        def _scan_files() -> list[dict[str, Any]]:
            found: list[dict[str, Any]] = []
            for p in sorted(norm_dir.iterdir()):
                if p.is_file() and p.suffix in {".parquet", ".json"}:
                    table_name = p.stem
                    found.append(
                        {
                            "table_name": table_name,
                            "format": p.suffix.lstrip("."),
                            "row_count": int(counts.get(table_name, 0)),
                            "local_path": str(p),
                            "minio_object_key": None,
                            "size_bytes": p.stat().st_size,
                        }
                    )
            return found

        return await asyncio.to_thread(_scan_files)

    @staticmethod
    def get_supported_objects() -> list[dict[str, str]]:
        """Return static catalog of supported DocuSign objects and output tables."""
        return list(SUPPORTED_OBJECTS_CATALOG)
