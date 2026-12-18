# Model Relay 通用数据面能力演进改造方案（V2 · 架构红线对齐实施指南）

> **基线版本**：Model Relay `10.18.0`（SQL 迁移至 `sql/021_gemini_interactions_completion_evidence.sql`，对齐《model-relay-架构机制说明-10.18.0_20261215》）
> **参照基准**：`docx_intelligence-0.2.0.difypkg`（Document IR 1.2 与无损核账契约）及《Model Relay 通用数据面能力演进说明》
> **目标版本**：Model Relay `11.0.0`（P0 落地）→ `11.1.0`（P1 只读原语）→ `11.2.0`（P2 治理闭环）
> **核心架构原则**：严格贯彻「控制面认证快照 → 执行面身份与计划冻结 → 运行时物理绑定与双围栏封存 → 协议适配层只读投影 → 执行面最终合同核验与原子提交」全链路受控闭环；在数据面建设独立且正交的文档解析与配方物化中间层，彻底消除 Dify 控制面数据折返与 40 万字符变量上限阻塞。

---

## 一、问题困境现状与预期改造结果

### 1.1 生产困境实证

在当前「Dify 插件解析 + Relay 托管执行」的分治拓扑下，大文档与多候选答案融合工作流已触发多重结构性瓶颈（以下为线上实测故障链路）：

1. **控制面 40 万字符变量硬上限熔断**：`docx_intelligence-0.2.0` 虽在插件侧移除了内部截断并支持 `delivery_mode=reference`，但 Dify 工作流下游 Code 节点（如「汇总全局证据包、稳定分配 A/B/C 并建立 EVIDENCE ID LEDGER」）仍须将各文档 `docx_summary_json`、引用索引与正文拉回 Dify 节点变量拼装。实测中仅中等规模多文档融合即在汇总节点直接抛出致命错误：`The length of output variable 'all_packets_json' must be less than 400000 characters`。
2. **数据折返搬运（Data Hairpinning）与派生视觉二次入站开销**：原链路中 Dify 插件先将 DOCX 解析并存入插件 KV，生成短期 `preview_url`；工作流再经由「DOCX 派生视觉 RELAY MATERIAL INGRESS BUILDER → 融合材料 INGRESS · RAILWAY」将正文与图片重新拉出、Base64 编码或签名转传至 Relay。单次视觉与材料中转耗时高达 **1 分 59 秒**，且临时 `preview_url` 极易在异步重试或长耗时阶段失效导致 Worker 拉图失败。
3. **存储孤岛与 3 倍冗余放大**：`docx_intelligence-0.2.0` 的 `core/docx_ir.py` 将 `blocks`、`multimodal_sequence` 与 `text_projection` 三份文本副本打包写入同一份 `ir.json` 存入插件 KV，与 Relay 的 `relay_objects` / `relay_materials` 完全割裂，缺乏统一的 Tenant/Conversation 权限隔离、内容指纹血缘与生命周期协同。
4. **插件侧并发与中文字体缺陷**：`core/docx_ir.py` 的 `_render_chart` 直接依赖全局有状态的 `matplotlib.pyplot`，在并发异步 Worker 中存在串图与内存泄漏风险；同时基础镜像缺少中文字体，中文图表标题与类目易渲染为乱码方块（`□□□`）。

### 1.2 Model Relay 10.18.0 源码基线与演进约束

核对现网 `10.18.0` 源码与架构宪章，系统已具备极佳的工程底座，但也确立了五条不可触碰的既有约束：

- **可复用底座**：`relay_jobs` 已落地 Postgres `FOR UPDATE SKIP LOCKED` + Lease/Heartbeat/Fencing 队列模式；`RelayWorker`（`app/execution_plane/schedulers/worker_daemon.py`）已具备 `/wake` 按需唤醒、分级宽限与 Drain 门控；`MaterialResolver`（`app/materials/resolver.py`）已实现 `material_io_scope` 动态装箱预取与封章后引用计数滑动窗口回收；`Dockerfile` 已配置 `MALLOC_ARENA_MAX=2` 与 `MALLOC_MMAP_THRESHOLD_=131072`。
- **核心架构约束**：
  1. 现有 `app/materials/document_projection.py`（`relay-docx-structured-text/1`）仅是运行时 Provider Projection 的纯文本窄桥，遇图片、图表、公式、修订或内容控件即 Fail-Closed 拒投，**绝不能将完整文档解析塞入其中**。
  2. 现有 `POST /v2/materials`（`app/api_v2/router.py`）的 `purpose` 仅支持 `inference_input` 与 `archive`，前者强绑定 `model` 并触发单模型模态前置阻断与提前 Provider 上传，无法满足「原始 DOCX 仅作跨模型共享解析源」的新语义。
  3. 现有 `material-placement/2`（`sql/013_material_occurrence_placement.sql`、`app/core/material_placement.py`、`app/runtime/material_history.py`）冻结于 Session 创建期且强假设 `current_effective_material_ids` 与 Wire `parts` 严格 **1:1 映射**，必须在「存量冻结 Session 绝不静默升级」前提下，以 Session 级冻结的 `material-placement/3` 支持复合多模态材料的 1:N 展开。
  4. 现网红线严格要求「**封章后零额外对象存储读取、协议适配层只读投影不解释材料结构**」，因此复合多模态序列的结构展开必须在 Runtime 封章前完成并受 `seal_hash` 保护，而非延迟到适配层读取解析。
  5. 现有 `MoonshotChatAdapter`（`app/protocol_adapters/profiles/moonshot_chat.py`）将文本材料拆入 `role="system"`、图片拆入 `role="user"`，必须经由控制面 `ProtocolProfile` 显式认证并在复合序列模式下收口至 `user.content[]` 交错投影，保住多厂商原序一致性。

### 1.3 预期改造结果

| 观测维度 | 改造前（Dify 插件 + 旧 Relay） | 改造后（Relay 数据面中台 · 架构闭环版） |
| :--- | :--- | :--- |
| **Dify 控制面负载** | 承载完整正文/投影 JSON，频繁触碰 40 万字符报错 | 全程仅传 `material_id`、数 KB Manifest 索引与声明式配方，零正文回流 |
| **多文档承载上限** | 约 25–35 万字即触发变量上限与 Base64 膨胀失败 | 稳定承载百万字级多模态输入（2–4 MiB 无损分片，内存峰值有界可控） |
| **入站与视觉托管耗时** | Dify 解析 + 派生视觉二次 Ingress 耗时约 120s+ | 原件一次入站即自动解析并托管视觉子材料，消灭二次搬运与临时 URL 过期 |
| **多厂商原序一致性** | 各适配器按扁平材料独立拼装，Kimi 存在图文错位 | 控制面认证 + Runtime 封章前统一展开，6 套协议只读消费标准交错 Part 流 |
| **可靠性与故障域隔离** | 解析与控制面耦合；合池运行易 OOM 连坐推理 | 确定性寻址幂等落盘 + `relay-material-worker` 独立故障域隔离，绝不波及推理 `indeterminate` |
| **存量接口兼容性** | — | `parse_mode` 默认 `none`，存量 Normal/V31.0.0 与冻结 `material-placement/2` 会话 100% 零破坏 |

---

## 二、总体架构设计与核心红线

### 2.1 架构定位：独立且正交的「材料数据面中间层」

本次改造严守《架构机制说明 10.18.0》四层单向契约与终极闭环判准：不在运行时的 Provider Projection 塞入文档解析，而是在 `app/materials/` 下新建独立且正交的**材料数据面中间层（Material Data Plane）**；同时让新引入的「复合有序多模态序列」完整进入**控制面快照 → 执行面冻结 → 运行时展开与双围栏封存 → 协议层只读投影 → 执行面原子提交**的五段受控闭环：

```mermaid
flowchart LR
    Caller["上层控制面 (Dify / 业务编排)"]
    subgraph DataPlane["材料数据面中间层 (独立正交，业务无关，支持独立 relay-material-worker)"]
        Ingest["入站受理 POST /v2/materials (source_document + structured_ir)"]
        TaskQ["独立任务队列 relay_material_tasks (SKIP LOCKED + Lease + /wake)"]
        ParsePool["spawn 进程池解析引擎 (空闲自动回收 + DOCX/TXT/MD/PDF + OO图表)"]
        MatEngine["配方物化引擎 POST /v2/materials/materialize (顺序读IR + UNIT分片)"]
        Inspect["P1 无状态只读原语 (POST /scan 正则 + POST /slice 切片)"]
    end
    subgraph Storage["统一持久化基座 (确定性内容寻址键 + upsert 幂等)"]
        PG["Postgres 事实表 (relay_materials / relay_objects / lineage)"]
        OSS["Object Storage (原件 / manifest / ir-sequence.jsonl / 确定性分片)"]
    end
    subgraph Core4["既有四层推理控制面 (完整受控闭环)"]
        CP["控制面: ProtocolProfile 能力认证 + SnapshotCompiler 静态门禁"]
        EP["执行面: 联合模态准入 + Session冻结 placement/3 + ContextPlan 复合指纹"]
        RT["运行时: 封章前复合展开 + 子视觉Binding + 预取校验 + 原子封章"]
        PA["6套协议适配器: 零存储回源，仅只读投影已封存 OrderedPart 流"]
    end

    Caller -->|"1. 原件入站"| Ingest
    Ingest --> PG
    Ingest --> OSS
    Ingest --> TaskQ
    TaskQ --> ParsePool
    ParsePool -->|"回写确定性 Manifest/IR + 视觉子材料"| PG
    ParsePool --> OSS
    Caller -->|"2. 轻量只读查询 (P1)"| Inspect
    Inspect --> OSS
    Caller -->|"3. 下发几KB配方"| MatEngine
    MatEngine --> TaskQ
    MatEngine -->|"顺序流式读取"| OSS
    MatEngine -->|"落盘确定性派生/复合材料"| PG
    Caller -->|"4. 仅传派生 material_id"| EP
    CP -.->|"不可变配置快照"| EP
    EP --> RT --> PA
```

**与既有 Provider Projection 的正交边界**：
- **数据面（Material Data Plane）**：负责「文件格式 → 业务无关 Canonical 事实（IR / 视觉子材料 / 派生复合序列）」，**模型无关、渠道无关、一次解析跨模型共享**；产物本身就是受 `tenant_id + conversation_hash` 保护的 Canonical Material。
- **Provider Projection（运行时）**：仅负责「已选定 Canonical Material → 特定供应/协议可消费的 Wire 形态」（如 JSON → `text/plain` 桥接、图片 → `fileUri` / `ms://` / `inlineData`）。既有 `app/materials/document_projection.py` 仅保留作为存量老工作流直传 DOCX 时的向后兼容桥接，不再扩展任何复杂解析逻辑。

### 2.2 业务无关性红线

数据面必须严格遵守《relay职责要点》的通用性红线：
- **Relay 必须理解**：原件、Document IR、稳定对象 ID（`B/TBL/IMG/CHART/CMT/FN/EN/HYP/BMK/HDR/FTR/EQ`）、`source_ref`、三维完整性模型（`support / detected_count / status`）、通用容器标签与键值属性模板、有序多模态序列、不可变哈希与血缘。
- **Relay 绝对禁止感知**：候选答案 `A/B/C`、`candidate_answer`/`source_material` 业务角色、任务合同 `TCxx/ACyy`、冲突表 `Cnn`、`A-EV01` 编号规则、Prompt Injection 判定阈值或业务 Gate 门禁。所有业务标签均由调用方在配方中作为不透明字符串传入，Relay 仅做安全转义与确定性拼装。

### 2.3 模型无关的原件入站存储语义（新增 `purpose="source_document"`）

为彻底解除「原始 DOCX 作为解析源却被迫绑定单一模型并触发单模型模态拦截」的矛盾，扩充 `MaterialPurpose` 枚举为三态：

| `purpose` 取值 | 语义定位 | `provider`/`model` | 模态校验与提前 Provider 上传 | 可否直接进 Session/Request |
| :--- | :--- | :--- | :--- | :--- |
| `inference_input` | 存量直接推理输入 | 必填 `model` | 执行单模型模态前置阻断与原入站绑定逻辑 | 允许（存量 100% 兼容） |
| `archive` | 纯归档存证材料 | 可省略 | 跳过模态校验与 Provider 上传，仅 `relay_backed` 落盘 | 允许（按目标会话模型校验） |
| **`source_document`（新增）** | **跨模型共享的结构化解析源** | **禁止/忽略绑定** | **跳过单模型模态校验与提前 Provider 上传，强制 `durability="relay_backed"` 落盘并执行 IR 解析** | **禁止直接推理（Fail-Closed 409 `SOURCE_DOCUMENT_REQUIRES_MATERIALIZE`）** |

**关键约束与源码落点**：
1. 核对现网 `sql/003` 与 `sql/004`，`purpose` 字段记录于 `relay_materials.metadata._relay_material_intent.purpose` 而非刚性 SQL CHECK 约束，因此仅需在 `app/v2_models.py`（`MaterialPurpose`、`MaterialCreateJSON.validate_material_request`）与 `app/api_v2/router.py`（第 499 行白名单校验）扩展放行 `"source_document"`，无需破坏存量表结构。
2. 当调用方在 `POST /v2/materials` 传入 `parse_mode="structured_ir"` 且未显式指定 `purpose` 时，系统自动默认归入 `purpose="source_document"`；若显式传 `purpose="archive"` 且带 `parse_mode="structured_ir"` 亦允许解析；若误将 `purpose="inference_input"` 与 `parse_mode="structured_ir"` 组合，入口直接返回 `400 MATERIAL_PURPOSE_PARSE_CONFLICT`，引导使用 `source_document` 语义，杜绝解析源污染单模型 Binding。
3. 真正进入模型模态准入校验、跨渠道可达性检查（`material_reachability`）和 Provider Binding 的，始终是**物化产出的派生文本/多模态复合序列材料**以及**自动托管的视觉子材料**。

### 2.4 分期实施路线图

- **第一期（P0，立即落地，根治 40 万字报错与数据折返）**：
  1. 数据库迁移 `sql/022_material_data_plane.sql` 与 `sql/023_composite_material_placement.sql`；
  2. 入站结构化解析（剥壳复用 `docx_intelligence-0.2.0` + TXT/MD/PDF 确定性分块 + 确定性寻址双层产物 + 视觉子材料自动托管 + 中文字体与 OO matplotlib）；
  3. 独立任务表 `relay_material_tasks` + sync/async 静态锁定与查询期对账 + `spawn` 进程池空闲回收 + 支持独立 `relay-material-worker` 故障域隔离；
  4. 声明式配方物化引擎 `POST /v2/materials/materialize`（顺序逐源读 IR + `max_part_bytes` 完整 UNIT 边界确定性分片）；
  5. 原序多模态复合序列一等契约完整贯通控制面快照认证、执行面 Session 级冻结、Runtime 封章前展开与全部 6 套协议只读投影。
- **第二期（P1，堵住控制面拉全文的最后缺口）**：
  1. 无状态通用正则扫描原语 `POST /v2/materials/scan`（含 ReDoS 熔断护栏）；
  2. 按 `source_ref` / Unicode 区间精准切片读取原语 `POST /v2/materials/{material_id}/slice`。
- **第三期（P2，大规模治理与深度演进）**：
  1. 派生材料、源 IR 与孤儿任务生命周期 GC（强联动 `relay_material_pins`）；
  2. PDF 复杂表格/图片抽取增强与端到端百万字压测验收闭环。

---

## 三、P0 核心一：统一文档入站解析与视觉子材料自动托管

### 3.1 `POST /v2/materials` 平滑扩展、sync/async 铁律与 Manifest 接口

`POST /v2/materials`（同时支持 `multipart/form-data` 与 `application/json`）新增以下全可选参数，**存量调用不传时 100% 走旧路径**：

- `parse_mode: Literal["none", "structured_ir"] = "none"`
- `parse_execution: Literal["auto", "sync", "async"] = "auto"`
- `preview_max_chars: int = 2000`（头尾预览字符上限，受服务端硬上限 `4000` 约束）

**严格对齐 10.18.0 的 sync/async 铁律（红线收紧）**：
1. **执行前静态锁定模式**：`parse_execution="auto"` 仅在受理入口执行前依据确定性静态阈值（如原件 ≤ `material_parse_sync_max_bytes` 512 KiB 且为纯文本/无图表渲染格式则锁定为 `sync`，其余 DOCX/PDF/大文件一律锁定为 `async`）一次性决断并持久化本次 `effective_parse_execution`；
2. **sync 超时绝不静默转 async**：一旦锁定为 `sync`，API 进程在 `material_sync_deadline_seconds`（默认 `30s`）内完成解析与落盘；若超时或进程中断，**严禁在后台静默改建异步 `relay_material_tasks`**，直接返回确定性失败，由调用方凭同一 `Idempotency-Key` 显式重试或显式改传 `async`；
3. **查询期同步对账（对齐 `reconcile_relay_request`）**：若 `sync` 模式执行中遭遇 API 容器意外重启导致 `parse_status="running"` 滞留，在 `GET /v2/materials/{id}`、`GET /v2/materials/{id}/manifest` 与同幂等键重放入口自动执行 `reconcile_material_task_v1`，将超期失联的同步解析收敛为 `failed`（`source="relay_recovery"`），允许调用方安全重入，绝不永久卡死。

**响应与查询接口**：
- `MaterialResponse` 增量追加可选字段：`material_kind`（`"raw"` / `"derived_visual"` / `"materialized_text"` / `"multimodal_sequence"` / `"archive_bundle"`）、`parse_mode`、`parse_execution`（实际锁定值）、`parse_status`（`"none"` / `"queued"` / `"running"` / `"ready"` / `"failed"`）、`parse_task_id`、`manifest_object_id`、`parse_error`。
- 新增 **`GET /v2/materials/{material_id}/manifest`**（强制 `require_owner_headers` 校验 `X-Tenant-Id` + `X-Conversation-Hash`）：查询前先做轻量对账；就绪时返回数 KB 级轻量 Manifest JSON；排队/运行中返回 `202` 携带 `parse_status` 与 `poll_after_seconds`；失败时返回对齐 `RawErrorMeta` 规范的结构化错误信封。

### 3.2 `docx_intelligence-0.2.0.difypkg` 剥壳复用与多格式统一解析器

对 `docx_intelligence-0.2.0.difypkg` 源码逐文件审计后，确定如下精准剥离与迁移策略：

| 原插件文件 | 代码规模 | 迁移决策 | 落地目标与改造重点 |
| :--- | :--- | :--- | :--- |
| `core/docx_ir.py` | 979 行 | **核心迁移重构** | 迁入 `app/materials/data_plane/parsing/docx_parser.py`：保留 OOXML 解析、稳定 ID、原序序列、合并单元格与三维完整性模型；修复 `ZipFile` 句柄未关闭、`pyplot` 改 OO `FigureCanvasAgg`、补充 `<w:sdt>`/`<w:ins>/<w:del>` 感知与 `outline` 提取 |
| `core/projection_delivery.py` | 150 行 | **吸收核心核账** | 仅抽离 `measure()` 与 `integrity()` 迁入 `app/materials/data_plane/parsing/integrity.py`；彻底删除 `INLINE_MAX_CHARS=350000`、`tool.session.storage`、`tool.session.file.upload` |
| `tools/parse_docx.py` / `load_projection.py` | 251 行 | **彻底废弃** | 由 Relay 原生 `MaterialIngress` + `MaterialTaskRunner` + `GET /manifest` 取代 |
| `provider/*` / `main.py` / `manifest.yaml` | 65 行 | **彻底废弃** | 移除全部 `dify_plugin` 依赖与 Dify SDK 壳层 |

**统一多格式解析管线（`app/materials/data_plane/parsing/`）**：
所有格式均实现同一抽象 `DocumentParser.parse(data: bytes, filename: str, options: ParseOptions) -> ParsedDocument`，输出一致的 `DocumentIR` 与 `object_index`：

1. **DOCX 解析器（`docx_parser.py`）**：1:1 继承 `docx_intelligence-0.2.0` 的 Phase 1+2 语义与 Phase 3 透明降级：
   - 稳定对象 ID 体系保持完全一致：`Bxxxxx`（段落/标题）、`TBLxxxx`（合并感知表格）、`IMGxxxx@Bxxxxx`（图片）、`CHARTxxxx@Bxxxxx`（结构化数据 + 渲染 PNG 双通道）、`CMTxxxx@Bxxxxx`、`FN`/`EN`/`HYP`/`BMK`/`HDR`/`FTR`/`EQ`/`TBX`。
   - **完整性补强（呼应现有架构 11.5 节要求）**：原 `docx_ir.py` 在遍历 `w:body` 与 `w:tr` 时仅识别直接子节点 `w:p`/`w:tbl`/`w:tc`，可能静默跳过 Word 内容控件（`w:sdt`）或修订追踪包装（`w:ins`/`w:del`）。迁移时应递归展开 `w:sdt/w:sdtContent` 提取其中段落/表格，并对 `w:ins`/`w:del` 显式保留修订文本标记或计入 `detected_counts["tracked_changes"]` 并写入 `warnings[]`，绝不静默丢弃。
   - 补齐 `outline[]` 提取（收集全部 `heading` 块的 `{block_id, level, text, source_ref}`，截断单标题至 180 字）。
2. **TXT / Markdown 解析器（`text_parser.py`）**：
   - 自动处理 UTF-8 / UTF-8-SIG 编码（非法字节按可配置策略 Fail-Closed 或记录 `ENCODING_REPLACEMENT` 告警）；
   - 按 Markdown 标题（`#`–`######`）与空行自然段切分确定性块，超长单段（如 > 8,000 字符）按句末标点/换行符在确定性窗口内切分，统一赋予稳定块 ID `B90001+`（遵守 `文件名#B90001` 规范），并自动生成 `outline[]`。
3. **PDF 解析器（`pdf_parser.py`）**：
   - 引入纯 Python 轻量解析库 `pypdf>=5.0`（或在中文排版提取精度要求更高时于进程池隔离运行 `pymupdf`），按页提取文本块并按段落边界生成稳定块 ID `B00001+`（携带 `locator: {"page_hint": pno}`，绝不用页码替代对象 ID）；
   - 通过同一三维完整性模型如实上报 `scanned_pages`（无文本层页面数）、`embedded_images`、`pdf_tables` 的 `support / detected_count / status`，遇纯扫描页自动产出 `PDF_SCANNED_PAGE_DETECTED` 对象级 `warnings[]`，绝不伪装为 `complete`。

### 3.3 双层确定性寻址产物落盘模型（去 3 倍冗余 + 零孤儿幂等）

原 `docx_intelligence-0.2.0` 将 `blocks`、`multimodal_sequence` 与 `text_projection` 同时塞入一个巨型 JSON 文件（3 倍冗余膨胀）。Relay 数据面拆分为**三份职责分离、基于确定性哈希寻址的不可变 `relay_objects`**：

- **确定性寻址与 `upsert=True` 红线对齐（对应架构文档第 23 页）**：所有解析产物的 `object_id` 与 Storage Key 均由源材料身份与解析版本确定性派生，**严禁使用随机 `uuid4()`**：
  - `manifest.json`：`obj_manifest_{stable_hash(material_id, source_sha256, parse_version)}`
  - `ir-sequence.jsonl`：`obj_irseq_{stable_hash(material_id, source_sha256, parse_version)}`
  - `ir-structure.json`：`obj_irstruct_{stable_hash(material_id, source_sha256, parse_version)}`
  - 写入一律采用 `SupabaseObjectStorage.put_bytes(..., upsert=True)` 享受既有有限次指数退避重试；失租重领或重试精确覆写同一对象键，**彻底杜绝 Supabase Storage 孤儿文件**。
- **三份产物职责分工**：
  1. **`manifest.json`（数 KB 轻量控制面索引，必落盘）**：包含基础身份、统计、`completeness`、`warnings`、`integrity`、`head_preview` / `tail_preview`、`outline[]`、`visual_assets[]` 以及纯引用 `object_index[]`（**硬红线禁止夹带正文或长摘要**）。
  2. **`ir-sequence.jsonl`（单拷贝流式有序序列，必落盘）**：NDJSON 每行一条完整 `UNIT` JSON（含 `seq`、`type`、`source_ref`、`child_material_id`、`char_offset_start/end`、`text`），消除 3 倍冗余并支撑物化引擎与 `scan`/`slice` 逐行流式消费。
  3. **`ir-structure.json`（轻量结构辅助层，按需落盘）**：仅存表格合并元数据（`merge_summary`）、`sections`、`citation_index`，不含重复长正文。

**轻量 Manifest 回执契约示意（`GET /v2/materials/{material_id}/manifest`）**：

```json
{
  "schema_version": "relay-material-manifest/1",
  "material_id": "mat_src_docx_01",
  "filename": "答案1_N.docx",
  "sha256": "e3b0c442...",
  "size_bytes": 1843200,
  "ir_version": "docx-ir/1.2",
  "char_count": 186420,
  "estimated_tokens": 93210,
  "head_preview": "前 2000 字有界预览...",
  "tail_preview": "后 2000 字有界预览...",
  "outline": [{"block_id": "B00001", "level": 1, "text": "一、总体方案", "source_ref": "答案1_N.docx#B00001"}],
  "counts": {"heading": 18, "paragraph": 412, "table": 9, "image": 6, "chart": 3, "comment": 2},
  "completeness": {
    "text": {"support": "complete", "detected_count": 430, "status": "complete"},
    "charts": {"support": "best_effort_structured_plus_render", "detected_count": 3, "status": "complete"},
    "ole": {"support": "detected_only", "detected_count": 0, "status": "not_present"}
  },
  "integrity": {"status": "complete", "projection_truncated": false, "omitted_item_count": 0, "unavailable_objects": []},
  "warnings": [],
  "visual_assets": [
    {"asset_id": "IMG0001", "child_material_id": "mat_vis_001", "kind": "image", "source_ref": "答案1_N.docx#IMG0001@B00015", "mime_type": "image/png", "sha256": "9f86d081...", "status": "ready"}
  ],
  "object_index": [
    {"ordinal": 1, "type": "text", "source_ref": "答案1_N.docx#B00001", "object_id": "B00001", "char_len": 128, "child_material_id": null},
    {"ordinal": 2, "type": "image", "source_ref": "答案1_N.docx#IMG0001@B00015", "object_id": "IMG0001", "char_len": 0, "child_material_id": "mat_vis_001", "mime_type": "image/png"}
  ]
}
```

### 3.4 视觉子材料自动托管

解析器每提取出一张内嵌图片或一张渲染成功的 Chart PNG，由解析任务协调器直接以确定性身份落库为独立子 `relay_materials` 记录（零二次网络搬运）：

- **稳定幂等键与确定性对象键**：`idempotency_key = f"derived:{parent_material_id}:{parse_version}:{asset_id}:{asset_sha256[:16]}"`，`object_id = f"obj_vis_{stable_hash(parent_material_id, asset_id, asset_sha256)}"`（`upsert=True`），确保任务重试或失租重领时 100% 幂等复用且零孤儿对象；
- **核心字段**：`parent_material_id = 源材料 ID`、`ordinal = 原序序号`、`source_ref = f"{filename}#{asset_id}@{block_id}"`、`material_kind = "derived_visual"`、`purpose = "archive"`（模型无关，跨模型共享）、`durability = "relay_backed"`、`status = "ready"`；
- **失败隔离（Fail-Transparent）**：单图损坏或外链缺失、或某张 Chart 视觉渲染失败时，**保留该对象在 `ir-sequence.jsonl` 中的原序槽位与结构化 `chart_text`**，将 `child_material_id` 置为 `null`，写入 `warnings[]` 与 `integrity.unavailable_objects[]`（状态标为 `partial`），绝不静默删对象或中断整篇文本解析。

### 3.5 中文字体与 `matplotlib` 并发安全改造

1. **镜像中文字体与缓存预热（`Dockerfile`）**：
   - 在 `python:3.12-slim` 中安装轻量开源中文字体 `fonts-wqy-microhei`（约 5 MiB，覆盖常用简繁体中文；亦可选装单文件 `NotoSansSC-Regular.otf`）；
   - 构建期配置 `MPLCONFIGDIR=/tmp/matplotlib` 并执行 `python -c "import matplotlib.font_manager as fm; fm._load_fontmanager(try_read_cache=False)"` 预生成字体缓存，消除冷启动首次渲染扫描延迟。
2. **废弃 `pyplot`，改用纯面向对象无状态渲染（关键示意代码）**：

```python
# app/materials/data_plane/parsing/chart_renderer.py (无全局 pyplot，支持 CJK 与 ASCII 负号)
import io
from pathlib import Path
from typing import Any
from matplotlib.backends.backend_agg import FigureCanvasAgg
from matplotlib.figure import Figure
from matplotlib.font_manager import FontProperties

_FONT_CANDIDATES = (
    "/usr/share/fonts/truetype/wqy/wqy-microhei.ttc",
    "/usr/share/fonts/opentype/noto/NotoSansCJK-Regular.ttc",
)

def _load_cjk_font() -> FontProperties | None:
    for p in _FONT_CANDIDATES:
        if Path(p).is_file():
            return FontProperties(fname=p)
    return None

def render_chart_png(info: dict[str, Any], *, max_points: int = 200) -> bytes | None:
    series = info.get("series") or []
    if not series:
        return None
    ctype = str(info.get("chart_type") or "unknown").lower()
    font = _load_cjk_font()

    fig = Figure(figsize=(8.0, 4.5), dpi=120)
    FigureCanvasAgg(fig)  # 离屏 Agg 画布，彻底避开全局 pyplot 状态机
    ax = fig.add_subplot(111)
    try:
        if ctype in {"bar", "column"}:
            # 修复原插件仅绘制 series[0] 的局限：支持多系列分组柱状图
            cats = (series[0].get("categories") or [str(i + 1) for i in range(len(series[0].get("values") or []))])[:max_points]
            n_ser = min(len(series), 12)
            width = 0.8 / max(n_ser, 1)
            for idx, s in enumerate(series[:n_ser]):
                vals = [float(v or 0.0) for v in (s.get("values") or [])[:len(cats)]]
                xs = [i + (idx - (n_ser - 1) / 2) * width for i in range(len(vals))]
                ax.bar(xs, vals, width=width, label=str(s.get("name") or f"S{idx+1}"))
            ax.set_xticks(range(len(cats)))
            ax.set_xticklabels(cats, rotation=25, ha="right", fontproperties=font)
            if n_ser > 1:
                ax.legend(prop=font)
        elif ctype in {"pie", "doughnut"}:
            raw_vals = [max(0.0, float(v or 0.0)) for v in (series[0].get("values") or [])[:max_points]]
            if sum(raw_vals) <= 0:  # 防御负值或全 0 抛异常
                return None
            cats = (series[0].get("categories") or [])[:len(raw_vals)]
            labels = cats if len(cats) == len(raw_vals) else [str(i + 1) for i in range(len(raw_vals))]
            _, texts, _ = ax.pie(raw_vals, labels=labels, autopct="%1.1f%%")
            if font:
                for t in texts:
                    t.set_fontproperties(font)
        else:  # line / area / scatter 等遵循同套 fontproperties 与 max_points 护栏
            for s in series[:12]:
                vals = (s.get("values") or [])[:max_points]
                cats = (s.get("categories") or [str(i + 1) for i in range(len(vals))])[:len(vals)]
                ax.plot(range(len(vals)), [v if v is not None else float("nan") for v in vals],
                        marker="o", label=str(s.get("name") or "Series"))
                ax.set_xticks(range(len(cats)))
                ax.set_xticklabels(cats, rotation=25, ha="right", fontproperties=font)
            if len(series) > 1:
                ax.legend(prop=font)

        if info.get("title"):
            ax.set_title(str(info["title"]).strip(), fontproperties=font)
        # 强制使用 ASCII 负号，避免部分中文字体缺 U+2212 减号字符导致坐标轴乱码
        ax.yaxis.set_major_formatter(lambda x, _: f"{x:g}".replace("\u2212", "-"))
        fig.tight_layout()
        buf = io.BytesIO()
        fig.savefig(buf, format="png")
        return buf.getvalue()
    finally:
        fig.clear()
```

---

## 四、P0 核心二：异步解析/物化任务队列与故障域隔离架构

### 4.1 独立 Postgres 任务表 `relay_material_tasks`（`sql/022_material_data_plane.sql`）

与 `relay_jobs`（推理异步队列）物理隔离，避免长推理任务与文档解析/物化任务互相阻塞，同时 100% 复用经过生产验证的 `FOR UPDATE SKIP LOCKED` + `lease_owner` + `lease_epoch` + `lease_expires_at` 机制，并补齐同步模式查询期对账。

**核心 DDL 示意（`sql/022_material_data_plane.sql`）**：

```sql
-- 1. 扩展 relay_materials 支持数据面解析与复合多模态语义（存量零破坏）
alter table public.relay_materials
    add column if not exists material_kind text not null default 'raw',
    add column if not exists parse_mode text not null default 'none',
    add column if not exists parse_execution text not null default 'none',
    add column if not exists parse_status text not null default 'none',
    add column if not exists parse_version text,
    add column if not exists parse_started_at timestamptz,
    add column if not exists manifest_object_id text references public.relay_objects(id) on delete set null,
    add column if not exists ir_sequence_object_id text references public.relay_objects(id) on delete set null,
    add column if not exists ir_structure_object_id text references public.relay_objects(id) on delete set null,
    add column if not exists parse_task_id uuid,
    add column if not exists recipe_sha256 text,
    add column if not exists declared_modalities jsonb not null default '[]'::jsonb,
    add column if not exists referenced_visual_material_ids jsonb not null default '[]'::jsonb;

alter table public.relay_materials drop constraint if exists relay_materials_kind_check;
alter table public.relay_materials add constraint relay_materials_kind_check check (
    material_kind in ('raw', 'derived_visual', 'materialized_text', 'multimodal_sequence', 'archive_bundle')
);
alter table public.relay_materials drop constraint if exists relay_materials_parse_status_check;
alter table public.relay_materials add constraint relay_materials_parse_status_check check (
    parse_status in ('none', 'queued', 'running', 'ready', 'failed')
);

-- 2. 材料血缘表（追踪源文档 -> 视觉子材料 / 派生复合材料 / 分片）
create table if not exists public.relay_material_lineage (
    derived_material_id text not null references public.relay_materials(id) on delete cascade,
    source_material_id text not null references public.relay_materials(id) on delete restrict,
    source_sha256 text not null,
    relation_kind text not null check (relation_kind in ('parsed_visual', 'materialized_source', 'materialized_part', 'composite_visual_ref')),
    ordinal integer not null default 0,
    created_at timestamptz not null default now(),
    primary key (derived_material_id, source_material_id, relation_kind, ordinal)
);
create index if not exists relay_material_lineage_source_idx
    on public.relay_material_lineage (source_material_id);

-- 3. 独立数据面异步任务表（复用 SKIP LOCKED + Lease/Epoch 模型）
create table if not exists public.relay_material_tasks (
    id uuid primary key default gen_random_uuid(),
    tenant_id text not null,
    conversation_hash text not null,
    execution_pool text not null default 'railway-default',
    task_type text not null check (task_type in ('parse_ir', 'materialize')),
    execution_mode text not null default 'async' check (execution_mode in ('sync', 'async')),
    idempotency_key text not null,
    input_hash text not null,
    target_material_id text references public.relay_materials(id) on delete set null,
    payload_object_id text references public.relay_objects(id) on delete set null,
    status text not null check (status in ('queued', 'leased', 'running', 'succeeded', 'failed', 'cancelled')),
    lease_owner text,
    lease_epoch bigint not null default 0,
    lease_expires_at timestamptz,
    heartbeat_at timestamptz,
    attempt_count integer not null default 0,
    max_attempts integer not null default 3,
    result_summary jsonb,
    error jsonb,
    created_at timestamptz not null default now(),
    started_at timestamptz,
    completed_at timestamptz,
    expires_at timestamptz not null default (now() + interval '7 days')
);
create unique index if not exists relay_material_tasks_idempotency_uq
    on public.relay_material_tasks (tenant_id, task_type, idempotency_key);
create index if not exists relay_material_tasks_pool_queue_idx
    on public.relay_material_tasks (execution_pool, status, created_at asc);
```

配套创建五个原子 Postgres RPC（全表 RLS + 仅授 `service_role`）：
- `claim_material_task_v1(p_worker_id, p_execution_pools, p_lease_seconds)`：先将超限重试（`attempt_count >= max_attempts` 且租约过期）任务收敛为 `failed`，再 `FOR UPDATE SKIP LOCKED LIMIT 1` 抢占 `queued` 或租约过期且可安全重领的异步任务，递增 `lease_epoch` 与 `attempt_count`。
- `renew_material_task_lease_v1(p_task_id, p_worker_id, p_lease_epoch, p_lease_seconds)`：校验 `lease_owner + lease_epoch` 续租。
- `complete_material_task_v1(...)`：单事务校验围栏后，原子写入 `relay_material_tasks.status = 'succeeded'`、`result_summary` 并推进 `relay_materials.parse_status = 'ready'` 及确定性产物对象 ID。
- `fail_material_task_v1(...)`：校验围栏后写入对齐 `RawErrorMeta` 的脱敏错误信封，同步置 `relay_materials.parse_status = 'failed'`。
- `reconcile_material_task_v1(p_task_id_or_material_id, p_tenant_id, p_conversation_hash, p_sync_timeout_seconds)`：查询期对账，收敛因 API 进程崩溃导致 `execution_mode='sync'` 且 `status='running'` 超时滞留的记录，杜绝永久卡死。

### 4.2 Worker 双角色部署与故障域隔离（防 OOM 波及推理 `indeterminate`）

《架构机制说明 10.18.0》第 3、34、64 页高度重视防止容器 OOM 杀死已跨过 `dispatch_started` 的推理请求导致不可恢复的 `indeterminate`。单个加载 `lxml + matplotlib + numpy` 的 Python `spawn` 子进程静态常驻 RSS 约 **120–180 MiB**，若长期与大载荷多模态模型推理共享 512 MiB–1 GiB 容器，存在明显的 OOM 连坐风险。

因此，改造 `app/execution_plane/schedulers/worker_daemon.py` 与 `app/api.py`，确立「**同源码镜像、按角色物理隔离优先 + 合池轻量兼容**」的双形态架构：

1. **角色分离配置（`app/config.py`）**：
   - 新增 `worker_role: Literal["all", "inference", "material"] = "all"`、`worker_material_execution_pools: str = "railway-default"` 与可选 `material_worker_wake_url: str | None = None`；
   - **生产推荐形态（物理故障域隔离）**：使用同一 Docker 镜像启动两个独立服务——`relay-worker`（`WORKER_ROLE=inference`，零 matplotlib/lxml 加载，专注消费 `relay_jobs`，推理零连坐 OOM）与 **`relay-material-worker`**（`WORKER_ROLE=material`，专职消费 `relay_material_tasks`，独立内存配额、独立 `/wake` 唤醒与独立弹性扩缩容）；
   - **开发/轻量形态（合池运行）**：`WORKER_ROLE=all` 在同一进程中通过 `asyncio.gather` 并行启动推理主循环与 `_run_material_task_loop()`，默认保守配置 `material_cpu_pool_workers=1` 并开启空闲回收，兼顾低成本与稳定运行。
2. **`/wake` 路由与 Drain/Quiescent 门控闭环**：
   - API 侧 `WorkerWakeNotifier` 按路由分流：推理任务唤醒 `effective_worker_wake_url`，材料任务入队后显式唤醒 `effective_material_worker_wake_url`（未单独配置独立材料 Worker 时自动复用默认 `effective_worker_wake_url`）；
   - 在 `RelayWorker` 中维护 `self._active_material_tasks: int = 0`（纳入 `lifecycle_state`）；
   - 当 `worker_role in {"all", "material"}` 时，`_has_unfinished_pool_job()` **必须同步检查 `relay_material_tasks`** 中是否存在 `status in ('queued', 'leased', 'running')` 的未终态任务，任何材料任务未排空前**严禁进入 `_wait_quiescent()`**；材料任务完成后同样刷新 `worker_post_job_grace_seconds` 宽限，平滑承接连续解析 → 物化节奏。

### 4.3 CPU 密集隔离、空闲自动回收与事件循环保护

OOXML/lxml 解析、PDF 提取与 matplotlib 图表渲染均属长时间占用 GIL 的 CPU 密集操作，若直接运行在 `asyncio` 事件循环或线程池中会直接饿死心跳续租协程与 `/health` 探针。

**工程实施方案**：
- **分层执行隔离**：轻量纯文本分块与小切片读取使用 `asyncio.to_thread` 降低序列化开销；**DOCX OOXML 解析、PDF 提取与 matplotlib 图表渲染必须投递至独立进程池**；
- **强制 `spawn` 上下文**：Linux Python 3.12 容器主进程已启动 `asyncio` 与 `httpx` 连接池，默认 `fork` 极易触发锁死锁，**必须显式指定 `multiprocessing.get_context("spawn")`**；
- **空闲自动回收 + 单子进程任务上限**：配置 `max_tasks_per_child=20` 防止 lxml/matplotlib 堆碎片爬坡；同时引入 **`material_cpu_pool_idle_shutdown_seconds=60.0`**，进程池空闲满 60 秒后自动 `shutdown(wait=False)` 销毁全部常驻子进程并释放 150–300 MiB RSS，新任务到达时按需拉起；
- **独立心跳、空闲回收与崩溃自愈骨架（关键示意代码）**：

```python
# app/materials/data_plane/task_runner.py
from __future__ import annotations
import asyncio
import multiprocessing as mp
import time
from concurrent.futures import ProcessPoolExecutor, BrokenProcessPool
from contextlib import suppress

class MaterialTaskRunner:
    def __init__(self, repo, storage, settings):
        self.repo = repo
        self.storage = storage
        self.settings = settings
        self._pool: ProcessPoolExecutor | None = None
        self._in_flight_cpu = 0
        self._last_cpu_used_mono = 0.0

    def _ensure_pool(self) -> ProcessPoolExecutor:
        if self._pool is None:
            self._pool = ProcessPoolExecutor(
                max_workers=self.settings.material_cpu_pool_workers,
                mp_context=mp.get_context("spawn"),
                max_tasks_per_child=self.settings.material_cpu_max_tasks_per_child,
            )
        return self._pool

    def maybe_reap_idle_pool(self) -> None:
        """空闲超时即回收 spawn 子进程，避免 matplotlib/numpy 常驻吃内存。"""
        if self._pool is None or self._in_flight_cpu > 0:
            return
        idle_limit = float(self.settings.material_cpu_pool_idle_shutdown_seconds)
        if idle_limit > 0 and (time.monotonic() - self._last_cpu_used_mono) >= idle_limit:
            pool, self._pool = self._pool, None
            pool.shutdown(wait=False, cancel_futures=True)

    async def run_cpu_bound(self, fn, *args, timeout_seconds: float):
        loop = asyncio.get_running_loop()
        pool = self._ensure_pool()
        self._in_flight_cpu += 1
        try:
            return await asyncio.wait_for(
                loop.run_in_executor(pool, fn, *args),
                timeout=timeout_seconds,
            )
        except BrokenProcessPool:
            # 极端文件引发子进程 OOM/SIGKILL 时自动丢弃坏池，不影响主 Worker 与推理进程
            if self._pool is pool:
                self._pool = None
            pool.shutdown(wait=False, cancel_futures=True)
            raise RuntimeError("MATERIAL_CPU_WORKER_CRASHED")
        finally:
            self._in_flight_cpu -= 1
            self._last_cpu_used_mono = time.monotonic()

    async def execute_claimed_task(self, task: dict, worker_id: str) -> None:
        task_id, epoch = str(task["id"]), int(task["lease_epoch"])
        lease_lost = asyncio.Event()

        async def _heartbeat() -> None:
            while not lease_lost.is_set():
                await asyncio.sleep(self.settings.material_task_heartbeat_seconds)
                ok = await self.repo.renew_material_task_lease(
                    task_id=task_id, worker_id=worker_id,
                    lease_epoch=epoch, lease_seconds=self.settings.material_task_lease_seconds,
                )
                if not ok:
                    lease_lost.set()
                    return

        hb_task = asyncio.create_task(_heartbeat())
        try:
            result = await self._dispatch_task_body(task, lease_lost)
            if lease_lost.is_set():
                return  # 已失租，放弃提交，由新 epoch 幂等接管
            await self.repo.complete_material_task(
                task_id=task_id, worker_id=worker_id, lease_epoch=epoch, **result
            )
        except Exception as exc:
            if not lease_lost.is_set():
                await self.repo.fail_material_task(
                    task_id=task_id, worker_id=worker_id, lease_epoch=epoch, error=exc
                )
        finally:
            lease_lost.set()
            hb_task.cancel()
            with suppress(asyncio.CancelledError):
                await hb_task
```

---

## 五、P0 核心三：声明式配方物化引擎与防 OOM 落盘设计

### 5.1 配方物化接口契约：`POST /v2/materials/materialize`

上层控制面不再拼装正文或 Base64，仅向 `POST /v2/materials/materialize`（必填 `Idempotency-Key` 与 Owner Headers）发送数 KB 声明式配方（与解析同样遵守「`execution_mode="auto"` 执行前静态锁定、`sync` 超时绝不静默转 `async`」铁律）：

```json
{
  "tenant_id": "t_001",
  "conversation_hash": "conv_abc",
  "execution_mode": "auto",
  "purpose": "archive",
  "output_kind": "ordered_multimodal_sequence",
  "max_part_bytes": 3145728,
  "inline_sections": [
    {
      "position": "before_entries",
      "section_id": "header_meta",
      "container_tag": "CONTEXT_HEADER",
      "content": "{\"index_version\":\"1.0\"}"
    }
  ],
  "entries": [
    {
      "source_material_id": "mat_src_docx_01",
      "container_tag": "SOURCE_FILE",
      "container_attrs": {"id": "MAT01", "role": "candidate", "slot": "A"},
      "unit_tag": "UNIT",
      "unit_attr_overrides": {
        "doc1.docx#B00012": {"ref_tag": "A-EV01"}
      },
      "filter": {
        "source_refs": null,
        "object_types": ["text", "table", "image", "chart"]
      },
      "include_integrity_block": true,
      "visual_handling": {
        "mode": "interleaved_ref",
        "anchor_meta_fields": ["source_ref", "asset_id", "caption", "mime_type"]
      }
    }
  ]
}
```

**三种输出物化模式（`output_kind`）**：
1. **`ordered_multimodal_sequence`（P0 默认推荐，一等契约）**：产出 `material_kind="multimodal_sequence"` 的不可变复合对象（见第六章），将文本块与视觉子 `material_id` 严格按原序交错编排，直接供控制面认证后的全部 6 套协议适配器统一只读消费。
2. **`single_copy_text`**：产出纯文本推理视图（`material_kind="materialized_text"`, `content_type="text/plain; charset=utf-8"`），视觉对象以 `[ASSET_META ...]` 文本锚点占位，关联视觉子 `material_id[]` 单独列在回执中，兼容纯文本推理或拆分作用域挂载场景。
3. **`archive_bundle`**：产出归档快照（`material_kind="archive_bundle"`），包含结构索引、三维完整性声明、原件哈希引用与可选单拷贝正文。

**物化成功回执（同步直返或经由 `GET /v2/materials/tasks/{task_id}` 获取）**：
返回 `derived_material_id`、`part_material_ids[]`、`manifest_material_id`（多分片时）、`recipe_sha256`、`content_sha256`、`total_bytes`、`total_chars`、`estimated_tokens`、`referenced_visual_material_ids[]`、`source_lineage[]` 与 `accounting`（`source_unit_count == materialized_unit_count`, `omitted_unit_count == 0`）。

### 5.2 防 OOM 实用架构与确定性分片落盘（不重造存储底层）

现网 `SupabaseObjectStorage` 为整对象读写（文档 13.2 节已明确），P0 无需重写底层流式分块上传，通过**三项实用护栏**即可将百万字物化内存峰值钉死在单片上限内：

1. **严禁并发全量加载，强制顺序逐源消费**：
   - 物化启动前，通过一次轻量批量查库（`get_materials_map`）核验全部 `entries[].source_material_id` 的归属权（`tenant_id + conversation_hash`）、`parse_status == "ready"` 与 `sha256`，任一源缺失、越权或未就绪即刻 Fail-Closed 阻断；
   - 进入组装循环后，**严格采用 `for entry in recipe.entries:` 顺序逐源拉取**单个 `ir-sequence.jsonl`，核验对象 `sha256` 后逐行迭代消费，消费完毕立即 `del raw_jsonl` 释放引用，**严禁 `asyncio.gather` 并发加载多篇源文档 IR**。
2. **启用 `max_part_bytes` 在完整 `UNIT` 边界切分 + 确定性内容寻址落盘**：
   - `max_part_bytes` 默认设为 **`3 MiB`（允许配置 `512 KiB`–`8 MiB`）**，与现网 Runtime 动态装箱目标体积（`material_prefetch_bin_target_bytes = 4 MiB`）天然对齐；
   - 每追加一个完整 `UNIT` 前预估字节增量：若 `part_bytes > 0 and part_bytes + est_bytes > max_part_bytes`，立即在当前**完整 `UNIT` 边界**封片（绝不截断单个段落/表格；极端超大单 `UNIT` 如巨表允许独占一片，受 16 MiB 单对象硬上限保护并透明记录）；
   - **确定性寻址键与 `upsert=True`（红线对齐）**：每片生成确定性标识 `part_object_id = f"obj_matpart_{stable_hash(recipe_sha256, part_index)}"` 与 `part_material_id = f"mat_part_{stable_hash(recipe_sha256, part_index)[:24]}"`，调用 `storage.put_bytes(..., upsert=True)` 落盘并立即清空内存缓冲。即使任务中途失租重领，重新落盘严格命中同一对象键，零孤儿文件。
3. **内存峰值定量护栏与核心骨架**：
   - 单任务峰值增量严格受控于：`Peak_RSS ≈ 单源 ir-sequence.jsonl 体积 + 单片缓冲区 (3 MiB) + 序列化副本 (~3 MiB)`，合并 120 万字多文档时峰值增量稳定钉死在 **20 MiB 以内**，配合容器 `MALLOC_ARENA_MAX=2` 与 `MALLOC_MMAP_THRESHOLD_=131072` 释放即归还内核。

```python
# app/materials/data_plane/materializer/engine.py (顺序逐源 + UNIT 边界确定性分片示意)
async def materialize_sequentially(recipe, recipe_sha256: str, sources_meta, storage, repo, *, max_part_bytes: int):
    part_buf, part_bytes, part_ids = PartAccumulator(recipe.output_kind), 0, []
    for entry in recipe.entries:  # 严禁并发拉取多份源 IR
        raw_jsonl = await storage.read_verified_object(sources_meta[entry.source_material_id]["ir_sequence_object_id"])
        for line in raw_jsonl.splitlines():
            unit = json.loads(line)
            if not entry.matches_filter(unit):
                continue
            rendered, est_bytes = render_unit_with_safe_attrs(unit, entry)
            if part_bytes > 0 and part_bytes + est_bytes > max_part_bytes:
                part_ids.append(await flush_deterministic_part(
                    part_buf, recipe_sha256=recipe_sha256, part_index=len(part_ids), storage=storage, repo=repo
                ))
                part_buf.reset()
                part_bytes = 0
            part_buf.append(rendered)
            part_bytes += est_bytes
        del raw_jsonl  # 单源消费完毕立即释放引用
    if not part_buf.is_empty():
        part_ids.append(await flush_deterministic_part(
            part_buf, recipe_sha256=recipe_sha256, part_index=len(part_ids), storage=storage, repo=repo
        ))
    return part_ids
```

### 5.3 确定性幂等、属性安全转义与无损核账

- **强幂等 `recipe_sha256`**：覆盖「规范化配方 JSON + 有序 `(source_material_id, source_sha256, parse_version)` 元组 + 物化引擎版本」。同 `tenant_id + idempotency_key` 重放且 `recipe_sha256` 一致返回既有结果；配方或任一源内容变更严格返回 `409 IDEMPOTENCY_CONFLICT`。
- **防标签注入安全转义**：`container_tag`/`unit_tag` 仅允许匹配 `^[A-Z][A-Z0-9_]{1,40}$`；属性键名限制合法标识符，属性值强制转义换行、方括号 `[]` 与双引号并限制长度，防止恶意文件名闭合 `[UNIT ...]` 污染上下文边界。
- **Fail-Closed 完整性守卫**：物化落盘前强制校核 `expected_selected_units == emitted_units`、`omitted_unit_count == 0`、全部引用视觉子 `material_id` 存在且 `sha256` 一致；核账失败直接中止任务并拒绝发布 `derived_material_id`。

---

## 六、P0 核心四：原序多模态交错一等契约与四层受控闭环

本章严格对照《架构机制说明 10.18.0》第 93 页闭环标准，确保「有序多模态序列（`multimodal_sequence`）」完整贯通**控制面 → 执行面 → 运行时 → 协议适配层 → 结果原子提交**全部五段受控环节。

### 6.1 「有序多模态序列」复合对象契约

为同时守住文档原序保真、多厂商一致性并避免拆出数百碎片 `material_id` 导致查库与绑定爆炸，将 `multimodal_sequence` 定义为一等不可变材料：

- **标识字段**：`relay_materials.material_kind = "multimodal_sequence"`、`content_type = "application/vnd.relay.multimodal-sequence+json"`、`declared_modalities`（如 `["text", "image"]`）、`referenced_visual_material_ids`（按首次出现去重有序记录全部内嵌视觉子 `material_id`）。
- **复合 Payload 结构（`schema_version: "relay-multimodal-sequence/1"`）**：

```json
{
  "schema_version": "relay-multimodal-sequence/1",
  "part_index": 0,
  "part_count": 1,
  "declared_modalities": ["text", "image"],
  "referenced_visual_material_ids": ["mat_vis_001", "mat_vis_002"],
  "parts": [
    {
      "ordinal": 1,
      "kind": "text",
      "text": "[SOURCE_FILE id=\"MAT01\" filename=\"方案A.docx\"]\n[UNIT ref=\"方案A.docx#B00001\"]\n正文段落一..."
    },
    {
      "ordinal": 2,
      "kind": "visual_ref",
      "material_id": "mat_vis_001",
      "asset_kind": "image",
      "mime_type": "image/png",
      "sha256": "9f86d081...",
      "source_ref": "方案A.docx#IMG0001@B00003",
      "caption": "图 1：系统架构图"
    },
    {
      "ordinal": 3,
      "kind": "text",
      "text": "[UNIT ref=\"方案A.docx#B00004\"]\n如图所示，核心流程包含...\n[/SOURCE_FILE]"
    }
  ]
}
```

- **相邻纯文本合并策略**：物化引擎自动将连续纯文本/表格 `UNIT` 合并进同一 `kind="text"` part（完整保留 `[UNIT ...]` 标记与边界），仅在视觉锚点处切出 `kind="visual_ref"` part，将 20 万字含 15 张图的文档收敛为约 31 个有序 Part。

### 6.2 控制面（Control Plane）：`ProtocolProfile` 能力声明与静态认证闭环

严格杜绝在 Adapter 中私自硬编码能力分支，在控制面完成显式认证与快照冻结：

1. **扩展 `ProtocolProfile` 契约（`app/control_plane/definitions.py`）**：
   - 新增三项纯协议级声明字段（与具体渠道、账号无关）：
     - `supports_composite_multimodal_sequence: bool = False`（默认关闭，对完成适配与验证的 6 套协议显式置 `True`）；
     - `supported_material_placement_versions: tuple[str, ...] = ("material-placement/2",)`（升级认证后扩展为 `("material-placement/2", "material-placement/3")`）；
     - `composite_interleaved_part_kinds: tuple[str, ...]`（声明复合材料展开后的合法 Wire Part 类型集合，如 `moonshot_chat` 显式声明复合材料在 `user.content[]` 投影 `("text", "image_url")`，与旧扁平 `file-extract` 走 `system` 路径在契约层清晰区分）。
2. **编译器静态门禁（`app/control_plane/governance/snapshot_compiler.py` & `deployment_validation.py`）**：
   - 在离线编译与启动校验阶段强制核验：`supports_composite_multimodal_sequence=True` 的 `ProtocolProfile` 必须同时声明 `material-placement/3`、合法非空的 `composite_interleaved_part_kinds` 以及已注册的只读投影器；校验通过后固化进深度只读的 `ImmutableConfigSnapshot`，API 与 Worker 100% 消费同一份认证快照。

### 6.3 执行面（Execution Plane）：联合模态准入、Session 级冻结 `material-placement/3` 与 `ContextPlan` 指纹

1. **禁止未物化原件与展开联合模态校验（`app/execution_plane/acceptance_support.py` & `admission.py`）**：
   - `_validate_materials_for_route` 首先拦截 `purpose == "source_document"` 返回 `409 SOURCE_DOCUMENT_REQUIRES_MATERIALIZE`；
   - 对 `material_kind == "multimodal_sequence"`：先校验目标冻结 `ProtocolProfile.supports_composite_multimodal_sequence` 为 `True`，再展开 `declared_modalities`（如 `{"text", "image"}`）逐一执行 `_material_supported_by_contract` 校验（不支持图片时返回既有脱敏中文 `MATERIAL_MODALITY_UNSUPPORTED`，绝不因外层是 JSON 误放给纯文本模型）；
   - `prefetch_materials_for_validation` 自动将 `referenced_visual_material_ids` 并入同一批并发查库，在路由候选评分（`qualify_candidates_with_details`）阶段一次性核验**复合本体 + 全部子视觉材料**的跨渠道可达性（`material_reachability`）。
2. **Session 创建期冻结 `material-placement/3`，严禁既有会话中途静默升级（红线收紧）**：
   - **新建 Session（`app/execution_plane/session_manager.py`）**：当所选供应的 `ProtocolProfile` 认证支持 `material-placement/3` 且 `settings.material_placement_mode != "legacy_v1"` 时，在 `session.metadata._relay_material_placement` 永久冻结 `{"contract_version": "material-placement/3"}`（`material-placement/3` 对普通扁平材料天然执行 1:1 展开，零额外开销）；
   - **存量老 Session 零漂移保护**：既有按 `material-placement/2` 冻结的老 Session 终身沿用 `sql/013` 的 `*_v89` RPC；若调用方在老 `material-placement/2` Session 中提交了 `multimodal_sequence`，`RequestAcceptor` 受理期直接 Fail-Closed 返回 **`409 MATERIAL_PLACEMENT_UPGRADE_REQUIRED`**（提示新建 Session），**绝不在中途动态改写既有会话的 placement 契约或混杂两代发生账本**。
3. **`ContextPlan` 与 `request_hash` 复合内容真值冻结（`app/execution_plane/context_planner.py` & `request_identity.py`）**：
   - 严守执行面受理期不查运行时 Provider Binding 的红线，同时把复合材料及其全部子视觉的**不可变内容真值**纳入 `ContextPlan` 分段指纹与 `request_hash`：
     `composite_identity = (material_id, composite_sha256, tuple((cid, child_sha256) for cid in referenced_visual_material_ids))`；
   - 由此确保既不漏检子视觉替换，又使逻辑请求身份与运行时动态 `fileUri`/Signed URL 彻底正交隔离。

### 6.4 运行时（Runtime）：封章前复合展开、缓存双模式协同与 `material-placement/3` 双围栏封存

1. **封章前统一展开与子视觉批量绑定（`app/runtime/composite_expander.py` & `app/runtime/material_binder.py`）**：
   - **全部展开前移至 `not_sent` 封章前（红线收紧）**：新增 Runtime 组件 `CompositeMaterialExpander`，在 `MaterialBinder.freeze_for_request` 与 `MaterialResolver.prefetch_for_dispatch` 阶段即完成复合 JSON 读取、`sha256` 防篡改校验、`parts[]` 合法性核验与子视觉全量去重绑定；
   - **产出冻结 `sealed_ordered_parts` 纳入 `seal_hash`**：Runtime 在封章前构造不可变序列 `sealed_ordered_parts: tuple[SealedOrderedPart, ...]`（见下节数据结构，对旧扁平材料自动封装为 1:1 单元素），直接写入 `SealedDispatchBundle` 并纳入 `dispatch_input_digest()` 计算 `seal_hash`；
   - **守住「封章后零额外存储读取」红线**：`prefetch_for_dispatch` 在 `AtomicDispatchSeal` 之前将全部需内联消费的复合文本与内联子视觉字节完成装箱预取与 SHA-256 校验，并由 `_expected_dispatch_object_reads` 挂载精准的引用计数滑动窗口回收预算；若需内联字节总量超出 `material_prefetch_max_total_bytes`（64 MiB）且无法按合同转走 `fileUri`/`external_signed_url`，在 `not_sent` 阶段直接 Fail-Closed 抛出 `MATERIAL_INLINE_PREFETCH_BUDGET_EXCEEDED`，**严禁静默跳过预取而在 `dispatch_started` 封章后回源读对象存储**。
2. **增量 `material-placement/3` 突破 1:1 封章与提交限制（`sql/023_composite_material_placement.sql`）**：
   - 保留 `sql/013` 的 `*_v89` 零变动以服务存量 `material-placement/2` 会话；针对冻结为 `material-placement/3` 的新 Session，新增版本化 RPC：`accept_relay_request_v110`、`seal_materials_and_dispatch_v110`、`complete_material_request_v110` 与 `seal_continuation_context_v110`：
     - 逻辑层 `EffectiveMaterialPlacementPlan` 仍以顶层 `current_effective_material_ids` 为去重与历史继承单位（多轮会话中复合材料自动收敛为 `historical_only`）；
     - 物理发生账本 `material_occurrences[]` 支持 1 个顶层 `logical_material_id` 展开为 `K` 条有序记录（新增 `logical_material_id`、`sub_ordinal`、`part_kind`、`bound_material_id` 字段），校验连续 `part_index = 0..M-1` 与 `part_digest == stable_hash(current_parts[part_index])`；
     - `seal_materials_and_dispatch_v110` 事务性锁定并写入 `relay_material_pins`：**顶层复合 `relay_materials` 行 + 全部引用子视觉 `relay_materials` 行 + 全部子视觉 `provider_material_bindings` 行**，触发器 `protect_pinned_material_v89` 自动提供在途防删/防改硬保护；
     - `ContinuationBinder`（`app/runtime/continuation_binder.py`）计算状态续接锚点有效期时，将覆盖复合材料下**所有子视觉 `provider_material_bindings.expires_at`** 纳入最小值收敛，确保父锚点在任一子视觉（如 Gemini Files API 48 小时）过期前平滑淘汰。
3. **Gemini 显式缓存双模式与 `explicit` 小材料内联协同（红线对齐）**：
   - **严禁跨消息拆附件凑缓存**：复合材料展开后的交错文本与视觉严格归属同一 `User Content`，绝不破坏原始图文分组与轮次拓扑；
   - **`inline_bytes_only` 供应（如 AIHubMix，60 MiB 预算）**：在总内联预算与传输合同允许内，复合材料中的文本与小体积视觉子块以 `inlineData` 绑定，从而合法满足 Layout/10 原生历史前缀切片进入 `CachedContent`；一旦任一视觉子块超预算走 `fileData`（`fileUri`/`external_signed_url`），则严格遵守 `gemini_native_prefix.py` 既有的 `native_prefix_file_reference_not_authorized` 规则安全降级走隐式前缀或无缓存推理；
   - **`file_uri_allowed` 供应（如 Google 官方直连）**：官方 `fileUri` 子视觉按固定 URI 元数据开销计入 `cachedContents`，豁免 60 MiB 内联预算裁剪；
   - **`explicit` 轮次小材料单次内联**：当 `context_policy == "explicit"` 且有效协议为 `gemini_native` 或 `moonshot_chat` 时，若当轮复合本体 + 全部子视觉总字节 ≤ `auxiliary_inline_max_bytes`（4 MiB），整体走单次内联免外部上传；超阈值则走标准 Provider Binding 通道。

### 6.5 六套协议适配器：零结构解析、纯只读消费已封存交错 Part 流

`SealedDispatchBundle` 在 Runtime 封章阶段即固化不可变的 `sealed_ordered_parts: tuple[SealedOrderedPart, ...]`（字段如下，纯只读数据，协议适配层不再解析复合 JSON、不私自查库或触发外部读取）：

```python
# app/runtime/contracts.py (随 SealedDispatchBundle 冻结并纳入 seal_hash)
@dataclass(frozen=True)
class SealedOrderedPart:
    part_index: int                            # 对应 Wire User Content 中的严格槽位下标
    logical_material_id: str                   # 顶层复合 material_id（旧扁平材料即自身）
    sub_ordinal: int                           # 复合序列内序（旧扁平材料为 0）
    kind: Literal["text", "visual", "document"]
    text_object_id: str | None = None          # kind == "text" 且文本位于预取缓存时指向已验对象
    text_slice: tuple[int, int] | None = None  # 复合文本对象中的 UTF-8 字节/字符起止区间
    text_sha256: str | None = None             # 文本片段完整性摘要
    binding: dict[str, Any] | None = None      # kind in {"visual", "document"} 时的已封存子绑定快照
    mime_type: str | None = None
    filename: str | None = None
    source_ref: str | None = None
```

- **6 套协议适配器纯只读投影矩阵**（旧扁平材料自动封装为 1:1 `SealedOrderedPart`，行为与 `10.18.0` 逐字节一致）：

| 协议适配器 | `kind="text"` 只读投影 | `kind="visual"` 只读投影 | 关键适配要点 |
| :--- | :--- | :--- | :--- |
| **`gemini_native`** (`gemini_wire.py`) | `{"text": text}` | `project_material_part(part.binding)`（`fileData` / `inlineData`） | `project_current_user_content` 直接遍历 `sealed_ordered_parts`，与 `gemini_native_prefix.py` 和封章前校验 100% 同源 |
| **`gemini_interactions`** (`gemini_interactions_wire.py`) | 复用 `project_current_user_content` 转为 Interactions step | 同左（`fileData`/`inlineData`） | 保持与 `gemini_native` 同源投影，守护 Multi-turn Delta 与尾部 Schema 引导不破链 |
| **`responses_v2`** (`responses_wire.py`) | `{"type": "input_text", "text": text}` | `{"type": "input_image", "image_url": url_or_data_uri}` | `project_responses_current_user_item` 按 `part_index` 顺序投影，保留末尾 `query` 位置不变 |
| **`claude_messages`** (`claude_messages.py`) | `{"type": "text", "text": text}` | `{"type": "image", "source": {"type": "base64", ...}}` | `_user_content` 按序构造 `content[]`，保持 Breakpoint 挂载在末尾合法块 |
| **`chat_completions`** (`chat_completions.py`) | `{"type": "text", "text": text}` | `{"type": "image_url", "image_url": {"url": "data:..."}}` | `_user_content` 含视觉时输出标准多模态数组，纯文本时保持高效拼接 |
| **`moonshot_chat`** (`moonshot_chat.py`) | **复合材料（按控制面 Profile 授权）**：`{"type": "text", "text": text}` 放入 `user.content[]` | **复合材料**：`{"type": "image_url", "image_url": {"url": "ms://..."}}` 放入同一 `user.content[]` | **核心修正**：复合材料按认证 Profile 在 `user.content[]` 内严格图文交错，彻底消除旧版文本进 `system`、图片进 `user` 的原序错位；旧扁平 `file-extract` 材料仍保留原 `system` 兼容 |

---

## 七、P1 规划：通用无状态只读原语（`scan` 与 `slice`）

P0 上线后立即根治 40 万字报错与派生视觉中转瓶颈；P1 补齐两个**零状态、零落盘、纯通用**只读原语，彻底堵住 Dify 控制面为「注入审计、证据级别规则初筛、局部原文摘取或后置忠实度核对」而拉取百万字全文的最后理由。

### 7.1 通用规则扫描原语：`POST /v2/materials/scan`

- **定位**：业务无关的受控正则/子串匹配引擎，**Relay 不内置任何 Prompt Injection 词库或业务策略**，所有规则由调用方动态传入。
- **核心入参**：
  - `material_ids: list[str]`（上限 32 个，强制 Owner 权限校验，支持解析后的源材料 `ir-sequence.jsonl` 或物化文本/复合材料）；
  - `rules: list[{rule_id, pattern, mode: "regex"|"literal", flags: ["IGNORECASE"|"MULTILINE"], target_object_types: list[str]|None, max_hits_per_rule: int = 20}]`；
  - `excerpt_radius: int = 80`（硬上限 `120`，确保单命中摘录总长 ≤ 240 字符）。
- **ReDoS 与资源安全护栏**：
  1. 入参限额：单次最多 `50` 条规则，单条 `pattern` ≤ `500` 字符；
  2. 使用 `regex` 库原生 `timeout`（单单元单规则 `timeout=0.05s`）叠加整次扫描硬超时（默认 `10s`），对检测出的危险嵌套量词在编译期直接返回 `400 SCAN_PATTERN_UNSAFE`；
  3. 顺序逐源按行读取 `ir-sequence.jsonl` 扫描（严禁并发全量加载）；命中总数达硬上限（如 `500` 条）即截停并显式标注 `truncated_by_hit_limit: true`。
- **结构化回执**：`{results: [{material_id, rule_id, source_ref, object_type, char_span: [start, end], excerpt}], scanned_units, duration_ms}`。

### 7.2 精准切片读取原语：`POST /v2/materials/{material_id}/slice`

- **定位**：按 `source_ref` 列表、对象类型或 Unicode 字符区间提取精准原文，支撑小体量任务需求读取、反证核验与引用忠实度审计。
- **核心入参**：`source_refs: list[str]` / `object_types: list[str]` / `char_ranges: list[{start: int, end: int}]`（三选一或组合）；`context_radius_units: int = 0`（上限 `3`）；`max_total_chars: int = 40000`（服务端硬上限 `120000`）。
- **Fail-Closed 超限语义**：按序读取 `ir-sequence.jsonl` 提取目标对象文本并计算每片 `excerpt_sha256` 与实际 Unicode 区间；一旦累计字符数超过 `max_total_chars`，**立刻返回 `413 SLICE_LIMIT_EXCEEDED`**（附超限统计与缩小建议），**严禁静默截断返回半截正文**。

---

## 八、安全加固、工程落地清单与验收门禁

### 8.1 安全加固、脱敏规范与既有缺口收口

1. **文档解析防攻击护栏**：
   - DOCX Zip 校验强化：`MAX_ENTRIES=6000`、`MAX_ENTRY=30 MiB`、`MAX_UNCOMPRESSED=120 MiB`，新增**单条目最大压缩比检查（≤ 100:1 防 Zip Bomb）**、禁止加密 ZIP（`flag_bits & 0x1`）、禁止重复条目名与路径穿越（`..` 或绝对路径）；
   - `lxml` 强制 `XMLParser(resolve_entities=False, no_network=True, huge_tree=False, recover=True)`，阻断 XXE 与实体膨胀攻击。
2. **顺带修复 `safe_fetch.py` 非 2xx 无界读取隐患**：
   - 修复架构文档 13.2 节指出的 `app/materials/safe_fetch.py` 第 98 行非 2xx 错误直接 `await response.aread()` 无上限问题，改为流式限长读取（诊断截断上限 `1 MiB`），同时守住原始错误诊断所需状态码与摘要。
3. **日志与校验错误严格脱敏（对齐 10.18.0 第 12.4 节）**：
   - 数据面全部 Pydantic 入参校验失败统一复用 `app/api_v2/router.py::_validation_error_summary`（`include_input=False`），**严禁将 `content_base64`、`source_url` 鉴权 Query 或配方 `inline_sections` 正文回显进日志或 422 响应**；
   - `relay_material_tasks.error` 严格对齐 `RawErrorMeta` 结构化分类（`source` 区分 `"relay_data_plane"` / `"material_source"` / `"dependency"` / `"relay_recovery"`），遵循「热路径零增量、失败单点完整、有界且脱敏」日志红线。
4. **启动期 Schema 兼容探针与 RLS 硬隔离**：
   - 仿照 `app/v2_repository.py::verify_continuation_schema_at_startup`，新增 `verify_material_data_plane_schema_at_startup`，启动期探查 `sql/022` 与 `sql/023` 表/列/RPC 就绪性，缺失时精确告警并在请求数据面新端点时 Fail-Closed 拦截；
   - `relay_material_tasks`、`relay_material_lineage` 全量开启 Postgres RLS，撤销 `anon`/`authenticated`，所有查库、物化源引用、`scan`、`slice` 强制核验 `tenant_id + conversation_hash`。

### 8.2 P2 生命周期 GC 与存储成本治理

复用 Worker 既有 `_maybe_reap_continuation_anchors` 节流模式，在 P2 新增 `reap_expired_material_artifacts`：
- 仅回收超过 `expires_at`（默认 7 天，按 `purpose` 分级可配）且同时满足**三重零引用条件**的材料：① 不在任何活跃 `relay_sessions.material_manifest` 中；② 无任何 `active`/`held` 状态 `relay_material_pins`（由数据库触发器 `protect_pinned_material_v89` 提供硬兜底）；③ 未被尚未过期的子血缘引用；
- 按「先删对象存储 → 再标库记录 `deleted` → 最后清理过期任务行」顺序幂等推进。

### 8.3 代码目录规划、依赖与配置变更清单

#### 新增与修改模块布局

```text
app/
├── api.py                                   # 注入 MaterialDataPlaneService 与双路 /wake 唤醒路由
├── api_v2/router.py                         # 扩展 POST /v2/materials；新增 /manifest、/materialize、/tasks/{id}、/scan、/slice
├── v2_models.py                             # 新增 MaterialPurpose='source_document'、ParseMode、MaterializeRequest、Scan/Slice 模型
├── v2_repository.py                         # 新增 relay_material_tasks/lineage RPC、sync对账 RPC 与启动 Schema 探针
├── config.py                                # 新增 worker_role、材料池、spawn 进程池空闲回收、分片上限与扫描超时配置
├── control_plane/                           # 【架构闭环补齐：控制面能力认证】
│   ├── definitions.py                       # ProtocolProfile 新增 supports_composite_multimodal_sequence 与 placement 版本声明
│   └── governance/
│       ├── snapshot_compiler.py             # 编译期校验复合多模态能力 ∩ placement/3 ∩ 已注册投影器
│       └── deployment_validation.py         # 启动校验快照对复合多模态与 placement/3 的兼容性
├── materials/
│   ├── ingress.py                           # 支持 source_document 语义、sync/async 静态锁定与解析触发
│   ├── resolver.py                          # prefetch_for_dispatch 覆盖复合材料与内联子视觉（超预算封章前 Fail-Closed）
│   ├── safe_fetch.py                        # 顺带修复非 2xx aread() 无界读取隐患
│   └── data_plane/                          # 【独立正交数据面中间层】
│       ├── __init__.py
│       ├── parsing/
│       │   ├── base.py                      # 统一 DocumentIR / ParsedDocument / ObjectIndex 契约
│       │   ├── docx_parser.py               # 剥壳重构自 docx_intelligence-0.2.0 core/docx_ir.py
│       │   ├── chart_renderer.py            # OO Figure/FigureCanvasAgg + CJK 字体 + ASCII 负号无状态渲染器
│       │   ├── text_parser.py               # TXT/MD 确定性分块与大纲提取
│       │   ├── pdf_parser.py                # PDF 页/段分块与扫描页三维完整性告警
│       │   └── integrity.py                 # 吸收自 projection_delivery.py 的无损计数核账
│       ├── materializer/
│       │   ├── recipe.py                    # 配方校验、recipe_sha256、标签/属性安全转义
│       │   ├── engine.py                    # 顺序逐源读 IR + max_part_bytes 完整 UNIT 边界 + 确定性内容寻址落盘
│       │   └── composite.py                 # 有序多模态序列复合对象构建与校验
│       ├── inspector/                       # 【P1】
│       │   ├── scanner.py                   # 无状态正则扫描与 ReDoS 防护
│       │   └── slicer.py                    # 按 source_ref / 区间精准切片读取
│       └── task_runner.py                   # spawn 进程池、60s 空闲回收、心跳续租、子视觉托管与崩溃自愈
├── core/
│   └── material_placement.py                # 兼容 material-placement/2 并扩展 material-placement/3 1:N 核验
├── execution_plane/
│   ├── session_manager.py                   # 新建 Session 时按控制面认证冻结 material-placement/3
│   ├── request_acceptor.py                  # 老 placement/2 会话拒收复合材料 (409)；冻结复合内容真值指纹
│   ├── acceptance_support.py                # 拦截 source_document 直连；展开联合模态与子视觉可达性校验
│   ├── context_planner.py                   # ContextPlan 纳入复合本体 + 子视觉 sha256 语义指纹
│   ├── context_material_planner.py          # 按 Session 冻结契约执行 material-placement/2 或 3 规划
│   ├── result_committer.py                  # 支持 material-placement/3 的 1:N 发生账本校验与原子提交
│   └── schedulers/
│       └── worker_daemon.py                 # 支持 worker_role (all/inference/material)、独立材料协程与 Drain 门控扩展
├── runtime/
│   ├── contracts.py                         # SealedDispatchBundle 新增 sealed_ordered_parts 并纳入 seal_hash
│   ├── composite_expander.py                # 【新增】封章前在 Runtime 完成复合结构展开、校验与 Part 拓扑生成
│   ├── material_binder.py                   # 复合材料子视觉批量去重绑定与缓存双模式协同
│   ├── material_history.py                  # 复合序列前封章 1:N 不变量校验与全量子视觉 Pin 组装
│   ├── controlled_invoker.py                # _expected_dispatch_object_reads 计入复合对象与内联子视觉
│   ├── continuation_binder.py               # 锚点 TTL 纳入复合材料全部子视觉 binding 过期时间最小值
│   └── physical_context.py                  # 消费已展开交错 Part 流计算物理计划与缓存前缀指纹
└── protocol_adapters/                       # 【零结构解析、零封章后回源，纯只读 Wire 投影】
    ├── wire_projection/gemini_wire.py       # 遍历 sealed_ordered_parts 只读投影
    ├── wire_projection/responses_wire.py    # 遍历 sealed_ordered_parts 只读投影
    └── profiles/{claude_messages,chat_completions,moonshot_chat}.py  # 按认证 Profile 只读投影（修正 Kimi 原序）
sql/
├── 022_material_data_plane.sql              # relay_materials 扩展、lineage 表、relay_material_tasks 表与 5 个原子 RPC
└── 023_composite_material_placement.sql     # material-placement/3 增量封章与提交 RPC（保留 v89 零破坏）
```

#### 依赖、镜像与核心配置变更
- **`requirements.txt` 新增**：`lxml>=5.4.0,<7`、`matplotlib>=3.9.0,<4`、`pypdf>=5.0.0,<6`、`regex>=2024.11.6`。
- **`Dockerfile` 新增**：安装 `fonts-wqy-microhei` 并预热 `/tmp/matplotlib` 字体缓存（同一镜像同时支撑 `relay-api`、`relay-worker` 与 `relay-material-worker` 三种启动形态）。
- **`app/config.py` 新增配置项（均有安全默认值）**：
  - `worker_role: Literal["all", "inference", "material"] = "all"`（生产建议拆分 `inference` 与 `material` 双服务隔离故障域）
  - `worker_material_execution_pools: str = "railway-default"` / `material_worker_wake_url: str | None = None`
  - `worker_material_task_concurrency: int = 2`
  - `material_cpu_pool_workers: int = 1`（独立 `relay-material-worker` 可按容器内存调至 `2`）
  - `material_cpu_max_tasks_per_child: int = 20` / `material_cpu_pool_idle_shutdown_seconds: float = 60.0`
  - `material_task_lease_seconds: int = 180` / `material_task_heartbeat_seconds: int = 30` / `material_sync_deadline_seconds: int = 30`
  - `material_parse_sync_max_bytes: int = 512 * 1024` / `material_parse_timeout_seconds: float = 180.0`
  - `material_materialize_default_part_bytes: int = 3 * 1024 * 1024` / `material_materialize_max_part_bytes: int = 8 * 1024 * 1024`
  - `material_scan_timeout_seconds: float = 10.0` / `material_slice_hard_max_chars: int = 120000`

### 8.4 平滑灰度切换、故障语义与验收红线清单

#### 平滑灰度切换路径（Dify 侧零停机演进）
1. **阶段 1（Relay P0 灰发上线）**：部署 `sql/022`、`sql/023` 与新镜像（生产推荐独立拉起 `relay-material-worker`）；`parse_mode` 默认 `none`，存量 Normal、现网 `V31.0.0` 工作流、`/v1/dify/relay`（`app/compatibility/dify_v2.py`）与既有冻结 `material-placement/2` 会话均零改动稳定运行。
2. **阶段 2（灰度切换 `WF-FusionAnalyze`）**：原件入站改为直调标准 `POST /v2/materials`（`purpose="source_document"`, `parse_mode="structured_ir"`）并轮询轻量 `manifest`，直接砍掉旧链路中的 `parse_docx`、`load_projection` 与耗时 ~2 分钟的「派生视觉二次 Ingress」；汇总节点不再拼 `all_packets_json` 正文，仅基于 `manifest.object_index` 生成几 KB 配方调用 `POST /v2/materials/materialize`，拿到 `derived_material_id`（或 `part_material_ids[]`）后直接挂载新建 `POST /v2/sessions`。
3. **阶段 3（P1 上线后全面切换）**：注入审计与局部需求抽取切至 `POST /v2/materials/scan` 与 `/slice`，依次将 `WF-FusionFinalize` 与 `WF-NormalInference` 切入新拓扑，最终在 Dify 侧下线 `docx_intelligence-0.2.0` 插件。

#### 数据面与推理闭环故障语义矩阵

| 故障/异常场景 | 系统确定性行为 | 恢复与调用方处置语义 |
| :--- | :--- | :--- |
| `sync` 解析/物化超时或 API 重启 | 绝不静默转建异步任务；查询期 `reconcile_material_task_v1` 将超期滞留任务收敛为 `failed`（`source="relay_recovery"`） | 调用方凭同一 `Idempotency-Key` 显式重试或显式改传 `async` |
| 解析子进程 OOM / `SIGKILL` | 触发 `BrokenProcessPool` 自愈丢弃坏池；独立 `relay-material-worker` 隔离故障域绝不波及推理 `indeterminate`；租约超时由 `claim_material_task_v1` 安全重领 | 确定性对象键 + `upsert=True` 保障重领零孤儿；达 `max_attempts=3` 收敛 `failed` 返回诊断信封 |
| 单张图片缺失或图表渲染失败 | 保留原序槽位与结构化 `chart_text`，置 `child_material_id=null`，写 `warnings[]` 与 `unavailable_objects[]`（`status="partial"`） | 绝不静默丢对象，由业务 Gate 按 `completeness` 与 `warnings` 裁决 |
| 存量 `material-placement/2` 老会话提交复合材料 | 执行面受理期直接 Fail-Closed 返回 `409 MATERIAL_PLACEMENT_UPGRADE_REQUIRED` | 严守既有会话冻结契约不漂移，由调用方新建 Session 消费复合材料 |
| 复合材料内联预取超 64 MiB 预算且无法转 URI | Runtime 在 `not_sent` 封章前 Fail-Closed 返回 `MATERIAL_INLINE_PREFETCH_BUDGET_EXCEEDED` | 严禁跳过预取在封章后由适配层回源存储，调用方拆小配方或选用支持 `fileUri` 的供应 |
| 复合材料子视觉 Provider Binding 过期 | 推理前 `MaterialBinder` 基于子视觉 `relay_backed` 字节重建新 generation Binding；已封章冻结 Request 严格沿用原快照 | 逻辑 `material_id` 与历史版本不漂移；跨轮历史引用按既有 `HISTORICAL_MATERIAL_BINDING_EXPIRED` 治理 |

#### 可观测与验收测试红线清单
沿用 `10.18.0` 日志治理原则，新增 `material_parse_started/completed/failed`、`material_materialize_started/completed/failed`、`composite_material_expanded` 结构化事件，按以下 7 项门禁逐条签收：

1. **控制面静态认证门禁**：构造未声明 `supports_composite_multimodal_sequence` 或缺少 `material-placement/3` 的 `ProtocolProfile`，验证 `SnapshotCompiler` 编译期与会话准入期 100% Fail-Closed 拦截；验证 API 与双 Worker 消费同一快照哈希。
2. **解析保真、中文图表与确定性寻址验收**：使用含合并单元格、OMML 公式、批注、页眉页脚、`<w:sdt>` 内容控件、多系列中文柱图/饼图/负值折线图、嵌入式图片与 SmartArt/OLE 的复杂 DOCX，验证 `omitted_item_count == 0`、中文与负号零乱码、视觉子材料自动托管；重复重领同一任务验证 Storage 确定性对象键零孤儿新增。
3. **双角色故障域隔离、心跳与进程池故障注入**：在独立 `relay-material-worker` 与合池 `all` 模式下压测大 DOCX 并发解析，验证事件循环心跳续租零延迟、空闲 60s 后 `spawn` 子进程自动销毁 RSS 回落；对解析子进程注入 `kill -9`，验证 `BrokenProcessPool` 自愈重领且不波及推理进程；验证在途材料任务阻塞 Worker 休眠。
4. **百万字配方物化与防 OOM 压测**：构造 10 份累计 ≥ 100 万字混合 DOCX/MD/PDF 语料，启用 `max_part_bytes=3 MiB` 物化，验证切分严格落在完整 `UNIT` 边界、无截断、同 `Idempotency-Key` 改配方返回 `409`、峰值 RSS 增量稳定在 20 MiB 内；验证 `sync` 超时绝不静默转建异步任务且查询期可正确对账。
5. **Runtime 封章前展开与封章后零读取验证**：Mock 对象存储在 `dispatch_started` 后任何读取即抛错，验证 6 套协议适配器消费复合多模态 `material_id` 全程零额外存储读取，出站 Wire 报文 100% 严格图文交错（含 Kimi `user.content[]` 交错修正）；验证篡改 `sealed_ordered_parts` 触发 `seal_hash` 验签失败拦截。
6. **Session 冻结、Pin、双模式缓存与续接验收**：验证既有 `material-placement/2` 老会话收到复合材料返回 `409`；新 `material-placement/3` 会话下全部子视觉进入 `relay_material_pins`（防并发修改/删除触发 `MATERIAL_RESOURCE_PINNED`）；分别在 AIHubMix（`inline_bytes_only`）与 Google 官方直连（`file_uri_allowed`）验证复合材料缓存降级/入缓存行为与续接锚点非对称 TTL 收敛。
7. **存量回归与 P1 安全验收**：现网全量 pytest 测试套件零退化通过；验证 Pydantic 422 校验错误日志零敏感字段回显；P1 `scan` 注入 `(a+)+$` 恶意正则触发超时熔断；`slice` 超限严格返回 `413` 绝不静默截断。
