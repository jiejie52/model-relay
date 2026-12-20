from __future__ import annotations

import hashlib
import json
import logging
from typing import Any

from app.config import Settings
from app.materials.data_plane.materializer.composite import validate_composite_payload
from app.materials.data_plane.parsing.integrity import ParseValidationError
from app.materials.resolver import current_material_io_cache
from app.observability import info as log_info
from app.persistence.object_storage import ObjectLocation, StorageRegistry
from app.protocol_adapters.base import ProviderRequestError
from app.v2_repository import RelayV2Repository

logger = logging.getLogger("model-relay-runtime")


async def expand_for_state(
    repo: RelayV2Repository,
    storage: StorageRegistry,
    settings: Settings,
    state: Any,
) -> None:
    """Expand any ``multimodal_sequence`` composite materials before binding & dispatch seal.

    Strictly executes in ``not_sent`` phase before MaterialBinder and AtomicDispatchSealer.
    For requests containing only flat materials, sets ``composite_expansion = None`` and
    returns immediately so legacy binding/seal hashes remain bit-for-bit identical.
    """
    placement_plan = (state.snapshot or {}).get("material_placement_plan")
    if isinstance(placement_plan, dict):
        effective_ids = [str(x) for x in (placement_plan.get("current_effective_material_ids") or ()) if str(x)]
    else:
        effective_ids = [str(x) for x in (state.material_ids or ()) if str(x)]

    state.composite_expansion = None
    state.expanded_bind_material_ids = None
    state.sealed_ordered_parts = None

    if not effective_ids:
        return

    tenant_id = str(state.request_row["tenant_id"])
    conversation_hash = str(state.request_row["conversation_hash"])
    cache = current_material_io_cache()
    materials_by_id: dict[str, dict[str, Any]] = dict(cache.materials_by_id) if cache is not None else {}

    missing_ids = [mid for mid in dict.fromkeys(effective_ids) if mid not in materials_by_id]
    if missing_ids:
        loaded = await repo.get_materials_map(
            missing_ids,
            tenant_id=tenant_id,
            conversation_hash=conversation_hash,
        )
        materials_by_id.update(loaded)
        if cache is not None:
            cache.materials_by_id.update(loaded)

    from app.materials.status import UNUSABLE_TERMINAL_OR_RETIRING, UNUSABLE_WITH_INFLIGHT, is_material_retiring

    for mid in effective_ids:
        row = materials_by_id.get(mid)
        if not row:
            raise ProviderRequestError("MATERIAL_NOT_FOUND", f"Frozen material {mid} not found")
        if is_material_retiring(row):
            raise ProviderRequestError("MATERIAL_RETIRING", f"Frozen material {mid} is retiring and cannot be used")
        if row.get("status") in UNUSABLE_WITH_INFLIGHT:
            raise ProviderRequestError("MATERIAL_NOT_USABLE", f"Frozen material {mid} is in status {row.get('status')}")
        if row.get("material_kind") == "source_document":
            raise ProviderRequestError(
                "SOURCE_DOCUMENT_REQUIRES_MATERIALIZE",
                f"Material {mid} is a source_document; materialize it before inference",
            )

    has_composite = any(
        (materials_by_id.get(mid) or {}).get("material_kind") == "multimodal_sequence"
        for mid in effective_ids
    )
    if not has_composite:
        return

    # Verify frozen Session & ProtocolProfile certification before expanding composite inputs.
    placement_marker = ((state.session.get("metadata") or {}).get("_relay_material_placement") or {})
    if placement_marker.get("contract_version") != "material-placement/3":
        raise ProviderRequestError(
            "MATERIAL_PLACEMENT_UPGRADE_REQUIRED",
            "Session was frozen without material-placement/3 composite sequence support",
        )
    profile = ((state.session.get("metadata") or {}).get("_relay_route") or {}).get("protocol_profile") or {}
    if profile.get("supports_composite_multimodal_sequence") is not True:
        raise ProviderRequestError(
            "PROTOCOL_COMPOSITE_SEQUENCE_UNSUPPORTED",
            "Frozen ProtocolProfile does not certify composite multimodal sequences",
        )
    allowed_interleaved = set(profile.get("composite_interleaved_part_kinds") or ())
    if not {"text", "image"}.issubset(allowed_interleaved) and "text" not in allowed_interleaved:
        raise ProviderRequestError(
            "PROTOCOL_COMPOSITE_SEQUENCE_UNSUPPORTED",
            "Frozen ProtocolProfile composite_interleaved_part_kinds is invalid",
        )

    slots: list[dict[str, Any]] = []
    bind_ids: list[str] = []
    parent_sha_by_id: dict[str, str] = {}
    visual_count = 0
    composite_text_bytes = 0
    inline_budget = int(
        getattr(settings, "material_inline_prefetch_budget_bytes", 64 * 1024 * 1024)
        or 64 * 1024 * 1024
    )
    max_part_visuals = int(getattr(settings, "material_max_composite_visuals_per_part", 64) or 64)
    max_total_visuals = int(getattr(settings, "material_max_total_visuals_per_request", 128) or 128)

    for mid in effective_ids:
        row = materials_by_id[mid]
        if row.get("material_kind") != "multimodal_sequence":
            slots.append(
                {
                    "kind": "material_ref",
                    "material_id": mid,
                    "parent_material_id": None,
                    "parent_sha256": None,
                    "is_flat": True,
                    "media_kind": "image" if str(row.get("content_type") or "").startswith("image/") else "other",
                    "content_type": str(row.get("content_type") or "application/octet-stream"),
                    "alt_text": str(row.get("filename") or mid),
                }
            )
            if mid not in bind_ids:
                bind_ids.append(mid)
            continue

        composite_oid = row.get("composite_object_id") or row.get("object_id")
        if not composite_oid:
            raise ProviderRequestError("COMPOSITE_OBJECT_MISSING", f"Composite material {mid} has no composite_object_id")

        obj = await repo.get_object(
            str(composite_oid),
            tenant_id=tenant_id,
            conversation_hash=conversation_hash,
        )
        if not obj:
            raise ProviderRequestError("COMPOSITE_OBJECT_MISSING", f"Composite object {composite_oid} not found")
        if cache is not None:
            cache.objects_by_id[str(composite_oid)] = obj

        loc = ObjectLocation(storage_id=obj["storage_id"], bucket=obj["bucket"], key=obj["object_key"])
        raw_bytes = await storage.get(loc.storage_id).get_bytes(loc)
        actual_sha = hashlib.sha256(raw_bytes).hexdigest()
        if (obj.get("sha256") and actual_sha != obj.get("sha256")) or (
            row.get("sha256") and actual_sha != row.get("sha256")
        ):
            raise ProviderRequestError("COMPOSITE_OBJECT_CHECKSUM_MISMATCH", f"Composite object {composite_oid} sha256 mismatch")

        try:
            payload = validate_composite_payload(json.loads(raw_bytes.decode("utf-8")))
        except (UnicodeDecodeError, json.JSONDecodeError, ParseValidationError) as exc:
            raise ProviderRequestError(
                "COMPOSITE_PAYLOAD_INVALID",
                f"Composite material {mid} payload is malformed: {exc}",
            ) from exc
        parent_sha = str(row.get("sha256") or actual_sha)
        parent_sha_by_id[mid] = parent_sha

        lineage = await repo.get_material_lineage(
            tenant_id=tenant_id,
            conversation_hash=conversation_hash,
            parent_material_id=mid,
            relation="composite_child",
        )
        authorized_children = {str(lr["child_material_id"]) for lr in lineage if lr.get("child_material_id")}

        child_ids = [
            str(it["material_id"])
            for it in payload["items"]
            if it.get("kind") == "material_ref" and it.get("material_id")
        ]
        missing_children = [cid for cid in dict.fromkeys(child_ids) if cid not in materials_by_id]
        if missing_children:
            loaded_children = await repo.get_materials_map(
                missing_children,
                tenant_id=tenant_id,
                conversation_hash=conversation_hash,
            )
            materials_by_id.update(loaded_children)
            if cache is not None:
                cache.materials_by_id.update(loaded_children)

        if cache is None:
            raise ProviderRequestError(
                "MATERIAL_IO_SCOPE_MISSING",
                f"Composite expansion for {mid} requires an active material_io_scope",
            )
        text_oid = f"composite_text:{composite_oid}"
        text_pool = bytearray()

        part_visual_count = 0
        for item in payload["items"]:
            ikind = item.get("kind")
            if ikind == "text":
                txt = str(item.get("text") or "")
                if txt:
                    chunk = txt.encode("utf-8")
                    chunk_len = len(chunk)
                    if composite_text_bytes + chunk_len > inline_budget:
                        raise ProviderRequestError(
                            "MATERIAL_INLINE_PREFETCH_BUDGET_EXCEEDED",
                            f"Composite text bytes ({composite_text_bytes + chunk_len}) exceed safety budget ({inline_budget})",
                        )
                    t_start = len(text_pool)
                    text_pool.extend(chunk)
                    t_end = len(text_pool)
                    composite_text_bytes += chunk_len
                    slots.append(
                        {
                            "kind": "text",
                            "text_object_id": text_oid,
                            "text_slice": [t_start, t_end],
                            "text_sha256": hashlib.sha256(chunk).hexdigest(),
                            "text_byte_len": chunk_len,
                            "parent_material_id": mid,
                        }
                    )
            elif ikind == "material_ref":
                cid = str(item["material_id"])
                part_visual_count += 1
                if part_visual_count > max_part_visuals:
                    raise ProviderRequestError(
                        "MATERIAL_VISUAL_LIMIT_EXCEEDED",
                        f"Composite {mid} visual count exceeded per-part limit ({max_part_visuals})",
                    )
                visual_count += 1
                if visual_count > max_total_visuals:
                    raise ProviderRequestError(
                        "MATERIAL_VISUAL_LIMIT_EXCEEDED",
                        f"Expanded visual material count exceeded request limit ({max_total_visuals})",
                    )
                if cid not in authorized_children:
                    raise ProviderRequestError(
                        "COMPOSITE_LINEAGE_VIOLATION",
                        f"Visual child {cid} is not registered in lineage for composite {mid}",
                    )
                crow = materials_by_id.get(cid)
                if is_material_retiring(crow):
                    raise ProviderRequestError(
                        "MATERIAL_RETIRING",
                        f"Visual child {cid} referenced by composite {mid} is retiring",
                    )
                if not crow or crow.get("status") in UNUSABLE_TERMINAL_OR_RETIRING:
                    raise ProviderRequestError(
                        "COMPOSITE_CHILD_UNAVAILABLE",
                        f"Visual child {cid} referenced by composite {mid} is unavailable",
                    )
                if item.get("sha256") and crow.get("sha256") != item.get("sha256"):
                    raise ProviderRequestError(
                        "COMPOSITE_CHILD_CHECKSUM_MISMATCH",
                        f"Visual child {cid} sha256 differs from composite payload",
                    )
                if crow.get("material_kind") in {"source_document", "multimodal_sequence"}:
                    raise ProviderRequestError(
                        "COMPOSITE_CHILD_KIND_INVALID",
                        f"Composite child {cid} has disallowed nested kind {crow.get('material_kind')}",
                    )
                media_kind = str(item.get("media_kind") or "image")
                if allowed_interleaved and media_kind not in allowed_interleaved:
                    raise ProviderRequestError(
                        "PROTOCOL_COMPOSITE_SEQUENCE_UNSUPPORTED",
                        f"Protocol does not allow composite interleaved media kind {media_kind}",
                    )
                slots.append(
                    {
                        "kind": "material_ref",
                        "material_id": cid,
                        "parent_material_id": mid,
                        "parent_sha256": parent_sha,
                        "is_flat": False,
                        "media_kind": str(item.get("media_kind") or "image"),
                        "content_type": str(crow.get("content_type") or item.get("content_type") or "image/png"),
                        "alt_text": str(item.get("alt_text") or crow.get("filename") or cid),
                    }
                )
                if cid not in bind_ids:
                    bind_ids.append(cid)

        if text_pool:
            cache.bytes_by_object_id[text_oid] = bytes(text_pool)
            cache.verified_object_ids.add(text_oid)
        del text_pool, payload, raw_bytes

    state.composite_expansion = {
        "effective_material_ids": effective_ids,
        "bind_material_ids": bind_ids,
        "parent_sha256_by_id": parent_sha_by_id,
        "composite_text_bytes": composite_text_bytes,
        "slots": slots,
    }
    state.expanded_bind_material_ids = bind_ids
    log_info(
        logger,
        "composite_material_expanded",
        request_id=str(getattr(state, "request_id", "") or ""),
        session_id=str(getattr(state, "session_id", "") or ""),
        slot_count=len(slots),
        visual_count=visual_count,
        bind_material_count=len(bind_ids),
        composite_text_bytes=composite_text_bytes,
    )


def build_sealed_ordered_parts(
    expansion: dict[str, Any] | None,
    material_bindings: list[dict[str, Any]],
) -> list[dict[str, Any]] | None:
    if expansion is None:
        return None
    by_id = {str(b.get("material_id")): b for b in material_bindings}
    sealed: list[dict[str, Any]] = []
    for idx, slot in enumerate(expansion.get("slots") or ()):
        if slot.get("kind") == "text":
            sealed.append(
                {
                    "slot_index": idx,
                    "kind": "text",
                    "text_object_id": str(slot.get("text_object_id") or ""),
                    "text_slice": list(slot.get("text_slice") or [0, 0]),
                    "text_sha256": str(slot.get("text_sha256") or ""),
                    "text_byte_len": int(slot.get("text_byte_len") or 0),
                    "parent_material_id": slot.get("parent_material_id"),
                }
            )
        elif slot.get("kind") == "material_ref":
            mid = str(slot["material_id"])
            binding = by_id.get(mid)
            if not binding:
                raise ProviderRequestError(
                    "MATERIAL_BINDING_MISSING",
                    f"Bound snapshot missing for expanded material {mid}",
                )
            sealed.append(
                {
                    "slot_index": idx,
                    "kind": "material_ref",
                    "material_id": mid,
                    "parent_material_id": slot.get("parent_material_id"),
                    "parent_sha256": slot.get("parent_sha256"),
                    "is_flat": bool(slot.get("is_flat", False)),
                    "media_kind": str(slot.get("media_kind") or "image"),
                    "content_type": str(binding.get("content_type") or slot.get("content_type") or "image/png"),
                    "object_id": binding.get("object_id"),
                    "representation": binding.get("representation"),
                    "alt_text": str(slot.get("alt_text") or mid),
                }
            )
    return sealed
