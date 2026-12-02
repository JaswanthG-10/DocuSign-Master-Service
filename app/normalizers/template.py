"""Template normalizer -> templates table."""

from __future__ import annotations

from typing import Any

from app.normalizers.base import BaseNormalizer, flatten_dict


class TemplateNormalizer(BaseNormalizer):
    """Flattens DocuSign template objects into the `templates` table."""

    table_name = "templates"

    def normalize(self, records: list[dict[str, Any]]) -> dict[str, list[dict[str, Any]]]:
        rows: list[dict[str, Any]] = []
        for record in records:
            flat = flatten_dict(record)
            template_id = flat.get("template_id") or record.get("templateId") or record.get("template_id")
            flat["template_id"] = str(template_id) if template_id is not None else None
            envelope_id = flat.get("envelope_id") or record.get("envelopeId") or record.get("envelope_id")
            flat["envelope_id"] = str(envelope_id) if envelope_id is not None else None
            rows.append(flat)
        return {self.table_name: rows}
