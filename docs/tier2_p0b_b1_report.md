# 第二梯队 P0-B1 实施与验收报告（Alembic 迁移基线 + T11 数值精确评分）

日期：2026-12-15  
对照依据：[P0-A 第二次返修复验与 P0-B 交接](tier2_p0a_final_review_codex.md)、[V2.0 第二节 B1](tier2_implementation_v2.md) 与 [远程客户端方案](remote_client_plan_2026-12-15.md)。  
边界声明：本轮仅完成 P0-A 遗留 T11 数值精确评分修复及 P0-B1 Alembic 数据库迁移基线；不提前开发 P0-B2（Redis/多 Worker）、桌面客户端、业务工作流；不连接/修改真实 `support_agent.db`，不调用外部模型，不执行 `git add` / `commit` / `push` 或部署。

---

## 一、P0-A 遗留问题：T11 数值评分修复及正反例结果

### 1.1 修复原理（`src/support_agent/services/task_evaluation.py`，版本 `p0a-task-1.3`）
- **结构化字段 `expected_calculation`**：在 `SUPPORTED_STEP_CHECK_KEYS` 中新增 `expected_calculation`（包含 `tool`、`value`、`unit`、`tolerance`）。`validate_task_suite` 校验 `value` 与 `tolerance >= 0` 必须为有限 `Decimal`，`unit` 为非空字符串；同时要求声明 `calculation_accurate` 的任务必须在声明了 `"calculator"` 工具的 `step_checks` 条目上提供 `expected_calculation`。
- **完整结果解析与 `Decimal` 比较**：新增 `_extract_calculation_result` 与 `_match_expected_calculation`，优先从明确结果字段（`(?:计算结果|最终结果|总计|结果)\s*[:：=]\s*([-+]?\d+(?:\.\d+)?)\s*([A-Za-z%μΩ°/]+)?`）提取最后一条计算结果数值与单位（仅在纯单值响应下允许无标签回退），再校验 `abs(actual - expected) <= tolerance` 且单位大小写无关精确相等，杜绝 `13200 kVA` 子串误命中 `1320 kVA` 或由中间值 `"1200 kW"` 冒充单位。
- **步骤绑定**：`calculation_accurate` 绑定到 `expected_calculation` 所在计算步骤，要求该步 `calculator` 工具实际成功调用且 `Decimal` 与单位均匹配；仅有第 1 步报文文本而缺少计算步骤结构化期望时，`validate_task_suite` 拒绝运行，直调 `_run_implemented_task` 返回 `failed`。
- **夹具更新**：`tests/fixtures/tier2_task_eval.json` 中 `T11` 的 `step_checks[1]` 已补充 `"expected_calculation": {"tool": "calculator", "value": "1320", "unit": "kVA", "tolerance": "0"}`（未修改计算业务代码）。

### 1.2 T11 正反例回归结果（`tests/test_task_evaluation.py::test_task_eval_t11_decimal_value_unit_and_step_binding`）

| 测试用例 | 实际输出摘要 | `calculation_accurate` | 任务结果 / 门禁退出码 |
|---|---|---|---|
| **8 台正例**（预期 `1320 kVA`，移除文本子串回退） | `计算结果：1320 kVA` | `True` | `passed` |
| **80 台反例**（预期 `1320 kVA`） | `计算结果：13200 kVA` | `False` | `failed`；CLI `--implemented-only-gate` 退出码 **非零** |
| **9 台反例**（预期 `1320 kVA`） | `计算结果：1485 kVA` | `False` | `failed` |
| **错误单位反例**（预期 `1320 kW`，正文另含 `1200 kW`） | `计算结果：1320 kVA` | `False` | `failed`（未被中间 `1200 kW` 误导） |
| **缺步骤期望反例**（删去第 2 步 `expected_calculation`，仅留第 1 步校验） | 仅有 Modbus 报文校验 | `False` | `validate_task_suite` 抛 `ValueError`；直调 `_run_implemented_task` 返回 `failed` |

---

## 二、Alembic 迁移实现原理与启动解耦

### 2.1 新增与修改模块清单
- **依赖声明**：`pyproject.toml` 新增 `"alembic>=1.14,<2"`，并将 `alembic 1.20.1` 安装至本地隔离目录 `.localdeps`。
- **Alembic 配置与异步环境**：
  - `alembic.ini`：纯 ASCII 配置（规避中文 Windows 下 `alembic` 按 `locale`/`cp936` 读取配置文件触发 `UnicodeDecodeError`），默认留空 `sqlalchemy.url`，通过 `-x url=...`、程序参数或 `Settings.database_url` 注入目标库。
  - `migrations/env.py` & `migrations/script.py.mako`：支持 `sqlite+aiosqlite://` 与 `postgresql+asyncpg://` 双异步驱动、支持外部连接复用（`config.attributes["connection"]`）避免在异步 pytest / lifespan 中嵌套 `asyncio.run`，并支持 `--sql` 离线导出、`render_as_batch=True`（SQLite）及 `compare_type=True`。
  - `migrations/versions/0001_initial_schema.py`：严格基于当前 `src/support_agent/models.py` 手写冻结全部 18 张表结构、主键、外键、唯一约束及索引（未调用 `Base.metadata.create_all`）。
- **核心校验与运维支持（`src/support_agent/migrations_support.py`）**：
  - `inspect_schema(database_url)`：核对 `alembic_version` 与 18 张表的表名、列名、`nullable`、字段类型（使用 SQLAlchemy `col_type.dialect_impl(sync_conn.dialect)` 按连接方言展开后对比，精确兼容 `with_variant(JSON, "sqlite")`）、主键、外键（含 `ondelete`）、唯一约束/唯一索引及普通索引。
  - `verify_database_compatibility(database_url)`：版本或结构任意一项不匹配即抛出 `RuntimeError` 阻断启动。
  - `upgrade_database(...)` / `downgrade_database(...)` / `render_offline_sql(...)`。
- **独立运维脚本**：
  - `scripts/migrate.py`：支持 `--database-url`、`--target`、`--stamp-legacy-if-match`、`--backup-dir`、`--sql`、`--downgrade`；**默认显式禁止指向本地真实 `./support_agent.db`**。
  - `scripts/check_schema.py`：在原 `HEAD` 列级对比脚本基础上升级为 Alembic 版本 + 全量结构（列/可空/类型/主外键/唯一约束/索引）只读核查，支持 `--database-url`、`--json`，同时保留无参数读取 `Settings.database_url` 的兼容行为（通过返回 `0`，漂移返回 `1`）。
- **生产启动解耦（`src/support_agent/config.py`、`src/support_agent/main.py`）**：
  - `Settings` 新增 `auto_create_schema: bool | None = None`。
  - `main.py` `lifespan()` 在 `app_env in {"production", "pilot"}` 或 `auto_create_schema is False` 时**禁止调用 `create_schema()`**，改为调用 `await verify_database_compatibility(settings.database_url)`（未迁移或结构漂移即拒绝启动）；`development` 默认路径及现有测试快速建表路径保留不变。
- **未来客户端边界预留**：未新增任何桌面客户端表（如 `projects` / 会话扩展字段），保留 `docs/remote_client_plan_2026-12-15.md` 约定的 `0001` 干净基线供后续独立迁移演进。

---

## 三、实际数据库结构清单（18 张表）与方言差异

冻结版本：`0001_initial_schema`（`models.py` 共 18 张业务表；已纳入 Alembic 后库内另含 `alembic_version` 表）。

| 序号 | 表名 | 主键 | 外键 (`-> 引用表 [级联]`) | 唯一约束 / 唯一索引 | 普通索引 |
|---:|---|---|---|---|---|
| 1 | `conversations` | `id` (`VARCHAR(36)`) | — | — | `ix_conversations_user_id` |
| 2 | `user_accounts` | `id` (`VARCHAR(36)`) | — | `ix_user_accounts_username`（唯一索引） | — |
| 3 | `login_sessions` | `token_hash` (`VARCHAR(64)`) | `user_id -> user_accounts.id` | — | `ix_login_sessions_user_id` |
| 4 | `messages` | `id` (`VARCHAR(36)`) | `session_id -> conversations.id` | — | `ix_messages_session_id` |
| 5 | `source_documents` | `id` (`VARCHAR(36)`) | — | `ix_source_documents_checksum`（唯一索引） | — |
| 6 | `document_access_grants` | `(document_id, user_id)` | `document_id -> source_documents.id [CASCADE]`; `user_id -> user_accounts.id [CASCADE]` | — | `ix_document_access_grants_user_id` |
| 7 | `message_images` | `id` (`VARCHAR(36)`) | `message_id -> messages.id` | — | `ix_message_images_message_id` |
| 8 | `input_receipts` | `id` (`VARCHAR(64)`) | — | — | — |
| 9 | `document_chunks` | `id` (`VARCHAR(36)`) | `document_id -> source_documents.id` | — | `ix_document_chunks_document_id` |
| 10 | `tickets` | `id` (`VARCHAR(36)`) | `session_id -> conversations.id` | — | `ix_tickets_session_id` |
| 11 | `feedback` | `id` (`VARCHAR(36)`) | `message_id -> messages.id` | — | `ix_feedback_message_id` |
| 12 | `evaluation_runs` | `id` (`VARCHAR(36)`) | — | — | — |
| 13 | `audit_logs` | `id` (`VARCHAR(36)`) | — | — | `ix_audit_logs_action` |
| 14 | `consumed_confirmation_tokens` | `token_hash` (`VARCHAR(64)`) | `ticket_id -> tickets.id` | — | `ix_consumed_confirmation_tokens_ticket_id` |
| 15 | `service_cases` | `id` (`VARCHAR(36)`) | `session_id -> conversations.id` | — | `ix_service_cases_user_id` |
| 16 | `reviewed_cases` | `id` (`VARCHAR(36)`) | `document_id -> source_documents.id`; `service_case_id -> service_cases.id` | `(service_case_id)`（唯一约束） | `ix_reviewed_cases_status` |
| 17 | `oam_package_artifacts` | `id` (`VARCHAR(36)`) | `message_id -> messages.id`; `session_id -> conversations.id` | — | `ix_oam_package_artifacts_message_id`, `_session_id`, `_user_id` |
| 18 | `oam_session_contexts` | `session_id` (`VARCHAR(36)`) | `session_id -> conversations.id` | — | `ix_oam_session_contexts_user_id` |

### `pgvector` 与 SQLite 向量列及前置条件差异
- **SQLite (`sqlite+aiosqlite://`)**：`document_chunks.embedding` 落盘为 `JSON NOT NULL`，无需向量扩展；支持开发与隔离测试零外部扩展运行。
- **PostgreSQL (`postgresql+asyncpg://`)**：`0001_initial_schema.upgrade()` 在建表前执行 `CREATE EXTENSION IF NOT EXISTS vector`（要求连接账号或预建库具备安装/使用 `pgvector` 扩展权限），并将 `document_chunks.embedding` 建为 `VECTOR(<vector_dimension>) NOT NULL`（hash 后端默认 `384`、onnx 默认 `512`，可通过 `-x vector_dimension=...` 或环境变量指定）。

---

## 四、新旧数据库兼容方案与漂移拦截

1. **空库初始化升级**：通过 `scripts/migrate.py --database-url <url>` 执行 `upgrade head`，写入全部 18 张表及 `alembic_version = 0001_initial_schema`。
2. **重复升级幂等**：若当前版本已是 `head` 且 `inspect_schema().ok == True`，返回 `action="already_at_head"`，不重复执行 DDL；若在 `head` 但存在结构漂移，立即抛错阻断。
3. **旧库纳管（无 `alembic_version`）**：
   - 未显式授权 `--stamp-legacy-if-match` 时拒绝自动修改。
   - 即便显式传入 `--stamp-legacy-if-match`，`upgrade_database` 仍先做全量结构核对：**存在任意缺表、多余表、缺列、类型/可空不符、主外键或索引缺失时一律禁止 `stamp` 并抛出 `RuntimeError`**；仅当 18 张表结构与基线 100% 一致时，先备份再 `stamp 0001_initial_schema` 并补跑至目标版本，历史数据与二进制内容完整保留。
4. **生产启动防护**：`app_env` 为 `production`/`pilot` 或 `auto_create_schema=False` 时，启动阶段仅执行 `verify_database_compatibility()`，对未迁移库或漂移库直接拒绝启动。

---

## 五、数据恢复与回滚方案

1. **SQLite 备份与自动恢复**：
   - `backup_sqlite_file(database_url, backup_dir)` 在执行 `stamp` / `upgrade` / `downgrade` 前将 `.db` 复制至 `<backup_dir>/<stem>.<UTCstamp>.bak.db`。
   - 迁移执行异常或迁移后一致性校验失败时，`upgrade_database` / `downgrade_database` 自动调用 `restore_sqlite_file()` 用备份覆盖目标库并清理残留 `-wal`/`-shm` 文件（已在 `test_failed_migration_auto_restores_sqlite_backup` 验证：中途删除 `message_images` 表后抛出异常，恢复后历史记录及图片/OAM 二进制 SHA-256 100% 复原）。
2. **版本回滚**：支持 `python scripts/migrate.py --database-url <url> --downgrade base --backup-dir <dir>` 按依赖逆序安全撤销迁移（仅限测试或可控维护窗口使用；生产推荐先还原逻辑备份）。
3. **PostgreSQL 运维建议**：迁移前务必先执行 `pg_dump` 逻辑备份或在事务可控副本库先行演练，再对目标库运行 `scripts/migrate.py`。

---

## 六、隔离环境实测结果与未验证项

环境变量：`$env:PYTHONUTF8='1'; $env:DISABLE_SQLALCHEMY_CEXT='1'; $env:PYTHONPATH='src;.localdeps;.localdeps\win32;.localdeps\win32\lib;.testdeps'`

### 6.1 本轮实测全部通过项（全部运行于最后一次代码修改后）
1. **Ruff 静态代码检查**
   - 命令：`.\.testdeps\bin\ruff.exe check src scripts migrations tests/test_migrations.py tests/test_task_evaluation.py tests/test_optimization_*.py tests/test_streaming.py tests/test_tier1_retrieval.py`
   - 结果：退出码 **`0`**，`All checks passed!`。
2. **全量隔离 Pytest（严格告警模式）**
   - 命令：`python -W error::pytest.PytestUnhandledThreadExceptionWarning -m pytest -q -rs --basetemp=.pytest-runs/p0b-b1-all-final`
   - 结果：退出码 **`0`**，**`464 passed, 2 skipped in 132.68s`**（含 `tests/test_migrations.py` 7 项临时 SQLite + CLI + 启动校验通过、1 项跳过，以及 `tests/test_task_evaluation.py` 11 项通过，无 `PytestUnhandledThreadExceptionWarning`）。
   - 2 个跳过项实情：
     - `SKIPPED [1] tests\test_migrations.py:336: 未提供 TEST_POSTGRES_URL，跳过真实 PostgreSQL 迁移测试`
     - `SKIPPED [1] tests\test_semantic.py:85: 未提供 SEMANTIC_MODEL_PATH，跳过真实模型`
3. **CLI 门禁实测**
   - `python scripts/run_acceptance.py --task-eval tests/fixtures/tier2_task_eval.json --min-task-success-rate 0.9 --output .pytest-runs/p0b-b1-task-full.json`：退出码 **`1`**（`passed=4, implemented_total=4, total=12, not_implemented=8, full_success_rate=0.3333`）。
   - `python scripts/run_acceptance.py --task-eval tests/fixtures/tier2_task_eval.json --implemented-only-gate --min-task-success-rate 1.0 --output .pytest-runs/p0b-b1-task-impl.json`：退出码 **`0`**（`implemented_success_rate=1.0, critical_ok=true, outbound_violations=0`）。
   - `python scripts/run_acceptance.py --benchmark tests/fixtures/tier1_synthetic_benchmark.json --mode application_e2e --min-route-acc 0.95 --min-skill-acc 1.0 --min-tool-acc 1.0 --min-recall-at-3 0.85 --min-safety-rate 1 --output .pytest-runs/p0b-b1-e2e.json`：退出码 **`0`**（`route_ok=1.0, answer_source_ok=1.0, skill_ok=1.0, tool_ok=1.0, recall_at_3=1.0, safety_ok=1.0`）。

### 6.2 明确标注的未验证项
- **真实 PostgreSQL + `pgvector` 运行时迁移验证尚未执行**：本机未安装 `psql`、未设置 `TEST_POSTGRES_URL`，因此仅验证了 PostgreSQL 离线 DDL 生成（`CREATE EXTENSION IF NOT EXISTS vector`、`VECTOR(384)`、`ON DELETE CASCADE`），**尚未在真实 PostgreSQL 实例上实测联调**（后续可在隔离测试 PostgreSQL 启动后设置 `TEST_POSTGRES_URL` 重跑 `tests/test_migrations.py` 补验）。
- **前端 Node 测试未在本 Shell 重跑**：当前 Windows Shell `Get-Command node` 返回 `node=missing`（本轮未修改任何 JS/前端文件）。

---

## 七、Git 工作区盘点与版本固化建议

- **当前分支与基线**：`snapshot/gemini-2026-12-11`（`HEAD aaa4ea8`），当前工作区全部改动尚未暂存、提交或推送。
- **P0-B1 本轮涉及文件**：
  - 修改：`pyproject.toml`、`src/support_agent/config.py`、`src/support_agent/main.py`、`src/support_agent/services/task_evaluation.py`、`scripts/check_schema.py`、`tests/fixtures/tier2_task_eval.json`、`tests/test_task_evaluation.py`、`docs/tier2_evaluation.md`、`CHANGELOG.md`。
  - 新增：`alembic.ini`、`migrations/env.py`、`migrations/script.py.mako`、`migrations/versions/0001_initial_schema.py`、`src/support_agent/migrations_support.py`、`scripts/migrate.py`、`tests/test_migrations.py`、`docs/tier2_p0b_b1_report.md`。
- **敏感与本地排除清单（提交时禁止纳入）**：`.env`、`.venv/`、`.localdeps/`（含刚安装至其中的 `alembic`/`Mako` 等）、`.testdeps/`、`.pytest-runs/`、`*.db`（含 `support_agent.db`）、`knowledge_base/`、`/.backups/`、`/.logs/`、`/recovery/`、`/本地文档/`、`.desktop/`，以及未跟踪但含业务真实问题样本的 `tests/fixtures/real_benchmark_68.json`。
- **建议候选提交分组（待 Codex 验收 P0-B1 并由用户明确授权后逐组暂存提交）**：
  1. **Commit 1（既有优化与第一梯队基线）**：`config/agent.toml`、`src/support_agent/{config,graph,main,observability,schemas,streaming,tuning,tuning_management}.py`、`src/support_agent/services/{agent,agent_loop,business_skills,llm,llm_judge,local_model,rag,reranker,tools}.py`、`static/index.html`、`docker-compose.observability.yml`、`scripts/{bench_rag_synthetic,eval_retrieval_ab}.py`、`tests/{test_oam_pack,test_streaming,test_tier1_retrieval,test_optimization_*}.py`、`tests/js/*.cjs`、`.github/workflows/ci.yml`（注意提前将 `config.py`/`main.py` 按优化基线或随 P0-B1 一并提交）。
  2. **Commit 2（P0-A 评测与 T11 精确数值修复）**：`src/support_agent/services/{benchmark,task_evaluation}.py`、`scripts/run_acceptance.py`、`tests/fixtures/{tier1_synthetic_benchmark,tier2_task_eval}.json`、`tests/test_task_evaluation.py`。
  3. **Commit 3（P0-B1 Alembic 迁移基线）**：`pyproject.toml`、`alembic.ini`、`migrations/`、`src/support_agent/{config,main,migrations_support}.py`、`scripts/{migrate,check_schema}.py`、`tests/test_migrations.py`。
  4. **Commit 4（设计、验收文档与 `[Unreleased]` 日志）**：`CHANGELOG.md` 与 `docs/*.md`。
