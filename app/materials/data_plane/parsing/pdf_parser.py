from __future__ import annotations

import hashlib
import io
import re
from typing import Any

from app.materials.data_plane.naming import format_source_ref
from app.materials.data_plane.parsing.base import DerivedVisualPayload, ParsedDocumentResult
from app.materials.data_plane.parsing.chart_renderer import bytes_sha256, image_dimensions_or_normalize
from app.materials.data_plane.parsing.integrity import (
    ParseValidationError,
    build_head_tail_previews,
    compute_ir_integrity,
)

PARSER_VERSION = "pdf-ir/1.3"
_PARA_SPLIT_RE = re.compile(r"\n{2,}")
_DEFAULT_MAX_PDF_PAGES = 2000


def _table_rows_to_markdown(rows: list[list[str]]) -> str:
    if not rows:
        return ""
    width = max(len(r) for r in rows)
    padded = [r + [""] * (width - len(r)) for r in rows]

    def _esc(val: Any) -> str:
        return str(val or "").replace("|", "\\|").replace("\n", "<br>").strip()

    lines = ["| " + " | ".join(_esc(x) for x in padded[0]) + " |"]
    lines.append("| " + " | ".join("---" for _ in range(width)) + " |")
    lines.extend("| " + " | ".join(_esc(x) for x in row) + " |" for row in padded[1:])
    return "\n".join(lines)


def _parse_pdf_with_pymupdf(
    raw_bytes: bytes,
    *,
    filename: str,
    content_type: str,
    source_material_id: str,
    opts: dict[str, Any],
) -> ParsedDocumentResult | None:
    try:
        import fitz  # type: ignore[import-not-found]
    except ImportError:
        return None

    preview_max_chars = (
        2000
        if opts.get("preview_max_chars") is None
        else max(0, min(int(opts["preview_max_chars"]), 4000))
    )
    max_pages = max(1, int(opts.get("max_pdf_pages") or _DEFAULT_MAX_PDF_PAGES))
    max_visuals = max(0, int(opts.get("max_visuals_per_source") or 0))
    min_image_px = max(1, int(opts.get("min_image_px") or 32))
    sha256 = hashlib.sha256(raw_bytes).hexdigest()
    document_id = "doc_" + sha256[:16]
    fname = filename or "document.pdf"

    try:
        doc = fitz.open(stream=raw_bytes, filetype="pdf")
    except Exception as exc:
        raise ParseValidationError("PDF_MALFORMED_DOCUMENT", "Uploaded file is not a valid PDF") from exc

    try:
        if getattr(doc, "is_encrypted", False):
            raise ParseValidationError("PDF_ENCRYPTED_UNSUPPORTED", "Encrypted PDFs are not supported")
        if len(doc) > max_pages:
            raise ParseValidationError(
                "PDF_PAGE_LIMIT_EXCEEDED",
                f"PDF page count ({len(doc)}) exceeds limit ({max_pages})",
                status_code=413,
            )

        units: list[dict[str, Any]] = []
        units_index: list[dict[str, Any]] = []
        tables_index: list[dict[str, Any]] = []
        visuals_index: list[dict[str, Any]] = []
        derived_visuals: list[DerivedVisualPayload] = []
        outline: list[dict[str, Any]] = []
        section_unit_map: dict[str, list[str]] = {}
        warnings: list[dict[str, Any]] = []
        unavailable_objects: list[dict[str, Any]] = []
        seen_image_xrefs: set[int] = set()
        scanned_pages = 0
        embedded_images = 0
        table_count = 0
        block_counter = 0
        asset_counter = 0

        for page_num, page in enumerate(doc, 1):
            sec_id = f"SEC{page_num:04d}"
            start_idx = len(units)
            page_text = (page.get_text("text") or "").strip()
            page_anchor_bid = f"B{block_counter + 1:05d}"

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
                sref = format_source_ref(fname, bid)
                units.append(
                    {
                        "unit_id": uid,
                        "unit_index": len(units),
                        "kind": "paragraph",
                        "scope": "body",
                        "source_ref": sref,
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
                    {"unit_id": uid, "unit_index": units[-1]["unit_index"], "kind": "paragraph", "scope": "body", "source_ref": sref, "section_id": sec_id, "char_count": len(tagged)}
                )
            else:
                for para in [p.strip() for p in _PARA_SPLIT_RE.split(page_text) if p.strip()] or [page_text]:
                    block_counter += 1
                    bid = f"B{block_counter:05d}"
                    page_anchor_bid = bid
                    idx = len(units)
                    uid = f"U{idx + 1:05d}"
                    tagged = f"[{fname}#{bid} page:{page_num}]\n{para}"
                    sref = format_source_ref(fname, bid)
                    units.append(
                        {
                            "unit_id": uid,
                            "unit_index": idx,
                            "kind": "paragraph",
                            "scope": "body",
                            "source_ref": sref,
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
                        {"unit_id": uid, "unit_index": idx, "kind": "paragraph", "scope": "body", "source_ref": sref, "section_id": sec_id, "char_count": len(tagged)}
                    )

            # Extract structured tables when supported by the installed PyMuPDF version.
            if hasattr(page, "find_tables"):
                try:
                    found_tables = page.find_tables()
                    for tbl in getattr(found_tables, "tables", ()) or ():
                        rows = tbl.extract() or []
                        if not rows:
                            continue
                        norm_rows = [[str(c or "") for c in r] for r in rows]
                        table_count += 1
                        tid = f"TBL{table_count:04d}"
                        idx = len(units)
                        uid = f"U{idx + 1:05d}"
                        md = _table_rows_to_markdown(norm_rows)
                        txt = f"[{fname}#{tid} page:{page_num}]\n结构：{len(norm_rows)} 行 × {max(len(r) for r in norm_rows)} 列\n{md}"
                        tref = format_source_ref(fname, tid)
                        units.append(
                            {
                                "unit_id": uid,
                                "unit_index": idx,
                                "kind": "table",
                                "scope": "body",
                                "source_ref": tref,
                                "locator": {"page_hint": page_num},
                                "section_id": sec_id,
                                "section_path": [f"Page {page_num}"],
                                "heading_level": None,
                                "text": txt,
                                "char_count": len(txt),
                            }
                        )
                        section_unit_map.setdefault(sec_id, []).append(uid)
                        units_index.append(
                            {"unit_id": uid, "unit_index": idx, "kind": "table", "scope": "body", "source_ref": tref, "section_id": sec_id, "char_count": len(txt)}
                        )
                        tables_index.append(
                            {"table_id": tid, "unit_id": uid, "source_ref": tref, "page_hint": page_num, "rows": len(norm_rows), "cols": max(len(r) for r in norm_rows)}
                        )
                except Exception as exc:
                    warnings.append({"code": "PDF_TABLE_EXTRACT_FAILED", "page": page_num, "message": str(exc)[:200]})
                    unavailable_objects.append({"page": page_num, "kind": "table", "reason": "PDF_TABLE_EXTRACT_FAILED"})

            # Extract embedded raster images into the standard derived_visual pipeline.
            try:
                page_images = page.get_images(full=True) or []
            except Exception:
                page_images = []
            for img_info in page_images:
                xref = int(img_info[0])
                if xref in seen_image_xrefs:
                    continue
                seen_image_xrefs.add(xref)
                embedded_images += 1
                if max_visuals > 0 and len(derived_visuals) >= max_visuals:
                    warnings.append({"code": "VISUAL_ASSET_LIMIT_REACHED", "page": page_num, "message": f"Exceeded per-source visual limit ({max_visuals})."})
                    continue
                try:
                    extracted = doc.extract_image(xref)
                    blob = extracted.get("image") or b""
                    ext = "." + str(extracted.get("ext") or "png").lstrip(".").lower()
                    if not blob:
                        continue
                    mime = "image/jpeg" if ext in {".jpg", ".jpeg"} else f"image/{ext.lstrip('.')}"
                    norm_bytes, norm_mime, norm_ext, width, height, _ = image_dimensions_or_normalize(
                        blob, mime_type=mime, original_ext=ext
                    )
                    if width is None or height is None or width < min_image_px or height < min_image_px:
                        continue
                    asset_counter += 1
                    aid = f"IMG{asset_counter:04d}"
                    sref = format_source_ref(fname, f"{aid}@{page_anchor_bid}")
                    sha = bytes_sha256(norm_bytes)
                    derived_visuals.append(
                        DerivedVisualPayload(
                            asset_id=aid,
                            kind="image",
                            source_ref=sref,
                            data=norm_bytes,
                            content_type=norm_mime,
                            extension=norm_ext,
                            sha256=sha,
                            width=width,
                            height=height,
                        )
                    )
                    idx = len(units)
                    uid = f"U{idx + 1:05d}"
                    txt = f"[{fname}#{sref} page:{page_num}] PDF 内嵌图片"
                    units.append(
                        {
                            "unit_id": uid,
                            "unit_index": idx,
                            "kind": "visual",
                            "scope": "body",
                            "source_ref": sref,
                            "locator": {"page_hint": page_num},
                            "section_id": sec_id,
                            "section_path": [f"Page {page_num}"],
                            "heading_level": None,
                            "text": txt,
                            "char_count": len(txt),
                            "visual": {
                                "asset_id": aid,
                                "kind": "image",
                                "media_kind": "image",
                                "content_type": norm_mime,
                                "sha256": sha,
                                "width": width,
                                "height": height,
                                "size_bytes": len(norm_bytes),
                                "caption": "",
                                "semantic_label": "",
                                "alt_text": aid,
                            },
                        }
                    )
                    section_unit_map.setdefault(sec_id, []).append(uid)
                    units_index.append(
                        {"unit_id": uid, "unit_index": idx, "kind": "visual", "scope": "body", "source_ref": sref, "section_id": sec_id, "char_count": len(txt), "asset_id": aid}
                    )
                    visuals_index.append(
                        {"asset_id": aid, "kind": "image", "unit_id": uid, "source_ref": sref, "content_type": norm_mime, "sha256": sha, "width": width, "height": height, "size_bytes": len(norm_bytes), "caption": ""}
                    )
                except Exception as exc:
                    warnings.append({"code": "PDF_IMAGE_EXTRACT_FAILED", "page": page_num, "message": str(exc)[:200]})
                    unavailable_objects.append({"page": page_num, "kind": "image", "reason": "PDF_IMAGE_EXTRACT_FAILED"})

            outline.append(
                {
                    "section_id": sec_id,
                    "title": f"Page {page_num}",
                    "level": 1,
                    "start_unit_index": start_idx,
                    "end_unit_index": max(start_idx, len(units) - 1),
                }
            )

        unavail_img = any(x.get("kind") == "image" for x in unavailable_objects)
        unavail_tbl = any(x.get("kind") == "table" for x in unavailable_objects)
        completeness = {
            "text": {"support": "partial" if scanned_pages else "best_effort", "detected_count": len(units), "status": "partial" if scanned_pages else ("complete" if units else "not_present")},
            "scanned_pages": {"support": "detected_only", "detected_count": scanned_pages, "status": "detected_only" if scanned_pages else "not_present"},
            "embedded_images": {"support": "best_effort", "detected_count": embedded_images, "status": "partial" if unavail_img else ("complete" if derived_visuals else ("detected_only" if embedded_images else "not_present"))},
            "pdf_tables": {"support": "best_effort", "detected_count": table_count, "status": "partial" if unavail_tbl else ("complete" if table_count else "not_present")},
        }
        integrity = compute_ir_integrity(units, completeness=completeness, unavailable_objects=unavailable_objects)
        head_preview, tail_preview = build_head_tail_previews(units, preview_max_chars=preview_max_chars)
        total_chars = sum(int(u.get("char_count") or 0) for u in units)
        manifest = {
            "schema_version": "relay-material-manifest/1",
            "parser_version": "pdf-ir/pymupdf-1.3",
            "document_id": document_id,
            "source_material_id": source_material_id,
            "filename": fname,
            "content_type": content_type,
            "source_sha256": sha256,
            "char_count": total_chars,
            "estimated_tokens": max(1, total_chars // 2),
            "head_preview": head_preview,
            "tail_preview": tail_preview,
            "counts": {
                "page_count": len(doc),
                "unit_count": len(units),
                "total_chars": total_chars,
                "visual_count": len(visuals_index),
                "table_count": table_count,
            },
            "completeness": completeness,
            "integrity": integrity,
            "outline": outline,
            "tables_index": tables_index,
            "visual_assets": visuals_index,
            "object_index": units_index,
            "warnings": warnings,
        }
        ir_structure = {
            "schema_version": "relay-ir-structure/1",
            "document_id": document_id,
            "outline": outline,
            "section_unit_map": section_unit_map,
            "tables_index": tables_index,
            "visual_assets": visuals_index,
        }
        return ParsedDocumentResult(
            parser_version="pdf-ir/pymupdf-1.3",
            manifest=manifest,
            ir_sequence_lines=units,
            ir_structure=ir_structure,
            derived_visuals=derived_visuals,
        )
    finally:
        doc.close()


def parse_pdf_bytes(
    raw_bytes: bytes,
    *,
    filename: str,
    content_type: str,
    source_material_id: str = "",
    options: dict[str, Any] | None = None,
) -> ParsedDocumentResult:
    opts = dict(options or {})
    extractor_warnings: list[dict[str, Any]] = []
    extractor_mode = str(opts.get("pdf_extractor") or "auto").strip().lower()
    if extractor_mode in {"auto", "pymupdf"}:
        enhanced = _parse_pdf_with_pymupdf(
            raw_bytes,
            filename=filename,
            content_type=content_type,
            source_material_id=source_material_id,
            opts=opts,
        )
        if enhanced is not None:
            return enhanced
        if extractor_mode == "pymupdf":
            extractor_warnings.append(
                {
                    "code": "PDF_ENHANCED_EXTRACTOR_UNAVAILABLE",
                    "message": "PyMuPDF (fitz) is not installed; falling back to pypdf text-only extraction.",
                }
            )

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

    max_pages = max(1, int(opts.get("max_pdf_pages") or _DEFAULT_MAX_PDF_PAGES))
    if len(reader.pages) > max_pages:
        raise ParseValidationError(
            "PDF_PAGE_LIMIT_EXCEEDED",
            f"PDF page count ({len(reader.pages)}) exceeds limit ({max_pages})",
            status_code=413,
        )

    preview_max_chars = (
        2000
        if opts.get("preview_max_chars") is None
        else max(0, min(int(opts["preview_max_chars"]), 4000))
    )
    sha256 = hashlib.sha256(raw_bytes).hexdigest()
    document_id = "doc_" + sha256[:16]
    fname = filename or "document.pdf"
    units: list[dict[str, Any]] = []
    units_index: list[dict[str, Any]] = []
    outline: list[dict[str, Any]] = []
    section_unit_map: dict[str, list[str]] = {}
    warnings: list[dict[str, Any]] = list(extractor_warnings)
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
            sref = format_source_ref(fname, bid)
            units.append(
                {
                    "unit_id": uid,
                    "unit_index": len(units),
                    "kind": "paragraph",
                    "scope": "body",
                    "source_ref": sref,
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
                    "source_ref": sref,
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
                sref = format_source_ref(fname, bid)
                units.append(
                    {
                        "unit_id": uid,
                        "unit_index": idx,
                        "kind": "paragraph",
                        "scope": "body",
                        "source_ref": sref,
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
                        "source_ref": sref,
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
        "counts": {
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
        "visual_assets": [],
        "object_index": units_index,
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
