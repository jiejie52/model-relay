from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from datetime import timedelta
import hashlib
import json
import logging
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
from app.materials.data_plane.naming import match_source_ref, scoped_object_id, split_source_ref
from app.materials.data_plane.parsing.integrity import ParseValidationError
from app.observability import error as log_error, info as log_info
from app.persistence.object_storage import ObjectIntegrityError, ObjectLocation, StorageRegistry
from app.storage_paths import material_composite_part_key
from app.utils import utcnow
from app.v2_repository import RelayV2Repository

logger = logging.getLogger("model-relay-data-plane")
_HARD_MAX_SINGLE_OBJECT_BYTES = 16 * 1024 * 1024


class _PartAccumulator:
    """Streaming accumulator keeping in-flight part buffers strictly bounded to one part."""

    def __init__(self) -> None:
        self.items: list[dict[str, Any]] = []
        self.text_bytes: int = 0
        self.text_chars: int = 0
        self.visual_ids: list[str] = []
        self.visual_ref_count: int = 0
        self.source_material_ids: list[str] = []
        self.unit_ids: list[str] = []

    def is_empty(self) -> bool:
        return not self.items

    def append_text(
        self,
        text: str,
        *,
        source_material_id: str | None = None,
        unit_id: str | None = None,
        count_chars: bool = False,
    ) -> None:
        if not text:
            return
        self.text_bytes += len(text.encode("utf-8"))
        if count_chars:
            self.text_chars += len(text)
        if source_material_id and source_material_id not in self.source_material_ids:
            self.source_material_ids.append(source_material_id)
        if unit_id and unit_id not in self.unit_ids:
            self.unit_ids.append(unit_id)
        if self.items and self.items[-1]["kind"] == "text":
            sep = "\n\n" if (not self.items[-1]["text"].endswith("\n") and not text.startswith("\n")) else ""
            self.items[-1]["text"] += sep + text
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
        sha256: str | None,
        source_material_id: str,
        source_ref: str,
        unit_id: str,
        alt_text: str,
    ) -> None:
        if material_id not in self.visual_ids:
            self.visual_ids.append(material_id)
        self.visual_ref_count += 1
        if source_material_id not in self.source_material_ids:
            self.source_material_ids.append(source_material_id)
        if unit_id and unit_id not in self.unit_ids:
            self.unit_ids.append(unit_id)
        self.items.append(
            {
                "kind": "material_ref",
                "material_id": material_id,
                "media_kind": media_kind,
                "content_type": content_type,
                **({"sha256": sha256} if sha256 else {}),
                "source_material_id": source_material_id,
                "source_ref": source_ref,
                "unit_id": unit_id,
                "alt_text": alt_text,
            }
        )


@dataclass
class _MaterializeAccounting:
    selected_units: int = 0
    emitted_units: int = 0
    selected_unit_chars: int = 0
    emitted_unit_chars: int = 0
    excluded_counts: dict[str, int] = field(default_factory=dict)
    unavailable_objects: list[dict[str, Any]] = field(default_factory=list)
    total_bytes: int = 0
    total_chars: int = 0
    referenced_visual_material_ids: list[str] = field(default_factory=list)
    source_lineage: list[dict[str, Any]] = field(default_factory=list)

    def bump_excluded(self, key: str) -> None:
        self.excluded_counts[key] = self.excluded_counts.get(key, 0) + 1


def _unit_matches_select(
    unit: dict[str, Any],
    select: dict[str, Any],
    *,
    src_cfg: dict[str, Any],
    source_filename: str = "",
    accounting: _MaterializeAccounting,
) -> bool:
    if not src_cfg.get("include_headers_footers", True) and unit.get("scope") in {"header", "footer"}:
        accounting.bump_excluded("header_footer")
        return False
    if not src_cfg.get("include_tables", True) and unit.get("kind") == "table":
        accounting.bump_excluded("table")
        return False
    object_types = src_cfg.get("object_types")
    if object_types:
        ukind = str(unit.get("kind") or "").lower()
        vis = unit.get("visual") if isinstance(unit.get("visual"), dict) else None
        vkind = str((vis or {}).get("kind") or "").lower()
        if ukind not in object_types and (not vkind or vkind not in object_types):
            accounting.bump_excluded("object_type")
            return False

    mode = select.get("mode", "all")
    matched = True
    if mode == "unit_ids":
        matched = str(unit.get("unit_id") or "") in set(select.get("unit_ids") or ())
    elif mode == "section_ids":
        matched = str(unit.get("section_id") or "") in set(select.get("section_ids") or ())
    elif mode == "source_refs":
        matched = match_source_ref(
            str(unit.get("source_ref") or ""),
            source_filename,
            set(select.get("source_refs") or ()),
        )
    elif mode == "unit_range":
        idx = int(unit.get("unit_index") or 0)
        start_i = int(select.get("start_unit_index") or 0)
        end_i = select.get("end_unit_index")
        matched = idx >= start_i and (end_i is None or idx <= int(end_i))
    if not matched:
        accounting.bump_excluded("selection_filter")
    return matched


class MaterializerEngine:
    """Sequential, OOM-safe recipe materializer flushing each part immediately to storage."""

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
        from app.materials.status import UNUSABLE_WITH_INFLIGHT, is_material_retiring, material_expires_at_iso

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
            if is_material_retiring(row):
                raise ParseValidationError("MATERIAL_RETIRING", f"Source material {mid} is retiring and cannot be materialized", status_code=409)
            if row.get("status") in UNUSABLE_WITH_INFLIGHT:
                raise ParseValidationError("MATERIAL_NOT_USABLE", f"Source material {mid} is not usable (status={row.get('status')})", status_code=409)
            if row.get("parse_status") != "ready" or not row.get("ir_sequence_object_id"):
                raise ParseValidationError(
                    "RECIPE_SOURCE_NOT_PARSED",
                    f"Source material {mid} must finish structured_ir parsing before materialization",
                    status_code=409,
                )
        until_iso = material_expires_at_iso(self.settings, material_kind="source_document", purpose="source_document")
        if until_iso and hasattr(self.repo, "extend_material_leases_v1"):
            try:
                await self.repo.extend_material_leases_v1(
                    tenant_id=tenant_id,
                    conversation_hash=conversation_hash,
                    material_ids=source_ids,
                    until_iso=until_iso,
                )
            except Exception:
                logger.warning("material_lease_extend_failed", exc_info=True)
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
        try:
            raw = await self.storage.get(loc.storage_id).read_verified_bytes(loc, str(obj.get("sha256") or ""))
        except ObjectIntegrityError as exc:
            raise ParseValidationError("MATERIAL_INTEGRITY_MISMATCH", str(exc), status_code=500) from exc
        return raw.decode("utf-8").splitlines()

    async def _load_source_manifest(
        self,
        *,
        tenant_id: str,
        conversation_hash: str,
        manifest_object_id: str | None,
    ) -> dict[str, Any] | None:
        if not manifest_object_id:
            return None
        obj = await self.repo.get_object(
            str(manifest_object_id),
            tenant_id=tenant_id,
            conversation_hash=conversation_hash,
        )
        if not obj:
            return None
        loc = ObjectLocation(storage_id=obj["storage_id"], bucket=obj["bucket"], key=obj["object_key"])
        try:
            raw = await self.storage.get(loc.storage_id).read_verified_bytes(loc, str(obj.get("sha256") or ""))
        except ObjectIntegrityError as exc:
            raise ParseValidationError("MATERIAL_INTEGRITY_MISMATCH", str(exc), status_code=500) from exc
        return json.loads(raw.decode("utf-8"))

    async def materialize(
        self,
        *,
        tenant_id: str,
        conversation_hash: str,
        recipe: dict[str, Any],
        lease_lost_event: asyncio.Event | None = None,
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
        log_info(
            logger,
            "material_materialize_started",
            tenant_id=tenant_id,
            conversation_hash=conversation_hash,
            recipe_sha256=recipe_sha,
            output_mode=normalized["output_mode"],
            source_count=len(normalized["sources"]),
        )
        try:
            result = await self._materialize_body(
                tenant_id=tenant_id,
                conversation_hash=conversation_hash,
                normalized=normalized,
                sources_map=sources_map,
                recipe_sha=recipe_sha,
                lease_lost_event=lease_lost_event,
            )
            log_info(
                logger,
                "material_materialize_completed",
                tenant_id=tenant_id,
                conversation_hash=conversation_hash,
                recipe_sha256=recipe_sha,
                part_count=result["part_count"],
                total_bytes=result["total_bytes"],
                total_chars=result["total_chars"],
            )
            return result
        except Exception as exc:
            log_error(
                logger,
                "material_materialize_failed",
                tenant_id=tenant_id,
                conversation_hash=conversation_hash,
                recipe_sha256=recipe_sha,
                error_code=getattr(exc, "code", type(exc).__name__),
            )
            raise

    async def _materialize_body(
        self,
        *,
        tenant_id: str,
        conversation_hash: str,
        normalized: dict[str, Any],
        sources_map: dict[str, dict[str, Any]],
        recipe_sha: str,
        lease_lost_event: asyncio.Event | None,
    ) -> dict[str, Any]:
        from app.materials.status import material_expires_at_iso

        max_part_bytes = int(normalized["max_part_bytes"])
        max_visuals_per_part = int(self.settings.material_max_composite_visuals_per_part)
        output_mode = normalized["output_mode"]
        wrap_style = str(normalized.get("wrap_style") or "bracket")
        dedup_visuals = bool(normalized["deduplicate_visuals_within_part"])
        backend = self.storage.get(self.settings.default_storage_id)
        now_dt = utcnow()
        now_iso = now_dt.isoformat()
        target_kind = (
            "archive_bundle"
            if output_mode == "archive_bundle"
            else ("multimodal_sequence" if output_mode == "multimodal_sequence" else "materialized_text")
        )
        expires_at_iso = material_expires_at_iso(
            self.settings,
            material_kind=target_kind,
            purpose=normalized.get("purpose"),
            now=now_dt,
        )

        accounting = _MaterializeAccounting()
        materialized_parts: list[dict[str, Any]] = []
        acc = _PartAccumulator()

        def _check_lease() -> None:
            if lease_lost_event is not None and lease_lost_event.is_set():
                raise ParseValidationError("MATERIAL_TASK_LEASE_LOST", "Material task lease lost during materialization", status_code=409)

        async def flush_part() -> None:
            nonlocal acc
            _check_lease()
            if acc.is_empty():
                return
            p_idx = len(materialized_parts)
            if output_mode == "multimodal_sequence":
                payload = build_composite_payload(
                    recipe_sha256=recipe_sha,
                    part_index=p_idx,
                    part_count=None,
                    items=acc.items,
                    source_material_ids=acc.source_material_ids,
                    unit_ids=acc.unit_ids,
                )
                part_bytes = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
                content_type = "application/vnd.relay.multimodal-sequence+json"
                filename = f"material_part_{p_idx + 1}.composite.json"
                mat_kind = "multimodal_sequence"
                mat_prefix = "mat_seq"
                declared_modalities = list(payload["declared_modalities"])
                visual_ids = list(payload["visual_material_ids"])
            elif output_mode == "archive_bundle":
                bundle_obj = {
                    "schema_version": "relay-archive-bundle/1",
                    "recipe_sha256": recipe_sha,
                    "part_index": p_idx,
                    "source_material_ids": list(acc.source_material_ids),
                    "unit_ids": list(acc.unit_ids),
                    "items": acc.items,
                }
                part_bytes = json.dumps(bundle_obj, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
                content_type = "application/json"
                filename = f"material_archive_{p_idx + 1}.json"
                mat_kind = "archive_bundle"
                mat_prefix = "mat_arc"
                declared_modalities = ["text"]
                visual_ids = list(acc.visual_ids)
            else:
                text_chunks = [it["text"] for it in acc.items if it.get("kind") == "text" and it.get("text")]
                part_bytes = "\n\n".join(text_chunks).encode("utf-8")
                content_type = "text/plain; charset=utf-8"
                filename = f"material_part_{p_idx + 1}.txt"
                mat_kind = "materialized_text"
                mat_prefix = "mat_txt"
                declared_modalities = ["text"]
                visual_ids = []

            if len(part_bytes) > _HARD_MAX_SINGLE_OBJECT_BYTES:
                raise ParseValidationError(
                    "MATERIAL_UNIT_OVERSIZED",
                    f"Single materialized part exceeds hard 16 MiB limit ({len(part_bytes)} bytes)",
                    status_code=413,
                )

            digest = hashlib.sha256(part_bytes).hexdigest()
            obj_id = scoped_object_id(
                "matpart",
                tenant_id=tenant_id,
                conversation_hash=conversation_hash,
                owner_scope_id=f"{recipe_sha}:{p_idx}",
                content_sha256=digest,
                variant=mat_kind,
            )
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

            material_id = f"{mat_prefix}_{stable_hash((tenant_id, conversation_hash, recipe_sha, p_idx, digest))[:24]}"
            idempotency_key = f"materialize:{recipe_sha[:32]}:{p_idx}"
            purpose = "archive" if mat_kind == "archive_bundle" else str(normalized.get("purpose") or "archive")
            mat_meta = {
                "_relay_material_intent": {
                    "purpose": purpose,
                    "inference_usable": mat_kind != "archive_bundle",
                },
                "_relay_material_data_plane": {
                    "recipe_sha256": recipe_sha,
                    "part_index": p_idx,
                    "declared_modalities": declared_modalities,
                    "source_material_ids": list(acc.source_material_ids),
                    "visual_material_ids": visual_ids,
                    "unit_count": len(acc.unit_ids),
                },
            }
            await self.repo.upsert_material(
                {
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
                    "declared_modalities": declared_modalities,
                    "referenced_visual_material_ids": visual_ids,
                    "ordinal": p_idx,
                    "metadata": mat_meta,
                    "created_at": now_iso,
                    **({"expires_at": expires_at_iso} if expires_at_iso else {}),
                }
            )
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
            for src_idx, src_mid in enumerate(acc.source_material_ids):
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

            for vid in visual_ids:
                if vid not in accounting.referenced_visual_material_ids:
                    accounting.referenced_visual_material_ids.append(vid)
            accounting.total_bytes += len(part_bytes)
            accounting.total_chars += acc.text_chars
            materialized_parts.append(
                {
                    "part_index": p_idx,
                    "material_id": material_id,
                    "material_kind": mat_kind,
                    "content_type": content_type,
                    "size_bytes": len(part_bytes),
                    "sha256": digest,
                    "object_id": obj_id,
                    "declared_modalities": declared_modalities,
                    "visual_count": len(visual_ids),
                    "visual_material_ids": visual_ids,
                    "unit_count": len(acc.unit_ids),
                }
            )
            acc = _PartAccumulator()
            del part_bytes

        def _append_section(sec: dict[str, str]) -> str:
            tag = sec.get("container_tag") or ""
            body = neutralize_closing_tag(sec.get("content") or "", tag or None, style=wrap_style)
            if tag:
                return f"{format_open_tag(tag, style=wrap_style)}\n{body}\n{format_close_tag(tag, style=wrap_style)}"
            return body

        if normalized.get("preamble_text"):
            acc.append_text(str(normalized["preamble_text"]), count_chars=True)
        for sec in normalized.get("inline_sections") or ():
            if sec["position"] == "before_entries":
                sec_txt = _append_section(sec)
                if not acc.is_empty() and acc.text_bytes + len(sec_txt.encode("utf-8")) > max_part_bytes:
                    await flush_part()
                acc.append_text(sec_txt, count_chars=True)

        for src_cfg in normalized["sources"]:
            _check_lease()
            mid = src_cfg["material_id"]
            src_row = sources_map[mid]
            select = src_cfg["select"]
            wrap_tag = src_cfg.get("wrap_tag")
            wrap_attrs = src_cfg.get("wrap_attrs") or {}
            unit_tag = src_cfg.get("unit_tag")
            unit_attr_overrides = src_cfg.get("unit_attr_overrides") or {}
            accounting.source_lineage.append(
                {"source_material_id": mid, "source_sha256": src_row.get("sha256"), "parser_version": src_row.get("parser_version")}
            )

            lineage_rows = await self.repo.get_material_lineage(
                tenant_id=tenant_id,
                conversation_hash=conversation_hash,
                parent_material_id=mid,
                relation="derived_visual",
            )
            visual_by_ref: dict[str, dict[str, Any]] = {}
            child_ids: list[str] = []
            for lrow in lineage_rows:
                ref = str(lrow.get("source_ref") or "")
                cid = str(lrow.get("child_material_id") or "")
                if ref:
                    visual_by_ref[ref] = lrow
                    _, bare_ref = split_source_ref(ref)
                    if bare_ref and bare_ref not in visual_by_ref:
                        visual_by_ref[bare_ref] = lrow
                if cid:
                    child_ids.append(cid)
            child_rows_map = (
                await self.repo.get_materials_map(
                    list(dict.fromkeys(child_ids)),
                    tenant_id=tenant_id,
                    conversation_hash=conversation_hash,
                )
                if child_ids
                else {}
            )

            ir_lines = await self._load_source_ir_lines(
                tenant_id=tenant_id,
                conversation_hash=conversation_hash,
                ir_sequence_object_id=str(src_row["ir_sequence_object_id"]),
            )
            src_filename = str(src_row.get("filename") or "")

            opened_tag = False
            for raw_line in ir_lines:
                if not raw_line.strip():
                    continue
                unit = json.loads(raw_line)
                if not _unit_matches_select(
                    unit,
                    select,
                    src_cfg=src_cfg,
                    source_filename=src_filename,
                    accounting=accounting,
                ):
                    continue

                accounting.selected_units += 1
                ukind = unit.get("kind")
                vis_info = unit.get("visual") if isinstance(unit.get("visual"), dict) else None
                uid = str(unit.get("unit_id") or "")
                sref = str(unit.get("source_ref") or "")
                _, bare_sref = split_source_ref(sref)

                if wrap_tag and not opened_tag:
                    open_str = format_open_tag(wrap_tag, wrap_attrs, style=wrap_style) + "\n"
                    if not acc.is_empty() and acc.text_bytes + len(open_str.encode("utf-8")) > max_part_bytes:
                        await flush_part()
                    acc.append_text(open_str, source_material_id=mid, count_chars=True)
                    opened_tag = True

                if ukind == "visual" and vis_info is not None:
                    if not src_cfg.get("include_visuals", True):
                        accounting.bump_excluded("visual")
                        accounting.emitted_units += 1
                        continue
                    if output_mode in {"multimodal_sequence", "archive_bundle"}:
                        vis_lineage = visual_by_ref.get(sref) or (visual_by_ref.get(bare_sref) if bare_sref else None)
                        if vis_lineage is None:
                            accounting.unavailable_objects.append({"source_material_id": mid, "source_ref": sref, "reason": "VISUAL_LINEAGE_MISSING"})
                            if normalized["on_missing_visual"] == "fail_closed":
                                raise ParseValidationError("MATERIALIZE_VISUAL_MISSING", f"Visual child missing for {sref}", status_code=409)
                            raw_txt = str(unit.get("text") or "").strip()
                            if raw_txt:
                                accounting.selected_unit_chars += len(raw_txt)
                                safe_txt = neutralize_closing_tag(raw_txt, wrap_tag, style=wrap_style)
                                if not acc.is_empty() and acc.text_bytes + len(safe_txt.encode("utf-8")) > max_part_bytes:
                                    if wrap_tag and opened_tag:
                                        acc.append_text("\n" + format_close_tag(wrap_tag, style=wrap_style), source_material_id=mid, count_chars=True)
                                    await flush_part()
                                    if wrap_tag:
                                        acc.append_text(format_open_tag(wrap_tag, wrap_attrs, style=wrap_style) + "\n", source_material_id=mid, count_chars=True)
                                        opened_tag = True
                                acc.append_text(safe_txt, source_material_id=mid, unit_id=uid, count_chars=True)
                                accounting.emitted_unit_chars += len(raw_txt)
                            accounting.emitted_units += 1
                            continue

                        child_material_id = str(vis_lineage["child_material_id"])
                        crow = child_rows_map.get(child_material_id)
                        if not crow or crow.get("status") != "ready" or not crow.get("sha256"):
                            raise ParseValidationError("MATERIALIZE_VISUAL_UNAVAILABLE", f"Visual child {child_material_id} is unavailable", status_code=409)
                        if vis_info.get("sha256") and crow.get("sha256") != vis_info.get("sha256"):
                            raise ParseValidationError("MATERIAL_INTEGRITY_MISMATCH", f"Visual child {child_material_id} checksum mismatch", status_code=500)

                        current_visuals = len(acc.visual_ids) if dedup_visuals else acc.visual_ref_count
                        would_exceed_visuals = (
                            current_visuals >= max_visuals_per_part
                            and (child_material_id not in acc.visual_ids or not dedup_visuals)
                        )
                        if not acc.is_empty() and would_exceed_visuals:
                            if wrap_tag and opened_tag:
                                acc.append_text("\n" + format_close_tag(wrap_tag), source_material_id=mid, count_chars=True)
                            await flush_part()
                            if wrap_tag:
                                acc.append_text(format_open_tag(wrap_tag, wrap_attrs, style=wrap_style) + "\n", source_material_id=mid, count_chars=True)
                                opened_tag = True

                        if not (dedup_visuals and child_material_id in acc.visual_ids):
                            acc.append_visual(
                                material_id=child_material_id,
                                media_kind=str(vis_info.get("media_kind") or "image"),
                                content_type=str(crow.get("content_type") or vis_info.get("content_type") or "image/png"),
                                sha256=str(crow["sha256"]),
                                source_material_id=mid,
                                source_ref=sref,
                                unit_id=uid,
                                alt_text=str(vis_info.get("alt_text") or vis_info.get("caption") or vis_info.get("asset_id") or ""),
                            )
                        fallback_txt = str(unit.get("text") or "").strip()
                        if fallback_txt:
                            accounting.selected_unit_chars += len(fallback_txt)
                            safe_txt = neutralize_closing_tag(fallback_txt, wrap_tag, style=wrap_style)
                            tb = len(safe_txt.encode("utf-8"))
                            if not acc.is_empty() and acc.text_bytes + tb > max_part_bytes:
                                if wrap_tag and opened_tag:
                                    acc.append_text("\n" + format_close_tag(wrap_tag, style=wrap_style), source_material_id=mid, count_chars=True)
                                await flush_part()
                                if wrap_tag:
                                    acc.append_text(format_open_tag(wrap_tag, wrap_attrs, style=wrap_style) + "\n", source_material_id=mid, count_chars=True)
                                    opened_tag = True
                            acc.append_text(safe_txt, source_material_id=mid, unit_id=uid, count_chars=True)
                            accounting.emitted_unit_chars += len(fallback_txt)
                        accounting.emitted_units += 1
                        continue

                raw_txt = str(unit.get("text") or "").strip()
                if not raw_txt:
                    accounting.emitted_units += 1
                    continue
                accounting.selected_unit_chars += len(raw_txt)
                safe_txt = neutralize_closing_tag(raw_txt, wrap_tag, style=wrap_style)
                if unit_tag:
                    override_attrs = (
                        unit_attr_overrides.get(sref)
                        or (unit_attr_overrides.get(f"{src_filename}#{bare_sref}") if src_filename and bare_sref else None)
                        or (unit_attr_overrides.get(bare_sref) if bare_sref else None)
                        or {}
                    )
                    u_attrs = {"ref": sref, **override_attrs}
                    safe_txt = (
                        f"{format_open_tag(unit_tag, u_attrs, style=wrap_style)}\n"
                        f"{neutralize_closing_tag(safe_txt, unit_tag, style=wrap_style)}\n"
                        f"{format_close_tag(unit_tag, style=wrap_style)}"
                    )

                tb = len(safe_txt.encode("utf-8"))
                if tb > _HARD_MAX_SINGLE_OBJECT_BYTES:
                    raise ParseValidationError("MATERIAL_UNIT_OVERSIZED", f"Single UNIT {sref or uid} exceeds 16 MiB limit", status_code=413)
                if not acc.is_empty() and acc.text_bytes + tb > max_part_bytes:
                    if wrap_tag and opened_tag:
                        acc.append_text("\n" + format_close_tag(wrap_tag, style=wrap_style), source_material_id=mid, count_chars=True)
                    await flush_part()
                    if wrap_tag:
                        acc.append_text(format_open_tag(wrap_tag, wrap_attrs, style=wrap_style) + "\n", source_material_id=mid, count_chars=True)
                        opened_tag = True
                acc.append_text(safe_txt, source_material_id=mid, unit_id=uid, count_chars=True)
                accounting.emitted_unit_chars += len(raw_txt)
                accounting.emitted_units += 1
                if acc.text_bytes >= max_part_bytes:
                    if wrap_tag and opened_tag:
                        acc.append_text("\n" + format_close_tag(wrap_tag, style=wrap_style), source_material_id=mid, count_chars=True)
                        opened_tag = False
                    await flush_part()

            if wrap_tag and opened_tag:
                acc.append_text("\n" + format_close_tag(wrap_tag, style=wrap_style), source_material_id=mid, count_chars=True)

            if src_cfg.get("include_integrity_block"):
                manifest_obj = await self._load_source_manifest(
                    tenant_id=tenant_id,
                    conversation_hash=conversation_hash,
                    manifest_object_id=src_row.get("manifest_object_id"),
                )
                if manifest_obj:
                    integ_block = json.dumps(
                        {
                            "source_material_id": mid,
                            "completeness": manifest_obj.get("completeness"),
                            "integrity": manifest_obj.get("integrity"),
                            "warnings": manifest_obj.get("warnings"),
                        },
                        ensure_ascii=False,
                        separators=(",", ":"),
                    )
                    if not acc.is_empty() and acc.text_bytes + len(integ_block.encode("utf-8")) > max_part_bytes:
                        await flush_part()
                    acc.append_text(integ_block, source_material_id=mid, count_chars=True)

            del ir_lines

        for sec in normalized.get("inline_sections") or ():
            if sec["position"] == "after_entries":
                sec_txt = _append_section(sec)
                if not acc.is_empty() and acc.text_bytes + len(sec_txt.encode("utf-8")) > max_part_bytes:
                    await flush_part()
                acc.append_text(sec_txt, count_chars=True)
        if normalized.get("epilogue_text"):
            epi = str(normalized["epilogue_text"])
            if not acc.is_empty() and acc.text_bytes + len(epi.encode("utf-8")) > max_part_bytes:
                await flush_part()
            acc.append_text(epi, count_chars=True)

        await flush_part()
        if not materialized_parts:
            raise ParseValidationError("RECIPE_PRODUCED_EMPTY_OUTPUT", "Materialize recipe matched zero content units", status_code=422)

        omitted = max(0, accounting.selected_units - accounting.emitted_units)
        if omitted != 0 or accounting.selected_units != accounting.emitted_units:
            raise ParseValidationError(
                "MATERIALIZE_ACCOUNTING_MISMATCH",
                f"Materialize accounting mismatch: selected={accounting.selected_units} emitted={accounting.emitted_units}",
                status_code=500,
            )

        accounting_summary = {
            "source_unit_count": accounting.selected_units,
            "materialized_unit_count": accounting.emitted_units,
            "omitted_unit_count": omitted,
            "selected_unit_chars": accounting.selected_unit_chars,
            "emitted_unit_chars": accounting.emitted_unit_chars,
            "excluded_counts": accounting.excluded_counts,
            "unavailable_objects": accounting.unavailable_objects,
            "status": "partial" if accounting.unavailable_objects else "complete",
        }

        part_material_ids = [p["material_id"] for p in materialized_parts]
        manifest_material_id: str | None = None
        if len(materialized_parts) > 1:
            manifest_payload = {
                "schema_version": "relay-materialize-manifest/1",
                "recipe_sha256": recipe_sha,
                "output_mode": output_mode,
                "part_count": len(materialized_parts),
                "part_material_ids": part_material_ids,
                "referenced_visual_material_ids": accounting.referenced_visual_material_ids,
                "source_lineage": accounting.source_lineage,
                "accounting": accounting_summary,
                "parts": materialized_parts,
            }
            manifest_bytes = json.dumps(manifest_payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
            m_digest = hashlib.sha256(manifest_bytes).hexdigest()
            m_obj_id = scoped_object_id(
                "matmanifest",
                tenant_id=tenant_id,
                conversation_hash=conversation_hash,
                owner_scope_id=recipe_sha,
                content_sha256=m_digest,
            )
            m_key = material_composite_part_key(self.settings, tenant_id, conversation_hash, m_obj_id, "materialize_manifest.json")
            m_loc = await backend.put_bytes(m_key, manifest_bytes, content_type="application/json")
            await self.repo.upsert_object(
                {
                    "id": m_obj_id,
                    "tenant_id": tenant_id,
                    "conversation_hash": conversation_hash,
                    "storage_id": m_loc.storage_id,
                    "bucket": m_loc.bucket,
                    "object_key": m_loc.key,
                    "sha256": m_digest,
                    "size_bytes": len(manifest_bytes),
                    "content_type": "application/json",
                    "created_at": now_iso,
                }
            )
            manifest_material_id = f"mat_man_{stable_hash((tenant_id, conversation_hash, recipe_sha, m_digest))[:24]}"
            manifest_expires_at = material_expires_at_iso(
                self.settings,
                material_kind="archive_bundle",
                purpose="archive",
                now=now_dt,
            )
            await self.repo.upsert_material(
                {
                    "id": manifest_material_id,
                    "tenant_id": tenant_id,
                    "conversation_hash": conversation_hash,
                    "status": "ready",
                    "idempotency_key": f"materialize:{recipe_sha[:32]}:manifest",
                    "filename": "materialize_manifest.json",
                    "content_type": "application/json",
                    "size_bytes": len(manifest_bytes),
                    "declared_size": len(manifest_bytes),
                    "actual_size": len(manifest_bytes),
                    "sha256": m_digest,
                    "object_id": m_obj_id,
                    "source_kind": "materialized",
                    "source_ref": f"recipe:{recipe_sha[:16]}#manifest",
                    "source_recoverable": False,
                    "durability_policy": "relay_backed",
                    "fallback_policy": "always",
                    "durability": "relay_backed",
                    "material_kind": "archive_bundle",
                    "parse_status": "none",
                    "parse_mode": "none",
                    "recipe_sha256": recipe_sha,
                    "declared_modalities": ["text"],
                    "referenced_visual_material_ids": [],
                    "metadata": {"_relay_material_intent": {"purpose": "archive", "inference_usable": False}},
                    "created_at": now_iso,
                    **({"expires_at": manifest_expires_at} if manifest_expires_at else {}),
                }
            )
            manifest_lineage = [
                {
                    "tenant_id": tenant_id,
                    "conversation_hash": conversation_hash,
                    "child_material_id": manifest_material_id,
                    "parent_material_id": part_mid,
                    "relation": "materialized_part",
                    "source_ref": f"part={part_idx}",
                    "part_index": part_idx,
                    "metadata": {"recipe_sha256": recipe_sha},
                }
                for part_idx, part_mid in enumerate(part_material_ids)
            ]
            if manifest_lineage:
                await self.repo.upsert_material_lineage(manifest_lineage)

        return {
            "schema_version": "relay-materialize-result/1",
            "recipe_sha256": recipe_sha,
            "output_mode": output_mode,
            "part_count": len(materialized_parts),
            "derived_material_id": part_material_ids[0],
            "part_material_ids": part_material_ids,
            "manifest_material_id": manifest_material_id,
            "total_bytes": accounting.total_bytes,
            "total_chars": accounting.total_chars,
            "estimated_tokens": max(1, accounting.total_chars // 2),
            "referenced_visual_material_ids": accounting.referenced_visual_material_ids,
            "source_lineage": accounting.source_lineage,
            "accounting": accounting_summary,
            "parts": materialized_parts,
        }
