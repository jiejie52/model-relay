from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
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
    if mime == "application/vnd.relay.multimodal-sequence+json":
        modality = "text"
    else:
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
    for item in exc.errors(include_url=False, include_input=False, include_context=False):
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


@dataclass
class MaterialValidationSnapshot:
    """Request-scoped immutable-view cache for execution-plane material validation."""

    tenant_id: str
    conversation_hash: str
    materials_by_id: dict[str, dict[str, Any]]
    fallbacks_by_id: dict[str, dict[str, Any]]
    bindings_by_scope: dict[tuple[str, str], dict[str, dict[str, Any]]] = field(default_factory=dict)
    _fetched_binding_ids: dict[tuple[str, str], set[str]] = field(default_factory=dict)

    async def bindings_for(
        self,
        repo: Any,
        material_ids: list[str],
        *,
        connection_id: str,
        account_scope_hash: str,
    ) -> dict[str, dict[str, Any]]:
        scope_key = (connection_id, account_scope_hash)
        scope_entry = self.bindings_by_scope.setdefault(scope_key, {})
        fetched_ids = self._fetched_binding_ids.setdefault(scope_key, set())
        missing = [
            str(mid)
            for mid in dict.fromkeys(material_ids)
            if str(mid) and str(mid) not in fetched_ids
        ]
        if not missing:
            return scope_entry
        if hasattr(repo, "get_provider_bindings_map"):
            fetched = await repo.get_provider_bindings_map(
                missing,
                connection_id=connection_id,
                account_scope_hash=account_scope_hash,
            )
            scope_entry.update(fetched)
        else:
            rows = await asyncio.gather(
                *(
                    repo.get_provider_binding(
                        material_id=mid,
                        connection_id=connection_id,
                        account_scope_hash=account_scope_hash,
                    )
                    for mid in missing
                )
            )
            for mid, row in zip(missing, rows):
                if row:
                    scope_entry[mid] = row
        fetched_ids.update(missing)
        return scope_entry


async def _fallback_gather_materials(
    repo: Any,
    material_ids: list[str],
    tenant_id: str,
    conversation_hash: str,
) -> dict[str, dict[str, Any]]:
    rows = await asyncio.gather(
        *(
            repo.get_material(mid, tenant_id=tenant_id, conversation_hash=conversation_hash)
            for mid in material_ids
        )
    )
    return {mid: row for mid, row in zip(material_ids, rows) if row}


async def _fallback_gather_fallbacks(repo: Any, material_ids: list[str]) -> dict[str, dict[str, Any]]:
    rows = await asyncio.gather(*(repo.get_material_fallback(mid) for mid in material_ids))
    return {mid: row for mid, row in zip(material_ids, rows) if row}


_COMPOSITE_MODALITY_CONTENT_TYPES: dict[str, str] = {
    "text": "text/plain",
    "image": "image/png",
    "audio": "audio/mpeg",
    "video": "video/mp4",
    "document": "application/pdf",
}


def _composite_visual_ids(material: dict[str, Any]) -> list[str]:
    col = material.get("referenced_visual_material_ids")
    if isinstance(col, list) and col:
        return [str(x) for x in col if str(x)]
    meta = material.get("metadata") if isinstance(material.get("metadata"), dict) else {}
    dp = meta.get("_relay_material_data_plane") if isinstance(meta.get("_relay_material_data_plane"), dict) else {}
    return [str(x) for x in (dp.get("visual_material_ids") or ()) if str(x)]


def _composite_declared_modalities(material: dict[str, Any]) -> list[str]:
    col = material.get("declared_modalities")
    if isinstance(col, list) and col:
        return [str(x).strip().lower() for x in col if str(x).strip()]
    meta = material.get("metadata") if isinstance(material.get("metadata"), dict) else {}
    dp = meta.get("_relay_material_data_plane") if isinstance(meta.get("_relay_material_data_plane"), dict) else {}
    if isinstance(dp.get("declared_modalities"), list) and dp["declared_modalities"]:
        return [str(x).strip().lower() for x in dp["declared_modalities"] if str(x).strip()]
    return []


async def prefetch_materials_for_validation(
    services: Any,
    *,
    material_ids: list[str],
    tenant_id: str,
    conversation_hash: str,
) -> MaterialValidationSnapshot:
    """Concurrently prefetch ``relay_materials`` and ``material_fallback_objects`` once per request."""
    unique_ids = [str(x) for x in dict.fromkeys(material_ids or ()) if str(x)]
    if not unique_ids:
        return MaterialValidationSnapshot(tenant_id, conversation_hash, {}, {})
    repo = services.repo
    mat_coro = (
        repo.get_materials_map(unique_ids, tenant_id=tenant_id, conversation_hash=conversation_hash)
        if hasattr(repo, "get_materials_map")
        else _fallback_gather_materials(repo, unique_ids, tenant_id, conversation_hash)
    )
    fb_coro = (
        repo.get_material_fallbacks_map(unique_ids)
        if hasattr(repo, "get_material_fallbacks_map")
        else _fallback_gather_fallbacks(repo, unique_ids)
    )
    materials_map, fallbacks_map = await asyncio.gather(mat_coro, fb_coro)

    # Prefetch referenced child visual rows & fallbacks for any composite material in the same snapshot.
    child_ids: list[str] = []
    for mid in unique_ids:
        row = materials_map.get(mid)
        if row and row.get("material_kind") == "multimodal_sequence":
            for cid in _composite_visual_ids(row):
                if cid not in materials_map:
                    child_ids.append(cid)
    child_ids = list(dict.fromkeys(child_ids))
    if child_ids:
        child_mat_coro = (
            repo.get_materials_map(child_ids, tenant_id=tenant_id, conversation_hash=conversation_hash)
            if hasattr(repo, "get_materials_map")
            else _fallback_gather_materials(repo, child_ids, tenant_id, conversation_hash)
        )
        child_fb_coro = (
            repo.get_material_fallbacks_map(child_ids)
            if hasattr(repo, "get_material_fallbacks_map")
            else _fallback_gather_fallbacks(repo, child_ids)
        )
        child_mats, child_fbs = await asyncio.gather(child_mat_coro, child_fb_coro)
        materials_map.update(child_mats)
        fallbacks_map.update(child_fbs)

    return MaterialValidationSnapshot(tenant_id, conversation_hash, materials_map, fallbacks_map)


async def _validate_materials_for_route(
    services,
    *,
    material_ids: list[str],
    tenant_id: str,
    conversation_hash: str,
    route: RouteBinding,
    snapshot: MaterialValidationSnapshot | None = None,
    session: dict[str, Any] | None = None,
) -> None:
    if not material_ids:
        return
    repo = services.repo
    if snapshot is None:
        snapshot = await prefetch_materials_for_validation(
            services,
            material_ids=material_ids,
            tenant_id=tenant_id,
            conversation_hash=conversation_hash,
        )
    all_check_ids = list(dict.fromkeys(material_ids))
    for mid in list(all_check_ids):
        row = snapshot.materials_by_id.get(str(mid))
        if row and row.get("material_kind") == "multimodal_sequence":
            all_check_ids.extend(cid for cid in _composite_visual_ids(row) if cid not in all_check_ids)
    file_adapter = services.provider_files.maybe_get(route.connection_id)
    bindings_map: dict[str, dict[str, Any]] = {}
    if file_adapter is not None:
        bindings_map = await snapshot.bindings_for(
            repo,
            all_check_ids,
            connection_id=route.connection_id,
            account_scope_hash=file_adapter.account_scope_hash,
        )
    total_composite_visuals = 0
    max_total_visuals = int(getattr(services.settings, "material_max_total_visuals_per_request", 128) or 128)
    for material_id in material_ids:
        material = snapshot.materials_by_id.get(str(material_id))
        from app.materials.status import UNUSABLE_WITH_INFLIGHT, is_material_retiring

        if is_material_retiring(material):
            raise ExecutionRequestError(status_code=409, detail={
                "code": "MATERIAL_RETIRING",
                "message": "提交的材料已过期正在回收，请重新上传或物化后再试。",
                "material_id": material_id,
                **({"filename": material.get("filename")} if isinstance(material, dict) and material.get("filename") else {}),
            })
        if not material or material.get("status") in UNUSABLE_WITH_INFLIGHT:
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

        mat_meta = material.get("metadata") if isinstance(material.get("metadata"), dict) else {}
        mat_intent = mat_meta.get("_relay_material_intent") if isinstance(mat_meta.get("_relay_material_intent"), dict) else {}
        mat_kind = str(material.get("material_kind") or "atomic")
        if mat_kind == "source_document" or mat_intent.get("purpose") == "source_document":
            raise ExecutionRequestError(
                status_code=409,
                detail={
                    "code": "SOURCE_DOCUMENT_REQUIRES_MATERIALIZE",
                    "message": "source_document 材料不可直接用于模型推理，请先调用 /v2/materials/materialize 物化。",
                    "material_id": material_id,
                },
            )

        contract = route.capability_contract if isinstance(route.capability_contract, dict) else {}
        if mat_kind == "multimodal_sequence":
            if session is not None:
                placement_ver = ((session.get("metadata") or {}).get("_relay_material_placement") or {}).get("contract_version")
                if placement_ver != "material-placement/3":
                    raise ExecutionRequestError(
                        status_code=409,
                        detail={
                            "code": "MATERIAL_PLACEMENT_UPGRADE_REQUIRED",
                            "message": "当前 Session 使用旧版 material-placement 契约，不支持复合多模态材料，请新建 Session。",
                            "material_id": material_id,
                        },
                    )
            prof = route.protocol_profile if isinstance(route.protocol_profile, dict) else {}
            if prof.get("supports_composite_multimodal_sequence") is not True:
                raise ExecutionRequestError(
                    status_code=422,
                    detail={
                        "code": "PROTOCOL_COMPOSITE_SEQUENCE_UNSUPPORTED",
                        "message": "当前协议配置未认证支持复合多模态序列。",
                        "material_id": material_id,
                    },
                )
            vis_ids = _composite_visual_ids(material)
            declared_mods = _composite_declared_modalities(material)
            if not declared_mods:
                raise ExecutionRequestError(
                    status_code=422,
                    detail={
                        "code": "COMPOSITE_METADATA_INVALID",
                        "message": "复合多模态材料缺少 declared_modalities 声明。",
                        "material_id": material_id,
                    },
                )
            if vis_ids and "image" not in declared_mods and "video" not in declared_mods:
                raise ExecutionRequestError(
                    status_code=422,
                    detail={
                        "code": "COMPOSITE_METADATA_INVALID",
                        "message": "复合多模态材料包含视觉子引用但 declared_modalities 未声明视觉模态。",
                        "material_id": material_id,
                    },
                )
            total_composite_visuals += len(vis_ids)
            if total_composite_visuals > max_total_visuals:
                raise ExecutionRequestError(
                    status_code=422,
                    detail={
                        "code": "MATERIAL_VISUAL_LIMIT_EXCEEDED",
                        "message": f"请求引用的衍生视觉子材料总数超过上限 ({max_total_visuals})。",
                        "material_id": material_id,
                    },
                )
            for dmod in declared_mods:
                probe_ct = _COMPOSITE_MODALITY_CONTENT_TYPES.get(dmod)
                if not probe_ct:
                    raise ExecutionRequestError(
                        status_code=422,
                        detail={
                            "code": "COMPOSITE_METADATA_INVALID",
                            "message": f"复合多模态材料声明了未知模态: {dmod}",
                            "material_id": material_id,
                        },
                    )
                mod_ok, mod_name, mod_allowed = _material_supported_by_contract(probe_ct, contract)
                if not mod_ok:
                    raise ExecutionRequestError(
                        status_code=409,
                        detail=build_material_modality_error_detail(
                            model=route.model,
                            content_type=probe_ct,
                            modality=mod_name,
                            allowed_modalities=mod_allowed,
                            filename=str(material.get("filename") or "") or None,
                            material_id=material_id,
                        ),
                    )
            if not material.get("composite_object_id") or not snapshot.fallbacks_by_id.get(str(material_id)):
                raise ExecutionRequestError(
                    status_code=409,
                    detail={
                        "code": "MATERIAL_UNREACHABLE_FOR_SCOPE",
                        "message": "复合多模态材料本体未落盘或缺少可恢复对象副本。",
                        "material_id": material_id,
                        "recovery": "MATERIAL_REUPLOAD_REQUIRED",
                    },
                )
            from app.execution_plane.material_reachability import binding_reachable

            supported_transports = contract.get("metadata", {}).get("material_transport", {}).get("supported_material_transports", [])
            for cid in vis_ids:
                crow = snapshot.materials_by_id.get(cid)
                if is_material_retiring(crow):
                    raise ExecutionRequestError(
                        status_code=409,
                        detail={
                            "code": "MATERIAL_RETIRING",
                            "message": "复合多模态引用的视觉子材料已过期正在回收，请重新物化后再试。",
                            "material_id": cid,
                            "parent_material_id": material_id,
                        },
                    )
                if not crow or crow.get("status") in UNUSABLE_WITH_INFLIGHT:
                    raise ExecutionRequestError(
                        status_code=409,
                        detail={
                            "code": "MATERIAL_NOT_USABLE",
                            "message": "复合多模态引用的视觉子材料当前不可用或已失效。",
                            "material_id": cid,
                            "parent_material_id": material_id,
                        },
                    )
                if file_adapter is not None:
                    cbinding = bindings_map.get(cid)
                    if binding_reachable(
                        cbinding,
                        connection_id=route.connection_id,
                        account_scope_hash=file_adapter.account_scope_hash,
                        transports=supported_transports,
                    ):
                        continue
                if snapshot.fallbacks_by_id.get(cid):
                    continue
                raise ExecutionRequestError(
                    status_code=409,
                    detail={
                        "code": "MATERIAL_UNREACHABLE_FOR_SCOPE",
                        "message": "复合多模态引用的视觉子材料未绑定当前渠道且缺少可恢复副本。",
                        "material_id": cid,
                        "parent_material_id": material_id,
                        "recovery": "MATERIAL_REUPLOAD_REQUIRED",
                    },
                )
            continue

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

        if file_adapter is not None:
            desired_binding = bindings_map.get(str(material_id))
            from app.execution_plane.material_reachability import binding_reachable
            if binding_reachable(desired_binding,connection_id=route.connection_id,account_scope_hash=file_adapter.account_scope_hash,
                    transports=contract.get('metadata',{}).get('material_transport',{}).get('supported_material_transports',[])):
                continue

        fallback = snapshot.fallbacks_by_id.get(str(material_id))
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

