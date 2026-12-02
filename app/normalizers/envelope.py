"""Envelope normalizer -> envelopes table."""

from __future__ import annotations

from typing import Any

from app.normalizers.base import (
    BaseNormalizer,
    clean_scalar,
    flatten_dict,
    parse_utc_datetime,
    to_json_string,
)


class EnvelopeNormalizer(BaseNormalizer):
    """Flattens DocuSign envelope objects into the `envelopes` table.

    Custom fields (`customFields`) are flattened into a JSON string in `custom_fields`.
    """

    table_name = "envelopes"

    def normalize(self, records: list[dict[str, Any]]) -> dict[str, list[dict[str, Any]]]:
        rows: list[dict[str, Any]] = []
        for record in records:
            if not isinstance(record, dict):
                continue
            record_copy = dict(record)
            raw_custom_fields = record_copy.pop("customFields", record_copy.pop("custom_fields", None))

            flat = flatten_dict(record_copy)
            sender = record.get("sender") if isinstance(record.get("sender"), dict) else {}

            envelope_id = clean_scalar(
                flat.get("envelope_id") or record.get("envelopeId") or record.get("envelope_id")
            )
            sender_name = clean_scalar(
                flat.get("sender_name")
                or flat.get("sender_user_name")
                or sender.get("userName")
                or sender.get("name")
            )

            row: dict[str, Any] = {
                **flat,
                "envelope_id": str(envelope_id) if envelope_id is not None else None,
                "status": clean_scalar(flat.get("status")),
                "email_subject": clean_scalar(flat.get("email_subject")),
                "created_date_time": parse_utc_datetime(
                    flat.get("created_date_time") or record.get("createdDateTime")
                ),
                "sent_date_time": parse_utc_datetime(
                    flat.get("sent_date_time") or record.get("sentDateTime")
                ),
                "completed_date_time": parse_utc_datetime(
                    flat.get("completed_date_time") or record.get("completedDateTime")
                ),
                "status_changed_date_time": parse_utc_datetime(
                    flat.get("status_changed_date_time") or record.get("statusChangedDateTime")
                ),
                "sender_user_id": clean_scalar(flat.get("sender_user_id") or sender.get("userId")),
                "sender_email": clean_scalar(flat.get("sender_email") or sender.get("email")),
                "sender_name": str(sender_name) if sender_name is not None else None,
                "custom_fields": to_json_string(raw_custom_fields),
            }
            rows.append(row)
        return {self.table_name: rows}
