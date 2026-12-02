"""Phase 4 tests: normalizers, explicit Arrow schemas, Parquet round-trip, MinIO, and cleanup."""

from __future__ import annotations

import json
from datetime import UTC, date, datetime
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pyarrow as pa
import pyarrow.parquet as pq
import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.clients.minio_client import MinIOClient
from app.config import Settings
from app.models.dlq import FailedExternalCall
from app.models.job import JobStatus
from app.normalizers import (
    DocumentNormalizer,
    EnvelopeNormalizer,
    RecipientNormalizer,
    TemplateNormalizer,
)
from app.services.job_service import JobService
from app.services.normalization_service import (
    TABLE_SCHEMAS,
    NormalizationService,
    _serialize_rows_to_parquet_bytes,
)


def test_envelope_normalizer_realistic_payload_and_missing_fields() -> None:
    """EnvelopeNormalizer handles realistic nested DocuSign payloads, missing fields, and no PII masking."""
    norm = EnvelopeNormalizer()
    res = norm.normalize(
        [
            {
                "envelopeId": "env-100",
                "status": "completed",
                "emailSubject": "Sign NDA - John Doe (SSN 123-45-6789)",
                "createdDateTime": "2026-01-01T10:00:00-05:00",
                "sentDateTime": "2026-01-01T15:05:00Z",
                "completedDateTime": None,
                "statusChangedDateTime": "None",
                "sender": {
                    "userId": "u-99",
                    "email": "sender@example.com",
                    "userName": "Sender Person",
                },
                "customFields": {
                    "textCustomFields": [{"name": "department", "value": "legal"}]
                },
                "extraField": "keep-me",
            },
            {
                "envelopeId": "env-101",
                # Missing sender, dates, customFields
            },
        ]
    )
    rows = res["envelopes"]
    assert len(rows) == 2

    r0 = rows[0]
    assert r0["envelope_id"] == "env-100"
    assert r0["status"] == "completed"
    # No PII masking
    assert r0["email_subject"] == "Sign NDA - John Doe (SSN 123-45-6789)"
    # Offset -05:00 converted to UTC 15:00
    assert r0["created_date_time"] == datetime(2026, 1, 1, 15, 0, 0, tzinfo=UTC)
    assert r0["sent_date_time"] == datetime(2026, 1, 1, 15, 5, 0, tzinfo=UTC)
    assert r0["completed_date_time"] is None
    assert r0["status_changed_date_time"] is None
    assert r0["sender_user_id"] == "u-99"
    assert r0["sender_email"] == "sender@example.com"
    assert r0["sender_name"] == "Sender Person"
    assert json.loads(r0["custom_fields"]) == {
        "textCustomFields": [{"name": "department", "value": "legal"}]
    }
    assert r0["extra_field"] == "keep-me"

    r1 = rows[1]
    assert r1["envelope_id"] == "env-101"
    assert r1["sender_name"] is None
    assert r1["custom_fields"] is None


def test_recipient_normalizer_all_recipient_types_and_no_dedup() -> None:
    """RecipientNormalizer expands all recipient types with typed routing_order and UTC timestamps."""
    norm = RecipientNormalizer()
    res = norm.normalize(
        [
            {
                "envelopeId": "env-200",
                "recipients": {
                    "signers": [
                        {
                            "recipientId": "1",
                            "name": "Alice Signer",
                            "email": "alice@example.com",
                            "roleName": "Signer 1",
                            "routingOrder": "1",
                            "status": "completed",
                            "sentDateTime": "2026-01-02T00:00:00Z",
                            "deliveredDateTime": "2026-01-02T00:01:00Z",
                            "signedDateTime": "2026-01-02T00:05:00Z",
                        }
                    ],
                    "carbonCopies": [
                        {
                            "recipientId": "2",
                            "name": "Bob CC",
                            "email": "bob@example.com",
                            "routingOrder": "2",
                            "status": "created",
                        }
                    ],
                    "certifiedDeliveries": [
                        {"recipientId": "3", "name": "Carol Cert", "email": "carol@example.com"}
                    ],
                    "inPersonSigners": [
                        {
                            "recipientId": "4",
                            "hostName": "Host",
                            "signerName": "InPerson",
                            "email": "ip@example.com",
                            "routingOrder": "3",
                        }
                    ],
                },
            }
        ]
    )
    rows = res["recipients"]
    assert len(rows) == 4
    assert all(r["envelope_id"] == "env-200" for r in rows)
    assert [r["recipient_type"] for r in rows] == [
        "signers",
        "carbon_copies",
        "certified_deliveries",
        "in_person_signers",
    ]
    assert rows[0]["routing_order"] == 1
    assert isinstance(rows[0]["routing_order"], int)
    assert rows[0]["signed_date_time"] == datetime(2026, 1, 2, 0, 5, 0, tzinfo=UTC)
    assert rows[2]["routing_order"] is None
    assert rows[2]["signed_date_time"] is None

    # Also support direct raw /recipients response (without "recipients" wrapper) and single dict
    direct_res = norm.normalize(
        [
            {"envelopeId": "env-201", "signers": [{"recipientId": "10", "name": "Direct"}]},
            {"envelope_id": "env-202", "recipientId": "11", "name": "Single"},
        ]
    )["recipients"]
    assert len(direct_res) == 2
    assert direct_res[0]["envelope_id"] == "env-201"
    assert direct_res[1]["envelope_id"] == "env-202"


def test_document_and_template_normalizers() -> None:
    """DocumentNormalizer and TemplateNormalizer flatten metadata cleanly with explicit types."""
    doc_norm = DocumentNormalizer()
    doc_res = doc_norm.normalize(
        [
            {
                "envelopeId": "env-300",
                "documents": {
                    "envelopeDocuments": [
                        {
                            "documentId": "1",
                            "name": "Contract.pdf",
                            "type": "content",
                            "order": "1",
                            "pages": [{"pageId": "p1", "sequence": "1"}],
                        }
                    ]
                },
            }
        ]
    )
    d0 = doc_res["documents"][0]
    assert d0["envelope_id"] == "env-300"
    assert d0["document_id"] == "1"
    assert d0["order"] == 1
    assert json.loads(d0["pages"]) == [{"pageId": "p1", "sequence": "1"}]

    tpl_norm = TemplateNormalizer()
    tpl_res = tpl_norm.normalize(
        [
            {
                "templateId": "tpl-400",
                "name": "Standard MSA",
                "description": "Master Services Agreement",
                "shared": "true",
                "created": "2026-01-01T12:00:00Z",
                "lastModified": "2026-01-05T12:00:00Z",
                "owner": {
                    "userId": "u-1",
                    "email": "owner@example.com",
                    "userName": "Alice",
                },
                "pageCount": "4",
            }
        ]
    )
    t0 = tpl_res["templates"][0]
    assert t0["template_id"] == "tpl-400"
    assert t0["envelope_id"] is None
    assert t0["shared"] is True
    assert t0["page_count"] == 4
    assert t0["owner_name"] == "Alice"
    assert t0["created"] == datetime(2026, 1, 1, 12, 0, 0, tzinfo=UTC)


def test_empty_input_produces_valid_parquet_with_explicit_schema() -> None:
    """Empty input writes valid Parquet files matching each table's explicit Arrow schema."""
    for table_name, expected_schema in TABLE_SCHEMAS.items():
        parquet_bytes = _serialize_rows_to_parquet_bytes(table_name, [])
        table = pq.read_table(pa.BufferReader(parquet_bytes))
        assert table.num_rows == 0
        assert table.schema.names == expected_schema.names
        assert table.schema.equals(expected_schema)


def test_parquet_round_trip_preserves_utc_timestamps_ints_and_nulls() -> None:
    """Parquet round-trip preserves UTC timestamp dtypes, int64, and real nulls (never 'None')."""
    env_rows = EnvelopeNormalizer().normalize(
        [
            {
                "envelopeId": "e-rt-1",
                "status": "sent",
                "emailSubject": "Hello",
                "createdDateTime": "2026-02-01T08:30:00-02:00",
                "completedDateTime": None,
                "sender": {"userId": "u1", "email": "u1@example.com", "userName": "U1"},
            }
        ]
    )["envelopes"]
    raw_bytes = _serialize_rows_to_parquet_bytes("envelopes", env_rows)
    table = pq.read_table(pa.BufferReader(raw_bytes))
    assert table.num_rows == 1
    assert pa.types.is_timestamp(table.schema.field("created_date_time").type)
    assert table.schema.field("created_date_time").type.tz == "UTC"
    py_row = table.to_pylist()[0]
    assert py_row["created_date_time"] == datetime(2026, 2, 1, 10, 30, 0, tzinfo=UTC)
    assert py_row["completed_date_time"] is None
    assert py_row["custom_fields"] is None

    rec_rows = RecipientNormalizer().normalize(
        [
            {
                "envelopeId": "e-rt-1",
                "recipients": {
                    "signers": [{"recipientId": "1", "routingOrder": "2", "name": "A"}]
                },
            }
        ]
    )["recipients"]
    rec_table = pq.read_table(pa.BufferReader(_serialize_rows_to_parquet_bytes("recipients", rec_rows)))
    assert pa.types.is_int64(rec_table.schema.field("routing_order").type)
    assert rec_table.to_pylist()[0]["routing_order"] == 2
    assert rec_table.to_pylist()[0]["email"] is None


def test_minio_object_key_path_format() -> None:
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


def _seed_raw_scan_files(data_dir: Path, scan_id: str) -> None:
    scan_dir = data_dir / scan_id
    (scan_dir / "envelopes").mkdir(parents=True, exist_ok=True)
    (scan_dir / "details").mkdir(parents=True, exist_ok=True)
    (scan_dir / "templates").mkdir(parents=True, exist_ok=True)

    (scan_dir / "envelopes" / "page_0001.json").write_text(
        json.dumps([{"envelopeId": "e1", "emailSubject": "Offer Letter", "status": "sent"}]),
        encoding="utf-8",
    )
    (scan_dir / "details" / "e1.json").write_text(
        json.dumps(
            {
                "envelopeId": "e1",
                "recipients": {"signers": [{"recipientId": "1", "email": "u@example.com"}]},
                "documents": {"envelopeDocuments": [{"documentId": "1", "name": "offer.pdf"}]},
            }
        ),
        encoding="utf-8",
    )
    (scan_dir / "templates" / "page_0001.json").write_text(
        json.dumps([{"templateId": "t1", "name": "Offer Template"}]),
        encoding="utf-8",
    )


@pytest.mark.asyncio
async def test_normalization_upload_cleanup_and_safe_rerun(
    test_settings: Settings, db_session: AsyncSession
) -> None:
    """Successful upload returns key list, sets timestamps, cleans local files; local re-run overwrites safely."""
    job_svc = JobService(settings=test_settings)
    scan_id = "scan-norm-ok"
    await job_svc.create_job(
        scan_id=scan_id,
        organization_id="org-xyz",
        date_range_from=datetime(2026, 1, 1, tzinfo=UTC),
        session=db_session,
    )
    _seed_raw_scan_files(Path(test_settings.DATA_DIR), scan_id)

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

    # First run with upload_to_minio=False, then re-run again -> overwrites, no duplicates
    res1 = await norm_svc.normalize_scan(
        scan_id=scan_id,
        output_format="parquet",
        save_to_disk=True,
        upload_to_minio=False,
    )
    assert res1["table_counts"] == {"envelopes": 1, "recipients": 1, "documents": 1, "templates": 1}
    norm_file = Path(test_settings.DATA_DIR) / scan_id / "normalized" / "envelopes.parquet"
    assert norm_file.is_file()
    assert pq.read_table(norm_file).num_rows == 1

    # Second run uploading to MinIO -> overwrites cleanly, uploads, and deletes local scan directory
    res2 = await norm_svc.normalize_scan(
        scan_id=scan_id,
        output_format="parquet",
        save_to_disk=True,
        upload_to_minio=True,
    )
    today_str = datetime.now(UTC).date().isoformat()
    expected_keys = [
        f"docusign/{t}/glynac_organization_id=org-xyz/processing_date={today_str}/{t}.parquet"
        for t in ("envelopes", "recipients", "documents", "templates")
    ]
    assert res2["uploaded_keys"] == expected_keys
    assert set(uploaded_objects.keys()) == set(expected_keys)
    mock_sdk.make_bucket.assert_called_once_with(test_settings.MINIO_BUCKET)

    # Local scan directory cleaned up after successful upload
    assert not (Path(test_settings.DATA_DIR) / scan_id).exists()

    job = await job_svc.get_job(scan_id)
    assert job is not None
    assert job.status == JobStatus.COMPLETED.value
    assert job.normalized_at is not None
    assert job.minio_uploaded_at is not None


@pytest.mark.asyncio
async def test_minio_transient_retry_and_permanent_failure_dlq_keeps_local_data(
    test_settings: Settings, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Transient MinIO error retries and succeeds; permanent failure writes DLQ, sets FAILED, keeps local data."""
    monkeypatch.setattr("app.resilience.retry.asyncio.sleep", AsyncMock())

    job_svc = JobService(settings=test_settings)

    # 1. Transient failure then success
    scan_retry = "scan-minio-retry"
    await job_svc.create_job(
        scan_id=scan_retry,
        organization_id="org-r",
        date_range_from=datetime(2026, 1, 1, tzinfo=UTC),
        session=db_session,
    )
    _seed_raw_scan_files(Path(test_settings.DATA_DIR), scan_retry)

    transient_sdk = MagicMock()
    transient_sdk.bucket_exists.return_value = True
    fput_attempts = {"count": 0}

    def _flaky_fput(bucket: str, key: str, file_path: str, content_type: str = "") -> None:
        fput_attempts["count"] += 1
        if fput_attempts["count"] == 1:
            raise ConnectionError("Temporary MinIO connection reset")

    transient_sdk.fput_object.side_effect = _flaky_fput
    norm_retry = NormalizationService(
        settings=test_settings,
        job_service=job_svc,
        minio_client=MinIOClient(settings=test_settings, client=transient_sdk),
    )
    res = await norm_retry.normalize_scan(scan_retry, output_format="parquet", upload_to_minio=True)
    assert len(res["uploaded_keys"]) == 4
    assert fput_attempts["count"] == 5  # 1 fail + 4 table uploads

    # 2. Permanent failure -> DLQ row + FAILED job + local files kept for retry
    scan_fail = "scan-minio-fail"
    await job_svc.create_job(
        scan_id=scan_fail,
        organization_id="org-f",
        date_range_from=datetime(2026, 1, 1, tzinfo=UTC),
        session=db_session,
    )
    _seed_raw_scan_files(Path(test_settings.DATA_DIR), scan_fail)

    failing_sdk = MagicMock()
    failing_sdk.bucket_exists.return_value = True
    failing_sdk.fput_object.side_effect = ConnectionError("MinIO unreachable")

    norm_fail = NormalizationService(
        settings=test_settings,
        job_service=job_svc,
        minio_client=MinIOClient(settings=test_settings, client=failing_sdk),
    )
    with pytest.raises(ConnectionError, match="MinIO unreachable"):
        await norm_fail.normalize_scan(scan_fail, output_format="parquet", upload_to_minio=True)

    failed_job = await job_svc.get_job(scan_fail)
    assert failed_job is not None
    assert failed_job.status == JobStatus.FAILED.value
    assert failed_job.error_message and "MinIO unreachable" in failed_job.error_message

    # Local scan data MUST be preserved so retry is possible
    assert (Path(test_settings.DATA_DIR) / scan_fail / "envelopes" / "page_0001.json").is_file()
    assert (Path(test_settings.DATA_DIR) / scan_fail / "normalized" / "envelopes.parquet").is_file()

    dlq_rows = (
        await db_session.execute(
            select(FailedExternalCall).where(FailedExternalCall.scan_id == scan_fail)
        )
    ).scalars().all()
    assert len(dlq_rows) == 1
    assert dlq_rows[0].target_service == "minio"
    assert dlq_rows[0].attempts == test_settings.EXTERNAL_CALL_MAX_RETRIES + 1


def test_minio_crypto_fallback_restricted_to_win32_and_logs_warning(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """minio.crypto fallback must never activate on Linux and must warn on win32."""
    import builtins
    import logging
    import sys

    from app.clients.minio_client import _import_minio_class

    caplog.set_level(logging.WARNING)
    real_import = builtins.__import__
    attempts = {"count": 0}

    def _simulated_crypto_block(name, globals=None, locals=None, fromlist=(), level=0):
        if name == "minio":
            attempts["count"] += 1
            if "minio.crypto" not in sys.modules:
                raise OSError("Cannot load native module 'Crypto.Util._cpuid_c'")
        return real_import(name, globals, locals, fromlist, level)

    # 1. On Linux, OSError must propagate (stub must NOT activate)
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.delitem(sys.modules, "minio.crypto", raising=False)
    monkeypatch.setattr(builtins, "__import__", _simulated_crypto_block)
    with pytest.raises(OSError, match="_cpuid_c"):
        _import_minio_class()
    assert "minio.crypto" not in sys.modules

    # 2. On win32, fallback activates with a clear warning
    monkeypatch.setattr(sys, "platform", "win32")
    cls = _import_minio_class()
    assert cls.__name__ == "Minio"
    assert "win32-only minio.crypto fallback stub" in caplog.text
    monkeypatch.delitem(sys.modules, "minio.crypto", raising=False)
