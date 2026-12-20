from __future__ import annotations

import hashlib
import json
import logging
from typing import Any
from uuid import UUID, uuid4


from app.core.idempotency import caller_intent_hash, request_identity, stable_hash
from app.execution_plane.request_identity import semantic_intent_hash
from app.control_plane.continuation_contracts import IMPLEMENTED_CONTINUATION_PROTOCOLS
from app.control_plane.execution_authorization import execution_authorization
from app.persistence.execution_artifacts import ExecutionArtifacts
from app.runtime.affinity import session_affinity_token
from app.execution_plane.cache_intent_planner import freeze_dual_track_plan
from app.core.context_codec import canonical_structure, normalize_structured_output, freeze_history
from app.execution_plane.context_planner import build_context_plan
from app.execution_plane.cache_intent_resolver import CacheIntentResolver
from app.shared_contracts import CacheDecisionError, ContinuationDecisionError
from app.runtime.cache_economics import reuse_evidence_key, stable_attachment_evidence
from app.execution_plane.semantic_resolver import CAPABILITY_PROFILE_REVISION, ModelOptionError, resolve_model_options, validate_structured_output_capability
from app.observability import error as log_error, info as log_info, warning as log_warning
from app.persistence.object_storage import ObjectLocation
from app.execution_plane.route_resolver import RouteBinding, RouteResolutionError
from app.supabase import SupabaseError
from app.v2_models import SessionRequestCreate
from app.v2_repository import ContinuationSchemaError, log_continuation_schema_error


from app.execution_plane.services import ExecutionRequestError
from app.execution_plane.structured_output import resolve_structured_output, StructuredOutputError
from app.execution_plane.continuation_intent_planner import ContinuationIntentPlanner
from app.execution_plane.contracts import FrozenExecutionPlan

logger = logging.getLogger("model-relay-execution-plane")

from app.execution_plane.acceptance_support import (
    _store_request_json_artifact,
    _validate_materials_for_route,
    prefetch_materials_for_validation,
)

class RequestAcceptor:
    def __init__(self, services):
        self.services = services

    async def accept(self, session_id: UUID, body: SessionRequestCreate, idempotency_key: str, owner: tuple[str, str]):
        thinking_field_present = "think_level" in body.model_fields_set
        services = self.services
        tenant_id, conversation_hash = owner
        repo = services.repo
        session = await repo.get_session(
            session_id, tenant_id=tenant_id, conversation_hash=conversation_hash
        )
        if not session:
            raise ExecutionRequestError(status_code=404, detail="Session not found")

        # A Request can narrow what the model sees, without mutating Session
        # policy, historical material ledgers, route identity or commit semantics.
        session_policy = str(session.get("context_policy") or "conversation")
        request_policy = body.context_policy or session_policy
        if session_policy == "explicit" and request_policy != "explicit":
            raise ExecutionRequestError(422, {"code": "CONTEXT_POLICY_OVERRIDE_NOT_ALLOWED",
                "message": "An explicit Session cannot inherit Session materials or history"})
        model_history_visible = (request_policy == "conversation"
            and session_policy == "conversation"
            and session.get("history_mode", "cumulative") != "ephemeral_turn")
        session_materials_visible = request_policy in {"conversation", "session_materials_only"}

        settings = services.settings
        if str(session.get("execution_pool") or "") != settings.execution_pool:
            raise ExecutionRequestError(
                status_code=409,
                detail={
                    "code": "SESSION_EXECUTION_POOL_MISMATCH",
                    "session_execution_pool": session.get("execution_pool"),
                    "local_execution_pool": settings.execution_pool,
                    "deployment_id": settings.deployment_id,
                },
            )

        provider = str(session["provider"])
        connection_id = str(session.get("connection_id") or "")
        model = str(session["model"])
        caller_version = services.headers.get("x-relay-client-version")
        session_protocol = str(session.get("protocol_version") or "v2.1").lower()
        cache_contract_session = session_protocol.startswith("v3")
        cache_field_explicit = (
            "requested_cache_mode" in body.model_fields_set
            or "requested_cache_mechanism" in body.model_fields_set
        )
        cache_mechanism_explicit = "requested_cache_mechanism" in body.model_fields_set
        if not cache_contract_session and cache_field_explicit:
            raise ExecutionRequestError(
                status_code=409,
                detail={
                    "code": "CACHE_CONTRACT_UPGRADE_REQUIRED",
                    "message": "Create a new Session before requesting cache controls",
                },
            )

        if "_relay_audit" in body.metadata:
            raise ExecutionRequestError(422, {"code": "AUDIT_CONTEXT_OVERRIDE_FORBIDDEN"})

        protected_metadata = [
            str(key) for key in body.metadata if str(key).startswith(("_relay_cache", "_relay_material", "_relay_continuation"))
        ]
        if protected_metadata:
            raise ExecutionRequestError(
                status_code=422,
                detail={
                    "code": "CACHE_CONTROL_OVERRIDE_FORBIDDEN",
                    "message": "Caller metadata cannot override Relay cache-control fields",
                    "fields": protected_metadata,
                },
            )
        if cache_contract_session:
            native_cache_keys = {
                "prompt_cache_key",
                "cache_control",
                "cachedContent",
                "cached_content",
                "cache_ttl",
                "ttl",
            }
            attempted = sorted(native_cache_keys.intersection(body.provider_payload))
            if attempted:
                raise ExecutionRequestError(
                    status_code=422,
                    detail={
                        "code": "CACHE_CONTROL_OVERRIDE_FORBIDDEN",
                        "message": "Provider-native cache controls are server-governed",
                        "fields": attempted,
                    },
                )

        legacy_mismatches: dict[str, Any] = {}
        if body.provider is not None and str(body.provider) != provider:
            legacy_mismatches["provider"] = {"client": body.provider, "session": provider}
        if body.model is not None and str(body.model) != model:
            legacy_mismatches["model"] = {"client": body.model, "session": model}
        if body.connection_id is not None and str(body.connection_id) != connection_id:
            legacy_mismatches["connection_id"] = {"client": body.connection_id, "session": connection_id}
        if legacy_mismatches:
            mode = str(settings.route_legacy_hint_mode or "warn").lower()
            log_warning(
                logger,
                "legacy_request_route_hint_mismatch",
                session_id=str(session_id),
                provider=provider,
                model=model,
                connection_id=connection_id,
                caller_version=caller_version,
                mismatches=legacy_mismatches,
                enforcement="reject" if mode == "strict" else "ignored",
            )
            if mode == "strict":
                raise ExecutionRequestError(
                    status_code=409,
                    detail={
                        "code": "LEGACY_CONNECTION_HINT_MISMATCH",
                        "message": "Request route hints do not match the frozen Session route",
                    },
                )

        policy = ((session.get("metadata") or {}).get("_relay_route") or {}).get("cache_policy") or {}
        governed = policy.get("metadata") or {}
        if cache_contract_session and "requested_cache_mode" not in body.model_fields_set and governed.get("default_mode"):
            default_cache_mode = governed["default_mode"]
            if request_policy == "conversation" and default_cache_mode == "off":
                default_cache_mode = "auto"
            body = body.model_copy(update={"requested_cache_mode": default_cache_mode})
        if cache_contract_session and body.requested_cache_mode == "on" and governed.get("allow_force") is False:
            raise ExecutionRequestError(422, {"code": "CACHE_FORCE_NOT_AUTHORIZED"})
        requested_cache_mode = body.requested_cache_mode if cache_contract_session else None
        public_intent = {
            "input": body.input,
            "instructions": body.instructions,
            "material_ids": body.material_ids,
            "provider": provider,
            "model": model,
            "think_level": body.think_level,
            "execution": body.execution.model_dump(mode="json"),
            "structured_output": body.structured_output,
            "options": body.options,
            # provider_payload remains a public migration input. Even though v3
            # only accepts aliases that can be normalized into canonical options,
            # changing it under the same Idempotency-Key must not silently reuse an
            # earlier Request.
            "provider_payload": body.provider_payload,
            "requested_cache_mode": requested_cache_mode,
            "metadata": body.metadata,
        }
        body_continuation_mode = (
            getattr(body, "continuation_mode", None)
            or (body.metadata or {}).get("continuation_mode")
            or (body.metadata or {}).get("requested_continuation_mode")
        )
        if body.tools is not None:
            public_intent["tools"] = [tool.model_dump(mode="json") for tool in body.tools]
        if body_continuation_mode is not None:
            public_intent["continuation_mode"] = body_continuation_mode
        if body.context_policy is not None:
            public_intent["context_policy"] = body.context_policy
        if cache_contract_session and cache_mechanism_explicit:
            public_intent["requested_cache_mechanism"] = body.requested_cache_mechanism
            public_intent["requested_cache_mechanism_explicit"] = True
        public_intent_hash = caller_intent_hash(public_intent)

        # Cache-aware Requests must replay their original interpretation before any
        # current cache inventory, token measurement or policy is consulted.
        existing = await repo.find_request_by_idempotency(session_id, idempotency_key)
        if existing and existing.get("request_identity_version") in {"relay-request/2.4", "relay-request/2.5"}:
            frozen = await ExecutionArtifacts(repo, services.storage, settings).load_json(
                existing["request_object_id"], tenant_id=tenant_id, conversation_hash=conversation_hash)
            try:
                replay_options = resolve_model_options(provider=frozen["provider"], model=frozen["model"],
                    options=body.options, provider_payload=body.provider_payload, think_level=body.think_level,
                    capability_contract=frozen.get("capability_contract"),
                    field_present=(thinking_field_present if "thinking" in frozen else None),
                    think_level_policy=body.think_level_policy)
                replay_hash = semantic_intent_hash(public_intent, replay_options)
            except (ModelOptionError, ValueError) as exc:
                raise ExecutionRequestError(409, {"code": "IDEMPOTENCY_CONFLICT"}) from exc
            if replay_hash != existing.get("caller_intent_hash"):
                raise ExecutionRequestError(409, {"code": "IDEMPOTENCY_CONFLICT"})
            if existing.get("execution_mode") == "sync" and existing.get("status") == "running" and existing.get("provider_dispatch_state") in {"not_sent", "result_stored"}:
                return await services.inline_scheduler.execute(existing)
            return existing
        if existing and str(existing.get("request_identity_version") or "") == "relay-request/2.3":
            if body.think_level_policy != "prefer":
                raise ExecutionRequestError(409, {"code": "IDEMPOTENCY_CONFLICT"})
            if str(existing.get("caller_intent_hash") or "") != public_intent_hash:
                raise ExecutionRequestError(status_code=409, detail="IDEMPOTENCY_CONFLICT")
            log_info(
                logger,
                "request_idempotent_reuse",
                request_id=existing.get("id"),
                session_id=existing.get("session_id"),
                job_id=existing.get("job_id"),
                execution_mode=existing.get("execution_mode"),
                status=existing.get("status"),
                connection_id=existing.get("connection_id"),
                model=existing.get("model"),
                identity_version="relay-request/2.3",
            )
            if (existing.get("provider_dispatch_state") in {"not_sent", "result_stored"}
                    and existing.get("execution_mode") == "sync"):
                return await services.inline_scheduler.execute(existing)
            return existing

        if existing:
            # Older, non-cache Requests must be compared using their own stored
            # algorithm; never add a new thinking node to an accepted identity.
            frozen = await ExecutionArtifacts(repo, services.storage, settings).load_json(
                existing["request_object_id"], tenant_id=tenant_id, conversation_hash=conversation_hash)
            try:
                replay_options = resolve_model_options(provider=frozen["provider"], model=frozen["model"],
                    options=body.options, provider_payload=body.provider_payload, think_level=body.think_level,
                    capability_contract=frozen.get("capability_contract"),
                    field_present=(thinking_field_present if "thinking" in frozen else None),
                    think_level_policy=body.think_level_policy)
                replay = {**frozen, "input": body.input, "instructions": body.instructions,
                    "material_ids": body.material_ids, "think_level": replay_options.effective_think_level,
                    "options": replay_options.requested_options, "effective_options": replay_options.effective_options,
                    "provider_payload": body.provider_payload, "structured_output": body.structured_output,
                    "execution": body.execution.model_dump(mode="json")}
                # Legacy persisted Requests must not silently accept changing
                # the presence/value of a per-Request override on replay.
                replay.pop("request_context_policy", None)
                if body.context_policy is not None:
                    replay["request_context_policy"] = body.context_policy
                    replay["context_policy"] = request_policy
                if replay_options.thinking is not None: replay["thinking"] = replay_options.thinking
                if request_identity(replay) != existing.get("request_hash"):
                    raise ValueError("request identity differs")
            except (ModelOptionError, ValueError) as exc:
                raise ExecutionRequestError(409, {"code": "IDEMPOTENCY_CONFLICT"}) from exc
            if existing.get("execution_mode") == "sync" and existing.get("provider_dispatch_state") in {"not_sent", "result_stored"}:
                return await services.inline_scheduler.execute(existing)
            return existing

        if not getattr(repo, "_continuation_schema_verified", True) and hasattr(repo, "verify_continuation_schema"):
            try:
                await repo.verify_continuation_schema()
            except ContinuationSchemaError as exc:
                log_continuation_schema_error(logger, exc, session_id=str(session_id))
                raise ExecutionRequestError(
                    status_code=503,
                    detail={
                        "code": "CONTINUATION_SCHEMA_NOT_INSTALLED",
                        "migration": exc.migration,
                        "table": exc.table,
                        "message": str(exc),
                    },
                ) from exc

        pending_pin = None
        session_metadata = session.get("metadata") or {}
        is_v66 = isinstance(session_metadata.get("_relay_cache_v66"), dict)
        if is_v66:
            try:
                selected_route = services.route_resolver.materialize_on_first_request(session, body)
            except RouteResolutionError as exc:
                raise ExecutionRequestError(status_code=409, detail=exc.public_detail()) from exc
            session = {**session, "connection_id": selected_route["connection_id"],
                       "metadata": {**session_metadata, "_relay_route": selected_route}}
            connection_id = str(session["connection_id"])
            effective_instructions = body.instructions
            if effective_instructions is None and session.get("history_mode") == "ephemeral_turn":
                effective_instructions = session.get("frozen_instructions")
            session["system_semantic_hash"] = stable_hash(effective_instructions or "")
            affinity_token = session_affinity_token(settings, session, int(session.get("affinity_epoch") or 1))
            session["session_affinity_token"] = affinity_token
            pending_pin = {
                "route": selected_route,
                "group_hash": (session_metadata.get("_relay_route_group") or {}).get("group_hash"),
                "affinity_token": affinity_token,
                "instructions": effective_instructions,
                "system_semantic_hash": session["system_semantic_hash"],
            }
        else:
            effective_instructions = body.instructions

        effective_material_ids = list(body.material_ids)
        if session_materials_visible and isinstance(session.get("material_manifest"), list):
            effective_material_ids = [str(x) for x in session.get("material_manifest") or []] + effective_material_ids
        effective_material_ids = list(dict.fromkeys(effective_material_ids))
        placement_plan = None
        placement_history = None
        from app.execution_plane.context_material_planner import placement_enabled, plan_effective_materials
        from app.core.material_placement import MaterialPlacementError, placement_summary
        route_for_placement = (session.get("metadata") or {}).get("_relay_route") or {}
        placement_profile = route_for_placement.get("protocol_profile") or {}
        interactions_rules = placement_profile.get("continuation") or {}
        effective_wire_protocol = route_for_placement.get("protocol")
        if request_policy == "explicit" and effective_wire_protocol == "gemini_interactions":
            native_model = str(route_for_placement.get("upstream_model") or model).removeprefix("models/")
            needs_replay_certificate = (
                session_policy == "conversation" and session.get("history_mode", "cumulative") == "cumulative"
            )
            if not needs_replay_certificate or native_model in (interactions_rules.get("native_thought_replay_models") or ()):
                effective_wire_protocol = "gemini_native"
        mode = settings.material_placement_mode
        material_snapshot = None
        has_composite_material = False
        if effective_material_ids:
            material_snapshot = await prefetch_materials_for_validation(
                services,
                material_ids=effective_material_ids,
                tenant_id=tenant_id,
                conversation_hash=conversation_hash,
            )
            has_composite_material = any(
                (material_snapshot.materials_by_id.get(str(mid)) or {}).get("material_kind") == "multimodal_sequence"
                for mid in effective_material_ids
            )
        if placement_enabled(session, placement_profile, mode, has_composite_material=has_composite_material):
            artifacts = ExecutionArtifacts(repo, services.storage, settings)
            placement_history = (await artifacts.load_json(session["history_object_id"],
                tenant_id=tenant_id, conversation_hash=conversation_hash)) if session.get("history_object_id") else []
            ledger = session.get("committed_material_ledger") or []
            if not isinstance(ledger, list) or any(not isinstance(o, dict) or not isinstance(o.get("material_id"), str) for o in ledger):
                raise ExecutionRequestError(409, {"code": "HISTORY_MATERIAL_OCCURRENCE_CORRUPTED"})
            check_ids = list(dict.fromkeys(effective_material_ids + [o["material_id"] for o in ledger]))
            if any(mid not in (material_snapshot.materials_by_id if material_snapshot else {}) for mid in check_ids):
                material_snapshot = await prefetch_materials_for_validation(
                    services,
                    material_ids=check_ids,
                    tenant_id=tenant_id,
                    conversation_hash=conversation_hash,
                )
            canonical_rows = [
                material_snapshot.materials_by_id[str(mid)]
                for mid in check_ids
                if material_snapshot is not None and str(mid) in material_snapshot.materials_by_id
            ]
            reuse_active = (
                placement_profile.get("supports_native_history_material_reuse") is True
                and session.get("context_policy") == "conversation"
                and session.get("history_mode", "cumulative") != "ephemeral_turn"
            )
            try:
                placement_plan = plan_effective_materials(session=session, explicit_material_ids=body.material_ids,
                    history=placement_history, profile=placement_profile, material_rows=canonical_rows,
                    context_policy=request_policy,
                    deduplicate_auto=model_history_visible and reuse_active and mode not in {"legacy_v1", "shadow"},
                    model_history_visible=model_history_visible and reuse_active,
                    safety_seconds=settings.historical_material_safety_seconds).canonical()
            except MaterialPlacementError as exc:
                raise ExecutionRequestError(409, {"code": exc.code}) from exc
            effective_material_ids = placement_plan["current_effective_material_ids"]
            log_info(logger, "material_placement_planned", session_id=str(session_id), **placement_summary(placement_plan))
            if mode == "shadow":
                shadow = plan_effective_materials(session=session, explicit_material_ids=body.material_ids,
                    history=placement_history, profile=placement_profile, material_rows=canonical_rows,
                    context_policy=request_policy, deduplicate_auto=model_history_visible,
                    model_history_visible=model_history_visible).canonical()
                log_info(logger, "material_placement_shadow", session_id=str(session_id),
                    shadow_auto_materials_skipped=len(shadow["historical_only_material_ids"]),
                    actual_auto_materials_skipped=0, actual_projection="legacy_v1")
        elif mode == "shadow" and placement_profile.get("supports_native_history_material_reuse"):
            log_info(logger, "material_placement_shadow", session_id=str(session_id),
                verified_ledger_available=bool(session.get("committed_material_ledger")), actual_contract="material-placement/1")

        if material_snapshot is None and effective_material_ids:
            material_snapshot = await prefetch_materials_for_validation(
                services,
                material_ids=effective_material_ids,
                tenant_id=tenant_id,
                conversation_hash=conversation_hash,
            )

        session_metadata = session.get("metadata") if isinstance(session.get("metadata"), dict) else {}
        frozen_route = session_metadata.get("_relay_route") if isinstance(session_metadata.get("_relay_route"), dict) else {}
        if frozen_route:
            session_route = RouteBinding(
                provider=provider,
                model=model,
                connection_id=connection_id,
                route_revision=str(frozen_route.get("route_revision") or "legacy"),
                route_binding_hash=str(frozen_route.get("route_binding_hash") or ""),
                account_scope_hash=str(frozen_route.get("account_scope_hash") or ""),
                inference_adapter_version=str(frozen_route.get("inference_adapter_version") or "unknown"),
                file_adapter_version=(str(frozen_route.get("file_adapter_version")) if frozen_route.get("file_adapter_version") else None),
                execution_pool=str(session.get("execution_pool") or settings.execution_pool),
                purpose="request",
                capability_revision=str(frozen_route.get("capability_revision") or CAPABILITY_PROFILE_REVISION),
                offering_id=(str(frozen_route.get("offering_id")) if frozen_route.get("offering_id") else None),
                channel_id=(str(frozen_route.get("channel_id")) if frozen_route.get("channel_id") else None),
                protocol=(str(frozen_route.get("protocol")) if frozen_route.get("protocol") else None),
                capability_contract_id=(str(frozen_route.get("capability_contract_id")) if frozen_route.get("capability_contract_id") else None),
                capability_contract_hash=(str(frozen_route.get("capability_contract_hash")) if frozen_route.get("capability_contract_hash") else None),
                capability_contract=(dict(frozen_route.get("capability_contract")) if isinstance(frozen_route.get("capability_contract"), dict) else None),
                protocol_profile_id=(str(frozen_route.get("protocol_profile_id")) if frozen_route.get("protocol_profile_id") else None),
                protocol_profile_hash=(str(frozen_route.get("protocol_profile_hash")) if frozen_route.get("protocol_profile_hash") else None),
                protocol_profile=(dict(frozen_route.get("protocol_profile")) if isinstance(frozen_route.get("protocol_profile"), dict) else None),
                cache_policy_id=(str(frozen_route.get("cache_policy_id")) if frozen_route.get("cache_policy_id") else None),
                cache_policy_hash=(str(frozen_route.get("cache_policy_hash")) if frozen_route.get("cache_policy_hash") else None),
                cache_policy=(dict(frozen_route.get("cache_policy")) if isinstance(frozen_route.get("cache_policy"), dict) else None),
                cache_contract_hash=(str(frozen_route.get("cache_contract_hash")) if frozen_route.get("cache_contract_hash") else None),
                cache_contract=(dict(frozen_route.get("cache_contract")) if isinstance(frozen_route.get("cache_contract"), dict) else None),
                control_plane_hash=(str(frozen_route.get("control_plane_hash")) if frozen_route.get("control_plane_hash") else None),
                capability_requirements=(dict(frozen_route.get("capability_requirements")) if isinstance(frozen_route.get("capability_requirements"), dict) else {}),
                observed_model_policy=str(frozen_route.get("observed_model_policy") or "audit"),
                connection_identity_hash=frozen_route.get("connection_identity_hash"),
                upstream_model=frozen_route.get("upstream_model"),
                quota=(dict(frozen_route.get("quota")) if isinstance(frozen_route.get("quota"), dict) else {}),
            )
            await _validate_materials_for_route(
                services,
                material_ids=effective_material_ids,
                tenant_id=tenant_id,
                conversation_hash=conversation_hash,
                route=session_route,
                snapshot=material_snapshot,
                session=session,
            )

        material_hashes: dict[str, str] = {}
        material_rows: list[dict[str, Any]] = []
        material_total_bytes = 0
        from app.materials.status import UNUSABLE_WITH_INFLIGHT, is_material_retiring

        for material_id in effective_material_ids:
            material = (
                material_snapshot.materials_by_id.get(str(material_id))
                if material_snapshot is not None
                else None
            )
            if is_material_retiring(material):
                raise ExecutionRequestError(
                    status_code=409,
                    detail={"code": "MATERIAL_RETIRING", "message": "材料已过期正在回收，请重新上传或物化。", "material_id": material_id},
                )
            if not material or material.get("status") in UNUSABLE_WITH_INFLIGHT:
                raise ExecutionRequestError(status_code=409, detail=f"Material is not usable: {material_id}")
            material_rows.append(material)
            if material.get("material_kind") == "multimodal_sequence":
                from app.execution_plane.acceptance_support import _composite_visual_ids
                child_hashes = [
                    [cid, str((material_snapshot.materials_by_id.get(cid) or {}).get("sha256") or "")]
                    for cid in _composite_visual_ids(material)
                ]
                material_hashes[material_id] = stable_hash({
                    "sha256": str(material.get("sha256") or ""),
                    "children": child_hashes,
                })
            else:
                material_hashes[material_id] = str(material.get("sha256") or "")
            raw_size = material.get("actual_size")
            if raw_size is None:
                raw_size = material.get("size_bytes")
            if raw_size is None:
                raise ExecutionRequestError(
                    status_code=409,
                    detail={"code": "MATERIAL_SIZE_MISSING", "material_id": material_id},
                )
            material_total_bytes += int(raw_size)

        if provider == "gemini":
            transport_policy = (session.get("metadata") or {}).get("_relay_material_transport") or {}
            inline_limit = int(transport_policy.get("threshold_bytes") or
                getattr(settings, "gemini_cache_inline_fallback_limit_bytes", 70 * 1024 * 1024))
            external_transport = (material_total_bytes <= inline_limit if transport_policy.get("threshold_inclusive")
                                  else material_total_bytes < inline_limit)
            log_info(
                logger,
                "gemini_request_size_calculated",
                session_id=str(session_id),
                provider=provider,
                model=model,
                connection_id=connection_id,
                material_count=len(effective_material_ids),
                material_total_bytes=material_total_bytes,
                cache_inline_fallback_limit_bytes=inline_limit,
                selected_transport=(
                    "inline_cache_no_files"
                    if external_transport
                    else "hybrid_inline_cache_files"
                ),
                cache_branch=(
                    "inline_all_stable_materials_no_files_api"
                    if external_transport
                    else "inline_small_stable_subset_files_for_remaining"
                ),
                decision_source="relay_request_material_sum_authoritative",
            )

        try:
            resolved_options = resolve_model_options(
                provider=provider,
                model=model,
                options=body.options,
                provider_payload=body.provider_payload,
                think_level=body.think_level,
                field_present=thinking_field_present,
                think_level_policy=body.think_level_policy,
                capability_contract=(
                    dict(frozen_route.get("capability_contract"))
                    if isinstance(frozen_route.get("capability_contract"), dict)
                    else None
                ),
            )
            structured_output_guarantee = validate_structured_output_capability(
                provider=provider,
                model=model,
                structured_output=body.structured_output,
                capability_contract=(
                    dict(frozen_route.get("capability_contract"))
                    if isinstance(frozen_route.get("capability_contract"), dict)
                    else None
                ),
            )
        except ModelOptionError as exc:
            log_warning(
                logger,
                "model_options_rejected",
                raw_think_level=body.think_level,
                think_level_source=("omitted" if not thinking_field_present else "explicit_empty" if body.think_level is None or not body.think_level.strip() else "caller_explicit"),
                think_level_policy=body.think_level_policy,
                entry_point=services.entry_point,
                frozen_contract_id=frozen_route.get("capability_contract_id"),
                session_id=str(session_id),
                provider=provider,
                model=model,
                code=exc.code,
                option=exc.option,
                capability_revision=exc.public_detail().get("capability_revision"),
                failure_class="client",
            )
            raise ExecutionRequestError(status_code=422, detail=exc.public_detail()) from exc

        if cache_contract_session:
            public_intent_hash = semantic_intent_hash(public_intent, resolved_options)

        frozen_capability_revision = str(frozen_route.get("capability_revision") or "")
        frozen_contract = frozen_route.get("capability_contract")
        if (
            not isinstance(frozen_contract, dict)
            and frozen_capability_revision
            and frozen_capability_revision != resolved_options.capability_revision
        ):
            raise ExecutionRequestError(
                status_code=409,
                detail={
                    "code": "CAPABILITY_PROFILE_CHANGED_RECREATE_SESSION",
                    "message": "The Session froze an older model-option capability profile; create a new Session before submitting a new Request",
                    "session_capability_revision": frozen_capability_revision,
                    "current_capability_revision": resolved_options.capability_revision,
                },
            )

        if resolved_options.thinking is not None:
            log_info(logger, "thinking_semantics_resolved", session_id=str(session_id),
                raw_think_level=body.think_level, think_level_source=resolved_options.thinking["source"],
                think_level_policy=body.think_level_policy, requested_intent=resolved_options.thinking["requested_intent"],
                effective_thinking=resolved_options.thinking["effective"], mapping_rule_id=resolved_options.thinking["mapping_rule_id"],
                mapping_reason=resolved_options.thinking["mapping_reason"], frozen_contract_id=frozen_route.get("capability_contract_id"),
                entry_point=services.entry_point)
        for warning in resolved_options.warnings:
            log_warning(
                logger,
                "model_options_compatibility_warning",
                session_id=str(session_id),
                provider=provider,
                model=model,
                warning=warning,
                capability_revision=resolved_options.capability_revision,
            )

        from app.core.continuation_fingerprint import HEAD_PROJECTION_VERSION, normalize_context_head
        retention = frozen_route.get("upstream_retention")
        if (tenant_id in getattr(settings, "zero_data_retention_tenants", ())
                or session_metadata.get("zero_data_retention") is True):
            from app.control_plane.upstream_retention import resolve_upstream_retention
            retention = resolve_upstream_retention(tenant_zdr=True)
        versioned_head = frozen_route.get("upstream_retention") is not None
        tools = public_intent.get("tools")
        if tools is not None:
            allowed_tools = ((frozen_route.get("protocol_profile") or {}).get("metadata") or {}).get("hosted_tools") or []
            if (not versioned_head or not cache_contract_session
                    or any(tool["type"] not in allowed_tools for tool in tools)
                    or len({tool["type"] for tool in tools}) != len(tools)):
                raise ExecutionRequestError(422, {"code": "TOOLS_NOT_AUTHORIZED"})
        base_snapshot = {
            "audit_context": {"entry_point": services.entry_point},
            "protocol_profile": frozen_route.get("protocol_profile"),
            "protocol_profile_hash": frozen_route.get("protocol_profile_hash"),
            "execution_authorization": dict(execution_authorization(frozen_route.get("execution_authorization"))),
            "session_id": str(session_id),
            "tenant_id": tenant_id,
            "conversation_hash": conversation_hash,
            "input": body.input,
            "instructions": effective_instructions,
            "material_ids": body.material_ids,
            # Only explicitly supplied overrides appear in legacy identities;
            # old accepted Request snapshots remain bit-for-bit compatible.
            **({"request_context_policy": body.context_policy} if body.context_policy is not None else {}),
            "context_policy": request_policy,
            "model_history_visible": model_history_visible,
            "tools": tools if tools is not None else (body.provider_payload or {}).get("tools"),
            **({"upstream_retention": retention} if retention is not None else {}),
            **({"head_format": HEAD_PROJECTION_VERSION,
                "normalized_head": normalize_context_head(effective_instructions, tools, frozen_route.get("protocol_profile")),
                "response_completion_contract": "responses-completion/1"}
               if versioned_head else {}),
            "effective_material_ids": effective_material_ids,
            "material_hashes": material_hashes,
            "material_total_bytes": material_total_bytes,
            "provider": provider,
            "connection_id": connection_id,
            "connection_identity_hash": frozen_route.get("connection_identity_hash"),
            **({k:frozen_route[k] for k in ('connection_contract_version','connection_spec_hash','account_scope_id')} if frozen_route.get('connection_contract_version')==2 else {}),
            "upstream_model": frozen_route.get("upstream_model"),
            "model": model,
            "offering_id": frozen_route.get("offering_id") if frozen_route else None,
            "channel_id": frozen_route.get("channel_id") if frozen_route else None,
            "protocol": frozen_route.get("protocol") if frozen_route else None,
            **({"effective_wire_protocol": effective_wire_protocol}
               if effective_wire_protocol != frozen_route.get("protocol")
               else {}),
            "control_plane_hash": frozen_route.get("control_plane_hash") if frozen_route else None,
            "route_revision": frozen_route.get("route_revision") if frozen_route else None,
            "route_binding_hash": frozen_route.get("route_binding_hash") if frozen_route else None,
            "capability_revision": resolved_options.capability_revision,
            "capability_contract_id": frozen_route.get("capability_contract_id") if frozen_route else None,
            "capability_contract_hash": frozen_route.get("capability_contract_hash") if frozen_route else None,
            "capability_contract": (dict(frozen_route.get("capability_contract")) if isinstance(frozen_route.get("capability_contract"), dict) else None),
            "continuation_contract": frozen_route.get("continuation_contract"),
            "continuation_contract_hash": frozen_route.get("continuation_contract_hash"),
            "continuation_policy_id": frozen_route.get("continuation_policy_id"),
            "continuation_policy": frozen_route.get("continuation_policy"),
            "continuation_policy_hash": frozen_route.get("continuation_policy_hash"),
            **({"continuation_mode_explicit": True} if body_continuation_mode is not None else {}),
            "observed_model_policy": str(frozen_route.get("observed_model_policy") or "audit") if frozen_route else "audit",
            **({"thinking": resolved_options.thinking} if resolved_options.thinking is not None else {}),
            "requested_think_level": resolved_options.requested_think_level,
            "think_level": resolved_options.effective_think_level,
            "execution": body.execution.model_dump(mode="json"),
            "structured_output": body.structured_output,
            "structured_output_guarantee": structured_output_guarantee,
            "options": resolved_options.requested_options,
            "effective_options": resolved_options.effective_options,
            "provider_payload": body.provider_payload,
            "metadata": body.metadata,
        }
        if (
            (base_snapshot.get("protocol") in IMPLEMENTED_CONTINUATION_PROTOCOLS or not model_history_visible)
            and request_policy == "conversation"
            and not base_snapshot.get("instructions")
        ):
            fallback_instructions = session.get("instructions") or session.get("system_instructions")
            if fallback_instructions:
                base_snapshot["instructions"] = fallback_instructions

        if placement_plan is not None:
            base_snapshot["placement_contract_version"] = placement_plan.get("contract_version") or "material-placement/2"
            base_snapshot["material_placement_plan"] = placement_plan
            base_snapshot["historical_material_safety_seconds"] = settings.historical_material_safety_seconds
        try:
            output_spec = resolve_structured_output(base_snapshot, fallback_name="structured_output")
        except StructuredOutputError as exc:
            raise ExecutionRequestError(status_code=422, detail={"code": exc.code, "message": exc.message}) from exc
        effective_wire_protocol = base_snapshot.get("effective_wire_protocol", base_snapshot.get("protocol"))
        if output_spec is None:
            base_snapshot["structured_output_guarantee"] = "none"
        elif effective_wire_protocol == "gemini_interactions" and output_spec.mode == "json_object":
            # Relay wraps the result; model text has no JSON constraint.
            base_snapshot["structured_output_guarantee"] = "relay_result_object"
        elif effective_wire_protocol in {"gemini_interactions", "gemini_native"}:
            # Schema constraint is injected into user-turn tail and enforced in ResultCommitter.
            base_snapshot["structured_output_guarantee"] = "relay_post_validate"
        else:
            base_snapshot["structured_output_guarantee"] = (
                "native_json_schema" if output_spec.mode == "json_schema" else "json_object"
            )
        context_plan: dict[str, Any] | None = None
        cache_plan: dict[str, Any] | None = None
        history_identity: dict[str, Any] | None = None
        planning_history = None
        if cache_contract_session:
            if session.get("history_mode", "cumulative") != "ephemeral_turn" and session.get("history_object_id"):
                history_obj = await repo.get_object(
                    str(session["history_object_id"]),
                    tenant_id=tenant_id,
                    conversation_hash=conversation_hash,
                )
                if is_v66 and not history_obj:
                    raise ExecutionRequestError(status_code=409, detail={"code": "HISTORY_INTEGRITY_MISMATCH"})
                if history_obj:
                    history_identity = {
                        "object_id": history_obj.get("id"),
                        "sha256": history_obj.get("sha256"),
                    }
                    if is_v66:
                        history_bytes = await services.storage.get(history_obj["storage_id"]).get_bytes(
                            ObjectLocation(storage_id=history_obj["storage_id"], bucket=history_obj["bucket"],
                                           key=history_obj["object_key"])
                        )
                        if hashlib.sha256(history_bytes).hexdigest() != history_obj.get("sha256"):
                            raise ExecutionRequestError(status_code=409, detail={"code": "HISTORY_INTEGRITY_MISMATCH"})
                        try:
                            planning_history = freeze_history(
                                json.loads(history_bytes), validate_gemini_steps=model_history_visible,
                            )
                            if len(planning_history) != int(session.get("history_version") or 0):
                                raise ValueError("History version does not match frozen turns")
                        except (ValueError, TypeError, AttributeError) as exc:
                            raise ExecutionRequestError(status_code=409, detail={"code": "HISTORY_INTEGRITY_MISMATCH"}) from exc

        if not model_history_visible:
            visible_history: list[dict[str, Any]] = []
        else:
            loaded_history = planning_history if planning_history is not None else placement_history
            if loaded_history is None and session.get("history_object_id"):
                loaded_history = await ExecutionArtifacts(repo, services.storage, settings).load_json(
                    session["history_object_id"],
                    tenant_id=tenant_id,
                    conversation_hash=conversation_hash,
                )
            visible_history = loaded_history if loaded_history is not None else []
            if not isinstance(visible_history, list) or len(visible_history) != int(session.get("history_version") or 0):
                raise ExecutionRequestError(409, {"code": "HISTORY_INTEGRITY_MISMATCH"})

        plan_seed: dict[str, Any] = {}
        if cache_contract_session:
            plan_seed = dict(base_snapshot)
            plan_seed["schema_version"] = "relay-request/2.4"
            supply_cache = frozen_route.get("cache_contract") or {}
            grok_mode = None
            if provider in {"grok", "xai"} or model.lower().startswith("grok-"):
                grok_mode = supply_cache.get("grok_cache_mode", settings.relay_grok_cache_mode)
                if grok_mode not in {"unified_v2", "legacy_v1"}:
                    raise ExecutionRequestError(status_code=409, detail={"code": "CACHE_GROK_MODE_INVALID"})
            cache_upgrade = {
                "version": 1, "grok_mode": grok_mode,
                "material_budget": settings.relay_inline_cache_budget_bytes,
                "roll_alpha": settings.relay_cache_roll_alpha,
            }
            if (body.requested_cache_mode != "off" or request_policy == "conversation") and grok_mode != "legacy_v1":
                base_snapshot["input"] = canonical_structure(base_snapshot["input"])
                base_snapshot["structured_output"] = normalize_structured_output(base_snapshot["structured_output"])
                plan_seed.update(base_snapshot)
            if is_v66:
                cache_upgrade.update({
                    "version": 4 if grok_mode != "legacy_v1" else 3,
                    "fingerprint_version": 2,
                    "history_freeze_version": 1,
                    "max_uncached_tokens": settings.relay_cache_roll_max_uncached_tokens,
                    "minimum_roll_delta": settings.relay_cache_roll_min_delta_tokens,
                    "implicit_min_tokens": settings.relay_implicit_prefix_min_tokens,
                    "tail_min_chars": settings.relay_tail_turn_min_reserve_chars,
                })
                base_snapshot["history_mode"] = str(session.get("history_mode") or "cumulative")
                base_snapshot["sticky_scope"] = str(session.get("sticky_scope") or "session")
                base_snapshot["supply_group_id"] = session.get("supply_group_id")
                plan_seed.update(base_snapshot)
            plan_seed["cache_upgrade"] = cache_upgrade
            if is_v66:
                plan_seed["protocol_profile"] = frozen_route.get("protocol_profile") or {}
            # History identity is still frozen for concurrency/recovery, but
            # its contents are not part of this Request's model-visible IR.
            visible_session = {**session, "context_policy": (
                "explicit" if request_policy == "explicit" else "conversation"),
                "history_mode": (session.get("history_mode", "cumulative")
                    if model_history_visible else "ephemeral_turn")}
            context_plan = build_context_plan(
                snapshot=plan_seed,
                session=visible_session,
                material_rows=material_rows,
                materials_by_id=(material_snapshot.materials_by_id if material_snapshot is not None else None),
                history_identity=history_identity if model_history_visible else None,
                history=visible_history,
            )

        try:
            continuation_plan = ContinuationIntentPlanner.plan(
                snapshot=base_snapshot,
                session=session,
                request_policy=request_policy,
                history=visible_history,
                model_history_visible=model_history_visible,
                body_mode=body_continuation_mode,
                cache_mechanism=body.requested_cache_mechanism if cache_mechanism_explicit else None,
                context_plan=context_plan,
            )
        except ContinuationDecisionError as exc:
            raise ExecutionRequestError(
                status_code=409 if exc.code == "CONTINUATION_FORBIDDEN_BY_ZDR_POLICY" else 422,
                detail=exc.public_detail(),
            ) from exc
        base_snapshot["continuation_intent_plan"] = continuation_plan.to_dict()

        if cache_contract_session:
            evidence_key = reuse_evidence_key(plan_seed, context_plan)
            observed_reuse: dict[str, Any] = {"observed_compatible_uses": 0}
            frozen_cache_policy = frozen_route.get("cache_policy") if isinstance(frozen_route.get("cache_policy"), dict) else {}
            policy_meta = frozen_cache_policy.get("metadata") if isinstance(frozen_cache_policy.get("metadata"), dict) else {}
            economics_policy = policy_meta.get("auto_economics") if isinstance(policy_meta.get("auto_economics"), dict) else {}
            attachment_evidence = stable_attachment_evidence(
                context_plan=context_plan,
                material_rows=material_rows,
                large_min_bytes=economics_policy.get("large_attachment_min_bytes", 1024 * 1024),
                context_policy="explicit" if request_policy == "explicit" else "conversation",
            )
            # The frozen plan authorizes candidates. Inventory and measured
            # reuse/cost evidence are read only by the runtime arbiter.
            try:
                cache_intent = CacheIntentResolver().resolve(
                    requested_mode=body.requested_cache_mode,
                    requested_mechanism=body.requested_cache_mechanism,
                    mechanism_explicit=cache_mechanism_explicit,
                    reuse_evidence=observed_reuse,
                    attachment_evidence=attachment_evidence,
                    context_plan=context_plan,
                    cache_contract=(dict(frozen_route.get("cache_contract")) if isinstance(frozen_route.get("cache_contract"), dict) else None),
                    protocol_profile=(dict(frozen_route.get("protocol_profile")) if isinstance(frozen_route.get("protocol_profile"), dict) else None),
                    cache_policy=(dict(frozen_route.get("cache_policy")) if isinstance(frozen_route.get("cache_policy"), dict) else None),
                    cache_contract_hash=(str(frozen_route.get("cache_contract_hash")) if frozen_route.get("cache_contract_hash") else None),
                    profile_hash=(str(frozen_route.get("protocol_profile_hash")) if frozen_route.get("protocol_profile_hash") else None),
                    policy_hash=(str(frozen_route.get("cache_policy_hash")) if frozen_route.get("cache_policy_hash") else None),
                    provider=provider,
                    model=model,
                )
            except CacheDecisionError as exc:
                raise ExecutionRequestError(status_code=409, detail=exc.public_detail()) from exc
            cache_plan = freeze_dual_track_plan(
                cache_intent, snapshot={**plan_seed, "context_plan": context_plan},
                protocol_profile=frozen_route.get("protocol_profile") or {},
                contract=supply_cache, cache_policy=frozen_cache_policy,
            )
            snapshot = {
                "schema_version": "relay-request/2.4",
                **base_snapshot,
                "protocol_profile_id": frozen_route.get("protocol_profile_id"),
                "protocol_profile_hash": frozen_route.get("protocol_profile_hash"),
                "protocol_profile": (dict(frozen_route.get("protocol_profile")) if isinstance(frozen_route.get("protocol_profile"), dict) else None),
                "cache_policy_id": frozen_route.get("cache_policy_id"),
                "cache_policy_hash": frozen_route.get("cache_policy_hash"),
                "cache_policy": (dict(frozen_route.get("cache_policy")) if isinstance(frozen_route.get("cache_policy"), dict) else None),
                "cache_contract_hash": frozen_route.get("cache_contract_hash"),
                "cache_contract": (dict(frozen_route.get("cache_contract")) if isinstance(frozen_route.get("cache_contract"), dict) else None),
                "context_policy": request_policy,
                "model_history_visible": model_history_visible,
                "history_version": int(session.get("history_version") or 0),
                "history_object_hash": (history_identity or {}).get("sha256"),
                "requested_cache_mode": body.requested_cache_mode,
                "requested_cache_mechanism": body.requested_cache_mechanism,
                "requested_cache_mechanism_explicit": cache_mechanism_explicit,
                "reuse_evidence_key": evidence_key,
                "caller_intent_hash": public_intent_hash,
                "context_plan": context_plan,
                "context_plan_hash": context_plan["context_plan_hash"],
                "cache_plan": cache_plan,
                "cache_plan_hash": cache_plan["plan_hash"],
                "cache_upgrade": cache_upgrade,
                "continuation_plan_hash": (
                    continuation_plan.plan_hash
                    if continuation_plan is not None and continuation_plan.resolution_status != "disabled"
                    else None
                ),
            }
        else:
            snapshot = {"schema_version": "relay-request/2.2", **base_snapshot}

        req_hash = request_identity(snapshot)
        legacy_snapshot = dict(snapshot)
        legacy_req_hash: str | None = None
        if not cache_contract_session:
            legacy_snapshot["schema_version"] = "relay-request/2.1"
            legacy_snapshot.pop("options", None)
            legacy_snapshot.pop("effective_options", None)
            legacy_snapshot.pop("capability_revision", None)
            legacy_req_hash = request_identity(legacy_snapshot)

        if existing:
            allowed_hashes = {req_hash}
            if legacy_req_hash:
                allowed_hashes.add(legacy_req_hash)
            if existing.get("request_hash") not in allowed_hashes:
                raise ExecutionRequestError(status_code=409, detail="Idempotency-Key was already used for a different Request")
            if (existing.get("provider_dispatch_state") in {"not_sent", "result_stored"}
                    and existing.get("execution_mode") == "sync"):
                return await services.inline_scheduler.execute(existing)
            return existing

        request_id = uuid4()
        context_plan_object_id: str | None = None
        cache_plan_object_id: str | None = None
        if cache_contract_session and context_plan is not None and cache_plan is not None:
            context_plan_object_id = await _store_request_json_artifact(
                services,
                tenant_id=tenant_id,
                conversation_hash=conversation_hash,
                session_id=str(session_id),
                request_id=str(request_id),
                filename="context-plan.json",
                value=context_plan,
            )
            cache_plan_object_id = await _store_request_json_artifact(
                services,
                tenant_id=tenant_id,
                conversation_hash=conversation_hash,
                session_id=str(session_id),
                request_id=str(request_id),
                filename="cache-plan.json",
                value=cache_plan,
            )
        continuation_plan_object_id: str | None = None
        if continuation_plan is not None and continuation_plan.resolution_status != "disabled":
            continuation_plan_object_id = await _store_request_json_artifact(
                services,
                tenant_id=tenant_id,
                conversation_hash=conversation_hash,
                session_id=str(session_id),
                request_id=str(request_id),
                filename="continuation-plan.json",
                value=continuation_plan.to_dict(),
            )
        object_id = await _store_request_json_artifact(
            services,
            tenant_id=tenant_id,
            conversation_hash=conversation_hash,
            session_id=str(session_id),
            request_id=str(request_id),
            filename="request.json",
            value=snapshot,
        )

        job_id = str(uuid4()) if body.execution.mode == "async" else None
        accept_metadata = dict(body.metadata)
        if continuation_plan is not None and continuation_plan.resolution_status != "disabled":
            accept_metadata["_relay_continuation"] = {
                "schema_version": continuation_plan.schema_version,
                "continuation_mode": continuation_plan.continuation_mode,
                "resolution_status": continuation_plan.resolution_status,
                "decision_reason": continuation_plan.decision_reason,
                "planned_anchor_class": continuation_plan.planned_anchor_class,
                "requested_mode": continuation_plan.requested_mode,
                "parent_anchor_id": continuation_plan.parent_anchor_id,
                "parent_history_version": continuation_plan.parent_history_version,
                "parent_fingerprint": continuation_plan.parent_fingerprint,
                "allow_fallback_to_full": continuation_plan.allow_fallback_to_full,
                "plan_hash": continuation_plan.plan_hash,
                "plan_object_id": continuation_plan_object_id,
                "continuation_plan_object_id": continuation_plan_object_id,
                **({"topology": continuation_plan.topology} if continuation_plan.topology is not None else {}),
            }
        if placement_plan is not None:
            accept_metadata["_relay_material_placement"] = placement_plan
        if cache_contract_session and cache_plan is not None:
            accept_metadata["_relay_cache"] = {
                "requested_cache_mode": body.requested_cache_mode,
                "requested_cache_mechanism": body.requested_cache_mechanism,
                "reuse_evidence_key": evidence_key,
                "estimated_future_reuses": (cache_plan.get("reuse_prediction") or {}).get("expected_future_reuses"),
                "reuse_evidence_source": (cache_plan.get("reuse_prediction") or {}).get("source"),
                    "observed_compatible_uses": observed_reuse.get("observed_compatible_uses", 0),
                    "observed_implicit_uses": observed_reuse.get("observed_implicit_uses", 0),
                    "observed_implicit_hit_rate": observed_reuse.get("observed_implicit_hit_rate"),
                    "observed_implicit_samples": observed_reuse.get("observed_implicit_samples", 0),
                "selection_evidence": cache_plan.get("selection_evidence") or {},
                "planned_mechanism": cache_plan.get("planned_mechanism"),
                    "fallback_mechanisms": [
                        item.get("mechanism") for item in cache_plan.get("fallback_mechanisms", [])
                        if isinstance(item, dict)
                    ],
                "effective_cache_mechanism": cache_plan.get("planned_mechanism") if cache_plan.get("resolution_status") == "finalized" else None,
                "resolution_status": cache_plan.get("resolution_status"),
                "decision_reason": cache_plan.get("decision_reason"),
            }
        try:
            if cache_contract_session:
                if not context_plan_object_id or not cache_plan_object_id or not context_plan or not cache_plan:
                    raise RuntimeError("cache-aware Request was accepted without frozen cache artifacts")
                row = await repo.accept_request_v3(
                    session_id=str(session_id),
                    request_id=str(request_id),
                    tenant_id=tenant_id,
                    conversation_hash=conversation_hash,
                    idempotency_key=idempotency_key,
                    request_hash=req_hash,
                    caller_intent_hash=public_intent_hash,
                    request_identity_version="relay-request/2.4",
                    execution_mode=body.execution.mode,
                    request_object_id=object_id,
                    context_plan_object_id=context_plan_object_id,
                    context_plan_hash=str(context_plan["context_plan_hash"]),
                    cache_plan_object_id=cache_plan_object_id,
                    cache_plan_hash=str(cache_plan["plan_hash"]),
                    cache_resolution_status=str(cache_plan["resolution_status"]),
                    continuation_plan_object_id=continuation_plan_object_id,
                    continuation_plan_hash=(
                        continuation_plan.plan_hash
                        if continuation_plan is not None and continuation_plan.resolution_status != "disabled"
                        else None
                    ),
                    provider=provider,
                    connection_id=connection_id,
                    model=model,
                    execution_pool=session.get("execution_pool") or settings.execution_pool,
                    expected_history_version=int(session.get("history_version") or 0),
                    metadata={**accept_metadata, "_relay_audit": {"entry_point": services.entry_point}},
                    job_id=job_id,
                    route_pin=pending_pin,
                )
            else:
                row = await repo.accept_request(
                    session_id=str(session_id),
                    request_id=str(request_id),
                    tenant_id=tenant_id,
                    conversation_hash=conversation_hash,
                    idempotency_key=idempotency_key,
                    request_hash=req_hash,
                    execution_mode=body.execution.mode,
                    request_object_id=object_id,
                    provider=provider,
                    connection_id=connection_id,
                    model=model,
                    execution_pool=session.get("execution_pool") or settings.execution_pool,
                    metadata={**body.metadata, "_relay_audit": {"entry_point": services.entry_point}},
                    job_id=job_id,
                )
        except SupabaseError as exc:
            text = exc.body
            if "ROUTE_PIN_CONFLICT" in text or "ROUTE_GROUP_MISMATCH" in text:
                raise ExecutionRequestError(status_code=409, detail={
                    "code": "ROUTE_PIN_CONFLICT", "message": "Reload the Session and retry the same logical Request",
                }) from exc
            if "SESSION_BUSY" in text:
                raise ExecutionRequestError(status_code=409, detail="SESSION_BUSY") from exc
            if "IDEMPOTENCY_CONFLICT" in text:
                raise ExecutionRequestError(status_code=409, detail="IDEMPOTENCY_CONFLICT") from exc
            if "HISTORY_VERSION_CHANGED" in text:
                raise ExecutionRequestError(
                    status_code=409,
                    detail={
                        "code": "HISTORY_VERSION_CHANGED",
                        "message": "Session history changed while the cache/context plan was being prepared; retry the same logical request",
                    },
                ) from exc
            log_error(
                logger,
                "request_accept_failed",
                exc_info=True,
                request_id=str(request_id),
                session_id=str(session_id),
                job_id=job_id,
                execution_mode=body.execution.mode,
                provider=provider,
                connection_id=connection_id,
                model=model,
                failure_class="dependency",
                dependency="supabase",
                http_status=exc.status_code,
                exception_type=type(exc).__name__,
            )
            raise ExecutionRequestError(status_code=502, detail="Failed to accept Relay Request") from exc

        if effective_material_ids and hasattr(repo, "extend_material_leases_v1"):
            from datetime import datetime, timedelta, timezone
            from app.materials.status import material_retention_seconds

            try:
                now_dt = datetime.now(timezone.utc)
                base_secs = max(
                    material_retention_seconds(settings, material_kind="source_document", purpose="source_document"),
                    material_retention_seconds(settings, material_kind="multimodal_sequence"),
                )
                target_dt = now_dt + timedelta(seconds=max(0, base_secs))
                sess_exp = session.get("expires_at")
                if sess_exp:
                    try:
                        parsed_exp = datetime.fromisoformat(str(sess_exp).replace("Z", "+00:00"))
                        if parsed_exp.tzinfo is None:
                            parsed_exp = parsed_exp.replace(tzinfo=timezone.utc)
                        grace_dt = parsed_exp + timedelta(seconds=int(getattr(settings, "session_expiry_safety_seconds", 900) or 900))
                        if grace_dt > target_dt:
                            target_dt = grace_dt
                    except ValueError:
                        pass
                await repo.extend_material_leases_v1(
                    tenant_id=tenant_id,
                    conversation_hash=conversation_hash,
                    material_ids=[str(mid) for mid in effective_material_ids],
                    until_iso=target_dt.isoformat(),
                )
            except Exception:
                log_warning(logger, "material_lease_extend_failed", session_id=str(session_id), exc_info=True)

        log_info(
            logger,
            "request_accepted",
            request_id=row.get("id"),
            session_id=row.get("session_id"),
            job_id=row.get("job_id"),
            execution_mode=row.get("execution_mode"),
            status=row.get("status"),
            provider=provider,
            connection_id=connection_id,
            model=model,
            route_revision=frozen_route.get("route_revision") if frozen_route else None,
            execution_pool=row.get("execution_pool"),
            material_count=len(effective_material_ids),
            requested_cache_mode=requested_cache_mode,
            requested_cache_mechanism=(body.requested_cache_mechanism if cache_contract_session else None),
            cache_mechanism=(cache_plan or {}).get("planned_mechanism"),
            cache_decision_reason=(cache_plan or {}).get("decision_reason"),
            business_stage=(body.metadata or {}).get("stage") or (body.metadata or {}).get("purpose") or (body.input.get("stage") if isinstance(body.input, dict) else None),
        )

        if body.execution.mode == "sync":
            row = await services.inline_scheduler.execute(row)
            if not row:
                raise ExecutionRequestError(status_code=500, detail="Request disappeared after inline execution")
        return row

    def create_frozen_execution_plan(
        self,
        row: dict[str, Any],
        session: dict[str, Any],
        snapshot: dict[str, Any],
        fence: Any = None,
        history: list[dict[str, Any]] | None = None,
        continuation_intent_plan: dict[str, Any] | None = None,
    ) -> FrozenExecutionPlan:
        return FrozenExecutionPlan(
            row,
            session,
            {key: snapshot.get(key) for key in ("think_level", "thinking", "effective_options", "structured_output", "requested_cache_mode")},
            snapshot.get("context_plan") or {},
            snapshot.get("cache_plan") or {},
            fence,
            snapshot,
            history or [],
            continuation_intent_plan=continuation_intent_plan if continuation_intent_plan is not None else snapshot.get("continuation_intent_plan"),
        )

