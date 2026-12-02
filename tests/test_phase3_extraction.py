"""Phase 3 tests: job lifecycle, state machine, crash detection, extraction, checkpoints, and resume."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest
import respx
from sqlalchemy.ext.asyncio import AsyncSession

from app.clients.docusign_api import DocuSignAPIClient
from app.clients.docusign_auth import DocuSignAuthClient
from app.config import Settings
from app.models.job import CheckpointStage, InvalidStateTransitionError, Job, JobStatus
from app.schemas.credentials import DocuSignCredentials
from app.schemas.scan import ScanStartRequest
from app.services.extraction_service import ExtractionService, ScanConflictError
from app.services.job_service import JobService


def _mock_auth(mock: respx.MockRouter) -> None:
    mock.post("https://account-d.docusign.com/oauth/token").mock(
        return_value=httpx.Response(200, json={"access_token": "tok-phase3", "expires_in": 3600})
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


@pytest.mark.asyncio
async def test_credentials_never_appear_in_stored_job_row(
    test_settings: Settings, db_session: AsyncSession
) -> None:
    """Plaintext credentials must never appear in request_config or any stored Job column."""
    job_svc = JobService(settings=test_settings)
    creds = DocuSignCredentials(
        integration_key="ik-1",
        user_id="uid-1",
        private_key="SUPER-SECRET-PRIVATE-KEY-CONTENT",
        access_token="PLAIN-ACCESS-TOKEN-VALUE",
    )
    job = await job_svc.create_job(
        scan_id="scan-sec-1",
        organization_id="org-1",
        date_range_from=datetime(2026, 1, 1, tzinfo=UTC),
        request_config={
            "organization_id": "org-1",
            "credentials": creds.model_dump(),
            "nested": {"private_key": "NESTED-SECRET", "safe_option": True},
        },
        credentials=creds,
        session=db_session,
    )

    assert "credentials" not in (job.request_config or {})
    assert "private_key" not in (job.request_config or {}).get("nested", {})
    assert job.request_config.get("nested", {}).get("safe_option") is True
    assert "SUPER-SECRET-PRIVATE-KEY-CONTENT" not in json.dumps(job.request_config)
    assert "PLAIN-ACCESS-TOKEN-VALUE" not in json.dumps(job.request_config)

    assert job.encrypted_credentials is not None
    assert "SUPER-SECRET-PRIVATE-KEY-CONTENT" not in job.encrypted_credentials
    assert "PLAIN-ACCESS-TOKEN-VALUE" not in job.encrypted_credentials

    decrypted = job_svc.decrypt_credentials(job.encrypted_credentials)
    assert decrypted is not None
    assert decrypted.private_key == "SUPER-SECRET-PRIVATE-KEY-CONTENT"


@pytest.mark.asyncio
async def test_invalid_state_transitions_rejected(
    test_settings: Settings, db_session: AsyncSession
) -> None:
    """State machine rejects invalid transitions such as COMPLETED -> FETCHING_ENVELOPES."""
    job_svc = JobService(settings=test_settings)
    await job_svc.create_job(
        scan_id="scan-sm-1",
        organization_id="org-1",
        date_range_from=datetime(2026, 1, 1, tzinfo=UTC),
        session=db_session,
    )

    # PENDING -> COMPLETED directly is invalid
    with pytest.raises(InvalidStateTransitionError):
        await job_svc.complete_job("scan-sm-1", session=db_session)

    # Walk valid pipeline to COMPLETED
    await job_svc.update_job_status("scan-sm-1", JobStatus.FETCHING_ENVELOPES, session=db_session)
    await job_svc.update_job_status("scan-sm-1", JobStatus.FETCHING_DETAILS, session=db_session)
    await job_svc.complete_job("scan-sm-1", stats={"envelopes": 1}, session=db_session)

    # COMPLETED -> FETCHING_ENVELOPES must be rejected
    with pytest.raises(InvalidStateTransitionError):
        await job_svc.update_job_status("scan-sm-1", JobStatus.FETCHING_ENVELOPES, session=db_session)

    # COMPLETED -> CANCELLED must be rejected
    with pytest.raises(InvalidStateTransitionError):
        await job_svc.cancel_job("scan-sm-1", session=db_session)


@pytest.mark.asyncio
async def test_stale_heartbeat_flagged_crashed_and_fresh_not_flagged(
    test_settings: Settings, db_session: AsyncSession
) -> None:
    """detect_crashed_jobs flags stale in-progress jobs CRASHED and leaves fresh ones alone."""
    job_svc = JobService(settings=test_settings)

    await job_svc.create_job(
        scan_id="scan-stale",
        organization_id="org-1",
        date_range_from=datetime(2026, 1, 1, tzinfo=UTC),
        session=db_session,
    )
    await job_svc.update_job_status("scan-stale", JobStatus.FETCHING_ENVELOPES, session=db_session)
    await job_svc.update_job_status("scan-stale", JobStatus.FETCHING_DETAILS, session=db_session)
    stale_row = await db_session.get(Job, "scan-stale")
    assert stale_row is not None
    stale_row.last_heartbeat = datetime.now(UTC) - timedelta(minutes=30)

    await job_svc.create_job(
        scan_id="scan-fresh",
        organization_id="org-1",
        date_range_from=datetime(2026, 1, 1, tzinfo=UTC),
        session=db_session,
    )
    await job_svc.update_job_status("scan-fresh", JobStatus.FETCHING_ENVELOPES, session=db_session)
    await db_session.commit()

    crashed_ids = await job_svc.detect_crashed_jobs(timeout_minutes=10, session=db_session)
    assert crashed_ids == ["scan-stale"]

    stale_after = await job_svc.get_job("scan-stale", session=db_session)
    fresh_after = await job_svc.get_job("scan-fresh", session=db_session)
    assert stale_after is not None and stale_after.status == JobStatus.CRASHED.value
    assert fresh_after is not None and fresh_after.status == JobStatus.FETCHING_ENVELOPES.value


@pytest.mark.asyncio
async def test_happy_path_3_envelope_pages_and_per_page_checkpoints(
    test_settings: Settings, db_session: AsyncSession
) -> None:
    """Happy-path across 3 envelope pages saves atomic files, checkpoints per page, and completes."""
    with respx.mock(assert_all_called=True) as mock:
        _mock_auth(mock)
        api_base = "https://demo.docusign.net/restapi/v2.1/accounts/acct-1"

        mock.get(f"{api_base}/envelopes").mock(
            side_effect=[
                httpx.Response(
                    200,
                    json={
                        "resultSetSize": "2",
                        "totalSetSize": "5",
                        "startPosition": "0",
                        "endPosition": "1",
                        "nextUri": "/envelopes?start_position=2&count=2",
                        "envelopes": [{"envelopeId": "env-1"}, {"envelopeId": "env-2"}],
                    },
                ),
                httpx.Response(
                    200,
                    json={
                        "resultSetSize": "2",
                        "totalSetSize": "5",
                        "startPosition": "2",
                        "endPosition": "3",
                        "nextUri": "/envelopes?start_position=4&count=2",
                        "envelopes": [{"envelopeId": "env-3"}, {"envelopeId": "env-4"}],
                    },
                ),
                httpx.Response(
                    200,
                    json={
                        "resultSetSize": "1",
                        "totalSetSize": "5",
                        "startPosition": "4",
                        "endPosition": "4",
                        "envelopes": [{"envelopeId": "env-5"}],
                    },
                ),
            ]
        )
        for i in range(1, 6):
            eid = f"env-{i}"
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

            recorded_checkpoints: list[tuple[str, str | None, int]] = []
            orig_save = job_svc.save_checkpoint

            async def _spy_save_checkpoint(
                scan_id: str,
                stage: str,
                cursor_position: str | None = None,
                records_processed: int = 0,
                checkpoint_data: dict[str, Any] | None = None,
                session: AsyncSession | None = None,
            ):
                recorded_checkpoints.append((stage, cursor_position, records_processed))
                return await orig_save(
                    scan_id=scan_id,
                    stage=stage,
                    cursor_position=cursor_position,
                    records_processed=records_processed,
                    checkpoint_data=checkpoint_data,
                    session=session,
                )

            job_svc.save_checkpoint = _spy_save_checkpoint  # type: ignore[method-assign]

            extractor = ExtractionService(
                settings=test_settings,
                job_service=job_svc,
                auth_client=auth,
                api_client=api,
                detail_checkpoint_batch_size=2,
            )

            job = await extractor.start_scan(
                ScanStartRequest(
                    organization_id="org-42",
                    date_range_from=datetime(2026, 1, 1, tzinfo=UTC),
                    auto_normalize=False,
                )
            )
            assert job.status == JobStatus.PENDING.value
            await extractor.wait_for_task(job.id)

        finished = await job_svc.get_job(job.id)
        assert finished is not None
        assert finished.status == JobStatus.COMPLETED.value
        assert finished.entity_record_counts == {
            "envelopes": 5,
            "recipients": 5,
            "documents": 5,
            "templates": 1,
        }

        # Checkpoint saved after EACH of the 3 envelope pages
        env_checkpoints = [c for c in recorded_checkpoints if c[0] == CheckpointStage.ENVELOPES.value]
        assert env_checkpoints == [
            ("envelopes", "2", 2),
            ("envelopes", "4", 4),
            ("envelopes", None, 5),
        ]

        # Exact disk layout
        scan_dir = Path(test_settings.DATA_DIR) / job.id
        assert (scan_dir / "envelopes" / "page_0001.json").is_file()
        assert (scan_dir / "envelopes" / "page_0002.json").is_file()
        assert (scan_dir / "envelopes" / "page_0003.json").is_file()
        assert (scan_dir / "details" / "env-3.json").is_file()
        assert (scan_dir / "templates" / "page_0001.json").is_file()
        detail_data = json.loads((scan_dir / "details" / "env-3.json").read_text(encoding="utf-8"))
        assert "recipients" in detail_data and "documents" in detail_data


@pytest.mark.asyncio
async def test_crash_mid_details_then_resume_skips_completed_envelopes(
    test_settings: Settings, db_session: AsyncSession
) -> None:
    """Crash mid-details then resume skips completed envelopes and does not refetch them."""
    job_svc = JobService(settings=test_settings)
    scan_id = "scan-resume-1"
    await job_svc.create_job(
        scan_id=scan_id,
        organization_id="org-res",
        date_range_from=datetime(2026, 1, 1, tzinfo=UTC),
        request_config={"include_templates": True, "auto_normalize": False},
    )

    env_dir = Path(test_settings.DATA_DIR) / scan_id / "envelopes"
    env_dir.mkdir(parents=True, exist_ok=True)
    (env_dir / "page_0001.json").write_text(
        json.dumps([{"envelopeId": "env-1"}, {"envelopeId": "env-2"}, {"envelopeId": "env-3"}]),
        encoding="utf-8",
    )
    await job_svc.save_checkpoint(
        scan_id=scan_id,
        stage=CheckpointStage.ENVELOPES.value,
        cursor_position=None,
        records_processed=3,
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
    await job_svc.update_job_status(scan_id, JobStatus.FETCHING_ENVELOPES)
    await job_svc.update_job_status(scan_id, JobStatus.FETCHING_DETAILS)
    await job_svc.update_job_status(scan_id, JobStatus.CRASHED, error_message="Simulated crash")

    with respx.mock(assert_all_called=True) as mock:
        _mock_auth(mock)
        api_base = "https://demo.docusign.net/restapi/v2.1/accounts/acct-1"

        # Notice: /envelopes and /envelopes/env-1/* are NOT mocked; any call to them would fail respx
        env2_rec = mock.get(f"{api_base}/envelopes/env-2/recipients").mock(
            return_value=httpx.Response(200, json={"signers": [{"recipientId": "2"}]})
        )
        env2_doc = mock.get(f"{api_base}/envelopes/env-2/documents").mock(
            return_value=httpx.Response(200, json={"envelopeDocuments": [{"documentId": "2"}]})
        )
        env3_rec = mock.get(f"{api_base}/envelopes/env-3/recipients").mock(
            return_value=httpx.Response(200, json={"signers": [{"recipientId": "3"}]})
        )
        env3_doc = mock.get(f"{api_base}/envelopes/env-3/documents").mock(
            return_value=httpx.Response(200, json={"envelopeDocuments": [{"documentId": "3"}]})
        )
        tpl_route = mock.get(f"{api_base}/templates").mock(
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
        assert env3_rec.call_count == 1
        assert env3_doc.call_count == 1
        assert tpl_route.call_count == 1

    resumed_job = await job_svc.get_job(scan_id)
    assert resumed_job is not None
    assert resumed_job.status == JobStatus.COMPLETED.value
    assert resumed_job.entity_record_counts == {
        "envelopes": 3,
        "recipients": 3,
        "documents": 3,
        "templates": 0,
    }

    # Resuming a COMPLETED job must be rejected
    with pytest.raises(ScanConflictError):
        await extractor.resume_scan(scan_id)


@pytest.mark.asyncio
async def test_cancel_mid_run_stops_cleanly(
    test_settings: Settings, db_session: AsyncSession
) -> None:
    """Cancelling mid-run stops cleanly before fetching subsequent pages and ends CANCELLED."""
    with respx.mock() as mock:
        _mock_auth(mock)
        api_base = "https://demo.docusign.net/restapi/v2.1/accounts/acct-1"

        job_svc = JobService(settings=test_settings)
        extractor: ExtractionService

        page_calls = {"count": 0}

        async def _env_page_handler(_req: httpx.Request) -> httpx.Response:
            page_calls["count"] += 1
            if page_calls["count"] == 1:
                # Trigger cancellation right as page 1 arrives
                await extractor.cancel_scan(started_job.id)
                return httpx.Response(
                    200,
                    json={
                        "resultSetSize": "1",
                        "totalSetSize": "3",
                        "startPosition": "0",
                        "endPosition": "0",
                        "nextUri": "/envelopes?start_position=1&count=1",
                        "envelopes": [{"envelopeId": "env-1"}],
                    },
                )
            return httpx.Response(200, json={"envelopes": []})

        mock.get(f"{api_base}/envelopes").mock(side_effect=_env_page_handler)

        async with httpx.AsyncClient() as http_client:
            auth = DocuSignAuthClient(settings=test_settings, http_client=http_client)
            api = DocuSignAPIClient(settings=test_settings, http_client=http_client, auth_client=auth)
            extractor = ExtractionService(
                settings=test_settings,
                job_service=job_svc,
                auth_client=auth,
                api_client=api,
            )
            started_job = await extractor.start_scan(
                ScanStartRequest(
                    organization_id="org-cancel",
                    date_range_from=datetime(2026, 1, 1, tzinfo=UTC),
                    auto_normalize=False,
                )
            )
            await extractor.wait_for_task(started_job.id)

        assert page_calls["count"] == 1
        final_job = await job_svc.get_job(started_job.id)
        assert final_job is not None
        assert final_job.status == JobStatus.CANCELLED.value


@pytest.mark.asyncio
async def test_startup_recovery_and_cleanup_old_jobs(
    test_settings: Settings, db_session: AsyncSession
) -> None:
    """Startup marks in-progress jobs CRASHED; cleanup deletes old terminal jobs and files."""
    job_svc = JobService(settings=test_settings)
    await job_svc.create_job(
        scan_id="scan-abandoned",
        organization_id="org-1",
        date_range_from=datetime(2026, 1, 1, tzinfo=UTC),
        session=db_session,
    )
    await job_svc.update_job_status("scan-abandoned", JobStatus.FETCHING_ENVELOPES, session=db_session)

    recovered = await job_svc.mark_abandoned_jobs_on_startup(session=db_session)
    assert recovered == ["scan-abandoned"]

    scan_dir = Path(test_settings.DATA_DIR) / "scan-abandoned"
    scan_dir.mkdir(parents=True, exist_ok=True)
    (scan_dir / "envelopes").mkdir(parents=True, exist_ok=True)
    (scan_dir / "envelopes" / "page_0001.json").write_text("[]", encoding="utf-8")

    old_job = await db_session.get(Job, "scan-abandoned")
    assert old_job is not None
    old_job.created_at = datetime.now(UTC) - timedelta(days=45)
    await db_session.commit()

    deleted_count = await job_svc.cleanup_old_jobs(days_old=30, session=db_session)
    assert deleted_count == 1
    assert not scan_dir.exists()
    assert await job_svc.get_job("scan-abandoned", session=db_session) is None


@pytest.mark.asyncio
async def test_permanent_503_on_details_fails_job_and_writes_dlq(
    test_settings: Settings, db_session: AsyncSession, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Persistent 503 during details fetch ends job in FAILED with error and creates scrubbed DLQ row."""
    from unittest.mock import AsyncMock

    from sqlalchemy import select

    from app.models.dlq import FailedExternalCall

    monkeypatch.setattr("app.resilience.retry.asyncio.sleep", AsyncMock())

    with respx.mock() as mock:
        _mock_auth(mock)
        api_base = "https://demo.docusign.net/restapi/v2.1/accounts/acct-1"
        mock.get(f"{api_base}/envelopes").mock(
            return_value=httpx.Response(
                200,
                json={
                    "resultSetSize": "1",
                    "totalSetSize": "1",
                    "startPosition": "0",
                    "endPosition": "0",
                    "envelopes": [{"envelopeId": "env-fail-1"}],
                },
            )
        )
        mock.get(f"{api_base}/envelopes/env-fail-1/recipients").mock(
            return_value=httpx.Response(503, text="Upstream DocuSign unavailable")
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
                    organization_id="org-dlq",
                    date_range_from=datetime(2026, 1, 1, tzinfo=UTC),
                    auto_normalize=False,
                )
            )
            await extractor.wait_for_task(job.id)

        failed_job = await job_svc.get_job(job.id)
        assert failed_job is not None
        assert failed_job.status == JobStatus.FAILED.value
        assert failed_job.error_message
        assert "503" in failed_job.error_message

        dlq_rows = (
            await db_session.execute(
                select(FailedExternalCall).where(FailedExternalCall.scan_id == job.id)
            )
        ).scalars().all()
        assert len(dlq_rows) == 1
        assert dlq_rows[0].target_service == "docusign"
        assert dlq_rows[0].operation == "get_envelope_recipients"
        assert dlq_rows[0].attempts == test_settings.EXTERNAL_CALL_MAX_RETRIES + 1
        assert "tok-phase3" not in json.dumps(dlq_rows[0].payload or {})


def test_atomic_write_leaves_previous_file_intact_and_no_tmp_leftovers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Failure during os.replace leaves previous file intact and cleans up temp files."""
    from app.services.extraction_service import _write_json_atomic_sync

    target = tmp_path / "envelopes" / "page_0001.json"
    _write_json_atomic_sync(target, [{"envelopeId": "original"}])
    original_bytes = target.read_bytes()

    def _failing_replace(_src: Any, _dst: Any) -> None:
        raise OSError("Simulated disk rename failure")

    monkeypatch.setattr("app.services.extraction_service.os.replace", _failing_replace)

    with pytest.raises(OSError, match="Simulated disk rename failure"):
        _write_json_atomic_sync(target, [{"envelopeId": "corrupted-new"}])

    assert target.read_bytes() == original_bytes
    leftover_files = [p.name for p in target.parent.iterdir()]
    assert leftover_files == ["page_0001.json"]


@pytest.mark.asyncio
async def test_remove_scan_blocked_when_active_and_succeeds_for_terminal_states(
    test_settings: Settings, db_session: AsyncSession
) -> None:
    """remove_scan rejects active jobs and deletes row + local files for COMPLETED/FAILED/CANCELLED."""
    job_svc = JobService(settings=test_settings)
    extractor = ExtractionService(settings=test_settings, job_service=job_svc)

    # Active job -> rejected
    await job_svc.create_job(
        scan_id="scan-rm-active",
        organization_id="org-1",
        date_range_from=datetime(2026, 1, 1, tzinfo=UTC),
        session=db_session,
    )
    await job_svc.update_job_status("scan-rm-active", JobStatus.FETCHING_ENVELOPES, session=db_session)
    with pytest.raises(ScanConflictError):
        await extractor.remove_scan("scan-rm-active")

    # Terminal states: COMPLETED, FAILED, CANCELLED -> succeed and delete local files + row
    for idx, terminal in enumerate((JobStatus.COMPLETED, JobStatus.FAILED, JobStatus.CANCELLED)):
        sid = f"scan-rm-{idx}"
        await job_svc.create_job(
            scan_id=sid,
            organization_id="org-1",
            date_range_from=datetime(2026, 1, 1, tzinfo=UTC),
            session=db_session,
        )
        await job_svc.update_job_status(sid, JobStatus.FETCHING_ENVELOPES, session=db_session)
        if terminal == JobStatus.COMPLETED:
            await job_svc.update_job_status(sid, JobStatus.FETCHING_DETAILS, session=db_session)
            await job_svc.complete_job(sid, session=db_session)
        elif terminal == JobStatus.FAILED:
            await job_svc.fail_job(sid, "err", session=db_session)
        else:
            await job_svc.cancel_job(sid, session=db_session)

        scan_dir = Path(test_settings.DATA_DIR) / sid / "envelopes"
        scan_dir.mkdir(parents=True, exist_ok=True)
        (scan_dir / "page_0001.json").write_text("[]", encoding="utf-8")

        await extractor.remove_scan(sid)
        assert await job_svc.get_job(sid, session=db_session) is None
        assert not (Path(test_settings.DATA_DIR) / sid).exists()


@pytest.mark.asyncio
async def test_background_heartbeat_keeps_429_sleeping_job_alive_and_dead_worker_crashes(
    test_settings: Settings, db_session: AsyncSession
) -> None:
    """Background heartbeat runs independently during a 429 wait, stops on finish, and dead workers crash."""
    import asyncio

    fast_hb_settings = test_settings.model_copy(
        update={"HEARTBEAT_INTERVAL_SECONDS": 0.05, "CRASH_TIMEOUT_MINUTES": 1}
    )

    with respx.mock() as mock:
        _mock_auth(mock)
        api_base = "https://demo.docusign.net/restapi/v2.1/accounts/acct-1"
        observed_heartbeats: list[datetime] = []

        # First call returns 429 with Retry-After=0.25s; second returns 1 envelope
        mock.get(f"{api_base}/envelopes").mock(
            side_effect=[
                httpx.Response(429, headers={"Retry-After": "0.25"}),
                httpx.Response(
                    200,
                    json={
                        "resultSetSize": "0",
                        "totalSetSize": "0",
                        "startPosition": "0",
                        "endPosition": "0",
                        "envelopes": [],
                    },
                ),
            ]
        )
        mock.get(f"{api_base}/templates").mock(
            return_value=httpx.Response(200, json={"envelopeTemplates": []})
        )

        async with httpx.AsyncClient() as http_client:
            auth = DocuSignAuthClient(settings=fast_hb_settings, http_client=http_client)
            api = DocuSignAPIClient(
                settings=fast_hb_settings, http_client=http_client, auth_client=auth
            )
            job_svc = JobService(settings=fast_hb_settings)
            orig_hb = job_svc.update_heartbeat

            async def _spy_hb(scan_id: str, session: AsyncSession | None = None) -> None:
                await orig_hb(scan_id, session=session)
                j = await job_svc.get_job(scan_id)
                if j and j.last_heartbeat:
                    observed_heartbeats.append(j.last_heartbeat)

            job_svc.update_heartbeat = _spy_hb  # type: ignore[method-assign]

            extractor = ExtractionService(
                settings=fast_hb_settings,
                job_service=job_svc,
                auth_client=auth,
                api_client=api,
            )
            job = await extractor.start_scan(
                ScanStartRequest(
                    organization_id="org-hb",
                    date_range_from=datetime(2026, 1, 1, tzinfo=UTC),
                    auto_normalize=False,
                )
            )
            await asyncio.sleep(0.18)
            # While blocked in 429 sleep, job must NOT be flagged crashed and heartbeats fired
            crashed_during_429 = await job_svc.detect_crashed_jobs(timeout_minutes=1)
            assert job.id not in crashed_during_429

            await extractor.wait_for_task(job.id)
            assert len(observed_heartbeats) >= 2

            # Once finished, heartbeat task stopped and update_heartbeat does not touch finished job
            finished = await job_svc.get_job(job.id)
            assert finished is not None and finished.status == JobStatus.COMPLETED.value
            final_hb = finished.last_heartbeat
            await asyncio.sleep(0.08)
            await orig_hb(job.id)
            rechecked = await job_svc.get_job(job.id)
            assert rechecked is not None and rechecked.last_heartbeat == final_hb

    # Dead worker simulation: in-progress job whose worker died has stale heartbeat -> CRASHED
    dead_svc = JobService(settings=fast_hb_settings)
    await dead_svc.create_job(
        scan_id="scan-dead-worker",
        organization_id="org-hb",
        date_range_from=datetime(2026, 1, 1, tzinfo=UTC),
        session=db_session,
    )
    await dead_svc.update_job_status(
        "scan-dead-worker", JobStatus.FETCHING_ENVELOPES, session=db_session
    )
    row = await db_session.get(Job, "scan-dead-worker")
    assert row is not None
    row.last_heartbeat = datetime.now(UTC) - timedelta(minutes=5)
    await db_session.commit()
    assert await dead_svc.detect_crashed_jobs(timeout_minutes=1, session=db_session) == [
        "scan-dead-worker"
    ]


@pytest.mark.asyncio
async def test_auth_failure_sets_started_at_completed_at_and_duration(
    test_settings: Settings, db_session: AsyncSession
) -> None:
    """A job failing at the auth step must still have started_at and duration_seconds populated."""
    from app.utils.time_utils import calculate_duration

    with respx.mock() as mock:
        mock.post("https://account-d.docusign.com/oauth/token").mock(
            side_effect=httpx.ConnectError("DocuSign OAuth unreachable")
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
                    organization_id="org-auth-fail",
                    date_range_from=datetime(2026, 1, 1, tzinfo=UTC),
                    auto_normalize=False,
                )
            )
            await extractor.wait_for_task(job.id)

        failed = await job_svc.get_job(job.id)
        assert failed is not None
        assert failed.status == JobStatus.FAILED.value
        assert failed.error_message and "unreachable" in failed.error_message
        assert failed.started_at is not None
        assert failed.completed_at is not None
        duration = calculate_duration(failed.started_at, failed.completed_at)
        assert duration is not None
        assert duration >= 0.0
