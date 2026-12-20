# Model Relay 11.3.0 升级说明（复合正文指针化内存护栏、Gemini 双模式缓存闭环、Manifest 脱正文红线修复与独立材料 Worker GC 完善）

> 基线版本：`11.2.0` → 目标版本：`11.3.0`
> 数据库迁移：**无新增 SQL 迁移**（完全复用 `sql/022`–`sql/026` 表结构与 RPC）
> 版本级别说明：本次升级包含多项处理方式增强与纠正后的新处理方式（`YY` 位递增，`ZZ` 清零），无新增外部强破坏契约。

## 一、核心变更

### 1. 复合正文指针化、64 MiB 预取预算全口径纳管与滑动窗口回收

- **`app/runtime/composite_expander.py`**：在 `not_sent` 封章前解析复合 JSON 时，将正文池化为单一紧凑 `bytearray` 缓冲存入 `MaterialPrefetchCache.bytes_by_object_id["composite_text:{composite_oid}"]`，立即释放原始 `raw_bytes` / `payload`；解析期同步累加 `composite_text_bytes` 并在超 `material_inline_prefetch_budget_bytes` 时立即 Fail-Closed 抛 `MATERIAL_INLINE_PREFETCH_BUDGET_EXCEEDED`；`slots[]` 与 `sealed_ordered_parts[]` 不再内嵌正文，仅保留 `text_object_id`、`text_slice`、`text_sha256`、`text_byte_len`。
- **`app/materials/resolver.py`**：新增纯内存同步只读函数 `read_prefetched_text_slice` / `resolve_sealed_text_slot`（零对象存储回源、每次读取校验切片 SHA-256、封章武装后按槽位引用计数归零即驱逐）及 `evict_prefixed_uncounted`；`prefetch_for_dispatch` 总预算统一计入 `composite_text_bytes + inline_binding_bytes + fetched_target_bytes`（同时保留既有 `expected_sha` 校验）。
- **`app/runtime/controlled_invoker.py`**：`_expected_dispatch_object_reads` 为派发期消费 `sealed_ordered_parts` 的协议统计 `text_object_id` 读取次数；对已在 `provider_physical_plan.full_uncached_payload.contents` 固化报文的 `gemini_native`，在派发前立即驱逐未计数的 `composite_text:*` 缓冲。
- **五处消费方切换只读切片**：`gemini_wire.py`、`responses_wire.py`、`claude_messages.py`、`chat_completions.py`、`moonshot_chat.py` 统一改为 `resolve_sealed_text_slot`。

### 2. Gemini 双模式缓存闭环与 `explicit` 4 MiB 双协议内联

- **`app/runtime/material_binder.py`**：`freeze_for_request` 新增透传 `explicit_cache_material_mode`、`requested_cache_mode`、`composite_text_bytes`、`history_estimated_bytes`、`cache_budget_bytes`；在 `inline_bytes_only` + `conversation` + 全量子视觉具备 `fallback` 且总字节 ≤ `cache_budget_bytes` 时，整轮原子签发 `gemini_inline_data`（否则整轮退回非内联路径，不跨消息拆附件）；Gemini `explicit` 4 MiB 阈值计入 `composite_text_bytes`；Kimi `explicit` 4 MiB 内支持复合子图签发 `kimi_inline_image`（仅存 `object_id`，交由预取缓存与引用计数回收）。
- **`app/runtime/physical_context.py` & `app/protocol_adapters/wire_projection/gemini_physical.py`**：复合序列跳过 Layout/9 预投影；在 `material-placement/3` 且存在 `sealed_ordered_parts` 时（含 `deduplicate_auto=False`），统一路由至 Layout/10 `build_native_prefix_plan`。
- **`app/runtime/material_history.py`**：将 `kimi_inline_text` / `kimi_inline_image` 与 `gemini_inline_data` 一并豁免 DB `provider_bindings` 查询。

### 3. DOCX `manifest.json` 脱正文红线修复、四维包级探测恢复与确定性键收口

- **`app/materials/data_plane/naming.py`**：新增跨文档安全的 `split_source_ref`、`format_source_ref`、`match_source_ref`（带 `#` 严格校验文件名前缀，无 `#` 兼容旧裸 ID）。
- **`app/materials/data_plane/parsing/docx_parser.py`（`docx-ir/1.4`）**：移除 `tables_index[].cells` 与 `merge_summary[].text`，补 `has_merged_cells` / `char_len`；新增 `_detect_package_capabilities()` 恢复包级 `word/embeddings/*`（OLE）、`word/diagrams/data*.xml`（SmartArt）及全包内容 XML 的 `complex_drawingml`（`wps:wsp`/`wpg:wgp`）、`vml`（`v:shape`/`v:group`）四维探测与告警；统一 `completeness` 键名与 `manifest` 键名（`counts` / `visual_assets` / `object_index`）；全部 `source_ref` 补齐 `文件名#` 前缀。
- **`text_parser.py`（`text-ir/1.2`） & `pdf_parser.py`（`pdf-ir/1.3` / `pdf-ir/pymupdf-1.3`）**：对齐 `文件名#` 前缀与 `counts` / `visual_assets` / `object_index` 键名；`pdf_extractor` 支持 `"auto"`（检测到 PyMuPDF 自动启用增强抽取，否则使用 `pypdf`）。
- **`app/materials/data_plane/task_runner.py`**：先托管视觉再向 `ir-sequence.jsonl` 与 `object_index` 回填 `seq` / `child_material_id` / `char_offset_start` / `char_offset_end` / `ordinal` / `mime_type`；新增落盘前 `MANIFEST_BODY_LEAK_FORBIDDEN` 红线守卫；`ir-sequence` / `ir-structure` / `manifest` 的 `scoped_object_id` 改为仅由输入身份 `(source_material_id, source_sha256, parser_version)` 派生，重解析覆写零孤儿。

### 4. 声明式配方物化契约统一与生命周期收口

- **`app/v2_models.py`**：`MaterialMaterializeRequest` 同时兼容 V2 扁平顶层 JSON 与嵌套 `{"recipe": ...}`（二者同时出现报 422 冲突）。
- **`app/materials/data_plane/materializer/recipe.py`（`materializer/1.2`）**：校验并透传 `purpose`（`archive` / `inference_input`，默认 `archive`）；新增 `wrap_style`（默认 `bracket`，可选 `xml`），闭合标签中和同时覆盖 `[/TAG]` 与 `</TAG>`。
- **`app/materials/data_plane/materializer/engine.py`**：`source_refs` 过滤与 `unit_attr_overrides` 统一支持 `文件名#` 前缀与裸 ID；`visual_by_ref` 双向兼容旧裸 `source_ref`；修复 `output_mode == "multimodal_sequence"` TTL 分支误判；非 `archive_bundle` 派生分片透传 `purpose`；多分片 `archive_bundle` 清单补写 `expires_at` 与 `materialized_part` 血缘边。

### 5. P1 只读原语加固（`scan` / `slice`）

- **`app/materials/data_plane/inspector/scanner.py`**：扫描循环抽离为 `_scan_units_sync` 并通过 `asyncio.to_thread` 卸载出事件循环，单规则超时与总截止时间联动；编译期预检补齐交替量词（如 `(a|aa)+$`）与反向引用量词拦截（`400 SCAN_PATTERN_UNSAFE`）。
- **`app/materials/data_plane/inspector/slicer.py`**：`source_refs` 接入 `match_source_ref`；`char_ranges` 合并重叠区间且仅对未被结构选择器整单元命中的单元输出子片段（杜绝重复）；新增支持 `materialized_text`（兼容 `[UNIT]` / `<UNIT>` 与按行回退）与 `multimodal_sequence` 切片。

### 6. 独立材料 Worker 远端 GC 修复、唤醒隔离与 PDF 增强依赖对齐

- **`app/protocol_adapters/factory.py`**：提取 `_load_effective_planes` 并新增 `build_provider_file_registry_for_gc`，仅按连接凭证构建用于删除远端文件的 `GeminiFileAdapter` / `KimiOfficialFileAdapter`（不加载推理引擎、模型适配器或缓存资源）。
- **`app/execution_plane/schedulers/worker_daemon.py`**：将 `route_catalog`、`config_snapshot`、`verify_node_snapshot_compatibility` 提升至 `all` / `inference` / `material` 三角色共享启动前置步骤；`WORKER_ROLE=material` 挂载轻量 GC `file_adapters` 与 `connection_assembly`（复用既有优雅关闭）。
- **`app/materials/data_plane/service.py`**：存在远端文件句柄而适配器缺失或删除失败时，拒绝静默标记 `deleted`，改为走 `record_material_gc_failure_v1` 退避重试。
- **`app/api.py`**：`/v2/materials*` 全方法不再误唤醒推理 Worker（材料 Worker 唤醒仍由任务入队点精准触发）。
- **`app/config.py` & `requirements.txt`**：`RELAY_VERSION = "11.3.0"`，`MATERIAL_PDF_EXTRACTOR` 支持并默认 `"auto"`；新增 `PyMuPDF>=1.24.0,<2.0`，并将依赖下界对齐至 `matplotlib>=3.9.0,<4.0`、`regex>=2024.11.6`、`pypdf>=5.0.0,<6.0`、`lxml>=5.4.0,<7.0`。

## 二、配置与依赖变更

| 项 | 变更前 | 变更后 | 说明 |
|---|---|---|---|
| `RELAY_VERSION` | `11.2.0` | `11.3.0` | `app/config.py` 运行时版本 |
| `MATERIAL_PDF_EXTRACTOR` | `pypdf`（仅 `pypdf` / `pymupdf`） | `auto`（支持 `auto` / `pypdf` / `pymupdf`） | 有 PyMuPDF 时自动启用表格/图片增强抽取 |
| `requirements.txt` | 无 `PyMuPDF`，下界略低 | 新增 `PyMuPDF>=1.24.0,<2.0`，对齐 V2 §8.3 下界 | 需重新构建容器镜像生效 |

## 三、升级与验证步骤

1. 重新构建包含新 `requirements.txt`（含 `PyMuPDF`、`lxml>=5.4.0`）的 Docker 镜像并发布 `relay-api`、`relay-worker` 与 `relay-material-worker`（**无 SQL 迁移步骤**）。
2. 启动后核对 `/health` 中三服务返回版本均为 `11.3.0` 且 `control_plane_hash` 一致。
3. 重点在测试环境回归以下场景：
   - 复杂 DOCX（合并表格、OLE、SmartArt、`wps:wsp`、`v:shape`）解析后 `manifest.json` 不含 `cells` 且四维探测告警命中，重复解析对象键不增长；
   - AIHubMix（`inline_bytes_only`）预算内复合对话签发 `inlineData` 并命中 Layout/10 缓存、`deduplicate_auto=False` 不崩溃、`explicit` 4 MiB 计入复合正文及 Kimi 小图内联；
   - 超 64 MiB 复合正文在 `not_sent` 阻断、封章后零存储回源与滑动窗口回收；
   - 独立 `WORKER_ROLE=material` 下 `MATERIAL_GC_MODE=enforce` 实删远端 Gemini/Kimi 文件；
   - `/v2/materials/materialize` 扁平配方、`文件名#` `source_refs`、`scan` 非阻塞与 `slice` 无重复区间/已物化材料切片。

## 四、回滚说明

- 无数据库 schema 改动，直接回退至 `11.2.0` 镜像即可。
- 已按新 `parser_version`（`docx-ir/1.4`、`text-ir/1.2`、`pdf-ir/1.3`）或 `materializer/1.2` 生成的产物对象保持向后兼容可读；已存 `manifest.json` 的新键名（`counts` / `visual_assets` / `object_index`）请确认调用方同步适配。
