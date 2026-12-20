from __future__ import annotations

import posixpath
from typing import Any
import zipfile


class ParseValidationError(Exception):
    """Structured fail-closed error raised during source document validation/parsing."""

    def __init__(self, code: str, message: str, *, status_code: int = 422) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.status_code = status_code


class ZipIntegrityError(ParseValidationError):
    """Archive-level zip integrity or safety policy violation."""


MAX_ZIP_ENTRIES = 6000
MAX_ZIP_ENTRY_BYTES = 30 * 1024 * 1024
DEFAULT_MAX_UNCOMPRESSED_BYTES = 120 * 1024 * 1024


def normalize_zip_part_name(name: str) -> str:
    """Normalize an OOXML zip member name while rejecting traversal, drive prefixes, and NUL bytes."""
    raw = str(name or "").replace("\\", "/")
    if not raw or "\x00" in raw:
        raise ZipIntegrityError("DOCX_PATH_TRAVERSAL", "DOCX entry name is empty or contains NUL")
    if len(raw) >= 2 and raw[1] == ":" and raw[0].isalpha():
        raise ZipIntegrityError("DOCX_PATH_TRAVERSAL", "DOCX entry path must not include drive prefix")
    if raw.startswith("../") or raw == "..":
        raise ZipIntegrityError("DOCX_PATH_TRAVERSAL", "DOCX archive contains an unsafe entry path")
    cleaned = posixpath.normpath(raw.lstrip("/"))
    if cleaned in {"", "."} or cleaned == ".." or cleaned.startswith("../") or cleaned.startswith("/"):
        raise ZipIntegrityError("DOCX_PATH_TRAVERSAL", "DOCX archive contains an unsafe entry path")
    return cleaned


def _is_unsafe_zip_member(name: str) -> bool:
    if not name or "\x00" in name:
        return True
    normalized = name.replace("\\", "/")
    if normalized.startswith("/") or normalized.startswith("../") or normalized == "..":
        return True
    if len(normalized) >= 2 and normalized[1] == ":" and normalized[0].isalpha():
        return True
    cleaned = posixpath.normpath(normalized)
    if cleaned == ".." or cleaned.startswith("../") or cleaned.startswith("/"):
        return True
    return False


def _canonical_zip_member_key(name: str) -> str:
    return normalize_zip_part_name(name).lower()


def validate_docx_archive(
    zf: zipfile.ZipFile,
    *,
    max_ratio: float = 100.0,
    max_uncompressed_bytes: int = DEFAULT_MAX_UNCOMPRESSED_BYTES,
    max_entries: int = MAX_ZIP_ENTRIES,
    max_entry_bytes: int = MAX_ZIP_ENTRY_BYTES,
) -> None:
    """Validate zip entries against zip bombs, encryption, duplicates, and path traversal."""
    infos = zf.infolist()
    if len(infos) > max_entries:
        raise ZipIntegrityError("DOCX_MALFORMED_ARCHIVE", f"DOCX archive contains too many entries ({len(infos)})")

    seen_exact: set[str] = set()
    seen_canonical: set[str] = set()
    total_uncompressed = 0
    total_compressed = 0

    for info in infos:
        name = info.filename or ""
        if _is_unsafe_zip_member(name):
            raise ZipIntegrityError("DOCX_PATH_TRAVERSAL", "DOCX archive contains an unsafe entry path")
        canon = _canonical_zip_member_key(name)
        if name in seen_exact or canon in seen_canonical:
            raise ZipIntegrityError("DOCX_DUPLICATE_ZIP_ENTRY", "DOCX archive contains duplicate entry names")
        seen_exact.add(name)
        seen_canonical.add(canon)

        if info.flag_bits & 0x1:
            raise ZipIntegrityError("DOCX_ENCRYPTED_ARCHIVE", "Encrypted DOCX archives are not supported")

        if info.file_size < 0 or info.compress_size < 0:
            raise ZipIntegrityError("DOCX_MALFORMED_ARCHIVE", "DOCX entry declares invalid negative size")

        if info.file_size > max_entry_bytes:
            raise ZipIntegrityError("DOCX_ZIP_BOMB", "DOCX entry exceeds single-entry uncompressed size limit")

        if info.file_size > 0:
            if info.compress_size == 0:
                raise ZipIntegrityError("DOCX_ZIP_BOMB", "DOCX entry has zero compressed size for non-empty payload")
            ratio = float(info.file_size) / float(info.compress_size)
            if ratio > float(max_ratio):
                raise ZipIntegrityError("DOCX_ZIP_BOMB", "DOCX entry compression ratio exceeds safety threshold")

        total_uncompressed += info.file_size
        total_compressed += max(0, info.compress_size)
        if total_uncompressed > max_uncompressed_bytes:
            raise ZipIntegrityError("DOCX_ZIP_BOMB", "DOCX total uncompressed payload exceeds safety threshold")

    if total_uncompressed > 0 and total_compressed > 0:
        if (float(total_uncompressed) / float(total_compressed)) > float(max_ratio):
            raise ZipIntegrityError("DOCX_ZIP_BOMB", "DOCX archive overall compression ratio exceeds safety threshold")

    if "word/document.xml" not in seen_canonical:
        raise ZipIntegrityError("DOCX_MALFORMED_ARCHIVE", "Missing required word/document.xml part")


def read_zip_member_bounded(
    zf: zipfile.ZipFile,
    name: str,
    *,
    max_bytes: int = MAX_ZIP_ENTRY_BYTES,
    running_total: list[int] | None = None,
    max_total_bytes: int | None = None,
) -> bytes:
    """Read a zip entry while counting actual decompressed bytes to defeat forged zip headers."""
    chunks: list[bytes] = []
    total = 0
    with zf.open(name, "r") as stream:
        while True:
            chunk = stream.read(256 * 1024)
            if not chunk:
                break
            total += len(chunk)
            if total > max_bytes:
                raise ZipIntegrityError("DOCX_ZIP_BOMB", f"Actual decompressed size of {name} exceeded {max_bytes} bytes")
            if running_total is not None:
                running_total[0] += len(chunk)
                if max_total_bytes is not None and running_total[0] > max_total_bytes:
                    raise ZipIntegrityError("DOCX_ZIP_BOMB", f"Cumulative decompressed DOCX payload exceeded {max_total_bytes} bytes")
            chunks.append(chunk)
    return b"".join(chunks)


def measure_ir_sequence(units: list[dict[str, Any]]) -> dict[str, int]:
    """Mirror projection_delivery.measure() over canonical IR sequence units."""
    visual_count = 0
    text_chars = 0
    chart_text_chars = 0
    caption_chars = 0
    semantic_label_chars = 0
    for unit in units:
        if unit.get("kind") == "visual":
            visual_count += 1
        vis = unit.get("visual") if isinstance(unit.get("visual"), dict) else None
        if vis is not None:
            caption_chars += len(str(vis.get("caption") or ""))
            semantic_label_chars += len(str(vis.get("semantic_label") or ""))
            if vis.get("kind") == "chart":
                chart_text_chars += len(str(unit.get("text") or ""))
            else:
                text_chars += len(str(unit.get("text") or ""))
        else:
            text_chars += len(str(unit.get("text") or ""))
    return {
        "item_count": len(units),
        "visual_count": visual_count,
        "text_characters": text_chars,
        "chart_text_characters": chart_text_chars,
        "caption_characters": caption_chars,
        "semantic_label_characters": semantic_label_chars,
    }


def compute_ir_integrity(
    units: list[dict[str, Any]],
    *,
    completeness: dict[str, Any],
    unavailable_objects: list[dict[str, Any]] | None = None,
    omitted_item_count: int = 0,
    projection_truncated: bool = False,
    truncation_reasons: list[str] | None = None,
    affected_objects: list[str] | None = None,
) -> dict[str, Any]:
    """Build projection_delivery-compatible integrity summary for parsed source manifests."""
    if not isinstance(completeness, dict) or not completeness:
        raise ParseValidationError("IR_COMPLETENESS_UNKNOWN", "Parser completeness metadata is required", status_code=500)
    measured = measure_ir_sequence(units)
    unavailable = list(unavailable_objects or ())
    is_partial = bool(unavailable or omitted_item_count > 0 or projection_truncated)
    return {
        "schema_version": "docx-projection-integrity/1.0",
        "source_layer": "Document IR ir-sequence",
        "status": "partial" if is_partial else "complete",
        "projection_truncated": bool(projection_truncated),
        "original": measured,
        "retained": measured,
        "source_item_count": measured["item_count"] + max(0, int(omitted_item_count)),
        "retained_item_count": measured["item_count"],
        "omitted_item_count": max(0, int(omitted_item_count)),
        "affected_objects": list(affected_objects or ()),
        "truncation_reasons": list(truncation_reasons or ()),
        "unavailable_objects": unavailable,
        "parser_completeness": completeness,
        "model_consumption_status": "not_assessed",
    }


def build_head_tail_previews(
    units: list[dict[str, Any]],
    *,
    preview_max_chars: int = 2000,
) -> tuple[str, str]:
    cap = max(0, min(int(preview_max_chars or 0), 4000))
    if cap <= 0 or not units:
        return "", ""
    head_parts: list[str] = []
    head_len = 0
    for unit in units:
        txt = str(unit.get("text") or "").strip()
        if not txt:
            continue
        rem = cap - head_len
        if rem <= 0:
            break
        piece = txt[:rem]
        head_parts.append(piece)
        head_len += len(piece) + 1
    head_preview = "\n".join(head_parts)[:cap]

    tail_parts: list[str] = []
    tail_len = 0
    for unit in reversed(units):
        txt = str(unit.get("text") or "").strip()
        if not txt:
            continue
        rem = cap - tail_len
        if rem <= 0:
            break
        piece = txt[-rem:]
        tail_parts.append(piece)
        tail_len += len(piece) + 1
    tail_preview = "\n".join(reversed(tail_parts))[-cap:]
    return head_preview, tail_preview
