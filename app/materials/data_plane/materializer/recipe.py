from __future__ import annotations

import html
import re
from typing import Any

from app.core.idempotency import stable_hash
from app.materials.data_plane.parsing.integrity import ParseValidationError

RECIPE_SCHEMA_VERSION = "relay-recipe/1"
MATERIALIZER_VERSION = "materializer/1.2"
_SAFE_TAG_RE = re.compile(r"^[A-Z][A-Z0-9_]{1,40}$")
_SAFE_ATTR_KEY_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_.-]{0,63}$")
_MAX_ATTR_VALUE_CHARS = 256


def validate_safe_tag(tag: str | None) -> str | None:
    if tag is None:
        return None
    cleaned = str(tag).strip()
    if not cleaned:
        return None
    if not _SAFE_TAG_RE.match(cleaned):
        raise ParseValidationError(
            "RECIPE_INVALID_WRAP_TAG",
            "container_tag/unit_tag/wrap_tag must match ^[A-Z][A-Z0-9_]{1,40}$",
            status_code=422,
        )
    return cleaned


def _escape_attr_value(value: Any) -> str:
    raw = str(value if value is not None else "")
    raw = raw.replace("\r", " ").replace("\n", " ").replace("[", "\\[").replace("]", "\\]")
    if len(raw) > _MAX_ATTR_VALUE_CHARS:
        raw = raw[:_MAX_ATTR_VALUE_CHARS]
    return html.escape(raw, quote=True)


def validate_wrap_attrs(attrs: dict[str, Any] | None) -> dict[str, str]:
    if not attrs:
        return {}
    if not isinstance(attrs, dict):
        raise ParseValidationError("RECIPE_INVALID_WRAP_ATTRS", "container_attrs/wrap_attrs must be an object", status_code=422)
    out: dict[str, str] = {}
    for k, v in attrs.items():
        key = str(k).strip()
        if not key:
            continue
        if not _SAFE_ATTR_KEY_RE.match(key):
            raise ParseValidationError("RECIPE_INVALID_WRAP_ATTRS", f"Invalid attribute key: {key}", status_code=422)
        out[key] = str(v if v is not None else "")[:_MAX_ATTR_VALUE_CHARS]
    return out


def format_open_tag(tag: str, attrs: dict[str, str] | None = None, *, style: str = "bracket") -> str:
    open_ch, close_ch = ("[", "]") if style != "xml" else ("<", ">")
    if not attrs:
        return f"{open_ch}{tag}{close_ch}"
    rendered = " ".join(f'{k}="{_escape_attr_value(v)}"' for k, v in sorted(attrs.items()))
    return f"{open_ch}{tag} {rendered}{close_ch}"


def format_close_tag(tag: str, *, style: str = "bracket") -> str:
    return f"[/{tag}]" if style != "xml" else f"</{tag}>"


def neutralize_closing_tag(text: str, tag: str | None, *, style: str = "bracket") -> str:
    if not tag or not text:
        return text
    esc = re.escape(tag)
    # Neutralize both bracket and XML closing forms to avoid container breakout.
    text = re.sub(
        rf"\[/\s*{esc}\s*\]",
        lambda m: m.group(0).replace("[", "\\[").replace("]", "\\]"),
        text,
        flags=re.IGNORECASE,
    )
    text = re.sub(
        rf"</\s*{esc}\s*>",
        lambda m: m.group(0).replace("<", "&lt;").replace(">", "&gt;"),
        text,
        flags=re.IGNORECASE,
    )
    return text


def _normalize_output_mode(recipe: dict[str, Any]) -> str:
    raw = str(recipe.get("output_kind") or recipe.get("output_mode") or "multimodal_sequence").strip().lower()
    mapping = {
        "ordered_multimodal_sequence": "multimodal_sequence",
        "multimodal_sequence": "multimodal_sequence",
        "single_copy_text": "text_only",
        "text_only": "text_only",
        "archive_bundle": "archive_bundle",
    }
    if raw not in mapping:
        raise ParseValidationError(
            "RECIPE_INVALID_OUTPUT_MODE",
            "output_kind/output_mode must be ordered_multimodal_sequence, single_copy_text, or archive_bundle",
            status_code=422,
        )
    return mapping[raw]


def _normalize_inline_sections(raw_sections: Any) -> list[dict[str, str]]:
    if not raw_sections:
        return []
    if not isinstance(raw_sections, list):
        raise ParseValidationError("RECIPE_INVALID_SECTIONS", "inline_sections must be an array", status_code=422)
    out: list[dict[str, str]] = []
    for item in raw_sections:
        if not isinstance(item, dict):
            raise ParseValidationError("RECIPE_INVALID_SECTIONS", "Each inline_section must be an object", status_code=422)
        pos = str(item.get("position") or "before_entries").strip().lower()
        if pos not in {"before_entries", "after_entries"}:
            raise ParseValidationError("RECIPE_INVALID_SECTIONS", "inline_section.position must be before_entries or after_entries", status_code=422)
        ctag = validate_safe_tag(item.get("container_tag"))
        content = str(item.get("content") or "")
        out.append(
            {
                "position": pos,
                "section_id": str(item.get("section_id") or "")[:64],
                "container_tag": ctag or "",
                "content": content,
            }
        )
    return out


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

    raw_sources = recipe.get("entries") if recipe.get("entries") is not None else recipe.get("sources")
    if not isinstance(raw_sources, list) or not raw_sources:
        raise ParseValidationError("RECIPE_EMPTY_SOURCES", "Recipe requires at least one source entry", status_code=422)
    if len(raw_sources) > max_recipe_sources:
        raise ParseValidationError("RECIPE_TOO_MANY_SOURCES", f"Recipe exceeds max source count ({max_recipe_sources})", status_code=422)

    output_mode = _normalize_output_mode(recipe)

    requested_max_bytes = recipe.get("max_part_bytes")
    if requested_max_bytes is None:
        max_part_bytes = int(default_max_part_bytes)
    else:
        max_part_bytes = max(512 * 1024, min(int(requested_max_bytes), int(cap_max_part_bytes)))

    on_missing_visual = str(recipe.get("on_missing_visual") or "partial").strip().lower()
    if on_missing_visual not in {"partial", "fail_closed"}:
        raise ParseValidationError("RECIPE_INVALID_POLICY", "on_missing_visual must be partial or fail_closed", status_code=422)

    raw_purpose = str(recipe.get("purpose") or "archive").strip().lower()
    if raw_purpose not in {"archive", "inference_input"}:
        raise ParseValidationError(
            "RECIPE_INVALID_PURPOSE",
            "recipe.purpose must be 'archive' or 'inference_input'",
            status_code=422,
        )

    wrap_style = str(recipe.get("wrap_style") or "bracket").strip().lower()
    if wrap_style not in {"bracket", "xml"}:
        raise ParseValidationError(
            "RECIPE_INVALID_WRAP_STYLE",
            "recipe.wrap_style must be 'bracket' or 'xml'",
            status_code=422,
        )

    normalized_sources: list[dict[str, Any]] = []
    for item in raw_sources:
        if not isinstance(item, dict):
            raise ParseValidationError("RECIPE_INVALID_SOURCE", "Each recipe entry must be an object", status_code=422)
        mid = str(item.get("source_material_id") or item.get("material_id") or "").strip()
        if not mid:
            raise ParseValidationError("RECIPE_MISSING_SOURCE_MATERIAL_ID", "Each recipe entry requires source_material_id/material_id", status_code=422)

        filt = item.get("filter") if isinstance(item.get("filter"), dict) else None
        select = item.get("select") or ({"mode": "source_refs", "source_refs": filt.get("source_refs")} if (filt and filt.get("source_refs")) else {"mode": "all"})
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

        object_types = (
            [str(x).strip().lower() for x in filt["object_types"] if str(x).strip()]
            if (filt and isinstance(filt.get("object_types"), list) and filt["object_types"])
            else None
        )
        wrap_tag = validate_safe_tag(item.get("container_tag") or item.get("wrap_tag"))
        wrap_attrs = validate_wrap_attrs(item.get("container_attrs") if item.get("container_attrs") is not None else item.get("wrap_attrs"))
        unit_tag = validate_safe_tag(item.get("unit_tag"))
        raw_overrides = item.get("unit_attr_overrides") if isinstance(item.get("unit_attr_overrides"), dict) else {}
        unit_attr_overrides = {
            str(ref): validate_wrap_attrs(attrs)
            for ref, attrs in raw_overrides.items()
            if str(ref).strip() and isinstance(attrs, dict)
        }
        visual_handling = item.get("visual_handling") if isinstance(item.get("visual_handling"), dict) else {}

        normalized_sources.append(
            {
                "material_id": mid,
                "role_tag": str(item.get("role_tag") or "").strip() or None,
                "select": norm_select,
                "object_types": object_types,
                "include_visuals": bool(item.get("include_visuals", visual_handling.get("mode", "interleaved_ref") != "omit")),
                "include_tables": bool(item.get("include_tables", True)),
                "include_headers_footers": bool(item.get("include_headers_footers", True)),
                "include_integrity_block": bool(item.get("include_integrity_block", False)),
                "wrap_tag": wrap_tag,
                "wrap_attrs": wrap_attrs,
                "unit_tag": unit_tag,
                "unit_attr_overrides": unit_attr_overrides,
            }
        )

    return {
        "schema_version": RECIPE_SCHEMA_VERSION,
        "output_mode": output_mode,
        "purpose": raw_purpose,
        "wrap_style": wrap_style,
        "max_part_bytes": max_part_bytes,
        "on_missing_visual": on_missing_visual,
        "sources": normalized_sources,
        "inline_sections": _normalize_inline_sections(recipe.get("inline_sections")),
        "preamble_text": str(recipe["preamble_text"]) if recipe.get("preamble_text") is not None else None,
        "epilogue_text": str(recipe["epilogue_text"]) if recipe.get("epilogue_text") is not None else None,
        "deduplicate_visuals_within_part": bool(recipe.get("deduplicate_visuals_within_part", False)),
    }


def compute_recipe_sha256(normalized_recipe: dict[str, Any], resolved_sources: dict[str, dict[str, Any]]) -> str:
    source_fingerprints = [
        {
            "material_id": src["material_id"],
            "sha256": resolved_sources[src["material_id"]].get("sha256"),
            "parser_version": resolved_sources[src["material_id"]].get("parser_version"),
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
