"""Document normalizer -> documents table."""

from __future__ import annotations

from typing import Any

from app.normalizers.base import (
    BaseNormalizer,
    clean_scalar,
    flatten_dict,
    parse_int,
    to_json_string,
)


def _normalize_single_document(
    item: dict[str, Any],
    envelope_id: str | None,
) -> dict[str, Any]:
    item_copy = dict(item)
    raw_pages = item_copy.pop("pages", None)
    flat = flatten_dict(item_copy)
    resolved_eid = clean_scalar(envelope_id or flat.get("envelope_id"))
    doc_id = clean_scalar(flat.get("document_id") or item.get("documentId"))
    return {
        **flat,
        "envelope_id": str(resolved_eid) if resolved_eid is not None else None,
        "document_id": str(doc_id) if doc_id is not None else None,
        "name": clean_scalar(flat.get("name")),
        "type": clean_scalar(flat.get("type")),
        "order": parse_int(flat.get("order") or item.get("order")),
        "pages": to_json_string(raw_pages),
    }


class DocumentNormalizer(BaseNormalizer):
    """Flattens DocuSign envelope document metadata into the `documents` table."""

    table_name = "documents"

    def normalize(self, records: list[dict[str, Any]]) -> dict[str, list[dict[str, Any]]]:
        rows: list[dict[str, Any]] = []
        for record in records:
            if not isinstance(record, dict):
                continue
            raw_eid = clean_scalar(record.get("envelopeId") or record.get("envelope_id"))
            envelope_id = str(raw_eid) if raw_eid is not None else None

            docs_container = record.get("documents")
            if isinstance(docs_container, dict):
                for item in docs_container.get("envelopeDocuments", []):
                    if isinstance(item, dict):
                        rows.append(_normalize_single_document(item, envelope_id))
                continue

            if isinstance(record.get("envelopeDocuments"), list):
                for item in record["envelopeDocuments"]:
                    if isinstance(item, dict):
                        rows.append(_normalize_single_document(item, envelope_id))
                continue

            rows.append(_normalize_single_document(record, envelope_id))

        return {self.table_name: rows}
