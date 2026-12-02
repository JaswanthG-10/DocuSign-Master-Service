"""DocuSign OAuth 2.0 JWT Grant authentication and userinfo resolution client."""

from __future__ import annotations

import asyncio
import logging
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx
import jwt

from app.config import Settings, get_settings
from app.schemas.credentials import (
    AccountInfo,
    CredentialValidationResponse,
    DocuSignCredentials,
)

logger = logging.getLogger(__name__)


class DocuSignAuthError(Exception):
    """Raised when DocuSign OAuth token grant or userinfo resolution fails."""

    def __init__(self, message: str, status_code: int | None = None) -> None:
        super().__init__(message)
        self.status_code = status_code


@dataclass
class _CachedToken:
    access_token: str
    expires_at: float


def _normalize_auth_server(auth_server: str) -> str:
    return auth_server.strip().removeprefix("https://").removeprefix("http://").rstrip("/")


class DocuSignAuthClient:
    """Handles DocuSign JWT Grant token exchange, caching, and account base URI discovery."""

    def __init__(
        self,
        settings: Settings | None = None,
        http_client: httpx.AsyncClient | None = None,
    ) -> None:
        self._settings = settings or get_settings()
        self._http_client = http_client
        self._token_cache: dict[tuple[str, str, str], _CachedToken] = {}
        self._lock = asyncio.Lock()

    def _resolve_credentials(
        self, credentials: DocuSignCredentials | None
    ) -> tuple[str, str, str, str, str | None]:
        """Merge explicit credentials with configured defaults."""
        creds = credentials or DocuSignCredentials()
        integration_key = (creds.integration_key or self._settings.DOCUSIGN_INTEGRATION_KEY).strip()
        user_id = (creds.user_id or self._settings.DOCUSIGN_USER_ID).strip()
        auth_server = _normalize_auth_server(
            creds.auth_server or self._settings.DOCUSIGN_AUTH_SERVER
        )

        private_key_raw = creds.private_key or self._settings.DOCUSIGN_PRIVATE_KEY
        private_key_path = creds.private_key_path or self._settings.DOCUSIGN_PRIVATE_KEY_PATH
        if not private_key_raw and private_key_path:
            path = Path(private_key_path)
            if not path.is_file():
                raise DocuSignAuthError(f"DocuSign private key file not found: {private_key_path}")
            private_key_raw = path.read_text(encoding="utf-8")

        private_key = private_key_raw.replace("\\n", "\n").strip() if private_key_raw else ""
        return integration_key, user_id, private_key, auth_server, creds.account_id

    def _build_jwt_assertion(
        self,
        integration_key: str,
        user_id: str,
        private_key: str,
        auth_server: str,
    ) -> str:
        """Build RS256 JWT assertion for DocuSign OAuth JWT Grant."""
        now = int(time.time())
        payload = {
            "iss": integration_key,
            "sub": user_id,
            "aud": auth_server,
            "iat": now,
            "exp": now + 3600,
            "scope": self._settings.DOCUSIGN_SCOPES,
        }
        try:
            return jwt.encode(payload, private_key, algorithm="RS256")
        except Exception as exc:
            raise DocuSignAuthError(f"Failed to sign JWT assertion: {exc}") from exc

    async def _post_token_request(
        self, auth_server: str, assertion: str
    ) -> dict[str, Any]:
        """Exchange JWT assertion for an OAuth access token."""
        token_url = f"https://{auth_server}/oauth/token"
        data = {
            "grant_type": "urn:ietf:params:oauth:grant-type:jwt-bearer",
            "assertion": assertion,
        }
        close_client = False
        client = self._http_client
        if client is None:
            client = httpx.AsyncClient(timeout=self._settings.DOCUSIGN_AUTH_TIMEOUT)
            close_client = True

        try:
            response = await client.post(token_url, data=data)
        except httpx.HTTPError as exc:
            raise DocuSignAuthError(f"Network error contacting DocuSign token endpoint: {exc}") from exc
        finally:
            if close_client:
                await client.aclose()

        if response.status_code != 200:
            detail = response.text
            if "consent_required" in detail:
                raise DocuSignAuthError(
                    "DocuSign JWT consent required. Grant one-time consent for 'signature impersonation' scope.",
                    status_code=response.status_code,
                )
            raise DocuSignAuthError(
                f"DocuSign token request failed with status {response.status_code}: {detail}",
                status_code=response.status_code,
            )

        body = response.json()
        if "access_token" not in body:
            raise DocuSignAuthError("DocuSign token response missing 'access_token'.")
        return body

    async def get_access_token(
        self, credentials: DocuSignCredentials | None = None, force_refresh: bool = False
    ) -> str:
        """Return a valid DocuSign access token, caching JWT grants until near expiry."""
        if credentials and credentials.access_token:
            return credentials.access_token

        integration_key, user_id, private_key, auth_server, _ = self._resolve_credentials(
            credentials
        )
        if not integration_key or not user_id or not private_key:
            raise DocuSignAuthError(
                "Missing required DocuSign JWT credentials (integration_key, user_id, private_key)."
            )

        cache_key = (integration_key, user_id, auth_server)
        buffer_seconds = self._settings.DOCUSIGN_TOKEN_EXPIRY_BUFFER_SECONDS

        async with self._lock:
            cached = self._token_cache.get(cache_key)
            if (
                not force_refresh
                and cached is not None
                and time.time() < (cached.expires_at - buffer_seconds)
            ):
                return cached.access_token

            assertion = self._build_jwt_assertion(
                integration_key=integration_key,
                user_id=user_id,
                private_key=private_key,
                auth_server=auth_server,
            )
            token_data = await self._post_token_request(auth_server, assertion)
            access_token = str(token_data["access_token"])
            expires_in = int(token_data.get("expires_in", 3600))
            self._token_cache[cache_key] = _CachedToken(
                access_token=access_token,
                expires_at=time.time() + expires_in,
            )
            logger.info(
                "Obtained DocuSign access token",
                extra={"extra": {"auth_server": auth_server, "expires_in": expires_in}},
            )
            return access_token

    async def resolve_account_base_url(
        self,
        access_token: str,
        auth_server: str | None = None,
        account_id: str | None = None,
    ) -> AccountInfo:
        """Call DocuSign /oauth/userinfo once per run to resolve account_id and base_uri."""
        server = _normalize_auth_server(auth_server or self._settings.DOCUSIGN_AUTH_SERVER)
        userinfo_url = f"https://{server}/oauth/userinfo"
        headers = {"Authorization": f"Bearer {access_token}"}

        close_client = False
        client = self._http_client
        if client is None:
            client = httpx.AsyncClient(timeout=self._settings.DOCUSIGN_AUTH_TIMEOUT)
            close_client = True

        try:
            response = await client.get(userinfo_url, headers=headers)
        except httpx.HTTPError as exc:
            raise DocuSignAuthError(f"Network error contacting DocuSign userinfo endpoint: {exc}") from exc
        finally:
            if close_client:
                await client.aclose()

        if response.status_code != 200:
            raise DocuSignAuthError(
                f"DocuSign userinfo request failed with status {response.status_code}",
                status_code=response.status_code,
            )

        data = response.json()
        accounts: list[dict[str, Any]] = data.get("accounts", [])
        if not accounts:
            raise DocuSignAuthError("DocuSign userinfo returned no accounts.")

        chosen: dict[str, Any] | None = None
        if account_id:
            for acct in accounts:
                if acct.get("account_id") == account_id:
                    chosen = acct
                    break
            if chosen is None:
                raise DocuSignAuthError(
                    f"Requested DocuSign account_id '{account_id}' not found in userinfo."
                )
        else:
            chosen = next((a for a in accounts if a.get("is_default")), accounts[0])

        resolved_account_id = str(chosen["account_id"])
        base_uri = str(chosen["base_uri"]).rstrip("/")
        return AccountInfo(
            account_id=resolved_account_id,
            account_name=chosen.get("account_name"),
            base_uri=base_uri,
            api_base_url=f"{base_uri}/restapi/v2.1/accounts/{resolved_account_id}",
            is_default=bool(chosen.get("is_default", False)),
        )

    async def validate_credentials(
        self, credentials: DocuSignCredentials | None = None
    ) -> CredentialValidationResponse:
        """Validate credentials via token grant + userinfo call without creating a job."""
        auth_server = _normalize_auth_server(
            (credentials.auth_server if credentials and credentials.auth_server else None)
            or self._settings.DOCUSIGN_AUTH_SERVER
        )
        account_id = credentials.account_id if credentials else None
        token = await self.get_access_token(credentials, force_refresh=True)
        account_info = await self.resolve_account_base_url(
            access_token=token,
            auth_server=auth_server,
            account_id=account_id,
        )
        return CredentialValidationResponse(
            valid=True,
            account_id=account_info.account_id,
            account_name=account_info.account_name,
            base_uri=account_info.base_uri,
            api_base_url=account_info.api_base_url,
            auth_server=auth_server,
            message="DocuSign credentials validated successfully.",
        )

    def clear_cache(self) -> None:
        """Clear cached OAuth tokens."""
        self._token_cache.clear()
