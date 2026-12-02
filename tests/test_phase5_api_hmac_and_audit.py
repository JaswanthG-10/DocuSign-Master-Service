"""Phase 5 tests: FastAPI endpoints, HMAC dual-key auth, replay protection, and audit logs."""

from __future__ import annotations

import json
import time
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest
import respx
from fastapi.testclient import TestClient
from sqlalchemy.ext.asyncio import AsyncSession

from app.clients.minio_client import MinIOClient
from app.config import Settings
from app.main import create_app
from app.models.job import JobStatus
from app.security.hmac_auth import sign_hmac_headers
from app.services.job_service import JobService


@pytest.fixture
def api_app_client(test_settings: Settings, db_session: AsyncSession):
    """Build FastAPI TestClient wired to test_settings and mocked MinIO."""
    app = create_app(settings_override=test_settings)
    with TestClient(app) as client:
        mock_sdk = MagicMock()
        mock_sdk.bucket_exists.return_value = True
        app.state.minio_client = MinIOClient(settings=test_settings, client=mock_sdk)
        app.state.normalization_service._minio_client = app.state.minio_client
        yield client, app


def _signed_headers(
    settings: Settings,
    method: str,
    path: str,
    body: bytes = b"",
    role: str = "coordinator",
    timestamp: str | None = None,
    nonce: str | None = None,
) -> dict[str, str]:
    secret = (
        settings.HMAC_SECRET_KEY_CORE
        if role == "coordinator"
        else settings.HMAC_SECRET_KEY_ENGINEER
    )
    client_id = "coord-1" if role == "coordinator" else "eng-1"
    return sign_hmac_headers(
        secret=secret,
        client_id=client_id,
        method=method,
        path=path,
        body=body,
        timestamp=timestamp,
        nonce=nonce,
    )


def test_public_health_and_stats_no_auth(
    api_app_client, test_settings: Settings
) -> None:
    """GET /api/health and /api/stats work without HMAC headers; 503 if MinIO is down."""
    client, app = api_app_client
    resp = client.get("/api/health")
    assert resp.status_code == 200
    assert resp.json()["status"] == "healthy"
    assert resp.json()["checks"] == {"database": "ok", "minio": "ok"}

    stats_resp = client.get("/api/stats")
    assert stats_resp.status_code == 200
    assert "jobs" in stats_resp.json()
    assert "dlq_failed_calls" in stats_resp.json()

    app.state.minio_client.check_health = AsyncMock(return_value=False)
    unhealthy_resp = client.get("/api/health")
    assert unhealthy_resp.status_code == 503
    assert unhealthy_resp.json()["status"] == "unhealthy"


def test_hmac_auth_enforcement_and_audit_outcomes(
    api_app_client, test_settings: Settings
) -> None:
    """Verify missing header, expired timestamp, bad signature, replay, and engineer GET-only."""
    client, app = api_app_client
    path = "/api/scan/statistics"

    # 1. Missing headers -> 401
    r_missing = client.get(path)
    assert r_missing.status_code == 401

    # 2. Expired timestamp -> 401
    expired_ts = str(int(time.time()) - 9999)
    r_expired = client.get(
        path,
        headers=_signed_headers(test_settings, "GET", path, timestamp=expired_ts),
    )
    assert r_expired.status_code == 401

    # 3. Bad signature -> 401
    bad_headers = _signed_headers(test_settings, "GET", path)
    bad_headers["X-DS-Signature"] = "0" * 64
    r_bad = client.get(path, headers=bad_headers)
    assert r_bad.status_code == 401

    # 4. Valid signature + replayed nonce -> 200 then 401
    replay_headers = _signed_headers(test_settings, "GET", path, nonce="fixed-nonce-1")
    r_ok = client.get(path, headers=replay_headers)
    assert r_ok.status_code == 200
    r_replay = client.get(path, headers=replay_headers)
    assert r_replay.status_code == 401

    # 5. Engineer key allowed on GET
    eng_get = client.get(
        "/api/normalization/supported-objects",
        headers=_signed_headers(
            test_settings, "GET", "/api/normalization/supported-objects", role="engineer"
        ),
    )
    assert eng_get.status_code == 200
    assert len(eng_get.json()["objects"]) == 4

    # 6. Engineer key rejected on POST with 403
    body = json.dumps({"days_old": 30}).encode("utf-8")
    eng_post = client.post(
        "/api/maintenance/cleanup",
        content=body,
        headers={
            **_signed_headers(
                test_settings, "POST", "/api/maintenance/cleanup", body=body, role="engineer"
            ),
            "Content-Type": "application/json",
        },
    )
    assert eng_post.status_code == 403

    # 7. Flush pending fire-and-forget audit tasks, then query audit logs and stats
    client.portal.call(app.state.audit_service.flush)
    logs_resp = client.get(
        "/api/audit/logs",
        headers=_signed_headers(test_settings, "GET", "/api/audit/logs"),
    )
    assert logs_resp.status_code == 200
    outcomes = {item["outcome"] for item in logs_resp.json()["items"]}
    assert {"missing_header", "expired", "invalid_signature", "replay", "unauthorized", "success"}.issubset(
        outcomes
    )

    audit_stats = client.get(
        "/api/audit/stats",
        headers=_signed_headers(test_settings, "GET", "/api/audit/stats"),
    )
    assert audit_stats.status_code == 200
    assert audit_stats.json()["total"] >= 6


def test_end_to_end_scan_normalization_maintenance_and_credentials_routes(
    api_app_client, test_settings: Settings
) -> None:
    """Verify /api/validate-credentials, /api/scan/*, /api/normalization/*, and /api/maintenance/*."""
    client, app = api_app_client

    with respx.mock() as mock:
        mock.post("https://account-d.docusign.com/oauth/token").mock(
            return_value=httpx.Response(200, json={"access_token": "tok-api", "expires_in": 3600})
        )
        mock.get("https://account-d.docusign.com/oauth/userinfo").mock(
            return_value=httpx.Response(
                200,
                json={
                    "accounts": [
                        {
                            "account_id": "acct-99",
                            "account_name": "Sandbox",
                            "base_uri": "https://demo.docusign.net",
                            "is_default": True,
                        }
                    ]
                },
            )
        )
        api_base = "https://demo.docusign.net/restapi/v2.1/accounts/acct-99"
        mock.get(f"{api_base}/envelopes").mock(
            return_value=httpx.Response(
                200,
                json={
                    "resultSetSize": "1",
                    "totalSetSize": "1",
                    "startPosition": "0",
                    "endPosition": "0",
                    "envelopes": [{"envelopeId": "env-api-1", "emailSubject": "Test"}],
                },
            )
        )
        mock.get(f"{api_base}/envelopes/env-api-1/recipients").mock(
            return_value=httpx.Response(200, json={"signers": [{"email": "a@b.com"}]})
        )
        mock.get(f"{api_base}/envelopes/env-api-1/documents").mock(
            return_value=httpx.Response(200, json={"envelopeDocuments": [{"documentId": "1"}]})
        )
        mock.get(f"{api_base}/templates").mock(
            return_value=httpx.Response(200, json={"envelopeTemplates": []})
        )

        # Validate credentials
        cred_body = json.dumps({}).encode("utf-8")
        r_cred = client.post(
            "/api/validate-credentials",
            content=cred_body,
            headers={
                **_signed_headers(
                    test_settings, "POST", "/api/validate-credentials", body=cred_body
                ),
                "Content-Type": "application/json",
            },
        )
        assert r_cred.status_code == 200
        assert r_cred.json()["valid"] is True
        assert r_cred.json()["account_id"] == "acct-99"

        # Start scan -> 202
        start_body = json.dumps(
            {
                "organization_id": "org-api",
                "date_range_from": "2026-01-01T00:00:00Z",
                "auto_normalize": True,
                "upload_to_minio": True,
            }
        ).encode("utf-8")
        r_start = client.post(
            "/api/scan/start",
            content=start_body,
            headers={
                **_signed_headers(test_settings, "POST", "/api/scan/start", body=start_body),
                "Content-Type": "application/json",
            },
        )
        assert r_start.status_code == 202
        scan_id = r_start.json()["scan_id"]

        # Poll briefly until background scan completes
        for _ in range(30):
            status_path = f"/api/scan/{scan_id}/status"
            r_status = client.get(
                status_path,
                headers=_signed_headers(test_settings, "GET", status_path),
            )
            assert r_status.status_code == 200
            if r_status.json()["status"] == JobStatus.COMPLETED.value:
                break
            time.sleep(0.05)

        assert r_status.json()["status"] == JobStatus.COMPLETED.value
        assert r_status.json()["entity_record_counts"]["envelopes"] == 1

    # List normalized tables
    tables_path = f"/api/normalization/{scan_id}/tables"
    r_tables = client.get(
        tables_path,
        headers=_signed_headers(test_settings, "GET", tables_path),
    )
    assert r_tables.status_code == 200
    assert len(r_tables.json()) == 4

    # List scans with org filter
    r_list = client.get(
        "/api/scan/list?organization_id=org-api",
        headers=_signed_headers(test_settings, "GET", "/api/scan/list"),
    )
    assert r_list.status_code == 200
    assert r_list.json()["pagination"]["total"] == 1

    # Maintenance endpoints
    r_crashed = client.post(
        "/api/maintenance/detect-crashed",
        headers=_signed_headers(test_settings, "POST", "/api/maintenance/detect-crashed"),
    )
    assert r_crashed.status_code == 200
    assert r_crashed.json()["crashed_count"] == 0

    r_cleanup = client.post(
        "/api/maintenance/cleanup?days_old=30",
        headers=_signed_headers(test_settings, "POST", "/api/maintenance/cleanup"),
    )
    assert r_cleanup.status_code == 200

    # Delete completed scan
    del_path = f"/api/scan/{scan_id}/remove"
    r_del = client.delete(
        del_path,
        headers=_signed_headers(test_settings, "DELETE", del_path),
    )
    assert r_del.status_code == 200
    assert r_del.json()["deleted"] is True


def test_remove_active_scan_is_blocked_with_409(
    api_app_client, test_settings: Settings
) -> None:
    """DELETE /api/scan/{id}/remove returns 409 Conflict while scan is active."""
    client, _ = api_app_client
    import asyncio

    job_svc = JobService(settings=test_settings)

    # Use existing event loop via TestClient's portal or create job via async helper
    async def _seed() -> None:
        await job_svc.create_job(
            scan_id="active-scan-1",
            organization_id="org-1",
            date_range_from=datetime(2026, 1, 1, tzinfo=timezone.utc),
        )
        await job_svc.update_job_status("active-scan-1", JobStatus.FETCHING_ENVELOPES)

    # TestClient runs its own event loop on a portal thread; run via client.portal
    client.portal.call(_seed)

    del_path = "/api/scan/active-scan-1/remove"
    r_del = client.delete(
        del_path,
        headers=_signed_headers(test_settings, "DELETE", del_path),
    )
    assert r_del.status_code == 409
