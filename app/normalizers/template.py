"""Template normalizer -> templates table."""

from __future__ import annotations

from typing import Any

from app.normalizers.base import (
    BaseNormalizer,
    clean_scalar,
    flatten_dict,
    parse_bool,
    parse_int,
    parse_utc_datetime,
)


class TemplateNormalizer(BaseNormalizer):
    """Flattens DocuSign template objects into the `templates` table."""

    table_name = "templates"

    def normalize(self, records: list[dict[str, Any]]) -> dict[str, list[dict[str, Any]]]:
        rows: list[dict[str, Any]] = []
        for record in records:
            if not isinstance(record, dict):
                continue
            flat = flatten_dict(record)
            owner = record.get("owner") if isinstance(record.get("owner"), dict) else {}

            template_id = clean_scalar(
                flat.get("template_id") or record.get("templateId") or record.get("template_id")
            )
            envelope_id = clean_scalar(
                flat.get("envelope_id") or record.get("envelopeId") or record.get("envelope_id")
            )
            owner_name = clean_scalar(
                flat.get("owner_name")
                or flat.get("owner_user_name")
                or owner.get("userName")
                or owner.get("name")
            )
            raw_page_count = flat.get("page_count") or record.get("pageCount")
            if raw_page_count is None and isinstance(record.get("pages"), list):
                raw_page_count = len(record["pages"])

            row: dict[str, Any] = {
                **flat,
                "template_id": str(template_id) if template_id is not None else None,
                "envelope_id": str(envelope_id) if envelope_id is not None else None,
                "name": clean_scalar(flat.get("name")),
                "description": clean_scalar(flat.get("description")),
                "shared": parse_bool(flat.get("shared") if "shared" in flat else record.get("shared")),
                "created": parse_utc_datetime(flat.get("created") or record.get("created")),
                "last_modified": parse_utc_datetime(
                    flat.get("last_modified") or record.get("lastModified")
                ),
                "owner_user_id": clean_scalar(flat.get("owner_user_id") or owner.get("userId")),
                "owner_email": clean_scalar(flat.get("owner_email") or owner.get("email")),
                "owner_name": str(owner_name) if owner_name is not None else None,
                "page_count": parse_int(raw_page_count),
            }
            rows.append(row)
        return {self.table_name: rows}
