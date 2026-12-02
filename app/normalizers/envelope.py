"""Envelope normalizer -> envelopes table."""

from __future__ import annotations

from typing import Any

from app.normalizers.base import BaseNormalizer, flatten_dict


class EnvelopeNormalizer(BaseNormalizer):
    """Flattens DocuSign envelope objects into the `envelopes` table."""

    table_name = "envelopes"

    def normalize(self, records: list[dict[str, Any]]) -> dict[str, list[dict[str, Any]]]:
        rows: list[dict[str, Any]] = []
        for record in records:
            flat = flatten_dict(record)
            envelope_id = flat.get("envelope_id") or record.get("envelopeId") or record.get("envelope_id")
            flat["envelope_id"] = str(envelope_id) if envelope_id is not None else None
            rows.append(flat)
        return {self.table_name: rows}
