"""Utility script to send an HMAC-signed HTTP request to docusign-master-service."""

from __future__ import annotations

import argparse
import hashlib
import hmac
import time
import uuid

import httpx


def sign_request(
    secret: str,
    client_id: str,
    method: str,
    path: str,
    body: bytes,
) -> dict[str, str]:
    timestamp = str(int(time.time()))
    nonce = uuid.uuid4().hex
    body_hash = hashlib.sha256(body).hexdigest()
    canonical = f"{method.upper()}\n{path}\n{timestamp}\n{nonce}\n{body_hash}"
    signature = hmac.new(
        secret.encode("utf-8"),
        canonical.encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()
    return {
        "X-DS-Signature": signature,
        "X-DS-Timestamp": timestamp,
        "X-DS-Client-ID": client_id,
        "X-DS-Nonce": nonce,
    }


def main() -> None:
    parser = argparse.ArgumentParser(description="Send an HMAC-signed request.")
    parser.add_argument("--base-url", default="http://localhost:8000")
    parser.add_argument("--method", default="GET")
    parser.add_argument("--path", required=True, help="Request path, e.g. /api/scan/list")
    parser.add_argument("--body", default="", help="JSON body string")
    parser.add_argument("--client-id", default="coordinator-1")
    parser.add_argument("--secret", required=True, help="HMAC secret key")
    args = parser.parse_args()

    body_bytes = args.body.encode("utf-8") if args.body else b""
    headers = sign_request(args.secret, args.client_id, args.method, args.path, body_bytes)
    if body_bytes:
        headers["Content-Type"] = "application/json"

    resp = httpx.request(
        args.method.upper(),
        f"{args.base_url.rstrip('/')}{args.path}",
        content=body_bytes if body_bytes else None,
        headers=headers,
        timeout=30.0,
    )
    print(f"HTTP {resp.status_code}")
    print(resp.text)


if __name__ == "__main__":
    main()
