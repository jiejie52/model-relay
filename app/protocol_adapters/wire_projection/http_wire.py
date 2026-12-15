from __future__ import annotations

import asyncio
import codecs
import gzip
import json
import logging
import time
import zlib
from typing import Any
from urllib.parse import urlsplit

import httpx

from app.observability import error as log_error
from app.observability.response_capture import (
    attach_response_evidence,
    capture_response,
    current_response_capture,
)
from app.protocol_adapters.base import ProviderHTTPError


logger = logging.getLogger("model-relay-upstream")


async def _record_stream_interruption(
    response,
    partial: bytes,
    *,
    total: int,
    exc: BaseException,
    log_context: dict[str, Any] | None = None,
) -> None:
    diagnostics = await capture_response(response, partial, complete=False)
    attach_response_evidence(exc, diagnostics)
    headers = getattr(response, "headers", {}) or {}
    request = getattr(response, "request", None)
    method = getattr(request, "method", None)
    url = str(getattr(request, "url", "") or "")
    parsed = urlsplit(url) if url else None
    upstream_request_id = None
    for key in ("x-request-id", "request-id", "x-goog-request-id", "x-moonshot-request-id"):
        value = headers.get(key)
        if value:
            upstream_request_id = str(value)
            break
    fields: dict[str, Any] = {
        "phase": "response_stream_read",
        "http_status": getattr(response, "status_code", None),
        "bytes_received": total,
        "content_length": headers.get("content-length"),
        "upstream_request_id": upstream_request_id,
        "method": method,
        "upstream_host": parsed.hostname if parsed else None,
        "upstream_path": parsed.path if parsed else None,
        "stream_interrupted": True,
        "failure_class": "upstream_transport",
        "exception_type": type(exc).__name__,
    }
    fields.update(log_context or {})
    log_error(logger, "upstream_stream_interrupted", exc_info=True, **fields)
    try:
        setattr(exc, "stream_interrupted", True)
        setattr(exc, "bytes_received", total)
        if getattr(exc, "status_code", None) is None:
            setattr(exc, "status_code", getattr(response, "status_code", None))
    except Exception:
        pass


async def read_raw_response(response, *, log_context: dict[str, Any] | None = None) -> bytes:
    """Read a provider response body and make mid-stream disconnects explicit.

    Normal successful chunks are deliberately not logged.  If the provider
    closes/resets the stream after headers were received, the log records the
    response status and number of bytes already received before re-raising the
    original exception so the Raw Error path remains authoritative.
    """

    chunks: list[bytes] = []
    total = 0
    try:
        async for chunk in response.aiter_raw():
            total += len(chunk)
            chunks.append(chunk)
    except (Exception, asyncio.CancelledError) as exc:
        await _record_stream_interruption(
            response, b"".join(chunks), total=total, exc=exc, log_context=log_context
        )
        raise
    raw = b"".join(chunks)
    await capture_response(response, raw, complete=True)
    return raw


class ClaudeSSEAggregator:
    """Incrementally aggregate Anthropic Messages SSE events into a complete Message dict."""

    def __init__(self) -> None:
        self.message: dict[str, Any] = {"type": "message", "role": "assistant", "content": [], "usage": {}}
        self._blocks: dict[int, dict[str, Any]] = {}
        self._text_bufs: dict[int, list[str]] = {}
        self._think_bufs: dict[int, list[str]] = {}
        self._sig_bufs: dict[int, list[str]] = {}
        self._json_bufs: dict[int, list[str]] = {}
        self.complete = False
        self.events_received = 0

    def _finalize_block(self, idx: int) -> None:
        block = self._blocks.get(idx)
        if block is None:
            return
        if idx in self._text_bufs:
            block["text"] = "".join(self._text_bufs.pop(idx))
        if idx in self._think_bufs:
            block["thinking"] = "".join(self._think_bufs.pop(idx))
        if idx in self._sig_bufs:
            sig = "".join(self._sig_bufs.pop(idx))
            if sig:
                block["signature"] = sig
        if idx in self._json_bufs:
            raw_json = "".join(self._json_bufs.pop(idx)).strip()
            if raw_json:
                block["input"] = json.loads(raw_json)

    def feed_event(self, event_type: str, payload: dict[str, Any]) -> None:
        self.events_received += 1
        etype = event_type or str(payload.get("type") or "")
        if etype == "ping":
            return
        if etype == "error":
            err = payload.get("error") if isinstance(payload.get("error"), dict) else payload
            msg = err.get("message") if isinstance(err, dict) else None
            raise ProviderHTTPError(
                502,
                json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8"),
                f"Upstream SSE error: {msg or err}",
                content_type="application/json",
            )
        if etype == "message_start":
            msg = payload.get("message")
            if isinstance(msg, dict):
                for key in ("id", "type", "role", "model", "stop_reason", "stop_sequence"):
                    if key in msg:
                        self.message[key] = msg[key]
                if isinstance(msg.get("usage"), dict):
                    self.message["usage"].update(
                        {k: v for k, v in msg["usage"].items() if v is not None}
                    )
        elif etype == "content_block_start":
            idx = int(payload.get("index", len(self._blocks)))
            block = dict(payload.get("content_block") or {})
            self._blocks[idx] = block
            btype = block.get("type")
            if btype == "text":
                self._text_bufs[idx] = [str(block.get("text") or "")]
            elif btype == "thinking":
                self._think_bufs[idx] = [str(block.get("thinking") or "")]
                if block.get("signature"):
                    self._sig_bufs[idx] = [str(block["signature"])]
            elif btype == "tool_use":
                self._json_bufs[idx] = []
        elif etype == "content_block_delta":
            idx = int(payload.get("index", 0))
            delta = payload.get("delta") if isinstance(payload.get("delta"), dict) else {}
            dtype = str(delta.get("type") or "")
            if idx not in self._blocks:
                inferred_type = "thinking" if dtype in {"thinking_delta", "signature_delta"} else "text"
                self._blocks[idx] = {"type": inferred_type}
            if dtype == "text_delta":
                self._text_bufs.setdefault(idx, []).append(str(delta.get("text") or ""))
            elif dtype == "thinking_delta":
                self._think_bufs.setdefault(idx, []).append(str(delta.get("thinking") or ""))
            elif dtype == "signature_delta":
                self._sig_bufs.setdefault(idx, []).append(str(delta.get("signature") or ""))
            elif dtype == "input_json_delta":
                self._json_bufs.setdefault(idx, []).append(str(delta.get("partial_json") or ""))
        elif etype == "content_block_stop":
            idx = int(payload.get("index", 0))
            self._finalize_block(idx)
        elif etype == "message_delta":
            delta = payload.get("delta")
            if isinstance(delta, dict):
                for key in ("stop_reason", "stop_sequence"):
                    if key in delta:
                        self.message[key] = delta[key]
            usage = payload.get("usage")
            if isinstance(usage, dict):
                self.message["usage"].update({k: v for k, v in usage.items() if v is not None})
        elif etype == "message_stop":
            self.complete = True

    def build_message(self) -> dict[str, Any]:
        if not self.complete:
            raise httpx.RemoteProtocolError("Claude Messages SSE ended before message_stop")
        for idx in sorted(self._blocks):
            self._finalize_block(idx)
        self.message["content"] = [self._blocks[idx] for idx in sorted(self._blocks)]
        return self.message


def _dispatch_sse_block(aggregator: ClaudeSSEAggregator, event_name: str, data_lines: list[str]) -> None:
    if not data_lines:
        return
    raw_data = "\n".join(data_lines).strip()
    if not raw_data or raw_data == "[DONE]":
        return
    payload = json.loads(raw_data)
    if isinstance(payload, dict):
        aggregator.feed_event(event_name, payload)


async def read_claude_sse_response(
    response,
    *,
    log_context: dict[str, Any] | None = None,
) -> tuple[dict[str, Any], bytes]:
    """Read an Anthropic Messages response, aggregating SSE streams fail-closed into Message JSON."""
    headers = dict(getattr(response, "headers", {}) or {})
    status = int(getattr(response, "status_code", 0) or 0)
    content_type = str(_header_value(headers, "content-type") or "").lower()
    if not (200 <= status < 300) or "text/event-stream" not in content_type:
        raw = await read_raw_response(response, log_context=log_context)
        return headers, raw

    aggregator = ClaudeSSEAggregator()
    decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
    diagnostics = current_response_capture()
    partial_chunks: list[bytes] = []
    sse_bytes_total = 0
    pending_text = ""
    event_name = ""
    data_lines: list[str] = []

    def _consume_line(line: str) -> None:
        nonlocal event_name
        if line.endswith("\r"):
            line = line[:-1]
        if line == "":
            _dispatch_sse_block(aggregator, event_name, data_lines)
            event_name = ""
            data_lines.clear()
            return
        if line.startswith(":"):
            return
        if line.startswith("event:"):
            val = line[6:]
            event_name = val[1:] if val.startswith(" ") else val
        elif line.startswith("data:"):
            val = line[5:]
            data_lines.append(val[1:] if val.startswith(" ") else val)

    try:
        chunk_iter = response.aiter_bytes() if hasattr(response, "aiter_bytes") else response.aiter_raw()
        async for chunk in chunk_iter:
            sse_bytes_total += len(chunk)
            partial_chunks.append(chunk)
            pending_text += decoder.decode(chunk, final=False)
            while "\n" in pending_text:
                line, pending_text = pending_text.split("\n", 1)
                _consume_line(line)
            if diagnostics is not None:
                diagnostics["phase"] = "response_stream_read"
                diagnostics["bytes_received"] = sse_bytes_total
                diagnostics["stream_events_received"] = aggregator.events_received
                if diagnostics.get("_started") is not None:
                    diagnostics["elapsed_ms"] = round((time.monotonic() - diagnostics["_started"]) * 1000)

        pending_text += decoder.decode(b"", final=True)
        if pending_text:
            for line in pending_text.split("\n"):
                _consume_line(line)
        _dispatch_sse_block(aggregator, event_name, data_lines)
        message = aggregator.build_message()
    except (Exception, asyncio.CancelledError) as exc:
        await _record_stream_interruption(
            response, b"".join(partial_chunks), total=sse_bytes_total, exc=exc, log_context=log_context
        )
        raise

    partial_chunks.clear()
    raw = json.dumps(message, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    if diagnostics is not None:
        diagnostics["wire_stream_mode"] = "sse_aggregated"
        diagnostics["wire_sse_bytes"] = sse_bytes_total
        diagnostics["stream_events_received"] = aggregator.events_received
    await capture_response(response, raw, complete=True)
    cleaned_headers = {k: v for k, v in headers.items() if str(k).lower() != "content-encoding"}
    return cleaned_headers, raw


async def _post_json_dispatch(
    client: Any,
    url: str,
    *,
    headers: dict[str, str],
    payload_box: list[dict[str, Any]],
    log_context: dict[str, Any] | None = None,
    claude_sse: bool = False,
) -> tuple[int, dict[str, Any], bytes]:
    """Send a JSON POST payload without holding duplicate body copies across layers."""
    from app.core.context_codec import encode_json_buffer
    from app.observability.http_wire_logger import WireLoggingAsyncTransport

    transport = getattr(client, "_transport", None)
    request = None
    if isinstance(transport, WireLoggingAsyncTransport):
        request = client.build_request(
            "POST",
            url,
            headers=headers,
            content=b"",
            extensions={"_relay_native_payload_box": payload_box},
        )
    elif isinstance(transport, httpx.AsyncBaseTransport):
        payload = payload_box.pop()
        wire_buf = encode_json_buffer(payload, sort_keys=False)
        payload = None
        body = bytes(wire_buf)
        del wire_buf
        request = client.build_request("POST", url, headers=headers, content=body)
        del body

    async def _consume(response) -> tuple[int, dict[str, Any], bytes]:
        if claude_sse:
            resp_headers, raw = await read_claude_sse_response(response, log_context=log_context)
            return response.status_code, resp_headers, raw
        raw = await read_raw_response(response, log_context=log_context)
        return response.status_code, dict(getattr(response, "headers", {}) or {}), raw

    if request is not None:
        response = await client.send(request=request, stream=True)
        request = None
        try:
            return await _consume(response)
        finally:
            await response.aclose()

    payload = payload_box.pop()

    if hasattr(client, "stream"):
        async with client.stream("POST", url, headers=headers, json=payload) as response:
            payload = None
            return await _consume(response)

    response = await client.post(url, headers=headers, json=payload)
    payload = None
    raw = await response.aread()
    return response.status_code, dict(getattr(response, "headers", {}) or {}), raw


async def post_json_and_read_raw(
    client: Any,
    url: str,
    *,
    headers: dict[str, str],
    payload_box: list[dict[str, Any]],
    log_context: dict[str, Any] | None = None,
) -> tuple[int, dict[str, Any], bytes]:
    """Send a JSON POST payload without holding duplicate body copies across layers."""
    return await _post_json_dispatch(
        client,
        url,
        headers=headers,
        payload_box=payload_box,
        log_context=log_context,
        claude_sse=False,
    )


async def post_json_and_read_claude_sse(
    client: Any,
    url: str,
    *,
    headers: dict[str, str],
    payload_box: list[dict[str, Any]],
    log_context: dict[str, Any] | None = None,
) -> tuple[int, dict[str, Any], bytes]:
    """Send a JSON POST payload and aggregate Anthropic SSE (or fall back to raw JSON)."""
    return await _post_json_dispatch(
        client,
        url,
        headers=headers,
        payload_box=payload_box,
        log_context=log_context,
        claude_sse=True,
    )


def decode_entity(raw: bytes, content_encoding: str | None) -> bytes:
    encoding = str(content_encoding or "").strip().lower()
    if not encoding or encoding == "identity":
        return raw
    if encoding == "gzip":
        return gzip.decompress(raw)
    if encoding == "deflate":
        try:
            return zlib.decompress(raw)
        except zlib.error:
            return zlib.decompress(raw, -zlib.MAX_WBITS)
    # We request identity, so an unexpected encoding is intentionally not
    # guessed. The raw bytes remain available to the Error channel.
    raise ValueError(f"Unsupported Content-Encoding from provider: {encoding}")


def _header_value(headers: dict[str, Any] | None, name: str) -> str | None:
    if not headers:
        return None
    target = name.lower()
    for key, value in headers.items():
        if str(key).lower() == target and value is not None:
            text = str(value).strip()
            return text or None
    return None


def _header_bool(headers: dict[str, Any] | None, name: str) -> bool | None:
    value = _header_value(headers, name)
    if value is None:
        return None
    lowered = value.lower()
    if lowered in {"1", "true", "yes", "on"}:
        return True
    if lowered in {"0", "false", "no", "off"}:
        return False
    return None


def observed_response_facts(
    response_headers: dict[str, Any] | None,
    *,
    body_model: str | None,
    channel_id: str | None,
    protocol: str,
    evidence_headers: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Return upstream facts without changing Relay execution identity.

    For AIHubMix, gateway routing/fallback headers are authoritative when
    present. The response body model remains separately visible for diagnosis.
    Other channels simply report the response body model.
    """

    body_value = str(body_model).strip() if body_model else None
    observed: dict[str, Any] = {
        "actual_model": body_value,
        "response_model": body_value,
        "protocol": protocol,
        "channel_id": channel_id,
    }
    # Only the frozen, certified protocol profile defines extra evidence fields.
    # These are observations; authorization is checked by the execution plane.
    for fact, header in (evidence_headers or {}).items():
        if fact in {"paid_fallback", "native_constraint_enforced", "protocol_downgraded", "provider_fallback", "json_repaired", "thinking_parameter_stripped", "thinking_degraded"}:
            value = _header_bool(response_headers, header)
        elif fact == "billing_tier":
            value = _header_value(response_headers, header)
            value = value.lower() if value and value.lower() in {"free", "paid"} else None
        elif fact in {"actual_model", "effective_thinking_mode"}: value = _header_value(response_headers, header)
        else:
            continue
        if value is not None: observed[fact] = value
    if evidence_headers is None:
        from app.compatibility.response_evidence import legacy_response_facts
        return legacy_response_facts(response_headers, channel_id, observed)
    return observed
