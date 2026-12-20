from __future__ import annotations

from typing import Any

from app.materials.data_plane.parsing.integrity import ParseValidationError

COMPOSITE_SCHEMA_VERSION = "relay-composite-material/1"


def build_composite_payload(
    *,
    recipe_sha256: str,
    part_index: int,
    part_count: int | None = None,
    items: list[dict[str, Any]],
    source_material_ids: list[str],
    unit_ids: list[str],
) -> dict[str, Any]:
    merged: list[dict[str, Any]] = []
    visual_material_ids: list[str] = []
    declared_modalities: list[str] = []
    has_text = False
    for item in items:
        kind = item.get("kind")
        if kind == "text":
            txt = str(item.get("text") or "")
            if not txt:
                continue
            has_text = True
            if merged and merged[-1]["kind"] == "text":
                merged[-1]["text"] += txt
                for uid in item.get("unit_ids") or ():
                    if uid not in merged[-1]["unit_ids"]:
                        merged[-1]["unit_ids"].append(uid)
            else:
                merged.append(
                    {
                        "kind": "text",
                        "text": txt,
                        "source_material_id": item.get("source_material_id"),
                        "unit_ids": list(item.get("unit_ids") or []),
                    }
                )
        elif kind == "material_ref":
            mid = str(item.get("material_id") or "").strip()
            if not mid:
                continue
            media_kind = str(item.get("media_kind") or "image").strip().lower() or "image"
            if mid not in visual_material_ids:
                visual_material_ids.append(mid)
            if media_kind not in declared_modalities:
                declared_modalities.append(media_kind)
            merged.append(
                {
                    "kind": "material_ref",
                    "material_id": mid,
                    "media_kind": media_kind,
                    "content_type": str(item.get("content_type") or "image/png"),
                    **({"sha256": str(item["sha256"])} if item.get("sha256") else {}),
                    "source_material_id": item.get("source_material_id"),
                    "source_ref": str(item.get("source_ref") or ""),
                    "unit_id": item.get("unit_id"),
                    "alt_text": str(item.get("alt_text") or ""),
                }
            )
    if has_text and "text" not in declared_modalities:
        declared_modalities.insert(0, "text")
    elif not declared_modalities:
        declared_modalities.append("text")

    out: dict[str, Any] = {
        "schema_version": COMPOSITE_SCHEMA_VERSION,
        "recipe_sha256": recipe_sha256,
        "part_index": int(part_index),
        "declared_modalities": declared_modalities,
        "source_material_ids": list(dict.fromkeys(source_material_ids)),
        "visual_material_ids": visual_material_ids,
        "referenced_visual_material_ids": list(visual_material_ids),
        "unit_ids": list(dict.fromkeys(unit_ids)),
        "items": merged,
    }
    if part_count is not None:
        out["part_count"] = int(part_count)
    return out


def validate_composite_payload(payload: Any) -> dict[str, Any]:
    if not isinstance(payload, dict):
        raise ParseValidationError("COMPOSITE_PAYLOAD_INVALID", "Composite material payload must be an object", status_code=422)
    if payload.get("schema_version") != COMPOSITE_SCHEMA_VERSION:
        raise ParseValidationError(
            "COMPOSITE_SCHEMA_UNSUPPORTED",
            f"Unsupported composite schema version: {payload.get('schema_version')}",
            status_code=422,
        )
    items = payload.get("items")
    if not isinstance(items, list):
        raise ParseValidationError("COMPOSITE_PAYLOAD_INVALID", "Composite material requires items array", status_code=422)
    for item in items:
        if not isinstance(item, dict) or item.get("kind") not in {"text", "material_ref"}:
            raise ParseValidationError("COMPOSITE_PAYLOAD_INVALID", "Composite item has invalid kind", status_code=422)
        if item["kind"] == "material_ref" and not str(item.get("material_id") or "").strip():
            raise ParseValidationError("COMPOSITE_PAYLOAD_INVALID", "Composite material_ref requires material_id", status_code=422)
    return payload
