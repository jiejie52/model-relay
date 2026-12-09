from __future__ import annotations

import hashlib
import logging
from typing import Any
from uuid import uuid4

from pydantic import ValidationError

from app.materials.document_projection import DOCX, projection_authorized
from app.observability import error as log_error, warning as log_warning
from app.execution_plane.route_resolver import RouteBinding
from app.storage_paths import request_object_path_v2
from app.utils import json_bytes, utcnow


from app.execution_plane.services import ExecutionRequestError

logger = logging.getLogger("model-relay-execution-plane")

_MODALITY_LABELS: dict[str, str] = {
    "text": "文本",
    "image": "图片",
    "document": "文档/文件",
    "audio": "音频",
    "video": "视频",
    "binary": "二进制文件",
}
_MODALITY_DISPLAY_ORDER = ("text", "image", "document", "audio", "video")
_MIME_LABELS: dict[str, str] = {
    "application/pdf": "PDF 文档",
    DOCX: "Word 文档（DOCX）",
}


def format_modality_labels(modalities: set[str] | list[str] | tuple[str, ...]) -> list[str]:
    norm = {str(x).strip().lower() for x in modalities if str(x).strip()}
    ordered = [m for m in _MODALITY_DISPLAY_ORDER if m in norm] + sorted(norm - set(_MODALITY_DISPLAY_ORDER))
    return [_MODALITY_LABELS.get(m, m) for m in ordered]


def build_material_modality_error_detail(
    *,
    model: str,
    content_type: Any,
    modality: str,
    allowed_modalities: set[str] | list[str] | tuple[str, ...],
    filename: str | None = None,
    material_id: str | None = None,
) -> dict[str, Any]:
    mime = str(content_type or "application/octet-stream").split(";", 1)[0].strip().lower()
    modality_label = _MODALITY_LABELS.get(modality, modality)
    file_kind = _MIME_LABELS.get(mime, modality_label)
    allowed_sorted = sorted({str(x).strip().lower() for x in allowed_modalities if str(x).strip()})
    allowed_labels = format_modality_labels(allowed_sorted)
    supported_text = "、".join(allowed_labels) if allowed_labels else "无"
    file_desc = f"文件：{filename}，类型：{mime}" if filename else f"类型：{mime}"
    message = (
        f"模型「{model}」不支持{file_kind}输入（{file_desc}）；"
        f"当前模型仅支持：{supported_text}。"
    )
    detail: dict[str, Any] = {
        "code": "MATERIAL_MODALITY_UNSUPPORTED",
        "message": message,
        "model": model,
        "modality": modality,
        "modality_label": modality_label,
        "content_type": mime,
        "allowed_modalities": allowed_sorted,
        "allowed_modality_labels": allowed_labels,
    }
    if filename:
        detail["filename"] = filename
    if material_id:
        detail["material_id"] = material_id
    return detail


def _contract_allowed_modalities(contract: dict[str, Any] | None) -> set[str]:
    if not isinstance(contract, dict):
        return set()
    return {
        str(x).strip().lower()
        for x in (contract.get("input_modalities") or [])
        if str(x).strip()
    }


def _material_supported_by_contract(content_type: Any, contract: dict[str, Any] | None) -> tuple[bool, str, set[str]]:
    allowed = _contract_allowed_modalities(contract)
    mime = str(content_type or "application/octet-stream").split(";", 1)[0].strip().lower()
    modality = _material_modality(mime)
    if mime == DOCX and projection_authorized(contract):
        modality = "text"
    if not allowed or modality in allowed:
        return True, modality, allowed
    return False, modality, allowed


def check_material_modality_for_contracts(
    *,
    contracts: list[dict[str, Any]] | tuple[dict[str, Any], ...],
    model: str,
    content_type: Any,
    filename: str | None = None,
    material_id: str | None = None,
) -> dict[str, Any] | None:
    """Return a structured client error detail if none of the eligible contracts allow the material."""
    if not contracts:
        return None
    allowed_union: set[str] = set()
    last_modality = _material_modality(content_type)
    for contract in contracts:
        supported, modality, allowed = _material_supported_by_contract(content_type, contract)
        last_modality = modality
        allowed_union.update(allowed)
        if supported:
            return None
    if not allowed_union:
        return None
    return build_material_modality_error_detail(
        model=model,
        content_type=content_type,
        modality=last_modality,
        allowed_modalities=allowed_union,
        filename=filename,
        material_id=material_id,
    )

async def _store_request_json_artifact(
    services,
    *,
    tenant_id: str,
    conversation_hash: str,
    session_id: str,
    request_id: str,
    filename: str,
    value: Any,
) -> str:
    """Persist an immutable Request-side JSON artifact and return relay_objects.id."""
    object_id = f"obj_{uuid4().hex}"
    raw = json_bytes(value)
    digest = hashlib.sha256(raw).hexdigest()
    path = request_object_path_v2(
        services.settings, tenant_id, conversation_hash, session_id, request_id, filename
    )
    backend = services.storage.get(services.settings.default_storage_id)
    location = await backend.put_bytes(path, raw, content_type="application/json")
    await services.repo.create_object(
        {
            "id": object_id,
            "tenant_id": tenant_id,
            "conversation_hash": conversation_hash,
            "storage_id": location.storage_id,
            "bucket": location.bucket,
            "object_key": location.key,
            "sha256": digest,
            "size_bytes": len(raw),
            "content_type": "application/json",
            "created_at": utcnow().isoformat(),
        }
    )
    return object_id


def _validation_error_summary(exc: ValidationError) -> list[dict[str, Any]]:
    """Return Pydantic diagnostics without echoing caller payloads into logs.

    ``ValidationError.errors()`` includes an ``input`` field by default. For
    Material API failures that input can be a large base64 file payload or a
    temporary URL carrying credentials in its query string. Keep only the
    structural location/type/message required for operations.
    """
    summary: list[dict[str, Any]] = []
    for item in exc.errors(include_url=False):
        summary.append(
            {
                "loc": [str(part) for part in item.get("loc", ())],
                "type": item.get("type"),
                "msg": item.get("msg"),
            }
        )
    return summary


def _material_modality(content_type: Any) -> str:
    mime = str(content_type or "application/octet-stream").split(";", 1)[0].strip().lower()
    if mime.startswith("text/") or mime in {"application/json", "application/xml", "application/yaml", "application/x-yaml"}:
        return "text"
    if mime.startswith("image/"):
        return "image"
    if mime.startswith("video/"):
        return "video"
    if mime.startswith("audio/"):
        return "audio"
    if mime == "application/pdf" or mime.startswith("application/"):
        return "document"
    return "binary"


async def _validate_materials_for_route(
    services,
    *,
    material_ids: list[str],
    tenant_id: str,
    conversation_hash: str,
    route: RouteBinding,
) -> None:
    repo = services.repo
    file_adapter = services.provider_files.maybe_get(route.connection_id)
    for material_id in material_ids:
        material = await repo.get_material(
            material_id, tenant_id=tenant_id, conversation_hash=conversation_hash
        )
        if not material or material.get("status") in {
            "failed", "deleted", "reupload_required", "receiving", "binding"
        }:
            log_warning(
                logger,
                "material_route_validation_failed",
                material_id=material_id,
                provider=route.provider,
                model=route.model,
                route_revision=route.route_revision,
                connection_id=route.connection_id,
                reason="material_not_usable",
                failure_class="client",
            )
            raise ExecutionRequestError(status_code=409, detail={
                "code": "MATERIAL_NOT_USABLE",
                "message": "提交的材料当前不可用或尚未准备就绪，请检查状态或重新上传后再试。",
                "material_id": material_id,
                **({"filename": material.get("filename")} if isinstance(material, dict) and material.get("filename") else {}),
            })

        contract = route.capability_contract if isinstance(route.capability_contract, dict) else {}
        supported, modality, allowed_modalities = _material_supported_by_contract(
            material.get("content_type"), contract
        )
        if not supported:
            log_warning(
                logger,
                "material_capability_validation_failed",
                material_id=material_id,
                provider=route.provider,
                model=route.model,
                offering_id=route.offering_id,
                channel_id=route.channel_id,
                content_type=material.get("content_type"),
                modality=modality,
                allowed_modalities=sorted(allowed_modalities),
                failure_class="client",
            )
            raise ExecutionRequestError(
                status_code=409,
                detail=build_material_modality_error_detail(
                    model=route.model,
                    content_type=material.get("content_type"),
                    modality=modality,
                    allowed_modalities=allowed_modalities,
                    filename=str(material.get("filename") or "") or None,
                    material_id=material_id,
                ),
            )

        desired_binding = None
        if file_adapter is not None:
            desired_binding = await repo.get_provider_binding(
                material_id=material_id,
                connection_id=route.connection_id,
                account_scope_hash=file_adapter.account_scope_hash,
            )
            from app.execution_plane.material_reachability import binding_reachable
            if binding_reachable(desired_binding,connection_id=route.connection_id,account_scope_hash=file_adapter.account_scope_hash,
                    transports=contract.get('metadata',{}).get('material_transport',{}).get('supported_material_transports',[])):
                continue

        fallback = await repo.get_material_fallback(material_id)
        if fallback:
            if str(material.get("target_connection_id") or "") != route.connection_id:
                log_warning(
                    logger,
                    "material_route_rebind_required",
                    material_id=material_id,
                    provider=route.provider,
                    model=route.model,
                    route_revision=route.route_revision,
                    connection_id=route.connection_id,
                    existing_connection_id=material.get("target_connection_id"),
                    fallback_available=True,
                )
            continue

        log_error(
            logger,
            "material_route_validation_failed",
            material_id=material_id,
            provider=route.provider,
            model=route.model,
            route_revision=route.route_revision,
            connection_id=route.connection_id,
            existing_connection_id=material.get("target_connection_id"),
            reason="no_binding_for_route_and_no_fallback",
            failure_class="client",
        )
        raise ExecutionRequestError(
            status_code=409,
            detail={
                "code": "MATERIAL_UNREACHABLE_FOR_SCOPE",
                "message": "提交的材料未绑定当前可用模型渠道且缺少可恢复副本，请重新上传后再试。",
                "material_id": material_id,
                "recovery": "MATERIAL_REUPLOAD_REQUIRED",
            },
        )

