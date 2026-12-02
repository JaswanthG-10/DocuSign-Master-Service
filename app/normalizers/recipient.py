"""Recipient normalizer -> recipients table."""

from __future__ import annotations

from typing import Any

from app.normalizers.base import BaseNormalizer, flatten_dict, to_snake_case

_RECIPIENT_LIST_KEYS = (
    "signers",
    "agents",
    "carbonCopies",
    "certifiedDeliveries",
    "editors",
    "inPersonSigners",
    "intermediaries",
    "notaries",
    "seals",
    "witnesses",
)


class RecipientNormalizer(BaseNormalizer):
    """Flattens DocuSign envelope recipient objects into the `recipients` table."""

    table_name = "recipients"

    def normalize(self, records: list[dict[str, Any]]) -> dict[str, list[dict[str, Any]]]:
        rows: list[dict[str, Any]] = []
        for record in records:
            envelope_id = record.get("envelopeId") or record.get("envelope_id")

            # Support both wrapped {"envelopeId": ..., "recipients": {...}} and direct recipient dicts
            recipients_container = record.get("recipients")
            if isinstance(recipients_container, dict):
                for group_key, group_items in recipients_container.items():
                    if not isinstance(group_items, list):
                        continue
                    group_type = to_snake_case(group_key)
                    for item in group_items:
                        if not isinstance(item, dict):
                            continue
                        flat = flatten_dict(item)
                        flat["envelope_id"] = str(envelope_id) if envelope_id is not None else flat.get("envelope_id")
                        flat.setdefault("recipient_type", group_type)
                        rows.append(flat)
                continue

            # Check if record itself is a raw /recipients response with envelope_id attached
            matched_group = False
            for group_key in _RECIPIENT_LIST_KEYS:
                if isinstance(record.get(group_key), list):
                    matched_group = True
                    group_type = to_snake_case(group_key)
                    for item in record[group_key]:
                        if not isinstance(item, dict):
                            continue
                        flat = flatten_dict(item)
                        flat["envelope_id"] = str(envelope_id) if envelope_id is not None else flat.get("envelope_id")
                        flat.setdefault("recipient_type", group_type)
                        rows.append(flat)
            if matched_group:
                continue

            # Already a single recipient dict
            flat = flatten_dict(record)
            flat["envelope_id"] = str(envelope_id) if envelope_id is not None else flat.get("envelope_id")
            rows.append(flat)

        return {self.table_name: rows}
