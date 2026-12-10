# Model Relay 10.15.0

## 1. 升级说明

10.15.0 不涉及数据库迁移（继续沿用既有 SQL 基线）与外部 API 协议变更。本次升级属于增强特性版本（YY），面向大批量材料分片入站后的**会话创建、请求受理与运行时读取全链路延迟瓶颈**，在不破坏四层单向契约与 `AtomicDispatchSeal` 不可逆派发边界的前提下，完成以下三项一体化性能闭环优化：

1. **仓储层 PostgREST 批量分片与有界并行底座**（[`app/v2_repository.py`](app/v2_repository.py)、[`app/config.py`](app/config.py)）：
   - 新增 `_format_postgrest_in` 与 `_select_in_batches`（默认每片 `70` 个 ID、跨分片 `asyncio.Semaphore(4)` 有界并发），并严格保留服务端 `tenant_id` 与 `conversation_hash` 所有权过滤；
   - 新增 `get_materials_map`、`get_material_fallbacks_map`、`get_provider_bindings_map`（按 `generation` 降序保留最新代）、`get_objects_map` 四个批量字典查询方法，并就地升级既有 `get_materials` 消除逐条循环查表。
2. **执行面与运行时多表并发预取 + 请求内快照复用**（[`app/execution_plane/acceptance_support.py`](app/execution_plane/acceptance_support.py)、[`app/execution_plane/admission.py`](app/execution_plane/admission.py)、[`app/execution_plane/session_manager.py`](app/execution_plane/session_manager.py)、[`app/execution_plane/request_acceptor.py`](app/execution_plane/request_acceptor.py)、[`app/runtime/material_binder.py`](app/runtime/material_binder.py)、[`app/runtime/material_history.py`](app/runtime/material_history.py)）：
   - 执行面新增 `MaterialValidationSnapshot` 与 `prefetch_materials_for_validation`，使用 `asyncio.gather` 并行拉取 `relay_materials` 与 `material_fallback_objects`（按需按 `(connection_id, account_scope_hash)` 懒缓存 `provider_material_bindings`，并自动兼容仅实现单条方法的轻量 Mock 仓储）；
   - `SessionManager.create`（含多候选准入试算 `qualify_candidates_with_details` 与最终路由确认）以及 `RequestAcceptor.accept`（位置规划、路由校验、字节统计三处共用）实现全请求内单次预取、内存复用，将 `POST /v2/sessions` 与 `POST /v2/sessions/{id}/requests` 原有的 `176+` 次串行往返压缩至 `2` 次并发查询（1 个网络 RTT），彻底消除 60 秒网关超时；
   - `MaterialBinder.freeze_for_request`、`prepare_gemini_cache_projection`、`bind_for_plan`（含 `file-extract` 提取对象 `sha256` 校验）及 `material_history.py` 的 `bind_for_current_turn` / `verify_and_pin_historical` 同步升级为批量并行预取与请求缓存复用。
3. **出站读取按文件归属 + 体积动态装箱与封条前并发预取**（[`app/materials/resolver.py`](app/materials/resolver.py)、[`app/runtime/engine.py`](app/runtime/engine.py)、[`app/protocol_adapters/profiles/responses_v2.py`](app/protocol_adapters/profiles/responses_v2.py)）：
   - 新增请求级 `contextvars` 缓存作用域 `material_io_scope`、`derive_file_ownership_key`（依 `parent_material_id` → 同源文档元数据 → 拆块文件名主干还原归属组）与 `pack_object_fetch_bins`（同文件分块尽量同箱、多个小文件自动合并凑箱，单箱软上限 `4 MB` / `24` 项，并发上限 `8`，总内存预算护栏 `64 MB`）；
   - `RelayRuntimeEngine._execute` 在 `seal_before_dispatch` 封条前（`not_sent` 安全状态）统一完成对象元数据批量读取、动态装箱并发下载与 SHA-256 完整性核验（自动跳过 Gemini `provider_files_api`/外部直链等远端句柄），封条后各协议适配器与 `PhysicalContextProjector` 透明 `O(1)` 命中内存缓存（消除 `Responses` 双倍下载并修复 `responses_v2.py` 冗余 `repo.get_object` 直查）。
4. **配置项与版本对齐**：
   - [`app/config.py`](app/config.py)：`RELAY_VERSION` 升至 `"10.15.0"`，新增 `supabase_batch_in_size`、`supabase_batch_concurrency`、`material_prefetch_bin_target_bytes`、`material_prefetch_bin_max_items`、`material_prefetch_concurrency`、`material_prefetch_max_total_bytes` 六项开箱即用参数；
   - [`app/control_plane/governance/workbook.py`](app/control_plane/governance/workbook.py) 与 [`app/control_plane/governance/deployment_validation.py`](app/control_plane/governance/deployment_validation.py)：版本同步升至 `10.15.0`。
