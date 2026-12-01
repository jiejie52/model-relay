from dataclasses import dataclass
from typing import Any, Protocol


@dataclass
class ProviderResult:
    raw_bytes: bytes
    raw_json: dict[str, Any]
    text: str
    response_id: str | None
    usage: dict[str, Any]
    cached_tokens: int | None
    response_output: list[Any]
    http_status: int | None = None
    provider_request_id: str | None = None
    response_headers: dict[str, Any] | None = None
    request_payload: dict[str, Any] | None = None


class ProviderRequestError(RuntimeError):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


class ProviderHTTPError(RuntimeError):
    def __init__(
        self,
        status_code: int,
        body: bytes,
        message: str = "Upstream provider request failed",
        *,
        content_type: str | None = None,
        content_encoding: str | None = None,
        request_id: str | None = None,
        response_headers: dict[str, str] | None = None,
        phase: str | None = None,
        request_method: str | None = None,
        request_url: str | None = None,
        raw_body_source: str | None = None,
        upstream_exception_type: str | None = None,
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.body = body
        self.content_type = content_type
        self.content_encoding = content_encoding
        self.request_id = request_id
        self.response_headers = response_headers or {}
        self.phase = phase
        self.request_method = request_method
        self.request_url = request_url
        self.raw_body_source = raw_body_source
        self.upstream_exception_type = upstream_exception_type


class ProviderAdapter(Protocol):
    async def execute(
        self,
        request_snapshot: dict[str, Any],
        *,
        session: dict[str, Any] | None,
        material_prefix: Any,
        history: list[dict[str, Any]],
    ) -> ProviderResult:
        ...

# Public protocol-layer execution contract.
from app.protocol_adapters.v2_base import ProtocolAdapter, StandardizedProviderResult
