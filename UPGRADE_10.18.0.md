# Model Relay 10.18.0 升级说明

## 背景与定位
- **版本号**：`10.18.0`（Compiler: `relay-excel/10.18.0`，Static Contract Validator: `static-contract/10.18.0`，Gemini Interactions Validator: `static-contract/gemini-interactions/10.18.0`）
- **升级目标**：围绕 **冷启动黑洞治理（P0）**、**Worker 在途待机窗口修正与唤醒健壮性（P1）** 与 **长推理期可观测及 Claude Messages 内部流式聚合闭环（P2）** 进行架构演进，严格保持四层单向依赖及核心执行不变量不变。

## 改造内容

### 1. P0：冷启动快照聚合与幂等持久化（`app/control_plane/auto_workbook.py`、`app/config.py`）
- **单包极速聚合加载**：新增 `_try_load_retained_bundle`（基于 `retained_bundle.json` 与 `snapshots/*.json` 排序清单的 SHA-256 校验）；命中时仅通过极少量存储读取完成全部历史快照加载，损坏或不匹配时自动回退并行扫描 `_load_retained_snapshots` 并自我修复重建清单。
- **并发回退扫描与去重**：使用受控并发（`configuration_snapshot_fetch_concurrency=8`）拉取历史快照，并通过 `_plane_registration_signature` 与 `_dedupe_retained_planes` 折叠产生完全相同运行时注册特征的重复历史控制面。
- **幂等跳过与启动可观测**：若活跃快照对象 `snapshots/<sha>.json` 已存在于存储中，跳过冗余的 `storage_put` 上传；启动配置报告新增 `snapshot_load_mode` 与 `snapshot_count`。

### 2. P1：Worker 在途待机窗口修正与唤醒退避重试（`app/execution_plane/schedulers/worker_daemon.py`、`app/api.py`、`app/config.py`）
- **分级宽限与温暖会话守卫**：
  - 将 `worker_api_activity_grace_seconds` 从 `5.0` 秒提升至 `30.0` 秒（上限 `600.0` 秒）。
  - 新增任务结束后的 `worker_post_job_grace_seconds=30.0` 宽限延伸，避免连续步骤衔接期立即退入静默待机。
  - 在进入 `_wait_quiescent()` 前增加有界节流检查 `_has_warm_session_activity()`：针对近期活跃会话（`worker_session_warm_hold_seconds=300.0`，`history_version=0` 新建会话或 `active_request_id` 非空会话）暂缓待机；使用 `worker_warm_check_interval_seconds=15.0` 节流缓存并保持数据库查询异常 Fail-Soft。
- **唤醒通知重试加固**：将 `WorkerWakeNotifier._send` 升级为 3 次退避重试（重试间隔 `0.5s`、`1.5s`），降低冷启动或瞬时 `502`/建连抖动导致的唤醒丢失率。

### 3. P2：长推理可观测、内部 SSE 流式聚合与推理凭证补齐（`app/runtime/controlled_invoker.py`、`app/protocol_adapters/wire_projection/http_wire.py`、`app/protocol_adapters/profiles/claude_messages.py`、`app/protocol_adapters/thinking_evidence.py`、`app/config.py`）
- **长调用进度心跳与有界读超时**：
  - `ControlledInvoker` 新增定时 `provider_call_progress` 进度日志任务（间隔 `provider_progress_log_interval_seconds=30.0`），短耗时调用零额外日志。
  - 废除无限读阻塞（`read=None`），按模式区分 `upstream_stream_idle_timeout_seconds=180.0`（SSE 空闲帧超时）与 `upstream_read_timeout_seconds=900.0`（非流式单响应超时）。
- **Claude Messages 内部透明流式接收**：
  - 新增 `claude_messages_internal_streaming=True`：在 `ClaudeMessagesV2Adapter` 内部自动注入 `"stream": True` 并经由 `post_json_and_read_claude_sse` 与 `ClaudeSSEAggregator`（`read_claude_sse_response`、`_dispatch_sse_block`、`_record_stream_interruption`）逐事件聚合还原完整非流式响应体，同时保留对 `application/json` 响应的自动兼容回退，且不改变对外非流式响应契约与 `user_message` 落库完整性校验。
  - SSE 聚合采用 Fail-Closed 语义：必须收到 `message_stop` 终止帧才判定流结束；遇 `event: error` 直接抛出 `ProviderHTTPError(502)`；传输中断诊断结构同步记录 `stream_events_received`。
- **推理凭证提取补全**：`thinking_evidence.py` 增加对 `output_tokens_details.thinking_tokens` 及顶层 `usage.thinking_tokens` 的回退提取支持。

## 变更文件清单
- `app/config.py`
- `app/control_plane/governance/workbook.py`
- `app/control_plane/governance/deployment_validation.py`
- `app/control_plane/auto_workbook.py`
- `app/execution_plane/schedulers/worker_daemon.py`
- `app/api.py`
- `app/runtime/controlled_invoker.py`
- `app/protocol_adapters/wire_projection/http_wire.py`
- `app/protocol_adapters/profiles/claude_messages.py`
- `app/protocol_adapters/thinking_evidence.py`
- `UPGRADE_10.18.0.md`

## 部署与配置说明
- **数据库迁移**：本次升级**无新增 SQL Schema 变更**。
- **核心配置项（`Settings` 默认值均已安全开启，支持环境变量覆盖）**：
  - `configuration_snapshot_fetch_concurrency`（默认 `8`）
  - `configuration_retained_bundle_enabled`（默认 `True`）
  - `worker_api_activity_grace_seconds`（默认 `30.0`）
  - `worker_post_job_grace_seconds`（默认 `30.0`）
  - `worker_session_warm_hold_seconds`（默认 `300.0`）
  - `worker_warm_check_interval_seconds`（默认 `15.0`）
  - `upstream_read_timeout_seconds`（默认 `900.0`）
  - `upstream_stream_idle_timeout_seconds`（默认 `180.0`）
  - `claude_messages_internal_streaming`（默认 `True`）
  - `provider_progress_log_interval_seconds`（默认 `30.0`）
- **部署检查建议**：发布至 Railway API / Worker 后，建议结合真实上游（如 `api.minimaxi.com`）核验冷启动日志中的 `snapshot_load_mode`、空载/温暖会话下的 Worker 待机延迟与 SSE 长推理完整收敛行为。
