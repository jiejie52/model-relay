from __future__ import annotations

import hashlib
import re
from typing import Any

from app.materials.data_plane.naming import format_source_ref
from app.materials.data_plane.parsing.base import ParsedDocumentResult
from app.materials.data_plane.parsing.integrity import (
    ParseValidationError,
    build_head_tail_previews,
    compute_ir_integrity,
)

PARSER_VERSION = "text-ir/1.2"
_HEADING_RE = re.compile(r"^(#{1,6})\s+(.+?)\s*$")
_DEFAULT_UNIT_TARGET_CHARS = 4000
_SENTENCE_SPLIT_RE = re.compile(r"(?<=[。！？.!?;；\n])\s*")


def _decode_text(raw_bytes: bytes, *, encoding_policy: str = "auto_fallback") -> tuple[str, list[dict[str, Any]]]:
    policy = str(encoding_policy or "auto_fallback").strip().lower()
    if policy == "strict_utf8":
        try:
            return raw_bytes.decode("utf-8-sig"), []
        except UnicodeDecodeError as exc:
            raise ParseValidationError(
                "TEXT_ENCODING_INVALID",
                "Source text is not valid UTF-8 under strict_utf8 encoding_policy",
                status_code=422,
            ) from exc
    warnings: list[dict[str, Any]] = []
    for encoding in ("utf-8-sig", "utf-8", "gb18030"):
        try:
            text = raw_bytes.decode(encoding)
            if encoding not in {"utf-8", "utf-8-sig"}:
                warnings.append({"code": "TEXT_LEGACY_ENCODING_DECODED", "encoding": encoding, "message": f"Decoded text using {encoding}"})
            return text, warnings
        except UnicodeDecodeError:
            continue
    warnings.append({"code": "ENCODING_REPLACEMENT", "message": "Invalid byte sequences replaced during UTF-8 decode"})
    return raw_bytes.decode("utf-8", errors="replace"), warnings


def _split_long_paragraph(body: str, limit: int) -> list[str]:
    if len(body) <= limit:
        return [body]
    parts = [p for p in _SENTENCE_SPLIT_RE.split(body) if p]
    out: list[str] = []
    cur = ""
    for p in parts:
        if len(p) > limit:
            if cur:
                out.append(cur)
                cur = ""
            for i in range(0, len(p), limit):
                out.append(p[i : i + limit])
            continue
        if cur and len(cur) + len(p) + 1 > limit:
            out.append(cur)
            cur = p
        else:
            cur = f"{cur}{p}" if not cur else f"{cur} {p}"
    if cur:
        out.append(cur)
    return out or [body]


def parse_text_bytes(
    raw_bytes: bytes,
    *,
    filename: str,
    content_type: str,
    source_material_id: str = "",
    options: dict[str, Any] | None = None,
) -> ParsedDocumentResult:
    opts = dict(options or {})
    unit_target_chars = max(500, min(int(opts.get("text_unit_target_chars") or _DEFAULT_UNIT_TARGET_CHARS), 8000))
    preview_max_chars = max(0, min(int(opts.get("preview_max_chars") if opts.get("preview_max_chars") is not None else 2000), 4000))
    encoding_policy = str(opts.get("encoding_policy") or "auto_fallback").strip().lower()
    text, warnings = _decode_text(raw_bytes, encoding_policy=encoding_policy)
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    sha256 = hashlib.sha256(raw_bytes).hexdigest()
    document_id = "doc_" + sha256[:16]
    fname = filename or "document.txt"

    units: list[dict[str, Any]] = []
    units_index: list[dict[str, Any]] = []
    outline: list[dict[str, Any]] = []
    section_unit_map: dict[str, list[str]] = {}
    section_stack: list[str] = []
    active_section_id = "SEC0000"
    sec_counter = 0
    block_counter = 90000

    def emit(kind: str, body: str, *, line_start: int, line_end: int, heading_level: int | None = None) -> None:
        nonlocal block_counter
        block_counter += 1
        idx = len(units)
        uid = f"U{idx + 1:05d}"
        block_id = f"B{block_counter}"
        source_ref = format_source_ref(fname, block_id)
        tagged = f"[{fname}#{block_id} line:{line_start}-{line_end}]\n{body}"
        unit_obj = {
            "unit_id": uid,
            "unit_index": idx,
            "kind": kind,
            "scope": "body",
            "source_ref": source_ref,
            "locator": {"line_start": line_start, "line_end": line_end},
            "section_id": active_section_id,
            "section_path": list(section_stack),
            "heading_level": heading_level,
            "text": tagged,
            "char_count": len(tagged),
        }
        units.append(unit_obj)
        section_unit_map.setdefault(active_section_id, []).append(uid)
        units_index.append(
            {
                "unit_id": uid,
                "unit_index": idx,
                "kind": kind,
                "scope": "body",
                "source_ref": source_ref,
                "section_id": active_section_id,
                "char_count": len(tagged),
            }
        )
        if outline:
            outline[-1]["end_unit_index"] = idx

    buf_lines: list[str] = []
    buf_chars = 0
    buf_start = 1

    def flush_buf(end_line: int) -> None:
        nonlocal buf_lines, buf_chars
        joined = "\n".join(buf_lines).strip()
        if joined:
            for chunk in _split_long_paragraph(joined, max(unit_target_chars, 8000)):
                emit("paragraph", chunk, line_start=buf_start, line_end=end_line)
        buf_lines = []
        buf_chars = 0

    is_markdown = fname.lower().endswith((".md", ".markdown")) or "markdown" in str(content_type or "").lower()
    lines = text.split("\n")
    for line_no, line in enumerate(lines, 1):
        heading_match = _HEADING_RE.match(line) if is_markdown else None
        if heading_match:
            flush_buf(line_no - 1)
            level = len(heading_match.group(1))
            title = heading_match.group(2).strip()
            while len(section_stack) >= level:
                section_stack.pop()
            while len(section_stack) < level - 1:
                section_stack.append("")
            section_stack.append(title[:180])
            sec_counter += 1
            active_section_id = f"SEC{sec_counter:04d}"
            outline_idx = len(outline)
            outline.append(
                {
                    "section_id": active_section_id,
                    "block_id": f"B{block_counter + 1}",
                    "title": title[:180],
                    "level": level,
                    "start_unit_index": len(units),
                    "end_unit_index": len(units),
                }
            )
            emit("heading", line, line_start=line_no, line_end=line_no, heading_level=level)
            outline[outline_idx]["source_ref"] = units[-1]["source_ref"]
            buf_start = line_no + 1
            continue

        if not buf_lines:
            buf_start = line_no
        buf_lines.append(line)
        buf_chars += len(line) + 1
        if (not line.strip() and buf_chars >= unit_target_chars // 2) or buf_chars >= unit_target_chars:
            flush_buf(line_no)
            buf_start = line_no + 1

    flush_buf(len(lines))

    total_chars = sum(int(u.get("char_count") or 0) for u in units)
    completeness = {
        "text": {"support": "complete", "detected_count": len(units), "status": "complete" if units else "not_present"},
        "headings": {"support": "complete" if is_markdown else "not_applicable", "detected_count": sec_counter, "status": "complete" if sec_counter else "not_present"},
    }
    integrity = compute_ir_integrity(units, completeness=completeness)
    head_preview, tail_preview = build_head_tail_previews(units, preview_max_chars=preview_max_chars)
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
            "heading": sec_counter,
            "paragraph": max(0, len(units) - sec_counter),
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
