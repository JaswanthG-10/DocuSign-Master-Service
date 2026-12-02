"""Phase 3 tests: job lifecycle, crash detection, extraction paging, checkpoints, and resume."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path

import httpx
import pytest
import respx
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.clients.docusign_api import DocuSignAPIClient
from app.clients.docusign_auth import DocuSignAuthClient
from app.config import Settings
from app.models.job import CheckpointStage, Job, JobStatus
from app.schemas.credentials import DocuSignCredentials
from app.schemas.scan import ScanStartRequest
from app.services.extraction_service import ExtractionService
from app.services.job_service import JobService


@pytest.mark.asyncio
async def test_job_service_credentials_security_and_crash_detection(
    test_settings: Settings, db_session: AsyncSession
) -> None:
    """Credentials are never stored in plain form; stale jobs are flagged CRASHED."""
    job_svc = JobService(settings=test_settings)
    creds = DocuSignCredentials(
        integration_key="ik-1",
        user_id="uid-1",
        private_key="SUPER-SECRET-PRIVATE-KEY-CONTENT",
    )
    job = await job_svc.create_job(
        scan_id="scan-sec-1",
        organization_id="org-1",
        date_range_from=datetime(2026, 1, 1, tzinfo=timezone.utc),
        request_config={"organization_id": "org-1", "credentials": creds.model_dump()},
        credentials=creds,
        session=db_session,
    )
    assert "credentials" not in (job.request_config or {})
    assert job.encrypted_credentials is not None
    assert "SUPER-SECRET-PRIVATE-KEY-CONTENT" not in job.encrypted_credentials
    decrypted = job_svc.decrypt_credentials(job.encrypted_credentials)
    assert decrypted is not None
    assert decrypted.private_key == "SUPER-SECRET-PRIVATE-KEY-CONTENT"

    # Simulate stale heartbeat in FETCHING_DETAILS
    await job_svc.update_job_status("scan-sec-1", JobStatus.FETCHING_DETAILS, session=db_session)
    db_job = await db_session.get(Job, "scan-sec-1")
    assert db_job is not None
    db_job.last_heartbeat = datetime.now(timezone.utc) - timedelta(minutes=30)
    await db_session.commit()

    crashed_ids = await job_svc.detect_crashed_jobs(timeout_minutes=10, session=db_session)
    assert crashed_ids == ["scan-sec-1"]
    refreshed = await job_svc.get_job("scan-sec-1", session=db_session)
    assert refreshed is not None
    assert refreshed.status == JobStatus.CRASHED.value


@pytest.mark.asyncio
async def test_job_service_startup_recovery_and_cleanup(
    test_settings: Settings, db_session: AsyncSession
) -> None:
    """Startup marks in-progress jobs CRASHED; cleanup removes old terminal jobs + disk files."""
    job_svc = JobService(settings=test_settings)
    await job_svc.create_job(
        scan_id="scan-abandoned",
        organization_id="org-1",
        date_range_from=datetime(2026, 1, 1, tzinfo=timezone.utc),
        session=db_session,
    )
    await job_svc.update_job_status("scan-abandoned", JobStatus.FETCHING_ENVELOPES, session=db_session)

    recovered = await job_svc.mark_abandoned_jobs_on_startup(session=db_session)
    assert recovered == ["scan-abandoned"]

    # Create disk files and age the job for cleanup
    scan_dir = Path(test_settings.DATA_DIR) / "scans" / "scan-abandoned"
    scan_dir.mkdir(parents=True, exist_ok=True)
    (scan_dir / "dummy.json").write_text("{}", encoding="utf-8")

    old_job = await db_session.get(Job, "scan-abandoned")
    assert old_job is not None
    old_job.created_at = datetime.now(timezone.utc) - timedelta(days=45)
    await db_session.commit()

    deleted_count = await job_svc.cleanup_old_jobs(days_old=30, session=db_session)
    assert deleted_count == 1
    assert not scan_dir.exists()
    assert await job_svc.get_job("scan-abandoned", session=db_session) is None


@pytest.mark.asyncio
async def test_extraction_service_full_run_and_disk_persistence(
    test_settings: Settings, db_session: AsyncSession
) -> None:
    """start_scan returns immediately and background task pages, saves to disk, and completes."""
    with respx.mock(assert_all_called=True) as mock:
        mock.post("https://account-d.docusign.com/oauth/token").mock(
            return_value=httpx.Response(200, json={"access_token": "tok-abc", "expires_in": 3600})
        )
        mock.get("https://account-d.docusign.com/oauth/userinfo").mock(
            return_value=httpx.Response(
                200,
                json={
                    "accounts": [
                        {
                            "account_id": "acct-1",
                            "base_uri": "https://demo.docusign.net",
                            "is_default": True,
                        }
                    ]
                },
            )
        )
        api_base = "https://demo.docusign.net/restapi/v2.1/accounts/acct-1"
        mock.get(f"{api_base}/envelopes").mock(
            side_effect=[
                httpx.Response(
                    200,
                    json={
                        "resultSetSize": "2",
                        "totalSetSize": "3",
                        "startPosition": "0",
                        "endPosition": "1",
                        "nextUri": "/envelopes?start_position=2&count=2",
                        "envelopes": [{"envelopeId": "env-1"}, {"envelopeId": "env-2"}],
                    },
                ),
                httpx.Response(
                    200,
                    json={
                        "resultSetSize": "1",
                        "totalSetSize": "3",
                        "startPosition": "2",
                        "endPosition": "2",
                        "envelopes": [{"envelopeId": "env-3"}],
                    },
                ),
            ]
        )
        for eid in ("env-1", "env-2", "env-3"):
            mock.get(f"{api_base}/envelopes/{eid}/recipients").mock(
                return_value=httpx.Response(200, json={"signers": [{"recipientId": "1"}]})
            )
            mock.get(f"{api_base}/envelopes/{eid}/documents").mock(
                return_value=httpx.Response(200, json={"envelopeDocuments": [{"documentId": "1"}]})
            )
        mock.get(f"{api_base}/templates").mock(
            return_value=httpx.Response(
                200,
                json={
                    "resultSetSize": "1",
                    "totalSetSize": "1",
                    "startPosition": "0",
                    "endPosition": "0",
                    "envelopeTemplates": [{"templateId": "tpl-1"}],
                },
            )
        )

        async with httpx.AsyncClient() as http_client:
            auth = DocuSignAuthClient(settings=test_settings, http_client=http_client)
            api = DocuSignAPIClient(settings=test_settings, http_client=http_client, auth_client=auth)
            job_svc = JobService(settings=test_settings)
            extractor = ExtractionService(
                settings=test_settings,
                job_service=job_svc,
                auth_client=auth,
                api_client=api,
            )

            job = await extractor.start_scan(
                ScanStartRequest(
                    organization_id="org-42",
                    date_range_from=datetime(2026, 1, 1, tzinfo=timezone.utc),
                    auto_normalize=False,
                )
            )
            assert job.status == JobStatus.PENDING.value
            await extractor.wait_for_task(job.id)

        finished = await job_svc.get_job(job.id)
        assert finished is not None
        assert finished.status == JobStatus.COMPLETED.value
        assert finished.entity_record_counts == {
            "envelopes": 3,
            "recipients": 3,
            "documents": 3,
            "templates": 1,
        }
        scan_dir = Path(test_settings.DATA_DIR) / "scans" / job.id
        assert (scan_dir / "raw" / "envelopes" / "page_00000.json").is_file()
        assert (scan_dir / "raw" / "envelopes" / "page_00001.json").is_file()
        assert (scan_dir / "raw" / "details" / "env-2_recipients.json").is_file()
        assert (scan_dir / "raw" / "templates" / "page_00000.json").is_file()


@pytest.mark.asyncio
async def test_extraction_service_resume_skips_completed_envelopes(
    test_settings: Settings, db_session: AsyncSession
) -> None:
    """Resuming a crashed scan skips completed envelope list and already-fetched details."""
    job_svc = JobService(settings=test_settings)
    scan_id = "scan-resume-1"
    await job_svc.create_job(
        scan_id=scan_id,
        organization_id="org-res",
        date_range_from=datetime(2026, 1, 1, tzinfo=timezone.utc),
        request_config={"include_templates": True, "auto_normalize": False},
    )
    # Write raw envelope page to disk as if page 0 already succeeded before crash
    raw_env_dir = Path(test_settings.DATA_DIR) / "scans" / scan_id / "raw" / "envelopes"
    raw_env_dir.mkdir(parents=True, exist_ok=True)
    (raw_env_dir / "page_00000.json").write_text(
        '[{"envelopeId": "env-1"}, {"envelopeId": "env-2"}]', encoding="utf-8"
    )
    await job_svc.save_checkpoint(
        scan_id=scan_id,
        stage=CheckpointStage.ENVELOPES.value,
        cursor_position=None,
        records_processed=2,
        checkpoint_data={"page_index": 1, "next_uri": None, "completed": True},
    )
    await job_svc.save_checkpoint(
        scan_id=scan_id,
        stage=CheckpointStage.DETAILS.value,
        cursor_position="env-1",
        records_processed=1,
        checkpoint_data={
            "completed_envelope_ids": ["env-1"],
            "recipients_count": 1,
            "documents_count": 1,
            "completed": False,
        },
    )
    await job_svc.update_job_status(scan_id, JobStatus.CRASHED, error_message="Simulated crash")

    with respx.mock(assert_all_called=True) as mock:
        mock.post("https://account-d.docusign.com/oauth/token").mock(
            return_value=httpx.Response(200, json={"access_token": "tok-res", "expires_in": 3600})
        )
        mock.get("https://account-d.docusign.com/oauth/userinfo").mock(
            return_value=httpx.Response(
                200,
                json={
                    "accounts": [
                        {
                            "account_id": "acct-1",
                            "base_uri": "https://demo.docusign.net",
                            "is_default": True,
                        }
                    ]
                },
            )
        )
        api_base = "https://demo.docusign.net/restapi/v2.1/accounts/acct-1"
        # Notice: /envelopes and /envelopes/env-1/* are NOT mocked -> assert_all_called verifies ONLY env-2 and templates are fetched!
        env2_rec = mock.get(f"{api_base}/envelopes/env-2/recipients").mock(
            return_value=httpx.Response(200, json={"signers": [{"recipientId": "2"}]})
        )
        env2_doc = mock.get(f"{api_base}/envelopes/env-2/documents").mock(
            return_value=httpx.Response(200, json={"envelopeDocuments": [{"documentId": "2"}]})
        )
        mock.get(f"{api_base}/templates").mock(
            return_value=httpx.Response(200, json={"envelopeTemplates": []})
        )

        async with httpx.AsyncClient() as http_client:
            auth = DocuSignAuthClient(settings=test_settings, http_client=http_client)
            api = DocuSignAPIClient(settings=test_settings, http_client=http_client, auth_client=auth)
            extractor = ExtractionService(
                settings=test_settings,
                job_service=job_svc,
                auth_client=auth,
                api_client=api,
            )
            await extractor.resume_scan(scan_id)
            await extractor.wait_for_task(scan_id)

        assert env2_rec.call_count == 1
        assert env2_doc.call_count == 1

    resumed_job = await job_svc.get_job(scan_id)
    assert resumed_job is not None
    assert resumed_job.status == JobStatus.COMPLETED.value
    assert resumed_job.entity_record_counts["recipients"] == 2
    assert resumed_job.entity_record_counts["documents"] == 2
