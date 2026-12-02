"""Phase 5 tests: FastAPI endpoints, HMAC dual-key auth, audit trail, and secret-leak checks."""

from __future__ import annotations

import json
import logging
import time
from datetime import UTC, datetime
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
from app.security.hmac_auth import (
    HEADER_CLIENT_ID,
    HEADER_NONCE,
    HEADER_SIGNATURE,
    HEADER_TIMESTAMP,
    sign_hmac_headers,
)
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
    client_id: str | None = None,
    timestamp: str | None = None,
    nonce: str | None = None,
) -> dict[str, str]:
    secret = (
        settings.HMAC_SECRET_KEY_CORE
        if role == "coordinator"
        else settings.HMAC_SECRET_KEY_ENGINEER
    )
    cid = client_id or ("coord-1" if role == "coordinator" else "eng-1")
    return sign_hmac_headers(
        secret=secret,
        client_id=cid,
        method=method,
        path=path,
        body=body,
        timestamp=timestamp,
        nonce=nonce,
    )


def test_public_health_and_stats_no_auth_and_503_on_dependency_down(
    api_app_client, test_settings: Settings
) -> None:
    """/api/health and /api/stats work without HMAC; /api/health returns 503 if MinIO or DB is down."""
    client, app = api_app_client
    resp = client.get("/api/health")
    assert resp.status_code == 200
    assert resp.json()["status"] == "healthy"
    assert resp.json()["checks"] == {"database": "ok", "minio": "ok"}

    stats_resp = client.get("/api/stats")
    assert stats_resp.status_code == 200
    assert "jobs" in stats_resp.json()
    assert "dlq_failed_calls" in stats_resp.json()

    # MinIO down -> 503
    orig_check = app.state.minio_client.check_health
    app.state.minio_client.check_health = AsyncMock(return_value=False)
    unhealthy_minio = client.get("/api/health")
    assert unhealthy_minio.status_code == 503
    assert unhealthy_minio.json()["status"] == "unhealthy"
    app.state.minio_client.check_health = orig_check

    # DB down -> 503
    from app.db import get_db

    async def _broken_db():
        fake_session = MagicMock()
        fake_session.execute = AsyncMock(side_effect=RuntimeError("DB connection refused"))
        yield fake_session

    app.dependency_overrides[get_db] = _broken_db
    try:
        unhealthy_db = client.get("/api/health")
        assert unhealthy_db.status_code == 503
        assert unhealthy_db.json()["status"] == "unhealthy"
        assert "error:" in unhealthy_db.json()["checks"]["database"]
    finally:
        app.dependency_overrides.pop(get_db, None)


@pytest.mark.parametrize(
    "missing_header",
    [HEADER_SIGNATURE, HEADER_TIMESTAMP, HEADER_CLIENT_ID, HEADER_NONCE],
)
def test_hmac_missing_each_required_header_returns_401(
    api_app_client, test_settings: Settings, missing_header: str
) -> None:
    """Missing any of the 4 required X-DS-* headers returns 401 and logs missing_header."""
    client, app = api_app_client
    path = "/api/scan/statistics"
    headers = _signed_headers(test_settings, "GET", path)
    headers.pop(missing_header)

    resp = client.get(path, headers=headers)
    assert resp.status_code == 401

    client.portal.call(app.state.audit_service.flush)
    logs = client.get(
        "/api/audit/logs?outcome=missing_header",
        headers=_signed_headers(test_settings, "GET", "/api/audit/logs"),
    ).json()
    assert logs["pagination"]["total"] >= 1


def test_hmac_all_rejection_and_role_outcomes_and_audit_trail(
    api_app_client, test_settings: Settings
) -> None:
    """Verify valid, bad sig, tampered body, expired/future ts, replay, unknown client, and engineer role."""
    client, app = api_app_client
    stats_path = "/api/scan/statistics"

    # 1. Valid request succeeds
    r_valid = client.get(stats_path, headers=_signed_headers(test_settings, "GET", stats_path))
    assert r_valid.status_code == 200

    # 2. Bad signature -> 401
    bad_hdrs = _signed_headers(test_settings, "GET", stats_path)
    bad_hdrs[HEADER_SIGNATURE] = "0" * 64
    assert client.get(stats_path, headers=bad_hdrs).status_code == 401

    # 3. Tampered body -> 401
    signed_body = json.dumps({"days_old": 30}).encode("utf-8")
    tampered_body = json.dumps({"days_old": 0}).encode("utf-8")
    tamper_hdrs = _signed_headers(
        test_settings, "POST", "/api/maintenance/cleanup", body=signed_body
    )
    assert (
        client.post(
            "/api/maintenance/cleanup",
            content=tampered_body,
            headers={**tamper_hdrs, "Content-Type": "application/json"},
        ).status_code
        == 401
    )

    # 4. Expired past timestamp -> 401
    past_ts = str(int(time.time()) - 9999)
    assert (
        client.get(
            stats_path,
            headers=_signed_headers(test_settings, "GET", stats_path, timestamp=past_ts),
        ).status_code
        == 401
    )

    # 5. Future timestamp beyond window -> 401
    future_ts = str(int(time.time()) + 9999)
    assert (
        client.get(
            stats_path,
            headers=_signed_headers(test_settings, "GET", stats_path, timestamp=future_ts),
        ).status_code
        == 401
    )

    # 6. Replayed nonce -> 200 then 401
    replay_hdrs = _signed_headers(test_settings, "GET", stats_path, nonce="fixed-nonce-xyz")
    assert client.get(stats_path, headers=replay_hdrs).status_code == 200
    assert client.get(stats_path, headers=replay_hdrs).status_code == 401

    # 7. Unknown client ID -> 401
    assert (
        client.get(
            stats_path,
            headers=_signed_headers(
                test_settings, "GET", stats_path, client_id="rogue-unknown-client"
            ),
        ).status_code
        == 401
    )

    # 8. Engineer key allowed on GET (200), rejected on POST & DELETE (403)
    sup_resp = client.get(
        "/api/normalization/supported-objects",
        headers=_signed_headers(
            test_settings, "GET", "/api/normalization/supported-objects", role="engineer"
        ),
    )
    assert sup_resp.status_code == 200
    fk_by_obj = {o["object_type"]: o["foreign_key"] for o in sup_resp.json()["objects"]}
    assert fk_by_obj == {
        "envelope": "envelope_id",
        "recipient": "envelope_id",
        "document": "envelope_id",
        "template": None,
    }
    assert (
        client.post(
            "/api/maintenance/cleanup",
            headers=_signed_headers(
                test_settings, "POST", "/api/maintenance/cleanup", role="engineer"
            ),
        ).status_code
        == 403
    )
    assert (
        client.delete(
            "/api/scan/nonexistent/remove",
            headers=_signed_headers(
                test_settings, "DELETE", "/api/scan/nonexistent/remove", role="engineer"
            ),
        ).status_code
        == 403
    )

    # Flush fire-and-forget audit tasks and verify every auth outcome is recorded
    client.portal.call(app.state.audit_service.flush)
    logs_resp = client.get(
        "/api/audit/logs?page=1&page_size=50",
        headers=_signed_headers(test_settings, "GET", "/api/audit/logs"),
    )
    assert logs_resp.status_code == 200
    outcomes = {item["outcome"] for item in logs_resp.json()["items"]}
    assert {
        "success",
        "expired_timestamp",
        "invalid_signature",
        "replay",
        "unauthorized_role",
        "unknown_client",
    }.issubset(outcomes)

    # Filter & paginate audit logs
    filtered = client.get(
        "/api/audit/logs?outcome=unauthorized_role&page=1&page_size=1",
        headers=_signed_headers(test_settings, "GET", "/api/audit/logs"),
    ).json()
    assert len(filtered["items"]) == 1
    assert filtered["pagination"]["total"] == 2
    assert filtered["pagination"]["has_next"] is True

    # Audit stats rolling window
    audit_stats = client.get(
        "/api/audit/stats?window_minutes=60",
        headers=_signed_headers(test_settings, "GET", "/api/audit/stats"),
    ).json()
    assert audit_stats["window_minutes"] == 60
    assert audit_stats["total"] >= 8
    assert audit_stats["by_outcome"]["unauthorized_role"] == 2


def test_hmac_disabled_in_development_and_refused_in_production(
    test_settings: Settings, db_session: AsyncSession
) -> None:
    """HMAC_ENABLED=false bypasses auth in dev/test, and fails fast at startup in staging/prod."""
    dev_settings = test_settings.model_copy(update={"APP_ENV": "development", "HMAC_ENABLED": False})
    dev_app = create_app(settings_override=dev_settings)
    with TestClient(dev_app) as dev_client:
        resp = dev_client.get("/api/scan/statistics")
        assert resp.status_code == 200

    with pytest.raises(ValueError, match="HMAC_ENABLED must be True"):
        Settings(
            APP_ENV="production",
            DEBUG=False,
            HMAC_ENABLED=False,
            HMAC_SECRET_KEY_CORE="real-core-key-value-987654",
            HMAC_SECRET_KEY_ENGINEER="real-eng-key-value-987654",
            MINIO_ACCESS_KEY="real-minio-access",
            MINIO_SECRET_KEY="real-minio-secret",
            DATABASE_URL="postgresql+asyncpg://appuser:strongpass@db:5432/ds",
        )


def test_audit_write_failure_does_not_fail_request(
    api_app_client, test_settings: Settings
) -> None:
    """An internal failure inside AuditService must never break the API request."""
    client, app = api_app_client
    app.state.audit_service._persist_audit = AsyncMock(side_effect=RuntimeError("Audit DB down"))
    resp = client.get(
        "/api/scan/statistics",
        headers=_signed_headers(test_settings, "GET", "/api/scan/statistics"),
    )
    assert resp.status_code == 200


def test_scan_normalization_credentials_endpoints_and_no_secret_leaks(
    api_app_client, test_settings: Settings, caplog: pytest.LogCaptureFixture
) -> None:
    """End-to-end endpoint checks + grep-style secret-leak check across logs, DB, and responses."""
    caplog.set_level(logging.DEBUG)
    client, app = api_app_client
    mock_token = "tok-secret-never-log-12345"

    # Invalid scan payload -> 422
    bad_body = json.dumps({"organization_id": ""}).encode("utf-8")
    assert (
        client.post(
            "/api/scan/start",
            content=bad_body,
            headers={
                **_signed_headers(test_settings, "POST", "/api/scan/start", body=bad_body),
                "Content-Type": "application/json",
            },
        ).status_code
        == 422
    )

    # Unknown scan_id -> 404
    assert (
        client.get(
            "/api/scan/does-not-exist/status",
            headers=_signed_headers(test_settings, "GET", "/api/scan/does-not-exist/status"),
        ).status_code
        == 404
    )

    # Validate credentials failure -> 400 without echoing secrets
    with respx.mock() as mock:
        mock.post("https://account-d.docusign.com/oauth/token").mock(
            return_value=httpx.Response(400, json={"error": "invalid_grant"})
        )
        cred_body = json.dumps({}).encode("utf-8")
        r_bad_cred = client.post(
            "/api/validate-credentials",
            content=cred_body,
            headers={
                **_signed_headers(test_settings, "POST", "/api/validate-credentials", body=cred_body),
                "Content-Type": "application/json",
            },
        )
        assert r_bad_cred.status_code == 400
        assert test_settings.DOCUSIGN_PRIVATE_KEY not in r_bad_cred.text

    # Full flow with mocked DocuSign
    with respx.mock() as mock:
        mock.post("https://account-d.docusign.com/oauth/token").mock(
            return_value=httpx.Response(200, json={"access_token": mock_token, "expires_in": 3600})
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

        # Validate credentials success (never creates a job)
        cred_body = json.dumps({}).encode("utf-8")
        r_cred = client.post(
            "/api/validate-credentials",
            content=cred_body,
            headers={
                **_signed_headers(test_settings, "POST", "/api/validate-credentials", body=cred_body),
                "Content-Type": "application/json",
            },
        )
        assert r_cred.status_code == 200
        assert r_cred.json()["valid"] is True
        assert mock_token not in r_cred.text
        assert "BEGIN PRIVATE KEY" not in r_cred.text
        assert (
            client.get(
                "/api/scan/statistics",
                headers=_signed_headers(test_settings, "GET", "/api/scan/statistics"),
            ).json()["total"]
            == 0
        )

        # Start scan with auto_normalize=False, then trigger /normalize endpoint explicitly
        start_body = json.dumps(
            {
                "organization_id": "org-api",
                "date_range_from": "2026-01-01T00:00:00Z",
                "auto_normalize": False,
                "upload_to_minio": False,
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

        for _ in range(40):
            r_status = client.get(
                f"/api/scan/{scan_id}/status",
                headers=_signed_headers(test_settings, "GET", f"/api/scan/{scan_id}/status"),
            )
            if r_status.json()["status"] == JobStatus.COMPLETED.value:
                break
            time.sleep(0.05)
        assert r_status.json()["status"] == JobStatus.COMPLETED.value

        # Trigger normalization endpoint and check /tables
        norm_body = json.dumps(
            {"format": "parquet", "save_to_disk": True, "upload_to_minio": True}
        ).encode("utf-8")
        r_norm = client.post(
            f"/api/normalization/{scan_id}/normalize",
            content=norm_body,
            headers={
                **_signed_headers(
                    test_settings,
                    "POST",
                    f"/api/normalization/{scan_id}/normalize",
                    body=norm_body,
                ),
                "Content-Type": "application/json",
            },
        )
        assert r_norm.status_code == 200
        assert r_norm.json()["table_counts"]["envelopes"] == 1

        r_tables = client.get(
            f"/api/normalization/{scan_id}/tables",
            headers=_signed_headers(test_settings, "GET", f"/api/normalization/{scan_id}/tables"),
        )
        assert r_tables.status_code == 200
        assert len(r_tables.json()) == 4

        # List scans (filter + pagination, not shadowed by {scan_id})
        r_list = client.get(
            "/api/scan/list?organization_id=org-api&page=1&page_size=5",
            headers=_signed_headers(test_settings, "GET", "/api/scan/list"),
        )
        assert r_list.status_code == 200
        assert r_list.json()["pagination"]["total"] == 1

        # Scan statistics
        r_stats = client.get(
            "/api/scan/statistics",
            headers=_signed_headers(test_settings, "GET", "/api/scan/statistics"),
        )
        assert r_stats.status_code == 200
        assert r_stats.json()["by_status"][JobStatus.COMPLETED.value] == 1

        # Remove completed scan -> 200
        r_del = client.delete(
            f"/api/scan/{scan_id}/remove",
            headers=_signed_headers(test_settings, "DELETE", f"/api/scan/{scan_id}/remove"),
        )
        assert r_del.status_code == 200
        assert r_del.json()["deleted"] is True

        # Cancel then resume flow
        start_body_2 = json.dumps(
            {
                "organization_id": "org-cancel-resume",
                "date_range_from": "2026-01-01T00:00:00Z",
                "auto_normalize": False,
            }
        ).encode("utf-8")
        scan_2 = client.post(
            "/api/scan/start",
            content=start_body_2,
            headers={
                **_signed_headers(test_settings, "POST", "/api/scan/start", body=start_body_2),
                "Content-Type": "application/json",
            },
        ).json()["scan_id"]
        r_cancel = client.post(
            f"/api/scan/{scan_2}/cancel",
            headers=_signed_headers(test_settings, "POST", f"/api/scan/{scan_2}/cancel"),
        )
        assert r_cancel.status_code == 200
        assert r_cancel.json()["status"] == JobStatus.CANCELLED.value
        client.portal.call(app.state.extraction_service.wait_for_task, scan_2)

        r_resume = client.post(
            f"/api/scan/{scan_2}/resume",
            headers=_signed_headers(test_settings, "POST", f"/api/scan/{scan_2}/resume"),
        )
        assert r_resume.status_code == 202
        client.portal.call(app.state.extraction_service.wait_for_task, scan_2)
        final_2 = client.get(
            f"/api/scan/{scan_2}/status",
            headers=_signed_headers(test_settings, "GET", f"/api/scan/{scan_2}/status"),
        ).json()
        assert final_2["status"] == JobStatus.COMPLETED.value

    # Grep-style leak check across logs and audit DB rows
    client.portal.call(app.state.audit_service.flush)
    audit_dump = json.dumps(
        client.get(
            "/api/audit/logs?page=1&page_size=100",
            headers=_signed_headers(test_settings, "GET", "/api/audit/logs"),
        ).json()
    )
    sensitive_needles = (
        mock_token,
        "BEGIN PRIVATE KEY",
        "BEGIN RSA PRIVATE KEY",
        test_settings.HMAC_SECRET_KEY_CORE,
        test_settings.HMAC_SECRET_KEY_ENGINEER,
    )
    for needle in sensitive_needles:
        assert needle not in caplog.text
        assert needle not in audit_dump


def test_remove_active_scan_is_blocked_with_409(
    api_app_client, test_settings: Settings
) -> None:
    """DELETE /api/scan/{id}/remove returns 409 Conflict while scan is active."""
    client, _ = api_app_client
    job_svc = JobService(settings=test_settings)

    async def _seed() -> None:
        await job_svc.create_job(
            scan_id="active-scan-1",
            organization_id="org-1",
            date_range_from=datetime(2026, 1, 1, tzinfo=UTC),
        )
        await job_svc.update_job_status("active-scan-1", JobStatus.FETCHING_ENVELOPES)

    client.portal.call(_seed)

    del_path = "/api/scan/active-scan-1/remove"
    r_del = client.delete(
        del_path,
        headers=_signed_headers(test_settings, "DELETE", del_path),
    )
    assert r_del.status_code == 409


def test_hmac_query_string_modes_and_maintenance_pagination(
    test_settings: Settings, db_session: AsyncSession, tmp_path: Path
) -> None:
    """Verify HMAC_INCLUDE_QUERY_STRING=False/True, tampered query rejection, maintenance, and pagination."""
    # 1. Default mode (HMAC_INCLUDE_QUERY_STRING=False): path-only signature works with query params
    app_no_qs = create_app(settings_override=test_settings)
    with TestClient(app_no_qs) as client:
        job_svc = JobService(settings=test_settings)

        async def _seed_many() -> None:
            for idx, org in enumerate(("org-alpha", "org-alpha", "org-beta")):
                await job_svc.create_job(
                    scan_id=f"qs-scan-{idx}",
                    organization_id=org,
                    date_range_from=datetime(2026, 1, 1, tzinfo=UTC),
                )

        client.portal.call(_seed_many)

        p1 = client.get(
            "/api/scan/list?organization_id=org-alpha&page=1&page_size=1",
            headers=_signed_headers(test_settings, "GET", "/api/scan/list"),
        )
        assert p1.status_code == 200
        assert len(p1.json()["items"]) == 1
        assert p1.json()["pagination"]["total"] == 2
        assert p1.json()["pagination"]["has_next"] is True

        p2 = client.get(
            "/api/scan/list?organization_id=org-alpha&page=2&page_size=1",
            headers=_signed_headers(test_settings, "GET", "/api/scan/list"),
        )
        assert p2.status_code == 200
        assert p2.json()["pagination"]["has_next"] is False

        # Maintenance endpoints
        assert (
            client.post(
                "/api/maintenance/detect-crashed?timeout_minutes=15",
                headers=_signed_headers(test_settings, "POST", "/api/maintenance/detect-crashed"),
            ).status_code
            == 200
        )
        assert (
            client.post(
                "/api/maintenance/cleanup?days_old=30",
                headers=_signed_headers(test_settings, "POST", "/api/maintenance/cleanup"),
            ).status_code
            == 200
        )

    # 2. Strict query-string mode (HMAC_INCLUDE_QUERY_STRING=True)
    qs_settings = test_settings.model_copy(update={"HMAC_INCLUDE_QUERY_STRING": True})
    app_qs = create_app(settings_override=qs_settings)
    with TestClient(app_qs) as client_qs:
        exact_path = "/api/scan/list?organization_id=org-alpha&page=1&page_size=1"
        ok_hdrs = sign_hmac_headers(
            secret=qs_settings.HMAC_SECRET_KEY_CORE,
            client_id="coord-1",
            method="GET",
            path=exact_path,
            include_query_string=True,
        )
        assert client_qs.get(exact_path, headers=ok_hdrs).status_code == 200

        # Tampered query string must be rejected with 401
        tampered_hdrs = sign_hmac_headers(
            secret=qs_settings.HMAC_SECRET_KEY_CORE,
            client_id="coord-1",
            method="GET",
            path="/api/scan/list?organization_id=org-alpha",
            include_query_string=True,
        )
        tampered_resp = client_qs.get(
            "/api/scan/list?organization_id=org-beta",
            headers=tampered_hdrs,
        )
        assert tampered_resp.status_code == 401

        # Verify scripts/sign_request.py --body-file helper builds matching headers
        from scripts.sign_request import sign_request

        body_file = tmp_path / "payload.json"
        body_file.write_text('{"days_old": 30}', encoding="utf-8")
        sig_hdrs = sign_request(
            secret=qs_settings.HMAC_SECRET_KEY_CORE,
            client_id="coord-1",
            method="POST",
            path="/api/maintenance/cleanup?days_old=30",
            body=body_file.read_bytes(),
            include_query_string=True,
        )
        r_script = client_qs.post(
            "/api/maintenance/cleanup?days_old=30",
            content=body_file.read_bytes(),
            headers={**sig_hdrs, "Content-Type": "application/json"},
        )
        assert r_script.status_code == 200
