"""CLI helper to sign and send an HMAC-SHA256 request using the Coordinator key from .env."""

from __future__ import annotations

import argparse
import hashlib
import hmac
import sys
import time
import uuid
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

import httpx  # noqa: E402

from app.config import get_settings  # noqa: E402


def sign_request(
    secret: str,
    client_id: str,
    method: str,
    path: str,
    body: bytes,
    include_query_string: bool = False,
) -> dict[str, str]:
    """Build X-DS-* HMAC headers matching app/security/hmac_auth.py canonical format."""
    canonical_path = path if include_query_string else path.split("?", 1)[0]
    timestamp = str(int(time.time()))
    nonce = uuid.uuid4().hex
    body_hash = hashlib.sha256(body).hexdigest()
    canonical = f"{method.upper()}\n{canonical_path}\n{timestamp}\n{nonce}\n{body_hash}"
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


def _default_coordinator_client_id(client_config: dict[str, object]) -> str:
    for cid, entry in client_config.items():
        if entry == "coordinator" or (
            isinstance(entry, dict) and entry.get("role") == "coordinator"
        ):
            return str(cid)
    return "coordinator-1"


def main() -> None:
    settings = get_settings()
    default_client_id = _default_coordinator_client_id(settings.HMAC_CLIENT_CONFIG)

    parser = argparse.ArgumentParser(
        description="Sign and send an HTTP request using the Coordinator key from .env."
    )
    parser.add_argument("method", nargs="?", default="GET", help="HTTP method (GET, POST, DELETE)")
    parser.add_argument("path", nargs="?", help="Request path (e.g. /api/scan/list)")
    parser.add_argument("body", nargs="?", default="", help="Optional JSON body string")
    parser.add_argument("--base-url", default="http://localhost:8000")
    parser.add_argument("--method", dest="method_flag", default=None)
    parser.add_argument("--path", dest="path_flag", default=None)
    parser.add_argument("--body", dest="body_flag", default=None)
    parser.add_argument(
        "--body-file",
        dest="body_file",
        default=None,
        help="Path to a JSON file to send as request body (avoids shell quoting issues).",
    )
    parser.add_argument("--client-id", default=default_client_id)
    parser.add_argument("--secret", default=settings.HMAC_SECRET_KEY_CORE)
    args = parser.parse_args()

    method = (args.method_flag or args.method).upper()
    path = args.path_flag or args.path

    if args.body_file:
        body_bytes = Path(args.body_file).read_bytes()
    else:
        body_str = args.body_flag if args.body_flag is not None else args.body
        body_bytes = body_str.encode("utf-8") if body_str else b""

    if not path:
        parser.error("A request path is required (e.g. /api/scan/list).")
    if not args.secret:
        print(
            "Error: HMAC_SECRET_KEY_CORE is not set in .env and --secret was not provided.",
            file=sys.stderr,
        )
        sys.exit(1)

    headers = sign_request(
        secret=args.secret,
        client_id=args.client_id,
        method=method,
        path=path,
        body=body_bytes,
        include_query_string=settings.HMAC_INCLUDE_QUERY_STRING,
    )
    if body_bytes:
        headers["Content-Type"] = "application/json"

    resp = httpx.request(
        method,
        f"{args.base_url.rstrip('/')}{path}",
        content=body_bytes if body_bytes else None,
        headers=headers,
        timeout=30.0,
    )
    print(f"HTTP {resp.status_code}")
    print(resp.text)


if __name__ == "__main__":
    main()
