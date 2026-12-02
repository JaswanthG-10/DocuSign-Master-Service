"""Manual Phase 4 smoke script against live DocuSign Sandbox and MinIO (.env).

Runs full extraction -> normalization -> MinIO upload for the last 30 days, prints row
counts and uploaded object keys, then reads one Parquet file back from MinIO and prints
its schema and first 3 rows. Never prints tokens, private keys, or credentials.
"""

from __future__ import annotations

import asyncio
import io
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

import pyarrow.parquet as pq  # noqa: E402

from app.clients.docusign_api import DocuSignAPIClient  # noqa: E402
from app.clients.docusign_auth import DocuSignAuthClient  # noqa: E402
from app.clients.minio_client import MinIOClient  # noqa: E402
from app.config import get_settings  # noqa: E402
from app.db import Base, get_engine  # noqa: E402
from app.schemas.scan import ScanStartRequest  # noqa: E402
from app.services.extraction_service import ExtractionService  # noqa: E402
from app.services.job_service import JobService  # noqa: E402
from app.services.normalization_service import NormalizationService  # noqa: E402


async def main() -> None:
    settings = get_settings()
    engine = get_engine()
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    job_service = JobService(settings=settings)
    auth_client = DocuSignAuthClient(settings=settings)
    api_client = DocuSignAPIClient(settings=settings, auth_client=auth_client)
    minio_client = MinIOClient(settings=settings)
    norm_service = NormalizationService(
        settings=settings,
        job_service=job_service,
        minio_client=minio_client,
    )
    extractor = ExtractionService(
        settings=settings,
        job_service=job_service,
        auth_client=auth_client,
        api_client=api_client,
        normalization_service=norm_service,
    )

    org_id = settings.DOCUSIGN_USER_ID or "smoke-org"
    from_date = datetime.now(UTC) - timedelta(days=30)

    job = await extractor.start_scan(
        ScanStartRequest(
            organization_id=org_id,
            date_range_from=from_date,
            auto_normalize=True,
            upload_to_minio=True,
            output_format="parquet",
        )
    )
    await extractor.wait_for_task(job.id)

    finished = await job_service.get_job(job.id)
    assert finished is not None
    print(f"Scan ID     : {finished.id}")
    print(f"Final Status: {finished.status}")
    if finished.error_message:
        print(f"Error       : {finished.error_message}")
        return

    counts = {
        k: v
        for k, v in (finished.entity_record_counts or {}).items()
        if not str(k).startswith("_")
    }
    uploaded_keys: dict[str, str] = (finished.entity_record_counts or {}).get("_uploaded_keys", {})
    print(f"Row counts  : {counts}")
    print(f"Object keys : {list(uploaded_keys.values())}")

    sample_key = uploaded_keys.get("envelopes") or next(iter(uploaded_keys.values()), None)
    if sample_key:
        sdk = minio_client._get_client()

        def _fetch_bytes() -> bytes:
            resp = sdk.get_object(settings.MINIO_BUCKET, sample_key)
            try:
                return resp.read()
            finally:
                resp.close()
                resp.release_conn()

        raw_bytes = await asyncio.to_thread(_fetch_bytes)
        table = pq.read_table(io.BytesIO(raw_bytes))
        print(f"\nRead back '{sample_key}' ({table.num_rows} rows):")
        print(table.schema)
        print("First 3 rows:", table.slice(0, 3).to_pylist())


if __name__ == "__main__":
    asyncio.run(main())
