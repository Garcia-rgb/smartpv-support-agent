# B1-PG03 交付报告｜PostgreSQL 备份与隔离恢复演练

日期：2026-12-16
任务卡：[docs/tier2_p0b_pg03.md](tier2_p0b_pg03.md) · 前置验收：[docs/tier2_p0b_pg02_final_review_codex.md](tier2_p0b_pg02_final_review_codex.md)
基线：`b257c3b`（`v1.19.1`，开发分支 `snapshot/gemini-2026-12-11`）
状态为 [R2 独立验收通过](tier2_p0b_pg03_review_codex.md)。下方保留各轮交付时的记录。卷标签过滤只作辅助观察，匿名卷以挂载清单和逐名核实为准。

---

## 1. 实现方案和关键技术取舍

1. **完全隔离的一次性容器与纯管道归档流**：
   - 演练引擎（[pg_restore_drill.py](../src/support_agent/pg_restore_drill.py)）每次创建带 `smartpv-b1pg03-` 前缀的一次性容器，随机生成高熵用户名/口令与 `source_db` / `restore_db` / `fault_db`（独立 `template0` 空库），仅绑定 `127.0.0.1:0:5432` 回环临时端口，不挂载数据卷、不读取 `.env`、不继承 `DATABASE_URL` / `TEST_POSTGRES_URL`。
   - 原生 `pg_dump -Fc` 与 `pg_restore` 均通过二进制 `stdout`/`stdin` 管道在隔离容器内执行，口令通过 `docker exec -e PGPASSWORD` 进程环境传递而非命令行参数。
   - **取舍**：`pg_restore` 使用 `--single-transaction --exit-on-error --no-owner --no-privileges`，明确放弃原库角色所有权与 `GRANT`/`REVOKE` 权限还原，换取在不同随机运维账号下的可移植性与单事务原子回滚保障。
2. **恢复前安全护栏与写入中途真实回滚区分**：
   - `validate_restore_target` 在调用 `pg_restore` 前依次阻断外部 URL/非受管库名（`RESTORE_TARGET_UNMANAGED`）、源库重合（`RESTORE_TARGET_IS_SOURCE`）与非空目标库（`RESTORE_TARGET_NOT_EMPTY`）；`verify_sha256` 在调用 `pg_restore` 前校验归档摘要（`ARCHIVE_SHA256_MISMATCH`）。
   - 为区分“归档截断写入前/头部失败”与“写入中途单事务回滚”，演练在独立空库的私有 `_drill_fault` Schema 安装 `CREATE TABLE` 计数事件触发器（`public` Schema 仍保持 `0` 对象以通过 `validate_restore_target`），使用**完整合法归档**在建至第 5 张表时触发 `INJECTED_MID_RESTORE_FAILURE`，实测 `--single-transaction` 将 `extension` 与已建表整体回滚归零，再用 `DROP DATABASE ... WITH (FORCE)` 丢弃失败库。
3. **无 `PYTHONPATH` 依赖的单命令入口与脱敏输出**：
   - [scripts/pg_restore_drill.py](../scripts/pg_restore_drill.py) 显式将 `src/` 置于 `.localdeps/` 之前（规避 `.localdeps/` 中历史 `1.5.0` 包目录覆盖 `src/support_agent/`），使维护人员在默认 Python 环境下可一条命令直接运行，输出结构化、脱敏后的 JSON/文本报告（隐藏口令、连接串与业务正文）。

---

## 2. 修改文件清单

- [src/support_agent/pg_restore_drill.py](../src/support_agent/pg_restore_drill.py)（新增）：隔离容器会话、安全护栏、合成造数、原生 `pg_dump`/`pg_restore`、8 项完整性与 ORM 回读校验、故障注入及全流程编排。
- [scripts/pg_restore_drill.py](../scripts/pg_restore_drill.py)（新增）：单命令维护演练 CLI（支持 `--json`、`--normal-only`、`--output`）。
- [tests/test_pg_b1_pg03.py](../tests/test_pg_b1_pg03.py)（新增）：子任务 A、B/C、D 及单命令 CLI 脱敏自动化测试（含单字节/归属篡改与写入中途回滚）。
- [docs/deployment.md](deployment.md)：在数据库章节补充 PG 隔离备份恢复演练命令、边界与 `--no-owner`/`--no-privileges` 限制。
- [docs/tier2_p0b_pg03_report.md](tier2_p0b_pg03_report.md)（本报告）与 [CHANGELOG.md](../CHANGELOG.md)（仅 `[Unreleased]`）。

> 未修改 `0001_initial_schema.py`、`services/backups.py`、PG01/PG02 共享夹具或源码、版本号，未连接真实业务库。

---

## 3. 一条可重复执行的演练命令

在仓库根目录直接执行（无需手动设置 `PYTHONPATH` 或加载 `.env`）：

```powershell
python scripts/pg_restore_drill.py --json
```

---

## 4. 正常备份恢复验证结果（实测快照）

来自定稿后无手动 `PYTHONPATH` 端到端演练（退出码 `0`，总耗时 `31280 ms`，完整脱敏 JSON 存本地 `.pytest-runs/pg03_cli_drill.json`）：

- **镜像与工具版本**：`pgvector/pgvector:pg16`（`sha256:ccc6e83d6e35e931dc7c5def2022729d5a6c370318d099181995567ff1fb4d6b`），PostgreSQL `16.15 (Debian 16.15-1.pgdg12+2)`，`pg_dump`/`pg_restore` `16.15`，`vector` 扩展 `0.8.6`。
- **归档文件**：自定义格式 `-Fc`，大小 `36638` 字节，完整 SHA-256 `cc905f748e8bcd56375d2f0dd465bea3372c43c01517b3193d52e1da464b2c5b`。
- **各阶段耗时**：`init_source` `6406 ms`、`seed_synthetic` `358 ms`、`dump` `907 ms`、`restore` `1342 ms`、`verify` `3313 ms`、`fault_drills` `11436 ms`。
- **明确限制**：使用 `--no-owner --no-privileges` 仅恢复架构、扩展与表数据，不恢复原库所有者与 `GRANT`/`REVOKE` ACL。

---

## 5. 故障注入结果对照表

| 场景 / 故障类型 | 注入阶段与做法 | 实测错误分类 | 目标库与源库核查 | 结果 |
|---|---|---|---|---|
| 目标与源库重合 | 将 `source_db` 作为恢复目标 | `RESTORE_TARGET_IS_SOURCE` | 写入前拒绝，源库未改 | 通过 |
| 非本轮受管目标 | 传入外部库名或 URL | `RESTORE_TARGET_UNMANAGED` | 写入前拒绝 | 通过 |
| 非空目标库 | 在 `fault_db` 预建探针表后恢复 | `RESTORE_TARGET_NOT_EMPTY` | 写入前拒绝，探针表保留（单测验证值 `42` 不变） | 通过 |
| SHA-256 不匹配 | 归档副本首字节取反 + 原摘要校验 | `ARCHIVE_SHA256_MISMATCH` | 写入前拒绝，`target_public_objects=0`，源库不变 | 通过 |
| 归档被截断 | 截取前 512 字节跳过预检交 `pg_restore` | `ARCHIVE_CORRUPT_OR_TRUNCATED` | `pg_restore` 非零退出，`public=0`，`check_schema` `ok=false`，源库不变 | 通过 |
| **恢复写入中途失败** | 私有 `_drill_fault` 事件触发器在建至第 5 表抛出异常（使用完整合法归档） | `RESTORE_TRANSACTION_ROLLED_BACK` | `--single-transaction` 整体回滚使 `public_tables_after_rollback=0`、`check_schema_ok_after_rollback=false`，随后 `DROP DATABASE` 丢弃目标库（`failed_db_discarded=true`），源库不变 | 通过 |
| 单字节篡改（同单测行数） | 恢复后翻转 `message_images.data` 1 字节 | `ATTACHMENT_HASH_MISMATCH` | `verify_restored_database` 返回 `ok=false` | 通过 |
| 归属篡改（同单测行数） | 恢复后篡改 `conversations.user_id` | `OWNERSHIP_MISMATCH` | `verify_restored_database` 返回 `ok=false` | 通过 |

---

## 6. 数据完整性验证结果

在独立 `template0` 空库不经 ORM `create_all` 或二次迁移直接恢复后，`verify_restored_database` 8 项实测全部通过：

1. **Alembic 与结构检查**：`scripts/check_schema.py --json` 返回 `ok=true`、`revision="0001_initial_schema"`、`table_count=18`。
2. **扩展与向量列**：`vector` 扩展 `0.8.6` 就绪，`document_chunks.embedding` 列类型为 `vector(384)`。
3. **逐表行数一致性**：18 张业务表（`user_accounts=2`、`login_sessions=1`、`conversations=2`、`messages=2`、`message_images=1`、`oam_package_artifacts=1`、`oam_session_contexts=1`、`source_documents=2`、`document_chunks=2`、`document_access_grants=2`，其余 8 张表 `0`）与 `alembic_version=1` 与源库完全一致。
4. **关系与用户归属**：Alice/Bob 双用户、`LoginSession`、各自独立会话/消息、OAM 工件与 `DocumentAccessGrant` 授权归属一致。
5. **UTC 时区与微秒精度**：`utc_microseconds_verified=true`（精确匹配 `123456`/`789123`/`654321` 微秒）。
6. **附件长度与 SHA-256**：`attachment_sha256_verified=true`（`MessageImage`、`OamPackageArtifact`、`OamSessionContext` 二进制字节长与完整 64 位 SHA-256 相等）。
7. **向量维度与内容**：384 维浮点元素与源库逐维一致（容差 `<= 1e-6`）。
8. **应用数据访问层回读**：通过独立 `async_sessionmaker` ORM 会话读取 `UserAccount`、`Conversation`、`Message`（含 UTC 时区）、`MessageImage`、`OamPackageArtifact`、`DocumentAccessGrant`、`SourceDocument` 与 `DocumentChunk`（384 维），`app_layer_readback_ok=true`。

---

## 7. TDD 红绿记录、测试命令与复用说明

- **红灯与绿灯过程**：
  - 子任务 A 红灯：`pytest -q ... -k test_b1_pg03_a_` → 退出 `1`（`1 failed in 2.02s`，`ModuleNotFoundError`）→ 绿灯 `1 passed in 4.40s`。
  - 子任务 B/C 红灯：`pytest -q ... -k test_b1_pg03_bc_` → 退出 `1`（`1 failed in 0.59s`，`ImportError`）→ 绿灯 `1 passed, 1 deselected in 15.96s`。
  - 子任务 D 与 CLI 红灯：`pytest -q ... -k "test_b1_pg03_d_ or test_b1_pg03_cli_"` → 退出 `1`（`2 failed in 1.68s`）→ 绿灯 `2 passed, 2 deselected in 35.45s`。
- **定稿后最终回归与复跑**：

| 检查项 | 实际命令 | 退出码 | 结果与本地日志 |
|---|---|---|---|
| 全仓 Ruff 静态检查 | `.testdeps\bin\ruff.exe check --no-cache d:\agent1\projects\smartpv-support-agent` | `0` | `All checks passed!`（此前初次运行发现 9 处风格/B905，修复后全通过） |
| PG03 模块全套回归 | `python -m pytest -v -rs -W error::pytest.PytestUnhandledThreadExceptionWarning tests/test_pg_b1_pg03.py` | `0` | `4 passed in 79.17s (0:01:19)`，完整日志存 `.pytest-runs/pg03_module.log` |
| 单命令演练（无手动 PYTHONPATH） | `python scripts/pg_restore_drill.py --json --output .pytest-runs/pg03_cli_drill.json` | `0` | `ok=true`，`total_elapsed_ms=31280`，脱敏 JSON 存 `.pytest-runs/pg03_cli_drill.json` |
| PG01 / PG02（有效复用） | 沿用 `b257c3b` 通过基线 | `0` | 未修改 PG01/PG02 实现及共享夹具，本轮不重复执行全量 `pytest` 或无关 Node 前端测试 |

---

## 8. 未验项、风险与回退方式

- **未验项**：未测试跨主机物理传输、真实大体积生产语料/附件备份耗时、受限运行账号与独立所有者/ACL 重建、在线并发写入期间的 `pg_dump` 一致性（本轮采用静止源库）及未重复运行全量 `pytest` / Node 前端测试。
- **风险说明**：若后续启用需要保留角色所有权或自定义 `GRANT` 的迁移脚本，需在还原流程中显式补充角色初始化脚本并去掉 `--no-owner`/`--no-privileges`。
- **回退方式**：直接删除 `src/support_agent/pg_restore_drill.py`、`scripts/pg_restore_drill.py`、`tests/test_pg_b1_pg03.py` 与本报告，并撤回 `docs/deployment.md` 和 `CHANGELOG.md` 对应段落即可，不影响现有应用与 `0001` 迁移基线。

---

## 9. 临时资源清理证据

- CLI 演练 JSON 输出：`cleanup.container_removed = true`、`cleanup.temp_dir_removed = true`、`cleanup.remaining_session_containers = []`。
- 测试与单命令演练结束后在宿主核查 Docker 容器：`docker ps -a --filter name=smartpv-b1pg03-` 与 `smartpv-b1pg01-` / `smartpv-b1pg02-` 输出均为空（`PG03_LEFT=`、`PG01_02_LEFT=`），无卷挂载与临时归档残留。

---

## 10. PG03-R1 合并返修记录（2026-12-16）

针对 [Codex 独立验收报告](tier2_p0b_pg03_review_codex.md) 指出的四组问题，在保留 `fb0cf4a` 基线和既已通过的 PG03 核心功能前提下完成逐行为 TDD 返修、全仓 Ruff 检查与一次性模块回归。

### 10.1 四项问题根因与修复对照

| 子任务 | 原先缺陷与根因 | 返修方案与实现 | 红灯复现（修复前） | 绿灯验证（修复后） |
|---|---|---|---|---|
| **A. 非空目标库保护** | `count_public_objects` 仅统计 `public` schema 下对象，忽略非 `public` schema 的表与函数，也未按数据库区分 `_drill_fault`。 | 新增 `inspect_database_user_objects`（覆盖非系统 schema、非扩展表/视图/物化视图/序列、非扩展函数、非 `plpgsql` 扩展及常规库中的事件触发器），仅对 `register_mid_fault_database` 显式登记的演练库按严格名称放行 `_drill_fault`。 | `test_b1_pg03_r1_a_rejects_non_public_schema_table_and_function` 在 `other.probe` 上触发 `DID NOT RAISE RestoreSafetyError`（`1 failed, 4 deselected in 14.49s`，退出码 `1`）。 | `1 passed, 4 deselected in 10.26s`（退出码 `0`）；覆盖 `other.probe` 建表写入、`fn_only.ping()` 纯函数及 `restore_db` 手动建 `_drill_fault` 写前拒绝，同时保留 `_drill_fault` 真实中途事务回滚演练。 |
| **B. 资源归属与清理可靠性** | `cleanup()` 未追踪真实创建出的容器 ID 与匿名卷，失败后盲按名称 `docker rm -f`；缺少三态分类与无 Docker 的结构化兜底；清理失败未阻断最终 `ok`。 | 在 `PgDrillSession` 引入 `run_id`、`--label smartpv.drill_run_id=...`、`container_id`/`container_owned`、`docker inspect` 匿名卷记录、`docker rm -f -v`、清理状态（`cleaned`/`residual`/`unverified`/`not_created`）、幂等集中式 `cleanup()` 与 `_run_subprocess_safe`（捕获 `FileNotFoundError`），并在 `run_full_drill` 中将清理结果纳入 `ok`/退出码且不覆盖既有业务 `error_category`（注：标签读回核验与卷清单查询失败状态区分见第 11 节补修）。 | 纯 mock 测试 `test_b1_pg03_r1_b_resource_ownership_and_cleanup_reliability` 复现 `docker run` 失败后仍调用两次 `docker rm -f`（`1 failed, 5 deselected in 0.60s`，退出码 `1`）。 | `1 passed, 5 deselected in 0.11s`（退出码 `0`）；覆盖容器未创建、未知容器拒删、非零查询误报、`docker` 缺失 `FileNotFoundError`、重复调用幂等及“先业务失败再清理失败”保留原业务分类。 |
| **C. 业务数据完整性与 ORM 回读统计** | `snapshot_dataset` 已采集 `documents` 但 `verify_restored_database` 漏检；`_verify_app_layer_readback` 仅统计 `len(alice_msgs) + len(bob_convs)` 误把会话数当消息数。 | 在 `verify_restored_database` 增加 `documents` 逐项比对（ID、`filename` → `DOCUMENT_FILENAME_MISMATCH`、`checksum` → `DOCUMENT_CHECKSUM_MISMATCH`、`created_at` → `TIMESTAMP_MISMATCH`）并复核其他实体的 UTC 微秒时间戳；在 `seed_synthetic_dataset` 为同会话增加第 2 条中文消息（共 3 条），`_verify_app_layer_readback` 分别查询 `alice_msgs` 与 `bob_msgs` 并暴露 `orm_conversations`/`orm_messages`。 | `test_b1_pg03_r1_c_document_tamper_and_orm_multi_message_count` 红灯失败（`assert 2 == 3`，`1 failed, 6 deselected in 8.32s`，退出码 `1`）。 | `1 passed, 6 deselected in 23.44s`（退出码 `0`）；验证单独篡改文档名、单独篡改 `checksum`、同时篡改文档与图片时多错误分类并存、篡改文档时间及 `orm_conversations=2`/`orm_messages=3`。 |
| **D. 演练入口环境隔离** | `scripts/pg_restore_drill.py` 顶层导入 `pg_restore_drill`，而 `src/support_agent/pg_restore_drill.py` 顶层 `from .db import Base` 提前触发 `get_settings()` 与 `create_async_engine`。 | `scripts/pg_restore_drill.py` 改为 `argparse` 参数解析后再加载运行时与演练模块；`src/support_agent/pg_restore_drill.py` 移除顶层 `from .db import Base`，新增 `_ensure_orm_models_loaded()`（切换至独立空临时目录并使用占位环境变量导入 `.db`/`.models`，`finally` 先切回原 `cwd` 再删目录并恢复环境变量与 `get_settings` 缓存）。 | `test_b1_pg03_r1_d_cli_isolated_from_invalid_dotenv_and_env` 在无效 `.env` 下执行 `--help` 即崩溃（`sqlalchemy.exc.ArgumentError`，`1 failed, 7 deselected in 3.12s`，退出码 `1`）。 | `1 passed, 7 deselected in 16.05s`（退出码 `0`）；验证干净目录/无效 `.env`/无效 `DATABASE_URL` 下的 `--help`，及双重污染下 `--normal-only --json` 完整通过且 `.env` 原文不变。 |

### 10.2 返修后统一验证与清理证据

| 检查项 | 实际命令与覆盖范围 | 退出码 | 结果与本地日志 |
|---|---|---|---|
| 全仓 Ruff 静态检查 | `.testdeps\bin\ruff.exe check --no-cache d:\agent1\projects\smartpv-support-agent` | `0` | `All checks passed!` |
| PG03 全模块统一回归（含单命令 CLI 演练） | `python -m pytest -v -W error::pytest.PytestUnhandledThreadExceptionWarning d:\agent1\projects\smartpv-support-agent\tests\test_pg_b1_pg03.py`（共 8 项，含 CLI `--json` 与 CLI `--normal-only --json` 子进程实测） | `0` | `8 passed in 108.77s (0:01:48)`，日志存 `.pytest-runs/pg03_r1_module.log` |
| 宿主机残留检查 | `docker ps -a --filter "name=smartpv-b1pg03-" --format "{{.Names}}"` 与 `docker volume ls --filter "label=smartpv.drill_run_id" -q` | `0` | `LEFTOVER_CONTAINERS:` 与 `LEFTOVER_DRILL_VOLUMES:` 均为空 |
| 复用与未执行范围 | 未修改 `db.py`、`config.py`、0001 历史迁移、PG01/PG02 或无关代码 | - | 复用已有 PG01/PG02 基线，本轮按策略不重复运行 PG01、PG02、全量 `pytest` 与 Node 测试 |

### 10.3 本轮修改文件清单与未验项

- **本轮实际修改**：
  - [src/support_agent/pg_restore_drill.py](../src/support_agent/pg_restore_drill.py)
  - [scripts/pg_restore_drill.py](../scripts/pg_restore_drill.py)
  - [tests/test_pg_b1_pg03.py](../tests/test_pg_b1_pg03.py)
  - [docs/tier2_p0b_pg03_report.md](tier2_p0b_pg03_report.md)
  - [CHANGELOG.md](../CHANGELOG.md)
- **未验项**：`test_b1_pg03_r1_b_resource_ownership_and_cleanup_reliability` 中针对 Docker 引擎断开、`FileNotFoundError` 及删除失败的路径采用无副作用 Mock 验证；跨主机/生产规模大库及已有业务容器环境未直接触碰；未运行 PG01、PG02、全量 `pytest` 与 Node 前端测试。

---

## 11. PG03 最终局部补修记录（2026-12-16）

针对 [Codex R1 复验报告](tier2_p0b_pg03_review_codex.md#r1-复验与剩余补修) 指出的两项剩余边界问题（自定义数据库类型漏检、Docker 卷清单查询失败误报与 `run_id` 标签读回核验），在保留既已验收功能与原有测试基础上完成局部 TDD 补修并重跑模块回归。

### 11.1 问题根因、方案与红绿结果对照

| 问题项 | 根本原因 | 技术方案与选择理由 | 红灯复现（修复前） | 绿灯验证（修复后） |
|---|---|---|---|---|
| **A. 目标库自定义类型漏检** | 原 `inspect_database_user_objects` 仅枚举非系统 schema、表/视图/序列、函数、非 `plpgsql` 扩展与事件触发器，未查询 `pg_type` 及其他用户级数据库对象，也未与刚创建的 `template0` 空库做基线对照。 | 在 `PgDrillSession` 新增 `_collect_database_user_objects`（覆盖 `pg_type` 且通过 `pg_depend.deptype IN ('i', 'a', 'e')` 排除行类型/自动数组类型/扩展类型，并经 `UNION ALL` 覆盖自定义操作符、排序规则、转换、全文检索配置/词典/解析器/模板及发布）；在 `_start_container()` 建库后采 `restore_db` 作为 `_template0_baseline` 做差集对照；仅对 `register_mid_fault_database` 登记的故障库严格放行四项 `_drill_fault` 对象。避免引入完整 DDL 语义推理或过度工程化。 | 在真实隔离 PG 容器运行 `test_b1_pg03_r2_a_rejects_custom_enum_and_domain_types`：在 `fault_db` 仅建 `CREATE TYPE public.drill_state AS ENUM ('new', 'done');` 时未抛出 `RestoreSafetyError`（`1 failed, 8 deselected in 9.59s`，退出码 `1`）。 | `pytest -k r2_a_rejects_custom` 通过（`1 passed, 8 deselected in 20.12s`，退出码 `0`）：`public.drill_state` ENUM 与 `public.drill_port` DOMAIN 均在 `pg_restore` 调用前被拒绝（`RESTORE_TARGET_NOT_EMPTY`、`pg_restore_calls == 0`），原类型保留且无业务表写入；全新 `template0` 空库 `total == 0` 正常恢复并验证通过；`_drill_fault` 真实中途事务回滚仍正常通过。 |
| **B. 卷清单查询失败误报与 `run_id` 标签读回核验** | 原实现在 `docker inspect` 挂载卷查询失败时保持 `created_volume_names = []`，进而与“无挂载卷”混为一谈返回 `volume_status = "not_created"` 与 `cleanup.ok = true`；同时虽然在 `docker run` 传了 `--label smartpv.drill_run_id`，但未读回核验。 | 新增 `volume_inventory_state`（`not_applicable` / `verified_empty` / `verified_list` / `query_failed`）及 `_inspect_container_volumes()`、`container_label_verified` 及 `_verify_container_label()`（读回 `.Config.Labels["smartpv.drill_run_id"]`）；`cleanup()` 在 `docker rm -f -v` 前对未取到有效清单的容器做一次重查，标签读回非空不匹配时拒绝删除并将状态置为 `unverified`，同时保证重复 `cleanup()` 幂等不二次调用 `docker rm`；无法确认卷清单或标签不匹配时返回 `volume_status = "unverified"`、`cleanup.ok = false` 与 `CLEANUP_UNVERIFIED`（并保留先发生业务失败时的原始 `error_category`）。 | Mock 测试 `test_b1_pg03_r2_b_volume_inspect_failure_and_label_verification` 复现 `.Mounts` inspect 失败被当成无卷并缺失 `volume_inventory_state`（`1 failed, 9 deselected in 0.99s`，退出码 `1`）。 | `pytest -k "r2_b_volume_inspect or r1_b_resource_ownership"` 通过（`2 passed, 8 deselected in 0.42s`，退出码 `0`）：验证持续查询失败上报 `query_failed` + `unverified` + `CLEANUP_UNVERIFIED`；启动失败清理前重查成功返回 `verified_list` + `cleaned`；确认无卷返回 `verified_empty` + `not_created` + `ok=true`；业务失败叠加卷查询失败保留原 `PG_DUMP_FAILED`；标签不匹配拒绝执行 `docker rm` 且总结果为失败。 |

### 11.2 最终统一回归、资源清理与未覆盖边界

| 检查项 | 实际命令 | 退出码 | 结果与证据 |
|---|---|---|---|
| 全仓 Ruff 静态检查 | `.testdeps\bin\ruff.exe check --no-cache d:\agent1\projects\smartpv-support-agent` | `0` | `All checks passed!` |
| PG03 全模块统一回归（含单命令 CLI 与 R1/R2 全部用例） | `python -m pytest -v -W error::pytest.PytestUnhandledThreadExceptionWarning d:\agent1\projects\smartpv-support-agent\tests\test_pg_b1_pg03.py` | `0` | `10 passed in 208.40s (0:03:28)`，完整日志见 `.pytest-runs/pg03_r2_module.log`；其中已包含 `scripts/pg_restore_drill.py --json` 与无效 `.env`/环境变量下的 `--normal-only --json` CLI 子进程真实运行，实测 `container_label_verified=true` 与 `volume_inventory_state` 校验通过 |
| 宿主机残留检查 | `docker ps -a --filter "name=smartpv-b1pg03-" --format "{{.Names}}"` 与 `docker volume ls --filter "label=smartpv.drill_run_id" -q` | `0` | `LEFTOVER_CONTAINERS:` 与 `LEFTOVER_DRILL_VOLUMES:` 均为空；隔离工作目录及临时归档随演练清理完毕 |
| 未重复运行项 | 按模块级测试策略复用既往基线 | - | 未重复运行 PG01、PG02、全量 `pytest` 与 Node 前端测试 |

- **尚未覆盖的边界**：问题 B 中容器启动后 `.Mounts` 持续查询失败、重查恢复与 `run_id` 标签不匹配路径通过无副作用 Mock 验证，真实 Docker 容器中的标签读回与卷状态则由 `test_b1_pg03_cli_single_command_drill_and_redaction` 及 `test_b1_pg03_r1_d_cli_isolated_from_invalid_dotenv_and_env` 实测覆盖；跨主机网络、生产规模大体积数据及已有持久化容器/业务数据库均未触碰。
