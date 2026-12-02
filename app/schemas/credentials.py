"""Pydantic schemas for DocuSign credentials and validation responses."""

from __future__ import annotations

from pydantic import BaseModel, Field, field_validator


class DocuSignCredentials(BaseModel):
    """Credentials used to authenticate against DocuSign OAuth 2.0 (JWT or Auth Code)."""

    integration_key: str | None = Field(
        default=None,
        description="DocuSign Integration Key (Client ID). Falls back to DOCUSIGN_INTEGRATION_KEY.",
    )
    user_id: str | None = Field(
        default=None,
        description="DocuSign User ID (GUID) to impersonate. Falls back to DOCUSIGN_USER_ID.",
    )
    private_key: str | None = Field(
        default=None,
        description="RSA private key in PEM format. Falls back to DOCUSIGN_PRIVATE_KEY.",
    )
    private_key_path: str | None = Field(
        default=None,
        description="Path to RSA private key PEM file. Falls back to DOCUSIGN_PRIVATE_KEY_PATH.",
    )
    auth_server: str | None = Field(
        default=None,
        description="DocuSign OAuth server hostname, e.g. account-d.docusign.com or account.docusign.com.",
    )
    account_id: str | None = Field(
        default=None,
        description="Optional DocuSign Account ID when the user has access to multiple accounts.",
    )
    access_token: str | None = Field(
        default=None,
        description="Optional pre-issued OAuth access token (Authorization Code Grant).",
    )

    @field_validator("auth_server")
    @classmethod
    def clean_auth_server(cls, v: str | None) -> str | None:
        if v is None:
            return None
        cleaned = v.strip().removeprefix("https://").removeprefix("http://").rstrip("/")
        return cleaned or None


class AccountInfo(BaseModel):
    """Resolved DocuSign account details from /oauth/userinfo."""

    account_id: str
    account_name: str | None = None
    base_uri: str
    api_base_url: str
    is_default: bool = False


class CredentialValidationResponse(BaseModel):
    """Result of validating DocuSign credentials."""

    valid: bool
    account_id: str | None = None
    account_name: str | None = None
    base_uri: str | None = None
    api_base_url: str | None = None
    auth_server: str
    message: str
