from __future__ import annotations

import html
import re
from typing import Any

from app.core.idempotency import stable_hash
from app.materials.data_plane.parsing.integrity import ParseValidationError

RECIPE_SCHEMA_VERSION = "relay-recipe/1"
MATERIALIZER_VERSION = "materializer/1.0"
_SAFE_TAG_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_.-]{0,63}$")


def validate_safe_tag(tag: str | None) -> str | None:
    if tag is None:
        return None
    cleaned = str(tag).strip()
    if not cleaned:
        return None
    if not _SAFE_TAG_RE.match(cleaned):
        raise ParseValidationError("RECIPE_INVALID_WRAP_TAG", "wrap_tag must match ^[A-Za-z_][A-Za-z0-9_.-]{0,63}$", status_code=422)
    return cleaned


def validate_wrap_attrs(attrs: dict[str, Any] | None) -> dict[str, str]:
    if not attrs:
        return {}
    if not isinstance(attrs, dict):
        raise ParseValidationError("RECIPE_INVALID_WRAP_ATTRS", "wrap_attrs must be an object", status_code=422)
    out: dict[str, str] = {}
    for k, v in attrs.items():
        key = validate_safe_tag(str(k))
        if not key:
            continue
        out[key] = str(v if v is not None else "")
    return out


def format_open_tag(tag: str, attrs: dict[str, str] | None = None) -> str:
    if not attrs:
        return f"<{tag}>"
    rendered = " ".join(f'{k}="{html.escape(str(v), quote=True)}"' for k, v in sorted(attrs.items()))
    return f"<{tag} {rendered}>"


def format_close_tag(tag: str) -> str:
    return f"</{tag}>"


def neutralize_closing_tag(text: str, tag: str | None) -> str:
    if not tag or not text:
        return text
    pattern = re.compile(rf"</\s*{re.escape(tag)}\s*>", re.IGNORECASE)
    return pattern.sub(lambda m: m.group(0).replace("<", "&lt;").replace(">", "&gt;"), text)


def normalize_recipe(
    recipe: dict[str, Any],
    *,
    default_max_part_bytes: int,
    cap_max_part_bytes: int,
    max_recipe_sources: int,
) -> dict[str, Any]:
    if not isinstance(recipe, dict):
        raise ParseValidationError("RECIPE_INVALID", "Recipe must be a JSON object", status_code=422)

    schema_version = str(recipe.get("schema_version") or RECIPE_SCHEMA_VERSION).strip()
    if schema_version != RECIPE_SCHEMA_VERSION:
        raise ParseValidationError("RECIPE_SCHEMA_UNSUPPORTED", f"Unsupported recipe schema: {schema_version}", status_code=422)

    raw_sources = recipe.get("sources")
    if not isinstance(raw_sources, list) or not raw_sources:
        raise ParseValidationError("RECIPE_EMPTY_SOURCES", "Recipe requires at least one source entry", status_code=422)
    if len(raw_sources) > max_recipe_sources:
        raise ParseValidationError("RECIPE_TOO_MANY_SOURCES", f"Recipe exceeds max source count ({max_recipe_sources})", status_code=422)

    output_mode = str(recipe.get("output_mode") or "multimodal_sequence").strip().lower()
    if output_mode not in {"multimodal_sequence", "text_only"}:
        raise ParseValidationError("RECIPE_INVALID_OUTPUT_MODE", "output_mode must be multimodal_sequence or text_only", status_code=422)

    requested_max_bytes = recipe.get("max_part_bytes")
    if requested_max_bytes is None:
        max_part_bytes = int(default_max_part_bytes)
    else:
        max_part_bytes = max(64 * 1024, min(int(requested_max_bytes), int(cap_max_part_bytes)))

    normalized_sources: list[dict[str, Any]] = []
    for item in raw_sources:
        if not isinstance(item, dict):
            raise ParseValidationError("RECIPE_INVALID_SOURCE", "Each recipe source must be an object", status_code=422)
        mid = str(item.get("material_id") or "").strip()
        if not mid:
            raise ParseValidationError("RECIPE_MISSING_SOURCE_MATERIAL_ID", "Each recipe source requires material_id", status_code=422)

        select = item.get("select") or {"mode": "all"}
        if isinstance(select, str):
            select = {"mode": select}
        if not isinstance(select, dict):
            raise ParseValidationError("RECIPE_INVALID_SELECT", "source.select must be an object", status_code=422)
        mode = str(select.get("mode") or "all").strip().lower()
        if mode not in {"all", "unit_ids", "section_ids", "unit_range", "source_refs"}:
            raise ParseValidationError("RECIPE_INVALID_SELECT_MODE", f"Unsupported source select mode: {mode}", status_code=422)

        norm_select: dict[str, Any] = {"mode": mode}
        if mode == "unit_ids":
            norm_select["unit_ids"] = [str(x).strip() for x in (select.get("unit_ids") or []) if str(x).strip()]
        elif mode == "section_ids":
            norm_select["section_ids"] = [str(x).strip() for x in (select.get("section_ids") or []) if str(x).strip()]
        elif mode == "source_refs":
            norm_select["source_refs"] = [str(x).strip() for x in (select.get("source_refs") or []) if str(x).strip()]
        elif mode == "unit_range":
            norm_select["start_unit_index"] = max(0, int(select.get("start_unit_index") or 0))
            end_val = select.get("end_unit_index")
            norm_select["end_unit_index"] = int(end_val) if end_val is not None else None

        wrap_tag = validate_safe_tag(item.get("wrap_tag"))
        wrap_attrs = validate_wrap_attrs(item.get("wrap_attrs"))
        role_tag = str(item.get("role_tag") or "").strip() or None
        normalized_sources.append(
            {
                "material_id": mid,
                "role_tag": role_tag,
                "select": norm_select,
                "include_visuals": bool(item.get("include_visuals", True)),
                "include_tables": bool(item.get("include_tables", True)),
                "include_headers_footers": bool(item.get("include_headers_footers", True)),
                "wrap_tag": wrap_tag,
                "wrap_attrs": wrap_attrs,
            }
        )

    return {
        "schema_version": RECIPE_SCHEMA_VERSION,
        "output_mode": output_mode,
        "max_part_bytes": max_part_bytes,
        "sources": normalized_sources,
        "preamble_text": str(recipe["preamble_text"]) if recipe.get("preamble_text") is not None else None,
        "epilogue_text": str(recipe["epilogue_text"]) if recipe.get("epilogue_text") is not None else None,
        "deduplicate_visuals_within_part": bool(recipe.get("deduplicate_visuals_within_part", False)),
    }


def compute_recipe_sha256(normalized_recipe: dict[str, Any], resolved_sources: dict[str, dict[str, Any]]) -> str:
    source_fingerprints = [
        {
            "material_id": src["material_id"],
            "sha256": resolved_sources[src["material_id"]].get("sha256"),
            "manifest_object_id": resolved_sources[src["material_id"]].get("manifest_object_id"),
            "ir_sequence_object_id": resolved_sources[src["material_id"]].get("ir_sequence_object_id"),
        }
        for src in normalized_recipe["sources"]
    ]
    return stable_hash(
        {
            "materializer_version": MATERIALIZER_VERSION,
            "recipe": normalized_recipe,
            "source_fingerprints": source_fingerprints,
        }
    )
