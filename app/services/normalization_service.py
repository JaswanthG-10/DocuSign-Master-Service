"""Normalization service: flattens raw DocuSign records into typed Parquet/JSON and uploads to MinIO."""

from __future__ import annotations

import asyncio
import json
import logging
import os
import shutil
import tempfile
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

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
    parse_bool,
    parse_int,
    parse_utc_datetime,
)
from app.services.extraction_service import ScanNotFoundError
from app.services.job_service import JobService
from app.utils.serialization import deep_serialize

logger = logging.getLogger(__name__)

_UTC_TS = pa.timestamp("us", tz="UTC")

TABLE_SCHEMAS: dict[str, pa.Schema] = {
    "envelopes": pa.schema(
        [
            pa.field("envelope_id", pa.string()),
            pa.field("status", pa.string()),
            pa.field("email_subject", pa.string()),
            pa.field("created_date_time", _UTC_TS),
            pa.field("sent_date_time", _UTC_TS),
            pa.field("completed_date_time", _UTC_TS),
            pa.field("status_changed_date_time", _UTC_TS),
            pa.field("sender_user_id", pa.string()),
            pa.field("sender_email", pa.string()),
            pa.field("sender_name", pa.string()),
            pa.field("custom_fields", pa.string()),
        ]
    ),
    "recipients": pa.schema(
        [
            pa.field("envelope_id", pa.string()),
            pa.field("recipient_id", pa.string()),
            pa.field("recipient_type", pa.string()),
            pa.field("name", pa.string()),
            pa.field("email", pa.string()),
            pa.field("role_name", pa.string()),
            pa.field("routing_order", pa.int64()),
            pa.field("status", pa.string()),
            pa.field("sent_date_time", _UTC_TS),
            pa.field("delivered_date_time", _UTC_TS),
            pa.field("signed_date_time", _UTC_TS),
            pa.field("declined_date_time", _UTC_TS),
        ]
    ),
    "documents": pa.schema(
        [
            pa.field("envelope_id", pa.string()),
            pa.field("document_id", pa.string()),
            pa.field("name", pa.string()),
            pa.field("type", pa.string()),
            pa.field("order", pa.int64()),
            pa.field("pages", pa.string()),
        ]
    ),
    "templates": pa.schema(
        [
            pa.field("template_id", pa.string()),
            pa.field("envelope_id", pa.string()),
            pa.field("name", pa.string()),
            pa.field("description", pa.string()),
            pa.field("shared", pa.bool_()),
            pa.field("created", _UTC_TS),
            pa.field("last_modified", _UTC_TS),
            pa.field("owner_user_id", pa.string()),
            pa.field("owner_email", pa.string()),
            pa.field("owner_name", pa.string()),
            pa.field("page_count", pa.int64()),
        ]
    ),
}

SUPPORTED_OBJECTS_CATALOG: list[dict[str, str]] = [
    {
        "object_type": "envelope",
        "table_name": "envelopes",
        "foreign_key": "envelope_id",
        "description": "Core DocuSign envelope signing transactions (status, dates, subject, sender, custom_fields JSON).",
    },
    {
        "object_type": "recipient",
        "table_name": "recipients",
        "foreign_key": "envelope_id",
        "description": "Envelope recipients across all recipient types (signers, carbon copies, certified deliveries, etc.).",
    },
    {
        "object_type": "document",
        "table_name": "documents",
        "foreign_key": "envelope_id",
        "description": "Metadata for documents attached to each envelope (no binary contents downloaded).",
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


def _write_bytes_atomic_sync(path: Path, data: bytes) -> None:
    """Atomically write bytes to disk via temp file in target directory + os.replace."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=".tmp_", suffix=path.suffix, dir=str(path.parent))
    try:
        with os.fdopen(fd, "wb") as tmp_file:
            tmp_file.write(data)
            tmp_file.flush()
            os.fsync(tmp_file.fileno())
        os.replace(tmp_name, path)
    except Exception:
        if os.path.exists(tmp_name):
            os.unlink(tmp_name)
        raise


def _coerce_column_values(
    rows: list[dict[str, Any]],
    col_name: str,
    arrow_type: pa.DataType,
) -> list[Any]:
    values: list[Any] = []
    for row in rows:
        raw = row.get(col_name)
        if pa.types.is_timestamp(arrow_type):
            values.append(parse_utc_datetime(raw))
        elif pa.types.is_integer(arrow_type):
            values.append(parse_int(raw))
        elif pa.types.is_boolean(arrow_type):
            values.append(parse_bool(raw))
        else:
            if raw is None or raw == "None":
                values.append(None)
            elif isinstance(raw, str):
                values.append(raw)
            elif isinstance(raw, (dict, list, tuple)):
                values.append(json.dumps(deep_serialize(raw), sort_keys=True))
            else:
                values.append(str(deep_serialize(raw)))
    return values


def _serialize_rows_to_parquet_bytes(table_name: str, rows: list[dict[str, Any]]) -> bytes:
    """Convert flat row dicts to Parquet bytes using an explicit pyarrow schema."""
    base_schema = TABLE_SCHEMAS.get(
        table_name, pa.schema([pa.field("envelope_id", pa.string())])
    )
    if not rows:
        empty_arrays = [pa.array([], type=field.type) for field in base_schema]
        empty_table = pa.Table.from_arrays(empty_arrays, schema=base_schema)
        buf = pa.BufferOutputStream()
        pq.write_table(empty_table, buf)
        return buf.getvalue().to_pybytes()

    base_names = set(base_schema.names)
    extra_cols = sorted(
        {str(k) for row in rows for k in row.keys()} - base_names
    )

    fields = list(base_schema) + [pa.field(col, pa.string()) for col in extra_cols]
    full_schema = pa.schema(fields)

    arrays = [
        pa.array(
            _coerce_column_values(rows, field.name, field.type),
            type=field.type,
        )
        for field in full_schema
    ]
    arrow_table = pa.Table.from_arrays(arrays, schema=full_schema)
    buf = pa.BufferOutputStream()
    pq.write_table(arrow_table, buf)
    return buf.getvalue().to_pybytes()


def _serialize_rows_to_json_bytes(rows: list[dict[str, Any]]) -> bytes:
    return json.dumps(deep_serialize(rows), indent=2, default=str).encode("utf-8")


class NormalizationService:
    """Runs DocuSign normalizers, writes typed Parquet/JSON, and publishes to MinIO."""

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
        return Path(self._settings.DATA_DIR) / scan_id

    def _normalized_dir(self, scan_id: str) -> Path:
        return self._scan_dir(scan_id) / "normalized"

    def _load_raw_records(self, scan_id: str) -> dict[str, list[dict[str, Any]]]:
        """Load raw extracted JSON pages from local disk synchronously (called via to_thread)."""
        scan_dir = self._scan_dir(scan_id)
        envelopes: list[dict[str, Any]] = []
        recipients: list[dict[str, Any]] = []
        documents: list[dict[str, Any]] = []
        templates: list[dict[str, Any]] = []

        env_dir = scan_dir / "envelopes"
        if env_dir.exists():
            for p in sorted(env_dir.glob("page_*.json")):
                data = _read_json(p)
                if isinstance(data, list):
                    envelopes.extend(data)

        details_dir = scan_dir / "details"
        if details_dir.exists():
            for p in sorted(details_dir.glob("*.json")):
                payload = _read_json(p)
                if not isinstance(payload, dict):
                    continue
                eid = payload.get("envelopeId") or payload.get("envelope_id") or p.stem
                if "recipients" in payload:
                    recipients.append({"envelopeId": eid, "recipients": payload["recipients"]})
                if "documents" in payload:
                    documents.append({"envelopeId": eid, "documents": payload["documents"]})

        tpl_dir = scan_dir / "templates"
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
        complete_on_success: bool = True,
    ) -> dict[str, Any]:
        """Normalize raw scan records, write Parquet/JSON atomically, upload to MinIO, and clean up."""
        fmt = output_format.lower().strip()
        if fmt not in {"parquet", "json"}:
            raise ValueError(
                f"Unsupported output format '{output_format}'. Must be 'parquet' or 'json'."
            )

        job = await self._job_service.get_job(scan_id)
        if job is None:
            raise ScanNotFoundError(f"Scan '{scan_id}' not found.")

        try:
            await self._job_service.update_job_status(scan_id, JobStatus.NORMALIZING)
            raw_records = await asyncio.to_thread(self._load_raw_records, scan_id)

            normalized_tables: dict[str, list[dict[str, Any]]] = {}
            normalized_tables.update(self._envelope_normalizer.normalize(raw_records["envelopes"]))
            normalized_tables.update(
                self._recipient_normalizer.normalize(raw_records["recipients"])
            )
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
                        _serialize_rows_to_parquet_bytes(table_name, rows)
                        if fmt == "parquet"
                        else _serialize_rows_to_json_bytes(rows)
                    )
                    payload_bytes[table_name] = data
                    if save_to_disk:
                        out_path = norm_dir / f"{table_name}.{fmt}"
                        _write_bytes_atomic_sync(out_path, data)
                        saved_paths[table_name] = out_path
                return payload_bytes, saved_paths

            payload_bytes, saved_paths = await asyncio.to_thread(_render_and_save)
            now = datetime.now(UTC)
            await self._job_service.update_entity_counts(
                scan_id,
                counts=table_counts,
                normalized_at=now,
            )

            uploaded_keys_list: list[str] = []
            uploaded_keys_map: dict[str, str] = {}
            if upload_to_minio:
                await self._job_service.update_job_status(scan_id, JobStatus.UPLOADING_TO_MINIO)
                upload_sources: dict[str, Path | bytes] = (
                    {k: v for k, v in saved_paths.items()}
                    if save_to_disk
                    else dict(payload_bytes)
                )
                uploaded_keys_list = await self._minio_client.upload_normalized_data(
                    scan_id=scan_id,
                    organization_id=job.organization_id,
                    processing_date=now.date(),
                    tables=upload_sources,
                    ext=fmt,
                )
                uploaded_keys_map = dict(
                    zip(upload_sources.keys(), uploaded_keys_list, strict=True)
                )
                minio_uploaded_at = datetime.now(UTC)
                await self._job_service.update_entity_counts(
                    scan_id,
                    counts={"_uploaded_keys": uploaded_keys_map},
                    minio_uploaded_at=minio_uploaded_at,
                )

            tables_metadata = [
                {
                    "table_name": name,
                    "format": fmt,
                    "row_count": table_counts[name],
                    "local_path": (
                        str(saved_paths[name])
                        if (name in saved_paths and not upload_to_minio)
                        else None
                    ),
                    "minio_object_key": uploaded_keys_map.get(name),
                    "size_bytes": len(payload_bytes[name]),
                }
                for name in normalized_tables
            ]
            await self._job_service.update_entity_counts(
                scan_id,
                counts={"_tables": tables_metadata},
            )

            if complete_on_success:
                await self._job_service.complete_job(scan_id, stats=table_counts)

            # Clean up local scan data ONLY after successful upload
            if upload_to_minio:
                def _cleanup_local() -> None:
                    scan_dir = self._scan_dir(scan_id)
                    if scan_dir.exists():
                        shutil.rmtree(scan_dir, ignore_errors=True)

                await asyncio.to_thread(_cleanup_local)

            return {
                "scan_id": scan_id,
                "organization_id": job.organization_id,
                "format": fmt,
                "table_counts": table_counts,
                "tables": tables_metadata,
                "uploaded_to_minio": upload_to_minio,
                "uploaded_keys": uploaded_keys_list,
            }
        except Exception as exc:
            logger.exception("Normalization/upload failed for scan %s: %s", scan_id, exc)
            await self._job_service.fail_job(scan_id, str(exc))
            raise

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
