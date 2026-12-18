from __future__ import annotations

import hashlib
import io
from typing import Any

from app.materials.data_plane.parsing.base import ParsedDocumentResult
from app.materials.data_plane.parsing.integrity import ParseValidationError

PARSER_VERSION = "pdf-ir/1.0"


def parse_pdf_bytes(
    raw_bytes: bytes,
    *,
    filename: str,
    content_type: str,
    source_material_id: str = "",
    options: dict[str, Any] | None = None,
) -> ParsedDocumentResult:
    try:
        from pypdf import PdfReader
    except ImportError as exc:
        raise ParseValidationError("PDF_PARSER_UNAVAILABLE", "pypdf dependency is not installed", status_code=500) from exc

    try:
        reader = PdfReader(io.BytesIO(raw_bytes))
    except Exception as exc:
        raise ParseValidationError("PDF_MALFORMED_DOCUMENT", "Uploaded file is not a valid PDF") from exc

    if getattr(reader, "is_encrypted", False):
        raise ParseValidationError("PDF_ENCRYPTED_UNSUPPORTED", "Encrypted PDFs are not supported")

    sha256 = hashlib.sha256(raw_bytes).hexdigest()
    document_id = "doc_" + sha256[:16]
    fname = filename or "document.pdf"
    units: list[dict[str, Any]] = []
    units_index: list[dict[str, Any]] = []
    outline: list[dict[str, Any]] = []
    section_unit_map: dict[str, list[str]] = {}
    warnings: list[dict[str, Any]] = []

    empty_pages = 0
    for page_num, page in enumerate(reader.pages, 1):
        try:
            page_text = (page.extract_text() or "").strip()
        except Exception:
            page_text = ""
        if not page_text:
            empty_pages += 1
        idx = len(units)
        uid = f"U{idx + 1:05d}"
        sec_id = f"SEC{page_num:04d}"
        source_ref = f"page:{page_num}"
        tagged = f"[{fname}#{source_ref}]\n{page_text}" if page_text else f"[{fname}#{source_ref}]\n(empty text layer)"
        units.append(
            {
                "unit_id": uid,
                "unit_index": idx,
                "kind": "page",
                "scope": "body",
                "source_ref": source_ref,
                "section_id": sec_id,
                "section_path": [f"Page {page_num}"],
                "heading_level": 1,
                "text": tagged,
                "char_count": len(tagged),
            }
        )
        section_unit_map[sec_id] = [uid]
        outline.append(
            {
                "section_id": sec_id,
                "title": f"Page {page_num}",
                "level": 1,
                "start_unit_index": idx,
                "end_unit_index": idx,
            }
        )
        units_index.append(
            {
                "unit_id": uid,
                "unit_index": idx,
                "kind": "page",
                "scope": "body",
                "source_ref": source_ref,
                "section_id": sec_id,
                "char_count": len(tagged),
            }
        )

    if empty_pages:
        warnings.append({"code": "PDF_PAGES_WITHOUT_TEXT_LAYER", "count": empty_pages})

    total_chars = sum(int(u.get("char_count") or 0) for u in units)
    manifest = {
        "schema_version": "relay-material-manifest/1",
        "parser_version": PARSER_VERSION,
        "document_id": document_id,
        "source_material_id": source_material_id,
        "filename": fname,
        "content_type": content_type,
        "source_sha256": sha256,
        "stats": {
            "page_count": len(reader.pages),
            "unit_count": len(units),
            "total_chars": total_chars,
            "visual_count": 0,
            "table_count": 0,
        },
        "outline": outline,
        "tables_index": [],
        "visuals_index": [],
        "units_index": units_index,
        "warnings": warnings,
    }
    ir_structure = {
        "schema_version": "relay-ir-structure/1",
        "document_id": document_id,
        "outline": outline,
        "section_unit_map": section_unit_map,
    }
    return ParsedDocumentResult(
        parser_version=PARSER_VERSION,
        manifest=manifest,
        ir_sequence_lines=units,
        ir_structure=ir_structure,
        derived_visuals=[],
    )
