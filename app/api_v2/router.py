from __future__ import annotations

import base64
import hashlib
import json
import logging
from datetime import datetime
from typing import Any
from uuid import UUID, uuid4

from fastapi import APIRouter, Depends, Header, HTTPException, Request, Response, status
from fastapi.responses import JSONResponse
from pydantic import ValidationError

from app.core.raw_error import raw_body_inline_fields
from app.core.provider_binding_state import provider_binding_is_usable
from app.materials.data_plane.parsing.integrity import ParseValidationError
from app.materials.ingress import MaterialIngressError
from app.materials.document_projection import DOCX, projection_authorized
from app.observability import error as log_error, info as log_info, warning as log_warning, elapsed_ms, now_ms
from app.persistence.object_storage import ObjectLocation
from app.execution_plane.route_resolver import RouteBinding, RouteResolutionError
from app.security import require_owner_headers, require_relay_auth
from app.storage_paths import request_object_path_v2
from app.supabase import SupabaseError, supabase_failure_fields
from app.utils import json_bytes, utcnow
from app.v2_models import (
    ContinuationSummary,
    MaterialCreateJSON,
    MaterialMaterializeRequest,
    MaterialResponse,
    MaterialScanRequest,
    MaterialSliceRequest,
    RequestEnvelope,
    SessionCreateRequest,
    SessionRequestCreate,
    SessionResponse,
)


from app.execution_plane.services import ExecutionServices, ExecutionRequestError
from app.execution_plane.session_manager import SessionManager
from app.execution_plane.request_acceptor import RequestAcceptor

logger = logging.getLogger("model-relay-api.v2")

router = APIRouter(prefix="/v2", tags=["relay-v2"], dependencies=[Depends(require_relay_auth)])


def _repo(request: Request):
    return request.app.state.v2_repo


def _settings(request: Request):
    return request.app.state.settings


def _material_ingress(request: Request):
    return request.app.state.material_ingress


def _provider_files(request: Request):
    return request.app.state.provider_file_registry


def _route_resolver(request: Request):
    return request.app.state.route_resolver


def _storage(request: Request):
    return request.app.state.storage_registry




def _inline(request: Request):
    return request.app.state.inline_executor


def _data_plane(request: Request):
    return request.app.state.material_data_plane


def _dt(value: Any) -> datetime | None:
    if not value:
        return None
    if isinstance(value, datetime):
        return value
    return datetime.fromisoformat(str(value).replace("Z", "+00:00"))


def _validation_error_summary(exc: ValidationError) -> list[dict[str, Any]]:
    """Return Pydantic diagnostics without echoing caller payloads into logs.

    ``ValidationError.errors()`` includes an ``input`` field by default. For
    Material API failures that input can be a large base64 file payload or a
    temporary URL carrying credentials in its query string. Keep only the
    structural location/type/message required for operations.
    """
    summary: list[dict[str, Any]] = []
    for item in exc.errors(include_url=False, include_input=False, include_context=False):
        summary.append(
            {
                "loc": [str(part) for part in item.get("loc", ())],
                "type": item.get("type"),
                "msg": item.get("msg"),
            }
        )
    return summary


def _session_response(row: dict[str, Any]) -> SessionResponse:
    material_manifest = row.get("material_manifest") or []
    metadata = row.get("metadata") if isinstance(row.get("metadata"), dict) else {}
    route = metadata.get("_relay_route") if isinstance(metadata.get("_relay_route"), dict) else {}
    return SessionResponse(
        session_id=UUID(str(row["id"])),
        tenant_id=row["tenant_id"],
        conversation_hash=row["conversation_hash"],
        provider=row["provider"],
        model=row["model"],
        context_policy=row.get("context_policy") or "conversation",
        material_ids=[str(x) for x in material_manifest] if isinstance(material_manifest, list) else [],
        history_version=int(row.get("history_version") or 0),
        route_pin_state=str(row.get("route_pin_state") or "pinned"),
        supply_group_id=row.get("supply_group_id"),
        history_mode=str(row.get("history_mode") or "cumulative"),
        sticky_scope=str(row.get("sticky_scope") or "session"),
        active_request_id=UUID(row["active_request_id"]) if row.get("active_request_id") else None,
        execution_pool=row.get("execution_pool") or "railway-default",
        route_revision=str(route.get("route_revision")) if route.get("route_revision") else None,
        capability_revision=(str(route.get("capability_revision")) if route.get("capability_revision") else None),
        offering_id=(str(route.get("offering_id")) if route.get("offering_id") else None),
        channel_id=(str(route.get("channel_id")) if route.get("channel_id") else None),
        protocol=(str(route.get("protocol")) if route.get("protocol") else None),
        capability_contract_id=(str(route.get("capability_contract_id")) if route.get("capability_contract_id") else None),
        control_plane_hash=(str(route.get("control_plane_hash")) if route.get("control_plane_hash") else None),
        protocol_profile_id=(str(route.get("protocol_profile_id")) if route.get("protocol_profile_id") else None),
        cache_policy_id=(str(route.get("cache_policy_id")) if route.get("cache_policy_id") else None),
        cache_contract_hash=(str(route.get("cache_contract_hash")) if route.get("cache_contract_hash") else None),
        created_at=_dt(row.get("created_at")),
        expires_at=_dt(row.get("expires_at")),
    )


def _request_envelope(row: dict[str, Any]) -> RequestEnvelope:
    error = row.get("error") if isinstance(row.get("error"), dict) else None
    execution_mode = str(row.get("execution_mode") or "async")
    cache_summary = None
    compact = row.get("compact_result") if isinstance(row.get("compact_result"), dict) else None
    if compact and isinstance(compact.get("cache"), dict):
        cache_summary = compact.get("cache")
    else:
        metadata = row.get("metadata") if isinstance(row.get("metadata"), dict) else {}
        if isinstance(metadata.get("_relay_cache"), dict):
            cache_summary = dict(metadata.get("_relay_cache") or {})
        if isinstance(row.get("cache_usage"), dict):
            cache_summary = {**(cache_summary or {}), **row["cache_usage"]}

    continuation_summary: ContinuationSummary | None = None
    continuation_data = None
    if compact and isinstance(compact.get("_relay_continuation"), dict):
        continuation_data = compact.get("_relay_continuation")
    else:
        metadata = row.get("metadata") if isinstance(row.get("metadata"), dict) else {}
        if isinstance(metadata.get("_relay_continuation"), dict):
            continuation_data = metadata.get("_relay_continuation")
        elif isinstance(row.get("_relay_continuation"), dict):
            continuation_data = row.get("_relay_continuation")

    if continuation_data is not None:
        if isinstance(continuation_data, ContinuationSummary):
            continuation_summary = continuation_data
        elif isinstance(continuation_data, dict):
            known_fields = set(ContinuationSummary.model_fields.keys())
            c_dict = dict(continuation_data)
            if "active_anchor_id" not in c_dict and "anchor_id" in c_dict:
                c_dict["active_anchor_id"] = c_dict["anchor_id"]
            extra = {k: v for k, v in c_dict.items() if k not in known_fields}
            kwargs = {k: v for k, v in c_dict.items() if k in known_fields}
            if extra and "details" not in kwargs:
                kwargs["details"] = extra
            continuation_summary = ContinuationSummary(**kwargs)

    return RequestEnvelope(
        session_id=UUID(str(row["session_id"])),
        request_id=UUID(str(row["id"])),
        job_id=UUID(str(row["job_id"])) if row.get("job_id") else None,
        execution={"mode": execution_mode},
        status=str(row["status"]),
        history_version=int(row.get("completed_history_version") or row.get("expected_history_version") or 0),
        result=row.get("compact_result") if isinstance(row.get("compact_result"), dict) else None,
        error=error,
        cache=cache_summary,
        continuation=continuation_summary,
        poll_after_seconds=5 if row.get("status") in {"queued", "leased", "running"} else None,
    )


async def _request_envelope_hydrated(request: Request, row: dict[str, Any]) -> RequestEnvelope:
    """Hydrate archived 0.3.0 errors so idempotent replay also returns raw body.

    New 0.3.1 failures already persist body_text/body_base64 in relay_requests.error.
    For an older failed Request that only has body_object_id, load the archived
    bytes and enrich the response in-memory without requiring a DB migration.
    """
    error = row.get("error") if isinstance(row.get("error"), dict) else None
    if error and error.get("body_object_id") and not error.get("body_base64"):
        obj = await _repo(request).get_object(
            error["body_object_id"],
            tenant_id=row.get("tenant_id"),
            conversation_hash=row.get("conversation_hash"),
        )
        if obj:
            data = await _storage(request).get(obj["storage_id"]).get_bytes(
                ObjectLocation(obj["storage_id"], obj["bucket"], obj["object_key"])
            )
            enriched = dict(error)
            enriched.update(
                raw_body_inline_fields(
                    data,
                    content_type=str(error.get("content_type") or obj.get("content_type") or "application/octet-stream"),
                    content_encoding=error.get("content_encoding"),
                )
            )
            if enriched.get("body_text") is not None and enriched.get("upstream_http_status") is not None:
                enriched["message"] = enriched["body_text"]
            row = dict(row)
            row["error"] = enriched
    return _request_envelope(row)


async def _material_response(request: Request, row: dict[str, Any], *, parse_task_id: str | None = None) -> MaterialResponse:
    repo = _repo(request)
    fallback = await repo.get_material_fallback(row["id"])
    target_connection_id = row.get("target_connection_id")
    metadata = row.get("metadata") if isinstance(row.get("metadata"), dict) else {}
    route = metadata.get("_relay_route") if isinstance(metadata.get("_relay_route"), dict) else {}
    intent = metadata.get("_relay_material_intent") if isinstance(metadata.get("_relay_material_intent"), dict) else {}
    binding = None
    if target_connection_id:
        adapter = _provider_files(request).maybe_get(str(target_connection_id))
        account_scope_hash = adapter.account_scope_hash if adapter is not None else None
        binding = await repo.get_provider_binding(
            material_id=row["id"],
            connection_id=str(target_connection_id),
            account_scope_hash=account_scope_hash,
        )
    status_value = str(row.get("status") or "")
    external_status = "ready" if status_value in {"ready", "ready_provider"} else status_value
    ready_for: list[str] = []
    public_provider = str(intent.get("provider") or (binding or {}).get("provider") or "") or None
    if provider_binding_is_usable(binding):
        if public_provider:
            ready_for.append(public_provider)
    elif status_value == "ready" and fallback and public_provider:
        ready_for.append(public_provider)
    object_id = fallback.get("object_id") if fallback else row.get("object_id")
    storage_id = fallback.get("storage_id") if fallback else None
    provider_binding = None
    if binding:
        provider_binding = {
            "provider": binding.get("provider"),
            "state": str(binding.get("state") or binding.get("processing_state") or "unknown"),
            "generation": int(binding.get("generation") or 1),
            "purpose": binding.get("purpose"),
            "representation": binding.get("representation"),
            "expires_at": _dt(binding.get("expires_at")),
            "route_revision": route.get("route_revision"),
        }
    size_bytes = int(row.get("actual_size") or row.get("size_bytes") or 0)
    return MaterialResponse(
        material_id=row["id"],
        status=external_status,
        filename=row["filename"],
        content_type=row["content_type"],
        size=size_bytes,
        size_bytes=size_bytes,
        sha256=row["sha256"],
        provider=public_provider,
        model=str(intent.get("model")) if intent.get("model") else None,
        purpose=str(intent.get("purpose") or "inference_input"),
        route_revision=str(route.get("route_revision")) if route.get("route_revision") else None,
        durability=str(row.get("durability") or ("relay_backed" if fallback else "provider_bound")),
        ready_for=ready_for,
        fallback={
            "stored": bool(fallback),
            "object_ref": f"internal://objects/{object_id}" if object_id else None,
            "storage_id": storage_id,
        },
        provider_binding=provider_binding,
        object_id=object_id,
        storage_id=storage_id,
        source_ref=row.get("source_ref"),
        parent_material_id=row.get("parent_material_id"),
        ordinal=row.get("ordinal"),
        material_kind=str(row.get("material_kind") or "atomic"),
        parse_mode=str(row.get("parse_mode") or "none"),
        parse_execution=str(row.get("parse_execution") or "none"),
        parse_status=str(row.get("parse_status") or "none"),
        parse_task_id=parse_task_id or (str(row["parse_task_id"]) if row.get("parse_task_id") else None),
        manifest_object_id=row.get("manifest_object_id"),
        recipe_sha256=row.get("recipe_sha256"),
        parse_error=row.get("parse_error") if isinstance(row.get("parse_error"), dict) else None,
        created_at=_dt(row.get("created_at")),
    )






@router.post("/materials", response_model=MaterialResponse, status_code=status.HTTP_201_CREATED)
async def create_material(
    request: Request,
    idempotency_key: str = Header(alias="Idempotency-Key", min_length=1, max_length=500),
    request_file_total_bytes_header: str | None = Header(
        default=None, alias="X-Relay-Request-File-Total-Bytes"
    ),
    request_file_count_header: str | None = Header(
        default=None, alias="X-Relay-Request-File-Count"
    ),
    material_batch_id_header: str | None = Header(
        default=None, alias="X-Relay-Material-Batch-Id"
    ),
) -> MaterialResponse:
    ingress_id = f"ing_{uuid4().hex}"
    api_started_ms = now_ms()
    content_type_header = str(request.headers.get("content-type") or "").lower()
    caller_version = request.headers.get("x-relay-client-version")
    log_info(
        logger,
        "material_upload_received",
        ingress_id=ingress_id,
        method=request.method,
        media_type=content_type_header.split(";", 1)[0] if content_type_header else None,
        caller_version=caller_version,
    )

    # Direct unit calls invoke the route function without FastAPI dependency
    # injection, in which case Header() defaults are FieldInfo objects rather
    # than actual header values. Normalize those to None before parsing.
    if not isinstance(request_file_total_bytes_header, (str, int)):
        request_file_total_bytes_header = None
    if not isinstance(request_file_count_header, (str, int)):
        request_file_count_header = None
    if not isinstance(material_batch_id_header, str):
        material_batch_id_header = None

    data: bytes | None = None
    tenant_id = ""
    conversation_hash = ""
    filename: str | None = None
    content_type: str | None = None
    source_url: str | None = None
    source_ref: str | None = None
    parent_material_id: str | None = None
    ordinal: int | None = None
    metadata: dict[str, Any] = {}
    legacy_target_connection_id: str | None = None
    provider: str | None = None
    model: str | None = None
    purpose = "inference_input"
    purpose_explicit = False
    parse_mode = "none"
    parse_execution = "auto"
    preview_max_chars = 2000
    parse_options: dict[str, Any] = {}
    durability_policy = _settings(request).material_default_durability_policy
    fallback_policy = _settings(request).material_default_fallback_policy
    declared_size: int | None = None
    request_file_total_bytes: int | None = None
    request_file_count: int | None = None
    material_batch_id: str | None = material_batch_id_header

    try:
        if request_file_total_bytes_header not in (None, ""):
            request_file_total_bytes = int(request_file_total_bytes_header)
            if request_file_total_bytes < 0:
                raise ValueError("X-Relay-Request-File-Total-Bytes must be >= 0")
        if request_file_count_header not in (None, ""):
            request_file_count = int(request_file_count_header)
            if request_file_count < 1:
                raise ValueError("X-Relay-Request-File-Count must be >= 1")
        if material_batch_id is not None and len(material_batch_id) > 220:
            raise ValueError("X-Relay-Material-Batch-Id exceeds 220 characters")
        if content_type_header.startswith("multipart/form-data"):
            form = await request.form()
            upload = form.get("file")
            if upload is None or not hasattr(upload, "read"):
                raise ValueError("multipart material requires file field")
            chunks: list[bytes] = []
            total = 0
            max_bytes = _settings(request).material_ingress_max_bytes
            while True:
                chunk = await upload.read(1024 * 1024)
                if not chunk:
                    break
                total += len(chunk)
                if total > max_bytes:
                    raise ValueError("material exceeds configured ingress size limit")
                chunks.append(chunk)
            data = b"".join(chunks)
            tenant_id = str(form.get("tenant_id") or "")
            conversation_hash = str(form.get("conversation_hash") or "")
            filename = str(form.get("filename") or getattr(upload, "filename", "material.bin"))
            content_type = str(form.get("content_type") or getattr(upload, "content_type", "") or "application/octet-stream")
            source_ref = str(form.get("source_ref") or "") or None
            parent_material_id = str(form.get("parent_material_id") or "") or None
            ordinal = int(form["ordinal"]) if form.get("ordinal") not in (None, "") else None
            metadata = json.loads(str(form.get("metadata") or "{}"))
            if not isinstance(metadata, dict):
                raise ValueError("metadata must be a JSON object")
            provider = str(form.get("provider") or "") or None
            model = str(form.get("model") or "") or None
            parse_mode = str(form.get("parse_mode") or "none").strip().lower()
            parse_execution = str(form.get("parse_execution") or "auto").strip().lower()
            if form.get("preview_max_chars") not in (None, ""):
                preview_max_chars = int(form["preview_max_chars"])
                if preview_max_chars < 0 or preview_max_chars > 4000:
                    raise ValueError("preview_max_chars must be between 0 and 4000")
            raw_parse_opts = form.get("parse_options")
            if raw_parse_opts:
                parse_options = json.loads(str(raw_parse_opts))
                if not isinstance(parse_options, dict):
                    raise ValueError("parse_options must be a JSON object")
            purpose_explicit = form.get("purpose") not in (None, "")
            purpose = str(form.get("purpose") or ("source_document" if parse_mode == "structured_ir" else "inference_input"))
            legacy_target_connection_id = str(form.get("target_connection_id") or "") or None
            durability_policy = str(form.get("durability_policy") or _settings(request).material_default_durability_policy)
            fallback_policy = str(form.get("fallback_policy") or _settings(request).material_default_fallback_policy)
            declared_size = int(form["declared_size"]) if form.get("declared_size") not in (None, "") else None
            if form.get("request_file_total_bytes") not in (None, ""):
                request_file_total_bytes = int(form["request_file_total_bytes"])
            if form.get("request_file_count") not in (None, ""):
                request_file_count = int(form["request_file_count"])
            material_batch_id = str(form.get("material_batch_id") or material_batch_id or "") or None
        else:
            payload = MaterialCreateJSON.model_validate(await request.json())
            tenant_id = payload.tenant_id
            conversation_hash = payload.conversation_hash
            filename = payload.filename
            content_type = payload.content_type
            source_url = payload.source_url
            source_ref = payload.source_ref
            parent_material_id = payload.parent_material_id
            ordinal = payload.ordinal
            metadata = payload.metadata
            provider = payload.provider
            model = payload.model
            parse_mode = payload.parse_mode
            parse_execution = payload.parse_execution
            preview_max_chars = int(payload.preview_max_chars)
            parse_options = dict(payload.parse_options or {})
            purpose_explicit = "purpose" in payload.model_fields_set
            purpose = (
                "source_document"
                if (parse_mode == "structured_ir" and not purpose_explicit)
                else payload.purpose
            )
            legacy_target_connection_id = payload.target_connection_id
            durability_policy = payload.durability_policy
            fallback_policy = payload.fallback_policy
            declared_size = payload.declared_size
            request_file_total_bytes = (
                payload.request_file_total_bytes
                if payload.request_file_total_bytes is not None
                else request_file_total_bytes
            )
            request_file_count = (
                payload.request_file_count
                if payload.request_file_count is not None
                else request_file_count
            )
            material_batch_id = payload.material_batch_id or material_batch_id
            if payload.content_base64:
                data = base64.b64decode(payload.content_base64, validate=True)
    except ValidationError as exc:
        log_warning(
            logger,
            "material_request_parse_failed",
            exc_info=True,
            ingress_id=ingress_id,
            phase="schema_validation",
            http_status=422,
            failure_class="client",
            exception_type=type(exc).__name__,
            validation_errors=_validation_error_summary(exc),
            duration_ms=elapsed_ms(api_started_ms),
        )
        log_warning(
            logger,
            "material_upload_failed",
            exc_info=True,
            ingress_id=ingress_id,
            phase="schema_validation",
            http_status=422,
            failure_class="client",
            exception_type=type(exc).__name__,
            duration_ms=elapsed_ms(api_started_ms),
        )
        raise HTTPException(status_code=422, detail=_validation_error_summary(exc)) from exc
    except Exception as exc:
        log_warning(
            logger,
            "material_request_parse_failed",
            exc_info=True,
            ingress_id=ingress_id,
            phase="multipart_or_json_parse",
            http_status=400,
            failure_class="client",
            exception_type=type(exc).__name__,
            message=str(exc),
            duration_ms=elapsed_ms(api_started_ms),
        )
        log_warning(
            logger,
            "material_upload_failed",
            exc_info=True,
            ingress_id=ingress_id,
            phase="multipart_or_json_parse",
            http_status=400,
            failure_class="client",
            exception_type=type(exc).__name__,
            duration_ms=elapsed_ms(api_started_ms),
        )
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    if not tenant_id or not conversation_hash:
        log_warning(
            logger,
            "material_request_validation_failed",
            ingress_id=ingress_id,
            phase="owner_validation",
            http_status=400,
            failure_class="client",
            reason="tenant_id and conversation_hash are required",
            duration_ms=elapsed_ms(api_started_ms),
        )
        log_warning(
            logger,
            "material_upload_failed",
            ingress_id=ingress_id,
            phase="owner_validation",
            http_status=400,
            failure_class="client",
            duration_ms=elapsed_ms(api_started_ms),
        )
        raise HTTPException(status_code=400, detail="tenant_id and conversation_hash are required")
    if purpose not in {"inference_input", "archive", "source_document"}:
        log_warning(
            logger,
            "material_request_validation_failed",
            ingress_id=ingress_id,
            phase="purpose_validation",
            http_status=400,
            failure_class="client",
            reason="purpose must be inference_input, archive or source_document",
            purpose=purpose,
            duration_ms=elapsed_ms(api_started_ms),
        )
        log_warning(
            logger,
            "material_upload_failed",
            ingress_id=ingress_id,
            phase="purpose_validation",
            http_status=400,
            failure_class="client",
            purpose=purpose,
            duration_ms=elapsed_ms(api_started_ms),
        )
        raise HTTPException(status_code=400, detail="purpose must be inference_input, archive or source_document")

    if parse_mode not in {"none", "structured_ir"}:
        raise HTTPException(
            status_code=422,
            detail={"source": "relay", "code": "INVALID_PARSE_MODE", "message": "parse_mode must be none or structured_ir"},
        )
    if parse_execution not in {"auto", "sync", "async"}:
        raise HTTPException(
            status_code=422,
            detail={"source": "relay", "code": "INVALID_PARSE_EXECUTION", "message": "parse_execution must be auto, sync or async"},
        )
    if parse_mode == "structured_ir" and purpose_explicit and purpose == "inference_input":
        raise HTTPException(
            status_code=400,
            detail={
                "source": "relay",
                "code": "MATERIAL_PURPOSE_PARSE_CONFLICT",
                "message": "purpose='inference_input' cannot be combined with parse_mode='structured_ir'; use purpose='source_document' or 'archive'",
            },
        )
    if parse_mode == "structured_ir" and not purpose_explicit:
        purpose = "source_document"

    effective_parse_execution = "none"
    if parse_mode == "structured_ir":
        parse_options = {**dict(parse_options or {}), "preview_max_chars": preview_max_chars}
        try:
            effective_parse_execution = _data_plane(request).resolve_parse_execution(
                parse_execution=parse_execution,
                filename=str(filename or "material.bin"),
                content_type=content_type,
                size_bytes=len(data) if data is not None else declared_size,
            )
        except ParseValidationError as exc:
            raise HTTPException(
                status_code=exc.status_code,
                detail={"source": "relay", "code": exc.code, "message": exc.message},
            ) from exc

    route: RouteBinding | None = None
    eligible_contracts: list[dict[str, Any]] = []
    if purpose == "inference_input" and parse_mode == "none":
        if not model or not str(model).strip():
            log_warning(
                logger,
                "material_request_validation_failed",
                ingress_id=ingress_id,
                phase="route_intent_validation",
                http_status=400,
                failure_class="client",
                provider=provider,
                model=model,
                reason="model is required for inference_input material",
                duration_ms=elapsed_ms(api_started_ms),
            )
            log_warning(
                logger,
                "material_upload_failed",
                ingress_id=ingress_id,
                phase="route_intent_validation",
                http_status=400,
                failure_class="client",
                provider=provider,
                model=model,
                duration_ms=elapsed_ms(api_started_ms),
            )
            raise HTTPException(status_code=400, detail="model is required for inference_input material")
        try:
            requested_provider = provider
            route = _route_resolver(request).resolve(
                provider=provider, model=model, purpose="material_ingress"
            )
            provider = route.provider
            _route_resolver(request).handle_legacy_hint(
                client_hint=legacy_target_connection_id,
                resolved=route,
                caller_version=caller_version,
                scope="material",
            )
            eligible_contracts = _route_resolver(request).eligible_capability_contracts(
                provider=requested_provider,
                model=route.model,
            )
        except RouteResolutionError as exc:
            log_error(
                logger,
                "material_upload_failed",
                ingress_id=ingress_id,
                phase="route_resolution",
                provider=provider,
                model=model,
                http_status=409,
                failure_class="relay_configuration" if exc.code != "LEGACY_CONNECTION_HINT_MISMATCH" else "client",
                error_code=exc.code,
                exception_type=type(exc).__name__,
                duration_ms=elapsed_ms(api_started_ms),
            )
            raise HTTPException(status_code=409, detail=exc.public_detail()) from exc
    elif legacy_target_connection_id:
        log_warning(
            logger,
            "legacy_connection_hint_ignored",
            ingress_id=ingress_id,
            scope="material_archive",
            client_hint=legacy_target_connection_id,
            purpose=purpose,
        )

    try:
        row = await _material_ingress(request).create(
            tenant_id=tenant_id,
            conversation_hash=conversation_hash,
            idempotency_key=idempotency_key,
            filename=str(filename or "material.bin"),
            content_type=content_type,
            data=data,
            source_url=source_url,
            source_ref=source_ref,
            parent_material_id=parent_material_id,
            ordinal=ordinal,
            metadata=metadata,
            route_binding=route,
            durability_policy=durability_policy,
            fallback_policy=fallback_policy,
            declared_size=declared_size,
            request_file_total_bytes=request_file_total_bytes,
            request_file_count=request_file_count,
            material_batch_id=material_batch_id,
            ingress_id=ingress_id,
            purpose=purpose,
            eligible_contracts=eligible_contracts,
            parse_mode=parse_mode,
            parse_execution=effective_parse_execution,
        )
    except MaterialIngressError as exc:
        detail = exc.detail if isinstance(exc.detail, dict) else {"message": str(exc)}
        source = str(detail.get("source") or "relay")
        failure_class = "relay"
        if source == "provider_file_api":
            upstream_status = detail.get("upstream_http_status")
            failure_class = "upstream_rejected" if isinstance(upstream_status, int) and 400 <= upstream_status < 500 else "upstream"
        elif source == "material_source":
            failure_class = "source_rejected" if isinstance(detail.get("upstream_http_status"), int) and 400 <= int(detail["upstream_http_status"]) < 500 else "source"
        elif exc.status_code < 500:
            failure_class = "client"
        supabase_fields = supabase_failure_fields(exc, max_body_bytes=1024)
        log_fn = log_warning if failure_class == "client" else log_error
        log_fn(
            logger,
            "material_upload_failed",
            exc_info=False if (failure_class == "client" or bool(supabase_fields)) else True,
            ingress_id=exc.ingress_id or ingress_id,
            material_id=exc.material_id,
            provider=provider,
            model=model,
            purpose=purpose,
            route_revision=route.route_revision if route else None,
            connection_id=route.connection_id if route else None,
            phase=detail.get("phase") or "material_ingress",
            http_status=exc.status_code,
            upstream_http_status=detail.get("upstream_http_status"),
            failure_class=failure_class,
            error_code=detail.get("code"),
            exception_type=type(exc).__name__,
            duration_ms=elapsed_ms(api_started_ms),
            **supabase_fields,
        )
        raise HTTPException(status_code=exc.status_code, detail=detail) from exc
    except SupabaseError as exc:
        diag = exc.diagnostic_fields(max_body_bytes=1024)
        log_error(
            logger,
            "material_upload_failed",
            exc_info=False,
            ingress_id=ingress_id,
            provider=provider,
            model=model,
            purpose=purpose,
            route_revision=route.route_revision if route else None,
            connection_id=route.connection_id if route else None,
            phase="material_ingress",
            http_status=502,
            failure_class="dependency",
            dependency="supabase",
            exception_type=type(exc).__name__,
            duration_ms=elapsed_ms(api_started_ms),
            **diag,
        )
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    except Exception as exc:
        supabase_fields = supabase_failure_fields(exc, max_body_bytes=1024)
        log_error(
            logger,
            "material_upload_failed",
            exc_info=not bool(supabase_fields),
            ingress_id=ingress_id,
            provider=provider,
            model=model,
            purpose=purpose,
            route_revision=route.route_revision if route else None,
            connection_id=route.connection_id if route else None,
            phase="material_ingress",
            http_status=502,
            failure_class="dependency" if supabase_fields else "relay",
            exception_type=type(exc).__name__,
            duration_ms=elapsed_ms(api_started_ms),
            **supabase_fields,
        )
        raise HTTPException(status_code=502, detail=str(exc)) from exc

    parse_task_id: str | None = None
    if parse_mode == "structured_ir":
        try:
            parse_info = await _data_plane(request).enqueue_or_run_parse(
                material_row=row,
                parse_execution=effective_parse_execution,
                parse_options=parse_options,
            )
            parse_task_id = parse_info.get("task_id")
            if parse_info.get("parse_status") == "ready":
                refreshed = await _repo(request).get_material(
                    row["id"],
                    tenant_id=tenant_id,
                    conversation_hash=conversation_hash,
                )
                if refreshed:
                    row = refreshed
        except ParseValidationError as exc:
            raise HTTPException(
                status_code=exc.status_code,
                detail={"source": "relay", "code": exc.code, "message": exc.message},
            ) from exc

    log_info(
        logger,
        "material_upload_completed",
        ingress_id=ingress_id,
        material_id=row.get("id"),
        provider=provider,
        model=model,
        purpose=purpose,
        parse_mode=parse_mode,
        parse_status=row.get("parse_status"),
        route_revision=route.route_revision if route else None,
        connection_id=row.get("target_connection_id"),
        status=row.get("status"),
        durability=row.get("durability"),
        size_bytes=row.get("actual_size") or row.get("size_bytes"),
        content_type=row.get("content_type"),
        request_file_total_bytes=request_file_total_bytes,
        request_file_count=request_file_count,
        material_batch_id=material_batch_id,
        duration_ms=elapsed_ms(api_started_ms),
    )
    return await _material_response(request, row, parse_task_id=parse_task_id)


@router.get("/materials/tasks/{task_id}")
async def get_material_task(
    task_id: str,
    request: Request,
    owner: tuple[str, str] = Depends(require_owner_headers),
) -> dict[str, Any]:
    tenant_id, conversation_hash = owner
    try:
        return await _data_plane(request).get_task(
            task_id=task_id,
            tenant_id=tenant_id,
            conversation_hash=conversation_hash,
        )
    except ParseValidationError as exc:
        raise HTTPException(
            status_code=exc.status_code,
            detail={"source": "relay", "code": exc.code, "message": exc.message},
        ) from exc


@router.post("/materials/materialize")
async def materialize_materials(
    body: MaterialMaterializeRequest,
    request: Request,
    owner: tuple[str, str] = Depends(require_owner_headers),
    idempotency_key: str = Header(alias="Idempotency-Key", min_length=1, max_length=500),
) -> Response:
    tenant_id, conversation_hash = owner
    if (body.tenant_id and body.tenant_id != tenant_id) or (
        body.conversation_hash and body.conversation_hash != conversation_hash
    ):
        raise HTTPException(
            status_code=403,
            detail={"source": "relay", "code": "OWNER_SCOPE_MISMATCH", "message": "Body tenant/conversation does not match owner headers"},
        )
    try:
        result = await _data_plane(request).materialize(
            tenant_id=tenant_id,
            conversation_hash=conversation_hash,
            idempotency_key=idempotency_key,
            recipe=body.recipe,
            execution_mode=body.execution_mode,
        )
        status_code = 202 if str(result.get("status") or "") in {"queued", "running"} else 200
        return JSONResponse(status_code=status_code, content=result)
    except ParseValidationError as exc:
        raise HTTPException(
            status_code=exc.status_code,
            detail={"source": "relay", "code": exc.code, "message": exc.message},
        ) from exc


@router.post("/materials/scan")
async def scan_materials(
    body: MaterialScanRequest,
    request: Request,
    owner: tuple[str, str] = Depends(require_owner_headers),
) -> dict[str, Any]:
    tenant_id, conversation_hash = owner
    if (body.tenant_id and body.tenant_id != tenant_id) or (
        body.conversation_hash and body.conversation_hash != conversation_hash
    ):
        raise HTTPException(
            status_code=403,
            detail={"source": "relay", "code": "OWNER_SCOPE_MISMATCH", "message": "Body tenant/conversation does not match owner headers"},
        )
    try:
        return await _data_plane(request).scan(
            tenant_id=tenant_id,
            conversation_hash=conversation_hash,
            material_ids=body.material_ids,
            rules=[r.model_dump() for r in body.rules] if body.rules else None,
            patterns=body.patterns,
            case_sensitive=body.case_sensitive,
            max_matches=body.max_matches,
            context_chars=body.context_chars,
            excerpt_radius=body.excerpt_radius,
        )
    except ParseValidationError as exc:
        raise HTTPException(
            status_code=exc.status_code,
            detail={"source": "relay", "code": exc.code, "message": exc.message},
        ) from exc


@router.get("/materials/{material_id}/manifest")
async def get_material_manifest(
    material_id: str,
    request: Request,
    owner: tuple[str, str] = Depends(require_owner_headers),
) -> Response:
    tenant_id, conversation_hash = owner
    try:
        result = await _data_plane(request).get_manifest(
            material_id=material_id,
            tenant_id=tenant_id,
            conversation_hash=conversation_hash,
        )
        p_status = str(result.get("parse_status") or "none")
        if p_status in {"queued", "running"}:
            return JSONResponse(status_code=202, content={"poll_after_seconds": 2, **result})
        if p_status == "failed":
            err = result.get("parse_error") if isinstance(result.get("parse_error"), dict) else {}
            err_code = int(err.get("status_code") or 422)
            return JSONResponse(
                status_code=err_code if 400 <= err_code < 600 else 422,
                content={
                    "detail": {
                        "source": err.get("source") or "relay_data_plane",
                        "code": err.get("code") or "MATERIAL_PARSE_FAILED",
                        "message": err.get("message") or "Material parsing failed",
                    },
                    **result,
                },
            )
        return JSONResponse(status_code=200, content=result)
    except ParseValidationError as exc:
        raise HTTPException(
            status_code=exc.status_code,
            detail={"source": "relay", "code": exc.code, "message": exc.message},
        ) from exc


@router.post("/materials/{material_id}/slice")
async def slice_material(
    material_id: str,
    body: MaterialSliceRequest,
    request: Request,
    owner: tuple[str, str] = Depends(require_owner_headers),
) -> dict[str, Any]:
    tenant_id, conversation_hash = owner
    if (body.tenant_id and body.tenant_id != tenant_id) or (
        body.conversation_hash and body.conversation_hash != conversation_hash
    ):
        raise HTTPException(
            status_code=403,
            detail={"source": "relay", "code": "OWNER_SCOPE_MISMATCH", "message": "Body tenant/conversation does not match owner headers"},
        )
    try:
        return await _data_plane(request).slice(
            tenant_id=tenant_id,
            conversation_hash=conversation_hash,
            material_id=material_id,
            unit_ids=body.unit_ids,
            section_ids=body.section_ids,
            source_refs=body.source_refs,
            object_types=body.object_types,
            char_ranges=[r.model_dump() for r in body.char_ranges] if body.char_ranges else None,
            start_unit_index=body.start_unit_index,
            end_unit_index=body.end_unit_index,
            context_radius_units=body.context_radius_units,
            max_total_chars=body.max_total_chars,
            max_bytes=body.max_bytes,
            truncate=body.truncate,
        )
    except ParseValidationError as exc:
        raise HTTPException(
            status_code=exc.status_code,
            detail={"source": "relay", "code": exc.code, "message": exc.message},
        ) from exc


@router.get("/materials/{material_id}", response_model=MaterialResponse)
async def get_material(
    material_id: str,
    request: Request,
    owner: tuple[str, str] = Depends(require_owner_headers),
) -> MaterialResponse:
    tenant_id, conversation_hash = owner
    await _data_plane(request).reconcile_material_if_needed(
        material_id=material_id,
        tenant_id=tenant_id,
        conversation_hash=conversation_hash,
    )
    row = await _repo(request).get_material(
        material_id, tenant_id=tenant_id, conversation_hash=conversation_hash
    )
    if not row:
        raise HTTPException(status_code=404, detail="Material not found")
    return await _material_response(request, row)


@router.post("/sessions", response_model=SessionResponse, status_code=status.HTTP_201_CREATED)
async def create_session(
    body: SessionCreateRequest, request: Request,
    idempotency_key: str = Header(alias="Idempotency-Key", min_length=1, max_length=500),
) -> SessionResponse:
    try:
        row = await SessionManager(_execution_services(request)).create(body, idempotency_key)
    except ExecutionRequestError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.detail) from exc
    return _session_response(row)


@router.get("/sessions/{session_id}", response_model=SessionResponse)
async def get_session(
    session_id: UUID,
    request: Request,
    owner: tuple[str, str] = Depends(require_owner_headers),
) -> SessionResponse:
    tenant_id, conversation_hash = owner
    row = await _repo(request).get_session(
        session_id, tenant_id=tenant_id, conversation_hash=conversation_hash
    )
    if not row:
        raise HTTPException(status_code=404, detail="Session not found")
    return _session_response(row)


@router.post("/sessions/{session_id}/requests", response_model=RequestEnvelope)
async def create_request(
    session_id: UUID, body: SessionRequestCreate, request: Request,
    idempotency_key: str = Header(alias="Idempotency-Key", min_length=1, max_length=500),
    owner: tuple[str, str] = Depends(require_owner_headers),
) -> RequestEnvelope:
    try:
        row = await RequestAcceptor(_execution_services(request)).accept(session_id, body, idempotency_key, owner)
    except ExecutionRequestError as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.detail) from exc
    return await _request_envelope_hydrated(request, row)


@router.get("/sessions/{session_id}/requests/{request_id}", response_model=RequestEnvelope)
async def get_request(
    session_id: UUID,
    request_id: UUID,
    request: Request,
    owner: tuple[str, str] = Depends(require_owner_headers),
) -> RequestEnvelope:
    tenant_id, conversation_hash = owner
    await _repo(request).reconcile_request(request_id, tenant_id=tenant_id, conversation_hash=conversation_hash)
    row = await _repo(request).get_request(
        request_id,
        tenant_id=tenant_id,
        conversation_hash=conversation_hash,
        session_id=session_id,
    )
    if not row:
        raise HTTPException(status_code=404, detail="Request not found")
    return await _request_envelope_hydrated(request, row)


@router.get("/sessions/{session_id}/requests/{request_id}/result")
async def get_request_result(
    session_id: UUID,
    request_id: UUID,
    request: Request,
    owner: tuple[str, str] = Depends(require_owner_headers),
) -> Response:
    tenant_id, conversation_hash = owner
    await _repo(request).reconcile_request(request_id, tenant_id=tenant_id, conversation_hash=conversation_hash)
    row = await _repo(request).get_request(
        request_id,
        tenant_id=tenant_id,
        conversation_hash=conversation_hash,
        session_id=session_id,
    )
    if not row:
        raise HTTPException(status_code=404, detail="Request not found")
    env = (await _request_envelope_hydrated(request, row)).model_dump(mode="json")
    http_status = 202 if row["status"] in {"queued", "leased", "running"} else 200
    return Response(content=json_bytes(env), media_type="application/json", status_code=http_status)


@router.get("/sessions/{session_id}/requests/{request_id}/error/raw")
async def get_raw_error(
    session_id: UUID,
    request_id: UUID,
    request: Request,
    owner: tuple[str, str] = Depends(require_owner_headers),
) -> Response:
    tenant_id, conversation_hash = owner
    await _repo(request).reconcile_request(request_id, tenant_id=tenant_id, conversation_hash=conversation_hash)
    row = await _repo(request).get_request(
        request_id,
        tenant_id=tenant_id,
        conversation_hash=conversation_hash,
        session_id=session_id,
    )
    if not row:
        raise HTTPException(status_code=404, detail="Request not found")
    error = row.get("error") if isinstance(row.get("error"), dict) else None
    if not error or not error.get("body_object_id"):
        raise HTTPException(status_code=404, detail="No archived raw error body is available")
    obj = await _repo(request).get_object(
        error["body_object_id"], tenant_id=tenant_id, conversation_hash=conversation_hash
    )
    if not obj:
        raise HTTPException(status_code=404, detail="Raw error object is missing")
    data = await _storage(request).get(obj["storage_id"]).get_bytes(
        ObjectLocation(obj["storage_id"], obj["bucket"], obj["object_key"])
    )
    headers: dict[str, str] = {
        "X-Relay-Error-SHA256": str(error.get("body_sha256") or ""),
        "X-Relay-Error-Source": str(error.get("source") or ""),
    }
    if error.get("upstream_http_status") is not None:
        headers["X-Upstream-HTTP-Status"] = str(error["upstream_http_status"])
    if error.get("upstream_request_id"):
        headers["X-Upstream-Request-Id"] = str(error["upstream_request_id"])
    if error.get("content_encoding"):
        headers["X-Upstream-Content-Encoding"] = str(error["content_encoding"])
    return Response(
        content=data,
        media_type=str(error.get("content_type") or obj.get("content_type") or "application/octet-stream"),
        headers=headers,
    )


@router.post("/sessions/{session_id}/requests/{request_id}/cancel", response_model=RequestEnvelope)
async def cancel_request(
    session_id: UUID,
    request_id: UUID,
    request: Request,
    owner: tuple[str, str] = Depends(require_owner_headers),
) -> RequestEnvelope:
    tenant_id, conversation_hash = owner
    repo = _repo(request)
    row = await repo.get_request(
        request_id,
        tenant_id=tenant_id,
        conversation_hash=conversation_hash,
        session_id=session_id,
    )
    if not row:
        raise HTTPException(status_code=404, detail="Request not found")
    if row["status"] not in {"succeeded", "failed", "cancelled"}:
        await repo.cancel_request(str(request_id), str(session_id))
        row = await repo.get_request(request_id)
    return await _request_envelope_hydrated(request, row)

def _execution_services(request: Request) -> ExecutionServices:
    return ExecutionServices(_repo(request), _settings(request), _storage(request), _route_resolver(request),
                             _provider_files(request), _inline(request), dict(request.headers),
                             request.scope.get("relay.entry_point", "/v2/sessions/{session_id}/requests"))
