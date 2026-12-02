"""HMAC-SHA256 request authentication with dual roles, timestamp freshness, and replay protection."""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from fastapi import Depends, HTTPException, Request, status

from app.config import Settings, get_settings
from app.services.audit_service import AuditService

HEADER_SIGNATURE = "X-DS-Signature"
HEADER_TIMESTAMP = "X-DS-Timestamp"
HEADER_CLIENT_ID = "X-DS-Client-ID"
HEADER_NONCE = "X-DS-Nonce"

ROLE_COORDINATOR = "coordinator"
ROLE_ENGINEER = "engineer"


@dataclass(frozen=True)
class AuthenticatedClient:
    """Identity of the authenticated caller attached to the request."""

    client_id: str
    role: str


class NonceStore:
    """In-memory TTL store to reject replayed nonces within the signature freshness window.

    Note: In-memory storage assumes a single worker/task deployment; multi-instance
    deployments require a shared store (e.g., PostgreSQL or Redis).
    """

    def __init__(self) -> None:
        self._seen: dict[tuple[str, str], float] = {}
        self._lock = asyncio.Lock()

    async def check_and_record(self, client_id: str, nonce: str, ttl_seconds: int) -> bool:
        """Return True if nonce is fresh and recorded; False if it was already seen."""
        now = time.time()
        key = (client_id, nonce)
        async with self._lock:
            expired = [k for k, exp in self._seen.items() if exp <= now]
            for k in expired:
                self._seen.pop(k, None)
            if key in self._seen:
                return False
            self._seen[key] = now + max(1, ttl_seconds)
            return True

    async def clear(self) -> None:
        """Clear all recorded nonces (useful in tests)."""
        async with self._lock:
            self._seen.clear()


_default_nonce_store = NonceStore()


def get_nonce_store(request: Request) -> NonceStore:
    """Retrieve NonceStore from app.state if initialized, else module fallback."""
    store = getattr(request.app.state, "nonce_store", None)
    return store if isinstance(store, NonceStore) else _default_nonce_store


def _get_audit_service(request: Request) -> AuditService:
    svc = getattr(request.app.state, "audit_service", None)
    return svc if isinstance(svc, AuditService) else AuditService()


def _get_settings_from_request(request: Request) -> Settings:
    cfg = getattr(request.app.state, "settings", None)
    return cfg if isinstance(cfg, Settings) else get_settings()


def build_canonical_string(
    method: str,
    path: str,
    timestamp: str,
    nonce: str,
    body: bytes,
) -> str:
    """Construct canonical string: METHOD\\nPATH\\nTIMESTAMP\\nNONCE\\nSHA256(BODY).

    PATH is the URL path excluding query string (matching Starlette's request.url.path).
    """
    body_hash = hashlib.sha256(body).hexdigest()
    return f"{method.upper()}\n{path}\n{timestamp}\n{nonce}\n{body_hash}"


def compute_hmac_signature(
    secret: str,
    method: str,
    path: str,
    timestamp: str,
    nonce: str,
    body: bytes,
) -> str:
    """Compute hex-encoded HMAC-SHA256 signature over the canonical string."""
    canonical = build_canonical_string(method, path, timestamp, nonce, body)
    return hmac.new(
        secret.encode("utf-8"),
        canonical.encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()


def sign_hmac_headers(
    secret: str,
    client_id: str,
    method: str,
    path: str,
    body: bytes = b"",
    timestamp: str | None = None,
    nonce: str | None = None,
    include_query_string: bool = False,
) -> dict[str, str]:
    """Helper for callers/tests to generate valid X-DS-* HMAC headers."""
    import uuid

    canonical_path = path if include_query_string else path.split("?", 1)[0]
    ts = timestamp if timestamp is not None else str(int(time.time()))
    nc = nonce if nonce is not None else uuid.uuid4().hex
    sig = compute_hmac_signature(secret, method, canonical_path, ts, nc, body)
    return {
        HEADER_SIGNATURE: sig,
        HEADER_TIMESTAMP: ts,
        HEADER_CLIENT_ID: client_id,
        HEADER_NONCE: nc,
    }


def _parse_timestamp(raw_ts: str) -> float | None:
    stripped = raw_ts.strip()
    try:
        return float(stripped)
    except ValueError:
        pass
    try:
        iso = stripped[:-1] + "+00:00" if stripped.endswith("Z") else stripped
        dt = datetime.fromisoformat(iso)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=UTC)
        return dt.timestamp()
    except ValueError:
        return None


def _resolve_client_role_and_secret(
    client_id: str, settings: Settings
) -> tuple[str, str] | None:
    """Resolve (role, secret) for client_id via HMAC_CLIENT_CONFIG. Returns None if unknown."""
    config_entry: Any = settings.HMAC_CLIENT_CONFIG.get(client_id)
    if config_entry is None:
        return None

    if isinstance(config_entry, dict):
        role = str(config_entry.get("role", ROLE_COORDINATOR)).lower()
        explicit_secret = config_entry.get("secret")
        if explicit_secret:
            return role, str(explicit_secret)
    elif isinstance(config_entry, str):
        role = config_entry.lower()
    else:
        return None

    if role == ROLE_ENGINEER and settings.HMAC_SECRET_KEY_ENGINEER:
        return ROLE_ENGINEER, settings.HMAC_SECRET_KEY_ENGINEER
    if role == ROLE_COORDINATOR and settings.HMAC_SECRET_KEY_CORE:
        return ROLE_COORDINATOR, settings.HMAC_SECRET_KEY_CORE
    return None


async def hmac_auth_required(
    request: Request,
    nonce_store: NonceStore = Depends(get_nonce_store),
) -> AuthenticatedClient:
    """FastAPI dependency enforcing HMAC-SHA256 authentication and role authorization."""
    settings = _get_settings_from_request(request)
    audit = _get_audit_service(request)

    method = request.method.upper()
    if settings.HMAC_INCLUDE_QUERY_STRING and request.url.query:
        path = f"{request.url.path}?{request.url.query}"
    else:
        path = request.url.path
    client_ip = request.client.host if request.client else None

    def _log_auth(
        outcome: str,
        status_code: int,
        client_id: str | None = None,
        role: str | None = None,
        severity: str = "INFO",
        error_detail: str | None = None,
    ) -> None:
        audit.write_audit(
            event_category="security",
            event_type="hmac_auth",
            actor_client_id=client_id,
            actor_role=role,
            http_method=method,
            endpoint=path,
            request_ip=client_ip,
            status_code=status_code,
            outcome=outcome,
            severity=severity,
            error_detail=error_detail,
        )

    if not settings.HMAC_ENABLED:
        _log_auth("success", 200, client_id="hmac-disabled", role=ROLE_COORDINATOR)
        return AuthenticatedClient(client_id="hmac-disabled", role=ROLE_COORDINATOR)

    signature = request.headers.get(HEADER_SIGNATURE)
    timestamp_raw = request.headers.get(HEADER_TIMESTAMP)
    client_id = request.headers.get(HEADER_CLIENT_ID)
    nonce = request.headers.get(HEADER_NONCE)

    missing = [
        h
        for h, v in (
            (HEADER_SIGNATURE, signature),
            (HEADER_TIMESTAMP, timestamp_raw),
            (HEADER_CLIENT_ID, client_id),
            (HEADER_NONCE, nonce),
        )
        if not v
    ]
    if missing:
        detail = f"Missing required HMAC header(s): {', '.join(missing)}"
        _log_auth("missing_header", 401, client_id=client_id, severity="WARNING", error_detail=detail)
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail=detail)

    assert signature is not None and timestamp_raw is not None and client_id is not None and nonce is not None

    ts = _parse_timestamp(timestamp_raw)
    if ts is None:
        detail = "Invalid X-DS-Timestamp header."
        _log_auth("expired_timestamp", 401, client_id=client_id, severity="WARNING", error_detail=detail)
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail=detail)

    delta = time.time() - ts
    if abs(delta) > settings.HMAC_SIGNATURE_MAX_AGE:
        detail = (
            "HMAC request timestamp is too far in the future."
            if delta < 0
            else "HMAC request timestamp expired."
        )
        _log_auth("expired_timestamp", 401, client_id=client_id, severity="WARNING", error_detail=detail)
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail=detail)

    resolved = _resolve_client_role_and_secret(client_id, settings)
    if resolved is None:
        detail = f"Unknown HMAC client ID: {client_id}"
        _log_auth("unknown_client", 401, client_id=client_id, severity="WARNING", error_detail=detail)
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail=detail)

    role, secret = resolved
    body = await request.body()

    provided_sig = signature.strip().lower()
    if provided_sig.startswith("sha256="):
        provided_sig = provided_sig.removeprefix("sha256=")

    expected_sig = compute_hmac_signature(
        secret=secret,
        method=method,
        path=path,
        timestamp=timestamp_raw,
        nonce=nonce,
        body=body,
    )
    if not hmac.compare_digest(provided_sig, expected_sig):
        detail = "Invalid HMAC signature."
        _log_auth(
            "invalid_signature",
            401,
            client_id=client_id,
            role=role,
            severity="WARNING",
            error_detail=detail,
        )
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail=detail)

    is_fresh_nonce = await nonce_store.check_and_record(
        client_id=client_id,
        nonce=nonce,
        ttl_seconds=settings.HMAC_SIGNATURE_MAX_AGE,
    )
    if not is_fresh_nonce:
        detail = "Replay detected: nonce already used."
        _log_auth(
            "replay",
            401,
            client_id=client_id,
            role=role,
            severity="WARNING",
            error_detail=detail,
        )
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail=detail)

    if role == ROLE_ENGINEER and method != "GET":
        detail = "Engineer read-only key is restricted to GET requests."
        _log_auth(
            "unauthorized_role",
            403,
            client_id=client_id,
            role=role,
            severity="WARNING",
            error_detail=detail,
        )
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail=detail)

    _log_auth("success", 200, client_id=client_id, role=role, severity="INFO")
    return AuthenticatedClient(client_id=client_id, role=role)
