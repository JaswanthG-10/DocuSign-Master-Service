"""Phase 4 tests: normalizers, Parquet serialization, MinIO key paths, and NormalizationService."""

from __future__ import annotations

import json
from datetime import date, datetime, timezone
from pathlib import Path
from unittest.mock import MagicMock

import pyarrow.parquet as pq
import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from app.clients.minio_client import MinIOClient
from app.config import Settings
from app.normalizers import (
    DocumentNormalizer,
    EnvelopeNormalizer,
    RecipientNormalizer,
    TemplateNormalizer,
)
from app.services.job_service import JobService
from app.services.normalization_service import NormalizationService


def test_envelope_normalizer_flattens_and_snake_cases() -> None:
    """EnvelopeNormalizer flattens nested dicts, uses snake_case, and preserves envelope_id."""
    norm = EnvelopeNormalizer()
    res = norm.normalize(
        [
            {
                "envelopeId": "env-100",
                "emailSubject": "Please sign NDA",
                "status": "completed",
                "sender": {"userName": "Bob", "email": "bob@example.com"},
                "customFields": {"textCustomFields": [{"name": "dept", "value": "legal"}]},
            }
        ]
    )
    assert "envelopes" in res
    rows = res["envelopes"]
    assert len(rows) == 1
    row = rows[0]
    assert row["envelope_id"] == "env-100"
    assert row["email_subject"] == "Please sign NDA"
    assert row["sender_user_name"] == "Bob"
    assert row["sender_email"] == "bob@example.com"
    assert "custom_fields_text_custom_fields" in row


def test_recipient_normalizer_expands_groups_with_envelope_fk() -> None:
    """RecipientNormalizer expands signers/carbonCopies into flat rows with envelope_id FK."""
    norm = RecipientNormalizer()
    res = norm.normalize(
        [
            {
                "envelopeId": "env-200",
                "recipients": {
                    "signers": [{"recipientId": "1", "email": "s@example.com", "status": "completed"}],
                    "carbonCopies": [{"recipientId": "2", "email": "cc@example.com"}],
                },
            }
        ]
    )
    rows = res["recipients"]
    assert len(rows) == 2
    assert all(r["envelope_id"] == "env-200" for r in rows)
    assert rows[0]["recipient_type"] == "signers"
    assert rows[1]["recipient_type"] == "carbon_copies"
    assert rows[0]["email"] == "s@example.com"


def test_document_normalizer_expands_documents_with_envelope_fk() -> None:
    """DocumentNormalizer extracts envelopeDocuments into flat rows with envelope_id FK."""
    norm = DocumentNormalizer()
    res = norm.normalize(
        [
            {
                "envelopeId": "env-300",
                "documents": {
                    "envelopeDocuments": [
                        {"documentId": "1", "name": "Contract.pdf", "pages": [{"pageId": "p1"}]}
                    ]
                },
            }
        ]
    )
    rows = res["documents"]
    assert len(rows) == 1
    assert rows[0]["envelope_id"] == "env-300"
    assert rows[0]["document_id"] == "1"
    assert rows[0]["name"] == "Contract.pdf"


def test_template_normalizer_includes_envelope_id_fk() -> None:
    """TemplateNormalizer flattens nested owner fields and includes envelope_id FK."""
    norm = TemplateNormalizer()
    res = norm.normalize(
        [
            {
                "templateId": "tpl-400",
                "name": "Standard MSA",
                "owner": {"userName": "Alice", "userId": "u-1"},
            }
        ]
    )
    rows = res["templates"]
    assert len(rows) == 1
    assert rows[0]["template_id"] == "tpl-400"
    assert rows[0]["owner_user_name"] == "Alice"
    assert "envelope_id" in rows[0]


def test_minio_key_path_format(test_settings: Settings) -> None:
    """MinIOClient builds the exact canonical key path specified in DESIGN.md."""
    key = MinIOClient.build_object_key(
        table_name="envelopes",
        organization_id="org_abc",
        processing_date=date(2026, 12, 2),
        ext="parquet",
    )
    assert (
        key
        == "docusign/envelopes/glynac_organization_id=org_abc/processing_date=2026-12-02/envelopes.parquet"
    )


@pytest.mark.asyncio
async def test_normalization_service_parquet_upload_and_cleanup(
    test_settings: Settings, db_session: AsyncSession
) -> None:
    """NormalizationService normalizes raw disk files to Parquet, uploads to MinIO, and cleans up."""
    job_svc = JobService(settings=test_settings)
    scan_id = "scan-norm-1"
    await job_svc.create_job(
        scan_id=scan_id,
        organization_id="org-xyz",
        date_range_from=datetime(2026, 1, 1, tzinfo=timezone.utc),
        session=db_session,
    )

    raw_dir = Path(test_settings.DATA_DIR) / "scans" / scan_id / "raw"
    (raw_dir / "envelopes").mkdir(parents=True, exist_ok=True)
    (raw_dir / "details").mkdir(parents=True, exist_ok=True)
    (raw_dir / "templates").mkdir(parents=True, exist_ok=True)

    (raw_dir / "envelopes" / "page_00000.json").write_text(
        json.dumps([{"envelopeId": "e1", "emailSubject": "Offer Letter", "status": "sent"}]),
        encoding="utf-8",
    )
    (raw_dir / "details" / "e1_recipients.json").write_text(
        json.dumps({"envelopeId": "e1", "recipients": {"signers": [{"email": "u@example.com"}]}}),
        encoding="utf-8",
    )
    (raw_dir / "details" / "e1_documents.json").write_text(
        json.dumps({"envelopeId": "e1", "documents": {"envelopeDocuments": [{"documentId": "1", "name": "offer.pdf"}]}}),
        encoding="utf-8",
    )
    (raw_dir / "templates" / "page_00000.json").write_text(
        json.dumps([{"templateId": "t1", "name": "Offer Template"}]),
        encoding="utf-8",
    )

    mock_sdk = MagicMock()
    mock_sdk.bucket_exists.return_value = False
    uploaded_objects: dict[str, bytes] = {}

    def fake_fput(bucket: str, key: str, file_path: str, content_type: str = "") -> None:
        uploaded_objects[key] = Path(file_path).read_bytes()

    mock_sdk.fput_object.side_effect = fake_fput

    minio_client = MinIOClient(settings=test_settings, client=mock_sdk)
    norm_svc = NormalizationService(
        settings=test_settings,
        job_service=job_svc,
        minio_client=minio_client,
    )

    result = await norm_svc.normalize_scan(
        scan_id=scan_id,
        output_format="parquet",
        save_to_disk=True,
        upload_to_minio=True,
    )
    assert result["table_counts"] == {
        "envelopes": 1,
        "recipients": 1,
        "documents": 1,
        "templates": 1,
    }
    assert result["uploaded_to_minio"] is True
    mock_sdk.make_bucket.assert_called_once_with(test_settings.MINIO_BUCKET)

    today_str = datetime.now(timezone.utc).date().isoformat()
    expected_env_key = (
        f"docusign/envelopes/glynac_organization_id=org-xyz/processing_date={today_str}/envelopes.parquet"
    )
    assert expected_env_key in uploaded_objects

    # Verify uploaded bytes are valid Parquet readable by pyarrow
    import pyarrow as pa

    reader = pa.BufferReader(uploaded_objects[expected_env_key])
    arrow_table = pq.read_table(reader)
    assert arrow_table.num_rows == 1
    assert arrow_table.to_pydict()["envelope_id"] == ["e1"]

    # Local scan directory cleaned up after MinIO upload
    assert not (Path(test_settings.DATA_DIR) / "scans" / scan_id).exists()

    # Job timestamps updated & tables listable from metadata
    job = await job_svc.get_job(scan_id)
    assert job is not None
    assert job.normalized_at is not None
    assert job.minio_uploaded_at is not None
    tables_info = await norm_svc.list_normalized_tables(scan_id)
    assert len(tables_info) == 4
