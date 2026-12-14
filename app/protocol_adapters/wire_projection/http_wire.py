from __future__ import annotations

import asyncio
import gzip
import logging
import zlib
from typing import Any
from urllib.parse import urlsplit

import httpx

from app.observability import error as log_error
from app.observability.response_capture import capture_response, attach_response_evidence


logger = logging.getLogger("model-relay-upstream")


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
        diagnostics = await capture_response(response, b"".join(chunks), complete=False)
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
        raise
    raw = b"".join(chunks)
    await capture_response(response, raw, complete=True)
    return raw


async def post_json_and_read_raw(
    client: Any,
    url: str,
    *,
    headers: dict[str, str],
    payload_box: list[dict[str, Any]],
    log_context: dict[str, Any] | None = None,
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

    if request is not None:
        response = await client.send(request=request, stream=True)
        request = None
        try:
            raw = await read_raw_response(response, log_context=log_context)
            return response.status_code, dict(getattr(response, "headers", {}) or {}), raw
        finally:
            await response.aclose()

    payload = payload_box.pop()

    if hasattr(client, "stream"):
        async with client.stream("POST", url, headers=headers, json=payload) as response:
            payload = None
            raw = await read_raw_response(response, log_context=log_context)
            return response.status_code, dict(getattr(response, "headers", {}) or {}), raw

    response = await client.post(url, headers=headers, json=payload)
    payload = None
    raw = await response.aread()
    return response.status_code, dict(getattr(response, "headers", {}) or {}), raw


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
