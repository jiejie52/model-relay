from __future__ import annotations

import copy
import json
from typing import Any

import httpx

from app.protocol_adapters.base import ProviderHTTPError, ProviderRequestError
from app.protocol_adapters.native_evidence import native_response_facts
from app.protocol_adapters.wire_projection.http_wire import decode_entity, observed_response_facts, post_json_and_read_raw
from app.protocol_adapters.v2_base import SealedDispatchBundle, StandardizedProviderResult
from app.observability.http_wire_logger import normalization_active
from app.runtime.transport_guard import provider_transport
from app.core.context_codec import serialize_wire
from app.config import Settings
from app.core.idempotency import CANONICAL_REQUEST_VERSIONS
from app.canonical_schema import (
    StructuredOutputSpec,
    append_structured_output_prompt,
    format_structured_output_prompt_guidance,
    resolve_structured_output,
)
from app.protocol_adapters.wire_projection.gemini_physical import GEMINI_PHYSICAL_LAYOUT_VERSION, GEMINI_PHYSICAL_LAYOUT_VERSION_V7, GEMINI_PHYSICAL_LAYOUT_VERSION_V9, GEMINI_PHYSICAL_LAYOUT_VERSION_V10, SUPPORTED_GEMINI_PHYSICAL_LAYOUT_VERSIONS
from app.protocol_adapters.wire_projection.gemini_wire import project_current_user_content, project_history_contents, project_system_instruction, validate_cached_content_handle




def _append_gemini_content_schema_guidance(payload: dict[str, Any], spec: StructuredOutputSpec) -> None:
    """Append canonical JSON Schema instructions to the current user tail without setting responseSchema."""
    guidance = format_structured_output_prompt_guidance(spec)
    if not guidance:
        return
    contents = payload.get("contents")
    if not isinstance(contents, list) or not contents:
        return
    last_turn = contents[-1]
    if not isinstance(last_turn, dict):
        return
    parts = last_turn.get("parts")
    if not isinstance(parts, list):
        parts = []
        last_turn["parts"] = parts
    if parts and isinstance(parts[-1], dict) and "text" in parts[-1]:
        parts[-1]["text"] = append_structured_output_prompt(str(parts[-1].get("text") or ""), guidance)
    else:
        parts.append({"text": guidance})


class GeminiNativeAdapter:
    """Gemini native generateContent over AIHubMix Gemini Native Proxy."""

    adapter_version = "gemini-native/9"
    _PROTECTED = {"contents", "systemInstruction", "cachedContent", "model"}
    _CACHED_INFERENCE_FORBIDDEN = {"systemInstruction", "tools", "toolConfig"}

    def __init__(self, settings: Settings, *, connection=None, transport=None):
        if connection is None:
            from app.compatibility.connection_config import legacy_runtime
            connection = legacy_runtime(settings, "gemini_native")
        self.connection, self.settings = connection, settings
        self.base_url = connection.rest_base
        self._transport = transport

    def _prepare_payload(self, context: SealedDispatchBundle) -> tuple[dict[str, Any], dict[str, Any], int, dict[str, Any]]:
        payload, user_content = self._build_context_payload(context)

        self._apply_model_options(payload, context.snapshot)

        spec = resolve_structured_output(
            context.snapshot,
            fallback_name="structured_output" if normalization_active() else str(context.snapshot.get("metadata", {}).get("stage") or "structured_output"),
        )
        if spec is not None:
            if spec.mode == "json_object":
                generation = payload.get("generationConfig")
                if not isinstance(generation, dict):
                    generation = {}
                    payload["generationConfig"] = generation
                generation["responseMimeType"] = "application/json"
            elif spec.mode == "json_schema" and spec.schema is not None:
                _append_gemini_content_schema_guidance(payload, spec)

        # AIHubMix follows the Gemini CachedContent contract here: once a
        # cachedContent reference is present, systemInstruction/tools/toolConfig
        # must come from the CachedContent resource, not generateContent. Run
        # this after all option/structured-output projection so no legacy
        # provider_payload field can re-introduce a forbidden top-level key.
        self._enforce_cached_inference_wire(payload, context)

        # Keep the requested native field order even when HTTP normalization is disabled.
        if "systemInstruction" in payload:
            payload = {"systemInstruction": payload["systemInstruction"],
                       **{key: value for key, value in payload.items() if key != "systemInstruction"}}
        stripped_bytes = 0
        if int((context.snapshot.get("cache_upgrade") or {}).get("version") or 0) >= 2 and payload.get("cachedContent"):
            tail = payload.get("contents") or []
            minimum = int(context.snapshot["cache_upgrade"].get("tail_min_chars") or 1)
            tail_text = "".join(str(part.get("text") or "") for part in (tail[-1].get("parts") or [])) if tail else ""
            if not tail or tail[-1].get("role") != "user" or len(tail_text.strip()) < minimum:
                raise ProviderRequestError("TAIL_TURN_RESERVATION_VIOLATION", "Cached inference requires the original nonempty user tail")
            full = copy.deepcopy((context.provider_physical_plan or {}).get("full_uncached_payload") or {})
            for key, value in payload.items():
                if key not in {"cachedContent", "contents"}:
                    full[key] = value
            stripped_bytes = max(0, len(serialize_wire(full)) - len(serialize_wire(payload)))
            del full
        evidence_payload = (
            {"generationConfig": copy.deepcopy(payload["generationConfig"])}
            if isinstance(payload.get("generationConfig"), dict)
            else {}
        )
        return payload, user_content, stripped_bytes, evidence_payload

    async def execute(self, context: SealedDispatchBundle) -> StandardizedProviderResult:
        context.verify_integrity()
        payload, user_content, stripped_bytes, evidence_payload = self._prepare_payload(context)
        payload_box = [payload]
        del payload

        model = str(context.snapshot.get("upstream_model") or context.snapshot["model"])
        url = self.connection.api_url(f"models/{model}:generateContent")
        headers = {
            **self.connection.headers(),
            "Content-Type": "application/json",
            "Accept": "application/json",
            "Accept-Encoding": "identity",
        }
        timeout = httpx.Timeout(
            connect=self.settings.upstream_connect_timeout_seconds,
            read=None,
            write=self.settings.upstream_write_timeout_seconds,
            pool=self.settings.upstream_pool_timeout_seconds,
        )
        async with httpx.AsyncClient(timeout=timeout, verify=True, transport=provider_transport(self.settings, "gemini", self._transport, url, connection=self.connection)) as client:
            status, response_headers, raw = await post_json_and_read_raw(
                client,
                url,
                headers=headers,
                payload_box=payload_box,
                log_context={"request_id": context.request_id, "session_id": context.session_id, "provider": "gemini", "connection_id": context.snapshot.get("connection_id"), "model": context.snapshot.get("model")},
            )
        if not 200 <= status < 300:
            raise ProviderHTTPError(
                status,
                raw,
                content_type=response_headers.get("content-type"),
                content_encoding=response_headers.get("content-encoding"),
                request_id=self._request_id(response_headers),
                response_headers=response_headers,
                phase="gemini_generate_content",
            )
        try:
            decoded = decode_entity(raw, response_headers.get("content-encoding"))
            data = json.loads(decoded.decode("utf-8"))
        except Exception as exc:
            raise ProviderHTTPError(
                status,
                raw,
                "Gemini success response was not valid JSON",
                content_type=response_headers.get("content-type"),
                content_encoding=response_headers.get("content-encoding"),
                request_id=self._request_id(response_headers),
                response_headers=response_headers,
                phase="gemini_generate_content_parse",
            ) from exc

        candidates = data.get("candidates") if isinstance(data, dict) else None
        first = candidates[0] if isinstance(candidates, list) and candidates else None
        model_content = first.get("content") if isinstance(first, dict) else None
        if not isinstance(model_content, dict):
            raise ProviderHTTPError(
                status,
                raw,
                "Gemini response has no candidate content",
                content_type=response_headers.get("content-type"),
                request_id=self._request_id(response_headers),
                response_headers=response_headers,
                phase="gemini_generate_content_parse",
            )
        text_parts: list[str] = []
        for part in model_content.get("parts") or []:
            if isinstance(part, dict) and not part.get("thought") and isinstance(part.get("text"), str):
                text_parts.append(part["text"])
        text = "\n".join(text_parts)
        usage_meta = data.get("usageMetadata") or data.get("usage_metadata")
        usage_meta = usage_meta if isinstance(usage_meta, dict) else {}
        usage = {
            "prompt_tokens": usage_meta.get("promptTokenCount"),
            "completion_tokens": usage_meta.get("candidatesTokenCount"),
            "total_tokens": usage_meta.get("totalTokenCount"),
            "raw": usage_meta,
        }
        response_id = str(data.get("responseId") or data.get("id") or "") or None
        transport_history: dict[str, Any] = {
            "kind": "gemini_native",
            "user_content": user_content,
            "model_content": model_content,
        }
        physical = context.provider_physical_plan
        if isinstance(physical, dict) and physical.get("layout_version") in SUPPORTED_GEMINI_PHYSICAL_LAYOUT_VERSIONS:
            transport_history.update(
                {
                    "physical_layout_version": physical.get("layout_version"),
                    "physical_projector_version": physical.get("projector_version"),
                    "physical_plan_hash": physical.get("physical_plan_hash"),
                    "material_occurrences": copy.deepcopy(physical.get("current_material_occurrences") or []),
                }
            )

        return StandardizedProviderResult(
            raw_bytes=raw,
            raw_json=data,
            text=text,
            response_id=response_id,
            usage=usage,
            cached_tokens=usage_meta.get("cachedContentTokenCount", usage_meta.get("cached_content_token_count")),
            response_output=model_content,
            history_entry={"transport_history": transport_history},
            http_status=status,
            provider_request_id=self._request_id(response_headers),
            observed=native_response_facts(data,evidence_payload,context,self.connection,observed_response_facts(
                response_headers,
                body_model=(str(data.get("modelVersion")).removeprefix("models/") if data.get("modelVersion") else None),
                protocol="gemini_native",
                channel_id=str(context.snapshot.get("channel_id") or self.connection.spec.channel_id),
            evidence_headers=(((context.snapshot.get("protocol_profile") or {}).get("metadata") or {}).get("response_evidence_headers")),
            )) | {
                "cache_tokens_details": usage_meta.get("cacheTokensDetails", usage_meta.get("cache_tokens_details")),
                "payload_stripped_bytes": stripped_bytes,
            },
        )

    @classmethod
    def _enforce_cached_inference_wire(
        cls,
        payload: dict[str, Any],
        context: SealedDispatchBundle,
    ) -> None:
        physical = context.provider_physical_plan
        if not isinstance(physical, dict):
            return
        if physical.get("layout_version") not in {
            GEMINI_PHYSICAL_LAYOUT_VERSION_V7,
            GEMINI_PHYSICAL_LAYOUT_VERSION,
            GEMINI_PHYSICAL_LAYOUT_VERSION_V9, GEMINI_PHYSICAL_LAYOUT_VERSION_V10,
        }:
            return
        if not payload.get("cachedContent"):
            return

        for key in cls._CACHED_INFERENCE_FORBIDDEN:
            payload.pop(key, None)

        leaked = sorted(key for key in cls._CACHED_INFERENCE_FORBIDDEN if key in payload)
        if leaked:
            raise ProviderRequestError(
                "GEMINI_CACHED_INFERENCE_WIRE_INVALID",
                f"Cached Gemini inference wire still contains forbidden fields: {', '.join(leaked)}",
            )


    @staticmethod
    def _build_context_payload(context: SealedDispatchBundle) -> tuple[dict[str, Any], dict[str, Any]]:
        binding = context.cache_execution_binding
        if not isinstance(binding, dict):
            raw = context.snapshot.get("_relay_cache_execution")
            binding = raw if isinstance(raw, dict) else {}

        physical = context.provider_physical_plan
        if isinstance(physical, dict) and physical.get("layout_version") in SUPPORTED_GEMINI_PHYSICAL_LAYOUT_VERSIONS:
            current_user = copy.deepcopy(physical.get("history_entry_user_content") or {})
            if not isinstance(current_user, dict) or current_user.get("role") != "user":
                raise ProviderRequestError(
                    "GEMINI_PHYSICAL_PLAN_INVALID",
                    "Gemini physical plan has no canonical current user Content",
                )
            if binding.get("mechanism") == "implicit_prefix":
                prefix = binding.get("prefix") if isinstance(binding.get("prefix"), dict) else {}
                if physical.get("layout_version") not in {GEMINI_PHYSICAL_LAYOUT_VERSION_V9, GEMINI_PHYSICAL_LAYOUT_VERSION_V10}:
                    raise ProviderRequestError(
                        "GEMINI_IMPLICIT_PREFIX_LAYOUT_UNSUPPORTED",
                        "Gemini implicit-prefix binding requires physical layout/9",
                    )
                expected_plan_hash = str(prefix.get("physical_plan_hash") or "")
                actual_plan_hash = str(physical.get("physical_plan_hash") or "")
                expected_prefix_fingerprint = str(prefix.get("prefix_fingerprint") or "")
                actual_prefix_fingerprint = str(physical.get("implicit_prefix_fingerprint") or "")
                expected_payload_hash = str(prefix.get("implicit_prefix_payload_hash") or "")
                actual_payload_hash = str(physical.get("implicit_prefix_payload_hash") or "")
                physical_dependencies = physical.get("dependencies") if isinstance(physical.get("dependencies"), dict) else {}
                try:
                    expected_prefix_version = int(prefix.get("prefix_version"))
                    actual_prefix_version = int(physical_dependencies.get("safe_history_prefix_version") or 0)
                except Exception as exc:
                    raise ProviderRequestError(
                        "CACHE_CONTEXT_MISMATCH",
                        "Gemini implicit-prefix binding has no valid prefix version",
                    ) from exc
                if (
                    not expected_plan_hash
                    or expected_plan_hash != actual_plan_hash
                    or not expected_prefix_fingerprint
                    or expected_prefix_fingerprint != actual_prefix_fingerprint
                    or expected_prefix_version != actual_prefix_version
                    or str(prefix.get("layout_version") or "") != str(physical.get("layout_version") or "")
                    or str(prefix.get("projector_version") or "") != str(physical.get("projector_version") or "")
                    or (expected_payload_hash and expected_payload_hash != actual_payload_hash)
                ):
                    raise ProviderRequestError(
                        "CACHE_CONTEXT_MISMATCH",
                        "Gemini implicit-prefix binding does not match the frozen physical plan",
                    )
                payload = copy.deepcopy(physical.get("implicit_prefix_payload") or {})
                if not isinstance(payload.get("contents"), list) or "cachedContent" in payload:
                    raise ProviderRequestError(
                        "GEMINI_PHYSICAL_PLAN_INVALID",
                        "Gemini implicit-prefix projection must contain complete contents without a CachedContent handle",
                    )
                return payload, current_user

            if binding.get("mechanism") == "stateful_resource":
                handle = validate_cached_content_handle(binding.get("provider_handle"))
                metadata = binding.get("metadata") if isinstance(binding.get("metadata"), dict) else {}
                binding_prefix = binding.get("prefix") if isinstance(binding.get("prefix"), dict) else {}
                expected_plan_hash = str(metadata.get("physical_plan_hash") or "")
                actual_plan_hash = str(physical.get("physical_plan_hash") or "")
                if expected_plan_hash and expected_plan_hash != actual_plan_hash:
                    raise ProviderRequestError(
                        "CACHE_CONTEXT_MISMATCH",
                        "Gemini CacheExecutionBinding does not match the frozen physical plan",
                    )
                if physical.get("layout_version") in {GEMINI_PHYSICAL_LAYOUT_VERSION_V9, GEMINI_PHYSICAL_LAYOUT_VERSION_V10}:
                    cached_history_version = metadata.get("cached_history_version")
                    if cached_history_version is None:
                        cached_history_version = binding_prefix.get("prefix_version")
                    try:
                        cached_history_version = int(cached_history_version)
                    except Exception as exc:
                        raise ProviderRequestError(
                            "CACHE_CONTEXT_MISMATCH",
                            "Gemini layout/9 binding has no valid cached history prefix version",
                        ) from exc
                    if binding_prefix.get("prefix_version") is not None and int(binding_prefix["prefix_version"]) != cached_history_version:
                        raise ProviderRequestError(
                            "CACHE_CONTEXT_MISMATCH",
                            "Gemini layout/9 binding prefix version differs from its history boundary",
                        )
                    compatible_fingerprints = physical.get("compatible_prefix_fingerprints")
                    expected_content_fingerprint = (
                        str(compatible_fingerprints.get(str(cached_history_version)) or "")
                        if isinstance(compatible_fingerprints, dict)
                        else ""
                    )
                    actual_content_fingerprint = str(binding_prefix.get("content_fingerprint") or "")
                    if not expected_content_fingerprint or expected_content_fingerprint != actual_content_fingerprint:
                        raise ProviderRequestError(
                            "CACHE_CONTEXT_MISMATCH",
                            "Gemini layout/9 CachedContent fingerprint does not match the selected compatible prefix",
                        )
                    suffix_map = physical.get("uncached_suffix_by_prefix_version")
                    payload_source = suffix_map.get(str(cached_history_version)) if isinstance(suffix_map, dict) else None
                    suffix_hashes = physical.get("uncached_suffix_wire_hashes")
                    actual_suffix_hash = (
                        str(suffix_hashes.get(str(cached_history_version)) or "")
                        if isinstance(suffix_hashes, dict)
                        else ""
                    )
                else:
                    payload_source = physical.get("uncached_suffix")
                    actual_suffix_hash = str(physical.get("uncached_suffix_wire_hash") or "")
                expected_suffix_hash = str(metadata.get("uncached_suffix_wire_hash") or "")
                if expected_suffix_hash and expected_suffix_hash != actual_suffix_hash:
                    raise ProviderRequestError(
                        "CACHE_CONTEXT_MISMATCH",
                        "Gemini cached execution suffix differs from the selected frozen history boundary",
                    )
                payload = copy.deepcopy(payload_source or {})
                if not isinstance(payload.get("contents"), list):
                    raise ProviderRequestError(
                        "GEMINI_PHYSICAL_PLAN_INVALID",
                        "Gemini physical plan has no uncached suffix contents for the selected prefix version",
                    )
                payload["cachedContent"] = handle
                return payload, current_user

            # Final cache resolution may be None because caching was off, the
            # exact prefix was below Provider minimum, or auto degraded before
            # model dispatch. In every case send the complete uncached context.
            payload = copy.deepcopy(physical.get("full_uncached_payload") or {})
            if not isinstance(payload.get("contents"), list):
                raise ProviderRequestError(
                    "GEMINI_PHYSICAL_PLAN_INVALID",
                    "Gemini physical plan has no complete uncached contents",
                )
            return payload, current_user

        # Legacy Sessions retain the 3.1 committed-history projection.
        current_user = project_current_user_content(
            context.snapshot,
            material_ids=context.material_ids,
            material_bindings=context.material_bindings,
            sealed_ordered_parts=getattr(context, "sealed_ordered_parts", None),
        )
        if binding.get("mechanism") == "stateful_resource":
            handle = validate_cached_content_handle(binding.get("provider_handle"))
            metadata = binding.get("metadata") if isinstance(binding.get("metadata"), dict) else {}
            cached_history_version = metadata.get("cached_history_version")
            if isinstance(cached_history_version, bool) or not isinstance(cached_history_version, int):
                raise ProviderRequestError(
                    "CACHE_BINDING_INVALID",
                    "Gemini stateful cache binding has no committed-history prefix boundary",
                )
            if cached_history_version < 0 or cached_history_version > len(context.history):
                raise ProviderRequestError(
                    "CACHE_BINDING_INVALID",
                    "Gemini cached history boundary is outside the frozen history",
                )
            contents = project_history_contents(context.history, start_entry=cached_history_version)
            contents.append(current_user)
            return {"contents": contents, "cachedContent": handle}, current_user

        contents = project_history_contents(context.history)
        contents.append(current_user)
        payload: dict[str, Any] = {"contents": contents}
        instruction = project_system_instruction(context.snapshot)
        if instruction is not None:
            payload["systemInstruction"] = instruction
        return payload, current_user

    @classmethod
    def _apply_model_options(cls, payload: dict[str, Any], snapshot: dict[str, Any]) -> None:
        """Project canonical Relay options to Gemini Native generationConfig.

        v2.2 never merges caller dictionaries into the native request. For an
        already-persisted v2.1 Request, known sampling keys are translated to
        generationConfig so a pre-upgrade temperature Request can resume safely;
        other legacy keys retain their former compatibility behavior.
        """
        if str(snapshot.get("schema_version") or "") in CANONICAL_REQUEST_VERSIONS:
            options = snapshot.get("effective_options") or {}
            if not isinstance(options, dict):
                return
            generation = payload.get("generationConfig")
            if not isinstance(generation, dict):
                generation = {}
                payload["generationConfig"] = generation
            if "temperature" in options:
                generation["temperature"] = options["temperature"]
            if "top_p" in options:
                generation["topP"] = options["top_p"]
            if "max_output_tokens" in options:
                generation["maxOutputTokens"] = options["max_output_tokens"]
            from app.protocol_adapters.thinking_projection import project_thinking
            if project_thinking(payload, snapshot, "gemini_native"):
                if not generation: payload.pop("generationConfig", None)
                return
            think_level = str(snapshot.get("think_level") or "auto").lower()
            thinking = (snapshot.get("capability_contract") or {}).get("thinking") or {}
            if thinking.get("wire_strategy") == "gemini_thinking_budget":
                budgets = thinking.get("budget_map") or {}
                budget = budgets.get(think_level)
                if type(budget) is not int or budget < -1:
                    raise ProviderRequestError("THINKING_BUDGET_UNEXPRESSIBLE", "Frozen thinking intent has no legal budget projection")
                generation["thinkingConfig"] = {"thinkingBudget": budget}
            elif think_level in {"low", "medium", "high"}:
                generation["thinkingConfig"] = {"thinkingLevel": think_level.upper()}
            if not generation:
                payload.pop("generationConfig", None)
            return

        provider_payload = snapshot.get("provider_payload") or {}
        if not isinstance(provider_payload, dict):
            return
        generation = payload.get("generationConfig")
        if not isinstance(generation, dict):
            generation = {}
        legacy_generation = provider_payload.get("generationConfig")
        if isinstance(legacy_generation, dict):
            generation.update(legacy_generation)
        if "temperature" in provider_payload:
            generation["temperature"] = provider_payload["temperature"]
        if "top_p" in provider_payload:
            generation["topP"] = provider_payload["top_p"]
        if "max_output_tokens" in provider_payload:
            generation["maxOutputTokens"] = provider_payload["max_output_tokens"]
        if "max_tokens" in provider_payload and "maxOutputTokens" not in generation:
            generation["maxOutputTokens"] = provider_payload["max_tokens"]
        if generation:
            payload["generationConfig"] = generation

        translated = {
            "generationConfig", "temperature", "top_p", "max_output_tokens",
            "max_tokens", "material_mode",
        }
        for key, val in provider_payload.items():
            if key in translated or key in cls._PROTECTED:
                continue
            payload[key] = val

    @staticmethod
    def _request_id(headers: Any) -> str | None:
        for key in ("x-aihubmix-request-id", "x-aihubmix-tid", "x-request-id", "request-id",
                    "x-goog-request-id", "x-cloud-trace-context"):
            value = headers.get(key)
            if value:
                return str(value)
        return None
