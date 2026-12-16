# B1-PG02-R1 交付报告｜按数据库类型识别额外唯一索引

> 2026-12-16 [最终复验已通过](tier2_p0b_pg02_final_review_codex.md)。以下为当时记录。

日期：2026-12-16
任务卡：[docs/tier2_p0b_pg02_r1.md](tier2_p0b_pg02_r1.md) · 前置复验：[docs/tier2_p0b_pg02_review_codex.md](tier2_p0b_pg02_review_codex.md)
状态：**已完成单卡 TDD 返修与模块级回归，等待 Codex 独立验收**（未提交 Git、未推送远端、未改版本号）

---

## 1. 根因、关键实现与影响范围

- **根本原因**：[src/support_agent/migrations_support.py](../src/support_agent/migrations_support.py) 原 `_inspect_sync` 在构造 `act_standalone_indexes` 时，无条件执行了 `(idx.get("name") or "").startswith("sqlite_autoindex_")`，导致在 PostgreSQL 上手动创建的独立唯一索引 `sqlite_autoindex_probe` 被当作内部自动索引跳过，进而在 `check_schema.py`、应用启动校验与 `migrate.py`（`upgrade` / `--stamp-legacy-if-match`）三条链路同时漏报。
- **关键实现**：新增 `_is_constraint_backing_index(dialect, idx, act_uc_names)`：
  1. 若 `idx.get("duplicates_constraint")` 为真，或 `idx["unique"]` 且 `idx["name"] in act_uc_names`，判定为表级约束支撑索引（保留 PG 唯一约束去重）。
  2. 仅当 `dialect == "sqlite"` 时，才过滤 `sqlite_autoindex_*`；在 `postgresql` 等其他方言下不按名称特判豁免。
- **影响范围**：仅改动 `migrations_support.py` 中只读结构比对 `_inspect_sync` 的独立索引过滤分支；跨模块引用仅限 [main.py](../src/support_agent/main.py)（启动校验）、[check_schema.py](../scripts/check_schema.py) 与 [migrate.py](../scripts/migrate.py)，未影响数据库连接管理、全局事务或公共配置，因此按模块级回归策略覆盖上述受影响链路。

---

## 2. 红灯 / 绿灯测试证据

### 2.1 修复前红灯证据

- 命令：`python -m pytest -q -W error::pytest.PytestUnhandledThreadExceptionWarning d:\agent1\projects\smartpv-support-agent\tests\test_pg_b1_pg02.py -k b1_pg02_r1`
- 退出码：`1`（`2 failed, 1 passed, 5 deselected in 28.86s`）
- 对照差异：同库同数据同索引定义下，`unexpected` 通过；而 `sqlite_autoindex_probe` 在验证数据库确实对同 `user_id` 二次插入抛出 `IntegrityError` 后，仍导致：
  - `test_b1_pg02_r1_extra_unique_index_name_contrast[sqlite_autoindex_probe]`：`check_schema.py --json` 退出 `0`（预期 `1`）。
  - `test_b1_pg02_r1_sqlite_style_pg_index_blocks_migrate_stamp_and_boot`：`migrate.py` 退出 `0`（预期非 `0`）。

### 2.2 修复后绿灯与对照验证

1. 复跑同条 R1 专项命令：退出码 `0`（`3 passed, 5 deselected in 50.13s`）。
2. `unexpected` 与 `sqlite_autoindex_probe` 对照：两种名称下正常库均允许同用户创建 2 条会话，建索引后同用户二次插入均抛出 `IntegrityError`，`check_schema.py --json` 均退出 `1`、`ok=false` 且仅报告 `1` 条 `conversations: 多余唯一索引`。
3. 启动与迁移保护：
   - head（`0001_initial_schema`）库：相同配置下 `pilot` 与 `production` 正常库均可启动并写入合成消息；注入 `sqlite_autoindex_probe` 后，`migrate.py` 与 `pilot`/`production` 启动均因该索引失败并拒绝，原版本、2 条会话/消息与索引定义前后一致，无凭据/连接串回显。
   - 无版本旧库：注入 `sqlite_autoindex_probe` 后，`check_schema.py --json` 退出 `1`（`legacy_unversioned=true`），`migrate.py` 与 `migrate.py --stamp-legacy-if-match` 均拒绝操作并保持无 `alembic_version` 表、原有数据与索引不变。

---

## 3. 模块级回归结果（未执行全量回归）

> **明确标注**：本轮按模块级回归策略执行，**未执行全量 `pytest` 与无关 Node 前端测试**。完整模块级日志保存于本地 `.pytest-runs/pg02_r1_module.log`（忽略目录，不入 Git）。

| 检查项 | 命令 / 口径 | 退出码 | 结果与说明 |
|---|---|---|---|
| 模块级回归（PG01 + PG02 + 迁移启动） | `python -m pytest -v -rs -W error::pytest.PytestUnhandledThreadExceptionWarning tests/test_pg_b1_pg01.py tests/test_pg_b1_pg02.py tests/test_migrations.py` | `0` | `19 passed, 1 skipped, 32 warnings in 152.32s`（含 PG01 `3` 项、PG02 `5` 项、PG02-R1 `3` 项、迁移启动 `8` 项；跳过 `test_migrations.py:348` 因 `TEST_POSTGRES_URL` 未设；`32` 条 Alembic `path_separator` 告警沿自基线） |
| 全仓 Ruff 静态检查（有效复用） | `.testdeps\bin\ruff.exe check --no-cache d:\agent1\projects\smartpv-support-agent` | `0` | `All checks passed!`（于本次 R1 代码定稿后执行，之后未再修改任何 `.py` 文件） |
| 临时容器清理 | `docker ps -a --filter name=smartpv-b1pg01-` / `smartpv-b1pg02-` | `0` | `PG01_LEFT=` 与 `PG02_LEFT=` 均为空，零残留容器 |
| 全量 `pytest` 与 Node 前端测试 | — | — | **本轮未执行**（按模块级策略取消；此前 PG02 主卡已验证非 R1 Python 用例，本轮未改 JS） |

---

## 4. 未解决问题与回退方式

- **未解决问题 / 独立后续项**：
  - [PG02 验收报告](tier2_p0b_pg02_review_codex.md) 中的 **阻塞 2（服务端默认值表达式原文脱敏与测试断言防泄漏）** 及 **额外发现（部分唯一索引 `WHERE` 谓词比对）** 按任务卡边界未在本轮处理，留待后续独立卡片实施。
  - 本轮按模块级策略未复跑全量 pytest 与 Node 前端测试，也未连接真实业务/生产库。
- **回退方式**：仅需回退 [migrations_support.py](../src/support_agent/migrations_support.py)、[tests/test_pg_b1_pg02.py](../tests/test_pg_b1_pg02.py)（移除 R1 两个测试函数）及本报告与 `CHANGELOG.md` 对应条目，不影响 `0001` 迁移或现有业务库。

---

## 5. 修改文件清单

- [src/support_agent/migrations_support.py](../src/support_agent/migrations_support.py)
- [tests/test_pg_b1_pg02.py](../tests/test_pg_b1_pg02.py)
- [docs/tier2_p0b_pg02_r1_report.md](tier2_p0b_pg02_r1_report.md)
- [CHANGELOG.md](../CHANGELOG.md)
