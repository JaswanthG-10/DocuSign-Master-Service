"""FastAPI application entrypoint and lifespan management."""

from __future__ import annotations

import logging
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager

from fastapi import FastAPI

from app.clients.docusign_api import DocuSignAPIClient
from app.clients.docusign_auth import DocuSignAuthClient
from app.clients.minio_client import MinIOClient
from app.config import Settings, get_settings
from app.db import reset_db_engine
from app.logging_config import configure_logging
from app.routers import (
    audit_router,
    credentials_router,
    health_router,
    maintenance_router,
    normalization_router,
    scan_router,
)
from app.security.hmac_auth import NonceStore
from app.services.audit_service import AuditService
from app.services.extraction_service import ExtractionService
from app.services.job_service import JobService
from app.services.normalization_service import NormalizationService

logger = logging.getLogger(__name__)


def create_app(settings_override: Settings | None = None) -> FastAPI:
    """Create and configure the FastAPI application instance."""

    @asynccontextmanager
    async def lifespan(application: FastAPI) -> AsyncGenerator[None, None]:
        settings = settings_override or get_settings()
        configure_logging(settings.LOG_LEVEL)

        job_service = JobService(settings=settings)
        auth_client = DocuSignAuthClient(settings=settings)
        api_client = DocuSignAPIClient(settings=settings, auth_client=auth_client)
        minio_client = MinIOClient(settings=settings)
        normalization_service = NormalizationService(
            settings=settings,
            job_service=job_service,
            minio_client=minio_client,
        )
        extraction_service = ExtractionService(
            settings=settings,
            job_service=job_service,
            auth_client=auth_client,
            api_client=api_client,
            normalization_service=normalization_service,
        )
        audit_service = AuditService()
        nonce_store = NonceStore()

        application.state.settings = settings
        application.state.job_service = job_service
        application.state.auth_client = auth_client
        application.state.api_client = api_client
        application.state.minio_client = minio_client
        application.state.normalization_service = normalization_service
        application.state.extraction_service = extraction_service
        application.state.audit_service = audit_service
        application.state.nonce_store = nonce_store

        try:
            await extraction_service.recover_on_startup()
        except Exception as exc:
            logger.warning("Startup job recovery skipped or failed: %s", exc)

        logger.info("DocuSign Master Service started (env=%s)", settings.APP_ENV)
        try:
            yield
        finally:
            await audit_service.flush()
            if settings_override is None:
                await reset_db_engine()
            logger.info("DocuSign Master Service shutdown complete")

    application = FastAPI(
        title="DocuSign Master Service",
        version="1.0.0",
        description="Extracts DocuSign eSignature v2.1 envelope data, normalizes to Parquet, and uploads to MinIO.",
        lifespan=lifespan,
    )

    api_prefix = "/api"
    application.include_router(health_router, prefix=api_prefix)
    application.include_router(scan_router, prefix=api_prefix)
    application.include_router(normalization_router, prefix=api_prefix)
    application.include_router(maintenance_router, prefix=api_prefix)
    application.include_router(credentials_router, prefix=api_prefix)
    application.include_router(audit_router, prefix=api_prefix)

    return application


app = create_app()
