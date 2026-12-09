# Model Relay 10.14.0

## 1. 升级说明

10.14.0 不涉及数据库迁移（继续沿用既有 SQL 基线）。本次升级属于增强特性版本（YY），在不破坏既有多供应自动故障切换（Failover）、外部契约错误码以及无损原始错误归档（`RawErrorRecorder`）的前提下，完成以下 3 项架构级优化：

1. **全链路模型支持文件模态实时校验与清晰中文错误提示**：
   - [`app/execution_plane/acceptance_support.py`](app/execution_plane/acceptance_support.py)：新增中文模态与常见 MIME 展示字典及统一构造函数 `build_material_modality_error_detail`、`check_material_modality_for_contracts`，并升级 `_validate_materials_for_route`，使 `MATERIAL_MODALITY_UNSUPPORTED`、`MATERIAL_NOT_USABLE`、`MATERIAL_UNREACHABLE_FOR_SCOPE` 在保持原有稳定错误码的同时直接向调用方返回清晰中文提示，不泄露 `connection_id`/`channel_id`。
   - [`app/execution_plane/admission.py`](app/execution_plane/admission.py)、[`app/execution_plane/session_manager.py`](app/execution_plane/session_manager.py)、[`app/execution_plane/supply_resolver.py`](app/execution_plane/supply_resolver.py)、[`app/execution_plane/route_resolver.py`](app/execution_plane/route_resolver.py)：新增 `qualify_candidates_with_details` 与 `RouteResolver.eligible_capability_contracts` / `RouteResolutionError.public_detail()` 细粒度诊断透传；当模型的所有候选供应均因材料模态不兼容被拒时，自动合并候选允许模态的并集生成明确中文错误提示。
   - [`app/materials/ingress.py`](app/materials/ingress.py)、[`app/api_v2/router.py`](app/api_v2/router.py)：在 `POST /v2/materials` 仅对 `purpose="inference_input"` 增加落库/远端拉取前（Pre-Fetch / Pre-Storage）模态前置校验，`purpose="archive"` 保持模型无关；不支持的文件直接以 HTTP `409` 返回中文提示并免去无谓的字节传输与落库成本。
   - [`app/protocol_adapters/profiles/chat_completions.py`](app/protocol_adapters/profiles/chat_completions.py)、[`app/protocol_adapters/profiles/claude_messages.py`](app/protocol_adapters/profiles/claude_messages.py)：适配器层 Fail-Closed 兜底校验统一改为清晰中文提示。
2. **仅失败时打印完整 Supabase 结构化诊断日志**：
   - [`app/supabase.py`](app/supabase.py)：增强 `SupabaseError`（携带无敏感参数 `_sanitize_url` 净化 URL、`request_id`/`cf-ray`、`retry_after`、`attempt_history` 及默认 `(HTTP status): body_excerpt` 摘要，同时完整保留 `raw_body` 供 `RawErrorRecorder` 使用）与 `diagnostic_fields()` / `supabase_failure_fields()`，成功与重试自愈路径保持完全零额外日志。
   - [`app/materials/ingress.py`](app/materials/ingress.py)、[`app/api_v2/router.py`](app/api_v2/router.py)、[`app/execution_plane/schedulers/common.py`](app/execution_plane/schedulers/common.py)：仅在最终失败时输出一次完整 `supabase_*` 结构化诊断字段，并将 `MaterialIngressError` 客户端 `4xx` 降为 `WARNING`、避免同一次 HTTP 请求重复打印长堆栈。
3. **`SupabaseBackend.storage_put` 幂等瞬态重试机制**：
   - [`app/supabase.py`](app/supabase.py)、[`app/config.py`](app/config.py)：在 `storage_put(..., upsert=True)` 场景下对瞬态错误（HTTP `408`/`429`/`5xx`、`httpx.TimeoutException`、`httpx.TransportError`）执行有界指数 Equal-Jitter 退避重试（默认最多 3 次，遵守合法数值型 `Retry-After` 上限）；当 `upsert=False` 或遇到确定性 `4xx`（`400/401/403/404/409/413/422`）时立即失败不重试，仅在最终仍失败时把尝试轨迹 `attempt_history` 附加到失败日志中。
4. **版本对齐与配置项补充**：
   - [`app/config.py`](app/config.py)：`RELAY_VERSION` 升至 `"10.14.0"`，新增 `supabase_storage_put_max_attempts`（默认 `3`）、`supabase_storage_put_retry_base_seconds`（默认 `0.25`）与 `supabase_storage_put_retry_max_seconds`（默认 `2.0`）；
   - [`app/control_plane/governance/workbook.py`](app/control_plane/governance/workbook.py) 与 [`app/control_plane/governance/deployment_validation.py`](app/control_plane/governance/deployment_validation.py)：编译器与静态校验版本同步升至 `10.14.0`。
