from __future__ import annotations

import asyncio
from datetime import timedelta
import logging
import os
import secrets
import socket
import signal
import time
from contextlib import nullcontext, suppress
from uuid import uuid4

import uvicorn
from fastapi import FastAPI, Header, HTTPException, status

from app.config import get_settings
from app.control_plane.definitions import ModelControlPlane
from app.control_plane.snapshot import get_active_config_snapshot, verify_node_snapshot_compatibility
from app.runtime.engine import RelayRuntimeEngine
from app.runtime.cache_materializer import CacheMaterializer
from app.control_plane.resource_registry import CacheResourceRegistry
from app.core.raw_error import RawErrorRecorder
from app.execution_plane.schedulers.queue_scheduler import QueueScheduler
from app.materials.resolver import MaterialResolver
from app.materials.fallback_storage import FallbackObjectStorage
from app.runtime.material_binder import MaterialBinder
from app.materials.provider_files import ProviderFileRegistry
from app.persistence.object_storage import StorageRegistry
from app.persistence.supabase_storage import SupabaseObjectStorage
from app.protocol_adapters.registry import ProviderRegistry
from app.protocol_adapters.factory import build_provider_file_registry_for_gc, register_protocol_adapters
from app.control_plane.catalog import RouteCatalog
from app.execution_plane.route_resolver import RouteResolver
from app.supabase import SupabaseBackend
from app.v2_repository import (
    RelayV2Repository,
    verify_continuation_schema_at_startup,
    verify_material_data_plane_schema_at_startup,
)
from app.utils import utcnow
from app.observability import configure_logging, info as log_info, warning as log_warning, error as log_error, now_ms, elapsed_ms


from app.config import RELAY_VERSION, BUILD_GIT_SHA
WORKER_VERSION = RELAY_VERSION

settings = get_settings()
configure_logging(settings)
logger = logging.getLogger("model-relay-worker")


class RelayWorker:
    def __init__(self, *, configuration, backend) -> None:
        global settings
        settings=settings.model_copy(update={'model_control_plane_file':None,'model_control_plane_file_sha256':None,
            'model_control_plane_json':None,'model_control_plane_release_pointer':None,'retained_control_plane_files':'[]'})
        self.backend = backend
        self.configuration_report = configuration.report
        log_info(logger,'workbook_configuration_loaded',role='worker',**configuration.report)
        self.repo = RelayV2Repository(self.backend, settings)
        self.storage = StorageRegistry(SupabaseObjectStorage(self.backend, settings))
        self.control_plane = configuration.plane
        self.worker_role = str(getattr(settings, "worker_role", "all") or "all").strip().lower()
        if self.worker_role not in {"all", "inference", "material"}:
            self.worker_role = "all"
        self.worker_id = f"{settings.deployment_id}:{socket.gethostname()}-{os.getpid()}-{str(uuid4())[:8]}"

        self.materials = None
        self.fallback_storage = None
        self.file_adapters = None
        self.bindings = None
        self.providers = None
        self.cache_resources = None
        self.connection_assembly = None
        self.route_catalog = None
        self.config_snapshot = None
        self.route_resolver = None
        self.cache_orchestrator = None
        self.runtime = None
        self.errors = None
        self.queue = None

        self.route_catalog = RouteCatalog.from_settings(settings, control_plane=self.control_plane)
        self.config_snapshot = get_active_config_snapshot(
            settings, control_plane=self.control_plane, catalog=self.route_catalog
        )
        verify_node_snapshot_compatibility(self.config_snapshot)

        if self.worker_role in {"all", "inference"}:
            self.materials = MaterialResolver(self.repo, self.storage, settings)
            self.fallback_storage = FallbackObjectStorage(self.repo, self.storage, settings)
            self.file_adapters = ProviderFileRegistry()
            self.bindings = MaterialBinder(self.repo, self.fallback_storage, self.file_adapters)
            self.providers = ProviderRegistry(settings)
            self.cache_resources = CacheResourceRegistry()
            self.connection_assembly = register_protocol_adapters(
                settings=settings,
                control_plane=self.control_plane,
                providers=self.providers,
                materials=self.materials,
                repo=self.repo,
                file_adapters=self.file_adapters,
                cache_resources=self.cache_resources,
                storage=self.storage,
                retained_control_planes=configuration.retained,
            )
            self.route_resolver = RouteResolver(
                settings=settings,
                config_snapshot=self.config_snapshot,
                providers=self.providers,
                provider_files=self.file_adapters,
            )
            self.route_resolver.validate_catalog()
            self.cache_orchestrator = CacheMaterializer(
                self.repo, resource_registry=self.cache_resources
            )
            self.runtime = RelayRuntimeEngine(
                self.repo,
                self.storage,
                self.providers,
                self.materials,
                self.bindings,
                settings,
                cache_orchestrator=self.cache_orchestrator,
            )
            self.errors = RawErrorRecorder(self.repo, self.storage, settings)
            self.queue = QueueScheduler(self.runtime, self.errors, self.repo, settings)
        elif self.worker_role == "material":
            # Fault-domain isolation: mount only lightweight delete-capable file adapters for GC.
            self.file_adapters, self.connection_assembly = build_provider_file_registry_for_gc(
                settings=settings,
                control_plane=self.control_plane,
                repo=self.repo,
                storage=self.storage,
                retained_control_planes=configuration.retained,
            )

        self.material_cpu_pool = None
        self.material_runner = None
        self.material_service = None
        if self.worker_role in {"all", "material"}:
            from app.materials.data_plane.service import MaterialDataPlaneService
            from app.materials.data_plane.task_runner import MaterialCpuPool, MaterialTaskRunner

            self.material_cpu_pool = MaterialCpuPool(settings)
            self.material_runner = MaterialTaskRunner(
                self.repo, self.storage, settings, cpu_pool=self.material_cpu_pool
            )
            self.material_service = MaterialDataPlaneService(
                self.repo,
                self.storage,
                settings,
                provider_files=self.file_adapters,
            )
            self.material_service.cpu_pool = self.material_cpu_pool
            self.material_service.runner = self.material_runner
        self._material_active_count = 0
        self._material_wake_event = asyncio.Event()
        self._legacy = None
        self.stop_requested = asyncio.Event()
        self._wake_requested = asyncio.Event()
        self._follow_api_enabled = settings.worker_follow_api_enabled
        self._active_until = (
            time.monotonic() + settings.worker_api_activity_grace_seconds
            if self._follow_api_enabled
            else float("inf")
        )
        self._quiescent = False
        self._busy = False
        self._control_server: uvicorn.Server | None = None
        self._last_anchor_reap_monotonic: float | None = None
        self._anchor_reap_schema_warned = False
        self._last_material_gc_monotonic: float | None = None
        self._material_gc_schema_warned = False
        self._warm_session_cache_until: float = 0.0
        self._warm_session_cached_active: bool = False
        self._warm_hold_logged: bool = False

    @classmethod
    async def create(cls):
        from app.control_plane.auto_workbook import prepare_configuration
        backend=SupabaseBackend(settings)
        try:
            configuration=await prepare_configuration(settings,backend)
            return cls(configuration=configuration,backend=backend)
        except BaseException:
            await backend.close()
            raise

    @property
    def lifecycle_state(self) -> str:
        if self._busy or self._material_active_count > 0:
            return "busy"
        if self._quiescent:
            return "quiescent"
        return "active"

    def note_api_activity(self, *, reason: str | None = None) -> None:
        if not self._follow_api_enabled:
            return
        was_quiescent = self._quiescent
        self._active_until = max(
            self._active_until,
            time.monotonic() + settings.worker_api_activity_grace_seconds,
        )
        self._warm_session_cache_until = 0.0
        self._wake_requested.set()
        self._material_wake_event.set()
        if was_quiescent:
            log_info(
                logger,
                "worker_wake_signal_received",
                worker_id=self.worker_id,
                worker_role=self.worker_role,
                reason=reason,
            )

    def request_stop(self) -> None:
        self.stop_requested.set()
        self._wake_requested.set()
        self._material_wake_event.set()
        if self._control_server is not None:
            self._control_server.should_exit = True

    def disable_api_follow(self, *, reason: str) -> None:
        if not self._follow_api_enabled:
            return
        self._follow_api_enabled = False
        self._active_until = float("inf")
        self._wake_requested.set()
        self._material_wake_event.set()
        log_error(
            logger,
            "worker_api_follow_disabled",
            worker_id=self.worker_id,
            reason=reason,
            failure_class="relay",
        )

    def control_app(self) -> FastAPI:
        app = FastAPI(
            title="Model Relay Worker Control",
            version=WORKER_VERSION, build_git_sha=BUILD_GIT_SHA,
            docs_url=None,
            redoc_url=None,
            openapi_url=None,
        )

        @app.get("/health")
        async def health() -> dict[str, object]:
            from app.control_plane.auto_workbook import public_configuration_status
            return {
                "ok": True,
                "service": "relay-worker",
                "configuration": public_configuration_status(self.configuration_report),
                "version": WORKER_VERSION, "build_git_sha": BUILD_GIT_SHA,
                "worker_id": self.worker_id,
                "worker_role": self.worker_role,
                "material_execution_pools": sorted(settings.worker_material_pool_set),
                "state": self.lifecycle_state,
                "follow_api": self._follow_api_enabled,
                "route_revision": self.route_catalog.revision if self.route_catalog is not None else None,
                "route_catalog_hash": self.route_catalog.catalog_hash if self.route_catalog is not None else None,
                "control_plane_revision": self.control_plane.revision,
                "control_plane_status": self.control_plane.status,
                "control_plane_hash": self.control_plane.control_plane_hash,
            }

        @app.get('/configuration')
        async def configuration(authorization: str | None = Header(default=None,alias='Authorization')):
            import secrets
            if not secrets.compare_digest(authorization or '',f'Bearer {settings.relay_api_token.get_secret_value()}'):
                raise HTTPException(status_code=401,detail='Unauthorized')
            return self.configuration_report

        @app.post("/wake", status_code=status.HTTP_202_ACCEPTED)
        async def wake(
            authorization: str | None = Header(default=None, alias="Authorization"),
            reason: str | None = Header(default=None, alias="X-Relay-Wake-Reason"),
        ) -> dict[str, object]:
            expected = f"Bearer {settings.relay_api_token.get_secret_value()}"
            if authorization is None or not secrets.compare_digest(authorization, expected):
                raise HTTPException(status_code=401, detail="Unauthorized")
            self.note_api_activity(reason=reason)
            return {
                "ok": True,
                "state": self.lifecycle_state,
                "worker_id": self.worker_id,
            }

        return app

    async def run_control_server(self) -> None:
        config = uvicorn.Config(
            self.control_app(),
            host=settings.worker_control_host,
            port=settings.worker_control_port,
            log_level=str(settings.log_level or "INFO").lower(),
            access_log=False,
        )
        server = uvicorn.Server(config)
        # The control server runs inside the Worker's existing event loop. Keep
        # the main Worker signal handlers authoritative so SIGTERM means
        # "drain current work, then exit" rather than letting Uvicorn replace
        # them. Uvicorn >=0.35 uses capture_signals(); keep a fallback for
        # older compatible releases that still expose install_signal_handlers().
        if hasattr(server, "capture_signals"):
            server.capture_signals = lambda: nullcontext()
        elif hasattr(server, "install_signal_handlers"):
            server.install_signal_handlers = lambda: None
        self._control_server = server
        log_info(
            logger,
            "worker_control_started",
            worker_id=self.worker_id,
            host=settings.worker_control_host,
            port=settings.worker_control_port,
        )
        await server.serve()

    async def close(self) -> None:
        if self.material_service is not None:
            await self.material_service.shutdown()
        elif self.material_cpu_pool is not None:
            await self.material_cpu_pool.shutdown(wait=False)
        if self._legacy is not None:
            await self._legacy.close()
        if self.connection_assembly is not None:
            await self.connection_assembly.close()
        await self.backend.close()

    async def _run_inference_loop(self) -> None:
        while not self.stop_requested.is_set():
            try:
                verify_node_snapshot_compatibility(self.config_snapshot)
                job = await self.repo.claim_job_v2(self.worker_id)
                if not job:
                    if self._follow_api_enabled and time.monotonic() >= self._active_until:
                        if await self._has_unfinished_pool_job() or await self._has_warm_session_activity():
                            # A live or stale lease, or a newly created warm Session
                            # awaiting its initial Request, keeps the Worker ready
                            # for immediate pickup until the bounded window expires.
                            try:
                                await asyncio.wait_for(
                                    self.stop_requested.wait(),
                                    timeout=settings.worker_poll_seconds,
                                )
                            except asyncio.TimeoutError:
                                pass
                            continue
                        await self._wait_quiescent()
                        continue
                    await self._maybe_reap_continuation_anchors()
                    timeout = settings.worker_poll_seconds
                    if self._follow_api_enabled:
                        remaining = max(0.0, self._active_until - time.monotonic())
                        timeout = min(timeout, max(0.05, remaining))
                    try:
                        await asyncio.wait_for(self.stop_requested.wait(), timeout=timeout)
                    except asyncio.TimeoutError:
                        pass
                    continue

                self._busy = True
                self._quiescent = False
                try:
                    if str(job.get("protocol_version") or "v1") in {"v2", "v3"} and job.get("request_id"):
                        await self._process_v2(job)
                    else:
                        await self._process_legacy(job)
                finally:
                    self._busy = False
                    self._warm_session_cache_until = 0.0
                    post_grace = float(getattr(settings, "worker_post_job_grace_seconds", 30.0) or 0.0)
                    if self._follow_api_enabled and post_grace > 0.0:
                        self._active_until = max(self._active_until, time.monotonic() + post_grace)
                await self._maybe_reap_continuation_anchors()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                log_error(
                    logger,
                    "worker_loop_error",
                    exc_info=True,
                    worker_id=self.worker_id,
                    failure_class="relay",
                    exception_type=type(exc).__name__,
                )
                try:
                    await asyncio.wait_for(
                        self.stop_requested.wait(), timeout=settings.worker_poll_seconds
                    )
                except asyncio.TimeoutError:
                    pass
        log_info(logger, "worker_inference_loop_drained", worker_id=self.worker_id)

    async def _material_worker_slot(self, slot_idx: int) -> None:
        assert self.material_runner is not None
        pools = sorted(settings.worker_material_pool_set)
        slot_worker_id = f"{self.worker_id}:mat:{slot_idx}"
        while not self.stop_requested.is_set():
            try:
                # Clear wake event before claiming so a wake arriving during DB I/O is never dropped.
                self._material_wake_event.clear()
                task = await self.repo.claim_material_task_v1(
                    worker_id=slot_worker_id,
                    execution_pools=pools,
                    lease_seconds=int(settings.material_task_lease_seconds),
                )
                if not task:
                    if self.material_cpu_pool is not None:
                        await self.material_cpu_pool.maybe_reap_idle()
                    if slot_idx == 0:
                        await self._maybe_reap_material_artifacts()
                    if self._follow_api_enabled and time.monotonic() >= self._active_until:
                        if await self._has_unfinished_pool_job():
                            with suppress(asyncio.TimeoutError):
                                await asyncio.wait_for(self.stop_requested.wait(), timeout=settings.worker_poll_seconds)
                            continue
                        if self.worker_role == "material" and slot_idx == 0:
                            await self._wait_quiescent()
                            continue
                        if (self.worker_role == "material" and slot_idx > 0) or (
                            self._quiescent and not self._busy and self._material_active_count == 0
                        ):
                            # Non-owner slots (material slot>0 or co-hosted WORKER_ROLE=all)
                            # suspend without clearing _wake_requested so serverless can sleep
                            # and no wake signal is lost between sibling slots.
                            wake_wait = asyncio.create_task(self._wake_requested.wait())
                            mat_wait = asyncio.create_task(self._material_wake_event.wait())
                            stop_wait = asyncio.create_task(self.stop_requested.wait())
                            try:
                                _done, pending = await asyncio.wait(
                                    {wake_wait, mat_wait, stop_wait},
                                    return_when=asyncio.FIRST_COMPLETED,
                                )
                                for t in pending:
                                    t.cancel()
                                if pending:
                                    await asyncio.gather(*pending, return_exceptions=True)
                            except Exception:
                                pass
                            continue
                    wake_wait = asyncio.create_task(self._material_wake_event.wait())
                    stop_wait = asyncio.create_task(self.stop_requested.wait())
                    try:
                        _done, pending = await asyncio.wait(
                            {wake_wait, stop_wait},
                            timeout=settings.worker_poll_seconds,
                            return_when=asyncio.FIRST_COMPLETED,
                        )
                        for t in pending:
                            t.cancel()
                        if pending:
                            await asyncio.gather(*pending, return_exceptions=True)
                    except Exception:
                        pass
                    continue

                self._material_active_count += 1
                self._quiescent = False
                # Wake sibling slots so queued tasks can fan out immediately up to concurrency.
                self._material_wake_event.set()
                try:
                    await self.material_runner.run_claimed_task(task, worker_id=slot_worker_id)
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    log_error(
                        logger,
                        "material_task_slot_failed",
                        exc_info=True,
                        worker_id=slot_worker_id,
                        task_id=task.get("id"),
                        task_type=task.get("task_type"),
                        exception_type=type(exc).__name__,
                    )
                finally:
                    self._material_active_count = max(0, self._material_active_count - 1)
                    post_grace = float(getattr(settings, "worker_post_job_grace_seconds", 30.0) or 0.0)
                    if self._follow_api_enabled and post_grace > 0.0:
                        self._active_until = max(self._active_until, time.monotonic() + post_grace)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                log_error(
                    logger,
                    "material_worker_loop_error",
                    exc_info=True,
                    worker_id=slot_worker_id,
                    exception_type=type(exc).__name__,
                )
                with suppress(asyncio.TimeoutError):
                    await asyncio.wait_for(self.stop_requested.wait(), timeout=settings.worker_poll_seconds)

    async def _run_material_task_loop(self) -> None:
        concurrency = max(1, int(getattr(settings, "material_worker_concurrency", 2) or 2))
        log_info(
            logger,
            "material_worker_loop_started",
            worker_id=self.worker_id,
            worker_role=self.worker_role,
            material_execution_pools=sorted(settings.worker_material_pool_set),
            concurrency=concurrency,
        )
        await asyncio.gather(*(self._material_worker_slot(idx) for idx in range(concurrency)))
        log_info(logger, "material_worker_loop_drained", worker_id=self.worker_id)

    async def run_forever(self) -> None:
        if self.worker_role in {"all", "inference"}:
            await verify_continuation_schema_at_startup(self.repo, role="worker", logger=logger)
        if self.worker_role in {"all", "material"}:
            await verify_material_data_plane_schema_at_startup(self.repo, role="worker", logger=logger)
        log_info(
            logger,
            "worker_started",
            worker_id=self.worker_id,
            worker_role=self.worker_role,
            version=WORKER_VERSION, build_git_sha=BUILD_GIT_SHA,
            deployment_id=settings.deployment_id,
            execution_pools=sorted(settings.worker_pool_set),
            material_execution_pools=sorted(settings.worker_material_pool_set),
            route_revision=self.route_catalog.revision if self.route_catalog is not None else None,
            route_catalog_hash=self.route_catalog.catalog_hash if self.route_catalog is not None else None,
            control_plane_revision=self.control_plane.revision,
            control_plane_status=self.control_plane.status,
            control_plane_hash=self.control_plane.control_plane_hash,
            route_providers=self.route_catalog.providers() if self.route_catalog is not None else [],
            connection_policy=settings.connection_availability_mode,
            configured_connections=self.providers.registered_connections() if self.providers is not None else [],
            configured_file_connections=self.file_adapters.registered_connections() if self.file_adapters is not None else [],
            follow_api=self._follow_api_enabled,
            api_activity_grace_seconds=settings.worker_api_activity_grace_seconds,
        )
        tasks = []
        if self.worker_role in {"all", "inference"}:
            tasks.append(self._run_inference_loop())
        if self.worker_role in {"all", "material"}:
            tasks.append(self._run_material_task_loop())
        await asyncio.gather(*tasks)
        log_info(logger, "worker_drained", worker_id=self.worker_id, worker_role=self.worker_role)

    async def _has_unfinished_pool_job(self) -> bool:
        if self._busy or self._material_active_count > 0:
            return True
        if self.worker_role in {"all", "material"}:
            if await self.repo.has_unfinished_material_tasks(settings.worker_material_pool_set):
                return True
        if self.worker_role == "material":
            return False
        # claim_relay_job_v2() can recover an expired lease, but it intentionally
        # cannot take over a still-valid lease. This guard is therefore broader
        # than "owned by this worker": after a restart, an unfinished lease may
        # still carry the previous process's worker_id. Sleeping before that lease
        # expires would strand recovery until unrelated API traffic arrives.
        row = None
        for execution_pool in sorted(settings.worker_pool_set):
            rows = await self.backend.select(
                "relay_jobs",
                filters={
                    "execution_pool": f"eq.{execution_pool}",
                    "status": "in.(leased,running)",
                    "expires_at": f"gt.{utcnow().isoformat()}",
                },
                select="id,status,execution_pool,lease_owner,lease_expires_at",
                limit=1,
            )
            if rows:
                row = rows[0]
                break
        if row is None:
            return False
        log_warning(
            logger,
            "worker_sleep_deferred_unfinished_job",
            worker_id=self.worker_id,
            job_id=row.get("id"),
            job_status=row.get("status"),
            job_execution_pool=row.get("execution_pool"),
            job_lease_owner=row.get("lease_owner"),
            lease_expires_at=row.get("lease_expires_at"),
        )
        return True

    async def _has_warm_session_activity(self) -> bool:
        hold_seconds = float(getattr(settings, "worker_session_warm_hold_seconds", 300.0) or 0.0)
        if hold_seconds <= 0.0:
            return False
        now_mono = time.monotonic()
        if now_mono < self._warm_session_cache_until:
            return self._warm_session_cached_active
        now_utc = utcnow()
        now_iso = now_utc.isoformat()
        cutoff_iso = (now_utc - timedelta(seconds=hold_seconds)).isoformat()
        active_row = None
        reason = None
        try:
            for execution_pool in sorted(settings.worker_pool_set):
                rows = await self.backend.select(
                    "relay_sessions",
                    filters={
                        "execution_pool": f"eq.{execution_pool}",
                        "active_request_id": "not.is.null",
                        "expires_at": f"gt.{now_iso}",
                    },
                    select="id,created_at,active_request_id,history_version",
                    limit=1,
                )
                if rows:
                    active_row = rows[0]
                    reason = "active_request_reserved"
                    break
                rows = await self.backend.select(
                    "relay_sessions",
                    filters={
                        "execution_pool": f"eq.{execution_pool}",
                        "history_version": "eq.0",
                        "created_at": f"gt.{cutoff_iso}",
                        "expires_at": f"gt.{now_iso}",
                    },
                    select="id,created_at,active_request_id,history_version",
                    limit=1,
                )
                if rows:
                    active_row = rows[0]
                    reason = "new_session_warm_hold"
                    break
        except Exception as exc:
            log_warning(
                logger,
                "worker_warm_session_check_failed",
                worker_id=self.worker_id,
                exception_type=type(exc).__name__,
            )
            self._warm_session_cached_active = False
            self._warm_session_cache_until = now_mono + float(
                getattr(settings, "worker_warm_check_interval_seconds", 15.0) or 15.0
            )
            return False

        self._warm_session_cached_active = active_row is not None
        self._warm_session_cache_until = now_mono + float(
            getattr(settings, "worker_warm_check_interval_seconds", 15.0) or 15.0
        )
        if active_row is not None:
            if not self._warm_hold_logged:
                self._warm_hold_logged = True
                log_info(
                    logger,
                    "worker_sleep_deferred_warm_session",
                    worker_id=self.worker_id,
                    session_id=active_row.get("id"),
                    active_request_id=active_row.get("active_request_id"),
                    reason=reason,
                    hold_seconds=hold_seconds,
                )
        else:
            self._warm_hold_logged = False
        return self._warm_session_cached_active

    async def _wait_quiescent(self) -> None:
        # The immediately preceding claim returned no job, so the serial Worker
        # has completed its current task and drained every claimable queued task.
        # From here until /wake, perform no DB/provider polling: Railway can then
        # detect network inactivity and suspend this service safely.
        self._quiescent = True
        self._wake_requested.clear()
        if time.monotonic() < self._active_until:
            self._quiescent = False
            return
        log_info(
            logger,
            "worker_quiescent",
            worker_id=self.worker_id,
            reason="api_inactive_and_queue_drained",
        )

        wake_task = asyncio.create_task(self._wake_requested.wait())
        stop_task = asyncio.create_task(self.stop_requested.wait())
        try:
            done, pending = await asyncio.wait(
                {wake_task, stop_task},
                return_when=asyncio.FIRST_COMPLETED,
            )
            for task in pending:
                task.cancel()
            if pending:
                await asyncio.gather(*pending, return_exceptions=True)
        finally:
            self._quiescent = False

        if not self.stop_requested.is_set():
            log_info(
                logger,
                "worker_resumed",
                worker_id=self.worker_id,
                reason="api_activity",
            )

    async def _maybe_reap_material_artifacts(self) -> None:
        gc_mode = getattr(settings, "effective_material_gc_mode", "off")
        if gc_mode == "off" or self.material_service is None:
            return
        now = time.monotonic()
        interval = float(getattr(settings, "material_gc_interval_seconds", 600.0) or 600.0)
        if self._last_material_gc_monotonic is not None and (now - self._last_material_gc_monotonic) < interval:
            return
        self._last_material_gc_monotonic = now
        try:
            await self.material_service.reap_expired_material_artifacts(
                batch_limit=int(getattr(settings, "material_gc_batch_limit", 100) or 100),
                mode=gc_mode,
                worker_id=self.worker_id,
            )
        except Exception as exc:
            body_text = str(getattr(exc, "body", "") or str(exc))
            missing_rpc = any(
                name in body_text
                for name in (
                    "mark_expired_materials_retiring_v1",
                    "dry_run_material_gc_v1",
                    "claim_retiring_materials_v1",
                    "record_material_gc_failure_v1",
                    "PGRST202",
                )
            )
            if missing_rpc and not self._material_gc_schema_warned:
                self._material_gc_schema_warned = True
                log_warning(
                    logger,
                    "material_gc_rpc_unavailable",
                    worker_id=self.worker_id,
                    migration="sql/026_anchor_ttl_and_gc_closure.sql",
                    exception_type=type(exc).__name__,
                )
                return
            log_warning(
                logger,
                "material_gc_reap_failed",
                worker_id=self.worker_id,
                exception_type=type(exc).__name__,
                error_message=str(exc),
            )

    async def _maybe_reap_continuation_anchors(self) -> None:
        now = time.monotonic()
        interval = float(getattr(settings, "continuation_anchor_reap_interval_seconds", 300.0) or 300.0)
        if self._last_anchor_reap_monotonic is not None and (now - self._last_anchor_reap_monotonic) < interval:
            return
        self._last_anchor_reap_monotonic = now
        try:
            summary = await self.repo.reap_continuation_anchors(
                delete_grace_seconds=int(getattr(settings, "continuation_anchor_delete_grace_seconds", 86400)),
                batch_limit=int(getattr(settings, "continuation_anchor_reap_batch_limit", 500)),
            )
            if summary["expired_count"] > 0 or summary["deleted_count"] > 0:
                log_info(
                    logger,
                    "continuation_anchors_reaped",
                    worker_id=self.worker_id,
                    expired_count=summary["expired_count"],
                    deleted_count=summary["deleted_count"],
                )
        except Exception as exc:
            body_text = str(getattr(exc, "body", "") or str(exc))
            if ("reap_continuation_anchors_v1" in body_text or "PGRST202" in body_text) and not self._anchor_reap_schema_warned:
                self._anchor_reap_schema_warned = True
                log_warning(
                    logger,
                    "continuation_anchor_reap_rpc_unavailable",
                    worker_id=self.worker_id,
                    migration="sql/020_continuation_anchor_lifecycle.sql",
                    exception_type=type(exc).__name__,
                )
                return
            log_warning(
                logger,
                "continuation_anchor_reap_failed",
                worker_id=self.worker_id,
                exception_type=type(exc).__name__,
                error_message=str(exc),
            )

    async def _process_v2(self, job: dict) -> None:
        job_id = str(job["id"])
        epoch = int(job.get("lease_epoch") or 0)
        started_ms = now_ms()
        log_info(
            logger,
            "job_claimed",
            worker_id=self.worker_id,
            job_id=job_id,
            request_id=job.get("request_id"),
            execution_pool=job.get("execution_pool"),
            lease_epoch=epoch,
            protocol_version=str(job.get("protocol_version") or "v2"),
        )
        # QueueScheduler owns the execution task and its fail-closed heartbeat.
        await self.queue.execute(job, self.worker_id)
        log_info(logger, "job_execution_returned", worker_id=self.worker_id, job_id=job_id,
                 request_id=job.get("request_id"), duration_ms=elapsed_ms(started_ms))

    async def _process_legacy(self, job: dict) -> None:
        # Fusion/legacy stage semantics are quarantined in the compatibility
        # module. New v2 Session/Request execution never imports that runtime.
        if self._legacy is None:
            from app.compatibility.legacy_worker import RelayWorker as LegacyRelayWorker

            self._legacy = LegacyRelayWorker()
        self._legacy.worker_id = self.worker_id
        log_info(logger, "legacy_job_claimed", worker_id=self.worker_id, job_id=job.get("id"))
        await self._legacy.process_job(job)


async def main() -> None:
    worker = await RelayWorker.create()
    loop = asyncio.get_running_loop()
    control_task: asyncio.Task[None] | None = None

    def request_stop() -> None:
        log_info(logger, "worker_stop_requested", worker_id=worker.worker_id)
        worker.request_stop()

    for sig in (signal.SIGTERM, signal.SIGINT):
        try:
            loop.add_signal_handler(sig, request_stop)
        except (NotImplementedError, RuntimeError):
            pass

    if worker._follow_api_enabled:
        control_task = asyncio.create_task(worker.run_control_server())

        def control_done(task: asyncio.Task[None]) -> None:
            if worker.stop_requested.is_set():
                return
            try:
                exc = task.exception()
            except asyncio.CancelledError:
                return
            reason = f"control_server_stopped:{type(exc).__name__ if exc else 'clean_exit'}"
            worker.disable_api_follow(reason=reason)

        control_task.add_done_callback(control_done)

    try:
        await worker.run_forever()
    finally:
        worker.request_stop()
        if control_task is not None:
            if worker._control_server is not None:
                worker._control_server.should_exit = True
            try:
                await asyncio.wait_for(control_task, timeout=5.0)
            except asyncio.TimeoutError:
                control_task.cancel()
                with suppress(asyncio.CancelledError):
                    await control_task
        await worker.close()


if __name__ == "__main__":
    asyncio.run(main())
