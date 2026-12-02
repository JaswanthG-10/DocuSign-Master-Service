"""MinIO object storage client wrapper with async threadpool offloading and retry/DLQ."""

from __future__ import annotations

import asyncio
import io
import logging
import sys
import types
from datetime import date, datetime
from pathlib import Path
from typing import Any

from app.config import Settings, get_settings
from app.resilience.retry import retry_call

logger = logging.getLogger(__name__)


def _import_minio_class() -> type[Any]:
    """Import minio.Minio, with a Windows-only fallback for pycryptodome DLL blocks."""
    try:
        from minio import Minio

        return Minio
    except OSError as exc:
        if sys.platform != "win32" or ("Crypto" not in str(exc) and "_cpuid_c" not in str(exc)):
            raise
        # minio.__init__ eagerly imports MinioAdmin -> minio.crypto -> pycryptodome,
        # which is unused by S3 Minio client operations.
        logger.warning(
            "Windows native DLL policy blocked pycryptodome while importing minio; "
            "activating win32-only minio.crypto fallback stub (S3 uploads unaffected)."
        )
        stub_crypto = types.ModuleType("minio.crypto")
        stub_crypto.decrypt = lambda *a, **kw: b""  # type: ignore[attr-defined]
        stub_crypto.encrypt = lambda *a, **kw: b""  # type: ignore[attr-defined]
        sys.modules.setdefault("minio.crypto", stub_crypto)
        from minio import Minio

        return Minio


class MinIOClient:
    """Async-safe wrapper around the official MinIO Python SDK."""

    def __init__(
        self,
        settings: Settings | None = None,
        client: Any | None = None,
    ) -> None:
        self._settings = settings or get_settings()
        self._client = client

    def _get_client(self) -> Any:
        if self._client is None:
            MinioCls = _import_minio_class()
            self._client = MinioCls(
                self._settings.MINIO_ENDPOINT,
                access_key=self._settings.MINIO_ACCESS_KEY or None,
                secret_key=self._settings.MINIO_SECRET_KEY or None,
                secure=self._settings.MINIO_SECURE,
            )
        return self._client

    @staticmethod
    def build_object_key(
        table_name: str,
        organization_id: str,
        processing_date: date | datetime | str,
        ext: str = "parquet",
    ) -> str:
        """Build canonical MinIO object key path for normalized DocuSign tables."""
        if isinstance(processing_date, datetime):
            date_str = processing_date.date().isoformat()
        elif isinstance(processing_date, date):
            date_str = processing_date.isoformat()
        else:
            date_str = str(processing_date)[:10]
        return (
            f"docusign/{table_name}/"
            f"glynac_organization_id={organization_id}/"
            f"processing_date={date_str}/"
            f"{table_name}.{ext}"
        )

    async def ensure_bucket_exists(
        self,
        bucket_name: str | None = None,
        organization_id: str | None = None,
        scan_id: str | None = None,
    ) -> str:
        """Ensure the configured MinIO bucket exists, creating it if missing."""
        bucket = bucket_name or self._settings.MINIO_BUCKET
        client = self._get_client()

        def _ensure() -> str:
            if not client.bucket_exists(bucket):
                client.make_bucket(bucket)
            return bucket

        return await retry_call(
            lambda: asyncio.to_thread(_ensure),
            max_retries=self._settings.EXTERNAL_CALL_MAX_RETRIES,
            delays=self._settings.EXTERNAL_CALL_RETRY_DELAYS,
            jitter=self._settings.EXTERNAL_CALL_JITTER,
            op_label="minio_ensure_bucket",
            dlq_target_service="minio",
            dlq_payload={"bucket": bucket},
            dlq_organization_id=organization_id,
            dlq_scan_id=scan_id,
        )

    async def upload_file(
        self,
        local_path: Path | str,
        object_key: str,
        content_type: str = "application/octet-stream",
        bucket_name: str | None = None,
        organization_id: str | None = None,
        scan_id: str | None = None,
    ) -> str:
        """Upload a local file to MinIO using fput_object inside a threadpool."""
        bucket = bucket_name or self._settings.MINIO_BUCKET
        path_str = str(local_path)
        client = self._get_client()

        def _put() -> str:
            client.fput_object(bucket, object_key, path_str, content_type=content_type)
            return object_key

        return await retry_call(
            lambda: asyncio.to_thread(_put),
            max_retries=self._settings.EXTERNAL_CALL_MAX_RETRIES,
            delays=self._settings.EXTERNAL_CALL_RETRY_DELAYS,
            jitter=self._settings.EXTERNAL_CALL_JITTER,
            op_label="minio_upload_file",
            dlq_target_service="minio",
            dlq_payload={"bucket": bucket, "object_key": object_key, "local_path": path_str},
            dlq_organization_id=organization_id,
            dlq_scan_id=scan_id,
        )

    async def upload_bytes(
        self,
        data: bytes,
        object_key: str,
        content_type: str = "application/octet-stream",
        bucket_name: str | None = None,
        organization_id: str | None = None,
        scan_id: str | None = None,
    ) -> str:
        """Upload in-memory bytes to MinIO using put_object inside a threadpool."""
        bucket = bucket_name or self._settings.MINIO_BUCKET
        client = self._get_client()

        def _put() -> str:
            stream = io.BytesIO(data)
            client.put_object(
                bucket,
                object_key,
                stream,
                length=len(data),
                content_type=content_type,
            )
            return object_key

        return await retry_call(
            lambda: asyncio.to_thread(_put),
            max_retries=self._settings.EXTERNAL_CALL_MAX_RETRIES,
            delays=self._settings.EXTERNAL_CALL_RETRY_DELAYS,
            jitter=self._settings.EXTERNAL_CALL_JITTER,
            op_label="minio_upload_bytes",
            dlq_target_service="minio",
            dlq_payload={"bucket": bucket, "object_key": object_key, "size_bytes": len(data)},
            dlq_organization_id=organization_id,
            dlq_scan_id=scan_id,
        )

    async def upload_normalized_data(
        self,
        scan_id: str,
        organization_id: str,
        processing_date: date | datetime | str,
        tables: dict[str, Path | bytes],
        ext: str = "parquet",
    ) -> list[str]:
        """Ensure bucket exists and upload each normalized table to its canonical MinIO path.

        Returns the list of uploaded object keys.
        """
        await self.ensure_bucket_exists(organization_id=organization_id, scan_id=scan_id)
        uploaded_keys: list[str] = []
        content_type = "application/octet-stream" if ext == "parquet" else "application/json"

        for table_name, source in tables.items():
            key = self.build_object_key(
                table_name=table_name,
                organization_id=organization_id,
                processing_date=processing_date,
                ext=ext,
            )
            if isinstance(source, (bytes, bytearray)):
                await self.upload_bytes(
                    bytes(source),
                    object_key=key,
                    content_type=content_type,
                    organization_id=organization_id,
                    scan_id=scan_id,
                )
            else:
                await self.upload_file(
                    local_path=source,
                    object_key=key,
                    content_type=content_type,
                    organization_id=organization_id,
                    scan_id=scan_id,
                )
            uploaded_keys.append(key)

        return uploaded_keys

    async def check_health(self) -> bool:
        """Lightweight readiness check verifying MinIO connectivity."""
        client = self._get_client()
        bucket = self._settings.MINIO_BUCKET

        def _probe() -> bool:
            client.bucket_exists(bucket)
            return True

        try:
            return await asyncio.to_thread(_probe)
        except Exception as exc:
            logger.warning("MinIO health check failed: %s", exc)
            return False
