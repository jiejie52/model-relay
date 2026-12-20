from __future__ import annotations

import base64
import json
from typing import Any

import httpx

from app.protocol_adapters.base import ProviderHTTPError, ProviderRequestError
from app.protocol_adapters.wire_projection.http_wire import (
    decode_entity,
    observed_response_facts,
    post_json_and_read_claude_sse,
    post_json_and_read_raw,
)
from app.protocol_adapters.v2_base import SealedDispatchBundle, StandardizedProviderResult
from app.observability.http_wire_logger import normalization_active
from app.runtime.transport_guard import provider_transport
from app.core.context_codec import source_markers
from app.config import Settings
from app.materials.resolver import MaterialResolver
from app.canonical_schema import StructuredOutputError, resolve_structured_output


DEFAULT_CLAUDE_MAX_OUTPUT_TOKENS = 49152


def default_claude_max_output_tokens(supported_options: dict[str, Any] | None = None) -> int:
    """Return the default max_tokens for Claude Messages, clamped to contract limits."""
    max_rule = supported_options.get("max_output_tokens") if isinstance(supported_options, dict) else None
    contract_max = max_rule.get("max") if isinstance(max_rule, dict) else None
    if isinstance(contract_max, int) and not isinstance(contract_max, bool) and contract_max >= 1:
        return min(DEFAULT_CLAUDE_MAX_OUTPUT_TOKENS, contract_max)
    return DEFAULT_CLAUDE_MAX_OUTPUT_TOKENS


def _resolve_max_tokens(options: Any, capability_contract: Any) -> int:
    if not isinstance(options, dict):
        raise ProviderRequestError(
            "OPTION_CONTRACT_INVALID",
            "Claude Messages requires effective_options to be an object",
        )
    raw_max_tokens = options.get("max_output_tokens")
    if raw_max_tokens is None:
        supported_options = capability_contract.get("supported_options") if isinstance(capability_contract, dict) else None
        return default_claude_max_output_tokens(supported_options)
    if isinstance(raw_max_tokens, bool):
        raise ProviderRequestError(
            "OPTION_CONTRACT_INVALID",
            "Claude Messages requires max_output_tokens to be a positive integer",
        )
    try:
        max_tokens = int(raw_max_tokens)
    except (TypeError, ValueError) as exc:
        raise ProviderRequestError(
            "OPTION_CONTRACT_INVALID",
            "Claude Messages requires max_output_tokens to be a positive integer",
        ) from exc
    if max_tokens < 1:
        raise ProviderRequestError(
            "OPTION_CONTRACT_INVALID",
            "Claude Messages requires max_output_tokens to be a positive integer",
        )
    return max_tokens


class ClaudeMessagesV2Adapter:
    """Reusable Anthropic Messages protocol adapter over a configured channel."""

    adapter_version = "claude-messages-v2/1"

    def __init__(
        self,
        settings: Settings,
        materials: MaterialResolver,
        *,
        base_url: str,
        api_key: str,
        connection_id: str,
        channel_id: str,
    ) -> None:
        self.settings = settings
        self.materials = materials
        self.base_url = base_url.rstrip("/")
        self.api_key = api_key
        self.connection_id = connection_id
        self.channel_id = channel_id

    async def _build_payload(self, context: SealedDispatchBundle) -> tuple[dict[str, Any], dict[str, Any]]:
        messages: list[dict[str, Any]] = []
        if (context.session.get("context_policy") == "conversation"
                and context.snapshot.get("history_mode", context.session.get("history_mode", "cumulative")) != "ephemeral_turn"):
            for turn in context.history:
                transport = turn.get("transport_history") if isinstance(turn, dict) else None
                if not isinstance(transport, dict) or transport.get("kind") != "claude_messages":
                    continue
                user_message = transport.get("user_message")
                assistant_message = transport.get("assistant_message")
                if isinstance(user_message, dict):
                    messages.append(user_message)
                if isinstance(assistant_message, dict):
                    messages.append(assistant_message)

        content = await self._user_content(context)
        user_message = {"role": "user", "content": content}
        messages.append(user_message)

        max_tokens = _resolve_max_tokens(
            context.snapshot.get("effective_options") or {},
            context.snapshot.get("capability_contract"),
        )
        payload: dict[str, Any] = {
            "model": str(context.snapshot.get("upstream_model") or context.snapshot["model"]),
            "max_tokens": max_tokens,
            "messages": messages,
        }
        instructions = context.snapshot.get("instructions")
        if instructions:
            payload["system"] = str(instructions)
        if bool(getattr(self.settings, "claude_messages_internal_streaming", True)):
            payload["stream"] = True
        self._apply_thinking_and_output(payload, context.snapshot)
        self._apply_cache_binding(payload, context.cache_execution_binding or {})
        return payload, user_message

    async def execute(self, context: SealedDispatchBundle) -> StandardizedProviderResult:
        context.verify_integrity()
        internal_stream = bool(getattr(self.settings, "claude_messages_internal_streaming", True))
        payload, user_message = await self._build_payload(context)
        payload_box = [payload]
        del payload

        url = f"{self.base_url}/v1/messages"
        headers = {
            "x-api-key": self.api_key,
            "anthropic-version": "2023-06-01",
            "Content-Type": "application/json",
            "Accept": "text/event-stream, application/json" if internal_stream else "application/json",
            "Accept-Encoding": "identity",
        }
        read_timeout = (
            getattr(self.settings, "upstream_stream_idle_timeout_seconds", 180.0)
            if internal_stream
            else getattr(self.settings, "upstream_read_timeout_seconds", 900.0)
        )
        timeout = httpx.Timeout(
            connect=self.settings.upstream_connect_timeout_seconds,
            read=read_timeout,
            write=self.settings.upstream_write_timeout_seconds,
            pool=self.settings.upstream_pool_timeout_seconds,
        )
        sender = post_json_and_read_claude_sse if internal_stream else post_json_and_read_raw
        async with httpx.AsyncClient(timeout=timeout, verify=True, transport=provider_transport(self.settings, "claude", url=url)) as client:
            status, response_headers, raw = await sender(
                client,
                url,
                headers=headers,
                payload_box=payload_box,
                log_context={
                    "request_id": context.request_id,
                    "session_id": context.session_id,
                    "provider": context.snapshot.get("provider"),
                    "connection_id": self.connection_id,
                    "model": context.snapshot.get("model"),
                },
            )

        if not 200 <= status < 300:
            raise ProviderHTTPError(
                status,
                raw,
                content_type=response_headers.get("content-type"),
                content_encoding=response_headers.get("content-encoding"),
                request_id=self._request_id(response_headers),
            )
        try:
            decoded = decode_entity(raw, response_headers.get("content-encoding"))
            data = json.loads(decoded.decode("utf-8"))
        except Exception as exc:
            raise ProviderHTTPError(
                status,
                raw,
                "Claude Messages success response was not valid JSON",
                content_type=response_headers.get("content-type"),
                content_encoding=response_headers.get("content-encoding"),
                request_id=self._request_id(response_headers),
            ) from exc

        response_content = data.get("content") if isinstance(data.get("content"), list) else []
        if not response_content:
            raise ProviderHTTPError(
                status,
                raw,
                "Claude Messages response has no content blocks",
                content_type=response_headers.get("content-type"),
                content_encoding=response_headers.get("content-encoding"),
                request_id=self._request_id(response_headers),
            )
        assistant_message = {"role": "assistant", "content": response_content}
        text = "\n".join(
            str(block.get("text"))
            for block in response_content
            if isinstance(block, dict) and block.get("type") == "text" and isinstance(block.get("text"), str)
        )
        usage = data.get("usage") if isinstance(data.get("usage"), dict) else {}
        cached = usage.get("cache_read_input_tokens")
        cached_tokens = int(cached) if isinstance(cached, int) else None
        return StandardizedProviderResult(
            raw_bytes=raw,
            raw_json=data,
            text=text,
            response_id=str(data.get("id") or "") or None,
            usage=usage,
            cached_tokens=cached_tokens,
            response_output=response_content,
            history_entry={
                "transport_history": {
                    "kind": "claude_messages",
                    "user_message": user_message,
                    # Preserve full provider transport blocks (including any
                    # thinking/signature blocks) for conversation continuation.
                    "assistant_message": assistant_message,
                }
            },
            http_status=status,
            provider_request_id=self._request_id(response_headers),
            observed=observed_response_facts(
                response_headers,
                body_model=(str(data.get("model")) if data.get("model") else None),
                protocol="claude_messages",
                channel_id=self.channel_id,
            evidence_headers=(((context.snapshot.get("protocol_profile") or {}).get("metadata") or {}).get("response_evidence_headers")),
            ),
        )

    @staticmethod
    def _apply_cache_binding(payload: dict[str, Any], binding: dict[str, Any]) -> None:
        if binding.get("mechanism") != "breakpoint":
            return
        anchors = [item for item in binding.get("breakpoint_anchors", []) if item.get("native") is True]
        if not anchors:
            return
        projected = 0
        for anchor in anchors:
            if anchor.get("domain") == "instructions" and isinstance(payload.get("system"), str):
                payload["system"] = [{
                    "type": "text", "text": payload["system"], "cache_control": {"type": "ephemeral"},
                }]
                projected += 1
            elif anchor.get("domain") == "history" and len(payload["messages"]) > 1:
                index = len(payload["messages"]) - 2
                previous = payload["messages"][index]
                parts = previous.get("content")
                if isinstance(parts, str):
                    parts = [{"type": "text", "text": parts}]
                if isinstance(parts, list) and parts and isinstance(parts[-1], dict):
                    if parts[-1].get("type") not in {"text", "image", "document", "tool_use", "tool_result"}:
                        continue
                    payload["messages"][index] = {**previous, "content": [
                        *parts[:-1], {**parts[-1], "cache_control": {"type": "ephemeral"}},
                    ]}
                    projected += 1
        if projected == 0:
            raise ProviderRequestError("CACHE_BREAKPOINT_INVALID", "No certified Claude breakpoint matches the frozen context")
        if ((binding.get("metadata") or {}).get("tracks") or {}).get("implicit_effective"):
            payload["cache_control"] = {"type": "ephemeral"}

    @staticmethod
    def _allowed_modalities(snapshot: dict[str, Any]) -> frozenset[str] | None:
        contract = snapshot.get("capability_contract")
        if not isinstance(contract, dict):
            return None
        modalities = contract.get("input_modalities")
        if not isinstance(modalities, (list, tuple, set)):
            return None
        return frozenset(str(item).strip().lower() for item in modalities if str(item).strip())

    @staticmethod
    def _binary_material_spec(mime: str) -> tuple[str, str, str] | None:
        if mime.startswith("image/"):
            return "image", "image", mime
        if mime == "application/pdf":
            return "document", "document", "application/pdf"
        if mime.startswith("video/"):
            return "video", "video", mime
        return None

    async def _user_content(self, context: SealedDispatchBundle) -> list[dict[str, Any]]:
        parts: list[dict[str, Any]] = []
        allowed_modalities = self._allowed_modalities(context.snapshot)
        sealed_parts = getattr(context, "sealed_ordered_parts", None)
        if sealed_parts is not None:
            from app.materials.resolver import resolve_sealed_text_slot

            by_id = {str(b.get("material_id")): b for b in context.material_bindings}
            for slot in sealed_parts:
                if slot.get("kind") == "text":
                    if allowed_modalities is not None and "text" not in allowed_modalities:
                        raise ProviderRequestError("MATERIAL_MODALITY_UNSUPPORTED", "Current model does not accept text input")
                    parts.append({"type": "text", "text": resolve_sealed_text_slot(slot)})
                elif slot.get("kind") == "material_ref":
                    material_id = str(slot.get("material_id") or "")
                    binding = by_id.get(material_id, {})
                    resolved = await self.materials.resolve_frozen(
                        binding,
                        tenant_id=context.tenant_id,
                        conversation_hash=context.conversation_hash,
                        with_bytes=not bool(binding.get("projection_object_id")),
                    )
                    data = resolved.data or b""
                    mime = str(resolved.material.get("content_type") or "application/octet-stream").split(";", 1)[0].strip().lower()
                    filename = str(resolved.material.get("filename") or material_id)
                    projected = await self.materials.read_bound_text(
                        binding,
                        tenant_id=context.tenant_id,
                        conversation_hash=context.conversation_hash,
                    ) if binding.get("projection_object_id") else None
                    if projected is not None:
                        data, mime = projected, "text/plain"
                    if mime.startswith("text/") or mime in {"application/json", "application/xml", "application/yaml", "application/x-yaml"}:
                        begin, end = source_markers(material_id, filename, upgraded=normalization_active())
                        parts.append({"type": "text", "text": f"{begin}\n{data.decode('utf-8', errors='strict')}\n{end}"})
                        continue
                    binary_spec = self._binary_material_spec(mime)
                    if binary_spec is None:
                        raise ProviderRequestError("MATERIAL_REPRESENTATION_UNSUPPORTED", f"Unsupported material type {mime}")
                    modality, block_type, media_type = binary_spec
                    if allowed_modalities is not None and modality not in allowed_modalities:
                        raise ProviderRequestError("MATERIAL_MODALITY_UNSUPPORTED", f"Model does not allow {modality}")
                    parts.append(
                        {
                            "type": block_type,
                            "source": {
                                "type": "base64",
                                "media_type": media_type,
                                "data": base64.b64encode(data).decode("ascii"),
                            },
                        }
                    )
            value = context.snapshot.get("input")
            query = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False, separators=(",", ":"))
            parts.append({"type": "text", "text": query})
            return parts

        for material_id in context.material_ids:
            binding = next((b for b in context.material_bindings if str(b.get("material_id")) == material_id), {})
            if context.snapshot.get("schema_version") == "relay-request/2.4":
                resolved = await self.materials.resolve_frozen(binding, tenant_id=context.tenant_id,
                    conversation_hash=context.conversation_hash, with_bytes=not bool(binding.get("projection_object_id")))
            else:
                resolved = await self.materials.resolve(
                    material_id,
                    tenant_id=context.tenant_id,
                    conversation_hash=context.conversation_hash,
                    with_bytes=True,
                )
            data = resolved.data or b""
            mime = str(resolved.material.get("content_type") or "application/octet-stream").split(";", 1)[0].strip().lower()
            filename = str(resolved.material.get("filename") or material_id)
            projected = await self.materials.read_bound_text(binding, tenant_id=context.tenant_id,
                                                             conversation_hash=context.conversation_hash) if binding.get("projection_object_id") else None
            if projected is not None:
                data, mime = projected, "text/plain"
            if mime.startswith("text/") or mime in {"application/json", "application/xml", "application/yaml", "application/x-yaml"}:
                if allowed_modalities is not None and "text" not in allowed_modalities:
                    from app.execution_plane.acceptance_support import build_material_modality_error_detail

                    model_name = str(context.snapshot.get("model") or "当前模型")
                    detail = build_material_modality_error_detail(
                        model=model_name,
                        content_type=mime,
                        modality="text",
                        allowed_modalities=allowed_modalities,
                        filename=filename,
                        material_id=material_id,
                    )
                    raise ProviderRequestError("MATERIAL_MODALITY_UNSUPPORTED", str(detail["message"]))
                text = data.decode("utf-8", errors="strict")
                begin, end = source_markers(material_id, filename, upgraded=normalization_active())
                parts.append({"type": "text", "text": f"{begin}\n{text}\n{end}"})
                continue
            binary_spec = self._binary_material_spec(mime)
            if binary_spec is None:
                from app.execution_plane.acceptance_support import (
                    _material_modality,
                    build_material_modality_error_detail,
                )

                model_name = str(context.snapshot.get("model") or "当前模型")
                if allowed_modalities is not None:
                    detail = build_material_modality_error_detail(
                        model=model_name,
                        content_type=mime,
                        modality=_material_modality(mime),
                        allowed_modalities=allowed_modalities,
                        filename=filename,
                        material_id=material_id,
                    )
                    msg = str(detail["message"])
                else:
                    msg = f"模型「{model_name}」暂不支持直接传入此文件格式（文件：{filename}，类型：{mime}）。"
                raise ProviderRequestError("MATERIAL_REPRESENTATION_UNSUPPORTED", msg)
            modality, block_type, media_type = binary_spec
            if allowed_modalities is not None and modality not in allowed_modalities:
                from app.execution_plane.acceptance_support import build_material_modality_error_detail

                model_name = str(context.snapshot.get("model") or "当前模型")
                detail = build_material_modality_error_detail(
                    model=model_name,
                    content_type=mime,
                    modality=modality,
                    allowed_modalities=allowed_modalities,
                    filename=filename,
                    material_id=material_id,
                )
                raise ProviderRequestError("MATERIAL_MODALITY_UNSUPPORTED", str(detail["message"]))
            parts.append(
                {
                    "type": block_type,
                    "source": {
                        "type": "base64",
                        "media_type": media_type,
                        "data": base64.b64encode(data).decode("ascii"),
                    },
                }
            )
        value = context.snapshot.get("input")
        query = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False, separators=(",", ":"))
        parts.append({"type": "text", "text": query})
        return parts

    @staticmethod
    def _apply_thinking_and_output(payload: dict[str, Any], snapshot: dict[str, Any]) -> None:
        contract = snapshot.get("capability_contract")
        thinking = contract.get("thinking") if isinstance(contract, dict) and isinstance(contract.get("thinking"), dict) else {}
        strategy = str(thinking.get("wire_strategy") or "").lower()
        level = str(snapshot.get("think_level") or "auto").lower()
        from app.protocol_adapters.thinking_projection import project_thinking
        projected = project_thinking(payload, snapshot, "claude_messages")
        output_config: dict[str, Any] = dict(payload.get("output_config") or {})
        if not projected and strategy == "claude_adaptive_effort":
            if level == "off":
                payload["thinking"] = {"type": "disabled"}
            else:
                payload["thinking"] = {"type": "adaptive"}
                if level not in {"", "auto"}:
                    output_config["effort"] = level

        try:
            spec = resolve_structured_output(
                snapshot,
                fallback_name="structured_output" if normalization_active() else str((snapshot.get("metadata") or {}).get("stage") or "structured_output"),
            )
        except StructuredOutputError as exc:
            raise ProviderRequestError(exc.code, exc.message) from exc
        if spec is not None:
            if spec.mode == "json_object":
                # Canonical json_object has no schema to constrain natively; use
                # a minimal JSON value schema and keep Relay post-validation.
                schema: dict[str, Any] = {"type": "object"}
            else:
                schema = dict(spec.schema or {})
            output_config["format"] = {"type": "json_schema", "schema": schema}
        if output_config:
            payload["output_config"] = output_config

    @staticmethod
    def _request_id(headers: dict[str, Any]) -> str | None:
        for key in ("request-id", "x-request-id", "anthropic-request-id", "x-trace-id"):
            value = headers.get(key)
            if value:
                return str(value)
        return None
