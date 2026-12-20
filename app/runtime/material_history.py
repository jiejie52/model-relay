"""Verify resources referenced by immutable history without rebinding them."""
import asyncio
from datetime import datetime, timedelta, timezone
import logging

from app.core.idempotency import stable_hash
from app.core.material_placement import verify_placement, route_identity
from app.core.provider_binding_state import provider_binding_state_failure_reason
from app.materials.resolver import current_material_io_cache
from app.observability import error as log_error
from app.protocol_adapters.base import ProviderRequestError
from app.utils import utcnow


logger = logging.getLogger("model-relay-material-bindings")


def _generation(value, *, default=None):
    if value is None or value == "":
        return default
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _remaining_ttl_seconds(expires_at):
    if not expires_at:
        return None
    try:
        parsed = datetime.fromisoformat(str(expires_at).replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return int((parsed - utcnow()).total_seconds())
    except (TypeError, ValueError):
        return None


def _log_binding_validation_failure(state, snapshot, row, reason, *, historical, stage=None):
    identity = route_identity(state.session)
    log_error(
        logger,
        "provider_binding_validation_failed",
        request_id=state.request_id,
        session_id=state.session_id,
        material_id=snapshot.get("material_id"),
        connection_id=snapshot.get("connection_id") or identity.get("connection_id"),
        expected_generation=_generation(snapshot.get("binding_generation")),
        actual_generation=_generation(row.get("generation"), default=1) if row else None,
        binding_state=row.get("state") if row else None,
        processing_state=row.get("processing_state") if row else None,
        validation_failure_reason=reason,
        remaining_ttl_seconds=_remaining_ttl_seconds(row.get("expires_at")) if row else None,
        failure_stage=stage or (
            "runtime_historical_binding_validation" if historical
            else "runtime_current_turn_binding_validation"
        ),
        historical=historical,
        failure_class="relay_validation",
    )


async def _prefetch_checked_binding_inputs(repo, snapshots, state):
    """Batch-prefetch materials and provider bindings needed by ``checked_binding``."""
    identity = route_identity(state.session)
    cache = current_material_io_cache()
    materials_by_id = dict(cache.materials_by_id) if cache is not None else {}
    bindings_by_key = {}

    matching = [
        snap for snap in (snapshots or ())
        if (
            snap.get("connection_id") == identity.get("connection_id")
            and snap.get("account_scope_hash") == identity.get("account_scope_id")
        )
    ]
    if not matching:
        return materials_by_id, bindings_by_key

    tenant_id = state.request_row["tenant_id"]
    conversation_hash = state.request_row["conversation_hash"]
    missing_mids = [
        str(s["material_id"])
        for s in matching
        if s.get("material_id") and str(s["material_id"]) not in materials_by_id
    ]
    missing_mids = list(dict.fromkeys(missing_mids))

    binding_groups = {}
    for snap in matching:
        if snap.get("representation") in {"gemini_inline_data", "kimi_inline_text", "kimi_inline_image"} or not snap.get("material_id"):
            continue
        group_key = (snap.get("purpose"), snap.get("representation"))
        binding_groups.setdefault(group_key, []).append(str(snap["material_id"]))

    async def _load_materials():
        if not missing_mids:
            return {}
        if hasattr(repo, "get_materials_map"):
            return await repo.get_materials_map(
                missing_mids, tenant_id=tenant_id, conversation_hash=conversation_hash
            )
        rows = await asyncio.gather(
            *(repo.get_material(mid, tenant_id=tenant_id, conversation_hash=conversation_hash) for mid in missing_mids)
        )
        return {mid: row for mid, row in zip(missing_mids, rows) if row}

    async def _load_bindings(group_key, mids):
        purpose, representation = group_key
        dedup_mids = list(dict.fromkeys(mids))
        if hasattr(repo, "get_provider_bindings_map"):
            fetched = await repo.get_provider_bindings_map(
                dedup_mids,
                connection_id=identity["connection_id"],
                account_scope_hash=identity["account_scope_id"],
                purpose=purpose,
                representation=representation,
            )
        else:
            rows = await asyncio.gather(
                *(
                    repo.get_provider_binding(
                        material_id=mid,
                        connection_id=identity["connection_id"],
                        account_scope_hash=identity["account_scope_id"],
                        purpose=purpose,
                        representation=representation,
                    )
                    for mid in dedup_mids
                )
            )
            fetched = {mid: row for mid, row in zip(dedup_mids, rows) if row}
        return group_key, fetched

    tasks = [_load_materials()] + [_load_bindings(gk, mids) for gk, mids in binding_groups.items()]
    results = await asyncio.gather(*tasks)
    loaded_materials = results[0]
    if loaded_materials:
        materials_by_id.update(loaded_materials)
        if cache is not None:
            cache.materials_by_id.update(loaded_materials)
    for gk, fetched in results[1:]:
        purpose, representation = gk
        for mid, row in fetched.items():
            bindings_by_key[(mid, purpose, representation)] = row
    return materials_by_id, bindings_by_key


async def checked_binding(
    repo,
    snapshot,
    state,
    *,
    historical,
    prefetched_materials=None,
    prefetched_bindings=None,
):
    code = "HISTORICAL_MATERIAL_BINDING_EXPIRED" if historical else "MATERIAL_BINDING_INVALID"
    identity = route_identity(state.session)
    if (snapshot.get("connection_id") != identity["connection_id"]
            or snapshot.get("account_scope_hash") != identity["account_scope_id"]):
        _log_binding_validation_failure(
            state, snapshot, None, "BINDING_SCOPE_MISMATCH", historical=historical,
            stage="runtime_frozen_scope_validation",
        )
        raise ProviderRequestError(code, "Material binding differs from frozen execution scope")

    mid = str(snapshot["material_id"])
    material = (
        prefetched_materials.get(mid)
        if isinstance(prefetched_materials, dict)
        else await repo.get_material(
            mid,
            tenant_id=state.request_row["tenant_id"],
            conversation_hash=state.request_row["conversation_hash"],
        )
    )
    from app.materials.status import UNUSABLE_TERMINAL_OR_RETIRING, is_material_retiring

    if (not material or material.get("sha256") != snapshot.get("content_sha256")
            or material.get("status") in UNUSABLE_TERMINAL_OR_RETIRING):
        retiring = is_material_retiring(material)
        _log_binding_validation_failure(
            state, snapshot, None,
            "MATERIAL_RETIRING" if retiring else "CANONICAL_MATERIAL_INVALID",
            historical=historical,
            stage="runtime_canonical_material_validation",
        )
        if retiring and not historical:
            raise ProviderRequestError("MATERIAL_RETIRING", "Canonical material is retiring and cannot be used")
        raise ProviderRequestError(code, "Canonical material is unavailable or changed")

    if snapshot.get("representation") in {"gemini_inline_data", "kimi_inline_text", "kimi_inline_image"}:
        return {**snapshot, "provider_binding_id": None}

    bind_key = (mid, snapshot.get("purpose"), snapshot.get("representation"))
    row = (
        prefetched_bindings.get(bind_key)
        if isinstance(prefetched_bindings, dict)
        else await repo.get_provider_binding(
            material_id=mid,
            connection_id=identity["connection_id"],
            account_scope_hash=identity["account_scope_id"],
            purpose=snapshot.get("purpose"),
            representation=snapshot.get("representation"),
        )
    )
    if not row:
        _log_binding_validation_failure(
            state, snapshot, None, "BINDING_NOT_FOUND", historical=historical,
        )
        raise ProviderRequestError(code, "Frozen Provider binding is expired, replaced or unavailable")

    state_failure = provider_binding_state_failure_reason(row)
    if state_failure:
        _log_binding_validation_failure(
            state, snapshot, row, state_failure, historical=historical,
        )
        raise ProviderRequestError(code, "Frozen Provider binding is expired, replaced or unavailable")

    expected_generation = _generation(snapshot.get("binding_generation"))
    actual_generation = _generation(row.get("generation"), default=1)
    if expected_generation is None or actual_generation is None or actual_generation != expected_generation:
        _log_binding_validation_failure(
            state, snapshot, row, "BINDING_GENERATION_MISMATCH", historical=historical,
        )
        raise ProviderRequestError(code, "Frozen Provider binding is expired, replaced or unavailable")

    actual_uri = row.get("external_uri") or row.get("file_uri")
    if actual_uri != snapshot.get("external_uri"):
        _log_binding_validation_failure(
            state, snapshot, row, "BINDING_URI_MISMATCH", historical=historical,
        )
        raise ProviderRequestError(code, "Frozen Provider binding is expired, replaced or unavailable")

    expiry = row.get("expires_at")
    try:
        parsed = datetime.fromisoformat(str(expiry).replace("Z", "+00:00")) if expiry else None
        if parsed is not None and parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        margin = int(state.snapshot["material_placement_plan"]["binding_safety_seconds"])
        if parsed is None or parsed <= utcnow() + timedelta(seconds=margin):
            raise ValueError("expired or unknown expiry")
    except (TypeError, ValueError) as exc:
        _log_binding_validation_failure(
            state, snapshot, row, "BINDING_EXPIRED", historical=historical,
        )
        raise ProviderRequestError(
            code, "Historical file lifetime is insufficient; rebuild or migrate the Session"
        ) from exc

    return {**snapshot, "provider_binding_id": str(row["id"]), "expires_at": expiry}

async def verify_and_pin_historical(repo, state):
    placement = state.snapshot["material_placement_plan"]
    if (state.snapshot.get("model_history_visible") is False
            or placement.get("context_policy") in ("explicit", "session_materials_only")):
        return []
    unique_bindings = []
    seen = set()
    for occurrence in placement["verified_history_occurrences"]:
        binding = occurrence["binding"]
        key = (binding["material_id"], binding["binding_generation"], occurrence["part_digest"])
        if key in seen:
            continue
        seen.add(key)
        unique_bindings.append(binding)
    prefetched_materials, prefetched_bindings = await _prefetch_checked_binding_inputs(
        repo, unique_bindings, state
    )
    result = []
    for binding in unique_bindings:
        result.append(
            await checked_binding(
                repo,
                binding,
                state,
                historical=True,
                prefetched_materials=prefetched_materials,
                prefetched_bindings=prefetched_bindings,
            )
        )
    return result


async def bind_for_current_turn(binder, state, bind_legacy):
    # This callback consumes only the IDs already chosen by the execution plane.
    await bind_legacy(state)
    prefetched_materials, prefetched_bindings = await _prefetch_checked_binding_inputs(
        binder.repo, state.material_bindings, state
    )
    snapshots = [
        await checked_binding(
            binder.repo,
            b,
            state,
            historical=False,
            prefetched_materials=prefetched_materials,
            prefetched_bindings=prefetched_bindings,
        )
        for b in state.material_bindings
    ]
    # The installed binding must include the pin identity. bind_for_plan installs
    # the original snapshot; the enriched pin references are separate sealed facts.
    state.historical_pinned_bindings = await binder.verify_and_pin_historical(state)
    expansion = getattr(state, "composite_expansion", None)
    if expansion is not None:
        from app.runtime.composite_expander import build_sealed_ordered_parts

        state.sealed_ordered_parts = build_sealed_ordered_parts(expansion, snapshots)
        snap_by_id = {str(s["material_id"]): s for s in snapshots}
        projected: list[dict] = []
        for idx, slot in enumerate(expansion.get("slots") or ()):
            if slot.get("kind") != "material_ref":
                continue
            mid = str(slot["material_id"])
            projected.append(
                {
                    "binding": snap_by_id[mid],
                    "wire_part_index": idx,
                    "logical_parent_material_id": slot.get("parent_material_id"),
                    "composite_parent_sha256": slot.get("parent_sha256"),
                }
            )
        state.projected_material_occurrences = projected
    else:
        state.projected_material_occurrences = [{"binding": b} for b in snapshots]


def verify_pre_seal_material_invariants(state):
    # The ledger covers the entire committed Session, including turns not
    # projected to this Request. The wire digest checks only visible turns.
    placement = verify_placement(state.snapshot["material_placement_plan"],
        session=state.plan.session_record, history=state.plan.history)
    expansion = getattr(state, "composite_expansion", None)
    expected_bound_ids = (
        list(expansion["bind_material_ids"])
        if expansion is not None
        else list(placement["current_effective_material_ids"])
    )
    if [b["material_id"] for b in state.material_bindings] != expected_bound_ids:
        raise ProviderRequestError("CURRENT_TURN_MATERIAL_BINDING_MISMATCH", "Current bindings differ from the frozen placement")
    physical = state.provider_physical_plan or {}
    protocol = state.snapshot.get("effective_wire_protocol") or state.snapshot.get("protocol")
    has_physical_wire = protocol in {"responses", "gemini_native", "gemini_interactions"}
    current_parts: list = []
    if protocol == "responses":
        current = getattr(state, "_responses_current_user_item", None)
        current_parts = current.get("content") if isinstance(current, dict) else None
        matches = (
            isinstance(current, dict)
            and isinstance(current_parts, list)
            and len(current_parts) >= len(state.projected_material_occurrences) + 1
            and physical.get("protocol") == "responses"
            and physical.get("current_user_hash") == stable_hash(current)
            and physical.get("visible_history_hash") == stable_hash(state.history)
        )
    elif protocol in {"gemini_native", "gemini_interactions"}:
        from app.protocol_adapters.wire_projection.gemini_wire import project_history_contents, project_current_user_content
        current = project_current_user_content(
            state.snapshot,
            material_ids=state.material_ids,
            material_bindings=state.material_bindings,
            sealed_ordered_parts=getattr(state, "sealed_ordered_parts", None),
        )
        current_parts = current.get("parts") or []
        if protocol == "gemini_interactions":
            matches = (physical.get("protocol") == "gemini_interactions"
                       and physical.get("current_user_hash") == stable_hash(current)
                       and physical.get("visible_history_hash") == stable_hash(state.history))
        else:
            full = physical.get("full_uncached_payload") or {}
            matches = full.get("contents") == project_history_contents(state.history) + [current]
    else:
        matches = True
    if not matches:
        raise ProviderRequestError("WIRE_HISTORY_DIGEST_MISMATCH", "Native history or current material placement changed")
    verified = placement["verified_history_occurrences"] if state.snapshot.get("model_history_visible") is not False else []
    if placement.get("context_policy") in ("explicit", "session_materials_only") or placement.get("history_reuse_enabled") is False:
        verified = []
    pins = {(b["material_id"], b["binding_generation"], b.get("external_uri")) for b in state.historical_pinned_bindings}
    if any((o["material_id"], o["binding_generation"], o["binding"].get("external_uri")) not in pins for o in verified):
        raise ProviderRequestError("HISTORICAL_MATERIAL_UNPINNED", "Historical occurrence has no verified resource reference")
    explicit = set(placement["current_explicit_material_ids"])
    sealed_parts = getattr(state, "sealed_ordered_parts", None) or ()
    occurrences = []
    for index, wrapped in enumerate(state.projected_material_occurrences):
        binding = wrapped["binding"]
        wire_idx = wrapped.get("wire_part_index", index)
        logical_parent = wrapped.get("logical_parent_material_id")
        origin_key = logical_parent or binding["material_id"]
        if has_physical_wire:
            part_digest = stable_hash(current_parts[wire_idx])
        elif sealed_parts and wire_idx < len(sealed_parts):
            part_digest = stable_hash(sealed_parts[wire_idx])
        else:
            part_digest = stable_hash({"material_id": binding["material_id"], "content_sha256": binding["content_sha256"]})
        occ_item = {**route_identity(state.session), "source_request_id": state.request_id,
            "material_id": binding["material_id"], "content_sha256": binding["content_sha256"],
            "binding_generation": binding["binding_generation"], "representation_kind": binding["representation"],
            "history_entry_index": placement["history_version"], "user_content_index": 2 * placement["history_version"],
            "part_index": index, "part_digest": part_digest,
            "origin": "request_explicit" if origin_key in explicit else "session_manifest_auto",
            "binding": {k: v for k, v in binding.items() if k != "inline_data"}}
        if expansion is not None:
            occ_item["wire_part_index"] = wire_idx
            if logical_parent is not None:
                occ_item["logical_parent_material_id"] = logical_parent
            if wrapped.get("composite_parent_sha256") is not None:
                occ_item["composite_parent_sha256"] = wrapped["composite_parent_sha256"]
        occurrences.append(occ_item)
    state.projected_material_occurrences = occurrences
    return occurrences
