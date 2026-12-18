from __future__ import annotations

import hashlib
import json
from typing import Any

from app.config import Settings
from app.core.idempotency import stable_hash
from app.materials.data_plane.materializer.composite import build_composite_payload
from app.materials.data_plane.materializer.recipe import (
    compute_recipe_sha256,
    format_close_tag,
    format_open_tag,
    neutralize_closing_tag,
    normalize_recipe,
)
from app.materials.data_plane.parsing.integrity import ParseValidationError
from app.persistence.object_storage import ObjectLocation, StorageRegistry
from app.storage_paths import material_composite_part_key
from app.utils import utcnow
from app.v2_repository import RelayV2Repository


class _PartAccumulator:
    """Streaming accumulator keeping in-flight part buffers strictly bounded."""

    def __init__(self) -> None:
        self.items: list[dict[str, Any]] = []
        self.text_bytes: int = 0
        self.visual_ids: list[str] = []
        self.source_material_ids: list[str] = []
        self.unit_ids: list[str] = []

    def is_empty(self) -> bool:
        return not self.items

    def append_text(self, text: str, *, source_material_id: str | None = None, unit_id: str | None = None) -> None:
        if not text:
            return
        self.text_bytes += len(text.encode("utf-8"))
        if source_material_id and source_material_id not in self.source_material_ids:
            self.source_material_ids.append(source_material_id)
        if unit_id and unit_id not in self.unit_ids:
            self.unit_ids.append(unit_id)
        if self.items and self.items[-1]["kind"] == "text":
            self.items[-1]["text"] += "\n\n" + text if not self.items[-1]["text"].endswith("\n") and not text.startswith("\n") else text
            if unit_id and unit_id not in self.items[-1]["unit_ids"]:
                self.items[-1]["unit_ids"].append(unit_id)
        else:
            self.items.append(
                {
                    "kind": "text",
                    "text": text,
                    "source_material_id": source_material_id,
                    "unit_ids": [unit_id] if unit_id else [],
                }
            )

    def append_visual(
        self,
        *,
        material_id: str,
        media_kind: str,
        content_type: str,
        source_material_id: str,
        source_ref: str,
        unit_id: str,
        alt_text: str,
    ) -> None:
        if material_id not in self.visual_ids:
            self.visual_ids.append(material_id)
        if source_material_id not in self.source_material_ids:
            self.source_material_ids.append(source_material_id)
        if unit_id not in self.unit_ids:
            self.unit_ids.append(unit_id)
        self.items.append(
            {
                "kind": "material_ref",
                "material_id": material_id,
                "media_kind": media_kind,
                "content_type": content_type,
                "source_material_id": source_material_id,
                "source_ref": source_ref,
                "unit_id": unit_id,
                "alt_text": alt_text,
            }
        )


def _unit_matches_select(unit: dict[str, Any], select: dict[str, Any], *, src_cfg: dict[str, Any]) -> bool:
    if not src_cfg.get("include_headers_footers", True) and unit.get("scope") in {"header", "footer"}:
        return False
    if not src_cfg.get("include_tables", True) and unit.get("kind") == "table":
        return False

    mode = select.get("mode", "all")
    if mode == "all":
        return True
    if mode == "unit_ids":
        return str(unit.get("unit_id") or "") in set(select.get("unit_ids") or ())
    if mode == "section_ids":
        return str(unit.get("section_id") or "") in set(select.get("section_ids") or ())
    if mode == "source_refs":
        return str(unit.get("source_ref") or "") in set(select.get("source_refs") or ())
    if mode == "unit_range":
        idx = int(unit.get("unit_index") or 0)
        start_i = int(select.get("start_unit_index") or 0)
        end_i = select.get("end_unit_index")
        return idx >= start_i and (end_i is None or idx <= int(end_i))
    return True


def _split_oversized_text(text: str, max_bytes: int) -> list[str]:
    if len(text.encode("utf-8")) <= max_bytes:
        return [text]
    chunks: list[str] = []
    cur: list[str] = []
    cur_bytes = 0
    for line in text.splitlines(keepends=True):
        lb = len(line.encode("utf-8"))
        if cur and cur_bytes + lb > max_bytes:
            chunks.append("".join(cur))
            cur = [line]
            cur_bytes = lb
        else:
            cur.append(line)
            cur_bytes += lb
    if cur:
        chunks.append("".join(cur))
    return chunks or [text]


class MaterializerEngine:
    """Sequential, OOM-safe recipe materializer producing deterministic composite or text parts."""

    def __init__(self, repo: RelayV2Repository, storage: StorageRegistry, settings: Settings) -> None:
        self.repo = repo
        self.storage = storage
        self.settings = settings

    async def resolve_sources(
        self,
        *,
        tenant_id: str,
        conversation_hash: str,
        normalized_recipe: dict[str, Any],
    ) -> dict[str, dict[str, Any]]:
        source_ids = [s["material_id"] for s in normalized_recipe["sources"]]
        materials_map = await self.repo.get_materials_map(
            source_ids,
            tenant_id=tenant_id,
            conversation_hash=conversation_hash,
        )
        for mid in source_ids:
            row = materials_map.get(mid)
            if not row:
                raise ParseValidationError("RECIPE_SOURCE_NOT_FOUND", f"Source material {mid} not found in tenant/conversation scope", status_code=404)
            if row.get("parse_status") != "ready" or not row.get("ir_sequence_object_id"):
                raise ParseValidationError(
                    "RECIPE_SOURCE_NOT_PARSED",
                    f"Source material {mid} must finish structured_ir parsing before materialization",
                    status_code=409,
                )
        return materials_map

    async def _load_source_ir_lines(
        self,
        *,
        tenant_id: str,
        conversation_hash: str,
        ir_sequence_object_id: str,
    ) -> list[str]:
        obj = await self.repo.get_object(
            ir_sequence_object_id,
            tenant_id=tenant_id,
            conversation_hash=conversation_hash,
        )
        if not obj:
            raise ParseValidationError("IR_SEQUENCE_OBJECT_MISSING", "Source IR sequence object missing", status_code=404)
        loc = ObjectLocation(
            storage_id=obj["storage_id"],
            bucket=obj["bucket"],
            key=obj["object_key"],
        )
        raw = await self.storage.get(loc.storage_id).get_bytes(loc)
        return raw.decode("utf-8").splitlines()

    async def materialize(
        self,
        *,
        tenant_id: str,
        conversation_hash: str,
        recipe: dict[str, Any],
    ) -> dict[str, Any]:
        normalized = normalize_recipe(
            recipe,
            default_max_part_bytes=self.settings.material_max_part_bytes_default,
            cap_max_part_bytes=self.settings.material_max_part_bytes_cap,
            max_recipe_sources=self.settings.material_max_recipe_sources,
        )
        sources_map = await self.resolve_sources(
            tenant_id=tenant_id,
            conversation_hash=conversation_hash,
            normalized_recipe=normalized,
        )
        recipe_sha = compute_recipe_sha256(normalized, sources_map)
        max_part_bytes = int(normalized["max_part_bytes"])
        max_visuals_per_part = int(self.settings.material_max_composite_visuals_per_part)
        output_mode = normalized["output_mode"]

        # Persist flushed parts sequentially one part at a time so multi-source peak RAM stays bounded to ~1 part.
        flushed_specs: list[dict[str, Any]] = []
        acc = _PartAccumulator()
        if normalized.get("preamble_text"):
            acc.append_text(str(normalized["preamble_text"]))

        async def flush_part() -> None:
            nonlocal acc
            if acc.is_empty():
                return
            part_index = len(flushed_specs)
            flushed_specs.append(
                {
                    "part_index": part_index,
                    "items": acc.items,
                    "source_material_ids": acc.source_material_ids,
                    "visual_material_ids": acc.visual_ids,
                    "unit_ids": acc.unit_ids,
                }
            )
            acc = _PartAccumulator()

        # Process each source strictly sequentially (never prefetch all source IRs concurrently).
        for src_cfg in normalized["sources"]:
            mid = src_cfg["material_id"]
            src_row = sources_map[mid]
            select = src_cfg["select"]
            wrap_tag = src_cfg.get("wrap_tag")
            wrap_attrs = src_cfg.get("wrap_attrs") or {}

            # Fetch derived visual lineage for this single source so asset_ids resolve to hosted child material_ids.
            lineage_rows = await self.repo.get_material_lineage(parent_material_id=mid, relation="derived_visual")
            visual_by_ref: dict[str, dict[str, Any]] = {}
            for lrow in lineage_rows:
                ref = str(lrow.get("source_ref") or "")
                if ref:
                    visual_by_ref[ref] = lrow

            ir_lines = await self._load_source_ir_lines(
                tenant_id=tenant_id,
                conversation_hash=conversation_hash,
                ir_sequence_object_id=str(src_row["ir_sequence_object_id"]),
            )

            opened_tag = False
            for raw_line in ir_lines:
                if not raw_line.strip():
                    continue
                unit = json.loads(raw_line)
                if not _unit_matches_select(unit, select, src_cfg=src_cfg):
                    continue

                if wrap_tag and not opened_tag:
                    open_str = format_open_tag(wrap_tag, wrap_attrs) + "\n"
                    if not acc.is_empty() and acc.text_bytes + len(open_str.encode("utf-8")) > max_part_bytes:
                        await flush_part()
                    acc.append_text(open_str, source_material_id=mid)
                    opened_tag = True

                ukind = unit.get("kind")
                vis_info = unit.get("visual") if isinstance(unit.get("visual"), dict) else None
                uid = str(unit.get("unit_id") or "")
                sref = str(unit.get("source_ref") or "")

                if (
                    ukind == "visual"
                    and vis_info is not None
                    and output_mode == "multimodal_sequence"
                    and src_cfg.get("include_visuals", True)
                    and sref in visual_by_ref
                ):
                    child_material_id = str(visual_by_ref[sref]["child_material_id"])
                    would_exceed_visuals = (
                        len(acc.visual_ids) >= max_visuals_per_part
                        and (child_material_id not in acc.visual_ids or not normalized["deduplicate_visuals_within_part"])
                    )
                    if not acc.is_empty() and would_exceed_visuals:
                        if wrap_tag and opened_tag:
                            acc.append_text("\n" + format_close_tag(wrap_tag), source_material_id=mid)
                        await flush_part()
                        if wrap_tag:
                            acc.append_text(format_open_tag(wrap_tag, wrap_attrs) + "\n", source_material_id=mid)
                            opened_tag = True

                    if child_material_id in acc.visual_ids and normalized["deduplicate_visuals_within_part"]:
                        pass
                    else:
                        acc.append_visual(
                            material_id=child_material_id,
                            media_kind=str(vis_info.get("media_kind") or "image"),
                            content_type=str(vis_info.get("content_type") or "image/png"),
                            source_material_id=mid,
                            source_ref=sref,
                            unit_id=uid,
                            alt_text=str(vis_info.get("alt_text") or vis_info.get("caption") or vis_info.get("asset_id") or ""),
                        )
                    # Also append visual fallback/caption context text right after if chart or caption is present.
                    fallback_txt = str(unit.get("text") or "").strip()
                    if fallback_txt:
                        safe_txt = neutralize_closing_tag(fallback_txt, wrap_tag)
                        tb = len(safe_txt.encode("utf-8"))
                        if not acc.is_empty() and acc.text_bytes + tb > max_part_bytes:
                            if wrap_tag and opened_tag:
                                acc.append_text("\n" + format_close_tag(wrap_tag), source_material_id=mid)
                            await flush_part()
                            if wrap_tag:
                                acc.append_text(format_open_tag(wrap_tag, wrap_attrs) + "\n", source_material_id=mid)
                                opened_tag = True
                        acc.append_text(safe_txt, source_material_id=mid, unit_id=uid)
                else:
                    raw_txt = str(unit.get("text") or "").strip()
                    if not raw_txt:
                        continue
                    safe_txt = neutralize_closing_tag(raw_txt, wrap_tag)
                    for sub_txt in _split_oversized_text(safe_txt, max_part_bytes):
                        tb = len(sub_txt.encode("utf-8"))
                        if not acc.is_empty() and acc.text_bytes + tb > max_part_bytes:
                            if wrap_tag and opened_tag:
                                acc.append_text("\n" + format_close_tag(wrap_tag), source_material_id=mid)
                            await flush_part()
                            if wrap_tag:
                                acc.append_text(format_open_tag(wrap_tag, wrap_attrs) + "\n", source_material_id=mid)
                                opened_tag = True
                        acc.append_text(sub_txt, source_material_id=mid, unit_id=uid)

            if wrap_tag and opened_tag:
                acc.append_text("\n" + format_close_tag(wrap_tag), source_material_id=mid)

            # Release reference to lines of previous source immediately before moving to the next source.
            del ir_lines

        if normalized.get("epilogue_text"):
            epi = str(normalized["epilogue_text"])
            if not acc.is_empty() and acc.text_bytes + len(epi.encode("utf-8")) > max_part_bytes:
                await flush_part()
            acc.append_text(epi)

        await flush_part()
        if not flushed_specs:
            raise ParseValidationError("RECIPE_PRODUCED_EMPTY_OUTPUT", "Materialize recipe matched zero content units", status_code=422)

        part_count = len(flushed_specs)
        backend = self.storage.get(self.settings.default_storage_id)
        now_iso = utcnow().isoformat()
        materialized_parts: list[dict[str, Any]] = []

        for spec in flushed_specs:
            p_idx = int(spec["part_index"])
            if output_mode == "multimodal_sequence":
                payload = build_composite_payload(
                    recipe_sha256=recipe_sha,
                    part_index=p_idx,
                    part_count=part_count,
                    items=spec["items"],
                    source_material_ids=spec["source_material_ids"],
                    unit_ids=spec["unit_ids"],
                )
                part_bytes = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
                content_type = "application/vnd.relay.multimodal-sequence+json"
                filename = f"material_part_{p_idx + 1}.composite.json"
                mat_kind = "multimodal_sequence"
                mat_prefix = "mat_seq"
                purpose = "inference_input"
            else:
                text_chunks = [it["text"] for it in spec["items"] if it.get("kind") == "text" and it.get("text")]
                part_bytes = "\n\n".join(text_chunks).encode("utf-8")
                content_type = "text/plain"
                filename = f"material_part_{p_idx + 1}.txt"
                mat_kind = "materialized_text"
                mat_prefix = "mat_txt"
                purpose = "inference_input"

            digest = hashlib.sha256(part_bytes).hexdigest()
            obj_id = f"obj_matpart_{digest[:32]}"
            key = material_composite_part_key(self.settings, tenant_id, conversation_hash, obj_id, filename)
            location = await backend.put_bytes(key, part_bytes, content_type=content_type)
            await self.repo.upsert_object(
                {
                    "id": obj_id,
                    "tenant_id": tenant_id,
                    "conversation_hash": conversation_hash,
                    "storage_id": location.storage_id,
                    "bucket": location.bucket,
                    "object_key": location.key,
                    "sha256": digest,
                    "size_bytes": len(part_bytes),
                    "content_type": content_type,
                    "created_at": now_iso,
                }
            )

            material_id = f"{mat_prefix}_{stable_hash((tenant_id, conversation_hash, recipe_sha, p_idx, part_count, digest))[:24]}"
            idempotency_key = f"materialize:{recipe_sha[:32]}:{p_idx}"
            visual_ids = list(spec["visual_material_ids"]) if output_mode == "multimodal_sequence" else []
            mat_meta = {
                "_relay_material_intent": {
                    "purpose": purpose,
                    "inference_usable": True,
                },
                "_relay_material_data_plane": {
                    "recipe_sha256": recipe_sha,
                    "part_index": p_idx,
                    "part_count": part_count,
                    "source_material_ids": spec["source_material_ids"],
                    "visual_material_ids": visual_ids,
                    "unit_count": len(spec["unit_ids"]),
                },
            }
            mat_row = {
                "id": material_id,
                "tenant_id": tenant_id,
                "conversation_hash": conversation_hash,
                "status": "ready",
                "idempotency_key": idempotency_key,
                "filename": filename,
                "content_type": content_type,
                "size_bytes": len(part_bytes),
                "declared_size": len(part_bytes),
                "actual_size": len(part_bytes),
                "sha256": digest,
                "object_id": obj_id,
                "source_kind": "materialized",
                "source_ref": f"recipe:{recipe_sha[:16]}#part={p_idx}",
                "source_recoverable": False,
                "durability_policy": "relay_backed",
                "fallback_policy": "always",
                "durability": "relay_backed",
                "material_kind": mat_kind,
                "parse_status": "none",
                "parse_mode": "none",
                "composite_object_id": obj_id if mat_kind == "multimodal_sequence" else None,
                "recipe_sha256": recipe_sha,
                "ordinal": p_idx,
                "metadata": mat_meta,
                "created_at": now_iso,
            }
            await self.repo.upsert_material(mat_row)
            await self.repo.upsert_material_fallback(
                {
                    "material_id": material_id,
                    "object_id": obj_id,
                    "storage_id": location.storage_id,
                    "bucket": location.bucket,
                    "object_key": location.key,
                    "sha256": digest,
                    "size_bytes": len(part_bytes),
                    "retention_policy": "materialized",
                    "created_at": now_iso,
                }
            )

            lineage_entries: list[dict[str, Any]] = []
            for src_idx, src_mid in enumerate(spec["source_material_ids"]):
                lineage_entries.append(
                    {
                        "tenant_id": tenant_id,
                        "conversation_hash": conversation_hash,
                        "child_material_id": material_id,
                        "parent_material_id": src_mid,
                        "relation": "materialized_from",
                        "source_ref": f"part:{p_idx}",
                        "part_index": src_idx,
                        "metadata": {"recipe_sha256": recipe_sha},
                    }
                )
            for v_idx, v_mid in enumerate(visual_ids):
                lineage_entries.append(
                    {
                        "tenant_id": tenant_id,
                        "conversation_hash": conversation_hash,
                        "child_material_id": v_mid,
                        "parent_material_id": material_id,
                        "relation": "composite_child",
                        "source_ref": f"part:{p_idx}",
                        "part_index": v_idx,
                        "metadata": {"recipe_sha256": recipe_sha},
                    }
                )
            if lineage_entries:
                await self.repo.upsert_material_lineage(lineage_entries)

            materialized_parts.append(
                {
                    "part_index": p_idx,
                    "material_id": material_id,
                    "material_kind": mat_kind,
                    "content_type": content_type,
                    "size_bytes": len(part_bytes),
                    "sha256": digest,
                    "object_id": obj_id,
                    "visual_count": len(visual_ids),
                    "visual_material_ids": visual_ids,
                    "unit_count": len(spec["unit_ids"]),
                }
            )

        return {
            "schema_version": "relay-materialize-result/1",
            "recipe_sha256": recipe_sha,
            "output_mode": output_mode,
            "part_count": part_count,
            "parts": materialized_parts,
        }
