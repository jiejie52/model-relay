from __future__ import annotations

import asyncio
from concurrent.futures import ProcessPoolExecutor
from concurrent.futures.process import BrokenProcessPool
import hashlib
from datetime import timedelta
import inspect
import json
import logging
import multiprocessing
import time
from typing import Any

from app.config import Settings
from app.core.idempotency import stable_hash
from app.materials.data_plane.materializer.engine import MaterializerEngine
from app.materials.data_plane.naming import scoped_object_id
from app.materials.data_plane.parsing.base import parse_document_bytes
from app.materials.data_plane.parsing.integrity import ParseValidationError
from app.observability import error as log_error, info as log_info, warning as log_warning
from app.persistence.object_storage import ObjectIntegrityError, ObjectLocation, StorageRegistry
from app.storage_paths import (
    material_derived_visual_key,
    material_ir_sequence_key,
    material_ir_structure_key,
    material_manifest_key,
)
from app.utils import utcnow
from app.v2_repository import RelayV2Repository

logger = logging.getLogger("model-relay-data-plane")


class MaterialCpuPool:
    """Bounded, spawn-isolated ProcessPoolExecutor with idle shutdown and BrokenProcessPool self-healing."""

    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self._executor: ProcessPoolExecutor | None = None
        self._inflight = 0
        self._last_used_mono = time.monotonic()
        self._lock = asyncio.Lock()
        self._consecutive_timeouts = 0

    async def note_timeout(self) -> None:
        """Record a parse timeout and recycle the pool if repeated timeouts stall workers."""
        async with self._lock:
            self._consecutive_timeouts += 1
            should_recycle = self._consecutive_timeouts >= 2 and self._inflight == 0
            if should_recycle:
                self._consecutive_timeouts = 0
        if should_recycle:
            log_warning(logger, "material_cpu_pool_recycled_after_timeouts")
            await self.shutdown(wait=False)

    def _ensure_executor(self) -> ProcessPoolExecutor:
        if self._executor is None:
            ctx = multiprocessing.get_context("spawn")
            kwargs: dict[str, Any] = {
                "max_workers": int(self.settings.material_cpu_pool_max_workers),
                "mp_context": ctx,
            }
            if "max_tasks_per_child" in inspect.signature(ProcessPoolExecutor.__init__).parameters:
                kwargs["max_tasks_per_child"] = int(self.settings.material_cpu_pool_max_tasks_per_child)
            self._executor = ProcessPoolExecutor(**kwargs)
            log_info(
                logger,
                "material_cpu_pool_started",
                max_workers=self.settings.material_cpu_pool_max_workers,
                max_tasks_per_child=self.settings.material_cpu_pool_max_tasks_per_child,
            )
        return self._executor

    async def run(self, fn: Any, *args: Any, **kwargs: Any) -> Any:
        loop = asyncio.get_running_loop()
        async with self._lock:
            executor = self._ensure_executor()
            self._inflight += 1
            self._last_used_mono = time.monotonic()
        try:
            if kwargs:
                from functools import partial

                call = partial(fn, *args, **kwargs)
                result = await loop.run_in_executor(executor, call)
            else:
                result = await loop.run_in_executor(executor, fn, *args)
            async with self._lock:
                self._consecutive_timeouts = 0
            return result
        except BrokenProcessPool as exc:
            log_error(logger, "material_cpu_pool_broken", exc_info=True)
            await self.shutdown(wait=False)
            raise ParseValidationError(
                "MATERIAL_CPU_POOL_BROKEN",
                "CPU parser subprocess crashed during execution",
                status_code=500,
            ) from exc
        finally:
            async with self._lock:
                self._inflight = max(0, self._inflight - 1)
                self._last_used_mono = time.monotonic()

    async def maybe_reap_idle(self) -> bool:
        async with self._lock:
            if self._executor is None or self._inflight > 0:
                return False
            idle_secs = time.monotonic() - self._last_used_mono
            if idle_secs < float(self.settings.material_cpu_pool_idle_shutdown_seconds):
                return False
            executor = self._executor
            self._executor = None
        executor.shutdown(wait=False)
        log_info(logger, "material_cpu_pool_idle_reaped", idle_seconds=round(idle_secs, 2))
        return True

    async def shutdown(self, *, wait: bool = False) -> None:
        async with self._lock:
            executor = self._executor
            self._executor = None
            self._inflight = 0
        if executor is not None:
            shutdown_kwargs: dict[str, Any] = {"wait": wait}
            if not wait and "cancel_futures" in inspect.signature(executor.shutdown).parameters:
                shutdown_kwargs["cancel_futures"] = True
            executor.shutdown(**shutdown_kwargs)
            log_info(logger, "material_cpu_pool_shutdown", wait=wait)


class MaterialTaskRunner:
    """Runs lease-fenced `parse_source` and `materialize_recipe` tasks."""

    def __init__(
        self,
        repo: RelayV2Repository,
        storage: StorageRegistry,
        settings: Settings,
        cpu_pool: MaterialCpuPool | None = None,
    ) -> None:
        self.repo = repo
        self.storage = storage
        self.settings = settings
        self.cpu_pool = cpu_pool or MaterialCpuPool(settings)
        self.materializer = MaterializerEngine(repo, storage, settings)

    async def run_claimed_task(self, task: dict[str, Any], *, worker_id: str) -> dict[str, Any]:
        task_id = str(task["id"])
        lease_epoch = int(task["lease_epoch"])
        task_type = str(task["task_type"])
        stop_heartbeat = asyncio.Event()
        lease_lost_event = asyncio.Event()

        async def _heartbeat() -> None:
            interval = float(self.settings.material_task_heartbeat_seconds)
            while not stop_heartbeat.is_set():
                try:
                    await asyncio.wait_for(stop_heartbeat.wait(), timeout=interval)
                    return
                except asyncio.TimeoutError:
                    ok = await self.repo.renew_material_task_lease_v1(
                        task_id=task_id,
                        worker_id=worker_id,
                        lease_epoch=lease_epoch,
                        lease_seconds=int(self.settings.material_task_lease_seconds),
                    )
                    if not ok:
                        lease_lost_event.set()
                        log_warning(logger, "material_task_lease_lost", task_id=task_id, worker_id=worker_id, lease_epoch=lease_epoch)
                        return

        hb_task = asyncio.create_task(_heartbeat(), name=f"mat_hb:{task_id}")
        started_mono = time.monotonic()
        try:
            if task_type == "parse_source":
                log_info(
                    logger,
                    "material_parse_started",
                    task_id=task_id,
                    source_material_id=task.get("source_material_id"),
                    execution_mode=task.get("execution_mode"),
                )
                parse_timeout = max(5.0, float(self.settings.material_parse_timeout_seconds))
                try:
                    summary, source_patch = await asyncio.wait_for(
                        self._execute_parse_source(task),
                        timeout=parse_timeout,
                    )
                except asyncio.TimeoutError as exc:
                    await self.cpu_pool.note_timeout()
                    raise ParseValidationError(
                        "MATERIAL_PARSE_TIMEOUT",
                        f"Material parse exceeded {parse_timeout:.1f}s timeout",
                        status_code=504,
                    ) from exc
            elif task_type == "materialize_recipe":
                summary = await self._execute_materialize_recipe(task, lease_lost_event=lease_lost_event)
                source_patch = None
            else:
                raise ParseValidationError("MATERIAL_TASK_TYPE_UNSUPPORTED", f"Unsupported material task_type: {task_type}", status_code=422)

            if lease_lost_event.is_set():
                raise RuntimeError("Material task lease was lost prior to completion")

            committed = await self.repo.complete_material_task_v1(
                task_id=task_id,
                worker_id=worker_id,
                lease_epoch=lease_epoch,
                result_summary=summary,
                source_material_patch=source_patch,
            )
            if not committed:
                raise RuntimeError("Material task completion rejected by execution fence")
            if task_type == "parse_source":
                log_info(
                    logger,
                    "material_parse_completed",
                    task_id=task_id,
                    source_material_id=task.get("source_material_id"),
                    duration_ms=int((time.monotonic() - started_mono) * 1000),
                    derived_visual_count=summary.get("derived_visual_count"),
                )
            return summary
        except asyncio.CancelledError:
            raise
        except ParseValidationError as exc:
            err_payload = {
                "code": exc.code,
                "message": exc.message,
                "status_code": exc.status_code,
                "source": "relay_data_plane",
            }
            if task_type == "parse_source":
                log_warning(
                    logger,
                    "material_parse_failed",
                    task_id=task_id,
                    source_material_id=task.get("source_material_id"),
                    error_code=exc.code,
                    status_code=exc.status_code,
                )
            retryable = exc.code == "MATERIAL_CPU_POOL_BROKEN" and str(task.get("execution_mode")) == "async"
            if not lease_lost_event.is_set():
                await self.repo.fail_material_task_v1(
                    task_id=task_id,
                    worker_id=worker_id,
                    lease_epoch=lease_epoch,
                    error=err_payload,
                    retryable=retryable,
                )
            raise
        except Exception as exc:
            err_payload = {
                "code": "MATERIAL_TASK_EXECUTION_FAILED",
                "message": str(exc)[:300],
                "source": "relay_data_plane",
            }
            if task_type == "parse_source":
                log_error(
                    logger,
                    "material_parse_failed",
                    task_id=task_id,
                    source_material_id=task.get("source_material_id"),
                    error_code="MATERIAL_TASK_EXECUTION_FAILED",
                    exc_info=True,
                )
            if not lease_lost_event.is_set():
                await self.repo.fail_material_task_v1(
                    task_id=task_id,
                    worker_id=worker_id,
                    lease_epoch=lease_epoch,
                    error=err_payload,
                    retryable=str(task.get("execution_mode")) == "async",
                )
            raise
        finally:
            stop_heartbeat.set()
            hb_task.cancel()
            try:
                await hb_task
            except asyncio.CancelledError:
                pass

    async def _execute_parse_source(self, task: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
        tenant_id = str(task["tenant_id"])
        conversation_hash = str(task["conversation_hash"])
        source_material_id = str(task.get("source_material_id") or "")
        input_spec = dict(task.get("input_spec") or {})
        mat = await self.repo.get_material(
            source_material_id,
            tenant_id=tenant_id,
            conversation_hash=conversation_hash,
        )
        if not mat:
            raise ParseValidationError("SOURCE_MATERIAL_NOT_FOUND", f"Source material {source_material_id} not found", status_code=404)

        obj_id = mat.get("object_id")
        if not obj_id:
            fallback = await self.repo.get_material_fallback(source_material_id)
            obj_id = fallback.get("object_id") if fallback else None
        if not obj_id:
            raise ParseValidationError("SOURCE_OBJECT_MISSING", "Source material has no backed object_id", status_code=404)
        obj = await self.repo.get_object(str(obj_id), tenant_id=tenant_id, conversation_hash=conversation_hash)
        if not obj:
            raise ParseValidationError("SOURCE_OBJECT_MISSING", "Source object record missing", status_code=404)

        loc = ObjectLocation(storage_id=obj["storage_id"], bucket=obj["bucket"], key=obj["object_key"])
        try:
            raw_bytes = await self.storage.get(loc.storage_id).read_verified_bytes(
                loc,
                expected_sha256=str(obj.get("sha256") or ""),
            )
        except ObjectIntegrityError as exc:
            raise ParseValidationError(
                "MATERIAL_INTEGRITY_MISMATCH",
                str(exc),
                status_code=500,
            ) from exc

        caller_opts = dict(input_spec.get("parse_options") or {})
        server_max_visuals = int(self.settings.material_max_visuals_per_source)
        req_max_visuals = caller_opts.get("max_visuals_per_source")
        if req_max_visuals is None:
            effective_max_visuals = server_max_visuals
        else:
            req_vis_int = max(0, int(req_max_visuals))
            if server_max_visuals <= 0:
                effective_max_visuals = min(req_vis_int, 2048) if req_vis_int > 0 else 0
            else:
                effective_max_visuals = (
                    min(req_vis_int, server_max_visuals)
                    if req_vis_int > 0
                    else server_max_visuals
                )
        effective_zip_ratio = min(
            max(1.0, float(caller_opts.get("max_zip_ratio") or self.settings.material_docx_max_zip_ratio)),
            float(self.settings.material_docx_max_zip_ratio),
        )
        effective_uncompressed = min(
            max(1024 * 1024, int(caller_opts.get("max_uncompressed_bytes") or self.settings.material_docx_max_uncompressed_bytes)),
            int(self.settings.material_docx_max_uncompressed_bytes),
        )
        effective_chart_dpi = max(
            72,
            min(
                int(caller_opts.get("chart_dpi") or self.settings.material_chart_dpi),
                min(300, int(self.settings.material_chart_dpi)),
            ),
        )
        raw_preview = caller_opts.get("preview_max_chars")
        effective_preview_chars = 2000 if raw_preview is None else max(0, min(int(raw_preview), 4000))
        parse_options = {
            **caller_opts,
            "max_visuals_per_source": effective_max_visuals,
            "max_zip_ratio": effective_zip_ratio,
            "max_uncompressed_bytes": effective_uncompressed,
            "chart_dpi": effective_chart_dpi,
            "preview_max_chars": effective_preview_chars,
            "pdf_extractor": str(getattr(self.settings, "material_pdf_extractor", "auto") or "auto"),
            "max_pdf_pages": int(getattr(self.settings, "material_pdf_max_pages", 2000) or 2000),
        }
        parsed = await self.cpu_pool.run(
            parse_document_bytes,
            raw_bytes,
            filename=str(mat.get("filename") or "document"),
            content_type=str(mat.get("content_type") or "application/octet-stream"),
            source_material_id=source_material_id,
            options=parse_options,
        )

        from app.materials.status import material_expires_at_iso

        backend = self.storage.get(self.settings.default_storage_id)
        now_dt = utcnow()
        now_iso = now_dt.isoformat()
        expires_at_iso = material_expires_at_iso(
            self.settings,
            material_kind="derived_visual",
            purpose="archive",
            now=now_dt,
        )

        # 1. Host derived visual assets deterministically and idempotently (upsert=True).
        visual_entries = parsed.manifest.get("visual_assets")
        if visual_entries is None:
            visual_entries = parsed.manifest.get("visuals_index") or []
        visual_index_by_asset = {
            str(entry.get("asset_id")): entry
            for entry in visual_entries
            if entry.get("asset_id")
        }
        lineage_rows: list[dict[str, Any]] = []
        hosted_visuals: list[dict[str, Any]] = []
        child_id_by_asset: dict[str, str] = {}
        child_mime_by_asset: dict[str, str] = {}

        for idx, vis in enumerate(parsed.derived_visuals):
            vis_obj_id = scoped_object_id(
                "vis",
                tenant_id=tenant_id,
                conversation_hash=conversation_hash,
                owner_scope_id=source_material_id,
                content_sha256=vis.sha256,
                variant=vis.source_ref,
            )
            vis_filename = f"{vis.asset_id}{vis.extension}"
            vis_key = material_derived_visual_key(self.settings, tenant_id, conversation_hash, vis_obj_id, vis_filename)
            vis_loc = await backend.put_bytes(vis_key, vis.data, content_type=vis.content_type)
            await self.repo.upsert_object(
                {
                    "id": vis_obj_id,
                    "tenant_id": tenant_id,
                    "conversation_hash": conversation_hash,
                    "storage_id": vis_loc.storage_id,
                    "bucket": vis_loc.bucket,
                    "object_key": vis_loc.key,
                    "sha256": vis.sha256,
                    "size_bytes": len(vis.data),
                    "content_type": vis.content_type,
                    "created_at": now_iso,
                }
            )

            vis_material_id = (
                f"mat_vis_{stable_hash((tenant_id, conversation_hash, source_material_id, vis.source_ref, vis.sha256))[:24]}"
            )
            vis_idempotency = f"derived_visual:{source_material_id}:{vis.source_ref}:{vis.sha256[:16]}"
            vis_meta = {
                "_relay_material_intent": {
                    "purpose": "archive",
                    "internal_role": "visual_child",
                },
                "_relay_visual_child": {
                    "parent_material_id": source_material_id,
                    "asset_id": vis.asset_id,
                    "kind": vis.kind,
                    "width": vis.width,
                    "height": vis.height,
                    "caption": vis.caption,
                    "semantic_label": vis.semantic_label,
                },
            }
            await self.repo.upsert_material(
                {
                    "id": vis_material_id,
                    "tenant_id": tenant_id,
                    "conversation_hash": conversation_hash,
                    "status": "ready",
                    "idempotency_key": vis_idempotency,
                    "filename": vis_filename,
                    "content_type": vis.content_type,
                    "size_bytes": len(vis.data),
                    "declared_size": len(vis.data),
                    "actual_size": len(vis.data),
                    "sha256": vis.sha256,
                    "object_id": vis_obj_id,
                    "source_kind": "derived_visual",
                    "source_ref": vis.source_ref,
                    "source_recoverable": False,
                    "parent_material_id": source_material_id,
                    "ordinal": idx,
                    "durability_policy": "relay_backed",
                    "fallback_policy": "always",
                    "durability": "relay_backed",
                    "material_kind": "derived_visual",
                    "parse_status": "none",
                    "parse_mode": "none",
                    "metadata": vis_meta,
                    "created_at": now_iso,
                    **({"expires_at": expires_at_iso} if expires_at_iso else {}),
                }
            )
            await self.repo.upsert_material_fallback(
                {
                    "material_id": vis_material_id,
                    "object_id": vis_obj_id,
                    "storage_id": vis_loc.storage_id,
                    "bucket": vis_loc.bucket,
                    "object_key": vis_loc.key,
                    "sha256": vis.sha256,
                    "size_bytes": len(vis.data),
                    "retention_policy": "derived_visual",
                    "created_at": now_iso,
                }
            )
            if vis.asset_id in visual_index_by_asset:
                visual_index_by_asset[vis.asset_id]["child_material_id"] = vis_material_id
                visual_index_by_asset[vis.asset_id]["material_id"] = vis_material_id
                visual_index_by_asset[vis.asset_id]["object_id"] = vis_obj_id
                visual_index_by_asset[vis.asset_id]["status"] = "ready"
            child_id_by_asset[vis.asset_id] = vis_material_id
            child_mime_by_asset[vis.asset_id] = vis.content_type
            lineage_rows.append(
                {
                    "tenant_id": tenant_id,
                    "conversation_hash": conversation_hash,
                    "child_material_id": vis_material_id,
                    "parent_material_id": source_material_id,
                    "relation": "derived_visual",
                    "source_ref": vis.source_ref,
                    "part_index": idx,
                    "metadata": {"asset_id": vis.asset_id, "kind": vis.kind, "sha256": vis.sha256},
                }
            )
            hosted_visuals.append(
                {
                    "asset_id": vis.asset_id,
                    "material_id": vis_material_id,
                    "object_id": vis_obj_id,
                    "content_type": vis.content_type,
                    "sha256": vis.sha256,
                    "size_bytes": len(vis.data),
                    "source_ref": vis.source_ref,
                }
            )

        if lineage_rows:
            await self.repo.upsert_material_lineage(lineage_rows)

        # 2. Backfill child_material_id and char_offset_start/end into IR lines & object_index,
        #    then persist artifacts under deterministic INPUT-scoped keys (zero orphans on re-parse).
        obj_index_entries = parsed.manifest.get("object_index")
        if obj_index_entries is None:
            obj_index_entries = parsed.manifest.get("units_index") or []
        obj_index_by_uid = {
            str(entry.get("unit_id")): entry
            for entry in obj_index_entries
            if isinstance(entry, dict) and entry.get("unit_id")
        }
        running_char_offset = 0
        for seq_idx, unit in enumerate(parsed.ir_sequence_lines, 1):
            txt = str(unit.get("text") or "")
            u_start = running_char_offset
            u_end = u_start + len(txt)
            running_char_offset = u_end + 1
            vis_meta = unit.get("visual") if isinstance(unit.get("visual"), dict) else None
            aid = str((vis_meta or {}).get("asset_id") or "")
            cid = child_id_by_asset.get(aid) if aid else None
            unit["seq"] = seq_idx
            unit["char_offset_start"] = u_start
            unit["char_offset_end"] = u_end
            unit["child_material_id"] = cid
            idx_entry = obj_index_by_uid.get(str(unit.get("unit_id") or ""))
            if idx_entry is not None:
                idx_entry["ordinal"] = seq_idx
                idx_entry["child_material_id"] = cid
                if aid and aid in child_mime_by_asset:
                    idx_entry["mime_type"] = child_mime_by_asset[aid]

        source_sha256 = str(mat.get("sha256") or obj.get("sha256") or "")
        deterministic_input_key = f"{source_sha256}:{parsed.parser_version}"

        ir_seq_bytes = (
            "\n".join(json.dumps(u, ensure_ascii=False, separators=(",", ":")) for u in parsed.ir_sequence_lines) + "\n"
        ).encode("utf-8")
        ir_seq_sha = hashlib.sha256(ir_seq_bytes).hexdigest()
        ir_seq_obj_id = scoped_object_id(
            "irseq",
            tenant_id=tenant_id,
            conversation_hash=conversation_hash,
            owner_scope_id=source_material_id,
            content_sha256=deterministic_input_key,
            variant="ir-sequence",
        )
        ir_seq_loc = await backend.put_bytes(
            material_ir_sequence_key(self.settings, tenant_id, conversation_hash, ir_seq_obj_id),
            ir_seq_bytes,
            content_type="application/x-ndjson",
        )
        await self.repo.upsert_object(
            {
                "id": ir_seq_obj_id,
                "tenant_id": tenant_id,
                "conversation_hash": conversation_hash,
                "storage_id": ir_seq_loc.storage_id,
                "bucket": ir_seq_loc.bucket,
                "object_key": ir_seq_loc.key,
                "sha256": ir_seq_sha,
                "size_bytes": len(ir_seq_bytes),
                "content_type": "application/x-ndjson",
                "created_at": now_iso,
            }
        )

        ir_struct_bytes = json.dumps(parsed.ir_structure, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        ir_struct_sha = hashlib.sha256(ir_struct_bytes).hexdigest()
        ir_struct_obj_id = scoped_object_id(
            "irstruct",
            tenant_id=tenant_id,
            conversation_hash=conversation_hash,
            owner_scope_id=source_material_id,
            content_sha256=deterministic_input_key,
            variant="ir-structure",
        )
        ir_struct_loc = await backend.put_bytes(
            material_ir_structure_key(self.settings, tenant_id, conversation_hash, ir_struct_obj_id),
            ir_struct_bytes,
            content_type="application/json",
        )
        await self.repo.upsert_object(
            {
                "id": ir_struct_obj_id,
                "tenant_id": tenant_id,
                "conversation_hash": conversation_hash,
                "storage_id": ir_struct_loc.storage_id,
                "bucket": ir_struct_loc.bucket,
                "object_key": ir_struct_loc.key,
                "sha256": ir_struct_sha,
                "size_bytes": len(ir_struct_bytes),
                "content_type": "application/json",
                "created_at": now_iso,
            }
        )

        manifest_payload = {
            **parsed.manifest,
            "source_material_id": source_material_id,
            "ir_sequence_object_id": ir_seq_obj_id,
            "ir_structure_object_id": ir_struct_obj_id,
        }
        # Redline guard: manifest.json must never carry full body or table cell payloads.
        for forbidden_key in ("body", "text", "blocks", "multimodal_sequence", "text_projection"):
            if forbidden_key in manifest_payload:
                raise ParseValidationError(
                    "MANIFEST_BODY_LEAK_FORBIDDEN",
                    f"manifest.json must not contain body field {forbidden_key!r}",
                    status_code=500,
                )
        for tbl_meta in manifest_payload.get("tables_index") or ():
            if isinstance(tbl_meta, dict) and ("cells" in tbl_meta or "text" in tbl_meta):
                raise ParseValidationError(
                    "MANIFEST_BODY_LEAK_FORBIDDEN",
                    "manifest.json tables_index must not contain cell body payloads",
                    status_code=500,
                )
        manifest_bytes = json.dumps(manifest_payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        manifest_sha = hashlib.sha256(manifest_bytes).hexdigest()
        manifest_obj_id = scoped_object_id(
            "manifest",
            tenant_id=tenant_id,
            conversation_hash=conversation_hash,
            owner_scope_id=source_material_id,
            content_sha256=deterministic_input_key,
            variant="manifest",
        )
        manifest_loc = await backend.put_bytes(
            material_manifest_key(self.settings, tenant_id, conversation_hash, manifest_obj_id),
            manifest_bytes,
            content_type="application/json",
        )
        await self.repo.upsert_object(
            {
                "id": manifest_obj_id,
                "tenant_id": tenant_id,
                "conversation_hash": conversation_hash,
                "storage_id": manifest_loc.storage_id,
                "bucket": manifest_loc.bucket,
                "object_key": manifest_loc.key,
                "sha256": manifest_sha,
                "size_bytes": len(manifest_bytes),
                "content_type": "application/json",
                "created_at": now_iso,
            }
        )

        referenced_visual_ids = [str(v["material_id"]) for v in hosted_visuals]
        declared_modalities = ["text", "image"] if referenced_visual_ids else ["text"]
        summary = {
            "source_material_id": source_material_id,
            "parser_version": parsed.parser_version,
            "manifest_object_id": manifest_obj_id,
            "ir_sequence_object_id": ir_seq_obj_id,
            "ir_structure_object_id": ir_struct_obj_id,
            "counts": parsed.manifest.get("counts") or parsed.manifest.get("stats") or {},
            "derived_visual_count": len(hosted_visuals),
            "derived_visuals": hosted_visuals,
            "declared_modalities": declared_modalities,
            "referenced_visual_material_ids": referenced_visual_ids,
            "warnings": parsed.manifest.get("warnings") or [],
        }
        source_patch = {
            "parse_status": "ready",
            "parse_execution": str(mat.get("parse_execution") or task.get("execution_mode") or "async"),
            "parse_task_id": str(task["id"]),
            "parser_version": parsed.parser_version,
            "manifest_object_id": manifest_obj_id,
            "ir_sequence_object_id": ir_seq_obj_id,
            "ir_structure_object_id": ir_struct_obj_id,
            "declared_modalities": declared_modalities,
            "referenced_visual_material_ids": referenced_visual_ids,
            "parse_error": None,
            "parsed_at": now_iso,
        }
        return summary, source_patch

    async def _execute_materialize_recipe(
        self,
        task: dict[str, Any],
        *,
        lease_lost_event: asyncio.Event | None = None,
    ) -> dict[str, Any]:
        input_spec = dict(task.get("input_spec") or {})
        recipe = dict(input_spec.get("recipe") or {})
        return await self.materializer.materialize(
            tenant_id=str(task["tenant_id"]),
            conversation_hash=str(task["conversation_hash"]),
            recipe=recipe,
            lease_lost_event=lease_lost_event,
        )
