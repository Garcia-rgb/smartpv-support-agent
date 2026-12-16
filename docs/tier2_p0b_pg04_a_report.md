# B1-PG04-A 交付报告｜PostgreSQL 测试环境统一

- **任务编号**：`B1-PG04-A`（仅测试环境统一，未切换生产默认数据库、未开展 `PG04-B`）
- **基线版本**：`main` 分支 `4d5c0df`（`v1.20.0`）
- **任务规格**：[B1-PG04 任务卡](tier2_p0b_pg04.md) · [协作流程](agent_workflow.md)
- **完成日期**：2026-12-16

---

## 1. 交付摘要与改动文件清单

本轮在不修改任何生产业务逻辑、不修改历史迁移文件（`0001_initial_schema`）、不操作真实业务数据库且不修改版本号的前提下，完成了共享 PostgreSQL 测试基础设施统一：

1. **导入前配置隔离与延迟启动**：[tests/conftest.py](../tests/conftest.py) 在导入 `support_agent.db` / `main` 前即强制禁用 `.env`（`Settings.model_config["env_file"] = None`）、清理外部环境变量并清空 `get_settings` 缓存；收集阶段与纯单元测试不触发 Docker，数据库测试缺少 Docker 时明确失败而不静默跳过或回退 SQLite。
2. **隔离 PG16 + pgvector 集群与真实迁移模板库**：新增 [tests/pg_test_support.py](../tests/pg_test_support.py)（`PgTestCluster`），每个 `pytest` 进程按需启动唯一命名（`smartpv-pgtest-<hex>`）、唯一 `smartpv.test_run_id` 标签、回环随机端口、随机凭据的 `pgvector/pgvector:pg16` 容器；以 `template0` 创建模板库并通过真实 `upgrade_database(..., target="head")` + `inspect_schema(...)` 校验建表（不使用 `Base.metadata.create_all`），锁定 `is_template = true ALLOW_CONNECTIONS = false` 后为每条用例克隆独立库。
3. **HTTP 与独立会话回读、用例隔离及异常清理核验**：新增 [tests/test_pg_b1_pg04_a.py](../tests/test_pg_b1_pg04_a.py) 验证中文请求写入、配置/依赖/请求同库核验、全新独立引擎回读、单跑与换序隔离、异常退出 `app.dependency_overrides` 恢复及库/容器/匿名卷按挂载清单核验，并通过桩测试验证清理查询失败时报告 `unverified`、`ok=False` 且完整保留原始业务异常。
4. **业务测试路径梳理与文档/CI 更新**：清理 SQLite 占位配置，隔离历史 SQLite 兼容性用例为局部独立实例，修复 `tests/test_semantic.py` 在真实 `vector(384)` 列下的桩维度，并更新 CI 与部署/开发文档。

### 本轮改动文件清单

| 类型 | 文件路径 | 说明 |
| --- | --- | --- |
| 新增 | [tests/pg_test_support.py](../tests/pg_test_support.py) | 隔离 PG16 + pgvector 容器管理、真实迁移模板库、受管边界校验与按 ID/挂载卷清单可核验清理 |
| 新增 | [tests/test_pg_b1_pg04_a.py](../tests/test_pg_b1_pg04_a.py) | PG04-A 逐行为正反例测试套件（12 项用例） |
| 新增 | [docs/tier2_p0b_pg04_a_report.md](tier2_p0b_pg04_a_report.md) | 本交付报告 |
| 修改 | [tests/conftest.py](../tests/conftest.py) | 导入前配置隔离、`pg_test_cluster` / `pg_test_db_url` / PG `db_session` / `client` 及异常恢复 `overrides` |
| 修改 | [tests/test_cache.py](../tests/test_cache.py) | `limited_client` 改用 `pg_test_db_url` 并安全恢复 `app.dependency_overrides` |
| 修改 | [tests/test_agent_integration.py](../tests/test_agent_integration.py) | 移除不必要的 `sqlite+aiosqlite:///unused.db` 占位 |
| 修改 | [tests/test_agent_transaction.py](../tests/test_agent_transaction.py) | 传入实际 `db_session.bind.url` 替代 SQLite 占位 |
| 修改 | [tests/test_conversation_retention.py](../tests/test_conversation_retention.py) | `test_history_image_access_is_bound_to_account` 传入实际 `db_session.bind.url`（`hide_password=False`） |
| 修改 | [tests/test_enterprise_framework.py](../tests/test_enterprise_framework.py) | `login()` 改为 `render_as_string(hide_password=False)`；历史 SQLite ZIP 备份用例隔离为局部 SQLite 客户端 |
| 修改 | [tests/test_timestamps.py](../tests/test_timestamps.py) | 历史 SQLite 无时区读回用例隔离为局部 SQLite 客户端，并新增共享 PG 夹具下的 UTC 时间戳用例 |
| 修改 | [tests/test_semantic.py](../tests/test_semantic.py) | `test_ingested_vectors_come_from_the_backend` 桩维度由 `16` 修正为 `EMBEDDING_DIMENSIONS["hash"]`（384）并增强数值/签名断言 |
| 修改 | [.github/workflows/ci.yml](../.github/workflows/ci.yml) | 在 `test` 作业增加 `docker pull pgvector/pgvector:pg16` 并更新隔离说明注释 |
| 修改 | [README.md](../README.md) | 更新测试运行前置要求（Docker + `pgvector/pgvector:pg16`）与配置隔离说明 |
| 修改 | [docs/deployment.md](deployment.md) | 更新数据库测试复现说明，保持默认运行后端描述不变 |
| 修改 | [CHANGELOG.md](../CHANGELOG.md) | 于 `[Unreleased]` 记录 PG04-A 变更摘要（未改版本号） |

---

## 2. 逐行为 TDD 红绿证据

统一基础环境变量（Windows PowerShell 5.1）：
- `PYTHONUTF8=1`、`PYTHONIOENCODING=utf-8`、`DISABLE_SQLALCHEMY_CEXT=1`
- `PYTHONPATH=src;.localdeps;.localdeps\win32;.localdeps\win32\lib;.testdeps`

### 行为 1：测试收集及应用导入配置隔离 + 缺少 Docker 明确失败

- **红灯命令**：`python -m pytest -q tests/test_pg_b1_pg04_a.py`
  - **退出码**：`1`（`3 failed`）
  - **红灯事实**：
    - `test_pg04_a_behavior1_subprocess_isolation_collection_and_no_docker_pure_unit`：`pytest --collect-only` 退出码 `4`，在导入 `tests/conftest.py` 第 9 行 `from support_agent.db import Base, get_db` 处读取外部环境变量 `DATABASE_URL` 触发 `sqlalchemy.exc.NoSuchModuleError: Can't load plugin: sqlalchemy.dialects:invalid.scheme`；
    - `test_pg04_a_behavior1_subprocess_first_request_uses_isolated_pg`：子进程导入阶段退出码 `1`（同上 `NoSuchModuleError`）；
    - `test_pg04_a_behavior1_missing_docker_fails_explicitly_without_skip_or_sqlite`：无 `docker` 时因旧夹具回退 SQLite 导致返回码 `0`（静默通过）。
- **最小实现与绿灯过渡**：在 [tests/conftest.py](../tests/conftest.py) 顶部导入业务模块前屏蔽 `.env` 与外部环境变量并清理缓存，复跑 `python -m pytest -q tests/test_pg_b1_pg04_a.py` 后，行为 1A 两条隔离测试通过（`2 passed`），行为 1B 与行为 2 保持预期红灯（`3 failed`，见下）。

### 行为 2：临时 PG16 + pgvector 与真实 Alembic 迁移模板库

- **红灯证据**（同上轮，退出码 `1`，`3 failed, 2 passed in 18.06s`）：
  - `test_pg04_a_behavior2_session_uses_real_migrated_pg16_and_pgvector`：`assert 'sqlite' == 'postgresql'` 失败；
  - `test_pg04_a_behavior2_rejects_unmanaged_or_external_database_operations`：`ModuleNotFoundError: No module named 'tests.pg_test_support'`。
- **实现与绿灯命令**：新增 [tests/pg_test_support.py](../tests/pg_test_support.py) 并接入 [tests/conftest.py](../tests/conftest.py)，运行 `python -m pytest -q tests/test_pg_b1_pg04_a.py`：
  - **退出码**：`0`（`5 passed in 37.74s`），确认外部无效 `.env` / `DATABASE_URL` 不污染收集、纯单测、导入与首次请求（且输出零凭据泄露），无 Docker 时数据库测试明确失败不跳过/不回退 SQLite，PG16 + `vector(384)` + `0001_initial_schema` + `inspect_schema().ok` 校验全绿，外部/非受管库操作均抛出 `PgTestSafetyError`。

### 行为 3：HTTP 写入回读、用例隔离与异常资源清理

- **定向 TDD 运行与修补**：新增行为 3 测试后执行 `python -m pytest -q tests/test_pg_b1_pg04_a.py`（因测试子进程调用传参缺省及 `-p tests.conftest` 需 `PYTHONPATH` 含仓库根，修正测试子进程传参后复跑行为 3 剩余子进程用例）：
  - `python -m pytest -q tests/test_pg_b1_pg04_a.py -k "isolation_order_independent or fixture_exception_restores"`：**退出码 `0`**（`2 passed, 10 deselected in 40.98s`）；
  - 前置非子进程 10 项亦全部通过（`tests/test_pg_b1_pg04_a.py` 共 12 项全部在最终全量回归中完整复验）。

### 行为 4 与首次全量暴露的真实 pgvector 维度问题

- **首次全量回归暴露红灯**：`python -m pytest -q -W error::pytest.PytestUnhandledThreadExceptionWarning *> .pytest-runs/pg04_a_full.log`
  - **退出码**：`1`（`1 failed, 502 passed, 2 skipped, 42 warnings in 788.22s (0:13:08)`）
  - **真实失败原因**：`tests/test_semantic.py::test_ingested_vectors_come_from_the_backend` 使用 `_ConstantBackend(16)` 写入 `document_chunks.embedding`。在 SQLite 下该列退化为 `JSON` 故隐蔽通过；在真实 PostgreSQL + pgvector `vector(384)` 列下触发 `sqlalchemy.exc.DBAPIError: (sqlalchemy.dialects.postgresql.asyncpg.Error) expected 384 dimensions, not 16`。
- **最小修复**：将 `test_ingested_vectors_come_from_the_backend` 调整为 `dim = EMBEDDING_DIMENSIONS["hash"]`（384），并补充校验 `embedding_signature == "constant:384"` 及向量值（首维 `1.0`、其余 `0.0`），不改变生产代码或迁移定义。

---

## 3. 最终全量回归、静态检查与清理核验

所有代码与测试文件定稿后统一执行一次全量回归与全仓 Ruff（未再修改任何 Python 文件，`.pytest-runs/pg04_a_full.log` 写入时间晚于全部源码与测试更改）：

| 检查项 | 命令 | 退出码 | 结果摘要 | 耗时 | 证据路径 |
| --- | --- | --- | --- | --- | --- |
| 全量 Python 回归 | `python -m pytest -q -W error::pytest.PytestUnhandledThreadExceptionWarning` | `0` | `503 passed, 2 skipped, 42 warnings` | `746.56s (0:12:26)` | `.pytest-runs/pg04_a_full.log` |
| 全仓 Ruff 静态检查 | `.\.testdeps\bin\ruff.exe check --no-cache .` | `0` | `All checks passed!` | `~14s` | 标准输出 |
| 宿主机容器残留核验 | `docker ps -a --filter name=smartpv-pgtest-` / `--filter label=smartpv.test_run_id` | `0` | 均为空（零残留） | — | 标准输出 |

> 注：全量测试中 `2 skipped` 为既有环境条件跳过项（如 `test_semantic.py` 中需外部 `SEMANTIC_MODEL_PATH` 的真实 ONNX 模型测试等，非本轮新增跳过）。42 条警告均为 Alembic 读取 `alembic.ini` 时发出的既有 `DeprecationWarning: No path_separator found in configuration`，未产生 `PytestUnhandledThreadExceptionWarning`。

### 隔离与清理机制核验

1. **配置隔离**：[tests/test_pg_b1_pg04_a.py](../tests/test_pg_b1_pg04_a.py) 在子进程注入无效 `.env` 与无效进程 `DATABASE_URL` 及 `EMBEDDING_BACKEND=onnx`，验证 `--collect-only`（无 Docker PATH）、纯单元测试（无 Docker PATH）、应用模块导入及首次 `/sessions` HTTP 请求均不受外部配置干扰，且子进程标准输出/错误中零凭据与无效 URL 泄露。
2. **模板库与每例独立库**：`PgTestCluster` 仅在首次请求 `pg_test_cluster` 时启动 1 个 `pgvector/pgvector:pg16` 容器，以 `template0` 创建模板库后调用 `upgrade_database(target="head")` 与 `inspect_schema()` 校验 `0001_initial_schema` 及 `vector(384)`，再设为无连接模板；每条数据库用例克隆独立 `smartpv_case_*` 库并在结束后 `DROP DATABASE ... WITH (FORCE)`。
3. **异常清理与卷核验**：`test_pg04_a_behavior3_exception_cleanup_overrides_db_container_and_volumes` 与 `test_pg04_a_behavior3_fixture_exception_restores_overrides_and_drops_db` 实测异常中断后 `app.dependency_overrides` 恢复原状、受管测试库已在 `pg_database` 消失、容器与挂载清单匿名卷（`created_volume_names`）均真实移除且 `cleanup_report["ok"] is True`；桩测试 `test_pg04_a_behavior3_cleanup_query_failure_reports_unverified_and_preserves_original_error` 证实清理查询失败会返回 `unverified`、`ok=False` 并保留原始业务异常，且所有清理命令仅针对本轮容器 ID / 卷名，绝不按公共前缀批量清理。

---

## 4. 现有 SQLite 测试路径梳理

### 已迁入共享 PostgreSQL 16 + pgvector 夹具的路径

1. 所有直接依赖共享 `db_session` 或 `client` 夹具的业务测试文件均已随 [tests/conftest.py](../tests/conftest.py) 运行在每用例独立的 PG16 + pgvector 数据库上（包括 `test_api.py`、`test_auth.py`、`test_business_skills.py`、`test_chat_followups.py`、`test_data_check.py`、`test_document_access.py`、`test_evaluation.py`、`test_evidence_outcomes.py`、`test_general_questions.py`、`test_knowledge_base.py`、`test_llm_retry.py`、`test_mcp.py`、`test_model_guardrails.py`、`test_oam_pack.py`、`test_optimization_*`、`test_platform_checks.py`、`test_pointtable*.py`、`test_privacy_routing.py`、`test_rag.py`、`test_retrieval_quality.py`、`test_service_workflows.py`、`test_sessions_api.py`、`test_streaming.py`、`test_task_evaluation.py`、`test_tier1_retrieval.py`、`test_tuning.py`、`test_unified_input.py` 及 `test_reliability_and_recovery.py` 中的 `db_session` 用例）。
2. [tests/test_cache.py](../tests/test_cache.py)（`limited_client`）、[tests/test_agent_integration.py](../tests/test_agent_integration.py)、[tests/test_agent_transaction.py](../tests/test_agent_transaction.py)、[tests/test_conversation_retention.py](../tests/test_conversation_retention.py) 已移除 SQLite 占位地址或改用实际 PG 连接串。
3. [tests/test_enterprise_framework.py](../tests/test_enterprise_framework.py) 中 `test_disabled_document_is_removed_from_queries_and_cached_hits` 与 `test_user_cannot_access_operations_even_with_direct_requests` 运行在 PG 夹具上，修正 `login()` 以保留密码连接串。
4. [tests/test_timestamps.py](../tests/test_timestamps.py) 新增 `test_pg_sessions_and_messages_return_utc` 验证 PG 带时区时间戳写入与 UTC 接口输出。
5. [tests/test_semantic.py](../tests/test_semantic.py) 全部向量检索与入库用例运行在真实 `pgvector` 上。

### 显式保留的 SQLite / 独立隔离测试路径及理由

| 测试文件 / 用例 | 保留方式 | 保留理由 |
| --- | --- | --- |
| [tests/test_migrations.py](../tests/test_migrations.py) | 保留临时 SQLite 引擎及离线 SQL 校验 | 显式验证历史 SQLite 库升级/降级、失败自动还原 SQLite 备份及 SQLite/PG 双离线 SQL 生成 |
| [tests/test_desktop_runtime.py](../tests/test_desktop_runtime.py) | 保留内存 SQLite 事务回退校验 | 显式验证桌面端离线单机 SQLite 回退路径与事务提交行为 |
| [tests/test_enterprise_framework.py](../tests/test_enterprise_framework.py)（`test_backup_api_and_restore_preserve_data_and_revoke_old_logins`、`test_corrupt_backup_is_rejected_before_destination_is_created`） | 改为用例局部临时 SQLite 客户端/ZIP 检查 | `/admin/backups` 与 `restore_backup` 当前面向历史 SQLite ZIP 归档快照（PG04-B 尚未切换，详见 `backups.py`） |
| [tests/test_reliability_and_recovery.py](../tests/test_reliability_and_recovery.py)（`backup_settings` 相关用例） | 保留局部临时 SQLite 备份与恢复演练 | 显式验证历史 SQLite 自动备份留存、还原演练与损坏 ZIP 拒绝 |
| [tests/test_timestamps.py](../tests/test_timestamps.py)（`test_legacy_sqlite_sessions_and_messages_return_utc`） | 改为用例局部临时 SQLite 客户端 | 显式验证 SQLite 读取无时区（naive）`datetime` 时的 UTC 序列化兼容行为 |
| [tests/test_cli.py](../tests/test_cli.py)（`test_doctor_returns_zero_on_a_fresh_checkout`） | 保留临时 `DATABASE_URL`（SQLite） | 在 `PG04-B` 切换默认入口前，验证新克隆仓库与默认配置下 `doctor` 行为 |
| [tests/test_pg_b1_pg01.py](../tests/test_pg_b1_pg01.py)、[tests/test_pg_b1_pg02.py](../tests/test_pg_b1_pg02.py)、[tests/test_pg_b1_pg03.py](../tests/test_pg_b1_pg03.py) | 保留各自独立一次性 PG 容器环境 | PG01–03 专项演练验证冷启动、最小权限、漂移阻断与 `pg_dump`/`pg_restore` 隔离边界，不与共享测试夹具混用 |

---

## 5. 未验证项与回退方法

- **未验证项**：
  1. 未在 GitHub Actions Linux runner 上实跑更新后的 `.github/workflows/ci.yml`（需提交触发后观察）。
  2. 按规格前端未变更，未执行 Node / JS 测试；`PG04-B`（开发与部署默认入口切换）尚未启动。
  3. 需要外部真实 ONNX 模型目录（`SEMANTIC_MODEL_PATH`）的用例在当前环境按原规则跳过。
- **回退方法** 先核对本卡提交与后续差异，在干净工作区单独反向提交本卡。存在其他未提交工作时先隔离，遇到重叠改动逐块核对，避免覆盖同文件内的其他工作。

---

## 6. PG04-A-R1 集中返修记录（2026-12-16）

依据 [PG04-A 独立验收与 R1 返修](tier2_p0b_pg04_a_review_codex.md) 中的 R1 执行卡，保留既有 PG16 测试隔离架构，集中修复三项审查缺陷（仅改 `tests/` 与交付文档/日志，未改生产代码、历史迁移、默认后端或版本号）：

### 6.1 三项 R1 修复内容

1. **R1-1｜失败报告连接串及口令脱敏**：
   - 在 [tests/pg_test_support.py](../tests/pg_test_support.py) 中将 `PgTestCluster.password` 设为 `field(init=False, repr=False)`，并新增 `PgTestDatabase` 脱敏句柄（`__repr__` 仅输出 `PgTestDatabase(db=..., host='127.0.0.1', port=...)`，`__str__` 与 `redacted_url` 为脱敏占位，`render_url()` 仅在真实建连/迁移校验点调用，提供基于 `hmac.compare_digest` 的 `matches_url` / `matches_settings` / `matches_session` 安全布尔断言）。
   - 更新 [tests/conftest.py](../tests/conftest.py)（`pg_test_db_url` 返回 `PgTestDatabase`）、[tests/test_cache.py](../tests/test_cache.py) 与 [tests/test_pg_b1_pg04_a.py](../tests/test_pg_b1_pg04_a.py)，消除失败回溯及局部变量中出现明文驱动连接串或合成口令。
2. **R1-2｜容器启动失败时不掩盖清理核验异常**：
   - 为 `PgCleanupVerificationError` 增加 `cleanup_error` 属性保存清理过程中的异常；在 `PgTestCluster.start()` 的 `except Exception as start_exc:` 中检验 `cleanup()` 返回值及异常：
     - 若 `cleanup()` 自身抛异常或 `report["ok"]` 为 `False`，抛出 `PgCleanupVerificationError`（消息同时呈现 `CLEANUP_UNVERIFIED` 与脱敏原始启动错误分类，完整保留 `original_error`、`cleanup_error`、`report` 与 `__cause__` 异常链）；
     - 若清理核验通过（`report["ok"] is True`），仅向上传播原始启动错误；
     - 幂等 `cleanup()` 缓存确保重复调用不重复执行 `docker rm`。
3. **R1-3｜完整隔离应用导入及收集阶段的 Settings 配置源**：
   - 在 [tests/conftest.py](../tests/conftest.py) 新增 `_collect_settings_env_names()`，从 `Settings.model_fields`（覆盖 `Settings` 与 `TuningParameters` 全部字段及 `alias`）与 `SMARTPV_SECRETS_DIR` / `SMARTPV_CREDENTIAL_PROFILE` 动态推导隔离清单，在导入 `support_agent.db` / `main` 前及 `hermetic_settings` 中按大小写无关清除外部环境变量，同时保留 `DOCKER_*`、系统变量、`SEMANTIC_MODEL_PATH` 等非 Settings 变量及用例内 `monkeypatch` 显式覆盖。

### 6.2 R1 逐行为 TDD 红绿证据、全量回归与清理核验

| 验证环节 | 命令 | 退出码 | 结果摘要 | 耗时 / 时间戳 |
| --- | --- | --- | --- | --- |
| R1 三项局部红灯 | `python -m pytest -q tests/test_pg_b1_pg04_a.py -k "r1_1 or r1_2 or r1_3_collection"` | `1` | `5 failed, 2 passed, 13 deselected`（复现 `assert False`/配置不匹配泄露 `R1_SYNTHETIC_SECRET_PW_987654` 与 `postgresql+asyncpg://`、启动失败吞掉 `VOLUME_INVENTORY_UNVERIFIED` 与清理异常、外部 `RATE_LIMIT_REQUESTS=codex-invalid` 与 `AUTH_ENABLED=codex-not-bool` 致 `collect-only` 退出码 `4`） | `32.51s` |
| R1 无 Docker 局部绿灯 | `python -m pytest -q tests/test_pg_b1_pg04_a.py -k "r1_1 or r1_2 or r1_3_collection"` | `0` | `7 passed, 13 deselected`（涵盖 R1-1 两次子进程泄露校验、R1-2 四组启动失败/清理异常/幂等对照、R1-3 全字段收集与显式覆盖用例） | `34.36s` |
| 全仓 Ruff 检查 | `.\.testdeps\bin\ruff.exe check --no-cache .` | `0` | `All checks passed!` | — |
| R1 最终全量回归 | `python -m pytest -q -W error::pytest.PytestUnhandledThreadExceptionWarning` | `0` | **`511 passed, 2 skipped, 42 warnings`**（含 20 项 `test_pg_b1_pg04_a.py` 与真实污染 env 下首次 DB 请求验证；日志存 `.pytest-runs/pg04_a_r1_full.log`，写入于 `2026-12-16 17:03:54`，晚于最后修改 Python 文件 `16:51:00`） | `735.89s (0:12:15)` |
| 宿主机残留核验 | `docker ps -a --filter name=smartpv-pgtest-` / `--filter label=smartpv.test_run_id` | `0` | 均为空（零残留容器） | — |

- **R1 未验证项**：仍未触发 GitHub Actions Linux runner、未跑前端 Node 测试、未测外部真实 ONNX 模型（既有 2 项 skip）、未切换默认后端或启动 `PG04-B`。
