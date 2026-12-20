"""Pure admission-time planner; resource liveness is verified by the runtime."""
from app.core.idempotency import stable_hash
from app.core.material_placement import (
    PLACEMENT_V2,
    PLACEMENT_V3,
    SUPPORTED_PLACEMENT_CONTRACTS,
    EffectiveMaterialPlacementPlan,
    MaterialPlacementError,
    route_identity,
    verify_occurrences,
)


def placement_enabled(session, profile, mode, *, has_composite_material: bool = False):
    marker = (session.get("metadata") or {}).get("_relay_material_placement") or {}
    ver = marker.get("contract_version")
    if ver == PLACEMENT_V3 and has_composite_material and profile.get("supports_composite_multimodal_sequence") is True:
        return True
    if (session.get("context_policy") != "conversation"
            or session.get("history_mode", "cumulative") == "ephemeral_turn"
            or profile.get("supports_native_history_material_reuse") is not True):
        return False
    return ver in SUPPORTED_PLACEMENT_CONTRACTS or (
        mode == "enforce_all_verified" and (int(session.get("history_version") or 0) == 0
            or bool(session.get("committed_material_ledger"))))


def plan_effective_materials(*, session, explicit_material_ids, history, profile, material_rows, context_policy="conversation", deduplicate_auto=True, safety_seconds=120, model_history_visible=True):
    marker = (session.get("metadata") or {}).get("_relay_material_placement") or {}
    frozen_ver = marker.get("contract_version")
    contract_version = PLACEMENT_V3 if frozen_ver == PLACEMENT_V3 else PLACEMENT_V2
    history_reuse_enabled = (
        profile.get("supports_native_history_material_reuse") is True
        and session.get("context_policy") == "conversation"
        and session.get("history_mode", "cumulative") != "ephemeral_turn"
    )
    kinds = list(
        (profile.get("history_material_part_kinds") or ())
        if history_reuse_enabled
        else (profile.get("history_material_part_kinds") or profile.get("composite_interleaved_part_kinds") or ())
    )
    if not kinds or not route_identity(session)["connection_spec_hash"] or not route_identity(session)["account_scope_id"]:
        raise MaterialPlacementError("MATERIAL_PLACEMENT_CONTRACT_INVALID")

    ledger = session.get("committed_material_ledger") or []
    if history_reuse_enabled:
        verified = verify_occurrences(session=session, history=history, ledger=ledger, kinds=kinds)
    else:
        if len(history) != int(session.get("history_version") or 0) or not isinstance(ledger, (list, tuple)):
            raise MaterialPlacementError("HISTORY_MATERIAL_OCCURRENCE_CORRUPTED")
        verified = [dict(o) for o in ledger]
        deduplicate_auto = False

    from app.materials.status import UNUSABLE_TERMINAL_OR_RETIRING

    by_id = {str(row["id"]): row for row in material_rows}
    for occ in verified if (model_history_visible and history_reuse_enabled) else []:
        row = by_id.get(occ["material_id"])
        if not row or row.get("sha256") != occ["content_sha256"] or row.get("status") in UNUSABLE_TERMINAL_OR_RETIRING:
            raise MaterialPlacementError("HISTORY_MATERIAL_OCCURRENCE_CORRUPTED")
    explicit = list(dict.fromkeys(explicit_material_ids))
    if context_policy not in {"conversation", "explicit", "session_materials_only"}:
        raise MaterialPlacementError("MATERIAL_PLACEMENT_CONTRACT_INVALID")
    candidates = (list(dict.fromkeys(session.get("material_manifest") or []))
        if context_policy != "explicit" else [])
    inherited = (
        {o.get("logical_parent_material_id") or o["material_id"] for o in verified}
        if (deduplicate_auto and history_reuse_enabled)
        else set()
    )
    auto = [m for m in candidates if m not in explicit and (not deduplicate_auto or m not in inherited)]
    historical = [m for m in candidates if m not in explicit and deduplicate_auto and m in inherited]
    decisions = [{"material_id": m, "disposition": "inject_explicit" if m in explicit else
        "inherit_historical" if m in historical else "inject_auto"} for m in dict.fromkeys(candidates + explicit)]
    plan = {"contract_version": contract_version, "context_policy": context_policy, "deduplicate_auto": deduplicate_auto,
        **({"history_reuse_enabled": history_reuse_enabled} if not history_reuse_enabled else {}),
        "binding_safety_seconds": safety_seconds, "identity": route_identity(session),
        "history_version": int(session.get("history_version") or 0),
        "manifest_hash": stable_hash(session.get("material_manifest") or []),
        "history_digest": stable_hash(history), "history_material_part_kinds": kinds,
        "auto_manifest_candidates": candidates, "current_explicit_material_ids": explicit,
        "verified_history_occurrences": verified, "historical_only_material_ids": historical,
        "current_auto_material_ids": auto, "current_effective_material_ids": auto + explicit,
        "decisions": decisions}
    plan["plan_digest"] = stable_hash(plan)
    return EffectiveMaterialPlacementPlan(plan)
