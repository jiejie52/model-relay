# Model Relay 11.2.0 升级说明（续接锚点 TTL 包络闭环与 P2 材料 GC 修复）

> 基线版本：`11.1.0` → 目标版本：`11.2.0`
> 迁移文件：`sql/026_anchor_ttl_and_gc_closure.sql`（前向增量迁移，不修改 `024`/`025`）

## 一、核心变更

### 1. 子视觉 TTL 收敛进续接锚点（单一事实来源 + 准入 + SQL 兜底）

- 新增纯函数模块 `app/core/continuation_ttl.py`（`TtlEnvelope`、`compute_envelope`、`admits`），作为续接锚点寿命计算的唯一事实来源。
- **封章前准入（`app/runtime/continuation_binder.py`）**：计算 `can_store` 后评估当前轮/历史轮所有 binding（含复合多模态子视觉）的最小到期时间；若无法覆盖 `anchor_safety_margin_seconds + continuation_anchor_min_useful_seconds`，在 `require_stateful_anchor` 或禁止回退时抛 `CONTINUATION_ANCHOR_TTL_INSUFFICIENT`，否则同构降级为 `stateless_full_replay`（`decision_reason="anchor_ttl_envelope_insufficient"`），并将 `limited_by` 记录至 `rejected_candidates_audit`。
- **提交期复用与审计（`app/execution_plane/result_committer.py`）**：`_build_committed_anchor` 复用 `compute_envelope`，并将 `ttl_limited_by` 写入锚点 `metadata`。
- **数据库侧钳制（`sql/026` `complete_continuation_context_v110`）**：依据 `relay_requests.material_seal_occurrences` 对 `p_anchor->>'expires_at'` 执行只缩短不放宽的 `least(...)` 钳制；若已过期直接抛 `CONTINUATION_ANCHOR_TTL_EXPIRED`，并将 `p_anchor->'metadata'`（及 `sql_clamped: true` 标记）合并持久化。

### 2. P2 材料生命周期 GC 缺陷修复与灰度闭环

- **修复血缘死锁（`material_has_live_dependent_v1`）**：修正 `025` 中方向写反的两个血缘子句，统一语义为“依赖方未终结时被依赖方不可回收”：
  - `derived_visual`（`child=视觉, parent=源`）：源未删除 → 视觉不可回收；
  - `composite_child`（`child=视觉, parent=复合`）：复合未删除 → 视觉不可回收；
  - `materialized_from`（`child=派生物, parent=源`）：派生物未删除且未过期 → 源不可回收。
- **补齐源文档 `expires_at` 与分级保留期**：`app/materials/ingress.py` 为 `source_document` 写入 `expires_at`；`sql/026` 为存量缺失 `expires_at` 的数据面材料回填 `greatest(created_at, clock_timestamp()) + 7 days` 安全宽限期；支持按类型分级保留配置（缺省回落至 `MATERIAL_DEFAULT_RETENTION_SECONDS`）。
- **滑动租约续期（`extend_material_leases_v1`）**：`session_manager.py`、`request_acceptor.py` 与 `materializer/engine.py` 在受理/物化时按主键闭包续期（仅更新 `expires_at`，不触发 `protect_pinned_material_v89`，零 jsonb 扫描）。
- **统一 `retiring` 不可用门禁（`app/materials/status.py`）**：受理（`acceptance_support.py`、`request_acceptor.py`）、历史规划（`context_material_planner.py`）、运行时（`composite_expander.py`、`material_history.py`、`material_binder.py`）、数据面（`engine.py`、`scanner.py`、`slicer.py`、`service.py::get_manifest`）统一拒绝 `retiring`（`MATERIAL_RETIRING` / 409）；`seal_materials_and_dispatch_v110` 在既有 `FOR UPDATE` 锁内显式抛 `MATERIAL_RETIRING`。
- **多 Worker 认领、退避重试、provider 与元数据清理**：
  - `relay_materials` 新增 `gc_attempts`、`gc_next_attempt_at`、`gc_last_error`、`gc_lease_owner`、`gc_lease_expires_at`；
  - 新增 `claim_retiring_materials_v1`、`record_material_gc_failure_v1`（指数退避，达上限打 `material_gc_stuck` 告警）；
  - `MaterialDataPlaneService` 接收 `provider_files`，在 `finalize_deleted_material_v1` 前 best-effort 调用既有 `GeminiFileAdapter.delete` / `KimiOfficialFileAdapter.delete` 并清理未 pin 的 `provider_material_bindings` 行；
  - `finalize_deleted_material_v1` 软删保留审计字段（`id`、`sha256`、`deleted_at`、`metadata`）并置空对象 FK 列，随后 best-effort 删除无引用 `relay_objects` 元数据行。
- **三态灰度开关**：新增 `MATERIAL_GC_MODE`（`off` / `dry_run` / `enforce`，默认 `off`），兼容旧 `MATERIAL_GC_ENABLED=true`（当 `MATERIAL_GC_MODE` 未显式设置时等价 `enforce`）。

## 二、新增环境变量

| 变量 | 默认值 | 说明 |
|---|---|---|
| `CONTINUATION_ANCHOR_MIN_USEFUL_SECONDS` | `300` | 锚点准入所需的最小可用剩余时长（秒） |
| `MATERIAL_GC_MODE` | `off` | GC 运行模式：`off` / `dry_run` / `enforce` |
| `MATERIAL_GC_MAX_ATTEMPTS` | `8` | 单个 `retiring` 材料最大清理重试次数 |
| `MATERIAL_GC_LEASE_SECONDS` | `120` | `retiring` 认领租约时长（秒） |
| `MATERIAL_GC_BACKOFF_SECONDS` | `60` | 清理失败初始退避时长（秒） |
| `MATERIAL_RETENTION_SOURCE_SECONDS` | 未设置 | `source_document` 保留期，未设置回落至 `MATERIAL_DEFAULT_RETENTION_SECONDS` |
| `MATERIAL_RETENTION_DERIVED_SECONDS` | 未设置 | `derived_visual` / `materialized_text` / `multimodal_sequence` 保留期 |
| `MATERIAL_RETENTION_ARCHIVE_SECONDS` | 未设置 | `archive_bundle` 保留期 |

## 三、升级与灰度步骤

1. **先确认生产库 `024`/`025` 状态**，再执行 `sql/026_anchor_ttl_and_gc_closure.sql`（若生产库 `024` 有热修，请先对比 `seal_materials_and_dispatch_v110` 与 `complete_continuation_context_v110` 再合并）。
2. 部署 `11.2.0` 镜像（保持 `MATERIAL_GC_MODE=off`、`MATERIAL_GC_ENABLED=false`），确认 TTL 准入与 `retiring` 门禁正常。
3. 设置 `MATERIAL_GC_MODE=dry_run`，观察至少 1 个保留周期，检查 `material_gc_would_retire` 与 `material_gc_dry_run_summary` 日志中的候选与阻塞原因（`pinned` / `active_session_manifest` / `live_dependent` / `active_task`）。
4. 确认无误后切至 `MATERIAL_GC_MODE=enforce`。

## 四、回滚说明

- 随时将 `MATERIAL_GC_MODE=off`（并确保 `MATERIAL_GC_ENABLED=false`）即可立即停止 GC。
- 尚未删除对象存储字节的 `retiring` 材料可直接执行 SQL 恢复为 `ready`：
  ```sql
  update public.relay_materials
     set status = 'ready', retired_at = null,
         gc_lease_owner = null, gc_lease_expires_at = null, gc_next_attempt_at = null
   where status = 'retiring';
  ```
- SQL 迁移 `026` 为前向兼容增量，无需回退表结构。
