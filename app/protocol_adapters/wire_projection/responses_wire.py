"""Deterministic wire projection helpers for OpenAI / Grok Responses materials."""
from __future__ import annotations

import base64
import json
from typing import Any

from app.core.context_codec import source_markers
from app.materials.resolver import MaterialResolver

RESPONSES_FALLBACK_ADAPTER_VERSION = "responses-fallback/1"
RESPONSES_TEXT_MIMES = frozenset({"application/json", "application/xml", "text/markdown"})


def responses_input_text(value: Any) -> str:
    if isinstance(value, str):
        return value
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


async def project_responses_current_user_item(
    snapshot: dict[str, Any],
    *,
    material_ids: list[str],
    material_bindings: list[dict[str, Any]],
    materials: MaterialResolver,
    tenant_id: str,
    conversation_hash: str,
    sealed_ordered_parts: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Build the single chronological Responses user item with 1 part per material + prompt.

    Returns ``{"role": "user", "content": [*material_parts, {"type": "input_text", "text": query}]}``.
    The part order matches ``material_ids`` 1:1 (or ``sealed_ordered_parts`` when composite) so
    ``part_index`` and ``part_digest`` align across PhysicalContextProjector,
    verify_pre_seal_material_invariants, ResponsesV2Adapter, and ResultCommitter.
    """
    content: list[dict[str, Any]] = []
    by_id = {str(b.get("material_id")): b for b in (material_bindings or ())}

    async def _append_material_part(material_id: str) -> None:
        mid = str(material_id)
        frozen = by_id.get(mid) or {}
        resolved = await materials.resolve_frozen(
            frozen, tenant_id=tenant_id, conversation_hash=conversation_hash, with_bytes=False
        )
        mime = str(resolved.material.get("content_type") or "application/octet-stream").split(";", 1)[0].strip().lower()
        filename = str(resolved.material.get("filename") or mid)

        if frozen.get("projection_object_id"):
            projected = await materials.read_bound_text(
                frozen, tenant_id=tenant_id, conversation_hash=conversation_hash
            )
            if projected is not None:
                begin, end = source_markers(mid, filename, upgraded=True)
                content.append({
                    "type": "input_text",
                    "text": f"{begin}\n{projected.decode('utf-8')}\n{end}",
                })
                return

        if mime.startswith("text/") or mime in RESPONSES_TEXT_MIMES:
            with_data = await materials.resolve_frozen(
                frozen, tenant_id=tenant_id, conversation_hash=conversation_hash, with_bytes=True
            )
            text = (with_data.data or b"").decode("utf-8", errors="replace")
            content.append({
                "type": "input_text",
                "text": f"[material {mid}: {filename}]\n{text}",
            })
            return

        representation = str(frozen.get("representation") or "")
        ext_uri = str(frozen.get("external_uri") or "")
        if representation == "responses_external_url" and ext_uri.startswith(("http://", "https://")):
            if mime.startswith("image/"):
                content.append({"type": "input_image", "image_url": ext_uri})
            else:
                content.append({"type": "input_file", "file_url": ext_uri})
            return

        # Default deterministic inline projection per official OpenAI/xAI Responses specs:
        # images -> input_image data URI; documents -> input_file with filename + data URI.
        with_data = await materials.resolve_frozen(
            frozen, tenant_id=tenant_id, conversation_hash=conversation_hash, with_bytes=True
        )
        encoded = base64.b64encode(with_data.data or b"").decode("ascii")
        data_uri = f"data:{mime};base64,{encoded}"
        if mime.startswith("image/"):
            content.append({"type": "input_image", "image_url": data_uri})
        else:
            content.append({
                "type": "input_file",
                "filename": filename,
                "file_data": data_uri,
            })

    if sealed_ordered_parts is not None:
        from app.materials.resolver import resolve_sealed_text_slot

        for slot in sealed_ordered_parts:
            if slot.get("kind") == "text":
                content.append({"type": "input_text", "text": resolve_sealed_text_slot(slot)})
            elif slot.get("kind") == "material_ref":
                await _append_material_part(str(slot.get("material_id") or ""))
    else:
        for material_id in material_ids:
            await _append_material_part(str(material_id))

    content.append({"type": "input_text", "text": responses_input_text(snapshot.get("input"))})
    return {"role": "user", "content": content}


def project_responses_head(payload, snapshot, parent_id):
    """Project the already frozen head according to the supplied protocol profile."""
    head = snapshot.get("normalized_head")
    if head is None:
        return
    instructions = head["instructions"]
    if instructions:
        layout = head["instructions_layout"]
        if layout == "per_request":
            payload["instructions"] = instructions
        elif layout == "root_system_message":
            if parent_id is None:
                payload["input"].insert(0, {"role": "system", "content": instructions})
        else:
            from app.protocol_adapters.base import ProviderRequestError
            raise ProviderRequestError("RESPONSES_HEAD_LAYOUT_INVALID", "Unsupported fixed-head layout")
    if head["tools"]:
        payload["tools"] = head["tools"]


_TOOL_CALL_ITEM_TYPES = frozenset({
    "function_call",
    "custom_tool_call",
    "web_search_call",
    "file_search_call",
    "code_interpreter_call",
    "mcp_call",
    "mcp_approval_request",
    "image_generation_call",
})


def _responses_item_text_and_refusal(item: Any) -> tuple[str, bool]:
    """Return `(non_empty_text, has_refusal)` for a Responses assistant output item."""
    if not isinstance(item, dict):
        return "", False
    item_type = item.get("type")
    if item_type == "output_text":
        text = item.get("text")
        return (text if isinstance(text, str) and text.strip() else ""), False
    if item_type not in {None, "message"} or item.get("role") not in {None, "assistant"}:
        return "", False
    content = item.get("content")
    if not isinstance(content, list):
        return "", False
    pieces: list[str] = []
    has_refusal = False
    for part in content:
        if not isinstance(part, dict):
            continue
        part_type = part.get("type")
        if part_type in {"output_text", "text"} and isinstance(part.get("text"), str) and part["text"]:
            pieces.append(part["text"])
        elif part_type == "refusal":
            has_refusal = True
    joined = "\n".join(pieces)
    return (joined if joined.strip() else ""), has_refusal


def _resolved_tool_outputs(output: list[Any]) -> tuple[set[str], set[str], set[str]]:
    """Collect resolved call/approval identifiers explicitly answered inside `output`."""
    function_outputs: set[str] = set()
    custom_outputs: set[str] = set()
    approval_responses: set[str] = set()
    for item in output:
        if not isinstance(item, dict):
            continue
        item_type = item.get("type")
        if item_type == "function_call_output":
            call_id = item.get("call_id")
            if isinstance(call_id, str) and call_id:
                function_outputs.add(call_id)
        elif item_type == "custom_tool_call_output":
            call_id = item.get("call_id")
            if isinstance(call_id, str) and call_id:
                custom_outputs.add(call_id)
        elif item_type == "mcp_approval_response":
            approval_id = item.get("approval_request_id")
            if isinstance(approval_id, str) and approval_id:
                approval_responses.add(approval_id)
    return function_outputs, custom_outputs, approval_responses


def _is_declared_custom_tool(declared_tools: list[Any], call_name: Any) -> bool:
    """Return True when frozen request `tools` authorize a matching client `custom` tool."""
    for tool in declared_tools:
        if not isinstance(tool, dict) or tool.get("type") != "custom":
            continue
        tool_name = tool.get("name")
        if not isinstance(tool_name, str) or not tool_name:
            return True
        if not isinstance(call_name, str) or not call_name or tool_name == call_name:
            return True
    return False


def _has_completed_assistant_output(tail_items: list[Any]) -> bool:
    """Verify at least one non-commentary completed assistant output appears in `tail_items`."""
    for item in tail_items:
        if not isinstance(item, dict) or item.get("status") not in {None, "completed"}:
            continue
        if item.get("phase") == "commentary":
            continue
        text, has_refusal = _responses_item_text_and_refusal(item)
        if text or has_refusal:
            return True
    return False


def extract_responses_visible_text(data: dict[str, Any]) -> str:
    """Extract only final business assistant text from a Responses payload.

    Preference order preserves full raw items in archival storage while keeping
    pre-tool chatter and `commentary` messages out of business output:
    1) `phase == "final_answer"` messages; 2) exclude `phase == "commentary"`;
    3) when tool calls exist with post-tool output, only messages after the
    last tool call; otherwise top-level `output_text` when `output` lacks entries.
    """
    if not isinstance(data, dict):
        return ""
    output = data.get("output")
    if not isinstance(output, list):
        return data["output_text"] if isinstance(data.get("output_text"), str) else ""

    last_tool_idx = -1
    post_tool_refusal = False
    entries: list[tuple[int, str | None, str]] = []
    for idx, item in enumerate(output):
        if isinstance(item, dict) and item.get("type") in _TOOL_CALL_ITEM_TYPES:
            last_tool_idx = idx
            continue
        text, has_refusal = _responses_item_text_and_refusal(item)
        phase = item.get("phase") if isinstance(item, dict) and isinstance(item.get("phase"), str) else None
        if has_refusal and last_tool_idx >= 0 and phase != "commentary":
            post_tool_refusal = True
        if text:
            entries.append((idx, phase, text))

    if not entries:
        return "" if post_tool_refusal else (data["output_text"] if isinstance(data.get("output_text"), str) else "")

    final_phase = [text for _, phase, text in entries if phase == "final_answer"]
    if final_phase:
        return "\n".join(final_phase)

    non_commentary = [(idx, text) for idx, phase, text in entries if phase != "commentary"]
    if not non_commentary:
        return ""

    if last_tool_idx >= 0:
        post_tool = [text for idx, text in non_commentary if idx > last_tool_idx]
        if post_tool:
            return "\n".join(post_tool)
        if post_tool_refusal:
            return ""

    return "\n".join(text for _, text in non_commentary)


def extract_responses_request_tools(
    snapshot: dict[str, Any] | None,
    *,
    payload: dict[str, Any] | None = None,
) -> list[Any]:
    """Return the frozen Responses `tools` list for completion outcome qualification."""
    if isinstance(payload, dict):
        tools = payload.get("tools")
        return list(tools) if isinstance(tools, list) else []
    if not isinstance(snapshot, dict):
        return []
    head = snapshot.get("normalized_head")
    if isinstance(head, dict) and "tools" in head:
        tools = head.get("tools")
        return list(tools) if isinstance(tools, list) else []
    if isinstance(snapshot.get("tools"), list):
        return list(snapshot["tools"])
    from app.core.idempotency import CANONICAL_REQUEST_VERSIONS
    if str(snapshot.get("schema_version") or "") not in CANONICAL_REQUEST_VERSIONS:
        provider_payload = snapshot.get("provider_payload")
        if isinstance(provider_payload, dict) and isinstance(provider_payload.get("tools"), list):
            return list(provider_payload["tools"])
    return []


def responses_output_types(data: Any, *, limit: int = 16) -> list[str]:
    """Return structural `output[].type` labels without business content."""
    output = data.get("output") if isinstance(data, dict) else None
    if not isinstance(output, list):
        return []
    return [
        str(item.get("type") or "<unknown>") if isinstance(item, dict) else f"<{type(item).__name__}>"
        for item in output[:limit]
    ]


def describe_responses_outcome_failure(data: Any, outcome: dict[str, Any]) -> str:
    """Format a safe structural diagnostic summary for Responses completion failures."""
    output_types = responses_output_types(data)
    return (
        "Archived Responses result is not a completed business turn "
        f"(completion={outcome.get('completion')}, status={outcome.get('status')}, "
        f"pending_client_tool={outcome.get('pending_client_tool')}, "
        f"refusal={outcome.get('refusal')}, reason={outcome.get('reason')}, "
        f"output_types={output_types})"
    )


def observe_responses_outcome(data, *, request_tools=None):
    """Use native Responses facts for inference, probe qualification and commit recovery."""
    if not isinstance(data, dict):
        return {"completion": "unknown", "status": None, "reason": "invalid_response_object",
                "pending_client_tool": False, "refusal": False}
    status_value = data.get("status")
    status = status_value if isinstance(status_value, str) else None
    details = data.get("incomplete_details")
    reason = details.get("reason") if isinstance(details, dict) else None
    if data.get("error") or status in {"incomplete", "failed", "cancelled"}:
        completion = "failed"
    elif status == "completed" and isinstance(data.get("output"), list):
        completion = "completed"
    else:
        completion = "unknown"
    output = data.get("output") if isinstance(data.get("output"), list) else []

    if isinstance(request_tools, (list, tuple)):
        tools_known, declared_tools = True, list(request_tools)
    elif isinstance(data.get("tools"), list):
        tools_known, declared_tools = True, list(data["tools"])
    else:
        tools_known, declared_tools = False, []

    function_outputs, custom_outputs, approval_responses = _resolved_tool_outputs(output)
    pending_client_tool = False
    for idx, item in enumerate(output):
        if not isinstance(item, dict):
            continue
        item_type = item.get("type")
        if item_type == "function_call":
            call_id = item.get("call_id")
            if not (isinstance(call_id, str) and call_id and call_id in function_outputs):
                pending_client_tool = True
                break
        elif item_type == "mcp_approval_request":
            approval_id = item.get("id") or item.get("call_id")
            if not (isinstance(approval_id, str) and approval_id and approval_id in approval_responses):
                pending_client_tool = True
                break
        elif item_type == "custom_tool_call":
            call_id = item.get("call_id")
            if isinstance(call_id, str) and call_id and call_id in custom_outputs:
                continue
            if (
                not tools_known
                or _is_declared_custom_tool(declared_tools, item.get("name"))
                or item.get("status") not in {None, "completed"}
                or not _has_completed_assistant_output(output[idx + 1:])
            ):
                pending_client_tool = True
                break

    return {
        "completion": completion, "status": status, "reason": reason,
        "pending_client_tool": pending_client_tool,
        "refusal": any(isinstance(part, dict) and part.get("type") == "refusal"
                       for item in output if isinstance(item, dict)
                       for part in (item.get("content") if isinstance(item.get("content"), list) else [])),
    }
