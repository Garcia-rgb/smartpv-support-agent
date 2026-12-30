# PG04-B2.5 交付报告｜原桌面本机受控切换 PostgreSQL 与可执行回退

> 2026-12-30 [最终独立验收通过](tier2_p0b_pg04_b2_5_review_codex.md#b25-final)。以下各节保留对应交付时点的 Git 和测试状态。真机切换未执行。

- **交付日期**：2026-12-29
- **基线分支与提交**：`main...origin/main` / `322d161`（未暂存、未提交、未推送、未部署、未执行真实切换）
- **任务卡**：[docs/tier2_p0b_pg04_b2_5.md](tier2_p0b_pg04_b2_5.md)（Codex 新增，完整保留）
- **当前状态**：**仅完成代码实现与合成/隔离真实 PG16 验证**；真实桌面窗口仍为 SQLite，真实业务数据切换与真机验收属 HITL，尚未执行。

---

## 1. 实际修改文件与主要设计

### 1.1 修改与新增文件清单

- **修改（6 个跟踪文件 + `CHANGELOG.md`）**：
  - `.gitignore`：补充 `/kb_managed/`，防止受管运行知识库副本误入 Git。
  - `src/support_agent/desktop_runtime.py`：新增共享根目录与只读有效配置解析（`resolve_desktop_data_root`、`load_effective_desktop_settings`、`resolve_sqlite_path_from_url`、`resolve_configured_dir`、`redact_desktop_settings_summary`、`check_onnx_model_assets`），不 `chdir`、不污染 `get_settings()` 缓存、不写任何目录/锁/文件。
  - `scripts/desktop_server.py`：复用 `resolve_desktop_data_root(ROOT)`。
  - `scripts/start_desktop.py`：复用 `resolve_desktop_data_root(ROOT)`，新增 `rolled_back_legacy` 启动路由分支（严格注入绑定的 SQLite 与原 KB、`SUPPORT_AGENT_ALLOW_LEGACY_SQLITE=1`、移除 PG 与受管 KB 环境变量）；PG 不可用、回退中断、丢指针、孤立清单与配置冲突均阻断启动（零 `Popen`），绝不自动回落旧 SQLite。
  - `src/support_agent/sqlite_pg_migration.py`：保留原 `verify_rag_and_permissions` 签名与合成负例行为不变；新增适配真实业务数据形态的 `derive_representative_chinese_queries`、`collect_rag_and_permissions_parity_snapshot` 与 `verify_rag_and_permissions_parity`（按真实有效配置运行，不强制开启实验权限开关，允许普通账号 0 历史会话、0 显式文档授权、0 禁用片段）。
  - `src/support_agent/desktop_switch.py`：
    - 抽取 `_validate_common_paths_and_space`（保留 `_validate_isolated_paths_and_space` 对仓库根、根库文件和内置 `knowledge_base`/`本地文档` 的原拒绝行为）及内部公共协调流水线 `_execute_verified_switch_pipeline`；`begin_operation` 支持严格校验的显式 `operation_id`。
    - 新增 `_verify_local_desktop_app_readback`（使用有效配置、内存直传口令不进命令行/子进程 env/日志、验证 `/sessions?limit=50` 含 0 历史普通账号返回 `total == 0`、空会话、消息顺序、附件摘要及非管理员越权 `404`）。
    - **`_hold_sqlite_write_reservation` 关键加固**：打开 SQLite 写保留连接时启用 `SQLITE_DBCONFIG_NO_CKPT_ON_CLOSE=True`，防止关闭写保留连接时自动 WAL checkpoint 改写主文件并删除 `-wal` 造成假漂移；默认继续 `yield True` 保持向后兼容，仅回退/回退恢复显式传 `yield_connection=True` 复用同线程连接清 `login_sessions` 并立即重新 `BEGIN IMMEDIATE`。
    - **可执行受控回退与中断恢复**：`pg-operation-state.json` 扩展 `pending_rollback_record` 与 `rollback_completed_record`；新增 v2 `legacy_sqlite_rollback` 指针构建/校验/引用（`build_rollback_record`、`validate_rollback_record`、`build_rollback_record_ref`、`resolve_rolled_back_legacy_paths`）、`close_pre_publish_failed_maintenance`、`execute_controlled_rollback` 与 `recover_incomplete_rollback`；`inspect_desktop_switch_state` 与 `evaluate_desktop_startup_state` 统一裁决 `start_rolled_back_legacy`、`recoverable_rollback` 与经显式 `recover` 安全结束的 `closed_pre_publish`（原未关闭隔离记录仍维持 `stop`），并补充 `postgres` 指针与已回退完成记录冲突守卫。
  - `CHANGELOG.md`：`[Unreleased]` 顶部追加 PG04-B2.5 记录。
- **新增（4 个未跟踪文件，已排除 `.pytest-runs/` 本地日志）**：
  - `src/support_agent/desktop_local_switch.py`：本机只读预检（`preflight_local_desktop_switch`）、仓库外限权持久恢复点与空目录试恢复（`create_persistent_recovery_point`、`trial_restore_recovery_point`，明确区分原始快照保留旧 `login_sessions` 与试恢复清登录态）、显式本机切换（`apply_local_desktop_switch`）、统一恢复（`recover_local_desktop_switch`）、只读回退预判（`check_local_desktop_rollback`）与受控回退执行（`execute_local_desktop_rollback`）。
  - `scripts/switch_local_desktop_pg.py`：提供默认 `preflight`、`apply`、`recover`、`rollback-check`、`rollback` 五个动作；写操作强制要求 `--operation-id` + `--confirm-operation-id`（及 `apply` 的 `--confirm-plan-digest` / `--confirm-no-pending-tasks` / `--confirm-no-unsent-drafts`，`rollback` 的 `--confirm-switch-operation-id`）；账号口令仅通过真实交互终端 `getpass.getpass` 隐藏输入仅留内存（Windows 通过 `GetConsoleMode` 准确识别 `NUL` 伪 `isatty`）；无任何测试替身或通用跳过校验参数。
  - `tests/test_pg_b2_5_local_switch_and_rollback.py`：7 组测试覆盖首红转绿、负向预检、持久恢复点与损坏拦截、CLI 确认/非交互口令守卫、发布前失败安全收尾、隔离真实 PG16 全生命周期（含两类账号回读、专属 PG 停后重启、PG 不可用拒回落、端口重解析、丢指针拒启、回退安全检查与拒退、三断点中断恢复、回退后原路由重启与继续写入）及登录后新增拒退。
  - `docs/tier2_p0b_pg04_b2_5_report.md`：本交付报告。
- **受保护文件核对**：`migrations/versions/0001_initial_schema.py`、`src/support_agent/__init__.py`（维持 `1.20.0`）、`static/`、`docs/tier2_p0b_pg04_b2_5.md` 均**零改动**。

### 1.2 核心设计取舍

- **双入口分离**：保留原 `scripts/switch_desktop_pg.py` 与 `_validate_isolated_paths_and_space` 的隔离路径拒绝契约，本机流程由 `scripts/switch_local_desktop_pg.py` 独立校验来源并复用 `_execute_verified_switch_pipeline`。
- **回退指针与继续写入兼容**：`legacy_sqlite_rollback` 记录摘要绑定的是切换时的 PG 归档证据和回退时刻的 17 表摘要（用于中断恢复防篡改），不绑定回退后日常 SQLite 物理 SHA-256；因此正常回退完成后允许 SQLite 继续写入而不影响下次启动。
- **锁序与单线程 SQLite 约束**：继续严格遵循 `instance.lock` → SQLite `BEGIN IMMEDIATE` → PG 18 表短事务 `SHARE` 锁 → `desktop-switch.lock` → `.backups/pg-automatic.lock`；回退在运行中的 asyncio 事件循环内通过 `ThreadPoolExecutor(max_workers=1)` 同线程建立写保留连接并运行异步 PG 事务，规避 SQLite 跨线程限制。
- **零自动回退**：只有完成且一致的 `legacy_sqlite_rollback` 指针才允许 `start_desktop.py` 启动旧 SQLite 与原 KB；丢指针、孤立清单、未决发布、未决回退或配置冲突一律拒启且绝不自行触发回退。

---

## 2. 首红及修复证据

1. **TDD 首红（编写实现前）**
   - 命令：`python -u -m pytest -q --basetemp=.pytest-runs/b25-red-tmp2 tests/test_pg_b2_5_local_switch_and_rollback.py`
   - 日志：`.pytest-runs/pg04_b2_5_red.log`
   - 结果：`1 failed in 2.44s`（`EXIT=1`）；使用 `SQLITE_DBCONFIG_NO_CKPT_ON_CLOSE` 真实保留非空 `-wal` 文件后，精确失败于 `scripts/switch_local_desktop_pg.py: [Errno 2] No such file or directory`。
2. **首轮实现后捕获的真实缺陷与修复（均已转绿）**
   - **缺陷 A（预检拦截仓库内恢复点）**：首跑测试把 `--recovery-root` 放进 `.pytest-runs/`，`preflight` 正确以 `LOCAL_RECOVERY_ROOT_INVALID` 拦截；测试改用系统临时目录并单独新增仓库内恢复点负例断言。
   - **缺陷 B（Windows `NUL` 设备 `isatty() == True` 导致 `getpass` 挂起超时）**：在 `.pytest-runs/pg04_b2_5_targeted.log` 实测 `stdin=DEVNULL` 触发 30 秒超时；修复 `scripts/switch_local_desktop_pg.py` 增加 `_is_interactive_console()`（Windows 调用 `GetConsoleMode`）。
   - **缺陷 C（`_hold_sqlite_write_reservation` 关闭连接触发自动 WAL checkpoint）**：在 `.pytest-runs/pg04_b2_5_retry.log` 实测切换完成后源主库与 `-wal` 指纹变化，导致 `rollback-check` 报 `ROLLBACK_SOURCE_MUTATED`；修复为启用 `SQLITE_DBCONFIG_NO_CKPT_ON_CLOSE=True` 并保留原 `yield True` 兼容契约（仅回退/恢复显式传 `yield_connection=True`）。
   - **缺陷 D（回退路径在 `ThreadPoolExecutor` 内跨线程复用 `sqlite_guard`）**：在 `.pytest-runs/pg04_b2_5_targeted.log` 之后的一次复跑中实测 `sqlite3.ProgrammingError: SQLite objects created in a thread can only be used in that same thread`；修复为在 `_run_rollback_sync()` 内同线程获取 `sqlite_guard` 并运行 `asyncio.run(...)`，且清会话提交后立即重新 `BEGIN IMMEDIATE`。

---

## 3. 隔离正向流程与受控回退验证结果

全部 PG16 流程仅使用合成数据、临时目录、仓库外临时恢复点、本机已缓存 `pgvector/pgvector:pg16` 镜像、独立命名卷与 `127.0.0.1` 动态端口，串行执行：

1. **只读 `preflight`**：准确识别模拟桌面默认布局（18 表、非空 `-wal`、1 个管理员历史会话 + 1 个空会话、1 个 0 历史普通用户、0 显式文档授权、0 禁用片段），脱敏输出（不含合成 `LLM_API_KEY`），零副作用（未建 `.desktop/`、`.backups/`、`kb_managed/` 或恢复点目录）。
2. **持久恢复点与空目录试恢复**：仓库外限权目录（Windows `icacls` 仅当前用户）保存单次一致性快照（含 WAL）、KB 全量清单与归档、配置原件与版本/启动信息；空目录试恢复通过 `integrity_check`、`foreign_key_check`、18 表预检与 KB 清单核验，明确记录原始快照 `login_sessions=1` 与试恢复清登录态 `login_sessions=0`；篡改快照字节后在创建 PG 前拦截（`RECOVERY_POINT_SNAPSHOT_CORRUPTED`）。
3. **隔离真实 PG16 迁移与真实应用回读**：单事务 18 表转换、逐值规范化对账、使用真实有效配置（`knowledge_access_enabled=false`）及明确标注的合成 512 维向量替身完成源/目标 Top-K 与账号可见范围对账；启动真实 `scripts/desktop_server.py` 子进程，两类账号登录（内存直传口令）均 200，验证 `GET /sessions?limit=50`（普通账号 `total == 0`）、空会话、历史消息顺序、OAM 附件摘要与普通账号访问管理员会话 `404`；精确绑定 `ProbeLoginReceipt` 建立切换基线。
4. **候选备份独立恢复、发布与重复执行幂等**：生成候选备份并独立空库恢复通过后三阶段发布指针并晋升正式登记；临时 `switch-work-*` 已清理而仓库外恢复点完好；再次调用 `apply` 返回 `already_switched`。
5. **专属 PG 停后重启与启动保护**：仅 `docker stop` 本轮自建容器，再经真实 `scripts/start_desktop.py` + `desktop_server.py` 自动拉起 PG、重解动态端口、通过无写入 `/ready` 探针，直接只读核对 `wal_only_marker`、空会话、图片与 OAM 二进制长度及 `vector(512)` 维度。实测 PG 启动后后台自动备份亦成功登记第 2 批有效备份。
6. **无新增受控回退与中断恢复**：
   - CLI `rollback-check` 与函数调用均返回 `read_only=True`、`safe_to_repoint_old_sqlite=True`、`NO_NEW_WRITES`；
   - 运行受管 KB 变动返回 `KB_MUTATED_DETECTED` 拒退；PG 同数消息内容篡改返回 `CONTENT_MUTATED_DETECTED` 拒退；独立用例写入 1 条 `login_sessions` 返回 `NEW_WRITES_DETECTED` 拒退且保持 PG 路由；
   - 回退中断覆盖 `intent`、`clear_sessions` 与已写 `pointer` 未完成三断点：均返回 `recoverable_rollback` 并在启动时阻断（`DESKTOP_ROLLBACK_INCOMPLETE`，零 `Popen`），经 `recover_incomplete_rollback` 幂等补完返回 `finalized`，重复调用返回 `already_finalized`；
   - 回退后完整保留 PG 实例清单、容器、卷、备份登记及另存的 PG 归档恢复点；
   - 再次走真实 `scripts/start_desktop.py` 自动路由回原 SQLite 与原 KB：旧撤销 Cookie 返回 `401`，管理员重新登录 `200` 并完整回读历史消息、空会话与 OAM 附件；继续写入后状态判定仍为 `rolled_back_legacy`，不误报漂移。

---

## 4. 验收矩阵、实际命令及测试结果

| 验证项 | 实际命令 | 日志文件 | 退出码与耗时 | 结果与说明 |
|---|---|---|---|---|
| TDD 首红 | `python -u -m pytest -q --basetemp=.pytest-runs/b25-red-tmp2 tests/test_pg_b2_5_local_switch_and_rollback.py` | `.pytest-runs/pg04_b2_5_red.log` | `1`（`2.44s`） | `1 failed`（缺失 `scripts/switch_local_desktop_pg.py`） |
| 专项首跑 | `python -u -m pytest -q --basetemp=.pytest-runs/b25-pg16-1 tests/test_pg_b2_5_local_switch_and_rollback.py` | `.pytest-runs/pg04_b2_5_targeted.log` | `1`（`292.53s`） | `4 passed, 3 failed`（定位缺陷 B/C 及测试隔离问题，残留 1 容器/卷已精确清理） |
| 专项复跑（3 项） | `python -u -m pytest -q --basetemp=.pytest-runs/b25-pg16-2 <3 tests>` | `.pytest-runs/pg04_b2_5_retry.log` | `1`（`258.13s`） | `1 passed, 2 failed`（缺陷 B 转绿；精确锁定缺陷 C 自动 checkpoint） |
| 专项全量复跑 | `python -u -m pytest -q --basetemp=.pytest-runs/b25-pg16-3 tests/test_pg_b2_5_local_switch_and_rollback.py` | `.pytest-runs/pg04_b2_5_targeted.log` | `1`（`292.80s`） | `6 passed, 1 failed`（精确锁定缺陷 D 跨线程 SQLite 连接） |
| 全生命周期复跑 | `python -u -m pytest -q --basetemp=.pytest-runs/b25-pg16-4 <lifecycle>` | `.pytest-runs/pg04_b2_5_lifecycle_ok.log` | `1`（`243.57s`） | 步骤 1~9 全部通过；仅因重启自动备份登记第 2 批导致 `== 1` 断言失败（实测 `2`） |
| 直接依赖回归（6 组） | `python -u -m pytest -q --basetemp=.pytest-runs/b25-deps <lifecycle + 5 files>` | `.pytest-runs/pg04_b2_5_deps.log` | `1`（`455.65s`） | `41 passed, 1 failed`（B2.5 生命周期及 B2.1/B2.4/closeout 全绿；旧用例要求 `_hold_sqlite_write_reservation` 默认 `yield True`） |
| 兼容性单点复跑 | `python -u -m pytest -q --basetemp=.pytest-runs/b25-wal-fix tests/test_pg_b2_3_4_design_switch_v2.py::test_wal_reservation_cross_process_instance_lock_and_wal_only_mutation` | 终端输出 | `0`（`0.40s`） | `1 passed`（恢复默认 `yield True` 兼容契约） |
| **定稿全量 Python 回归** | `python -u -m pytest -q --basetemp=.pytest-runs/b25-full` | `.pytest-runs/pg04_b2_5_full_pytest.log` | **`0`（`1584.99s` / `0:26:24`）** | **`637 passed, 2 skipped, 167 warnings`**（`0 failed`；较基线 `630 passed` 净增 7 项全绿） |
| 改动/新增 8 文件 Ruff | `.\.testdeps\bin\ruff.exe check --no-cache <8 files>` | 终端输出 | **`0`** | **`All checks passed!`** |
| 全仓 Ruff 统计 | `.\.testdeps\bin\ruff.exe check --no-cache . --statistics` | `.pytest-runs/pg04_b2_5_ruff.log` | `1`（基线） | **`Found 17 errors.`**（`14 E501, 2 I001, 1 F841`，**0 新增**） |
| 差异与忽略规则检查 | `git diff --check` / `git check-ignore kb_managed/test.md` | 终端输出 | **`0` / `0`** | 零空白/行尾错误；`kb_managed/test.md` 命中 `/kb_managed/` 忽略规则 |

- **全量 `2 skipped` 精确来源**（与基线一致）：
  1. `tests/test_migrations.py:349`：未提供 `TEST_POSTGRES_URL`；
  2. `tests/test_semantic.py:86`：未提供 `SEMANTIC_MODEL_PATH`。
- **全量 `167 warnings`**：166 条为既有 Alembic `path_separator` 弃用警告；1 条为新测试中 `httpx` 单次请求 `cookies=` 参数弃用警告（非阻断）。

---

## 5. Docker 测试前后与资源清理情况

- **跑前基线（2026-12-29）**：`ServerVersion=29.7.2`、`ContainersRunning=15`、`Containers=16`（15 个运行中 Dify 容器，创建于 `2026-09-17 16:49:32~34 +0800 CST`；1 个历史退出 `docker-init_permissions-1`），`smartpv` 容器/卷/网络均为 **0**。
- **跑后复核（2026-12-29）**：`ServerVersion=29.7.2`、`ContainersRunning=15`、`Containers=16`，全部 16 个 Dify 容器 ID、名称、健康状态与创建时间与跑前**完全一致**，`smartpv` 容器/卷/网络均为 **0**。
- **中途残留清理记录**：首轮测试因 `mock popen` 泄漏导致 1 个本轮自建容器与卷（`smartpv-desktop-pg-b81b830e9b68` / `smartpv-desktop-pgdata-b81b830e9b68`）未在 `finally` 清理，已核实归属后精确删除并修复测试隔离，后续全部运行均实现自动清理归零。
- **操作边界**：全程未操作既有 Dify 资源、未运行 `docker compose down`、未执行全局 `prune`、未重启/关闭共享 Docker Desktop 或 WSL。

---

## 6. 各动作正式命令模板与使用顺序

> 以下为**未来获得人工切换授权（HITL）后**使用的正式命令模板（`<RECOVERY_ROOT>` 必须位于代码仓库及桌面数据目录之外）。**本轮未对真实数据执行任何一条。**

1. **只读预检（默认动作，零副作用）**：
   ```powershell
   python scripts/switch_local_desktop_pg.py preflight --recovery-root "<RECOVERY_ROOT>"
   ```
   记录输出中的 `plan_digest`，核对 `ok=true`、`blockers=[]`、`onnx_assets.ok=true`、`pending_checks` 及脱敏配置摘要。
2. **正式受控切换（须先正常关闭桌面客户端，确认无后台任务与未发送草稿）**：
   ```powershell
   python scripts/switch_local_desktop_pg.py apply `
     --recovery-root "<RECOVERY_ROOT>" `
     --operation-id "local-switch-YYYYMMDD-01" `
     --confirm-operation-id "local-switch-YYYYMMDD-01" `
     --confirm-plan-digest "<PREFLIGHT_PLAN_DIGEST>" `
     --confirm-no-pending-tasks `
     --confirm-no-unsent-drafts `
     --verify-user "<ADMIN_USERNAME>" `
     --verify-user "<REGULAR_USERNAME>" `
     --query "<代表性中文查询>"
   ```
   运行时通过交互终端隐藏回显输入各账号口令（仅留内存）。成功后旧登录态已撤销。先执行下方 `rollback-check` 并核对只读验收结果，决定保留 PG 后再双击原快捷方式重新登录。新登录会改变会话和审计数据，可能关闭直接回退窗口。
3. **中断恢复（仅在 `apply`/`rollback` 中断或发布前失败待结束维护时使用）**：
   ```powershell
   python scripts/switch_local_desktop_pg.py recover `
     --operation-id "<PENDING_OPERATION_ID>" `
     --confirm-operation-id "<PENDING_OPERATION_ID>"
   ```
4. **只读回退预判（仅在已切换 PG 且需要评估能否回指旧 SQLite 时使用）**：
   ```powershell
   python scripts/switch_local_desktop_pg.py rollback-check
   ```
   仅当 `safe_to_repoint_old_sqlite=true`（`NO_NEW_WRITES`，含无新增登录/审计、内容未改、KB 未改）时才可执行下一步；若为 `false`，保留当前 PG 与运行 KB，优先将最新 PG 恢复点还原至新专属实例排查，不做逆迁移。
5. **无新增受控回退（保留 PG 容器/卷/历史与备份，先另存 PG 归档）**：
   ```powershell
   python scripts/switch_local_desktop_pg.py rollback `
     --recovery-root "<RECOVERY_ROOT>" `
     --operation-id "local-rollback-YYYYMMDD-01" `
     --confirm-operation-id "local-rollback-YYYYMMDD-01" `
     --confirm-switch-operation-id "<ORIGINAL_SWITCH_OPERATION_ID>"
   ```

---

## 7. 实机切换前仍需确认的事项（HITL）

1. **确认真实桌面目录与配置**：本机真实 `SUPPORT_AGENT_DATA_DIR`（若未设则为仓库根）、`.env` 中 `EMBEDDING_BACKEND=onnx`、`EMBEDDING_DIMENSION=512`、`EMBEDDING_MODEL_PATH` 权重/tokenizer 完整且 `onnxruntime`/`tokenizers`/`numpy` 均可正常加载。
2. **选定仓库外持久恢复点路径**：确认独立磁盘/目录权限仅当前用户可读写且剩余空间充足（建议 ≥ `(SQLite + WAL + KB) × 3` 另加 PG 归档余量）。
3. **停写与草稿确认**：正常退出桌面客户端、确认无在途 OAM/导入任务及未发送草稿，准备两类现有账号（管理员与普通账号）口令供终端交互隐藏输入。
4. **真实桌面验收窗口**：切换完成后人工双击原桌面快捷方式验收——正常打开并重新登录、核对历史/空会话/图片/OAM/权限与检索、停专属 PG 后重开自动拉起、重复双击仅激活单窗口、以及冷启动/整机重启后持久性。
5. **正式备份保留策略确认**：当前持续备份默认 `retention_dry_run=True`（不自动删除旧批次），需人工确认保留份数与归档位置。

---

## 8. 已知限制与未验证内容

- **隔离验证不等同于真实桌面切换成功**：本轮未读取或操作真实业务库、真实知识库、私有 `.env`、真实备份或原桌面快捷方式，也未执行真实迁移、正式备份或真实切换。
- **合成向量替身限制**：隔离测试使用明确标注的 `_SynthOnnx512Double` 替代真实 ONNX 模型推理；正式入口 `scripts/switch_local_desktop_pg.py` 不暴露测试替身，真实模型/依赖缺失时必阻断（`ONNX_MODEL_FILES_INCOMPLETE` / `ONNX_RUNTIME_IMPORTS_MISSING` / `ONNX_RUNTIME_UNAVAILABLE`）。
- **未验证场景（需真机/HITL）**：真实 Windows 冷机双击桌面快捷方式与整机重启、Docker Desktop 从未启动状态自动拉起、真实 WebView2/浏览器端到端交互、物理断电恢复、真实 `bge-small-zh-v1.5` ONNX 512 推理及远程 LLM 对话接口、非受管独立 PG 宿主机备份部署。
- **未测业务接口**：本轮回读聚焦 `/ready`、`/auth/login`、`/sessions`、`/sessions/{id}`、`/sessions/{id}/attachments` 与检索权限链路；未逐一端到端测试 `/chat/stream`、`/input/stream`、`/point-tables/*`、`/quiz/analyze`、`/evaluations/run` 等在真实切换库上的在线写入表现。
- **停止点**：未暂存、未提交、未推送、未部署、未执行真实切换，等待 Codex 独立验收。

---

<a id="b25-delivery"></a>
## 9. PG04-B2.5 独立验收后集中返修记录（2026-12-29）

- **返修依据**：[docs/tier2_p0b_pg04_b2_5_repair.md](tier2_p0b_pg04_b2_5_repair.md) 与 [docs/tier2_p0b_pg04_b2_5_review_codex.md](tier2_p0b_pg04_b2_5_review_codex.md)。
- **基线与边界**：基于 `main` / `322d161` 既有未提交工作区一次性修复三类阻断，保留第 1~8 节初版记录及 Codex 3 份原文档（`docs/tier2_p0b_pg04_b2_5.md`、`docs/tier2_p0b_pg04_b2_5_review_codex.md`、`docs/tier2_p0b_pg04_b2_5_repair.md`）零改动；不顺手整改全仓存量 17 项 Ruff 问题；受保护文件 `migrations/versions/0001_initial_schema.py`、`src/support_agent/__init__.py`、`static/` 零改动。

### 9.1 三类问题修复明细

#### 模块 A：受控回退与中断恢复同证据闭环（P0）
- **`src/support_agent/desktop_switch.py`**：
  - 在 `pending_rollback_record` 中随意图原子持久化脱敏后的完整原 v2 `original_switch_record`（不含连接串、口令或令牌）。
  - 新增 `_resolve_original_switch_record_for_rollback_recovery`，复用 `validate_switch_record`、`build_switch_record_ref` 与 `previous_switch_pointer_ref` 核对原切换记录、原完成记录与原基线，**不从当前 PG 重建基线**；无法证明原基线时立即拒绝恢复并保留现场。
  - 新增 `_clear_sessions_and_reverify_under_lock`（清理 `login_sessions` 提交后立即重新取得 `BEGIN IMMEDIATE`，再次确认 `COUNT == 0` 与 SQLite 17 表规范化摘要一致）、`_verify_pg_and_kbs_under_share_lock` 以及共用核心函数 `_verify_and_commit_rollback_under_pg_lock`。
  - 正常回退（`execute_controlled_rollback`）与中断恢复（`recover_incomplete_rollback`）共用同一最终安全核验逻辑，严格保持固定锁序：`instance.lock` → 同线程 SQLite `BEGIN IMMEDIATE` → 目标 PG 18 表短事务 `SHARE` 锁 → `desktop-switch.lock`。恢复路径通过 `DesktopPostgresManager` 重新解析原专属实例端点（不复用陈旧端口，支持可选 `pg_manager`/`lock_timeout_ms`），锁内调用 `evaluate_rollback_safety` 核对目标身份、数据库名、18 表计数与规范化摘要、运行 KB、原 KB 与 SQLite；发现新增登录/审计、同数改写或 KB 漂移即拒绝回退，保留 PG、归档、原件与待办，且桌面启动继续拒启。
  - `_archive_pg_before_rollback` 接入 `create_restricted_directory` 并记录 `permission_mode`。
  - 已完成回退后的日常启动继续允许 SQLite 正常写入，不因回退后物理文件变化误报漂移。
- **`tests/test_pg_b2_5_local_switch_and_rollback.py`**：`intent`、`clear_sessions`、`pointer` 三个回退断点均直接调用真实 `recover` 验证恢复与 `already_finalized` 幂等，已去除手工篡改状态绕过恢复的逻辑。

#### 模块 B：操作号、恢复点 KB 摘要与双角色账号验证绑定（P1）
- **`src/support_agent/desktop_switch.py`、`src/support_agent/desktop_local_switch.py`**：
  - `_complete_locked_switch_recovery`、`_recover_incomplete_publish_under_instance_lock`、`recover_incomplete_publish` 增加 `expected_operation_id`，锁内比对指针、待办引用、活跃操作与待晋升备份归属；错误操作号拒返 `RECOVER_OPERATION_MISMATCH` 且不得推进发布或登记，随后传入正确操作号可继续正常补完。`recover_local_desktop_switch` 透传 `expected_operation_id=operation_id` 及 `pg_manager`；旧隔离接口保持兼容。
  - `trial_restore_recovery_point` 返回 `snapshot_sha256`；`apply_local_desktop_switch` 锁内复查配置与源，将已验快照 SHA 与 KB 清单摘要经 `expected_snapshot_sha256`、`expected_kb_manifest_sha256` 传入 `_execute_verified_switch_pipeline`，确保预检 KB、持久恢复点 KB、试恢复 KB 与最终冻结 KB 四处摘要一致，发现漂移在创建 PG 前即阻断（`RECOVERY_POINT_SNAPSHOT_MISMATCH` / `KB_MUTATED_BEFORE_PG_CREATE`）。
  - 新增 `validate_local_account_credentials_coverage`：认证开启时按已验快照启用账号强制覆盖有效管理员与普通账号（拒空凭据、缺角色或同角色重复）。
  - `_verify_local_desktop_app_readback` 拒空凭据并核对真实登录返回的 `user_id`、`role` 及管理员/普通双角色均完成登录验证，按双角色执行 RAG 与历史访问对照（仍允许普通账号 0 历史、0 显式授权、0 禁用片段），保留隐藏交互输入、非交互终端拒收、口令仅留内存及 `ProbeLoginReceipt` 精确归因。
- **`scripts/switch_local_desktop_pg.py`**：`apply` 先校验 `--operation-id == --confirm-operation-id`（`LOCAL_CONFIRMATION_REQUIRED`），再在认证开启时校验 `--verify-user`（`LOCAL_VERIFY_ACCOUNTS_REQUIRED`），未新增任何跳过选项或测试替身。

#### 模块 C：只读预检零旁文件副作用、默认布局校验与子目录严格限权（P1）
- **`src/support_agent/desktop_runtime.py`**：
  - 新增 `validate_local_default_layout`，在打开业务文件前核对默认相对布局 `support_agent.db`、`knowledge_base`、`.backups`（允许指向同一位置的等价合法路径），保留 `_path_is_link_or_junction_rt` / `_path_has_link_or_junction_rt` 链接与目录联接检查；不符时返回 `LOCAL_LAYOUT_UNSUPPORTED` 且 `dataset_profile: None`，写动作锁内复核一致性。
  - 新增 `_windows_current_token_sid`、`_windows_verify_protected_user_only_dacl`、`verify_restricted_directory_permissions` 与 `create_restricted_directory`（64 位 Win32 `ctypes` 显式声明 `argtypes`/`restype`，以当前令牌 SID 创建受保护 DACL 并通过 `GetNamedSecurityInfoW` 回读校验；POSIX 校验 `0700` 仅属主权限）。**仅对新建专属子目录限权，绝不修改用户已存在的父目录 ACL**；失败时删除空目录并抛 `RECOVERY_POINT_PERMISSION_FAILED`，确保敏感写入零发生。
- **`src/support_agent/desktop_local_switch.py`**：
  - `_profile_sqlite_readonly` 对静止且无旁文件的主库使用 `mode=ro&immutable=1` 只读打开，并在前后比对 `_sqlite_family_snapshot`；对带 `-wal` 源库不直接在源上使用 `mode=ro` 或 `immutable`，而是在 `create_restricted_directory` 创建的限权临时目录中用随机文件名复制主库 + `-wal`（不复制 `-shm`），以 `mode=rw` + `PRAGMA query_only=ON` + `SQLITE_DBCONFIG_NO_CKPT_ON_CLOSE=True` 读取 WAL 数据，前后核对源目录文件集合与指纹并在 `finally` 清理临时副本及其旁文件。
  - `create_persistent_recovery_point`、`_archive_pg_before_rollback` 与 WAL 预检副本统一复用 `create_restricted_directory`。

### 9.2 测试新增、首红与全量验证矩阵

- `tests/test_pg_b2_5_local_switch_and_rollback.py` 从 7 组扩充至 11 组，新增 4 组专项返修用例：
  - `test_b2_5_repair_c_preflight_zero_sidecar_default_layout_and_strict_acl`
  - `test_b2_5_repair_b_operation_id_kb_binding_and_two_role_auth`
  - `test_b2_5_repair_a_rollback_intent_crash_rejects_pg_and_kb_drift_then_recovers`
  - `test_b2_5_repair_a_rollback_clear_sessions_crash_direct_recover`
- 同时更新 `test_b2_5_real_pg16_full_lifecycle_stop_restart_rollback_and_faults`，去除手工篡改状态绕过 `recover` 的逻辑。

| 验证项 | 实际命令 / 范围 | 日志文件 | 退出码与耗时 | 结果与说明 |
|---|---|---|---|---|
| 返修首红（3 项） | `tests/test_pg_b2_5_local_switch_and_rollback.py` 三项返修新用例 | `.pytest-runs/pg04_b2_5_repair_red.log` | `1`（`79.82s` / `0:01:19`） | `3 failed, 8 warnings`；精准复现模块 A（`intent` 断点放行漂移）、模块 B、模块 C 三类阻断 |
| 定向全集首跑（11 项） | `tests/test_pg_b2_5_local_switch_and_rollback.py` 全部 11 组 | `.pytest-runs/pg04_b2_5_repair_targeted.log` | `1`（`605.51s` / `0:10:05`） | `2 failed, 9 passed, 17 warnings`；定位 `apply` 确认校验顺序及 `clear_sessions` 测试桩 `start_client` 缺失 |
| 定向修复复跑（2 项） | `test_b2_5_cli_apply_requires_confirmation_and_interactive_tty_creds`、`test_b2_5_repair_a_rollback_clear_sessions_crash_direct_recover` | `.pytest-runs/pg04_b2_5_repair_retry.log` | **`0`（`47.64s`）** | `2 passed, 4 warnings`（全部转绿） |
| Win32 受保护 DACL 冒烟 | 宿主临时目录独立校验（无单独 `.log` 留盘） | 终端输出 | **`0`** | `OK: windows_sid_protected_dacl_verified`（当前 SID 专属 DACL、父目录 ACL 未改、失败零写入） |
| **定稿全量 Python 回归** | `python -u -m pytest -q --basetemp=.pytest-runs/b25-repair-full` | `.pytest-runs/pg04_b2_5_repair_full_pytest.log` | **`0`（`1738.17s` / `0:28:58`）** | **`641 passed, 2 skipped, 175 warnings`**（较初版 `637 passed` 净增 4 项全绿） |
| 改动/新增 8 文件 Ruff | `.\.testdeps\bin\ruff.exe check --no-cache <8 files>` | 终端复核输出 | **`0`** | **`All checks passed!`** |
| 全仓 Ruff 统计 | `.\.testdeps\bin\ruff.exe check --no-cache . --statistics` | `.pytest-runs/pg04_b2_5_repair_ruff.log` | `1`（基线） | **`Found 17 errors.`**（`14 E501, 2 I001, 1 F841`，**0 新增**） |
| 差异、保护与忽略检查 | `git diff --check` / 受保护文件 `git diff` / `git check-ignore kb_managed/test.md` | 终端复核输出 | **`0` / `0` / `0`** | 零空白/行尾错误；受保护文件与 Codex 3 份文档零改动；`kb_managed/test.md` 命中忽略规则 |

- **全量 `2 skipped` 来源**（与初版及基线一致）：`tests/test_migrations.py:349`（未提供 `TEST_POSTGRES_URL`）与 `tests/test_semantic.py:86`（未提供 `SEMANTIC_MODEL_PATH`）。
- **全量 `175 warnings`**：174 条为既有 Alembic `path_separator` 弃用警告；1 条为 `tests/test_pg_b2_5_local_switch_and_rollback.py::test_b2_5_real_pg16_full_lifecycle_stop_restart_rollback_and_faults` 中 `httpx` 单次请求 `cookies=` 弃用警告（非阻断）。

### 9.3 Docker 前后状态与清理记录

- **跑前/跑后核对**：均保持 `ServerVersion=29.7.2`、`ContainersRunning=15`、`Containers=16`（15 个运行中 Dify 容器 + 1 个历史退出 `docker-init_permissions-1`，创建时间均为 `2026-09-17 16:49:32~34 +0800 CST`），`smartpv` 容器/卷/网络均为 **0**。
- **中途残留清理**：返修期间模块 B 首红测试曾遗留 1 个自建测试容器与卷（`smartpv-desktop-pg-a9579e828b40` / `smartpv-desktop-pgdata-a9579e828b40`），已核实归属后精确清理并补齐测试 `finally` 清理，最终复核零残留。
- **边界保持**：全程未触碰 Dify 容器/卷/网络，未执行 `prune` 或重启共享 Docker Desktop。

### 9.4 真实执行与模拟边界、未验证项及切换前人工确认（HITL）

- **真实执行项**：隔离真实 PG16（`pgvector/pgvector:pg16`）、`pg_dump`/`pg_restore`、真实 `scripts/desktop_server.py` 与 `scripts/start_desktop.py` 子进程、真实 Win32 受保护 DACL 校验、真实 SQLite 无旁文件 `immutable=1` / 带 `-wal` 限权副本只读预检，以及 `intent` / `clear_sessions` / `pointer` 三个断点直接调用真实 `recover`。
- **合成/模拟项**：合成业务数据与合成临时目录、合成 `_SynthOnnx512Double` 512 维向量替身、受控中断钩子模拟三断点崩溃。
- **未验证项（须在真机/HITL 阶段确认）**：
  1. 真实 Windows 桌面冷启动双击、Docker Desktop 未启动时的自动拉起与整机重启持久性；
  2. 真实 WebView2 界面联调；
  3. 真实 `bge-small-zh-v1.5` ONNX 512 向量模型推理及远程 LLM 对话接口；
  4. 真实业务 SQLite 库、真实 KB、私有 `.env`、真实备份及原桌面快捷方式；
  5. `/chat/stream`、`/input/stream`、`/point-tables/*`、`/quiz/analyze`、`/evaluations/run` 等未在本轮合成回归中端到端覆盖的接口；
  6. 备份/归档长期保留与清理策略（当前默认 `retention_dry_run=True`）；
  7. PG16 在 `switch` / `rollback` 阶段发生物理断电或系统强杀。
- **最终停止点**：未暂存、未提交、未推送、未部署、未执行真实切换，交回 **Codex** 执行独立最终验收。

### 9.5 最终独立复验后最小补丁（2026-12-30，模块 C 根路径联接校验）

- **问题来源与根因**：Codex 最终独立复验报告确认模块 A、B 已通过，模块 C 仅剩 1 个 P1：`scripts/switch_local_desktop_pg.py:137` 调用 `resolve_desktop_data_root()` 时提前执行了 `Path.resolve()`，且 `src/support_agent/desktop_local_switch.py` 的直接服务入口也先执行了 `.resolve()`，导致 `SUPPORT_AGENT_DATA_DIR` 指向 Windows Junction 时联接信息丢失，无法在打开配置与业务文件前拦截。
- **最小补丁改动（4 个文件）**：
  - `src/support_agent/desktop_runtime.py`：**保持 `resolve_desktop_data_root()` 完全不变**；新增 `resolve_raw_desktop_data_root()`（保留未解析的原始数据根路径）与 `validate_and_resolve_local_data_root()`（复用 `_path_has_link_or_junction_rt()` 校验原始路径及全部上级后再 `.resolve()`，命中联接/符号链接即抛 `LOCAL_LAYOUT_UNSUPPORTED`）；`validate_local_default_layout()` 复用 `validate_and_resolve_local_data_root()`。
  - `scripts/switch_local_desktop_pg.py`：新增未解析的 `RAW_ROOT`，入口改为 `resolve_raw_desktop_data_root(RAW_ROOT)`；`preflight`、`rollback-check`、`recover`、`apply`、`rollback` 五个动作均传入未解析 `data_root`；`apply` 保留既有参数确认顺序（`--recovery-root`、`--confirm-plan-digest`、`--operation-id == --confirm-operation-id`），并在 `load_effective_desktop_settings()` 与口令提示前先调用 `validate_and_resolve_local_data_root()`；`rollback-check` 在 `reason_code == "LOCAL_LAYOUT_UNSUPPORTED"` 时返回退出码 `1`。
  - `src/support_agent/desktop_local_switch.py`：全部 5 个本机直接服务入口（`preflight_local_desktop_switch`、`apply_local_desktop_switch`、`recover_local_desktop_switch`、`check_local_desktop_rollback`、`execute_local_desktop_rollback`）及 `create_persistent_recovery_point` 均改为在读取配置、状态或数据库之前先调用 `validate_and_resolve_local_data_root()`，并将未解析 `data_root` 透传给内部 `preflight_local_desktop_switch` 与 `validate_local_default_layout`。
  - `tests/test_pg_b2_5_local_switch_and_rollback.py`：新增 `asyncio` 导入与 `test_b2_5_cli_and_service_reject_data_root_junction_or_symlink`（纯本地隔离，无 PG16），覆盖普通目录正例（不传动作参数，返回 `ok=true`、`table_count=18`）、直接 Junction 与上级目录 Junction 的默认 CLI 反例（返回非零、`ok=false`、`dataset_profile=None`、`settings=None`、`LOCAL_LAYOUT_UNSUPPORTED`）、`rollback-check`/`apply`/`recover`/`rollback` 四动作 CLI 反例、5 个直接服务入口反例及源目录零副作用断言（`finally` 使用 `os.rmdir` 安全清理联接点）。
- **未改动范围确认**：`resolve_desktop_data_root()`、`scripts/start_desktop.py`、`scripts/desktop_server.py`、`scripts/switch_desktop_pg.py`、`src/support_agent/desktop_switch.py`（已通过验收的迁移与回退核心逻辑）、`CHANGELOG.md`、受保护文件（`migrations/versions/0001_initial_schema.py`、`src/support_agent/__init__.py`、`static/`）及 Codex 3 份原文档均零改动。
- **定向验证结果**（仅涉及入口路径校验，按要求未重跑全量 `pytest` 与真实 PG16 回归）：
  - **改动 4 文件 Ruff**：`.\.testdeps\bin\ruff.exe check --no-cache scripts/switch_local_desktop_pg.py src/support_agent/desktop_runtime.py src/support_agent/desktop_local_switch.py tests/test_pg_b2_5_local_switch_and_rollback.py` → **`All checks passed!`**（`RUFF_EXIT=0`）。
  - **定向路径与 CLI 守卫测试**（标准沙盒内因禁止 `mklink /J` 且附加权限影响 DACL 回读，按规则改在宿主权限下执行同一条命令）：
    - 命令：`python -u -m pytest -q --basetemp=.pytest-runs/b25-junc-patch-host tests/test_desktop_runtime.py tests/test_pg_b2_5_local_switch_and_rollback.py -k "red_first or in_repo_recovery or cli_apply_requires or repair_c or junction_or_symlink or test_desktop_runtime"`
    - 结果：**`6 passed, 7 deselected in 18.02s`**（`PYTEST_EXIT=0`）。
  - **初跑备注**：首次沙盒测试时新增用例漏写 `import asyncio` 已被 Ruff 捕获并补齐。
- **停止点**：未暂存、未提交、未推送、未部署、未执行真实切换，交回 **Codex** 做最后一次定向确认。

### 9.6 本机维护入口加载顺序复核（2026-12-30）

准备阶段在空目录只运行帮助命令，复现旧版应用包遮蔽源码，导致无法导入 desktop_local_switch。原测试环境预设 PYTHONPATH，掩盖了这个问题。维护入口现与桌面启动器同序，保留旧依赖，未改切换与回退逻辑。普通 Python 和隔离模式帮助命令均退出 0。普通目录正例改用 Python -I 启动，无需 PYTHONPATH，合成预检返回 18 表。入口专项 6 passed、7 deselected（18.65 秒），两文件 Ruff 通过。未重跑全量、PG16 或真实业务预检。

### 9.7 单机切换记录（2026-12-30，晚于前述隔离交付）

一次获授权的本机切换在发布前回读历史时出现 ReadTimeout。原运行指针未发布，按操作号调用 recover 完成发布前收尾，保留原库并停止隔离实例。模拟大量输出可复现 Windows 未读取子进程管道时的阻塞。仅将本机探针子进程输出改为 DEVNULL，不缩减会话、附件或权限检查。重新核对恢复点后以新操作号执行成功。

18 表对账、双角色登录与历史回读、检索及知识库核验、首份 PG 备份独立恢复和登记均通过。开放使用前 rollback-check 返回 NO_NEW_WRITES，此结论随写入而变化。原快捷方式启动后窗口、服务就绪，/ready 脱敏实例身份与专属 PG 一致。该结果限这台机器，未做整机重启、物理故障或真实回退演练。未改变其他安装的默认路由。
