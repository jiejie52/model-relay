from __future__ import annotations

from dataclasses import dataclass, field
import os
from typing import Any

from app.materials.data_plane.parsing.integrity import ParseValidationError


@dataclass
class DerivedVisualPayload:
    asset_id: str
    kind: str  # image | chart
    source_ref: str
    data: bytes
    content_type: str
    extension: str
    sha256: str
    width: int | None = None
    height: int | None = None
    caption: str = ""
    semantic_label: str = ""
    chart_text: str = ""


@dataclass
class ParsedDocumentResult:
    parser_version: str
    manifest: dict[str, Any]
    ir_sequence_lines: list[dict[str, Any]]
    ir_structure: dict[str, Any]
    derived_visuals: list[DerivedVisualPayload] = field(default_factory=list)


_TEXT_EXTENSIONS = {".txt", ".md", ".markdown", ".json", ".csv", ".tsv", ".log", ".yaml", ".yml"}
_TEXT_MIMES = {
    "text/plain",
    "text/markdown",
    "text/x-markdown",
    "text/csv",
    "application/json",
}
_DOCX_EXTENSIONS = {".docx"}
_DOCX_MIMES = {
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
}
_PDF_EXTENSIONS = {".pdf"}
_PDF_MIMES = {"application/pdf"}


def parse_document_bytes(
    raw_bytes: bytes,
    *,
    filename: str,
    content_type: str,
    source_material_id: str = "",
    options: dict[str, Any] | None = None,
) -> ParsedDocumentResult:
    """Pure, picklable entry point executed inside ProcessPoolExecutor."""
    if not raw_bytes:
        raise ParseValidationError("PARSE_EMPTY_SOURCE", "Source material is empty")

    opts = dict(options or {})
    ext = os.path.splitext(str(filename or "").strip())[1].lower()
    mime = str(content_type or "").split(";", 1)[0].strip().lower()

    if ext in _DOCX_EXTENSIONS or mime in _DOCX_MIMES:
        from app.materials.data_plane.parsing.docx_parser import parse_docx_bytes

        return parse_docx_bytes(
            raw_bytes,
            filename=filename,
            content_type=mime or "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
            source_material_id=source_material_id,
            options=opts,
        )

    if ext in _PDF_EXTENSIONS or mime in _PDF_MIMES:
        from app.materials.data_plane.parsing.pdf_parser import parse_pdf_bytes

        return parse_pdf_bytes(
            raw_bytes,
            filename=filename,
            content_type=mime or "application/pdf",
            source_material_id=source_material_id,
            options=opts,
        )

    if ext in _TEXT_EXTENSIONS or mime in _TEXT_MIMES or mime.startswith("text/"):
        from app.materials.data_plane.parsing.text_parser import parse_text_bytes

        return parse_text_bytes(
            raw_bytes,
            filename=filename,
            content_type=mime or "text/plain",
            source_material_id=source_material_id,
            options=opts,
        )

    raise ParseValidationError(
        "PARSE_UNSUPPORTED_CONTENT_TYPE",
        f"Unsupported source document format for structured IR parsing: {mime or ext or 'unknown'}",
    )
