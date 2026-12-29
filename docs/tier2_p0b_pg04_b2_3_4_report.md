# PG04-B2.3 + B2.4 合并开发交付报告

2026-12-22 · 基线 `main` / `b197e7b`（`v1.20.0`）· 执行代理完成隔离实现与验证，**未提交、未推送、未部署、未切换真实桌面**，等待 Codex 独立验收。[正式执行卡](tier2_p0b_pg04_b2_3_4.md) · [总方案](tier2_p0b_pg04_b2.md) · [B2.1 复验](tier2_p0b_pg04_b2_1_review_codex.md) · [B2.2 复验](tier2_p0b_pg04_b2_2_review_codex.md)

## 1. 交付摘要

- **行为 1（统一 PG 运行入口与写入口，禁止隐式建表）**：改造 `src/support_agent/db.py`、`src/support_agent/main.py`、`src/support_agent/cli.py` 及 `scripts/create_admin.py`、`scripts/ingest_document.py`、`scripts/ingest_smartpv.py`、`scripts/release_probe.py`、`scripts/chunking_experiment.py`。`engine`/`SessionFactory` 延迟初始化，保障 `version`/`--help`/`doctor` 离线诊断；PostgreSQL 下永久禁止 `create_schema()`/`drop_all()`，拒绝无地址、SQLite 误配、非法 URL、非 asyncpg 驱动、`AUTO_CREATE_SCHEMA=true`、未迁移、漂移与维度不符。仅显式设置进程环境 `SUPPORT_AGENT_ALLOW_LEGACY_SQLITE=1` 才允许隔离历史兼容测试（如 `tests/test_migrations.py`）与未切换旧桌面路径。`main.py:get_session` 已对齐 `.order_by(Message.created_at, Message.id)`。
- **行为 2（镜像、wheel 资源定位与 Compose 独立迁移）**：改造 `src/support_agent/migrations_support.py`（增加 `locate_migration_assets()`，按环境变量 → 仓库布局 → 当前工作目录 → 包内 `migrations_bundle` 解析）、`pyproject.toml`（wheel `force-include` 纳入 `alembic.ini` 与 `migrations`）、`Dockerfile`（移除内置 SQLite `DATABASE_URL`，复制迁移资源与脚本，健康检查改探 `/ready`，保持非 root `appuser` UID 10001）、`scripts/init.sql`、`scripts/init_runtime_role.sh`（LF 行尾，创建无 DDL 权限的 `agent_runtime` 角色并撤销 `PUBLIC` 在 `public` 的 `CREATE`）及 `docker-compose.yml`（拆分独立一次性 `migrate` 服务，`api` 依赖 `migrate: service_completed_successfully` 且仅持 `agent_runtime` DML 账号，保持 Compose `hash`/`384` 一致）。
- **行为 3（桌面受管 PG 精细化 `.env` 隔离与凭据脱敏）**：改造 `src/support_agent/desktop_runtime.py`（使用 `DotEnvSettingsSource` 子类在内存中过滤 `DATABASE_URL`、`AUTO_CREATE_SCHEMA`、`EMBEDDING_BACKEND`、`EMBEDDING_DIMENSION`、`SUPPORT_AGENT_ALLOW_LEGACY_SQLITE`，保留 `DATA_ROOT/.env` 中的 `LLM_*`、`LLM_ENABLE_THINKING`、`REMOTE_AGENT_LOOP_ENABLED`、`KNOWLEDGE_BASE_DIR`、隐私配置及复杂 JSON 如 `APPROVED_REMOTE_PAYLOADS=[]`，新增 `redact_desktop_text()` 脱敏日志 DSN）和 `scripts/desktop_server.py`。
- **行为 4（持久化切换、操作日志、跨重启隔离与原子指针）**：新增 `src/support_agent/desktop_switch.py`，实现 `pg-operation-state.json` 持久化操作日志与隔离集合（不复用 `PgDrillSession` 删卷逻辑）、在途写入检测（本地 PID 与 PG 活跃写入）、提交后响应丢失/非空/未知状态持久化隔离（禁止发布、禁止复用、禁止自动删卷）、空库且无在途写入允许重试、停写/未完成任务/未发送草稿保护、原子发布 `runtime-pointer.json` 与 `evaluate_rollback_safety()` 增量写回滚守卫。更新 `scripts/start_desktop.py` 接入运行指针，损坏或身份不符时拒绝启动、零 `Popen`、零 SQLite 回落。
- **行为 5（PG 持续备份、互斥、演练保留与双组合故障）**：新增 `src/support_agent/services/pg_continuous_backup.py`，并更新 `src/support_agent/services/backups.py` 与 `src/support_agent/services/automatic_backup.py`。PG 路径严禁将旧 SQLite `backup-*.zip` 当作有效备份；支持可控时钟调度、文件锁互斥（`busy`）、默认 `retention_dry_run=True`（正式策略未确认前不删历史批次）、告警状态与抽检，组合故障均保留首因与上一可恢复批次。

## 2. 首个红灯与逐项真实测试证据

| 验证项 | 实际命令 / 脚本 | 日志文件 | 结果与耗时 | 关键检查点 / 负例 |
|---|---|---|---|---|
| 首个红灯（B2.3 行为 1） | `python -u .pytest-runs\repro_b23_first_red.py` | `.pytest-runs/pg04_b23_first_red.log` | 退出码 `0`（复现旧缺陷），`2.41s` | 容器 `smartpv-b23-red-bf17bc43` 仅装 `vector`，`APP_ENV=docker` 真实 `lifespan(app)` 输出 `LIFESPAN_READY`，库内隐式建出 **18 表**且 `HAS_ALEMBIC_VERSION=False` |
| 行为 1 专项转绿 | `python -u -m pytest -q tests/test_pg_b2_3_runtime_entrypoints.py` | `.pytest-runs/pg04_b23_behavior1_green.log` | 退出码 `0`，`10 passed, 5 warnings in 28.19s` | `docker`/`development`/`AUTO_CREATE_SCHEMA=true` 均拒启且 `0` 表；维度不符（384 vs 512）、多余表漂移、不可达均脱敏拒启；`create_admin`/`ingest_document`/`ingest_smartpv` 拒绝未迁移库且 `0` 表；`version`/`--help` 离线可用；`get_session` 逆序插入同时间消息按 `(created_at, id)` 排序 |
| 行为 2 真实镜像 + Compose 独立迁移 | `python -u .pytest-runs\verify_b23_compose.py` | `.pytest-runs/pg04_b23_compose.log` | 退出码 `0`，`138.78s`（构建 `114.88s`） | 无私有文件干净上下文 `smartpv-b23-verify-61b9de7c`；**负例**：`migrate` 失败（`NEG_MIG_UP_RC=1`）时 `api` 未启动（`''`）、`public` 表 `0`；**正例**：`/ready` 返回 200（`1.20.0`）；`agent_runtime` 执行 `CREATE TABLE` 返回 `permission denied`；容器 `/tmp` 下 wheel 资源定位 `WHEEL_ASSETS True True`；中文与 384 维向量重启新进程回读 `READBACK_OK ... 384`；重复 `migrate` 返回 `already_at_head`；非 root `API_UID=10001` |
| 行为 3/4/5 与四笔优化初跑 | `python -u -m pytest -q tests/test_pg_b2_3_4_desktop_switch_and_backup.py tests/test_desktop_runtime.py tests/test_desktop_startup.py tests/test_pg_b2_1_desktop_pg.py tests/test_chat_interactions.py tests/test_privacy_routing.py tests/test_retrieval_quality.py tests/test_oam_pack.py` | `.pytest-runs/pg04_b23_4_modules.log` | 退出码 `1`，`2 failed, 58 passed in 67.62s` | 原桌面三模块与四笔优化模块全绿；失败 2 条系 `desktop_runtime` 初始未复用 `DotEnvSettingsSource` 导致 `APPROVED_REMOTE_PAYLOADS=[]` 报 `ValidationError` |
| 行为 3/4/5 专项定稿复跑 | `python -u -m pytest -q tests/test_pg_b2_3_4_desktop_switch_and_backup.py` | `.pytest-runs/pg04_b23_4_final_targeted.log` | 退出码 `0`，`8 passed in 1.84s` | 改用 `DotEnvSettingsSource` 子类后 `.env` 复杂 JSON 与业务/隐私设置完整保留，受管键不可覆盖；含 `start_desktop.main()` 损坏指针与身份不符指针零 `Popen`、零 SQLite、中文重试提示验证（注：初补该用例时因缺 `ROOT/scripts` in `sys.path` 报 `ModuleNotFoundError: start_client`，补齐后转绿） |
| 行为 4 隔离桌面 ONNX 512 端到端演练 | `python -u .pytest-runs\verify_b24_desktop_e2e.py` | `.pytest-runs/pg04_b24_desktop_e2e.log` | 退出码 `0`，`13.66s` | 只读 WAL 快照源 SQLite SHA-256 不变；专属 PG16 ONNX 512 卷与容器停止再拉起，端口 `32792 → 32794` 变化后仍绑定同一容器与卷；新进程回读 `['m-0001', 'm-0002']`、图片字节与 512 维向量；增量写入触发回滚守卫 `NEW_WRITES_DETECTED`（`changed=['messages']`） |
| **全量 Python 回归测试** | `python -u -m pytest -q` | `.pytest-runs/pg04_b23_4_full_pytest.log` | 退出码 `0`，`572 passed, 2 skipped, 73 warnings in 796.68s (0:13:16)` | 全仓 572 项通过；73 条均为 Alembic `path_separator` 既有弃用警告，无新增警告 |
| **全仓 Ruff 静态检查** | `.\.testdeps\bin\ruff.exe check --no-cache .` | `.pytest-runs/pg04_b23_4_ruff_final.log` | 退出码 `1`，`Found 17 errors.` | **与基线 17 条完全一致，新增 0 条**（详见第 4 节） |
| 前端 Node 检查 | 未执行 | — | — | 本轮未修改 `static/` 或任何前端 JS/HTML 文件（`git diff --name-only -- static/` 为空） |

## 3. 四笔既有优化保留核验

- **`7fc5232`（DeepSeek 推理与远程 Agent Loop）**：`test_desktop_pg_preserves_unmanaged_dotenv_and_blocks_managed_overrides`（开/关两组）与 `test_desktop_pg_defaults_thinking_and_agent_loop_off` 通过子进程实测验证 `LLM_ENABLE_THINKING`、`REMOTE_AGENT_LOOP_ENABLED` 跨重启保留、缺省保持 `False`，且 `APPROVED_REMOTE_PAYLOADS=[]` 持续阻断 `llm_enabled`；`test_privacy_routing.py` 与 `test_retrieval_quality.py` 全绿。
- **`ad9b78a`（聊天编辑/回退/复制及附件）**：`test_chat_interactions.py` 与 `test_get_session_orders_same_timestamp_messages_by_id_even_on_reverse_insert` 全绿，且在隔离桌面 ONNX 512 重启回读中验证同时间逆序消息顺序与图片字节一致。
- **`5ac4a16` & `1978af4`（OAM 品牌切换/SUN2000 与待补点包/AGC/AVC 别名）**：`test_oam_pack.py` 在全量测试与专项回归中全绿，未改动 `oam_pack.py` 与 `test_oam_pack.py`。

## 4. 静态检查基线对比（存量 vs 新增）

- **本轮新增/改动文件**：初始 Ruff 检出 23 条（22 条 E501 长行 + 1 条 `db.py` F841 未用 `exc`），已全部修复清零，定稿为 **0 条新增**。
- **存量未触碰基线（共 17 条，按规范保留不动）**：`src/support_agent/main.py` 4 条、`src/support_agent/services/agent.py` 2 条、`src/support_agent/services/oam_pack.py` 5 条、`tests/test_oam_pack.py` 6 条（共 14 `E501`、2 `I001`、1 `F841`）。

## 5. 资源清理核验（逐名记录）

| 资源类型 | 名称 | 状态 |
|---|---|---|
| 首个红灯容器 | `smartpv-b23-red-ec43ee21` / `smartpv-b23-red-bf17bc43` | `cleaned`（`residual=''`，临时工作目录已删除） |
| Compose 验证项目 | `smartpv-b23-verify-61b9de7c`（含本地镜像、网络、卷、容器） | `CLEANUP_DOWN_RC=0`，`RESIDUAL_CONTAINERS=''`、`RESIDUAL_VOLUMES=''`、`RESIDUAL_NETWORKS=''`、`CLEAN_CONTEXT_EXISTS=False` |
| 桌面 E2E 实例 | 容器 `smartpv-desktop-pg-0b0342f6d056`、卷 `smartpv-desktop-pgdata-0b0342f6d056` | `container_status='cleaned'`、`volume_status='cleaned'`、`errors=[]`、`DATA_ROOT_EXISTS=False` |
| 取消任务遗留容器 | `smartpv-pgtest-552ff573521d` | 已 `docker rm -f -v` 清理 |
| 全局 `smartpv` 复核 | `docker ps -a --filter "name=smartpv"` / `docker volume ls --filter "name=smartpv"` | **均为 0 残留**；既有 Dify 容器组 **15 个全部正常运行** |

## 6. 未验证项与人工放行边界

以下项目超出本轮隔离环境授权范围，留待 Codex 验收后由人工 HITL 决定：
1. 真实 Windows 冷机双击桌面快捷方式与整机重启后的 Docker Desktop 冷启动耗时和持久化表现；
2. 真实浏览器中的聊天编辑、回退、复制与附件交互体验（本轮仅覆盖后端 API 与存储层）；
3. 真实业务 SQLite 数据库、真实知识库、真实私有 `.env` 与真实 ONNX/远程模型端到端切换核对；
4. 正式 PG 备份保留周期确认（当前 `retention_dry_run=True`，仅演练不删除历史批次）；
5. `git commit`、`git push`、真实切换及部署。

## 7. 回退方式

- 本轮所有改动均停留在本地工作区（基于 `main` / `b197e7b`），未提交亦未修改 `migrations/versions/0001_initial_schema.py`、版本号 `v1.20.0`、`static/` 或任何用户真实数据目录。
- 如需回退，仅在确认无未保存改动后按文件执行 `git checkout -- <file>` 并移除新建未跟踪文件（含本交付报告 `docs/tier2_p0b_pg04_b2_3_4_report.md`、`docs/tier2_p0b_pg04_b2_3_4_review_codex.md`、`.gitattributes`、`scripts/init_runtime_role.sh`、`scripts/ensure_runtime_role.py`、`scripts/switch_desktop_pg.py`、`src/support_agent/desktop_switch.py`、`src/support_agent/services/pg_continuous_backup.py`、`tests/test_pg_b2_3_runtime_entrypoints.py`、`tests/test_pg_b2_3_4_desktop_switch_and_backup.py`、`tests/test_pg_b2_3_4_r1_experiment_and_reset.py`、`tests/test_pg_b2_4_full_switch_e2e.py`）。**注意：当前请保留全部工作等待 Codex 复验，勿执行回退命令。**
- 对于后续已执行真实切换的实例：若 PG 库相对 `switch_baseline` 产生新增写入、同行数内容/归属/附件篡改、知识库变化或回退证据不完整，`evaluate_rollback_safety()` 均会阻断直接回指旧 SQLite 快照，必须先停写并执行增量保护备份。

## 8. PG04-B2.3 + B2.4 R1 集中返修记录（2026-12-25）

针对 [Codex 独立验收报告](tier2_p0b_pg04_b2_3_4_review_codex.md) 列出的四类阻断及配套问题，本轮完成集中返修并补充可复现仓库测试（**原第 1~7 节保留首轮历史日志，本节单列 R1 新实测**）。

### 8.1 R1 根因与架构修复

1. **阻断 1（实验脚本、重置边界与 `db.create_schema` 底层授权）**
   - `src/support_agent/db.py`：`create_schema()` 对 SQLite 增加 `is_legacy_sqlite_allowed()` 校验（未设 `SUPPORT_AGENT_ALLOW_LEGACY_SQLITE=1` 抛 `SQLITE_NOT_ALLOWED` 且不建表），PostgreSQL 永久拒建。
   - `scripts/chunking_experiment.py`：彻底移除 PG 清表逻辑与 SQLite 目标；`run_config()` 通过 `PgDrillSession` 为每组实验创建独立登记的一次性 `chunk_exp_<size>_<overlap>_<hex>` PG16 空库并写临时归属凭证；`_worker()` 强制先验凭证与 `SUPPORT_AGENT_EXPERIMENT_TOKEN`、再校验 `source` 与解析评测集、再校验 18 表全空，并在子进程显式注入绝对 `PYTHONPATH`。
   - `scripts/ingest_smartpv.py`：`--reset` 在 PostgreSQL 下须同时传入 `--confirm-reset-kb-db <db_name>` 且与目标库名完全一致，仅清理知识库索引表（`document_access_grants`、`document_chunks`、`source_documents`），严禁触碰账号、会话、消息、工单与审计表。
2. **阻断 2（完整 18 表 WAL SQLite → PG 切换协调入口）**
   - `src/support_agent/sqlite_pg_migration.py`：新增 `migrate_dataset_to_pg_url()`、`compute_canonical_content_digest()`、`compute_kb_manifest_sha256()`（无删库/删卷操作，安全用于持久实例）。
   - `src/support_agent/desktop_switch.py` & `scripts/switch_desktop_pg.py`：实现 `execute_desktop_sqlite_to_pg_switch()`，真实串联停写/任务/草稿检查 → 只读 WAL 快照 → B2.2 全量预检 → 专属 ONNX 512 持久卷初始化 → `begin_operation` → 单事务 18 表迁移 → 全量规范化对账 → 权限与检索对账 → 真实 `pg_dump -Fc` + `kb_files.zip` 备份 → 独立一次性 `PgDrillSession` `template0` 空库 `pg_restore` 恢复抽检 → 真实 `desktop_server.py` 子进程 `/ready`、`/auth/login`、源随机 ID/二进制 SHA-256 与跨账号 404 核验 → 绑定证据原子发布 `runtime-pointer.json` 并写入 `switch_completed_record`。加固 `publish_runtime_pointer()` 拒绝空源摘要、不完整 18 表基线、缺少/未绑定 `verification_evidence`。
3. **阻断 3（桌面启动隔离检查、并发互斥与完整回退守卫）**
   - `src/support_agent/desktop_switch.py`：修复 `_acquire_switch_lock()` 为 `@contextmanager`（正确转换跨进程 `PermissionError` 为 `DESKTOP_SWITCH_BUSY`）；新增 `evaluate_desktop_startup_state()` 联合核查指针、完成记录、隔离集合、操作日志与实例清单（明确区分从未切换与已切换丢指针 `DESKTOP_POINTER_MISSING_AFTER_SWITCH` / 隔离 `DESKTOP_TARGET_QUARANTINED` / 未决 `DESKTOP_OPERATION_UNFINISHED` / 损坏），并接入 `scripts/start_desktop.py` 启动前及解析端点后双校验（且 `launch_service` 二次拦截非未切换状态设置 `SUPPORT_AGENT_ALLOW_LEGACY_SQLITE=1`）。
   - `evaluate_rollback_safety()` 要求完整 18 表计数、`content_digest` 与 `kb_manifest_sha256` 齐全；任一侧缺失返 `ROLLBACK_EVIDENCE_INCOMPLETE`，行数变化返 `NEW_WRITES_DETECTED`，同行数摘要变化返 `CONTENT_MUTATED_DETECTED`，KB 变化返 `KB_MUTATED_DETECTED`。
4. **阻断 4（真实 PG 自动备份接入应用生命周期与强制校验）**
   - `src/support_agent/main.py`：`lifespan` 不再仅限 SQLite 启动 `backup_loop(settings)`。
   - `src/support_agent/services/automatic_backup.py`：PG 路径直接调用 `run_pg_automatic_backup()`（移除 `pg_batch_required` 空壳返回）。
   - `src/support_agent/services/pg_continuous_backup.py`：新增 `create_pg_backup_batch()`（支持本机 `pg_dump` 或已登记受管容器 `docker exec -e PGPASSWORD`，无工具显式失败 `PG_DUMP_UNAVAILABLE`）与不可绕过的内置 B2.2 字节级校验 `verify_pg_backup_batch()`；空 JSON 清单/缺归档/缺验证器一律失败；`spot_check_pg_registry()` 持久化标记损坏批次 `recoverable: False, corrupt: True` 并刷新 `last_good_batch`，`list_pg_backups()` 仅列出完好可恢复批次；默认 `retention_dry_run=True` 且清理校验 `owner_tag="smartpv-pg-auto-backup"`。
5. **配套修正**
   - 新增 `.gitattributes`（`*.sh text eol=lf`），实测 `git check-attr eol scripts/init_runtime_role.sh` 输出 `eol: lf`。
   - 新增 `scripts/ensure_runtime_role.py`（通过环境变量读取运行角色口令，幂等为存量 PG 卷补建/授权非 DDL `agent_runtime`）。
   - 更新 `README.md` 与 `CHANGELOG.md` `[Unreleased]`。

### 8.2 R1 真实红绿与验证证据

| 验证项 | 实际命令 / 脚本 | 日志文件 | 结果与耗时 | 关键检查点 |
|---|---|---|---|---|
| R1 红灯复现（全部 4 阻断） | `python -u .pytest-runs\repro_b234_r1_red.py` | `.pytest-runs/pg04_b23_4_r1_red.log` | 退出码 `1`（复现全部缺陷） | `CHUNKING_WORKER_DELETES_BEFORE_DATASET=18`、`CREATE_SCHEMA_WITHOUT_FLAG_CREATED_FILE=True`、`RUN_CONFIG_SQLITE_VALIDATOR=SQLITE_NOT_ALLOWED`、`EMPTY_PUBLISH_ACCEPTED=True`、`EMPTY_ROLLBACK -> NO_NEW_WRITES`、`MISSING_DIGEST_ROLLBACK -> NO_NEW_WRITES`、`FAKE_BACKUP_STATUS=ok RECOVERABLE=True`、`SPOT_OK=False LISTED_AFTER_SPOT=1`；确认本机 Windows PATH 无 `pg_dump` |
| 阻断 1 专项 | `python -u -m pytest -q tests/test_pg_b2_3_4_r1_experiment_and_reset.py` | `.pytest-runs/pg04_b23_4_r1_cwd_fix.log`（合并复跑） | 退出码 `0` | `create_schema` 无标志阻断建表；`_worker` 拒动业务 PG；`run_config` 独立一次性 PG16 容器产出 JSON；`ingest_smartpv --reset` 无确认/错库名拒执行、确库名仅清 KB 表保留账号/消息 |
| 阻断 3/4 专项 | `python -u -m pytest -q tests/test_pg_b2_3_4_desktop_switch_and_backup.py` | `.pytest-runs/pg04_b23_4_r1_switch_backup.log` | 退出码 `0`，`10 passed, 9 warnings in 2.63s` | `publish_runtime_pointer` 拒绝空摘要/不完整基线/无操作；并发锁返回 `DESKTOP_SWITCH_BUSY`；已隔离/丢指针零 `Popen` 零 SQLite 回落；空/缺摘要/同行数改内容/改 KB 均阻断回退；空 JSON 清单强制失败、损坏跨重启退出列表且 `last_good_batch` 退回上批 |
| 阻断 2 完整 18 表切换 E2E | `python -u -m pytest -q tests/test_pg_b2_4_full_switch_e2e.py` | `.pytest-runs/pg04_b23_4_r1_full_switch.log` | 退出码 `0`，`1 passed, 3 warnings in 37.42s` | 18 表 WAL SQLite 随机源独有 ID 与二进制附件 → 真实切换（含权限检索、`pg_dump` 批次、独立 `template0` 空库 `pg_restore` 恢复抽检、真实 `desktop_server.py` `/ready` + `/auth/login` + 逆序消息/OAM 二进制 SHA-256 + 跨账号 404）→ 绑定证据发布指针 → 停止重启容器端口变化后二次真实服务回读 → 旧 SQLite 令牌哈希 `SELECT COUNT(*) == 0` |
| 存量卷运行角色幂等补建 | `python -u .pytest-runs\verify_r1_existing_vol_role.py` | `.pytest-runs/pg04_b23_4_r1_old_vol.log` | 退出码 `0` | 隔离旧卷 `smartpv-r1-oldvol-7ee174c7` / `smartpv-r1-oldvol-data-7ee174c7`：`BEFORE_UPGRADE_CONNECT_RC=2` → 两次运行 `created=True` / `created=False` → `AFTER_SELECT_RC=0` → `AFTER_DDL_RC=1 DENIED=True` → 零残留 |
| R1 全量 Python 回归 | `python -u -m pytest -q` | `.pytest-runs/pg04_b23_4_r1_full_pytest.log` | 退出码 `1`，`2 failed, 578 passed, 2 skipped, 85 warnings in 825.87s (0:13:45)` | 2 失败均为 `test_pg_b2_3_4_desktop_switch_and_backup.py` 的 `_run_headless_desktop` 未在 `finally` 恢复 `os.getcwd()` 导致后续测试 cwd 停留在 `tmp_path`（引起 `test_chunking_run_config_uses_isolated_disposable_pg` 缺相对 `PYTHONPATH` 与 `test_synthetic_answer_acceptance` 缺相对路径 `tests/fixtures/answer_acceptance.json`） |
| cwd 污染修复与关联复跑 | `python -u -m pytest -q tests/test_pg_b2_3_4_desktop_switch_and_backup.py tests/test_pg_b2_3_4_r1_experiment_and_reset.py tests/test_reliability_and_recovery.py` | `.pytest-runs/pg04_b23_4_r1_cwd_fix.log` | 退出码 `0`，`23 passed, 13 warnings in 25.66s` | 修复 `_run_headless_desktop` 还原 `os.chdir(prev_cwd)` 及 `chunking_experiment.py` 注入绝对 `PYTHONPATH` 后全部转绿 |
| 最终全仓 Ruff | `.\.testdeps\bin\ruff.exe check --no-cache .` | `.pytest-runs/pg04_b23_4_r1_ruff_final.log` | 退出码 `1`，`Found 17 errors.` | **严格与存量基线 17 条一致，本轮所有修改/新增文件 0 新增** |
| 行尾与差异检查 | `git check-attr eol scripts/init_runtime_role.sh` / `git diff --check` | 终端实测 | 退出码 `0` | `scripts/init_runtime_role.sh: eol: lf`，`git diff --check` 零空白/行尾错误 |

### 8.3 全量测试 `2 skipped` 具体原因核查

1. `tests/test_migrations.py::test_postgresql_real_migration_if_configured` — 跳过原因：`"未提供 TEST_POSTGRES_URL，跳过真实 PostgreSQL 迁移测试"`（真实 PG16 迁移路径已由 `test_pg_b1_pg01`、`test_pg_b2_2`、`test_pg_b2_3_runtime_entrypoints` 与 `test_pg_b2_4_full_switch_e2e` 覆盖）。
2. `tests/test_semantic.py`（L86）— 跳过原因：`"未提供 SEMANTIC_MODEL_PATH，跳过真实模型"`（真实 ONNX 模型未在隔离测试中挂载）。

### 8.4 R1 资源清理与未验项

- **容器与卷清理**：`smartpv-r1-oldvol-7ee174c7` 与 `smartpv-r1-oldvol-data-7ee174c7` 及各测试夹具 `PgDrillSession` / `DesktopPostgresManager` 自建资源全部逐名清理；最终复核 `docker ps -a --filter "name=smartpv"` 与 `docker volume ls --filter "name=smartpv"` **均为 0 残留**；既有 Dify 容器组 **15 个全部正常运行**。
- **未验项（留待人工 HITL 或后续真机验收）**：真实 Windows 冷机双击快捷方式与整机重启、真实浏览器聊天交互、本机真实业务 SQLite/知识库/私有 `.env`/真实 ONNX 与远程模型切换核对、本机无 `pg_dump` 环境下非受管独立 PG 服务的宿主机级原生归档工具部署、正式 PG 备份保留策略确认（当前默认 `retention_dry_run=True`）。
- **停止点**：未提交、未推送、未部署、未切换真实桌面，等待 Codex R1 独立复验。

## 9. PG04-B2.3 + B2.4 R2 集中返修记录（2026-12-25）

针对 [Codex R1 独立复验与 R2 返修卡](tier2_p0b_pg04_b2_3_4_review_codex.md) 列出的四类阻断，本轮完成全部返修、真实入口红绿验证、Compose 镜像工具补全与定稿全量回归（**第 1~8 节保留首轮与 R1 历史记录，本节单列 R2 新实测**）。

### 9.1 R2 根因与核心修复

1. **阻断 1（真实切换 CLI `scripts/switch_desktop_pg.py` 可完整迁移与前置拦截）**
   - `scripts/switch_desktop_pg.py` 新增 `--verify-spec <json>`（仅接收口令环境变量名，禁止明文口令），成功输出 JSON 含 `snapshot_cleanup_status`。
   - `src/support_agent/desktop_switch.py` 在创建任何 Docker 资源前强制校验 `_validate_verify_spec`、`check_switch_preconditions`（检查 `instance.lock`、`pending-tasks.json`、`unsent-drafts.json`）及隔离边界（拒绝默认仓库根及其内置知识库/根下数据库文件）；接入真实子进程回读 `_verify_switched_desktop_app_readback`（`/ready`、登录、消息顺序、附件 SHA-256、越权账号 404）；强制执行**源快照与目标 PG 固定查询 Top-K 比对**、非空召回（无 `rag_ok` 默认 `True`）、`verify_rag_and_permissions` 支持 `embedding_dimension` 动态传参；`_SpecProbeBackend` 支持匹配 `RAGService.query_terms()` 归一化键但不允许任何缺省或伪造向量；新增 `_source_sqlite_fingerprint()` 同时校验主库与伴生 `-wal` 文件 SHA-256，切换窗口内源变更立即拒发并隔离目标；`work_dir` 写入 `owner.json` 并在 `finally` 清理及报告状态。
2. **阻断 2（操作日志、目标身份、两阶段发布与启动门禁统一绑定）**
   - `src/support_agent/desktop_postgres.py`：`initialize_instance()` 新增 `origin: str = "b2_1_managed"` 写入 `postgres-instance.json`，真实切换显式传 `origin="desktop_switch"`，区分 B2.1 兼容测试实例与切换初始化后崩溃。
   - `src/support_agent/desktop_switch.py`：`publish_runtime_pointer()` 改用锁内三阶段（写 `pending_publish_record` → 原子写 `runtime-pointer.json` → 写 `switch_completed_record` 并清 `pending_publish_record` 与 `active_operation`），严格校验 `kind == "switch"`、`state == IN_PROGRESS`、5 项规范化 `target_identity` 完全一致；`read_runtime_pointer()` 拒绝仅含 `mode`/`target_identity` 的简化指针（返回 `DESKTOP_POINTER_INCOMPLETE`）；新增 `recover_incomplete_publish()` 处理发布后崩溃收尾或冲突隔离；`evaluate_desktop_startup_state()` 联合核对指针、完成记录、隔离集合、未决操作与 `origin`。
3. **阻断 3（MVCC 快照一致性备份、目录验证与生命周期自动抽检）**
   - `src/support_agent/services/pg_continuous_backup.py`：`_capture_consistent_snapshot_and_dump()` 使用 `REPEATABLE READ` + `SET TRANSACTION READ ONLY` + `SELECT pg_export_snapshot()` 搭配 `pg_dump -Fc --snapshot=<id>` 确保归档与 18 表计数来自同一 MVCC 视图；在连接数据库前先预检 `pg_dump` 或已登记受管容器，缺失时立即报 `PG_DUMP_UNAVAILABLE`；`_list_pg_archive_catalog()` / `_verify_archive_catalog_has_all_tables()` 经真实 `pg_restore --list` 校验全部 18 张业务表及 `alembic_version` 的 `TABLE DATA`（仅含 `PGDMP` 文件头且摘要匹配的伪造归档必报 `PG_BACKUP_ARCHIVE_INVALID`）；区分 `integrity_verified` 与 `restore_verified`；新增 `verify_batch_restore_in_empty_db()` 适配运行中事件循环并同步更新 `pg-backup-registry.json` 与 `pg-automatic-state.json`；`run_pg_automatic_backup()` 在判定 `not_due` 之前先执行 `spot_check_pg_registry()`，损坏批次立即刷新 `last_good_batch`。
   - `src/support_agent/main.py`：`lifespan` 在 PG 且存在 `pg-backup-registry.json` 时启动即自动执行 `spot_check_pg_registry()`。
   - `src/support_agent/services/automatic_backup.py`：`backup_loop()` 支持可控 `poll_seconds` 与 `clock`。
   - `Dockerfile`：安装 Debian `postgresql-client`（实测 `pg_dump`/`pg_restore` 17.12，兼容 PG16）。
4. **阻断 4（知识库 `--reset` 先验输入/全量嵌入，单事务原子替换并保持授权）**
   - `scripts/ingest_smartpv.py`：新增 `_prepare_staged_documents()` 与 `ingest_corpus_atomic()`，先校验目录/索引/切块并完成全部 `embed_async`，再单事务暂存同名 `DocumentAccessGrant`、清理三张知识库表、写入新文档/片段并恢复同名授权，提交后再失效检索缓存；任何坏输入、嵌入失败或事务中途写入失败均保留原文档、向量片段、授权与全部业务历史。

### 9.2 R2 真实红绿与验证证据

| 验证项 | 实际命令 / 脚本 | 日志文件 | 结果与耗时 | 关键检查点 |
|---|---|---|---|---|
| R2 首红（4 阻断复现） | `python -u .pytest-runs\repro_b234_r2_red.py` | `.pytest-runs/pg04_b23_4_r2_red.log` | 退出码 `0`（复现全部 4 阻断） | 阻断 1：`CLI_RC=1`、`SWITCH_APP_READBACK_FAILED`、`POINTER_EXISTS=False`；阻断 2：`CROSS_TARGET_PUBLISH_ACCEPTED=True`、`MINIMAL_POINTER_MODE=postgres`、`MANIFEST_ONLY_MODE=postgres`；阻断 3：`FAKE_PGDMP_STATUS=ok LISTED=1`、`AFTER_CORRUPT_NOT_DUE=not_due LISTED=0 LAST_GOOD=pg-batch-20231114T221320Z-517f1a09`；阻断 4：缺源路径前先执行 3 条 `DELETE` |
| 定向 R2 + B2.1 首跑 | `python -u -m pytest -q tests/test_pg_b2_3_4_desktop_switch_and_backup.py tests/test_pg_b2_3_4_r1_experiment_and_reset.py tests/test_pg_b2_4_full_switch_e2e.py tests/test_pg_b2_4_r2_backup_lifecycle.py tests/test_pg_b2_1_desktop_pg.py` | `.pytest-runs/pg04_b23_4_r2_targeted.log` | 退出码 `1`，`4 failed, 30 passed, 32 warnings in 160.45s` | B2.1 全绿；阻断 2 全绿；真实 CLI 正常切换、重启回读、错密码与源库变异负例全绿；4 处失败分别为：测试时钟偏移超 24h、`"并"` 为停用词致单字查询空命中、`fallback_query` 去掉 `"的"` 导致探针键未归一化、以及 pytest 同进程 384/512 维度冲突与 `PG_DUMP_UNAVAILABLE` 预检顺序 |
| 定向 4 项修复复跑（第 1 次） | `python -u -m pytest -q`（4 个修复用例） | `.pytest-runs/pg04_b23_4_r2_targeted_retry1.log` | 退出码 `1`，`1 failed, 3 passed, 47 warnings in 60.31s` | 阻断 3 单测、阻断 4 事务回滚与权限检索、真实 CLI 空召回均转绿；真实 `lifespan` + 并发写入 MVCC 恢复校验通过，仅末条未托管假端口先抛 `WinError 1225` 而非 `PG_DUMP_UNAVAILABLE` |
| 备份生命周期预检修复复跑 | `python -u -m pytest -q tests/test_pg_b2_4_r2_backup_lifecycle.py` | `.pytest-runs/pg04_b23_4_r2_backup_retry2.log` | 退出码 `0`，`1 passed, 17 warnings in 34.07s` | 在连接前预检 `pg_dump` 工具后全部断言通过（至此 5 个定向文件 34 项全绿） |
| 真实 Compose 重建与 `postgresql-client` 验证 | `python -u .pytest-runs\verify_b23_compose.py` | `.pytest-runs/pg04_b23_4_r2_compose.log` | 退出码 `0`，`129.27s`（构建 `104.72s`） | `smartpv-b23-verify-28e2f8f5`：负例迁移失败 `api` 未启动且 `0` 表；正例 `/ready` 200、`agent_runtime` DDL 被拒、wheel 资源 `True True`、中文+384 维重启回读、幂等再迁移、UID `10001`；容器内 `pg_dump (PostgreSQL) 17.12` / `pg_restore (PostgreSQL) 17.12` 可用；`agent_runtime` 真实 `pg_dump -Fc` + `pg_restore --list` 及 `create_pg_backup_batch`（`pg_export_snapshot` + `--snapshot`）返回 `COMPOSE_SNAPSHOT_BACKUP_OK 18 1`；清理后零残留 |
| **全仓 Ruff 静态检查** | `.\.testdeps\bin\ruff.exe check --no-cache .` | `.pytest-runs/pg04_b23_4_r2_ruff_final.log` | 退出码 `1`，`Found 17 errors.` | 初跑检出 19 条（2 条本轮长行：`desktop_switch.py:887`、`test_pg_b2_4_r2_backup_lifecycle.py:292`），折行后精确回到存量基线 **17 条**（`main.py` 4、`agent.py` 2、`oam_pack.py` 5、`test_oam_pack.py` 6），**新增 0 条** |
| **定稿后全量 Python 回归** | `python -u -m pytest -q` | `.pytest-runs/pg04_b23_4_r2_full_pytest.log` | 退出码 `0`，`586 passed, 2 skipped, 121 warnings in 948.85s (0:15:48)` | **0 failed**；121 条均为既有 Alembic `path_separator` 弃用警告；2 skipped 为未提供 `TEST_POSTGRES_URL` 与 `SEMANTIC_MODEL_PATH` |
| 差异与行尾核查 | `git diff --check` / `git check-attr eol scripts/init_runtime_role.sh` | 终端实测 | 退出码 `0` | 零空白/行尾错误，`scripts/init_runtime_role.sh: eol: lf`；`0001_initial_schema.py`、`src/support_agent/__init__.py`、`static/` 未改动 |

### 9.3 R2 资源清理与未验证项

- **资源清理**：Compose 项目 `smartpv-b23-verify-28e2f8f5`、`DesktopPostgresManager`、`PgDrillSession` 自建容器/卷/网络/临时目录均已逐项清理；最终复核 `docker ps -a --filter "name=smartpv"`、`docker volume ls --filter "name=smartpv"`、`docker network ls --filter "name=smartpv"` 均为 **0 条**，既有 **15 个 Dify 容器**全部完好运行。
- **未验证项（留待人工 HITL 或真机验收）**：真实 Windows 冷机双击桌面快捷方式与整机重启、真实浏览器聊天交互、真实业务 SQLite/知识库/私有 `.env`/真实 ONNX 与远程模型端到端切换、非受管独立 PG 宿主机级 `pg_dump` 安装部署、正式 PG 备份保留策略确认（当前默认 `retention_dry_run=True`）。
- **停止点**：未提交、未推送、未部署、未切换真实桌面，等待 Codex R2 独立复验。

## 10. PG04-B2.3 + B2.4 架构设计复评后联合实施记录（2026-12-25）

针对 [正式架构设计与实施任务卡](tier2_p0b_pg04_b2_3_4_design.md) 与 [R2 复验结论](tier2_p0b_pg04_b2_3_4_review_codex.md)，本轮从根因层面完成三个模块的联合结构重构，保留 R2 已有正确实现及四笔既有优化（**第 1~9 节保留历史记录，本节单列本轮架构实施实测**）。

### 10.1 架构决定与改动文件

1. **模块一：知识库文档身份与权限管理重构**
   - 新增 `src/support_agent/services/kb_rebuild.py`（`StagedDocument`/`StagedChunk`/`KBRebuildReport`、`KBRebuildConflictError`、`prepare_staged_smartpv_documents`、`apply_staged_kb_rebuild`）：
     - 阶段 A（纯只读/内存）：校验目录、索引与分卷，拒绝输入批内重复 `checksum`，完成全部 `embed_async` 并校验维度与数值有限性；
     - 阶段 B（单写事务）：PostgreSQL 下核对 `SELECT current_database()` 并对涉及行加 `FOR UPDATE` 行锁；彻底取消全表删除与按文件名/路径/顺序合并或复活授权；未纳入本次输入的文档、上传资料、审核案例及其授权完整保留；
     - 同 `checksum` 且来源域（`corpus_id`）及受限章节范围兼容时原地更新，保留 `SourceDocument.id`、全部既有 `DocumentAccessGrant`、`ReviewedCase.document_id` 与重命名场景；
     - 读取 `Message.citations` 与 `ServiceCase.citations` 引用到的 `chunk_id`，按 `(page, content, occ_idx)` 无歧义一一映射原地保留片段 ID、既有 `enabled` 与 `visibility`；任一已引用片段无法无歧义保留即整批拒绝 `KB_CITATION_REMAP_DENIED`；
     - 同名不同内容拒绝 `KB_FILENAME_CONTENT_CONFLICT`；跨权限域拒绝 `KB_IDENTITY_SCOPE_CONFLICT`；受限范围切换拒绝 `KB_RESTRICTED_SCOPE_CHANGED`；无歧义新增文档默认 `private` 且无继承授权；
     - 提交后再失效检索缓存，缓存失败不伪造回滚并记录 `cache_invalidated=False`。
   - 重构 `scripts/ingest_smartpv.py` 对接 `kb_rebuild.py`，移除旧 `drop_all` 与按文件名回填授权逻辑。
2. **模块二：统一冻结、核对与发布协调**
   - 重构 `src/support_agent/desktop_switch.py`：
     - 建库前校验隔离目录归属、互不重叠（`.desktop`/`.backups`/`kb_managed` 不得位于 `kb_dir` 内）及磁盘空间（默认 `3x` 估算，不足报 `SWITCH_INSUFFICIENT_DISK_SPACE`）；
     - 新增 `acquire_desktop_instance_lock()` 全程持有 `.desktop/instance.lock`（固定锁顺序 `instance.lock` → `desktop-switch.lock`），`check_switch_preconditions(..., instance_lock_held=True)` 避免重入；
     - 源 SQLite 使用独立连接 `BEGIN IMMEDIATE` 写保留与另一只读 URI 连接 `create_sqlite_readonly_snapshot` 配合三点指纹校验；`_source_sqlite_fingerprint()` 将不存在或 0 字节 `-wal` 归一化为 `None`，消除只读打开新建空 `-wal` 的误报同时 100% 捕获非空 WAL 帧变化；
     - 新增 `_create_frozen_kb_copy()` 通过 B2.2 归档/恢复创建专属私有冻结副本 `kb_managed/kb-<token>`，服务回读、备份与独立恢复共用该冻结目录，原 KB 保持不动；
     - 回读完成后调用 `_capture_post_probe_baseline()` 确认 16 张非探针表不变、验证新增 `login_sessions` 仅属验证账号、保留审计日志，再以探针后状态作为最终 `switch_baseline` 并生成最终可恢复备份与独立空库恢复抽检；
     - 所有可失败回调之后、写指针之前执行 `_verify_final_consistency_barrier()` 核对主文件/WAL、原 KB、冻结副本与实测恢复摘要（禁止以期望摘要回填缺失实测值），任何增删/改名/等长改写均抛 `KB_MUTATED_DURING_SWITCH`、隔离目标、保留旧指针并清理未发布冻结目录。
   - `src/support_agent/sqlite_pg_migration.py`（`restore_backup_batch`）与 `src/support_agent/services/pg_continuous_backup.py`（`verify_batch_restore_in_empty_db`）补返回实测 `restored_kb_manifest_sha256`（与 `manifest_sha256`）。
   - `src/support_agent/desktop_runtime.py` 在 `SUPPORT_AGENT_MANAGED_KB_DIR` 存在时同时屏蔽 `.env` 中的 `KNOWLEDGE_BASE_DIR`；`scripts/start_desktop.py` 通过 `resolve_managed_kb_dir()` 解析并校验受管目录（缺失或越界报 `DESKTOP_KB_RUNTIME_MISSING`），注入 `desktop_server.py` 子进程；`scripts/switch_desktop_pg.py` JSON 输出新增 `kb_runtime_relpath`、`record_digest`。
3. **模块三：v2 不可变切换记录、统一判定函数与三阶段崩溃恢复**
   - `src/support_agent/desktop_switch.py` 新增 `SWITCH_RECORD_SCHEMA_VERSION = 2`、`canonical_json_bytes()`、`compute_switch_record_digest()`、`build_switch_record()`、`build_switch_record_ref()`、`validate_switch_record()`（显式拒绝 v1 旧指针 `DESKTOP_POINTER_VERSION_UNSUPPORTED`、严查 6 项稳定身份与所有嵌套跨字段一致性及记录摘要）。
   - 新增唯一无副作用判定函数 `inspect_desktop_switch_state()`（供发布、恢复与桌面启动共用），严格执行设计卡真值表；`evaluate_desktop_startup_state()` 仅转发该函数，正常启动不扫描实时库，不把日常新增业务数据误判损坏。
   - `publish_runtime_pointer()` 在锁内按三阶段原子写入：`pending_publish_record`（含 `previous_pointer_ref`）→ 完整 v2 `runtime-pointer.json` → `switch_completed_record` 并清理 `pending`/`active`；`recover_incomplete_publish()` 持锁重读再调同一函数，支持幂等补完与阶段 1 崩溃保护旧指针，冲突/已隔离拒补完。

### 10.2 首红与无 Docker 实测证据

| 验证项 | 实际命令 / 脚本 | 日志文件 | 结果与耗时 | 关键检查点 |
|---|---|---|---|---|
| 三类设计缺陷首红（改码前） | `python -B -u .pytest-runs\repro_design_first_red.py` | `.pytest-runs/pg04_b23_4_design_red.log` | 退出码 `0`（复现全部 3 缺陷） | RED 1：授权由 `[(A,A),(B,B)]` 恶化为 `[(A,A),(A,B)]` 且文档数 `2→1`；RED 2：回读末尾改 KB 1 字节仍 `PUBLISHED=True`、`MATCH=False`；RED 3：仅改完成记录 `source_sqlite_sha256` 仍返回 `postgres` |
| 模块一/二/三无 Docker 专项与桌面回归 | `python -u -m pytest -q tests/test_pg_b2_3_4_design_kb_identity.py tests/test_pg_b2_3_4_design_switch_v2.py tests/test_pg_b2_3_4_desktop_switch_and_backup.py tests/test_desktop_runtime.py tests/test_desktop_startup.py -k "not real_pg16"` | `.pytest-runs/pg04_b23_4_design_nodocker_final.log` | 退出码 `0`，`26 passed, 1 deselected, 20 warnings in 8.58s` | 同名不同内容/重命名/引用保护/受限范围/停用片段/新增私有/撤权不复活/跨权限域拒绝/NaN 拦截；v2 全字段与日志引用变异（含 `source_sqlite_sha256`）全拦且 `start_desktop.main` 零 `Popen`；旧 v1 拒收；真实子进程 `os._exit()` 三阶段异常退出与幂等恢复；WAL 写保留与主文件不变/WAL 变化检测；KB 增/删/改名/等长改写均拦并清冻结副本；磁盘空间不足拒建；受管 KB 锁定 `.env` |
| 额外无 Docker 兼容与 CLI 预检 | `python -u -m pytest -q tests/test_migrations.py tests/test_pg_b2_3_4_r1_experiment_and_reset.py::test_create_schema_requires_explicit_legacy_sqlite_flag tests/test_pg_b2_4_full_switch_e2e.py::test_real_switch_cli_missing_spec_refuses_before_creating_resources` | `.pytest-runs/pg04_b23_4_design_nodocker_extra.log` | 退出码 `0`，`10 passed, 1 skipped, 32 warnings in 15.30s` | `test_migrations.py` 兼容通过（1 skipped 因未设 `TEST_POSTGRES_URL`）；`create_schema` 缺兼容标志拦截；CLI 缺 `--verify-spec` 建库前拒绝 |
| 全仓 Ruff 静态检查 | `.\.testdeps\bin\ruff.exe check --no-cache .` | `.pytest-runs/pg04_b23_4_design_ruff.log` | 退出码 `1`，`Found 17 errors.` | 初跑检出 26 条（含本轮 9 条长行/误删），修复后精确回到存量基线 **17 条**（`main.py` 4、`agent.py` 2、`oam_pack.py` 5、`test_oam_pack.py` 6），**新增 0 条** |
| 差异与受保护文件核查 | `git diff --check` / `git check-attr eol scripts/init_runtime_role.sh` | 终端实测 | 退出码 `0` | 零空白/行尾错误，`scripts/init_runtime_role.sh: eol: lf`；`0001_initial_schema.py`、`src/support_agent/__init__.py`（`v1.20.0`）、`static/` 未改动 |

### 10.3 环境阻塞与待补跑真实 PG16 / Docker 集成项

- **本机 Docker Desktop 引擎状态**：本轮开工前与收尾前两次限时（15s~30s）执行只读 `docker info --format "{{.ServerVersion}} | {{.ContainersRunning}}"` **均持续挂起超时**（已取消无响应探测任务，按禁令**未关闭或重启共享 Docker 引擎**）。
- **明确未完成（绝不以 SQLite/替身冒充通过），待 Docker 恢复后必须补跑**：
  1. `tests/test_pg_b2_3_4_design_kb_identity.py::test_kb_identity_matrix_real_pg16`（真实 PG16 行锁、库名核验与双账号检索）；
  2. `tests/test_pg_b2_3_4_r1_experiment_and_reset.py` 中的真实 PG16 用例；
  3. `tests/test_pg_b2_4_full_switch_e2e.py` 真实 CLI v2 切换、服务子进程与重启回读、错密码/空召回/源变异负例；
  4. `tests/test_pg_b2_4_r2_backup_lifecycle.py`、`tests/test_pg_b2_1_desktop_pg.py`、`tests/test_pg_b2_3_runtime_entrypoints.py`；
  5. `.pytest-runs/verify_b23_compose.py` 受影响镜像构建与运行角色验证；
  6. 全量 `python -u -m pytest -q`（本轮因 Docker 超时无法完成 PG16 夹具测试）。
  7. 只读核查当前 Docker `smartpv` 残留容器/卷清单（本轮因引擎超时未取得新读数）。
- **本轮临时目录清理**：`repro_design_first_red.py` 与各 pytest `tmp_path` 自建临时文件均正常回收，无遗留进程。
- **回退方式**：所有改动仍停留在 `main` / `b197e7b` 未提交工作区（新增 `src/support_agent/services/kb_rebuild.py`、`tests/test_pg_b2_3_4_design_kb_identity.py`、`tests/test_pg_b2_3_4_design_switch_v2.py`）。如需回退，按文件执行 `git checkout -- <file>` 并移除新建未跟踪文件；当前保留全部工作等待 Codex 复验与 Docker 恢复后补跑。
- **停止点**：未提交、未推送、未部署、未正式切换数据库，等待 Codex 独立复验。

## 11. PG04-B2.3 + B2.4 架构复评后联合返修记录（2026-12-29）

针对 [联合返修任务卡](tier2_p0b_pg04_b2_3_4_repair.md) 与 [Codex 独立评审](tier2_p0b_pg04_b2_3_4_review_codex.md)（2026-12-28 章节）指出的模块 A/B/C 缺陷，本轮已完成生产代码修复、正式回归测试补充、无 Docker 与特殊路径验证，并在 Docker Engine（`29.7.2`）恢复后补齐全部真实 PG16、CLI、Compose、备份生命周期、故障注入与定稿全量 Python 回归（**第 1~10 节保留历史记录，本节单列本轮联合返修实测**）。

### 11.1 联合返修设计与改动文件

1. **模块 A：同源冻结字节读取、严格权限域与 1-to-1 片段身份映射**
   - `src/support_agent/services/knowledge_base.py`：新增 `LoadedCorpusDocument`、单次读取 `_load_index` 与 `load_smartpv_corpus_documents`（symlink/越界校验、单次 `read_bytes()` 同字节计算 SHA-256 与解析章节、读后重读核对稳定性否则抛 `KB_SOURCE_UNSTABLE`），消除解析与摘要之间的 TOCTOU；`load_smartpv_corpus` 复用之。顺手修复第 203 行长行（E501）。
   - `src/support_agent/services/kb_rebuild.py`：`prepare_staged_smartpv_documents` 复用单次读取结果；`_is_corpus_scope_compatible` 拒绝空存量切片及非法/缺失 `corpus_id`；新增 `_chunk_identity_key(page, content, section_title, restricted)`；`_match_chunks_preserving_citations` 实行严格唯一 1-to-1 匹配（重复歧义抛 `KB_CHUNK_REMAP_AMBIGUOUS`，先校验历史引用保护 `KB_CITATION_REMAP_DENIED`，再校验逐片段受限范围 `KB_RESTRICTED_SCOPE_CHANGED`，拆分/合并/重叠/丢弃整批拒 `KB_CHUNK_REMAP_UNSAFE`）；`_merge_chunk_metadata` 保留 `visibility`/`enabled`/`restricted`/`corpus_id`。对于无法无歧义映射的旧文档采取保守拒绝策略（需另行版本化处理）。
2. **模块 B：RFC 3986 URI、精确登录回执归因与独立恢复一致性**
   - `src/support_agent/sqlite_pg_migration.py`：`_sqlite_readonly_uri` 改为 `f"{db_path.resolve().as_uri()}?mode=ro"`；新增 `_open_sqlite_readonly` 核验非软链、`is_file()`、`PRAGMA database_list` + `os.path.samefile`（不符抛 `SOURCE_FILE_IDENTITY_MISMATCH`），4 处只读连接全部接入；`read_pg_canonical_dataset` 使用 `REPEATABLE READ` + `SET TRANSACTION READ ONLY`；`restore_backup_batch` 在独立恢复库存活期间计算并返回 `manifest_sha256`、`db_table_counts`、`table_count`、`restored_content_digest`、`restored_kb_manifest_sha256`，并支持可选 `expected_content_digest` / `expected_table_counts`。
   - `src/support_agent/services/pg_continuous_backup.py`：`verify_batch_restore_in_empty_db` 支持可选 `expected_content_digest` / `expected_table_counts`，明确区分“归档自身损坏”与“调用方期望漂移”（期望不符不污染注册表及 `last_good_batch`），补返回完整实测字段。
   - `src/support_agent/desktop_switch.py`：`_hold_sqlite_write_reservation` 拒缺失/软链且不创空源（使用 `as_uri() + "?mode=rw"` + `PRAGMA database_list` + `os.path.samefile`）；新增 `ProbeLoginReceipt`、`ProbeReadbackResult`、`_verify_exact_probe_table_deltas`、`_match_receipts_to_new_rows`；`_verify_switched_desktop_app_readback` 返回内存态登录回执（不落盘原始 Cookie）；重写 `_capture_post_probe_baseline` 核对 18 表集合、16 张非探针表不变、历史 `login_sessions` 与 `audit_logs` 逐行原样保留、新增行与 `login_receipts` 1-to-1 绑定（空凭据时 18 表零变化）；`_verify_final_consistency_barrier` 改为 async 并在发布前重读目标库 18 表核对计数与 `content_digest`；`execute_desktop_sqlite_to_pg_switch` 改用 `sqlalchemy.engine.URL.create("sqlite+aiosqlite", database=...)` 避免解码 `%20`/`#` 并串联上述严格校验；**Docker 恢复补测期间加固 `finally:` 中 `shutil.rmtree` 清理异常隔离**（确保清理阶段抛 `PermissionError` 等异常不覆盖主因如 `KB_MUTATED_DURING_SWITCH`，仍准确记录 `snapshot_cleanup_status="residual"`）。
3. **模块 C：零兜底严格证据贯穿构建、发布、恢复与启动**
   - `src/support_agent/desktop_switch.py`：新增 `_is_strict_int`（`type(val) is int`）、`_is_nonempty_str`、`_validate_table_counts_strict`、`_validate_backup_evidence_strict`、`_verify_restore_result_strict`、`_parse_iso_utc`；`publish_runtime_pointer` 移除全部默认值/回填，`source_wal_sha256`、`snapshot_sha256`、`kb_runtime_relpath`、`backup_evidence` 改为必填关键字参数；`build_switch_record` 与 `validate_switch_record` 实行零兜底、严格类型与跨字段语义一致性校验（发布/构建/检视/恢复/启动共用）；`build_switch_record_ref` 绑定 `backup_batch_id`、`backup_manifest_sha256`、`restored_content_digest`；普通启动继续允许正常业务新增，不要求当前库等于历史切换基线。
4. **正式测试新增与适配**
   - 新建 `tests/test_pg_b2_3_4_repair_abc.py`：在原无 Docker 用例（disabled public 600 字重切分拦截、单次读取中文件替换检测、`corpus_id`/逐片段受限/整批回滚、SQLite 特殊路径 `#`/中文/空格/`%20` 只读 URI 与相邻库隔离、精确登录回执归因、发布缺失证据与严格类型/语义冲突拦截、编排拒绝异常恢复返回值且不写意图、不完整记录拒恢复与启动）基础上，新增 3 条真实 PG16 与组合故障注入用例：`test_module_a_disabled_public_rechunk_via_real_ingest_smartpv_pg16`（真 `ingest_smartpv.py` CLI 800→300 拦截及多角色可见数保持 `0`）、`test_module_b_equal_row_mutation_in_restored_and_target_pg16`（恢复库等行数替换拦于发布前、期望漂移不污染 `last_good_batch`、目标库发布前等行数替换抛 `TARGET_MUTATED_BEFORE_PUBLISH` 并隔离目标）、`test_module_b_kb_mutation_with_cleanup_failure_preserves_root_cause`（KB 改写叠加 `rmtree` `PermissionError` 保留主因 `KB_MUTATED_DURING_SWITCH`）。
   - 更新 `tests/test_pg_b2_3_4_design_switch_v2.py`：适配严格 v2 必填参数、mock 恢复返回值与 `_mk_db()` 的 `sqlalchemy.engine.URL.create`。
   - 更新 `tests/test_pg_b2_3_4_design_kb_identity.py`：步骤 4 将已被引用的 `chk-A` 保持 `restricted: False`，改对未被引用的 `chk-A-dis` 设为 `restricted: True`，使步骤 4（`KB_RESTRICTED_SCOPE_CHANGED`）与步骤 5（`KB_CITATION_REMAP_DENIED`）独立覆盖各自错误码。
   - 更新 `tests/test_pg_b2_3_4_desktop_switch_and_backup.py`：适配 `_bound_backup_ev` 与 `_publish_v2`；残缺基线用例显式传入有效 `backup_evidence=_bound_backup_ev(baseline)`，并将 `_publish_v2` 中 `backup_evidence` 改为按需延迟求值。
   - 更新 `tests/test_pg_b2_3_4_r1_experiment_and_reset.py`：步骤 5 在对齐 `SourceDocument.checksum` 准备原地 `--reset` 验证时，同步将 `DocumentChunk`（SQLAlchemy Core 列名 `metadata`）更新为与 `M1-新.md` 一致的合法语料身份（`page=1`、`content="## 并网\n新语料内容。"`、`corpus_id="smartpv_v2"`、`section_title="并网"`），保留步骤 4 的异内容冲突校验。

### 11.2 首红、无 Docker 与真实 Docker/PG16/全量实测证据

| 验证项 | 实际命令 / 脚本 | 日志文件 | 退出码与耗时 | 关键检查点 |
|---|---|---|---|---|
| 本轮首红复现（改码前） | `python -u .pytest-runs\repro_repair_first_red.py` | `.pytest-runs/pg04_b23_4_repair_red.log` | 前序实测留证 | 复现全部 7 项缺陷：`RED A1`（`ANON_PUBLIC_BEFORE=0 AFTER_SAME_800=0 AFTER_RECHUNK_300=3`）、`RED A2`（`TOCTOU_MATCHES_DISK_SHA=True HAS_OLD_BODY=True`）、`RED B1`（`OPENED_TARGET=db#2.db EXPECTED=2 ACTUAL=1`）、`RED B2`（审计删除/编辑与陌生会话均 `ACCEPTED=True`）、`RED C1`（`MISSING_SNAPSHOT_DECISION=start_postgres`）、`RED C2`（`zero_count`/`missing_count`/`wrong_batch` 均 `OK=True POINTER_RESTORED_TABLE_COUNT=18`） |
| 无 Docker 专项及兼容回归 | `python -u -m pytest -q tests/test_pg_b2_3_4_repair_abc.py tests/test_pg_b2_3_4_design_kb_identity.py tests/test_pg_b2_3_4_design_switch_v2.py tests/test_pg_b2_3_4_desktop_switch_and_backup.py tests/test_desktop_runtime.py tests/test_desktop_startup.py tests/test_migrations.py tests/test_pg_b2_3_4_r1_experiment_and_reset.py::test_create_schema_requires_explicit_legacy_sqlite_flag tests/test_pg_b2_4_full_switch_e2e.py::test_real_switch_cli_missing_spec_refuses_before_creating_resources -k "not real_pg16"` | `.pytest-runs/pg04_b23_4_repair_nodocker.log` | 退出码 `0`，pytest `25.89s`（外层 `29.49s`） | **`52 passed, 1 skipped, 1 deselected, 52 warnings`**（52 warnings 均为既有 Alembic `path_separator` 弃用警告） |
| 特殊路径 `--basetemp` 专项 | `python -u -m pytest -q --basetemp=".pytest-runs\tmp_中文 %20 #path" tests/test_pg_b2_3_4_design_switch_v2.py tests/test_pg_b2_3_4_repair_abc.py` | `.pytest-runs/pg04_b23_4_repair_special_path.log` | 退出码 `0`，pytest `8.59s`（外层 `12.03s`） | **`26 passed in 8.59s`**（`0 failed`）；验证后已删除该临时目录（`TMP_EXISTS=False`） |
| 定向真实 PG16 / CLI / 备份 / B2.1 / B2.3 专项 | `python -u -m pytest -q tests/test_pg_b2_3_4_design_kb_identity.py tests/test_pg_b2_3_4_repair_abc.py tests/test_pg_b2_3_4_r1_experiment_and_reset.py tests/test_pg_b2_4_full_switch_e2e.py tests/test_pg_b2_4_r2_backup_lifecycle.py tests/test_pg_b2_1_desktop_pg.py tests/test_pg_b2_3_runtime_entrypoints.py` | `.pytest-runs/pg04_b23_4_repair_pg16_targeted.log` | 首跑退出码 `1`，`307.80s`（外层 `313.5s`） | **`54 passed, 1 failed, 33 warnings`**；新增 3 条真实 PG16/故障注入用例、真 PG16 身份矩阵、真 CLI 切换正负例、真实 `lifespan` 备份生命周期、B2.1 与 B2.3 全部通过；唯一失败为 `test_ingest_smartpv_reset_atomic_preserves_data_and_grants_on_failures` 夹具更新列名误写为 `chunk_metadata`（实际 DB 列名 `metadata`） |
| 原子 `--reset` 真实 PG16 用例修复复跑 | `python -u -m pytest -q tests/test_pg_b2_3_4_r1_experiment_and_reset.py::test_ingest_smartpv_reset_atomic_preserves_data_and_grants_on_failures` | `.pytest-runs/pg04_b23_4_repair_r1_reset_retry.log` | 退出码 `0`，`10.59s`（外层 `15.81s`） | 修复 Core 列名 `metadata` 并对齐真实切分正文 `'## 并网\n新语料内容。'` 后 **`1 passed, 10 warnings`**（至此上述 7 个定向文件 55 项全绿） |
| **真实 Docker Compose 重建与角色验证** | `python -u .pytest-runs\verify_b23_compose.py` | `.pytest-runs/pg04_b23_4_repair_compose.log` | 退出码 `0`，`123.55s`（外层 `126.1s`） | 项目 `smartpv-b23-verify-918c9b69`：`BUILD_RC=0`（`96.30s`）、负例迁移失败 `api` 未起且 `0` 表、正例 `/ready` `200`（`1.20.0`）、`agent_runtime` DDL 被拒、wheel 资源齐全、中文+384 维重启回读、幂等再迁移、UID `10001`、容器内 `pg_dump`/`pg_restore` `17.12` 可用、`COMPOSE_SNAPSHOT_BACKUP_OK 18 1`、清理后零残留 |
| **定稿全量 Python 回归** | `python -u -m pytest -q` | `.pytest-runs/pg04_b23_4_repair_full_pytest.log` | 退出码 `0`，`1139.47s (0:18:59)`（外层 `1145.3s`） | **`618 passed, 2 skipped, 124 warnings`**（`0 failed`；124 warnings 均为既有 Alembic `path_separator` 弃用警告） |
| 全仓 Ruff 静态检查（定稿后） | `.\.testdeps\bin\ruff.exe check --no-cache . --statistics` | `.pytest-runs/pg04_b23_4_repair_ruff.log` | 退出码 `1` | **`Found 17 errors.`**（`14 E501, 2 I001, 1 F841`，与基线精确一致，**新增 `0` 条**） |
| 本轮触及 10 文件 Ruff 复检 | `.\.testdeps\bin\ruff.exe check --no-cache <10 files>` | 终端实测 | 退出码 `0` | **`All checks passed!`** |
| 差异、行尾与受保护文件检查 | `git diff --check` / `git check-attr eol scripts/init_runtime_role.sh` / 受保护路径 `git diff --name-only` | 终端实测 | 退出码 `0` | 零空白/行尾错误，`scripts/init_runtime_role.sh: eol: lf`；`0001_initial_schema.py`、`src/support_agent/__init__.py`、`static/` 无改动 |

### 11.3 跳过原因与剩余未验证项

- **定稿全量 `2 skipped` 具体原因**（与 R1/R2 一致，`-q` 汇总日志仅标 `s`）：
  1. `tests/test_migrations.py::test_postgresql_real_migration_if_configured` — 未提供 `TEST_POSTGRES_URL`（真实 PG16 迁移与回读已由 PG01、B2.2、B2.3、Compose 与本轮定向/全量套件覆盖）。
  2. `tests/test_semantic.py`（L86）— 未提供 `SEMANTIC_MODEL_PATH`（真实本地 ONNX 模型未在隔离测试中挂载）。
- **Docker 恢复说明**：前序无 Docker 阶段因管道不可达未执行 PG16/Compose/全量测试；Codex 拉起 Docker Desktop 后，本轮已确认 `ServerVersion=29.7.2` 并完整补跑 10.3 节全部真实 PG16、CLI、Compose、备份生命周期、故障注入与全量回归。
- **剩余未验证项（人工 HITL / 真机验收范畴）**：
  1. 真实 Windows 冷机双击桌面快捷方式与整机重启；
  2. 真实浏览器聊天与管理中心端到端交互；
  3. 本机真实业务 SQLite/知识库/私有 `.env`/真实 ONNX 与远程模型切换；
  4. 非受管独立 PG 服务的宿主机级 `pg_dump`/`pg_restore` 部署；
  5. 正式 PG 备份保留策略确认（当前默认 `retention_dry_run=True`）。

### 11.4 资源前后清单、剩余风险与回退方式

- **Docker 资源前后对比**：
  - 跑前：`ServerVersion=29.7.2`、`ContainersRunning=15`、`Containers=16`（15 个运行中 Dify 容器 + 1 个 3 个月前已退出 `docker-init_permissions-1`），`smartpv` 容器/卷/网络均为 **0**，`pgvector/pgvector:pg16`（`9b05db12a354`）在位。
  - 跑后：`ServerVersion=29.7.2`、`ContainersRunning=15`、`Containers=16`（同样 15 个 Dify 容器保持运行 + 1 个历史退出 `docker-init_permissions-1`），`smartpv` 容器/卷/网络均为 **0**。
- **本地临时资源**：特殊路径临时目录 `.pytest-runs/tmp_中文 %20 #path` 已删除并确认不存在（`TMP_EXISTS=False`）；Compose 临时构建目录 `CLEAN_CONTEXT_EXISTS=False`；未触碰真实业务库、日常知识库、备份、私有 `.env` 及桌面快捷方式；未关闭或重启共享 Docker。
- **剩余风险**：旧文档若无法无歧义 1-to-1 映射片段身份，会被保守拒绝并需另行版本化迁移；`retention_dry_run` 默认仍为 `True`；以上人工真机与真实数据切换项待 HITL 验收。
- **回退方式**：所有改动仍停留在 `main` / `b197e7b` 未提交工作区（本轮新增 `tests/test_pg_b2_3_4_repair_abc.py`，共 43 项工作树条目，保留前序全部未提交成果）。如需仅回退本轮改动，按 11.1 节所列文件逐个核对差异并移除该新建测试文件；切勿无差别重置工作树。
- **停止点**：未提交、未推送、未部署、未真实切换数据库，停下等待 Codex 独立验收。

## 12. PG04-B2.3 + B2.4 第二轮联合返修交付记录（2026-12-29）

针对 [第二轮联合返修任务卡](tier2_p0b_pg04_b2_3_4_repair2.md) 与 [Codex 2026-12-29 独立复验结论](tier2_p0b_pg04_b2_3_4_review_codex.md#2026-12-29联合返修第-11-节独立复验退回) 指出的两个阻断缺陷与四类相邻边界，本轮在不推倒重构的前提下完成统一修复、正式回归矩阵固化与定稿全量 Python 回归（**第 1~11 节保留历史实测记录，本节单列第二轮联合返修交付**）。

### 12.1 设计决策与实际改动清单

1. **模块一：切换全程停写与最终一致性窗口**
   - `src/support_agent/sqlite_pg_migration.py`：新增 `lock_and_read_pg_canonical_dataset()`（`@asynccontextmanager`），在独立 `NullPool` 连接的 `REPEATABLE READ` + `READ ONLY` 事务内设置 `SET LOCAL lock_timeout` 并按 `sorted(table.name)` 固定顺序对全部 18 张业务表执行 `LOCK TABLE ... IN SHARE MODE`（超时/锁冲突抛 `TARGET_PG_WRITE_CONFLICT`），核对 `current_database()` 与 `vector(<dim>)`，在同事务内读全表规范化并在三阶段指针发布期间持续持锁；兼容测试对 `read_pg_canonical_dataset` 的 monkeypatch。
   - `src/support_agent/desktop_switch.py`：
     - 移除 `_hold_sqlite_write_reservation()` 中只读文件 `yield False` 回退路径；只读或无法取得有效 `BEGIN IMMEDIATE` 锁一律拒绝（`SWITCH_WRITE_RESERVATION_UNAVAILABLE` / `SWITCH_BLOCKED_SOURCE_ACTIVE`），异常/取消/成功均释放连接且不掩盖主因。
     - `execute_desktop_sqlite_to_pg_switch()` 使用 `ExitStack` 统一管理全程锁序：**`instance.lock` → SQLite `BEGIN IMMEDIATE` → PG 18 表短事务 `SHARE` 锁 / `desktop-switch.lock` → `.backups/pg-automatic.lock`**，将源库写保留从“仅拍快照”延长覆盖到预检、迁移、回读、候选备份、独立恢复、最终 PG 一致读取、三阶段指针落盘及候选备份收尾完成。
     - 显式拒绝 `unverified_online_source=True` 并在返回中附 `stop_write_evidence`（注明离线合成源边界与未验证的真实在线条件）。
     - 拆分 `_verify_final_target_dataset()` 与 `_verify_final_file_and_kb_state()`，在最后一次耗时 PG 回读完成之后再次核实源物理身份、主库+WAL、快照文件本身、原 KB、冻结副本与恢复 KB 摘要，以及目标库名与实例清单身份。
2. **模块二：候选备份与正式恢复点分离及幂等崩溃收尾**
   - `src/support_agent/services/pg_continuous_backup.py`：
     - 新增 `PG_PENDING_DIRNAME = ".pending"`、`PG_CANDIDATE_MANIFEST = "candidate-manifest.json"` 与 `load_pg_backup_registry_strict()`（损坏登记必抛 `PG_BACKUP_REGISTRY_CORRUPTED`，绝不当空表）。
     - `spot_check_pg_registry()` 与 `verify_batch_restore_in_empty_db()` 写回统一持 `pg-automatic.lock` 并严格读盘，防止并发丢写或覆盖损坏登记。
     - 新增 `create_switch_candidate_backup()`（隔离在 `.backups/.pending/<operation_id>/<batch_id>` + 私有 `candidate-manifest.json`，不碰正式登记/状态/抽检/保留策略）、`verify_switch_candidate_restore()`（独立 `template0` 空库核验期望计数与摘要，区分归档损坏与调用方期望漂移，仅更新私有清单）与 `promote_switch_candidate_backup()`（持锁检查双存在冲突/同 ID 异摘要冲突、同卷原子 `rename`、幂等追加保留并发新增批次、刷新 `last_good_batch` 不倒退、尽力清理空 `.pending/<op_id>`）。
   - `src/support_agent/desktop_switch.py`：
     - 扩展 `DesktopSwitchDecision`（增加 `pending_backup_registration` 与 `recoverable_finalization`）、`load_operation_state()`、`publish_runtime_pointer()`（Phase 1/Phase 3 同份日志原子写入 `pending_backup_registration` 与 `requires_source_target_recheck`）。
     - `inspect_desktop_switch_state()` 在 `pending_backup_registration` 未清之前统一返回 `recoverable_finalization`（`DESKTOP_BACKUP_FINALIZATION_PENDING`），冲突返回 `stop`（`DESKTOP_BACKUP_FINALIZATION_CONFLICT`），业务启动零 `Popen`。
     - 新增 `finalize_pending_backup_registration()` 并整合进 `recover_incomplete_publish()`：Phase 1 仅意图崩溃保护旧指针；Phase 2 已写指针未完成在 `requires_source_target_recheck=True` 时重核源/KB/目标未漂移（无法证明报 `DESKTOP_RECOVERY_DRIFT_UNVERIFIED`）；Phase 3 已完成待登记支持移动前后、登记前后、状态刷新前后与清标记前后全部幂等恢复。
     - 写指针后跟踪 `pointer_written`（含重读磁盘指针确认），一旦本 `operation_id` 的指针落盘，后续异常**禁止**隔离目标、**禁止**删除冻结 KB、**禁止**回退 SQLite。
3. **模块三：四类相邻边界集中关闭**
   - **3A 整批冻结**（`src/support_agent/services/knowledge_base.py`）：`load_smartpv_corpus_documents()` 分三阶段冻结索引字节、分卷目录条目列表（仅列 `split_dir`，不扫无关目录）与全部分卷字节；统一基于冻结字节解析；全部解析完成后整批复核索引、目录集合与所有分卷字节（拦截解析 M2 时替换 M1、改索引、增删改名分卷，抛 `KB_SOURCE_UNSTABLE`）。
   - **3B 回执唯一归属**（`src/support_agent/desktop_switch.py:_match_receipts_to_new_rows`）：校验回执与新增会话 `token_hash` 均合法无重复且**集合完全相等**，逐条消费并唯一归属登录审计、账号、时间与有效期，错误信息不泄露凭据与令牌。
   - **3C 双向路径隔离与受管 KB 归属**（`scripts/switch_desktop_pg.py`、`src/support_agent/desktop_switch.py`）：CLI 传原始未 `resolve()` 路径；预检先查原始路径软链与 Windows 目录联接（`os.path.isjunction`），再双向禁止源 KB 与 `.desktop`/`.backups`/`kb_managed`/内置 KB 相互包含及源库越位（保留正常同根兄弟目录）；`_is_valid_managed_kb_relpath()` 限定专属 `kb_managed/kb-<token>`（拒绝 `.`、根、他操作副本）；`_create_frozen_kb_copy()` 写同级侧车 `.owner.json` 且 `build_switch_record_ref()` 写入 `kb_runtime_relpath`，`resolve_managed_kb_dir()` 强制验证独立于指针的归属依据。
   - **3D 证据完整性与严格原始类型**（`src/support_agent/desktop_switch.py`）：`_validate_target_identity()` 校验原始非空 `str` 与严格 `int` 及 `embedding_signature`；`build_switch_record()` 与 `validate_switch_record()` 强制校验 ISO 时间、`kb_runtime_relpath`、显式存在的 `source_wal_sha256` 键（区分缺失与显式 `null`）、必填非负整数 `revoked_login_sessions`/`probe_session_rows`（且 `probe_session_rows == login_sessions` 基线），并在构建/读取前核验拒绝 `verification_evidence` 中冲突的 `backup_batch_id`/`backup_manifest_sha256`（封存仅留唯一来源）；重算摘要后语义冲突仍被拒绝。
4. **正式测试新增与最小适配**
   - 新增 `tests/test_pg_b2_3_4_repair2.py`：完整固化首红 6 项反例与模块一/二/三全量边界、并发、双批次、崩溃与幂等恢复矩阵。
   - 最小适配 `tests/test_pg_b2_3_4_repair_abc.py`、`tests/test_pg_b2_3_4_design_switch_v2.py`、`tests/test_pg_b2_3_4_desktop_switch_and_backup.py`（补齐必填会话计数、适配候选备份 mock 与受管 KB 侧车归属），以及 `tests/test_pg_b2_4_full_switch_e2e.py::test_switch_source_mutation_during_window_refuses_and_quarantines`（接受全程 `BEGIN IMMEDIATE` 锁拒并发写入并断言源库无 `mut-1` 行写入）。

### 12.2 首红、定向与定稿全量实测证据

| 验证项 | 实际命令 / 脚本 | 日志文件 | 退出码与耗时 | 关键检查点 |
|---|---|---|---|---|
| **首红复现（改码前）** | `python -u -m pytest -q tests/test_pg_b2_3_4_repair2.py` | `.pytest-runs/pg04_b23_4_repair2_red.log` | 退出码 `1`，`64.57s`（外层 `67.18s`） | **`6 failed, 9 warnings`**：阻断 1 晚到 SQLite 提交仍发布成功；阻断 2 失败候选 B 混入正式登记；3A/3B/3C/3D 全部命中真实缺陷 |
| 定向 10 文件回归（首跑） | `python -u -m pytest -q tests/test_pg_b2_3_4_repair2.py tests/test_pg_b2_3_4_repair_abc.py tests/test_pg_b2_3_4_design_kb_identity.py tests/test_pg_b2_3_4_design_switch_v2.py tests/test_pg_b2_3_4_desktop_switch_and_backup.py tests/test_pg_b2_3_4_r1_experiment_and_reset.py tests/test_pg_b2_4_full_switch_e2e.py tests/test_pg_b2_4_r2_backup_lifecycle.py tests/test_pg_b2_1_desktop_pg.py tests/test_pg_b2_3_runtime_entrypoints.py` | `.pytest-runs/pg04_b23_4_repair2_targeted.log` | 退出码 `1`，`369.59s`（外层 `374.39s`） | **`83 passed, 3 failed, 74 warnings`**：3 处分别为测试包裹旧名 `verify_batch_restore_in_empty_db`、Windows 下 `S_IREAD` 未触发 SQLite `readonly`（改用受控 `OperationalError` 验证拒绝分支）、以及旧并发用例写入被全程 `BEGIN IMMEDIATE` 直接锁拒 |
| 3 条修正用例复跑 | `python -u -m pytest -q <3 tests>` | `.pytest-runs/pg04_b23_4_repair2_retry.log` | 退出码 `0`，`59.63s`（外层 `62.25s`） | **`3 passed, 8 warnings`**（至此定向 10 文件 **86 项全绿**） |
| Compose 构建链说明 | 复用第 11 节已验结果 | `.pytest-runs/pg04_b23_4_repair_compose.log`（第 11 节） | 复用（退出码 `0`，`123.55s`） | 本轮未修改 `Dockerfile`、`docker-compose.yml`、`scripts/init_runtime_role.sh`、`pyproject.toml`，按任务卡说明复用第 11 节 `pg_dump`/`pg_restore` `17.12` 与 `COMPOSE_SNAPSHOT_BACKUP_OK 18 1` 证据 |
| **定稿全量 Python 回归** | `python -u -m pytest -q` | `.pytest-runs/pg04_b23_4_repair2_full_pytest.log` | 退出码 `0`，`1066.65s (0:17:46)`（外层 `1070.2s`） | **`628 passed, 2 skipped, 145 warnings`**（`0 failed`；145 warnings 均为既有 Alembic `path_separator` 弃用警告） |
| 全仓 Ruff 统计（定稿后） | `.\.testdeps\bin\ruff.exe check --no-cache . --statistics` | `.pytest-runs/pg04_b23_4_repair2_ruff.log` | 退出码 `1` | **`Found 17 errors.`**（`14 E501, 2 I001, 1 F841`，与基线精确一致，**新增 `0` 条**） |
| 本轮改动/新增 10 文件 Ruff | `.\.testdeps\bin\ruff.exe check --no-cache <10 files>` | 终端实测 | 退出码 `0` | **`All checks passed!`** |
| 差异、行尾与受保护文件检查 | `git diff --check` / `git check-attr eol scripts/init_runtime_role.sh` / 受保护路径 `git diff --name-only` | 终端实测 | 退出码 `0` | 零空白/行尾错误，`scripts/init_runtime_role.sh: eol: lf`；`0001_initial_schema.py`、`src/support_agent/__init__.py`（`v1.20.0`）、`static/` 无改动 |

### 12.3 成功、失败、并发与崩溃恢复矩阵（故障后磁盘状态）

| 场景类别 | 覆盖点与实测结论 | 故障后持久状态 / 恢复结果 |
|---|---|---|
| 最终回读及三阶段写盘并发 | 真实 PG16 下 `final_pg_read`、`intent`、`pointer`、`completed` 四个时点第二 SQLite 连接 `timeout=0` 写入全部被锁拒；旧 `test_switch_source_mutation_during_window` 中途写入亦被锁拒且源库无 `mut-1` 行 | 切换完成后释放锁、保留 WAL 模式；候选备份已晋升并从正式目录成功独立恢复 |
| PG 写冲突 / DELETE 日志 / 只读源 | 并发 `ACCESS EXCLUSIVE` 表锁下 `lock_and_read_pg_canonical_dataset` 超时抛 `TARGET_PG_WRITE_CONFLICT`；经典 `DELETE` 日志模式持锁拦写且模式/原行不变；只读源报 `SWITCH_WRITE_RESERVATION_UNAVAILABLE` | 不写新意图、不发布、不污染正式备份 |
| 双批次 A 成功 + B 漂移 | 正式批次 A 已通过独立恢复；生成候选 B 前等行数改写目标消息 | B 隔离在 `.backups/.pending/<op>/`，抛 `SWITCH_RESTORE_CHECK_FAILED`；正式登记仅有 A，连续两次 `spot_check_pg_registry` 后 `last_good_batch` 仍为 A |
| 候选晋升崩溃（`os._exit`） | 真实子进程覆盖 `after_move`、`after_registry`、`after_state`（且预置旧正式批次 A） | 收尾前状态机返 `recoverable_finalization`（禁启）；第 1 次恢复返回 `finalized`，第 2 次返回 `already_finalized`；正式登记 `[A, B]` 无重复、不丢 A、`pending_backup_registration=None` |
| 冲突与损坏登记 | 候选+正式双存在抛 `PG_BACKUP_CANDIDATE_CONFLICT`；同 ID 异摘要抛 `PG_BACKUP_REGISTRY_CONFLICT`；损坏登记抛 `PG_BACKUP_REGISTRY_CORRUPTED`（不当空表） | 双方目录与原正式登记均保留现场不被误删或覆盖 |
| 写指针后异常保护 | `finalize_pending_backup_registration` 抛 `SIMULATED_CRASH_AFTER_MOVE` | `runtime-pointer.json` 与 `kb_managed/kb-pp` 完整保留，`quarantined_targets == {}`，未走普通失败隔离或删除 |
| 边界 3A/3B/3C/3D | 解析 M2 换 M1/改索引/增删改名全抛 `KB_SOURCE_UNSTABLE`；重复回执配陌生会话抛 `SWITCH_POST_PROBE_DRIFT`（0/1/2 账号正例通过）；双向路径包含/Windows 目录联接（`mklink /J`）/点号/未登记受管副本全拒（兄弟目录放行）；7 项证据冲突/缺键/重算摘要全拦 | 错误场景零指针发布、零业务 `Popen`、旧指针安全 |

### 12.4 跳过原因、Docker 资源前后盘点、未验证项与剩余风险

- **定稿全量 `2 skipped`**：与 R1/R2 及第 11 节一致——未提供 `TEST_POSTGRES_URL`（`test_migrations.py::test_postgresql_real_migration_if_configured`）与未提供 `SEMANTIC_MODEL_PATH`（`test_semantic.py` L86）。
- **Docker 资源前后盘点**：
  - 跑前：`ServerVersion=29.7.2`、`ContainersRunning=15`、`Containers=16`（15 个运行中 Dify + 1 个 3 个月前已退出 `docker-init_permissions-1`），`smartpv` 容器/卷/网络均为 **0**。
  - 跑后：`ServerVersion=29.7.2`、`ContainersRunning=15`、`Containers=16`，`smartpv` 容器/卷/网络均为 **0**（未关闭或重启共享 Docker）。
- **未验证项（人工 HITL / 真机 / 硬件范畴）**：真实 Windows 冷机双击桌面快捷方式与整机重启、真实浏览器端到端交互、真实业务 SQLite/知识库/私有 `.env`/真实 ONNX 与远程模型切换、真实 Windows 物理断电、非受管宿主机 `pg_dump`/`pg_restore` 部署及正式 PG 备份保留策略确认（默认 `retention_dry_run=True`）。
- **剩余风险**：真实桌面客户端外部在线任务与草稿无法由离线切换脚本自动证明已停写（当前已明确标注并拒绝对 `unverified_online_source=True` 执行切换）；若旧文档无法无歧义 1-to-1 映射片段身份将被保守拒绝；若切换后出现 `recoverable_finalization` 需先执行恢复收尾再启动桌面服务。
- **回退方式与停止点**：全部改动保留在 `main` / `b197e7b` 未提交工作区（45 项条目，本轮新增 `tests/test_pg_b2_3_4_repair2.py` 与 `docs/tier2_p0b_pg04_b2_3_4_repair2.md`）。未暂存、未提交、未推送、未部署、未真实切换数据库，停下等待 Codex 独立复验。

## 13. PG04-B2.3 + B2.4 最后一轮集中收尾返修记录（2026-12-29）

针对 [收尾返修任务卡](tier2_p0b_pg04_b2_3_4_closeout.md) 与 [Codex 2026-12-29 第二轮复验结论](tier2_p0b_pg04_b2_3_4_review_codex.md#2026-12-29第-12-节第二轮联合返修独立验收退回) 限定的两类核心问题，本轮在不推倒重构、不扩大范围的前提下完成精准修复、正式测试固化与定稿全量回归（**第 1~12 节保留历史实测记录，本节单列本轮收尾实测**）。

### 13.1 两类问题根因、修复方式与改动文件

1. **核心问题一：异常中断后的未完成切换恢复缺少全程停写与运行 KB 核验**
   - **根因**：正常切换已全程持 `instance.lock`、SQLite `BEGIN IMMEDIATE` 与 PG 表级 `SHARE` 锁，但 `recover_incomplete_publish()` 在 `runtime-pointer.json` 已写、完成记录未写的情况下，未重新取得 SQLite 写保留锁与覆盖完成写盘的 PG 表锁，也未核对受管冻结 KB 副本 `kb_managed/kb-<token>` 的实际清单摘要，导致恢复期间第二写者可提交写入或受管 KB 被篡改后仍返回 `finalized`。
   - **修复**（`src/support_agent/desktop_switch.py`）：
     - 保持外层 `recover_incomplete_publish()` 只获取一次 `acquire_desktop_instance_lock(root)`，提取 `_recover_incomplete_publish_under_instance_lock()`、`_complete_locked_switch_recovery()` 与 `_promote_pending_backup_under_switch_lock()`。
     - 严格按固定锁序持锁：**`instance.lock` → SQLite `BEGIN IMMEDIATE` → PG 18 表短事务 `SHARE` 锁 → `desktop-switch.lock` → `.backups/pg-automatic.lock`**；若当前线程已在事件循环内，通过 `ThreadPoolExecutor(max_workers=1)` 独立运行异步事务避免嵌套循环冲突。
     - 锁内重读状态与指针确认仍为同一 `operation_id`/`record_digest` 的 `recoverable_publish`，复用 `_verify_final_target_dataset()` 核验目标身份与 18 表规范化内容摘要；在临近完成落盘前核对源 SQLite 主文件与 WAL、原始 KB 与 `resolve_managed_kb_dir()` 解析出的受管冻结 KB 清单摘要（不依赖崩溃后已清理的临时快照），并在 PG 事务锁仍持有期间完成 `switch_completed_record` 与 `pending_backup_registration` 原子落盘，退出 PG 锁后再晋升候选备份。
     - 保留原同步调用兼容性（如无 `requires_source_target_recheck` 的单测路径）、`recoverable_finalization`（仅剩备份登记收尾）与已完成切换后的普通启动（不增加日常全库扫描）。
2. **核心问题二：自动备份开启内联独立恢复时重复获取文件锁且失败后登记残留**
   - **根因**：`run_pg_automatic_backup()` 外层已持有非重入 `PG_BACKUP_LOCK`，开启 `verify_restore_in_empty_db=True` 后先追加正式登记再调用 `verify_batch_restore_in_empty_db()`，后者写回时再次获取同一文件锁引发 `[Errno 13] Permission denied`，清理删除目录后正式登记仍残留 `recoverable=True`。
   - **修复**（`src/support_agent/services/pg_continuous_backup.py`）：
     - 提取无锁私有函数 `_restore_and_verify_batch_in_empty_db()`（显式接收 `batch_dir`、`batch_id`、`expected_manifest_sha256`、向量配置与可选期望值），复用 `PgDrillSession` 与 `restore_backup_batch`，不获取 `PG_BACKUP_LOCK`、不依赖预先登记、不写正式登记或状态；`verify_batch_restore_in_empty_db()` 与 `verify_switch_candidate_restore()` 共同复用之并保留既有对外契约。
     - 重排 `run_pg_automatic_backup()`（外层仅持锁一次）：归档与 `pg_restore --list` 校验 → 可选 `batch_verifier` → **按开关先执行 `_restore_and_verify_batch_in_empty_db()`** → 全部通过后才追加正式登记（准确写入 `restore_verified`）、执行既有保留策略与更新 `last_good_batch`。失败时仅清理本次新建目录，保留上一好批次，正式登记与磁盘目录完全一致；保持默认 `verify_restore_in_empty_db=False` 与 `retention_dry_run=True`。
3. **正式测试新增**：
   - 新增 `tests/test_pg_b2_3_4_closeout.py`：固化两条真实 PG16 + SQLite WAL 用例（`test_closeout_incomplete_publish_recovery_protection` 覆盖运行 KB 漂移拒补完、原 KB 漂移拒补完、独立 Python 子进程 SQLite 写入锁拒、独立 PG 连接 `55P03` 锁拒、还原后成功补完与重复恢复幂等；`test_closeout_auto_backup_inline_empty_db_restore_single_lock` 在同一隔离 PG16 依次验证关闭内联恢复、开启真实空库恢复、模拟第 3 批失败及 `spot_check_pg_registry` 核对）。

### 13.2 首红、定向与定稿全量实测证据

| 验证项 | 实际命令 / 脚本 | 日志文件 | 退出码与耗时 | 关键检查点 |
|---|---|---|---|---|
| **首红复现（改码前）** | `python -u -m pytest -q tests/test_pg_b2_3_4_closeout.py` | `.pytest-runs/pg04_b23_4_closeout_red.log` | 退出码 `1`，`49.58s`（外层 `52.79s`） | **`2 failed, 8 warnings`**：问题一受管 KB 漂移（`extra_managed.md`）未抛异常直接 `finalized`；问题二内联恢复实测报错 `PG automatic backup failed: [Errno 13] Permission denied (cleanup=cleaned)` |
| 收尾定向 6 文件回归（首跑） | `python -u -m pytest -q tests/test_pg_b2_3_4_closeout.py tests/test_pg_b2_3_4_repair2.py tests/test_pg_b2_4_r2_backup_lifecycle.py tests/test_pg_b2_4_full_switch_e2e.py tests/test_pg_b2_3_4_design_switch_v2.py tests/test_pg_b2_3_4_desktop_switch_and_backup.py` | `.pytest-runs/pg04_b23_4_closeout_targeted.log` | 退出码 `1`，`324.83s`（外层 `327.53s`） | **`38 passed, 1 failed, 75 warnings`**：自动备份单锁开关正反例、全部 `repair2`、备份生命周期、真实 CLI 切换与重启全绿；唯一失败为测试辅助 `_test_pg_update_blocked` 在运行中事件循环内直接调 `asyncio.run` |
| 异常恢复停写保护用例复跑 | `python -u -m pytest -q tests/test_pg_b2_3_4_closeout.py::test_closeout_incomplete_publish_recovery_protection` | `.pytest-runs/pg04_b23_4_closeout_retry.log` | 退出码 `0`，`31.83s`（外层 `35.54s`） | 改为 `ThreadPoolExecutor` 后 **`1 passed, 4 warnings`**（SQLite 独立进程锁拒 + PG 写锁拒 + 双 KB 漂移拒 + 还原补完与重复恢复幂等全通过） |
| **定稿全量 Python 回归** | `python -u -m pytest -q` | `.pytest-runs/pg04_b23_4_closeout_full_pytest.log` | 退出码 `0`，`1174.66s (0:19:34)`（外层 `1178.24s`） | **`630 passed, 2 skipped, 160 warnings`**（`0 failed`；160 warnings 均为既有 Alembic `path_separator` 弃用警告） |
| 全仓 Ruff 统计（定稿后） | `.\.testdeps\bin\ruff.exe check --no-cache . --statistics` | `.pytest-runs/pg04_b23_4_closeout_ruff.log` | 退出码 `1` | **`Found 17 errors.`**（`14 E501, 2 I001, 1 F841`，精确维持存量基线，**新增 `0` 条**） |
| 本轮改动 3 文件 Ruff | `.\.testdeps\bin\ruff.exe check --no-cache <3 files>` | 终端实测 | 退出码 `0` | **`All checks passed!`** |
| Compose 构建链与前端说明 | 未修改，复用有效证据 | `.pytest-runs/pg04_b23_4_repair_compose.log`（第 11 节） | 复用（退出码 `0`，`123.55s`） | 本轮未改 `Dockerfile`、`docker-compose.yml`、`scripts/init_runtime_role.sh`、`pyproject.toml` 与前端 `static/` |
| 差异、行尾与受保护文件检查 | `git diff --check` / `git check-attr eol scripts/init_runtime_role.sh` / 受保护路径 `git diff --name-only` | 终端实测 | 退出码 `0` | 零空白/行尾错误，`scripts/init_runtime_role.sh: eol: lf`；`0001_initial_schema.py`、`src/support_agent/__init__.py`（`v1.20.0`）、`static/` 无改动 |

### 13.3 跳过原因、Docker 资源清理与剩余非阻断项

- **定稿全量 `2 skipped`**：未提供 `TEST_POSTGRES_URL`（`test_migrations.py::test_postgresql_real_migration_if_configured`）与未提供 `SEMANTIC_MODEL_PATH`（`test_semantic.py` L86）。
- **Docker 资源前后盘点**：
  - 跑前：`ServerVersion=29.7.2`、`ContainersRunning=15`、`Containers=16`（15 个运行中 Dify + 1 个 3 个月前已退出 `docker-init_permissions-1`），`smartpv` 容器/卷/网络均为 **0**。
  - 跑后：`ServerVersion=29.7.2`、`ContainersRunning=15`、`Containers=16`，`smartpv` 容器/卷/网络均为 **0**（未关闭或重启共享 Docker）。
- **本轮明确未改动/非阻断记录**：按 `closeout.md` 限定，未修改 `unverified_online_source` CLI 默认策略（仅保留调用方显式传参拦截）；未调整 `sqlite_pg_migration.py` 中对 `read_pg_canonical_dataset` 的单测兼容分支；不追加删日志字段/物理断电/多故障叠加等卡外条件；人工真机、浏览器、真实业务库/知识库/私有 `.env`/真实 ONNX 与远程模型切换、非受管宿主机 `pg_dump` 部署及正式备份保留策略确认仍属 HITL 范畴。
- **回退方式与停止点**：全部改动保留在 `main` / `b197e7b` 未提交工作区（47 项条目，本轮新增 `docs/tier2_p0b_pg04_b2_3_4_closeout.md` 与 `tests/test_pg_b2_3_4_closeout.py`）。本轮未改变用户操作方式，未改动 `README.md`。未暂存、未提交、未推送、未部署、未真实切换数据库，停下等待 Codex 最终独立验收。
