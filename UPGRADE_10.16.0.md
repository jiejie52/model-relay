# Model Relay 10.16.0

## 1. 升级说明

10.16.0 不涉及数据库迁移（继续沿用既有 SQL 基线）与外部 API 协议变更。本次升级属于处理方式增强与纠正版本（YY），在不破坏四层单向契约、零渠道硬编码、不可逆派发边界（`not_sent → dispatch_started → result_stored → committed`）以及原始响应/历史无损归档的前提下，纠正 Responses 协议完成态判定与最终可见答复提取方式：

1. **按纯协议结构与 frozen `tools` 授权精确判定 `pending_client_tool`**（[`app/protocol_adapters/wire_projection/responses_wire.py`](app/protocol_adapters/wire_projection/responses_wire.py)）：
   - 新增 `extract_responses_request_tools(snapshot, payload=...)`、`responses_output_types(data)` 与 `describe_responses_outcome_failure(data, outcome)`，升级 `observe_responses_outcome(data, *, request_tools=None)`（保持既有返回字段兼容，不引入任何渠道/模型/`call_id` 前缀硬编码）：
     - `function_call` 若无同非空 `call_id` 的 `function_call_output` 配对，判为 `pending_client_tool=True`（Fail-Closed）；
     - `mcp_approval_request` 若无匹配 `id`（回退 `call_id`）的 `mcp_approval_response.approval_request_id` 配对，判为 `pending_client_tool=True`；
     - `custom_tool_call` 在无同 `call_id` 的 `custom_tool_call_output` 配对时：仅当 `request_tools` 已知（或响应体显式回显列表型 `data["tools"]`；否则 Fail-Closed）、请求未声明对应客户端 `type=="custom"` 工具、当前项 `status in {None, "completed"}`、且 `output` 中位于该项之后存在非 `commentary` 的已完成助手业务输出（`output_text`、`text` 或 `refusal`）时，才判定为上游服务端已完成工具调用（`pending_client_tool=False`）；否则严格 Fail-Closed。
2. **统一四处调用方口径、前置拦截与结构化诊断透出**：
   - [`app/protocol_adapters/profiles/openai_compatible.py`](app/protocol_adapters/profiles/openai_compatible.py)：`OpenAICompatibleResponsesProvider.execute` 传入 `extract_responses_request_tools(request_snapshot, payload=payload)`，并在 `strict_completion`（存在 `response_completion_contract` 或 `payload["store"]` 为真）下同步校验 `pending_client_tool`；违约时在 `execute()` 即以 `ProviderHTTPError`（`RESPONSES_COMPLETION_CONTRACT_VIOLATION`，`unknown_completion=False`）拦截，保留 `raw-response.json`（`provider_success_object_id`）并使 `raw-error.bin` / `error.body_text` 直接保留上游原始 JSON，同时将 `reason_code` 与结构化 `responses_outcome`（含 `output_types`）写入 `current_response_capture()` 诊断元数据；
   - [`app/protocol_adapters/profiles/responses_v2.py`](app/protocol_adapters/profiles/responses_v2.py)、[`app/protocol_adapters/native_evidence.py`](app/protocol_adapters/native_evidence.py)、[`app/execution_plane/result_committer.py`](app/execution_plane/result_committer.py)：统一使用 `extract_responses_request_tools` 传入 `observe_responses_outcome`；`native_evidence._responses_facts` 同步阻断 `pending_client_tool=True` 的原生约束授信；`ResultCommitter.finalize` 改为按 `effective_protocol == "responses"` 校验并保留恢复路径（`recover_and_commit`）防御门禁与结构化错误摘要。
3. **Responses 最终可见答复三层提取策略**（[`app/protocol_adapters/wire_projection/responses_wire.py`](app/protocol_adapters/wire_projection/responses_wire.py)、[`app/protocol_adapters/profiles/openai_compatible.py`](app/protocol_adapters/profiles/openai_compatible.py)）：
   - `extract_responses_visible_text`（由 `OpenAICompatibleResponsesProvider.extract_visible_text` 委托调用）仅读取合法助手消息（`type in {None, "message"}` 且 `role in {None, "assistant"}`，或顶层 `type=="output_text"`），避开 `reasoning` 等非消息项的 `content[*].text`；
   - 按 `phase == "final_answer"` → 排除 `phase == "commentary"` → 当 `output` 含工具调用且最后一个工具调用之后存在非空助手文本时仅提取最后工具之后的答复（屏蔽工具前过渡播报，若工具后为 `refusal` 亦不回退泄露工具前文本）的三层顺序提取 `result.text`，缺省消息项时再回退顶层 `data["output_text"]`；`raw-response.json`、`response-output.json` 与 `transport_history.response_output` 继续保持 100% 原始无损归档。
4. **版本对齐**：
   - [`app/config.py`](app/config.py)：`RELAY_VERSION` 升至 `"10.16.0"`；
   - [`app/control_plane/governance/workbook.py`](app/control_plane/governance/workbook.py)：`COMPILER_VERSION` 升至 `"relay-excel/10.16.0"`；
   - [`app/control_plane/governance/deployment_validation.py`](app/control_plane/governance/deployment_validation.py)：`VALIDATOR_VERSION` 与 `GEMINI_INTERACTIONS_VALIDATOR_VERSION` 升至 `10.16.0`。
