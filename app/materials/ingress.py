from __future__ import annotations

import hashlib
import logging
from typing import Any, TYPE_CHECKING
from urllib.parse import urlsplit, urlunsplit
from uuid import uuid4

import httpx

from app.config import Settings
from app.core.raw_error import raw_body_inline_fields
from app.protocol_adapters.base import ProviderHTTPError, ProviderRequestError
from app.storage_paths import relay_object_path
from app.utils import utcnow
from app.observability import elapsed_ms, error as log_error, info as log_info, warning as log_warning, now_ms, exception_failure_class
from app.supabase import supabase_failure_fields
from app.v2_repository import RelayV2Repository
from app.materials.fallback_storage import FallbackObjectStorage
from app.materials.provider_files.base import MaterialFile
from app.materials.provider_files.registry import ProviderFileRegistry
from app.materials.gemini_transport import GeminiTransportPolicyError, decide_gemini_transport, external_url_binding, project_gemini_external_url_filename, project_gemini_input_content_type
from app.materials.safe_fetch import MaterialFetchError, fetch_bytes

if TYPE_CHECKING:
    from app.execution_plane.route_resolver import RouteBinding


logger = logging.getLogger("model-relay-materials")


class MaterialIngressError(RuntimeError):
    def __init__(
        self,
        detail: dict[str, Any],
        *,
        status_code: int = 502,
        ingress_id: str | None = None,
        material_id: str | None = None,
    ) -> None:
        super().__init__(str(detail.get("message") or detail.get("code") or "material ingress failed"))
        self.detail = detail
        self.status_code = status_code
        self.ingress_id = ingress_id
        self.material_id = material_id


class MaterialIngress:
    """Provider-native-first material ingress with full lifecycle observability.

    Public callers express provider/model intent. ``route_binding`` is resolved
    by Relay before this class is called. The legacy ``target_connection_id``
    argument remains only for internal/unit compatibility and is never sourced
    from the public API route decision in contract 2.1.
    """

    def __init__(
        self,
        repo: RelayV2Repository,
        fallback: FallbackObjectStorage,
        file_adapters: ProviderFileRegistry,
        settings: Settings,
    ) -> None:
        self.repo = repo
        self.fallback = fallback
        self.file_adapters = file_adapters
        self.settings = settings

    @staticmethod
    def _validate_inference_modality(
        *,
        eligible_contracts: list[dict[str, Any]] | tuple[dict[str, Any], ...] | None,
        purpose: str,
        provider: str | None,
        model: str | None,
        filename: str,
        content_type: Any,
        ingress_id: str,
        material_id: str | None = None,
        phase: str,
    ) -> None:
        if purpose != "inference_input" or not eligible_contracts or not model:
            return
        from app.execution_plane.acceptance_support import check_material_modality_for_contracts

        detail = check_material_modality_for_contracts(
            contracts=eligible_contracts,
            model=model,
            content_type=content_type,
            filename=filename,
            material_id=material_id,
        )
        if detail is None:
            return
        payload = {"source": "relay", **detail}
        log_warning(
            logger,
            "material_ingress_modality_rejected",
            ingress_id=ingress_id,
            provider=provider,
            model=model,
            purpose=purpose,
            phase=phase,
            filename=filename,
            content_type=detail.get("content_type"),
            modality=detail.get("modality"),
            allowed_modalities=detail.get("allowed_modalities"),
            failure_class="client",
        )
        raise MaterialIngressError(
            payload,
            status_code=409,
            ingress_id=ingress_id,
            material_id=material_id,
        )

    async def create(
        self,
        *,
        tenant_id: str,
        conversation_hash: str,
        idempotency_key: str,
        filename: str,
        content_type: str | None,
        data: bytes | None = None,
        source_url: str | None = None,
        source_ref: str | None = None,
        parent_material_id: str | None = None,
        ordinal: int | None = None,
        metadata: dict[str, Any] | None = None,
        route_binding: "RouteBinding | None" = None,
        target_connection_id: str | None = None,
        durability_policy: str | None = None,
        fallback_policy: str | None = None,
        declared_size: int | None = None,
        request_file_total_bytes: int | None = None,
        request_file_count: int | None = None,
        material_batch_id: str | None = None,
        ingress_id: str | None = None,
        purpose: str = "inference_input",
        eligible_contracts: list[dict[str, Any]] | tuple[dict[str, Any], ...] | None = None,
        parse_mode: str = "none",
        parse_execution: str = "none",
    ) -> dict[str, Any]:
        ingress_id = ingress_id or f"ing_{uuid4().hex}"
        ingress_started_ms = now_ms()
        normalized_parse_mode = str(parse_mode or "none").strip().lower()
        if normalized_parse_mode not in {"none", "structured_ir"}:
            raise MaterialIngressError(
                {"source": "relay", "code": "INVALID_PARSE_MODE", "message": "parse_mode must be none or structured_ir"},
                status_code=422,
                ingress_id=ingress_id,
            )
        is_structured_source = purpose == "source_document"
        if is_structured_source or (normalized_parse_mode == "structured_ir" and purpose == "archive"):
            route_binding = None
            target_connection_id = None
            eligible_contracts = None
        if purpose == "source_document":
            durability_policy = "relay_backed"
        resolved_connection_id = route_binding.connection_id if route_binding is not None else target_connection_id
        provider = route_binding.provider if route_binding is not None else None
        model = route_binding.model if route_binding is not None else None
        route_revision = route_binding.route_revision if route_binding is not None else None
        source_kind = "readable_url" if source_url is not None else "inline"

        log_info(
            logger,
            "material_ingress_started",
            ingress_id=ingress_id,
            filename=filename,
            declared_content_type=content_type,
            declared_size=declared_size,
            provider=provider,
            model=model,
            purpose=purpose,
            connection_id=resolved_connection_id,
            route_revision=route_revision,
            source_kind=source_kind,
        )

        existing = await self.repo.find_material_by_idempotency(tenant_id, idempotency_key)
        if existing:
            existing_connection = existing.get("target_connection_id")
            if resolved_connection_id and existing_connection and str(existing_connection) != str(resolved_connection_id):
                detail = {
                    "source": "relay",
                    "code": "IDEMPOTENCY_ROUTE_CONFLICT",
                    "message": "Idempotency-Key already identifies a Material bound to a different Relay route",
                }
                log_error(
                    logger,
                    "material_ingress_idempotency_route_conflict",
                    ingress_id=ingress_id,
                    material_id=existing.get("id"),
                    provider=provider,
                    model=model,
                    route_revision=route_revision,
                    connection_id=resolved_connection_id,
                    existing_connection_id=existing_connection,
                    failure_class="client",
                )
                raise MaterialIngressError(
                    detail,
                    status_code=409,
                    ingress_id=ingress_id,
                    material_id=str(existing.get("id") or "") or None,
                )
            log_info(
                logger,
                "material_ingress_idempotent_reuse",
                ingress_id=ingress_id,
                material_id=existing.get("id"),
                provider=provider,
                model=model,
                route_revision=route_revision,
                connection_id=existing.get("target_connection_id"),
                status=existing.get("status"),
                duration_ms=elapsed_ms(ingress_started_ms),
            )
            return existing

        durability_policy = (durability_policy or self.settings.material_default_durability_policy).lower()
        fallback_policy = (fallback_policy or self.settings.material_default_fallback_policy).lower()
        try:
            if durability_policy not in {"native_first", "relay_backed"}:
                raise ValueError("durability_policy must be native_first or relay_backed")
            if fallback_policy not in {"never", "on_provider_unavailable", "always"}:
                raise ValueError("fallback_policy must be never, on_provider_unavailable or always")
        except ValueError as exc:
            log_warning(
                logger,
                "material_policy_validation_failed",
                exc_info=True,
                ingress_id=ingress_id,
                provider=provider,
                model=model,
                purpose=purpose,
                route_revision=route_revision,
                connection_id=resolved_connection_id,
                durability_policy=durability_policy,
                fallback_policy=fallback_policy,
                failure_class="client",
                exception_type=type(exc).__name__,
                message=str(exc),
            )
            raise MaterialIngressError(
                {"source": "relay", "code": "MATERIAL_POLICY_INVALID", "message": str(exc)},
                status_code=400,
                ingress_id=ingress_id,
            ) from exc

        detected_content_type = content_type
        explicit_mime = (content_type or "").split(";", 1)[0].strip().lower()
        if explicit_mime and explicit_mime != "application/octet-stream":
            self._validate_inference_modality(
                eligible_contracts=eligible_contracts,
                purpose=purpose,
                provider=provider,
                model=model,
                filename=filename,
                content_type=explicit_mime,
                ingress_id=ingress_id,
                phase="pre_fetch",
            )
        if source_url is not None and data is None:
            fetch_started_ms = now_ms()
            safe_source = self._sanitized_source_url(source_url)
            log_info(
                logger,
                "material_source_fetch_started",
                ingress_id=ingress_id,
                provider=provider,
                model=model,
                route_revision=route_revision,
                source_url=safe_source,
                max_bytes=self.settings.material_ingress_max_bytes,
            )
            try:
                data, fetched_content_type = await fetch_bytes(
                    source_url,
                    max_bytes=self.settings.material_ingress_max_bytes,
                    timeout_seconds=self.settings.material_ingress_timeout_seconds,
                    allow_http=self.settings.material_allow_http,
                )
                detected_content_type = detected_content_type or fetched_content_type
                log_info(
                    logger,
                    "material_source_fetch_completed",
                    ingress_id=ingress_id,
                    provider=provider,
                    model=model,
                    source_url=safe_source,
                    duration_ms=elapsed_ms(fetch_started_ms),
                    size_bytes=len(data),
                    content_type=fetched_content_type,
                )
            except Exception as exc:
                detail = self._source_error_detail(exc)
                log_error(
                    logger,
                    "material_source_fetch_failed",
                    exc_info=True,
                    ingress_id=ingress_id,
                    provider=provider,
                    model=model,
                    route_revision=route_revision,
                    connection_id=resolved_connection_id,
                    source_url=safe_source,
                    phase=getattr(exc, "phase", "source_fetch"),
                    duration_ms=elapsed_ms(fetch_started_ms),
                    failure_class=self._source_failure_class(exc),
                    upstream_http_status=getattr(exc, "status_code", None),
                    bytes_received=getattr(exc, "bytes_received", None),
                    exception_type=type(exc).__name__,
                    error_code=getattr(exc, "code", None),
                )
                status_code = 400 if getattr(exc, "code", "") in {
                    "MATERIAL_SOURCE_POLICY_REJECTED",
                    "MATERIAL_SOURCE_TOO_LARGE",
                } else 502
                raise MaterialIngressError(
                    detail,
                    status_code=status_code,
                    ingress_id=ingress_id,
                ) from exc

        try:
            if data is None:
                raise ValueError("material data is required")
            if len(data) > self.settings.material_ingress_max_bytes:
                raise ValueError("material exceeds configured ingress size limit")
            if declared_size is not None and int(declared_size) != len(data):
                raise ValueError(
                    f"declared_size does not match received bytes: declared={declared_size} actual={len(data)}"
                )
        except ValueError as exc:
            log_warning(
                logger,
                "material_payload_validation_failed",
                exc_info=True,
                ingress_id=ingress_id,
                provider=provider,
                model=model,
                purpose=purpose,
                route_revision=route_revision,
                connection_id=resolved_connection_id,
                actual_size=len(data) if data is not None else None,
                declared_size=declared_size,
                failure_class="client",
                exception_type=type(exc).__name__,
                message=str(exc),
            )
            raise MaterialIngressError(
                {"source": "relay", "code": "MATERIAL_PAYLOAD_INVALID", "message": str(exc)},
                status_code=400,
                ingress_id=ingress_id,
            ) from exc

        detected_content_type = (detected_content_type or "application/octet-stream").split(";", 1)[0].strip()
        self._validate_inference_modality(
            eligible_contracts=eligible_contracts,
            purpose=purpose,
            provider=provider,
            model=model,
            filename=filename,
            content_type=detected_content_type,
            ingress_id=ingress_id,
            phase="pre_storage",
        )

        gemini_transport = None
        if provider == "gemini" and purpose == "inference_input":
            try:
                gemini_transport = decide_gemini_transport(
                    actual_size=len(data),
                    request_file_total_bytes=request_file_total_bytes,
                    request_file_count=request_file_count,
                    threshold_bytes=int(getattr(self.settings, "gemini_cache_inline_fallback_limit_bytes", 70 * 1024 * 1024)),
                )
            except GeminiTransportPolicyError as exc:
                log_warning(
                    logger,
                    "gemini_material_transport_validation_failed",
                    exc_info=True,
                    ingress_id=ingress_id,
                    provider=provider,
                    model=model,
                    connection_id=resolved_connection_id,
                    actual_size=len(data),
                    request_file_total_bytes=request_file_total_bytes,
                    request_file_count=request_file_count,
                    material_batch_id=material_batch_id,
                    failure_class="client",
                    exception_type=type(exc).__name__,
                    message=str(exc),
                )
                raise MaterialIngressError(
                    {
                        "source": "relay",
                        "code": "GEMINI_REQUEST_FILE_TOTAL_INVALID",
                        "message": str(exc),
                    },
                    status_code=400,
                    ingress_id=ingress_id,
                ) from exc
            log_info(
                logger,
                "gemini_material_transport_selected",
                ingress_id=ingress_id,
                provider=provider,
                model=model,
                connection_id=resolved_connection_id,
                route_revision=route_revision,
                transport_mode=gemini_transport.mode,
                decision_source=gemini_transport.source,
                relay_actual_bytes=gemini_transport.total_bytes,
                caller_total_hint=gemini_transport.caller_total_hint,
                request_file_count_hint=request_file_count,
                material_batch_id=material_batch_id,
                cache_inline_fallback_limit_bytes=gemini_transport.threshold_bytes,
                material_size_bytes=len(data),
            )
            if gemini_transport.caller_total_hint is not None:
                log_info(
                    logger,
                    "gemini_client_size_hint_recorded",
                    ingress_id=ingress_id,
                    provider=provider,
                    model=model,
                    connection_id=resolved_connection_id,
                    material_batch_id=material_batch_id,
                    caller_total_hint=gemini_transport.caller_total_hint,
                    material_actual_bytes=gemini_transport.total_bytes,
                    reason="Request aggregate is recomputed from frozen Material rows before provider placement",
                )

        digest = hashlib.sha256(data).hexdigest()
        material_id = f"mat_{uuid4().hex}"
        route_meta = route_binding.internal_metadata() if route_binding is not None else None
        material_metadata = dict(metadata or {})
        if route_meta is not None:
            material_metadata["_relay_route"] = route_meta
        material_metadata["_relay_material_intent"] = {
            "provider": provider,
            "model": model,
            "purpose": purpose,
        }
        if gemini_transport is not None:
            material_metadata["_relay_gemini_transport"] = {
                "mode": gemini_transport.mode,
                "decision_source": gemini_transport.source,
                "relay_actual_bytes": gemini_transport.total_bytes,
                "caller_total_hint": gemini_transport.caller_total_hint,
                "request_file_count_hint": request_file_count,
                "material_batch_id": material_batch_id,
                "cache_inline_fallback_limit_bytes": gemini_transport.threshold_bytes,
            }
        from app.materials.status import material_expires_at_iso

        created_at_dt = utcnow()
        source_expires_at = (
            material_expires_at_iso(
                self.settings,
                material_kind="source_document",
                purpose=purpose,
                now=created_at_dt,
            )
            if is_structured_source
            else None
        )
        try:
            row = await self.repo.create_material(
                {
                    "id": material_id,
                    "tenant_id": tenant_id,
                    "conversation_hash": conversation_hash,
                    "status": "binding" if resolved_connection_id else "receiving",
                    "idempotency_key": idempotency_key,
                    "filename": filename,
                    "content_type": detected_content_type,
                    "size_bytes": len(data),
                    "declared_size": declared_size,
                    "actual_size": len(data),
                    "sha256": digest,
                    "object_id": None,
                    "source_kind": source_kind,
                    "source_ref": source_ref,
                    "source_url": self._sanitized_source_url(source_url),
                    "source_recoverable": False,
                    "target_connection_id": resolved_connection_id,
                    "durability_policy": durability_policy,
                    "fallback_policy": fallback_policy,
                    "durability": "provider_bound" if resolved_connection_id else "relay_backed",
                    "parent_material_id": parent_material_id,
                    "ordinal": ordinal,
                    "material_kind": "source_document" if is_structured_source else "atomic",
                    "parse_mode": normalized_parse_mode,
                    "parse_execution": (parse_execution if normalized_parse_mode == "structured_ir" else "none"),
                    "parse_status": "queued" if normalized_parse_mode == "structured_ir" else "none",
                    "metadata": material_metadata,
                    "created_at": created_at_dt.isoformat(),
                    **({"expires_at": source_expires_at} if source_expires_at else {}),
                }
            )
        except Exception as exc:
            from app.supabase import SupabaseError

            if isinstance(exc, SupabaseError) and exc.status_code == 409:
                reused = await self.repo.find_material_by_idempotency(tenant_id, idempotency_key)
                if reused:
                    return reused
            supabase_fields = supabase_failure_fields(exc)
            log_error(
                logger,
                "material_registry_create_failed",
                exc_info=True,
                ingress_id=ingress_id,
                material_id=material_id,
                provider=provider,
                model=model,
                purpose=purpose,
                route_revision=route_revision,
                connection_id=resolved_connection_id,
                failure_class="dependency" if ("supabase" in type(exc).__name__.lower() or bool(supabase_fields)) else "relay",
                exception_type=type(exc).__name__,
                duration_ms=elapsed_ms(ingress_started_ms),
                **supabase_fields,
            )
            raise

        if route_binding is not None:
            log_info(
                logger,
                "material_route_bound",
                ingress_id=ingress_id,
                material_id=material_id,
                provider=route_binding.provider,
                model=route_binding.model,
                purpose=purpose,
                route_revision=route_binding.route_revision,
                connection_id=route_binding.connection_id,
                file_adapter_version=route_binding.file_adapter_version,
                account_scope_hash=route_binding.account_scope_hash,
            )

        adapter = self.file_adapters.maybe_get(resolved_connection_id)
        fallback_row: dict[str, Any] | None = None

        if adapter is None:
            fallback_row = await self._store_fallback_logged(
                ingress_id=ingress_id,
                row=row,
                data=data,
                retention_policy="bridge" if resolved_connection_id else "archive",
                provider=provider,
                connection_id=resolved_connection_id,
            )
            updated = await self.repo.update_material(
                material_id,
                {
                    "status": "ready",
                    "object_id": fallback_row["object_id"],
                    "durability": "relay_backed",
                },
            ) or row
            log_info(
                logger,
                "material_ingress_completed",
                ingress_id=ingress_id,
                material_id=material_id,
                provider=provider,
                model=model,
                connection_id=resolved_connection_id,
                route_revision=route_revision,
                status="ready",
                durability="relay_backed",
                fallback_stored=True,
                duration_ms=elapsed_ms(ingress_started_ms),
            )
            return updated

        if gemini_transport is not None and str(adapter.provider or "").lower() == "gemini":
            # Relay 4.3 defers all Gemini provider placement until the Request
            # has the authoritative aggregate material set. This is what lets a
            # <70 MiB Request avoid Gemini Files API entirely and lets a >=70 MiB
            # Request cache only the deterministic small stable subset before
            # uploading the remaining inference-only files.
            fallback_row = await self._store_fallback_logged(
                ingress_id=ingress_id,
                row=row,
                data=data,
                retention_policy="gemini-request-staging",
                provider=provider,
                connection_id=resolved_connection_id,
            )
            updated_metadata = dict(material_metadata)
            policy = dict(updated_metadata.get("_relay_gemini_transport") or {})
            policy.update(
                {
                    "mode": "relay_staged",
                    "decision_source": "relay_staging_request_aggregate_deferred",
                    "provider_placement_deferred": True,
                    "cache_inline_fallback_limit_bytes": gemini_transport.threshold_bytes,
                }
            )
            updated_metadata["_relay_gemini_transport"] = policy
            updated = await self.repo.update_material(
                material_id,
                {
                    "status": "ready",
                    "object_id": fallback_row["object_id"],
                    "durability": "relay_backed",
                    "metadata": updated_metadata,
                },
            ) or row
            log_info(
                logger,
                "gemini_material_staged_for_request_strategy",
                ingress_id=ingress_id,
                material_id=material_id,
                provider=provider,
                model=model,
                connection_id=resolved_connection_id,
                route_revision=route_revision,
                material_size_bytes=len(data),
                caller_total_hint=gemini_transport.caller_total_hint,
                cache_inline_fallback_limit_bytes=gemini_transport.threshold_bytes,
                provider_file_upload_attempted=False,
                fallback_stored=True,
                duration_ms=elapsed_ms(ingress_started_ms),
            )
            return updated

        # Non-Gemini provider-file paths keep their existing eager behavior.

        force_no_supabase = bool(
            gemini_transport is not None and gemini_transport.mode == "gemini_files"
        )
        if force_no_supabase and (durability_policy == "relay_backed" or fallback_policy == "always"):
            log_warning(
                logger,
                "gemini_files_supabase_policy_suppressed",
                ingress_id=ingress_id,
                material_id=material_id,
                provider=provider,
                model=model,
                connection_id=resolved_connection_id,
                relay_actual_bytes=gemini_transport.total_bytes,
                cache_inline_fallback_limit_bytes=gemini_transport.threshold_bytes,
                durability_policy=durability_policy,
                fallback_policy=fallback_policy,
                reason="Gemini Files API path selected; input bytes must not be written to Supabase",
            )

        generation = 1
        attempt_id = f"mba_{uuid4().hex}"
        await self._safe_create_attempt(
            {
                "attempt_id": attempt_id,
                "material_id": material_id,
                "connection_id": resolved_connection_id,
                "account_scope_hash": adapter.account_scope_hash,
                "generation": generation,
                "phase": "started",
                "uncertain": False,
                "detail": {"provider": adapter.provider, "adapter_version": adapter.adapter_version},
                "created_at": utcnow().isoformat(),
            },
            ingress_id=ingress_id,
        )

        provider_content_type = (
            project_gemini_input_content_type(detected_content_type)
            if str(adapter.provider or "").lower() == "gemini"
            else detected_content_type
        )
        material_file = MaterialFile(
            material_id=material_id,
            tenant_id=tenant_id,
            conversation_hash=conversation_hash,
            filename=filename,
            content_type=provider_content_type,
            size_bytes=len(data),
            sha256=digest,
            data=data,
        )
        binding_started_ms = now_ms()
        log_info(
            logger,
            "provider_file_binding_started",
            ingress_id=ingress_id,
            material_id=material_id,
            provider=adapter.provider,
            connection_id=resolved_connection_id,
            adapter_version=adapter.adapter_version,
            route_revision=route_revision,
            generation=generation,
            size_bytes=len(data),
            content_type=detected_content_type,
        )
        try:
            result = await adapter.prepare(material_file, generation=generation)
            binding = dict(result.binding)
            binding["material_id"] = material_id
            binding.setdefault("created_at", utcnow().isoformat())
            binding["updated_at"] = utcnow().isoformat()
            await self.repo.upsert_provider_binding(binding)
            response_ref = await self._archive_attempt_payload(
                row,
                attempt_id,
                result.raw_response,
                result.raw_response_content_type or "application/octet-stream",
                "provider-response.bin",
            )
            await self._safe_update_attempt(
                attempt_id,
                {
                    "phase": result.phase,
                    "provider_request_id": result.request_id,
                    "raw_response_ref": response_ref,
                    "uncertain": False,
                    "completed_at": utcnow().isoformat(),
                },
                ingress_id=ingress_id,
                material_id=material_id,
            )
            log_info(
                logger,
                "provider_file_binding_completed",
                ingress_id=ingress_id,
                material_id=material_id,
                provider=adapter.provider,
                connection_id=resolved_connection_id,
                adapter_version=adapter.adapter_version,
                route_revision=route_revision,
                generation=generation,
                phase=result.phase,
                http_status=result.http_status,
                upstream_request_id=result.request_id,
                duration_ms=elapsed_ms(binding_started_ms),
            )
        except Exception as exc:
            log_error(
                logger,
                "provider_file_binding_failed",
                exc_info=True,
                ingress_id=ingress_id,
                material_id=material_id,
                provider=adapter.provider,
                connection_id=resolved_connection_id,
                adapter_version=adapter.adapter_version,
                route_revision=route_revision,
                generation=generation,
                phase=getattr(exc, "phase", None),
                duration_ms=elapsed_ms(binding_started_ms),
                failure_class=exception_failure_class(exc),
                upstream_http_status=getattr(exc, "status_code", None),
                upstream_request_id=getattr(exc, "request_id", None),
                stream_interrupted=getattr(exc, "stream_interrupted", False),
                bytes_received=getattr(exc, "bytes_received", None),
                exception_type=type(exc).__name__,
            )
            error_ref = None
            raw_error = self._error_detail(exc)
            raw_error["ingress_id"] = ingress_id
            raw_error["material_id"] = material_id
            if isinstance(exc, ProviderHTTPError):
                error_ref = await self._archive_attempt_payload(
                    row,
                    attempt_id,
                    exc.body,
                    exc.content_type or "application/octet-stream",
                    "provider-error.bin",
                )
            await self._safe_update_attempt(
                attempt_id,
                {
                    "phase": getattr(exc, "phase", None) or "failed",
                    "provider_request_id": getattr(exc, "request_id", None),
                    "raw_error_ref": error_ref,
                    "uncertain": self._is_uncertain(exc),
                    "detail": raw_error,
                    "completed_at": utcnow().isoformat(),
                },
                ingress_id=ingress_id,
                material_id=material_id,
            )
            if gemini_transport is not None and str(adapter.provider or "").lower() == "gemini":
                return await self._activate_gemini_files_failure_fallback(
                    ingress_id=ingress_id,
                    row=row,
                    data=data,
                    adapter=adapter,
                    connection_id=str(resolved_connection_id),
                    material_metadata=material_metadata,
                    material_batch_id=material_batch_id,
                    files_error=raw_error,
                    generation=generation,
                    provider=provider,
                    model=model,
                    route_revision=route_revision,
                    started_ms=ingress_started_ms,
                )

            if (
                not force_no_supabase
                and fallback_policy in {"on_provider_unavailable", "always"}
                and self._fallback_eligible(exc)
            ):
                fallback_row = await self._store_fallback_logged(
                    ingress_id=ingress_id,
                    row=row,
                    data=data,
                    retention_policy="provider-unavailable",
                    provider=adapter.provider,
                    connection_id=resolved_connection_id,
                )
                log_warning(
                    logger,
                    "material_provider_fallback_activated",
                    ingress_id=ingress_id,
                    material_id=material_id,
                    provider=adapter.provider,
                    connection_id=resolved_connection_id,
                    route_revision=route_revision,
                    failure_class=exception_failure_class(exc),
                    upstream_http_status=getattr(exc, "status_code", None),
                    retention_policy="provider-unavailable",
                    duration_ms=elapsed_ms(ingress_started_ms),
                )
                updated = await self.repo.update_material(
                    material_id,
                    {
                        "status": "fallback_stored",
                        "object_id": fallback_row["object_id"],
                        "durability": "relay_backed",
                        "metadata": {**material_metadata, "last_binding_error": raw_error},
                    },
                ) or row
                log_info(
                    logger,
                    "material_ingress_completed",
                    ingress_id=ingress_id,
                    material_id=material_id,
                    provider=adapter.provider,
                    model=model,
                    connection_id=resolved_connection_id,
                    route_revision=route_revision,
                    status="fallback_stored",
                    durability="relay_backed",
                    fallback_stored=True,
                    duration_ms=elapsed_ms(ingress_started_ms),
                )
                return updated
            await self.repo.update_material(
                material_id,
                {"status": "failed", "metadata": {**material_metadata, "last_binding_error": raw_error}},
            )
            raise MaterialIngressError(
                raw_error,
                status_code=502,
                ingress_id=ingress_id,
                material_id=material_id,
            ) from exc

        if not force_no_supabase and (durability_policy == "relay_backed" or fallback_policy == "always"):
            fallback_row = await self._store_fallback_logged(
                ingress_id=ingress_id,
                row=row,
                data=data,
                retention_policy="durability" if durability_policy == "relay_backed" else "policy-always",
                provider=adapter.provider,
                connection_id=resolved_connection_id,
            )

        log_info(
            logger,
            "material_ingress_completed",
            ingress_id=ingress_id,
            material_id=material_id,
            provider=adapter.provider,
            model=model,
            connection_id=resolved_connection_id,
            route_revision=route_revision,
            status="ready_provider",
            durability="relay_backed" if fallback_row else "provider_bound",
            fallback_stored=bool(fallback_row),
            duration_ms=elapsed_ms(ingress_started_ms),
        )
        return await self.repo.update_material(
            material_id,
            {
                "status": "ready_provider",
                "object_id": fallback_row["object_id"] if fallback_row else None,
                "durability": "relay_backed" if fallback_row else "provider_bound",
                "binding_generation": generation,
            },
        ) or row

    async def _activate_gemini_files_failure_fallback(
        self,
        *,
        ingress_id: str,
        row: dict[str, Any],
        data: bytes,
        adapter: Any,
        connection_id: str,
        material_metadata: dict[str, Any],
        material_batch_id: str | None,
        files_error: dict[str, Any],
        generation: int,
        provider: str | None,
        model: str | None,
        route_revision: str | None,
        started_ms: float,
    ) -> dict[str, Any]:
        """Fallback after a Gemini Files API failure.

        Supabase is deliberately second choice. The signed External URL remains
        an inference representation; Relay 4.0 may separately project the same
        fallback bytes as inlineData into CachedContent for Session-stable cache
        material without changing the canonical Material or this binding.
        """

        material_id = str(row["id"])
        projected_content_type = project_gemini_input_content_type(row.get("content_type"))
        projected_filename = project_gemini_external_url_filename(
            row.get("filename"), row.get("content_type")
        )
        fallback_row = await self._store_fallback_logged(
            ingress_id=ingress_id,
            row=row,
            data=data,
            retention_policy="gemini-files-failure-bridge",
            provider=provider,
            connection_id=connection_id,
            filename_override=projected_filename,
            content_type_override=projected_content_type,
        )
        ttl_seconds = max(300, min(int(self.settings.supabase_signed_url_ttl), 604800))
        signed_url = await self.fallback.sign_read_url(fallback_row, expires_in=ttl_seconds)
        binding = external_url_binding(
            material_id=material_id,
            connection_id=connection_id,
            account_scope_hash=adapter.account_scope_hash,
            external_url=signed_url,
            object_id=str(fallback_row["object_id"]),
            generation=generation,
            ttl_seconds=ttl_seconds,
            metadata={
                "transport": "supabase_external_url",
                "files_api_fallback": True,
                "cache_projection": "inline_candidate",
                "storage_id": fallback_row.get("storage_id"),
                "object_id": fallback_row.get("object_id"),
                "material_batch_id": material_batch_id,
                "source_filename": row.get("filename"),
                "source_content_type": row.get("content_type"),
                "projected_filename": projected_filename,
                "projected_content_type": projected_content_type,
                "projection_revision": "gemini-external-url-projection/2",
                "files_api_failure": {
                    "source": files_error.get("source"),
                    "code": files_error.get("code"),
                    "upstream_http_status": files_error.get("upstream_http_status"),
                    "phase": files_error.get("phase"),
                    "exception_type": files_error.get("exception_type"),
                },
            },
        )
        binding.setdefault("created_at", utcnow().isoformat())
        binding["updated_at"] = utcnow().isoformat()
        await self.repo.upsert_provider_binding(binding)

        metadata = dict(material_metadata)
        policy = dict(metadata.get("_relay_gemini_transport") or {})
        policy.update(
            {
                "mode": "gemini_files_primary_external_url_fallback",
                "decision_source": "gemini_files_failure",
                "files_api_failed": True,
                "cache_inline_candidate": True,
            }
        )
        metadata["_relay_gemini_transport"] = policy
        metadata["last_binding_error"] = files_error
        updated = await self.repo.update_material(
            material_id,
            {
                "status": "ready_provider",
                "object_id": fallback_row["object_id"],
                "durability": "relay_backed",
                "binding_generation": generation,
                "metadata": metadata,
            },
        ) or row
        log_warning(
            logger,
            "gemini_files_fallback_external_url_activated",
            ingress_id=ingress_id,
            material_id=material_id,
            provider=provider,
            model=model,
            connection_id=connection_id,
            route_revision=route_revision,
            representation="gemini_external_url",
            cache_projection="inline_candidate",
            size_bytes=len(data),
            duration_ms=elapsed_ms(started_ms),
        )
        return updated

    async def _store_fallback_logged(
        self,
        *,
        ingress_id: str,
        row: dict[str, Any],
        data: bytes,
        retention_policy: str,
        provider: str | None,
        connection_id: str | None,
        filename_override: str | None = None,
        content_type_override: str | None = None,
    ) -> dict[str, Any]:
        started_ms = now_ms()
        log_info(
            logger,
            "material_fallback_store_started",
            ingress_id=ingress_id,
            material_id=row.get("id"),
            provider=provider,
            connection_id=connection_id,
            retention_policy=retention_policy,
            size_bytes=len(data),
        )
        try:
            result = await self.fallback.store(
                material_id=row["id"],
                tenant_id=row["tenant_id"],
                conversation_hash=row["conversation_hash"],
                filename=str(filename_override or row["filename"]),
                content_type=str(content_type_override or row["content_type"]),
                data=data,
                retention_policy=retention_policy,
            )
        except Exception as exc:
            log_error(
                logger,
                "material_fallback_store_failed",
                exc_info=True,
                ingress_id=ingress_id,
                material_id=row.get("id"),
                provider=provider,
                connection_id=connection_id,
                retention_policy=retention_policy,
                duration_ms=elapsed_ms(started_ms),
                failure_class="dependency",
                dependency="fallback_storage",
                exception_type=type(exc).__name__,
                **supabase_failure_fields(exc),
            )
            raise
        log_info(
            logger,
            "material_fallback_store_completed",
            ingress_id=ingress_id,
            material_id=row.get("id"),
            provider=provider,
            connection_id=connection_id,
            retention_policy=retention_policy,
            storage_id=result.get("storage_id"),
            duration_ms=elapsed_ms(started_ms),
        )
        return result

    async def _archive_attempt_payload(
        self,
        material: dict[str, Any],
        attempt_id: str,
        data: bytes | None,
        content_type: str,
        filename: str,
    ) -> str | None:
        if data is None:
            return None
        object_id = f"obj_{uuid4().hex}"
        path = relay_object_path(
            self.settings,
            material["tenant_id"],
            material["conversation_hash"],
            object_id,
            f"{attempt_id}-{filename}",
        )
        backend = self.fallback.storage.get(self.settings.default_storage_id)
        location = await backend.put_bytes(path, data, content_type=content_type.split(";", 1)[0])
        await self.repo.create_object(
            {
                "id": object_id,
                "tenant_id": material["tenant_id"],
                "conversation_hash": material["conversation_hash"],
                "storage_id": location.storage_id,
                "bucket": location.bucket,
                "object_key": location.key,
                "sha256": hashlib.sha256(data).hexdigest(),
                "size_bytes": len(data),
                "content_type": content_type,
                "created_at": utcnow().isoformat(),
            }
        )
        return object_id

    async def _safe_create_attempt(self, row: dict[str, Any], *, ingress_id: str) -> None:
        try:
            await self.repo.create_binding_attempt(row)
        except Exception as exc:
            log_warning(
                logger,
                "material_binding_attempt_audit_failed",
                ingress_id=ingress_id,
                material_id=row.get("material_id"),
                attempt_id=row.get("attempt_id"),
                phase="create",
                exception_type=type(exc).__name__,
            )

    async def _safe_update_attempt(
        self,
        attempt_id: str,
        values: dict[str, Any],
        *,
        ingress_id: str,
        material_id: str,
    ) -> None:
        try:
            await self.repo.update_binding_attempt(attempt_id, values)
        except Exception as exc:
            log_warning(
                logger,
                "material_binding_attempt_audit_failed",
                ingress_id=ingress_id,
                material_id=material_id,
                attempt_id=attempt_id,
                phase="update",
                exception_type=type(exc).__name__,
            )

    @staticmethod
    def _fallback_eligible(exc: BaseException) -> bool:
        if isinstance(exc, ProviderHTTPError):
            return exc.status_code in {408, 425} or exc.status_code >= 500
        if isinstance(exc, (httpx.TransportError, TimeoutError)):
            return True
        if isinstance(exc, ProviderRequestError):
            return exc.code in {"PROVIDER_FILE_PROCESSING_TIMEOUT"}
        return False

    @staticmethod
    def _is_uncertain(exc: BaseException) -> bool:
        return isinstance(exc, (httpx.TimeoutException, httpx.TransportError))

    @staticmethod
    def _error_detail(exc: BaseException) -> dict[str, Any]:
        if isinstance(exc, ProviderHTTPError):
            inline = raw_body_inline_fields(
                exc.body,
                content_type=exc.content_type,
                content_encoding=exc.content_encoding,
            )
            return {
                "source": "provider_file_api",
                "upstream_http_status": exc.status_code,
                "upstream_request_id": exc.request_id,
                "upstream_headers": dict(exc.response_headers),
                "content_type": exc.content_type,
                "content_encoding": exc.content_encoding,
                "body_size": len(exc.body),
                "body_sha256": hashlib.sha256(exc.body).hexdigest(),
                **inline,
                "phase": exc.phase,
                "exception_type": type(exc).__name__,
                "message": inline.get("body_text") or str(exc),
            }
        if isinstance(exc, ProviderRequestError):
            return {
                "source": "relay",
                "code": exc.code,
                "exception_type": type(exc).__name__,
                "message": exc.message,
            }
        return {
            "source": "relay",
            "exception_type": type(exc).__name__,
            "message": str(exc),
            "cause_type": type(exc.__cause__).__name__ if exc.__cause__ else None,
            "cause_message": str(exc.__cause__) if exc.__cause__ else None,
        }

    @staticmethod
    def _storage_error_detail(exc: BaseException, *, phase: str) -> dict[str, Any]:
        raw = getattr(exc, "raw_body", None)
        content_type = getattr(exc, "content_type", None)
        detail: dict[str, Any] = {
            "source": "fallback_storage",
            "code": "SUPABASE_FILE_BRIDGE_FAILED",
            "phase": phase,
            "upstream_http_status": getattr(exc, "status_code", None),
            "exception_type": type(exc).__name__,
            "message": str(exc),
        }
        if isinstance(raw, (bytes, bytearray)):
            body = bytes(raw)
            detail.update(
                {
                    "body_size": len(body),
                    "body_sha256": hashlib.sha256(body).hexdigest(),
                    **raw_body_inline_fields(body, content_type=content_type),
                }
            )
        return detail

    @staticmethod
    def _source_error_detail(exc: BaseException) -> dict[str, Any]:
        if isinstance(exc, MaterialFetchError):
            detail: dict[str, Any] = {
                "source": "material_source",
                "code": exc.code,
                "phase": exc.phase,
                "upstream_http_status": exc.status_code,
                "upstream_headers": dict(exc.response_headers),
                "bytes_received": exc.bytes_received,
                "exception_type": type(exc).__name__,
                "message": str(exc),
            }
            if exc.body is not None:
                detail.update(
                    {
                        "body_size": len(exc.body),
                        "body_sha256": hashlib.sha256(exc.body).hexdigest(),
                        **raw_body_inline_fields(
                            exc.body,
                            content_type=exc.response_headers.get("content-type"),
                            content_encoding=exc.response_headers.get("content-encoding"),
                        ),
                    }
                )
            return detail
        return {
            "source": "material_source",
            "code": "MATERIAL_SOURCE_FETCH_FAILED",
            "phase": "source_fetch",
            "exception_type": type(exc).__name__,
            "message": str(exc),
            "cause_type": type(exc.__cause__).__name__ if exc.__cause__ else None,
            "cause_message": str(exc.__cause__) if exc.__cause__ else None,
        }

    @staticmethod
    def _source_failure_class(exc: BaseException) -> str:
        if isinstance(exc, MaterialFetchError):
            if exc.code in {"MATERIAL_SOURCE_POLICY_REJECTED", "MATERIAL_SOURCE_TOO_LARGE"}:
                return "client"
            if exc.code == "MATERIAL_SOURCE_TIMEOUT":
                return "source_timeout"
            if exc.code in {"MATERIAL_SOURCE_TRANSPORT_ERROR", "MATERIAL_SOURCE_DNS_FAILED"}:
                return "source_transport"
            if exc.status_code is not None and 400 <= exc.status_code < 500:
                return "source_rejected"
            return "source"
        return "source"

    @staticmethod
    def _sanitized_source_url(value: str | None) -> str | None:
        """Return only source origin for metadata/logging.

        Temporary Dify/provider URLs can contain bearer-like path segments as
        well as query signatures. The original URL is transport input, not a
        durable material fact, so ordinary logs and material metadata retain
        only scheme + host (+ explicit port).
        """
        if not value:
            return None
        parts = urlsplit(value)
        host = parts.hostname or ""
        if parts.port:
            host = f"{host}:{parts.port}"
        return urlunsplit((parts.scheme, host, "", "", ""))
