# Model Relay 10.17.0

## 1. 背景与定位

`10.16.1` 在引入分片流式写出（[`FencedRequestStream`](app/runtime/transport_guard.py)）后，大载荷多模态会话（例如 `session_id = 629e22a7-82bf-47c1-b2c5-0e18ac559950`，77 份入模物料、原始字节 `27.40 MiB`、Base64 JSON 线缆体 `36.51 MiB`）在进入 `provider_call_started` 后 0–5 秒内即因容器内存耗尽被内核 `SIGKILL` 终止，尚未走到网络分片写出阶段即提前崩溃。

在 Railway Free（512 MB RAM / 1 vCPU）等级容器上，原链路存在多处高倍内存放大：

1. `json.dumps(..., ensure_ascii=False)` 将含中文与非 BMP 字符的巨型请求拼成单一 PEP 393 宽化 `str`（最高 4x、达 `146 MiB`），叠加编码字节产生瞬时峰值；
2. 协议适配器、[`WireLoggingAsyncTransport`](app/observability/http_wire_logger.py) 与 [`physical_chain`](app/core/cache_fingerprint.py) 之间对同一份 `36.51 MiB` 请求反复执行 `json.dumps` → `json.loads` → `canonical_structure` → 3 次分块哈希；
3. [`MaterialPrefetchCache`](app/materials/resolver.py) 原始字节、适配器 `execute()` 栈帧局部变量以及 ZDR 校验中间字典在请求发出前长期并存，缺乏封章后的生命周期回收；
4. Linux `glibc` 默认动态上调 `mmap` 阈值，导致大块临时缓冲释放后滞留于进程 RSS。

## 2. 改造内容

在严格保持四层单向依赖契约、`AtomicDispatchSeal`（`not_sent → dispatch_started → result_stored → committed`）不可逆边界、外部 API / 数据库 Schema、以及线缆字节与 `relay-physical-chain/2` 哈希 100% 等价的前提下，完成以下优化：

1. **流式 UTF-8 编解码与零重解析物理指纹链**（[`app/core/context_codec.py`](app/core/context_codec.py)、[`app/core/cache_fingerprint.py`](app/core/cache_fingerprint.py)）：
   - 新增 `encode_json_buffer`、`encode_json_utf8` 与 `serialize_wire_buffer`，基于 `json.JSONEncoder.iterencode` 直接增量编码写入 `bytearray`，彻底消除单体巨型 `str` 的 PEP 393 宽化膨胀与多余 `canonical_structure` 深拷贝；
   - `_wire_fragments` 改用轻量键有序视图 `_ordered_wire_view` 共享原有叶子字符串引用（遇到非字符串键自动回退原路径），移除 `json.loads(serialize_wire(payload))` 二次全量往返，并在 `physical_chain` 中直接复用已排序叶子块哈希（`semantic = local`），消除每块 3 次序列化与重复 `stable_hash`。
2. **封章后原始字节滑动窗口回收**（[`app/materials/resolver.py`](app/materials/resolver.py)、[`app/runtime/controlled_invoker.py`](app/runtime/controlled_invoker.py)）：
   - `MaterialPrefetchCache` 增加 `verified_object_ids`（跳过已预检对象的重复 SHA-256 计算）与封章后读预算 `remaining_reads_by_object_id`；
   - `ControlledInvoker` 在 `AtomicDispatchSeal` 锁定 `dispatch_started` 后按绑定频次挂载滑动回收预算，`read_object` 读完末次引用即从 `bytes_by_object_id` 弹出释放，并在执行结束与进入线缆推理阶段执行兜底清零。
3. **线缆层错峰流水线与零预序列化信箱移交**（[`app/observability/http_wire_logger.py`](app/observability/http_wire_logger.py)、[`app/runtime/transport_guard.py`](app/runtime/transport_guard.py)）：
   - [`WireLoggingAsyncTransport`](app/observability/http_wire_logger.py) 优先接管 `request.extensions` 中的 `_relay_native_payload_box` 原生字典（同时兼容 SDK / 外部 `Request` 的 `aread() -> json.loads()` 回退并在解析后即刻释放入站请求体）；
   - 按 `normalize → physical_chain → serialize_wire_buffer → 释放字典树 → bytes(wire_buf)` 错峰执行，未开启 Wire 全量审计时即刻释放局部 `body` 引用；
   - [`ExecutionFencedAsyncTransport`](app/runtime/transport_guard.py) 在 ZDR 校验完成后立即 `del payload`。
4. **6 个 HTTP 协议适配器统一无滞留发送**（[`app/protocol_adapters/wire_projection/http_wire.py`](app/protocol_adapters/wire_projection/http_wire.py) 及 `profiles/*.py`）：
   - 新增统一发送辅助函数 `post_json_and_read_raw`，识别 `WireLoggingAsyncTransport` 时走信箱移交，回退普通 `httpx` 客户端走流式 UTF-8 编码，兼容 mock 测试替身；
   - 收敛 `claude_messages`、`chat_completions`、`moonshot_chat`、`gemini_native`、`gemini_interactions`、`openai_compatible`（配合 `responses_v2` 仅保留证据所需的最小元信息字段），通过子方法隔离组装作用域并在发送前剥离大载荷字典。
5. **容器内存归还与版本升级**（[`Dockerfile`](Dockerfile)、[`app/config.py`](app/config.py)、[`app/control_plane/governance/workbook.py`](app/control_plane/governance/workbook.py)、[`app/control_plane/governance/deployment_validation.py`](app/control_plane/governance/deployment_validation.py)）：
   - [`Dockerfile`](Dockerfile) 新增 `MALLOC_ARENA_MAX=2` 与 `MALLOC_MMAP_THRESHOLD_=131072`，促使 `>= 128 KiB` 临时缓冲在释放后通过 `munmap` 及时归还操作系统；
   - `RELAY_VERSION` 升至 `"10.17.0"`、`COMPILER_VERSION` 升至 `"relay-excel/10.17.0"`、静态校验版本升至 `10.17.0`。

## 3. 部署说明

1. 无需新增数据库迁移（继续沿用既有 `001`—`021` SQL 基线）。
2. API 与 Worker 同步重建镜像并升级至 `10.17.0`，使 [`Dockerfile`](Dockerfile) 中的 `glibc` 内存分配参数与全部运行期优化同步生效。
