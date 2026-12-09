# Model Relay 10.13.1

## 1. 升级说明

10.13.1 不涉及数据库迁移（继续沿用既有 SQL 基线）。本次升级作为 10.13.0 的配置与多模态能力缺陷修复（ZZ），对照各模型官网能力并对齐架构不变量 `能力合同声明 ∩ 协议映射实现 ∩ 运行时适配器能力`，修复以下问题：

1. **增强 `ClaudeMessagesV2Adapter` 视频模态投影与 Fail-Closed 校验**（[`app/protocol_adapters/profiles/claude_messages.py`](app/protocol_adapters/profiles/claude_messages.py)）：
   - 在 `_user_content` 中新增 `video/*` 投影支持（按 MiniMax Anthropic 兼容格式生成 `{"type": "video", "source": {"type": "base64", "media_type": mime, "data": ...}}`）；
   - 通过 `_allowed_modalities` 显式读取 `capability_contract["input_modalities"]`，对 `text`、`image`、`document`、`video` 均执行 Fail-Closed 准入防护，未声明对应模态的合同在适配器层直接阻断（`MATERIAL_MODALITY_UNSUPPORTED`）。
   - 说明：MiniMax Anthropic 兼容端点（`api.minimaxi.com/anthropic`）对 base64 PDF（`type: "document"`）与 base64 视频（`type: "video"`）及 xAI `api.x.ai` inline `file_data`（base64 PDF）的实际线上兼容性需在部署后通过线上请求实测确认。
2. **全量校对并修正工作簿 12 份 `能力合同`、生效 `模型清单` 与 `思考映射清单`**（[`config/model_management_v2.xlsx`](config/model_management_v2.xlsx)）：
   - **MiniMax-M4 (`cap-minimax-m4`)**：`输入类型` 开放为 `文本、图片、文件、视频`；`最高温度` 由误填的 `2` 修正为符合 Anthropic 规范的 `1`。
   - **Gemini 6 项合同与模型（`3.6-flash` / `4-argon` / `3.8-flash` / `3.5-flash-lite` / `3.1-flash-lite` / `3.1-pro-preview`）**：`输入类型` 全部补全为 5 模态 `文本、图片、文件、音频、视频`；`3.8-flash`、`3.5-flash-lite`、`3.1-flash-lite`、`3.1-pro-preview` 的 `最大输出Token`（及 `模型清单` 目标上限）统一修正为官网的 `65536`（`4-argon` 保持非流式直连上限 `32768`）；并在 `思考映射清单` 中恢复上述 4 个模型的原生 `thinking_level`（`low/medium/high`，`XHIGH/MAX` 收敛至 `high`）。
   - **Grok 3 项（`grok-4.7` / `grok-4.6` / `grok-4.5`）**：同步补齐 `模型清单` 缺失的 `文件` 模态（`文本、图片、文件`）；`最大输出Token` 提高至 `128000`；补齐 `cap-grok-4.7` 缺失的温度范围（`0~2`）与 TopP 范围（`0~1`）。
   - **DeepSeek 2 项（`deepseek-v4-pro` / `deepseek-flash`）**：保持准确模态（Pro 仅 `文本`、Flash `文本、图片`），将 `最大输出Token` 提升至 `131072`（对齐 `reasoning_effort=max` 官方默认上限）。
3. **版本对齐**：
   - [`app/config.py`](app/config.py)：`RELAY_VERSION` 升至 `"10.13.1"`；
   - [`app/control_plane/governance/workbook.py`](app/control_plane/governance/workbook.py)：`COMPILER_VERSION` 升至 `"relay-excel/10.13.1"`；
   - [`app/control_plane/governance/deployment_validation.py`](app/control_plane/governance/deployment_validation.py)：`VALIDATOR_VERSION` 与 `GEMINI_INTERACTIONS_VALIDATOR_VERSION` 升至 `10.13.1`。
