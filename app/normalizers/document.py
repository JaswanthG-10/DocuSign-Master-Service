"""Document normalizer -> documents table."""

from __future__ import annotations

from typing import Any

from app.normalizers.base import BaseNormalizer, flatten_dict


class DocumentNormalizer(BaseNormalizer):
    """Flattens DocuSign envelope document objects into the `documents` table."""

    table_name = "documents"

    def normalize(self, records: list[dict[str, Any]]) -> dict[str, list[dict[str, Any]]]:
        rows: list[dict[str, Any]] = []
        for record in records:
            envelope_id = record.get("envelopeId") or record.get("envelope_id")

            # Support wrapped {"envelopeId": ..., "documents": {"envelopeDocuments": [...]}}
            docs_container = record.get("documents")
            if isinstance(docs_container, dict):
                doc_list = docs_container.get("envelopeDocuments", [])
                for item in doc_list:
                    if not isinstance(item, dict):
                        continue
                    flat = flatten_dict(item)
                    flat["envelope_id"] = str(envelope_id) if envelope_id is not None else flat.get("envelope_id")
                    rows.append(flat)
                continue

            # Support direct {"envelopeId": ..., "envelopeDocuments": [...]}
            if isinstance(record.get("envelopeDocuments"), list):
                for item in record["envelopeDocuments"]:
                    if not isinstance(item, dict):
                        continue
                    flat = flatten_dict(item)
                    flat["envelope_id"] = str(envelope_id) if envelope_id is not None else flat.get("envelope_id")
                    rows.append(flat)
                continue

            # Single document dict
            flat = flatten_dict(record)
            flat["envelope_id"] = str(envelope_id) if envelope_id is not None else flat.get("envelope_id")
            rows.append(flat)

        return {self.table_name: rows}
