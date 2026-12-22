# B1-PG04-B2.2 交付报告｜SQLite 历史数据迁移与 PostgreSQL 独立恢复演练

- **任务编号**：`B1-PG04-B2.2`（仅在隔离临时容器、临时数据库、临时目录与合成数据上验证，未触碰真实业务库/知识库/备份，未切换默认数据库或提前进入 `B2.3`）
- **基线版本**：`main` 分支 `94484e5`（`v1.20.0`）
- **任务规格**：[B2 总方案](tier2_p0b_pg04_b2.md) · [B2.2 执行卡](tier2_p0b_pg04_b2_2.md) · [B2.1 验收记录](tier2_p0b_pg04_b2_1_review_codex.md) · [协作流程](agent_workflow.md)
- **完成日期**：2026-12-17

---

## 1. 预实验独立审查与正式实现改进

独立审查 Codex 预实验参考脚本与现有仓库实现（[models.py](../src/support_agent/models.py)、[0001_initial_schema.py](../migrations/versions/0001_initial_schema.py)、[migrations_support.py](../src/support_agent/migrations_support.py)、[pg_restore_drill.py](../src/support_agent/pg_restore_drill.py)、[services/rag.py](../src/support_agent/services/rag.py)、[services/knowledge_access.py](../src/support_agent/services/knowledge_access.py)、[services/auth.py](../src/support_agent/services/auth.py)），在复用 `PgDrillSession` 容器隔离与清理核验能力的基础上，针对正式演练落地以下关键改进：

1. **进程级向量维度污染隔离**：审查实测发现 `tests/conftest.py` 在测试收集期按默认 `384` 维导入 `models.py` 后，同进程调用 `inspect_schema` 会将真实 `vector(512)` 目标库误判为类型漂移；正式模块新增 `inspect_schema_isolated()`，通过隔离环境变量的子进程执行 `scripts/check_schema.py --json`（并显式先查 `pg_attribute` 返回 `TARGET_VECTOR_DIMENSION_MISMATCH`），同时保留命令行无明文密码/连接串约束。
2. **全量写前结构与语义预检**：预实验依赖正常输入，未覆盖旧库表/列漂移、孤儿外键、超长文本、非法/重复编码 JSON、非有限向量或签名错配。正式实现 `preflight_validate_sqlite_snapshot()` 在首条 PG 写入前完成全 18 表结构、非空、长度、UTC 时间、JSON 类型与去重编码、512 维有限浮点、向量签名及唯一键校验，并明确区分 `NULL` 与空字节 `b""`。
3. **独立知识库安全扫描与耦合备份批次**：`scan_kb_directory()` / `archive_kb_directory()` / `restore_kb_directory()` 阻止符号链接、目录逃逸、ZIP 路径穿越与混入 `backups`/`.dump` 产物；将 `pg_dump -Fc` 与 KB ZIP、`alembic_revision`、`embedding_dimension`、`embedding_signature` 及各自 SHA-256 绑定为同一批次清单，恢复前先写前核验。
4. **错误分类、脱敏与独立预期**：新增 `MigrationDrillError` 与差异分类（`BINARY_HASH_MISMATCH` / `OWNERSHIP_MISMATCH` / `VECTOR_MISMATCH` / `ROW_COUNT_MISMATCH` / `DATA_MISMATCH`），错误消息与返回报告不含密码、令牌、连接串、SQL 参数或行原文；端到端测试补充独立固定预期校验与可空/同时间戳/权限隔离/增量二批恢复，不依赖同源 ORM 循环自证。

### 本轮新增与改动文件清单

| 类型 | 文件路径 | 说明 |
| --- | --- | --- |
| 新增 | [src/support_agent/sqlite_pg_migration.py](../src/support_agent/sqlite_pg_migration.py) | 隔离迁移与独立恢复模块（只读快照、写前预检、单事务 18 表迁移、独立对账、权限检索核验、两批原生备份恢复；零依赖 `tests/`） |
| 新增 | [tests/test_pg_b2_2_migration_restore.py](../tests/test_pg_b2_2_migration_restore.py) | B2.2 逐行为 TDD 专项测试与反例矩阵 |
| 新增 | [docs/tier2_p0b_pg04_b2_2_report.md](tier2_p0b_pg04_b2_2_report.md) | 本交付报告 |
| 修改 | [CHANGELOG.md](../CHANGELOG.md) | 于 `[Unreleased]` 追加 PG04-B2.2 交付与实测记录（未修改版本号 `1.20.0`） |

---

## 2. 18 张业务表迁移策略与实测对账汇总

| 序号 | 表名 | 合成源行 | 迁移策略与关键转换 | 迁移后实测行 | 对账结果 |
| --- | --- | --- | --- | --- | --- |
| 1 | `user_accounts` | 3 | 保留 ID、PBKDF2 密码哈希、角色、启停状态；预检 `username` 唯一与长度 | 3 | 一致（原账号 `verify_password` 通过） |
| 2 | `login_sessions` | 2 | 沿用历史恢复安全策略，统计 `revoked_login_session_count=2` 后全量撤销 | 0 | 一致（旧令牌失效、不泄露凭据） |
| 3 | `conversations` | 3 | 多账号多会话；无时区历史时间按 UTC 补齐 | 3 | 一致（`OWNERSHIP_MISMATCH` 篡改检出） |
| 4 | `messages` | 3 | 同会话多消息与同微秒时间戳；`citations` 原生 JSON 数组保序 | 3 | 一致（`DATA_MISMATCH` 篡改检出） |
| 5 | `message_images` | 2 | PNG/JPEG 二进制原样迁移，按长度 + SHA-256 核对 | 2 | 一致（单字节篡改仅命中本表 `BINARY_HASH_MISMATCH`） |
| 6 | `source_documents` | 3 | 保留 ID、中文文件名、唯一 `checksum` 与 UTC 时间 | 3 | 一致（与目录 4 文件独立核对） |
| 7 | `document_chunks` | 4 | 512 维浮点校验有限性后写入 `vector(512)`，按 `float32` 打包摘要比对；保留停用片段 | 4 | 一致（停用片段不进入 RAG 召回） |
| 8 | `document_access_grants` | 1 | 复合主键 `(document_id, user_id)` 级联授权外键迁移 | 1 | 一致（授权用户可见受限文档、未授权者不可见） |
| 9 | `input_receipts` | 2 | 保留 `started` 未决态与 `done` 结果 JSON，不触发业务重放 | 2 | 一致（`rcpt-pending-1` 保持 `started`） |
| 10 | `tickets` | 1 | 保留工单状态、可空 `device_sn` 及会话外键 | 1 | 一致 |
| 11 | `feedback` | 1 | 保留评分、评论与消息外键 | 1 | 一致 |
| 12 | `evaluation_runs` | 1 | 保留统计值与 `details` 数组 JSON | 1 | 一致 |
| 13 | `audit_logs` | 1 | 直接数据复制，不调业务写接口触发新事件 | 1 | 一致 |
| 14 | `consumed_confirmation_tokens` | 1 | 保留已消费令牌哈希及可空工单外键 | 1 | 一致（重插同一哈希触发 `IntegrityError` 拒重放） |
| 15 | `service_cases` | 1 | 保留可空 `session_id`、`observations`/`citations` JSON 与 `revision` | 1 | 一致 |
| 16 | `reviewed_cases` | 1 | 保留可空 `reviewer`/`document_id` 与 `service_case_id` 唯一约束 | 1 | 一致 |
| 17 | `oam_package_artifacts` | 1 | 保留包尺寸、`summary` JSON 与完整 `.tar.gz` 二进制 | 1 | 一致 |
| 18 | `oam_session_contexts` | 1 | 严格区分空字节 `b""`（`north_data`）与 `NULL`（`south_models_blob`） | 1 | 一致 |
| — | **独立知识库目录** | 4 文件 | 保留中文嵌套路径、空文件与二进制；第二批新增至 5 文件 | 4 / 5 | 逐文件长度与 SHA-256 一致（同长度单字节篡改检出） |

---

## 3. TDD 红绿证据、两批恢复与反例验证

统一运行环境变量（Windows PowerShell 5.1）：
- `PYTHONUTF8=1`、`PYTHONIOENCODING=utf-8`、`DISABLE_SQLALCHEMY_CEXT=1`
- `PYTHONPATH=src;.localdeps;.localdeps\win32;.localdeps\win32\lib;.testdeps`

### 3.1 验证流水与关键结果

| 验证环节 | 命令 | 退出码 | 结果摘要 | 耗时 / 证据路径 |
| --- | --- | --- | --- | --- |
| 首个红灯（模块尚未创建） | `python -m pytest -q tests/test_pg_b2_2_migration_restore.py` | `1` | `1 failed`：`ModuleNotFoundError: No module named 'support_agent.sqlite_pg_migration'` | `9.53s` |
| 写前预检与 KB 防护局部绿灯 | `python -m pytest -q tests/test_pg_b2_2_migration_restore.py -k "preflight"` | `0` | `1 passed, 1 deselected`（16 项写前与目录越界拦截全部命中） | `2.36s` |
| 全仓 Ruff 静态检查（定稿） | `.\.testdeps\bin\ruff.exe check --no-cache .` | `0` | `All checks passed!` | — |
| B2.2 定稿专项回归（沙盒外连接本机 Docker） | `python -u -m pytest -q -W error::pytest.PytestUnhandledThreadExceptionWarning tests/test_pg_b2_2_migration_restore.py` | `0` | **`2 passed`**（另有 3 条 `.localdeps/alembic/config.py` 对未改动 `alembic.ini` 的 `DeprecationWarning`，测试自身零 `PytestUnhandledThreadExceptionWarning`） | `54.11s`，日志存 `.pytest-runs/pg04_b2_2_module.log`（写入于 `2026-12-17 11:26:52`，晚于源码 `11:23:54` 与测试 `11:25:33`） |
| 宿主机测试资源清理核验 | `docker ps -a --filter label=smartpv.drill_run_id` / `docker ps -a --filter label=smartpv.desktop_managed=true` / `docker volume ls --filter label=smartpv.desktop_managed=true` | `0` | 均为空（容器、卷与临时工作目录均为 `cleaned`） | 标准输出 |

### 3.2 两批恢复与失败反例记录

1. **只读快照与源库零修改**：构造开启 `WAL`（已证实 `-wal` 存在）且无 `alembic_version` 的 18 表旧库，通过只读 URI `backup` 生成独立快照；关闭写入端后锁定主文件 SHA-256，演练全程及结束后源库 SHA-256 保持一致且未产生 `alembic_version`。
2. **中断回滚与维度/重复保护**：
   - `wrong_dim_db`（`vector(384)`）在写入前即被拒绝（`TARGET_VECTOR_DIMENSION_MISMATCH`）。
   - 向 `mig_db` 写入父子表 `messages` 后注入 `MIGRATION_INTERRUPTED`，另连核查全 18 表均为 `0` 行；随后重试成功（18 个检查点全部完成）；同库重跑拒绝（`TARGET_NOT_EMPTY`）且数据不变。
3. **权限隔离与检索一致性**：SQLite 快照、PG 迁移库（`mig_db`）、第一批恢复库（`restore_db`）每次调用前 `reset_store()` 并传入独立 `MemoryStore`，三个固定问题 Top-2 片段 ID 在三库完全一致；授权用户 `usr-auth-01` 可检索受限文档 `doc-priv-02`，未授权用户 `usr-unauth-02` 不可见，停用片段 `chk-dis` 对任何角色均不可见。
4. **第一批备份恢复（`batch-01`）与损坏/篡改反例**：
   - `batch-01` 包含原生 `pg_dump -Fc`（`PGDMP`）、4 文件知识库 ZIP 与 `batch_manifest.json`；维度错配（384 vs 512）报 `BATCH_METADATA_MISMATCH`、非空库报 `RESTORE_TARGET_NOT_EMPTY`。
   - 恢复至干净 `template0` 空库 + 新目录，18 表逐列、RAG 权限及 4 文件逐字节 SHA-256 全部一致。
   - 截断归档恢复至 `fault_db` 报 `PG_RESTORE_FAILED` 且 `public_tables=0`。
   - 恢复库首字节改图片仅定位 `message_images`（`BINARY_HASH_MISMATCH`）；改 `conversations.user_id` 定位 `OWNERSHIP_MISMATCH`；改消息正文定位 `DATA_MISMATCH`；恢复目录同名同长度改首字节被 `scan_kb_directory` 检出；期间迁移库、源目录、源 SQLite 均保持不变。
5. **迁移后增量第二批恢复（`batch-02`）**：
   - 在 `mig_db` 新增会话、消息（`messages` 增至 4 行）、文档与 512 维片段（`document_chunks` 增至 5 行），同时知识库目录新增第 5 个文件；生成 `batch-02` 并恢复到全新 `template0` 空库与新目录，全表、增量行与 5 文件逐字节核验通过，且 `batch-01` 仍可独立通过完整性校验。

---

## 4. 持续备份、保留周期、失败告警和恢复抽检方案（正式切换前另验调度）

本方案替代桌面长期依赖旧 `services/backups.py`（SQLite ZIP）的路径，供后续 `B2.3`/`B2.4` 正式接入与调度验证：

| 维度 | 推荐基线方案 | 说明与边界 |
| --- | --- | --- |
| **持续备份内容与方式** | 耦合批次：`pg_dump -Fc`（通过 `PGPASSWORD` 环境变量无明文传参）+ 知识库目录确定性 ZIP + `batch_manifest.json`（含 `alembic_revision`、`embedding_backend`、`embedding_dimension`、`embedding_signature`、双归档 SHA-256 及表行/文件统计） | 单文件/单库分别恢复易造成文档库与知识库文件失配，必须绑定同批次清单并禁止将备份置于知识库目录内 |
| **触发频率与保留周期** | 桌面应用闲时/每日自动全量 1 批（默认保留最近 `7` 批日备，周备保留 `4` 周，重大升级或迁库前保留 `1` 份冻结节点） | 先校验新批次完整生成且 SHA-256 自检通过，再按 FIFO 淘汰超期旧批次，防止新备失败时删空历史保留 |
| **失败告警与状态暴露** | 任一步骤失败写脱敏结构化状态（批次号、失败阶段、错误分类码，禁止写入连接串/密码/行内容）并在桌面状态面板/健康检查提示可操作重试建议；连续 2 次失败升为显著警示 | 失败批次标记为 `failed` 并隔离，不覆盖上一个可用批次 |
| **定期恢复抽检** | 建议每月（或每次版本/迁移脚本变更前）在隔离 `template0` 空库与临时目录自动执行一次 `restore_backup_batch` + 18 表行数/抽样校验/RAG 探针，抽检结束后逐名核验清理测试库与临时目录 | **注**：本轮 `B2.2` 仅在隔离演练模块验证“备份批次生成与独立恢复链路”，**定时调度与桌面后台周期任务尚未接入，正式切换前须另行验证调度触发、并发加锁与空间配额告警** |

---

## 5. 未验证项与回退方法

- **未验证项**：
  1. 真实历史用户 SQLite 数据库与真实桌面知识库目录迁移（属 `B2.4` 停写后 HITL 切换范围）；
  2. 真实 ONNX 模型推理精度与离线模型目录检索质量（本轮使用固定 512 维合成向量后端）；
  3. 数据库/目录自动定时备份调度（留待正式切换前单独验证）；
  4. 无关全量 Python 测试与 Node 前端测试（本卡未改动任何共享代码或前端代码，按协作流程不重跑）。
- **回退方法**：
  - 本卡未执行提交、推送或版本修改；如需撤销本轮新增内容并保留仓库其他工作，可手动删除本轮新增文件并仅移除 `CHANGELOG.md` 中本轮追加条目：
    ```powershell
    Remove-Item src/support_agent/sqlite_pg_migration.py, tests/test_pg_b2_2_migration_restore.py, docs/tier2_p0b_pg04_b2_2_report.md
    ```

---

## 6. PG04-B2.2 R1 集中返修记录（2026-12-17）

依据 [PG04-B2.2 独立验收与 R1 返修卡](tier2_p0b_pg04_b2_2_review_codex.md#r1--afk--一次返修按行逐行为红绿)，基于 `main` 最新基线 `1978af4`（完整保留并行 OAM 改动），仅修改 [sqlite_pg_migration.py](../src/support_agent/sqlite_pg_migration.py)、[test_pg_b2_2_migration_restore.py](../tests/test_pg_b2_2_migration_restore.py)、本交付报告及 [CHANGELOG.md](../CHANGELOG.md)，集中解决全部四类阻断并补齐业务验证缺口。

### 6.1 四类阻断与隔离修复要点

1. **阻断 1｜恢复前目录校验与私有暂存、晚期隔离与清理保护**：
   - `restore_backup_batch()` 调整顺序为：**目标库归属/隔离状态/`template0` 基线校验 → 批次清单摘要与二进制校验 → 目标目录占用/符号链接校验并解压至同父级私有暂存目录（逐文件长度与 SHA-256 核对） → 单事务 `pg_restore` → 晚期结构/维度/实查 18 表逐表行数校验 → 原子重命名发布**。
   - 前置目录非空（`KB_RESTORE_TARGET_NOT_EMPTY`）在 `pg_restore` 之前即中止，原目录字节毫发无损、目标库 `public` 表保持 `0` 且与 `template0` 基线一致，同一目标库换空目录可直接重试成功。
   - 晚期校验或发布前钩子失败时，立即清理暂存目录、将废弃目标库登记入 `_QUARANTINED_RESTORE_TARGETS` 并丢弃（复调报 `RESTORE_TARGET_QUARANTINED`），新 `template0` 空库可重试成功；若清理本身失败，抛出 `RESTORE_CLEANUP_UNVERIFIED` 并通过 `original_error` 保留首个失败分类。
2. **阻断 2｜不可篡改批次摘要锚点、禁止目录复用与实查恢复行数**：
   - `create_backup_batch()` 仅允许备份 `session.created_databases` 内已登记库（否则 `BACKUP_SOURCE_UNMANAGED`），禁止复用已有批次目录（`BACKUP_BATCH_DIR_EXISTS`），于临时目录构造完成后原子发布并返回调用方独立持有的 `manifest_sha256`。
   - `verify_backup_batch_integrity()` 强制校验调用方提供的 `expected_batch_id` 与 `expected_manifest_sha256`，核验 `alembic_revision`、`embedding_backend`、`embedding_dimension`、`embedding_signature`、`db_table_counts`（全 18 表非负整数）、`kb_file_count` 及 `database.dump`/`kb_files.zip` 字节摘要（移除可替换字节的 `dump_override_bytes` 后门）；恢复后实查 `public` 18 表存在性与逐表 `SELECT COUNT(*)`。
3. **阻断 3｜无外键依赖的全量键关系预检、严格类型与驱动异常脱敏**：
   - `preflight_validate_sqlite_snapshot()` 新增 `_validate_relational_integrity()`，不依赖 SQLite 表 DDL 外键声明，直接对 18 张表检查主键/复合主键非空唯一、业务唯一键及全部外键引用，拦截缺外键约束的孤儿行（`SOURCE_ORPHAN_FOREIGN_KEY`）。
   - JSON 列与向量列分别禁用 `NaN`/`Infinity`（`parse_constant` 分别抛 `SOURCE_INVALID_JSON` 与 `SOURCE_VECTOR_INVALID_VALUE`）；递归校验字符串与 JSON 键/值不含 `\x00`（`SOURCE_INVALID_TEXT_NUL`）；整数校验 PostgreSQL 32 位范围（`SOURCE_INTEGER_OUT_OF_RANGE`）；向量逐分量验证 IEEE-754 `float32` 可表示性（`SOURCE_VECTOR_OUT_OF_FLOAT32_RANGE`）。
   - `migrate_dataset_to_pg()` 捕获真实数据库驱动异常并 `from None` 抛出脱敏 `PG_WRITE_FAILED`，杜绝 SQL 行参数与连接凭据外泄；同时延迟导入 `db`/`config`/`rag`/`migrations_support`，确保独立进程可在含毒 `.env` 下安全导入 `sqlite_pg_migration` 而不触发 `support_agent.db`。
4. **阻断 4｜扫描 I/O 报错与归档 TOCTOU 防护**：
   - `scan_kb_directory()` 注入 `os.walk(..., onerror=...)` 与 `read_bytes()` `OSError` 捕获（`KB_SCAN_IO_ERROR`）；`archive_kb_directory()` 在临时 ZIP 写入后逐条目校验 `size` 与 `sha256`，同时归档后重扫源目录比对 `expected_manifest`（`KB_DIRECTORY_MUTATED`），异常即删除临时 ZIP 且不发布。

### 6.2 业务验证缺口与现行排序语义核查报告

- **补齐的业务断言**：固定三问 Top-2 长度均 `== 2` 且首位精确命中 `["chk-0", "chk-1", "chk-2"]`；在独立恢复库副本上经 FastAPI `app` 验证旧登录令牌返回 `401`、原合成账号 `POST /auth/login` 重新登录成功并读回 `conv-a-1` 同时间消息与附件顺序（`img-0`, `img-1`）、跨账号 `pv-user-b` 拒访（`404`），并复核恢复库权限隔离、`input_receipts` 未决态与 `consumed_confirmation_tokens` 防重放。
- **现行业务排序语义调查报告（未改动 `main.py`）**：核查 [main.py](../src/support_agent/main.py#L1625-L1629) `get_session()` 发现，查询消息列表当前为 `select(Message).where(Message.session_id == session_id).order_by(Message.created_at)`，**缺少 `Message.id` 次序键**（同文件第 `1581` 行会话列表摘要子查询已带 `(Message.created_at, Message.id)`，第 `1751` 行回退删除亦按 `(created_at, id)`）。当同一会话存在多条 `created_at` 完全相同（微秒级一致）的历史消息时，PostgreSQL 不保证两者相对顺序的跨查询确定性。按 R1 范围约定本轮未修改 `main.py`，建议在后续 `B2.3`/`B2.4` 接入前将 `get_session` 统一补齐为 `.order_by(Message.created_at, Message.id)`。

### 6.3 R1 红绿证据、回归与 Ruff 差异对照

| 验证环节 | 命令 | 退出码 | 结果摘要 | 耗时 / 证据路径 |
| --- | --- | --- | --- | --- |
| R1 阻断红灯（修复前） | `python -u -m pytest -q tests/test_pg_b2_2_migration_restore.py -k "r1_blocker1 or r1_blocker3 or r1_blocker4"` | `1` | `3 failed, 2 deselected`：复现目录非空失败后 `public` 表已提交 `19` 张、无外键孤儿未拦截、扫描后单字节替换仍归档成功 | `21.66s` |
| R1 局部阻断绿灯 | `python -u -m pytest -q tests/test_pg_b2_2_migration_restore.py -k "r1_blocker1 or r1_blocker3 or r1_blocker4"` | `0` | `3 passed, 2 deselected` | `28.13s` |
| B2.2 两文件 Ruff 检查（定稿） | `.\.testdeps\bin\ruff.exe check --no-cache src/support_agent/sqlite_pg_migration.py tests/test_pg_b2_2_migration_restore.py` | `0` | **`All checks passed!`**（B2.2 新增 `0` 项错误） | — |
| 全仓 Ruff 差异核查（定稿） | `.\.testdeps\bin\ruff.exe check --no-cache .` | `1` | 共 `17` 项，**全部为既有无关模块问题**（`main.py` `4` 项、`agent.py` `2` 项、`oam_pack.py` `5` 项、`test_oam_pack.py` `6` 项，与验收基线一致；B2.2 零新增） | — |
| B2.2 R1 定稿专项回归（沙盒外） | `python -u -m pytest -q -W error::pytest.PytestUnhandledThreadExceptionWarning tests/test_pg_b2_2_migration_restore.py` | `0` | **`7 passed`**（测试自身零 `httpx` 与线程异常警告；另有 `21` 条 `.localdeps/alembic/config.py` 对未改动 `alembic.ini` 的 `DeprecationWarning`） | `196.18s`（`0:03:16`），日志存 `.pytest-runs/pg04_b2_2_r1_module.log`（写入于 `2026-12-17 14:55:50`，晚于源码与测试最终修改 `14:51:37`） |
| 宿主机残留核验（沙盒外） | `docker ps -a --filter label=smartpv.drill_run_id` / `docker ps -a --filter label=smartpv.desktop_managed=true` / `docker volume ls --filter label=smartpv.desktop_managed=true` | `0` | 均为空（本轮测试容器、卷与临时工作目录均为 `cleaned`） | 标准输出 |

- **R1 未验证项**：同第 5 节（真实历史 SQLite 与知识库迁移、真实 ONNX 推理精度、定时备份调度、无关全量 Python 与 Node 测试）；另 `main.py:1627` `get_session` 补充 `Message.id` 次序键留待后续 `B2.3`/`B2.4` 处理。

---

## 7. PG04-B2.2 R2 集中返修记录（2026-12-21）

依据 [PG04-B2.2 R1 独立复验与 R2 返修卡](tier2_p0b_pg04_b2_2_review_codex.md#r2--afk--仅恢复失败处理一次交付)，保留已通过的 `B2.2` / `R1` 主实现与并行 OAM 改动（基线 `main` / `1978af4`），仅围绕 `restore_backup_batch()` 统一五阶段资源归属、异常处理与发布完成点。

### 7.1 统一恢复生命周期、资源归属与异常处理

在 [sqlite_pg_migration.py](../src/support_agent/sqlite_pg_migration.py) 新增 `RestoreStage(StrEnum)`、`_cleanup_staging_dir()` 与 `_verify_db_matches_baseline()`，升级 `_quarantine_and_cleanup_failed_restore()`，将 `restore_backup_batch()` 统一收口为五个阶段：

| 阶段 | 状态标识 | 资源归属 | 失败处理与恢复保证 |
| --- | --- | --- | --- |
| ① 预检 | `RestoreStage.PRECHECK` | 无新产出 | 隔离名单、托管归属、`template0` 基线、批次摘要与目标目录占用/符号链接校验，失败零副作用 |
| ② 暂存 | `RestoreStage.STAGING` | 私有暂存目录 `.kb_restore_stage_*`（未触碰 PG） | 解压或核验失败仅清理暂存目录；确认无残留时抛出脱敏首因并允许同库重试，残留则抛 `RESTORE_CLEANUP_UNVERIFIED`（保留 `original_error`） |
| ③ 数据库恢复 | `RestoreStage.DB_RESTORING` | 暂存目录 + 本轮 `pg_restore` 事务 | 工具抛异常（如 `TimeoutError`、`DrillStageError`）或非零退出均脱敏，并核查完整 `template0` 对象基线与 `public_tables == 0`：**仅在确证回到基线时**清理暂存目录并允许同库重试；一旦**非基线（含提交后响应丢失）或基线核查失败（状态未知）**，立即隔离并丢弃废弃库（复调报 `RESTORE_TARGET_QUARANTINED`） |
| ④ 发布前核验 | `RestoreStage.PRE_PUBLISH_VERIFY` | 已提交目标库 + 暂存目录 | 依次完成结构/版本、`vector(512)`、实查 18 表逐表行数、`on_before_publish` 钩子、**改名前重扫暂存目录（阻断 A）**及复核目标目录未被第三方占用/替换为链接；任一失败不发布正式目录（保护第三方内容）并进入统一隔离与清理；若原空目标目录已移除后 `rename` 失败，负责恢复该空目录 |
| ⑤ 原子发布 | `RestoreStage.PUBLISHED` | 正式目标目录 | **`staging_dir.rename(target_kb_dir)` 成功即完成点**，移除发布后二次扫描窗口，直接返回结果 |

### 7.2 R2 红绿证据、全边界回归与 Ruff 差异对照

| 验证环节 | 命令 | 退出码 | 结果摘要 | 耗时 / 证据路径 |
| --- | --- | --- | --- | --- |
| R2 阻断 A/B 红灯（修复前） | `python -u -m pytest -q tests/test_pg_b2_2_migration_restore.py -k "r2_"` | `1` | `1 failed, 1 passed, 6 deselected`：实测复现阻断 A（`KB_RESTORE_MISMATCH` 后正式目录仍存在，`rglob('*') == 8`，含 4 文件）；阻断 B 由代码行 `sqlite_pg_migration.py:1674` 无 `try/except` 及 Codex R1 复验确认 | `51.43s` |
| R2 全边界定稿专项回归（沙盒外） | `python -u -m pytest -q -W error::pytest.PytestUnhandledThreadExceptionWarning tests/test_pg_b2_2_migration_restore.py` | `0` | **`8 passed`**（含阻断 A、B1 超时基线一致可重试、B2 提交后丢响自动隔离、B3 `DrillStageError`+基线失败+清理失败保留首因、非零退出基线失败隔离、原空目录 `rename` 失败恢复、发布前第三方占用保护；另有 `30` 条 `.localdeps/alembic/config.py` 弃用警告，测试自身零线程异常警告） | `221.54s`（`0:03:41`），日志存 `.pytest-runs/pg04_b2_2_r2_module.log`（写入于 `2026-12-21 13:32:51`，晚于 `sqlite_pg_migration.py` 最后修改 `13:28:03`） |
| docstring 修订后局部复核（沙盒外） | `python -u -m pytest -q -W error::pytest.PytestUnhandledThreadExceptionWarning tests/test_pg_b2_2_migration_restore.py -k "r2_"` | `0` | **`2 passed, 6 deselected`**（定稿后仅缩短测试第 1702 行 docstring 1 字符消除 Ruff `E501`，逻辑零改动） | `128.34s`（`0:02:08`），日志存 `.pytest-runs/pg04_b2_2_r2_post_doc.log`（写入于 `2026-12-21 13:35:51`，晚于测试修改 `13:33:03`） |
| B2.2 两文件 Ruff 检查（定稿） | `.\.testdeps\bin\ruff.exe check --no-cache src/support_agent/sqlite_pg_migration.py tests/test_pg_b2_2_migration_restore.py` | `0` | **`All checks passed!`**（B2.2 零新增） | — |
| 全仓 Ruff 差异核查（定稿） | `.\.testdeps\bin\ruff.exe check --no-cache .` | `1` | 共 `17` 项，**全部为既有无关模块问题**（`main.py` 4 项、`agent.py` 2 项、`oam_pack.py` 5 项、`test_oam_pack.py` 6 项，与前轮一致） | — |
| 宿主机残留核验（沙盒外） | `docker ps -a --filter label=smartpv.drill_run_id` / `docker ps -a --filter label=smartpv.desktop_managed=true` / `docker volume ls --filter label=smartpv.desktop_managed=true` | `0` | 均为空（容器、卷与临时工作目录均为 `cleaned`） | 标准输出 |

- **R2 未验证项**：真实断网/进程强杀导致的操作系统级 `pg_restore` 悬挂（本轮为 `exec_pg_tool` 异常与提交后丢响模拟注入）、真实历史 SQLite 与知识库迁移（`B2.4`）、真实 ONNX 推理精度、定时备份调度、无关全量 Python 与 Node 测试，以及 `main.py:1627` `get_session` 排序次序键改动（按边界保留未改）。
