# Model Relay 11.0.0 — Dify 调用与集成指南

本文档面向需要在 **Dify 工作流**（HTTP 请求节点 / Code 代码节点）中接入 **Model Relay `11.0.0`** 的研发与工作流编排人员。文档覆盖两条核心能力链路的完整接口契约、参数规范、典型编排范式与排错手册：

1. **材料数据面（Material Data Plane）**：彻底解决 Dify 节点变量超过 `400000` 字符报 `The length of output variable all_packets_json must be less than 400000 characters` 的上限问题，并消除 `.docx` 衍生图片/图表先回传 Dify 再二次上传的耗时折返。
2. **模型执行面（Execution Plane / `material-placement/3`）**：支持直接消费物化后的**有序多模态复合序列**（`multimodal_sequence`）或**纯文本分片**（`materialized_text`），同时保证存量 `parse_mode="none"` 与旧版接口 **零破坏平滑兼容**。

---

## 一、核心架构变化：Dify 与 Relay 的职责分工

| 阶段 | 旧模式（Dify 侧解析 + 全文中转） | 新模式（Relay 数据面 + 轻量配方） |
| :--- | :--- | :--- |
| **文档解析** | Dify 插件解包 DOCX/图表并把全部 IR/正文拼接为 `all_packets_json` | Dify 直接把原始 `.docx`/`.pdf`/`.md`/`.txt` 上传给 `POST /v2/materials`（`parse_mode=structured_ir`），Relay 在独立进程池完成结构化解析、图表渲染与 IR 落盘 |
| **衍生视觉处理** | Dify 提取图片后暂存并反复中转上传到各个模型渠道 | Relay 解析时自动提取图片并将 chart XML 渲染为 PNG，直接托管为 `derived_visual` 子材料，通过 `relay_material_lineage` 关联母源文档 |
| **上下文裁剪** | Dify 持有巨大文本 JSON 易触发 40 万字符限制与内存/超时报错 | Dify 只拉取不含正文内容的轻量索引 `manifest`（或按需调 `scan` / `slice`），在节点间仅传递 `material_id` 与结构索引 |
| **多模型复用与拼装** | A/B/C 每个模型节点重复拼包、重复上传图片 | Dify 用 `POST /v2/materials/materialize` 提交一次 `relay-recipe/1` 配方即可产出确定的 `mat_seq_*` / `mat_txt_*`，A/B/C 多个 Session 直接共享同一份物化 `material_id` |

---

## 二、全局调用约定与“Header vs Body”易错点

### 2.1 认证与隔离字段

- **鉴权 Header（全部 `/v2/*` 与 `/v1/dify/relay` 必填）**：
  - `Authorization: Bearer <RELAY_API_TOKEN>`
- **租户与会话边界标识**：
  - `tenant_id`（Header 名为 `X-Tenant-Id`）
  - `conversation_hash`（Header 名为 `X-Conversation-Hash`）
  - 这两个字段共同构成资源隔离键，请确保同一工作流链路的全部步骤（上传源文档 -> 查清单 -> 物化 -> 建 Session -> 发请求 -> 查结果）传入**完全一致**的 `tenant_id` 与 `conversation_hash`。
- **幂等键 Header（创建与提交类 POST 必填）**：
  - `Idempotency-Key: <deterministic-key>`
  - 强烈建议由 `workflow_run_id + node_id + 文档或配方的 sha256` 稳定生成，避免 Dify 重试造成重复解析或重复推理计费。

### 2.2 各端点身份字段位置速查表（必看）

不同端点读取 `tenant_id` / `conversation_hash` 的位置（Header 还是 Body）在校验逻辑中有所区分。为避免在 Dify 中遗漏导致 `400` / `422`，**建议对所有请求统一同时挂载 `Authorization`、`X-Tenant-Id`、`X-Conversation-Hash` 三个 Header**，并在下表标记“Body 必填”的接口中同样写入 Body：

| 端点 | HTTP 方法 | `Idempotency-Key` Header | `X-Tenant-Id` & `X-Conversation-Hash` Header | Body 中是否需携带 `tenant_id` & `conversation_hash` |
| :--- | :---: | :---: | :---: | :---: |
| `/v2/materials` | `POST` | **必填** | 可选 | **必填**（Multipart Form 字段或 JSON 字段） |
| `/v2/materials/tasks/{task_id}` | `GET` | 否 | **必填** | — |
| `/v2/materials/{material_id}` | `GET` | 否 | **必填** | — |
| `/v2/materials/{material_id}/manifest` | `GET` | 否 | **必填** | — |
| `/v2/materials/{material_id}/slice` | `POST` | 否 | **必填** | 可选（不填则自动回落取 Header） |
| `/v2/materials/scan` | `POST` | 否 | 不检查 | **必填**（JSON 字段） |
| `/v2/materials/materialize` | `POST` | 否（内置按 `recipe_sha256` 去重） | 不检查 | **必填**（JSON 字段） |
| `/v2/sessions` | `POST` | **必填** | 不检查 | **必填**（JSON 字段） |
| `/v2/sessions/{session_id}` | `GET` | 否 | **必填** | — |
| `/v2/sessions/{session_id}/requests` | `POST` | **必填** | **必填** | 不含该字段（归属由 Session 与 Header 校验） |
| `/v2/sessions/{session_id}/requests/{request_id}` | `GET` | 否 | **必填** | — |
| `/v2/sessions/{session_id}/requests/{request_id}/result` | `GET` | 否 | **必填** | — |
| `/v2/sessions/{session_id}/requests/{request_id}/error/raw` | `GET` | 否 | **必填** | — |
| `/v2/sessions/{session_id}/requests/{request_id}/cancel` | `POST` | 否 | **必填** | — |
| `/v1/dify/relay` (`execution_contract="v2"`) | `POST` | **`operation="execute"` 必填** | **必填** | 遵循内置 `session` / `request` 结构 |

---

## 三、端到端标准调用流程（五步编排）

```text
[Step 1] 源文档入站 + 结构化解析
   POST /v2/materials (parse_mode="structured_ir", purpose="source_document")
     ├── parse_execution="sync" (仅 <=2 MiB 小文件，<=15s 直接返回 parse_status="ready")
     └── parse_execution="async" (大文件/批量推荐) -> 返回 parse_task_id
            │
            ▼ [Step 2] 若为 queued/running，轮询至 succeeded
   GET /v2/materials/tasks/{parse_task_id}
            │
            ▼ [Step 3] 拉取轻量目录索引 & 按需检索裁剪（不含全文正文）
   GET  /v2/materials/{material_id}/manifest
   POST /v2/materials/scan               (可选：正则定位命中单元)
   POST /v2/materials/{material_id}/slice (可选：按 unit/section 抽小段正文)
            │
            ▼ [Step 4] 按配方物化拼装（原序图文序列 或 纯文本分片）
   POST /v2/materials/materialize (schema_version="relay-recipe/1")
     -> 返回 parts[]，每个分片自带 mat_seq_* (multimodal_sequence) 或 mat_txt_* (materialized_text)
            │
            ▼ [Step 5] 新建 Session 并共享分片并发推理
   POST /v2/sessions                      (自动冻结 material-placement/3)
   POST /v2/sessions/{session_id}/requests (material_ids 传入物化分片 ID)
   GET  /v2/sessions/{session_id}/requests/{request_id}/result (202 等待 -> 200 终态)
```

---

## 四、分接口调用规范与请求/响应示例

### 4.1 源文档入站与解析：`POST /v2/materials`

#### 支持的源文档格式与解析器

Relay 根据文件名扩展名或 MIME 类型选择内置解析器（详见 [parsing/base.py](file:///e:/Visual Studio Code/model-relay/app/materials/data_plane/parsing/base.py)）：

- **DOCX（`docx-ir/1.3`）**：`.docx` / `application/vnd.openxmlformats-officedocument.wordprocessingml.document`。按阅读原序解析段落、标题层级、页眉页脚、脚注/尾注、表格（结构化摘要 + Markdown）、公式、嵌入式图片与 `word/charts/*.xml`（Matplotlib 离屏渲染为 PNG，内置 Zip 炸弹 / 加密 / 路径穿越校验）。
- **PDF（`pdf-ir/1.0`）**：`.pdf` / `application/pdf`。逐页提取文本层，每页生成独立 Unit 与 Section（如遇纯扫描图片页无文本层，会在 `warnings` 记录 `PDF_PAGES_WITHOUT_TEXT_LAYER`）。
- **纯文本与结构化文本（`text-ir/1.0`）**：`.txt`、`.md`、`.markdown`、`.json`、`.csv`、`.tsv`、`.log`、`.yaml`、`.yml` 或 `text/*`。自动尝试 `utf-8-sig` / `utf-8` / `gb18030` 解码，Markdown 自动识别 `#`~`######` 标题构建 `outline`。

#### 关键参数说明

- **`parse_mode`**：
  - `"none"`（默认值）：保持存量直传推理材料行为，此时若 `purpose="inference_input"` 则**必须指定 `model`**。
  - `"structured_ir"`：开启数据面源文档解析模式。**模型无关——此时无需也不应绑定单模型 `model`**；若传入 JSON 未显式修改 `purpose`，服务端会自动将其归一化为 `purpose="source_document"`，仅做 Relay 对象库托管与 IR 解析，不对原始文件触发单模型模态校验与 Provider Files 提前上传。
- **`parse_execution`**：
  - `"async"`（默认，也是大文档/多图表/批量任务推荐模式）：立即写入 `relay_materials` 并入队 `relay_material_tasks`，快速返回 HTTP `201`，响应中的 `parse_status="queued"` 与 `parse_task_id`。
  - `"sync"`：仅当源文档**严格 `<= 2 MiB`**（`MATERIAL_PARSE_SYNC_MAX_BYTES=2097152`）且预期能在 **`15s`**（`MATERIAL_PARSE_SYNC_TIMEOUT_SECONDS=15.0`）内完成时使用。超过大小上限直接报 `413 MATERIAL_SYNC_PARSE_SIZE_EXCEEDED`；超过 15s 严格 Fail-Closed 返回 `504 MATERIAL_PARSE_SYNC_TIMEOUT`（若后台实际已于临界点完成，以同一 `Idempotency-Key` 重试或查状态可收敛为 `ready`）。
- **`parse_options`（可选 JSON 对象，multipart 下需序列化为 JSON 字符串）**：
  - `chart_dpi`（DOCX 图表分辨率，限 `[72, 300]`，默认 `150`）
  - `max_visuals_per_source`（单文档衍生视觉数上限，默认 `64`）
  - `max_zip_ratio`（DOCX 解压安全比上限，默认 `100.0`）
  - `max_uncompressed_bytes`（DOCX 解压总字节上限，默认 `268435456` / 256 MiB）
  - `text_unit_target_chars`（纯文本切片目标字符数，限 `[500, 32000]`，默认 `4000`）

#### 请求示例 A：`multipart/form-data`（推荐直接传 Dify 文件流）

```bash
curl -X POST "https://<relay-host>/v2/materials" \
  -H "Authorization: Bearer $RELAY_API_TOKEN" \
  -H "Idempotency-Key: wf_run_001:upload:doc_ans_1" \
  -F "tenant_id=tenant_demo" \
  -F "conversation_hash=conv_eval_9981" \
  -F "parse_mode=structured_ir" \
  -F "parse_execution=async" \
  -F "purpose=source_document" \
  -F 'parse_options={"chart_dpi":150}' \
  -F "file=@答案1_N.docx"
```

#### 请求示例 B：`application/json`（通过 Dify 可下载的 `source_url` 或 `content_base64` 提交，二选一）

```json
{
  "tenant_id": "tenant_demo",
  "conversation_hash": "conv_eval_9981",
  "filename": "答案1_N.docx",
  "content_type": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
  "source_url": "https://dify.internal/files/xxx/download?timestamp=...",
  "purpose": "source_document",
  "parse_mode": "structured_ir",
  "parse_execution": "async",
  "parse_options": {
    "chart_dpi": 150
  }
}
```

#### 响应示例（`201 Created`）

```json
{
  "schema_version": "relay-material/2.2",
  "material_id": "mat_3a81f0...",
  "status": "ready",
  "filename": "答案1_N.docx",
  "content_type": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
  "size": 1842310,
  "size_bytes": 1842310,
  "sha256": "e3b0c442...",
  "provider": null,
  "model": null,
  "purpose": "source_document",
  "route_revision": null,
  "durability": "relay_backed",
  "ready_for": {
    "inference": false,
    "recover": true
  },
  "material_kind": "source_document",
  "parse_mode": "structured_ir",
  "parse_status": "queued",
  "parse_task_id": "9f21a1b2-...",
  "manifest_object_id": null,
  "recipe_sha256": null,
  "created_at": "2026-12-17T07:00:00+00:00"
}
```

> **注意**：`purpose="source_document"` / `material_kind="source_document"` 的源文档材料**不可直接作为 `material_ids` 送入 `/v2/sessions/{id}/requests` 推理**，否则会被 Execution Plane 直接拒绝并返回 `422 SOURCE_DOCUMENT_NOT_DIRECTLY_INFERABLE`。请务必先完成 `materialize` 物化再进入模型推理。

---

### 4.2 查询解析 / 异步物化任务状态：`GET /v2/materials/tasks/{task_id}`

当 `parse_execution="async"`（或 `POST /v2/materials/materialize` 使用 `execution_mode="async"`）时，轮询该接口直到 `status` 到达终态：

- **必填 Header**：`Authorization`、`X-Tenant-Id`、`X-Conversation-Hash`
- **任务状态 `status`**：`queued` -> `running` -> `succeeded` / `failed` / `cancelled`

```json
{
  "id": "9f21a1b2-...",
  "tenant_id": "tenant_demo",
  "conversation_hash": "conv_eval_9981",
  "task_type": "parse_source",
  "execution_pool": "material_default",
  "execution_mode": "async",
  "source_material_id": "mat_3a81f0...",
  "status": "succeeded",
  "result_summary": {
    "source_material_id": "mat_3a81f0...",
    "parser_version": "docx-ir/1.3",
    "manifest_object_id": "obj_manifest_77c1...",
    "ir_sequence_object_id": "obj_irseq_90ab...",
    "ir_structure_object_id": "obj_irstruct_44ef...",
    "stats": {
      "unit_count": 312,
      "total_chars": 195420,
      "visual_count": 6,
      "table_count": 14
    },
    "derived_visual_count": 6,
    "derived_visuals": [
      {
        "asset_id": "IMG0001",
        "material_id": "mat_vis_...",
        "object_id": "obj_vis_...",
        "content_type": "image/png",
        "sha256": "...",
        "size_bytes": 48210,
        "source_ref": "IMG0001@B00012"
      }
    ],
    "warnings": []
  },
  "error": null
}
```

> 衍生视觉子材料（`derived_visuals`）已由 Relay 在解析期自动托管完成，Dify 无需对其进行额外下载或二次上传，后续 `materialize` 会通过 `source_ref` 与血缘表自动引用它们。

---

### 4.3 获取轻量结构清单：`GET /v2/materials/{material_id}/manifest`

- **必填 Header**：`Authorization`、`X-Tenant-Id`、`X-Conversation-Hash`
- **适用时机**：`parse_status == "ready"` 后调用（未完成时 `manifest` 为 `null`）。

```json
{
  "material_id": "mat_3a81f0...",
  "material_kind": "source_document",
  "parse_mode": "structured_ir",
  "parse_status": "ready",
  "parser_version": "docx-ir/1.3",
  "parse_error": null,
  "manifest": {
    "schema_version": "relay-material-manifest/1",
    "parser_version": "docx-ir/1.3",
    "document_id": "doc_78e39c6e...",
    "source_material_id": "mat_3a81f0...",
    "ir_sequence_object_id": "obj_irseq_90ab...",
    "ir_structure_object_id": "obj_irstruct_44ef...",
    "filename": "答案1_N.docx",
    "source_sha256": "e3b0c442...",
    "stats": {
      "unit_count": 312,
      "total_chars": 195420,
      "visual_count": 6,
      "table_count": 14
    },
    "outline": [
      {
        "section_id": "SEC0001",
        "title": "一、总体技术方案",
        "level": 1,
        "start_unit_index": 0,
        "end_unit_index": 48
      }
    ],
    "tables_index": [
      {
        "table_id": "TBL0001",
        "unit_id": "U00015",
        "caption": "表 1 关键指标对比",
        "rows": 8,
        "cols": 5
      }
    ],
    "visuals_index": [
      {
        "asset_id": "CHART0001",
        "kind": "chart",
        "unit_id": "U00027",
        "source_ref": "CHART0001@B00022",
        "content_type": "image/png",
        "sha256": "...",
        "width": 1200,
        "height": 750,
        "size_bytes": 48210,
        "caption": "图 1 月度趋势图"
      }
    ],
    "units_index": [
      {
        "unit_id": "U00001",
        "unit_index": 0,
        "kind": "heading",
        "scope": "body",
        "source_ref": "B00001",
        "section_id": "SEC0001",
        "char_count": 38
      }
    ],
    "warnings": []
  }
}
```

**Dify 编排用法**：Dify Code 节点可直接检查 `stats.total_chars`、`stats.visual_count`、`outline` 和 `units_index`，动态计算是否整篇纳入、按 `section_ids` 局部抽取，或按 `unit_range` 分批送审。

---

### 4.4 P1 快速检索与按需切片原语（可选）

如果 Dify 需要先检索某几个关键词所在位置，或局部抽取少量段落给轻量前置判断节点，可调用以下两个受边界保护的只读原语，**严防误拉整本全文**。

#### A. 正则定位检索：`POST /v2/materials/scan`

- **请求 Body（`MaterialScanRequest`）**：
  - `tenant_id` / `conversation_hash`：必填
  - `material_ids`：待检索的已解析材料 ID 列表（`1 ~ 32` 个）
  - `patterns`：正则表达式数组（`1 ~ 16` 条，单条最长 `256` 字符；内置 ReDoS 保护，每 Unit 正则匹配超时 `0.1s`，超时报 `408 SCAN_REGEX_TIMEOUT`）
  - `case_sensitive`：默认 `false`
  - `max_matches`：全局命中上限，`1 ~ 200`，默认 `100`
  - `context_chars`：命中点前后摘录窗口，`16 ~ 240`，默认 `80`

```json
{
  "tenant_id": "tenant_demo",
  "conversation_hash": "conv_eval_9981",
  "material_ids": ["mat_3a81f0..."],
  "patterns": ["违约责任", "SLA\\s*[:：]?\\s*99\\.9%"],
  "case_sensitive": false,
  "max_matches": 50,
  "context_chars": 80
}
```

- **响应（`relay-scan-result/1`）**：返回 `scanned_units`、`match_count`、`truncated` 与 `matches[]`（每项含 `material_id`、`unit_id`、`unit_index`、`source_ref`、`section_id`、`pattern_index`、`snippet`）。

#### B. 有界局部切片：`POST /v2/materials/{material_id}/slice`

- **必填 Header**：`Authorization`、`X-Tenant-Id`、`X-Conversation-Hash`
- **请求 Body（`MaterialSliceRequest`）**：
  - 选择器（至少任选其一，或配合范围抽取）：`unit_ids`、`section_ids`、`source_refs`、`start_unit_index`、`end_unit_index`
  - `max_bytes`：返回字节预算，最低 `1024`，默认 `65536`（64 KiB），硬上限 `262144`（256 KiB）
  - `truncate`：默认 `false`。当 `truncate=false` 且命中内容超过 `budget` 或 `max_bytes > 262144` 时，Relay **Fail-Closed 返回 `413 SLICE_PAYLOAD_TOO_LARGE`**；只有显式设 `truncate=true` 才会在预算边界截断并标记 `truncated: true`。

```json
{
  "section_ids": ["SEC0001"],
  "max_bytes": 65536,
  "truncate": false
}
```

- **响应（`relay-slice-result/1`）**：返回 `material_id`、`unit_count`、`total_bytes`、`truncated` 与 `units[]`（含每个选中 Unit 的 `text` 等完整结构）。

---

### 4.5 配方物化引擎：`POST /v2/materials/materialize`

这是新架构的核心聚合节点。Dify 将多份源文件、裁剪规则、XML 包裹标签及系统前后缀编排为一个 `relay-recipe/1` 配方，由 Relay 在内部**严格按顺序逐个读取源 IR 并在完整 UNIT 边界按需分片**，产出可直接提交模型推理的标准化产物。

#### 请求体规范（`MaterialMaterializeRequest`）

- `tenant_id` / `conversation_hash`：**必填**
- `execution_mode`：`"sync"`（默认，同步超时上限 **`30s`**，超时返 `504 MATERIAL_MATERIALIZE_SYNC_TIMEOUT`）或 `"async"`（直接返回 `{task_id, status, recipe_sha256}`，再轮询 `GET /v2/materials/tasks/{task_id}`）
- `recipe`（`schema_version: "relay-recipe/1"`）：
  - `output_mode`：
    - `"multimodal_sequence"`（默认）：产出 `material_kind="multimodal_sequence"`（`mat_seq_*`），其中文本块与衍生图片 `material_ref` **严格按原文读取顺序交错**，视觉单元后紧随图注/替代描述文本。
    - `"text_only"`：产出纯文本文件 `material_kind="materialized_text"`（`mat_txt_*`，`content_type="text/plain"`），适合仅支持纯文本的模型或纯文字对比任务。
  - `max_part_bytes`：单片文本预算（默认 **`3145728`** 即 3 MiB，自动钳位至 **`[65536, 4194304]`** 即 `[64 KiB, 4 MiB]`）。当累积文本字节超过该预算，或单片内衍生视觉数量达到上限（默认 **`64`**）时，Relay 自动切分下一片，且会自动闭合与重开当前 `wrap_tag`。
  - `preamble_text` / `epilogue_text`（可选）：追加到序列最前方 / 最后方的指令引导或结构声明文本。
  - `deduplicate_visuals_within_part`：布尔值，默认 `false`；设为 `true` 时同一分片内若重复出现同一个衍生图片 ID 将只保留首次引用。
  - `sources`（数组，最少 1 项，最多 **`32`** 项）：
    - `material_id`：源文档 ID（必须已 `parse_status="ready"`，可按不同选择区间多次引用同一份文档）
    - `role_tag`（可选）：语义角色标识，参与确定性配方指纹计算
    - `wrap_tag`（可选）：安全 XML 标签名（校验正则 `^[A-Za-z_][A-Za-z0-9_.-]{0,63}$`），如 `rubric`、`candidate_answer`；Relay 会对源文档正文自动转义闭合标签（防提示词注入）
    - `wrap_attrs`（可选字典）：包裹标签上的 XML 属性（如 `{"filename": "答案1_N.docx", "role": "candidate"}`），值会被自动安全转义
    - `include_visuals`（默认 `true`）、`include_tables`（默认 `true`）、`include_headers_footers`（默认 `true`）
    - `select`（可选，默认 `{"mode": "all"}`）：支持以下 5 种确定性选择模式（**注意精确字段名**）：
      1. 全选：`{"mode": "all"}`
      2. 按 Unit ID：`{"mode": "unit_ids", "unit_ids": ["U00001", "U00002"]}`
      3. 按 Section ID：`{"mode": "section_ids", "section_ids": ["SEC0001", "SEC0003"]}`
      4. 按源引用：`{"mode": "source_refs", "source_refs": ["TBL0001", "CHART0001@B00022"]}`
      5. 按 Unit 下标范围：`{"mode": "unit_range", "start_unit_index": 0, "end_unit_index": 80}`（`end_unit_index` 省略则取到文末）

#### 请求示例

```json
{
  "tenant_id": "tenant_demo",
  "conversation_hash": "conv_eval_9981",
  "execution_mode": "sync",
  "recipe": {
    "schema_version": "relay-recipe/1",
    "output_mode": "multimodal_sequence",
    "max_part_bytes": 3145728,
    "preamble_text": "请严格对照评分标准核查候选答案中的图文证据。",
    "deduplicate_visuals_within_part": false,
    "sources": [
      {
        "material_id": "mat_rubric_01",
        "role_tag": "rubric",
        "wrap_tag": "rubric",
        "wrap_attrs": {"filename": "评分细则.docx"},
        "include_visuals": false,
        "include_tables": true,
        "select": {"mode": "all"}
      },
      {
        "material_id": "mat_3a81f0...",
        "role_tag": "candidate_answer",
        "wrap_tag": "candidate_answer",
        "wrap_attrs": {"filename": "答案1_N.docx", "slot": "A"},
        "include_visuals": true,
        "include_tables": true,
        "include_headers_footers": false,
        "select": {"mode": "unit_range", "start_unit_index": 0, "end_unit_index": 120}
      }
    ]
  }
}
```

#### 响应示例（`execution_mode="sync"`）

```json
{
  "schema_version": "relay-materialize-result/1",
  "recipe_sha256": "8b91e2c4...",
  "output_mode": "multimodal_sequence",
  "part_count": 1,
  "parts": [
    {
      "part_index": 0,
      "material_id": "mat_seq_49f8b2e1c0...",
      "material_kind": "multimodal_sequence",
      "content_type": "application/vnd.relay.multimodal-sequence+json",
      "size_bytes": 248912,
      "sha256": "c177a8...",
      "object_id": "obj_matpart_c177a8...",
      "visual_count": 6,
      "visual_material_ids": ["mat_vis_1...", "mat_vis_2..."],
      "unit_count": 121
    }
  ]
}
```

> 当 `execution_mode="async"` 时，响应为 `{"task_id": "...", "status": "queued", "recipe_sha256": "..."}`；通过 `GET /v2/materials/tasks/{task_id}` 轮询至 `status="succeeded"` 后，即可从 `result_summary` 中读取完全相同的 `parts[]` 结构。

---

### 4.6 创建 Session 并发起多模型推理

#### 前置必知规则

1. **必须创建新 Session**：只有新建 Session 才会认证并冻结 `material-placement/3`（`sql/023_composite_material_placement.sql`）。若把 `mat_seq_*` 提交到旧版本留存的 Session，Relay 会返回 **`409 MATERIAL_PLACEMENT_UPGRADE_REQUIRED`**。
2. **多模态能力声明**：当物化分片中包含图片/图表（`visual_count > 0`）时，创建 Session 的 `capability_requirements.input_modalities` **必须显式设为 `["text", "image"]`**（该字段默认为 `["text"]`）。若仅使用纯文本或 `output_mode="text_only"`，保持 `["text"]` 即可。
3. **支持复合多模态序列的协议与模型检查**：
   - 当前 Relay `11.0.0` 已全部为内置 `ProtocolProfileSpec` 认证支持 `supports_composite_multimodal_sequence=True`（涵盖 `gemini_interactions`、`responses`、`claude_messages`、`gemini_native`、`chat_completions`、`moonshot_chat`）。
   - 但**单模型的 `CapabilityContract.input_modalities` 仍必须支持 `"image"`**。如果将含视觉子材料的 `mat_seq_*` 提交给纯文本模型（如不支持图像输入的文本模型），会在路由/受理校验阶段收到 **`409` 模态不支持错误**；此时应为该模型单独将 `materialize` 配方的 `output_mode` 设为 `"text_only"`（或设置 `include_visuals: false`）。
4. **单请求视觉数量上限**：单次 `/v2/sessions/{id}/requests` 请求中，所有引用 `multimodal_sequence` 的 `visual_material_ids` 总数不能超过 **`128`**（`MATERIAL_MAX_TOTAL_VISUALS_PER_REQUEST=128`），否则返回 `422 MATERIAL_VISUAL_LIMIT_EXCEEDED`。

#### 第一步：创建 Session（`POST /v2/sessions`）

每个评测模型（如 Model A / B / C）创建各自的 Session，**共同引用前面产出的同一个 `parts[i].material_id`**。

```bash
curl -X POST "https://<relay-host>/v2/sessions" \
  -H "Authorization: Bearer $RELAY_API_TOKEN" \
  -H "Idempotency-Key: wf_run_001:session:model_A" \
  -H "Content-Type: application/json" \
  -d '{
    "tenant_id": "tenant_demo",
    "conversation_hash": "conv_eval_9981",
    "provider": "gemini",
    "model": "gemini-2.5-pro",
    "context_policy": {
      "history_mode": "cumulative",
      "sticky_scope": "session",
      "workload_hint": "multimodal_or_long_doc"
    },
    "capability_requirements": {
      "input_modalities": ["text", "image"],
      "structured_output": "native"
    }
  }'
```

响应会返回 `schema_version: "relay-session/2.1"` 及 `session_id`（后续请求沿用该 `session_id`）。

#### 第二步：提交推理请求（`POST /v2/sessions/{session_id}/requests`）

```bash
curl -X POST "https://<relay-host>/v2/sessions/$SESSION_ID/requests" \
  -H "Authorization: Bearer $RELAY_API_TOKEN" \
  -H "X-Tenant-Id: tenant_demo" \
  -H "X-Conversation-Hash: conv_eval_9981" \
  -H "Idempotency-Key: wf_run_001:req:model_A:part0" \
  -H "Content-Type: application/json" \
  -d '{
    "input": "请根据输入材料输出结构化评审结论。",
    "instructions": "你是一位严谨的技术评审专家，仅依据材料中的事实作答。",
    "context_policy": "conversation",
    "material_ids": ["mat_seq_49f8b2e1c0..."],
    "think_level": "medium",
    "think_level_policy": "prefer",
    "requested_cache_mode": "auto",
    "execution": {"mode": "async"},
    "structured_output": {
      "mode": "json_schema",
      "name": "eval_conclusion",
      "schema": {
        "type": "object",
        "properties": {
          "score": {"type": "number"},
          "findings": {"type": "array", "items": {"type": "string"}}
        },
        "required": ["score", "findings"],
        "additionalProperties": false
      }
    }
  }'
```

> **提示**：
> - `context_policy` 支持 `"conversation"`（随 Session 累积上下文）、`"explicit"`（显式控制，适合单轮独立评测）或 `"session_materials_only"`。
> - `execution.mode` 支持 `"sync"` 或 `"async"`。长文档或多图多轮评审**强烈推荐使用 `"async"`**，避免 Dify HTTP 节点超时断连。
> - 若需联网检索，可选传 `tools: [{"type": "web_search"}]`（最多 2 个 hosted tools，具体支持以目标模型合同为准）。

#### 第三步：获取 / 轮询结果（`GET /v2/sessions/{session_id}/requests/{request_id}/result`）

- 当请求处于 `queued` / `leased` / `running` 时，接口返回 **HTTP `202`**（并给出 `poll_after_seconds: 5` 建议）。
- 当到达终态（`succeeded` / `failed` / `cancelled`）时，返回 **HTTP `200`**，`RequestEnvelope` 结构如下：

```json
{
  "schema_version": "relay-session/2.1",
  "session_id": "...",
  "request_id": "...",
  "job_id": "...",
  "execution": {"mode": "async"},
  "status": "succeeded",
  "history_version": 1,
  "result": {
    "request_id": "...",
    "status": "succeeded",
    "text": "{\"score\":92,\"findings\":[\"图表1与结论一致\"]}",
    "response_id": "...",
    "usage": {"input_tokens": 41200, "output_tokens": 680},
    "cached_tokens": 0,
    "text_truncated": false,
    "full_text_object_id": null,
    "raw_response_object_id": "obj_...",
    "response_output_object_id": "obj_...",
    "observed": {}
  },
  "error": null,
  "cache": { "..." : "..." },
  "continuation": null,
  "poll_after_seconds": null
}
```

- **失败排错**：若 `status == "failed"`，可检查 `error` 字段，或调用 `GET /v2/sessions/{session_id}/requests/{request_id}/error/raw` 获取上游供应商完整原始错误报文及诊断响应头（`X-Upstream-HTTP-Status`、`X-Upstream-Request-Id`、`X-Relay-Error-Source`）。
- **取消请求**：调用 `POST /v2/sessions/{session_id}/requests/{request_id}/cancel`。

---

### 4.7 备选统一网关入口：`POST /v1/dify/relay`

如果已有 Dify HTTP 节点只希望配置**一个固定 URL**（`POST https://<relay-host>/v1/dify/relay`）完成 Session 创建、请求提交与结果轮询，可使用 Gateway 的 `v2` 契约：

- **定位边界**：
  - `/v1/dify/relay` 负责**模型执行面**的会话与推理代理（`execution_contract: "v2"` 支持 `operation: "execute" | "status" | "result"`；不传时默认走存量 `v1` 兼容逻辑）。
  - **材料数据面端点（`/v2/materials`、`/manifest`、`/scan`、`/slice`、`/materialize`、`/tasks/{task_id}`）请直接调用各自 `/v2/materials/*` URL**，不经由 `/v1/dify/relay`。
- **调用规则（`execution_contract: "v2"`）**：
  1. 必须挂载 `Authorization`、`X-Tenant-Id`、`X-Conversation-Hash` Header；当 `operation="execute"` 时必须挂载 `Idempotency-Key`。
  2. 传参方式：未创建 Session 时传 `session_key` + `session`（内置 `SessionCreateRequest` 结构）与 `request`；已有 `session_id` 时直接传 `session_id` + `request`（`SessionRequestCreate` 严格白名单）。
  3. **严格字段校验**：多传任何未定义字段会直接报 **`422 DIFY_V2_UNKNOWN_FIELDS`**。
  4. **超时注意**：`/v1/dify/relay` 内部转发默认超时为 **`45s`**（`DIFY_RELAY_GATEWAY_INTERNAL_TIMEOUT_SECONDS=45`）。因此在 `operation="execute"` 的 `request` 中**建议将 `execution.mode` 设为 `"async"`**，拿到 `session_id` 与 `request_id` 后再用 `operation="result"` 或直接调 `/v2/sessions/{id}/requests/{rid}/result` 轮询。

---

## 五、Dify 工作流推荐落地模式（附 Python 节点参考代码）

### 模式 A：彻底消除 `all_packets_json` 40 万字报错（多文档 -> 单次物化 -> A/B/C 多模型共享）

1. **并行上传解析**：文档 A、B、C（如评分细则、标准答案、候选答案）各自调用 `POST /v2/materials`（`parse_mode=structured_ir`、`parse_execution=async`）。
2. **等待解析就绪 + 拉取 Manifest**：各自轮询 `/v2/materials/tasks/{task_id}` 至 `succeeded`，然后调 `/v2/materials/{id}/manifest` 获取轻量结构清单。
3. **Dify Code 节点拼装轻量配方**（即使 10 份 50 万字文档，节点输出变量也只有几 KB）：

```python
import hashlib
import json

def main(
    tenant_id: str,
    conversation_hash: str,
    manifests_json: str,  # 仅包含 material_id / filename / role / manifest.stats 等轻量字段
) -> dict:
    docs = json.loads(manifests_json)
    sources = []
    for idx, d in enumerate(docs, 1):
        role = d.get("role", "candidate_answer")
        tag = "rubric" if role == "rubric" else "candidate_answer"
        sources.append({
            "material_id": d["material_id"],
            "role_tag": role,
            "wrap_tag": tag,
            "wrap_attrs": {
                "filename": str(d.get("filename") or ""),
                "index": str(idx),
            },
            "include_visuals": role != "rubric",
            "include_tables": True,
            "include_headers_footers": False,
            "select": {"mode": "all"},
        })

    recipe = {
        "schema_version": "relay-recipe/1",
        "output_mode": "multimodal_sequence",
        "max_part_bytes": 3145728,  # 3 MiB 安全分片预算
        "preamble_text": "以下是按原文顺序整理的评分参考与候选答案材料：",
        "deduplicate_visuals_within_part": False,
        "sources": sources,
    }
    recipe_digest = hashlib.sha256(
        json.dumps(recipe, sort_keys=True, ensure_ascii=False).encode("utf-8")
    ).hexdigest()[:16]

    return {
        "materialize_body": json.dumps({
            "tenant_id": tenant_id,
            "conversation_hash": conversation_hash,
            "execution_mode": "sync",
            "recipe": recipe,
        }, ensure_ascii=False),
        "recipe_idempotency_suffix": recipe_digest,
    }
```

4. **一次物化 + A/B/C 复用**：调用 `POST /v2/materials/materialize` 得到 `parts`；Dify 下游的 Gemini / Claude / GPT 三个并发分支只需将同一个 `parts[i]["material_id"]`（或整个 `material_ids` 数组）填入各自 `POST /v2/sessions/{session_id}/requests` 的 `material_ids`。
   - **注意混合模型场景**：如果某个模型是**纯文本模型**（不支持 `image` 输入），只需为纯文本组再调用一次 `materialize`（将 `output_mode` 改为 `"text_only"`），即可在保留完全相同文本内容的前提下复用同一份已解析 IR，无需重新上传或解析源文件！

### 模式 B：超大文档 / 超多图自动分片（`part_count > 1`）

当源文档非常大（如正文字节 > `3 MiB` 或图片/图表总数 > `64` 张），`POST /v2/materials/materialize` 会在完整 UNIT 边界切出多个分片（`parts[0]`, `parts[1]`, ...）。Dify 中有两种处理方式：
- **单请求多片合并**（只要总视觉图数量 <= `128` 且未超目标模型上下文上限）：直接把 `[p["material_id"] for p in parts]` 传入同一条请求的 `material_ids`（Relay Runtime 会按序展开每个分片）。
- **Iteration 节点分片 Map-Reduce**：当视觉图数量 > `128` 或超长文本需分片审阅时，用 Dify `Iteration` 节点遍历 `parts`，每个 `part["material_id"]` 发起独立分析请求，最后汇总各片发现。

### 模式 C：存量工作流零改造兼容

如果不希望改动现有某条稳定运行的小文件工作流：
- 继续不传 `parse_mode`（默认 `"none"`）调用 `POST /v2/materials`（`purpose="inference_input"` 并指定 `provider`/`model`），整个解析数据面链路完全旁路，行为与升级前保持完全一致。

---

## 六、关键限制参数与错误码排查手册

### 6.1 核心系统限额（默认值来自 [app/config.py](file:///e:/Visual Studio Code/model-relay/app/config.py) 与 Schema 校验）

| 参数 / 环境变量 | 默认值 | 说明与建议 |
| :--- | :--- | :--- |
| `MATERIAL_PARSE_SYNC_MAX_BYTES` | `2097152` (2 MiB) | `parse_execution="sync"` 的源文档体积上限，超限报 `413` |
| `MATERIAL_PARSE_SYNC_TIMEOUT_SECONDS` | `15.0` 秒 | 同步解析超时阈值，超时报 `504` |
| `MATERIAL_MATERIALIZE_SYNC_TIMEOUT_SECONDS` | `30.0` 秒 | 同步物化超时阈值，超时报 `504`（复杂多源建议用 `execution_mode="async"`） |
| `MATERIAL_MAX_PART_BYTES_DEFAULT` / `_CAP` | `3145728` / `4194304` | 物化单片默认 `3 MiB`，配置上限 `4 MiB`，最低 `64 KiB` |
| `MATERIAL_MAX_RECIPE_SOURCES` | `32` | 单条物化配方中 `sources` 数组最大条目数 |
| `MATERIAL_MAX_VISUALS_PER_SOURCE` | `64` | 单份源文档最多提取/渲染的衍生视觉数 |
| `MATERIAL_MAX_COMPOSITE_VISUALS_PER_PART` | `64` | 单个物化分片内最多包含的衍生视觉数，达到后自动切下一片 |
| `MATERIAL_MAX_TOTAL_VISUALS_PER_REQUEST` | `128` | 单次模型推理请求引用全部复合序列的视觉总上限，超限报 `422` |
| `MATERIAL_INLINE_PREFETCH_BUDGET_BYTES` | `67108864` (64 MiB) | 运行时单个复合请求的子视觉内联预取内存上限 |
| `MATERIAL_SCAN_MAX_PATTERN_CHARS` / `_TIMEOUT` | `256` 字符 / `0.1` 秒 | `scan` 接口单条正则最大长度与单 Unit CPU 超时 |
| `MATERIAL_SLICE_DEFAULT_MAX_BYTES` / `_HARD_MAX_BYTES` | `65536` / `262144` | `slice` 接口默认 `64 KiB`，硬上限 `256 KiB` |
| `DIFY_RELAY_GATEWAY_INTERNAL_TIMEOUT_SECONDS` | `45` 秒 | `/v1/dify/relay` 网关内部 HTTP 转发超时 |

### 6.2 常见错误码与处置方案

| HTTP 状态 | 错误码 (`detail.code` / `error.code`) | 触发原因 | Dify 侧解决方式 |
| :---: | :--- | :--- | :--- |
| `400` | — (`X-Tenant-Id and X-Conversation-Hash are required`) | 需从 Header 读取隔离信息的 `/manifest`、`/slice`、`/tasks`、`/requests` 等接口漏传 Header | 统一为所有 `/v2/*` 请求附加 `X-Tenant-Id` 与 `X-Conversation-Hash` Header |
| `409` | `MATERIAL_TASK_IN_FLIGHT` | 相同源材料或相同配方的并发任务正在执行中 | 稍等 `1~2` 秒后用相同的 `Idempotency-Key` 重试或直接查询 `task_id` |
| `409` | `MATERIAL_PLACEMENT_UPGRADE_REQUIRED` | 把 `multimodal_sequence` 提交到了升级前创建的老旧 Session | 重新调 `POST /v2/sessions` 创建新 Session（自动认证 `material-placement/3`） |
| `409` | `MATERIAL_MODALITY_UNSUPPORTED`（模态不匹配） | 带 `derived_visual` 的复合序列发送给了不支持 `image` 输入的模型，或 Session 未声明 `image` 模态 | 创建 Session 时传 `"input_modalities": ["text", "image"]`；纯文本模型则改用 `output_mode="text_only"` 物化 |
| `409` | `RECIPE_SOURCE_NOT_PARSED` / `SCAN_MATERIAL_NOT_PARSED` | 源文档还在 `queued`/`running`/`failed` 时就执行物化或检索 | 先轮询 `/v2/materials/tasks/{task_id}` 确认 `status="succeeded"`（`parse_status="ready"`） |
| `413` | `MATERIAL_SYNC_PARSE_SIZE_EXCEEDED` | 用 `parse_execution="sync"` 上传超过 `2 MiB` 的源文档 | 改用 `parse_execution="async"` 并轮询 `parse_task_id` |
| `413` | `SLICE_PAYLOAD_TOO_LARGE` | `/slice` 抽取范围超过 `max_bytes` 或硬上限 `256 KiB`，且未设 `truncate=true` | 缩小 `section_ids` / `unit_range` 范围，或显式设置 `"truncate": true` |
| `422` | `SOURCE_DOCUMENT_NOT_DIRECTLY_INFERABLE` | 直接把 `source_document` 原件传给了 `/v2/sessions/{id}/requests` | 先调用 `POST /v2/materials/materialize`，传入产出的 `mat_seq_*` / `mat_txt_*` |
| `422` | `MATERIAL_VISUAL_LIMIT_EXCEEDED` | 单次请求关联的复合视觉总数超过 `128` 张 | 拆分为多次请求（Iteration 逐分片处理），或在配方中设 `include_visuals: false` |
| `422` | `RECIPE_PRODUCED_EMPTY_OUTPUT` | 配方裁剪条件（`select` / 过滤开关）命中 0 个有效单元 | 检查源文档 `manifest.units_index` 中的真实 `unit_id` / `section_id` |
| `422` | `DOCX_*` / `PDF_*` / `PARSE_*` | 加密文档、损坏压缩包、不支持的文件格式、空文件或 Zip 炸弹校验失败 | 检查源文件完整性、解除文档密码保护或确认后缀/MIME 属 `.docx`/`.pdf`/文本类 |
| `422` | `DIFY_V2_UNKNOWN_FIELDS` | 调用 `/v1/dify/relay`（v2）传入了白名单以外的额外 JSON 键 | 按 `SessionCreateRequest` / `SessionRequestCreate` 严格裁剪请求字段 |
| `408` | `SCAN_REGEX_TIMEOUT` | `/scan` 正则过于复杂引发单 Unit 匹配超 `0.1s` | 简化正则表达式，避免灾难性回溯（nested quantifiers） |
| `504` | `MATERIAL_PARSE_SYNC_TIMEOUT` / `MATERIAL_MATERIALIZE_SYNC_TIMEOUT` | 同步解析超过 `15s` 或同步物化超过 `30s` | 切换为异步模式（`parse_execution="async"` / `execution_mode="async"`）后轮询 `/tasks/{task_id}` |

---

## 七、服务端联调前置检查清单

在 Dify 正式接入上述新链路前，请确认 Model Relay 服务端已完成以下部署要求（详情可参见 [MATERIAL_DATA_PLANE_UPGRADE_PLAN_2.md](file:///e:/Visual%20Studio%20Code/model-relay/MATERIAL_DATA_PLANE_UPGRADE_PLAN_2.md) 与 [sql/022_material_data_plane.sql](file:///e:/Visual%20Studio%20Code/model-relay/sql/022_material_data_plane.sql)、[sql/023_composite_material_placement.sql](file:///e:/Visual%20Studio%20Code/model-relay/sql/023_composite_material_placement.sql)）：

1. **数据库 Migration 就绪**：已依次执行 `sql/022_material_data_plane.sql` 与 `sql/023_composite_material_placement.sql`。
2. **Worker 消费角色覆盖**：至少有活跃 Worker 以 `WORKER_ROLE=all` 或独立 `WORKER_ROLE=material` 运行（用于消费 `relay_material_tasks`，默认池名 `material_default`），且有 Worker 承担推理任务（`all` 或 `inference`）。
3. **版本与运行依赖就绪**：API 与 Worker 镜像同为 **`11.0.0`**，且 Worker 镜像已安装中文字体及 Matplotlib 渲染依赖以保证 `.docx` 图表中文不乱码。
