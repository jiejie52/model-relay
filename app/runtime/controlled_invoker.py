from __future__ import annotations

from dataclasses import replace

import asyncio
import hashlib
import time
import logging
import math
from typing import Any

from app.immutable import thaw_json
from app.materials.resolver import (
    arm_current_prefetched_read_budget,
    clear_current_prefetched_bytes,
    current_material_io_cache,
)
from app.observability.http_wire_logger import wire_context, wire_logging_enabled_for_context
from app.observability.response_capture import (
    current_response_capture, response_capture_scope, response_diagnostics, attach_response_evidence,
)
from app.protocol_adapters.usage_normalizer import (
    normalize_gemini_implicit_cache_observation,
    normalize_observed_cache_audit,
)
from app.protocol_adapters.cache_usage import normalize_cache_usage
from app.core.idempotency import stable_hash
from app.protocol_adapters.error_observation import provider_http_error_observation
from app.protocol_adapters.base import ProviderHTTPError
from app.observability import elapsed_ms, error as log_error, info as log_info, now_ms, exception_failure_class, warning as log_warning
from app.utils import json_bytes, utcnow


logger = logging.getLogger("model-relay-runtime")


from app.shared_contracts import ExecutionConflictError
from app.runtime.contracts import ActualExecutionFact

from app.runtime.condition_verifier import route_revision
from app.runtime.execution_guard import ensure_execution_allowed


def _transport_failure_diagnostics(diagnostics: dict[str, Any]) -> dict[str, Any]:
    """Extract transport progress and connection stage fields for failure logs."""
    return {
        "transport_phase": diagnostics.get("phase"),
        "reason_code": diagnostics.get("reason_code"),
        "request_body_bytes": diagnostics.get("request_body_bytes"),
        "request_body_bytes_written": diagnostics.get("request_body_bytes_written"),
        "request_body_chunks_written": diagnostics.get("request_body_chunks_written"),
        "in_flight_chunk_bytes": diagnostics.get("in_flight_chunk_bytes"),
        "stream_events_received": diagnostics.get("stream_events_received"),
        "response_headers_received": diagnostics.get("response_headers_received"),
        "tcp_connect_completed": diagnostics.get("tcp_connect_completed"),
        "tls_handshake_completed": diagnostics.get("tls_handshake_completed"),
        "failed_transport_event": diagnostics.get("failed_transport_event"),
        "last_transport_event": diagnostics.get("last_transport_event"),
    }


def _expected_dispatch_object_reads(state) -> dict[str, int]:
    """Count sealed object reads expected once adapter execution begins."""
    cache = current_material_io_cache()
    if cache is None or not cache.bytes_by_object_id:
        return {}
    by_id = {str(b.get("material_id")): b for b in state.sealed_bundle.material_bindings}
    sealed_parts = getattr(state.sealed_bundle, "sealed_ordered_parts", None)
    effective_proto = str(
        state.snapshot.get("effective_wire_protocol") or state.snapshot.get("protocol") or ""
    ).strip().lower()
    physical = getattr(state.sealed_bundle, "provider_physical_plan", None)
    gemini_native_already_projected = (
        effective_proto == "gemini_native"
        and isinstance(physical, dict)
        and isinstance((physical.get("full_uncached_payload") or {}).get("contents"), list)
    )
    counts: dict[str, int] = {}
    if sealed_parts is not None:
        target_ids = [
            str(slot["material_id"])
            for slot in sealed_parts
            if isinstance(slot, dict) and slot.get("kind") == "material_ref" and slot.get("material_id")
        ]
        if not gemini_native_already_projected:
            for slot in sealed_parts:
                if isinstance(slot, dict) and slot.get("kind") == "text" and slot.get("text_object_id"):
                    toid = str(slot["text_object_id"])
                    if toid in cache.bytes_by_object_id:
                        counts[toid] = counts.get(toid, 0) + 1
    else:
        target_ids = [str(material_id) for material_id in state.sealed_bundle.material_ids]
    for mid in target_ids:
        binding = by_id.get(mid) or {}
        meta = binding.get("metadata") if isinstance(binding.get("metadata"), dict) else {}
        proj_oid = binding.get("projection_object_id")
        ext_oid = meta.get("extraction_object_id")
        raw_oid = (
            binding.get("object_id")
            or (cache.materials_by_id.get(mid) or {}).get("object_id")
            or (cache.fallbacks_by_id.get(mid) or {}).get("object_id")
        )
        if proj_oid:
            oid = str(proj_oid)
        elif binding.get("purpose") == "file-extract" and ext_oid:
            oid = str(ext_oid)
        elif raw_oid:
            oid = str(raw_oid)
        else:
            continue
        if oid in cache.bytes_by_object_id:
            counts[oid] = counts.get(oid, 0) + 1
    return counts


class ControlledInvoker:
    def __init__(self, repo, providers, artifacts, cache, settings):
        self.repo, self.providers, self.artifacts, self.cache, self.settings = repo, providers, artifacts, cache, settings

    async def invoke_once_and_record(self, state):
        await ensure_execution_allowed(states=("dispatch_started",))
        state.sealed_bundle.verify_integrity()
        affinity_headers = {key: state.wire["affinity_token"] for key in (
            state.wire.get("affinity_header"), state.wire.get("secondary_affinity_header"))
            if key and state.wire.get("affinity_token")}
        if affinity_headers != state.sealed_bundle.affinity_headers:
            raise ExecutionConflictError("Transport affinity differs from the sealed dispatch inputs")
        # Legacy/non-cache-aware Requests may not have passed through
        # build_wire_context. The model identity is nevertheless required by
        # the model-scoped HTTP wire-log filter.
        state.wire.setdefault("provider", state.snapshot.get("provider"))
        state.wire.setdefault("channel", state.snapshot.get("channel_id"))
        state.wire.setdefault("model", state.snapshot.get("model"))
        state.wire.setdefault("request_id", state.request_id)
        state.wire.setdefault("session_id", state.session_id)
        effective_protocol = state.snapshot.get("effective_wire_protocol") or state.snapshot.get("protocol")
        adapter = self.providers.get_v2(str(state.snapshot["connection_id"]), protocol=effective_protocol)
        provider_started_ms = now_ms()
        metadata = state.snapshot.get("metadata") if isinstance(state.snapshot.get("metadata"), dict) else {}
        input_value = state.snapshot.get("input") if isinstance(state.snapshot.get("input"), dict) else {}
        business_stage = metadata.get("stage") or metadata.get("purpose") or input_value.get("stage")
        cont_binding = thaw_json(state.sealed_bundle.continuation_execution_binding)
        if not isinstance(cont_binding, dict):
            raw_cb = getattr(state, "continuation_binding", None)
            if hasattr(raw_cb, "to_dict"):
                cont_binding = raw_cb.to_dict()
            elif isinstance(raw_cb, dict):
                cont_binding = dict(raw_cb)
            else:
                cont_binding = {}
        cont_mode = cont_binding.get("effective_mode") or cont_binding.get("mechanism") or "disabled"
        used_parent_anchor = bool(cont_binding.get("active_anchor_id") and not cont_binding.get("fallback_occurred"))
        delta_turns_count = (
            max(0, len(state.history) - int(cont_binding.get("covered_turn_count") or 0))
            if used_parent_anchor
            else len(state.history)
        )
        log_info(
            logger,
            "provider_call_started",
            request_id=state.request_id,
            session_id=state.session_id,
            provider=state.snapshot.get("provider"),
            connection_id=state.snapshot.get("connection_id"),
            model=state.snapshot.get("model"),
            adapter_version=getattr(adapter, "adapter_version", None),
            route_revision=route_revision(state.session),
            phase="model_inference",
            business_stage=business_stage,
            material_count=len(state.material_ids),
            cache_mechanism=(state.cache_binding or {}).get("mechanism"),
            continuation_mode=cont_mode,
            used_parent_anchor=used_parent_anchor,
            delta_turns_count=delta_turns_count,
        )
        diagnostics = current_response_capture()
        if diagnostics is None:
            diagnostics = {}
        diagnostics.clear()
        diagnostics.update(phase="model_inference", request_id=state.request_id, session_id=state.session_id,
                           provider=state.snapshot.get("provider"), model=state.snapshot.get("model"),
                           protocol=state.snapshot.get("protocol"), _started=time.monotonic())

        async def archive_response(raw, evidence):
            # Evidence is archived before protocol parsing, without publishing
            # result_stored or changing the request/session execution state.
            await ensure_execution_allowed(states=("dispatch_started",))
            filename = "raw-response.json" if evidence["body_complete"] else "raw-response.partial.bin"
            evidence["body_object_id"] = await self.artifacts.store_object(
                state.request_row, filename, raw,
                evidence.get("content_type") or "application/octet-stream")
            evidence["metadata_object_id"] = await self.artifacts.store_object(
                state.request_row, "response-metadata.json", json_bytes(response_diagnostics(evidence)),
                "application/json")

        diagnostics["_recorder"] = archive_response
        progress_interval = float(getattr(self.settings, "provider_progress_log_interval_seconds", 30.0) or 0.0)

        async def _emit_progress_loop() -> None:
            while True:
                await asyncio.sleep(progress_interval)
                log_info(
                    logger,
                    "provider_call_progress",
                    request_id=state.request_id,
                    session_id=state.session_id,
                    provider=state.snapshot.get("provider"),
                    connection_id=state.snapshot.get("connection_id"),
                    model=state.snapshot.get("model"),
                    phase="model_inference",
                    transport_phase=diagnostics.get("phase"),
                    request_body_bytes=diagnostics.get("request_body_bytes"),
                    request_body_bytes_written=diagnostics.get("request_body_bytes_written"),
                    request_body_chunks_written=diagnostics.get("request_body_chunks_written"),
                    response_headers_received=diagnostics.get("response_headers_received", False),
                    bytes_received=diagnostics.get("bytes_received", 0),
                    stream_events_received=diagnostics.get("stream_events_received"),
                    elapsed_ms=elapsed_ms(provider_started_ms),
                )

        progress_task: asyncio.Task[None] | None = (
            asyncio.create_task(_emit_progress_loop()) if progress_interval > 0.0 else None
        )
        try:
            state.wire["phase"] = "inference"
            expected_reads = _expected_dispatch_object_reads(state)
            arm_current_prefetched_read_budget(expected_reads)
            io_cache = current_material_io_cache()
            if io_cache is not None:
                io_cache.evict_prefixed_uncounted("composite_text:", set(expected_reads.keys()))
            with response_capture_scope(diagnostics), wire_context(state.wire):
                try:
                    result = await adapter.execute(
                        state.sealed_bundle
                    )
                finally:
                    clear_current_prefetched_bytes()
        except asyncio.CancelledError as exc:
            attach_response_evidence(exc, diagnostics)
            transport_diag = _transport_failure_diagnostics(diagnostics)
            transport_diag["response_headers_received"] = diagnostics.get("response_headers_received", False)
            log_warning(logger, "provider_call_cancelled", request_id=state.request_id,
                        session_id=state.session_id, phase=diagnostics.get("phase"),
                        bytes_received=diagnostics.get("bytes_received", 0),
                        upstream_http_status=diagnostics.get("http_status"),
                        **transport_diag)
            raise
        except Exception as exc:
            attach_response_evidence(exc, diagnostics)
            if state.wire.get("affinity_token") and state.fence is not None and isinstance(exc, ProviderHTTPError):
                route_observation = state.wire.get("route_observation") or {}
                expires = state.cache_binding_obj.expires_at if state.cache_binding else None
                handle_rejected = (
                    (state.cache_binding or {}).get("mechanism") == "stateful_resource"
                    and exc.status_code in {403, 404}
                    and bool(expires) and not self.cache.stateful._observation_expiring({"expire_time": expires})
                )
                if route_observation or handle_rejected:
                    try:
                        await self.repo.record_cache_affinity_event(state.request_id, {
                            "affinity_epoch": state.wire["affinity_epoch"], "route": route_observation,
                            "handle_rejected_before_expiry": bool(handle_rejected),
                        }, state.fence)
                    except Exception as audit_exc:
                        log_warning(logger, "cache_affinity_audit_failed", request_id=state.request_id,
                                    error_type=type(audit_exc).__name__)
            provider_error = (
                provider_http_error_observation(exc)
                if isinstance(exc, ProviderHTTPError)
                else None
            )
            failed_cache_observation = {}
            if (str(state.snapshot.get("provider") or "").lower() == "gemini"
                    and wire_logging_enabled_for_context(self.settings, state.wire)):
                failed_cache_observation = normalize_gemini_implicit_cache_observation(
                    response_json=None,
                    explicit_cached_content=(state.cache_binding or {}).get("mechanism") == "stateful_resource",
                )
                failed_cache_observation["provider_implicit_cache_reason"] = "provider_call_failed"
            log_error(
                logger,
                "provider_call_failed",
                exc_info=(False if provider_error is not None else True),
                request_id=state.request_id,
                session_id=state.session_id,
                provider=state.snapshot.get("provider"),
                connection_id=state.snapshot.get("connection_id"),
                model=state.snapshot.get("model"),
                adapter_version=getattr(adapter, "adapter_version", None),
                route_revision=route_revision(state.session),
                phase=(provider_error or {}).get("phase") or getattr(exc, "phase", None) or "model_inference",
                duration_ms=elapsed_ms(provider_started_ms),
                failure_class=exception_failure_class(exc),
                upstream_http_status=(provider_error or {}).get("status") or getattr(exc, "status_code", None),
                upstream_request_id=(provider_error or {}).get("request_id"),
                provider_http_error=provider_error,
                exception_type=type(exc).__name__,
                stream_interrupted=getattr(exc, "stream_interrupted", False),
                bytes_received=getattr(exc, "bytes_received", None),
                **_transport_failure_diagnostics(diagnostics),
                **failed_cache_observation,
            )
            raise
        finally:
            if progress_task is not None:
                progress_task.cancel()
                await asyncio.gather(progress_task, return_exceptions=True)
        diagnostics["phase"] = "response_parsed"
        cache_mechanism = (state.cache_binding or {}).get("mechanism")
        provider_cache_observation = {}
        if (str(state.snapshot.get("provider") or "").lower() == "gemini"
                and wire_logging_enabled_for_context(self.settings, state.wire)):
            provider_cache_observation = normalize_gemini_implicit_cache_observation(
                response_json=result.raw_json,
                explicit_cached_content=cache_mechanism == "stateful_resource",
            )
        log_info(
            logger,
            "provider_call_completed",
            request_id=state.request_id,
            session_id=state.session_id,
            provider=state.snapshot.get("provider"),
            connection_id=state.snapshot.get("connection_id"),
            model=state.snapshot.get("model"),
            adapter_version=getattr(adapter, "adapter_version", None),
            route_revision=route_revision(state.session),
            phase="model_inference",
            duration_ms=elapsed_ms(provider_started_ms),
            http_status=result.http_status,
            upstream_request_id=result.provider_request_id,
            provider_response_id=result.response_id,
            response_bytes=len(result.raw_bytes),
            continuation_mode=cont_mode,
            used_parent_anchor=used_parent_anchor,
            delta_turns_count=delta_turns_count,
            **provider_cache_observation,
        )

        diagnostics["phase"] = "response_archive"
        raw_object_id = diagnostics.get("body_object_id") if (
            diagnostics.get("body_complete") and
            diagnostics.get("body_sha256") == hashlib.sha256(result.raw_bytes).hexdigest()) else None
        if not raw_object_id:
            raw_object_id = await self.artifacts.store_object(
                state.request_row, "raw-response.json", result.raw_bytes, "application/json")
        result = replace(result, observed={**(result.observed or {}),
            "response_capture": response_diagnostics(diagnostics)})
        output_object_id = await self.artifacts.store_object(
            state.request_row,
            "response-output.json",
            json_bytes(result.response_output),
            "application/json",
        )
        # Persist the upstream success body before any Relay parser/schema gate.
        # If validation fails, the original 2xx entity remains available for
        # diagnosis instead of being replaced by a synthetic Relay error.
        if not state.is_v3 and state.fence is None:
            await self.repo.update_request(
                state.request_row["id"],
                {
                    "provisional_result_object_id": raw_object_id,
                    "provisional_output_object_id": output_object_id,
                    "provider_response_id": result.response_id,
                },
            )

        diagnostics["phase"] = "result_processing"
        cache_summary = None
        cache_usage = None
        if state.is_v3:
            plan = state.snapshot.get("cache_plan") if isinstance(state.snapshot.get("cache_plan"), dict) else {}
            usage_observation = normalize_cache_usage(
                protocol=(str(effective_protocol) if effective_protocol else None),
                usage=result.usage,
                effective_mechanism=(state.cache_binding or {}).get("mechanism"),
                requested_mode=str(state.snapshot.get("requested_cache_mode") or "auto"),
            )
            cache_usage = usage_observation.canonical()
            cache_prefix = (state.cache_binding or {}).get("prefix") if isinstance((state.cache_binding or {}).get("prefix"), dict) else {}
            cache_metadata = (state.cache_binding or {}).get("metadata") if isinstance((state.cache_binding or {}).get("metadata"), dict) else {}
            cache_decision_reason = (state.cache_binding or {}).get("decision_reason") or plan.get("decision_reason")
            if cache_mechanism == "stateful_resource":
                if str(cache_decision_reason or "").startswith("resource_created"):
                    cache_resource_action = "created"
                elif "reused" in str(cache_decision_reason or ""):
                    cache_resource_action = "reused"
                else:
                    cache_resource_action = str(cache_decision_reason or "stateful_resource")
            elif cache_mechanism == "implicit_prefix":
                cache_resource_action = "implicit_prefix_projected"
            else:
                cache_resource_action = "none"
            cache_cost_observation: dict[str, Any] = {
                "status": "unavailable",
                "reason": "provider_usage_or_frozen_price_schedule_incomplete",
            }
            cache_plan_config = plan.get("mechanism_config") if isinstance(plan.get("mechanism_config"), dict) else {}
            if plan.get("schema_version") == "relay-unified-cache-plan/1":
                cache_plan_config = ((plan.get("candidates") or {}).get(cache_mechanism) or {}).get("mechanism_config") or {}
                cache_usage["arbitration"] = cache_metadata.get("arbitration")
            price_schedule = cache_plan_config.get("prefix_growth") if isinstance(cache_plan_config.get("prefix_growth"), dict) else {}
            economics_for_observation = cache_plan_config.get("auto_economics") if isinstance(cache_plan_config.get("auto_economics"), dict) else {}
            resolver_version = str(plan.get("resolver_version") or "")
            new_cost_observation = (
                (resolver_version == "relay-cache-resolver/5"
                 and economics_for_observation.get("new_economics_policy") == "current_read/1")
                or (resolver_version in {"relay-cache-resolver/6", "relay-cache-resolver/7"}
                    and economics_for_observation.get("new_economics_policy") == "relative_cache/2")
            )
            if new_cost_observation:
                price_schedule = (
                    economics_for_observation.get("price_schedule")
                    if isinstance(economics_for_observation.get("price_schedule"), dict)
                    else {}
                )
            price_currency = str(price_schedule.get("currency") or "").strip().upper()
            price_revision = str(price_schedule.get("price_revision") or "").strip()
            prompt_total = cache_usage.get("prompt_tokens_total")
            cache_read_tokens = cache_usage.get("cache_read_tokens")
            uncached_input_tokens = cache_usage.get("uncached_input_tokens")
            try:
                input_rate = float(price_schedule.get("input_cost_per_million_tokens"))
                if resolver_version in {"relay-cache-resolver/6", "relay-cache-resolver/7"} and economics_for_observation.get("new_economics_policy") == "relative_cache/2":
                    read_rate = input_rate * float(economics_for_observation.get("cache_read_input_ratio", 0.1))
                else:
                    read_rate = float(price_schedule.get("cache_read_cost_per_million_tokens"))
                if (
                    price_currency
                    and price_revision
                    and prompt_total is not None
                    and cache_read_tokens is not None
                    and uncached_input_tokens is not None
                    and math.isfinite(input_rate)
                    and math.isfinite(read_rate)
                    and input_rate >= 0
                    and read_rate >= 0
                ):
                    input_cost = float(uncached_input_tokens) * input_rate / 1_000_000.0
                    read_cost = float(cache_read_tokens) * read_rate / 1_000_000.0
                    write_cost = 0.0
                    storage_cost = 0.0
                    complete = True
                    if cache_resource_action == "created":
                        write_rate = price_schedule.get("cache_write_cost_per_million_tokens")
                        storage_rate = price_schedule.get("storage_cost_per_million_tokens_minute")
                        prefix_tokens = cache_metadata.get("prefix_token_count")
                        ttl_seconds = cache_metadata.get("ttl_seconds") or cache_plan_config.get("ttl_seconds")
                        if (resolver_version in {"relay-cache-resolver/6", "relay-cache-resolver/7"}
                            and economics_for_observation.get("new_economics_policy") == "relative_cache/2"):
                            write_rate = input_rate * float(economics_for_observation.get("explicit_create_input_ratio", 1.0))
                        elif (new_cost_observation and write_rate is None
                            and economics_for_observation.get("no_separate_creation_fee_verified") is True):
                            write_rate = 0.0
                        if (write_rate is None or prefix_tokens is None
                            or (not new_cost_observation and (storage_rate is None or ttl_seconds is None))):
                            complete = False
                        else:
                            write_rate_value = float(write_rate)
                            storage_rate_value = float(storage_rate) if storage_rate is not None else None
                            if (
                                not math.isfinite(write_rate_value) or write_rate_value < 0
                                or (storage_rate_value is not None and
                                    (not math.isfinite(storage_rate_value) or storage_rate_value < 0))
                            ):
                                complete = False
                            else:
                                write_cost = float(prefix_tokens) * write_rate_value / 1_000_000.0
                                storage_cost = (
                                    float(prefix_tokens) * (float(ttl_seconds) / 60.0)
                                    * storage_rate_value / 1_000_000.0
                                    if storage_rate_value is not None and ttl_seconds is not None
                                    else None
                                )
                    if complete:
                        cache_cost_observation = {
                            "status": "estimated_from_frozen_price_schedule",
                            "currency": price_currency,
                            "price_revision": price_revision,
                            "scope": "input_and_cache_only_excludes_output_tokens",
                            "uncached_input_cost": round(input_cost, 10),
                            "cache_read_cost": round(read_cost, 10),
                            "cache_write_cost": round(write_cost, 10),
                            "ttl_storage_cost": round(storage_cost, 10) if storage_cost is not None else None,
                            "total_estimated_cost": (
                                None if new_cost_observation else
                                round(input_cost + read_cost + write_cost + storage_cost, 10)
                            ),
                            "total_estimated_cost_excluding_storage": (
                                round(input_cost + read_cost + write_cost, 10)
                                if new_cost_observation else None
                            ),
                            "storage_excluded_from_optimization": new_cost_observation,
                            "pricing_basis": (
                                "relative_input_equivalent_policy"
                                if resolver_version in {"relay-cache-resolver/6", "relay-cache-resolver/7"}
                                and economics_for_observation.get("new_economics_policy") == "relative_cache/2"
                                else "frozen_price_schedule"
                            ),
                            "cache_read_input_ratio": (
                                economics_for_observation.get("cache_read_input_ratio", 0.1)
                                if resolver_version in {"relay-cache-resolver/6", "relay-cache-resolver/7"}
                                and economics_for_observation.get("new_economics_policy") == "relative_cache/2"
                                else None
                            ),
                            "explicit_create_input_ratio": (
                                economics_for_observation.get("explicit_create_input_ratio", 1.0)
                                if resolver_version in {"relay-cache-resolver/6", "relay-cache-resolver/7"}
                                and economics_for_observation.get("new_economics_policy") == "relative_cache/2"
                                else None
                            ),
                        }
            except (TypeError, ValueError, OverflowError):
                pass
            if str(state.snapshot.get("provider") or "").lower() == "gemini":
                binding_prefix_token_count = cache_metadata.get("prefix_token_count")
                if binding_prefix_token_count is None and isinstance(state.cache_binding_obj.prefix, dict):
                    binding_prefix_token_count = state.cache_binding_obj.prefix.get("prefix_token_count")
                cache_usage.update(
                    {
                        "material_reuse": state.material_reuse_observation,
                        "material_fingerprint": ((state.context_plan or {}).get("material_reuse") or {}).get("ordered_material_fingerprint"),
                        "planned_mechanism": plan.get("planned_mechanism"),
                        "implicit_prefix_fingerprint": (state.provider_physical_plan or {}).get("implicit_prefix_fingerprint"),
                        "payload_hash": state.wire.get("payload_sha256"),
                        "admission_status": cache_metadata.get("admission_status"),
                        "cache_resource_action": cache_resource_action,
                        "effective_cache_mechanism": cache_mechanism,
                        "reuse_evidence_key": state.snapshot.get("reuse_evidence_key"),
                        "cache_prefix_token_count": binding_prefix_token_count,
                        "cache_ttl_seconds": cache_metadata.get("ttl_seconds") or cache_plan_config.get("ttl_seconds"),
                        "cache_prefix_version": cache_prefix.get("prefix_version"),
                        "cache_resource_generation": (state.cache_binding or {}).get("resource_generation"),
                        "cache_content_fingerprint": cache_prefix.get("content_fingerprint") or cache_prefix.get("prefix_fingerprint"),
                        "cache_cost_observation": cache_cost_observation,
                    }
                )
                if cache_metadata.get("prefix_growth_decision") is not None:
                    cache_usage["prefix_growth_decision"] = cache_metadata.get("prefix_growth_decision")
            if state.upgrade and state.wire.get("normalize"):
                cache_usage["affinity_audit"] = {
                    "affinity_epoch": state.wire.get("affinity_epoch"),
                    "route": state.wire.get("route_observation") or {},
                    "physical_chain": state.wire.get("physical_chain") or [],
                    "semantic_fingerprint": state.wire.get("semantic_fingerprint"),
                    "prefix_diff": state.wire.get("prefix_diff"),
                    "compared_request_id": state.wire.get("compared_request_id"),
                    "read_tokens": cache_usage.get("cache_read_tokens"),
                    "implicit_active": bool((cache_metadata.get("tracks") or {}).get(
                        "implicit_effective" if int(state.upgrade.get("version") or 0) >= 2 else "implicit_base"
                    )),
                    "payload_sha256": state.wire.get("payload_sha256"),
                }
                cache_usage["cache_tracks"] = cache_metadata.get("tracks")
            if int(state.upgrade.get("version") or 0) >= 2:
                audit = normalize_observed_cache_audit(
                    protocol=str(state.snapshot.get("protocol") or ""), response_json=result.raw_json,
                    response_headers=state.wire.get("route_observation") or {},
                    track_facts=cache_metadata.get("tracks") or {},
                    payload_stripped_bytes=int((result.observed or {}).get("payload_stripped_bytes") or 0),
                )
                action = (
                    "BYPASS_OFF" if state.snapshot.get("requested_cache_mode") == "off"
                    else "IMPLICIT_WATCHDOG_BELOW_THRESHOLD" if cache_decision_reason == "insufficient_prefix_length"
                    else "ROLL_STATEFUL_SNAPSHOT" if cache_resource_action == "created" and cache_metadata.get("prefix_growth_decision")
                    else "CREATE_INITIAL_STATEFUL" if cache_resource_action == "created"
                    else "REUSE_STATEFUL_WITH_SUFFIX" if cache_mechanism == "stateful_resource"
                    else "BREAKPOINT_AND_IMPLICIT" if cache_mechanism == "breakpoint"
                    else "IMPLICIT_ONLY_ACTIVE" if cache_mechanism == "implicit_prefix"
                    else "UNCACHED_SAME_CONTEXT"
                )
                cache_usage.update(
                    observed_cache_audit=audit, payload_stripped_bytes=audit["payload_stripped_bytes"],
                    cache_decision_reason=cache_decision_reason, action=action,
                )
            cache_summary = {
                "material_reuse": state.material_reuse_observation if str(state.snapshot.get("provider") or "").lower() == "gemini" else None,
                "material_fingerprint": ((state.context_plan or {}).get("material_reuse") or {}).get("ordered_material_fingerprint"),
                "requested_cache_mode": state.snapshot.get("requested_cache_mode"),
                "requested_cache_mechanism": state.snapshot.get("requested_cache_mechanism", "auto"),
                "estimated_future_reuses": (plan.get("reuse_prediction") or {}).get("expected_future_reuses"),
                "reuse_evidence_source": (plan.get("reuse_prediction") or {}).get("source"),
                "selection_evidence": plan.get("selection_evidence") or {},
                "cache_cost_decision": cache_metadata.get("cache_cost_decision"),
                "planned_mechanism": plan.get("planned_mechanism"),
                "effective_cache_mechanism": cache_mechanism,
                "cache_tracks": cache_metadata.get("tracks"),
                "prefix_diff": state.wire.get("prefix_diff"),
                "execution_mechanism": cache_mechanism,
                # At this point the physical CacheExecutionBinding has been
                # installed and sealed, so any final-threshold guard is resolved.
                "resolution_status": "finalized",
                "decision_reason": cache_decision_reason,
                **{k: v for k, v in cache_usage.items() if k != "affinity_audit"},
            }

        diagnostics["phase"] = "result_persistence"
        await ensure_execution_allowed(states=("dispatch_started",))
        result = replace(result, normalized_usage={**result.normalized_usage, **(cache_usage or {})})
        observation = {"response_capture": response_diagnostics(diagnostics), "observed_thinking": (result.observed or {}).get("observed_thinking"),
                       "cache_summary": cache_summary, "cache_usage": cache_usage,
                       "affinity_epoch": (state.wire.get("affinity_epoch") if isinstance(state.wire, dict) else None),
                       "normalize": bool(state.wire.get("normalize")), "recorded_at": utcnow().isoformat()}
        continuation_binding = thaw_json(state.sealed_bundle.continuation_execution_binding)
        if isinstance(state.wire, dict) and "continuation_rejected_candidates" in state.wire:
            observation["continuation_rejected_candidates"] = state.wire["continuation_rejected_candidates"]
        if (
            state.snapshot.get("protocol") == "gemini_interactions"
            or (
                isinstance(continuation_binding, dict)
                and continuation_binding.get("effective_mode")
                in {"stateless_full_replay", "stateful_root_init", "stateful_anchor_delta"}
            )
        ):
            from app.core.cache_fingerprint import estimated_tokens

            covered = (continuation_binding or {}).get("covered_turn_count", 0)
            omitted_tokens = 0
            for turn in state.history[:covered]:
                transport = turn.get("transport_history") or {}
                omitted_tokens += estimated_tokens([
                    transport.get("interaction_user_input")
                    or transport.get("user_content")
                    or transport.get("user_item")
                    or transport.get("user_message"),
                    transport.get("interaction_model_steps")
                    or transport.get("model_content")
                    or transport.get("response_output")
                    or transport.get("assistant_message"),
                ])
            upstream_total_input = result.usage.get("input_tokens")
            if upstream_total_input is None:
                upstream_total_input = result.usage.get("prompt_tokens", result.usage.get("total_input_tokens"))
            observation["continuation_usage"] = {
                "covered_turn_count": covered,
                "relay_omitted_history_estimated_tokens": omitted_tokens,
                "upstream_total_input_tokens": upstream_total_input,
                "upstream_implicit_cached_tokens": result.cached_tokens,
            }
        if state.snapshot.get("placement_contract_version") is not None:
            from app.observability.material_metrics import material_metrics
            metrics = material_metrics(state.snapshot, state.provider_physical_plan, state.historical_pinned_bindings, result, cache_binding=state.cache_binding)
            observation["material_metrics"] = metrics
            log_info(logger, "material_placement_execution", request_id=state.request_id, session_id=state.session_id, **metrics)
        # Archive the standardized response and observations for execution-plane
        # recovery. Raw response bytes stay in their original object.
        archived_result = {name: getattr(result, name) for name in (
            "raw_json", "text", "response_id", "usage", "cached_tokens", "response_output", "history_entry",
            "http_status", "provider_request_id", "observed", "normalized_usage")}
        fact_object_id = await self.artifacts.store_object(state.request_row, "execution-fact.json", json_bytes({
            "schema_version": "relay-execution-fact/2", "request_id": state.request_id,
            "snapshot_hash": stable_hash(state.plan.snapshot),
            "continuation_execution_binding": continuation_binding,
            "seal_hash": state.sealed_bundle.seal_hash, "raw_sha256": __import__("hashlib").sha256(result.raw_bytes).hexdigest(),
            "result": archived_result, "observation": observation, "audit_context": state.snapshot.get("audit_context") or {},
            **({"projected_material_occurrences": state.projected_material_occurrences,
                "placement_plan_digest": state.snapshot["material_placement_plan"]["plan_digest"]}
               if state.snapshot.get("placement_contract_version") is not None else {}),
        }), "application/json")
        marker = {"_relay_execution_fact": fact_object_id, "schema_version": "relay-result-pending-commit/1"}
        if state.fence is not None:
            stored = await self.repo.store_result_v3(
                request_id=state.request_id, result_object_id=raw_object_id, output_object_id=output_object_id,
                history_object_id=None, compact_result=marker, provider_response_id=result.response_id,
                cache_usage=cache_usage, fence_owner=state.fence.owner, fence_epoch=state.fence.epoch)
            if not stored: raise ExecutionConflictError("A stale execution fence cannot publish result_stored")
        else:
            await self.repo.update_request(state.request_id, {"provider_dispatch_state": "result_stored",
                "provisional_result_object_id": raw_object_id, "provisional_output_object_id": output_object_id,
                "provisional_history_object_id": None, "provisional_compact_result": marker,
                "provider_response_id": result.response_id})
        diagnostics["phase"] = "result_stored"
        return ActualExecutionFact(state.request_id, "result_stored", state.material_bindings, state.cache_binding,
            {"seal_id": state.request_id, "seal_hash": state.sealed_bundle.seal_hash}, result,
            raw_object_id, output_object_id, execution_observation=observation,
            projected_material_occurrences=state.projected_material_occurrences,
            continuation_binding=continuation_binding)
