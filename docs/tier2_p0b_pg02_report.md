# B1-PG02 交付报告｜拒绝结构异常的 PostgreSQL 库

> 2026-12-16 [最终复验已通过](tier2_p0b_pg02_final_review_codex.md)。以下为当时记录。

日期：2026-12-16
任务卡：[docs/tier2_p0b_pg02.md](tier2_p0b_pg02.md)
前置基线：`b018e1c`（开发分支 `snapshot/gemini-2026-12-11`，`v1.19.0`，已通过 [PG01 独立复验](tier2_p0b_pg01_review_codex.md)）
状态：**已完成单卡 TDD 实施与隔离全量回归，等待 Codex 独立验收**（未提交 Git、未推送远端、未操作真实业务库、未切换默认数据库、未开展 B2）

---

## 1. 改动范围与严格边界

本卡仅修改或新增下列与结构校验和迁移保护直接相关的文件：

- [src/support_agent/migrations_support.py](../src/support_agent/migrations_support.py)：
  - 补充独立索引/唯一索引双向比对（过滤唯一约束自动创建的 backing index 及 SQLite autoindex），检出多余普通索引与多余唯一索引。
  - 补充表级 `UniqueConstraint` 列组计数与命名比对，检出多余唯一约束（包括已有唯一约束同列上额外追加的命名约束，如 `reviewed_cases`）且不重复报 PG backing index 差异。
  - 新增 `_strip_outer_parens` 与 `_normalize_server_default`，严格只读取 `exp_col.server_default` 与数据库反射出的 `act_col.get("default")`，绝不读取 ORM Python 侧 `default`，实现列服务端 `DEFAULT` 漂移检测。
- [tests/test_pg_b1_pg02.py](../tests/test_pg_b1_pg02.py)：新增 5 个使用一次性隔离 `pgvector/pgvector:pg16` 容器的真实 PostgreSQL 集成测试。
- [tests/test_migrations.py](../tests/test_migrations.py)：新增 `test_normalize_server_default_variants`，验证服务端 `DEFAULT` 规范化及 `DefaultClause` / PG 类型强转 / 括号剥离边界。
- [docs/tier2_p0b_pg02_report.md](tier2_p0b_pg02_report.md)（本报告）及 [CHANGELOG.md](../CHANGELOG.md)（仅更新 `[Unreleased]`）。

未改写 `migrations/versions/0001_initial_schema.py`，未修改真实业务库，未引入自动修复逻辑，未提前切换默认后端或实施 B2。

---

## 2. 单卡 TDD 逐行为红灯 / 绿灯 / 重构记录

### 行为 1：额外唯一索引检测与干净库放行同用户多会话

1. **红灯**：先在 [tests/test_pg_b1_pg02.py](../tests/test_pg_b1_pg02.py) 编写 `test_b1_pg02_extra_unique_index_rejected_and_clean_db_allows_two_conversations`。运行：
   - 命令：`python -m pytest -q -W error::pytest.PytestUnhandledThreadExceptionWarning d:\agent1\projects\smartpv-support-agent\tests\test_pg_b1_pg02.py -k extra_unique_index`
   - 结果：退出码 `1`（`1 failed in 8.55s`）。干净库同用户成功写入 2 条会话后保留 1 条并建 `CREATE UNIQUE INDEX unexpected ON conversations(user_id)`，但 `scripts/check_schema.py --json` 返回 `0`、`diffs: []`。
2. **绿灯**：在 `_inspect_sync` 中增加 `act_standalone_indexes`（过滤 `duplicates_constraint` 与 `act_uc_names`）与 `exp_indexes` 差集判断，多余唯一索引报告为 `"{table_name}: 多余唯一索引 {extra_idx}"`。
   - 复跑同一命令：退出码 `0`（`1 passed in 10.77s`）。

### 行为 2：额外唯一约束、列服务端 `DEFAULT`（区分 Python `default`）及 head / 无版本旧库阻断

1. **红灯**：向 [tests/test_pg_b1_pg02.py](../tests/test_pg_b1_pg02.py) 追加 3 个测试后运行：
   - 命令：`python -m pytest -q -W error::pytest.PytestUnhandledThreadExceptionWarning d:\agent1\projects\smartpv-support-agent\tests\test_pg_b1_pg02.py -k "extra_unique_constraint or server_default or legacy_unversioned"`
   - 结果：退出码 `1`（`3 failed, 1 deselected in 32.84s`）：
     - `test_b1_pg02_extra_unique_constraint_no_duplicate_index_error`：`check_schema.py --json` 返回 `0`。
     - `test_b1_pg02_server_default_drift_distinguished_from_python_default`：`check_schema.py --json` 返回 `0`。
     - `test_b1_pg02_head_and_legacy_unversioned_pg_block_upgrade_and_stamp`：旧库注入 `uq_legacy_user` 与 `DEFAULT 'legacy'` 未出现在 `diffs` 中。
2. **绿灯**：
   - 在 `_inspect_sync` 中使用 `Counter` 按列组统计 `table.constraints` 的预期 `UniqueConstraint` 与实际 `insp.get_unique_constraints(table_name)`，将多余或超出预期数量的唯一约束报告为 `"{table_name}: 多余唯一约束 {uc_name} {cols}"`，同时由 `act_uc_names` 与 `duplicates_constraint` 确保 PG 自动创建的 backing index 不重复报错。
   - 在列比对中仅取 `exp_col.server_default` 与 `act_col.get("default")` 经 `_normalize_server_default` 规范化后比对，识别多余/缺少/不匹配的服务端默认值。
   - 复跑 `python -m pytest -q -W error::pytest.PytestUnhandledThreadExceptionWarning d:\agent1\projects\smartpv-support-agent\tests\test_pg_b1_pg02.py`：退出码 `0`（`4 passed in 42.71s`）。
     - 验证了 `conversations` 加 `uq_conversations_user_id` 后 `diffs` 仅含 `1` 条多余唯一约束且无多余索引/唯一索引；在已有 `UniqueConstraint("service_case_id")` 的 `reviewed_cases` 上追加 `uq_reviewed_cases_extra` 也仅报告该约束而不重复报索引错误。
     - 验证了干净库带有 Python `default` 的列（如 `user_accounts.role='user'`、`active=True`）直接通过；对 `conversations.user_id` 设置 `DEFAULT 'anonymous'` 以及对 `user_accounts.role` 设置与 Python `default` 同值的 `DEFAULT 'user'` 均被拒绝。
     - 验证了在 head（`0001_initial_schema`）库与无 `alembic_version` 的旧库中注入漂移后，`scripts/migrate.py` 与 `scripts/migrate.py --stamp-legacy-if-match` 均非零退出并拒绝操作，保留既有消息、版本状态与漂移对象。

### 行为 3：相同配置下正向启动对照、漂移拒绝与防泄露，以及重构验证

1. 追加 `test_b1_pg02_pilot_and_production_boot_control_and_drift_rejection`：使用完全一致的隔离 `pilot` / `production` 配置先验证二者均可正常启动并写入合成消息；再在同一 PG 实例注入 `unexpected` 唯一索引与 `conversations.user_id` 服务端 `DEFAULT`，验证相同配置下 `pilot` 与 `production` 均非零退出且明确报告 `数据库版本或结构检查未通过` / `结构差异` / `多余唯一索引` / `unexpected` / `conversations.user_id`，同时确认 `alembic_version`（`0001_initial_schema`）、已有消息数（`2`）与漂移对象原样保持不变。
2. 所有子进程均采用独立清洁环境（不继承 `.env`/`DATABASE_URL`/`TEST_POSTGRES_URL`），`_assert_no_secret_leak` 使用固定脱敏提示 `"命令输出泄露了敏感凭据或连接串"`，不回显密码、连接串、密钥或原始子进程日志。
3. 轻量重构：抽出 `_strip_outer_parens` 并在剥离 PG 类型强转前后各剥离一次平衡外层括号，统一处理诸如 `(('anonymous'::text))`、`(('') ::text)` 形式；同时在 `tests/test_migrations.py` 新增 `test_normalize_server_default_variants`。

---

## 3. 回归验证与容器清理结果

隔离环境变量：`PYTHONUTF8=1`、`PYTHONIOENCODING=utf-8`、`DISABLE_SQLALCHEMY_CEXT=1`，并启用 `-W error::pytest.PytestUnhandledThreadExceptionWarning`。

| 检查项 | 实际命令 | 退出码 | 结果与口径说明 |
|---|---|---|---|
| 全仓 Ruff | `.testdeps\bin\ruff.exe check --no-cache d:\agent1\projects\smartpv-support-agent` | `0` | `All checks passed!`（此前初次检查发现 `test_pg_b1_pg02.py` 8 处 `E501`，折行后通过） |
| PG01 + PG02 + 迁移专项 | `python -m pytest -q -rs -W error::pytest.PytestUnhandledThreadExceptionWarning tests/test_pg_b1_pg01.py tests/test_pg_b1_pg02.py tests/test_migrations.py` | `0` | `16 passed, 1 skipped, 32 warnings in 155.24s`（相比 PG01 基线 `10 passed` 新增 PG02 `5` 个 + 迁移单测 `1` 个；`test_migrations.py:348` 因 `TEST_POSTGRES_URL` 未设跳过） |
| 全量隔离 pytest | `python -m pytest -q -rs -W error::pytest.PytestUnhandledThreadExceptionWarning` | `0` | `473 passed, 2 skipped, 32 warnings in 261.77s`（相比 `B1-PG01` 的 `467 passed, 2 skipped` 净增 `6` 项；2 处跳过为 `TEST_POSTGRES_URL` 与 `SEMANTIC_MODEL_PATH` 未设；`32` 条 Alembic `path_separator` 弃用告警沿自既有基线） |
| 容器清理核查 | `docker ps -a --filter name=smartpv-b1pg01-` / `smartpv-b1pg02-` | `0` | `PG01_LEFT=` 与 `PG02_LEFT=` 均为空，零残留容器 |
| Node 前端测试 | `where.exe node` / `Test-Path "C:\Program Files\nodejs\node.exe"` | `0` | **本机当前环境未安装 `node`，未在本轮重跑**（本卡未改动任何 JS 文件；此前 Codex 于 `PG01` 复验时已验证 `node --test tests/js/*.cjs` `8/8` 通过） |

---

## 4. 局限、待验项与回退方式

- **局限与待验项**：
  1. 本机测试依赖本机 Docker Engine 运行一次性 `pgvector/pgvector:pg16` 容器，未验证企业真实生产 PostgreSQL 库、已有 SQLite 历史数据迁移到 PostgreSQL，以及无 `node` 环境下的前端 JS 用例复跑。
  2. 服务端 `DEFAULT` 规范化目前覆盖常见的括号、字面量及常见 PostgreSQL 类型强转后缀；若后续引入复杂表达式默认值，需结合实际迁移脚本补充对照规则。
- **回退方式**：若需回退本卡改动，仅需还原 [migrations_support.py](../src/support_agent/migrations_support.py) 与 [tests/test_migrations.py](../tests/test_migrations.py)、[CHANGELOG.md](../CHANGELOG.md) 的对应修改，并移除 [tests/test_pg_b1_pg02.py](../tests/test_pg_b1_pg02.py) 与本报告即可，不涉及任何数据库结构或迁移版本文件变更。
