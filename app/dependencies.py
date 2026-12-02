"""FastAPI dependency providers pulling initialized services from app.state."""

from __future__ import annotations

from fastapi import Request

from app.clients.docusign_auth import DocuSignAuthClient
from app.clients.minio_client import MinIOClient
from app.config import Settings, get_settings
from app.services.audit_service import AuditService
from app.services.extraction_service import ExtractionService
from app.services.job_service import JobService
from app.services.normalization_service import NormalizationService


def get_app_settings(request: Request) -> Settings:
    cfg = getattr(request.app.state, "settings", None)
    return cfg if isinstance(cfg, Settings) else get_settings()


def get_job_service(request: Request) -> JobService:
    svc = getattr(request.app.state, "job_service", None)
    return svc if isinstance(svc, JobService) else JobService(settings=get_app_settings(request))


def get_extraction_service(request: Request) -> ExtractionService:
    svc = getattr(request.app.state, "extraction_service", None)
    return svc if isinstance(svc, ExtractionService) else ExtractionService(settings=get_app_settings(request))


def get_normalization_service(request: Request) -> NormalizationService:
    svc = getattr(request.app.state, "normalization_service", None)
    return svc if isinstance(svc, NormalizationService) else NormalizationService(settings=get_app_settings(request))


def get_auth_client(request: Request) -> DocuSignAuthClient:
    client = getattr(request.app.state, "auth_client", None)
    return client if isinstance(client, DocuSignAuthClient) else DocuSignAuthClient(settings=get_app_settings(request))


def get_minio_client(request: Request) -> MinIOClient:
    client = getattr(request.app.state, "minio_client", None)
    return client if isinstance(client, MinIOClient) else MinIOClient(settings=get_app_settings(request))


def get_audit_service(request: Request) -> AuditService:
    svc = getattr(request.app.state, "audit_service", None)
    return svc if isinstance(svc, AuditService) else AuditService()
