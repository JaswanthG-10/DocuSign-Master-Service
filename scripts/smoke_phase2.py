"""Manual Phase 2 smoke script against a live DocuSign Developer Sandbox (.env).

Authenticates via JWT Grant, resolves the account base URL, fetches one page of
envelopes from the last 30 days, and prints the count and first envelope ID.
Never prints access tokens, private keys, or secrets.
"""

from __future__ import annotations

import asyncio
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from app.clients.docusign_api import DocuSignAPIClient  # noqa: E402
from app.clients.docusign_auth import DocuSignAuthClient  # noqa: E402
from app.config import get_settings  # noqa: E402


async def main() -> None:
    settings = get_settings()
    auth_client = DocuSignAuthClient(settings=settings)
    api_client = DocuSignAPIClient(settings=settings, auth_client=auth_client)

    from_date = datetime.now(UTC) - timedelta(days=30)
    records, next_position = await api_client.list_envelopes(
        from_date=from_date,
        start_position=0,
    )

    print(f"Resolved Account ID : {api_client.account_id}")
    print(f"Envelope count      : {len(records)}")
    print(f"Next position       : {next_position}")
    if records:
        first_id = records[0].get("envelopeId") or records[0].get("envelope_id")
        print(f"First envelope ID   : {first_id}")
    else:
        print("First envelope ID   : <none in last 30 days>")


if __name__ == "__main__":
    asyncio.run(main())
