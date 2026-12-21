# Model Relay 11.3.1 升级说明（修复 `seal_materials_and_dispatch_v110` 中 `occ` 变量与表别名冲突）

> 基线版本：`11.3.0` → 目标版本：`11.3.1`
> 数据库迁移：**需执行前向增量迁移 `sql/027_fix_seal_v110_occ_alias.sql`**
> 版本级别说明：Bug 修复（`ZZ` 位递增），不涉及业务逻辑或外部契约变更。

## 一、问题描述

在 `material-placement/3` 复合/普通材料原子封签阶段调用 `public.seal_materials_and_dispatch_v110` 时，PostgreSQL 抛出：

```json
{"code":"42702","details":"It could refer to either a PL/pgSQL variable or a table column.","hint":null,"message":"column reference \"occ\" is ambiguous"}
```

根因是 `sql/026_anchor_ttl_and_gc_closure.sql`（以及历史迁移 `sql/023`、`sql/024`）在 `seal_materials_and_dispatch_v110` 内同时声明了 PL/pgSQL 局部变量 `occ jsonb;` 并在 `for v_parent_id in ... loop` 内的 3 处 `jsonb_array_elements(p_material_occurrences)` 子查询中复用了同名表别名 `occ`。

## 二、变更内容

- **新增前向增量迁移 `sql/027_fix_seal_v110_occ_alias.sql`**：
  - 不修改已应用的历史迁移 `sql/023`、`sql/024`、`sql/026`。
  - 使用 `create or replace function public.seal_materials_and_dispatch_v110(...)`，完整保留 `sql/026` 的全部语义、安全属性（`security definer set search_path = public`）、`MATERIAL_RETIRING` 门禁、`inline_data` 剔除、锁顺序、pin 写入、复合父 `sha256` 校验及权限授权（`service_role`）。
  - 仅将 3 处冲突子查询的表别名由 `occ` 改为 `as occ_row(val)`，统一引用 `occ_row.val->>'...'`，消除与 PL/pgSQL 变量重名的歧义。
  - 已同步核对 `sql/026` 第 1–319 行及 `complete_continuation_context_v110`，未发现其他 PL/pgSQL 变量与 SQL 表别名撞名。
- **`app/config.py`**：`RELAY_VERSION` 由 `"11.3.0"` 递增至 `"11.3.1"`。

## 三、升级与验证步骤

1. 在 Supabase Postgres 执行 `sql/027_fix_seal_v110_occ_alias.sql`（脚本末尾含 `notify pgrst, 'reload schema';`）。
2. 如需容器 `/health` 版本显示同步更新为 `11.3.1`，重新构建并发布服务镜像；若仅需立即止血，先执行 SQL 迁移即可生效。
3. 回归验证：重新发起带 `multimodal_sequence` 复合材料的请求，确认 `seal_materials_and_dispatch_v110` 不再报 `42702` 并顺利进入派发与完成阶段。

## 四、回滚说明

- 如需回退函数定义，重新执行 `sql/026_anchor_ttl_and_gc_closure.sql`（注意会重新引入 `42702` 问题，一般不建议）。
- `RELAY_VERSION` 回退无 schema 影响。
