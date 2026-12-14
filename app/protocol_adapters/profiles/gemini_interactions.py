"""Gemini Interactions Protocol Adapter.

Implements official Google Gemini Interactions API (/v1beta/interactions) with
native context continuation, previous_interaction_id support, and incremental delta input slicing.
"""
from __future__ import annotations

import copy
import json
from typing import Any

import httpx

from app.config import Settings
from app.core.context_codec import validate_interactions_steps
from app.observability.response_capture import safe_response_headers
from app.protocol_adapters.base import ProviderHTTPError, ProviderRequestError
from app.protocol_adapters.native_evidence import native_response_facts
from app.protocol_adapters.v2_base import SealedDispatchBundle, StandardizedProviderResult
from app.protocol_adapters.wire_projection.gemini_interactions_wire import (
    interactions_user_echo_digest, project_gemini_interactions_payload, validate_interactions_user_echo,
)
from app.protocol_adapters.wire_projection.http_wire import decode_entity, observed_response_facts, post_json_and_read_raw
from app.runtime.transport_guard import provider_transport


class GeminiInteractionsAdapter:
    """Gemini Interactions Adapter over Google official Interactions API."""

    adapter_version = "gemini-interactions/2"

    def __init__(self, settings: Settings, *, connection=None, transport=None):
        if connection is None:
            from app.compatibility.connection_config import legacy_runtime
            connection = legacy_runtime(settings, "gemini_interactions")
        self.connection = connection
        self.settings = settings
        self.base_url = connection.rest_base
        self._transport = transport

    async def execute(self, context: SealedDispatchBundle) -> StandardizedProviderResult:
        """Execute request against POST /v1beta/interactions with integrity verification."""
        context.verify_integrity()

        payload, user_content = project_gemini_interactions_payload(context, connection=self.connection)

        physical = context.provider_physical_plan or {}
        if physical.get("protocol") == "gemini_interactions":
            from app.core.idempotency import stable_hash
            if stable_hash(payload) != physical["payload_hash"]:
                raise ProviderRequestError("WIRE_HISTORY_DIGEST_MISMATCH", "Interactions payload differs from its sealed projection")

        prev_interaction_id = payload.get("previous_interaction_id")
        interaction_stored = payload.get("store") is True
        evidence_payload = (
            {"response_format": copy.deepcopy(payload["response_format"])}
            if isinstance(payload.get("response_format"), dict)
            else {}
        )
        payload_box = [payload]
        del payload

        url = self.connection.api_url("interactions")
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

        async with httpx.AsyncClient(
            timeout=timeout,
            verify=True,
            transport=provider_transport(
                self.settings,
                "gemini",
                self._transport,
                url,
                connection=self.connection,
            ),
        ) as client:
            status, response_headers, raw = await post_json_and_read_raw(
                client,
                url,
                headers=headers,
                payload_box=payload_box,
                log_context={
                    "request_id": context.request_id,
                    "session_id": context.session_id,
                    "provider": "gemini",
                    "connection_id": context.snapshot.get("connection_id"),
                    "model": context.snapshot.get("model"),
                    "protocol": "gemini_interactions",
                },
            )

        if not 200 <= status < 300:
            raise ProviderHTTPError(
                status,
                raw,
                content_type=response_headers.get("content-type"),
                content_encoding=response_headers.get("content-encoding"),
                request_id=self._request_id(response_headers),
                response_headers=response_headers,
                phase="gemini_interactions",
            )

        try:
            decoded = decode_entity(raw, response_headers.get("content-encoding"))
            data = json.loads(decoded.decode("utf-8"))
        except Exception as exc:
            error = ProviderHTTPError(
                status,
                raw,
                "Gemini interactions success response was not valid JSON",
                content_type=response_headers.get("content-type"),
                content_encoding=response_headers.get("content-encoding"),
                request_id=self._request_id(response_headers),
                response_headers=response_headers,
                phase="gemini_interactions_parse",
            )
            error.unknown_completion = True
            raise error from exc

        user_wire_digest = None
        try:
            steps = validate_interactions_completion(data, context.snapshot)
            if any(step["type"] == "user_input" for step in steps):
                user_wire_digest = interactions_user_echo_digest(context.snapshot, user_content)
                validate_interactions_user_echo(steps, user_wire_digest)
        except (InteractionsResultError, ValueError) as exc:
            error = ProviderHTTPError(
                status, raw, str(exc),
                content_type=response_headers.get("content-type"),
                content_encoding=response_headers.get("content-encoding"),
                request_id=self._request_id(response_headers), response_headers=response_headers,
                phase="gemini_interactions_status",
            )
            error.code = getattr(exc, "code", "GEMINI_INTERACTIONS_USER_ECHO_INVALID")
            error.interaction_status = getattr(exc, "interaction_status", data.get("status") if isinstance(data, dict) else None)
            error.unknown_completion = getattr(exc, "unknown_completion", False)
            raise error from exc

        # store=false responses can legitimately omit the interaction ID.
        interaction_status = data["status"]
        response_id = interactions_response_id(data)
        text = extract_interactions_text(data)

        usage_meta = next((data[k] for k in ("usage", "usageMetadata", "usage_metadata")
                           if isinstance(data.get(k), dict)), {})
        prompt_tokens = _token_count(usage_meta, "total_input_tokens", "prompt_tokens", "promptTokenCount")
        completion_tokens = _token_count(usage_meta, "total_output_tokens", "candidates_tokens",
                                         "candidatesTokenCount", "completion_tokens")
        total_tokens = _token_count(usage_meta, "total_tokens", "totalTokenCount")
        cached_tokens = _token_count(usage_meta, "total_cached_tokens", "cached_tokens",
                                     "cached_content_token_count", "cachedContentTokenCount")
        usage = {
            "prompt_tokens": prompt_tokens, "completion_tokens": completion_tokens,
            "total_tokens": total_tokens, "cached_tokens": cached_tokens,
            "thinking_tokens": _token_count(usage_meta, "total_thought_tokens", "thoughtsTokenCount"),
            "tool_use_tokens": _token_count(usage_meta, "total_tool_use_tokens"),
            "raw": usage_meta,
        }

        transport_history: dict[str, Any] = {
            "kind": "gemini_interactions",
            "interaction_id": response_id,
            "previous_interaction_id": prev_interaction_id,
            "interaction_user_input": user_content,
            "interaction_model_steps": steps,
            "user_content": user_content,
            "model_content": {"role": "model", "parts": [{"text": text}]},
            "steps": steps,
        }
        if user_wire_digest is not None:
            transport_history["interaction_user_wire_digest"] = user_wire_digest

        observed = {
            "protocol": "gemini_interactions",
            "interaction_stored": interaction_stored,
            "interaction_id": response_id,
            "upstream_handle": response_id,
            "continuation_handle": response_id,
            "previous_interaction_id": prev_interaction_id,
            "cached_tokens": cached_tokens,
            "interaction_status": interaction_status,
            "response_model": data.get("model"),
            "actual_model": data.get("model"),
            "response_headers": safe_response_headers(response_headers),
        }

        observed.update(observed_response_facts(
            response_headers, body_model=data.get("model"),
            channel_id=context.snapshot.get("channel_id"), protocol="gemini_interactions",
            evidence_headers=(((context.snapshot.get("protocol_profile") or {}).get("metadata") or {}).get("response_evidence_headers")),
        ))
        observed = native_response_facts(data, evidence_payload, context, self.connection, observed)
        return StandardizedProviderResult(
            raw_bytes=raw,
            raw_json=data,
            text=text,
            response_id=response_id,
            usage=usage,
            cached_tokens=cached_tokens,
            response_output={"steps": steps, "text": text, "status": interaction_status},
            history_entry={"transport_history": transport_history},
            http_status=status,
            provider_request_id=self._request_id(response_headers),
            observed=observed,
        )

    def _request_id(self, headers: dict[str, str]) -> str | None:
        for k in ("x-goog-request-id", "x-request-id", "request-id"):
            val = headers.get(k) or headers.get(k.lower())
            if val:
                return str(val)
        return None


class InteractionsResultError(ProviderRequestError):
    def __init__(self, code, message, *, status=None, unknown_completion=False):
        super().__init__(code, message)
        self.interaction_status = status
        self.unknown_completion = unknown_completion


def interactions_response_id(data):
    identifier = data.get("id", data.get("interaction_id"))
    if (not isinstance(identifier, str) or not identifier or identifier in {".", ".."}
            or any(c.isspace() for c in identifier)
            or ("interaction_id" in data and data["interaction_id"] != identifier)):
        return None
    return identifier


def validate_interactions_completion(data, snapshot):
    """Use provider evidence for both live responses and commit-only recovery."""
    status = data.get("status") if isinstance(data, dict) else None
    if status != "completed":
        terminal_failure = status in ("failed", "cancelled", "incomplete")
        raise InteractionsResultError(
            "GEMINI_INTERACTIONS_INCOMPLETE" if terminal_failure else "GEMINI_INTERACTIONS_COMPLETION_UNPROVEN",
            "Gemini interaction did not provide a completed result",
            status=status, unknown_completion=not terminal_failure,
        )
    if data.get("error"):
        raise InteractionsResultError("GEMINI_INTERACTIONS_RESULT_INVALID",
                                      "Gemini returned an error with its completed status", status=status)

    steps = data.get("steps")
    rules = (snapshot.get("protocol_profile") or {}).get("continuation") or {}
    try:
        validate_interactions_steps(steps, required_signatures=rules.get("required_signed_steps") or ())
    except ValueError as exc:
        raise InteractionsResultError("CONTINUATION_NATIVE_STEP_INVALID", str(exc), status=status) from exc
    modalities = (snapshot.get("effective_options") or {}).get("response_modalities") or ("text",)
    if isinstance(modalities, str):
        modalities = (modalities,)
    available = set()
    for step in steps:
        if step["type"] != "model_output":
            continue
        content = step.get("content", step.get("text"))
        if any(part.strip() for part in _content_texts(content)):
            available.add("text")
        for part in content if isinstance(content, list) else (content,):
            if isinstance(part, dict) and part.get("type") in ("audio", "document", "image", "video"):
                if any(isinstance(part.get(key), str) and part[key].strip() for key in ("data", "uri")):
                    available.add(part["type"])
    if any(str(modality).lower() not in available for modality in modalities):
        raise InteractionsResultError("GEMINI_INTERACTIONS_OUTPUT_MISSING",
                                      "Completed Gemini interaction lacks the requested model output", status=status)
    return steps


def _content_texts(content) -> list[str]:
    if isinstance(content, str):
        return [content]
    if isinstance(content, list):
        return [text for item in content for text in _content_texts(item)]
    if isinstance(content, dict) and content.get("type") in {None, "text"} and isinstance(content.get("text"), str):
        return [content["text"]]
    return []


def _token_count(usage, *names):
    return next((usage[name] for name in names if type(usage.get(name)) is int and usage[name] >= 0), None)


def extract_interactions_text(data: dict[str, Any]) -> str:
    steps = data.get("steps") if isinstance(data.get("steps"), list) else []
    model_texts: list[str] = []
    for step in steps:
        if not isinstance(step, dict):
            continue
        if step.get("type") == "model_output":
            content = step.get("content")
            if isinstance(content, (list, dict, str)):
                model_texts.extend(_content_texts(content))
            elif isinstance(step.get("text"), str):
                model_texts.append(step["text"])
        elif step.get("type") == "text" and isinstance(step.get("text"), str):
            model_texts.append(step["text"])
    # Retain legacy response compatibility without exposing thought/signature,
    # tool arguments, or multimodal payloads as assistant text.
    if not model_texts:
        model_texts.extend(_content_texts(data.get("outputs")))
    text = "".join(model_texts)
    if not model_texts:
        for key in ("output", "text"):
            if isinstance(data.get(key), str):
                text = data[key]
                break
    return text
