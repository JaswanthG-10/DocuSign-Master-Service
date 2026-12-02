"""Shared pytest fixtures for DocuSign Master Service tests."""

from __future__ import annotations

from collections.abc import AsyncGenerator
from pathlib import Path

import pytest
import pytest_asyncio
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from app.config import Settings, clear_settings_cache
from app.db import Base, configure_db, reset_db_engine


@pytest.fixture(scope="session")
def rsa_keypair_pem() -> tuple[str, str]:
    """Generate a throwaway RSA 2048-bit keypair for JWT testing."""
    private_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    priv_pem = private_key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    ).decode("utf-8")
    pub_pem = private_key.public_key().public_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PublicFormat.SubjectPublicKeyInfo,
    ).decode("utf-8")
    return priv_pem, pub_pem


@pytest.fixture
def test_settings(tmp_path: Path, rsa_keypair_pem: tuple[str, str]) -> Settings:
    """Create isolated test Settings backed by a temp SQLite database and data dir."""
    priv_pem, _ = rsa_keypair_pem
    db_file = tmp_path / "test.db"
    data_dir = tmp_path / "data"
    data_dir.mkdir(parents=True, exist_ok=True)
    return Settings(
        _env_file=None,
        APP_ENV="test",
        DEBUG=False,
        LOG_LEVEL="WARNING",
        DATA_DIR=str(data_dir),
        DATABASE_URL=f"sqlite+aiosqlite:///{db_file.as_posix()}",
        DOCUSIGN_INTEGRATION_KEY="test-integration-key",
        DOCUSIGN_USER_ID="test-user-guid",
        DOCUSIGN_PRIVATE_KEY=priv_pem,
        DOCUSIGN_AUTH_SERVER="account-d.docusign.com",
        DOCUSIGN_MAX_RETRIES_ON_429=3,
        DOCUSIGN_DEFAULT_RETRY_AFTER_SECONDS=0.05,
        DOCUSIGN_DEFAULT_PAGE_SIZE=2,
        EXTERNAL_CALL_MAX_RETRIES=2,
        EXTERNAL_CALL_RETRY_DELAYS=[0.01, 0.02],
        EXTERNAL_CALL_JITTER=0.0,
        DLQ_PAYLOAD_MAX_BYTES=1024,
        HMAC_ENABLED=True,
        HMAC_SECRET_KEY_CORE="core-super-secret-key-for-tests-1234",
        HMAC_SECRET_KEY_ENGINEER="engineer-super-secret-key-for-tests-5678",
        HMAC_SIGNATURE_MAX_AGE=300,
        HMAC_CLIENT_CONFIG={
            "coord-1": "coordinator",
            "coordinator-1": "coordinator",
            "eng-1": "engineer",
            "engineer-1": "engineer",
        },
        MINIO_ENDPOINT="localhost:9000",
        MINIO_BUCKET="docusign-test",
        MINIO_ACCESS_KEY="test-access-key",
        MINIO_SECRET_KEY="test-secret-key",
        ENCRYPTION_KEY="test-encryption-passphrase-for-fernet",
    )


@pytest_asyncio.fixture
async def db_session(test_settings: Settings) -> AsyncGenerator[AsyncSession, None]:
    """Create schema on a fresh async SQLite engine and yield a session."""
    clear_settings_cache()
    engine = create_async_engine(test_settings.DATABASE_URL, echo=False)
    configure_db(engine)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    from app.db import get_session_factory

    factory = get_session_factory()
    async with factory() as session:
        yield session

    await reset_db_engine()
