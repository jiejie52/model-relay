from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any

from app.utils import utcnow

UNUSABLE_TERMINAL_OR_RETIRING: frozenset[str] = frozenset({
    "failed",
    "deleted",
    "reupload_required",
    "retiring",
})

UNUSABLE_WITH_INFLIGHT: frozenset[str] = frozenset({
    "failed",
    "deleted",
    "reupload_required",
    "receiving",
    "binding",
    "retiring",
})


def is_material_retiring(row: dict[str, Any] | None) -> bool:
    return bool(row) and str(row.get("status") or "") == "retiring"


def material_retention_seconds(
    settings: Any,
    *,
    material_kind: str,
    purpose: str | None = None,
) -> int:
    """Resolve tiered retention seconds, falling back to ``material_default_retention_seconds``."""
    default_secs = int(getattr(settings, "material_default_retention_seconds", 0) or 0)
    kind = str(material_kind or "").strip().lower()
    purp = str(purpose or "").strip().lower()
    override: int | None = None
    if kind == "source_document" or purp == "source_document":
        override = getattr(settings, "material_retention_source_seconds", None)
    elif kind == "archive_bundle" or purp == "archive":
        override = getattr(settings, "material_retention_archive_seconds", None)
    elif kind in {"derived_visual", "materialized_text", "multimodal_sequence"}:
        override = getattr(settings, "material_retention_derived_seconds", None)
    return int(override) if override is not None else default_secs


def material_expires_at_iso(
    settings: Any,
    *,
    material_kind: str,
    purpose: str | None = None,
    now: datetime | None = None,
) -> str | None:
    secs = material_retention_seconds(settings, material_kind=material_kind, purpose=purpose)
    if secs <= 0:
        return None
    base = now if now is not None else utcnow()
    return (base + timedelta(seconds=secs)).isoformat()
