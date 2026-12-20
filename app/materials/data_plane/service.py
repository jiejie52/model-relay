from __future__ import annotations

import asyncio
import json
import logging
import time
from typing import Any
from uuid import uuid4

import httpx

from app.config import Settings
from app.core.idempotency import stable_hash
from app.materials.data_plane.inspector.scanner import MaterialScanner
from app.materials.data_plane.inspector.slicer import MaterialSlicer
from app.materials.data_plane.materializer.recipe import compute_recipe_sha256, normalize_recipe
from app.materials.data_plane.parsing.integrity import ParseValidationError
from app.materials.data_plane.task_runner import MaterialCpuPool, MaterialTaskRunner
from app.observability import info as log_info, warning as log_warning
from app.persistence.object_storage import ObjectIntegrityError, ObjectLocation, StorageRegistry
from app.v2_repository import RelayV2Repository

logger = logging.getLogger("model-relay-data-plane")

_SYNC_AUTO_TEXT_EXTS = (".txt", ".md", ".markdown", ".csv", ".tsv", ".json", ".xml", ".yaml", ".yml")
_NON_RETRYABLE_SYNC_ERROR_CODES = frozenset({
    "DOCX_ZIP_BOMB",
    "DOCX_ENCRYPTED_ARCHIVE",
    "DOCX_PATH_TRAVERSAL",
    "DOCX_DUPLICATE_ZIP_ENTRY",
    "DOCX_MALFORMED_ARCHIVE",
    "PDF_ENCRYPTED_UNSUPPORTED",
    "PDF_MALFORMED_DOCUMENT",
    "PDF_PAGE_LIMIT_EXCEEDED",
    "TEXT_ENCODING_INVALID",
    "PARSE_EMPTY_SOURCE",
    "PARSE_UNSUPPORTED_CONTENT_TYPE",
    "MATERIAL_SYNC_PARSE_SIZE_EXCEEDED",
    "RECIPE_INVALID",
    "RECIPE_SCHEMA_UNSUPPORTED",
    "RECIPE_EMPTY_SOURCES",
    "RECIPE_TOO_MANY_SOURCES",
    "RECIPE_PRODUCED_EMPTY_OUTPUT",
    "MATERIAL_UNIT_OVERSIZED",
})


class MaterialDataPlaneService:
    """API-side coordinator for Material Data Plane parsing, materialization, scan, slice, and GC."""

    def __init__(
        self,
        repo: RelayV2Repository,
        storage: StorageRegistry,
        settings: Settings,
        *,
        http_client: httpx.AsyncClient | None = None,
        owns_http_client: bool = False,
        provider_files: Any = None,
    ) -> None:
        self.repo = repo
        self.storage = storage
        self.settings = settings
        self.provider_files = provider_files
        self.cpu_pool = MaterialCpuPool(settings)
        self.runner = MaterialTaskRunner(repo, storage, settings, cpu_pool=self.cpu_pool)
        self.scanner = MaterialScanner(repo, storage, settings)
        self.slicer = MaterialSlicer(repo, storage, settings)
        self.http_client = http_client
        self._owns_http_client = owns_http_client
        self._last_wake_mono = 0.0
        self._reap_handle: asyncio.TimerHandle | None = None
        self._bg_tasks: set[asyncio.Task[Any]] = set()

    def _track_task(self, coro: Any) -> asyncio.Task[Any]:
        task = asyncio.create_task(coro)
        self._bg_tasks.add(task)
        task.add_done_callback(self._bg_tasks.discard)
        return task

    async def shutdown(self) -> None:
        if self._reap_handle is not None:
            self._reap_handle.cancel()
            self._reap_handle = None
        bg = list(self._bg_tasks)
        for task in bg:
            task.cancel()
        if bg:
            await asyncio.gather(*bg, return_exceptions=True)
        await self.cpu_pool.shutdown(wait=False)
        if self._owns_http_client and self.http_client is not None:
            await self.http_client.aclose()

    def _schedule_idle_reap(self) -> None:
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        if self._reap_handle is not None:
            self._reap_handle.cancel()
        delay = float(self.settings.material_cpu_pool_idle_shutdown_seconds) + 1.0
        self._reap_handle = loop.call_later(
            delay,
            lambda: self._track_task(self.cpu_pool.maybe_reap_idle()),
        )

    def schedule_wake_material_worker(self, *, reason: str = "material-task-enqueued") -> None:
        """Fire-and-forget tracked wake signal for material worker."""
        if not self.settings.worker_follow_api_enabled and not str(self.settings.material_worker_wake_url or "").strip():
            return
        if not self.settings.effective_material_worker_wake_url or self.http_client is None:
            return
        self._track_task(self.wake_material_worker(reason=reason))

    async def wake_material_worker(self, *, reason: str = "material-task-enqueued") -> None:
        if not self.settings.worker_follow_api_enabled and not str(self.settings.material_worker_wake_url or "").strip():
            return
        url = self.settings.effective_material_worker_wake_url
        if not url or self.http_client is None:
            return
        now_m = time.monotonic()
        if (now_m - self._last_wake_mono) < float(self.settings.worker_wake_min_interval_seconds):
            return
        self._last_wake_mono = now_m
        headers = {
            "Authorization": f"Bearer {self.settings.relay_api_token.get_secret_value()}",
            "X-Relay-Wake-Reason": reason[:120],
        }
        retry_delays = (0.5, 1.5)
        max_attempts = len(retry_delays) + 1
        for attempt in range(1, max_attempts + 1):
            try:
                response = await self.http_client.post(
                    url,
                    headers=headers,
                    timeout=float(self.settings.worker_wake_timeout_seconds),
                )
                if 200 <= response.status_code < 300:
                    return
                if attempt < max_attempts and response.status_code in {502, 503, 504}:
                    await asyncio.sleep(retry_delays[attempt - 1])
                    continue
                log_warning(
                    logger,
                    "material_worker_wake_rejected",
                    http_status=response.status_code,
                    attempt=attempt,
                    failure_class="dependency",
                )
                return
            except Exception:
                if attempt < max_attempts:
                    await asyncio.sleep(retry_delays[attempt - 1])
                    continue
                log_warning(logger, "material_worker_wake_failed", exc_info=True, attempt=attempt)

    def resolve_parse_execution(
        self,
        *,
        parse_execution: str,
        filename: str,
        content_type: str | None,
        size_bytes: int | None,
    ) -> str:
        mode = str(parse_execution or "auto").strip().lower()
        if mode not in {"auto", "sync", "async"}:
            raise ParseValidationError("INVALID_PARSE_EXECUTION", "parse_execution must be auto, sync or async", status_code=422)
        if mode == "sync":
            if size_bytes is not None and int(size_bytes) > int(self.settings.material_parse_sync_max_bytes):
                raise ParseValidationError(
                    "MATERIAL_SYNC_PARSE_SIZE_EXCEEDED",
                    f"Sync parse size limit exceeded ({size_bytes} > {self.settings.material_parse_sync_max_bytes}); use parse_execution='async'",
                    status_code=413,
                )
            return "sync"
        if mode == "async":
            return "async"
        lower_name = str(filename or "").strip().lower()
        mime = str(content_type or "").split(";", 1)[0].strip().lower()
        is_light_text = (
            lower_name.endswith(_SYNC_AUTO_TEXT_EXTS)
            or mime.startswith("text/")
            or mime in {"application/json", "application/xml"}
        ) and not lower_name.endswith((".docx", ".pdf"))
        if (
            is_light_text
            and size_bytes is not None
            and int(size_bytes) <= int(self.settings.material_parse_sync_max_bytes)
        ):
            return "sync"
        return "async"

    async def resolve_materialize_execution(
        self,
        *,
        execution_mode: str,
        normalized_recipe: dict[str, Any],
        sources_map: dict[str, dict[str, Any]],
        tenant_id: str,
        conversation_hash: str,
    ) -> str:
        """Statically lock materialize execution mode before running; never silently switch sync->async."""
        mode = str(execution_mode or "auto").strip().lower()
        if mode not in {"auto", "sync", "async"}:
            raise ParseValidationError("INVALID_EXECUTION_MODE", "execution_mode must be auto, sync or async", status_code=422)
        if mode in {"sync", "async"}:
            return mode

        sources = normalized_recipe.get("sources") or []
        if len(sources) > 2:
            return "async"
        ir_oids = [
            str(sources_map[s["material_id"]].get("ir_sequence_object_id") or "")
            for s in sources
            if sources_map.get(s["material_id"], {}).get("ir_sequence_object_id")
        ]
        total_ir_bytes = 0
        if ir_oids and hasattr(self.repo, "get_objects_map"):
            objs = await self.repo.get_objects_map(ir_oids, tenant_id=tenant_id, conversation_hash=conversation_hash)
            if len(objs) < len(set(ir_oids)):
                return "async"
            total_ir_bytes = sum(max(0, int(obj.get("size_bytes") or 0)) for obj in objs.values())
        else:
            for oid in set(ir_oids):
                obj = await self.repo.get_object(oid, tenant_id=tenant_id, conversation_hash=conversation_hash)
                if not obj:
                    return "async"
                total_ir_bytes += max(0, int(obj.get("size_bytes") or 0))
        limit = int(getattr(self.settings, "material_materialize_sync_max_bytes", 512 * 1024) or 512 * 1024)
        return "sync" if total_ir_bytes <= limit else "async"

    async def reconcile_material_if_needed(
        self,
        *,
        material_id: str | None = None,
        task_id: str | None = None,
        tenant_id: str,
        conversation_hash: str,
    ) -> None:
        if not hasattr(self.repo, "reconcile_stale_sync_material_tasks_v1"):
            return
        sync_timeout = int(max(self.settings.material_parse_sync_timeout_seconds, self.settings.material_materialize_sync_timeout_seconds))
        try:
            await self.repo.reconcile_stale_sync_material_tasks_v1(
                tenant_id=tenant_id,
                conversation_hash=conversation_hash,
                task_id=task_id,
                material_id=material_id,
                sync_timeout_seconds=sync_timeout,
            )
        except Exception:
            log_warning(logger, "material_sync_reconcile_skipped", exc_info=True)

    async def _mark_parse_precondition_failed(self, material_id: str, exc: ParseValidationError) -> None:
        try:
            await self.repo.update_material(
                material_id,
                {
                    "parse_status": "failed",
                    "parse_error": {
                        "source": "relay_data_plane",
                        "code": exc.code,
                        "message": exc.message,
                        "status_code": exc.status_code,
                    },
                },
            )
        except Exception:
            log_warning(logger, "material_parse_precondition_failure_persist_skipped", material_id=material_id, exc_info=True)

    async def _claim_or_reclaim_sync_task(
        self,
        *,
        task: dict[str, Any],
        worker_id: str,
        payload_sha: str,
        tenant_id: str,
        conversation_hash: str,
    ) -> dict[str, Any] | None:
        task_id = str(task["id"])
        claimed = await self.repo.claim_material_task_v1(
            worker_id=worker_id,
            execution_pools=[self.settings.material_execution_pool],
            lease_seconds=int(self.settings.material_task_lease_seconds),
            task_id=task_id,
        )
        if claimed:
            return claimed

        refreshed = await self.repo.get_material_task(task_id, tenant_id=tenant_id, conversation_hash=conversation_hash)
        if not refreshed:
            raise ParseValidationError("MATERIAL_TASK_NOT_FOUND", f"Material task {task_id} not found", status_code=404)
        if refreshed.get("status") == "succeeded":
            return None  # Signal caller to return succeeded result.

        if refreshed.get("status") == "failed" and str(refreshed.get("execution_mode") or "") == "sync":
            err = refreshed.get("error") if isinstance(refreshed.get("error"), dict) else {}
            err_code = str(err.get("code") or "")
            if err_code in _NON_RETRYABLE_SYNC_ERROR_CODES:
                status_code = int(err.get("status_code") or 422)
                raise ParseValidationError(
                    err_code,
                    str(err.get("message") or "Material sync task failed with non-retryable error"),
                    status_code=status_code if 400 <= status_code < 600 else 422,
                )
            if int(refreshed.get("attempt_count") or 0) >= int(refreshed.get("max_attempts") or 3):
                raise ParseValidationError(
                    "MATERIAL_TASK_MAX_ATTEMPTS_EXCEEDED",
                    "Sync material task exhausted max_attempts; retry with execution_mode='async' or a new Idempotency-Key",
                    status_code=409,
                )
            if hasattr(self.repo, "reclaim_failed_sync_material_task_v1"):
                reclaimed = await self.repo.reclaim_failed_sync_material_task_v1(
                    task_id=task_id,
                    worker_id=worker_id,
                    lease_seconds=int(self.settings.material_task_lease_seconds),
                    expected_payload_sha256=payload_sha,
                )
                if reclaimed:
                    return reclaimed

        raise ParseValidationError(
            "MATERIAL_TASK_IN_FLIGHT",
            "Sync material task is currently locked or in flight",
            status_code=409,
        )

    async def enqueue_or_run_parse(
        self,
        *,
        material_row: dict[str, Any],
        parse_execution: str = "auto",
        parse_options: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        material_id = str(material_row["id"])
        tenant_id = str(material_row["tenant_id"])
        conversation_hash = str(material_row["conversation_hash"])
        size_bytes = int(material_row.get("size_bytes") or material_row.get("actual_size") or 0)
        try:
            mode = self.resolve_parse_execution(
                parse_execution=parse_execution,
                filename=str(material_row.get("filename") or ""),
                content_type=material_row.get("content_type"),
                size_bytes=size_bytes,
            )
        except ParseValidationError as exc:
            await self._mark_parse_precondition_failed(material_id, exc)
            raise

        if material_row.get("parse_status") == "ready" and material_row.get("manifest_object_id"):
            return {
                "task_id": material_row.get("parse_task_id"),
                "status": "succeeded",
                "parse_execution": material_row.get("parse_execution") or mode,
                "parse_status": "ready",
                "manifest_object_id": material_row.get("manifest_object_id"),
            }

        await self.reconcile_material_if_needed(
            material_id=material_id,
            tenant_id=tenant_id,
            conversation_hash=conversation_hash,
        )

        src_sha = str(material_row.get("sha256") or "")
        opts_hash = stable_hash(dict(parse_options or {}))[:16]
        idempotency_key = f"parse:{material_id}:{mode}:{src_sha[:24]}:{opts_hash}"
        payload_sha = stable_hash({"sha256": src_sha or material_id, "mode": mode, "opts": opts_hash})
        task = await self.repo.create_or_get_material_task(
            {
                "id": str(uuid4()),
                "tenant_id": tenant_id,
                "conversation_hash": conversation_hash,
                "task_type": "parse_source",
                "execution_pool": self.settings.material_execution_pool,
                "execution_mode": mode,
                "idempotency_key": idempotency_key,
                "payload_sha256": payload_sha,
                "source_material_id": material_id,
                "input_spec": {"parse_options": dict(parse_options or {})},
                "status": "queued",
            }
        )
        task_id = str(task["id"])
        if task.get("status") == "succeeded":
            return {
                "task_id": task_id,
                "status": "succeeded",
                "parse_execution": mode,
                "parse_status": "ready",
                "result_summary": task.get("result_summary"),
            }

        if mode == "async":
            self.schedule_wake_material_worker(reason="material-parse-enqueued")
            return {
                "task_id": task_id,
                "status": task.get("status") or "queued",
                "parse_execution": mode,
                "parse_status": material_row.get("parse_status") or "queued",
            }

        worker_id = f"api-sync-{uuid4().hex[:12]}"
        claimed = await self._claim_or_reclaim_sync_task(
            task=task,
            worker_id=worker_id,
            payload_sha=payload_sha,
            tenant_id=tenant_id,
            conversation_hash=conversation_hash,
        )
        if claimed is None:
            refreshed = await self.repo.get_material_task(task_id, tenant_id=tenant_id, conversation_hash=conversation_hash)
            return {
                "task_id": task_id,
                "status": "succeeded",
                "parse_execution": mode,
                "parse_status": "ready",
                "result_summary": (refreshed or {}).get("result_summary"),
            }

        lease_epoch = int(claimed["lease_epoch"])
        try:
            summary = await asyncio.wait_for(
                self.runner.run_claimed_task(claimed, worker_id=worker_id),
                timeout=float(self.settings.material_parse_sync_timeout_seconds),
            )
            return {
                "task_id": task_id,
                "status": "succeeded",
                "parse_execution": mode,
                "parse_status": "ready",
                "result_summary": summary,
            }
        except asyncio.TimeoutError as exc:
            await self.cpu_pool.note_timeout()
            reconciled = await self.repo.reconcile_material_task_v1(
                task_id=task_id,
                worker_id=worker_id,
                lease_epoch=lease_epoch,
                error={
                    "source": "relay_recovery",
                    "code": "MATERIAL_PARSE_SYNC_TIMEOUT",
                    "message": "Sync parse exceeded deadline",
                    "status_code": 504,
                },
            )
            if reconciled.get("status") == "succeeded":
                return {
                    "task_id": task_id,
                    "status": "succeeded",
                    "parse_execution": mode,
                    "parse_status": "ready",
                    "result_summary": reconciled.get("result_summary"),
                }
            raise ParseValidationError(
                "MATERIAL_PARSE_SYNC_TIMEOUT",
                "Synchronous material parse exceeded deadline",
                status_code=504,
            ) from exc
        finally:
            self._schedule_idle_reap()

    async def get_manifest(
        self,
        *,
        material_id: str,
        tenant_id: str,
        conversation_hash: str,
    ) -> dict[str, Any]:
        await self.reconcile_material_if_needed(
            material_id=material_id,
            tenant_id=tenant_id,
            conversation_hash=conversation_hash,
        )
        mat = await self.repo.get_material(
            material_id,
            tenant_id=tenant_id,
            conversation_hash=conversation_hash,
        )
        from app.materials.status import is_material_retiring

        if not mat:
            raise ParseValidationError("MATERIAL_NOT_FOUND", f"Material {material_id} not found", status_code=404)
        if is_material_retiring(mat):
            raise ParseValidationError("MATERIAL_RETIRING", f"Material {material_id} is retiring and cannot be read", status_code=409)

        status = str(mat.get("parse_status") or "none")
        out: dict[str, Any] = {
            "material_id": material_id,
            "material_kind": mat.get("material_kind") or "atomic",
            "parse_mode": mat.get("parse_mode") or "none",
            "parse_execution": mat.get("parse_execution") or "none",
            "parse_status": status,
            "parse_task_id": str(mat["parse_task_id"]) if mat.get("parse_task_id") else None,
            "parser_version": mat.get("parser_version"),
            "parse_error": mat.get("parse_error"),
            "manifest": None,
        }
        manifest_oid = mat.get("manifest_object_id")
        if status == "ready" and manifest_oid:
            obj = await self.repo.get_object(
                str(manifest_oid),
                tenant_id=tenant_id,
                conversation_hash=mat.get("conversation_hash"),
            )
            if not obj:
                raise ParseValidationError("MANIFEST_OBJECT_MISSING", "Manifest object metadata missing", status_code=500)
            loc = ObjectLocation(storage_id=obj["storage_id"], bucket=obj["bucket"], key=obj["object_key"])
            try:
                raw = await self.storage.get(loc.storage_id).read_verified_bytes(loc, str(obj.get("sha256") or ""))
            except ObjectIntegrityError as exc:
                raise ParseValidationError("MATERIAL_INTEGRITY_MISMATCH", str(exc), status_code=500) from exc
            out["manifest"] = json.loads(raw.decode("utf-8"))
        return out

    async def materialize(
        self,
        *,
        tenant_id: str,
        conversation_hash: str,
        idempotency_key: str,
        recipe: dict[str, Any],
        execution_mode: str = "auto",
    ) -> dict[str, Any]:
        normalized = normalize_recipe(
            recipe,
            default_max_part_bytes=self.settings.material_max_part_bytes_default,
            cap_max_part_bytes=self.settings.material_max_part_bytes_cap,
            max_recipe_sources=self.settings.material_max_recipe_sources,
        )
        sources_map = await self.runner.materializer.resolve_sources(
            tenant_id=tenant_id,
            conversation_hash=conversation_hash,
            normalized_recipe=normalized,
        )
        mode = await self.resolve_materialize_execution(
            execution_mode=execution_mode,
            normalized_recipe=normalized,
            sources_map=sources_map,
            tenant_id=tenant_id,
            conversation_hash=conversation_hash,
        )
        recipe_sha = compute_recipe_sha256(normalized, sources_map)
        payload_sha = stable_hash({
            "recipe_sha256": recipe_sha,
            "requested_execution_mode": str(execution_mode or "auto").strip().lower(),
            "effective_execution_mode": mode,
        })
        task = await self.repo.create_or_get_material_task(
            {
                "id": str(uuid4()),
                "tenant_id": tenant_id,
                "conversation_hash": conversation_hash,
                "task_type": "materialize_recipe",
                "execution_pool": self.settings.material_execution_pool,
                "execution_mode": mode,
                "idempotency_key": idempotency_key,
                "payload_sha256": payload_sha,
                "source_material_id": None,
                "input_spec": {"recipe": normalized},
                "status": "queued",
            }
        )
        task_id = str(task["id"])
        if task.get("status") == "succeeded" and isinstance(task.get("result_summary"), dict):
            return {"task_id": task_id, "status": "succeeded", "execution_mode": mode, **task["result_summary"]}

        if mode == "async":
            self.schedule_wake_material_worker(reason="material-materialize-enqueued")
            return {
                "task_id": task_id,
                "status": task.get("status") or "queued",
                "execution_mode": mode,
                "recipe_sha256": recipe_sha,
            }

        await self.reconcile_material_if_needed(
            task_id=task_id,
            tenant_id=tenant_id,
            conversation_hash=conversation_hash,
        )
        worker_id = f"api-mat-sync-{uuid4().hex[:12]}"
        claimed = await self._claim_or_reclaim_sync_task(
            task=task,
            worker_id=worker_id,
            payload_sha=payload_sha,
            tenant_id=tenant_id,
            conversation_hash=conversation_hash,
        )
        if claimed is None:
            refreshed = await self.repo.get_material_task(task_id, tenant_id=tenant_id, conversation_hash=conversation_hash)
            return {
                "task_id": task_id,
                "status": "succeeded",
                "execution_mode": mode,
                **((refreshed or {}).get("result_summary") or {}),
            }

        lease_epoch = int(claimed["lease_epoch"])
        try:
            summary = await asyncio.wait_for(
                self.runner.run_claimed_task(claimed, worker_id=worker_id),
                timeout=float(self.settings.material_materialize_sync_timeout_seconds),
            )
            return {"task_id": task_id, "status": "succeeded", "execution_mode": mode, **summary}
        except asyncio.TimeoutError as exc:
            reconciled = await self.repo.reconcile_material_task_v1(
                task_id=task_id,
                worker_id=worker_id,
                lease_epoch=lease_epoch,
                error={
                    "source": "relay_recovery",
                    "code": "MATERIAL_MATERIALIZE_SYNC_TIMEOUT",
                    "message": "Sync materialization exceeded deadline",
                    "status_code": 504,
                },
            )
            if reconciled.get("status") == "succeeded" and isinstance(reconciled.get("result_summary"), dict):
                return {"task_id": task_id, "status": "succeeded", "execution_mode": mode, **reconciled["result_summary"]}
            raise ParseValidationError(
                "MATERIAL_MATERIALIZE_SYNC_TIMEOUT",
                "Synchronous materialization exceeded deadline",
                status_code=504,
            ) from exc

    async def get_task(
        self,
        *,
        task_id: str,
        tenant_id: str,
        conversation_hash: str,
    ) -> dict[str, Any]:
        await self.reconcile_material_if_needed(
            task_id=task_id,
            tenant_id=tenant_id,
            conversation_hash=conversation_hash,
        )
        row = await self.repo.get_material_task(
            task_id,
            tenant_id=tenant_id,
            conversation_hash=conversation_hash,
        )
        if not row:
            raise ParseValidationError("MATERIAL_TASK_NOT_FOUND", f"Material task {task_id} not found", status_code=404)
        return row

    async def reap_expired_material_artifacts(
        self,
        *,
        batch_limit: int | None = None,
        mode: str = "enforce",
        worker_id: str | None = None,
    ) -> dict[str, Any]:
        """Idempotent GC with dry_run inspection, retiring claim/backoff, provider cleanup, and metadata reap."""
        limit = int(batch_limit or getattr(self.settings, "material_gc_batch_limit", 100) or 100)
        gc_mode = str(mode or "enforce").strip().lower()
        if gc_mode == "dry_run":
            candidates = await self.repo.dry_run_material_gc_v1(batch_limit=limit)
            eligible = [c for c in candidates if c.get("blocked_reason") == "eligible"]
            blocked_counts: dict[str, int] = {}
            for c in candidates:
                reason = str(c.get("blocked_reason") or "unknown")
                if reason != "eligible":
                    blocked_counts[reason] = blocked_counts.get(reason, 0) + 1
            for c in eligible:
                log_info(
                    logger,
                    "material_gc_would_retire",
                    material_id=c.get("material_id"),
                    material_kind=c.get("material_kind"),
                    expires_at=c.get("expires_at"),
                )
            summary: dict[str, Any] = {
                "mode": "dry_run",
                "eligible_count": len(eligible),
                "blocked_counts": blocked_counts,
                "marked_retiring_count": 0,
                "deleted_material_count": 0,
                "deleted_object_count": 0,
                "deleted_provider_binding_count": 0,
                "purged_task_count": 0,
                "failed_count": 0,
                "stuck_count": 0,
            }
            if eligible or blocked_counts:
                log_info(logger, "material_gc_dry_run_summary", **summary)
            return summary

        claim_owner = str(worker_id or f"gc-{uuid4().hex[:12]}")
        max_attempts = int(getattr(self.settings, "material_gc_max_attempts", 8) or 8)
        lease_seconds = int(getattr(self.settings, "material_gc_lease_seconds", 120) or 120)
        backoff_seconds = int(getattr(self.settings, "material_gc_backoff_seconds", 60) or 60)

        marked = await self.repo.mark_expired_materials_retiring_v1(batch_limit=limit)
        retiring_rows = await self.repo.claim_retiring_materials_v1(
            batch_limit=limit,
            worker_id=claim_owner,
            lease_seconds=lease_seconds,
            max_attempts=max_attempts,
        )
        deleted_materials = 0
        deleted_objects = 0
        deleted_provider_bindings = 0
        failed_count = 0
        stuck_count = 0

        for mat in retiring_rows:
            mid = str(mat["id"])
            candidate_oids: list[str] = []
            for col in (
                "object_id",
                "manifest_object_id",
                "ir_sequence_object_id",
                "ir_structure_object_id",
                "composite_object_id",
            ):
                val = mat.get(col)
                if val and str(val) not in candidate_oids:
                    candidate_oids.append(str(val))
            fallback = await self.repo.get_material_fallback(mid)
            if fallback and fallback.get("object_id") and str(fallback["object_id"]) not in candidate_oids:
                candidate_oids.append(str(fallback["object_id"]))

            storage_ok = True
            last_err = ""
            unreferenced_oids: list[str] = []
            for oid in candidate_oids:
                if await self.repo.is_object_referenced_by_active_material(oid, exclude_material_id=mid):
                    continue
                unreferenced_oids.append(oid)
                obj = await self.repo.get_object(oid)
                if not obj:
                    continue
                loc = ObjectLocation(storage_id=obj["storage_id"], bucket=obj["bucket"], key=obj["object_key"])
                try:
                    await self.storage.get(loc.storage_id).delete(loc)
                    deleted_objects += 1
                except Exception as exc:
                    body = str(getattr(exc, "body", "") or exc).lower()
                    status_code = getattr(exc, "status_code", None)
                    if status_code == 404 or "not found" in body or "no such" in body:
                        continue
                    storage_ok = False
                    last_err = f"object_delete:{oid}:{type(exc).__name__}:{exc}"
                    log_warning(logger, "material_gc_object_delete_failed", material_id=mid, object_id=oid, exc_info=True)
                    break

            if not storage_ok:
                failed_count += 1
                stuck = await self.repo.record_material_gc_failure_v1(
                    material_id=mid,
                    worker_id=claim_owner,
                    error=last_err,
                    max_attempts=max_attempts,
                    backoff_seconds=backoff_seconds,
                )
                if stuck:
                    stuck_count += 1
                    log_warning(
                        logger,
                        "material_gc_stuck",
                        material_id=mid,
                        attempts=int(mat.get("gc_attempts") or 0) + 1,
                        error_message=last_err[:256],
                    )
                continue

            # Provider-side file & binding cleanup before finalizing soft deletion.
            provider_cleanup_ok = True
            if hasattr(self.repo, "list_provider_bindings_for_material"):
                try:
                    bindings = await self.repo.list_provider_bindings_for_material(mid)
                except Exception:
                    bindings = []
                    provider_cleanup_ok = False
                    last_err = f"list_provider_bindings_failed:{mid}"
                    log_warning(logger, "material_gc_list_bindings_failed", material_id=mid, exc_info=True)
                for binding in bindings:
                    conn_id = str(binding.get("connection_id") or "")
                    has_remote_handle = bool(
                        binding.get("external_file_id")
                        or binding.get("provider_file_id")
                        or str(binding.get("external_uri") or binding.get("file_uri") or "").startswith("ms://")
                        or "generativelanguage.googleapis.com" in str(binding.get("external_uri") or binding.get("file_uri") or "")
                    )
                    adapter = (
                        self.provider_files.maybe_get(conn_id)
                        if (self.provider_files is not None and conn_id)
                        else None
                    )
                    if has_remote_handle and (adapter is None or not hasattr(adapter, "delete")):
                        provider_cleanup_ok = False
                        last_err = f"provider_file_adapter_missing:{conn_id or 'unknown'}"
                        log_warning(
                            logger,
                            "material_gc_provider_adapter_missing",
                            material_id=mid,
                            connection_id=conn_id,
                            binding_id=binding.get("id"),
                        )
                        continue
                    remote_deleted = True
                    if adapter is not None and hasattr(adapter, "delete"):
                        try:
                            await adapter.delete(binding)
                        except Exception as exc:
                            body = str(getattr(exc, "body", "") or exc).lower()
                            status_code = getattr(exc, "status_code", None)
                            if status_code not in {404, 410} and "not found" not in body:
                                remote_deleted = False
                                provider_cleanup_ok = False
                                last_err = f"provider_delete:{conn_id}:{type(exc).__name__}"
                                log_warning(
                                    logger,
                                    "material_gc_provider_delete_failed",
                                    material_id=mid,
                                    connection_id=conn_id,
                                    binding_id=binding.get("id"),
                                    exception_type=type(exc).__name__,
                                )
                    bid = binding.get("id")
                    if remote_deleted and bid and hasattr(self.repo, "delete_provider_binding_if_unpinned"):
                        try:
                            if await self.repo.delete_provider_binding_if_unpinned(str(bid)):
                                deleted_provider_bindings += 1
                        except Exception:
                            log_warning(
                                logger,
                                "material_gc_binding_row_delete_failed",
                                material_id=mid,
                                binding_id=bid,
                                exc_info=True,
                            )

            if not provider_cleanup_ok:
                failed_count += 1
                stuck = await self.repo.record_material_gc_failure_v1(
                    material_id=mid,
                    worker_id=claim_owner,
                    error=last_err or "provider_cleanup_incomplete",
                    max_attempts=max_attempts,
                    backoff_seconds=backoff_seconds,
                )
                if stuck:
                    stuck_count += 1
                    log_warning(
                        logger,
                        "material_gc_stuck",
                        material_id=mid,
                        attempts=int(mat.get("gc_attempts") or 0) + 1,
                        error_message=(last_err or "provider_cleanup_incomplete")[:256],
                    )
                continue

            if await self.repo.finalize_deleted_material_v1(mid):
                deleted_materials += 1
                # After material object FKs are unlinked, drop unreferenced relay_objects metadata rows (best-effort).
                for oid in unreferenced_oids:
                    try:
                        await self.repo.delete_object(oid)
                    except Exception:
                        log_warning(
                            logger,
                            "material_gc_object_metadata_retained",
                            material_id=mid,
                            object_id=oid,
                        )
            else:
                failed_count += 1
                stuck = await self.repo.record_material_gc_failure_v1(
                    material_id=mid,
                    worker_id=claim_owner,
                    error="finalize_deleted_material_rejected",
                    max_attempts=max_attempts,
                    backoff_seconds=backoff_seconds,
                )
                if stuck:
                    stuck_count += 1
                    log_warning(
                        logger,
                        "material_gc_stuck",
                        material_id=mid,
                        attempts=int(mat.get("gc_attempts") or 0) + 1,
                        error_message="finalize_deleted_material_rejected",
                    )

        purged_tasks = await self.repo.reap_expired_material_tasks_v1(batch_limit=max(limit, 500))
        summary = {
            "mode": "enforce",
            "marked_retiring_count": len(marked),
            "deleted_material_count": deleted_materials,
            "deleted_object_count": deleted_objects,
            "deleted_provider_binding_count": deleted_provider_bindings,
            "purged_task_count": purged_tasks,
            "failed_count": failed_count,
            "stuck_count": stuck_count,
        }
        if any(v > 0 for k, v in summary.items() if k != "mode"):
            log_info(logger, "material_artifacts_reaped", **summary)
        return summary

    async def scan(self, **kwargs: Any) -> dict[str, Any]:
        return await self.scanner.scan(**kwargs)

    async def slice(self, **kwargs: Any) -> dict[str, Any]:
        return await self.slicer.slice(**kwargs)
