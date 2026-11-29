# Model Relay 10.11.0

## 安装顺序

1. 在应用数据库执行 `sql/021_gemini_interactions_completion_evidence.sql`。这是 020 之后的前向迁移，更新 v91 封存和提交函数。新锚点的完成证据版本随历史原子写入现有 `metadata`。
2. 更新 API 与 Worker，保留历史控制面快照，待旧执行器退出受影响的执行池再开放新合同。已有 `result_stored` 只恢复提交，完成证据从归档原始响应取得。旧锚点未带完成证据时退出新请求的候选，回退或重开由冻结策略裁决。
3. 用目标 Gemini 供应验收 `store=true` 与 `store=false` 的纯文本和混合材料首轮、即时续接、多轮增量及全量重放，再扩大新会话流量。

## 执行合同

- 已完成的 Interactions 响应通过原生步骤、业务输出和冻结合同后才提交。缺完成证据的派发进入 `indeterminate`。明确失败或本轮校验失败不推进历史。锚点需要上游提供合法的新 ID。
- 随包工作簿为新 Gemini Interactions 配置签发 `compact_current_turn`。只发当轮内容时，两个 `store` 值使用同一单轮组装。携带历史时使用有序 Step。旧快照按其已冻结的输入布局重放。
- Gemini Native 签名按原生位置核验。累计会话的新 `explicit` 轮次默认由同连接 Interactions 无留存路径执行。供应通过跨协议实测后，可在其声明式协议配置的 `continuation.native_thought_replay_models` 登记已验证的具体上游模型名，再使用 Native 伴生路径。没有无损映射的历史在派发前拒绝。
