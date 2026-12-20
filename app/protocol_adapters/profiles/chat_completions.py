from __future__ import annotations

import base64
import json
from typing import Any

import httpx

from app.protocol_adapters.base import ProviderHTTPError, ProviderRequestError
from app.protocol_adapters.wire_projection.http_wire import decode_entity, observed_response_facts, post_json_and_read_raw
from app.protocol_adapters.v2_base import SealedDispatchBundle, StandardizedProviderResult
from app.observability.http_wire_logger import normalization_active
from app.runtime.transport_guard import provider_transport
from app.core.context_codec import source_markers
from app.config import Settings
from app.materials.resolver import MaterialResolver
from app.canonical_schema import StructuredOutputError, resolve_structured_output


class ChatCompletionsV2Adapter:
    """Reusable OpenAI-compatible Chat Completions protocol adapter.

    Model-specific execution semantics are taken from the frozen capability
    contract. The adapter owns only the native wire projection; it never accepts
    arbitrary caller provider JSON.
    """

    adapter_version = "chat-completions-v2/1"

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
        instructions = context.snapshot.get("instructions")
        if instructions:
            messages.append({"role": "system", "content": str(instructions)})

        request_policy = (
            context.snapshot.get("request_context_policy")
            or context.snapshot.get("context_policy")
            or context.session.get("context_policy")
        )
        if (request_policy == "conversation"
                and context.session.get("context_policy") == "conversation"
                and context.snapshot.get("model_history_visible") is not False
                and context.snapshot.get("history_mode", context.session.get("history_mode", "cumulative")) != "ephemeral_turn"):
            for turn in context.history:
                transport = turn.get("transport_history") if isinstance(turn, dict) else None
                if not isinstance(transport, dict) or transport.get("kind") != "chat_completions":
                    continue
                user_message = transport.get("user_message")
                assistant_message = transport.get("assistant_message")
                if isinstance(user_message, dict):
                    messages.append(user_message)
                if isinstance(assistant_message, dict):
                    messages.append(assistant_message)

        input_value = context.snapshot.get("input")
        query = input_value if isinstance(input_value, str) else json.dumps(
            input_value, ensure_ascii=False, separators=(",", ":")
        )
        content = await self._user_content(context, query)
        user_message = {"role": "user", "content": content}
        messages.append(user_message)

        payload: dict[str, Any] = {
            "model": str(context.snapshot.get("upstream_model") or context.snapshot["model"]),
            "messages": messages,
            "stream": False,
        }
        self._apply_options(payload, context.snapshot)
        self._apply_thinking(payload, context.snapshot)
        self._apply_structured_output(payload, context.snapshot)
        return payload, user_message

    async def execute(self, context: SealedDispatchBundle) -> StandardizedProviderResult:
        context.verify_integrity()
        payload, user_message = await self._build_payload(context)
        payload_box = [payload]
        del payload

        url = f"{self.base_url}/chat/completions"
        timeout = httpx.Timeout(
            connect=self.settings.upstream_connect_timeout_seconds,
            read=None,
            write=self.settings.upstream_write_timeout_seconds,
            pool=self.settings.upstream_pool_timeout_seconds,
        )
        headers = {
            "Authorization": f"Bearer {self.api_key}",
            "Content-Type": "application/json",
            "Accept": "application/json",
            "Accept-Encoding": "identity",
        }
        async with httpx.AsyncClient(timeout=timeout, verify=True, transport=provider_transport(self.settings, "chat_completions", url=url)) as client:
            status, response_headers, raw = await post_json_and_read_raw(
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
                "Chat Completions success response was not valid JSON",
                content_type=response_headers.get("content-type"),
                content_encoding=response_headers.get("content-encoding"),
                request_id=self._request_id(response_headers),
            ) from exc

        choices = data.get("choices") if isinstance(data.get("choices"), list) else []
        message = choices[0].get("message") if choices and isinstance(choices[0], dict) else None
        if not isinstance(message, dict):
            raise ProviderHTTPError(
                status,
                raw,
                "Chat Completions response has no assistant message",
                content_type=response_headers.get("content-type"),
                content_encoding=response_headers.get("content-encoding"),
                request_id=self._request_id(response_headers),
            )

        assistant_message = dict(message)
        assistant_message.setdefault("role", "assistant")
        text = self._message_text(assistant_message)
        usage = data.get("usage") if isinstance(data.get("usage"), dict) else {}
        cached_tokens = self._cached_tokens(usage)
        return StandardizedProviderResult(
            raw_bytes=raw,
            raw_json=data,
            text=text,
            response_id=str(data.get("id") or "") or None,
            usage=usage,
            cached_tokens=cached_tokens,
            response_output=assistant_message,
            history_entry={
                "transport_history": {
                    "kind": "chat_completions",
                    "user_message": user_message,
                    # Keep provider-derived reasoning_content and any other
                    # transport fields required for a future continuation.
                    "assistant_message": assistant_message,
                }
            },
            http_status=status,
            provider_request_id=self._request_id(response_headers),
            observed=observed_response_facts(
                response_headers,
                body_model=(str(data.get("model")) if data.get("model") else None),
                protocol="chat_completions",
                channel_id=self.channel_id,
            evidence_headers=(((context.snapshot.get("protocol_profile") or {}).get("metadata") or {}).get("response_evidence_headers")),
            ),
        )

    async def _user_content(self, context: SealedDispatchBundle, query: str) -> str | list[dict[str, Any]]:
        sealed_parts = getattr(context, "sealed_ordered_parts", None)
        if sealed_parts is not None:
            contract = context.snapshot.get("capability_contract")
            allowed_modalities = (
                {str(x).strip().lower() for x in (contract.get("input_modalities") or []) if str(x).strip()}
                if isinstance(contract, dict)
                else set()
            )
            by_id = {str(b.get("material_id")): b for b in context.material_bindings}
            out_parts: list[dict[str, Any]] = []
            has_media = False
            for slot in sealed_parts:
                if slot.get("kind") == "text":
                    from app.materials.resolver import resolve_sealed_text_slot

                    out_parts.append({"type": "text", "text": resolve_sealed_text_slot(slot)})
                elif slot.get("kind") == "material_ref":
                    material_id = str(slot.get("material_id") or "")
                    binding = by_id.get(material_id, {})
                    resolved = await self.materials.resolve_frozen(
                        binding,
                        tenant_id=context.tenant_id,
                        conversation_hash=context.conversation_hash,
                        with_bytes=not bool(binding.get("projection_object_id")),
                    )
                    raw_mime = str(resolved.material.get("content_type") or "application/octet-stream")
                    mime = raw_mime.split(";", 1)[0].strip().lower()
                    filename = str(resolved.material.get("filename") or material_id)
                    projected = (
                        await self.materials.read_bound_text(
                            binding, tenant_id=context.tenant_id, conversation_hash=context.conversation_hash
                        )
                        if binding.get("projection_object_id")
                        else None
                    )
                    if projected is not None:
                        mime = "text/plain"
                    if mime.startswith("text/") or mime in {
                        "application/json",
                        "application/xml",
                        "application/yaml",
                        "application/x-yaml",
                    }:
                        data = projected if projected is not None else resolved.data or b""
                        begin, end = source_markers(material_id, filename, upgraded=normalization_active())
                        out_parts.append({"type": "text", "text": f"{begin}\n{data.decode('utf-8', errors='strict')}\n{end}"})
                    elif mime.startswith("image/"):
                        if not allowed_modalities or "image" not in allowed_modalities:
                            raise ProviderRequestError("MATERIAL_MODALITY_UNSUPPORTED", f"Model does not allow image ({filename})")
                        data = resolved.data or b""
                        if not data:
                            raise ProviderRequestError("MATERIAL_BINDING_INVALID", f"Image payload empty for {material_id}")
                        encoded = base64.b64encode(data).decode("ascii")
                        has_media = True
                        out_parts.append({"type": "image_url", "image_url": {"url": f"data:{mime};base64,{encoded}"}})
                    else:
                        raise ProviderRequestError("MATERIAL_REPRESENTATION_UNSUPPORTED", f"Unsupported material type {mime}")
            if not has_media:
                text_body = "\n\n".join(str(p.get("text") or "") for p in out_parts if p.get("text"))
                return f"{text_body}\n\n{query}" if text_body else query
            out_parts.append({"type": "text", "text": query})
            return out_parts

        if not context.material_ids:
            return query
        contract = context.snapshot.get("capability_contract")
        allowed_modalities = (
            {str(x).strip().lower() for x in (contract.get("input_modalities") or []) if str(x).strip()}
            if isinstance(contract, dict)
            else set()
        )
        items: list[tuple[str, Any]] = []
        has_image = False
        for material_id in context.material_ids:
            binding = next((b for b in context.material_bindings if str(b.get("material_id")) == material_id), {})
            if context.snapshot.get("schema_version") == "relay-request/2.4":
                resolved = await self.materials.resolve_frozen(
                    binding,
                    tenant_id=context.tenant_id,
                    conversation_hash=context.conversation_hash,
                    with_bytes=not bool(binding.get("projection_object_id")),
                )
            else:
                resolved = await self.materials.resolve(
                    material_id,
                    tenant_id=context.tenant_id,
                    conversation_hash=context.conversation_hash,
                    with_bytes=True,
                )
            raw_mime = str(resolved.material.get("content_type") or "application/octet-stream")
            mime = raw_mime.split(";", 1)[0].strip().lower()
            filename = str(resolved.material.get("filename") or material_id)
            projected = (
                await self.materials.read_bound_text(
                    binding, tenant_id=context.tenant_id, conversation_hash=context.conversation_hash
                )
                if binding.get("projection_object_id")
                else None
            )
            if projected is not None:
                mime = "text/plain"
            if mime.startswith("text/") or mime in {
                "application/json",
                "application/xml",
                "application/yaml",
                "application/x-yaml",
            }:
                data = projected if projected is not None else resolved.data or b""
                text = data.decode("utf-8", errors="strict")
                begin, end = source_markers(material_id, filename, upgraded=normalization_active())
                items.append(("text", f"{begin}\n{text}\n{end}"))
            elif mime.startswith("image/"):
                if not allowed_modalities or "image" not in allowed_modalities:
                    from app.execution_plane.acceptance_support import build_material_modality_error_detail

                    model_name = str(context.snapshot.get("model") or "当前模型")
                    code = (
                        "MATERIAL_REPRESENTATION_UNSUPPORTED"
                        if not allowed_modalities
                        else "MATERIAL_MODALITY_UNSUPPORTED"
                    )
                    detail = build_material_modality_error_detail(
                        model=model_name,
                        content_type=mime,
                        modality="image",
                        allowed_modalities=allowed_modalities or {"text"},
                        filename=filename,
                        material_id=material_id,
                    )
                    raise ProviderRequestError(code, str(detail["message"]))
                data = resolved.data or b""
                if not data:
                    raise ProviderRequestError(
                        "MATERIAL_BINDING_INVALID",
                        f"图片材料 payload 为空：{filename} ({material_id})",
                    )
                encoded = base64.b64encode(data).decode("ascii")
                has_image = True
                items.append(("image_url", {"url": f"data:{mime};base64,{encoded}"}))
            else:
                from app.execution_plane.acceptance_support import (
                    _material_modality,
                    build_material_modality_error_detail,
                )

                model_name = str(context.snapshot.get("model") or "当前模型")
                detail = build_material_modality_error_detail(
                    model=model_name,
                    content_type=mime,
                    modality=_material_modality(mime),
                    allowed_modalities=allowed_modalities or {"text"},
                    filename=filename,
                    material_id=material_id,
                )
                raise ProviderRequestError("MATERIAL_REPRESENTATION_UNSUPPORTED", str(detail["message"]))
        if not has_image:
            material_text = "\n\n".join(value for _, value in items)
            return f"{material_text}\n\n{query}" if material_text else query
        parts: list[dict[str, Any]] = []
        for kind, value in items:
            if kind == "image_url":
                parts.append({"type": "image_url", "image_url": value})
            else:
                parts.append({"type": "text", "text": value})
        parts.append({"type": "text", "text": query})
        return parts

    @staticmethod
    def _apply_options(payload: dict[str, Any], snapshot: dict[str, Any]) -> None:
        options = snapshot.get("effective_options") or {}
        if not isinstance(options, dict):
            return
        if "temperature" in options:
            payload["temperature"] = options["temperature"]
        if "top_p" in options:
            payload["top_p"] = options["top_p"]
        if "max_output_tokens" in options:
            payload["max_tokens"] = options["max_output_tokens"]

    @staticmethod
    def _apply_thinking(payload: dict[str, Any], snapshot: dict[str, Any]) -> None:
        from app.protocol_adapters.thinking_projection import project_thinking
        if project_thinking(payload, snapshot, "chat_completions"): return
        contract = snapshot.get("capability_contract")
        thinking = contract.get("thinking") if isinstance(contract, dict) and isinstance(contract.get("thinking"), dict) else {}
        strategy = str(thinking.get("wire_strategy") or "").lower()
        level = str(snapshot.get("think_level") or "auto").lower()
        if strategy == "chat_reasoning_effort_with_thinking_on":
            payload["thinking"] = {"type": "enabled"}
            if level not in {"", "auto", "on"}:
                payload["reasoning_effort"] = level
        elif strategy == "chat_thinking_toggle":
            if level == "on":
                payload["thinking"] = {"type": "enabled"}
            elif level == "off":
                payload["thinking"] = {"type": "disabled"}
        elif strategy == "chat_reasoning_effort" and level not in {"", "auto"}:
            payload["reasoning_effort"] = level

    @staticmethod
    def _apply_structured_output(payload: dict[str, Any], snapshot: dict[str, Any]) -> None:
        try:
            spec = resolve_structured_output(
                snapshot,
                fallback_name="structured_output" if normalization_active() else str((snapshot.get("metadata") or {}).get("stage") or "structured_output"),
            )
        except StructuredOutputError as exc:
            raise ProviderRequestError(exc.code, exc.message) from exc
        if spec is None:
            return
        if spec.mode == "json_schema" and spec.schema is not None:
            payload["response_format"] = {
                "type": "json_schema",
                "json_schema": {
                    "name": spec.name or "structured_output",
                    "strict": spec.strict,
                    "schema": spec.schema,
                },
            }
            return
        payload["response_format"] = {"type": "json_object"}

    @staticmethod
    def _message_text(message: dict[str, Any]) -> str:
        content = message.get("content")
        if isinstance(content, str):
            return content
        if isinstance(content, list):
            return "\n".join(
                str(part.get("text"))
                for part in content
                if isinstance(part, dict) and isinstance(part.get("text"), str)
            )
        return ""

    @staticmethod
    def _cached_tokens(usage: dict[str, Any]) -> int | None:
        details = usage.get("prompt_tokens_details")
        if isinstance(details, dict) and isinstance(details.get("cached_tokens"), int):
            return int(details["cached_tokens"])
        return None

    @staticmethod
    def _request_id(headers: dict[str, Any]) -> str | None:
        for key in ("x-request-id", "request-id", "x-trace-id", "trace-id"):
            value = headers.get(key)
            if value:
                return str(value)
        return None
