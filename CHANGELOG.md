# 更新日志

## [Unreleased]

### 2026-12-30 · 桌面切换回读修复
- 本机切换的临时验证服务仅通过 HTTP 回读，标准输出和错误不再接到无人消费的管道，避免历史较多时日志写满导致回读超时。原桌面服务日志和校验条件保持不变。
- 本机完成一次受控 PostgreSQL 切换、独立备份恢复核验及原快捷方式启动验证。其他桌面不会因更新代码自动切换。

### 2026-12-30 · PG04-B2.5 本机切换与回退通过隔离验收
- 修复本机维护脚本在没有预设 PYTHONPATH 时可能优先导入旧版应用的问题。与桌面启动器保持一致，先加载仓库 src，再加载 .localdeps。
- 本机维护入口在解析路径前检查数据根和上级目录，拒绝符号链接与 Windows Junction。普通桌面启动和原隔离入口保持原有行为。
- [最终复验](docs/tier2_p0b_pg04_b2_5_review_codex.md#b25-final)确认中断回退、操作归属、知识库一致性、双角色验证和恢复点限权通过。以下为历次交付记录。真实桌面尚未切换。

### 2026-12-29 · PG04-B2.5 独立验收后集中返修（三类阻断修复，待复验）
- **模块 A（回退恢复同证据闭环，P0）**（`src/support_agent/desktop_switch.py`、`tests/test_pg_b2_5_local_switch_and_rollback.py`）：`pending_rollback_record` 原子持久化脱敏完整原 v2 `original_switch_record`；新增 `_resolve_original_switch_record_for_rollback_recovery`、`_clear_sessions_and_reverify_under_lock`（清 `login_sessions` 提交后重取 `BEGIN IMMEDIATE` 复核 `COUNT == 0` 与 17 表摘要）、`_verify_pg_and_kbs_under_share_lock` 及共用 `_verify_and_commit_rollback_under_pg_lock`，严格沿用 `instance.lock` → 同线程 SQLite `BEGIN IMMEDIATE` → PG 18 表短事务 `SHARE` 锁 → `desktop-switch.lock`；恢复经 `DesktopPostgresManager` 重解析端点并拒绝新增、同数改写或 KB 漂移（保留 PG、归档、原件与待办），`_archive_pg_before_rollback` 接入 `create_restricted_directory`；`intent`/`clear_sessions`/`pointer` 三断点均直接调用真实 `recover` 验证幂等；已完成回退后仍允许 SQLite 继续写入。
- **模块 B（操作号、KB 摘要与双角色验证绑定，P1）**（`src/support_agent/desktop_switch.py`、`src/support_agent/desktop_local_switch.py`、`scripts/switch_local_desktop_pg.py`）：`_complete_locked_switch_recovery`、`_recover_incomplete_publish_under_instance_lock`、`recover_incomplete_publish` 增加 `expected_operation_id` 锁内归属核验（错号拒 `RECOVER_OPERATION_MISMATCH` 不推进发布/登记，正确号可继续），`recover_local_desktop_switch` 透传；`trial_restore_recovery_point` 返回 `snapshot_sha256` 贯通 `_execute_verified_switch_pipeline`，确保预检/恢复点/试恢复/冻结 KB 四处摘要一致，建 PG 前拦截 `RECOVERY_POINT_SNAPSHOT_MISMATCH` / `KB_MUTATED_BEFORE_PG_CREATE`；新增 `validate_local_account_credentials_coverage` 与 `_verify_local_desktop_app_readback` 强制覆盖并核对启用管理员/普通账号 UID 与角色（保留零历史/零授权/零禁用与 `ProbeLoginReceipt` 归因）；CLI `apply` 先核对 `--operation-id == --confirm-operation-id` 再校验 `--verify-user`。
- **模块 C（只读预检零旁文件副作用、默认布局与严格子目录限权，P1）**（`src/support_agent/desktop_runtime.py`、`src/support_agent/desktop_local_switch.py`）：新增 `validate_local_default_layout`（打开业务文件前核对默认相对路径与链接/联接，不符返 `LOCAL_LAYOUT_UNSUPPORTED` 且 `dataset_profile: None`）及 `create_restricted_directory`（64 位 Win32 ctypes 当前令牌 SID 受保护 DACL 并回读校验，POSIX `0700`；仅限权新建专属子目录、不改父目录、失败删空目录并抛 `RECOVERY_POINT_PERMISSION_FAILED` 零写入）；`_profile_sqlite_readonly` 区分静止无旁文件 `mode=ro&immutable=1` 与带 `-wal` 限权临时副本读取（不复制 `-shm`、前后校验源指纹并在 `finally` 清理）。
- **验证结果**：返修首红 `.pytest-runs/pg04_b2_5_repair_red.log`（`3 failed, 8 warnings in 79.82s`，`EXIT=1`）；定向 11 组首跑 `9 passed, 2 failed`（`.pytest-runs/pg04_b2_5_repair_targeted.log`），修复后复跑 `2 passed, 4 warnings in 47.64s`（`.pytest-runs/pg04_b2_5_repair_retry.log`，`EXIT=0`）；定稿全量 `python -u -m pytest -q --basetemp=.pytest-runs/b25-repair-full` **`641 passed, 2 skipped, 175 warnings in 1738.17s (0:28:58)`**（`.pytest-runs/pg04_b2_5_repair_full_pytest.log`，`EXIT=0`）；改动/新增 8 文件 Ruff **`All checks passed!`**，全仓 Ruff 维持存量 **`17` 项**（`.pytest-runs/pg04_b2_5_repair_ruff.log`，`0` 新增）；`git diff --check` 退出 `0`，受保护文件与 Codex 3 份文档零改动；Docker 跑前/跑后均为 15 运行中 Dify + 1 历史退出、`smartpv` 资源 **0**（中途模块 B 首红残留容器/卷已清理）。未提交、未推送、未部署、未执行真实切换，详见 [PG04-B2.5 交付报告第 9 节](docs/tier2_p0b_pg04_b2_5_report.md#9-pg04-b25-独立验收后集中返修记录2026-12-29)。

### 2026-12-29 · PG04-B2.5 原桌面本机受控切换 PostgreSQL 与可执行回退（隔离验证通过，待验收）
- **本机受控切换入口与公共逻辑抽取**（`scripts/switch_local_desktop_pg.py`、`src/support_agent/desktop_local_switch.py`、`src/support_agent/desktop_switch.py`）：新增默认只读 `preflight`、`apply`、`recover`、`rollback-check`、`rollback` 五个动作；写操作强制要求操作编号二次确认、计划摘要与停写确认；交互式隐藏输入口令仅留内存（Windows 通过 `GetConsoleMode` 准确检测真实控制台）；抽取 `_validate_common_paths_and_space` 与 `_execute_verified_switch_pipeline`，保留原 `scripts/switch_desktop_pg.py` 对仓库根/根库/内置 KB 的拒绝行为；`.gitignore` 补充 `/kb_managed/`。
- **真实数据保护与共享配置解析**（`src/support_agent/desktop_runtime.py`、`src/support_agent/sqlite_pg_migration.py`）：新增只读有效配置解析、脱敏摘要与 ONNX 资产核查（`scripts/start_desktop.py` 与 `scripts/desktop_server.py` 共用 `resolve_desktop_data_root`）；仓库外限权持久恢复点保存含 WAL 一致性快照、KB 全量清单与归档、配置原件与版本信息，迁移前空目录试恢复并区分原始快照与清登录态；新增 `verify_rag_and_permissions_parity`（按有效配置运行，支持普通账号 0 会话、0 授权、0 禁用）；`_hold_sqlite_write_reservation` 启用 `SQLITE_DBCONFIG_NO_CKPT_ON_CLOSE=True` 防止关闭写保留连接时自动 checkpoint 造成源指纹假漂移（默认保持 `yield True` 兼容）。
- **原桌面启动路由与可执行回退**（`scripts/start_desktop.py`、`src/support_agent/desktop_switch.py`）：支持 v2 `legacy_sqlite_rollback` 路由记录、`execute_controlled_rollback`、`recover_incomplete_rollback` 与 `close_pre_publish_failed_maintenance`；无新增且双 KB/原库/PG 摘要一致时另存 PG 归档、清 SQLite 旧 `login_sessions` 并切换回退路由（保留 PG 容器/卷/备份，允许后续 SQLite 继续写入）；有新增（含登录/审计）、同数改写或 KB 改动均拒退；回退中断、丢指针、孤立清单与配置冲突均阻断启动（零 `Popen`）。
- **验证结果**：首红留证 `.pytest-runs/pg04_b2_5_red.log`；新建 `tests/test_pg_b2_5_local_switch_and_rollback.py`（7 组覆盖预检零副作用、恢复点损坏拦截、CLI 确认守卫、发布前失败收尾、隔离真实 PG16 全生命周期 + 停后重启 + 无新增受控回退 + 三断点恢复 + 登录后拒退）；定稿全量 `python -u -m pytest -q --basetemp=.pytest-runs/b25-full` **`637 passed, 2 skipped, 167 warnings in 1584.99s (0:26:24)`**（退出码 `0`）；改动/新增 8 文件 Ruff **`All checks passed!`**，全仓 Ruff 维持存量基线 **`17` 项**（`0` 新增），`git diff --check` 与 `git check-ignore kb_managed/test.md` 退出 `0`；受保护文件零改动；Docker 跑前/跑后均为 15 运行中 Dify + 1 历史退出容器、`smartpv` 资源 **0**。未提交、未推送、未部署、未执行真实桌面切换，详见 [PG04-B2.5 交付报告](docs/tier2_p0b_pg04_b2_5_report.md)。

### 2026-12-29 · PG04-B2.3 + B2.4 隔离代码验收通过

- [最终独立验收](docs/tier2_p0b_pg04_b2_3_4_review_codex.md#closeout-final)确认中断恢复保护源库、目标库和两份知识库。自动备份开启独立恢复时，验证成功后才登记，失败保留上一恢复点。真实桌面尚未切换。以下按时间保留各轮交付记录。

### 2026-12-29 · PG04-B2.3 + B2.4 收尾返修（异常恢复全程停写与自动备份单锁顺序修复）
- **异常恢复停写与双 KB 核验**（`src/support_agent/desktop_switch.py`）：`recover_incomplete_publish()` 外层仅持一次 `instance.lock`，对 `recoverable_publish` 且 `requires_source_target_recheck=True` 的未完成切换恢复，按固定锁序 **`instance.lock` → SQLite `BEGIN IMMEDIATE` → PG 18 表短事务 `SHARE` 锁 → `desktop-switch.lock` → `.backups/pg-automatic.lock`** 重建停写保护，锁内重读状态与指针、核验 PG 目标身份与 18 表规范化摘要，临近完成落盘核对源 SQLite 主库+WAL、原 KB 及 `resolve_managed_kb_dir()` 受管冻结 KB 清单摘要（不依赖已清理的临时快照），并在 PG 锁内落盘完成记录后再晋升候选备份；保留 `recoverable_finalization` 与普通启动零全库扫描行为。
- **自动备份单锁内联恢复顺序修复**（`src/support_agent/services/pg_continuous_backup.py`）：提取无锁私有函数 `_restore_and_verify_batch_in_empty_db()`（不获取 `PG_BACKUP_LOCK`、不依赖已登记、不写登记或状态），供 `verify_batch_restore_in_empty_db()`、`verify_switch_candidate_restore()` 与 `run_pg_automatic_backup()` 共用；重排 `run_pg_automatic_backup()` 为外层仅持锁一次，全部验证（含可选 `verify_restore_in_empty_db=True`）通过后才追加正式登记、运行既有保留策略并更新 `last_good_batch`，失败仅清理本次新建批次并保持登记与磁盘目录一致。
- **验证结果**：新建 `tests/test_pg_b2_3_4_closeout.py`；首红 `2 failed in 49.58s`（实测受管 KB 漂移放行及 `[Errno 13] Permission denied`）；定向 6 文件 39 项全绿（首跑 `38 passed, 1 failed`，测试辅助线程化修复后 `1 passed in 31.83s`）；定稿全量 `python -u -m pytest -q` **`630 passed, 2 skipped, 160 warnings in 1174.66s (0:19:34)`**（退出码 `0`）；全仓 Ruff 精确保持存量基线 **`17` 项**（`0` 新增），本轮 3 文件 `All checks passed!`，`git diff --check` 退出 `0`，`scripts/init_runtime_role.sh` 为 `eol: lf`；Compose 构建链未改复用第 11 节证据；Docker 跑前/跑后均为 15 运行中 Dify + 1 历史退出容器、`smartpv` 资源 **0**。未提交、未推送、未部署、未真实切换桌面，详见 [交付报告第 13 节](docs/tier2_p0b_pg04_b2_3_4_report.md#13-pg04-b23--b24-最后一轮集中收尾返修记录2026-12-29)。

### 2026-12-29 · PG04-B2.3 + B2.4 第二轮联合返修（全程停写、候选恢复点分离与相邻边界收口）
- **模块一（切换全程停写与最终一致性）**：`desktop_switch.py` 通过 `ExitStack` 延长 `instance.lock` 与 SQLite `BEGIN IMMEDIATE` 覆盖至快照、迁移、回读、候选备份、恢复、三阶段指针发布及收尾完成，移除只读 `yield False` 回退（无法取锁一律拒）；`sqlite_pg_migration.py` 新增 `lock_and_read_pg_canonical_dataset()` 按固定表序短事务 `LOCK TABLE ... IN SHARE MODE`（有界 `lock_timeout`）并一致回读，在最后一次 PG 回读后再复核源物理身份、主库/WAL、快照、原 KB 与冻结 KB。
- **模块二（候选备份分离与幂等崩溃收尾）**：`pg_continuous_backup.py` 将切换备份隔离至 `.backups/.pending/<operation_id>/` 与私有 `candidate-manifest.json`，新增 `load_pg_backup_registry_strict()`、`create_switch_candidate_backup()`、`verify_switch_candidate_restore()`、`promote_switch_candidate_backup()`，确保未通过期望校验的候选永不进入正式登记/抽检/`last_good_batch`；`desktop_switch.py` 三阶段日志原子绑定 `pending_backup_registration`，收尾前返回 `recoverable_finalization`（零 `Popen`），支持移动/登记/状态/清标记各断点幂等恢复与写指针后异常保护（不隔离、不删冻结 KB、不回落 SQLite）。
- **模块三（整批冻结、回执唯一归属、双向路径与严格证据）**：`knowledge_base.py` 冻结索引、分卷目录条目集合及全部分卷字节并收尾整批复核（拦截解析 M2 换 M1、改索引、增删改名）；`_match_receipts_to_new_rows` 强制回执与新增会话 `token_hash` 无重复且集合完全相等；`switch_desktop_pg.py` 与 `desktop_switch.py` 在 `resolve()` 前拦截软链/Windows 目录联接，双向禁止 KB 与受管目录重叠，绑定专属 `kb_managed/kb-<token>` 与侧车 `.owner.json` 及日志 `kb_runtime_relpath`；`build_switch_record()`/`validate_switch_record()` 严格校验原始类型、ISO 时间、显式 `source_wal_sha256` 键（区分缺失与 `null`）、必填会话计数（`probe_session_rows == login_sessions`）并拒绝重复来源字段冲突。
- **验证结果**：首红 `6 failed in 64.57s`（`.pytest-runs/pg04_b23_4_repair2_red.log`）；新建 `tests/test_pg_b2_3_4_repair2.py` 并适配 4 份既有测试；定向 10 文件 86 项全绿（首跑 `83 passed, 3 failed`，修正后 `3 passed in 59.63s`）；Compose 构建链未改动，复用第 11 节已验 `.pytest-runs/pg04_b23_4_repair_compose.log`；定稿全量 `python -u -m pytest -q` **`628 passed, 2 skipped, 145 warnings in 1066.65s (0:17:46)`**（退出码 `0`）；全仓 Ruff 精确保持存量基线 **`17` 项**（`0` 新增），本轮 10 文件 `All checks passed!`，`git diff --check` 退出 `0`，`scripts/init_runtime_role.sh` 为 `eol: lf`；Docker 跑前/跑后均为 15 运行中 Dify + 1 历史退出容器、`smartpv` 容器/卷/网络均为 **0**。未提交、未推送、未部署、未真实切换桌面，详见 [交付报告第 12 节](docs/tier2_p0b_pg04_b2_3_4_report.md#12-pg04-b23--b24-第二轮联合返修交付记录2026-12-29)。

### 2026-12-29 · PG04-B2.3 + B2.4 架构复评后联合返修（同源冻结校验、精确归因与零兜底严格证据）
- **模块 A（知识库内容身份与权限保护）**：`knowledge_base.py` 新增 `LoadedCorpusDocument` 与单次字节读取 `load_smartpv_corpus_documents`（同字节算 SHA-256 与切节、读后重读防 TOCTOU，异常抛 `KB_SOURCE_UNSTABLE`）；`kb_rebuild.py` 拒绝空存量切片与非法 `corpus_id`，引入严格唯一 1-to-1 片段身份匹配 `(page, content, section_title, restricted)`，拦截 `disabled` public 片段重切分、重复歧义（`KB_CHUNK_REMAP_AMBIGUOUS`）、拆分/合并/重叠（`KB_CHUNK_REMAP_UNSAFE`）、历史引用丢失（`KB_CITATION_REMAP_DENIED`）与逐片段受限变更（`KB_RESTRICTED_SCOPE_CHANGED`）。
- **模块 B（正确源库、精确登录归因与恢复一致性）**：`sqlite_pg_migration.py` 只读 URI 改为 `Path.resolve().as_uri() + "?mode=ro"` 并校验非软链、`PRAGMA database_list` 与 `os.path.samefile`；`read_pg_canonical_dataset` 启用 `REPEATABLE READ` + `READ ONLY`；`restore_backup_batch` 与 `pg_continuous_backup.py:verify_batch_restore_in_empty_db` 在独立恢复库存活期间采集 18 表规范化摘要并分离归档损坏与调用方期望漂移（不污染 `last_good_batch`）；`desktop_switch.py` 写保留拒建缺失源、内存态 `ProbeLoginReceipt` 逐行核对历史并精确 1-to-1 归因探针 `login_sessions`/`audit_logs`、最终屏障重读目标库 18 表，编排连接改用 `sqlalchemy.engine.URL.create`。
- **模块 C（零兜底严格证据）**：`publish_runtime_pointer` 移除全部默认与兜底回填（`source_wal_sha256`、`snapshot_sha256`、`kb_runtime_relpath`、`backup_evidence` 必填）；构建、发布、检视、恢复与启动共用严格类型（`type(val) is int` 等）及语义一致性校验 `validate_switch_record`，操作日志引用绑定 `backup_batch_id`/`backup_manifest_sha256`/`restored_content_digest`；普通启动继续容忍正常业务新增。`desktop_switch.py` 的 `finally:` 清理阶段隔离 `rmtree` 异常，确保清理失败不掩盖主因。
- **完整验证结果（含真实 Docker / PG16 / Compose / 全量回归）**：首红复现 7 项缺陷（`.pytest-runs/pg04_b23_4_repair_red.log`）；新建 `tests/test_pg_b2_3_4_repair_abc.py`（补齐真 `ingest_smartpv.py` PG16 800→300 重切分拦截、恢复库/目标库等行数内容变异阻断与期望漂移不污染 `last_good_batch`、KB 改写叠加清理失败保留主因），适配 `test_pg_b2_3_4_design_kb_identity.py`、`test_pg_b2_3_4_design_switch_v2.py`、`test_pg_b2_3_4_desktop_switch_and_backup.py`、`test_pg_b2_3_4_r1_experiment_and_reset.py`。无 Docker 专项及兼容回归 `52 passed, 1 skipped, 1 deselected`（`25.89s`），中文/`%20`/`#` 特殊路径 `--basetemp` 专项 `26 passed`（`8.59s`，临时目录已删）；Docker 恢复后定向 PG16/CLI/备份/B2.1/B2.3 7 文件 55 项全绿（首跑 `54 passed, 1 failed`，修正测试夹具列名 `metadata` 与切分正文后复跑 `1 passed in 10.59s`）；真实 Compose 重建验证通过（`123.55s`，`pg_dump`/`pg_restore` `17.12`，`COMPOSE_SNAPSHOT_BACKUP_OK 18 1`，零残留）；定稿全量 `python -u -m pytest -q` **`618 passed, 2 skipped, 124 warnings in 1139.47s (0:18:59)`**（退出码 `0`）；全仓 Ruff 精确保持存量基线 **`17` 项**（`0` 新增），本轮触及 10 文件 `All checks passed!`，`git diff --check` 退出 `0`，`scripts/init_runtime_role.sh` 为 `eol: lf`；跑前/跑后 Docker 均为 15 运行中 Dify + 1 历史退出容器、`smartpv` 容器/卷/网络均为 **0**。未提交、未推送、未部署、未切换真实桌面，详见 [交付报告第 11 节](docs/tier2_p0b_pg04_b2_3_4_report.md#11-pg04-b23--b24-架构复评后联合返修记录2026-12-29)。

### 2026-12-25 · PG04-B2.3 + B2.4 架构设计复评后联合实施（文档身份保护、冻结 KB 统一屏障与 v2 不可变切换记录）
- **模块一（知识库文档身份与权限重构）**：新增 `src/support_agent/services/kb_rebuild.py` 并重构 `scripts/ingest_smartpv.py`，废除全表清空、`drop_all` 与按文件名合并/复活授权；阶段 A 完成输入校验、去重与全量嵌入校验（含有限性），阶段 B 在单写事务内校验 PG 实际库名并加行锁，按 `checksum` 原地更新保留 `SourceDocument.id`、授权行、`ReviewedCase.document_id` 与重命名，保护 `Message.citations`/`ServiceCase.citations` 已引用 `chunk_id`（无法无歧义保留即整批拒 `KB_CITATION_REMAP_DENIED`），拒绝同名不同内容（`KB_FILENAME_CONTENT_CONFLICT`）、跨权限域（`KB_IDENTITY_SCOPE_CONFLICT`）与受限范围切换（`KB_RESTRICTED_SCOPE_CHANGED`），无歧义新增文档默认私有无继承授权。
- **模块二（冻结、核对与统一发布流程）**：`desktop_switch.py` 建库前校验路径不重叠与磁盘空间（`SWITCH_INSUFFICIENT_DISK_SPACE`）；新增 `acquire_desktop_instance_lock()` 全程持 `.desktop/instance.lock`（固定锁序）；SQLite 采用独立 `BEGIN IMMEDIATE` 写保留与只读 URI `backup` 并归一化空 0 字节 `-wal`；生成私有冻结 KB 副本 `kb_managed/kb-<token>` 贯穿服务回读、备份与独立恢复；回读后复核探针副作用再重取最终基线与备份；在所有回调之后执行最终一致性屏障拦截 KB 增/删/改名/等长改写与 SQLite/WAL 变更。`desktop_runtime.py` 与 `start_desktop.py` 在 `SUPPORT_AGENT_MANAGED_KB_DIR` 下锁定运行 KB 目录。
- **模块三（v2 切换记录与统一状态机）**：`desktop_switch.py` 升级为 `schema_version=2` 不可变切换记录与确定性规范化摘要，指针存完整记录、操作日志存绑定引用（拒绝 v1 旧指针与任一字段篡改）；发布、崩溃恢复与桌面启动共用唯一无副作用判定函数 `inspect_desktop_switch_state()`，实施锁内三阶段原子发布与旧指针保护。
- **验证与环境阻塞**：三类缺陷首红留证 `.pytest-runs/pg04_b23_4_design_red.log`；新建 `tests/test_pg_b2_3_4_design_kb_identity.py` 与 `tests/test_pg_b2_3_4_design_switch_v2.py` 并适配既有测试；无 Docker 专项与桌面回归 `26 passed, 1 deselected`（`8.58s`），额外无 Docker 兼容与 CLI 预检 `10 passed, 1 skipped`（`15.30s`），全仓 Ruff 精确保持存量基线 `17` 条（新增 `0` 条），`git diff --check` 退出 `0`。**因本机 Docker Desktop 引擎持续查询超时（未重启共享引擎），真实 PG16 集成、真 CLI 端到端、Compose 重建与全量 pytest 待 Docker 恢复后补跑**。未提交、未推送、未部署、未切换真实数据库，详见 [交付报告第 10 节](docs/tier2_p0b_pg04_b2_3_4_report.md#10-pg04-b23--b24-架构设计复评后联合实施记录2026-12-25)。

### 2026-12-25 · PG04-B2.3 + B2.4 R2 集中返修（真实切换 CLI、操作身份强绑定、MVCC 快照备份与原子知识库重置）
- **阻断 1 修复（真实切换 CLI `scripts/switch_desktop_pg.py`）**：新增 `--verify-spec`（仅传口令环境变量名，禁止明文口令）与输出 `snapshot_cleanup_status`；`desktop_switch.py` 在建库前强制校验规格、停写/任务/草稿及隔离路径边界；接入真实 `desktop_server.py` 子进程 `/ready`、登录、消息顺序、附件摘要与越权 404 回读，强制执行源快照与目标 PG 固定查询 Top-K 比对、非空召回（支持 `query_terms` 归一化键且禁止缺省向量）及主库+`-wal` 指纹变更检测。
- **阻断 2 修复（操作、目标身份与两阶段发布强绑定）**：`desktop_postgres.py:initialize_instance()` 写入 `origin`（默认 `b2_1_managed`，切换传 `desktop_switch`）；`publish_runtime_pointer()` 升级为锁内三阶段（`pending_publish_record` → 指针 → `switch_completed_record`）并强制核对 `kind`/`state`/5 项规范化目标身份；`read_runtime_pointer()` 拒绝简化指针；新增 `recover_incomplete_publish()` 处理发布后崩溃与冲突隔离；`evaluate_desktop_startup_state()` 统一门禁拒绝缺失/冲突/未验证实例清单（保留 B2.1 兼容）。
- **阻断 3 修复（MVCC 快照一致性备份与生命周期接入）**：`pg_continuous_backup.py` 使用 `REPEATABLE READ` + `SET TRANSACTION READ ONLY` + `pg_export_snapshot()` 搭配 `pg_dump -Fc --snapshot=<id>`，连接前预检原生工具或受管容器（缺失立即报 `PG_DUMP_UNAVAILABLE`），经 `pg_restore --list` 校验 18 表 + `alembic_version` `TABLE DATA`（伪造 `PGDMP` 归档必败），分离 `integrity_verified` 与 `restore_verified`，`verify_batch_restore_in_empty_db()` 同步登记与状态文件，调度 `not_due` 前及 `main.py:lifespan` 启动时均自动执行 `spot_check_pg_registry()`；`Dockerfile` 安装 `postgresql-client`（实测 17.12）。
- **阻断 4 修复（知识库 `--reset` 原子替换）**：`scripts/ingest_smartpv.py` 新增 `_prepare_staged_documents()` 与 `ingest_corpus_atomic()`，先校验输入/切块并完成全部 `embed_async`，再单事务暂存并恢复同名 `DocumentAccessGrant`，保证坏输入、嵌入失败与事务中途失败均保留原文档、向量、授权与业务历史。
- **验证结果**：R2 首红留证 `.pytest-runs/pg04_b23_4_r2_red.log`；定向 R2 + B2.1（含真实 CLI 正负例、并发写入 MVCC 恢复、损坏后 `lifespan` 重启抽检与原子 `--reset`）34 项全绿；真实 Compose 重建验证（含容器内 `pg_dump`/`pg_restore` 17.12 与 `create_pg_backup_batch`）通过（`129.27s`，零残留）；全仓 Ruff 精确保持存量基线 `17` 条（新增 `0` 条）；定稿后全量 `python -u -m pytest -q` **`586 passed, 2 skipped, 121 warnings in 948.85s`**（退出码 `0`），`git diff --check` 退出 `0`，Docker 零 `smartpv` 残留且 15 个 Dify 容器完好。未提交、未推送、未部署、未切换真实桌面，详见 [交付报告 R2 章节](docs/tier2_p0b_pg04_b2_3_4_report.md#9-pg04-b23--b24-r2-集中返修记录2026-12-25)。

### 2026-12-25 · PG04-B2.3 + B2.4 R1 集中返修（实验安全隔离、完整 18 表切换链路、桌面隔离与真实 PG 自动备份）
- **阻断 1 修复（实验安全与底层建表授权）**：`src/support_agent/db.py:create_schema()` 增加 SQLite 显式兼容标志 `SUPPORT_AGENT_ALLOW_LEGACY_SQLITE=1` 校验；`scripts/chunking_experiment.py` 改为每组通过 `PgDrillSession` 创建独立 `chunk_exp_` 一次性 PG16 空库，子进程 `_worker` 强制核验临时归属凭证、`SUPPORT_AGENT_EXPERIMENT_TOKEN`、先解析评测集与 18 表全空，严禁继承业务库或执行 `DELETE`/`drop_all`；`scripts/ingest_smartpv.py --reset` 在 PostgreSQL 下须传 `--confirm-reset-kb-db <库名>` 且仅重置知识库索引表（保留账号、会话、消息、工单与审计）。
- **阻断 2 修复（真实 18 表 WAL SQLite → PG 切换入口）**：在 `src/support_agent/sqlite_pg_migration.py` 新增 `migrate_dataset_to_pg_url`、`compute_canonical_content_digest` 与 `compute_kb_manifest_sha256`；在 `src/support_agent/desktop_switch.py` 实现 `execute_desktop_sqlite_to_pg_switch`（及 `scripts/switch_desktop_pg.py` CLI），串联停写/任务/草稿检查、只读 WAL 快照、全量预检、专属 ONNX 512 持久卷初始化、单事务 18 表迁移、全量规范化对账、权限检索、真实 `pg_dump` 备份与独立空库 `pg_restore` 抽检、真实 `desktop_server.py` 子进程 `/ready` 与登录回读核验后才凭绑定证据原子发布 `runtime-pointer.json`（禁止空摘要/空基线/未绑定证据发布）。
- **阻断 3 修复（桌面启动隔离检查、并发互斥与完整回退守卫）**：`desktop_switch.py` 增加 `desktop-switch.lock` 跨进程文件锁、`switch_completed_record`、`evaluate_desktop_startup_state`（联合核查指针、完成记录、隔离集合、操作日志与实例清单，严格区分从未切换与已切换丢指针/隔离/未决状态，阻断静默 SQLite 回落）；`evaluate_rollback_safety` 强制校验完整 18 表计数、`content_digest` 与 `kb_manifest_sha256`（空统计/缺摘要/同行数改内容/改 KB 均阻断回指旧快照）。
- **阻断 4 修复（真正接入 PG 自动备份与强制校验）**：`main.py:lifespan` 与 `services/automatic_backup.py` 真正为 PostgreSQL 接入 `backup_loop` 与 `run_pg_automatic_backup`；`services/pg_continuous_backup.py` 新增 `create_pg_backup_batch`（支持本机 `pg_dump` 或已登记受管容器 `docker exec -e PGPASSWORD`，无工具时显式报 `PG_DUMP_UNAVAILABLE`）与不可绕过的 B2.2 字节级强制校验 `verify_pg_backup_batch`，抽检损坏持久化标为 `corrupt: True, recoverable: False` 并退出可恢复列表与 `last_good_batch`，默认 `retention_dry_run=True` 不删历史。
- **配套修正与验证**：新增 `.gitattributes`（`*.sh text eol=lf`）与存量卷运行角色幂等补建脚本 `scripts/ensure_runtime_role.py`（隔离旧卷验证通过），更新 `README.md`；红灯复现留证 `.pytest-runs/pg04_b23_4_r1_red.log`，阻断 1 专项 `4 passed`、阻断 3/4 专项 `10 passed`、阻断 2 完整 18 表切换与容器重启回读 `1 passed in 37.42s`、全量 Python `578 passed, 2 failed, 2 skipped in 825.87s`（2 失败均为测试未还原 `os.chdir` 污染，修复后受影响 3 模块 `23 passed in 25.66s`，2 skipped 分别为未设 `TEST_POSTGRES_URL` 与 `SEMANTIC_MODEL_PATH`），全仓 Ruff 保持存量基线 `17` 项（新增 `0` 项），`git diff --check` 退出 `0`，所有自建容器/卷零残留。未提交、未推送、未部署、未切换真实桌面，详见 [交付报告 R1 章节](docs/tier2_p0b_pg04_b2_3_4_report.md#8-pg04-b23--b24-r1-集中返修记录2026-12-25)。

### 2026-12-22 · PG04-B2.3 + B2.4 合并开发（统一 PG 运行入口、独立迁移镜像与桌面切换/持续备份代码）
- **统一 PG 运行入口与写入口（禁止隐式建表）**：延迟化 `src/support_agent/db.py` 引擎与会话工厂，保障 `version`/`--help`/`doctor` 离线诊断；`main.py`、`cli.py` 及 `create_admin.py`/`ingest_document.py`/`ingest_smartpv.py`/`release_probe.py`/`chunking_experiment.py` 统一校验显式 PostgreSQL、Alembic 版本、结构与向量维度，拒绝无地址、SQLite 误配（仅显式 `SUPPORT_AGENT_ALLOW_LEGACY_SQLITE=1` 保留隔离兼容/未切换旧路径）与 `AUTO_CREATE_SCHEMA=true`；`main.py:get_session` 对齐 `(Message.created_at, Message.id)`。
- **真实镜像、Wheel 资源定位与 Compose 独立迁移**：`migrations_support.py` 新增 `locate_migration_assets()` 并在 `pyproject.toml` wheel 中打包 `alembic.ini` 与 `migrations/`；`Dockerfile` 移除默认 SQLite 并探测 `/ready`；新增 `scripts/init_runtime_role.sh` 与 `docker-compose.yml` 独立一次性 `migrate` 服务，`api` 仅持非 DDL 运行账号 `agent_runtime`。
- **桌面精细化配置隔离、切换保护与 PG 持续备份**：`desktop_runtime.py` 改用 `DotEnvSettingsSource` 子类过滤受管键，保留 `.env` 中 `LLM_*`、`LLM_ENABLE_THINKING`、`REMOTE_AGENT_LOOP_ENABLED`、`KNOWLEDGE_BASE_DIR` 与隐私配置；新增 `src/support_agent/desktop_switch.py`（持久化操作日志/跨重启隔离、在途写入检测、原子切换指针与增量写回滚守卫）与 `src/support_agent/services/pg_continuous_backup.py`（拒绝旧 SQLite ZIP、可控时钟调度、互斥、默认 `retention_dry_run=True` 与双组合故障保护），并接入 `start_desktop.py`/`desktop_server.py`/`backups.py`/`automatic_backup.py`。
- **验证结果**：首红实测 `APP_ENV=docker` 空库隐式建 18 表无版本；修复后行为 1 专项 `10 passed`、桌面切换/备份专项 `8 passed`、真实 Compose 隔离构建验证通过（`138.78s`）、隔离桌面 ONNX 512 端到端演练通过（`13.66s`，端口 `32792 → 32794`）、全量 Python `572 passed, 2 skipped`（`796.68s`）、全仓 Ruff 回到存量基线 `17` 项（新增 `0` 项），所有临时容器/卷/网络/目录零残留。未提交、未推送、未切换真实桌面，详见 [PG04-B2.3 + B2.4 交付报告](docs/tier2_p0b_pg04_b2_3_4_report.md)。

### 2026-12-22 · PG04-B2.2 隔离验收通过
- [R2 独立复验](docs/tier2_p0b_pg04_b2_2_review_codex.md)确认发布前文件变化不会留下正式目录，空库超时可在核验后重试，已提交但响应丢失的目标禁止复用。桌面默认库不变。[B2.3 与 B2.4 合并实施](docs/tier2_p0b_pg04_b2_3_4.md)。

### 2026-12-21 · 第二梯队 B1-PG04-B2.2-R2（恢复五阶段状态机、发布前重扫原子改名与工具异常基线核验）
- **统一恢复生命周期与原子发布完成点**：在 `src/support_agent/sqlite_pg_migration.py` 新增 `RestoreStage`（`PRECHECK`/`STAGING`/`DB_RESTORING`/`PRE_PUBLISH_VERIFY`/`PUBLISHED`）、`_cleanup_staging_dir` 与 `_verify_db_matches_baseline`；将全部可失败验证（结构/版本、`vector(512)`、实查 18 表行数、`on_before_publish`、暂存目录重扫与目标目录复核）移至原子 `rename` 之前，改名成功即完成点，彻底消除改写暂存文件后误发布正式目录的问题（阻断 A）；目标原为空目录且 `rename` 失败时负责恢复空目录，被第三方占用时保护第三方内容不盲删。
- **工具异常/非零退出基线核验与验证结果**：统一包裹 `pg_restore` 的抛异常（`TimeoutError`/`DrillStageError` 等）与非零退出分支，脱敏封装为 `PG_RESTORE_TOOL_ERROR`/`PG_RESTORE_FAILED`，仅在完整核验 `template0` 对象基线与 `public_tables == 0` 时清理暂存并允许同库重试；提交后响应丢失、非基线或基线核查失败时立即隔离丢弃目标库（`RESTORE_TARGET_QUARANTINED`），暂存/删库清理失败报 `RESTORE_CLEANUP_UNVERIFIED` 并保留脱敏首因（阻断 B）；在 `tests/test_pg_b2_2_migration_restore.py` 补全 7 组 R2 边界与组合故障测试，定稿全专项 `8 passed in 221.54s`（日志存 `.pytest-runs/pg04_b2_2_r2_module.log`），docstring 微调后 `r2_` 复核 `2 passed in 128.34s`（日志存 `.pytest-runs/pg04_b2_2_r2_post_doc.log`），B2.2 两文件 Ruff `All checks passed!`（全仓仅存既有无关模块 17 项），宿主机容器/卷零残留，详见 [B1-PG04-B2.2 交付报告](docs/tier2_p0b_pg04_b2_2_report.md#7-pg04-b22-r2-集中返修记录2026-12-21)。

### 2026-12-17 · 第二梯队 B1-PG04-B2.2-R1（恢复顺序与隔离保护、批次防篡改、关系/范围预检与业务回读补全）
- **恢复顺序调整、晚期隔离与防篡改加固**：在 `src/support_agent/sqlite_pg_migration.py` 重构 `restore_backup_batch` 顺序，在 `pg_restore` 之前先校验目标目录可用性并解压校验至私有暂存目录（目录非空失败保持 `template0` `0` 表且原目录不变，同库可重试），恢复提交后实查 18 表存在性与逐表真实行数再原子发布；晚期失败自动隔离并丢弃废弃库（`RESTORE_TARGET_QUARANTINED`）且保留清理未核实原始错误（`RESTORE_CLEANUP_UNVERIFIED`）；`create_backup_batch` 禁止非本轮登记源库与复用已有批次目录并输出独立 `manifest_sha256`，`verify_backup_batch_integrity` 强制校验批次编号、清单摘要、版本/后端/维度/签名与双归档字节并移除 `dump_override_bytes`。
- **无外键孤儿/严格类型预检、TOCTOU 防护与验证结果**：`preflight_validate_sqlite_snapshot` 新增不依赖 SQLite 外键 DDL 的全量主/唯一/外键关系预检、拒绝 JSON/向量 `NaN`/`Infinity`、拒绝文本/JSON `NUL`（`\x00`）、校验 32 位整型与 IEEE-754 `float32` 范围，`migrate_dataset_to_pg` 脱敏包装驱动异常（`PG_WRITE_FAILED`）且延迟导入保持含毒 `.env` 导入隔离；`scan_kb_directory` / `archive_kb_directory` 补齐 `os.walk` I/O 报错阻断与 ZIP 内外双校验防 TOCTOU；在 `tests/test_pg_b2_2_migration_restore.py` 补全全部 R1 阻断与真实 FastAPI 登录/旧令牌 `401`/同时间消息/权限/防重放用例，定稿专项回归 `7 passed in 196.18s`（日志存 `.pytest-runs/pg04_b2_2_r1_module.log`），B2.2 两文件 Ruff `All checks passed!`（全仓仅存既有无关模块 17 项，未改动 `main.py` 等无关文件），宿主机容器/卷零残留，并记录 `main.py:1627` `get_session` 缺 `Message.id` 次序键供后续处理，详见 [B1-PG04-B2.2 交付报告](docs/tier2_p0b_pg04_b2_2_report.md#6-pg04-b22-r1-集中返修记录2026-12-17)。

### 2026-12-17 · 第二梯队 B1-PG04-B2.2（SQLite 历史数据隔离迁移与 PostgreSQL 独立恢复演练）
- **只读快照、全量写前预检与单事务 18 表迁移**：新增 `src/support_agent/sqlite_pg_migration.py`（复用 `PgDrillSession` 隔离容器与清理核验，零依赖 `tests/`），实现 `create_sqlite_readonly_snapshot`（WAL 只读 URI `backup`、完整性与外键核查、源库防 stamp 与主文件 SHA-256 不变保护）、`preflight_validate_sqlite_snapshot`（首条写入前阻断缺表/多表/列漂移/孤儿外键/超长文本/非法与重复编码 JSON/非法时间/错维或非有限向量/签名错配/唯一键冲突，统计并全量撤销 `login_sessions`）、`inspect_schema_isolated`（子进程按目标维度校验避免进程内 `384` 维污染）及 `migrate_dataset_to_pg`（写前检查 `vector(512)`、版本一致与 18 表全空，单事务按外键依赖顺序分批写入并在中断后全库回滚归零）。
- **独立知识库防护、两批原生恢复与验证结果**：实现 `scan_kb_directory` / `archive_kb_directory` / `restore_kb_directory`（拦截符号链接、路径逃逸、ZIP 穿越与混入备份产物）及 `create_backup_batch` / `verify_backup_batch_integrity` / `restore_backup_batch`（`pg_dump -Fc` + KB ZIP + 批次清单绑定版本/维度/签名/摘要，经 `pg_restore --single-transaction --exit-on-error --no-owner --no-privileges` 恢复至独立 `template0` 空库）；在 `tests/test_pg_b2_2_migration_restore.py` 验证 18 表规范化对账（区分 `NULL` 与 `b""`、UTC 微秒与 `float32` 打包摘要）、权限隔离与固定 3 问 RAG 一致性、截断归档回滚（`public_tables=0`）、图片/归属/正文/目录等数量单字节篡改定位及增量第二批恢复与脱敏输出；首个红灯 `1 failed in 9.53s`（退出码 `1`），定稿专项回归 `2 passed in 54.11s`（退出码 `0`，日志存 `.pytest-runs/pg04_b2_2_module.log`），全仓 Ruff `All checks passed!`，容器/卷/临时目录零残留，详见 [B1-PG04-B2.2 交付报告](docs/tier2_p0b_pg04_b2_2_report.md)。

[PG04-B2.1 R2 独立验收通过](docs/tier2_p0b_pg04_b2_1_review_codex.md)。桌面 PostgreSQL 受管启动与初始化回滚在隔离环境通过。下方保留各轮历史结果。默认桌面仍用原库，当时的下一步为 B2.2 隔离迁移演练。

### 2026-12-17 · 第二梯队 B1-PG04-B2.1-R2（自定义 Docker 上下文空地址防护与初始化五阶段回滚）
- **自定义 Docker 上下文空地址防护**：在 `src/support_agent/desktop_postgres.py` 将 `_is_local_docker_host` 拆分为默认严格模式（禁止空串/空白/`<no value>`）与仅限环境变量未设置场景的 `allow_empty=True`，新增 `_validate_context_endpoint` 并在 `_validate_local_docker_environment` 中统一覆盖显式 `DOCKER_CONTEXT` 与活动 `docker context show` 路径，由 `initialize_instance`、`ensure_ready` 与 `destroy_managed_instance` 共用，未确认本机端点归属前禁止发起资源变更或清理。
- **初始化五阶段生命周期与部分登记失败回滚**：在 `src/support_agent/desktop_postgres.py` 引入 `InitStage` 显式区分未创建资源、本地登记写入、Docker 资源创建、数据库迁移与初始化完成五个阶段，改用 `tempfile.NamedTemporaryFile` 写入独立临时文件以消除固定 `.tmp` 目录冲突，并封装脱敏 `DESKTOP_PG_REGISTRY_WRITE_FAILED` 与 `_rollback_local_files`（未创建 Docker 资源时仅精准回滚本次新写入文件，清理失败保留现场并抛 `DesktopCleanupError`，已进入迁移阶段继续禁止盲删）；在 `tests/test_pg_b2_1_desktop_pg.py` 新增 2 组 R2 专项测试（`2 failed -> 2 passed`），定稿后桌面三模块回归 `16 passed, 0 warnings`（`25.13s`，日志存 `.pytest-runs/pg04_b2_1_r2_module.log`），全仓 Ruff `All checks passed!`，宿主机零测试容器与卷残留，详见 [B1-PG04-B2.1 交付报告](docs/tier2_p0b_pg04_b2_1_report.md#6-pg04-b21-r2-局部补修记录2026-12-17)。

[PG04-B2.1 R1 独立复验](docs/tier2_p0b_pg04_b2_1_review_codex.md)。路径、关闭竞态和原初始化反例通过。上下文端点为空、登记文件写入失败两项待修，暂不切换桌面。

### 2026-12-17 · 第二梯队 B1-PG04-B2.1-R1（每用户 Docker 路径、初始化回滚与关闭竞态修复）
- **每用户 Docker 路径发现与预检/回滚加固**：在 `src/support_agent/desktop_postgres.py` 补齐 `%LocalAppData%\Programs\DockerDesktop\` CLI 与桌面端路径发现；`context show` 与预检 `volume ls`/`ps -a` 查询失败一律中止且不生成占位清单；卷创建后立即校验归属标签，进入迁移前失败在回滚核验 `ok=True` 时清除临时清单允许重试，未核实时保留清单并抛出 `DesktopCleanupError`；容器 `docker start` 前响应取消事件。
- **关闭与重启同步及验证结果**：在 `scripts/start_desktop.py` 增加 `server_lock`、`launch_service_if_running`、`stop_active_service`、阻塞后二次取消校验、`watcher_thread.join` 与重启耗尽脱敏中文提示（`DESKTOP_SERVICE_RESTART_EXHAUSTED`），杜绝关闭窗口后启动新进程与向已关闭日志写入；在 `tests/test_pg_b2_1_desktop_pg.py` 补全 R1-A/B/C 用例并使用事件同步替代固定睡眠，定稿桌面合并回归 `14 passed`（退出码 `0`，耗时 `26.72s`，日志存 `.pytest-runs/pg04_b2_1_r1_module.log`），全仓 Ruff `All checks passed!`，宿主机零测试容器与卷残留，详见 [B1-PG04-B2.1 交付报告](docs/tier2_p0b_pg04_b2_1_report.md#5-pg04-b21-r1-集中返修记录2026-12-17)。

### 2026-12-17 · 第二梯队 B1-PG04-B2.1（桌面 PostgreSQL 自动启动及持久化验证）
- [Codex 独立验收部分通过](docs/tier2_p0b_pg04_b2_1_review_codex.md)。隔离实例重启与回读通过。每用户 Docker 路径、初始化失败恢复与关闭期间重启待 R1 返修。
- **桌面受管 PG16 生命周期与安全校验**：新增 `src/support_agent/desktop_postgres.py`（`DesktopPostgresManager`、`DesktopPostgresEndpoint`），在测试隔离入口支持本地 Docker Desktop 自动发现与拉起（不依赖交互终端 `PATH`）、仅限本地引擎/回环端口与 `smartpv.desktop_managed` 归属标签及挂载校验、独立 `scripts/migrate.py` 显式 ONNX 512 维初始化、启动阶段只读 `scripts/check_schema.py` 校验（不执行 DDL），并严格将口令存于独立凭据文件且不写入命令行、日志或就绪文件。
- **桌面启动器接入与验证结果**：在 `scripts/start_desktop.py` 与 `scripts/desktop_server.py` 增设 `SUPPORT_AGENT_DESKTOP_PG=1` 受管分支（动态获取最新端口注入子进程并屏蔽 `.env`，崩溃重启重解端口，取消或超时阻断后台 API 并呈脱敏中文提示，退出不删持久卷；原默认双击路径保持不变）；新增 `tests/test_pg_b2_1_desktop_pg.py` 覆盖停机自动拉起与真实 `desktop_server.py` 跨重启 512 维向量回读及 6 行验收矩阵；定稿合并回归（`tests/test_desktop_runtime.py`、`tests/test_desktop_startup.py`、`tests/test_pg_b2_1_desktop_pg.py`）`9 passed`（退出码 `0`，耗时 `26.05s`，日志存 `.pytest-runs/pg04_b2_1_module.log`），全仓 Ruff `All checks passed!`，宿主机零测试容器与卷残留，详见 [B1-PG04-B2.1 交付报告](docs/tier2_p0b_pg04_b2_1_report.md)。

[PG04-B1 R1 独立验收通过](docs/tier2_p0b_pg04_b1_review_codex.md)。doctor 在无效数据库配置下仍完成缓存检查与汇总，数据库诊断不回显连接串。默认后端未切换。

- 2026-12-17 客户端、登录页、对话页和助手自我介绍统一使用「SmartPV 光伏助手」。新会话欢迎区仅保留标题，输入框提示不变。

[PG04-A R1 独立验收通过](docs/tier2_p0b_pg04_a_review_codex.md)。共享业务测试使用隔离 PostgreSQL。应用默认后端与版本保持不变。

### 2026-12-17 · 第二梯队 B1-PG04-B1-R1（冷启动 CLI 隔离与缓存 ORM 按需导入）
- **延迟导入缓存层 ORM 模型**：审查确认 `get_store` / `close_store` 与缓存探测不依赖数据库会话，仅 `load_hits_by_id` 使用 `DocumentChunk` 与 `SourceDocument`；在 `src/support_agent/services/cache.py` 将两者移入 `if TYPE_CHECKING:` 并在 `load_hits_by_id` 内按需导入，消除全新冷启动 `python -m support_agent doctor` 在无效 `DATABASE_URL` 下经 `_cache_row -> services/cache.py -> models -> db.py` 崩溃的阻断，保持缓存探测真实执行且不掩盖故障。
- **冷启动矩阵与回归证据**：在 `tests/test_cli.py` 补充非数字端口、非法地址、缺失驱动、内存 SQLite 无表、造数 SQLite（`2 documents / 3 chunks`）、缓存不导入 `support_agent.db` 及替身缓存故障（`FAIL` / 退出 `1` / 释放存储）用例；合并回归（`tests/test_cli.py` 及 `test_cache.py` / `test_enterprise_framework.py` 回查过滤联动节点）`28 passed`（退出码 `0`，耗时 `20.54s`，日志存 `.pytest-runs/pg04_b1_r1_module.log`），全仓 Ruff `All checks passed!`，宿主机零容器残留，详见 [B1-PG04-B1 交付报告](docs/tier2_p0b_pg04_b1_report.md#5-pg04-b1-r1-修订返修记录2026-12-17)。

### 2026-12-17 · 第二梯队 B1-PG04-B1（`doctor` 数据库诊断输出脱敏）
- [Codex 独立验收部分通过](docs/tier2_p0b_pg04_b1_review_codex.md)。全新进程遇到无效数据库配置时仍会异常退出，非数字端口会回显合成标记。待 R1 修复，下方为初次交付记录。
- **受控分阶段数据库自检与凭据脱敏**：在 `src/support_agent/cli.py` 新增 `_KNOWN_DB_BACKENDS` 与 `_parse_database_backend`，重写 `_database_row` 按地址解析（`DATABASE_URL_INVALID`）、引擎创建（`DATABASE_ENGINE_INIT_FAILED`）、数据库连接（`DATABASE_CONNECT_FAILED`）、语句计数查询（`DATABASE_QUERY_FAILED`）与连接池释放（`DATABASE_DISPOSE_FAILED`）分阶段受控处理，仅输出后端类型、状态、语料统计、安全错误分类与可操作建议，全面隐藏连接串、用户名、口令、查询参数、原始异常与 SQL，同时保留 `doctor` / `doctor --strict` 退出语义。
- **CLI 验证与清理结果**：在 `tests/test_cli.py` 保留 SQLite 脱敏兼容验证，新增替身故障路径、真实子进程不可达 PG 地址脱敏与 PG04-A 临时 PostgreSQL 真实回读（`1 documents / 2 chunks`）用例；定稿后 CLI 回归 `18 passed`（退出码 `0`，耗时 `11.69s`，日志存 `.pytest-runs/pg04_b1_cli.log`），全仓 Ruff `All checks passed!`（退出码 `0`），宿主机无残留测试容器（未重跑全量 Python 与 Node 测试），初验发现的导入链问题已在 R1 解决，详见 [B1-PG04-B1 交付报告](docs/tier2_p0b_pg04_b1_report.md)。

### 2026-12-16 · 第二梯队 B1-PG04-A-R1（失败脱敏、启动清理异常链与全字段隔离）
- **失败报告脱敏句柄**：在 `tests/pg_test_support.py` 将 `PgTestCluster.password` 设为 `repr=False` 并新增 `PgTestDatabase`（`__repr__` 与 `__str__` 不输出明文口令，仅在真正建连点通过 `render_url()` 获取连接串，新增基于 `hmac.compare_digest` 的 `matches_url` / `matches_settings` / `matches_session`），更新 `tests/conftest.py`、`tests/test_cache.py` 与 `tests/test_pg_b1_pg04_a.py`，实测两组预期失败的默认 pytest 输出均未出现合成口令或明文连接串。
- **启动失败清理异常链与全字段配置隔离**：`PgTestCluster.start()` 在容器启动异常时校验 `cleanup()` 结果及自身异常，未核实或清理异常时抛出 `PgCleanupVerificationError` 并保留 `original_error`、`cleanup_error`、`report` 与 `__cause__`；`tests/conftest.py` 新增 `_collect_settings_env_names()` 动态推导 `Settings` / `TuningParameters` 全部字段与凭据环境变量并在导入前和 `hermetic_settings` 中按大小写无关清除（保留 Docker 与非配置环境变量及用例显式覆盖）；R1 全量回归 `511 passed, 2 skipped`（退出码 `0`，耗时 `735.89s`，日志存 `.pytest-runs/pg04_a_r1_full.log`），全仓 Ruff `All checks passed!`，宿主机零容器残留，详见 [B1-PG04-A 交付报告](docs/tier2_p0b_pg04_a_report.md#6-pg04-a-r1-集中返修记录2026-12-16)。

### 2026-12-16 · 第二梯队 B1-PG04-A（PostgreSQL 统一测试环境）
- **测试导入隔离与缺 Docker 失败门禁**：在 `tests/conftest.py` 顶部导入 `support_agent.db` / `main` 前即禁用 `.env`（`Settings.model_config["env_file"] = None`）、清除外部 `DATABASE_URL` 等环境变量并重置 `get_settings` 缓存；确保 `pytest --collect-only` 与纯单元测试不触发 Docker，而数据库测试在缺少 Docker 时明确失败，不静默跳过或回退 SQLite。
- **隔离 PG16 + pgvector 集群与真实迁移模板库**：新增 `tests/pg_test_support.py`（`PgTestCluster`）并接入共享夹具，每测试进程启动 1 个随机凭据/回环端口/唯一 `smartpv.test_run_id` 标签的 `pgvector/pgvector:pg16` 容器，基于 `template0` 运行真实 `upgrade_database(..., target="head")` 与 `inspect_schema` 校验初始化模板库（不使用 `create_all`），为每条用例克隆独立测试库并于结束/异常退出时核验删除库、容器及挂载清单匿名卷；新增 `tests/test_pg_b1_pg04_a.py` 覆盖配置隔离、HTTP 中文写入与独立会话回读、用例顺序无关隔离、异常清理及清理查询失败保留原始故障反例。
- **业务测试梳理与验证结果**：迁移共享 `db_session`/`client` 夹具测试至 PG16，保留并局部隔离历史 SQLite 备份、无时区时间戳与桌面兼容路径，修正 `tests/test_semantic.py` 向量桩维度为 `384` 以匹配真实 `vector(384)` 列，同步更新 `.github/workflows/ci.yml`、`README.md` 与 `docs/deployment.md`；定稿后全量 Python 回归 `503 passed, 2 skipped`（退出码 `0`，耗时 `746.56s`，日志存 `.pytest-runs/pg04_a_full.log`），全仓 Ruff `All checks passed!`（退出码 `0`），宿主机无残留测试容器，详见 [B1-PG04-A 交付报告](docs/tier2_p0b_pg04_a_report.md)。

## [1.20.0] - 2026-12-16

[PG03-R2 独立验收通过](docs/tier2_p0b_pg03_review_codex.md)。新增合成数据隔离恢复演练。容器核对标签，匿名卷按挂载名称核实。下方为历次交付记录，未切换默认后端。

### 2026-12-16 · 第二梯队 B1-PG03 最终局部补修（自定义类型防护与卷清单/标签核验）
- **目标库自定义类型与其他用户对象拦截**：在 `src/support_agent/pg_restore_drill.py` 新增 `_collect_database_user_objects`，将检测范围扩展至非系统 schema 下的 `pg_type`（排除行类型/自动数组类型/扩展依赖类型）以及自定义操作符、排序规则、转换、全文检索配置/词典/解析器/模板和发布，并以刚创建的 `template0` 空库 `restore_db` 建立基线对照；在真实 PG 容器验证 `public.drill_state` 枚举与 `public.drill_port` 域均在调用 `pg_restore` 前被拒绝，同时保留 `_drill_fault` 专属故障注入与真实事务回滚。
- **卷清单四态判定与 `run_id` 标签读回核验**：为 `PgDrillSession` 增加 `volume_inventory_state`（区分 `not_applicable` / `verified_empty` / `verified_list` / `query_failed`）、`container_label_verified`、`_inspect_container_volumes()` 与 `_verify_container_label()`，在 `docker rm -f -v` 前执行一次卷清单重查且拒绝删除标签不匹配的容器，确保 `inspect` 失败不再误报 `not_created` 与 `ok=true` 而是返回 `unverified` 与 `CLEANUP_UNVERIFIED`（并保留先发生业务失败的原始分类）；同步将 [B1-PG03 交付报告](docs/tier2_p0b_pg03_report.md) 中的本机 `file:///` 链接改为仓库相对路径并追加第 11 节验证记录。
- **最终模块验证与清理证据**：全仓 Ruff 退出码 `0`；PG03 全模块统一回归（含真实单命令 CLI 与 R1/R2 用例）`10 passed in 208.40s`（退出码 `0`，日志存 `.pytest-runs/pg03_r2_module.log`），宿主机无残留 `smartpv-b1pg03-` 容器，匿名卷核实见独立验收；按策略未重复执行 PG01、PG02、全量 `pytest` 与 Node 测试。

### 2026-12-16 · 第二梯队 B1-PG03-R1（PostgreSQL 演练合并返修）
- **[Codex R1 复验](docs/tier2_p0b_pg03_review_codex.md#r1-复验与剩余补修)**：原始反例修复，文档及入口检查通过。自定义类型未阻止恢复、卷清单查询失败仍可误报成功，PG03 待补修。下方为交付记录。
- **非空目标严格防护与清理可靠性**：在 `src/support_agent/pg_restore_drill.py` 新增 `inspect_database_user_objects`（拦截非 `public` schema 的表、纯函数、扩展及非演练库的事件触发器，严格按库登记允许 `_drill_fault`）；为临时容器引入 `run_id` 标签设置、`docker inspect` 追踪、`docker rm -f -v`、幂等清理（`cleaned`/`residual`/`unverified`/`not_created`）与安全子进程包装，清理结果直接门禁最终 `ok` 与退出码且不掩盖原有业务报错（标签读回核验于 2026-12-16 最终局部补修中补齐）。
- **文档快照比对、ORM 多消息统计与入口配置隔离**：在 `verify_restored_database` 补齐 `source_documents`（ID/文件名/`checksum`/UTC 微秒）与实体的微秒时间戳比对（文档、附件与时间篡改各自独立上报错误分类），在同会话扩展第 2 条消息并修复 `_verify_app_layer_readback` 对消息数的真实统计；`scripts/pg_restore_drill.py` 改为参数解析后延迟导入，并新增 `_ensure_orm_models_loaded()` 隔离无效 `.env` 与继承 `DATABASE_URL`；全仓 Ruff 退出码 `0`，PG03 模块全量 8 项测试（含单命令 CLI 与四组 R1 返修用例）全部通过（`8 passed in 108.77s`，日志存 `.pytest-runs/pg03_r1_module.log`），容器与标签过滤结果为空，详见 [B1-PG03 交付报告](docs/tier2_p0b_pg03_report.md)。

### 2026-12-16 · 第二梯队 B1-PG03（PostgreSQL 备份与隔离恢复演练）
- **[Codex 独立验收部分通过](docs/tier2_p0b_pg03_review_codex.md)**。正常恢复与中途回滚通过。非空目标判定、失败清理、文档快照比对及入口环境隔离需合并返修。下列为交付记录。
- **可复用演练模块与单命令入口**：新增 `src/support_agent/pg_restore_drill.py` 与 `scripts/pg_restore_drill.py`，自动管理一次性 `pgvector/pgvector:pg16` 容器（`smartpv-b1pg03-` 前缀、回环端口、不挂已有卷、不读 `.env`），串联 `scripts/migrate.py` 源库初始化、多用户/二进制/UTC 微秒/384 维向量造数、原生 `pg_dump -Fc`（记录长度与 SHA-256）、`pg_restore --single-transaction --exit-on-error --no-owner --no-privileges` 独立 `template0` 空库恢复，以及覆盖 18 张业务表+版本表、`check_schema.py`、SHA-256、矢量数值与 ORM 应用层回读的 8 项验证（输出脱敏，明示不恢复所有者与 ACL）。
- **防误操作与故障注入验证**：新增 `tests/test_pg_b1_pg03.py`，覆盖源库/非受管/非空目标写前拒绝、SHA-256 失配写前阻断、512 字节截断归档失败、私有 `_drill_fault` 事件触发器在完整归档建至第 5 表时触发单事务回滚归零并 `DROP DATABASE` 丢弃失败库，以及同行数下单字节附件篡改（`ATTACHMENT_HASH_MISMATCH`）和用户归属篡改（`OWNERSHIP_MISMATCH`）反例；修正脚本导入顺序使 `src/` 优先于 `.localdeps/`，无需手动配置 `PYTHONPATH` 即可直接执行。
- **验证与清理结果**：全仓 Ruff 退出码 `0`；PG03 模块回归 `4 passed in 79.17s`（日志存 `.pytest-runs/pg03_module.log`）；无手动 `PYTHONPATH` 单命令 `python scripts/pg_restore_drill.py --json` 退出码 `0`（`31280ms`，脱敏结果存 `.pytest-runs/pg03_cli_drill.json`）；容器零残留，复用 `b257c3b` 已验 PG01/PG02 结果，未运行无关全量或 Node 测试；同步更新 [部署说明](docs/deployment.md) 与 [B1-PG03 交付报告](docs/tier2_p0b_pg03_report.md)。

## [1.19.1] - 2026-12-16

[PG02 最终验收通过](docs/tier2_p0b_pg02_final_review_codex.md)。修复 PostgreSQL 额外唯一限制、部分索引和服务端默认值漏检，减少诊断输出与 pytest 失败报告中的敏感内容回显。下列返修过程按时间倒序保留。默认后端与历史数据库未切换。[PG03](docs/tier2_p0b_pg03.md) 已完成隔离可行性验证，尚未交付工具。

### 2026-12-16 · 第二梯队 B1-PG02 收尾测试侧局部补修（阻塞项 B）
- **真实调用路径先验泄漏与脱敏助手统一加固**：在 `tests/test_pg_b1_pg01.py` 与 `tests/test_pg_b1_pg02.py` 新增 `__tracebackhide__ = True` 的 `_assert_exit_code`（保留 `check_schema.py` 严格退出码 `1` 校验）、`_parse_json_stdout`（脱离 `except` 块调用 `pytest.fail` 防止回显 `JSONDecodeError` 原文）及 `_assert_output_contains`，消除全部裸 `.returncode`、`json.loads(...)` 与原文拼接断言，统一改为先调用 `_assert_no_secret_leak` 再校验退出状态与解析结果。
- **真实入口故障注入验证与回归**：在 `tests/test_pg_b1_pg02.py` 新增 `test_b1_pg02_finish_b_real_callsites_redacted_on_failure`（以无 Docker pytest 插件覆盖 PG01/PG02 实际调用点的 `stdout`/`stderr` 泄漏、退出码失败、严格 `1` 失配及非法 JSON），并扩充 `finish_b` 覆盖 `SUBPROCESS_OUTPUT_MISSING`；全仓 Ruff 退出码 `0`，PG01 + PG02 统一回归 `15 passed in 209.78s`（日志存 `.pytest-runs/pg02_finish_b_patch.log`），容器零残留，复用未改动的 `tests/test_migrations.py` 结果（`8 passed, 1 skipped`），未执行全量 `pytest` 与 Node 测试；详见 [B1-PG02 收尾交付报告](docs/tier2_p0b_pg02_finish_report.md)。

### 2026-12-16 · 第二梯队 B1-PG02 收尾（诊断脱敏与部分唯一索引检测）
- [Codex 独立验收](docs/tier2_p0b_pg02_finish_review_codex.md)通过默认值脱敏与部分索引检查。测试助手本身通过，实际调用处在退出码异常时仍可能回显子进程输出。沿用本卡补修测试诊断，暂不关闭 PG02。
- **默认值与测试失败输出脱敏**：在 `src/support_agent/migrations_support.py` 中移除服务端默认值差异消息里的默认表达式原文，仅保留表、列与差异类型；在 `tests/test_pg_b1_pg01.py` 与 `tests/test_pg_b1_pg02.py` 中以 `__tracebackhide__ = True` + `pytest.fail` 固定分类提示加固 `_assert_no_secret_leak` 与子进程退出检查（`_assert_exit_zero` / `_assert_exit_nonzero`），防止 pytest 断言重写及失败路径回显凭据或敏感标记。
- **PostgreSQL 部分唯一索引语义检测**：在 `src/support_agent/migrations_support.py` 新增 `_actual_index_has_filter` 与 `_expected_index_has_filter`，利用 Inspector `dialect_options` 检出同名同列但带有未声明 `WHERE` 过滤条件的索引漂移（不输出谓词原文常量），保留 PG02-R1 索引识别与表级唯一约束去重；在 `tests/test_pg_b1_pg02.py` 完成同名停用账号写入弱化对照、启动与迁移/旧库纳管阻断验证。
- **模块级回归结果**：全仓 Ruff 退出码 `0`；PG01 + PG02/R1/收尾 + `tests/test_migrations.py` 统一模块级回归 `22 passed, 1 skipped`（退出码 `0`），完整日志存 `.pytest-runs/pg02_finish_module.log`，容器零残留（本轮按模块级策略未执行全量 `pytest` 与 Node 前端测试）；详见 [B1-PG02 收尾交付报告](docs/tier2_p0b_pg02_finish_report.md)。

### 2026-12-16 · 第二梯队 B1-PG02-R1（按数据库方言识别额外唯一索引）
- [Codex 独立复验通过](docs/tier2_p0b_pg02_r1_review_codex.md)。第三个名称对照验证结构检查、启动与旧库纳管均能正确阻断。下一批合并[诊断脱敏与部分索引检查](docs/tier2_p0b_pg02_finish.md)，PG02 尚未整体验收。
- **方言与约束归属修复**：在 `src/support_agent/migrations_support.py` 新增 `_is_constraint_backing_index`，仅对 `duplicates_constraint`、`unique` 且属于实际表级约束名，或 `dialect == "sqlite"` 下的 `sqlite_autoindex_*` 予以豁免；修复 PostgreSQL 上名为 `sqlite_autoindex_probe` 的独立唯一索引漏检问题，同时保留表级唯一约束支撑索引去重。
- **同构对照与模块级回归**：在 `tests/test_pg_b1_pg02.py` 新增 `unexpected` 与 `sqlite_autoindex_probe` 参数化对照及 head/无版本旧库、`pilot`/`production` 启动阻断验证；模块级回归（PG01 + PG02 + 迁移启动）`19 passed, 1 skipped`（退出码 `0`），完整日志存 `.pytest-runs/pg02_r1_module.log`，复用定稿后全仓 Ruff `All checks passed!`（本轮未执行全量 `pytest` 与 Node 前端测试）；详见 [B1-PG02-R1 交付报告](docs/tier2_p0b_pg02_r1_report.md)。

### 2026-12-16 · 第二梯队 B1-PG02（拒绝结构异常的 PostgreSQL 库）
- **[Codex 独立验收](docs/tier2_p0b_pg02_review_codex.md)部分通过**。既有专项通过，额外复现 PostgreSQL 唯一索引漏检、异常旧库仍可纳管和默认值原文回显。先做 [PG02-R1](docs/tier2_p0b_pg02_r1.md)，再处理脱敏。另记录同名部分索引替换漏检。以下为 Gemini 交付记录。
- **结构漂移检测补全**：在 `src/support_agent/migrations_support.py` 中新增多余独立索引/唯一索引差集检出（过滤 PG 唯一约束 backing index 与 SQLite autoindex 避免重复报错）、`UniqueConstraint` 双向数量与命名比对（支持在已有唯一约束同列上追加约束的检出），以及仅面向数据库 `server_default` 的 `_normalize_server_default` 核对（严格区分 ORM Python 侧 `default`）。
- **一次性真实 PG16 TDD 验证**：新增 `tests/test_pg_b1_pg02.py`（`smartpv-b1pg02-` 前缀随机凭据容器，不继承 `.env` 且零残留），逐行为验证干净库允许同用户创建两条会话、额外唯一索引 `unexpected` 拒绝、额外唯一约束不重复报索引错误、`server_default` 区分 Python `default`、head 与无版本旧库拒绝 `migrate.py` / `--stamp-legacy-if-match` 并完整保留已有数据/版本/漂移对象，以及相同 `pilot`/`production` 配置下正向启动对照与漂移拒绝（输出脱敏）；`tests/test_migrations.py` 补充 `test_normalize_server_default_variants`。
- **回归结果**：全仓 Ruff 退出码 `0`；PG01 + PG02 + 迁移专项 `16 passed, 1 skipped`；全量隔离 pytest `473 passed, 2 skipped`；本机环境缺少 `node` 未重跑前端测试（本卡未改 JS）；详见 [B1-PG02 交付报告](docs/tier2_p0b_pg02_report.md)。

## [1.19.0] - 2026-12-16

开发分支版本，包含流式会话、检索与任务评测、Alembic 基线和一次性 PostgreSQL 集成测试。下列阶段记录保留交付当时的状态。当前结论以 [PG01 独立复验](docs/tier2_p0b_pg01_review_codex.md) 为准。PG01 通过，B1 仍在进行。默认数据库尚未切换，不包含生产迁移或上线。

- 修正 README 的任务评测参数与迁移检查命令、部署手册的建表和恢复说明。修复测试导入分组，忽略本地真实业务题集。

### 2026-12-15 · 第二梯队 B1-PG01（真实隔离 PostgreSQL 16 + pgvector 空库迁移与试点启动验证）
- **一次性容器集成测试**：新增 `tests/test_pg_b1_pg01.py`，使用 `pgvector/pgvector:pg16`（`sha256:ccc6e83d...`、`PostgreSQL 16.15`、`vector 0.8.6`）一次性随机凭据容器，不继承 `.env`/`DATABASE_URL`/`TEST_POSTGRES_URL` 且不挂载卷与 `init.sql`。
- **实测验证范围**：在隔离空库下验证未迁移拒绝 `pilot` 启动（零业务表）、`scripts/migrate.py` 建齐 18 张表与 `vector(384)` / 15 个外键（含 2 处 `ON DELETE CASCADE`）/ 唯一约束 / 18 个 `ix_*` 索引 / `TIMESTAMPTZ`、`scripts/check_schema.py --json` 返回 `ok=true`、`pilot` 启动读写合成会话、重复升级幂等、`alembic_version` 篡改阻断 `pilot`/`production` 启动、最小运行角色权限边界（禁止 DDL）、输出不含连接串/密码及容器零残留。
- **回归结果**：Ruff 退出码 `0`；PG01 + 迁移专项 `10 passed, 1 skipped`；全量隔离 pytest `467 passed, 2 skipped`；详见 [B1-PG01 交付报告](docs/tier2_p0b_pg01_report.md)。

### 2026-12-15 · 第二梯队 P0-B1（Alembic 迁移基线与 T11 数值精确评分修复）
- **[Codex 独立验收](docs/tier2_p0b_b1_review_codex.md)未通过**。464 通过、2 跳过，覆盖率 83.11%。另复现 WAL 备份漏行、无备份纳管、额外唯一索引和默认值漏检、异常单位后缀误判。下列为交付记录，恢复保证仅在已测场景成立。暂停 B2。用户随后决定全环境统一 PostgreSQL，取消 SQLite 返修，下一步为 [B1-PG01](docs/tier2_p0b_pg01.md)。尚未切换数据库。
- **T11 结构化数值与单位评分修复**：`src/support_agent/services/task_evaluation.py`（`p0a-task-1.3`）与 `tests/fixtures/tier2_task_eval.json` 为 `T11` 计算步骤新增 `expected_calculation`（`tool="calculator"`、`Decimal` 数值、`unit="kVA"`、`tolerance="0"`），强制从明确计算结果片段提取完整数值与单位后比对并绑定到对应 `calculator` 步骤；`tests/test_task_evaluation.py` 补齐 8/80/9 台、错误单位与缺失计算步骤的门禁反例。
- **Alembic 基线与 0001 初始迁移冻结**：在 `pyproject.toml` 引入 `alembic>=1.14,<2`，新增 `alembic.ini`、`migrations/env.py`、`migrations/script.py.mako` 与冻结自 `src/support_agent/models.py` 全部 18 张表的 `migrations/versions/0001_initial_schema.py`（PostgreSQL 启用 `pgvector` 与 `Vector(dim)`，SQLite 使用 `JSON`）。
- **结构一致性校验、旧库安全升级与启动解耦**：新增 `src/support_agent/migrations_support.py`、`scripts/migrate.py` 与 `scripts/check_schema.py`；修改 `src/support_agent/config.py`（新增 `auto_create_schema`）与 `src/support_agent/main.py`，在 `production`/`pilot` 或 `auto_create_schema=False` 启动时只校验迁移版本与结构一致性而不自动建表；在 `tests/test_migrations.py` 完成临时 SQLite 空库升级、重复升级、离线 PG/SQLite SQL 生成、旧库匹配纳管与二进制保真、漂移拒绝 stamp、备份失败自动恢复与 CLI 正反例验证（`TEST_POSTGRES_URL` 未配置时显式跳过真实 PostgreSQL 测试）。

### 2026-12-15 · P0-A 第二次返修复验（可进入 P0-B 开发）

- 跨场景错配在输入与执行两层均被拒绝。Python 456 通过、1 跳过，前端 8/8。当前任务子集 4/4，全量 4/12。T11 仍会将 13200 kVA 误判为匹配 1320 kVA，列入 B1 交付前回归。详见[复验及交接](docs/tier2_p0a_final_review_codex.md)。

### 2026-12-15 · 第二梯队 P0-A 断言适用性补充返修
- **场景契约与运行期证据校验**：`src/support_agent/services/task_evaluation.py`（`p0a-task-1.2`）按场景声明 `SCENARIO_CONTRACTS`（动作白名单/顺序、专属 `expected_outcome` 键、适用 `key_assertions` 及工具/计算前置条件），在 `validate_task_suite` 与 `_run_implemented_task` 双重拦截跨场景错配断言与动作；消除 `revoke_ok`、`all_tools_ok` 与 `calculation_accurate` 的空集合/默认真值，要求真实授权撤权观测、真实工具成功调用及 `calculator` 执行结果证据。
- **正反例回归**：`tests/test_task_evaluation.py` 新增 T12 混入撤权/工具/计算断言与非法 `revoke_and_chat` 动作的 Schema、运行期及 CLI 非零退出反例测试，同时保持 `T10` 为 `not_implemented`（已实现 4/4，全量 4/12）。

### 2026-12-15 · P0-A 返修复验（部分通过）

- Python 455 通过、1 跳过，前端 8/8。T10 完整纠错改列未实现，已实现任务 4/4，全量 4/12。跨场景动作与断言仍可能误判通过，见[返修复验](docs/tier2_p0a_fix_review_codex.md)。

### 2026-12-15 · 第二梯队 P0-A 验收返修（评测隔离、严格校验与真实通过率校准）
- **请求级工具审计与历史失败处理**：`src/support_agent/services/agent.py` 在 `agent_loop_tool_calls` 审计记录中写入 `message_id`；`src/support_agent/services/benchmark.py`（`p0a-1.1`）在 `application_e2e` 按请求增量审计与 `message_id` 隔离提取本轮工具，区分 `actual_tools` 与 `succeeded_tools`（失败工具不再算成功），历史回放失败立即返回 `status="error"` 与 `history_error_step`，区分 `policy_failed` 与 `knowledge_no_citation` 原因码并提供 `counts`（分母）与 `passed_counts`（分子）。
- **合成基准补齐技能/工具分母与报告脱敏**：`tests/fixtures/tier1_synthetic_benchmark.json` 新增 `synthetic_troubleshooting` 排障样例及 `expected_tool` 预期，使合成门禁具备非零 `skill_ok` 与 `tool_ok` 分母；`scripts/run_acceptance.py` 裁剪共享报告 `tuning` 中的 `base_file` / `config_file` / `experiment_file` 宿主路径，并在隔离模式显式清空继承的远程/本地模型、Redis 与 OTLP 配置。
- **任务级评测严格化与真实口径校准**：`src/support_agent/services/task_evaluation.py`（`p0a-task-1.1`）升级为准备+执行全周期 `httpx.AsyncClient.send` / `httpx.Client.send` 拦截、固定库名 `task_eval.db`、逐步骤 `forbidden` 检查、`validate_task_suite` 拒绝未知 `expected_outcome`/`key_assertions`、强制校验顶层输出 `privacy_scope` 与全部 `key_assertions` 及 `T11` 分步结果；同时基于实证消融将依赖否定纠错过滤的 `T10` 诚实标为 `not_implemented`（当前真实任务口径为已实现 `4/4`、全量 `4/12`）。

### 2026-12-14 · P0-A 独立验收（部分通过）

- Python 450 项通过、1 项跳过，前端 8/8。现有规则下已实现子集 5/5，全量 5/12。额外反例发现历史工具串轮、首轮禁项漏检、未执行的断言仍能通过。待修复后再评估 P0-B，详见[独立验收及返修清单](docs/tier2_p0a_review_codex.md)。

### 2026-12-14 · 第二梯队 P0-A（三模式评测、12 项任务门禁与版本边界盘点）
- **评测三模式与脱敏报告**：在 `src/support_agent/services/benchmark.py` 与 `scripts/run_acceptance.py` 中拆分 `retrieval_only`、`offline_agent` 与 `application_e2e` 三种评测模式（阻止 `--mode application_e2e --live-library` 混用），输出版本元数据 `EVALUATOR_VERSION = "p0a-1.0"`、原始计数分母/分子 `counts` 及零分母 `None` 表示，并去除共享报告中的原始问题、文件名与工具参数等明细。
- **12 项多步任务级评测与 CLI 门禁**：新增 `tests/fixtures/tier2_task_eval.json`（`T01`–`T12`，已实现 5 项、显式标记 `not_implemented` 7 项）及 `src/support_agent/services/task_evaluation.py`，在 `scripts/run_acceptance.py` 新增 `--task-eval`、`--min-task-success-rate` 与 `--implemented-only-gate`，运行期拦截外网 HTTP 请求并分别统计全量与已实现子集成功率。
- **历史差异归因与 Windows UTF-8 一致性**：在 `docs/tier1_validation.md`、`docs/tier2_evaluation.md` 与 `docs/tier2_p0a_report.md` 中严格保留原 11 道差异题“待获准真实库核验”状态；在 `scripts/run_acceptance.py` 与 `tests/test_optimization_benchmark_gate.py` 固定 UTF-8 标准流/子进程配置，消除 Windows 下 `PytestUnhandledThreadExceptionWarning`。
- **版本边界与未提交盘点**：盘点 `snapshot/gemini-2026-12-11`（`HEAD aaa4ea8`）以来全部未提交变更，并在 `docs/tier2_p0a_report.md` 给出按功能分类的 Git 候选提交分组及敏感/本地文件排除清单（未执行提交与推送）。

### 2026-12-14 · 现有系统优化验收通过

- 主入口与 LangGraph 统一工单意图判断，修正前端测试替身，合成检索基准新增主题 ID 评分并保留文件名对照。
- Python 446 通过、1 跳过，前端 8/8。统一 Windows 编码后严格复跑 12/12。合成 6 题各重复 5 次，主题评分 30/30，旧规则 20/30。仅表示评分口径变化。详见[最终复验及 P0-A 建议](docs/optimization_final_review_codex.md)。

### 2026-12-14 · 第一轮优化返修复验（部分通过）

- 未注册操作不再签发工单确认。修复旧点表方向兼容，新增技能与工具阈值及安全用例错配检查，补充管理接口撤权和停用回归。
- Python 444 项通过、1 项跳过，前端 7/8 通过。规则模型仍误拦工单背景排障，前端模拟元素和合成检索 Q5 评分待修正。此前性能数字仅作历史记录。详见[返修复验](docs/optimization_fix_review_codex.md)。

### 2026-12-14 · 第一轮系统优化（部分通过，待返修）

- **技能路由与评测**　让排障技能判定结果随请求传递，移除根据回答文案反推技能的逻辑。保留原有 `route_ok`，分开记录回答来源、技能和工具匹配情况。合成案例已验证入口差异得到改善，原 68 题中的 5 道排障题尚未复测。
- **点表制作**　通过 `next_action` 和 `action_params.direction` 传递南北向选择，支持普通响应、流式终态及会话回放。方向未指定或有冲突时由用户选择。
- **工单下线**　调整本地模型的工单创建分支，引导用户前往企业 App，保留旧接口的 HTTP 410 响应和历史记录。
- **检索性能**　复用文档片段的分词与词频统计，增加检索耗时记录。在 82 份合成文档、246 个片段的对照中，检索结果缓存未命中时 P95 从 139.57 ms 降至 70.68 ms，命中时从 6.43 ms 升至 7.48 ms。Recall@3 和 Top-1 均保持 66.67%。本轮未复测真实知识库。
- **独立验收**　Python 全量测试 436 项通过、1 项跳过，前端 6/8 通过。待修复旧消息方向兼容、前端表单测试、工单关键词误拦截及其他操作误签为工单的问题，并补齐技能与工具的强制验收和缓存失效验证。详见[优化报告](docs/optimization_report.md)和[独立验收清单](docs/optimization_review_codex.md)。

### 此前未发布的改动

- **`oam_pack` 业务 Skill 化、正式包门槛与隐私旁路修复**：将数采 E 改包注册为受控业务 Skill（[business_skills/oam_pack](src/support_agent/business_skills/oam_pack/SKILL.md)）；去除 OAM 改包路径上的远程 DeepSeek 旁路，仅在本地就绪且目标底包归属确认、核心控点零缺项时允许导出「OAM 正式还原包」，存在非控制类缺项须经确认后输出带标记的「OAM 联调包」，无底包或纯点位移植导出「点表 ZIP」（[oam_pack.py](src/support_agent/services/oam_pack.py)、[main.py](src/support_agent/main.py)、[static/index.html](static/index.html)）。
- **DeepSeek 思考模式与路由/工具链全面修复（经 68 题真实 E2E 实测）**：
  - 在 [llm.py](src/support_agent/services/llm.py) 为非 `reasoner` 的 DeepSeek `knowledge`/`general`/`quiz` 请求补全 `thinking={"type": "disabled"}`，消除 512 token 耗尽于思考链导致的空串回退与正文截断；
  - 收窄 `oam_pack` 与 `point_table` 文本触发条件（[business_skills.py](src/support_agent/services/business_skills.py)），不再误拦排障、原理影响及工具清单类提问；
  - 优化 [retrieval_quality.py](src/support_agent/services/retrieval_quality.py) 领域护栏与同义扩展，解决数采 E 查询误串《用能托管》手册及短问/离线还原召回不足的问题；
  - 完善多机型容量/视在功率算式解析（[engineering_intents.py](src/support_agent/services/engineering_intents.py)）、无本地模型时的非敏感通用问答外发兜底与光伏降级域隔离（[agent.py](src/support_agent/services/agent.py)）、`app_answer` 隐私控制自解释（[general_questions.py](src/support_agent/services/general_questions.py)）及提示词注入词判定防误杀（[security.py](src/support_agent/services/security.py)）。

## [1.18.0] - 2026-12-11

- **数采 E（SmartLogger E）对话式配置包生成与多轮增量微调**：新增纯 Python 多厂家点表编译器（[oam_models.py](src/support_agent/services/oam_models.py)）与改包流水线（[oam_pack.py](src/support_agent/services/oam_pack.py)）；支持在主聊天框直接上传 `OAM_backup_*.tar.gz` 底包、南向设备清单（文字/截图 RapidOCR/Excel）、多厂家点表 `.xlsx` 与北向调度点表 `.xlsx`/`.csv`，联动更新南向 XML、北向 `sgcc.yaml` / `sgcc_trd.yaml`、`YC_Synthetic.csv` / `YX_Synthetic.csv` 与 `algo_yaml`（`XN.yaml` / `XN-algo.yaml` 可写遥调点约束），完整保留证书/软链接并回读校验，聊天内返回按账号隔离的 `.tar.gz` 下载卡片与跨轮增量修改，拦截压缩包路径穿越。
- **AutoDL 试点隐私分流与逐文档账号授权**：实现 DeepSeek（明确公开独立问题）与本地 Qwen（内部资料、附件与私有上下文）自动分流；支持管理员逐文档授予/撤销普通账号检索权限，撤权后同步校验缓存、刷题、历史与重试链路；支持邀请码注册与可控凭据目录加载。
- **P0 生产治理与可观测性加固**：按 `development` / `pilot` / `production` 隔离凭据目录与权限校验；增加单轮共享 token 预算、模型与任务独立熔断及并发准入控制（[model_limits.py](src/support_agent/services/model_limits.py)、[admission.py](src/support_agent/services/admission.py)）；补充 Linux 非 root 只读发布脚本（`scripts/serve_unprivileged.sh`）并在托管/ACL 环境屏蔽模拟设备工具；新增服务端请求追踪 trace、脱敏审计及部署冒烟与合成压测工具（`scripts/deployment_smoke.py`、`scripts/synthetic_pilot.py`、`scripts/pilot_load.js`）。

## [1.17.1] - 2026-10-21

- 将人工对照确认的规则接入点表上传、预览与导出：Modbus/104各自关联后合并，ID使用不重复流水号，104采集周期留空，偏移量和增益保留来源值。
- 点表界面统一为上传一份数据文件，按南向/北向固定模板填充；协议从文件内容识别，无需选择来源类型或另外上传模板。
- 字典按本机DictModel.csv的设备范围、归一化名称及信号类型明确匹配，无对应和歧义项留空。
- 支持重新上传带设备字段的合并CSV核对和导出；合并预览区分协议并禁用104不适用的Modbus字段。

## [1.17.0] - 2026-10-21

- 点表制作新增 Excel（XLSX/XLSM）和 CSV 来源解析，保留 Word/PDF；按既有南向24列、北向4列固定格式填充，不将来源表头直接当作输出模板。
- 读取设备与信息点多个工作表；Modbus按设备展开，104按业务编号关联，分别校验协议地址和寄存器规则，不混用南向协议。
- 保留来源增益、偏移量、持久化和BIT位；设备信息、缺失字段、点位与字典编码均可在界面补充修改。
- 支持同时上传多份南向来源，分别关联设备后将Modbus和104合并到一份CSV，统一流水号；104采集周期留空。字典编码改为按本机DictModel.csv的设备范围与归一化名称明确匹配，缺项和歧义留空。
- 新增黑白Excel核对版及说明页；身份冲突或缺项时允许下载待确认核对版，阻止不合格CSV导出。下载文件和来源资料仅留在本机。

## [1.16.1] - 2026-10-16

- 修复 SQLite 读取后丢失 UTC 时区、导致历史会话时间少显示 8 小时的问题；接口返回明确的 UTC 标记，客户端统一显示北京时间。
- 兼容旧接口的无时区时间，避免重复转换；审计与备份时间同步统一。原始数据库记录和历史排序保持不变。

## [1.16.0] - 2026-10-15

- 将切块、混合检索及身份加权、证据预算、历史上下文、向量编码、生成和刷题参数集中到 `config/agent.toml`，增加类型、范围与关联校验。
- 新增实验覆盖与安全参数快照；验收、检索评估和切块实验结果记录有效参数及数据集校验和。
- 兼容旧环境变量并提供可回滚的 `.env` 参数迁移；检索缓存和向量实例缓存区分配置。
- Windows 安装升级保留本地调参文件，wheel 与 Docker 同步携带默认配置。数值沿用当前基线，不宣称已完成最优参数搜索。

## [1.15.5] - 2026-10-15

- 回答使用加粗小标题，提示模型不输出井号前缀；历史中的标准、无空格和加粗包裹的井号标题统一转为深色小标题。
- 入口页面禁用缓存，桌面加载地址附版本号，避免更新后仍使用旧的回答渲染代码。

## [1.15.4] - 2026-10-15

- 问答、工具结果、学习题目讲解与历史回答统一排版：深色加粗小标题，较浅深灰正文，统一段落和列表间距。
- 识别旧回答中的“结论：”“处理步骤：”等纯文本标签；支持 Markdown 小标题、列表、表格及代码块，内容统一转义。
- 回答提示词补充分段与标题约定，短回答不强行增加章节。

## [1.15.3] - 2026-10-15

- 冷路径测试定位到 SQLAlchemy 可选原生扩展在 Windows 模块加载器等待；源码桌面入口与安装包统一使用库自带的 Python 实现，不修改第三方依赖文件。
- 新增启动阶段日志、慢导入堆栈及耗时记录；启动超时会通知子服务退出，避免报错后服务仍在后台启动。
- 窗口显示后再激活，跳过上一次启动遗留的激活请求，避免触发界面未就绪的 20 秒等待。

## [1.15.2] - 2026-10-15

- 新增青绿色太阳与光伏板图标，统一桌面快捷方式、客户端窗口、任务栏及网页图标。
- 桌面入口改用带图标的 Windows 快捷方式，原启动脚本备份到项目内，桌面保留一个入口。

## [1.15.1] - 2026-10-15

- 桌面先显示加载页，再在后台初始化数据库与本机服务，显示等待时间；初始化失败保留错误页与日志。
- 本机服务改为独立子进程，避免与 Windows 界面运行时共用依赖加载环境；关闭客户端时通知服务正常退出，主进程意外退出时服务自动停止。
- 重复双击桌面启动项时恢复并激活现有窗口，不再仅弹出“已打开”提示；启动与页面加载增加进度日志。
- 首次显示窗口时显式恢复并激活，避免继承启动脚本的隐藏窗口标志后只在后台运行。
- 启动失败日志改为追加，保留前一次诊断信息。
- 桌面日志始终写入独立文件，避免批处理退出后遗留的控制台句柄影响后台启动。

## [1.15.0] - 2026-10-10

- 统一发送增加持久化请求去重、同会话并发保护和处理超时；网络重试复用请求标识，结果不确定时先核对历史。
- 桌面客户端增加单实例锁、服务身份校验和自有服务异常退出重启（最多三次）；安装版独立保存用户数据。
- 服务启动后自动备份，默认每 24 小时一次、保留七份自动备份；手动备份保留。管理中心提供隔离目录恢复校验。
- 增加 12 个合成案例的离线回答验收、规则评分和 CI 检查，支持另行授权后执行在线对照。
- 增加包含 Python 与依赖的 Windows 离线安装包构建工具；升级先备份并校验新版本，回退仅切换程序，保留用户数据。
- 补充中文提示词注入识别。安装包不包含本地账号、内部资料、聊天记录和 API 密钥。

## [1.14.1] - 2026-10-09

- 点击发送立即清空输入文字和图片；失败消息提供恢复重试入口，不占用新输入框，不覆盖新草稿。
- 图片无法可靠提取问题但用户已填写描述时，按描述继续处理，并说明截图状态未确认，不外发无法识别的聊天名字或界面文字。

## [1.14.0] - 2026-10-09

- 新增独立 Windows WebView2 桌面客户端，保留本机数据库与登录权限；桌面启动项改用客户端。
- 修复管理中心、用户管理和密码页挤占聊天区，改为固定遮罩窗口。
- 新建会话立即写入数据库并显示到历史列表，支持切换与重开。
- 平台截图保留按位置提取的数值行；历史图片追问可从本会话原图重新识别。
- 平台问题检索补充实时数据、指标关联与点位核查；区分资料事实和通用只读排查，未定位根因仍提供下一步。

## [1.13.0] - 2026-10-09

- 新增本机Modbus RTU/TCP单帧解析和寄存器解码工具，接入普通聊天、参数表单、会话保存和审计，不连接或写入设备。
- 增加CRC/长度/异常码、字节序/字序、符号位、浮点及乘数偏移检查；未知字序列候选，倍率含义不明确时追问。
- 新增两份可加载业务Skill：点表制作串起已有上传解析、手填、校验和下载流程；现场排查规范加入模型系统提示并结合本会话实际检查反馈。
- 长对话保留当前问题起点，明确换问题时切换上下文。

## [1.12.0] - 2026-10-08

- 新增本机故障检索术语补充、型号容错及厂家/型号/故障主题排序；未知完整型号允许通用资料核查，但明确提示适用性限制。
- 候选片段保留多次检索最高分并消除重复正文；最多选4个片段，单来源最多2个，总资料预算6000字符，回答引用与实际传入片段一致。
- 新增7条固定资料检索验收用例及只读评测脚本；不调用模型或联网，不把检索通过率当作答案准确率。

## [1.11.4] - 2026-10-08

- 取消服务记录与案例、案例审核的前端入口及交互，文件数据核对改为直接入口。
- 使用回答下方有帮助/不准确收集反馈；历史数据保留，反馈不自动发布为知识库解决方案。

## [1.11.3] - 2026-10-08

- 修复窄窗口历史栏不可见；左侧按问题标题展示记录，手机提供历史对话展开入口。
- 连续追问结合当前会话用户描述、检查反馈及此前建议检索和作答，区分实际结果与未执行建议；新建对话不带旧上下文。
- 取消独立开始排查及获取下一步入口；直接在聊天追问，服务工作台保留记录、导出、案例审核和文件核对。

## [1.11.2] - 2026-10-08

- 页面启动/登录后按账号恢复上次打开的对话；新建空白会话和账号切换分别处理，历史列表显示问题标题并支持加载更早记录。
- 新上传图片随用户消息存入本机数据库，历史会话可重新查看，图片访问沿用账号归属及admin权限。此前未保存原图的历史消息仍保留识别文字与回答。

## [1.11.1] - 2026-10-08

- 粘贴与上传图片改为暂存，可连续添加、预览和移除；点击发送后与文字一起提交，失败保留草稿。
- 统一输入接口支持最多6张图片，逐张本机识图整理后合并为一次联合问答；保留旧单图接口兼容，禁止逐图自动发送。

## [1.11.0] - 2026-10-08

- 按实际业务取消工单入口、模型创建工具与工单草稿导出；旧创建接口返回410，历史数据保留。

- 新增服务工作台：连续排查记录、检查反馈、下一步建议、人员确认解决，数据保存到数据库。
- 已解决案例可提交 admin 审核；批准后入隐私资料库并更新检索缓存，未审核/被拒案例不参与检索。
- 新增本机CSV/XLSX数据核对：指定工作表及字段，检查缺失、多余、重复、数值、单位与倍率，注明来源与数据时间。
- 新增客户回复、服务报告Markdown导出，区分现场已验证结论与模型建议。
- 点表生成前增加逐行校验，阻止重复/重叠地址、寄存器宽度和数据类型错误，提示控制点与现场确认项。

## [1.10.4] - 2026-10-08

- 微信聊天截图先在本机提取客户问题和现场补充信息，去除识别出的昵称、@称呼及无关界面文字，再进入检索和回答。原始 OCR 仅保留在识别结果中供核对。
- 无法可靠提取问题的聊天截图要求补充文字，不直接将整段识别结果送入问答。

## [1.10.3] - 2026-10-08

- 现场截图在检索前提取客户诉求、设备型号、通信地址和约束，分离界面/铭牌背景；原始识别文字与会话输入保留。表格数值只作为待核对的补充信息，不用于拼接确定的测点映射。
- 修复铭牌 `44/44/44/44`、日期等参数误触发计算流程；计算工具与语料范围判断统一使用计算意图规则。
- 为问答资料标注失败/未解决状态；本地摘要排除失败记录，生成回答过滤将已知无效操作当作建议的情况。
- 数据不刷新且缺少依据时，提示补充采集时间、本机读数、采集器状态与通信方式。

## [1.10.1] - 2026-10-08

- 重写 GitHub 主页介绍，按业务功能、本机安装、资料处理和当前使用边界组织内容，移除首页过时指标和个人资料路径。
- 补齐首次安装的 admin 初始化步骤，明确普通/隐私资料问答均可能外发、工具上下文与公开搜索的实际范围。
- 修正示例配置中的旧本地模型说明及软件成熟度标记；本版本不改变业务行为。

## [1.10.0] - 2026-10-08

- 新增管理员管理中心：运行概况、资料版本与分库管理、资料停用/启用、分页操作记录和备份下载；user 无管理权限。
- 停用资料从后续检索、缓存和刷题资料中排除；新上传原件按校验值留存在本地资料库，历史会话引用保留。
- 统一输入中的刷题结果保存为会话消息，可继续提问和反馈；普通现场消息不再被 Agent 内部宽泛的选项规则重新误分到刷题。
- 新增在线 SQLite 一致性备份、文件校验和恢复到新目录的工具；恢复库撤销旧登录会话。
- 增加数据库就绪探测、轮转运行日志、正式环境认证与密钥配置检查、持久化运行目录和独立客户端环境准备工具。

## [1.9.0] - 2026-09-30

- 文字与图片改走统一输入入口。上传或粘贴截图后先在本机识别文字，再按内容判断为学习题目或现场问题；客户消息截图不再直接进入刷题接口。
- 图片识别结果可展开核对并修改后重新提问；文字题目也可使用现有刷题讲解，原有 `/chat` 与 `/quiz/analyze` 接口继续兼容。
- 更新桌面启动脚本到当前项目与本地依赖路径，启动时立即显示等待提示；修复旧入口仍指向已移走项目的问题。

## [1.8.1] - 2026-09-30

- 点表制作改为选南向或北向后上传设备协议 Word/PDF，在本机解析候选点位，预览、补充现场字段和逐点核对后导出 CSV。
- 不再把旧智能空开案例当作通用固定模板；北向点号必须另行填写，设备协议中的 Modbus 地址不会自动套用为北向点号。
- 支持文字版 PDF、Word 表格和部分旧 `.doc` 协议；扫描件及无法识别的版式明确提示人工处理。

## [1.8.0] - 2026-09-30

- 点“点表制作”可从本机资料库选择智能空开南向 27 点或北向实验室 19 点模板；南向模板提示填写现场通道、设备身份、从站地址与电站编号，完成后下载 CSV。
- 南向模板保留旧案例按协议核对的 24 列点位结构，清除旧现场的通道、序列号等值；生成时校验表头、地址与关键协议列，不猜造缺失点位。旧实验中的累计电量仍需现场对点。
- 点表模板只保留在本机被 Git 忽略的 `knowledge_base/点表规则`，生成接口需要登录，输出不在服务端保存。

## [1.7.1] - 2026-09-30

- 修复管理 user 账号弹窗中创建按钮占满整行、将登录名输入框挤成竖排的问题；窄屏时表单改为上下排列。

## [1.7.0] - 2026-09-30

- admin 可在页面创建 user 账号、停用/启用账号及重置密码；初始密码只显示一次，停用或重置会撤销已有登录会话。
- user 登录后可问答、图片答题、反馈、创建自己的工单并查看自己的会话；资料导入、评测和账号管理仅限 admin。
- 所有业务接口继续使用服务端验证的身份，浏览器传入其他用户编号或会话编号不能越权；管理员账号不能被 user 管理接口修改。

## [1.6.1] - 2026-09-30

- 管理员密码的最短长度由 12 个字符调整为 8 个字符，首次创建和页面改密使用同一要求。

## [1.6.0] - 2026-09-30

- 新增管理员账号、密码登录、服务器会话及退出和改密；首次账号由 `scripts/create_admin.py --generate` 创建。
- 服务端以登录身份处理聊天、会话、反馈和工单，忽略浏览器自报的用户编号；资料导入与评测仅限 admin。
- 页面增加登录和改密界面；未登录不能调用业务接口，写请求需携带会话校验值。

## [1.5.2] - 2026-09-30

- 按用户最新授权，普通和隐私问答都由 DeepSeek 整理；隐私问答仅发送当前问题和最多两段命中资料，不附带聊天历史。图片答题的模型兜底同样改用 DeepSeek。
- 本地轻量模型退出默认问答流程；远程模型不可用时，有明确本地依据的问答仍返回摘录。

## [1.5.1] - 2026-09-30

- 本地客户端启动时自动寻找并启动已安装的 Ollama，关闭客户端时结束由它启动的进程。
- 健康检查新增本地模型实际连通状态，页面区分“已连接”和“未启动”。
- 本地模型请求不读取系统代理设置，确保回环请求留在本机。
- 本地 Qwen3 问答关闭耗时的思考输出，限制回答长度及单次等待时间；本地检索依赖缺失时返回可读的服务状态，不再直接显示 HTTP 500。
- 本地资料命中同类故障且原文紧跟“解决方法”时，直接列出处理步骤；其他问题缩短送入本地模型的资料长度，减少等待。

## [1.5.0] - 2026-09-29

- 将资料按普通/隐私片段隔离；旧资料默认隐私，仅人工选定的公开手册和 HCSA 通用片段进入普通库。
- 启用隐私分流后，普通问题只把普通库命中片段送给 DeepSeek，不附带聊天历史；隐私问题只调用本地模型。
- 隐私问题本地无依据时，仅从产品名和通用故障词构造公开搜索词；搜索服务和本地模型未配置时明确拒答，不会转发原问题。
- 新增本地 OpenAI 兼容模型接口、可选的公开网页搜索接口与资料分类预览脚本。

### 刷题链路（同日补录）

- **聊天框也能答题**：`agent.respond` 增加 `_try_quiz` 分流，消息能被解析出「题干 + 至少两个选项」时直接走刷题判定，回答是「结论 选 X」而不是一段不给结论的话术。
- **判题接上模型**：`quiz.answer_question` 新增 `llm_client`，仅在本地规则、题库、检索证据都判不出时才调用；模型被强制只依据本地原文、只返回 JSON，字母必须落在给定选项内，异常一律降级为「依据不足」。
- **检索多查询化**：完整题干带「正确的操作顺序是」一类套话会稀释关键词权重（实测同一段原文 0.40 vs 精简后 0.62）。现在同时用完整题干与去套话的精简版检索，合并去重后按分数排序。
- **题库补录至 5 题**（`knowledge_base/_converted/HCSA-V2-补充题解析.md`，答案逐条对照华为官方文档核实）：SmartLogger MBUS 接入功率 >75kW、NetEco1000S 配置要求（全选）、长组串设计（优化器满配）、SUN2000 L1 电池与电表信号线端子（共用 485A2/485B2）、建站向导快速建站顺序（设备发现 → 参数设置 → 连接管理系统）。
- 新增逐项检索消歧：单选题用「题干 + 选项」逐项检索，分数领先时才选；分数分不开时宁可提示依据不足，不猜测。

本文件记录对外可见的变化。格式参照 [Keep a Changelog](https://keepachangelog.com/zh-CN/1.1.0/)，
版本号遵循[语义化版本](https://semver.org/lang/zh-CN/)。

版本号怎么变，看的是调用方会不会被打断：

- 主版本号：`/chat` 的响应协议、接口路径或配置项有不兼容改动；
- 次版本号：新增能力，旧调用方不用改；
- 修订号：向后兼容的修复与文档修正。

`1.0.0` 之前的版本号是按四个落地阶段回填的（仓库从最早的骨架长到现在，早期没有打标签）。
保留分段是为了能回溯「哪一次改动带来了哪一项指标变化」——每个版本下的 `实测` 一节记的就是这件事。

## [1.4.1] - 2026-09-29

修复图片答题的三个实测问题（用三张题图端到端验证）：

### 修复

- **OCR 选项字母拆行**：识别结果里字母单独成行（"C" 一行、"25kW" 一行）时，原来字母会混进题干、选项丢失。现在挂起字母并与下一行合并，`A`–`F` 全部恢复。
- **多选题丢字母**：多选题图 OCR 经常丢掉后面的选项字母（NeteCo1000S 配置题只剩 A、B 带字母）。多选题按字母顺序顺延补齐；单选题不启用，避免选项折行被误拆。
- **`question_type` 协议违约**：`parse_question` 返回的 `"选择"` 不在 `QuizResponse.question_type` 的 `Literal["判断","单选","多选","未知"]` 里，解析成功的请求会因响应校验失败而 500。现在返回 `"单选"`/`"多选"`。
- **题库匹配支持多选**：`_bank_match` 原来要求恰好一个选项文字命中参考答案，多选题必然匹配失败。现在多选题允许多个命中一起返回；单选题保持原约束。

### 新增

- 题库补录三道实测缺失题（`knowledge_base/_converted/HCSA-V2-补充题解析.md`，答案逐条对照华为官方文档核实）：SmartLogger MBUS 接入功率 >75kW、NetEco1000S 配置要求（全选）、长组串设计应用场景（优化器满配）。题库匹配的文档过滤放宽为 `*题解析*`，补充题解析与模拟题逐题解析同库参与匹配。

## [1.4.0] - 2026-09-29

- 新增本地图片答题：上传或粘贴截图，识别题干与选项，展示选项、简短理由和资料依据；识别文字可修改后重答。
- 图片识别在本机进行，默认关闭远程模型。证据不足时明确提示，不猜测答案。
- 页面只保留具体业务入口，并改进本地资料回答的摘要排版。

## [1.3.2] - 2026-09-18

仓库改名同步，**没有任何代码行为变更**：接口、配置项与默认参数照旧，`/chat` 的响应结构不变。

GitHub 仓库由 `agent-ai-8week` 改名为 `smartpv-support-agent`。新地址 `https://github.com/Garcia-rgb/smartpv-support-agent`
（旧地址仍会 301 跳转），本版把这个名字在仓库里的每一处引用都跟上。

### 变更

- **自指链接**：`CHANGELOG.md` 的 13 条 compare / release 链接、README 的 clone 地址、
  `pyproject.toml` 的 Homepage / Repository / Issues / Changelog / Documentation、
  `SECURITY.md` 的 issue 入口、`Dockerfile` 的 `org.opencontainers.image.source` 标签，全部改为新地址。
  这些是唯一会跟着远端改名而失效的东西——旧地址只是靠跳转还能打开。
- **环境名**：`environment.yml` 的 `name` 与 README / CONTRIBUTING 里的 `conda activate` 由
  `agent-ai-8week` 改为 `smartpv-support-agent`；README 的 clone 后 `cd` 也改为新目录名
  （`git clone` 默认按仓库名建目录）。
- **容器名引用改为 compose 服务名**：README 与 `docs/deployment.md`、`scripts/check_schema.py`
  里的 `docker exec -i agent-ai-8week-api-1 ...` 改为 `docker compose exec -T api ...`，
  Redis 那处同理改为 `docker compose exec redis ...`。原先写死的容器名带 compose 项目名前缀，
  而项目名默认取目录名——只在「目录恰好叫 `agent-ai-8week`」时成立，别人 clone 下来就已经不对了。
  改用服务名后与项目名无关，这次改名和以后换目录都不会再让它失效。

### 实测

- 206 passed、1 skipped（共 207 项收集），与 1.3.1 持平；Ruff 通过。
- 除本节对改名本身的说明外，仓库内 `agent-ai-8week` 的引用数：30 处 → 0 处。
- `python -m build` 重新出包：`smartpv_support_agent-1.3.2-py3-none-any.whl`，
  元数据的 `Project-URL` 五项均为新地址，`static/` 前端资源仍在包内。

## [1.3.1] - 2026-09-18

仓库内容整理，**没有任何代码行为变更**：`/chat` 的响应结构、接口路径、配置项与默认参数全部照旧。

### 变更

- **移除与产品无关的仓库内容**。此前仓库里混着 34 个文件不属于这个服务本身：一份按周排的学习路线、
  一套按章组织的面试题、8 周计划交接文档、12 份周次日程、9 份分阶段练习、模拟面试问答集、
  面试题库、简历模板、求职投递追踪表、技术栈手册、每周复盘与错误日志模板，以及依赖练习目录的
  4 项测试。它们已从仓库移出并另行归档，不再随代码分发。
- **统一文档口吻**：README、CONTRIBUTING、SECURITY 的定位表述改为描述这个服务本身做什么，
  不再把它称作学习或求职用途的材料；OpenAPI 描述（Swagger 页面首段）同步改写。
- **清掉源码与文档里的阶段编号**。约 20 处注释、docstring 与小节标题写着「第 N 周 Day X」这类
  排期编号（`services/agent_loop.py`、`services/agent.py`、`mcp_server.py`、`docs/mcp.md`、
  `docs/state_graph.md`、三个 `examples/` 脚本与两个测试模块等），改为直接说明该段代码解决什么问题。
  编号对读者没有信息量，且与「哪一步做了什么」的 CHANGELOG 记录重复。
- **`pyproject.toml` 的 `pythonpath` 注释**去掉对已移出目录的引用，保留设置本身：
  这条约束与具体目录无关，`pytest` 控制台脚本与 `python -m pytest` 的导入路径仍需一致。

### 实测

- 206 passed、1 skipped（共 207 项收集；上一版 210/211，差额正是移出的 4 项测试）。
- 覆盖率 88.84%，与上一版持平；Ruff 通过。
- 全仓库相对链接复查：没有指向已移出文件的死链。

## [1.3.0] - 2026-09-18

把「切块用 700/100」从拍的变成试过的，同时补齐交付与展示件。`/chat` 的响应结构、接口路径与默认参数都没有变化。

### 新增

- **切块参数对照实验**（`scripts/chunking_experiment.py`、`docs/chunking_experiment.md`）。
  同一份语料、同一份 40 条带标注的评测集、同一套检索参数，只换 `chunk_size/overlap`：
  300/50 跑出 446 片段 / `hit@1` 0.625，700/100 跑出 207 片段 / 0.700，1200/150 跑出 143 片段 / 0.700。
  每组参数用独立的一次性数据库，互不共享索引。脚本支持 `--configs` 指定多组、`--report` 只汇总。
- **系统架构图**（`docs/diagrams/architecture.svg`）与 README 里的一次 `/chat` 请求时序图（mermaid）。
  架构图按入口 / 接入 / 决策 / 能力 / 存储 / 旁路六层排布，把两条前置判据、熔断降级、四道闸都画了出来。
- **演示脚本**（`docs/demo_script.md`）：七段分镜、逐段旁白、演示前准备与录完自检。
- **表结构漂移自检**（`scripts/check_schema.py`）：逐表对比代码里的列定义与数据库里实际的列。
  `create_all` 只补建缺失的表、不改已存在表的列名，所以把某个列改名（如 `tickets.order_id` →
  `tickets.device_sn`）之后，SQLite 那边重建过库就没事，PostgreSQL 走命名卷则会一直停在旧结构，
  直到某次写入才炸出 500。脚本列出差异并给出候选的 `ALTER TABLE ... RENAME COLUMN` 语句，
  有漂移时退出码为 1，可直接串进部署前检查。
- **交付文档三件套**：`CONTRIBUTING.md`（环境搭建、代码约定、提交前检查，以及「改了 A 必须同步 B」的连带清单）、
  `SECURITY.md`（已实现的安全边界、部署前必改项、已知边界）、`docs/deployment.md`（部署、升级与回滚、上线检查清单）。
  此前 README 只覆盖「在开发机上跑起来」，缺的部分全靠口口相传。
- **CI 覆盖面**（`.github/workflows/ci.yml`）：此前只有 Python 3.12 的 ruff 与 pytest。
  现在加了 3.11/3.12/3.13 矩阵；`python -m build` 之后把 wheel 装进干净虚拟环境再冒烟一遍
  （`version` / `doctor` / 起服务打 `/health` 与 `/`）；以及 Docker 镜像的构建、启动与同样的两项探测。
  后两条正是历史上真实坏过的路径——`static/` 没进 wheel、Dockerfile 里 COPY 顺序错导致构建失败。
- **CLI 测试**（`tests/test_cli.py`）。`cli.py` 此前是零覆盖：它是 `smartpv-agent` 的对外入口，
  退出码被部署脚本依赖，却一行测试都没有。
- **覆盖率门限 80%**（`pyproject.toml` 的 `[tool.coverage.report]`），防止覆盖率静默下滑。
- **容器加固**：镜像改为非 root 用户运行，并把 `/app` 所有权一并交出——只降权不交权的话，
  SQLite 形态连默认的 `sqlite:///./support_agent.db` 都建不出来；compose 三个服务加 `restart: unless-stopped`。

### 修复

- **`scripts/ingest_smartpv.py` 忽略 `CHUNK_SIZE` / `CHUNK_OVERLAP` 配置**。
  它此前直接用 `RAGService` 的构造默认值（700/100）当参数，于是 `.env` 里改了切块参数只会影响别处、
  导入仍按 700 切——属于「看着生效、其实没生效」的一类。现在读 `settings.chunk_size / chunk_overlap`，
  并额外开了 `--chunk-size` / `--overlap` 两个开关供对照实验逐组重建索引。
- **`Dockerfile` 里 `COPY static` 的位置导致镜像构建失败**。`pyproject.toml` 用 hatch 的 `force-include`
  把 `static/` 打进 wheel，而该目录原先是在 `RUN pip install .` **之后**才 COPY 进镜像的，
  构建元数据阶段找不到它就直接失败（`FileNotFoundError: Forced include not found: /app/static`）。
  把 `COPY static ./static` 移到 `pip install` 之前即可。这条路径自加上 `force-include` 之后
  就没有再构建过，所以一直没有暴露。
- **`doctor` 把警告也当成失败**（`cli.py`）。`_render` 原先按 `status != OK` 收集问题，
  于是「没配远程模型」——一个**受支持的默认模式**（退回本地规则模型）、新克隆的仓库和 CI 都长这样——
  也会让退出码为 1。README 一直承诺这条命令「可直接串进 CI 或部署脚本」，实际一跑就红。
  现在只有 `FAIL` 返回非零，警告照常打印但不影响退出码；需要「全绿才算过」的部署门禁加 `--strict`，
  它会把警告一并升级为失败。
- **`.env.example` 缺 5 个配置项**：`RETRIEVAL_CORPUS_ID`、`CHUNK_SIZE`、`CHUNK_OVERLAP`、
  `EMBEDDING_BATCH_SIZE`、`EMBEDDING_MAX_LENGTH`。照着模板拷出来的 `.env` 看不出这些旋钮存在，
  而其中既决定检索范围也决定切块粒度。
- **`pytest` 控制台脚本与 `python -m pytest` 的导入路径不一致**（`pyproject.toml`）。前者不把当前目录
  放进 `sys.path`，后者会。仓库根目录下有不属于已安装包的模块时，本地怎么跑都是绿的，CI 一跑就是
  `ModuleNotFoundError` 加收集中断（`collected 207 items / 3 errors`，退出码 2）。
  现在在 `[tool.pytest.ini_options]` 里显式声明 `pythonpath = ["."]`，两种调用方式结果一致。
  这个缺口只有在 CI 真跑起来之后才会暴露：本地要么用 `python -m pytest`，要么根本不装控制台脚本。

### 实测

- 三组参数的 `hit@1` / `hit@3` / `hit@5` / `MRR` 见 `docs/chunking_experiment.md`。结论是：细切块明显更差，
  粗切块与当前默认值的差距在 1–2 条样本内且方向不一致，因此默认参数维持 700/100。
- 700/100 这一组复现了开发库现状（207 片段 / `hit@1` 0.700 对 212 片段 / 0.700），说明实验口径可信。
- 三组返回空结果的样本是**完全同一批 7 条**，说明语料范围判据与切块粒度无关。
- Docker Compose 路径实测（Docker Desktop 4.90.0 / Engine 29.7.2）：
  `docker compose up --build -d` 起三个容器全部 healthy；容器内 `/health` 报 `version=1.3.0`、
  `embedding_backend=hash`、`cache={backend: redis, primary: redis, degraded: false}`，说明 PG 与 Redis
  都真的接上了；写操作四道闸在 PostgreSQL 事务下依次返回 201 / 409 / 400（签名无效）/ 403（归属不符）
  / 400（格式无效）；连续 30 次 `/chat` 返回 200，第 31 次返回 429 并带 `Retry-After: 6`；
  `docker compose down` 再 `up -d` 之后工单、消息与令牌消费记录全部保留。语料按上面的方式导入后，
  容器内 20 文档 / 212 片段与本地 SQLite 完全一致。
- 210 passed、1 skipped（共 211 项收集，跳过的那项需要本地模型文件），Ruff 通过；
  覆盖率 83% → 88.84%（门限 80%）。新增的 12 项来自 `tests/test_cli.py`，补完后 `cli.py` 从 0% 到 78%。
- 本版首次推送后 CI 真实结果：`lint`、`package`、`docker` 三个 job 通过（wheel 装进干净环境与
  容器内两条路径都验到了 `/health` 与 `/`），`test` 矩阵因上面那条收集错误失败。
  按 CI 的调用方式（`pytest` 控制台脚本）本地复跑修复后的结果：210 passed / 1 skipped、
  覆盖率 88.84%，与 `python -m pytest` 一致。

## [1.2.1] - 2026-09-17

修掉确认令牌链路上的两个缺陷。都属于「代码看着对、行为不对」的一类，是补测试时暴露出来的。
`/chat` 的响应结构与接口路径没有变化。

### 修复

- **防重放从「先查再写」改成「写入即判定」**（`main.py`、`models.py`）。
  原来是在 `audit_logs` 里查一条 `confirmation_consumed` 记录，查到就返回 409；检查与写入之间有时间窗，
  并发下两个请求都能查到「没人用过」，于是同一张令牌建出两条工单。现在新增
  `consumed_confirmation_tokens` 表并把 `token_hash` 做成主键：重复写入直接撞唯一约束，
  判定与占位压成一次原子操作。两个附带的性质是有意的——消费记录与工单在同一事务里提交，
  不会出现「令牌已烧掉、工单却没建」；判据也不再寄居在审计表里，审计记录可以清理，防重放不会跟着失效。
- **`verify_confirmation_token` 里的「签名无效」曾经是死代码**（`services/security.py`）。
  签名比对写在 `try` 块内部，抛出的 `ValueError` 被同一个 `try` 的 `except ValueError` 接住，
  重包成笼统的「确认令牌无效」，于是这个分支调用方永远看不到。原来的用例用 `match="无效"` 松匹配，
  正好把它掩盖了过去。现在签名比对移到 `try` 之外，三种拒绝原因分得开：格式无效 / 签名无效 / 已过期。
  另补两处守卫——正文不是对象、`exp` 不是数字时同样抛 `ValueError`；否则 `payload.get` 会抛
  `AttributeError`、`int()` 会抛 `TypeError`，而调用方只接 `ValueError`，结果是 500 而不是 400。

### 新增

- `examples/confirmation_token_demo.py`：四段演示，正常令牌可用 / 篡改被拒 / 重放被拒 / 过期被拒。
  数据落在临时库，不连模型也不加载 ONNX 模型，跑多少遍结果都一样。
- 测试：`tests/test_security.py` 2 → 7 例（补改动正文的伪造、过期、换密钥、格式错、内容不可用），
  `tests/test_api.py` 补过期令牌与唯一约束两例，并让重放用例顺带验证消费记录只存哈希、与工单挂钩。

### 实测

- 全量 191 → 198 passed，Ruff 通过。
- `python examples/confirmation_token_demo.py`：四段依次得到 201 / 409（确认令牌已经使用）/
  400（确认令牌签名无效）/ 400（确认令牌已过期）。第三段用的那张令牌在第二段已经被消费过，
  返回的仍是 400 而不是 409——验签排在判重之前，改过的令牌不会被判成「已使用」，
  也就不会泄露这张令牌是否存在。

### 说明

- 消费记录只存 `token_hash`，不存令牌原文：令牌本身就是凭证，落库等于多留一份可用的口令。
- 这张表暂时没有清理策略。生产上按 `created_at` 定期删即可，窗口取令牌有效期长度——
  删掉的只是「已用过的哈希」，而令牌本身过了 `exp` 就验不过了。

## [1.2.0] - 2026-09-17

本版两项能力：把设备能力以 MCP 协议暴露出去，以及给工具调用补上容错。
两项都向后兼容，`/chat` 的响应结构与接口路径没有变化。

### 新增

- **MCP Server**（`support_agent.mcp_server`，入口 `python -m support_agent.mcp_server`）。
  只读不写：一个 Tool `query_device`、一个 Resource `device://catalog`（只读设备清单）、
  一个 Prompt `fault_report`（故障上报模板）。Client 示例见 `scripts/mcp_client_demo.py`，
  跨进程集成测试见 `tests/test_mcp.py`。
  业务失败（查不到设备）按协议报成 `isError=True`，同时保留可读的错误文本。第一版把它写成
  普通返回值，Client 收到的是 `isError=False`——Host 从协议层看不出这次调用失败了，
  想做「工具失败率」只能去读文本猜。协议层给信号、文本层给细节，两者都要。
- **工具容错三件**（`services/agent_loop.py`）：
  - `ToolSpec.timeout_seconds`（默认 10 秒；要查库的 `search_knowledge_base` 放宽到 15 秒）。
    同步 handler 先丢进线程再等，否则这次调用会占住事件循环，`wait_for` 的计时器根本不触发
    ——写成超时、实际不生效。
  - 同一个「工具 + 参数」连续失败 `MAX_TOOL_RETRIES`（2）次后服务端不再放行，
    第三次直接返回 `repeated_failure`。这不是补能力，是控成本：模型把「工具失败」理解成
    「再试一次」时，一次提问会放大成几十次调用。
  - `ToolOutcome.error_kind` 与 `ToolCallRecord.error_kind`：失败分七类（`unknown_tool` /
    `invalid_arguments` / `needs_confirmation` / `timeout` / `tool_error` / `internal_error` /
    `repeated_failure`），审计与指标可以按类型统计，不必去猜错误字符串。

### 变更

- `graph.build_route_graph()` 新增 `checkpointer` 与 `interrupt_after` 两个可选参数。默认 `None`，
  行为与改动前完全一致（`local_model` 正在调用它，默认值不能变）；传入检查点后每一步状态都落盘，
  可以用同一个 `thread_id` 续跑，也可以配合 `interrupt_after` 停在某个节点之后等人工介入。
- `ROUTES` 常量抽出，节点注册与条件边共用一份，不再两处各写一遍。
- 依赖新增 `mcp>=2,<3`。注意 MCP 2.x 把 `FastMCP` 改名为 `MCPServer`、字段统一成 snake_case
  （`serverInfo` → `server_info`、`isError` → `is_error`），照 1.x 文档写会一路撞
  `ModuleNotFoundError` 与 `AttributeError`。

### 实测

- 全量 168 → 191 passed（新增 `tests/test_graph.py` 12 例、`tests/test_mcp.py` 5 例、
  `tests/test_agent_loop.py` 容错 6 例），Ruff 通过。
- `python examples/graph_checkpoint_demo.py`：`interrupt_after=["classify"]` 时第一次 `invoke`
  停在 `next=('ticket',)`，`invoke(None, config)` 续跑后 `next=()`。
- `python scripts/mcp_client_demo.py`：跨进程握手到 `smartpv-device`，Tools / Resources / Prompts
  三类都能列出并调用；查不存在的设备返回 `isError=True` 且错误文本可读。

### 说明

- 超时只让调用方不再等待，**不能中止已经在跑的同步工具**，所以「超时 ≠ 操作已回滚」。
  会写数据的工具必须自己支持取消或做成幂等——这也是写操作一律不自动执行的又一理由。
- MCP Server 目前没有配鉴权，入口留在 `MCPServer` 的 `auth_server_provider` 与 `token_verifier`。
  Authorization、用户同意、工具权限边界三者的归属见 `docs/mcp.md`。

## [1.1.3] - 2026-09-16

去掉回答里的元数据噪声。抗幻觉的判定一条没动——改的是「标签怎么进到回答里」。

### 修复

- 检索片段附带的行业标签不再罗列机型清单。真实语料里有片段一次列了 14 个型号，
  标签因此长达 224 字；而 `SYSTEM_PROMPT` 和 `search_knowledge_base` 的工具说明
  两处都要求「回答时带上这些标签」，模型便照抄进正文。实测一条绝缘阻抗排查的回答里，
  4 处标签共 581 字，占全文 1814 字的 32%。现在机型超过 3 个就归纳成「N 个机型通用」
  （`industry.MODEL_LIST_LIMIT`），少数几个机型仍逐个列出——那正是「这段只适用这几款」的关键信息。

### 变更

- `agent_loop.SYSTEM_PROMPT` 补上正向要求：直接给结论和可执行的步骤，不要交代检索过程、
  不要解释信息来源、不要复述资料标签；引用依据只用一句短标签带过。
  同时把「提醒用户按现场确认」收敛为只在真有版本差异或机型适用性限制时出现，
  不再每轮都附一段泛泛的免责。
- `search_knowledge_base` 的工具说明同步：那些标签是给模型自己核对依据是否适用用的，
  不是要抄进回答。

### 实测

- 同一问题「逆变器报绝缘阻抗低，现场怎么排查？」：回答从 1814 字（含 581 字标签）变为
  940 字且无标签罗列，改为直接给 7 步可执行排查（下电验电 → 查 PE 线 → 测对地绝缘 →
  查 MC4 接头 → 逐路定位 → 百分比换算并附算例 → 潮气导致的可调项）。
- 抗幻觉未退化：问「直流母线电压是多少」仍返回 `conflicts=2` 并列两种口径；
  设备查询仍为 `completed` / `tool`；机型适用范围差异仍在回答末尾点明
  （工商业版把该定位法标注为仅适用 SUN2000-12/15/17/20KTL-M2）。
- 测试 167 → 168 passed，Ruff 通过。

## [1.1.2] - 2026-09-16

清掉早期电商示例域留下的残迹，并修掉一个因评测集移出仓库而失效的脚本。
`/chat` 的行为没有变化。

### 修复

- `scripts/smoke.py` 调 `POST /evaluations/run` 时没带必填的 `dataset_path`，
  评测集移出仓库后这个脚本就一直拿不到结果（接口要求显式指定路径）。
  现在改为读环境变量 `SMOKE_DATASET_PATH`，没设置就跳过评测并在输出里说明。

### 变更

- `llm.py::ANSWER_SYSTEM_PROMPT` 的身份从「你是企业客服」改为「你是光伏电站技术支持工程师」。
  这条提示词只有 `scripts/check_llm.py` 的单轮问答自检在用（`/chat` 走 `agent_loop.SYSTEM_PROMPT`），
  所以对外行为不变，只是自检的回答口吻不再和业务域错位。
- 清掉各处遗留的电商示例：`check_llm.py` 的自检资料与提问、`smoke.py` 的问答与建单话术、
  以及四个测试文件里的「退款」夹具（一律换成光伏文本）。
- 措辞同步：`llm.py::local_answer` 的兜底话术改说「转人工支持」，
  `local_model.py` 的 docstring 改称「技术支持口吻」。

### 实测

- `scripts/smoke.py` 全流程通过：健康检查 → 知识问答（有引用）→ 工单确认 → 防重放 409 → 评测步骤按提示跳过。
- `scripts/check_llm.py` 通过：单轮问答依据给定片段作答，工具循环 2 轮，`calculator` 返回 5.0。
- 167 passed（1 skipped），Ruff 通过。

## [1.1.1] - 2026-09-16

修掉一个让结构化工具整个失效的缺陷：语料范围判据连工具类问题一起拦了。
带设备序列号的问法、建工单的诉求被判成跑题，直接返回追问，
`query_device` 与 `create_ticket` 因此永远走不到。修复是给判据加一层豁免——
带结构化锚点的问题不参与判定。

### 修复

- 新增 `services/tools.py::has_structured_anchor()`，识别三类锚点：设备序列号
  （`SN-2024-000123`）、算术表达式（`100*0.986`、`100 乘以 0.986`）、工单诉求
  （`工单` / `报修` / `派单` / `转人工` / `投诉`）。命中任一类，`agent.py` 的前置拦截
  就跳过语料范围判据，把问题交给模型去选工具。
- 判据本身一个字没改：跑题问题照旧被拦下，集成测试里留了对照组守着。

### 为什么改

判据问的是「这个问题属于这份资料吗」，而这几类问题由工具承接、压根不查这份资料，
拿同一把尺子量会量错。实测（212 片段真实语料）：

| 问法 | 词组缺失比例 | 修复前的结果 |
|---|---|---|
| `SN-2024-000123 这台设备现在什么状态` | 0.62 | `needs_clarification`，设备查询失效 |
| `SN-2024-000123` | 0.67 | `needs_clarification` |
| `设备 SN-2024-000123 现在是什么状态` | 0.50 | 放行——所以缺陷只在部分问法上显形 |
| `帮我建个工单` | 0.67 | `needs_clarification`，写操作入口不可用 |

同一件事换个说法就能过，说明拦下它的不是「话题不相关」，而是「措辞没对上语料」。

### 实测

- `SN-2024-000123 这台设备现在什么状态` → `completed` / `tool`，返回型号、额定功率、运行状态、固件版本。
- `SN-2024-000789 故障停机了，帮我建一个工单（含标题与描述）` → `pending_confirmation` / `policy`，带确认令牌。
- 对照组 `Python 怎么装环境` → 仍是 `needs_clarification` / `unknown_foreign_terms`，模型零调用。
- 测试 156 → 167 passed（锚点单元用例 10 条、集成用例 1 条），Ruff 通过。

## [1.1.0] - 2026-09-16

命中语料范围判据时不再拒答，改成请用户补充信息。这是对外可见的行为改变：
`/chat` 多了一个终态，客户端要认识它才能把追问渲染成输入引导。

### 新增

- 终态 `needs_clarification`（配 `answer_source=policy`、`retryable=false`）与响应字段
  `clarification`：`reason` 说明是哪条判据命中，`hints` 列出建议补充的信息。
- `RAGService.corpus_scope_reason()`：判据命中时连原因一起返回，不再只有一个布尔值；
  `is_out_of_corpus()` 保留为它的布尔形式，给只关心是/否的调用方。
- 客户端把 `hints` 渲染成「请补充：设备型号…」提示项，用户照着说一句就能继续。

### 变更

- 追问话术按原因分两套：`missing_terminology`（措辞对不上）提示换成本领域说法，
  `unknown_foreign_terms`（外文词一个都不认识）先说明这份资料不覆盖，再把人引回现场设备问题。
  话术仍由服务端给出，模型一次都不调用。
- `failed` 的语义收窄到「模型检索过但一条依据都没有」这一种情形。

### 为什么改

判据是词汇层面的近似，口语化的真问题同样会撞上它（10 条改写问法拦了 7 条）。
误拦本身消除不掉——词面与语义两个维度都试不出干净的分界线——但可以把代价换个形态：
从「答不出」变成「多问一句」。这是产品取舍，不是精度提升。

### 实测

- `Python 怎么装环境`（外文词判据）与 `柜子里一直嗡嗡响，是不是坏了`（措辞判据）都得到
  `needs_clarification` 且模型零调用；库内问题（`MPPT 怎么跟踪组串电压`）判定为 `None`，照常作答。
- 测试 154 → 156 passed。

## [1.0.0] - 2026-09-16

首个完整版本：检索、拒答、语义向量、缓存与限流四条链路都跑通，测试 154 条。

### 新增

- Redis 检索缓存。缓存的是「命中哪些片段、各得多少分」而不是完整检索结果对象；键包含归一化查询、
  `top_k`、语料、是否含受限内容、分数阈值与向量后端指纹，少带任何一项都会让「改了配置却读到旧结果」；
  失效用语料代次而不是删键；空结果同样缓存，因为跑题判定的代价比算分更高。
- 按用户固定窗口限流（`RATE_LIMIT_REQUESTS` / `RATE_LIMIT_WINDOW_SECONDS`）。判定放在 `/chat` 最前面，
  被拒请求不建会话、不写消息、不调模型。
- 熔断降级 `ResilientStore`：存储失败一次即打开熔断（`CACHE_FAILURE_COOLDOWN_SECONDS`，默认 30 秒），
  冷却期内直接走进程内实现。没配 `REDIS_URL` 时本来就是进程内实现，本地开发与 CI 不需要 Redis。
- 命令行入口 `smartpv-agent`（`version` / `doctor` / `serve`）与等价的 `python -m support_agent`。
  `doctor` 逐项检查配置、数据库与语料规模、向量后端、模型、检索与拒答参数、缓存与限流，并给出退出码。
- `CHANGELOG.md`、`LICENSE`，以及完整的打包元数据（分类器、关键词、项目链接）。

### 变更

- 版本号收敛为单一来源 `support_agent.__version__`：打包、OpenAPI 文档、`/health` 与 CLI 同源，
  不再出现多处手写导致的版本分叉。
- 包名 `enterprise-support-agent` 改为 `smartpv-support-agent`，与现在的业务域一致。
- 客户端页面目录改为按「`SMARTPV_STATIC_DIR` → 仓库布局 → 当前工作目录 → 包内」依次查找：
  以前写死的是仓库相对路径，装成 wheel 或在容器里跑时 `GET /` 会静默消失。
- `/health` 增加 `version` 与 `cache.{backend,primary,degraded}`。

### 实测

- 库内问题 385ms → 11ms（第二次起命中缓存，全语料词频统计从 1 次降到 0 次）；
  跑题问题 340ms → 0.3ms（命中后连查询向量都不必算）。
- `REDIS_URL` 指向不可达地址：首次操作吃满 1008ms 连接超时，之后 0.0ms，熔断按预期生效。
- 限额设为 3 时：第 1 次 1.83s（含模型加载与那次超时），第 2/3 次 0.04s / 0.03s，第 4 次 429 仅 0.006s，
  且会话数是 3 而不是 4——被拒请求没有留下会话。
- 测试 119 → 154 passed。

## [0.4.0] - 2026-09-16

### 新增

- 可切换的向量后端 `services/semantic.py`：`hash`（384 维，零依赖兜底）与
  `onnx`（512 维，bge-small-zh-v1.5，本地 CPU 推理）。模型用 `[CLS]` 池化，实测比平均池化分得更开。
- 配置项 `EMBEDDING_BACKEND` / `EMBEDDING_MODEL_PATH` / `EMBEDDING_DIMENSION`；
  模型依赖走可选 extra `pip install -e ".[semantic]"`，不进核心依赖、不进镜像、不进仓库。
- `scripts/ingest_smartpv.py --reset`：用 `drop_all` 重建表，而不是删库文件（Windows 上库文件常被运行中的服务占着）。
- `/health` 报出当前生效的 `embedding_backend` 与 `embedding_dimension`。

### 变更

- 片段元数据记录建库用的后端指纹（`hash:384` / `onnx:512`）；检索时若向量长度与当前后端不一致，
  语义那一路记 0 并打警告——余弦相似度在长度不等时会按短向量截断，静默给出一个看着正常的假分数。
- `SEMANTIC_TRUST_FLOOR` 由后端自己声明（哈希 0.4、语义 1.0）：那个折扣本来是给字符碰撞设的，
  真模型不需要。
- 配置写了 `onnx` 但依赖或模型缺失时直接报错，不静默退回哈希向量——两者是不同的向量空间，混用会让检索结果无法解释。

### 实测

- 212 片段语料：库内 top1 最低分 0.226 → 0.324，中位 0.518 → 0.581；领域术语命中率 top-1 83% → 87%。
- 分数阈值这条路被彻底排除：换真语义向量后库外 top1 最高分从 0.353 涨到 0.486
  （「怎么考驾照」被判为与「危险品运输管理」一节相关，那节确实提到驾驶证），分布重叠得更厉害。
- 测试 106 → 119 passed（1 skipped，需模型文件的用例在本机显式开启）。

## [0.3.0] - 2026-09-16

### 新增

- 语料范围判据 `out_of_corpus()`：① 查询词组在整份语料里的缺失比例达到上限；② 查询里的外文词一个都不认识
  （外文词是完整 token，不受跨词切分污染，判定用「全部不认识」而不是「有词不认识」）。
- 前置拒答：判定移到调用模型之前，命中即 `failed` / `policy`，模型零调用。
- `RAGService.corpus_index()`：检索打分与前置判定共用同一份语料统计。

### 变更

- 判据门槛从「文档数 30」改为「片段数 60」（`CORPUS_MISSING_MIN_CHUNKS`），缺失比例上限从 0.75 收到 0.60。
  按文档数算的门槛让判据整条不生效——20 个文件里有 212 个片段。
- `RETRIEVAL_MIN_SCORE` 明确保持 0.0。库内与库外的分数分布始终重叠，不再试图用阈值拒答。

### 修复

- 库外问题不再返回 `completed` / `model` / 0 引用。此前拒答话术是模型自己写的：它看到跑题问题压根不调检索工具，
  直接凭「我是光伏助手」作答，服务端那句「检索过但没有依据」的兜底永远等不到。

### 实测

- 30 条库内问题全部放行，30 条库外问题全部拦下，无误拦、无漏放。
- 测试 102 → 106 passed。

## [0.2.0] - 2026-09-15

### 新增

- 手写 Agent Loop（`services/agent_loop.py`）：工具白名单、参数校验（未知参数拒绝而非忽略）、
  最多 5 轮、轮数用尽时去掉 `tools` 再问一次强制收敛、写操作返回待确认令牌。
- 真实模型接入：填 `LLM_BASE_URL` / `LLM_MODEL` / `LLM_API_KEY` 即切换；调用失败明确回「模型服务暂时不可用」，
  绝不偷偷退回规则模型；思考模式模型会回传历史 `reasoning_content`。
- `RuleBasedLocalModel`：没有密钥时驱动同一个 Agent Loop，离线演示与自动化测试都用它。
- `/chat` 终态协议：`status`（`completed` / `degraded` / `pending_confirmation` / `blocked` / `failed`）、
  `answer_source` 与 `retryable`。终态一律由服务端判定，模型无权声明。
- 三层离线评测：检索 / 工具选择 / 最终回答，声明哪层就评哪层，没声明的不进分母；
  判定复用线上代码，不另写一份。
- 行业元数据（机型 / 协议 / 文档版本 / 场景 / 片段类型）与跨版本并列提示 `conflicts`。
- 查询侧停用词剥离 + 二元字组打分：`0.30 × 单字 + 0.35 × 二元字组 + 0.35 × 向量`。
- 提示词注入在进入 Agent Loop 之前拦截，模型一次都不调用。

### 变更

- 业务域从电商客服换成光伏电站技术支持：`Order` / `query_order` 改为 `Device` / `query_device`，
  工单的 `order_id` 列改名 `device_sn`。
- `respond` 拆出 `run_turn`（跑完整链路、零落库副作用），`/chat` 在它之上加建会话、写消息、签令牌与写审计。

### 实测

- 8 个口语化问法全部进入 top-5；改前「合母和控母有什么区别」排第 9、「这两个母线有啥区别」排第 23。
- 行业标签从「只扫标题命中 4 个机型 / 0 个协议」改为「扫正文命中 43 个机型 / 18 个协议」。

### 移除

- 示例语料 `sample_data/`、评测集 `evals/dataset.jsonl`、`scripts/seed.py` 迁出仓库。
  语料随资料更新而变，也可能含内部材料，评测集同理，改由调用方在运行时指定路径。

## [0.1.0] - 2026-09-07

### 新增

- 初始骨架：FastAPI + SQLAlchemy（SQLite 演示模式 / PostgreSQL + pgvector）、会话与消息、
  审计日志、文档导入（TXT / Markdown / PDF，按 SHA-256 去重）、知识库检索、LangGraph 规则分类、
  Docker Compose 与 CI 工作流。

[1.3.2]: https://github.com/Garcia-rgb/smartpv-support-agent/compare/v1.3.1...v1.3.2
[1.3.1]: https://github.com/Garcia-rgb/smartpv-support-agent/compare/v1.3.0...v1.3.1
[1.3.0]: https://github.com/Garcia-rgb/smartpv-support-agent/compare/v1.2.1...v1.3.0
[1.2.1]: https://github.com/Garcia-rgb/smartpv-support-agent/compare/v1.2.0...v1.2.1
[1.2.0]: https://github.com/Garcia-rgb/smartpv-support-agent/compare/v1.1.3...v1.2.0
[1.1.3]: https://github.com/Garcia-rgb/smartpv-support-agent/compare/v1.1.2...v1.1.3
[1.1.2]: https://github.com/Garcia-rgb/smartpv-support-agent/compare/v1.1.1...v1.1.2
[1.1.1]: https://github.com/Garcia-rgb/smartpv-support-agent/compare/v1.1.0...v1.1.1
[1.1.0]: https://github.com/Garcia-rgb/smartpv-support-agent/compare/v1.0.0...v1.1.0
[1.0.0]: https://github.com/Garcia-rgb/smartpv-support-agent/releases/tag/v1.0.0
[0.4.0]: https://github.com/Garcia-rgb/smartpv-support-agent/compare/v0.3.0...v0.4.0
[0.3.0]: https://github.com/Garcia-rgb/smartpv-support-agent/compare/v0.2.0...v0.3.0
[0.2.0]: https://github.com/Garcia-rgb/smartpv-support-agent/compare/v0.1.0...v0.2.0
[0.1.0]: https://github.com/Garcia-rgb/smartpv-support-agent/releases/tag/v0.1.0
