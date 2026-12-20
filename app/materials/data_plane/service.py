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
from app.observability import warning as log_warning
from app.persistence.object_storage import ObjectIntegrityError, ObjectLocation, StorageRegistry
from app.v2_repository import RelayV2Repository

logger = logging.getLogger("model-relay-data-plane")

_SYNC_AUTO_TEXT_EXTS = (".txt", ".md", ".markdown", ".csv", ".tsv", ".json", ".xml", ".yaml", ".yml")


class MaterialDataPlaneService:
    """API-side coordinator for Material Data Plane parsing, materialization, scan, and slice."""

    def __init__(
        self,
        repo: RelayV2Repository,
        storage: StorageRegistry,
        settings: Settings,
        *,
        http_client: httpx.AsyncClient | None = None,
        owns_http_client: bool = False,
    ) -> None:
        self.repo = repo
        self.storage = storage
        self.settings = settings
        self.cpu_pool = MaterialCpuPool(settings)
        self.runner = MaterialTaskRunner(repo, storage, settings, cpu_pool=self.cpu_pool)
        self.scanner = MaterialScanner(repo, storage, settings)
        self.slicer = MaterialSlicer(repo, storage, settings)
        self.http_client = http_client
        self._owns_http_client = owns_http_client
        self._last_wake_mono = 0.0
        self._reap_handle: asyncio.TimerHandle | None = None

    async def shutdown(self) -> None:
        if self._reap_handle is not None:
            self._reap_handle.cancel()
            self._reap_handle = None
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
            lambda: asyncio.create_task(self.cpu_pool.maybe_reap_idle()),
        )

    async def wake_material_worker(self, *, reason: str = "material-task-enqueued") -> None:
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
            # Best-effort recovery; never mask read availability if RPC migration is pending.
            log_warning(logger, "material_sync_reconcile_skipped", exc_info=True)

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
        mode = self.resolve_parse_execution(
            parse_execution=parse_execution,
            filename=str(material_row.get("filename") or ""),
            content_type=material_row.get("content_type"),
            size_bytes=size_bytes,
        )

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
            await self.wake_material_worker(reason="material-parse-enqueued")
            return {
                "task_id": task_id,
                "status": task.get("status") or "queued",
                "parse_execution": mode,
                "parse_status": material_row.get("parse_status") or "queued",
            }

        worker_id = f"api-sync-{uuid4().hex[:12]}"
        claimed = await self.repo.claim_material_task_v1(
            worker_id=worker_id,
            execution_pools=[self.settings.material_execution_pool],
            lease_seconds=int(self.settings.material_task_lease_seconds),
            task_id=task_id,
        )
        if not claimed:
            refreshed = await self.repo.get_material_task(task_id, tenant_id=tenant_id, conversation_hash=conversation_hash)
            if refreshed and refreshed.get("status") == "succeeded":
                return {
                    "task_id": task_id,
                    "status": "succeeded",
                    "parse_execution": mode,
                    "parse_status": "ready",
                    "result_summary": refreshed.get("result_summary"),
                }
            raise ParseValidationError("MATERIAL_TASK_IN_FLIGHT", "Sync parse task is currently locked or in flight", status_code=409)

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
        if not mat:
            raise ParseValidationError("MATERIAL_NOT_FOUND", f"Material {material_id} not found", status_code=404)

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
        execution_mode: str = "sync",
    ) -> dict[str, Any]:
        mode = str(execution_mode or "sync").strip().lower()
        if mode not in {"sync", "async"}:
            raise ParseValidationError("INVALID_EXECUTION_MODE", "execution_mode must be sync or async", status_code=422)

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
        recipe_sha = compute_recipe_sha256(normalized, sources_map)
        payload_sha = stable_hash({"recipe_sha256": recipe_sha, "execution_mode": mode})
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
            return {"task_id": task_id, "status": "succeeded", **task["result_summary"]}

        if mode == "async":
            await self.wake_material_worker(reason="material-materialize-enqueued")
            return {"task_id": task_id, "status": task.get("status") or "queued", "recipe_sha256": recipe_sha}

        worker_id = f"api-mat-sync-{uuid4().hex[:12]}"
        claimed = await self.repo.claim_material_task_v1(
            worker_id=worker_id,
            execution_pools=[self.settings.material_execution_pool],
            lease_seconds=int(self.settings.material_task_lease_seconds),
            task_id=task_id,
        )
        if not claimed:
            refreshed = await self.repo.get_material_task(task_id, tenant_id=tenant_id, conversation_hash=conversation_hash)
            if refreshed and refreshed.get("status") == "succeeded" and isinstance(refreshed.get("result_summary"), dict):
                return {"task_id": task_id, "status": "succeeded", **refreshed["result_summary"]}
            raise ParseValidationError("MATERIAL_TASK_IN_FLIGHT", "Materialize task is currently in flight", status_code=409)

        lease_epoch = int(claimed["lease_epoch"])
        try:
            summary = await asyncio.wait_for(
                self.runner.run_claimed_task(claimed, worker_id=worker_id),
                timeout=float(self.settings.material_materialize_sync_timeout_seconds),
            )
            return {"task_id": task_id, "status": "succeeded", **summary}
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
                return {"task_id": task_id, "status": "succeeded", **reconciled["result_summary"]}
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

    async def scan(self, **kwargs: Any) -> dict[str, Any]:
        return await self.scanner.scan(**kwargs)

    async def slice(self, **kwargs: Any) -> dict[str, Any]:
        return await self.slicer.slice(**kwargs)
