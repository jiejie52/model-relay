# Model Relay 10.16.1

## 1. 修复根因

在处理包含大量内联多模态附件的推理请求（如单次出站 JSON 体积达数十 MiB 的 `claude_messages` 等纯 `inline_data` 请求）时，存在两处影响稳定性的传输层与观测缺陷：

1. **单块整包写入导致 `upstream_write_timeout_seconds` 退化为整包总上传超时**：`httpx.ByteStream` 将整份请求体作为单个完整 `bytes` chunk 交给 [`FencedRequestStream`](app/runtime/transport_guard.py)，底层 `httpcore` 在单次 `_network_stream.write(..., timeout=120.0)` 上施加 120 秒超时。跨国链路持续推进传输但平均有效速率低于 `请求体体积 / 120s` 时，连接会被误判为 `WriteTimeout` 断流，请求跨过 `AtomicDispatchSeal` 后落入 `indeterminate` 并锁定会话。
2. **传输故障关键观测信息在清理阶段被覆盖且未在单点日志透出**：`httpcore` 在写超时异常退出时会触发 `response_closed` Trace 事件覆盖 `last_transport_event`，同时 `provider_call_failed` 未记录已写入字节数、请求体总字节数及失败传输事件，难以直接区分“0 字节阻塞”与“慢速上传中途超时”。

## 2. 修复内容

在不改变四层单向契约、不可逆派发边界（`not_sent → dispatch_started → result_stored → committed`）、`ExecutionFence` 围栏语义及外部 API 协议的前提下，完成以下修复：

1. **分片流式写入、双层超时护栏与节流围栏复核**（[`app/runtime/transport_guard.py`](app/runtime/transport_guard.py)、[`app/config.py`](app/config.py)）：
   - [`app/config.py`](app/config.py) 新增 `upstream_write_chunk_bytes`（默认 `65536` / 64 KiB）、`upstream_send_body_max_seconds`（默认 `600.0`）与 `upstream_fence_recheck_interval_seconds`（默认 `10.0`）；
   - [`FencedRequestStream`](app/runtime/transport_guard.py) 将大 `bytes` 请求体按 `upstream_write_chunk_bytes` 切分为固定大小的 `bytes` 分片写出（保持 `Content-Length` 定长语义不变，覆盖 `guard is None` 与 `guard is not None` 全部出站请求）；
   - 首片发送前与流结束后继续执行完整 `ensure_execution_allowed()` 强校验；中间分片每片检查内存态 `guard.lost.is_set()`，并按 `upstream_fence_recheck_interval_seconds` 节流复核数据库围栏；
   - 保留 `upstream_write_timeout_seconds` 作为单分片网络写停滞超时，同时增加 `upstream_send_body_max_seconds` 整包发送总时长上限护栏（超时后标记 `reason_code="request_body_send_deadline_exceeded"` 并抛出 `httpx.WriteTimeout`），防止极端慢速滴流长期占用 Worker；
   - 严格在 `yield subchunk` 返回后累加 `request_body_bytes_written` 与 `request_body_chunks_written`（同步记录 `in_flight_chunk_bytes`），确保进度统计准确。
2. **传输阶段与失败单点诊断增强**（[`app/observability/http_wire_logger.py`](app/observability/http_wire_logger.py)、[`app/runtime/controlled_invoker.py`](app/runtime/controlled_invoker.py)）：
   - [`WireLoggingAsyncTransport`](app/observability/http_wire_logger.py) 新增共享辅助函数 `request_content_length`，将推理诊断初始 `phase` 修正为 `"transport_prepare"`，并在 `trace_connection` 中单独锁定首个 `.failed` 事件为 `failed_transport_event`，不再被后续 `response_closed` 覆盖；
   - [`ControlledInvoker`](app/runtime/controlled_invoker.py) 抽取 `_transport_failure_diagnostics` 并在 `provider_call_failed` 与 `provider_call_cancelled` 单点失败日志中透出 `transport_phase`、`reason_code`、`request_body_bytes`、`request_body_bytes_written`、`request_body_chunks_written`、`in_flight_chunk_bytes`、`response_headers_received`、`tcp_connect_completed`、`tls_handshake_completed`、`failed_transport_event` 与 `last_transport_event`（正常成功路径零额外日志）。
3. **版本对齐**：
   - [`app/config.py`](app/config.py)：`RELAY_VERSION` 升至 `"10.16.1"`；
   - [`app/control_plane/governance/workbook.py`](app/control_plane/governance/workbook.py)：`COMPILER_VERSION` 升至 `"relay-excel/10.16.1"`；
   - [`app/control_plane/governance/deployment_validation.py`](app/control_plane/governance/deployment_validation.py)：`VALIDATOR_VERSION` 与 `GEMINI_INTERACTIONS_VALIDATOR_VERSION` 升至 `10.16.1`。

## 3. 部署说明

1. 无需新增数据库迁移（继续沿用既有 `001`—`021` SQL 基线）。
2. API 与 Worker 同步更新至 `10.16.1`；所有新增运行参数均带安全默认值，无须额外强制环境变量即可生效。
