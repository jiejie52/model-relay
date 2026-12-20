from __future__ import annotations
from app.observability import now_ms, elapsed_ms
from app.runtime.condition_verifier import route_revision
from app.protocol_adapters.wire_projection.gemini_physical import uses_inline_cache_transport_layout, uses_request_material_cache_candidates_layout

from datetime import datetime, timezone
import asyncio
import base64
import hashlib
import json
import logging
from typing import Any

from app.protocol_adapters.base import ProviderRequestError
from app.core.provider_binding_state import provider_binding_is_usable
from app.observability import error as log_error, info as log_info, warning as log_warning
from app.utils import safe_segment, utcnow
from app.v2_repository import RelayV2Repository
from app.protocol_adapters.wire_projection.gemini_physical import GEMINI_PHYSICAL_LAYOUT_VERSION_V9
from app.materials.fallback_storage import FallbackObjectStorage
from app.materials.projection_store import reusable_inline_data
from app.materials.document_projection import DOCX, projection_authorized, prepare_document_binding
from app.materials.gemini_cache_projection import GEMINI_CACHE_PROJECTION_VERSION, GEMINI_CACHE_PROJECTION_VERSION_V3, GEMINI_INLINE_CACHE_REPRESENTATION, plan_gemini_cache_materials, plan_gemini_cache_materials_legacy, select_gemini_inline_cache_material_ids
from app.materials.gemini_transport import GEMINI_EXTERNAL_URL_REPRESENTATION, GEMINI_FILES_REPRESENTATION, GeminiTransportDecision, decide_gemini_request_transport, external_url_binding, project_gemini_external_url_filename, project_gemini_input_content_type
from app.materials.provider_files.base import MaterialFile
from app.materials.provider_files.registry import ProviderFileRegistry


logger = logging.getLogger("model-relay-material-bindings")


class MaterialBinder:
    def __init__(
        self,
        repo: RelayV2Repository,
        fallback: FallbackObjectStorage,
        file_adapters: ProviderFileRegistry,
    ) -> None:
        self.repo = repo
        self.fallback = fallback
        self.file_adapters = file_adapters

    async def freeze_for_request(
        self,
        *,
        material_ids: list[str],
        connection_id: str,
        tenant_id: str,
        conversation_hash: str,
        existing_snapshot: list[dict[str, Any]] | None = None,
        request_id: str | None = None,
        session_id: str | None = None,
        account_scope_id: str | None = None,
        provider: str | None = None,
        protocol: str | None = None,
        gemini_inline_cache_strategy: bool = False,
        gemini_session_material_ids: list[str] | None = None,
        document_projection_contract: dict[str, Any] | None = None,
        transport_policy: dict[str, Any] | None = None,
        context_policy: str | None = None,
        effective_wire_protocol: str | None = None,
        explicit_cache_material_mode: str | None = None,
        requested_cache_mode: str | None = None,
        composite_text_bytes: int = 0,
        history_estimated_bytes: int = 0,
        cache_budget_bytes: int | None = None,
    ) -> list[dict[str, Any]]:
        # Once a Request has frozen bindings, retries reuse those exact provider
        # identities instead of silently switching generations. The frozen
        # snapshot must still belong to the Session's private route.
        adapter = self.file_adapters.maybe_get(connection_id)
        is_explicit_turn = str(context_policy or "").strip().lower() == "explicit"
        effective_proto = str(effective_wire_protocol or protocol or "").strip().lower()
        aux_inline_max = int(
            getattr(self.fallback.settings, "auxiliary_inline_max_bytes", 4 * 1024 * 1024)
            or 4 * 1024 * 1024
        )
        files_only = (
            (transport_policy or {}).get("supported_material_transports") == ["provider_files_api"]
            and not (is_explicit_turn and effective_proto == "gemini_native")
        )
        if existing_snapshot:
            for item in existing_snapshot:
                frozen_connection = str(item.get("connection_id") or "")
                if frozen_connection != connection_id:
                    log_error(
                        logger,
                        "route_binding_mismatch",
                        request_id=request_id,
                        session_id=session_id,
                        material_id=item.get("material_id"),
                        expected_connection_id=connection_id,
                        frozen_connection_id=frozen_connection,
                        failure_class="relay_validation",
                    )
                    raise ProviderRequestError(
                        "ROUTE_BINDING_MISMATCH",
                        "Frozen material binding does not match the Session route",
                    )
                expected_scope = adapter.account_scope_hash if adapter is not None else account_scope_id
                if expected_scope:
                    frozen_scope = str(item.get("account_scope_hash") or "")
                    if frozen_scope != expected_scope:
                        log_error(
                            logger,
                            "route_binding_mismatch",
                            request_id=request_id,
                            session_id=session_id,
                            material_id=item.get("material_id"),
                            connection_id=connection_id,
                            expected_account_scope_hash=expected_scope,
                            frozen_account_scope_hash=frozen_scope,
                            failure_class="relay_validation",
                        )
                        raise ProviderRequestError(
                            "ROUTE_BINDING_MISMATCH",
                            "Frozen material binding belongs to a different Provider account scope",
                        )
            return [dict(item) for item in existing_snapshot]

        unique_ids = [str(x) for x in dict.fromkeys(material_ids or ()) if str(x)]
        materials_map: dict[str, dict[str, Any]] = {}
        fallbacks_map: dict[str, dict[str, Any]] = {}
        bindings_map: dict[str, dict[str, Any]] = {}
        if unique_ids:
            mat_coro = (
                self.repo.get_materials_map(unique_ids, tenant_id=tenant_id, conversation_hash=conversation_hash)
                if hasattr(self.repo, "get_materials_map")
                else asyncio.gather(*(self.repo.get_material(mid, tenant_id=tenant_id, conversation_hash=conversation_hash) for mid in unique_ids))
            )
            fb_coro = (
                self.repo.get_material_fallbacks_map(unique_ids)
                if hasattr(self.repo, "get_material_fallbacks_map")
                else asyncio.gather(*(self.repo.get_material_fallback(mid) for mid in unique_ids))
            )
            coros: list[Any] = [mat_coro, fb_coro]
            prefetch_scope = adapter.account_scope_hash if adapter is not None else account_scope_id
            if prefetch_scope:
                bind_kwargs: dict[str, Any] = {
                    "connection_id": connection_id,
                    "account_scope_hash": prefetch_scope,
                }
                if adapter is None:
                    bind_kwargs["purpose"] = "inference_input"
                bind_coro = (
                    self.repo.get_provider_bindings_map(unique_ids, **bind_kwargs)
                    if hasattr(self.repo, "get_provider_bindings_map")
                    else asyncio.gather(
                        *(
                            self.repo.get_provider_binding(material_id=mid, **bind_kwargs)
                            for mid in unique_ids
                        )
                    )
                )
                coros.append(bind_coro)
            fetched = await asyncio.gather(*coros)
            raw_mats, raw_fbs = fetched[0], fetched[1]
            materials_map = raw_mats if isinstance(raw_mats, dict) else {mid: r for mid, r in zip(unique_ids, raw_mats) if r}
            fallbacks_map = raw_fbs if isinstance(raw_fbs, dict) else {mid: r for mid, r in zip(unique_ids, raw_fbs) if r}
            if prefetch_scope:
                raw_binds = fetched[2]
                bindings_map = raw_binds if isinstance(raw_binds, dict) else {mid: r for mid, r in zip(unique_ids, raw_binds) if r}
            from app.materials.resolver import current_material_io_cache
            io_cache = current_material_io_cache()
            if io_cache is not None:
                io_cache.materials_by_id.update(materials_map)
                io_cache.fallbacks_by_id.update(fallbacks_map)

        from app.materials.status import UNUSABLE_TERMINAL_OR_RETIRING, is_material_retiring

        materials: list[dict[str, Any]] = []
        for material_id in material_ids:
            material = materials_map.get(str(material_id))
            if not material:
                raise ProviderRequestError("MATERIAL_NOT_FOUND", f"Material not found: {material_id}")
            if is_material_retiring(material):
                raise ProviderRequestError(
                    "MATERIAL_RETIRING",
                    f"Material is retiring and cannot be used: {material_id}",
                )
            if material.get("status") in UNUSABLE_TERMINAL_OR_RETIRING:
                raise ProviderRequestError(
                    "MATERIAL_REUPLOAD_REQUIRED",
                    f"Material is not usable and must be uploaded again: {material_id}",
                )
            materials.append(material)

        gemini_decision: GeminiTransportDecision | None = None
        gemini_inline_cache_ids: set[str] = set()
        comp_text_bytes = max(0, int(composite_text_bytes or 0))
        all_material_sizes: list[int] = []
        for _mat in materials:
            _rs = _mat.get("actual_size") if _mat.get("actual_size") is not None else _mat.get("size_bytes")
            all_material_sizes.append(max(0, int(_rs or 0)))
        kimi_explicit_total_bytes = sum(all_material_sizes) + comp_text_bytes
        if adapter is not None and str(getattr(adapter, "provider", "") or "").lower() == "gemini":
            sizes: list[int] = []
            for material in materials:
                raw_size = material.get("actual_size")
                if raw_size is None:
                    raw_size = material.get("size_bytes")
                if raw_size is None:
                    raise ProviderRequestError(
                        "MATERIAL_SIZE_MISSING",
                        f"Relay has no authoritative byte size for material {material.get('id')}",
                    )
                sizes.append(int(raw_size))
            configured_transport = (transport_policy or {}).get("supported_material_transports")
            explicit_total_bytes = sum(sizes) + comp_text_bytes
            effective_cache_budget = int(
                cache_budget_bytes
                or getattr(self.fallback.settings, "relay_inline_cache_budget_bytes", 60 * 1024 * 1024)
                or 60 * 1024 * 1024
            )
            def _gemini_inline_mime_ok(m: dict[str, Any]) -> bool:
                mm = str(m.get("content_type") or "").split(";", 1)[0].strip().lower()
                return mm.startswith(("image/", "text/")) or mm in {"application/json", "application/xml", "application/pdf"}

            inline_native_prefix_eligible = (
                effective_proto in {"gemini_native", "gemini_interactions"}
                and str(explicit_cache_material_mode or "").strip().lower() == "inline_bytes_only"
                and str(requested_cache_mode or "auto").strip().lower() != "off"
                and str(context_policy or "conversation").strip().lower() == "conversation"
                and bool(materials)
                and (not configured_transport or "inline_data" in configured_transport)
                and all(fallbacks_map.get(str(m.get("id") or "")) for m in materials)
                and all(_gemini_inline_mime_ok(m) for m in materials)
                and (max(0, int(history_estimated_bytes or 0)) + explicit_total_bytes) <= effective_cache_budget
            )
            if (
                is_explicit_turn
                and effective_proto == "gemini_native"
                and materials
                and explicit_total_bytes <= aux_inline_max
            ):
                gemini_decision = GeminiTransportDecision(
                    mode="inline_cache_no_files",
                    total_bytes=explicit_total_bytes,
                    threshold_bytes=aux_inline_max,
                    source="explicit_auxiliary_inline_direct",
                )
            elif inline_native_prefix_eligible:
                gemini_decision = GeminiTransportDecision(
                    mode="inline_cache_no_files",
                    total_bytes=explicit_total_bytes,
                    threshold_bytes=effective_cache_budget,
                    source="inline_bytes_only_native_prefix",
                )
            else:
                gemini_decision = decide_gemini_request_transport(
                    material_sizes=sizes,
                    threshold_bytes=int((transport_policy or {}).get("external_url_max_total_bytes", (transport_policy or {}).get("threshold_bytes")) or
                        getattr(self.fallback.settings, "gemini_cache_inline_fallback_limit_bytes", 70 * 1024 * 1024)),
                    threshold_inclusive=bool((transport_policy or {}).get("threshold_inclusive", False)),
                    supported_material_transports=configured_transport,
                )
            if gemini_inline_cache_strategy and not configured_transport:
                gemini_inline_cache_ids = set(
                    select_gemini_inline_cache_material_ids(
                        material_rows=materials,
                        session_material_ids=gemini_session_material_ids or [],
                        inline_limit_bytes=gemini_decision.threshold_bytes,
                    )
                )
            elif not configured_transport:
                # Layout/2-5 Sessions keep the historical Files-first request
                # behavior. Layout/7 is also intentionally routed through this
                # compatibility branch in 4.3.2 so already-frozen 4.3.1 Sessions
                # are not silently upgraded; new Sessions receive layout/8.
                gemini_decision = GeminiTransportDecision(
                    mode="gemini_files",
                    total_bytes=gemini_decision.total_bytes,
                    threshold_bytes=gemini_decision.threshold_bytes,
                    source="gemini_files_preferred_legacy_layout",
                )
            log_info(
                logger,
                "gemini_request_size_authoritative",
                request_id=request_id,
                session_id=session_id,
                connection_id=connection_id,
                material_count=len(materials),
                material_total_bytes=gemini_decision.total_bytes,
                cache_inline_fallback_limit_bytes=gemini_decision.threshold_bytes,
                selected_transport=gemini_decision.mode,
                cache_inline_material_count=len(gemini_inline_cache_ids),
                files_api_inference_count=(
                    0
                    if gemini_decision.mode == "inline_cache_no_files"
                    else len([m for m in materials if str(m.get("id") or "") not in gemini_inline_cache_ids])
                ),
                decision_source=gemini_decision.source,
            )

        if adapter is None:
            prefetched_fallback_bounds: dict[str, dict[str, Any]] = {}
            docx_authorized = projection_authorized(document_projection_contract)
            non_docx_ids: list[str] = []
            seen_non_docx: set[str] = set()
            for material in materials:
                mid = str(material["id"])
                is_docx = str(material.get("content_type") or "").split(";", 1)[0].lower() == DOCX
                if not fallbacks_map.get(mid):
                    non_docx_ids = []
                    break
                if is_docx and docx_authorized:
                    continue
                if account_scope_id and mid not in seen_non_docx:
                    seen_non_docx.add(mid)
                    non_docx_ids.append(mid)
            if account_scope_id and non_docx_ids:
                bind_sem = asyncio.Semaphore(
                    min(8, max(2, int(getattr(self.fallback.settings, "supabase_batch_concurrency", 4) or 4) * 2))
                )

                async def _bind_one(mid: str) -> tuple[str, dict[str, Any]]:
                    async with bind_sem:
                        mat_row = materials_map[mid]
                        fb_row = fallbacks_map[mid]
                        bound = await self._ensure_responses_fallback_binding(
                            material=mat_row,
                            fallback=fb_row,
                            connection_id=connection_id,
                            account_scope_hash=account_scope_id,
                            provider=provider,
                            protocol=protocol,
                            transport_policy=transport_policy,
                            prefetched_binding=bindings_map.get(mid),
                            prefetched_ready=True,
                        )
                        return mid, bound

                bound_pairs = await asyncio.gather(*(_bind_one(mid) for mid in non_docx_ids))
                prefetched_fallback_bounds = dict(bound_pairs)
                if io_cache is not None:
                    for mid, bound in bound_pairs:
                        cached_mat = io_cache.materials_by_id.get(mid)
                        if cached_mat is not None:
                            cached_mat = dict(cached_mat)
                            cached_mat.update(
                                status="ready_provider",
                                binding_generation=bound.get("generation"),
                                durability="relay_backed",
                            )
                            io_cache.materials_by_id[mid] = cached_mat

        snapshots: list[dict[str, Any]] = []
        for material in materials:
            material_id = str(material["id"])

            if (str(material.get("content_type") or "").split(";", 1)[0].lower() == DOCX
                    and projection_authorized(document_projection_contract)):
                fallback = fallbacks_map.get(material_id)
                if not fallback:
                    raise ProviderRequestError("MATERIAL_REUPLOAD_REQUIRED", "DOCX bridge requires original Relay bytes")
                try:
                    projected = await prepare_document_binding(
                        repo=self.repo, fallback_store=self.fallback, material=material, fallback=fallback,
                        connection_id=connection_id,
                        account_scope_hash=(adapter.account_scope_hash if adapter else (account_scope_id or "relay-fallback")),
                        tenant_id=tenant_id, conversation_hash=conversation_hash, session_id=session_id,
                    )
                except ProviderRequestError as exc:
                    if exc.code != "DOCX_PROJECTION_INELIGIBLE":
                        raise
                    native_mimes = ((document_projection_contract or {}).get("metadata") or {}).get(
                        "native_material_mime_types", [])
                    if not isinstance(native_mimes, (list, tuple)) or DOCX not in native_mimes:
                        raise
                    log_warning(logger, "document_projection_ineligible", material_id=material_id,
                                session_id=session_id, reason=exc.message)
                    projected = None
                if projected is not None:
                    if gemini_decision is not None:
                        from app.materials.resolver import MaterialResolver
                        data = await MaterialResolver(self.repo, self.fallback.storage, self.fallback.settings).read_bound_text(
                            projected, tenant_id=tenant_id, conversation_hash=conversation_hash)
                        if files_only:
                            result = await adapter.prepare(MaterialFile(material_id=material_id, tenant_id=tenant_id,
                                conversation_hash=conversation_hash, filename=str(projected.get("filename") or material_id)+".txt",
                                content_type="text/plain", size_bytes=len(data), sha256=hashlib.sha256(data).hexdigest(), data=data),
                                generation=int(material.get("binding_generation") or 0)+1)
                            native = dict(result.binding)
                            projected.update({k: v for k,v in native.items() if k not in {"metadata", "content_sha256", "content_type", "filename"}})
                            projected["binding_kind"] = GEMINI_FILES_REPRESENTATION
                            projected["binding_generation"] = native["generation"]
                            snapshots.append(projected)
                            continue
                        projected.update(representation=GEMINI_INLINE_CACHE_REPRESENTATION,
                                         binding_kind=GEMINI_INLINE_CACHE_REPRESENTATION,
                                         inline_data=base64.b64encode(data).decode("ascii"))
                    elif adapter is None and account_scope_id:
                        bound = await self._ensure_responses_fallback_binding(
                            material=material,
                            fallback=fallback,
                            connection_id=connection_id,
                            account_scope_hash=account_scope_id,
                            provider=provider,
                            protocol=protocol,
                            transport_policy=transport_policy,
                            projected=projected,
                            prefetched_binding=bindings_map.get(material_id),
                            prefetched_ready=True,
                        )
                        snapshots.append(self._snapshot(material, bound))
                        continue
                    snapshots.append(projected)
                    continue

            if adapter is None:
                fallback = fallbacks_map.get(material_id)
                if not fallback:
                    raise ProviderRequestError(
                        "MATERIAL_REUPLOAD_REQUIRED",
                        f"Connection {connection_id} requires Relay fallback bytes but material {material_id} has none",
                    )
                if account_scope_id:
                    bound = prefetched_fallback_bounds.get(material_id)
                    if bound is None:
                        bound = await self._ensure_responses_fallback_binding(
                            material=material,
                            fallback=fallback,
                            connection_id=connection_id,
                            account_scope_hash=account_scope_id,
                            provider=provider,
                            protocol=protocol,
                            transport_policy=transport_policy,
                            prefetched_binding=bindings_map.get(material_id),
                            prefetched_ready=True,
                        )
                    snapshots.append(self._snapshot(material, bound))
                    continue
                snapshots.append(
                    {
                        "material_id": material_id,
                        "binding_generation": int(material.get("binding_generation") or 0),
                        "binding_kind": "fallback_object",
                        "connection_id": connection_id,
                        "account_scope_hash": "relay-fallback",
                        "content_sha256": material.get("sha256"),
                        "content_type": material.get("content_type"),
                        "filename": material.get("filename"),
                        "object_id": fallback.get("object_id"),
                    }
                )
                continue

            if (
                gemini_decision is not None
                and gemini_decision.source in {"explicit_auxiliary_inline_direct", "inline_bytes_only_native_prefix"}
            ):
                fallback = fallbacks_map.get(material_id)
                if fallback:
                    data = await self.fallback.read(fallback)
                    actual_sha = hashlib.sha256(data).hexdigest()
                    if material.get("sha256") and actual_sha != material["sha256"]:
                        raise ProviderRequestError(
                            "MATERIAL_INTEGRITY_MISMATCH",
                            f"Relay fallback bytes do not match canonical Material {material_id}",
                        )
                    expected_scope = adapter.account_scope_hash if adapter is not None else account_scope_id
                    snapshots.append(
                        {
                            "material_id": material_id,
                            "binding_generation": max(1, int(material.get("binding_generation") or 1)),
                            "binding_kind": GEMINI_INLINE_CACHE_REPRESENTATION,
                            "representation": GEMINI_INLINE_CACHE_REPRESENTATION,
                            "connection_id": connection_id,
                            "account_scope_hash": expected_scope,
                            "provider": "gemini",
                            "purpose": "inference_input",
                            "content_sha256": material.get("sha256") or actual_sha,
                            "content_type": project_gemini_input_content_type(material.get("content_type")),
                            "filename": material.get("filename"),
                            "inline_data": base64.b64encode(data).decode("ascii"),
                            "metadata": {
                                "transport": (
                                    "explicit_auxiliary_inline"
                                    if gemini_decision.source == "explicit_auxiliary_inline_direct"
                                    else "inline_bytes_only_native_prefix"
                                ),
                                "files_api_skipped": True,
                                "size_bytes": len(data),
                                "object_id": fallback.get("object_id"),
                            },
                        }
                    )
                    continue

            if (
                is_explicit_turn
                and (str(provider or "").lower() == "kimi" or effective_proto == "moonshot_chat")
            ):
                mime = str(material.get("content_type") or "").split(";", 1)[0].strip().lower()
                raw_size = int(
                    material.get("actual_size")
                    if material.get("actual_size") is not None
                    else (material.get("size_bytes") or 0)
                )
                if (
                    (mime.startswith("text/") or mime in {"application/json", "application/xml"})
                    and 0 <= raw_size <= aux_inline_max
                ):
                    fallback = fallbacks_map.get(material_id)
                    if fallback:
                        expected_scope = (
                            adapter.account_scope_hash
                            if adapter is not None
                            else (account_scope_id or "relay-fallback")
                        )
                        snapshots.append(
                            {
                                "material_id": material_id,
                                "binding_generation": max(1, int(material.get("binding_generation") or 1)),
                                "binding_kind": "kimi_inline_text",
                                "representation": "kimi_inline_text",
                                "purpose": "inline-text",
                                "connection_id": connection_id,
                                "account_scope_hash": expected_scope,
                                "provider": "kimi",
                                "content_sha256": material.get("sha256"),
                                "content_type": material.get("content_type"),
                                "filename": material.get("filename"),
                                "object_id": fallback.get("object_id"),
                                "metadata": {
                                    "transport": "explicit_auxiliary_inline",
                                    "files_api_skipped": True,
                                    "size_bytes": raw_size,
                                    "object_id": fallback.get("object_id"),
                                },
                            }
                        )
                        continue
                if mime.startswith("image/") and 0 <= kimi_explicit_total_bytes <= aux_inline_max:
                    fallback = fallbacks_map.get(material_id)
                    if fallback:
                        expected_scope = (
                            adapter.account_scope_hash
                            if adapter is not None
                            else (account_scope_id or "relay-fallback")
                        )
                        snapshots.append(
                            {
                                "material_id": material_id,
                                "binding_generation": max(1, int(material.get("binding_generation") or 1)),
                                "binding_kind": "kimi_inline_image",
                                "representation": "kimi_inline_image",
                                "purpose": "inline-image",
                                "connection_id": connection_id,
                                "account_scope_hash": expected_scope,
                                "provider": "kimi",
                                "content_sha256": material.get("sha256"),
                                "content_type": material.get("content_type"),
                                "filename": material.get("filename"),
                                "object_id": fallback.get("object_id"),
                                "metadata": {
                                    "transport": "explicit_auxiliary_inline",
                                    "files_api_skipped": True,
                                    "size_bytes": raw_size,
                                    "object_id": fallback.get("object_id"),
                                },
                            }
                        )
                        continue

            binding = bindings_map.get(material_id)

            if gemini_decision is not None:
                if configured_transport and gemini_decision.mode == "inline_cache_no_files":
                    binding = await self._ensure_gemini_split_request_binding(material=material, binding=binding,
                        adapter=adapter, connection_id=connection_id, tenant_id=tenant_id,
                        conversation_hash=conversation_hash, decision=gemini_decision, cache_inline=False,
                        request_id=request_id, session_id=session_id)
                elif gemini_inline_cache_strategy and not configured_transport:
                    binding = await self._ensure_gemini_split_request_binding(
                        material=material,
                        binding=binding,
                        adapter=adapter,
                        connection_id=connection_id,
                        tenant_id=tenant_id,
                        conversation_hash=conversation_hash,
                        decision=gemini_decision,
                        cache_inline=(material_id in gemini_inline_cache_ids),
                        request_id=request_id,
                        session_id=session_id,
                    )
                else:
                    binding = await self._ensure_gemini_request_binding(
                        material=material,
                        binding=binding,
                        adapter=adapter,
                        connection_id=connection_id,
                        tenant_id=tenant_id,
                        conversation_hash=conversation_hash,
                        decision=gemini_decision,
                        request_id=request_id,
                        session_id=session_id,
                        allow_external_fallback=not files_only,
                    )
            elif not self._binding_usable(binding):
                binding = await self._refresh_generic_binding(
                    material=material,
                    binding=binding,
                    adapter=adapter,
                    connection_id=connection_id,
                    tenant_id=tenant_id,
                    conversation_hash=conversation_hash,
                )

            if files_only and binding.get("representation") != GEMINI_FILES_REPRESENTATION:
                raise ProviderRequestError("MATERIAL_TRANSPORT_FORBIDDEN", "Supply requires a native Provider file binding")
            snapshots.append(self._snapshot(material, binding))
        return snapshots

    async def prepare_gemini_cache_projection(
        self,
        *,
        material_ids: list[str],
        material_bindings: list[dict[str, Any]],
        session: dict[str, Any],
        tenant_id: str,
        conversation_hash: str,
        request_id: str | None = None,
        session_id: str | None = None,
        enable_projection_reuse: bool = False,
        cache_budget_bytes: int | None = None,
        explicit_cache_material_mode: str = "inline_bytes_only",
    ) -> dict[str, Any]:
        """Build the cache-only Gemini material projection.

        Layout/6+ never puts Gemini File references into CachedContent. Stable
        cache-selected material is read from Relay storage and injected as
        inlineData. Layout/3-5 keep their frozen historical projection semantics.
        Layout/8 is the corrected successor for new Sessions; layout/7 remains
        readable as a frozen historical layout.
        """

        if explicit_cache_material_mode == "file_uri_allowed":
            candidates = list(session.get("material_manifest") or []) if session.get("context_policy") == "conversation" else []
            by_id = {str(b.get("material_id")): b for b in material_bindings}
            selected = []
            for mid in candidates:
                binding = by_id.get(str(mid))
                if binding is None: raise ProviderRequestError("MATERIAL_BINDING_MISSING", "Cache material has no frozen binding")
                if binding.get("representation") != GEMINI_FILES_REPRESENTATION:
                    raise ProviderRequestError("GEMINI_CACHE_FILE_REF_FORBIDDEN", "File URI mode requires a native file binding")
                selected.append(dict(binding))
            from app.materials.cache_selector import select_materials_for_cache
            limit=cache_budget_bytes if cache_budget_bytes is not None else self.fallback.settings.relay_inline_cache_budget_bytes
            sizes={str(mid):int((by_id[str(mid)].get('metadata') or {}).get('size_bytes') or 0) for mid in candidates}
            admitted=select_materials_for_cache({str(mid):{'content_type':(by_id[str(mid)].get('metadata') or {}).get('mime_type','')} for mid in candidates},
                sizes,[str(mid) for mid in candidates],limit,explicit_cache_material_mode=explicit_cache_material_mode,material_bindings=by_id)
            selected=[by_id[mid] for mid in admitted]
            return {"schema_version": "relay-gemini-cache-material-plan/4", "projection_version": "gemini-cache-file-uri/1",
                "explicit_cache_material_mode": explicit_cache_material_mode, "cache_material_ids": list(admitted),
                "cache_material_bindings": selected, "inline_material_ids": [],
                "files_api_cache_material_ids": list(admitted),
                "inference_only_session_material_ids": [str(x) for x in candidates if str(x) not in admitted], "cache_candidate_exclusion_reason":
                    "request_material_content_boundary_not_equivalent" if session.get("context_policy") == "explicit" and material_ids else None}
        unique_proj_ids = [str(mid) for mid in dict.fromkeys(material_ids or ()) if str(mid)]
        proj_materials_map: dict[str, dict[str, Any]] = {}
        if unique_proj_ids:
            if hasattr(self.repo, "get_materials_map"):
                proj_materials_map = await self.repo.get_materials_map(
                    unique_proj_ids,
                    tenant_id=tenant_id,
                    conversation_hash=conversation_hash,
                )
            else:
                fetched_rows = await asyncio.gather(
                    *(
                        self.repo.get_material(
                            str(mid),
                            tenant_id=tenant_id,
                            conversation_hash=conversation_hash,
                        )
                        for mid in unique_proj_ids
                    )
                )
                proj_materials_map = {mid: row for mid, row in zip(unique_proj_ids, fetched_rows) if row}
        rows: list[dict[str, Any]] = []
        for material_id in material_ids:
            row = proj_materials_map.get(str(material_id))
            if not row:
                raise ProviderRequestError("MATERIAL_NOT_FOUND", f"Material not found: {material_id}")
            rows.append(row)

        session_material_ids = [
            str(x)
            for x in (session.get("material_manifest") or [])
            if str(x)
        ] if session.get("context_policy") == "conversation" else []
        inline_limit = int(
            getattr(
                self.fallback.settings,
                "gemini_cache_inline_fallback_limit_bytes",
                70 * 1024 * 1024,
            )
        )
        metadata = session.get("metadata") if isinstance(session.get("metadata"), dict) else {}
        projection_meta = metadata.get("_relay_gemini_projection") if isinstance(metadata.get("_relay_gemini_projection"), dict) else {}
        layout_version = str(projection_meta.get("layout_version") or "")
        is_layout_v9 = layout_version == GEMINI_PHYSICAL_LAYOUT_VERSION_V9
        is_inline_cache_layout = layout_version in {
            "gemini-physical-cache-layout/6",
            "gemini-physical-cache-layout/7",
            "gemini-physical-cache-layout/8",
            GEMINI_PHYSICAL_LAYOUT_VERSION_V9,
        }
        # In layout/9, a Request-only attachment shares one canonical Gemini
        # user Content with its changing input text. Extracting only its parts
        # into CachedContent would split that Content into two user messages.
        # Leave the 70 MiB inference transport decision intact, but do not
        # prepare expensive inline-cache bytes for an unsafe projection.
        request_material_boundary_blocked = (
            is_layout_v9
            and session.get("context_policy") == "explicit"
            and bool(material_ids)
        )
        cache_candidate_material_ids = (
            session_material_ids
            if session.get("context_policy") == "conversation"
            else []
        )

        # Admission consumes the derived representation's actual bytes. The
        # source DOCX identity/MIME is retained in Canonical Material and binding.
        projected_by_id = {str(b.get("material_id")): b for b in material_bindings if b.get("projection_object_id")}
        if cache_budget_bytes is not None and projected_by_id:
            rows = [{**row, "actual_size": projected_by_id[str(row["id"])]["projection_size_bytes"],
                     "content_type": "text/plain", "metadata": {**(row.get("metadata") or {}),
                     "is_docx_text_projection": True}}
                    if str(row["id"]) in projected_by_id else row for row in rows]

        try:
            if is_inline_cache_layout:
                planned_obj = plan_gemini_cache_materials(
                    material_rows=rows,
                    material_bindings=material_bindings,
                    session_material_ids=cache_candidate_material_ids,
                    inline_limit_bytes=cache_budget_bytes or inline_limit,
                    density_selection=cache_budget_bytes is not None,
                    projection_version=(
                        GEMINI_CACHE_PROJECTION_VERSION_V3
                        if is_layout_v9
                        else GEMINI_CACHE_PROJECTION_VERSION
                    ),
                    schema_version=(
                        "relay-gemini-cache-material-plan/3"
                        if is_layout_v9
                        else "relay-gemini-cache-material-plan/2"
                    ),
                )
                canonical = planned_obj.canonical()
            else:
                canonical = plan_gemini_cache_materials_legacy(
                    material_rows=rows,
                    material_bindings=material_bindings,
                    session_material_ids=session_material_ids,
                    inline_limit_bytes=inline_limit,
                )
        except ValueError as exc:
            raise ProviderRequestError("GEMINI_CACHE_MATERIAL_PLAN_INVALID", str(exc)) from exc

        row_by_id = {str(row["id"]): row for row in rows}
        binding_by_id = {str(binding.get("material_id") or ""): binding for binding in material_bindings}
        inline_ids = [str(x) for x in (canonical.get("inline_material_ids") or []) if str(x)]
        inline_set = set(inline_ids)
        planned_cache_ids = [str(x) for x in (canonical.get("cache_material_ids") or []) if str(x)]
        cache_bindings: list[dict[str, Any]] = []
        actual_cache_ids: list[str] = []
        missing_inline_ids: list[str] = []

        inline_fb_ids = [
            str(mid) for mid in planned_cache_ids
            if str(mid) not in projected_by_id and str(mid) in inline_set
        ]
        inline_fallbacks_map: dict[str, dict[str, Any]] = {}
        if inline_fb_ids:
            if hasattr(self.repo, "get_material_fallbacks_map"):
                inline_fallbacks_map = await self.repo.get_material_fallbacks_map(inline_fb_ids)
            else:
                fetched_fbs = await asyncio.gather(*(self.repo.get_material_fallback(mid) for mid in inline_fb_ids))
                inline_fallbacks_map = {mid: fb for mid, fb in zip(inline_fb_ids, fetched_fbs) if fb}

        reuse_observation = {"reused": 0, "built": 0, "not_persisted": 0,
                             "reused_bytes": 0, "material_count": len(planned_cache_ids)}
        for material_id in planned_cache_ids:
            binding = binding_by_id.get(material_id)
            row = row_by_id.get(material_id)
            if binding is None or row is None:
                continue

            if material_id in projected_by_id:
                projected = projected_by_id[material_id]
                cache_bindings.append(dict(projected))
                actual_cache_ids.append(material_id)
                reuse_observation["reused"] += 1
                reuse_observation["reused_bytes"] += projected["projection_size_bytes"]
                continue

            if material_id not in inline_set:
                # Legacy layout/3-5 may cache an existing Gemini File binding.
                cache_bindings.append(dict(binding))
                actual_cache_ids.append(material_id)
                continue

            fallback = inline_fallbacks_map.get(material_id)
            if not fallback:
                missing_inline_ids.append(material_id)
                continue
            from app.materials.status import UNUSABLE_TERMINAL_OR_RETIRING, is_material_retiring

            if is_material_retiring(row):
                raise ProviderRequestError("MATERIAL_RETIRING", f"Material is retiring: {material_id}")
            if row.get("status") in UNUSABLE_TERMINAL_OR_RETIRING:
                raise ProviderRequestError("MATERIAL_NOT_FOUND", f"Material not usable: {material_id}")
            if enable_projection_reuse:
                encoded, actual_sha, data_size, outcome = await reusable_inline_data(
                    repo=self.repo, fallback_store=self.fallback, material=row, fallback=fallback,
                    binding=binding, tenant_id=tenant_id, conversation_hash=conversation_hash,
                    session_id=str(session.get("id") or session_id or ""),
                    content_type=project_gemini_input_content_type(row.get("content_type")),
                    projection_version=str(canonical.get("projection_version")), logger=logger,
                )
                reuse_observation[outcome] += 1
                if outcome == "reused":
                    reuse_observation["reused_bytes"] += data_size
            else:
                data = await self.fallback.read(fallback)
                actual_sha = hashlib.sha256(data).hexdigest()
                if row.get("sha256") and actual_sha != row["sha256"]:
                    raise ProviderRequestError("MATERIAL_INTEGRITY_MISMATCH",
                                               f"Relay fallback bytes do not match canonical Material {material_id}")
                encoded, data_size = base64.b64encode(data).decode("ascii"), len(data)
            expected_sha = str(row.get("sha256") or "")
            cache_bindings.append(
                {
                    "material_id": material_id,
                    "binding_generation": int(binding.get("binding_generation") or binding.get("generation") or 1),
                    "binding_kind": GEMINI_INLINE_CACHE_REPRESENTATION,
                    "representation": GEMINI_INLINE_CACHE_REPRESENTATION,
                    "connection_id": binding.get("connection_id"),
                    "account_scope_hash": binding.get("account_scope_hash"),
                    "provider": "gemini",
                    "purpose": "cache_inline_static",
                    "content_sha256": expected_sha or actual_sha,
                    "content_type": project_gemini_input_content_type(row.get("content_type")),
                    "filename": row.get("filename"),
                    "inline_data": encoded,
                    "metadata": {
                        "projection_version": canonical.get("projection_version") or GEMINI_CACHE_PROJECTION_VERSION,
                        "source_representation": binding.get("representation"),
                        "source_object_id": fallback.get("object_id"),
                        "size_bytes": data_size,
                        "single_point_static_injection": True,
                    },
                }
            )
            actual_cache_ids.append(material_id)

        actual_cache_set = set(actual_cache_ids)
        inference_only = [
            material_id
            for material_id in cache_candidate_material_ids
            if material_id not in actual_cache_set
        ]
        canonical.update(
            {
                "cache_material_ids": actual_cache_ids,
                "inference_only_session_material_ids": (
                    inference_only if session.get("context_policy") == "conversation" else []
                ),
                "inference_only_material_ids": (
                    [value for value in material_ids if value not in actual_cache_set]
                    if is_layout_v9 else inference_only
                ),
                "cache_candidate_exclusion_reason": (
                    "request_material_content_boundary_not_equivalent"
                    if request_material_boundary_blocked else None
                ),
                "cache_candidate_material_ids": list(cache_candidate_material_ids),
                "cache_candidate_source": (
                    "session.material_manifest"
                    if session.get("context_policy") == "conversation"
                    else "request.material_ids"
                    if is_layout_v9
                    else "none"
                ),
                "missing_inline_material_ids": missing_inline_ids,
                "cache_material_bindings": cache_bindings,
            }
        )
        log_info(
            logger,
            "gemini_cache_material_projection_prepared",
            request_id=request_id,
            session_id=session_id,
            layout_version=layout_version,
            material_total_bytes=canonical.get("total_material_bytes"),
            inline_limit_bytes=canonical.get("inline_limit_bytes"),
            mode=canonical.get("mode"),
            inline_cache_count=len(actual_cache_ids),
            files_api_cache_count=len(canonical.get("files_api_material_ids") or canonical.get("files_api_cache_material_ids") or []),
            files_api_inference_count=len(canonical.get("files_api_inference_material_ids") or []),
            external_url_inference_count=len(canonical.get("external_url_inference_material_ids") or []),
            inference_only_session_count=(len(inference_only) if session.get("context_policy") == "conversation" else 0),
            inference_only_material_count=len(inference_only),
            cache_candidate_source=(
                "session.material_manifest"
                if session.get("context_policy") == "conversation"
                else "request.material_ids"
                if is_layout_v9
                else "none"
            ),
            missing_inline_count=len(missing_inline_ids),
        )
        if enable_projection_reuse:
            canonical["_material_reuse_observation"] = reuse_observation
            log_info(logger, "material_projection_reuse_observed", request_id=request_id,
                     session_id=session_id, **reuse_observation)
        return canonical

    async def _ensure_gemini_split_request_binding(
        self,
        *,
        material: dict[str, Any],
        binding: dict[str, Any] | None,
        adapter: Any,
        connection_id: str,
        tenant_id: str,
        conversation_hash: str,
        decision: GeminiTransportDecision,
        cache_inline: bool,
        request_id: str | None,
        session_id: str | None,
    ) -> dict[str, Any]:
        """Resolve Relay 4.3 Gemini material placement.

        Below 70 MiB no Files API side effect is permitted. At/above 70 MiB the
        deterministic small stable subset is kept in Relay storage for inline
        CachedContent projection; every remaining material uses Gemini Files API
        first and falls back to a signed External URL on upload failure.
        """

        material_id = str(material["id"])
        representation = str((binding or {}).get("representation") or "")
        metadata = binding.get("metadata") if isinstance((binding or {}).get("metadata"), dict) else {}
        under_limit = decision.mode == "inline_cache_no_files"
        use_files = (not under_limit) and (not cache_inline)

        if not use_files:
            if self._binding_usable(binding) and representation == GEMINI_EXTERNAL_URL_REPRESENTATION:
                return binding
            fallback = await self.repo.get_material_fallback(material_id)
            if not fallback:
                await self.repo.update_material(
                    material_id,
                    {"status": "reupload_required", "durability": "reupload_required"},
                )
                raise ProviderRequestError(
                    "MATERIAL_REUPLOAD_REQUIRED",
                    f"Material {material_id} has no Relay bytes for Gemini inline-cache strategy",
                )
            fallback = await self._ensure_gemini_external_projection(
                material=material,
                fallback=fallback,
                tenant_id=tenant_id,
                conversation_hash=conversation_hash,
                request_id=request_id,
                session_id=session_id,
            )
            generation = int((binding or {}).get("generation") or material.get("binding_generation") or 0) + 1
            ttl_seconds = max(300, min(int(self.fallback.settings.supabase_signed_url_ttl), 604800))
            signed_url = await self.fallback.sign_read_url(fallback, expires_in=ttl_seconds)
            external = external_url_binding(
                material_id=material_id,
                connection_id=connection_id,
                account_scope_hash=adapter.account_scope_hash,
                external_url=signed_url,
                object_id=str(fallback["object_id"]),
                generation=generation,
                ttl_seconds=ttl_seconds,
                metadata={
                    "transport": "supabase_external_url",
                    "relay43_strategy": decision.mode,
                    "files_api_skipped": True,
                    "cache_inline_selected": bool(cache_inline),
                    "cache_projection": "inline_static" if cache_inline else "inference_only",
                    "storage_id": fallback.get("storage_id"),
                    "object_id": fallback.get("object_id"),
                    "authoritative_request_total_bytes": decision.total_bytes,
                    "cache_inline_limit_bytes": decision.threshold_bytes,
                },
            )
            external.setdefault("created_at", utcnow().isoformat())
            external["updated_at"] = utcnow().isoformat()
            await self.repo.upsert_provider_binding(external)
            await self._update_gemini_material_transport(
                material,
                decision=decision,
                generation=generation,
                durability="relay_backed",
            )
            log_info(
                logger,
                "gemini_request_material_external_url_bound",
                request_id=request_id,
                session_id=session_id,
                material_id=material_id,
                connection_id=connection_id,
                request_strategy=decision.mode,
                cache_inline_selected=bool(cache_inline),
                files_api_attempted=False,
                material_total_bytes=decision.total_bytes,
                cache_inline_limit_bytes=decision.threshold_bytes,
            )
            return external

        # >=70 MiB and not selected for the stable inline cache subset: use
        # Gemini Files API for inference only. A previously frozen Files-failure
        # External URL is reused so retries do not repeat the provider side effect.
        if self._binding_usable(binding) and representation == GEMINI_FILES_REPRESENTATION:
            return binding
        if (
            self._binding_usable(binding)
            and representation == GEMINI_EXTERNAL_URL_REPRESENTATION
            and bool(metadata.get("files_api_fallback"))
        ):
            return binding

        fallback = await self.repo.get_material_fallback(material_id)
        if not fallback:
            await self.repo.update_material(
                material_id,
                {"status": "reupload_required", "durability": "reupload_required"},
            )
            raise ProviderRequestError(
                "MATERIAL_REUPLOAD_REQUIRED",
                f"Material {material_id} has no Relay bytes for Gemini Files upload",
            )

        generation = int((binding or {}).get("generation") or material.get("binding_generation") or 0) + 1
        data = await self.fallback.read(fallback)
        log_info(
            logger,
            "gemini_files_inference_upload_started",
            request_id=request_id,
            session_id=session_id,
            material_id=material_id,
            connection_id=connection_id,
            request_strategy=decision.mode,
            cache_inline_selected=False,
            material_size_bytes=len(data),
            material_total_bytes=decision.total_bytes,
        )
        try:
            result = await adapter.prepare(
                MaterialFile(
                    material_id=material_id,
                    tenant_id=tenant_id,
                    conversation_hash=conversation_hash,
                    filename=str(material.get("filename") or material_id),
                    content_type=project_gemini_input_content_type(material.get("content_type")),
                    size_bytes=len(data),
                    sha256=str(material.get("sha256") or ""),
                    data=data,
                ),
                generation=generation,
            )
        except Exception as exc:
            log_warning(
                logger,
                "gemini_files_inference_upload_failed",
                request_id=request_id,
                session_id=session_id,
                material_id=material_id,
                connection_id=connection_id,
                request_strategy=decision.mode,
                exception_type=type(exc).__name__,
                failure_class="dependency",
                upstream_http_status=getattr(exc, "status_code", None),
            )
            fallback = await self._ensure_gemini_external_projection(
                material=material,
                fallback=fallback,
                tenant_id=tenant_id,
                conversation_hash=conversation_hash,
                request_id=request_id,
                session_id=session_id,
            )
            ttl_seconds = max(300, min(int(self.fallback.settings.supabase_signed_url_ttl), 604800))
            signed_url = await self.fallback.sign_read_url(fallback, expires_in=ttl_seconds)
            external = external_url_binding(
                material_id=material_id,
                connection_id=connection_id,
                account_scope_hash=adapter.account_scope_hash,
                external_url=signed_url,
                object_id=str(fallback["object_id"]),
                generation=generation,
                ttl_seconds=ttl_seconds,
                metadata={
                    "transport": "supabase_external_url",
                    "relay43_strategy": decision.mode,
                    "files_api_fallback": True,
                    "cache_inline_selected": False,
                    "cache_projection": "inference_only",
                    "storage_id": fallback.get("storage_id"),
                    "object_id": fallback.get("object_id"),
                    "authoritative_request_total_bytes": decision.total_bytes,
                    "cache_inline_limit_bytes": decision.threshold_bytes,
                },
            )
            external.setdefault("created_at", utcnow().isoformat())
            external["updated_at"] = utcnow().isoformat()
            await self.repo.upsert_provider_binding(external)
            await self._update_gemini_material_transport(
                material,
                decision=decision,
                generation=generation,
                durability="relay_backed",
            )
            log_warning(
                logger,
                "gemini_files_inference_external_url_fallback_activated",
                request_id=request_id,
                session_id=session_id,
                material_id=material_id,
                connection_id=connection_id,
                request_strategy=decision.mode,
                cache_projection="inference_only",
            )
            return external

        file_binding = dict(result.binding)
        file_binding["material_id"] = material_id
        file_binding.setdefault("created_at", utcnow().isoformat())
        file_binding["updated_at"] = utcnow().isoformat()
        file_metadata = dict(file_binding.get("metadata") or {})
        file_metadata.update(
            {
                "transport": "gemini_files",
                "relay43_strategy": decision.mode,
                "cache_inline_selected": False,
                "cache_projection": "inference_only",
                "authoritative_request_total_bytes": decision.total_bytes,
                "cache_inline_limit_bytes": decision.threshold_bytes,
            }
        )
        file_binding["metadata"] = file_metadata
        await self.repo.upsert_provider_binding(file_binding)
        # Keep Relay fallback bytes for deterministic re-upload/fallback after a
        # provider File expires; Files is an inference transport, not durability.
        await self._update_gemini_material_transport(
            material,
            decision=decision,
            generation=generation,
            durability="relay_backed",
        )
        log_info(
            logger,
            "gemini_files_inference_upload_completed",
            request_id=request_id,
            session_id=session_id,
            material_id=material_id,
            connection_id=connection_id,
            request_strategy=decision.mode,
            binding_generation=generation,
            material_total_bytes=decision.total_bytes,
        )
        return file_binding

    async def _ensure_gemini_request_binding(
        self,
        *,
        material: dict[str, Any],
        binding: dict[str, Any] | None,
        adapter: Any,
        connection_id: str,
        tenant_id: str,
        conversation_hash: str,
        decision: GeminiTransportDecision,
        request_id: str | None,
        session_id: str | None,
        allow_external_fallback: bool = True,
    ) -> dict[str, Any]:
        """Resolve the inference binding with Gemini Files as the only primary.

        A previously frozen ``files_api_fallback`` External URL is reused instead
        of retrying the provider-file side effect on every request.  Legacy
        External URL bindings are promoted once when Relay still has canonical
        bytes; if that Files upload fails, the failure is frozen as an External
        URL inference fallback and the same bytes remain available for the
        layout/3 cache-only inline projection.
        """

        material_id = str(material["id"])
        representation = str((binding or {}).get("representation") or "")
        binding_metadata = (
            binding.get("metadata")
            if isinstance((binding or {}).get("metadata"), dict)
            else {}
        )

        if (
            allow_external_fallback and self._binding_usable(binding)
            and representation == GEMINI_EXTERNAL_URL_REPRESENTATION
            and bool(binding_metadata.get("files_api_fallback"))
        ):
            # Files API has already been attempted for this binding generation.
            # Reusing the frozen fallback prevents a new provider-file side
            # effect on every inference turn.
            return binding

        if self._binding_usable(binding) and representation == GEMINI_FILES_REPRESENTATION:
            # Files is authoritative. Remove an obsolete Supabase bridge left by
            # an older transport decision; cleanup failure does not invalidate
            # the usable Provider binding.
            await self._cleanup_gemini_supabase_copy(
                material=material,
                request_id=request_id,
                session_id=session_id,
                decision=decision,
            )
            return binding

        fallback = await self.repo.get_material_fallback(material_id)
        generation = int((binding or {}).get("generation") or material.get("binding_generation") or 0) + 1
        if not fallback:
            await self.repo.update_material(
                material_id,
                {"status": "reupload_required", "durability": "reupload_required"},
            )
            raise ProviderRequestError(
                "MATERIAL_REUPLOAD_REQUIRED",
                f"Material {material_id} has no Relay bytes available for Gemini Files API upload",
            )

        log_info(
            logger,
            "gemini_request_transport_promotion_started",
            request_id=request_id,
            session_id=session_id,
            material_id=material_id,
            from_representation=representation or None,
            to_representation=GEMINI_FILES_REPRESENTATION,
            material_total_bytes=decision.total_bytes,
            cache_inline_fallback_limit_bytes=decision.threshold_bytes,
        )
        data = await self.fallback.read(fallback)
        try:
            result = await adapter.prepare(
                MaterialFile(
                    material_id=material_id,
                    tenant_id=tenant_id,
                    conversation_hash=conversation_hash,
                    filename=str(material.get("filename") or material_id),
                    content_type=project_gemini_input_content_type(material.get("content_type")),
                    size_bytes=len(data),
                    sha256=str(material.get("sha256") or ""),
                    data=data,
                ),
                generation=generation,
            )
        except Exception as exc:
            if not allow_external_fallback: raise
            # 4.0: Files remains the primary. Supabase is only the frozen
            # inference fallback after Files upload failure; CachedContent never
            # receives this External URL. The cache projection may instead use
            # the same canonical bytes as inlineData according to the 70 MiB
            # aggregate rule.
            log_warning(
                logger,
                "gemini_files_preferred_binding_failed",
                request_id=request_id,
                session_id=session_id,
                material_id=material_id,
                connection_id=connection_id,
                exception_type=type(exc).__name__,
                failure_class="dependency",
            )
            fallback = await self._ensure_gemini_external_projection(
                material=material,
                fallback=fallback,
                tenant_id=tenant_id,
                conversation_hash=conversation_hash,
                request_id=request_id,
                session_id=session_id,
            )
            ttl_seconds = max(300, min(int(self.fallback.settings.supabase_signed_url_ttl), 604800))
            signed_url = await self.fallback.sign_read_url(fallback, expires_in=ttl_seconds)
            external = external_url_binding(
                material_id=material_id,
                connection_id=connection_id,
                account_scope_hash=adapter.account_scope_hash,
                external_url=signed_url,
                object_id=str(fallback["object_id"]),
                generation=generation,
                ttl_seconds=ttl_seconds,
                metadata={
                    "transport": "supabase_external_url",
                    "files_api_fallback": True,
                    "cache_projection": "inline_candidate",
                    "storage_id": fallback.get("storage_id"),
                    "object_id": fallback.get("object_id"),
                    "authoritative_request_total_bytes": decision.total_bytes,
                    "cache_inline_fallback_limit_bytes": decision.threshold_bytes,
                    "request_reconciled": True,
                    "source_filename": material.get("filename"),
                    "source_content_type": material.get("content_type"),
                    "projected_filename": project_gemini_external_url_filename(
                        material.get("filename"), material.get("content_type")
                    ),
                    "projected_content_type": project_gemini_input_content_type(
                        material.get("content_type")
                    ),
                    "projection_revision": "gemini-external-url-projection/2",
                },
            )
            external.setdefault("created_at", utcnow().isoformat())
            external["updated_at"] = utcnow().isoformat()
            await self.repo.upsert_provider_binding(external)

            metadata = dict(material.get("metadata") or {})
            policy = dict(metadata.get("_relay_gemini_transport") or {})
            policy.update(
                {
                    "mode": "gemini_files_primary_external_url_fallback",
                    "decision_source": "gemini_files_failure",
                    "files_api_failed": True,
                    "cache_inline_candidate": True,
                    "authoritative_request_total_bytes": decision.total_bytes,
                    "cache_inline_fallback_limit_bytes": decision.threshold_bytes,
                }
            )
            metadata["_relay_gemini_transport"] = policy
            await self.repo.update_material(
                material_id,
                {
                    "status": "ready_provider",
                    "object_id": fallback.get("object_id"),
                    "durability": "relay_backed",
                    "binding_generation": generation,
                    "metadata": metadata,
                },
            )
            log_warning(
                logger,
                "gemini_files_fallback_external_url_activated",
                request_id=request_id,
                session_id=session_id,
                material_id=material_id,
                connection_id=connection_id,
                representation=GEMINI_EXTERNAL_URL_REPRESENTATION,
                cache_projection="inline_candidate",
                material_total_bytes=decision.total_bytes,
            )
            return external

        binding = dict(result.binding)
        binding["material_id"] = material_id
        binding.setdefault("created_at", utcnow().isoformat())
        binding["updated_at"] = utcnow().isoformat()
        metadata = dict(binding.get("metadata") or {})
        metadata.update(
            {
                "transport": "gemini_files",
                "authoritative_request_total_bytes": decision.total_bytes,
                "cache_inline_fallback_limit_bytes": decision.threshold_bytes,
                "request_reconciled": True,
            }
        )
        binding["metadata"] = metadata
        await self.repo.upsert_provider_binding(binding)
        await self._update_gemini_material_transport(
            material,
            decision=decision,
            generation=generation,
            durability="relay_backed",
        )
        await self._cleanup_gemini_supabase_copy(
            material=material,
            request_id=request_id,
            session_id=session_id,
            decision=decision,
        )
        log_info(
            logger,
            "gemini_request_transport_promotion_completed",
            request_id=request_id,
            session_id=session_id,
            material_id=material_id,
            selected_transport=GEMINI_FILES_REPRESENTATION,
            binding_generation=generation,
            material_total_bytes=decision.total_bytes,
        )
        return binding

    async def _gemini_external_projection_matches(
        self,
        *,
        material: dict[str, Any],
        fallback: dict[str, Any],
        tenant_id: str,
        conversation_hash: str,
    ) -> bool:
        object_id = str(fallback.get("object_id") or "")
        if not object_id:
            return False
        obj = await self.repo.get_object(
            object_id,
            tenant_id=tenant_id,
            conversation_hash=conversation_hash,
        )
        if not obj:
            return False
        expected_type = project_gemini_input_content_type(material.get("content_type"))
        expected_name = project_gemini_external_url_filename(
            material.get("filename"), material.get("content_type")
        )
        current_type = str(obj.get("content_type") or "").split(";", 1)[0].strip().lower()
        expected_type_norm = str(expected_type or "").split(";", 1)[0].strip().lower()
        current_name = str(fallback.get("object_key") or "").rsplit("/", 1)[-1]
        return current_type == expected_type_norm and current_name == safe_segment(expected_name)

    async def _ensure_gemini_external_projection(
        self,
        *,
        material: dict[str, Any],
        fallback: dict[str, Any],
        tenant_id: str,
        conversation_hash: str,
        request_id: str | None,
        session_id: str | None,
    ) -> dict[str, Any]:
        if await self._gemini_external_projection_matches(
            material=material,
            fallback=fallback,
            tenant_id=tenant_id,
            conversation_hash=conversation_hash,
        ):
            return fallback

        material_id = str(material["id"])
        data = await self.fallback.read(fallback)
        projected_type = project_gemini_input_content_type(material.get("content_type"))
        projected_name = project_gemini_external_url_filename(
            material.get("filename"), material.get("content_type")
        )
        previous = dict(fallback)
        replacement = await self.fallback.store(
            material_id=material_id,
            tenant_id=tenant_id,
            conversation_hash=conversation_hash,
            filename=projected_name,
            content_type=projected_type,
            data=data,
            retention_policy="gemini-external-url-bridge",
        )
        await self.repo.update_material(material_id, {"object_id": replacement.get("object_id")})
        try:
            await self.fallback.delete_object_only(previous)
        except Exception as exc:
            # The new bridge is already authoritative.  Failure to remove the
            # superseded object is visible but must not invalidate the binding.
            log_warning(
                logger,
                "gemini_external_url_projection_cleanup_failed",
                request_id=request_id,
                session_id=session_id,
                material_id=material_id,
                object_id=previous.get("object_id"),
                exception_type=type(exc).__name__,
                failure_class="dependency",
                reason=str(exc),
            )
        log_info(
            logger,
            "gemini_external_url_projection_rebuilt",
            request_id=request_id,
            session_id=session_id,
            material_id=material_id,
            source_filename=material.get("filename"),
            source_content_type=material.get("content_type"),
            projected_filename=projected_name,
            projected_content_type=projected_type,
            previous_object_id=previous.get("object_id"),
            object_id=replacement.get("object_id"),
        )
        return replacement

    async def _cleanup_gemini_supabase_copy(
        self,
        *,
        material: dict[str, Any],
        request_id: str | None,
        session_id: str | None,
        decision: GeminiTransportDecision,
    ) -> None:
        material_id = str(material["id"])
        if decision.source == "frozen_supply_contract":
            return  # Retained canonical bytes may still be needed by another connection.
        fallback = await self.repo.get_material_fallback(material_id)
        if not fallback:
            await self.repo.update_material(material_id, {"durability": "provider_bound", "object_id": None})
            return
        try:
            await self.fallback.delete(fallback)
            await self.repo.update_material(
                material_id,
                {"durability": "provider_bound", "object_id": None},
            )
            log_info(
                logger,
                "gemini_supabase_input_copy_removed",
                request_id=request_id,
                session_id=session_id,
                material_id=material_id,
                object_id=fallback.get("object_id"),
                material_total_bytes=decision.total_bytes,
                reason="Gemini Files binding is authoritative; obsolete Supabase inference bridge removed",
            )
        except Exception as exc:
            # The provider binding is already ready. Cleanup failure must be
            # visible but must not duplicate model inference or file upload.
            log_warning(
                logger,
                "gemini_supabase_input_copy_cleanup_failed",
                request_id=request_id,
                session_id=session_id,
                material_id=material_id,
                object_id=fallback.get("object_id"),
                exception_type=type(exc).__name__,
                failure_class="dependency",
                reason=str(exc),
            )

    async def _update_gemini_material_transport(
        self,
        material: dict[str, Any],
        *,
        decision: GeminiTransportDecision,
        generation: int,
        durability: str,
    ) -> None:
        metadata = dict(material.get("metadata") or {})
        policy = dict(metadata.get("_relay_gemini_transport") or {})
        policy.update(
            {
                "mode": decision.mode,
                "decision_source": decision.source,
                "authoritative_request_total_bytes": decision.total_bytes,
                "cache_inline_fallback_limit_bytes": decision.threshold_bytes,
            }
        )
        metadata["_relay_gemini_transport"] = policy
        await self.repo.update_material(
            str(material["id"]),
            {
                "status": "ready_provider",
                "binding_generation": generation,
                "durability": durability,
                "metadata": metadata,
            },
        )

    async def _refresh_generic_binding(
        self,
        *,
        material: dict[str, Any],
        binding: dict[str, Any] | None,
        adapter: Any,
        connection_id: str,
        tenant_id: str,
        conversation_hash: str,
    ) -> dict[str, Any]:
        material_id = str(material["id"])
        fallback = await self.repo.get_material_fallback(material_id)
        if not fallback:
            await self.repo.update_material(
                material_id,
                {"status": "reupload_required", "durability": "reupload_required"},
            )
            raise ProviderRequestError(
                "MATERIAL_REUPLOAD_REQUIRED",
                f"Provider binding is unavailable and no fallback bytes exist: {material_id}",
            )

        generation = int((binding or {}).get("generation") or material.get("binding_generation") or 0) + 1
        if self._uses_gemini_external_url(material, binding, adapter):
            fallback = await self._ensure_gemini_external_projection(
                material=material,
                fallback=fallback,
                tenant_id=tenant_id,
                conversation_hash=conversation_hash,
                request_id=None,
                session_id=None,
            )
            ttl_seconds = max(300, min(int(self.fallback.settings.supabase_signed_url_ttl), 604800))
            signed_url = await self.fallback.sign_read_url(fallback, expires_in=ttl_seconds)
            binding = external_url_binding(
                material_id=material_id,
                connection_id=connection_id,
                account_scope_hash=adapter.account_scope_hash,
                external_url=signed_url,
                object_id=str(fallback["object_id"]),
                generation=generation,
                ttl_seconds=ttl_seconds,
                metadata={
                    "transport": "supabase_external_url",
                    "storage_id": fallback.get("storage_id"),
                    "object_id": fallback.get("object_id"),
                    "refresh": True,
                },
            )
        else:
            data = await self.fallback.read(fallback)
            result = await adapter.prepare(
                MaterialFile(
                    material_id=material_id,
                    tenant_id=tenant_id,
                    conversation_hash=conversation_hash,
                    filename=str(material.get("filename") or material_id),
                    content_type=(
                        project_gemini_input_content_type(material.get("content_type"))
                        if str(getattr(adapter, "provider", "") or "").lower() == "gemini"
                        else str(material.get("content_type") or "application/octet-stream")
                    ),
                    size_bytes=len(data),
                    sha256=str(material.get("sha256") or ""),
                    data=data,
                ),
                generation=generation,
            )
            binding = dict(result.binding)
            binding["material_id"] = material_id

        binding.setdefault("created_at", utcnow().isoformat())
        binding["updated_at"] = utcnow().isoformat()
        await self.repo.upsert_provider_binding(binding)
        await self.repo.update_material(
            material_id,
            {
                "status": "ready_provider",
                "binding_generation": generation,
                "durability": "relay_backed",
            },
        )
        return binding

    @staticmethod
    def _uses_gemini_external_url(
        material: dict[str, Any],
        binding: dict[str, Any] | None,
        adapter: Any,
    ) -> bool:
        if str(getattr(adapter, "provider", "") or "").lower() != "gemini":
            return False
        if binding and str(binding.get("representation") or "") == GEMINI_EXTERNAL_URL_REPRESENTATION:
            return True
        metadata = material.get("metadata") if isinstance(material.get("metadata"), dict) else {}
        policy = metadata.get("_relay_gemini_transport") if isinstance(metadata.get("_relay_gemini_transport"), dict) else {}
        return str(policy.get("mode") or "") == "supabase_external_url"

    @staticmethod
    def _binding_usable(binding: dict[str, Any] | None) -> bool:
        if not provider_binding_is_usable(binding):
            return False
        expires = binding.get("expires_at")
        if not expires:
            return True
        try:
            dt = datetime.fromisoformat(str(expires).replace("Z", "+00:00"))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return dt > utcnow()
        except Exception:
            return False

    async def _ensure_responses_fallback_binding(
        self,
        *,
        material: dict[str, Any],
        fallback: dict[str, Any],
        connection_id: str,
        account_scope_hash: str,
        provider: str | None,
        protocol: str | None,
        transport_policy: dict[str, Any] | None,
        projected: dict[str, Any] | None = None,
        prefetched_binding: dict[str, Any] | None = None,
        prefetched_ready: bool = False,
    ) -> dict[str, Any]:
        from datetime import timedelta
        from app.protocol_adapters.wire_projection.responses_wire import (
            RESPONSES_FALLBACK_ADAPTER_VERSION,
            RESPONSES_TEXT_MIMES,
        )

        material_id = str(material["id"])
        mime = str(material.get("content_type") or "application/octet-stream").split(";", 1)[0].strip().lower()
        transports = set((transport_policy or {}).get("supported_material_transports") or ())
        if projected is not None:
            representation = "relay_structured_text"
            expected_file_id = str(projected.get("projection_object_id") or fallback.get("object_id") or "")
        elif mime.startswith("text/") or mime in RESPONSES_TEXT_MIMES:
            representation = "responses_inline_text"
            expected_file_id = str(fallback.get("object_id") or "")
        elif "external_signed_url" in transports and "inline_data" not in transports:
            representation = "responses_external_url"
            expected_file_id = str(fallback.get("object_id") or "")
        elif "external_signed_url" in transports and str(protocol or "") == "responses" and str(provider or "").lower() in {"grok", "xai"} and not mime.startswith("image/"):
            # Official xAI Grok input_file docs prefer file_url when external signed URLs are authorized.
            representation = "responses_external_url"
            expected_file_id = str(fallback.get("object_id") or "")
        else:
            representation = "responses_inline_data"
            expected_file_id = str(fallback.get("object_id") or "")

        if (
            prefetched_ready
            and (
                prefetched_binding is None
                or (
                    prefetched_binding.get("representation") == representation
                    and prefetched_binding.get("adapter_version") == RESPONSES_FALLBACK_ADAPTER_VERSION
                )
            )
        ):
            existing = prefetched_binding
        else:
            existing = await self.repo.get_provider_binding(
                material_id=material_id,
                connection_id=connection_id,
                account_scope_hash=account_scope_hash,
                purpose="inference_input",
                representation=representation,
                adapter_version=RESPONSES_FALLBACK_ADAPTER_VERSION,
            )
        safety_margin = max(
            300,
            int(getattr(self.fallback.settings, "historical_material_safety_seconds", 120) or 120) * 2,
        )
        if existing and self._binding_usable(existing):
            exp_raw = existing.get("expires_at")
            exp_dt = None
            if exp_raw:
                try:
                    exp_dt = datetime.fromisoformat(str(exp_raw).replace("Z", "+00:00"))
                    if exp_dt.tzinfo is None:
                        exp_dt = exp_dt.replace(tzinfo=timezone.utc)
                except Exception:
                    exp_dt = None
            existing_meta = existing.get("metadata") if isinstance(existing.get("metadata"), dict) else {}
            if (
                exp_dt is not None
                and exp_dt > utcnow() + timedelta(seconds=safety_margin)
                and str(existing.get("external_file_id") or "") == expected_file_id
                and existing_meta.get("sha256") == material.get("sha256")
            ):
                reused = dict(existing)
                reused["object_id"] = fallback.get("object_id")
                if projected:
                    for key in ("projection_object_id", "projection_sha256", "projection_size_bytes", "projected_content_type"):
                        if key in projected:
                            reused[key] = projected[key]
                return reused

        generation = max(int((existing or {}).get("generation") or 0), int(material.get("binding_generation") or 0)) + 1
        if representation == "responses_external_url":
            ttl_seconds = max(300, min(int(self.fallback.settings.supabase_signed_url_ttl), 604800))
            uri_val = await self.fallback.sign_read_url(fallback, expires_in=ttl_seconds)
            expiry = utcnow() + timedelta(seconds=ttl_seconds)
        else:
            uri_val = f"relay-fallback://{expected_file_id}"
            expiry = utcnow() + timedelta(days=90)

        now_iso = utcnow().isoformat()
        meta: dict[str, Any] = {
            "object_id": fallback.get("object_id"),
            "storage_id": fallback.get("storage_id"),
            "mime_type": material.get("content_type"),
            "size_bytes": fallback.get("size_bytes"),
            "sha256": material.get("sha256"),
        }
        if projected:
            meta.update({
                "is_docx_text_projection": True,
                "projection_object_id": projected.get("projection_object_id"),
                "projection_sha256": projected.get("projection_sha256"),
                "projection_size_bytes": projected.get("projection_size_bytes"),
                "projected_content_type": projected.get("projected_content_type"),
            })

        row = {
            "material_id": material_id,
            "provider": str(provider or "responses"),
            "connection_id": connection_id,
            "account_scope_hash": account_scope_hash,
            "purpose": "inference_input",
            "representation": representation,
            "adapter_version": RESPONSES_FALLBACK_ADAPTER_VERSION,
            "external_file_id": expected_file_id,
            "provider_file_id": expected_file_id,
            "external_uri": uri_val,
            "file_uri": uri_val,
            "state": "active",
            "processing_state": "active",
            "generation": generation,
            "expires_at": expiry.isoformat(),
            "last_verified_at": now_iso,
            "last_used_at": now_iso,
            "created_at": now_iso,
            "updated_at": now_iso,
            "metadata": meta,
        }
        persisted = dict(await self.repo.upsert_provider_binding(row) or row)
        persisted["object_id"] = fallback.get("object_id")
        if projected:
            for key in ("projection_object_id", "projection_sha256", "projection_size_bytes", "projected_content_type"):
                if key in projected:
                    persisted[key] = projected[key]
        await self.repo.update_material(
            material_id,
            {
                "status": "ready_provider",
                "binding_generation": generation,
                "durability": "relay_backed",
            },
        )
        return persisted

    @staticmethod
    def _snapshot(material: dict[str, Any], binding: dict[str, Any]) -> dict[str, Any]:
        metadata = binding.get("metadata") if isinstance(binding.get("metadata"), dict) else {}
        object_id = binding.get("object_id") or metadata.get("object_id")
        projection_object_id = binding.get("projection_object_id") or metadata.get("projection_object_id")
        extra: dict[str, Any] = {}
        if object_id:
            extra["object_id"] = object_id
        if projection_object_id:
            extra["projection_object_id"] = projection_object_id
            for key in ("projection_sha256", "projection_size_bytes", "projected_content_type"):
                val = binding.get(key) if key in binding else metadata.get(key)
                if val is not None:
                    extra[key] = val
        return {
            "material_id": material["id"],
            "binding_generation": int(binding.get("generation") or 1),
            "binding_kind": binding.get("representation") or binding.get("purpose") or "provider_file",
            "connection_id": binding.get("connection_id"),
            "account_scope_hash": binding.get("account_scope_hash"),
            "provider": binding.get("provider"),
            "purpose": binding.get("purpose"),
            "representation": binding.get("representation"),
            "external_file_id": binding.get("external_file_id") or binding.get("provider_file_id"),
            "external_uri": binding.get("external_uri") or binding.get("file_uri"),
            "content_sha256": material.get("sha256"),
            "content_type": (
                project_gemini_input_content_type(material.get("content_type"))
                if str(binding.get("provider") or "").lower() == "gemini"
                else material.get("content_type")
            ),
            "filename": material.get("filename"),
            **extra,
            "metadata": metadata,
        }

    async def bind_for_plan(self, state):
        if state.snapshot.get("placement_contract_version") is not None:
            return await self.bind_for_current_turn(state)
        return await self._bind_legacy_plan(state)

    async def bind_for_current_turn(self, state):
        from app.runtime.material_history import bind_for_current_turn
        return await bind_for_current_turn(self, state, self._bind_legacy_plan)

    async def verify_and_pin_historical(self, state):
        from app.runtime.material_history import verify_and_pin_historical
        return await verify_and_pin_historical(self.repo, state)

    async def _bind_legacy_plan(self, state):
        target_bind_ids = (
            list(state.expanded_bind_material_ids)
            if getattr(state, "expanded_bind_material_ids", None) is not None
            else list(state.material_ids)
        )
        existing_binding_snapshot = state.request_row.get("material_binding_snapshot")
        if not isinstance(existing_binding_snapshot, list):
            existing_binding_snapshot = None
        if existing_binding_snapshot is not None:
            expected_ids = [str(value) for value in target_bind_ids]
            actual_ids = [str(item.get("material_id") or "") for item in existing_binding_snapshot]
            if actual_ids != expected_ids:
                raise ProviderRequestError("MATERIAL_BINDING_MISMATCH",
                    "Frozen material binding identities differ from the accepted material manifest")
        binding_started_ms = now_ms()
        state.material_bindings = await self.freeze_for_request(
            material_ids=target_bind_ids,
            connection_id=str(state.snapshot["connection_id"]),
            tenant_id=state.request_row["tenant_id"],
            conversation_hash=state.request_row["conversation_hash"],
            existing_snapshot=existing_binding_snapshot,
            request_id=state.request_id,
            session_id=state.session_id,
            account_scope_id=(
                (
                    ((state.session.get("metadata") or {}).get("_relay_route") or {}).get("account_scope_id")
                    or state.snapshot.get("account_scope_id")
                )
                if state.snapshot.get("placement_contract_version") is not None
                else None
            ),
            provider=state.snapshot.get("provider"),
            protocol=state.snapshot.get("protocol"),
            gemini_inline_cache_strategy=(
                state.native_gemini
                and (state.snapshot.get("placement_contract_version") is None or not state.snapshot["material_placement_plan"].get("deduplicate_auto", True))
                and uses_inline_cache_transport_layout(state.session)
            ),
            gemini_session_material_ids=(
                [str(x) for x in (state.session.get("material_manifest") or []) if str(x)]
                if state.session.get("context_policy") == "conversation"
                else [str(x) for x in target_bind_ids if str(x)]
                if uses_request_material_cache_candidates_layout(state.session)
                else []
            ),
            document_projection_contract=(state.snapshot.get("capability_contract") if
                int(state.upgrade.get("version") or 0) >= 3 and state.upgrade.get("grok_mode") != "legacy_v1" else None),
            transport_policy=(state.session.get("metadata") or {}).get("_relay_material_transport"),
            context_policy=state.snapshot.get("context_policy", state.session.get("context_policy", "conversation")),
            effective_wire_protocol=state.snapshot.get("effective_wire_protocol") or state.snapshot.get("protocol"),
            explicit_cache_material_mode=(state.snapshot.get("cache_contract") or {}).get("explicit_cache_material_mode"),
            requested_cache_mode=state.snapshot.get("requested_cache_mode"),
            composite_text_bytes=(
                int((getattr(state, "composite_expansion", None) or {}).get("composite_text_bytes") or 0)
            ),
            history_estimated_bytes=(
                len(json.dumps(state.history, ensure_ascii=False, separators=(",", ":")).encode("utf-8"))
                if state.native_gemini and state.history
                else 0
            ),
            cache_budget_bytes=(state.upgrade.get("material_budget") if state.wire.get("normalize") else None),
        )
        if getattr(state, "composite_expansion", None) is not None:
            from app.runtime.composite_expander import build_sealed_ordered_parts

            state.sealed_ordered_parts = build_sealed_ordered_parts(
                state.composite_expansion,
                state.material_bindings,
            )
        log_info(
            logger,
            "material_bindings_frozen",
            request_id=state.request_id,
            session_id=state.session_id,
            connection_id=state.snapshot.get("connection_id"),
            route_revision=route_revision(state.session),
            material_count=len(target_bind_ids),
            reused_snapshot=existing_binding_snapshot is not None,
            duration_ms=elapsed_ms(binding_started_ms),
        )
        if state.snapshot.get("schema_version") == "relay-request/2.4" and existing_binding_snapshot is None:
            extract_oids = [
                str((item.get("metadata") or {}).get("extraction_object_id"))
                for item in state.material_bindings
                if item.get("purpose") == "file-extract" and (item.get("metadata") or {}).get("extraction_object_id")
            ]
            extract_objs: dict[str, dict[str, Any]] = {}
            if extract_oids:
                if hasattr(self.repo, "get_objects_map"):
                    extract_objs = await self.repo.get_objects_map(
                        extract_oids,
                        tenant_id=state.request_row["tenant_id"],
                        conversation_hash=state.request_row["conversation_hash"],
                    )
                else:
                    fetched_ext = await asyncio.gather(
                        *(
                            self.repo.get_object(
                                oid,
                                tenant_id=state.request_row["tenant_id"],
                                conversation_hash=state.request_row["conversation_hash"],
                            )
                            for oid in dict.fromkeys(extract_oids)
                        )
                    )
                    extract_objs = {oid: obj for oid, obj in zip(dict.fromkeys(extract_oids), fetched_ext) if obj}
            for item in state.material_bindings:
                metadata = item.get("metadata") or {}
                if item.get("purpose") == "file-extract":
                    oid = metadata.get("extraction_object_id")
                    obj = extract_objs.get(str(oid)) if oid else None
                    if not obj or not obj.get("sha256"):
                        raise ProviderRequestError("MATERIAL_BINDING_INVALID", "Extracted text has no immutable object identity")
                    item["metadata"] = {**metadata, "extraction_sha256": obj["sha256"]}
        if existing_binding_snapshot is None:
            if state.fence is not None:
                installed = await self.repo.install_request_material_binding_v3(
                    request_id=state.request_id,
                    snapshot=state.material_bindings,
                    fence_owner=state.fence.owner,
                    fence_epoch=state.fence.epoch,
                )
                if not installed:
                    raise ProviderRequestError(
                        "CACHE_BINDING_FENCE_REJECTED",
                        "Material binding snapshot was rejected by the Request execution fence",
                    )
            else:
                await self.repo.update_request(
                    state.request_row["id"],
                    {"material_binding_snapshot": state.material_bindings},
                )


