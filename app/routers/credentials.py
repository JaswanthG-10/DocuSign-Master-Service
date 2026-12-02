"""Credential validation endpoint (/api/validate-credentials)."""

from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, status

from app.clients.docusign_auth import DocuSignAuthClient, DocuSignAuthError
from app.dependencies import get_audit_service, get_auth_client
from app.schemas.credentials import CredentialValidationResponse, DocuSignCredentials
from app.security.hmac_auth import AuthenticatedClient, hmac_auth_required
from app.services.audit_service import AuditService

router = APIRouter(
    tags=["credentials"],
    dependencies=[Depends(hmac_auth_required)],
)


@router.post("/validate-credentials", response_model=CredentialValidationResponse)
async def validate_credentials(
    request: DocuSignCredentials,
    caller: AuthenticatedClient = Depends(hmac_auth_required),
    auth_client: DocuSignAuthClient = Depends(get_auth_client),
    audit_service: AuditService = Depends(get_audit_service),
) -> CredentialValidationResponse:
    """Validate DocuSign credentials via token grant + userinfo without creating a job."""
    try:
        result = await auth_client.validate_credentials(request)
    except DocuSignAuthError as exc:
        audit_service.write_audit(
            event_category="credentials",
            event_type="validate_credentials",
            actor_client_id=caller.client_id,
            actor_role=caller.role,
            http_method="POST",
            endpoint="/api/validate-credentials",
            status_code=400,
            outcome="FAILURE",
            severity="WARNING",
            error_detail=str(exc),
        )
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail=str(exc),
        ) from exc

    audit_service.write_audit(
        event_category="credentials",
        event_type="validate_credentials",
        actor_client_id=caller.client_id,
        actor_role=caller.role,
        resource_type="docusign_account",
        resource_id=result.account_id,
        http_method="POST",
        endpoint="/api/validate-credentials",
        status_code=200,
        outcome="SUCCESS",
    )
    return result
