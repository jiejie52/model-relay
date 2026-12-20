from __future__ import annotations

from collections import deque
import hashlib
import json
import re
from typing import Any

from app.config import Settings
from app.materials.data_plane.materializer.composite import validate_composite_payload
from app.materials.data_plane.naming import match_source_ref
from app.materials.data_plane.parsing.integrity import ParseValidationError
from app.persistence.object_storage import ObjectIntegrityError, ObjectLocation, StorageRegistry
from app.v2_repository import RelayV2Repository

_UNIT_TAG_BLOCK_RE = re.compile(
    r"\[UNIT\b[^\]]*?\bref=\"([^\"]+)\"[^\]]*\]\n?(.*?)\n?\[/UNIT\]"
    r"|<UNIT\b[^>]*?\bref=\"([^\"]+)\"[^>]*>\n?(.*?)\n?</UNIT>",
    re.DOTALL,
)


def _merge_intervals(ranges: list[tuple[int, int]]) -> list[tuple[int, int]]:
    ordered = sorted(ranges)
    merged: list[list[int]] = []
    for s_val, e_val in ordered:
        if merged and s_val <= merged[-1][1]:
            merged[-1][1] = max(merged[-1][1], e_val)
        else:
            merged.append([s_val, e_val])
    return [(a, b) for a, b in merged]


class MaterialSlicer:
    """Stateless slice reader enforcing strict fail-closed character ceilings (no silent truncation)."""

    def __init__(self, repo: RelayV2Repository, storage: StorageRegistry, settings: Settings) -> None:
        self.repo = repo
        self.storage = storage
        self.settings = settings

    async def slice(
        self,
        *,
        tenant_id: str,
        conversation_hash: str,
        material_id: str,
        unit_ids: list[str] | None = None,
        section_ids: list[str] | None = None,
        source_refs: list[str] | None = None,
        object_types: list[str] | None = None,
        char_ranges: list[dict[str, int]] | None = None,
        start_unit_index: int | None = None,
        end_unit_index: int | None = None,
        context_radius_units: int = 0,
        max_total_chars: int | None = None,
        max_bytes: int | None = None,
        truncate: bool = False,
    ) -> dict[str, Any]:
        if truncate:
            raise ParseValidationError(
                "SLICE_TRUNCATION_FORBIDDEN",
                "Silent slice truncation is forbidden; narrow the selector or request smaller ranges",
                status_code=400,
            )

        row = await self.repo.get_material(
            material_id,
            tenant_id=tenant_id,
            conversation_hash=conversation_hash,
        )
        from app.materials.status import UNUSABLE_TERMINAL_OR_RETIRING, is_material_retiring

        if not row:
            raise ParseValidationError("SLICE_MATERIAL_NOT_FOUND", f"Material {material_id} not found", status_code=404)
        if is_material_retiring(row):
            raise ParseValidationError("MATERIAL_RETIRING", f"Material {material_id} is retiring and cannot be sliced", status_code=409)
        if row.get("status") in UNUSABLE_TERMINAL_OR_RETIRING:
            raise ParseValidationError("MATERIAL_NOT_USABLE", f"Material {material_id} is not usable (status={row.get('status')})", status_code=409)
        mat_kind = str(row.get("material_kind") or "raw")
        source_filename = str(row.get("filename") or material_id)
        is_parsed_ir = row.get("parse_status") == "ready" and bool(row.get("ir_sequence_object_id"))
        is_materialized_text = mat_kind == "materialized_text" and bool(row.get("object_id"))
        is_composite = mat_kind == "multimodal_sequence" and bool(row.get("composite_object_id") or row.get("object_id"))
        if not (is_parsed_ir or is_materialized_text or is_composite):
            raise ParseValidationError("SLICE_MATERIAL_NOT_PARSED", f"Material {material_id} is not ready for slicing", status_code=409)

        hard_char_cap = int(getattr(self.settings, "material_slice_hard_max_chars", 120000) or 120000)
        default_char_cap = int(getattr(self.settings, "material_slice_default_max_chars", 40000) or 40000)
        char_budget = int(max_total_chars) if max_total_chars is not None else default_char_cap
        if char_budget > hard_char_cap:
            raise ParseValidationError(
                "SLICE_LIMIT_EXCEEDED",
                f"Requested max_total_chars ({char_budget}) exceeds hard slice limit ({hard_char_cap})",
                status_code=413,
            )

        byte_budget: int | None = None
        if max_bytes is not None:
            hard_byte_cap = int(self.settings.material_slice_hard_max_bytes)
            if int(max_bytes) > hard_byte_cap:
                raise ParseValidationError(
                    "SLICE_LIMIT_EXCEEDED",
                    f"Requested max_bytes ({max_bytes}) exceeds hard slice byte limit ({hard_byte_cap})",
                    status_code=413,
                )
            byte_budget = int(max_bytes)

        norm_ranges: list[tuple[int, int]] = []
        if char_ranges:
            total_range_chars = 0
            for item in char_ranges:
                s_val = int(item["start"])
                e_val = int(item["end"])
                if s_val < 0 or e_val <= s_val:
                    raise ParseValidationError("SLICE_INVALID_CHAR_RANGE", "char_ranges require 0 <= start < end", status_code=400)
                total_range_chars += e_val - s_val
                norm_ranges.append((s_val, e_val))
            if total_range_chars > char_budget:
                raise ParseValidationError(
                    "SLICE_LIMIT_EXCEEDED",
                    f"Requested char_ranges total ({total_range_chars}) exceeds max_total_chars ({char_budget})",
                    status_code=413,
                )

        target_oid = (
            str(row["ir_sequence_object_id"])
            if is_parsed_ir
            else (str(row.get("composite_object_id") or row["object_id"]) if is_composite else str(row["object_id"]))
        )
        obj = await self.repo.get_object(
            target_oid,
            tenant_id=tenant_id,
            conversation_hash=conversation_hash,
        )
        if not obj:
            raise ParseValidationError("IR_SEQUENCE_OBJECT_MISSING", "Slice source object not found", status_code=404)
        loc = ObjectLocation(storage_id=obj["storage_id"], bucket=obj["bucket"], key=obj["object_key"])
        try:
            raw = await self.storage.get(loc.storage_id).read_verified_bytes(
                loc,
                expected_sha256=str(obj.get("sha256") or ""),
            )
        except ObjectIntegrityError as exc:
            raise ParseValidationError("MATERIAL_INTEGRITY_MISMATCH", str(exc), status_code=500) from exc

        if is_parsed_ir:
            slice_units = [json.loads(line) for line in raw.decode("utf-8").splitlines() if line.strip()]
        elif is_composite:
            try:
                payload = validate_composite_payload(json.loads(raw.decode("utf-8")))
            except (UnicodeDecodeError, json.JSONDecodeError, ParseValidationError) as exc:
                raise ParseValidationError("COMPOSITE_PAYLOAD_INVALID", f"Composite payload invalid: {exc}", status_code=422) from exc
            slice_units = []
            for idx, item in enumerate(payload.get("items") or ()):
                if item.get("kind") == "text":
                    uids = item.get("unit_ids") or []
                    txt = str(item.get("text") or "")
                    slice_units.append(
                        {
                            "unit_id": str(uids[0]) if uids else f"PART{idx + 1:05d}",
                            "unit_index": idx,
                            "kind": "text",
                            "source_ref": str(item.get("source_material_id") or material_id),
                            "section_id": None,
                            "text": txt,
                        }
                    )
                elif item.get("kind") == "material_ref":
                    slice_units.append(
                        {
                            "unit_id": str(item.get("unit_id") or f"VIS{idx + 1:05d}"),
                            "unit_index": idx,
                            "kind": "visual",
                            "source_ref": str(item.get("source_ref") or item.get("material_id") or ""),
                            "section_id": None,
                            "child_material_id": item.get("material_id"),
                            "text": f"[VISUAL ref=\"{item.get('source_ref') or ''}\" material_id=\"{item.get('material_id') or ''}\" alt=\"{item.get('alt_text') or ''}\"]",
                        }
                    )
        else:
            full_text = raw.decode("utf-8", errors="replace")
            matches = list(_UNIT_TAG_BLOCK_RE.finditer(full_text))
            if matches:
                slice_units = []
                for idx, m in enumerate(matches):
                    sref = (m.group(1) or m.group(3) or "").strip()
                    body = (m.group(2) if m.group(2) is not None else (m.group(4) or ""))
                    slice_units.append(
                        {
                            "unit_id": f"TXT{idx + 1:05d}",
                            "unit_index": idx,
                            "kind": "text",
                            "source_ref": sref,
                            "section_id": None,
                            "text": body,
                        }
                    )
            else:
                slice_units = [
                    {
                        "unit_id": f"TXT{idx + 1:05d}",
                        "unit_index": idx,
                        "kind": "text",
                        "source_ref": f"{source_filename}#L{idx + 1}",
                        "section_id": None,
                        "text": line,
                    }
                    for idx, line in enumerate(full_text.splitlines())
                    if line
                ]

        merged_ranges = _merge_intervals(norm_ranges) if norm_ranges else []
        uid_set = set(unit_ids or ())
        sec_set = set(section_ids or ())
        ref_set = set(source_refs or ())
        type_set = {str(t).strip().lower() for t in (object_types or ()) if str(t).strip()}
        has_structural_selector = bool(
            uid_set
            or sec_set
            or ref_set
            or type_set
            or start_unit_index is not None
            or end_unit_index is not None
        )
        has_selector = has_structural_selector or bool(merged_ranges)
        radius = max(0, min(int(context_radius_units or 0), 3))

        selected: list[dict[str, Any]] = []
        selected_ids: set[int] = set()
        used_chars = 0
        used_bytes = 0
        running_char_offset = 0
        prev_window: deque[dict[str, Any]] = deque(maxlen=radius) if radius > 0 else deque(maxlen=0)
        pending_after = 0

        def _append_unit(entry: dict[str, Any], *, text_override: str | None = None, span: tuple[int, int] | None = None) -> None:
            nonlocal used_chars, used_bytes
            key = int(entry["unit_index"])
            if text_override is None and key in selected_ids:
                return
            txt = text_override if text_override is not None else str(entry.get("text") or "")
            u_chars = len(txt)
            u_bytes = len(txt.encode("utf-8"))
            if used_chars + u_chars > char_budget:
                raise ParseValidationError(
                    "SLICE_LIMIT_EXCEEDED",
                    f"Slice exceeds max_total_chars ({char_budget}); narrow selector or reduce context_radius_units",
                    status_code=413,
                )
            if byte_budget is not None and used_bytes + u_bytes > byte_budget:
                raise ParseValidationError(
                    "SLICE_LIMIT_EXCEEDED",
                    f"Slice exceeds max_bytes ({byte_budget}); narrow selector",
                    status_code=413,
                )
            out_unit = dict(entry)
            if text_override is not None:
                out_unit["text"] = txt
            out_unit["char_offset_start"] = span[0] if span else int(entry["_char_start"])
            out_unit["char_offset_end"] = span[1] if span else int(entry["_char_end"])
            out_unit["excerpt_sha256"] = hashlib.sha256(txt.encode("utf-8")).hexdigest()
            out_unit.pop("_char_start", None)
            out_unit.pop("_char_end", None)
            selected.append(out_unit)
            if text_override is None:
                selected_ids.add(key)
            used_chars += u_chars
            used_bytes += u_bytes

        for unit in slice_units:
            txt = str(unit.get("text") or "")
            u_start = running_char_offset
            u_end = u_start + len(txt)
            running_char_offset = u_end + 1
            unit["_char_start"] = u_start
            unit["_char_end"] = u_end

            matched = not has_selector
            if has_structural_selector:
                if uid_set and unit.get("unit_id") in uid_set:
                    matched = True
                if sec_set and unit.get("section_id") in sec_set:
                    matched = True
                if ref_set and match_source_ref(str(unit.get("source_ref") or ""), source_filename, ref_set):
                    matched = True
                if type_set and str(unit.get("kind") or "").lower() in type_set:
                    matched = True
                if start_unit_index is not None or end_unit_index is not None:
                    idx = int(unit.get("unit_index") or 0)
                    s_ok = start_unit_index is None or idx >= int(start_unit_index)
                    e_ok = end_unit_index is None or idx <= int(end_unit_index)
                    if s_ok and e_ok:
                        matched = True

            if matched:
                for prev_u in prev_window:
                    _append_unit(prev_u)
                _append_unit(unit)
                pending_after = radius
            elif pending_after > 0:
                _append_unit(unit)
                pending_after -= 1
            elif merged_ranges:
                # Only emit range slices when the unit was not already selected in full.
                for r_start, r_end in merged_ranges:
                    ov_start = max(u_start, r_start)
                    ov_end = min(u_end, r_end)
                    if ov_start < ov_end:
                        sub = txt[ov_start - u_start : ov_end - u_start]
                        _append_unit(unit, text_override=sub, span=(ov_start, ov_end))

            if radius > 0:
                prev_window.append(unit)

        return {
            "schema_version": "relay-slice-result/1",
            "material_id": material_id,
            "unit_count": len(selected),
            "total_chars": used_chars,
            "total_bytes": used_bytes,
            "truncated": False,
            "units": selected,
        }
