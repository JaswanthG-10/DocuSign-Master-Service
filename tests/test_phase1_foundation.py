"""Phase 1 tests: config validation, utils, Alembic migrations, and DocuSign auth."""

from __future__ import annotations

import uuid
from datetime import UTC, datetime
from decimal import Decimal
from enum import Enum
from pathlib import Path

import httpx
import jwt
import pytest
import respx
from alembic.config import Config
from sqlalchemy import create_engine, inspect

from alembic import command
from app.clients.docusign_auth import DocuSignAuthClient, DocuSignAuthError
from app.config import Settings
from app.schemas.credentials import DocuSignCredentials
from app.utils import Encrypter, build_pagination_info, calculate_duration, deep_serialize


class _SampleEnum(str, Enum):
    ALPHA = "alpha"


def test_settings_fail_fast_in_production_and_staging() -> None:
    """Staging/production must fail fast if DEBUG is True, HMAC is off, or secrets are placeholders."""
    with pytest.raises(ValueError, match="DEBUG must be False"):
        Settings(
            _env_file=None,
            APP_ENV="production",
            DEBUG=True,
            HMAC_ENABLED=True,
            HMAC_SECRET_KEY_CORE="real-core-key-value-987654",
            HMAC_SECRET_KEY_ENGINEER="real-eng-key-value-987654",
            MINIO_ACCESS_KEY="real-minio-access",
            MINIO_SECRET_KEY="real-minio-secret",
            DATABASE_URL="postgresql+asyncpg://appuser:strongpass@db:5432/ds",
        )

    with pytest.raises(ValueError, match="HMAC_ENABLED must be True"):
        Settings(
            _env_file=None,
            APP_ENV="staging",
            DEBUG=False,
            HMAC_ENABLED=False,
            HMAC_SECRET_KEY_CORE="real-core-key-value-987654",
            HMAC_SECRET_KEY_ENGINEER="real-eng-key-value-987654",
            MINIO_ACCESS_KEY="real-minio-access",
            MINIO_SECRET_KEY="real-minio-secret",
            DATABASE_URL="postgresql+asyncpg://appuser:strongpass@db:5432/ds",
        )

    with pytest.raises(ValueError, match="placeholder"):
        Settings(
            _env_file=None,
            APP_ENV="production",
            DEBUG=False,
            HMAC_ENABLED=True,
            HMAC_SECRET_KEY_CORE="your-core-secret-placeholder",
            HMAC_SECRET_KEY_ENGINEER="real-eng-key-value-987654",
            MINIO_ACCESS_KEY="real-minio-access",
            MINIO_SECRET_KEY="real-minio-secret",
            DATABASE_URL="postgresql+asyncpg://appuser:strongpass@db:5432/ds",
        )

    valid_prod = Settings(
        _env_file=None,
        APP_ENV="production",
        DEBUG=False,
        HMAC_ENABLED=True,
        HMAC_SECRET_KEY_CORE="real-core-key-value-987654",
        HMAC_SECRET_KEY_ENGINEER="real-eng-key-value-987654",
        MINIO_ACCESS_KEY="real-minio-access",
        MINIO_SECRET_KEY="real-minio-secret",
        DATABASE_URL="postgresql+asyncpg://appuser:strongpass@db:5432/ds",
    )
    assert valid_prod.is_production_like is True


def test_utils_helpers() -> None:
    """Verify deep_serialize, calculate_duration, build_pagination_info, and Encrypter."""
    uid = uuid.uuid4()
    dt = datetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC)
    serialized = deep_serialize(
        {
            "amount": Decimal("12.34"),
            "id": uid,
            "kind": _SampleEnum.ALPHA,
            "ts": dt,
            "raw": b"abc",
        }
    )
    assert serialized == {
        "amount": 12.34,
        "id": str(uid),
        "kind": "alpha",
        "ts": dt.isoformat(),
        "raw": "YWJj",
    }

    assert calculate_duration("2026-01-01T00:00:00Z", "2026-01-01T00:01:30Z") == 90.0
    assert calculate_duration(None, dt) is None

    page_info = build_pagination_info(page=2, page_size=10, total=25)
    assert page_info == {
        "page": 2,
        "page_size": 10,
        "total": 25,
        "total_pages": 3,
        "has_next": True,
        "has_prev": True,
    }

    enc = Encrypter(Encrypter.generate_key())
    cipher = enc.encrypt("super-secret-private-key")
    assert cipher != "super-secret-private-key"
    assert enc.decrypt(cipher) == "super-secret-private-key"


def test_logging_redaction_and_json_formatter() -> None:
    """Verify SecretRedactingFilter and JsonLogFormatter redact keys and tokens."""
    import json
    import logging

    from app.logging_config import (
        JsonLogFormatter,
        SecretRedactingFilter,
        configure_logging,
        redact_secrets,
    )

    raw = (
        "Bearer eyJhbGciOiJSUzI1NiJ9 "
        'private_key="abc" '
        "-----BEGIN RSA PRIVATE KEY-----\nSECRET\n-----END RSA PRIVATE KEY-----"
    )
    redacted = redact_secrets(raw)
    assert "eyJhbGciOiJSUzI1NiJ9" not in redacted
    assert "SECRET" not in redacted
    assert "[REDACTED_TOKEN]" in redacted
    assert "[REDACTED_PRIVATE_KEY]" in redacted

    flt = SecretRedactingFilter()
    rec = logging.LogRecord("test", logging.INFO, "x.py", 1, "token=%s", ("Bearer xyz123",), None)
    assert flt.filter(rec) is True
    assert "xyz123" not in str(rec.args)

    fmt = JsonLogFormatter()
    formatted = json.loads(fmt.format(rec))
    assert formatted["level"] == "INFO"
    assert "xyz123" not in formatted["message"]

    configure_logging("INFO")
    # Re-reset root level back to WARNING for clean test logs
    logging.getLogger().setLevel(logging.WARNING)


def test_alembic_migrations_create_all_tables(tmp_path: Path) -> None:
    """Verify Alembic upgrade head creates all four required tables."""
    db_path = tmp_path / "alembic_test.db"
    sync_url = f"sqlite:///{db_path.as_posix()}"

    alembic_cfg = Config("alembic.ini")
    alembic_cfg.set_main_option("sqlalchemy.url", sync_url)
    command.upgrade(alembic_cfg, "head")

    engine = create_engine(sync_url)
    inspector = inspect(engine)
    tables = set(inspector.get_table_names())
    assert {"jobs", "job_checkpoints", "audit_logs", "failed_external_calls"}.issubset(tables)
    engine.dispose()


@pytest.mark.asyncio
async def test_docusign_auth_jwt_grant_caching_and_userinfo(
    test_settings: Settings, rsa_keypair_pem: tuple[str, str]
) -> None:
    """Verify JWT Grant signing, token caching, userinfo resolution, and validate_credentials."""
    _, pub_pem = rsa_keypair_pem
    captured_assertions: list[str] = []

    with respx.mock(assert_all_called=True) as mock:
        def token_handler(request: httpx.Request) -> httpx.Response:
            body = request.content.decode("utf-8")
            # parse form-encoded assertion
            from urllib.parse import parse_qs

            params = parse_qs(body)
            assertion = params["assertion"][0]
            captured_assertions.append(assertion)
            decoded = jwt.decode(
                assertion,
                pub_pem,
                algorithms=["RS256"],
                audience="account-d.docusign.com",
            )
            assert decoded["iss"] == "test-integration-key"
            assert decoded["sub"] == "test-user-guid"
            assert "impersonation" in decoded["scope"]
            return httpx.Response(
                200,
                json={"access_token": "tok-123", "token_type": "Bearer", "expires_in": 3600},
            )

        token_route = mock.post("https://account-d.docusign.com/oauth/token").mock(
            side_effect=token_handler
        )
        userinfo_route = mock.get("https://account-d.docusign.com/oauth/userinfo").mock(
            return_value=httpx.Response(
                200,
                json={
                    "sub": "test-user-guid",
                    "accounts": [
                        {
                            "account_id": "acct-secondary",
                            "account_name": "Secondary",
                            "base_uri": "https://na2.docusign.net",
                            "is_default": False,
                        },
                        {
                            "account_id": "acct-primary",
                            "account_name": "Primary Sandbox",
                            "base_uri": "https://demo.docusign.net",
                            "is_default": True,
                        },
                    ],
                },
            )
        )

        async with httpx.AsyncClient() as http_client:
            auth_client = DocuSignAuthClient(settings=test_settings, http_client=http_client)
            tok1 = await auth_client.get_access_token()
            tok2 = await auth_client.get_access_token()
            assert tok1 == "tok-123"
            assert tok2 == "tok-123"
            # Cached: token endpoint called only once
            assert token_route.call_count == 1

            acct = await auth_client.resolve_account_base_url(tok1)
            assert acct.account_id == "acct-primary"
            assert acct.base_uri == "https://demo.docusign.net"
            assert acct.api_base_url == "https://demo.docusign.net/restapi/v2.1/accounts/acct-primary"

            # validate_credentials forces refresh + calls userinfo
            validation = await auth_client.validate_credentials(
                DocuSignCredentials(account_id="acct-secondary")
            )
            assert validation.valid is True
            assert validation.account_id == "acct-secondary"
            assert validation.base_uri == "https://na2.docusign.net"
            assert token_route.call_count == 2
            assert userinfo_route.call_count == 2


@pytest.mark.asyncio
async def test_docusign_auth_consent_required_error(test_settings: Settings) -> None:
    """Verify clear error message when DocuSign returns consent_required."""
    with respx.mock() as mock:
        mock.post("https://account-d.docusign.com/oauth/token").mock(
            return_value=httpx.Response(400, json={"error": "consent_required"})
        )
        async with httpx.AsyncClient() as http_client:
            auth_client = DocuSignAuthClient(settings=test_settings, http_client=http_client)
            with pytest.raises(DocuSignAuthError, match="consent required"):
                await auth_client.get_access_token()
