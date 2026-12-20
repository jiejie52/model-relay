from __future__ import annotations


import json
import logging
from typing import Any

from app.core.context_codec import canonical_structure, freeze_history_turn
from app.core.idempotency import V3_FENCED_REQUEST_VERSIONS, stable_hash
from app.protocol_adapters.base import ProviderRequestError
from app.observability import elapsed_ms, error as log_error, info as log_info, now_ms
from app.execution_plane.structured_output import (
    StructuredOutputError,
    extract_structured_json,
    format_structured_json_text,
    resolve_structured_output,
    validate_against_schema,
)
from app.utils import json_bytes, truncate_utf8, utcnow


logger = logging.getLogger("model-relay-runtime")


from app.shared_contracts import ExecutionConflictError, thaw_json
from app.runtime.contracts import ActualExecutionFact
from app.persistence.execution_artifacts import ExecutionArtifacts

from app.protocol_adapters.v2_base import StandardizedProviderResult
from app.runtime.execution_guard import ensure_execution_allowed
from app.execution_plane.result_contract import validate_execution_observations

class ResultCommitter:
    def __init__(self, repo, storage, settings, errors=None, *, active_connections=None):
        self.repo, self.settings = repo, settings
        self.artifacts = ExecutionArtifacts(repo, storage, settings)
        self.errors = errors
        self.active_connections = active_connections

    async def finalize(self, plan, fact):
        await ensure_execution_allowed()
        if fact.request_id != str(plan.request_record["id"]):
            raise ExecutionConflictError("Execution fact belongs to another Request")
        if fact.raw_error_envelope is not None:
            return await self.fail_fact(plan, fact)
        if fact.provider_dispatch_state != "result_stored" or fact.standardized_result is None:
            raise ExecutionConflictError("Result commit requires an archived provider response")
        if plan.snapshot.get("thinking") is not None and not isinstance(
                (fact.standardized_result.observed or {}).get("observed_thinking"), dict):
            exc = ProviderRequestError("THINKING_EVIDENCE_ARCHIVE_INVALID", "Thinking execution facts are missing")
            setattr(exc, "provider_success_object_id", fact.provisional_raw_object_id)
            setattr(exc, "provider_output_object_id", fact.provisional_output_object_id)
            raise exc
        request_row, session, snapshot = map(thaw_json, (plan.request_record, plan.session_record, plan.snapshot))
        request_id, session_id = str(request_row["id"]), str(request_row["session_id"])
        result = fact.standardized_result
        effective_protocol = snapshot.get("effective_wire_protocol") or snapshot.get("protocol")
        if effective_protocol == "gemini_interactions":
            from app.protocol_adapters.profiles.gemini_interactions import validate_interactions_completion

            try:
                steps = validate_interactions_completion(result.raw_json, snapshot)
                transport = result.history_entry.get("transport_history") or {}
                if transport.get("kind") != "gemini_interactions" or transport.get("interaction_model_steps") != steps:
                    raise ProviderRequestError("CONTINUATION_NATIVE_STEP_INVALID",
                                               "Archived history differs from the completed interaction steps")
            except ProviderRequestError as exc:
                exc.provider_success_object_id = fact.provisional_raw_object_id
                exc.provider_output_object_id = fact.provisional_output_object_id
                raise
        if effective_protocol == "responses":
            from app.protocol_adapters.wire_projection.responses_wire import (
                describe_responses_outcome_failure,
                extract_responses_request_tools,
                observe_responses_outcome,
            )

            request_tools = extract_responses_request_tools(snapshot)
            outcome = observe_responses_outcome(result.raw_json, request_tools=request_tools)
            strict_completion = (snapshot.get("response_completion_contract") is not None
                                 or (fact.continuation_binding or {}).get("store_upstream_state") is True)
            if (outcome["completion"] == "failed"
                    or (strict_completion and outcome["completion"] != "completed")
                    or (strict_completion and outcome["pending_client_tool"])):
                exc = ProviderRequestError("RESPONSES_COMPLETION_CONTRACT_VIOLATION",
                                           describe_responses_outcome_failure(result.raw_json, outcome))
                exc.provider_success_object_id = fact.provisional_raw_object_id
                exc.provider_output_object_id = fact.provisional_output_object_id
                raise exc
        contract_observation = None
        if snapshot.get("schema_version") in {"relay-request/2.4", "relay-request/2.5"} or snapshot.get("thinking") is not None:
            try:
                contract_observation = validate_execution_observations(snapshot, result.observed or {})
            except ProviderRequestError as exc:
                setattr(exc, "provider_success_object_id", fact.provisional_raw_object_id)
                setattr(exc, "provider_output_object_id", fact.provisional_output_object_id)
                raise
        from app.execution_plane.result_contract import verify_thinking_execution_contract
        try:
            thinking_observation = verify_thinking_execution_contract(snapshot.get("thinking"), result.observed or {},
                                                                    snapshot.get("execution_authorization") or {})
        except ProviderRequestError as exc:
            setattr(exc, "provider_success_object_id", fact.provisional_raw_object_id)
            setattr(exc, "provider_output_object_id", fact.provisional_output_object_id)
            raise
        history = thaw_json(plan.history)
        observation = thaw_json(fact.execution_observation)
        wire = {"normalize": observation.get("normalize", False)}
        upgrade = snapshot.get("cache_upgrade") or {}
        cumulative_history = snapshot.get("history_mode", session.get("history_mode", "cumulative")) != "ephemeral_turn"
        fence = plan.execution_fence
        lease_owner, lease_epoch = (fence.owner, fence.epoch) if fence else (None, None)
        is_v3 = snapshot.get("schema_version") in V3_FENCED_REQUEST_VERSIONS
        raw_object_id, output_object_id = fact.provisional_raw_object_id, fact.provisional_output_object_id
        execution_started_ms = now_ms()
        self._check_observed_contract(
            snapshot,
            result.observed or {},
            request_id=request_id,
            session_id=session_id,
            raw_object_id=raw_object_id,
            output_object_id=output_object_id,
        )

        spec = resolve_structured_output(snapshot, fallback_name="structured_output")
        if (spec is not None and snapshot.get("structured_output_guarantee") in {"native_constrained", "native_json_schema"}
                and effective_protocol not in {"gemini_interactions", "gemini_native"}
                and (result.observed or {}).get("json_repaired") is True):
            exc = StructuredOutputError("STRUCTURED_OUTPUT_NATIVE_CONSTRAINT_LOST",
                "The frozen native-constrained contract cannot be satisfied by gateway-repaired JSON")
            setattr(exc, "provider_success_object_id", raw_object_id)
            setattr(exc, "provider_output_object_id", output_object_id)
            raise exc
        # json_object describes Relay's result envelope, never model text.
        # Only an explicit business json_schema constrains the model response.
        visible_text = result.text
        if spec is not None and spec.mode == "json_schema":
            try:
                parsed = extract_structured_json(result.text, spec)
                validate_against_schema(parsed, spec)
                visible_text = format_structured_json_text(parsed)
            except Exception as exc:
                if isinstance(exc, StructuredOutputError):
                    structured_exc = exc
                else:
                    structured_exc = StructuredOutputError(
                        "STRUCTURED_OUTPUT_INVALID_JSON",
                        f"Provider output is not valid JSON: {exc}",
                    )
                    structured_exc.__cause__ = exc
                setattr(structured_exc, "provider_success_object_id", raw_object_id)
                setattr(structured_exc, "provider_output_object_id", output_object_id)
                raise structured_exc

        full_text_object_id = None
        text_truncated = False
        if len(visible_text.encode("utf-8")) > self.settings.relay_result_soft_limit_bytes:
            full_text_object_id = await self.artifacts.store_object(
                request_row,
                "visible-result.json",
                json_bytes({"text": visible_text}),
                "application/json",
            )
            visible_text = truncate_utf8(visible_text, self.settings.relay_result_preview_bytes)
            text_truncated = True

        compact_result = {
            "request_id": request_row["id"],
            "status": "succeeded",
            "text": visible_text,
            "response_id": result.response_id,
            "usage": result.usage,
            "cached_tokens": result.cached_tokens,
            "text_truncated": text_truncated,
            "full_text_object_id": full_text_object_id,
            "raw_response_object_id": raw_object_id,
            "response_output_object_id": output_object_id,
            "observed": result.observed or {},
        }
        if observation.get("cache_summary") is not None:
            compact_result["cache"] = observation["cache_summary"]
        if thinking_observation is not None:
            compact_result["thinking_observation"] = thinking_observation
        if contract_observation is not None:
            compact_result["contract_observation"] = contract_observation
        if len(json_bytes(compact_result)) > self.settings.relay_result_hard_limit_bytes:
            compact_result["text"] = truncate_utf8(
                str(compact_result.get("text") or ""),
                min(self.settings.relay_result_preview_bytes, 196608),
            )
            compact_result["text_truncated"] = True

        committed_occurrences = []
        if snapshot.get("placement_contract_version") is not None:
            committed_occurrences = await self._verify_committed_occurrences(
                snapshot=snapshot,
                session=session,
                request_row=request_row,
                request_id=request_id,
                transport=result.history_entry.get("transport_history") or {},
                raw_occurrences=fact.projected_material_occurrences,
            )
        continuation_intent = snapshot.get("continuation_intent_plan") or getattr(plan, "continuation_intent_plan", None)
        topology = (continuation_intent.get("topology") or {}) if isinstance(continuation_intent, dict) else {}
        history_object_id = None
        new_history = None
        if cumulative_history and session.get("context_policy") == "conversation":
            new_history = list(history)
            entry = {
                "request_id": request_row["id"],
                "created_at": observation.get("recorded_at") or utcnow().isoformat(),
            }
            entry.update(
                canonical_structure(result.history_entry) if wire.get("normalize") else result.history_entry
            )
            if snapshot.get("protocol") == "gemini_interactions":
                from app.protocol_adapters.wire_projection.gemini_interactions_wire import project_interactions_history_turn

                rules = (snapshot.get("protocol_profile") or {}).get("continuation") or {}
                model = str(snapshot.get("upstream_model") or snapshot.get("model") or "").removeprefix("models/")
                try:
                    project_interactions_history_turn(
                        entry.get("transport_history"),
                        required_signatures=rules.get("required_signed_steps") or (),
                        allow_native_thought_replay=model in (rules.get("native_thought_replay_models") or ()),
                    )
                except ValueError as exc:
                    error = ProviderRequestError("CONTINUATION_NATIVE_STEP_INVALID", str(exc))
                    error.provider_success_object_id = raw_object_id
                    error.provider_output_object_id = output_object_id
                    raise error from exc
            if int(upgrade.get("version") or 0) >= 3 and wire.get("normalize"):
                entry = freeze_history_turn(entry)
            if snapshot.get("placement_contract_version") is not None:
                entry = freeze_history_turn(entry)
                entry["material_occurrences"] = committed_occurrences
            if (snapshot.get("normalized_head") is not None and topology.get("reusable_on_commit") is True
                    and topology.get("model_history_visible") is True):
                entry["continuation_head_fingerprint"] = topology["parent_head_fingerprint"]
            new_history.append(entry)

        continuation_anchor = None
        c_mode = None
        if isinstance(continuation_intent, dict):
            c_mode = continuation_intent.get("continuation_mode")
        elif continuation_intent is not None:
            c_mode = getattr(continuation_intent, "continuation_mode", None)
        if c_mode is None:
            c_mode = session.get("continuation_mode") or "auto"

        effective_policy = snapshot.get("context_policy") or session.get("context_policy")
        actual_binding = thaw_json(fact.continuation_binding) or {}
        can_commit_anchor = (
            isinstance(continuation_intent, dict)
            and continuation_intent.get("schema_version") == "relay-continuation-plan/2"
            and topology.get("reusable_on_commit") is True
            and actual_binding.get("store_upstream_state") is True
            and effective_policy == "conversation"
            and new_history is not None
        )
        frozen_retention = snapshot.get("upstream_retention")
        if frozen_retention is not None and frozen_retention.get("allow_store") is not True:
            can_commit_anchor = False
        if can_commit_anchor:
            from app.control_plane.upstream_retention import resolve_upstream_retention

            active = self.active_connections
            live_retention = resolve_upstream_retention(
                active.get(snapshot["connection_id"], {}) if active is not None else None,
                snapshot.get("capability_contract"), snapshot.get("continuation_policy"),
                tenant_zdr=(request_row.get("tenant_id") in getattr(self.settings, "zero_data_retention_tenants", ())
                            or (session.get("metadata") or {}).get("zero_data_retention") is True),
            )
            if live_retention["reason"] == "zdr_forbidden" or (active is not None and not live_retention["allow_store"]):
                can_commit_anchor = False
        if can_commit_anchor:
            observed = result.observed or {}
            stored_ok = observed.get("continuation_stored", observed.get("interaction_stored")) is True
            prev_ref = observed.get("previous_anchor_ref", observed.get("previous_interaction_id"))
            if not stored_ok or prev_ref != actual_binding.get("upstream_handle"):
                raise ExecutionConflictError("Continuation dispatch differs from the archived continuation binding")
            provider_store = result.raw_json.get("store")
            parent_field = "previous_interaction_id" if effective_protocol == "gemini_interactions" else "previous_response_id"
            if parent_field in result.raw_json and result.raw_json[parent_field] != actual_binding.get("upstream_handle"):
                raise ProviderRequestError("CONTINUATION_PARENT_EVIDENCE_MISMATCH",
                                           "Response lineage differs from the sealed parent")
            handle_field = "interaction_id" if effective_protocol == "gemini_interactions" else "upstream_handle"
            prior_handles = {
                transport[handle_field] for turn in history
                if isinstance((transport := turn.get("transport_history") or {}).get(handle_field), str)
            }
            eligible_id = (isinstance(result.response_id, str) and bool(result.response_id.strip())
                           and result.response_id.strip() not in {".", ".."}
                           and result.response_id != actual_binding.get("upstream_handle")
                           and result.response_id not in prior_handles and provider_store is not False)
            if effective_protocol == "gemini_interactions":
                from app.protocol_adapters.profiles.gemini_interactions import interactions_response_id

                eligible_id = eligible_id and result.response_id == interactions_response_id(result.raw_json)
            if not eligible_id and (continuation_intent.get("requested_mode") == "require_stateful_anchor"
                                    or not continuation_intent.get("allow_fallback_to_full", True)):
                raise ProviderRequestError("CONTINUATION_ANCHOR_EVIDENCE_MISSING",
                                           "The stored response did not produce a usable continuation ID")
            if eligible_id:
                continuation_anchor = self._build_committed_anchor(
                    snapshot, topology, actual_binding, new_history, observation, request_row, result.response_id,
                )
                if effective_protocol == "gemini_interactions":
                    from app.control_plane.continuation_contracts import GEMINI_INTERACTIONS_COMPLETION_EVIDENCE

                    continuation_anchor["completion_evidence_version"] = GEMINI_INTERACTIONS_COMPLETION_EVIDENCE

        if new_history is not None:
            history_object_id = await self.artifacts.store_history(
                request_row, new_history, int(request_row["expected_history_version"]) + 1
            )

        continuation_summary = None
        if (actual_binding.get("schema_version") == "relay-continuation-binding/2"
                and actual_binding.get("effective_mode") not in (None, "disabled")):
            continuation_summary = {
                "continuation_mode": c_mode,
                "mechanism": actual_binding["mechanism"],
                "parent_anchor_id": actual_binding["active_anchor_id"],
                "active_anchor_id": continuation_anchor["anchor_id"] if continuation_anchor else None,
                "bound_turns_count": len(history) - actual_binding["covered_turn_count"] if topology.get("model_history_visible") else 0,
                "fallback_occurred": actual_binding["fallback_occurred"],
                "fallback_reason": actual_binding["fallback_reason"],
                "binding_hash": actual_binding["binding_hash"],
                "plan_hash": (
                    continuation_intent.get("plan_hash")
                    if isinstance(continuation_intent, dict)
                    else getattr(continuation_intent, "plan_hash", None)
                ),
                "details": {"effective_mode": actual_binding["effective_mode"]},
            }
        elif observation.get("continuation_summary") is not None:
            continuation_summary = dict(observation["continuation_summary"])
        elif continuation_anchor is not None:
            parent_aid = (
                continuation_intent.get("parent_anchor_id")
                if isinstance(continuation_intent, dict)
                else getattr(continuation_intent, "parent_anchor_id", None)
            )
            continuation_summary = {
                "continuation_mode": c_mode,
                "mechanism": actual_binding.get("mechanism") or "none",
                "active_anchor_id": continuation_anchor.get("anchor_id"),
                "parent_anchor_id": continuation_anchor.get("parent_anchor_id") or parent_aid,
                "bound_turns_count": len(new_history) if "new_history" in locals() else None,
                "fallback_occurred": bool(actual_binding.get("fallback_occurred", False)),
                "plan_hash": (
                    continuation_intent.get("plan_hash")
                    if isinstance(continuation_intent, dict)
                    else getattr(continuation_intent, "plan_hash", None)
                ),
            }
        if continuation_summary is not None:
            compact_result["_relay_continuation"] = continuation_summary
        if observation.get("continuation_usage") is not None:
            compact_result["continuation_usage"] = observation["continuation_usage"]

        if is_v3:
            ok = await self.repo.complete_request_v3(
                request_id=request_id,
                session_id=session_id,
                history_object_id=history_object_id,
                result_object_id=raw_object_id,
                output_object_id=output_object_id,
                compact_result=compact_result,
                provider_response_id=result.response_id,
                expected_history_version=int(request_row["expected_history_version"]),
                fence_owner=fence.owner,
                fence_epoch=fence.epoch,
                **({"material_occurrences": committed_occurrences} if snapshot.get("placement_contract_version") is not None else {}),
                **({"placement_contract_version": snapshot.get("placement_contract_version")} if snapshot.get("placement_contract_version") is not None else {}),
                **({"continuation_anchor": continuation_anchor} if continuation_anchor is not None else {}),
            )
        else:
            ok = await self.repo.complete_request(
                request_id=request_row["id"],
                session_id=request_row["session_id"],
                history_object_id=history_object_id,
                result_object_id=raw_object_id,
                output_object_id=output_object_id,
                compact_result=compact_result,
                provider_response_id=result.response_id,
                expected_history_version=int(request_row["expected_history_version"]),
                lease_owner=lease_owner,
                lease_epoch=lease_epoch,
            )
        if not ok:
            raise ExecutionConflictError(
                "Request result was persisted but the atomic Session commit was rejected"
            )
        log_info(
            logger,
            "request_execution_committed",
            request_id=request_id,
            session_id=session_id,
            provider=snapshot.get("provider"),
            connection_id=snapshot.get("connection_id"),
            model=snapshot.get("model"),
            history_version=int(request_row["expected_history_version"]) + (1 if history_object_id else 0),
            duration_ms=elapsed_ms(execution_started_ms),
            status="succeeded",
        )
        return compact_result

    async def _load_effective_materials(
        self,
        effective_ids: list[str],
        *,
        tenant_id: str,
        conversation_hash: str,
    ) -> dict[str, dict[str, Any]]:
        """Load effective material metadata rows for placement/3 occurrence verification."""
        if not effective_ids:
            return {}
        if hasattr(self.repo, "get_materials_map"):
            return await self.repo.get_materials_map(
                effective_ids,
                tenant_id=tenant_id,
                conversation_hash=conversation_hash,
            )
        if hasattr(self.repo, "get_material"):
            out: dict[str, dict[str, Any]] = {}
            for mid in effective_ids:
                row = await self.repo.get_material(mid, tenant_id=tenant_id, conversation_hash=conversation_hash)
                if row:
                    out[str(mid)] = row
            return out
        return {}

    async def _verify_committed_occurrences(
        self,
        *,
        snapshot: dict[str, Any],
        session: dict[str, Any],
        request_row: dict[str, Any],
        request_id: str,
        transport: dict[str, Any],
        raw_occurrences: Any,
    ) -> list[dict[str, Any]]:
        """Reconcile archived occurrences against native transport parts and placement contract."""
        from app.core.material_placement import PLACEMENT_V3, route_identity, transport_user_parts

        parts, _ = transport_user_parts(transport)
        protocol = str(snapshot.get("effective_wire_protocol") or snapshot.get("protocol") or "").strip().lower()
        has_physical_wire_parts = protocol in {"gemini_native", "gemini_interactions", "responses"}
        placement = snapshot["material_placement_plan"]
        identity = route_identity(session)
        history_version = int(request_row["expected_history_version"]) + 1
        transport_hash = stable_hash(transport)

        committed_occurrences: list[dict[str, Any]] = []
        for raw_occ in thaw_json(raw_occurrences):
            occ = {
                **raw_occ,
                "history_version": history_version,
                "transport_history_hash": transport_hash,
            }
            wire_idx = occ.get("wire_part_index", occ.get("part_index"))
            if (
                any(occ.get(k) != v for k, v in identity.items())
                or occ["source_request_id"] != request_id
                or isinstance(wire_idx, bool)
                or not isinstance(wire_idx, int)
                or wire_idx < 0
            ):
                raise ExecutionConflictError("Projected occurrence does not match committed native history")
            if has_physical_wire_parts:
                if wire_idx >= len(parts) or occ["part_digest"] != stable_hash(parts[wire_idx]):
                    raise ExecutionConflictError("Projected occurrence does not match committed native history")
            elif parts and wire_idx >= len(parts):
                raise ExecutionConflictError("Projected occurrence does not match committed native history")
            committed_occurrences.append(occ)

        effective_ids = list(placement["current_effective_material_ids"])
        if snapshot.get("placement_contract_version") != PLACEMENT_V3:
            if (
                [o["material_id"] for o in committed_occurrences] != effective_ids
                or any(o.get("logical_parent_material_id") is not None for o in committed_occurrences)
            ):
                raise ExecutionConflictError("Archived material occurrences are missing or reordered")
            return committed_occurrences

        effective_index = {str(mid): idx for idx, mid in enumerate(effective_ids)}
        last_idx = -1
        flat_counts: dict[str, int] = {}
        child_counts: dict[str, int] = {}
        for occ in committed_occurrences:
            parent_id = occ.get("logical_parent_material_id")
            logical_id = str(parent_id or occ["material_id"])
            if logical_id not in effective_index:
                raise ExecutionConflictError("Archived material occurrences are missing or reordered")
            idx = effective_index[logical_id]
            if idx < last_idx:
                raise ExecutionConflictError("Archived material occurrences are missing or reordered")
            last_idx = idx
            if parent_id is not None:
                if not str(occ.get("composite_parent_sha256") or ""):
                    raise ExecutionConflictError("Composite child occurrence missing composite_parent_sha256")
                child_counts[str(parent_id)] = child_counts.get(str(parent_id), 0) + 1
            else:
                flat_counts[str(occ["material_id"])] = flat_counts.get(str(occ["material_id"]), 0) + 1

        materials_map = await self._load_effective_materials(
            [str(mid) for mid in effective_ids],
            tenant_id=str(request_row["tenant_id"]),
            conversation_hash=str(request_row["conversation_hash"]),
        )
        for mid in effective_ids:
            eid = str(mid)
            mrow = materials_map.get(eid)
            if not mrow or mrow.get("material_kind") == "source_document":
                raise ExecutionConflictError("Archived material occurrences are missing or reordered")
            if mrow.get("material_kind") == "multimodal_sequence":
                if flat_counts.get(eid, 0) != 0:
                    raise ExecutionConflictError("Archived material occurrences are missing or reordered")
                vis_refs = mrow.get("referenced_visual_material_ids")
                if not (isinstance(vis_refs, list) and vis_refs):
                    dp = (mrow.get("metadata") or {}).get("_relay_material_data_plane") or {}
                    vis_refs = dp.get("visual_material_ids") or ()
                if vis_refs and child_counts.get(eid, 0) < 1:
                    raise ExecutionConflictError("Composite multimodal_sequence produced zero child occurrences")
            elif flat_counts.get(eid, 0) != 1 or child_counts.get(eid, 0) != 0:
                raise ExecutionConflictError("Archived material occurrences are missing or reordered")

        return committed_occurrences

    @staticmethod
    def _build_committed_anchor(snapshot, topology, binding, history, observation, request_row, upstream_handle):
        from datetime import datetime, timezone
        from app.core.continuation_fingerprint import continuation_material_references, extend_native_prefix, native_prefix_chain
        from app.core.continuation_ttl import compute_envelope

        def _parse_iso_utc(raw: str) -> datetime:
            dt = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
            return dt if dt.tzinfo is not None else dt.replace(tzinfo=timezone.utc)

        occurrences = [occ for turn in history for occ in (turn.get("material_occurrences") or [])]
        recorded_at = observation.get("recorded_at")
        created_at = _parse_iso_utc(recorded_at) if recorded_at else utcnow()
        env = compute_envelope(
            created_at=created_at,
            retention_seconds=int(topology["retention_ttl_seconds"]),
            occurrences=occurrences,
        )
        chain = topology["turn_prefix_chain"]
        head = topology["parent_head_fingerprint"]
        if snapshot.get("protocol") == "gemini_interactions" and native_prefix_chain(head, history[:-1]) != chain:
            raise ExecutionConflictError("Committed history differs from the sealed continuation prefix")
        affinity_audit = (
            observation.get("affinity_audit")
            or (observation.get("cache_usage") or {}).get("affinity_audit")
            or {}
        )
        covered_refs = continuation_material_references(occurrences)
        return {
            "schema_version": "relay-continuation-anchor/2",
            "anchor_id": str(request_row["id"]),
            "parent_anchor_id": binding.get("active_anchor_id"),
            "head_fingerprint": head,
            "turn_chain_digest": extend_native_prefix(chain[-1] if chain else head, history[-1]),
            "is_root_prefix": True,
            "covered_turn_count": len(history),
            "covered_material_bindings": covered_refs,
            "covered_materials_digest": stable_hash(covered_refs),
            "upstream_handle": upstream_handle,
            "connection_spec_hash": snapshot["connection_spec_hash"],
            "account_scope_hash": snapshot["account_scope_id"],
            "anchor_class": binding.get("anchor_class") or topology.get("anchor_class") or "immutable_tree_anchor",
            "affinity_epoch": (affinity_audit.get("affinity_epoch") if affinity_audit.get("affinity_epoch") is not None else observation.get("affinity_epoch")),
            "protocol": snapshot.get("protocol"),
            "model": snapshot.get("model"),
            "max_active_anchors_per_session": max(1, int(topology.get("max_active_anchors_per_session") or 128)),
            "expires_at": env.expires_at.isoformat(),
            "metadata": {"ttl_limited_by": env.limited_by},
        }

    _interactions_anchor = _build_committed_anchor

    @staticmethod
    def _check_observed_contract(
        snapshot: dict[str, Any],
        observed: dict[str, Any],
        *,
        request_id: str,
        session_id: str,
        raw_object_id: str,
        output_object_id: str,
    ) -> None:
        """Validate facts observed after a successful upstream response.

        The check intentionally runs only after the raw success entity has been
        archived. A strict mismatch therefore becomes a Relay contract failure
        without discarding the upstream evidence, and it never triggers a second
        provider dispatch.
        """

        policy = str(snapshot.get("observed_model_policy") or "audit").strip().lower()
        if policy == "ignore":
            return

        expected_model = str(snapshot.get("model") or "").strip()
        actual_model = str(observed.get("actual_model") or "").strip()
        allowed_models = list((snapshot.get("execution_authorization") or {}).get("allowed_actual_models") or [])
        if snapshot.get("upstream_model"): allowed_models.append(snapshot["upstream_model"])
        allowed = {expected_model.lower(), *(str(v).lower() for v in allowed_models)}
        mismatch = bool(expected_model and actual_model and actual_model.lower() not in allowed)
        missing = bool(expected_model and not actual_model)

        fields = {
            "request_id": request_id,
            "session_id": session_id,
            "provider": snapshot.get("provider"),
            "expected_model": expected_model or None,
            "actual_model": actual_model or None,
            "offering_id": snapshot.get("offering_id"),
            "channel_id": snapshot.get("channel_id"),
            "protocol": snapshot.get("protocol"),
            "aihubmix_fallback": observed.get("aihubmix_fallback"),
            "aihubmix_router_resolved_model": observed.get("aihubmix_router_resolved_model"),
            "json_repaired": observed.get("json_repaired"),
            "observed_model_policy": policy,
        }

        if mismatch or missing:
            event = "upstream_model_contract_mismatch" if mismatch else "upstream_model_unobserved"
            if policy == "strict":
                log_error(logger, event, failure_class="provider_contract", **fields)
                code = "UPSTREAM_MODEL_CONTRACT_MISMATCH" if mismatch else "UPSTREAM_MODEL_UNOBSERVED"
                message = (
                    f"Upstream executed model {actual_model!r}, but the frozen Request requires {expected_model!r}"
                    if mismatch
                    else f"Upstream response did not expose an observable model identity for frozen model {expected_model!r}"
                )
                exc = ProviderRequestError(code, message)
                setattr(exc, "provider_success_object_id", raw_object_id)
                setattr(exc, "provider_output_object_id", output_object_id)
                raise exc
            log_info(logger, event, failure_class="provider_contract_audit", **fields)
            return

        log_info(logger, "upstream_model_contract_observed", **fields)

    @staticmethod
    def _route_revision(session: dict[str, Any]) -> str | None:
        metadata = session.get("metadata") if isinstance(session.get("metadata"), dict) else {}
        route = metadata.get("_relay_route") if isinstance(metadata.get("_relay_route"), dict) else {}
        return str(route.get("route_revision")) if route.get("route_revision") else None


    async def recover_and_commit(self, plan, fence=None):
        row = plan.request_record
        if row.get("provider_dispatch_state") != "result_stored":
            raise ExecutionConflictError("Recovery requires result_stored")
        marker = row.get("provisional_compact_result") or {}
        object_id = marker.get("_relay_execution_fact")
        active_fence = fence or plan.execution_fence
        if plan.snapshot.get("thinking") is not None and not object_id:
            raise ProviderRequestError("THINKING_EXECUTION_FACT_MISSING", "New thinking requests require archived execution facts")
        if plan.snapshot.get("placement_contract_version") is not None and not object_id:
            raise ExecutionConflictError("Material placement requests require archived execution facts")
        if ((plan.snapshot.get("continuation_intent_plan") or {}).get("schema_version") == "relay-continuation-plan/2"
                and not object_id):
            raise ExecutionConflictError("Continuation requests require archived execution facts")
        if object_id:
            identity = {"tenant_id": row["tenant_id"], "conversation_hash": row["conversation_hash"]}
            archive = await self.artifacts.load_json(object_id, **identity)
            if (archive.get("schema_version") not in {"relay-execution-fact/1", "relay-execution-fact/2"} or archive.get("request_id") != str(row["id"])
                    or archive.get("snapshot_hash") != stable_hash(plan.snapshot)):
                raise ExecutionConflictError("Stored execution fact does not match frozen Request")
            raw = await self.artifacts.load_bytes(row["provisional_result_object_id"], **identity)
            if __import__("hashlib").sha256(raw).hexdigest() != archive.get("raw_sha256"):
                raise ExecutionConflictError("Archived raw response integrity mismatch")
            if plan.snapshot.get("thinking") is not None and not isinstance((archive.get("result", {}).get("observed") or {}).get("observed_thinking"), dict):
                raise ProviderRequestError("THINKING_EVIDENCE_ARCHIVE_INVALID", "Archived thinking evidence is missing")
            if plan.snapshot.get("placement_contract_version") is not None:
                if (not isinstance(archive.get("projected_material_occurrences"), list)
                        or archive.get("placement_plan_digest") != plan.snapshot["material_placement_plan"]["plan_digest"]):
                    raise ExecutionConflictError("Archived material placement facts are missing or changed")
            binding = archive.get("continuation_execution_binding")
            if (plan.snapshot.get("continuation_intent_plan") or {}).get("schema_version") == "relay-continuation-plan/2":
                if (not isinstance(binding, dict) or binding.get("binding_hash") != stable_hash({
                    key: value for key, value in binding.items() if key != "binding_hash"
                })):
                    raise ExecutionConflictError("Archived continuation execution binding is missing or changed")
                if (plan.snapshot.get("schema_version") in V3_FENCED_REQUEST_VERSIONS
                        and binding.get("effective_mode") not in (None, "disabled")
                        and (row.get("sealed_continuation_binding") != binding
                             or row.get("prepared_payload_hash") != archive.get("seal_hash"))):
                    raise ExecutionConflictError("Archived continuation execution differs from the database seal")
            archived_result = archive["result"]
            if (plan.snapshot.get("effective_wire_protocol") or plan.snapshot.get("protocol")) == "gemini_interactions":
                from app.protocol_adapters.profiles.gemini_interactions import InteractionsResultError
                from app.protocol_adapters.wire_projection.http_wire import decode_entity

                encoding = (archive["observation"].get("response_capture") or {}).get("content_encoding")
                if encoding is None:
                    encoding = (archived_result.get("observed", {}).get("response_headers") or {}).get("content-encoding")
                try:
                    response = json.loads(decode_entity(raw, encoding))
                except Exception as exc:
                    error = InteractionsResultError("GEMINI_INTERACTIONS_COMPLETION_UNPROVEN",
                                                    "Archived Gemini response cannot establish completion",
                                                    unknown_completion=True)
                    error.provider_success_object_id = row["provisional_result_object_id"]
                    error.provider_output_object_id = row.get("provisional_output_object_id")
                    raise error from exc
                if response != archived_result.get("raw_json"):
                    raise ExecutionConflictError("Gemini response archive differs from the original body")
                archived_result = {**archived_result, "raw_json": response}
            result = StandardizedProviderResult(raw_bytes=raw, **archived_result)
            fact = ActualExecutionFact(str(row["id"]), "result_stored", standardized_result=result,
                provisional_raw_object_id=row["provisional_result_object_id"],
                provisional_output_object_id=row.get("provisional_output_object_id"),
                execution_observation=archive["observation"], continuation_binding=binding,
                projected_material_occurrences=archive.get("projected_material_occurrences") or [])
            return await self.finalize(plan, fact)
        # Historical requests already contain their validated compact result and
        # history object. Preserve that frozen recovery format unchanged.
        if (plan.snapshot.get("effective_wire_protocol") or plan.snapshot.get("protocol")) == "gemini_interactions":
            from app.protocol_adapters.profiles.gemini_interactions import (
                InteractionsResultError, validate_interactions_completion,
            )
            from app.protocol_adapters.wire_projection.http_wire import decode_entity

            raw_id = row.get("provisional_result_object_id")
            if not raw_id:
                raise ProviderRequestError("GEMINI_INTERACTIONS_COMPLETION_UNPROVEN",
                                           "Gemini commit recovery requires its original response")
            raw = await self.artifacts.load_bytes(raw_id, tenant_id=row["tenant_id"],
                                                 conversation_hash=row["conversation_hash"])
            encoding = ((marker.get("observed") or {}).get("response_headers") or {}).get("content-encoding")
            try:
                response = json.loads(decode_entity(raw, encoding))
            except Exception as exc:
                raise InteractionsResultError("GEMINI_INTERACTIONS_COMPLETION_UNPROVEN",
                                              "Archived Gemini response cannot establish completion",
                                              unknown_completion=True) from exc
            validate_interactions_completion(response, plan.snapshot)
        kwargs = dict(request_id=str(row["id"]), session_id=str(row["session_id"]),
            history_object_id=row.get("provisional_history_object_id"), result_object_id=row["provisional_result_object_id"],
            output_object_id=row.get("provisional_output_object_id"), compact_result=thaw_json(marker),
            provider_response_id=row.get("provider_response_id"), expected_history_version=int(row["expected_history_version"]))
        if row.get("request_identity_version") in V3_FENCED_REQUEST_VERSIONS:
            ok = await self.repo.complete_request_v3(**kwargs, fence_owner=active_fence.owner, fence_epoch=active_fence.epoch)
        else:
            ok = await self.repo.complete_request(**kwargs, lease_owner=active_fence.owner if active_fence else None,
                                                   lease_epoch=active_fence.epoch if active_fence else None)
        if not ok: raise ExecutionConflictError("Stored result could not be atomically committed")
        return thaw_json(marker)

    async def fail_fact(self, plan, fact):
        row, fence = plan.request_record, plan.execution_fence
        error = thaw_json(fact.raw_error_envelope or {})
        unknown = bool(error.get("unknown_completion"))
        if fact.provider_dispatch_state == "result_stored":
            # A persistence/observation error after raw facts were stored cannot
            # invalidate them. Leave recovery to the execution plane.
            return None
        kwargs = dict(request_id=str(row["id"]), session_id=str(row["session_id"]), error=error,
                      status="indeterminate" if unknown else "failed", release_session=not unknown)
        if row.get("request_identity_version") in V3_FENCED_REQUEST_VERSIONS:
            ok = await self.repo.fail_request_v3(**kwargs, fence_owner=fence.owner, fence_epoch=fence.epoch)
        else:
            ok = await self.repo.fail_request(**kwargs, lease_owner=fence.owner if fence else None,
                                              lease_epoch=fence.epoch if fence else None)
        invalid_anchor_id = error.get("_relay_invalid_continuation_anchor")
        if ok and not unknown and invalid_anchor_id and hasattr(self.repo, "invalidate_continuation_anchor"):
            await self.repo.invalidate_continuation_anchor(
                anchor_id=str(invalid_anchor_id),
                session_id=str(row["session_id"]),
                request_id=str(row["id"]),
                reason=str(error.get("_relay_invalid_continuation_reason") or "upstream_anchor_rejected"),
            )
        return ok
