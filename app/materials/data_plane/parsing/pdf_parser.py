from __future__ import annotations

import hashlib
import io
import re
from typing import Any

from app.materials.data_plane.parsing.base import ParsedDocumentResult
from app.materials.data_plane.parsing.integrity import (
    ParseValidationError,
    build_head_tail_previews,
    compute_ir_integrity,
)

PARSER_VERSION = "pdf-ir/1.1"
_PARA_SPLIT_RE = re.compile(r"\n{2,}")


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

    opts = dict(options or {})
    preview_max_chars = max(0, min(int(opts.get("preview_max_chars") if opts.get("preview_max_chars") is not None else 2000), 4000))
    sha256 = hashlib.sha256(raw_bytes).hexdigest()
    document_id = "doc_" + sha256[:16]
    fname = filename or "document.pdf"
    units: list[dict[str, Any]] = []
    units_index: list[dict[str, Any]] = []
    outline: list[dict[str, Any]] = []
    section_unit_map: dict[str, list[str]] = {}
    warnings: list[dict[str, Any]] = []
    unavailable_objects: list[dict[str, Any]] = []

    scanned_pages = 0
    embedded_images = 0
    block_counter = 0

    for page_num, page in enumerate(reader.pages, 1):
        try:
            embedded_images += len(getattr(page, "images", ()) or ())
        except Exception:
            pass
        sec_id = f"SEC{page_num:04d}"
        start_idx = len(units)
        try:
            page_text = (page.extract_text() or "").strip()
        except Exception as exc:
            warnings.append(
                {
                    "code": "PDF_PAGE_EXTRACT_FAILED",
                    "page": page_num,
                    "message": f"Failed to extract text from page {page_num}: {exc}",
                }
            )
            unavailable_objects.append({"page": page_num, "reason": "PDF_PAGE_EXTRACT_FAILED"})
            page_text = ""

        if not page_text:
            scanned_pages += 1
            warnings.append(
                {
                    "code": "PDF_SCANNED_PAGE_DETECTED",
                    "page": page_num,
                    "message": f"Page {page_num} contains no extractable text layer (scanned or image-only).",
                }
            )
            block_counter += 1
            bid = f"B{block_counter:05d}"
            uid = f"U{len(units) + 1:05d}"
            tagged = f"[{fname}#{bid} page:{page_num}]\n(empty text layer)"
            units.append(
                {
                    "unit_id": uid,
                    "unit_index": len(units),
                    "kind": "paragraph",
                    "scope": "body",
                    "source_ref": bid,
                    "locator": {"page_hint": page_num},
                    "section_id": sec_id,
                    "section_path": [f"Page {page_num}"],
                    "heading_level": 1,
                    "text": tagged,
                    "char_count": len(tagged),
                }
            )
            section_unit_map.setdefault(sec_id, []).append(uid)
            units_index.append(
                {
                    "unit_id": uid,
                    "unit_index": units[-1]["unit_index"],
                    "kind": "paragraph",
                    "scope": "body",
                    "source_ref": bid,
                    "section_id": sec_id,
                    "char_count": len(tagged),
                }
            )
        else:
            paragraphs = [p.strip() for p in _PARA_SPLIT_RE.split(page_text) if p.strip()] or [page_text]
            for para in paragraphs:
                block_counter += 1
                bid = f"B{block_counter:05d}"
                idx = len(units)
                uid = f"U{idx + 1:05d}"
                tagged = f"[{fname}#{bid} page:{page_num}]\n{para}"
                units.append(
                    {
                        "unit_id": uid,
                        "unit_index": idx,
                        "kind": "paragraph",
                        "scope": "body",
                        "source_ref": bid,
                        "locator": {"page_hint": page_num},
                        "section_id": sec_id,
                        "section_path": [f"Page {page_num}"],
                        "heading_level": 1,
                        "text": tagged,
                        "char_count": len(tagged),
                    }
                )
                section_unit_map.setdefault(sec_id, []).append(uid)
                units_index.append(
                    {
                        "unit_id": uid,
                        "unit_index": idx,
                        "kind": "paragraph",
                        "scope": "body",
                        "source_ref": bid,
                        "section_id": sec_id,
                        "char_count": len(tagged),
                    }
                )

        outline.append(
            {
                "section_id": sec_id,
                "title": f"Page {page_num}",
                "level": 1,
                "start_unit_index": start_idx,
                "end_unit_index": max(start_idx, len(units) - 1),
            }
        )

    completeness = {
        "text": {
            "support": "partial" if (scanned_pages or unavailable_objects) else "best_effort",
            "detected_count": len(units),
            "status": "partial" if (scanned_pages or unavailable_objects) else ("complete" if units else "not_present"),
        },
        "scanned_pages": {
            "support": "detected_only",
            "detected_count": scanned_pages,
            "status": "detected_only" if scanned_pages else "not_present",
        },
        "embedded_images": {
            "support": "detected_only",
            "detected_count": embedded_images,
            "status": "detected_only" if embedded_images else "not_present",
        },
        "pdf_tables": {
            "support": "detected_only",
            "detected_count": 0,
            "status": "not_present",
        },
    }
    integrity = compute_ir_integrity(
        units,
        completeness=completeness,
        unavailable_objects=unavailable_objects,
    )
    head_preview, tail_preview = build_head_tail_previews(units, preview_max_chars=preview_max_chars)
    total_chars = sum(int(u.get("char_count") or 0) for u in units)
    manifest = {
        "schema_version": "relay-material-manifest/1",
        "parser_version": PARSER_VERSION,
        "document_id": document_id,
        "source_material_id": source_material_id,
        "filename": fname,
        "content_type": content_type,
        "source_sha256": sha256,
        "char_count": total_chars,
        "estimated_tokens": max(1, total_chars // 2),
        "head_preview": head_preview,
        "tail_preview": tail_preview,
        "stats": {
            "page_count": len(reader.pages),
            "unit_count": len(units),
            "total_chars": total_chars,
            "visual_count": 0,
            "table_count": 0,
        },
        "completeness": completeness,
        "integrity": integrity,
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
