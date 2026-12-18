"""Gemini Interactions API Wire Projection.

Implements wire format projection for Google's POST /v1beta/interactions endpoint:
- Injects 'previous_interaction_id' and 'store': True when continuation is active.
- For immediate continuation (k == N), emits only current turn inputs and materials,
  completely stripping covered historical model outputs.
- For multi-turn delta compensation (0 <= k < N), replays history[k:N] turns preserving
  thought steps, thought signatures, and tool signatures faithfully.
- Projects interaction-scoped system_instruction, tools, and generation_config.
"""
from __future__ import annotations

import copy
import json
from typing import Any

from app.canonical_schema import (
    StructuredOutputSpec,
    append_structured_output_prompt,
    format_structured_output_prompt_guidance,
    resolve_structured_output,
)
from app.control_plane.continuation_contracts import GEMINI_INTERACTIONS_SINGLE_TURN
from app.core.context_codec import validate_interactions_steps
from app.core.idempotency import stable_hash
from app.observability.http_wire_logger import normalization_active
from app.protocol_adapters.base import ProviderRequestError
from app.protocol_adapters.thinking_projection import project_thinking
from app.protocol_adapters.wire_projection.continuation_wire import slice_continuation_history
from app.protocol_adapters.wire_projection.gemini_wire import (
    project_current_user_content,
    project_material_part,
    project_system_instruction,
)
from app.runtime.contracts import SealedDispatchBundle


def project_gemini_interactions_payload(
    context: SealedDispatchBundle,
    connection: Any = None,
) -> tuple[dict[str, Any], dict[str, Any]]:
    """Project SealedDispatchBundle into Google Gemini Interactions API wire payload.

    Returns:
        (payload, user_content) where payload is the JSON-serializable request body
        for POST /v1beta/interactions, and user_content is the native turn representation.
    """
    snapshot = context.snapshot
    session = context.session
    history = context.history or []

    # 1. Project current user content and material attachments
    user_content = project_current_user_content(
        snapshot,
        material_ids=context.material_ids or [],
        material_bindings=context.material_bindings or [],
        sealed_ordered_parts=getattr(context, "sealed_ordered_parts", None),
    )

    # 2. Resolve model name
    model = str(snapshot.get("upstream_model") or snapshot.get("model") or "gemini-2.5-pro")
    if not model.startswith("models/"):
        model_name = f"models/{model}"
    else:
        model_name = model

    # 3. Read continuation binding
    binding = context.continuation_execution_binding or {}
    if hasattr(binding, "to_dict"):
        binding = binding.to_dict()
    elif not isinstance(binding, dict):
        binding = {}

    fallback = bool(binding.get("fallback_occurred", False))
    upstream_handle = binding.get("upstream_handle") or binding.get("upstream_anchor_ref")
    mechanism = str(binding.get("mechanism") or "none").lower()
    effective_mode = str(binding.get("effective_mode") or "").lower()

    continuation_active = (
        not fallback
        and upstream_handle is not None
        and str(upstream_handle).strip() != ""
        and mechanism not in ("none", "off")
        and effective_mode not in ("disabled", "stateless_full_replay")
    )

    versioned_proof = binding.get("schema_version") == "relay-continuation-binding/2"
    rules = (snapshot.get("protocol_profile") or {}).get("continuation") or {}
    replay_options = {
        "required_signatures": rules.get("required_signed_steps") or (),
        "allow_native_thought_replay": model.removeprefix("models/") in (rules.get("native_thought_replay_models") or ()),
    }

    # 4. Assemble input turns based on continuation state
    payload_input: list[dict[str, Any]] | str
    previous_interaction_id: str | None = None
    store: bool = False

    req_policy = (
        snapshot.get("request_context_policy")
        or snapshot.get("context_policy")
        or session.get("context_policy")
        or "conversation"
    )
    is_non_cumulative = (
        req_policy in ("explicit", "session_materials_only")
        or session.get("history_mode") == "ephemeral_turn"
    )

    if rules.get("input_layout") == GEMINI_INTERACTIONS_SINGLE_TURN:
        store, previous_interaction_id, first_turn = _sealed_history_boundary(binding, history, is_non_cumulative)
        history_to_send = history[first_turn:]
        payload_input = (
            _format_delta_multi_turn_input(history_to_send, user_content, ordered_steps=True,
                                          first_turn=first_turn, **replay_options)
            if history_to_send else _format_current_turn_input(user_content)
        )
    elif continuation_active and not is_non_cumulative:
        previous_interaction_id = str(upstream_handle)
        store = True if binding.get("store_upstream_state") is not False else False

        # Determine delta turns
        bound_delta = binding.get("bound_delta_turns")
        if versioned_proof:
            delta_turns = slice_continuation_history(history, binding["covered_turn_count"], allow_fallback=False)
        elif bound_delta is not None and isinstance(bound_delta, list):
            delta_turns = bound_delta
        else:
            cov_count = binding.get("covered_turn_count") or binding.get("delta_start_turn_index")
            try:
                cov_int = int(cov_count) if cov_count is not None else len(history)
            except (ValueError, TypeError):
                cov_int = len(history)
            delta_turns = slice_continuation_history(history, cov_int, allow_fallback=True)

        if not delta_turns:
            # k == N: Immediate continuation!
            # The payload's input contains ONLY current turn input, stripping all prior model outputs.
            payload_input = _format_current_turn_input(user_content)
        else:
            # 0 <= k < N: Multi-turn delta compensation.
            # Replay history[k:N] turns preserving thought steps and signatures, followed by current input.
            payload_input = _format_delta_multi_turn_input(delta_turns, user_content, ordered_steps=versioned_proof,
                                                         first_turn=len(history) - len(delta_turns), **replay_options)

    elif not is_non_cumulative and (
        effective_mode == "stateful_root_init"
        or (
            effective_mode not in ("disabled", "stateless_full_replay")
            and snapshot.get("continuation_intent_plan", {}).get("continuation_mode") != "off"
            and not fallback
            and binding.get("store_upstream_state") is not False
        )
    ):
        # First turn in a stateful continuation session: genesis anchor
        previous_interaction_id = None
        store = True
        if history:
            payload_input = _format_delta_multi_turn_input(history, user_content, ordered_steps=versioned_proof,
                                                         **replay_options)
        else:
            payload_input = _format_current_turn_input(user_content)

    else:
        # Stateless or continuation disabled (includes explicit / session_materials_only / fallback)
        previous_interaction_id = None
        store = False
        if not is_non_cumulative and versioned_proof:
            payload_input = _format_delta_multi_turn_input(history, user_content, ordered_steps=True, **replay_options)
        elif history and not is_non_cumulative:
            payload_input = _format_delta_multi_turn_input(history, user_content, ordered_steps=versioned_proof,
                                                         **replay_options)
        else:
            payload_input = _format_current_turn_input(user_content)

    # 5. Build core payload
    payload: dict[str, Any] = {
        "model": model_name,
        "input": payload_input,
    }

    if previous_interaction_id:
        payload["previous_interaction_id"] = previous_interaction_id

    payload["store"] = store

    head = snapshot.get("normalized_head")
    if head is not None and (store or previous_interaction_id):
        if (snapshot.get("upstream_retention") or {}).get("allow_store") is not True:
            raise ProviderRequestError("CONTINUATION_STORAGE_NOT_AUTHORIZED", "Interaction storage is not authorized")

    # 6. Interaction-scoped system instruction
    instructions = snapshot.get("instructions")
    if not versioned_proof and not instructions:
        instructions = session.get("instructions") or session.get("system_instructions")
    if head is not None:
        if head["instructions"]:
            payload["system_instruction"] = head["instructions"]
    elif instructions:
        if isinstance(instructions, str):
            inst_text = instructions.strip()
        elif isinstance(instructions, dict):
            parts = instructions.get("parts") or []
            texts = [p.get("text", "") for p in parts if isinstance(p, dict) and "text" in p]
            if texts:
                inst_text = "\n".join(texts).strip()
            elif "text" in instructions:
                inst_text = str(instructions["text"]).strip()
            else:
                inst_text = json.dumps(instructions, ensure_ascii=False).strip()
        else:
            inst_text = str(instructions).strip()

        if inst_text:
            payload["system_instruction"] = inst_text

    # 7. Interaction-scoped tools (normalized symmetrically with parent_head_fingerprint)
    tools = snapshot.get("tools")
    if head is not None:
        if head["tools"]:
            payload["tools"] = head["tools"]
    elif tools and isinstance(tools, list):
        from app.core.context_codec import normalize_native_payload
        unordered = (((snapshot.get("protocol_profile") or {}).get("cache") or {}).get("unordered_tools") is True)
        payload["tools"] = normalize_native_payload(
            {"tools": copy.deepcopy(tools)},
            response_schemas=True,
            unordered_tools=unordered,
        )["tools"]

    # 8. Single-turn generation config
    generation_config: dict[str, Any] = {}
    options = snapshot.get("effective_options") or {}
    if isinstance(options, dict):
        for opt_key, opt_val in options.items():
            if opt_val is not None:
                if opt_key == "temperature":
                    generation_config["temperature"] = float(opt_val)
                elif opt_key == "top_p":
                    generation_config["top_p"] = float(opt_val)
                elif opt_key == "max_output_tokens":
                    generation_config["max_output_tokens"] = int(opt_val)
                elif opt_key == "seed":
                    generation_config["seed"] = int(opt_val)
                else:
                    generation_config[opt_key] = opt_val

    if generation_config:
        payload["generation_config"] = generation_config
    # Use the same frozen-semantics projection as deployment qualification.
    project_thinking(payload, snapshot, "gemini_interactions")

    # 9. Structured output: inject schema constraint at input tail without sending response_format.
    spec = _wire_output_spec(snapshot)
    if spec is not None:
        if spec.mode == "json_schema" and isinstance(spec.schema, dict):
            payload["input"] = _append_interactions_schema_guidance(payload["input"], spec)
        elif spec.mode != "json_object":
            raise ProviderRequestError("STRUCTURED_OUTPUT_MODE_UNSUPPORTED", "Unsupported Interactions output intent")

    return payload, user_content


def _sealed_history_boundary(binding, history, is_non_cumulative):
    mode = binding.get("effective_mode", "disabled")
    parent = binding.get("upstream_handle")
    covered = binding.get("covered_turn_count", 0)
    store = binding.get("store_upstream_state") is True
    error = ProviderRequestError("CONTINUATION_BINDING_INVALID", "Interactions history differs from its frozen binding")
    if ((binding and binding.get("schema_version") != "relay-continuation-binding/2")
            or type(covered) is not int or (is_non_cumulative and (history or store or parent))):
        raise error
    if mode == "stateful_anchor_delta":
        if (not store or not binding.get("active_anchor_id") or not isinstance(parent, str) or not parent.strip()
                or not 0 < covered <= len(history) or binding.get("delta_start_turn_index") != covered
                or binding.get("delta_end_turn_index") != len(history)):
            raise error
        return store, parent, covered
    if parent or binding.get("active_anchor_id") or covered != 0 or binding.get("delta_start_turn_index", 0) != 0:
        raise error
    if mode == "disabled" and not store:
        return False, None, 0
    if (mode not in {"stateful_root_init", "stateless_full_replay"}
            or store != (mode == "stateful_root_init") or binding.get("delta_end_turn_index") != len(history)):
        raise error
    return store, None, 0


def _wire_output_spec(snapshot):
    return resolve_structured_output(
        snapshot,
        fallback_name="structured_output" if normalization_active() else str(snapshot.get("metadata", {}).get("stage") or "structured_output"),
    )


def interactions_user_echo_digest(snapshot, user_content):
    """Identify the actual current user step, including any wire-only guidance."""
    current = _extract_user_steps(user_content, ordered_steps=True)
    spec = _wire_output_spec(snapshot)
    if spec is not None and spec.mode == "json_schema":
        current = _append_interactions_schema_guidance(current, spec)
    return stable_hash(current[0]["content"])



def project_gemini_interactions_response_format(spec: StructuredOutputSpec | None) -> dict[str, Any] | None:
    """Interactions never emits response_format so Google implicit prefix cache stays intact."""
    if spec is None:
        return None
    if spec.mode in {"json_object", "json_schema"}:
        return None
    raise ProviderRequestError("STRUCTURED_OUTPUT_MODE_UNSUPPORTED", "Unsupported Interactions output intent")


def _append_interactions_schema_guidance(
    payload_input: list[dict[str, Any]] | str,
    spec: StructuredOutputSpec,
) -> list[dict[str, Any]] | str:
    """Append schema instructions to the current user tail while keeping system_instruction and history untouched."""
    guidance = format_structured_output_prompt_guidance(spec)
    if not guidance:
        return payload_input
    if isinstance(payload_input, str):
        return append_structured_output_prompt(payload_input, guidance)
    if not isinstance(payload_input, list) or not payload_input:
        return [{"type": "text", "text": guidance}]

    updated = copy.deepcopy(payload_input)
    last = updated[-1]
    if isinstance(last, dict) and last.get("type") == "user_input" and isinstance(last.get("content"), list):
        blocks = last["content"]
        if blocks and isinstance(blocks[-1], dict) and blocks[-1].get("type") == "text":
            blocks[-1]["text"] = append_structured_output_prompt(str(blocks[-1].get("text") or ""), guidance)
        else:
            blocks.append({"type": "text", "text": guidance})
    elif isinstance(last, dict) and last.get("type") == "text":
        last["text"] = append_structured_output_prompt(str(last.get("text") or ""), guidance)
    else:
        updated.append({"type": "text", "text": guidance})
    return updated


def _format_current_turn_input(user_content: dict[str, Any]) -> list[dict[str, Any]] | str:
    """Format single current turn user input for the Interactions API."""
    parts = user_content.get("parts") or []
    # If single text part and no materials, can simplify to plain text or single item
    if len(parts) == 1 and "text" in parts[0] and not any(k in parts[0] for k in ("fileData", "inlineData")):
        return str(parts[0]["text"])

    return [project_interactions_content_part(part) for part in parts]


def project_interactions_content_part(part: dict[str, Any]) -> dict[str, Any]:
    """Translate a Gemini native material part into a typed Interactions block.

    Both Files API URIs and inline bytes use the same MIME-derived content
    type. Never send generateContent's generic fileData/inlineData vocabulary.
    """
    if "text" in part:
        return {"type": "text", "text": str(part["text"])}
    if "fileData" in part:
        value, source_key, target_key = part["fileData"], "fileUri", "uri"
        content = value.get(source_key) or value.get("uri")
    elif "inlineData" in part:
        value, target_key = part["inlineData"], "data"
        content = value.get("data")
    else:
        return copy.deepcopy(part)
    mime = str(value.get("mimeType") or "application/octet-stream").split(";", 1)[0].strip().lower()
    media_type = mime.split("/", 1)[0]
    kind = media_type if media_type in {"image", "audio", "video"} else "document"
    return {"type": kind, target_key: content, "mime_type": mime}


def _format_delta_multi_turn_input(
    delta_turns: list[dict[str, Any]],
    current_user_content: dict[str, Any],
    *, ordered_steps: bool = False, first_turn: int = 0, required_signatures=(),
    allow_native_thought_replay: bool = False,
) -> list[dict[str, Any]]:
    steps = []
    for index, turn in enumerate(delta_turns, first_turn):
        try:
            steps.extend(project_interactions_history_turn(
                turn.get("transport_history"),
                ordered_steps=ordered_steps, required_signatures=required_signatures,
                allow_native_thought_replay=allow_native_thought_replay,
            ))
        except (AttributeError, ValueError) as exc:
            raise ProviderRequestError(
                "CONTINUATION_NATIVE_STEP_INVALID", f"Historical turn {index}: {exc}"
            ) from exc
    steps.extend(_extract_user_steps(current_user_content, ordered_steps=ordered_steps))
    return steps


def project_interactions_history_turn(transport, *, ordered_steps=True, required_signatures=(),
                                      allow_native_thought_replay=False):
    """Validate and project exactly one complete archived Gemini turn."""
    if not isinstance(transport, dict):
        raise ValueError("Gemini native history is missing")
    kind = transport.get("kind")
    if kind == "gemini_interactions":
        user = transport.get("interaction_user_input", transport.get("user_content"))
        model_steps = transport.get("interaction_model_steps", transport.get("steps"))
        validate_interactions_steps(model_steps, required_signatures=required_signatures)
        if "steps" in transport and transport["steps"] != model_steps:
            raise ValueError("Interactions history has inconsistent native steps")
        user_step = _extract_user_steps(user, ordered_steps=True)[0]
        validate_interactions_user_echo(
            model_steps, transport.get("interaction_user_wire_digest") or stable_hash(user_step["content"])
        )
        # Add the user round once, preserving every model and tool step.
        return _extract_user_steps(user, ordered_steps=ordered_steps) + [
            copy.deepcopy(step) for step in model_steps if step["type"] != "user_input"
        ]
    if kind == "gemini_native":
        user = transport.get("user_content")
        model_steps = _convert_native_model_parts(transport.get("model_content"), allow_native_thought_replay)
        return _extract_user_steps(user, ordered_steps=ordered_steps) + model_steps
    raise ValueError("Unsupported historical transport for Interactions replay")


def validate_interactions_user_echo(steps, expected_digest):
    for index, step in enumerate(steps):
        if step["type"] == "user_input" and (
            index != 0 or not isinstance(step.get("content"), list)
            or stable_hash(step["content"]) != expected_digest
        ):
            raise ValueError(f"Interactions user input echo at step {index} differs from the dispatched turn")


def _convert_native_model_parts(model_content, allow_thought):
    if (not isinstance(model_content, dict) or model_content.get("role", "model") != "model"
            or not isinstance(model_content.get("parts"), list) or not model_content["parts"]):
        raise ValueError("Native model history has no parts")
    steps = []
    output = []
    for index, part in enumerate(model_content["parts"]):
        if not isinstance(part, dict):
            raise ValueError(f"Native model part {index} is invalid")
        if part.get("thought") is True:
            signature = part.get("thoughtSignature")
            if not allow_thought or not isinstance(signature, str) or not signature.strip():
                raise ValueError(f"Native thought part {index} lacks a certified signed mapping")
            if set(part) - {"thought", "thoughtSignature", "text"} or (
                "text" in part and not isinstance(part["text"], str)
            ):
                raise ValueError(f"Native thought part {index} has unsupported content")
            if output:
                steps.append({"type": "model_output", "content": output})
                output = []
            thought = {"type": "thought", "signature": signature}
            if part.get("text"):
                thought["summary"] = [{"type": "text", "text": part["text"]}]
            steps.append(thought)
            continue
        content_keys = set(part) - {"thought"}
        if content_keys == {"text"} and isinstance(part["text"], str):
            output.append(project_interactions_content_part(part))
        elif content_keys in ({"fileData"}, {"inlineData"}):
            media = part.get("fileData", part.get("inlineData"))
            if not isinstance(media, dict):
                raise ValueError(f"Native model media part {index} has invalid content")
            block = project_interactions_content_part(part)
            value = block.get("uri", block.get("data"))
            if not isinstance(value, str) or not value.strip():
                raise ValueError(f"Native model media part {index} has no data or URI")
            output.append(block)
        else:
            raise ValueError(f"Native model part {index} has no lossless Interactions mapping")
    if output:
        steps.append({"type": "model_output", "content": output})
    if not any(step["type"] == "model_output" for step in steps):
        raise ValueError("Native model history has no replayable output")
    return steps


def _extract_user_steps(user_content: Any, *, ordered_steps: bool = False) -> list[dict[str, Any]]:
    if isinstance(user_content, dict) and user_content.get("role", "user") == "user":
        parts = user_content.get("parts")
        if not isinstance(parts, list) or not all(isinstance(part, dict) for part in parts):
            raise ValueError("Gemini user history has invalid content parts")
        blocks = [project_interactions_content_part(part) for part in parts]
    elif isinstance(user_content, str):
        blocks = [{"type": "text", "text": user_content}]
    else:
        raise ValueError("Gemini user history is missing")
    return [{"type": "user_input", "content": blocks}] if ordered_steps else blocks
