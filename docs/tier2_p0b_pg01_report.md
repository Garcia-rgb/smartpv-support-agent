# 第二梯队 B1-PG01 交付报告（真实隔离 PostgreSQL 空库迁移与试点启动）

日期：2026-12-15  
对照依据：[协作流程](agent_workflow.md)、[数据库决策与 B1-PG01](tier2_p0b_pg01.md)  
范围声明：严格限定于 `B1-PG01` 单卡范围，未操作已有业务库，未修改 `0001_initial_schema` 历史结构语义，未提前开展旧库搬迁、备份/恢复演练、T11 单位后缀返修、Redis/B2、桌面客户端、Git 提交或部署。

---

## 一、环境与固定镜像摘要（实测）

- **容器引擎**：Docker Desktop Engine `29.7.2`
- **固定镜像**：`pgvector/pgvector:pg16`
- **镜像摘要（RepoDigest）**：`pgvector/pgvector@sha256:ccc6e83d6e35e931dc7c5def2022729d5a6c370318d099181995567ff1fb4d6b`
- **PostgreSQL 实际版本**：`PostgreSQL 16.15 (Debian 16.15-1.pgdg12+2) on x86_64-pc-linux-gnu, compiled by gcc (Debian 12.2.0-14+deb12u1) 12.2.0, 64-bit`
- **`vector` 扩展版本**：`0.8.6`

---

## 二、一条可复跑验收命令

确保本机 Docker Engine 处于运行状态后，在仓库根目录执行（测试内部自建一次性随机凭据容器，不继承 `.env`/`DATABASE_URL`/`TEST_POSTGRES_URL`，不挂载 `postgres_data` 或 `init.sql`）：

```powershell
Set-Location 'd:\agent1\projects\smartpv-support-agent'
$env:PYTHONUTF8='1'
$env:DISABLE_SQLALCHEMY_CEXT='1'
$env:PYTHONPATH='src;.localdeps;.localdeps\win32;.localdeps\win32\lib;.testdeps'
python -W error::pytest.PytestUnhandledThreadExceptionWarning -m pytest tests/test_pg_b1_pg01.py -v --basetemp=.pytest-runs/b1-pg01-green
```

---

## 三、单卡 TDD 红灯与绿灯实测证据

### 3.1 首轮红灯与后续真实失败证据
1. **容器引擎断开红灯（`b1-pg01-red`）**：首次在 `Docker Desktop.exe` 被上一命令退出清理时执行 `pytest tests/test_pg_b1_pg01.py`，3 项测试均明确拒绝跳过并立即失败（`3 failed in 1.14s`），证实无可用 Docker 实例时不会跳过返回成功。
2. **首轮连通即通过的既有能力（`task-2506`，忠实保留不伪造红灯）**：在同一命令保持 Docker 引擎在线后首次运行，3 项用例直接通过（`3 passed in 63.81s`），证明此前 B1 固化的 `0001_initial_schema.py`、`migrations_support.py`、`main.py` 与 `scripts/migrate.py` / `scripts/check_schema.py` 的核心 PG 迁移与启动校验路径已可走通。
3. **补充目录校验时暴露的失败（`task-2514`）**：补充 PG 系统目录精确检查时因外键总数误写为 14 触发真实断言失败（`1 failed, 9 passed, 1 skipped`，实测公共模式外键总数为 **15**）；修正为 `assert cat["fk_count"] == 15` 及 Ruff 3 处格式/异常类型问题（`E501` 与 `B017`）后全绿。

### 3.2 最终绿灯与全量实测结果（最后一次代码修改后运行）
- **Ruff 静态检查**：
  - 命令：`.\.testdeps\bin\ruff.exe check src scripts migrations tests/test_pg_b1_pg01.py tests/test_migrations.py tests/test_task_evaluation.py tests/test_optimization_*.py tests/test_streaming.py tests/test_tier1_retrieval.py`
  - 退出码：**`0`**（`All checks passed!`）。
- **PG01 + 迁移专项（`task-2520`）**：
  - 命令：`python -W error::pytest.PytestUnhandledThreadExceptionWarning -m pytest tests/test_pg_b1_pg01.py tests/test_migrations.py -v -rs --basetemp=.pytest-runs/b1-pg01-green`
  - 结果：**`10 passed, 1 skipped in 113.97s`**，退出码 **`0`**（其中 `tests/test_pg_b1_pg01.py` 3/3 全部通过；唯一跳过项为 `tests/test_migrations.py:336`，因未设 `TEST_POSTGRES_URL` 保留旧环境变量钩子跳过）。
- **全量隔离 Pytest（`task-2520`）**：
  - 命令：`python -W error::pytest.PytestUnhandledThreadExceptionWarning -m pytest -q -rs --basetemp=.pytest-runs/b1-pg01-all`
  - 结果：**`467 passed, 2 skipped in 174.12s`**，退出码 **`0`**，无 `PytestUnhandledThreadExceptionWarning`。
  - 2 个跳过项：`tests\test_migrations.py:336`（未提供 `TEST_POSTGRES_URL`）与 `tests\test_semantic.py:85`（未提供 `SEMANTIC_MODEL_PATH`）。

---

## 四、B1-PG01 验收要点核对明细

1. **未迁移空库阻断启动与独立迁移建表**（`test_b1_pg01_empty_pg_migrate_and_pilot_boot_and_idempotency`）：
   - 独立空工作目录子进程以 `APP_ENV=pilot` 启动 `lifespan`：退出码 **非零**，`scripts/check_schema.py --json` 返回退出码 **`1`**、`table_count = 0`（确认未自动建表）。
   - 执行 `scripts/migrate.py`：退出码 **`0`**、`action = "upgraded"`、`schema.ok = True`。
   - 执行 `scripts/check_schema.py --json`：退出码 **`0`**、`ok = True`、`dialect = "postgresql"`、`table_count = 18`、`current_revision = "0001_initial_schema"`、`diffs = []`。
2. **PostgreSQL 目录与模式核对**：
   - `vector` 扩展存在（`0.8.6`）；18 张业务表齐全；`document_chunks.embedding` 实测类型为 **`vector(384)`**；`messages.created_at` 为 **`timestamp with time zone`**。
   - 外键 **`15`** 个全部存在（含 `document_access_grants` 两处 `ON DELETE CASCADE`，`confdeltype = 'c'`）；`reviewed_cases` 存在唯一约束（`contype = 'u'`）；`0001_initial_schema` 声明的 18 个索引名（含 `ix_user_accounts_username`、`ix_source_documents_checksum` 等）全部存在于 `pg_indexes`；`information_schema.columns.column_default` 全为 `NULL`（与 `models.py` Python 端默认值一致，无意外 DDL 默认值）。
3. **真实连接落库、重复升级幂等与版本篡改拦截**：
   - `APP_ENV=pilot` 独立子进程启动 `lifespan` 并写入合成会话与消息，`SELECT current_database()` 确认连接精准落到该一次性容器库，`conversations` 与 `messages` 各落库 1 条且中文内容一致。
   - 重复执行 `scripts/migrate.py`：退出码 **`0`**、`action = "already_at_head"`，`alembic_version` 及合成数据保持 `(1, 1, "合成PG测试消息")` 不变。
   - 篡改 `alembic_version` 为 `'9999_invalid_rev'` 后（`test_b1_pg01_wrong_revision_blocks_pilot_and_production_without_mutation`）：`APP_ENV=pilot` 与 `APP_ENV=production` 启动均返回 **非零退出码**，且 `alembic_version` 仍为 `'9999_invalid_rev'`、业务表无任何写入或改写。
4. **迁移账号 vs 运行账号权限边界**（`test_b1_pg01_least_privilege_runtime_role_boundary`）：
   - **迁移账号（`mig_<hex>`）**：负责执行 `scripts/migrate.py`，持有库内建扩展、DDL 与写 `alembic_version` 权限。
   - **运行账号（`rt_<hex>`）**：`NOSUPERUSER NOCREATEDB NOCREATEROLE`，撤销 `public` 模式 `CREATE` 权限，仅授予 `USAGE ON SCHEMA public`、18 张业务表 DML 与 `alembic_version` 只读 `SELECT`（已撤销 `INSERT/UPDATE/DELETE ON TABLE alembic_version`）。实测该运行账号可在 `APP_ENV=pilot` 下通过 `lifespan` 校验并读写合成会话与消息，且执行 `CREATE TABLE` 触发 `sa.exc.DBAPIError` 被数据库拒绝。
5. **输出脱敏与容器清理**：
   - 全部 `migrate.py`、`check_schema.py` 与 `lifespan` 子进程的 `stdout`/`stderr` 均经 `_assert_no_secret_leak` 验证，**不含完整数据库连接串与账号密码**。
   - 测试夹具使用 `--rm` + `finally: docker rm -f <container_name>`，复测收尾检查 `docker ps -a --filter name=smartpv-b1pg01-` 输出 **`LEFT_CONTAINERS=`（空）**，零残留临时容器。

---

## 五、变更清单与未验项

### 5.1 本卡改动文件
- 新增：[tests/test_pg_b1_pg01.py](file:///d:/agent1/projects/smartpv-support-agent/tests/test_pg_b1_pg01.py)
- 新增：[docs/tier2_p0b_pg01_report.md](file:///d:/agent1/projects/smartpv-support-agent/docs/tier2_p0b_pg01_report.md)
- 更新：[CHANGELOG.md](file:///d:/agent1/projects/smartpv-support-agent/CHANGELOG.md)（在 `## [Unreleased]` 下补充 `B1-PG01` 条目）
- 未改动 `migrations/versions/0001_initial_schema.py`、`src/support_agent/*` 或 `scripts/*`（经实测现有实现在真实 PG16 + pgvector 下已可走通上述行为）。

### 5.2 未验证项与后续衔接
- **前端 Node 测试**：当前 Windows Shell 实测 `node=missing`（未安装 Node.js），本轮未在本地重跑 `tests/js/*.cjs`（本卡未改动任何 JS/前端文件）。
- **本卡范围外留待后续独立卡片实施项**（见 [tier2_p0b_pg01.md](file:///d:/agent1/projects/smartpv-support-agent/docs/tier2_p0b_pg01.md) 后续顺序）：额外唯一索引与默认值漂移的 PG 实测、`pg_dump`/`pg_restore` 恢复演练、默认配置与测试环境全量切换 PostgreSQL、移除 SQLite 运行依赖、T11 单位后缀修复、B2 Redis 共享状态与桌面客户端。
