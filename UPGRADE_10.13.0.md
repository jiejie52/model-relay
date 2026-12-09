# Model Relay 10.13.0

## 升级概览

10.13.0 不涉及数据库迁移（继续沿用既有 SQL 基线）。本次升级在不改变既有四层单向契约与 Architecture Invariants 的前提下，增强 `ChatCompletionsV2Adapter` 的多模态图片投影能力、开放 DeepSeek Flash 系列图片输入，并修正会话准入阶段客户端材料错误被笼统遮蔽的问题：

1. **增强 `ChatCompletionsV2Adapter` 支持 `image/*` 多模态输入（[`app/protocol_adapters/profiles/chat_completions.py`](app/protocol_adapters/profiles/chat_completions.py)）**：
   - 继续严格只读消费 `SealedDispatchBundle` 中已冻结的 `material_bindings` 与 `content_sha256` 校验字节；
   - 当请求包含 `image/*` 材料且冻结的 `capability_contract.input_modalities` 授权 `"image"` 时，按 `material_ids` 原顺序将 `user_message["content"]` 组装为 OpenAI Chat Completions 多模态数组（文本材料保留来源标记投影为 `{"type": "text", ...}`，`image/*` 材料编码为 `{"type": "image_url", "image_url": {"url": "data:<mime>;base64,<b64>"}}`，末尾附加用户输入 `{"type": "text", "text": query}`）；
   - 未包含图片材料时，`user_message["content"]` 仍保持原有纯字符串形态不变；
   - 若冻结能力合同未授权 `"image"`（例如纯文本模型 `deepseek-v4-pro`），适配层按 Fail-Closed 继续拦截（`MATERIAL_MODALITY_UNSUPPORTED` / `MATERIAL_REPRESENTATION_UNSUPPORTED`）。

2. **开放 DeepSeek Flash 图片模态配置（[`config/model_management_v2.xlsx`](config/model_management_v2.xlsx)）**：
   - 将《能力合同》第 16 行 `cap-deepseek-flash`、`模型清单`第 65 行 `deepseek-v4.1-flash-1017` 与第 27 行 `deepseek-flash` 的`输入类型`从`文本`更新为`文本、图片`；
   - `deepseek-v4-pro` 与 `cap-deepseek-v4-pro` 保持`文本`不变。

3. **透传客户端材料准入失败错误码（[`app/execution_plane/route_resolver.py`](app/execution_plane/route_resolver.py)）**：
   - 在 `RouteResolver._no_eligible_candidate_error()` 中，当所有候选供应均因 `admission_ineligible` 被拒且原因为客户端可操作错误（`MATERIAL_MODALITY_UNSUPPORTED`、`MATERIAL_NOT_USABLE`、`MATERIAL_UNREACHABLE_FOR_SCOPE`）时，直接透传对应错误码及明确描述，并在 `route_resolution_failed` 日志中归类为 `failure_class="client"`，不再被通用 `ROUTE_ADMISSION_DENIED` 掩盖。

4. **版本对齐**：
   - [`app/config.py`](app/config.py)：`RELAY_VERSION` 升至 `"10.13.0"`；
   - [`app/control_plane/governance/workbook.py`](app/control_plane/governance/workbook.py)：`COMPILER_VERSION` 升至 `"relay-excel/10.13.0"`；
   - [`app/control_plane/governance/deployment_validation.py`](app/control_plane/governance/deployment_validation.py)：`VALIDATOR_VERSION` 与 `GEMINI_INTERACTIONS_VALIDATOR_VERSION` 升至 `10.13.0`。

## 部署检查

1. API 与 Worker 同步升级至 `10.13.0`（日志与 `/health` 版本应为 `10.13.0`），确保 `DEEPSEEK_API_KEY` 已注入。
2. 新建使用 `deepseek-v4.1-flash-1017` 且携带 `image/png` 等图片材料的会话时，可通过 `POST /v2/sessions` 准入并由 Worker 发送多模态请求至 `https://api.deepseek.com/v1/chat/completions`。
