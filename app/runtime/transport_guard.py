"""Compose the final live authority check inside the diagnostic transport.

Observability owns wire capture; the runtime owns permission to reach the
underlying HTTP transport, after headers and request bytes have been prepared.
"""
import asyncio
import math
import time
from typing import Any

import httpx

from app.observability.http_wire_logger import (
    provider_transport as diagnostic_transport,
    request_content_length,
    wire_phase,
)
from app.observability.response_capture import current_response_capture
from app.runtime.execution_guard import ExecutionLeaseLost, current_execution_guard, ensure_execution_allowed


class FencedRequestStream(httpx.AsyncByteStream):
    """Chunked, fence-checked request body stream with total-send deadline protection."""

    def __init__(
        self,
        inner: httpx.AsyncByteStream,
        states: tuple[str, ...],
        *,
        chunk_size: int = 65536,
        recheck_interval_seconds: float = 10.0,
        send_body_max_seconds: float | None = None,
        request: httpx.Request | None = None,
        diagnostics: dict[str, Any] | None = None,
    ) -> None:
        self.inner = inner
        self.states = states
        self.chunk_size = max(1, int(chunk_size))
        self.recheck_interval_seconds = max(0.0, float(recheck_interval_seconds))
        self.send_body_max_seconds = (
            float(send_body_max_seconds)
            if send_body_max_seconds is not None and math.isfinite(send_body_max_seconds) and send_body_max_seconds > 0
            else None
        )
        self.request = request
        self.diagnostics = diagnostics

    async def _check_fence(self, *, is_first: bool, last_db_check_at: float | None) -> float | None:
        guard = current_execution_guard()
        if guard is None:
            return last_db_check_at
        if guard.lost.is_set():
            raise ExecutionLeaseLost(guard.reason)
        now = time.monotonic()
        if (
            is_first
            or last_db_check_at is None
            or self.recheck_interval_seconds <= 0.0
            or (now - last_db_check_at) >= self.recheck_interval_seconds
        ):
            await ensure_execution_allowed(states=self.states)
            return time.monotonic()
        return last_db_check_at

    def _iter_subchunks(self, chunk: bytes | bytearray | memoryview):
        if len(chunk) <= self.chunk_size:
            yield chunk if isinstance(chunk, bytes) else bytes(chunk)
            return
        view = memoryview(chunk)
        for offset in range(0, len(view), self.chunk_size):
            yield bytes(view[offset : offset + self.chunk_size])

    async def __aiter__(self):
        send_deadline = (
            time.monotonic() + self.send_body_max_seconds
            if self.send_body_max_seconds is not None
            else None
        )
        if self.diagnostics is not None:
            self.diagnostics["request_body_bytes_written"] = 0
            self.diagnostics["request_body_chunks_written"] = 0
            self.diagnostics["in_flight_chunk_bytes"] = 0
        is_first = True
        last_db_check_at: float | None = None
        try:
            async for chunk in self.inner:
                for subchunk in self._iter_subchunks(chunk):
                    if send_deadline is not None and time.monotonic() >= send_deadline:
                        if self.diagnostics is not None:
                            self.diagnostics["reason_code"] = "request_body_send_deadline_exceeded"
                        raise httpx.WriteTimeout(
                            f"Request body send exceeded deadline ({self.send_body_max_seconds:g}s)",
                            request=self.request,
                        )
                    last_db_check_at = await self._check_fence(
                        is_first=is_first,
                        last_db_check_at=last_db_check_at,
                    )
                    is_first = False
                    if self.diagnostics is not None:
                        self.diagnostics["in_flight_chunk_bytes"] = len(subchunk)
                    yield subchunk
                    if self.diagnostics is not None:
                        self.diagnostics["in_flight_chunk_bytes"] = 0
                        self.diagnostics["request_body_bytes_written"] = (
                            int(self.diagnostics.get("request_body_bytes_written") or 0) + len(subchunk)
                        )
                        self.diagnostics["request_body_chunks_written"] = (
                            int(self.diagnostics.get("request_body_chunks_written") or 0) + 1
                        )
            await ensure_execution_allowed(states=self.states)
        finally:
            if self.diagnostics is not None and self.diagnostics.get("_started") is not None:
                self.diagnostics["elapsed_ms"] = round(
                    (time.monotonic() - self.diagnostics["_started"]) * 1000
                )

    async def aclose(self):
        await self.inner.aclose()


class ExecutionFencedAsyncTransport(httpx.AsyncBaseTransport):
    def __init__(self, wrapped, connection=None, settings=None):
        self.wrapped, self.connection = wrapped, connection
        self.settings = (
            connection.settings
            if connection is not None and getattr(connection, "settings", None) is not None
            else settings
        )

    def _stream_options(self) -> tuple[int, float, float | None]:
        raw_chunk = getattr(self.settings, "upstream_write_chunk_bytes", 65536)
        chunk_size = max(1, int(65536 if raw_chunk is None else raw_chunk))
        raw_recheck = getattr(self.settings, "upstream_fence_recheck_interval_seconds", 10.0)
        recheck_interval = max(0.0, float(10.0 if raw_recheck is None else raw_recheck))
        raw_max = getattr(self.settings, "upstream_send_body_max_seconds", 600.0)
        send_body_max = float(raw_max) if raw_max is not None else None
        return chunk_size, recheck_interval, send_body_max

    async def handle_async_request(self, request):
        if self.connection is not None:
            if self.connection.spec.upload_base_url and request.url.path.endswith("/files") and "/upload/" in request.url.path:
                base = self.connection.spec.upload_base_url.rstrip("/")
                upload = base if base.endswith("/files") else base+"/files"
                request.url = httpx.URL(upload).copy_with(query=request.url.query)
            from urllib.parse import urlsplit
            if request.url.scheme != "https" or request.url.host not in self.connection.allowed_hosts():
                raise ValueError("CONNECTION_HOST_FORBIDDEN")
        path = request.url.path
        if (self.connection is not None and request.method == "POST"
                and path.rstrip("/").endswith(("/responses", "/interactions"))):
            import json
            from app.control_plane.upstream_retention import resolve_upstream_retention
            from app.protocol_adapters.base import ProviderRequestError

            guard = current_execution_guard()
            metadata = self.connection.active_metadata
            if metadata is None:
                metadata = self.connection.spec.metadata
            decision = resolve_upstream_retention(
                metadata,
                tenant_zdr=(guard is not None and guard.row.get("tenant_id")
                            in getattr(self.connection.settings, "zero_data_retention_tenants", ())),
            )
            if self.connection.spec.metadata.get("zero_data_retention") is True or not decision["allow_store"]:
                payload = json.loads(request.content)
                forbidden = (
                    payload.get("store") is not False
                    or payload.get("previous_response_id")
                    or payload.get("previous_interaction_id")
                    or payload.get("conversation")
                    or payload.get("background")
                )
                del payload
                if forbidden:
                    raise ProviderRequestError("CONTINUATION_STORAGE_NOT_AUTHORIZED",
                                               "Upstream retention gate denied the outgoing inference")
        is_inference_or_continuation = (
            wire_phase() in ("inference", "continuation", "interaction")
            or any(seg in path for seg in ("/interactions", "/v1beta/interactions", "/v1/interactions", "continuation"))
        )
        states = ("dispatch_started",) if is_inference_or_continuation else ("not_sent",)
        await ensure_execution_allowed(states=states)
        guard=current_execution_guard()
        diagnostics = current_response_capture() if wire_phase() == "inference" else None
        if diagnostics is not None:
            body_bytes = request_content_length(request)
            if body_bytes is not None:
                diagnostics.setdefault("request_body_bytes", body_bytes)
        chunk_size, recheck_interval, send_body_max = self._stream_options()
        request.stream = FencedRequestStream(
            request.stream,
            states,
            chunk_size=chunk_size,
            recheck_interval_seconds=recheck_interval,
            send_body_max_seconds=send_body_max,
            request=request,
            diagnostics=diagnostics,
        )
        if guard is None:return await self.wrapped.handle_async_request(request)
        sender=asyncio.create_task(self.wrapped.handle_async_request(request))
        async def watch_authority():
            from app.runtime.execution_guard import current_cache_operation
            if current_cache_operation() is None:
                await guard.lost.wait()
                return
            while not guard.lost.is_set():
                try:await asyncio.wait_for(guard.lost.wait(),.5)
                except asyncio.TimeoutError:await ensure_execution_allowed(states=states)
        lost=asyncio.create_task(watch_authority())
        try:
            await asyncio.wait((sender,lost),return_when=asyncio.FIRST_COMPLETED)
            if guard.lost.is_set():
                from app.runtime.execution_guard import ExecutionLeaseLost
                sender.cancel()
                await asyncio.gather(sender,return_exceptions=True)
                raise ExecutionLeaseLost(guard.reason)
            return await sender
        finally:
            lost.cancel()
            if not sender.done():sender.cancel()
            await asyncio.gather(lost,sender,return_exceptions=True)

    async def aclose(self):
        await self.wrapped.aclose()


class BorrowedTransport(httpx.AsyncBaseTransport):
    def __init__(self, pool): self.pool = pool
    async def handle_async_request(self, request): return await self.pool.handle_async_request(request)
    async def aclose(self): pass  # ConnectionAssembly owns the pool.

def provider_transport(settings, provider, wrapped=None, url=None, *, always=False, connection=None):
    from app.runtime.connection_scope import current_client
    connection = connection or current_client()
    if connection is not None and wrapped is None: wrapped = BorrowedTransport(connection.pool)
    transport = diagnostic_transport(settings, provider, wrapped, url, always=True)
    transport.wrapped = ExecutionFencedAsyncTransport(transport.wrapped, connection, settings=settings)
    return transport
