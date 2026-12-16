# B1-PG02 收尾交付报告｜诊断脱敏与部分唯一索引检测

> 2026-12-16 [最终复验已通过](tier2_p0b_pg02_final_review_codex.md)。以下为当时记录。

日期：2026-12-16
任务卡：[docs/tier2_p0b_pg02_finish.md](tier2_p0b_pg02_finish.md)
前置文档：[PG02-R1 验收](tier2_p0b_pg02_r1_review_codex.md) · [PG02 原验收反例 2 和 3](tier2_p0b_pg02_review_codex.md)
状态：**已完成三个关联子任务（A、B、C）的单卡 TDD 与统一模块级回归，等待 Codex 独立验收**（未提交 Git、未推送远端、未改版本号、未操作真实业务库）

---

## 1. 三个子任务的修改方案与实现结果

### 子任务 A：数据库服务端默认值异常输出脱敏

- **方案与实现**：修改 [src/support_agent/migrations_support.py](../src/support_agent/migrations_support.py) 中 `_inspect_sync` 的列服务端默认值差异描述，移除 `act_col.get('default')` 与 `exp_default` 原始表达式拼接，不依赖关键字或正则黑名单替换，而是直接结构化返回表名、列名与差异类型：
  - `多余服务端默认值（数据库存在未声明的默认值表达式，已脱敏）`
  - `缺少服务端默认值（模型声明了服务端默认值，数据库未设置）`
  - `服务端默认值不匹配（数据库表达式与模型声明不一致，已脱敏）`
- **结果**：`check_schema.py`（文本与 `--json`）、`migrate.py` 拒绝升级、`pilot`/`production` 启动失败异常均保留 `conversations.user_id` 与差异类别，且 `stdout`/`stderr` 不包含敏感标记或表达式原文；正常库及 ORM Python `default` 仍直接通过。

### 子任务 B：pytest 测试失败信息脱敏

- **方案与实现**：加固 [tests/test_pg_b1_pg01.py](../tests/test_pg_b1_pg01.py) 与 [tests/test_pg_b1_pg02.py](../tests/test_pg_b1_pg02.py)：
  - `_assert_no_secret_leak` 设置 `__tracebackhide__ = True`，使用显式分支 + `pytest.fail("SECRET_LEAK_DETECTED: ...")` 替代 `assert secret not in combined`，彻底消除 pytest 断言重写将 `proc`/`combined`/`secret` 变量打印到失败报告的问题。
  - 新增 `__tracebackhide__ = True` 的 `_assert_exit_zero` / `_assert_exit_nonzero` 固定分类助手，移除 `test_pg_b1_pg01.py` 中直接拼接 `stdout + stderr` 与容器启动原始错误的失败信息路径。
- **结果**：外层捕获故意触发泄漏及退出码失败的内层 pytest（使用动态生成标记且同时覆盖 `stdout` 与 `stderr`），内层退出 `1` 且报告包含 `SECRET_LEAK_DETECTED` / `SUBPROCESS_EXIT_NONZERO` 固定分类，外层 `stdout` 与 `stderr` 均不包含敏感标记原文。

### 子任务 C：PostgreSQL 部分唯一索引语义检测

- **方案与实现**：在 [src/support_agent/migrations_support.py](../src/support_agent/migrations_support.py) 新增 `_actual_index_has_filter` 与 `_expected_index_has_filter`：
  - 基于 SQLAlchemy Inspector `get_indexes()` 返回的 `dialect_options`（如 `postgresql_where` / `sqlite_where`）识别实际索引是否声明了过滤谓词，并与模型 `sa.Index.dialect_options` 比对，不引入任意 SQL 表达式等价推理。
  - 当过滤状态不一致时，报告脱敏文案：`"{table_name}: 索引 {idx.name} {cols} 存在未声明的过滤条件（部分索引，已脱敏）"`（或缺少预期过滤条件），绝不输出 `WHERE` 谓词中的原始常量。
  - 完整保留 PG02-R1 的 `_is_constraint_backing_index`（表级唯一约束支撑索引去重及 SQLite `sqlite_autoindex_*` 方言限定）。
- **结果**：正常全表唯一索引 `ix_user_accounts_username` 通过校验且阻止同名停用账号重复插入；替换为同名同列 `WHERE active` 部分索引后，验证两条同用户名停用账号（`active=false`）可同时写入，且 `check_schema.py --json`、`migrate.py`（head 及无版本旧库 `--stamp-legacy-if-match`）和相同配置 `pilot`/`production` 启动均拒绝操作，原有数据、`user_accounts` 记录、版本表/无版本状态及索引定义前后不变，含自定义常量的 `WHERE` 谓词也不回显到 `stdout`/`stderr`。

---

## 2. 修复前后的关键对照实验

| 子任务 | 修复前红灯证据 | 修复后绿灯对照 |
|---|---|---|
| **A. 默认值脱敏** | `pytest -q ... -k finish_a_server_default` → 退出 `1`（`1 failed, 8 deselected in 14.42s`）：`check_schema.py` 原文回显虚构连接串及 `SYNTH_DEF_MARKER_*`，同时触发 pytest 断言重写打印局部变量 | `pytest -q ... -k finish_a_server_default` → 退出 `0`（`1 passed, 8 deselected in 18.09s`）：文本/JSON/`migrate.py`/`pilot`/`production` 均非零退出并指出 `conversations.user_id: 多余服务端默认值`，`stdout`/`stderr` 零回显 |
| **B. pytest 失败脱敏** | `pytest -q ... -k finish_b_pytest_failure` → 退出 `1`（`1 failed, 9 deselected in 3.42s`）：内层触发泄漏检测后，外层捕获报告中仍含动态 `SYNTH_PYTEST_*` 标记（`OUTER_REPORT_CONTAINS_RAW_MARKER`） | `pytest -q ... -k finish_b_pytest_failure` → 退出 `0`（`1 passed, 9 deselected in 2.90s`）：内层在 `stdout`/`stderr` 泄漏及退出失败时均返回 `1`，外层仅见 `SECRET_LEAK_DETECTED` 与 `SUBPROCESS_EXIT_NONZERO`，零原始标记 |
| **C. 部分唯一索引** | `pytest -q ... -k finish_c_partial_unique_index` → 退出 `1`（`1 failed, 10 deselected in 16.91s`）：`WHERE active` 替换后两停用同用户名账号可同时写入，但 `check_schema.py --json` 返回 `0`（`SUBPROCESS_EXIT_ZERO`） | `pytest -q ... -k finish_c_partial_unique_index` → 退出 `0`（`1 passed, 10 deselected in 45.84s`）：`check_schema.py`、`migrate.py`（head/无版本旧库）与 `pilot`/`production` 启动全部拒绝并保留原数据与版本；带常量谓词不回显 |

---

## 3. 修改文件清单

- [src/support_agent/migrations_support.py](../src/support_agent/migrations_support.py)（默认值错误文案脱敏 + 索引 `dialect_options` 部分索引过滤条件检测）
- [tests/test_pg_b1_pg01.py](../tests/test_pg_b1_pg01.py)（`_assert_no_secret_leak` 与 `_assert_exit_zero` 脱敏加固，清理 `stdout`/`stderr` 原文输出）
- [tests/test_pg_b1_pg02.py](../tests/test_pg_b1_pg02.py)（同上脱敏加固 + 新增 `finish_a`、`finish_b`、`finish_c` 三个收尾测试）
- [docs/tier2_p0b_pg02_finish_report.md](tier2_p0b_pg02_finish_report.md)（本报告）
- [CHANGELOG.md](../CHANGELOG.md)（更新 `[Unreleased]`）

> 影响范围核对：跨模块仅涉及 `migrations_support.py` 在 `main.py`、`scripts/check_schema.py` 与 `scripts/migrate.py` 中的只读结构检查与迁移保护路径，未触及数据库连接管理、全局事务或公共配置，未修改 `0001_initial_schema.py`。

---

## 4. 统一模块级回归结果及容器清理

完整日志本地路径：`d:\agent1\projects\smartpv-support-agent\.pytest-runs\pg02_finish_module.log`（`.pytest-runs/` 在 `.gitignore` 内，不入 Git）。

| 检查项目 | 执行命令 | 退出码 | 结果与说明 |
|---|---|---|---|
| 全仓 Ruff 静态检查 | `.testdeps\bin\ruff.exe check --no-cache d:\agent1\projects\smartpv-support-agent` | `0` | `All checks passed!`（此前初次检查检出 `test_pg_b1_pg02.py` 1 处 `E501`，折行修复后全部通过，之后未再改动 `.py`） |
| 统一模块级回归（PG01 + PG02/R1/收尾 + 迁移启动） | `python -m pytest -v -rs -W error::pytest.PytestUnhandledThreadExceptionWarning tests/test_pg_b1_pg01.py tests/test_pg_b1_pg02.py tests/test_migrations.py` | `0` | `22 passed, 1 skipped, 32 warnings in 220.88s`（含 PG01 `3` 项、PG02/R1/收尾 `11` 项、迁移启动 `8` 项；跳过 `test_migrations.py:348` 因 `TEST_POSTGRES_URL` 未设；`32` 条 Alembic `path_separator` 告警沿自既有基线） |
| 临时容器清理核查 | `docker ps -a --filter name=smartpv-b1pg01-` / `smartpv-b1pg02-` | `0` | `PG01_LEFT=` 与 `PG02_LEFT=` 均为空，零残留容器 |

---

## 5. 未执行项目与剩余风险

- **未执行项目**：按本轮模块级回归策略且未改动跨模块公共组件或前端代码，**本轮未执行全量 `pytest` 与无关 Node 前端测试**；未连接真实业务数据库，也未启动历史数据迁移或部署。
- **剩余风险与后续范围**：
  1. 本轮部分索引检测重点验证了“期望全表索引 vs 实际带有 `WHERE` 谓词的部分索引”的语义弱化场景；未实现任意 SQL 谓词语义等价推理，若未来模型本身声明部分索引且需校验不同条件表达式，将在对应迁移卡中补充。
  2. 回退方式：仅需撤销上述 5 个文件（或移除本轮对应增量）即可回到 `PG02-R1` 通过基线，不涉及迁移版本或外部库改动。

---

## 6. 阻塞项 B 局部补修记录（2026-12-16）

对应复验结论：[docs/tier2_p0b_pg02_finish_review_codex.md](tier2_p0b_pg02_finish_review_codex.md)（仅针对测试层子任务 B 做局部补修；未修改 `src/` 业务代码、未修改 `0001_initial_schema.py`、未修改版本号、未提交或推送 Git）。

### 6.1 实际调用路径红灯与绿灯证据

1. **红灯复现（无 Docker 故障注入）**：
   - 新增 `test_b1_pg02_finish_b_real_callsites_redacted_on_failure`，通过临时 pytest 插件替换 `test_pg_b1_pg01` 与 `test_pg_b1_pg02` 的 `_ephemeral_pg_container` 和 `_run_clean_python`，使用动态生成敏感标记覆盖真实测试调用入口。
   - 运行：`python -m pytest -q -W error::pytest.PytestUnhandledThreadExceptionWarning tests/test_pg_b1_pg02.py -k finish_b_real_callsites`
   - 结果：退出码 `1`（`1 failed, 11 deselected in 3.64s`），在 `tests/test_pg_b1_pg01.py:228`（`pre_boot` 预期失败却返回 `0` 且 `stderr` 含标记）即触发 `CALLSITE_LEAKED_MARKER: pg01_pre_boot_0_stderr_leak`（`assert pre_boot.returncode != 0` 在 `_assert_no_secret_leak` 之前执行导致 pytest 断言重写回显 `CompletedProcess`）。
   - 随后统一调用顺序后在 JSON 异常分支又额外捕获一次红灯：`CALLSITE_LEAKED_RAW_PAYLOAD: pg02_finish_a_nonleak_bad_json`（原因：`pytest.fail` 在 `except Exception` 块内调用会携带原始 `JSONDecodeError` 作为 `__context__`，且 `_parse_json_stdout` 处于 `assert` 语句中）。改为解析赋值脱离 `assert` 且在 `except` 块外调用 `pytest.fail` 后彻底消除。
2. **绿灯对照（无 Docker 故障注入）**：
   - 运行：`python -m pytest -q -W error::pytest.PytestUnhandledThreadExceptionWarning tests/test_pg_b1_pg02.py -k finish_b`
   - 结果：退出码 `0`（`2 passed, 10 deselected in 38.51s`），覆盖：
     - PG01 真实入口（`pre_boot` 返回 `0` 且 `stderr` 含动态标记）→ 退出 `1`，报告含 `SECRET_LEAK_DETECTED`，**无任何标记回显**；
     - PG02 真实入口（`finish_a` 首次 `mig` 返回 `1` 且 `stderr` / `stdout` 分别含动态标记）→ 退出 `1`，报告含 `SECRET_LEAK_DETECTED`，**无任何标记回显**；
     - 无泄漏 `mig` 返回 `1` → 退出 `1`，报告含 `SUBPROCESS_EXIT_NONZERO` 与步骤名，**不回显原始 `stdout`/`stderr`**；
     - 无泄漏非法 JSON → 退出 `1`，报告含 `SUBPROCESS_JSON_INVALID` 与步骤名，**不回显原始输出**；
     - PG01 `chk_before` 严格退出码 `1` 收到 `2` → 退出 `1`，报告含 `SUBPROCESS_EXIT_MISMATCH`，**未放宽为任意非零，不回显原始输出**；
     - 原 `finish_b` 内层助手探测（含新增 `_assert_output_contains` 缺失输出脱敏 `SUBPROCESS_OUTPUT_MISSING`）→ 全部通过、零标记回显。

### 6.2 统一修改的测试范围

- [tests/test_pg_b1_pg01.py](../tests/test_pg_b1_pg01.py)：新增 `__tracebackhide__ = True` 的 `_assert_exit_nonzero`、`_assert_exit_code`、`_parse_json_stdout`；将全部子进程调用点统一改为“先 `_assert_no_secret_leak(...)`，再通过脱敏助手断言退出状态（保留 `chk_before` 严格 `== 1`）与解析 JSON”，移除所有直接 `.returncode` 与 `json.loads(...)` 裸断言。
- [tests/test_pg_b1_pg02.py](../tests/test_pg_b1_pg02.py)：补齐 `__tracebackhide__ = True` 的 `_assert_exit_code`、`_parse_json_stdout`、`_assert_output_contains`；加固 `_ephemeral_pg_container` 失败提示为固定分类 `CONTAINER_START_FAILED`；全文件全部子进程调用点统一改为先检泄漏、再按脱敏助手校验退出码/严格 `1`/JSON/诊断文案；扩展 `finish_b` 并新增 `test_b1_pg02_finish_b_real_callsites_redacted_on_failure`。
- [docs/tier2_p0b_pg02_finish_report.md](tier2_p0b_pg02_finish_report.md)（本节）与 [CHANGELOG.md](../CHANGELOG.md)（`[Unreleased]`）。

### 6.3 最终回归结果与容器核查

| 检查项目 | 执行命令 | 退出码 | 结果与说明 |
|---|---|---|---|
| 全仓 Ruff 静态检查 | `.testdeps\bin\ruff.exe check --no-cache d:\agent1\projects\smartpv-support-agent` | `0` | `All checks passed!` |
| 受影响测试集回归（PG01 + PG02 全套） | `python -m pytest -v -rs -W error::pytest.PytestUnhandledThreadExceptionWarning tests/test_pg_b1_pg01.py tests/test_pg_b1_pg02.py` | `0` | `15 passed in 209.78s (0:03:29)`（完整日志存本地 `.pytest-runs/pg02_finish_b_patch.log`） |
| `tests/test_migrations.py`（有效复用） | 沿用紧邻上一轮未改 `src/` 的执行结果 | `0` | `8 passed, 1 skipped`（`TEST_POSTGRES_URL` 未设跳过 `1` 项；本轮未改 `migrations_support.py` 或迁移测试） |
| 临时容器清理 | `docker ps -a --filter name=smartpv-b1pg01-` / `smartpv-b1pg02-` | `0` | `PG01_LEFT=` 与 `PG02_LEFT=` 均为空，零残留容器 |
| 全量 `pytest` 与 Node 前端测试 | — | — | 按本轮局部测试策略未执行（仅修改测试文件，未改 `src/` 与前端 JS） |
