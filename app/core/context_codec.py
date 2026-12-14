"""Equivalence rules for Relay-owned structure. Literal strings and arrays stay intact."""
from __future__ import annotations

import json
from typing import Any

from app.core.idempotency import canonical_json_bytes

_CANONICAL_ENCODER = json.JSONEncoder(ensure_ascii=False, sort_keys=True, separators=(",", ":"))
_PLAIN_ENCODER = json.JSONEncoder(ensure_ascii=False, sort_keys=False, separators=(",", ":"))


def encode_json_buffer(value: Any, *, sort_keys: bool = True) -> bytearray:
    """Encode JSON incrementally into a mutable UTF-8 bytearray without creating a huge intermediate str."""
    encoder = _CANONICAL_ENCODER if sort_keys else _PLAIN_ENCODER
    buf = bytearray()
    for piece in encoder.iterencode(value):
        buf.extend(piece.encode("utf-8"))
    return buf


def encode_json_utf8(value: Any, *, sort_keys: bool = True) -> bytes:
    """Encode JSON incrementally to UTF-8 bytes without creating a huge intermediate str."""
    buf = encode_json_buffer(value, sort_keys=sort_keys)
    out = bytes(buf)
    del buf
    return out


def canonical_structure(value: Any) -> Any:
    if isinstance(value, dict):
        return {key: canonical_structure(value[key]) for key in sorted(value)}
    if isinstance(value, list):
        return [canonical_structure(item) for item in value]
    return value


def canonical_schema(schema: Any) -> Any:
    """Normalize required only at known schema nodes, never in defaults/examples."""
    if not isinstance(schema, dict):
        return schema
    result = canonical_structure(schema)
    required = result.get("required")
    if isinstance(required, list) and all(isinstance(item, str) for item in required):
        result["required"] = sorted(set(required))
    for key in ("properties", "patternProperties", "$defs", "definitions", "dependentSchemas"):
        if isinstance(result.get(key), dict):
            result[key] = {name: canonical_schema(item) for name, item in result[key].items()}
    for key in ("items", "additionalProperties", "not", "if", "then", "else", "contains"):
        if isinstance(result.get(key), dict):
            result[key] = canonical_schema(result[key])
    for key in ("allOf", "anyOf", "oneOf", "prefixItems"):
        if isinstance(result.get(key), list):
            result[key] = [canonical_schema(item) for item in result[key]]
    return result


def normalize_structured_output(value: dict[str, Any]) -> dict[str, Any]:
    output = canonical_structure(value)
    for key in ("schema", "output_schema"):
        if isinstance(output.get(key), dict):
            output[key] = canonical_schema(output[key])
    return output


def source_markers(material_id: str, filename: str, *, upgraded: bool) -> tuple[str, str]:
    identity = f"{material_id}:{filename}" if upgraded else filename
    return f"[SOURCE_FILE:{identity}]", f"[END_SOURCE_FILE:{identity}]"


def normalize_native_payload(payload: dict[str, Any], *, unordered_tools: bool = False,
                             response_schemas: bool = False) -> dict[str, Any]:
    """Canonicalize declared tool schemas while retaining tool ordering by default."""
    result = canonical_structure(payload) if response_schemas else dict(payload)
    if response_schemas:
        for path in (("generationConfig", "responseSchema"), ("generationConfig", "responseJsonSchema"),
                     ("output_config", "format", "schema"), ("response_format", "json_schema", "schema"),
                     ("response_format", "schema"), ("text", "format", "schema")):
            node = result
            for key in path[:-1]:
                node = node.get(key) if isinstance(node, dict) else None
            if isinstance(node, dict) and isinstance(node.get(path[-1]), dict):
                node[path[-1]] = canonical_schema(node[path[-1]])
    if not isinstance(result.get("tools"), list):
        return result

    def normalize_tool(tool: Any) -> Any:
        if not isinstance(tool, dict):
            return tool
        normalized = dict(tool)
        for field in ("parameters", "input_schema", "parametersJsonSchema"):
            if isinstance(normalized.get(field), dict):
                normalized[field] = canonical_schema(normalized[field])
        if isinstance(normalized.get("function"), dict):
            normalized["function"] = normalize_tool(normalized["function"])
        if isinstance(normalized.get("functionDeclarations"), list):
            normalized["functionDeclarations"] = [
                normalize_tool(declaration) for declaration in normalized["functionDeclarations"]
            ]
            declarations = normalized["functionDeclarations"]
            if response_schemas and unordered_tools and all(isinstance(d, dict) for d in declarations):
                names = [d.get("name") for d in declarations]
                if all(isinstance(name, str) and name for name in names) and len(set(names)) == len(names):
                    normalized["functionDeclarations"] = sorted(declarations, key=lambda d: d["name"])
        return normalized

    tools = [normalize_tool(tool) for tool in result["tools"]]
    if unordered_tools and all(isinstance(tool, dict) for tool in tools):
        names = [tool.get("name") or (tool.get("function") or {}).get("name")
                 if isinstance(tool.get("function"), (dict, type(None))) else None for tool in tools]
        if all(isinstance(name, str) and name for name in names) and len(set(names)) == len(names):
            tools = [tool for _, tool in sorted(zip(names, tools), key=lambda item: item[0])]
    result["tools"] = tools
    return result


def serialize_wire_buffer(payload: dict[str, Any], *, system_instruction_first: bool = True) -> bytearray:
    """Serialize the native JSON into a UTF-8 bytearray without touching any literal."""
    buf = bytearray()
    if system_instruction_first and "systemInstruction" in payload:
        buf.extend(b'{"systemInstruction":')
        for piece in _CANONICAL_ENCODER.iterencode(payload["systemInstruction"]):
            buf.extend(piece.encode("utf-8"))
        for key in sorted(payload):
            if key == "systemInstruction":
                continue
            buf.append(0x2C)
            buf.extend(_PLAIN_ENCODER.encode(key).encode("utf-8"))
            buf.append(0x3A)
            for piece in _CANONICAL_ENCODER.iterencode(payload[key]):
                buf.extend(piece.encode("utf-8"))
        buf.append(0x7D)
        return buf
    for piece in _CANONICAL_ENCODER.iterencode(payload):
        buf.extend(piece.encode("utf-8"))
    return buf


def serialize_wire(payload: dict[str, Any], *, system_instruction_first: bool = True) -> bytes:
    """Serialize the native JSON without touching any model-visible literal."""
    return bytes(serialize_wire_buffer(payload, system_instruction_first=system_instruction_first))


def validate_interactions_steps(steps: Any, *, required_signatures=()) -> None:
    """Check native step structure and signature evidence without altering it."""
    if not isinstance(steps, list) or not steps:
        raise ValueError("Interactions history requires a nonempty steps array")
    pending_calls = set()
    function_calls = set()
    for index, step in enumerate(steps):
        kind = step.get("type") if isinstance(step, dict) else None
        if not isinstance(kind, str) or not kind.strip():
            raise ValueError(f"Interactions step {index} has no valid type")
        if kind == "thought" or kind in required_signatures or "signature" in step:
            signature = step.get("signature")
            if not isinstance(signature, str) or not signature.strip():
                raise ValueError(f"Interactions step {index} has no valid signature")
        if kind == "thought" and "summary" in step and not isinstance(step["summary"], list):
            raise ValueError(f"Interactions thought step {index} has an invalid summary")
        if kind == "function_call":
            call_id = step.get("id")
            if not isinstance(call_id, str) or not call_id.strip() or call_id in function_calls:
                raise ValueError(f"Interactions function call at step {index} has an invalid ID")
            name = step.get("name")
            if not isinstance(name, str) or not name.strip() or not isinstance(step.get("arguments"), dict):
                raise ValueError(f"Interactions function call at step {index} has invalid arguments or name")
            function_calls.add(call_id)
            pending_calls.add(call_id)
        elif kind == "function_result":
            call_id = step.get("call_id")
            if not isinstance(call_id, str) or call_id not in pending_calls:
                raise ValueError(f"Interactions function result at step {index} has no matching call")
            pending_calls.remove(call_id)
    if pending_calls:
        raise ValueError("Interactions steps contain a client function call without its result")


def freeze_history_turn(entry: dict[str, Any], *, validate_gemini_steps: bool = True) -> dict[str, Any]:
    """Freeze native turn blocks once; timestamps/request IDs never enter them.

    The existing transport_history is the authoritative immutable representation,
    not a second rendered copy. Hashes bind that representation and each native
    block. A corrupted frozen turn fails before dispatch rather than being repaired.
    """
    from app.core.idempotency import stable_hash

    result = canonical_structure(entry)
    transport = result.get("transport_history")
    if not isinstance(transport, dict):
        return result
    blocks = []
    for field in ("user_content", "model_content", "user_message", "assistant_message", "user_item", "response_output", "interaction_user_input", "interaction_model_steps", "steps"):
        if field in transport:
            value = transport[field]
            blocks.append({"field": field, "semantic_hash": stable_hash(value),
                           "wire_sha256": stable_hash(value),
                           "raw_byte_size": len(canonical_json_bytes(value))})
    if validate_gemini_steps and transport.get("kind") == "gemini_interactions":
        steps = transport.get("interaction_model_steps", transport.get("steps"))
        validate_interactions_steps(steps)
        if "steps" in transport and transport["steps"] != steps:
            raise ValueError("Interactions history has inconsistent native steps")
    frozen = {"format": "relay-frozen-turn/1", "transport_hash": stable_hash(transport), "blocks": blocks}
    prior = entry.get("_relay_context_freeze")
    if prior is not None and prior != frozen:
        raise ValueError("Frozen history transport or native blocks changed")
    result["_relay_context_freeze"] = frozen
    return result


def freeze_history(history: list[dict[str, Any]], *, validate_gemini_steps: bool = True) -> list[dict[str, Any]]:
    return [freeze_history_turn(turn, validate_gemini_steps=validate_gemini_steps) for turn in history]
