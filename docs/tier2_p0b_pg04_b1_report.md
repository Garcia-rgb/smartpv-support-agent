# B1-PG04-B1 交付报告｜doctor 数据库诊断输出脱敏

- **任务编号**：`B1-PG04-B1`（仅完成 `doctor` 数据库诊断脱敏，未切换默认数据库后端、未启动 `PG04-B2`）
- **基线版本**：`main` 分支 `5dfd137`（`v1.20.0`）
- **任务规格**：[B1-PG04 任务卡](tier2_p0b_pg04.md#pg04-b1-给-gemini-的执行提示词) · [协作流程](agent_workflow.md)
- **完成日期**：2026-12-17

---

## 1. 交付摘要与改动文件清单

为后续将默认开发/部署入口切换为含凭据的 PostgreSQL 配置做好前置准备，本轮严格按 `PG04-B1` 边界对 [src/support_agent/cli.py](../src/support_agent/cli.py) 的数据库诊断输出与异常处理进行了脱敏改造：

1. **安全解析后端名称（`_parse_database_backend`）**：使用 `sqlalchemy.engine.make_url` 解析 `settings.database_url`，仅在已知数据库后端白名单（`postgresql` / `sqlite` / `mysql` / `mariadb` / `oracle` / `mssql`）内展示 `backend=<name>`，未知或非法格式统一归类为 `backend=unknown`，绝不回显用户名、口令、主机、库名、查询参数或非法 scheme。
2. **分阶段受控检查与必释引擎（`_database_row`）**：
   - 使用 `sqlalchemy.text("SELECT COUNT(*) FROM source_documents")` 与 `SELECT COUNT(*) FROM document_chunks` 进行计数查询，避免在 `_database_row` 中直接导入 `.models` / `.db`。
   - **地址解析失败**：返回 `WARN`、`status=config_error | category=DATABASE_URL_INVALID | action=...`。
   - **引擎创建失败**：将 `create_async_engine(...)` 纳入 `try/except`，失败返回 `WARN`、`status=config_error | category=DATABASE_ENGINE_INIT_FAILED | action=...`。
   - **连接与查询失败**：区分 `connected` 状态，连接阶段失败返回 `DATABASE_CONNECT_FAILED`，查询阶段失败返回 `DATABASE_QUERY_FAILED`，均附带可操作建议且不回显原始 SQL 或异常文本。
   - **引擎释放失败**：在独立 `finally` 块捕获 `await engine.dispose()` 异常；若前序已失败同时追加 `cleanup=DATABASE_DISPOSE_FAILED`，若前序查询成功但释放失败返回 `WARN`、`status=cleanup_error | category=DATABASE_DISPOSE_FAILED`。
   - **成功路径**：返回 `OK`、`backend=<name> | status=connected | <documents> documents / <chunks> chunks`，完整保留原有统计数字、`doctor` 与 `doctor --strict` 退出码语义。

### 本轮改动文件清单

| 类型 | 文件路径 | 说明 |
| --- | --- | --- |
| 修改 | [src/support_agent/cli.py](../src/support_agent/cli.py) | 新增 `_KNOWN_DB_BACKENDS`、`_parse_database_backend` 与脱敏分阶段 `_database_row` |
| 修改 | [tests/test_cli.py](../tests/test_cli.py) | 更新 SQLite 脱敏校验，新增成功/地址非法/引擎创建/连接/查询/释放失败、真实子进程不可达 PG 地址与 PG04-A 临时库回读用例 |
| 新增 | [docs/tier2_p0b_pg04_b1_report.md](tier2_p0b_pg04_b1_report.md) | 本交付报告 |
| 修改 | [CHANGELOG.md](../CHANGELOG.md) | 于 `[Unreleased]` 记录 PG04-B1 变更与验证结果（未改版本号） |

---

## 2. 逐行为 TDD 红绿证据、CLI 回归与 Ruff 结果

统一环境变量（Windows PowerShell 5.1）：
- `PYTHONUTF8=1`、`PYTHONIOENCODING=utf-8`、`DISABLE_SQLALCHEMY_CEXT=1`
- `PYTHONPATH=src;.localdeps;.localdeps\win32;.localdeps\win32\lib;.testdeps`

### 红灯证据（`src/support_agent/cli.py` 修改前）

- **命令**：`python -m pytest -q tests/test_cli.py -k "not real_pg"`
- **退出码**：`1`（`6 failed, 11 passed, 1 deselected in 2.08s`）
- **红灯事实**：
  - `test_doctor_returns_zero_on_a_fresh_checkout` 与 `test_doctor_redacts_postgresql_url_and_preserves_counts_and_strict` 失败：旧 `_database_row` 直接打印完整 `sqlite+aiosqlite:///...` 与 `postgresql+asyncpg://SYN_USER_01:SYN_PASS_01@...`；
  - `test_doctor_redacts_invalid_database_url_without_crashing` 与 `test_doctor_redacts_engine_creation_failure` 失败：`create_async_engine` 未在异常处理内，直接抛出 `ArgumentError` / `NoSuchModuleError` 崩溃；
  - `test_doctor_redacts_connect_query_and_dispose_failures` 失败：异常分支将完整 URL 与 `type(exc).__name__: {exc}` 输出到报告。

### 定稿后验证结果

| 验证环节 | 命令 | 退出码 | 结果摘要 | 耗时 / 证据路径 |
| --- | --- | --- | --- | --- |
| 全仓 Ruff 检查 | `.\.testdeps\bin\ruff.exe check --no-cache .` | `0` | `All checks passed!` | — |
| CLI 全模块回归（含 PG04-A 真实回读） | `python -m pytest -q -W error::pytest.PytestUnhandledThreadExceptionWarning tests/test_cli.py` | `0` | **`18 passed, 4 warnings`**（覆盖 11 项原有 CLI 契约 + 6 项 PG04-B1 脱敏/故障/子进程用例 + 1 项 PG04-A 真实临时 PG16 回读） | `11.69s`，日志存 `.pytest-runs/pg04_b1_cli.log`（写入于 `2026-12-17 09:03:35`，晚于 `cli.py` `08:58:51` 与 `test_cli.py` `09:02:42`） |
| 宿主机残留核验 | `docker ps -a --filter name=smartpv-pgtest-` / `--filter label=smartpv.test_run_id` | `0` | 均为空（零残留容器） | 标准输出 |

### PG04-A 临时 PostgreSQL 真实回读核验

- `test_doctor_real_pg_temporary_database_readback` 通过 `PG04-A` 隔离 `pgvector/pgvector:pg16` 临时库写入 1 条 `SourceDocument` 与 2 条 `DocumentChunk`（384 维），随后注入 `DATABASE_URL` 运行完整 `main(["doctor"])` 与 `main(["doctor", "--strict"])`：
  - 退出码分别为 `0`（`EXIT_OK`）与 `1`（`EXIT_ISSUES`，因未配远程模型 `WARN` 升级）；
  - 输出精确包含 `backend=postgresql`、`status=connected` 与 `1 documents / 2 chunks`；
  - `stdout` 与 `stderr` 零泄露 `postgresql+asyncpg://`、临时用户名、临时密码及随机库名。

---

## 3. 初验发现的边界问题（已在第 5 节解决）

在测试全新子进程执行 `python -m support_agent doctor` 并注入语法非法 `DATABASE_URL`（如 `invalid+SYN_SCHEME://...`）时观察到：
- 修改后的 `_database_row` 本身已能安全拦截并输出 `DATABASE_URL_INVALID`；
- 但同一次 `doctor` 流程中的 `_cache_row` 执行 `from .services.cache import close_store, get_store` 时，[src/support_agent/services/cache.py](../src/support_agent/services/cache.py#L26) 在模块顶层导入 `from ..models import DocumentChunk, SourceDocument`，进而链式触发 [src/support_agent/db.py](../src/support_agent/db.py#L14) 模块级 `create_async_engine(settings.database_url)` 抛出 `NoSuchModuleError`。
- 依据 `PG04-B1` 严格禁止修改缓存/Redis 模块与默认数据库入口模块的规定，本轮未修改 `cache.py` 与 `db.py`；地址解析失败与引擎创建失败由进程内替身测试覆盖，真实子进程 CLI 端到端测试改用语法合法但不可达的含凭据 PostgreSQL 地址验证。建议在 `PG04-B2` 统一入口改造时，一并消除 `cache.py` / `db.py` 的导入期引擎创建依赖。

---

## 4. 未验证项与回退方法

- **未验证项**：
  1. 按任务卡约定本轮仅运行 `tests/test_cli.py` 与全仓 Ruff，未重复执行全量 Python 回归与 Node 前端测试。
  2. 未修改生产默认后端（仍为 SQLite）、未改 `.env.example` / `Dockerfile`、未提前进入 `PG04-B2`。
- **回退方法** 核对本卡提交和后续改动，隔离未提交工作后仅反向应用本卡差异，逐块检查共享文件，保留其他变更。

---

## 5. PG04-B1-R1 修订返修记录（2026-12-17）

依据 [PG04-B1 独立验收与 R1 返修](tier2_p0b_pg04_b1_review_codex.md) 中的修订执行卡完成冷启动隔离返修。

### 5.1 独立方案审查结论与核心修改

- **调用链核实**：[src/support_agent/services/cache.py](../src/support_agent/services/cache.py) 顶部已启用 `from __future__ import annotations`，且 `DocumentChunk` 与 `SourceDocument` 仅用于 `load_hits_by_id` 的返回注解与回库查询；`get_store`、`close_store`、进程内存储与 Redis 熔断均不依赖 ORM 或业务数据库。
- **最小修复**：在 [src/support_agent/services/cache.py](../src/support_agent/services/cache.py) 中，将 `DocumentChunk` 与 `SourceDocument` 移至 `if TYPE_CHECKING:` 块保留静态类型检查，并在 `load_hits_by_id` 内 `if not entries: return []` 之后局部按需导入；未跳过缓存检查、未伪造缓存成功、未屏蔽任何异常，也未改动 Redis、权限过滤、缓存命中顺序或 `db.py` 全局会话逻辑。
- **新增测试**：在 [tests/test_cli.py](../tests/test_cli.py) 新增冷启动 CLI 异常配置矩阵（非数字端口、非法地址、缺失驱动、内存 SQLite 无表）、造数 SQLite 脱敏计数（`2 documents / 3 chunks`）、缓存探测不导入 `support_agent.db` 及替身缓存读取失败真实报 `FAIL` 并调用 `close_store()` 用例。

### 5.2 红绿 TDD、合并回归与清理证据

| 验证环节 | 命令 | 退出码 | 结果摘要 | 耗时 / 证据路径 |
| --- | --- | --- | --- | --- |
| R1 红灯复现 | `python -m pytest -q tests/test_cli.py -k "cold_subprocess or cache_probe_does_not_import_db or cache_read_failure"` | `1` | `4 failed, 3 passed, 18 deselected`（精确复现冷启动非数字端口 `ValueError`、非法地址 `ArgumentError`、缺失驱动 `NoSuchModuleError` 及缓存探测触发 `db.py` 导入） | `~6.17s` |
| 全仓 Ruff 检查 | `.\.testdeps\bin\ruff.exe check --no-cache .` | `0` | `All checks passed!` | — |
| 受影响模块合并回归 | `python -m pytest -q -W error::pytest.PytestUnhandledThreadExceptionWarning tests/test_cli.py tests/test_cache.py::test_get_store_reuses_one_instance tests/test_cache.py::test_cached_hits_are_filtered_by_current_metadata tests/test_enterprise_framework.py::test_disabled_document_is_removed_from_queries_and_cached_hits` | `0` | **`28 passed, 4 warnings`** | `20.54s`，日志存 `.pytest-runs/pg04_b1_r1_module.log`（写入于 `2026-12-17 09:19:39`，晚于 `cache.py` `09:18:41`、`test_cli.py` `09:18:08` 与 `cli.py` `08:58:51`） |
| 宿主机残留核验 | `docker ps -a --filter name=smartpv-pgtest-` / `--filter label=smartpv.test_run_id` | `0` | 均为空（零残留容器） | 标准输出 |

### 5.3 任务卡验收矩阵逐项自查

| 矩阵场景 | 普通 / 严格退出码 | 实测关键输出与核验点 |
| --- | --- | --- |
| 冷启动合成非数字端口 | `0` / `1` | 数据库行 `[WARN] ... backend=unknown \| ... DATABASE_URL_INVALID \| action=...`，`[OK  ] cache`、`[OK  ] rate limit`、`result:` 完整，无 `Traceback` 与合成标记 |
| 冷启动非法地址文本 | `0` / `1` | 数据库行 `[WARN] ... backend=unknown \| ... DATABASE_URL_INVALID \| action=...`，后续行与汇总完整，零泄露 |
| 冷启动缺失异步驱动 | `0` / `1` | 数据库行 `[WARN] ... backend=postgresql \| ... DATABASE_ENGINE_INIT_FAILED \| action=...`，后续行与汇总完整，零泄露 |
| 冷启动内存 SQLite 无表 | `0` / `1` | 数据库行 `[WARN] ... backend=sqlite \| ... DATABASE_QUERY_FAILED \| action=...`，后续行与汇总完整，零泄露 |
| 冷启动造数 SQLite（带文件名标记） | `0` / `1` | 数据库行 `[OK  ] ... backend=sqlite \| status=connected \| 2 documents / 3 chunks`，零泄露文件名标记与连接串 |
| 冷启动缓存独立性 | `0` | 注入合成非数字端口导入 `cache` 并探测后，`"support_agent.db" not in sys.modules` |
| 独立缓存读取故障 | `1`（普通） | 替身抛出异常后 `[FAIL] cache`、`result: 1 failure(s)`，且 `close_store()` 调用 1 次 |
| 数据库释放失败 / 双故障 / PG04-A 真实回读 | `0` / `1` | 全部保留在 `tests/test_cli.py` 并在本次 `28 passed` 中验证通过（PG 临时库 `1 documents / 2 chunks`、零泄露、宿主机零容器残留） |
| 缓存复用、元数据过滤与停用文档联动 | 通过 | `test_get_store_reuses_one_instance`、`test_cached_hits_are_filtered_by_current_metadata`、`test_disabled_document_is_removed_from_queries_and_cached_hits` 全部通过 |

- **R1 未验证项**：按修订卡约定未重复执行无关全量 Python 回归、Node 前端测试，未测试真实外部 Redis 实例与外部 ONNX 模型，未改默认后端或进入 `PG04-B2`。无已知阻断项。
