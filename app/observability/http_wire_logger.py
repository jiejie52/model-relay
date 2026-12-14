"""Provider HTTP boundary: affinity, exact entity observations, and opt-in diagnostics."""
from __future__ import annotations

import asyncio
import time
import fnmatch
import hashlib
import inspect
import json
import logging
import os
import tempfile
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path
from typing import Any

import httpx

from app.core.cache_fingerprint import compute_lcp_diff, physical_chain
from app.core.context_codec import encode_json_buffer, normalize_native_payload, serialize_wire_buffer
from app.materials.resolver import clear_current_prefetched_bytes
from app.observability import info as log_info, warning as log_warning
from app.observability.response_capture import (current_response_capture, attach_response_evidence, safe_response_headers)

logger = logging.getLogger("relay.http.wire")
_current: ContextVar[dict[str, Any] | None] = ContextVar("relay_wire_context", default=None)
_WIRE_LOG_DIRECTORY = "/tmp/relay-http-wire"
_WIRE_LOG_MAX_BODY_BYTES = 262144
_ROUTER_HEADERS = (
    "x-aihubmix-request-id", "x-aihubmix-router-sticky", "x-aihubmix-router-resolved-model",
    "x-aihubmix-router-fallback", "x-aihubmix-router-reason",
)
SENSITIVE_QUERY_KEYS={'key','api_key','apikey','access_token','sig','signature','token','upload_id','x-goog-signature','x-goog-credential','x-amz-signature','x-amz-credential'}

def sanitize_wire_url(raw_url, *, drop_query=False):
    from urllib.parse import urlsplit,urlunsplit,parse_qsl,urlencode
    parts=urlsplit(str(raw_url))
    host=parts.hostname or ''
    if ':' in host:host='['+host+']'
    if parts.port:host+=':'+str(parts.port)
    query='' if drop_query else urlencode([(k,'[redacted]' if k.lower() in SENSITIVE_QUERY_KEYS else v) for k,v in parse_qsl(parts.query,keep_blank_values=True)])
    return urlunsplit((parts.scheme,host,parts.path,query,''))


@contextmanager
def wire_context(context: dict[str, Any]):
    token = _current.set(context)
    try:
        yield
    finally:
        _current.reset(token)


def affinity_hint() -> str | None:
    return (_current.get() or {}).get("affinity_token")


def normalization_active() -> bool:
    return (_current.get() or {}).get("normalize") is True


def wire_phase() -> str | None:
    return (_current.get() or {}).get("phase")


def request_content_length(request: httpx.Request) -> int | None:
    """Return non-negative Content-Length from request headers when present."""
    raw = request.headers.get("content-length")
    if raw is None:
        return None
    try:
        value = int(raw)
    except (TypeError, ValueError):
        return None
    return value if value >= 0 else None


def _model_patterns(settings: Any) -> tuple[str, ...]:
    raw = str(getattr(settings, "relay_http_wire_log_providers", "") or "")
    return tuple(item.strip().casefold() for item in raw.split(",") if item.strip())


def wire_logging_enabled_for_context(settings: Any, context: dict[str, Any] | None) -> bool:
    model = str((context or {}).get("model") or "").strip().casefold()
    if not model:
        return False
    return any(fnmatch.fnmatchcase(model, pattern) for pattern in _model_patterns(settings))


def _headers(headers: httpx.Headers) -> list[tuple[str, str]]:
    entries = []
    for name, value in headers.multi_items():
        if (
            name in {"authorization", "proxy-authorization", "cookie", "set-cookie", "location"}
            or any(word in name for word in ("api-key", "apikey", "token", "secret", "upload-url"))
        ):
            value = "[redacted]"
        entries.append((name, value))
    return entries


class WireLoggingAsyncTransport(httpx.AsyncBaseTransport):
    def __init__(self, wrapped: httpx.AsyncBaseTransport, settings: Any, provider: str):
        self.wrapped = wrapped
        self.settings = settings
        self.provider = provider
        self._full_audit_authorized = full_body_audit_enabled(settings)
        self._full_audit_expiry_warned = False
        if getattr(settings, "http_wire_body_audit_mode", "redacted_structure") == "full_hex_debug":
            log_warning(logger, "wire_full_hex_debug_window", active=self._full_audit_authorized,
                expires_at=getattr(settings, "http_wire_full_debug_until", None))


    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        ctx = _current.get() or {}
        affinity = ctx.get("affinity_token")
        if affinity and request.url.host in (ctx.get("affinity_hosts") or ()):
            request.headers[ctx["affinity_header"]] = affinity
            if ctx.get("secondary_affinity_header"):
                request.headers[ctx["secondary_affinity_header"]] = affinity

        if ctx.get("phase") == "inference":
            clear_current_prefetched_bytes()

        enabled = wire_logging_enabled_for_context(self.settings, ctx)
        body = None
        payload_box = request.extensions.pop("_relay_native_payload_box", None)
        if isinstance(payload_box, list) and payload_box and isinstance(payload_box[-1], dict):
            method, url, headers, extensions = request.method, request.url, request.headers, request.extensions
            request = None
            body = self._encode_payload(payload_box, ctx, normalize=bool(ctx.get("normalize")))
            headers.pop("transfer-encoding", None)
            headers["content-length"] = str(len(body))
            request = httpx.Request(method, url, headers=headers, content=body, extensions=extensions)
        elif ctx.get("normalize") and "application/json" in request.headers.get("content-type", ""):
            body = await request.aread()
            try:
                parsed = json.loads(body)
            except (ValueError, UnicodeError):
                parsed = None
            if isinstance(parsed, dict):
                method, url, headers, extensions = request.method, request.url, request.headers, request.extensions
                body = None
                request = None
                fallback_box = [parsed]
                del parsed
                body = self._encode_payload(fallback_box, ctx, normalize=True)
                headers.pop("transfer-encoding", None)
                headers["content-length"] = str(len(body))
                request = httpx.Request(method, url, headers=headers, content=body, extensions=extensions)
        if enabled:
            # Provider JSON requests are replayable byte streams. Avoid consuming streaming file uploads.
            if body is None and isinstance(request.stream, httpx.ByteStream):
                body = await request.aread()
            self._emit("outbound", request, request.headers, body, ctx)
        body = None
        diagnostics = current_response_capture() if ctx.get("phase") == "inference" else None
        trace = None
        if enabled or diagnostics is not None:
            # HTTPX/httpcore emit these before a response is available. Do not
            # log trace arguments: they may contain addresses or TLS details.
            trace = {"observed": False, "tcp_connect_started": False, "tls_handshake_started": False,
                     "tcp_connect_completed": False, "tls_handshake_completed": False}
            if diagnostics is not None:
                request_body_bytes = request_content_length(request)
                diagnostics.update(
                    phase="transport_prepare",
                    response_headers_received=False,
                    bytes_received=0,
                    body_complete=False,
                    request_body_bytes_written=0,
                    request_body_chunks_written=0,
                    in_flight_chunk_bytes=0,
                    **({"request_body_bytes": request_body_bytes} if request_body_bytes is not None else {}),
                )
            previous_trace = request.extensions.get("trace")

            async def trace_connection(name, info):
                trace["observed"] = True
                if name == "connection.connect_tcp.started":
                    trace["tcp_connect_started"] = True
                elif name == "connection.start_tls.started":
                    trace["tls_handshake_started"] = True
                elif name == "connection.connect_tcp.complete":
                    trace["tcp_connect_completed"] = True
                elif name == "connection.start_tls.complete":
                    trace["tls_handshake_completed"] = True
                elif name.endswith(".failed"):
                    trace.setdefault("failed_transport_event", name)
                trace["last_transport_event"] = name
                if diagnostics is not None:
                    diagnostics.update(trace)
                    if name.endswith(".started"):
                        phases = {"connect_tcp": "tcp_connect", "start_tls": "tls_handshake",
                                  "send_request_headers": "request_headers_send",
                                  "send_request_body": "request_body_send",
                                  "receive_response_headers": "waiting_response_headers"}
                        event = name.rsplit(".", 2)[-2]
                        if event in phases:
                            diagnostics["phase"] = phases[event]
                    if diagnostics.get("_started") is not None:
                        diagnostics["elapsed_ms"] = round((time.monotonic() - diagnostics["_started"]) * 1000)
                if previous_trace is not None:
                    result = previous_trace(name, info)
                    if inspect.isawaitable(result):
                        await result

            request.extensions["trace"] = trace_connection
        response = None
        error_type = None
        try:
            response = await self.wrapped.handle_async_request(request)
        except (Exception, asyncio.CancelledError) as exc:
            error_type = type(exc).__name__
            if diagnostics is not None:
                diagnostics["transport_exception_type"] = error_type
                if diagnostics.get("_started") is not None:
                    diagnostics["elapsed_ms"] = round((time.monotonic() - diagnostics["_started"]) * 1000)
                attach_response_evidence(exc, diagnostics)
            raise
        finally:
            if trace is not None and enabled:
                self._emit_connection_diagnostic(request, response, ctx, trace, error_type)
        if diagnostics is not None:
            diagnostics.update(phase="response_headers_received", response_headers_received=True,
                               http_status=response.status_code, response_headers=safe_response_headers(response.headers))
        if ctx.get("phase") == "inference":
            ctx["route_observation"] = {name: response.headers[name] for name in _ROUTER_HEADERS if name in response.headers}
        if enabled:
            self._emit("inbound_headers", request, response.headers, None, ctx, response.status_code)
            if not response.is_stream_consumed:
                response.stream = _ResponseCapture(response.stream, self, request, response, ctx)
        return response

    def _emit_connection_diagnostic(self, request, response, ctx, trace, error_type):
        try:
            from app.runtime.connection_scope import current_client
            connection = current_client()
            log_info(
                logger, "provider_http_connection",
                request_id=ctx.get("request_id"), session_id=ctx.get("session_id"),
                connection_id=getattr(connection, "connection_id", None),
                provider=self.provider, model=ctx.get("model"),
                phase=ctx.get("phase"), process_id=os.getpid(),
                host=request.url.host, http_version=response.http_version if response else None,
                trace_observed=trace["observed"],
                tcp_connect_started=trace["tcp_connect_started"] if trace["observed"] else None,
                tls_handshake_started=trace["tls_handshake_started"] if trace["observed"] else None,
                tcp_connect_completed=trace["tcp_connect_completed"] if trace["observed"] else None,
                tls_handshake_completed=trace["tls_handshake_completed"] if trace["observed"] else None,
                last_transport_event=trace.get("last_transport_event"),
                response_headers_received=response is not None,
                error_type=error_type,
            )
        except Exception as exc:
            log_warning(logger, "provider_http_connection_logging_failed", error_type=type(exc).__name__)

    def _emit(self, direction: str, request: httpx.Request, headers: httpx.Headers,
              body: bytes | None, ctx: dict[str, Any], status: int | None = None,
              *, complete: bool = True, dump_path: str | None = None,
              digest: str | None = None, size: int | None = None,
              head: bytes | None = None, tail: bytes | None = None) -> None:
        try:
            limit = _WIRE_LOG_MAX_BODY_BYTES
            facts: dict[str, Any] = {}
            full_audit = self._full_audit_authorized and full_body_audit_enabled(self.settings)
            if self._full_audit_authorized and not full_audit and not self._full_audit_expiry_warned:
                self._full_audit_expiry_warned = True
                log_warning(logger, "wire_full_hex_debug_expired", effective_mode="redacted_structure")
            if body is not None:
                facts = {"body_sha256": hashlib.sha256(body).hexdigest(), "body_bytes": len(body)}
                if not full_audit:
                    facts["body_structure"] = redacted_body_structure(body)
                elif len(body) <= limit:
                    facts["body_hex"] = body.hex()
                else:
                    fd, dump_path = _open_dump()
                    with os.fdopen(fd, "wb") as target:
                        target.write(body)
                    facts["body_head_hex"] = body[:256].hex()
                    facts["body_tail_hex"] = body[-256:].hex()
            if digest is not None:
                facts.update(body_sha256=digest, body_bytes=size)
            if full_audit and dump_path and head is not None and tail is not None:
                facts.update(body_head_hex=head.hex(), body_tail_hex=tail.hex())
            if not full_audit and dump_path:
                Path(dump_path).unlink(missing_ok=True)
                dump_path = None
            facts["body_audit_mode"] = "full_hex_debug" if full_audit else "redacted_structure"
            log_info(logger, "provider_http_wire", direction=direction, method=request.method,
                     url=sanitize_wire_url(request.url,drop_query=True),
                     headers=_headers(headers),
                     status=status, body_complete=complete, wire_dump_path=dump_path,
                     request_id=ctx.get("request_id"), session_id=ctx.get("session_id"),
                     provider=self.provider, channel=ctx.get("channel"), model=ctx.get("model"),
                     phase=ctx.get("phase"), **(ctx.get("prefix_diff") or {}), **facts)
        except Exception as exc:
            log_warning(logger, "provider_http_wire_logging_failed", error_type=type(exc).__name__)

    @staticmethod
    def _encode_payload(payload_box: list[dict[str, Any]], ctx: dict[str, Any], *, normalize: bool) -> bytes:
        """Stagger fingerprint calculation and UTF-8 wire serialization to avoid peak duplication."""
        payload = payload_box.pop()
        if not normalize:
            wire_buf = encode_json_buffer(payload, sort_keys=False)
            payload = None
            body = bytes(wire_buf)
            del wire_buf
            return body
        normalized = normalize_native_payload(
            payload,
            unordered_tools=ctx.get("unordered_tools") is True,
            response_schemas=int(ctx.get("fingerprint_version") or 1) >= 2,
        )
        payload = None
        if ctx.get("phase") == "inference":
            chain = physical_chain(
                normalized,
                scope=ctx["scope"],
                version=int(ctx.get("fingerprint_version") or 1),
                material_identities=ctx.get("material_identities"),
            )
            ctx["physical_chain"] = chain
            ctx["prefix_diff"] = compute_lcp_diff(ctx.get("previous_chain") or [], chain)
            del chain
        # Native Gemini requires its system field to lead the top level.
        # Nested objects and every other top-level field remain canonical.
        wire_buf = serialize_wire_buffer(normalized, system_instruction_first=True)
        normalized = None
        if ctx.get("phase") == "inference":
            ctx["payload_sha256"] = hashlib.sha256(wire_buf).hexdigest()
            if (
                int(ctx.get("fingerprint_version") or 1) < 2
                and ctx.get("previous_semantic_fingerprint")
                and ctx["previous_semantic_fingerprint"] == ctx.get("semantic_fingerprint")
                and ctx["prefix_diff"]["first_divergence_index"] is not None
            ):
                ctx["prefix_diff"]["divergence_reason"] = "wire_projection_changed"
        body = bytes(wire_buf)
        del wire_buf
        return body

    async def aclose(self) -> None:
        await self.wrapped.aclose()


def _open_dump() -> tuple[int, str]:
    Path(_WIRE_LOG_DIRECTORY).mkdir(mode=0o700, parents=True, exist_ok=True)
    return tempfile.mkstemp(prefix="wire-", suffix=".bin", dir=_WIRE_LOG_DIRECTORY)


def full_body_audit_enabled(settings):
    if getattr(settings, "http_wire_body_audit_mode", "redacted_structure") != "full_hex_debug":
        return False
    from datetime import datetime, timezone
    try:
        deadline = datetime.fromisoformat(str(getattr(settings, "http_wire_full_debug_until", "")).replace("Z", "+00:00"))
        seconds = (deadline - datetime.now(timezone.utc)).total_seconds()
        return 0 < seconds <= 3600
    except (ValueError, TypeError):
        return False


def redacted_body_structure(body):
    def walk(value):
        if isinstance(value, dict):
            return {k: (v if k == "role" and v in ("user", "model", "assistant", "system", "tool") else walk(v))
                    for k, v in value.items()}
        if isinstance(value, list):
            return [walk(v) for v in value]
        raw = value.encode() if isinstance(value, str) else json.dumps(value).encode()
        return {"type": type(value).__name__, "bytes": len(raw), "sha256": hashlib.sha256(raw).hexdigest()}
    try:
        return walk(json.loads(body))
    except (ValueError, UnicodeError):
        return {"kind": "opaque", "bytes": len(body), "sha256": hashlib.sha256(body).hexdigest()}


class _ResponseCapture(httpx.AsyncByteStream):
    def __init__(self, inner, transport, request, response, ctx):
        self.inner, self.transport, self.request, self.response, self.ctx = inner, transport, request, response, ctx

    async def __aiter__(self):
        buffer = bytearray()
        digest = hashlib.sha256()
        size = 0
        head, tail = b"", b""
        target = None
        path = None
        capture = True
        complete = False
        full_audit = self.transport._full_audit_authorized and full_body_audit_enabled(self.transport.settings)
        try:
            async for chunk in self.inner:
                if capture:
                    try:
                        digest.update(chunk)
                        size += len(chunk)
                        head = (head + chunk[:256])[:256]
                        tail = (tail + chunk[-256:])[-256:]
                        if full_audit and target is None and size > _WIRE_LOG_MAX_BODY_BYTES:
                            fd, path = _open_dump()
                            target = os.fdopen(fd, "wb")
                            target.write(buffer)
                            buffer.clear()
                        if full_audit:
                            if target is None:
                                buffer.extend(chunk)
                            else:
                                target.write(chunk)
                    except OSError:
                        capture = False
                yield chunk
            complete = True
        finally:
            if target is not None:
                try:
                    target.close()
                except OSError:
                    capture = False
            self.transport._emit("inbound_body", self.request, self.response.headers,
                                 bytes(buffer) if full_audit and target is None and capture else None,
                                 self.ctx, self.response.status_code, complete=complete and capture,
                                 dump_path=path, digest=digest.hexdigest(), size=size, head=head, tail=tail)

    async def aclose(self):
        await self.inner.aclose()


def provider_transport(settings: Any, provider: str, wrapped=None, url: str | None = None, *, always: bool = False):
    # A context is still required for affinity injection and payload
    # normalization even when its model does not match the wire-log filter.
    # Without a context there is no reliable model identity to match.
    if wrapped is None and not always and not _current.get():
        return None
    if wrapped is None:
        # Explicit transport bypasses HTTPX automatic environment proxy mounting.
        # Preserve it for this Provider endpoint, without affecting storage clients.
        from httpx._utils import URLPattern, get_environment_proxies

        parsed_url = httpx.URL(url) if url else None
        proxy = None
        if parsed_url is not None:
            matches = sorted((URLPattern(pattern), value) for pattern, value in get_environment_proxies().items())
            proxy = next((value for pattern, value in matches if pattern.matches(parsed_url)), None)
        wrapped = httpx.AsyncHTTPTransport(proxy=proxy)
    return WireLoggingAsyncTransport(wrapped, settings, provider)
