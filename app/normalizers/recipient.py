"""Recipient normalizer -> recipients table."""

from __future__ import annotations

from typing import Any

from app.normalizers.base import (
    BaseNormalizer,
    clean_scalar,
    flatten_dict,
    parse_int,
    parse_utc_datetime,
    to_snake_case,
)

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


def _normalize_single_recipient(
    item: dict[str, Any],
    envelope_id: str | None,
    default_type: str | None = None,
) -> dict[str, Any]:
    flat = flatten_dict(item)
    resolved_eid = clean_scalar(envelope_id or flat.get("envelope_id"))
    rec_id = clean_scalar(
        flat.get("recipient_id") or item.get("recipientId") or item.get("recipientIdGuid")
    )
    rec_type = clean_scalar(flat.get("recipient_type") or item.get("recipientType") or default_type)
    return {
        **flat,
        "envelope_id": str(resolved_eid) if resolved_eid is not None else None,
        "recipient_id": str(rec_id) if rec_id is not None else None,
        "recipient_type": str(rec_type) if rec_type is not None else None,
        "name": clean_scalar(flat.get("name")),
        "email": clean_scalar(flat.get("email")),
        "role_name": clean_scalar(flat.get("role_name") or item.get("roleName")),
        "routing_order": parse_int(flat.get("routing_order") or item.get("routingOrder")),
        "status": clean_scalar(flat.get("status")),
        "sent_date_time": parse_utc_datetime(
            flat.get("sent_date_time") or item.get("sentDateTime")
        ),
        "delivered_date_time": parse_utc_datetime(
            flat.get("delivered_date_time") or item.get("deliveredDateTime")
        ),
        "signed_date_time": parse_utc_datetime(
            flat.get("signed_date_time") or item.get("signedDateTime")
        ),
        "declined_date_time": parse_utc_datetime(
            flat.get("declined_date_time") or item.get("declinedDateTime")
        ),
    }


class RecipientNormalizer(BaseNormalizer):
    """Flattens DocuSign envelope recipient objects into the `recipients` table."""

    table_name = "recipients"

    def normalize(self, records: list[dict[str, Any]]) -> dict[str, list[dict[str, Any]]]:
        rows: list[dict[str, Any]] = []
        for record in records:
            if not isinstance(record, dict):
                continue
            raw_eid = clean_scalar(record.get("envelopeId") or record.get("envelope_id"))
            envelope_id = str(raw_eid) if raw_eid is not None else None

            # Support wrapped {"envelopeId": ..., "recipients": {...}}
            recipients_container = record.get("recipients")
            if isinstance(recipients_container, dict):
                for group_key, group_items in recipients_container.items():
                    if not isinstance(group_items, list):
                        continue
                    group_type = to_snake_case(group_key)
                    for item in group_items:
                        if isinstance(item, dict):
                            rows.append(
                                _normalize_single_recipient(item, envelope_id, default_type=group_type)
                            )
                continue

            # Support raw /recipients response with envelope_id attached
            matched_group = False
            for group_key in _RECIPIENT_LIST_KEYS:
                if isinstance(record.get(group_key), list):
                    matched_group = True
                    group_type = to_snake_case(group_key)
                    for item in record[group_key]:
                        if isinstance(item, dict):
                            rows.append(
                                _normalize_single_recipient(item, envelope_id, default_type=group_type)
                            )
            if matched_group:
                continue

            # Direct single recipient dict
            rows.append(_normalize_single_recipient(record, envelope_id))

        return {self.table_name: rows}
