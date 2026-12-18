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
from app.persistence.object_storage import ObjectLocation, StorageRegistry
from app.v2_repository import RelayV2Repository

logger = logging.getLogger("model-relay-data-plane")


class MaterialDataPlaneService:
    """API-side coordinator for Material Data Plane parsing, materialization, scan, and slice."""

    def __init__(
        self,
        repo: RelayV2Repository,
        storage: StorageRegistry,
        settings: Settings,
        *,
        http_client: httpx.AsyncClient | None = None,
    ) -> None:
        self.repo = repo
        self.storage = storage
        self.settings = settings
        self.cpu_pool = MaterialCpuPool(settings)
        self.runner = MaterialTaskRunner(repo, storage, settings, cpu_pool=self.cpu_pool)
        self.scanner = MaterialScanner(repo, storage, settings)
        self.slicer = MaterialSlicer(repo, storage, settings)
        self.http_client = http_client
        self._last_wake_mono = 0.0

    async def shutdown(self) -> None:
        await self.cpu_pool.shutdown(wait=False)

    async def wake_material_worker(self) -> None:
        url = self.settings.effective_material_worker_wake_url
        if not url or self.http_client is None:
            return
        now_m = time.monotonic()
        if (now_m - self._last_wake_mono) < float(self.settings.worker_wake_min_interval_seconds):
            return
        self._last_wake_mono = now_m
        try:
            await self.http_client.post(
                url,
                headers={"Authorization": f"Bearer {self.settings.relay_api_token.get_secret_value()}"},
                timeout=float(self.settings.worker_wake_timeout_seconds),
            )
        except Exception:
            log_warning(logger, "material_worker_wake_failed", exc_info=True)

    async def enqueue_or_run_parse(
        self,
        *,
        material_row: dict[str, Any],
        parse_execution: str = "async",
        parse_options: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        material_id = str(material_row["id"])
        tenant_id = str(material_row["tenant_id"])
        conversation_hash = str(material_row["conversation_hash"])
        size_bytes = int(material_row.get("size_bytes") or material_row.get("actual_size") or 0)
        mode = str(parse_execution or "async").strip().lower()
        if mode not in {"sync", "async"}:
            raise ParseValidationError("INVALID_PARSE_EXECUTION", "parse_execution must be sync or async", status_code=422)

        if material_row.get("parse_status") == "ready" and material_row.get("manifest_object_id"):
            return {
                "task_id": None,
                "status": "succeeded",
                "parse_status": "ready",
                "manifest_object_id": material_row.get("manifest_object_id"),
            }

        if mode == "sync" and size_bytes > int(self.settings.material_parse_sync_max_bytes):
            raise ParseValidationError(
                "MATERIAL_SYNC_PARSE_SIZE_EXCEEDED",
                f"Sync parse size limit exceeded ({size_bytes} > {self.settings.material_parse_sync_max_bytes}); use parse_execution='async'",
                status_code=413,
            )

        src_sha = str(material_row.get("sha256") or "")
        opts_hash = stable_hash(dict(parse_options or {}))[:16]
        idempotency_key = f"parse:{material_id}:{mode}:{src_sha[:24]}:{opts_hash}"
        task = await self.repo.create_or_get_material_task(
            {
                "id": str(uuid4()),
                "tenant_id": tenant_id,
                "conversation_hash": conversation_hash,
                "task_type": "parse_source",
                "execution_pool": self.settings.material_execution_pool,
                "execution_mode": mode,
                "idempotency_key": idempotency_key,
                "payload_sha256": src_sha or stable_hash(material_id),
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
                "parse_status": "ready",
                "result_summary": task.get("result_summary"),
            }

        if mode == "async":
            await self.wake_material_worker()
            return {
                "task_id": task_id,
                "status": task.get("status") or "queued",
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
            refreshed = await self.repo.get_material_task(task_id, tenant_id=tenant_id)
            if refreshed and refreshed.get("status") == "succeeded":
                return {
                    "task_id": task_id,
                    "status": "succeeded",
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
                "parse_status": "ready",
                "result_summary": summary,
            }
        except asyncio.TimeoutError as exc:
            reconciled = await self.repo.reconcile_material_task_v1(
                task_id=task_id,
                worker_id=worker_id,
                lease_epoch=lease_epoch,
                error={"code": "MATERIAL_PARSE_SYNC_TIMEOUT", "message": "Sync parse exceeded deadline"},
            )
            if reconciled.get("status") == "succeeded":
                return {
                    "task_id": task_id,
                    "status": "succeeded",
                    "parse_status": "ready",
                    "result_summary": reconciled.get("result_summary"),
                }
            raise ParseValidationError(
                "MATERIAL_PARSE_SYNC_TIMEOUT",
                "Synchronous material parse exceeded deadline",
                status_code=504,
            ) from exc

    async def get_manifest(
        self,
        *,
        material_id: str,
        tenant_id: str,
        conversation_hash: str | None = None,
    ) -> dict[str, Any]:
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
            "parse_status": status,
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
            if obj:
                loc = ObjectLocation(storage_id=obj["storage_id"], bucket=obj["bucket"], key=obj["object_key"])
                raw = await self.storage.get(loc.storage_id).get_bytes(loc)
                out["manifest"] = json.loads(raw.decode("utf-8"))
        return out

    async def materialize(
        self,
        *,
        tenant_id: str,
        conversation_hash: str,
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
        idempotency_key = f"materialize:{recipe_sha}:{mode}"
        task = await self.repo.create_or_get_material_task(
            {
                "id": str(uuid4()),
                "tenant_id": tenant_id,
                "conversation_hash": conversation_hash,
                "task_type": "materialize_recipe",
                "execution_pool": self.settings.material_execution_pool,
                "execution_mode": mode,
                "idempotency_key": idempotency_key,
                "payload_sha256": recipe_sha,
                "source_material_id": None,
                "input_spec": {"recipe": normalized},
                "status": "queued",
            }
        )
        task_id = str(task["id"])
        if task.get("status") == "succeeded" and isinstance(task.get("result_summary"), dict):
            return {"task_id": task_id, "status": "succeeded", **task["result_summary"]}

        if mode == "async":
            await self.wake_material_worker()
            return {"task_id": task_id, "status": task.get("status") or "queued", "recipe_sha256": recipe_sha}

        worker_id = f"api-mat-sync-{uuid4().hex[:12]}"
        claimed = await self.repo.claim_material_task_v1(
            worker_id=worker_id,
            execution_pools=[self.settings.material_execution_pool],
            lease_seconds=int(self.settings.material_task_lease_seconds),
            task_id=task_id,
        )
        if not claimed:
            refreshed = await self.repo.get_material_task(task_id, tenant_id=tenant_id)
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
                error={"code": "MATERIAL_MATERIALIZE_SYNC_TIMEOUT", "message": "Sync materialization exceeded deadline"},
            )
            if reconciled.get("status") == "succeeded" and isinstance(reconciled.get("result_summary"), dict):
                return {"task_id": task_id, "status": "succeeded", **reconciled["result_summary"]}
            raise ParseValidationError(
                "MATERIAL_MATERIALIZE_SYNC_TIMEOUT",
                "Synchronous materialization exceeded deadline",
                status_code=504,
            ) from exc

    async def get_task(self, *, task_id: str, tenant_id: str) -> dict[str, Any]:
        row = await self.repo.get_material_task(task_id, tenant_id=tenant_id)
        if not row:
            raise ParseValidationError("MATERIAL_TASK_NOT_FOUND", f"Material task {task_id} not found", status_code=404)
        return row

    async def scan(self, **kwargs: Any) -> dict[str, Any]:
        return await self.scanner.scan(**kwargs)

    async def slice(self, **kwargs: Any) -> dict[str, Any]:
        return await self.slicer.slice(**kwargs)
