# Model Relay 10.12.0

## 升级概览

10.12.0 不涉及数据库迁移（沿用 `021_gemini_interactions_completion_evidence.sql`）。重点完成配置治理精简、协议与渠道解耦，并接入 xAI 官方 Grok 渠道：

1. **移除冗余配置页**：彻底删除工作簿中的 `环境映射` 和 `供应配置` 页。`渠道优先级` 直接使用 `部署ID`（精确部署 ID 或 `*`）并声明 `协议ID`、`合同ID` 及可选续接/供应组配额字段。
2. **方案 A（按活跃提供方自动整组接管）**：`模型清单` 中某提供方只要存在任意 `申请发布` 或 `暂停` 模型，系统即自动停用该提供方的全部内置旧通配种子（彻底屏蔽 `gemini-*` / `grok-*` 旧通配泄漏），并将其全部模型纳入受控接管。
3. **协议与渠道解耦**：
   - `连接配置` 移除 `连接ID` 与 `协议族`，以唯一 `渠道名称` 作为业务键，可按鉴权方式复用至多种协议，仅声明端点、账号/区域、鉴权方式、凭据引用与 `上游续接留存`。
   - `协议配置` 仅保留纯协议语义（`协议ID`、`协议族`、可选 `续接指令布局`、`托管工具`、`要求原生约束证据`）；移除 `允许主机`、`亲和启用/头/模板`、`证据来源`、`预期计费层级` 与 `网关响应头映射` 等冗余渠道配置列，运行时依据连接/协议身份自动推导。
   - 解锁 `responses` 协议的一手原生 payload 证据（`first_party_native_payload` + `official_direct`），并与 `responses-root-system` / `responses` 配合消除 `api.x.ai` 硬编码。
4. **官方 Grok 接入（`grok-4.7`、`grok-4.6`、`grok-4.5`）**：
   - 顺位 1：`xAI 官方`（`XAI_API_KEY`、`https://api.x.ai/v1`、`responses-root-system`、`上游续接留存=允许`，开启 `store=true` + `previous_response_id` 树状续接），`不可用时=尝试下一顺位`。
   - 顺位 2：`AIHubMix`（`AIHUBMIX_API_KEY`、`https://aihubmix.com/v1`、`responses`、`上游续接留存=禁止`），作为无状态备选。

## 部署检查

1. 在 API 与 Worker 进程环境注入 `XAI_API_KEY`（与现有 `GOOGLE_GEMINI_API_KEY`、`AIHUBMIX_API_KEY` 并列；若暂未注入 `XAI_API_KEY`，新会话自动回退至顺位 2 `AIHubMix`）。
2. 如需通过 `validate` CLI 离线校验证明新工作簿，确认工作簿中已移除 `环境映射`、`供应配置` 页且 `渠道优先级` 中的 `部署ID` 与目标 `DEPLOYMENT_ID` 匹配。
