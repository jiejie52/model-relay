from __future__ import annotations

import posixpath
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


def _is_unsafe_zip_member(name: str) -> bool:
    if not name or "\x00" in name:
        return True
    normalized = name.replace("\\", "/")
    if normalized.startswith("/") or normalized.startswith("../") or normalized == "..":
        return True
    # Windows drive letter check (e.g. C:/...)
    if len(normalized) >= 2 and normalized[1] == ":" and normalized[0].isalpha():
        return True
    cleaned = posixpath.normpath(normalized)
    if cleaned == ".." or cleaned.startswith("../") or cleaned.startswith("/"):
        return True
    return False


def validate_docx_archive(
    zf: zipfile.ZipFile,
    *,
    max_ratio: float = 100.0,
    max_uncompressed_bytes: int = 256 * 1024 * 1024,
    max_entries: int = MAX_ZIP_ENTRIES,
    max_entry_bytes: int = MAX_ZIP_ENTRY_BYTES,
) -> None:
    """Validate zip entries against zip bombs, encryption, duplicates, and path traversal."""
    infos = zf.infolist()
    if len(infos) > max_entries:
        raise ZipIntegrityError("DOCX_MALFORMED_ARCHIVE", f"DOCX archive contains too many entries ({len(infos)})")

    seen_names: set[str] = set()
    total_uncompressed = 0
    total_compressed = 0

    for info in infos:
        name = info.filename or ""
        if _is_unsafe_zip_member(name):
            raise ZipIntegrityError("DOCX_PATH_TRAVERSAL", "DOCX archive contains an unsafe entry path")
        if name in seen_names:
            raise ZipIntegrityError("DOCX_DUPLICATE_ZIP_ENTRY", "DOCX archive contains duplicate entry names")
        seen_names.add(name)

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

    if "word/document.xml" not in seen_names:
        raise ZipIntegrityError("DOCX_MALFORMED_ARCHIVE", "Missing required word/document.xml part")
