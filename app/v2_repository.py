from __future__ import annotations

from typing import Any
from uuid import UUID
from datetime import datetime, timezone
import asyncio
import hashlib
import json
import logging

from app.observability import error as log_error
from app.repository import RelayRepository


def _format_postgrest_in(values: list[str]) -> str:
    """Encode non-empty identifiers into a safe PostgREST ``in.(...)`` filter."""
    encoded: list[str] = []
    for raw in values:
        item = str(raw).strip()
        if not item:
            continue
        if all(ch.isalnum() or ch in "-_:" for ch in item):
            encoded.append(item)
        else:
            escaped = item.replace("\\", "\\\\").replace('"', '\\"')
            encoded.append(f'"{escaped}"')
    return f"in.({','.join(encoded)})"


_CONTINUATION_SCHEMA_PROBES: tuple[tuple[str, str], ...] = (
    (
        "relay_continuation_anchors",
        "id,source_request_id,covered_turn_count,covered_material_bindings,"
        "connection_spec_hash,anchor_class,affinity_epoch,protocol,model,"
        "invalidated_by_request_id,invalidation_reason,is_root_prefix,"
        "covered_materials_digest,updated_at",
    ),
    (
        "relay_anchor_pins",
        "request_id,anchor_id,status,released_at",
    ),
    (
        "relay_requests",
        "id,sealed_continuation_binding,continuation_plan_object_id,"
        "continuation_plan_hash,produced_anchor_id,continuation_binding_version,"
        "continuation_binding_hash,parent_anchor_id",
    ),
)
_CONTINUATION_SCHEMA_MIGRATION = "sql/019_continuation_schema_repair.sql"
_DATA_PLANE_SCHEMA_PROBES: tuple[tuple[str, str], ...] = (
    (
        "relay_materials",
        "id,material_kind,parse_status,parse_mode,parse_execution,parser_version,"
        "manifest_object_id,ir_sequence_object_id,ir_structure_object_id,"
        "composite_object_id,recipe_sha256,parse_error,parsed_at,"
        "parse_started_at,parse_task_id,declared_modalities,referenced_visual_material_ids",
    ),
    (
        "relay_material_lineage",
        "id,child_material_id,parent_material_id,relation,source_ref,part_index",
    ),
    (
        "relay_material_tasks",
        "id,task_type,execution_pool,execution_mode,status,lease_owner,lease_epoch,heartbeat_at,expires_at",
    ),
)
_DATA_PLANE_SCHEMA_MIGRATION = "sql/024_material_data_plane_hardening.sql"


class ContinuationSchemaError(RuntimeError):
    """Raised when Postgres/PostgREST lacks required continuation schema objects."""

    def __init__(
        self,
        *,
        table: str,
        status_code: int,
        supabase_error: dict[str, Any] | None = None,
        raw_message: str | None = None,
    ) -> None:
        self.table = table
        self.status_code = status_code
        self.supabase_error = supabase_error
        self.migration = _CONTINUATION_SCHEMA_MIGRATION
        detail = (
            str(supabase_error.get("message") or "").strip()
            if isinstance(supabase_error, dict)
            else str(raw_message or "").strip()
        )
        summary = f"Continuation database schema mismatch on table {table!r}"
        if detail:
            summary += f": {detail}"
        summary += f". Apply {_CONTINUATION_SCHEMA_MIGRATION}."
        super().__init__(summary)


def _parse_supabase_schema_mismatch(exc: BaseException) -> tuple[bool, dict[str, Any] | None]:
    from app.supabase import SupabaseError

    if not isinstance(exc, SupabaseError) or exc.status_code not in {400, 404}:
        return False, None
    raw_body = (exc.body or "").strip()
    parsed_dict: dict[str, Any] | None = None
    if raw_body:
        try:
            parsed = json.loads(raw_body)
            if isinstance(parsed, dict):
                parsed_dict = parsed
        except ValueError:
            parsed_dict = None
    code = str(parsed_dict.get("code") or "").upper() if parsed_dict else ""
    message = str(parsed_dict.get("message") or raw_body).lower() if parsed_dict else raw_body.lower()
    is_mismatch = (
        code in {"42703", "42P01", "PGRST204", "PGRST205"}
        or "does not exist" in message
        or "could not find" in message
    )
    return is_mismatch, parsed_dict


def log_continuation_schema_error(
    logger: logging.Logger,
    exc: ContinuationSchemaError,
    **context: Any,
) -> None:
    """Emit structured diagnostics when continuation database schema is incomplete."""
    log_error(
        logger,
        "continuation_schema_incompatible",
        table=exc.table,
        migration=exc.migration,
        http_status=exc.status_code,
        supabase_error=exc.supabase_error,
        error_message=str(exc),
        **context,
    )


async def verify_continuation_schema_at_startup(
    repo: Any,
    *,
    role: str,
    logger: logging.Logger,
) -> bool:
    """Probe continuation schema compatibility once at startup, logging only failures."""
    if not hasattr(repo, "verify_continuation_schema"):
        return True
    try:
        return bool(await repo.verify_continuation_schema())
    except ContinuationSchemaError as exc:
        log_continuation_schema_error(logger, exc, role=role)
        return False


async def verify_material_data_plane_schema_at_startup(
    repo: Any,
    *,
    role: str,
    logger: logging.Logger,
) -> bool:
    """Probe Material Data Plane schema compatibility once at startup, logging only failures."""
    if not hasattr(repo, "verify_data_plane_schema"):
        return True
    try:
        return bool(await repo.verify_data_plane_schema())
    except Exception as exc:
        log_error(
            logger,
            "material_data_plane_schema_incompatible",
            migration=_DATA_PLANE_SCHEMA_MIGRATION,
            role=role,
            error_message=str(exc),
        )
        return False


class AdmissionUnavailable(RuntimeError):
    def __init__(self,reason): self.reason=reason;super().__init__(reason)

class RelayV2Repository(RelayRepository):
    _continuation_schema_verified: bool = False

    async def verify_continuation_schema(self, *, force: bool = False) -> bool:
        """Verify 016/017/018 continuation columns exist and cache positive confirmation."""
        if getattr(self, "_continuation_schema_verified", False) and not force:
            return True
        from app.supabase import SupabaseError

        for table, columns in _CONTINUATION_SCHEMA_PROBES:
            try:
                await self.backend.select(table, select=columns, limit=0)
            except SupabaseError as exc:
                is_mismatch, parsed_err = _parse_supabase_schema_mismatch(exc)
                if is_mismatch:
                    self._continuation_schema_verified = False
                    raise ContinuationSchemaError(
                        table=table,
                        status_code=exc.status_code,
                        supabase_error=parsed_err,
                        raw_message=exc.body,
                    ) from exc
                # Transient Supabase errors (5xx/rate limit) must not poison
                # startup or cache an unverified schema state.
                return False
            except Exception:
                # Non-Supabase errors (e.g. partial test mocks or transient network
                # glitches) leave verification pending rather than breaking boot.
                return False
        self._continuation_schema_verified = True
        return True
    async def create_session(self,row):
        from app.supabase import SupabaseError
        quota=(row.get('metadata',{}).get('_relay_route') or {}).get('quota') or {}
        try:
            if quota.get('max_active_sessions') or quota.get('budget_limit_units'):
                result=await self.backend.rpc('create_relay_session_admitted',{'p_row':row})
                return result[0] if isinstance(result,list) else result
            return await super().create_session(row)
        except SupabaseError as exc:
            message=exc.body
            if 'IDEMPOTENCY_CONFLICT' in message:
                from app.execution_plane.services import ExecutionRequestError
                raise ExecutionRequestError(409,{'code':'IDEMPOTENCY_CONFLICT'}) from exc
            if ('create_relay_session_admitted' in message and ('PGRST202' in message or '42883' in message)):
                from app.execution_plane.services import ExecutionRequestError
                raise ExecutionRequestError(503,{'code':'ADMISSION_SCHEMA_NOT_INSTALLED','migration':'012_session_admission.sql'}) from exc
            if 'SESSION_QUOTA_EXHAUSTED' in message or 'SESSION_BUDGET_EXHAUSTED' in message:
                raise AdmissionUnavailable('session_capacity_exhausted') from exc
            if exc.status_code==409:
                existing=await self.find_session_by_idempotency(row['tenant_id'],row['idempotency_key'])
                if existing and existing.get('session_hash')==row['session_hash']: return existing
                if existing:
                    from app.execution_plane.services import ExecutionRequestError
                    raise ExecutionRequestError(409,{'code':'IDEMPOTENCY_CONFLICT'}) from exc
            raise

    async def find_session_by_idempotency(
        self, tenant_id: str, idempotency_key: str
    ) -> dict[str, Any] | None:
        rows = await self.backend.select(
            "relay_sessions",
            filters={
                "tenant_id": f"eq.{tenant_id}",
                "idempotency_key": f"eq.{idempotency_key}",
            },
            limit=1,
        )
        return rows[0] if rows else None

    async def find_request_by_idempotency(
        self, session_id: str | UUID, idempotency_key: str
    ) -> dict[str, Any] | None:
        rows = await self.backend.select(
            "relay_requests",
            filters={
                "session_id": f"eq.{session_id}",
                "idempotency_key": f"eq.{idempotency_key}",
            },
            limit=1,
        )
        return rows[0] if rows else None

    async def recent_affinity_observations(self, request_row: dict[str, Any]) -> list[dict[str, Any]]:
        return await self.backend.select(
            "relay_requests",
            filters={
                "session_id": f"eq.{request_row['session_id']}",
                "tenant_id": f"eq.{request_row['tenant_id']}",
                "conversation_hash": f"eq.{request_row['conversation_hash']}",
                "status": "in.(succeeded,failed,indeterminate)",
                "completed_at": "not.is.null",
            },
            select="id,cache_usage,completed_at",
            order="completed_at.desc,id.desc",
            limit=3,
        )

    async def rotate_cache_affinity(self, request_id: str, epoch: int, token: str,
                                    reason: str, fence: Any) -> bool:
        return bool(await self.backend.rpc("rotate_cache_affinity_v65", {
            "p_request_id": request_id, "p_epoch": epoch, "p_token": token,
            "p_reason": reason, "p_fence_owner": fence.owner, "p_fence_epoch": fence.epoch,
        }))

    async def record_cache_affinity_event(self, request_id: str, audit: dict[str, Any], fence: Any) -> None:
        await self.backend.rpc("record_cache_affinity_event_v65", {
            "p_request_id": request_id, "p_audit": audit,
            "p_fence_owner": fence.owner, "p_fence_epoch": fence.epoch,
        })

    async def recent_session_cache_reuse_evidence(
        self, *, session_id: str, tenant_id: str,
        conversation_hash: str, reuse_evidence_key: str,
    ) -> dict[str, Any]:
        """Read only same-Session completed, matching static-context facts.

        The last 32 requests are bounded; omitted/older records are not evidence.
        This method does not predict future business workflow steps.
        """
        rows = await self.backend.select(
            "relay_requests",
            filters={
                "session_id": f"eq.{session_id}",
                "tenant_id": f"eq.{tenant_id}",
                "conversation_hash": f"eq.{conversation_hash}",
                "status": "eq.succeeded",
            },
            select="id,metadata,cache_usage,created_at,status",
            order="created_at.desc",
            limit=32,
        )
        matched = 0
        stateful_matched = 0
        implicit_uses = 0
        implicit_samples = 0
        implicit_hits = 0
        implicit_misses = 0
        implicit_read_tokens = 0
        implicit_read_tokens_with_denominator = 0
        implicit_prompt_tokens = 0
        implicit_prefix_tokens = 0
        implicit_prompt_fallback_tokens = 0
        measured_prefix_denominators = 0
        prompt_denominators = 0
        timestamps: list[datetime] = []
        for row in rows:
            metadata = row.get("metadata") if isinstance(row.get("metadata"), dict) else {}
            cache = metadata.get("_relay_cache") if isinstance(metadata.get("_relay_cache"), dict) else {}
            if cache.get("reuse_evidence_key") == reuse_evidence_key:
                matched += 1
                created_at = row.get("created_at")
                if created_at:
                    try:
                        parsed = datetime.fromisoformat(str(created_at).replace("Z", "+00:00"))
                        if parsed.tzinfo is None:
                            parsed = parsed.replace(tzinfo=timezone.utc)
                        timestamps.append(parsed.astimezone(timezone.utc))
                    except (TypeError, ValueError, OverflowError):
                        pass
                usage = row.get("cache_usage") if isinstance(row.get("cache_usage"), dict) else {}
                effective = str(
                    usage.get("effective_cache_mechanism")
                    or cache.get("effective_cache_mechanism")
                    or cache.get("planned_mechanism")
                    or ""
                )
                # This remains a preliminary admission hint. StatefulResourceManager
                # must prove the exact wire fingerprint and get() the resource.
                if effective == "stateful_resource":
                    stateful_matched += 1
                transparent_hit = usage.get("transparent_observation") is True
                if effective == "implicit_prefix" or transparent_hit:
                    implicit_uses += 1
                    read = usage.get("cache_read_tokens")
                    prompt = usage.get("prompt_tokens_total")
                    hit_status = str(usage.get("actual_cache_hit_status") or "")
                    if isinstance(read, int) and not isinstance(read, bool):
                        implicit_samples += 1
                        implicit_read_tokens += max(0, read)
                        prefix_count = usage.get("cache_prefix_token_count")
                        if isinstance(prompt, int) and not isinstance(prompt, bool) and prompt > 0:
                            implicit_prompt_tokens += prompt
                        if isinstance(prefix_count, int) and not isinstance(prefix_count, bool) and prefix_count > 0:
                            implicit_prefix_tokens += prefix_count
                            measured_prefix_denominators += 1
                            implicit_read_tokens_with_denominator += max(0, read)
                        elif isinstance(prompt, int) and not isinstance(prompt, bool) and prompt > 0:
                            implicit_prompt_fallback_tokens += prompt
                            prompt_denominators += 1
                            implicit_read_tokens_with_denominator += max(0, read)
                        if read > 0:
                            implicit_hits += 1
                        elif read == 0:
                            implicit_misses += 1
                    elif hit_status in {"hit", "miss"}:
                        implicit_samples += 1
                        if hit_status == "hit":
                            implicit_hits += 1
                        else:
                            implicit_misses += 1

        now = datetime.now(timezone.utc)
        window_seconds = (
            max(0.0, (max(timestamps) - min(timestamps)).total_seconds())
            if len(timestamps) >= 2 else None
        )
        age_seconds = (
            max(0.0, (now - max(timestamps)).total_seconds())
            if timestamps else None
        )
        request_hit_rate = (
            implicit_hits / implicit_samples if implicit_samples > 0 else None
        )
        if measured_prefix_denominators > 0:
            # When countTokens was captured for an implicit projection, divide
            # actual cached tokens by that stable prefix rather than by the
            # whole prompt (which may contain a large dynamic suffix).
            denominator_tokens = implicit_prefix_tokens + implicit_prompt_fallback_tokens
            effective_hit_rate = min(1.0, implicit_read_tokens_with_denominator / max(1, denominator_tokens))
            hit_rate_source = (
                "provider_cached_tokens_over_measured_prefix_tokens"
                if prompt_denominators == 0 else "provider_cached_tokens_over_mixed_prefix_prompt_tokens"
            )
        elif implicit_prompt_fallback_tokens > 0:
            effective_hit_rate = min(1.0, implicit_read_tokens_with_denominator / implicit_prompt_fallback_tokens)
            hit_rate_source = "provider_cached_tokens_over_prompt_tokens"
        else:
            effective_hit_rate = request_hit_rate
            hit_rate_source = "provider_reported_hit_requests" if request_hit_rate is not None else None
        return {
            "observed_compatible_uses": matched,
            "observed_stateful_compatible_uses": stateful_matched,
            "observed_implicit_uses": implicit_uses,
            "observed_implicit_samples": implicit_samples,
            "observed_implicit_hit_requests": implicit_hits,
            "observed_implicit_miss_requests": implicit_misses,
            "observed_implicit_cache_read_tokens": implicit_read_tokens,
            "observed_implicit_prompt_tokens": implicit_prompt_tokens,
            "observed_implicit_prefix_tokens": implicit_prefix_tokens,
            "observed_implicit_hit_rate": effective_hit_rate,
            "observed_implicit_request_hit_rate": request_hit_rate,
            "observed_implicit_hit_rate_source": hit_rate_source,
            "observed_window_seconds": window_seconds,
            "observed_age_seconds": age_seconds,
        }

    async def ready_session_cache_resource_hint(
        self, *, scope_hash: str, connection_id: str,
    ) -> bool:
        """Bounded, same-Supply *hint* only; NOT a cache compatibility proof.

        Exact reuse-key, semantic prefix, expiry, account and provider handle
        verification remain exclusively in StatefulResourceManager.prepare().
        This hint only prevents the admission planner from ignoring an existing
        resource when another certified mechanism is also available.
        """
        rows = await self.backend.select(
            "relay_cache_resources",
            filters={
                "scope_hash": f"eq.{scope_hash}",
                "connection_id": f"eq.{connection_id}",
                "state": "eq.ready",
            },
            select="id,expire_time,provider_handle_ref",
            order="created_at.desc",
            limit=20,
        )
        now = datetime.now(timezone.utc)
        safety = max(0, int(getattr(self.settings, "cache_expiry_safety_seconds", 30)))
        for row in rows:
            if not row.get("provider_handle_ref"):
                continue
            expiry = row.get("expire_time")
            if expiry:
                try:
                    parsed = datetime.fromisoformat(str(expiry).replace("Z", "+00:00"))
                    if parsed.tzinfo is None:
                        parsed = parsed.replace(tzinfo=timezone.utc)
                    if (parsed - now).total_seconds() <= safety:
                        continue
                except (ValueError, TypeError):
                    continue
            return True
        return False

    async def get_request(
        self,
        request_id: str | UUID,
        *,
        tenant_id: str | None = None,
        conversation_hash: str | None = None,
        session_id: str | UUID | None = None,
    ) -> dict[str, Any] | None:
        filters = {"id": f"eq.{request_id}"}
        if tenant_id:
            filters["tenant_id"] = f"eq.{tenant_id}"
        if conversation_hash:
            filters["conversation_hash"] = f"eq.{conversation_hash}"
        if session_id:
            filters["session_id"] = f"eq.{session_id}"
        rows = await self.backend.select("relay_requests", filters=filters, limit=1)
        return rows[0] if rows else None

    async def update_request(
        self,
        request_id: str | UUID,
        values: dict[str, Any],
    ) -> dict[str, Any] | None:
        rows = await self.backend.update(
            "relay_requests", values, filters={"id": f"eq.{request_id}"}
        )
        return rows[0] if rows else None

    async def accept_request(
        self,
        *,
        session_id: str,
        request_id: str,
        tenant_id: str,
        conversation_hash: str,
        idempotency_key: str,
        request_hash: str,
        execution_mode: str,
        request_object_id: str,
        provider: str,
        connection_id: str,
        model: str,
        execution_pool: str,
        metadata: dict[str, Any],
        job_id: str | None,
    ) -> dict[str, Any]:
        result = await self.backend.rpc(
            "accept_relay_request",
            {
                "p_session_id": session_id,
                "p_request_id": request_id,
                "p_tenant_id": tenant_id,
                "p_conversation_hash": conversation_hash,
                "p_idempotency_key": idempotency_key,
                "p_request_hash": request_hash,
                "p_execution_mode": execution_mode,
                "p_request_object_id": request_object_id,
                "p_provider": provider,
                "p_connection_id": connection_id,
                "p_model": model,
                "p_execution_pool": execution_pool,
                "p_metadata": metadata,
                "p_job_id": job_id,
                "p_job_expires_at": self.default_job_expiry().isoformat(),
            },
        )
        if isinstance(result, list):
            if not result:
                raise RuntimeError("accept_relay_request returned no row")
            return result[0]
        if isinstance(result, dict):
            return result
        raise RuntimeError("accept_relay_request returned invalid data")


    async def accept_request_v3(
        self,
        *,
        session_id: str,
        request_id: str,
        tenant_id: str,
        conversation_hash: str,
        idempotency_key: str,
        request_hash: str,
        caller_intent_hash: str,
        request_identity_version: str,
        execution_mode: str,
        request_object_id: str,
        context_plan_object_id: str,
        context_plan_hash: str,
        cache_plan_object_id: str,
        cache_plan_hash: str,
        cache_resolution_status: str,
        provider: str,
        connection_id: str,
        model: str,
        execution_pool: str,
        expected_history_version: int,
        metadata: dict[str, Any],
        job_id: str | None,
        route_pin: dict[str, Any] | None = None,
        continuation_plan_object_id: str | None = None,
        continuation_plan_hash: str | None = None,
    ) -> dict[str, Any]:
        effective_metadata = metadata
        if continuation_plan_object_id is not None or continuation_plan_hash is not None:
            effective_metadata = dict(metadata or {})
            existing_cont = effective_metadata.get("_relay_continuation")
            cont = dict(existing_cont) if isinstance(existing_cont, dict) else {}
            if continuation_plan_object_id is not None and cont.get("plan_object_id") is None:
                cont["plan_object_id"] = continuation_plan_object_id
            if continuation_plan_hash is not None and cont.get("plan_hash") is None:
                cont["plan_hash"] = continuation_plan_hash
            effective_metadata["_relay_continuation"] = cont
        result = await self._placement_rpc(
            "accept_relay_request_v66" if route_pin is not None else "accept_relay_request_v3",
            {
                **({"p_route_pin": route_pin} if route_pin is not None else {}),
                "p_session_id": session_id,
                "p_request_id": request_id,
                "p_tenant_id": tenant_id,
                "p_conversation_hash": conversation_hash,
                "p_idempotency_key": idempotency_key,
                "p_request_hash": request_hash,
                "p_caller_intent_hash": caller_intent_hash,
                "p_request_identity_version": request_identity_version,
                "p_execution_mode": execution_mode,
                "p_request_object_id": request_object_id,
                "p_context_plan_object_id": context_plan_object_id,
                "p_context_plan_hash": context_plan_hash,
                "p_cache_plan_object_id": cache_plan_object_id,
                "p_cache_plan_hash": cache_plan_hash,
                "p_cache_resolution_status": cache_resolution_status,
                "p_provider": provider,
                "p_connection_id": connection_id,
                "p_model": model,
                "p_execution_pool": execution_pool,
                "p_expected_history_version": expected_history_version,
                "p_metadata": effective_metadata,
                "p_job_id": job_id,
                "p_job_expires_at": self.default_job_expiry().isoformat(),
            },
        )
        if isinstance(result, list):
            if not result:
                raise RuntimeError("accept_relay_request_v3 returned no row")
            return result[0]
        if isinstance(result, dict):
            return result
        raise RuntimeError("accept_relay_request_v3 returned invalid data")

    async def acquire_sync_request_fence(
        self, request_id: str, executor_id: str, *, lease_seconds: int | None = None
    ) -> int | None:
        result = await self.backend.rpc(
            "acquire_sync_request_fence",
            {
                "p_request_id": request_id,
                "p_executor_id": executor_id,
                "p_lease_seconds": int(lease_seconds or self.settings.sync_request_deadline_seconds),
            },
        )
        try:
            value = int(result)
        except Exception:
            return None
        return value if value > 0 else None

    async def verify_execution_fence(self, *, request_id, fence_owner, fence_epoch, allowed_states):
        return bool(await self.backend.rpc("validate_request_execution_fence_v71", {
            "p_request_id": request_id, "p_fence_owner": fence_owner,
            "p_fence_epoch": fence_epoch, "p_allowed_states": allowed_states}))

    async def start_request_execution(self, *, request_id, fence_owner, fence_epoch):
        return bool(await self.backend.rpc("start_request_execution_v71", {
            "p_request_id": request_id, "p_fence_owner": fence_owner, "p_fence_epoch": fence_epoch}))

    async def mark_request_dispatch(self, *, request_id, fence_owner, fence_epoch, payload_hash):
        return bool(await self.backend.rpc("mark_request_dispatch_v71", {
            "p_request_id": request_id, "p_fence_owner": fence_owner, "p_fence_epoch": fence_epoch,
            "p_payload_hash": payload_hash}))

    async def verify_cache_operation_fence(self, *, operation_id, lease_owner, lease_epoch):
        return bool(await self.backend.rpc("validate_cache_operation_fence_v71", {
            "p_operation_id": operation_id, "p_lease_owner": lease_owner,
            "p_lease_epoch": lease_epoch, "p_states": ["running"]}))

    async def cache_operations_for_reconciliation(self, *, scope_hash, content_fingerprint):
        return await self.backend.select("relay_cache_operations", filters={
            "scope_hash": f"eq.{scope_hash}", "content_fingerprint": f"eq.{content_fingerprint}",
            "operation_type": "eq.create", "state": "in.(unknown,running)"}, limit=10)

    async def claim_cache_reconciliation(self, *, operation_id, request_id, fence_owner, fence_epoch):
        rows = await self.backend.rpc("claim_cache_reconciliation_v71", {
            "p_operation_id": operation_id, "p_request_id": request_id,
            "p_fence_owner": fence_owner, "p_fence_epoch": fence_epoch})
        return rows[0] if isinstance(rows, list) and rows else None

    async def renew_sync_request_fence(
        self, request_id: str, executor_id: str, executor_epoch: int, *, lease_seconds: int | None = None
    ) -> bool:
        result = await self.backend.rpc(
            "renew_sync_request_fence",
            {
                "p_request_id": request_id,
                "p_executor_id": executor_id,
                "p_executor_epoch": executor_epoch,
                "p_lease_seconds": int(lease_seconds or self.settings.sync_request_deadline_seconds),
            },
        )
        return bool(result)

    async def acquire_sync_commit_fence(
        self, request_id: str, executor_id: str, *, lease_seconds: int | None = None
    ) -> int | None:
        """Acquire a commit-only right; this RPC never authorizes model dispatch."""
        result = await self.backend.rpc("acquire_sync_commit_fence", {
            "p_request_id": request_id,
            "p_executor_id": executor_id,
            "p_lease_seconds": int(lease_seconds or self.settings.sync_request_deadline_seconds),
        })
        try:
            value = int(result)
        except (TypeError, ValueError):
            return None
        return value if value > 0 else None

    async def release_sync_commit_fence(self, request_id, executor_id, executor_epoch):
        return bool(await self.backend.rpc("release_sync_commit_fence_v71", {
            "p_request_id": request_id, "p_executor_id": executor_id, "p_executor_epoch": executor_epoch}))

    async def install_request_material_binding_v3(
        self, *, request_id: str, snapshot: list[dict[str, Any]], fence_owner: str, fence_epoch: int
    ) -> bool:
        return bool(
            await self.backend.rpc(
                "install_request_material_binding_v3",
                {
                    "p_request_id": request_id,
                    "p_snapshot": snapshot,
                    "p_fence_owner": fence_owner,
                    "p_fence_epoch": fence_epoch,
                },
            )
        )

    async def install_cache_binding_v3(
        self,
        *,
        request_id: str,
        binding_version: int,
        plan_hash: str,
        binding_hash: str,
        final_mechanism: str | None,
        resource_id: str | None,
        resource_generation: int | None,
        metadata: dict[str, Any],
        fence_owner: str,
        fence_epoch: int,
    ) -> bool:
        return bool(
            await self.backend.rpc(
                "install_cache_binding_v3",
                {
                    "p_request_id": request_id,
                    "p_binding_version": binding_version,
                    "p_plan_hash": plan_hash,
                    "p_binding_hash": binding_hash,
                    "p_final_mechanism": final_mechanism,
                    "p_resource_id": resource_id,
                    "p_resource_generation": resource_generation,
                    "p_metadata": metadata,
                    "p_fence_owner": fence_owner,
                    "p_fence_epoch": fence_epoch,
                },
            )
        )

    async def seal_cache_and_dispatch_v3(
        self,
        *,
        request_id: str,
        binding_version: int,
        binding_hash: str,
        payload_hash: str,
        fence_owner: str,
        fence_epoch: int,
    ) -> bool:
        return bool(
            await self.backend.rpc(
                "seal_cache_and_dispatch_v3",
                {
                    "p_request_id": request_id,
                    "p_binding_version": binding_version,
                    "p_binding_hash": binding_hash,
                    "p_payload_hash": payload_hash,
                    "p_fence_owner": fence_owner,
                    "p_fence_epoch": fence_epoch,
                },
            )
        )

    async def release_cache_pins_v3(self, request_id: str, *, hold_until: str | None = None) -> int:
        result = await self.backend.rpc(
            "release_cache_pins_v3",
            {"p_request_id": request_id, "p_hold_until": hold_until},
        )
        try:
            return int(result or 0)
        except Exception:
            return 0

    @staticmethod
    def cache_scope_hash(
        *,
        tenant_id: str,
        conversation_hash: str,
        session_id: str,
        offering_id: str,
        account_scope_hash: str,
        protocol_profile_hash: str,
        affinity_epoch: int = 0,
    ) -> str:
        raw = json.dumps(
            {
                "tenant_id": tenant_id,
                "conversation_hash": conversation_hash,
                "session_id": session_id,
                "offering_id": offering_id,
                "account_scope_hash": account_scope_hash,
                "protocol_profile_hash": protocol_profile_hash,
                **({"affinity_epoch": affinity_epoch} if affinity_epoch else {}),
            },
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
        return hashlib.sha256(raw).hexdigest()

    async def find_ready_cache_resource(
        self, *, scope_hash: str, content_fingerprint: str
    ) -> dict[str, Any] | None:
        # Fetch a small generation window and apply the expiry predicate here so
        # both expiring and non-expiring resources can be handled without relying
        # on a PostgREST OR expression. Expired rows remain audit facts but are
        # never reused for a new Request binding.
        rows = await self.backend.select(
            "relay_cache_resources",
            filters={
                "scope_hash": f"eq.{scope_hash}",
                "content_fingerprint": f"eq.{content_fingerprint}",
                "state": "eq.ready",
            },
            order="generation.desc",
            limit=10,
        )
        now = datetime.now(timezone.utc)
        for row in rows:
            expire_time = row.get("expire_time")
            if not expire_time:
                if row.get("provider_handle_ref"):
                    return row
                continue
            try:
                parsed = datetime.fromisoformat(str(expire_time).replace("Z", "+00:00"))
                if parsed.tzinfo is None:
                    parsed = parsed.replace(tzinfo=timezone.utc)
            except Exception:
                # An unparseable expiry is not evidence that the resource is safe
                # to reuse. Keep searching older generations.
                continue
            if parsed > now and row.get("provider_handle_ref"):
                return row
        return None

    async def find_compatible_cache_resources(
        self,
        *,
        scope_hash: str,
        reuse_key: str,
        max_prefix_version: int,
    ) -> list[dict[str, Any]]:
        rows = await self.backend.select(
            "relay_cache_resources",
            filters={
                "scope_hash": f"eq.{scope_hash}",
                "reuse_key": f"eq.{reuse_key}",
                "state": "eq.ready",
                "prefix_version": f"lte.{max(0, int(max_prefix_version))}",
            },
            order="prefix_version.desc,generation.desc",
            limit=20,
        )
        now = datetime.now(timezone.utc)
        safety = max(0, int(getattr(self.settings, "cache_expiry_safety_seconds", 30)))
        usable: list[dict[str, Any]] = []
        for row in rows:
            if not row.get("provider_handle_ref"):
                continue
            expire_time = row.get("expire_time")
            if expire_time:
                try:
                    parsed = datetime.fromisoformat(str(expire_time).replace("Z", "+00:00"))
                    if parsed.tzinfo is None:
                        parsed = parsed.replace(tzinfo=timezone.utc)
                except Exception:
                    continue
                if (parsed - now).total_seconds() <= safety:
                    continue
            usable.append(row)
        return usable

    async def start_cache_operation(
        self,
        *,
        operation_id: str,
        lease_owner: str,
        lease_epoch: int,
    ) -> bool:
        result = await self.backend.rpc(
            "start_cache_operation_v31",
            {
                "p_operation_id": operation_id,
                "p_lease_owner": lease_owner,
                "p_lease_epoch": int(lease_epoch),
            },
        )
        return bool(result)

    async def record_cache_operation_observation(
        self,
        *,
        operation_id: str,
        lease_owner: str,
        lease_epoch: int,
        raw_result: dict[str, Any],
        provider_request_id: str | None = None,
    ) -> bool:
        result = await self.backend.rpc(
            "record_cache_operation_observation_v31",
            {
                "p_operation_id": operation_id,
                "p_lease_owner": lease_owner,
                "p_lease_epoch": int(lease_epoch),
                "p_raw_result": raw_result,
                "p_provider_request_id": provider_request_id,
            },
        )
        return bool(result)

    async def finish_cache_operation(
        self,
        *,
        operation_id: str,
        lease_owner: str,
        lease_epoch: int,
        state: str,
        raw_result: dict[str, Any],
    ) -> bool:
        result = await self.backend.rpc(
            "finish_cache_operation_v31",
            {
                "p_operation_id": operation_id,
                "p_lease_owner": lease_owner,
                "p_lease_epoch": int(lease_epoch),
                "p_state": state,
                "p_raw_result": raw_result,
            },
        )
        return bool(result)

    async def invalidate_cache_resource(
        self,
        *,
        resource_id: str,
        provider_handle_ref: str,
        state: str,
        request_id: str,
        fence_owner: str,
        fence_epoch: int,
    ) -> bool:
        result = await self.backend.rpc(
            "invalidate_cache_resource_v71",
            {
                "p_resource_id": resource_id,
                "p_provider_handle_ref": provider_handle_ref,
                "p_state": state,
                "p_request_id": request_id,
                "p_fence_owner": fence_owner,
                "p_fence_epoch": fence_epoch,
            },
        )
        return bool(result)

    async def create_cache_operation_intent(
        self,
        *,
        request_id: str,
        scope_hash: str,
        content_fingerprint: str,
        operation_type: str,
        lease_owner: str,
        lease_epoch: int,
    ) -> dict[str, Any]:
        # Resource creation is singleflight by scope + content + operation, not
        # by Request. Different Requests targeting the same frozen CacheSpec must
        # contend for one Provider-side create operation instead of each creating
        # a duplicate resource.
        idempotency_key = (
            f"cache:{operation_type}:{scope_hash[:24]}:{content_fingerprint[:24]}"
        )
        result = await self.backend.rpc(
            "claim_cache_operation_v71",
            {
                "p_request_id": request_id,
                "p_scope_hash": scope_hash,
                "p_content_fingerprint": content_fingerprint,
                "p_operation_type": operation_type,
                "p_idempotency_key": idempotency_key,
                "p_lease_owner": lease_owner,
                "p_request_fence_epoch": lease_epoch,
                "p_lease_seconds": max(60, int(getattr(self.settings, "cache_prepare_timeout_seconds", 60)) + 30),
            },
        )
        row = result[0] if isinstance(result, list) and result else result if isinstance(result, dict) else None
        if not isinstance(row, dict):
            raise RuntimeError("Cache operation could not be claimed")
        # The database owns the cache operation epoch. The Request execution
        # epoch is intentionally separate.
        return row

    async def publish_cache_resource(
        self,
        *,
        operation_id: str,
        lease_owner: str,
        lease_epoch: int,
        tenant_id: str,
        conversation_hash: str,
        session_id: str,
        offering_id: str,
        connection_id: str,
        scope_hash: str,
        content_fingerprint: str,
        reuse_key: str,
        prefix_version: int,
        token_count: int | None,
        spec_hash: str,
        provider_handle_ref: str,
        expire_time: str | None,
        profile_hash: str,
        raw_result: dict[str, Any],
    ) -> dict[str, Any] | None:
        op_epoch = int(lease_epoch)
        result = await self.backend.rpc(
            "publish_cache_resource_v31",
            {
                "p_operation_id": operation_id,
                "p_lease_owner": lease_owner,
                "p_lease_epoch": op_epoch,
                "p_tenant_id": tenant_id,
                "p_conversation_hash": conversation_hash,
                "p_session_id": session_id,
                "p_offering_id": offering_id,
                "p_connection_id": connection_id,
                "p_scope_hash": scope_hash,
                "p_profile_hash": profile_hash,
                "p_content_fingerprint": content_fingerprint,
                "p_reuse_key": reuse_key,
                "p_prefix_version": int(prefix_version),
                "p_token_count": token_count,
                "p_spec_hash": spec_hash,
                "p_provider_handle_ref": provider_handle_ref,
                "p_expire_time": expire_time,
                "p_raw_result": raw_result,
            },
        )
        if isinstance(result, list):
            return result[0] if result else None
        return result if isinstance(result, dict) else None

    async def store_result_v3(
        self,
        *,
        request_id: str,
        result_object_id: str,
        output_object_id: str | None,
        history_object_id: str | None,
        compact_result: dict[str, Any],
        provider_response_id: str | None,
        cache_usage: dict[str, Any] | None,
        fence_owner: str,
        fence_epoch: int,
    ) -> bool:
        result = await self.backend.rpc(
            "store_relay_result_v66",
            {
                "p_request_id": request_id,
                "p_result_object_id": result_object_id,
                "p_output_object_id": output_object_id,
                "p_history_object_id": history_object_id,
                "p_compact_result": compact_result,
                "p_provider_response_id": provider_response_id,
                "p_cache_usage": cache_usage,
                "p_fence_owner": fence_owner,
                "p_fence_epoch": fence_epoch,
            },
        )
        return bool(result)

    async def complete_request_v3(
        self,
        *,
        request_id: str,
        session_id: str,
        history_object_id: str | None,
        result_object_id: str,
        output_object_id: str | None,
        compact_result: dict[str, Any],
        provider_response_id: str | None,
        expected_history_version: int,
        fence_owner: str,
        fence_epoch: int,
        material_occurrences: list | None = None,
        continuation_anchor: dict[str, Any] | None = None,
        placement_contract_version: str | None = None,
    ) -> bool:
        result = await self._placement_rpc(
            "complete_relay_request_v66",
            {
                "p_request_id": request_id,
                "p_session_id": session_id,
                "p_expected_history_version": expected_history_version,
                "p_history_object_id": history_object_id,
                "p_result_object_id": result_object_id,
                "p_output_object_id": output_object_id,
                "p_compact_result": compact_result,
                "p_provider_response_id": provider_response_id,
                "p_fence_owner": fence_owner,
                "p_fence_epoch": fence_epoch,
                **({"_material_occurrences": material_occurrences} if material_occurrences is not None else {}),
                **({"_continuation_anchor": continuation_anchor} if continuation_anchor is not None else {}),
                **({"_placement_contract_version": placement_contract_version} if placement_contract_version else {}),
            },
        )
        return bool(result)

    async def fail_request_v3(
        self,
        *,
        request_id: str,
        session_id: str,
        error: dict[str, Any],
        status: str,
        release_session: bool,
        fence_owner: str,
        fence_epoch: int,
        hold_pins_until: str | None = None,
    ) -> bool:
        result = await self.backend.rpc(
            "fail_relay_request_v3",
            {
                "p_request_id": request_id,
                "p_session_id": session_id,
                "p_status": status,
                "p_error": error,
                "p_release_session": release_session,
                "p_fence_owner": fence_owner,
                "p_fence_epoch": fence_epoch,
                "p_hold_pins_until": hold_pins_until,
            },
        )
        return bool(result)

    async def complete_request(
        self,
        *,
        request_id: str,
        session_id: str,
        history_object_id: str | None,
        result_object_id: str,
        output_object_id: str | None,
        compact_result: dict[str, Any],
        provider_response_id: str | None,
        expected_history_version: int,
        lease_owner: str | None = None,
        lease_epoch: int | None = None,
    ) -> bool:
        result = await self.backend.rpc(
            "complete_relay_request",
            {
                "p_request_id": request_id,
                "p_session_id": session_id,
                "p_expected_history_version": expected_history_version,
                "p_history_object_id": history_object_id,
                "p_result_object_id": result_object_id,
                "p_output_object_id": output_object_id,
                "p_compact_result": compact_result,
                "p_provider_response_id": provider_response_id,
                "p_lease_owner": lease_owner,
                "p_lease_epoch": lease_epoch,
            },
        )
        return bool(result)

    async def fail_request(
        self,
        *,
        request_id: str,
        session_id: str,
        error: dict[str, Any],
        status: str = "failed",
        release_session: bool = True,
        lease_owner: str | None = None,
        lease_epoch: int | None = None,
    ) -> bool:
        result = await self.backend.rpc(
            "fail_relay_request",
            {
                "p_request_id": request_id,
                "p_session_id": session_id,
                "p_status": status,
                "p_error": error,
                "p_release_session": release_session,
                "p_lease_owner": lease_owner,
                "p_lease_epoch": lease_epoch,
            },
        )
        return bool(result)

    async def reconcile_request(
        self, request_id: str | UUID, *, tenant_id: str, conversation_hash: str
    ) -> bool:
        result = await self.backend.rpc(
            "reconcile_relay_request",
            {
                "p_request_id": str(request_id),
                "p_tenant_id": tenant_id,
                "p_conversation_hash": conversation_hash,
                "p_sync_timeout_seconds": self.settings.sync_request_deadline_seconds,
            },
        )
        return bool(result)

    async def cancel_request(self, request_id: str, session_id: str) -> bool:
        result = await self.backend.rpc(
            "cancel_relay_request",
            {"p_request_id": request_id, "p_session_id": session_id},
        )
        return bool(result)

    async def claim_job_v2(self, worker_id: str) -> dict[str, Any] | None:
        result = await self.backend.rpc(
            "claim_relay_job_v2",
            {
                "p_worker_id": worker_id,
                "p_execution_pools": sorted(self.settings.worker_pool_set),
                "p_lease_seconds": self.settings.job_lease_seconds,
            },
        )
        if isinstance(result, list):
            return result[0] if result else None
        return result if isinstance(result, dict) else None

    async def renew_lease_v2(
        self, job_id: str, worker_id: str, lease_epoch: int
    ) -> bool:
        result = await self.backend.rpc(
            "renew_relay_job_lease_v2",
            {
                "p_job_id": job_id,
                "p_worker_id": worker_id,
                "p_lease_epoch": lease_epoch,
                "p_lease_seconds": self.settings.job_lease_seconds,
            },
        )
        return bool(result)

    async def upsert_material_projection_object(self, row: dict[str, Any]) -> dict[str, Any]:
        # Deterministic immutable artifacts: concurrent encoders publish identical bytes.
        rows = await self.backend.upsert("relay_objects", row, on_conflict="id")
        return rows[0]

    async def create_object(self, row: dict[str, Any]) -> dict[str, Any]:
        rows = await self.backend.insert("relay_objects", row)
        return rows[0]

    async def _select_in_batches(
        self,
        table: str,
        *,
        key_column: str,
        ids: list[str],
        base_filters: dict[str, str] | None = None,
        order: str | None = None,
    ) -> list[dict[str, Any]]:
        """Fetch rows for ``ids`` via URL-safe ``in.(...)`` chunks with bounded concurrency."""
        unique_ids = [x for x in dict.fromkeys(str(i).strip() for i in ids) if x]
        if not unique_ids:
            return []
        batch_size = max(10, int(getattr(self.settings, "supabase_batch_in_size", 70) or 70))
        concurrency = max(1, int(getattr(self.settings, "supabase_batch_concurrency", 4) or 4))
        chunks = [unique_ids[i : i + batch_size] for i in range(0, len(unique_ids), batch_size)]
        if len(chunks) == 1:
            filters = {**(base_filters or {}), key_column: _format_postgrest_in(chunks[0])}
            return await self.backend.select(table, filters=filters, order=order)

        sem = asyncio.Semaphore(concurrency)

        async def _fetch_chunk(chunk: list[str]) -> list[dict[str, Any]]:
            async with sem:
                filters = {**(base_filters or {}), key_column: _format_postgrest_in(chunk)}
                return await self.backend.select(table, filters=filters, order=order)

        nested = await asyncio.gather(*(_fetch_chunk(chunk) for chunk in chunks))
        return [row for group in nested for row in group]

    async def get_objects_map(
        self,
        object_ids: list[str],
        *,
        tenant_id: str | None = None,
        conversation_hash: str | None = None,
    ) -> dict[str, dict[str, Any]]:
        """Batch-fetch ``relay_objects`` rows keyed by ``id`` with ownership filters."""
        base_filters: dict[str, str] = {}
        if tenant_id:
            base_filters["tenant_id"] = f"eq.{tenant_id}"
        if conversation_hash:
            base_filters["conversation_hash"] = f"eq.{conversation_hash}"
        rows = await self._select_in_batches(
            "relay_objects",
            key_column="id",
            ids=object_ids,
            base_filters=base_filters,
        )
        return {str(row["id"]): row for row in rows if row.get("id")}

    async def get_object(
        self,
        object_id: str,
        *,
        tenant_id: str | None = None,
        conversation_hash: str | None = None,
    ) -> dict[str, Any] | None:
        filters = {"id": f"eq.{object_id}"}
        if tenant_id:
            filters["tenant_id"] = f"eq.{tenant_id}"
        if conversation_hash:
            filters["conversation_hash"] = f"eq.{conversation_hash}"
        rows = await self.backend.select("relay_objects", filters=filters, limit=1)
        return rows[0] if rows else None

    async def find_material_by_idempotency(
        self, tenant_id: str, idempotency_key: str
    ) -> dict[str, Any] | None:
        rows = await self.backend.select(
            "relay_materials",
            filters={
                "tenant_id": f"eq.{tenant_id}",
                "idempotency_key": f"eq.{idempotency_key}",
            },
            limit=1,
        )
        return rows[0] if rows else None

    async def create_material(self, row: dict[str, Any]) -> dict[str, Any]:
        rows = await self.backend.insert("relay_materials", row)
        return rows[0]

    async def update_material(self, material_id: str, values: dict[str, Any]) -> dict[str, Any] | None:
        rows = await self.backend.update(
            "relay_materials", values, filters={"id": f"eq.{material_id}"}
        )
        return rows[0] if rows else None

    async def get_material(
        self,
        material_id: str,
        *,
        tenant_id: str | None = None,
        conversation_hash: str | None = None,
    ) -> dict[str, Any] | None:
        filters = {"id": f"eq.{material_id}"}
        if tenant_id:
            filters["tenant_id"] = f"eq.{tenant_id}"
        if conversation_hash:
            filters["conversation_hash"] = f"eq.{conversation_hash}"
        rows = await self.backend.select("relay_materials", filters=filters, limit=1)
        return rows[0] if rows else None

    async def get_materials_map(
        self,
        material_ids: list[str],
        *,
        tenant_id: str | None = None,
        conversation_hash: str | None = None,
    ) -> dict[str, dict[str, Any]]:
        """Batch-fetch ``relay_materials`` rows keyed by ``id`` with ownership filters."""
        base_filters: dict[str, str] = {}
        if tenant_id:
            base_filters["tenant_id"] = f"eq.{tenant_id}"
        if conversation_hash:
            base_filters["conversation_hash"] = f"eq.{conversation_hash}"
        rows = await self._select_in_batches(
            "relay_materials",
            key_column="id",
            ids=material_ids,
            base_filters=base_filters,
        )
        return {str(row["id"]): row for row in rows if row.get("id")}

    async def get_materials(
        self,
        material_ids: list[str],
        *,
        tenant_id: str,
        conversation_hash: str,
    ) -> list[dict[str, Any]]:
        by_id = await self.get_materials_map(
            material_ids,
            tenant_id=tenant_id,
            conversation_hash=conversation_hash,
        )
        return [by_id[str(mid)] for mid in material_ids if str(mid) in by_id]

    async def get_provider_bindings_map(
        self,
        material_ids: list[str],
        *,
        connection_id: str,
        purpose: str | None = None,
        representation: str | None = None,
        adapter_version: str | None = None,
        account_scope_hash: str | None = None,
    ) -> dict[str, dict[str, Any]]:
        """Batch-fetch latest-generation ``provider_material_bindings`` keyed by ``material_id``."""
        base_filters: dict[str, str] = {"connection_id": f"eq.{connection_id}"}
        if purpose is not None:
            base_filters["purpose"] = f"eq.{purpose}"
        if representation is not None:
            base_filters["representation"] = f"eq.{representation}"
        if adapter_version is not None:
            base_filters["adapter_version"] = f"eq.{adapter_version}"
        if account_scope_hash is not None:
            base_filters["account_scope_hash"] = f"eq.{account_scope_hash}"
        rows = await self._select_in_batches(
            "provider_material_bindings",
            key_column="material_id",
            ids=material_ids,
            base_filters=base_filters,
            order="generation.desc",
        )
        by_id: dict[str, dict[str, Any]] = {}
        for row in rows:
            mid = row.get("material_id")
            if not mid:
                continue
            key = str(mid)
            existing = by_id.get(key)
            if existing is None or int(row.get("generation") or 0) > int(existing.get("generation") or 0):
                by_id[key] = row
        return by_id

    async def get_provider_binding(
        self,
        *,
        material_id: str,
        connection_id: str,
        purpose: str | None = None,
        representation: str | None = None,
        adapter_version: str | None = None,
        account_scope_hash: str | None = None,
    ) -> dict[str, Any] | None:
        filters: dict[str, str] = {
            "material_id": f"eq.{material_id}",
            "connection_id": f"eq.{connection_id}",
        }
        if purpose is not None:
            filters["purpose"] = f"eq.{purpose}"
        if representation is not None:
            filters["representation"] = f"eq.{representation}"
        if adapter_version is not None:
            filters["adapter_version"] = f"eq.{adapter_version}"
        if account_scope_hash is not None:
            filters["account_scope_hash"] = f"eq.{account_scope_hash}"
        rows = await self.backend.select(
            "provider_material_bindings", filters=filters, limit=1, order="generation.desc"
        )
        return rows[0] if rows else None

    async def upsert_provider_binding(self, row: dict[str, Any]) -> dict[str, Any]:
        rows = await self.backend.upsert(
            "provider_material_bindings",
            row,
            on_conflict=(
                "material_id,connection_id,account_scope_hash,purpose,representation,"
                "adapter_version,generation"
            ),
        )
        return rows[0]

    async def get_material_fallbacks_map(
        self, material_ids: list[str]
    ) -> dict[str, dict[str, Any]]:
        """Batch-fetch ``material_fallback_objects`` rows keyed by ``material_id``."""
        rows = await self._select_in_batches(
            "material_fallback_objects",
            key_column="material_id",
            ids=material_ids,
        )
        return {str(row["material_id"]): row for row in rows if row.get("material_id")}

    async def get_material_fallback(self, material_id: str) -> dict[str, Any] | None:
        rows = await self.backend.select(
            "material_fallback_objects",
            filters={"material_id": f"eq.{material_id}"},
            limit=1,
        )
        return rows[0] if rows else None

    async def upsert_material_fallback(self, row: dict[str, Any]) -> dict[str, Any]:
        rows = await self.backend.upsert(
            "material_fallback_objects", row, on_conflict="material_id"
        )
        return rows[0]

    async def delete_material_fallback(self, material_id: str) -> None:
        await self.backend.delete(
            "material_fallback_objects", filters={"material_id": f"eq.{material_id}"}
        )

    async def delete_object(self, object_id: str) -> None:
        await self.backend.delete("relay_objects", filters={"id": f"eq.{object_id}"})

    async def create_binding_attempt(self, row: dict[str, Any]) -> dict[str, Any]:
        rows = await self.backend.insert("material_binding_attempts", row)
        return rows[0]

    async def update_binding_attempt(
        self, attempt_id: str, values: dict[str, Any]
    ) -> dict[str, Any] | None:
        rows = await self.backend.update(
            "material_binding_attempts", values, filters={"attempt_id": f"eq.{attempt_id}"}
        )
        return rows[0] if rows else None


    async def _placement_rpc(self, name, arguments):
        args = dict(arguments)
        placement_version = args.pop("_placement_contract_version", None)
        if name in {"accept_relay_request_v3", "accept_relay_request_v66"}:
            placement_meta = (args.get("p_metadata") or {}).get("_relay_material_placement") or {}
            contract_ver = placement_meta.get("contract_version")
            if contract_ver == "material-placement/3":
                return await self.backend.rpc("accept_relay_request_v110", {"p_args": args})
            if placement_meta:
                return await self.backend.rpc("accept_relay_request_v89", {"p_args": args})
        if "_continuation_anchor" in args:
            anchor = args.pop("_continuation_anchor")
            occurrences = args.pop("_material_occurrences", None)
            if not isinstance(anchor, dict) or anchor.get("schema_version") != "relay-continuation-anchor/2":
                raise ValueError("Unsupported continuation anchor schema version")
            rpc_name = (
                "complete_continuation_context_v110"
                if placement_version == "material-placement/3"
                else "complete_continuation_context_v91"
            )
            return await self.backend.rpc(rpc_name, {
                "p_args": args, "p_material_occurrences": occurrences, "p_anchor": anchor,
            })
        if "_material_occurrences" in args:
            occurrences = args.pop("_material_occurrences")
            rpc_name = (
                "complete_material_request_v110"
                if placement_version == "material-placement/3"
                else "complete_material_request_v89"
            )
            return await self.backend.rpc(rpc_name, {
                "p_args": args, "p_material_occurrences": occurrences})
        return await self.backend.rpc(name, args)

    async def find_active_continuation_anchor(
        self,
        session_id: str | UUID,
        history_version: int,
        tenant_id: str | None = None,
        conversation_hash: str | None = None,
    ) -> dict[str, Any] | None:
        filters: dict[str, str] = {
            "session_id": f"eq.{session_id}",
            "history_version": f"eq.{history_version}",
            "state": "eq.active",
        }
        if tenant_id:
            filters["tenant_id"] = f"eq.{tenant_id}"
        if conversation_hash:
            filters["conversation_hash"] = f"eq.{conversation_hash}"
        rows = await self.backend.select(
            "relay_continuation_anchors",
            filters=filters,
            order="created_at.desc",
            limit=5,
        )
        now = datetime.now(timezone.utc)
        for row in rows:
            expires_at = row.get("expires_at")
            if not expires_at:
                return row
            try:
                parsed = datetime.fromisoformat(str(expires_at).replace("Z", "+00:00"))
                if parsed.tzinfo is None:
                    parsed = parsed.replace(tzinfo=timezone.utc)
                if parsed > now:
                    return row
            except Exception:
                continue
        return None

    async def list_continuation_prefixes(
        self,
        *,
        session_id,
        tenant_id,
        conversation_hash,
        head: str | None = None,
        max_turns: int | None = None,
    ):
        del head  # Binder evaluates head_fingerprint divergence to audit and enforce reopen policy.
        filters: dict[str, str] = {
            "session_id": f"eq.{session_id}",
            "tenant_id": f"eq.{tenant_id}",
            "conversation_hash": f"eq.{conversation_hash}",
            "state": "eq.active",
            "source_request_id": "not.is.null",
            "expires_at": f"gt.{datetime.now(timezone.utc).isoformat()}",
        }
        if max_turns is not None:
            filters["covered_turn_count"] = f"lte.{max_turns}"
        return await self.backend.select(
            "relay_continuation_anchors",
            filters=filters,
            order="covered_turn_count.desc,created_at.desc,id.asc",
        )

    async def has_tainted_mutable_container(
        self,
        *,
        session_id: str | UUID,
        tenant_id: str | None = None,
        conversation_hash: str | None = None,
        exclude_request_id: str | UUID | None = None,
    ) -> bool:
        """Return whether any prior post-dispatch outcome tainted this session's mutable container."""
        base_filters: dict[str, str] = {"session_id": f"eq.{session_id}"}
        if tenant_id is not None:
            base_filters["tenant_id"] = f"eq.{tenant_id}"
        if conversation_hash is not None:
            base_filters["conversation_hash"] = f"eq.{conversation_hash}"
        if exclude_request_id is not None:
            base_filters["id"] = f"neq.{exclude_request_id}"
        indeterminate_rows = await self.backend.select(
            "relay_requests",
            select="id",
            filters={**base_filters, "status": "eq.indeterminate"},
            limit=1,
        )
        if indeterminate_rows:
            return True
        dispatch_rows = await self.backend.select(
            "relay_requests",
            select="id,sealed_continuation_binding",
            filters={
                **base_filters,
                "status": "in.(failed,cancelled)",
                "provider_dispatch_state": "in.(dispatch_started,result_stored)",
            },
            order="created_at.desc",
            limit=50,
        )
        for row in dispatch_rows:
            binding = row.get("sealed_continuation_binding") or {}
            if (
                isinstance(binding, dict)
                and binding.get("anchor_class") == "mutable_session_container"
                and binding.get("store_upstream_state") is True
            ):
                return True
        return False

    async def seal_continuation_context_v91(self, *, continuation_binding, anchor_safety_seconds,
                                            material_occurrences=None, historical_bindings=None, safety_seconds=None, **kwargs):
        return bool(await self.backend.rpc("seal_continuation_context_v91", {
            "p_args": {"p_" + key: value for key, value in kwargs.items()},
            "p_material_occurrences": material_occurrences,
            "p_historical_bindings": historical_bindings, "p_safety_seconds": safety_seconds,
            "p_continuation_binding": continuation_binding, "p_anchor_safety_seconds": anchor_safety_seconds,
        }))

    async def get_continuation_anchor(self, anchor_id: str | UUID) -> dict[str, Any] | None:
        rows = await self.backend.select(
            "relay_continuation_anchors",
            filters={"id": f"eq.{anchor_id}"},
            limit=1,
        )
        return rows[0] if rows else None

    async def invalidate_continuation_anchor(
        self,
        *,
        anchor_id: str | UUID,
        session_id: str | UUID,
        request_id: str | UUID | None = None,
        reason: str | None = None,
    ) -> bool:
        result = await self.backend.rpc(
            "invalidate_continuation_anchor_v91",
            {
                "p_anchor_id": str(anchor_id),
                "p_session_id": str(session_id),
                "p_request_id": str(request_id) if request_id is not None else None,
                "p_reason": reason or "upstream_anchor_rejected",
            },
        )
        return bool(result)

    async def seal_continuation_and_dispatch_v90(
        self,
        request_id: str | UUID | None = None,
        anchor_id: str | UUID | None = None,
        fence_owner: str | None = None,
        fence_epoch: int | None = None,
        hold_seconds: int = 300,
        *,
        p_request_id: str | UUID | None = None,
        p_anchor_id: str | UUID | None = None,
        p_fence_owner: str | None = None,
        p_fence_epoch: int | None = None,
        p_hold_seconds: int | None = None,
        **kwargs: Any,
    ) -> bool:
        req_id = p_request_id or request_id or kwargs.get("request_id")
        anc_id = p_anchor_id or anchor_id or kwargs.get("anchor_id")
        f_owner = p_fence_owner or fence_owner or kwargs.get("fence_owner")
        f_epoch = (
            p_fence_epoch
            if p_fence_epoch is not None
            else (fence_epoch if fence_epoch is not None else kwargs.get("fence_epoch"))
        )
        h_seconds = (
            p_hold_seconds
            if p_hold_seconds is not None
            else (hold_seconds if hold_seconds is not None else kwargs.get("hold_seconds", 300))
        )
        result = await self.backend.rpc(
            "seal_continuation_and_dispatch_v90",
            {
                "p_request_id": str(req_id) if req_id is not None else None,
                "p_anchor_id": str(anc_id) if anc_id is not None else None,
                "p_fence_owner": f_owner,
                "p_fence_epoch": f_epoch,
                "p_hold_seconds": h_seconds,
            },
        )
        return bool(result)

    async def release_continuation_pins_v90(
        self,
        request_id: str | UUID | None = None,
        *,
        p_request_id: str | UUID | None = None,
        **kwargs: Any,
    ) -> Any:
        req_id = p_request_id or request_id or kwargs.get("request_id")
        return await self.backend.rpc(
            "release_continuation_pins_v90",
            {"p_request_id": str(req_id) if req_id is not None else None},
        )

    async def complete_continuation_request_v90(
        self,
        p_args: dict[str, Any] | None = None,
        p_material_occurrences: list[Any] | None = None,
        p_continuation_anchor: dict[str, Any] | None = None,
        *,
        request_id: str | UUID | None = None,
        session_id: str | UUID | None = None,
        expected_history_version: int | None = None,
        history_object_id: str | None = None,
        result_object_id: str | None = None,
        output_object_id: str | None = None,
        compact_result: dict[str, Any] | None = None,
        provider_response_id: str | None = None,
        fence_owner: str | None = None,
        fence_epoch: int | None = None,
        material_occurrences: list[Any] | None = None,
        continuation_anchor: dict[str, Any] | None = None,
        **kwargs: Any,
    ) -> bool:
        args = dict(p_args) if p_args is not None else {}
        if request_id is not None:
            args["p_request_id"] = str(request_id)
        if session_id is not None:
            args["p_session_id"] = str(session_id)
        if expected_history_version is not None:
            args["p_expected_history_version"] = expected_history_version
        if history_object_id is not None:
            args["p_history_object_id"] = history_object_id
        if result_object_id is not None:
            args["p_result_object_id"] = result_object_id
        if output_object_id is not None:
            args["p_output_object_id"] = output_object_id
        if compact_result is not None:
            args["p_compact_result"] = compact_result
        if provider_response_id is not None:
            args["p_provider_response_id"] = provider_response_id
        if fence_owner is not None:
            args["p_fence_owner"] = fence_owner
        if fence_epoch is not None:
            args["p_fence_epoch"] = fence_epoch
        for k, v in kwargs.items():
            if k.startswith("p_"):
                args[k] = v

        occurrences = (
            p_material_occurrences
            if p_material_occurrences is not None
            else material_occurrences
        )
        anchor = (
            p_continuation_anchor
            if p_continuation_anchor is not None
            else continuation_anchor
        )

        result = await self.backend.rpc(
            "complete_continuation_request_v90",
            {
                "p_args": args,
                "p_material_occurrences": occurrences,
                "p_continuation_anchor": anchor,
            },
        )
        return bool(result)

    async def seal_materials_and_dispatch_v89(self, *, material_occurrences, historical_bindings, safety_seconds, **kwargs):
        return bool(await self.backend.rpc("seal_materials_and_dispatch_v89", {
            "p_args": {"p_" + key: value for key, value in kwargs.items()},
            "p_material_occurrences": material_occurrences,
            "p_historical_bindings": historical_bindings, "p_safety_seconds": safety_seconds}))

    async def seal_materials_and_dispatch_v110(self, *, material_occurrences, historical_bindings, safety_seconds, **kwargs):
        return bool(await self.backend.rpc("seal_materials_and_dispatch_v110", {
            "p_args": {"p_" + key: value for key, value in kwargs.items()},
            "p_material_occurrences": material_occurrences,
            "p_historical_bindings": historical_bindings, "p_safety_seconds": safety_seconds}))

    async def seal_continuation_context_v110(
        self, *, continuation_binding, anchor_safety_seconds,
        material_occurrences=None, historical_bindings=None, safety_seconds=None, **kwargs
    ):
        return bool(await self.backend.rpc("seal_continuation_context_v110", {
            "p_args": {"p_" + key: value for key, value in kwargs.items()},
            "p_material_occurrences": material_occurrences,
            "p_historical_bindings": historical_bindings, "p_safety_seconds": safety_seconds,
            "p_continuation_binding": continuation_binding, "p_anchor_safety_seconds": anchor_safety_seconds,
        }))

    async def verify_data_plane_schema(self, *, force: bool = False) -> bool:
        if getattr(self, "_data_plane_schema_verified", False) and not force:
            return True
        from app.supabase import SupabaseError

        for table, columns in _DATA_PLANE_SCHEMA_PROBES:
            try:
                await self.backend.select(table, select=columns, limit=0)
            except SupabaseError as exc:
                is_mismatch, _parsed = _parse_supabase_schema_mismatch(exc)
                if is_mismatch:
                    self._data_plane_schema_verified = False
                    raise RuntimeError(
                        f"Material Data Plane schema mismatch on {table!r}. Apply {_DATA_PLANE_SCHEMA_MIGRATION}."
                    ) from exc
                return False
            except Exception:
                return False
        self._data_plane_schema_verified = True
        return True

    async def upsert_object(self, row: dict[str, Any]) -> dict[str, Any]:
        rows = await self.backend.upsert("relay_objects", row, on_conflict="id")
        return rows[0]

    async def upsert_material(self, row: dict[str, Any]) -> dict[str, Any]:
        rows = await self.backend.upsert("relay_materials", row, on_conflict="id")
        return rows[0]

    async def upsert_material_lineage(self, rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
        if not rows:
            return []
        return await self.backend.upsert(
            "relay_material_lineage",
            rows,
            on_conflict="child_material_id,parent_material_id,relation,part_index",
        )

    async def get_material_lineage(
        self,
        *,
        tenant_id: str | None = None,
        conversation_hash: str | None = None,
        parent_material_id: str | None = None,
        child_material_id: str | None = None,
        relation: str | None = None,
    ) -> list[dict[str, Any]]:
        filters: dict[str, str] = {}
        if tenant_id:
            filters["tenant_id"] = f"eq.{tenant_id}"
        if conversation_hash:
            filters["conversation_hash"] = f"eq.{conversation_hash}"
        if parent_material_id:
            filters["parent_material_id"] = f"eq.{parent_material_id}"
        if child_material_id:
            filters["child_material_id"] = f"eq.{child_material_id}"
        if relation:
            filters["relation"] = f"eq.{relation}"
        return await self.backend.select(
            "relay_material_lineage",
            filters=filters,
            order="part_index.asc,created_at.asc",
        )

    async def create_or_get_material_task(self, row: dict[str, Any]) -> dict[str, Any]:
        from app.materials.data_plane.parsing.integrity import ParseValidationError
        from app.supabase import SupabaseError

        try:
            rows = await self.backend.insert("relay_material_tasks", row)
            return rows[0]
        except SupabaseError as exc:
            if exc.status_code == 409:
                existing = await self.backend.select(
                    "relay_material_tasks",
                    filters={
                        "tenant_id": f"eq.{row['tenant_id']}",
                        "task_type": f"eq.{row['task_type']}",
                        "idempotency_key": f"eq.{row['idempotency_key']}",
                    },
                    limit=1,
                )
                if existing:
                    task = existing[0]
                    if (
                        task.get("conversation_hash") != row.get("conversation_hash")
                        or task.get("payload_sha256") != row.get("payload_sha256")
                    ):
                        raise ParseValidationError(
                            "IDEMPOTENCY_CONFLICT",
                            "Idempotency-Key conflicts with an existing material task payload or owner scope",
                            status_code=409,
                        ) from exc
                    return task
            raise

    async def get_material_task(
        self,
        task_id: str | UUID,
        *,
        tenant_id: str | None = None,
        conversation_hash: str | None = None,
    ) -> dict[str, Any] | None:
        filters: dict[str, str] = {"id": f"eq.{task_id}"}
        if tenant_id:
            filters["tenant_id"] = f"eq.{tenant_id}"
        if conversation_hash:
            filters["conversation_hash"] = f"eq.{conversation_hash}"
        rows = await self.backend.select("relay_material_tasks", filters=filters, limit=1)
        return rows[0] if rows else None

    async def claim_material_task_v1(
        self,
        *,
        worker_id: str,
        execution_pools: list[str],
        lease_seconds: int,
        task_id: str | UUID | None = None,
    ) -> dict[str, Any] | None:
        result = await self.backend.rpc(
            "claim_material_task_v1",
            {
                "p_worker_id": worker_id,
                "p_execution_pools": list(execution_pools),
                "p_lease_seconds": int(lease_seconds),
                "p_task_id": str(task_id) if task_id is not None else None,
            },
        )
        if isinstance(result, list):
            return result[0] if result else None
        return result if isinstance(result, dict) else None

    async def renew_material_task_lease_v1(
        self,
        *,
        task_id: str | UUID,
        worker_id: str,
        lease_epoch: int,
        lease_seconds: int,
    ) -> bool:
        result = await self.backend.rpc(
            "renew_material_task_lease_v1",
            {
                "p_task_id": str(task_id),
                "p_worker_id": worker_id,
                "p_lease_epoch": int(lease_epoch),
                "p_lease_seconds": int(lease_seconds),
            },
        )
        return bool(result)

    async def complete_material_task_v1(
        self,
        *,
        task_id: str | UUID,
        worker_id: str,
        lease_epoch: int,
        result_summary: dict[str, Any],
        source_material_patch: dict[str, Any] | None = None,
    ) -> bool:
        result = await self.backend.rpc(
            "complete_material_task_v1",
            {
                "p_task_id": str(task_id),
                "p_worker_id": worker_id,
                "p_lease_epoch": int(lease_epoch),
                "p_result_summary": result_summary,
                "p_source_material_patch": source_material_patch,
            },
        )
        return bool(result)

    async def fail_material_task_v1(
        self,
        *,
        task_id: str | UUID,
        worker_id: str,
        lease_epoch: int,
        error: dict[str, Any],
        retryable: bool = False,
        retry_delay_seconds: int = 5,
    ) -> bool:
        result = await self.backend.rpc(
            "fail_material_task_v1",
            {
                "p_task_id": str(task_id),
                "p_worker_id": worker_id,
                "p_lease_epoch": int(lease_epoch),
                "p_error": error,
                "p_retryable": bool(retryable),
                "p_retry_delay_seconds": int(retry_delay_seconds),
            },
        )
        return bool(result)

    async def reconcile_material_task_v1(
        self,
        *,
        task_id: str | UUID,
        worker_id: str,
        lease_epoch: int,
        error: dict[str, Any],
    ) -> dict[str, Any]:
        raw = await self.backend.rpc(
            "reconcile_material_task_v1",
            {
                "p_task_id": str(task_id),
                "p_worker_id": worker_id,
                "p_lease_epoch": int(lease_epoch),
                "p_error": error,
            },
        )
        return raw if isinstance(raw, dict) else {}

    async def reconcile_stale_sync_material_tasks_v1(
        self,
        *,
        tenant_id: str,
        conversation_hash: str,
        task_id: str | UUID | None = None,
        material_id: str | None = None,
        sync_timeout_seconds: int = 30,
        error: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "p_tenant_id": tenant_id,
            "p_conversation_hash": conversation_hash,
            "p_task_id": str(task_id) if task_id is not None else None,
            "p_material_id": material_id,
            "p_sync_timeout_seconds": int(sync_timeout_seconds),
        }
        if error is not None:
            payload["p_error"] = error
        raw = await self.backend.rpc("reconcile_stale_sync_material_tasks_v1", payload)
        return raw if isinstance(raw, dict) else {}

    async def has_unfinished_material_tasks(self, pools: set[str] | list[str]) -> bool:
        pool_list = [str(x).strip() for x in pools if str(x).strip()]
        if not pool_list:
            return False
        rows = await self.backend.select(
            "relay_material_tasks",
            filters={
                "execution_mode": "eq.async",
                "execution_pool": _format_postgrest_in(pool_list),
                "status": "in.(queued,running)",
            },
            select="id",
            limit=1,
        )
        return bool(rows)

    async def reclaim_failed_sync_material_task_v1(
        self,
        *,
        task_id: str | UUID,
        worker_id: str,
        lease_seconds: int,
        expected_payload_sha256: str,
    ) -> dict[str, Any] | None:
        result = await self.backend.rpc(
            "reclaim_failed_sync_material_task_v1",
            {
                "p_task_id": str(task_id),
                "p_worker_id": worker_id,
                "p_lease_seconds": int(lease_seconds),
                "p_expected_payload_sha256": str(expected_payload_sha256),
            },
        )
        if isinstance(result, list):
            return result[0] if result else None
        return result if isinstance(result, dict) else None

    async def mark_expired_materials_retiring_v1(self, *, batch_limit: int = 100) -> list[dict[str, Any]]:
        raw = await self.backend.rpc(
            "mark_expired_materials_retiring_v1",
            {"p_batch_limit": min(1000, max(1, int(batch_limit)))},
        )
        return raw if isinstance(raw, list) else []

    async def list_retiring_materials(self, *, limit: int = 100) -> list[dict[str, Any]]:
        return await self.backend.select(
            "relay_materials",
            filters={"status": "eq.retiring"},
            order="retired_at.asc,created_at.asc",
            limit=min(1000, max(1, int(limit))),
        )

    async def dry_run_material_gc_v1(self, *, batch_limit: int = 100) -> list[dict[str, Any]]:
        raw = await self.backend.rpc(
            "dry_run_material_gc_v1",
            {"p_batch_limit": min(1000, max(1, int(batch_limit)))},
        )
        return raw if isinstance(raw, list) else []

    async def extend_material_leases_v1(
        self,
        *,
        tenant_id: str,
        conversation_hash: str,
        material_ids: list[str],
        until_iso: str,
    ) -> int:
        dedup = list(dict.fromkeys(str(mid) for mid in material_ids if mid))
        if not dedup:
            return 0
        raw = await self.backend.rpc(
            "extend_material_leases_v1",
            {
                "p_tenant_id": str(tenant_id),
                "p_conversation_hash": str(conversation_hash),
                "p_material_ids": dedup,
                "p_until": str(until_iso),
            },
        )
        return int(raw or 0)

    async def claim_retiring_materials_v1(
        self,
        *,
        batch_limit: int = 100,
        worker_id: str = "gc-worker",
        lease_seconds: int = 120,
        max_attempts: int = 8,
    ) -> list[dict[str, Any]]:
        raw = await self.backend.rpc(
            "claim_retiring_materials_v1",
            {
                "p_batch_limit": min(1000, max(1, int(batch_limit))),
                "p_worker_id": str(worker_id),
                "p_lease_seconds": max(15, min(1800, int(lease_seconds))),
                "p_max_attempts": max(1, min(50, int(max_attempts))),
            },
        )
        return raw if isinstance(raw, list) else []

    async def record_material_gc_failure_v1(
        self,
        *,
        material_id: str,
        worker_id: str,
        error: str,
        max_attempts: int = 8,
        backoff_seconds: int = 60,
    ) -> bool:
        result = await self.backend.rpc(
            "record_material_gc_failure_v1",
            {
                "p_material_id": str(material_id),
                "p_worker_id": str(worker_id),
                "p_error": str(error)[:512],
                "p_max_attempts": max(1, min(50, int(max_attempts))),
                "p_backoff_seconds": max(10, min(3600, int(backoff_seconds))),
            },
        )
        return bool(result)

    async def list_provider_bindings_for_material(self, material_id: str) -> list[dict[str, Any]]:
        return await self.backend.select(
            "provider_material_bindings",
            filters={"material_id": f"eq.{material_id}"},
            order="generation.desc",
            limit=100,
        )

    async def delete_provider_binding_if_unpinned(self, binding_id: str) -> bool:
        pins = await self.backend.select(
            "relay_material_pins",
            filters={
                "provider_binding_id": f"eq.{binding_id}",
                "status": "in.(active,held)",
            },
            select="request_id",
            limit=1,
        )
        if pins:
            return False
        await self.backend.delete("provider_material_bindings", filters={"id": f"eq.{binding_id}"})
        return True

    async def is_object_referenced_by_active_material(
        self,
        object_id: str,
        *,
        exclude_material_id: str,
    ) -> bool:
        for col in (
            "object_id",
            "manifest_object_id",
            "ir_sequence_object_id",
            "ir_structure_object_id",
            "composite_object_id",
        ):
            rows = await self.backend.select(
                "relay_materials",
                filters={
                    col: f"eq.{object_id}",
                    "id": f"neq.{exclude_material_id}",
                    "status": "neq.deleted",
                },
                select="id",
                limit=1,
            )
            if rows:
                return True
        return False

    async def finalize_deleted_material_v1(self, material_id: str) -> bool:
        result = await self.backend.rpc(
            "finalize_deleted_material_v1",
            {"p_material_id": str(material_id)},
        )
        return bool(result)

    async def reap_expired_material_tasks_v1(self, *, batch_limit: int = 500) -> int:
        raw = await self.backend.rpc(
            "reap_expired_material_tasks_v1",
            {"p_batch_limit": min(5000, max(1, int(batch_limit)))},
        )
        return int(raw or 0)

    async def reap_continuation_anchors(
        self,
        *,
        delete_grace_seconds: int = 86400,
        batch_limit: int = 500,
    ) -> dict[str, int]:
        raw = await self.backend.rpc(
            "reap_continuation_anchors_v1",
            {
                "p_delete_grace_seconds": max(0, int(delete_grace_seconds)),
                "p_batch_limit": min(5000, max(1, int(batch_limit))),
            },
        )
        data = raw if isinstance(raw, dict) else {}
        return {
            "expired_count": int(data.get("expired_count") or 0),
            "deleted_count": int(data.get("deleted_count") or 0),
        }
