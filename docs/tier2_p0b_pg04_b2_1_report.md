# B1-PG04-B2.1 交付报告｜桌面 PostgreSQL 自动启动及持久化验证

- **任务编号**：`B1-PG04-B2.1`（仅在自建隔离测试入口验证，未切换正式桌面数据库、未启动 `B2.2`）
- **基线版本**：`main` 分支 `a6428d4`（`v1.20.0`）
- **任务规格**：[B2 总方案与 B2.1 执行卡](tier2_p0b_pg04_b2.md) · [协作流程](agent_workflow.md)
- **完成日期**：2026-12-17

---

## 1. 方案审查与改动文件清单

### 方案审查结论与实现取舍
- **调用链与配置隔离核实**：确认 [scripts/start_desktop.py](../scripts/start_desktop.py) 持有单实例锁并启动 [scripts/desktop_server.py](../scripts/desktop_server.py)；后者在导入 `support_agent.main` 时会触发 `db.py` 模块级引擎初始化。若未切换 `SUPPORT_AGENT_DESKTOP_PG=1`，原桌面双击路径必须 100% 保持不变；启用桌面受管 PG 时，必须在启动 `desktop_server.py` 子进程前动态解析最新回环端口并经进程 `env` 注入 `DATABASE_URL`、`AUTO_CREATE_SCHEMA=false` 与显式 `EMBEDDING_BACKEND=onnx` / `EMBEDDING_DIMENSION=512`，同时在 `desktop_server.py` 中屏蔽外部 `.env` 以防污染。
- **持久化容器与异步循环兼容性**：参考了 `PG04-A` 的容器标签与卷核验思路，但坚决不使用 `--rm`；首次初始化通过独立子进程调用 `scripts/migrate.py` 完成 `0001_initial_schema` 与 `vector(512)` 建表，正常启动仅执行 `scripts/check_schema.py --json` 校验，绝不执行 DDL。实现中另发现若外层存在运行中的 `asyncio` 事件循环，直接调用 `asyncio.run` 探测 TCP 会抛出 `RuntimeError`；已通过线程池回退避免并发/测试循环冲突，且修复了 `docker inspect` 模板函数兼容性问题（改用标准 JSON 解析）。

### 本轮改动文件清单

| 类型 | 文件路径 | 说明 |
| --- | --- | --- |
| 新增 | [src/support_agent/desktop_postgres.py](../src/support_agent/desktop_postgres.py) | `DesktopPostgresManager`、`DesktopPostgresEndpoint` 脱敏句柄、Docker Desktop 发现与自动拉起、本地引擎强校验、归属标签/挂载/库身份/维度/结构校验及测试用逐名清理 `destroy_managed_instance` |
| 新增 | [tests/test_pg_b2_1_desktop_pg.py](../tests/test_pg_b2_1_desktop_pg.py) | 覆盖 B2.1 验收矩阵全部 6 行正反例与端到端真实 `start_desktop.py` + `desktop_server.py` + PG16 跨重启回读 |
| 新增 | [docs/tier2_p0b_pg04_b2_1_report.md](tier2_p0b_pg04_b2_1_report.md) | 本交付报告 |
| 修改 | [scripts/start_desktop.py](../scripts/start_desktop.py) | 新增可选 `SUPPORT_AGENT_DESKTOP_PG=1`（及测试 `pg_manager` 注入）分支：先拉起受管 PG 并动态获取端口、取消中止后台启动、崩溃重启重解端口、脱敏中文错误 UI 与退出不删持久卷；原默认双击行为不变 |
| 修改 | [scripts/desktop_server.py](../scripts/desktop_server.py) | `SUPPORT_AGENT_DESKTOP_PG=1` 时于导入 `app` 前屏蔽 `.env` 并清缓存，确保子进程严格使用父进程注入的连接与 512 维配置 |
| 修改 | [CHANGELOG.md](../CHANGELOG.md) | 于 `[Unreleased]` 记录 PG04-B2.1 变更与验证结果（未改版本号） |

---

## 2. 逐行为 TDD 红绿证据、合并回归与 Ruff 结果

统一基础环境变量（Windows PowerShell 5.1）：
- `PYTHONUTF8=1`、`PYTHONIOENCODING=utf-8`、`DISABLE_SQLALCHEMY_CEXT=1`
- `PYTHONPATH=src;.localdeps;.localdeps\win32;.localdeps\win32\lib;.testdeps`

### 红灯证据（实现前）

- **命令**：`python -m pytest -q tests/test_pg_b2_1_desktop_pg.py`
- **退出码**：`1`（`1 failed in 1.72s`）
- **红灯事实**：`test_b2_1_red_first_stopped_instance_auto_restarts_via_start_desktop` 抛出 `ModuleNotFoundError: No module named 'support_agent.desktop_postgres'`，证实停机的受管桌面 PG 实例尚无法由 `start_desktop` 自动拉起与重连。

### 定稿后验证结果

| 验证环节 | 命令 | 退出码 | 结果摘要 | 耗时 / 证据路径 |
| --- | --- | --- | --- | --- |
| 全仓 Ruff 静态检查 | `.\.testdeps\bin\ruff.exe check --no-cache .` | `0` | `All checks passed!` | — |
| 桌面原路径 + PG B2.1 专项回归 | `python -m pytest -q -W error::pytest.PytestUnhandledThreadExceptionWarning tests/test_desktop_runtime.py tests/test_desktop_startup.py tests/test_pg_b2_1_desktop_pg.py` | `0` | **`9 passed, 0 warnings`**（覆盖原桌面运行/启动 3 项 + B2.1 全矩阵 6 项） | `26.05s`，日志存 `.pytest-runs/pg04_b2_1_module.log`（写入于 `2026-12-17 09:49:56`，晚于全部源码与测试改动） |
| 宿主机测试资源清理核验 | `docker ps -a --filter label=smartpv.desktop_managed=true` / `docker volume ls --filter label=smartpv.desktop_managed=true` | `0` | 均为空（零残留容器与测试卷） | 标准输出 |

---

## 3. B2.1 验收矩阵逐项自查与资源归属证据

| 验收矩阵行 | 验证方式与关键实测证据 |
| --- | --- |
| **1. 已登记临时实例停机，旧端口失效，真实桌面启动路径自动拉起** | `test_b2_1_red_first_stopped_instance_auto_restarts_via_start_desktop`：初始化 ONNX 512 维 PG16 实例写入账号、中文会话与 512 维片段，`docker stop` 停容器后通过 `scripts/start_desktop.py` `main()`（仅无界面替身替代 `webview`）拉起真实 `scripts/desktop_server.py` 子进程，`/ready` 匹配新端口 `runtime_identity`，HTTP 登录并读回原中文会话，新连接逐一校验 512 维全部 512 个分量，全流程无 `.db` 文件，`.desktop/*.json`（除独立 `postgres-credentials.json`）与 `.logs/*.log` 零口令/连接串泄露 |
| **2. 引擎未启动，连续双击，不依赖交互终端 PATH** | `test_b2_1_matrix2_engine_auto_starts_without_shell_path_and_double_click_activates`：清空 `PATH` 下探测标准路径 `docker.exe`，替身模拟 `docker info` 前两次失败后就绪并自动调用 `docker desktop start --detach`；`file_lock` 占锁后 `request_activation` 仅写独立 `activate.request` 激活原窗口，不拉起第二个服务或实例 |
| **3. 首次显式初始化规范、随机凭据、ONNX 512 维迁移、启动不执行 DDL** | `test_b2_1_matrix3_and_4_no_cli_secrets_no_ddl_on_boot_and_port_change_rebind`：校验 `docker run` 无 `--rm`、口令与库名经子进程 `env` 传递且命令行与 `migrate.py`/`check_schema.py` 均无明文凭据/`--database-url`；初始化后 `vector(512)` 与 `0001_initial_schema` 匹配；正常 `ensure_ready` 启动零次调用 `migrate.py` |
| **4. 跨重启读回、强制端口变化、不新建第二套实例** | 同行 1 真实跨重启回读 + 行 3/4 替身强制端口 `54391 -> 54392`：第二次启动向 `desktop_server.py` 注入 `:54392/`（未复用旧端口），清单仍为单实例，关闭桌面后持久命名卷完好保留 |
| **5. 损坏/归属不符/非本机/未迁移/维度冲突拒绝** | `test_b2_1_matrix5_ownership_remote_migration_and_dimension_rejections`：逐一验证未初始化（`DESKTOP_PG_INSTANCE_NOT_INITIALIZED`）与初始化未完成（`DESKTOP_PG_MIGRATION_INCOMPLETE`）区分、卷缺失、卷标签不符、容器缺失、容器标签不符、挂载卷不符、非本机 `DOCKER_HOST`、非回环 `0.0.0.0` 端口、`check_schema` 未迁移与维度冲突（384 vs 512），均拒绝启动且绝不调用 `rm` / `volume rm`、绝不生成 SQLite |
| **6. 超时、取消、服务重启重解端口、退出不删持久卷与清理故障** | `test_b2_1_matrix6_timeout_cancel_restart_and_cleanup_unverified` & `test_b2_1_matrix6_watch_service_rebinds_port_on_restart`：引擎超时呈现中文界面提示与重试（`DESKTOP_PG_DOCKER_TIMEOUT`）、`startup.json` 脱敏且零拉起后台 API；取消事件立即中止（`DESKTOP_PG_CANCELLED`）；服务崩溃由 `watch_service` 重启时重新解析端口（`54411 -> 54412`）；`destroy_managed_instance` 在 `ps`/`volume ls` 失败时返回 `ok=False` 与 `unverified`，绝不按公共前缀批量删除；原有 `test_desktop_runtime.py` 与 `test_desktop_startup.py` 全部通过验证原路径可用 |

### 本轮测试资源归属及逐名清理证据
- 端到端测试创建 1 组带 `smartpv.desktop_managed=true` 与唯一 `smartpv.desktop_instance_id` 标签的容器与命名卷，并在测试 `finally` 块中通过 `destroy_managed_instance(data_root)` 先核验标签匹配后按精确 ID/卷名删除并核实 `ok=True`。
- 定稿回归后通过 `docker ps -a --filter label=smartpv.desktop_managed=true` 与 `docker volume ls --filter label=smartpv.desktop_managed=true` 复核均为空，宿主机已有 `docker-*` 容器与既有卷未受任何影响。

---

## 4. 未验证项与回退方法

- **未验证项**：
  1. 真实 Windows 冷机（实际关闭共享 Docker Desktop 引擎再桌面双击快捷方式启动）单列为最终人工验收项（HITL），本轮按要求不得实际关闭本机共享 Docker 引擎。
  2. 按 B2.1 范围未切换正式桌面默认数据库，未执行 `B2.2`（历史 SQLite 迁移演练）、全量 Python 回归或 Node 前端测试，未接入本地 ONNX 模型目录跑模型推理。
- **回退方法** 先核对本卡提交及后续差异，保留其他工作，只反向应用本卡修改。不得删除已有实例、卷或登记。

---

## 5. PG04-B2.1-R1 集中返修记录（2026-12-17）

依据 [PG04-B2.1 独立验收与 R1 执行卡](tier2_p0b_pg04_b2_1_review_codex.md) 中的 R1 修订要求，集中修复 A/B/C 三项缺陷并保留现有已通过的 PG16 持久化与结构拦截路径：

### 5.1 三项 R1 修复摘要

1. **R1-A｜每用户 Docker 安装路径发现**：
   - 在 [src/support_agent/desktop_postgres.py](../src/support_agent/desktop_postgres.py) 的 `resolve_docker_executable()` 与 `resolve_docker_desktop_executable()` 中，优先补齐 `%LocalAppData%\Programs\DockerDesktop\resources\bin\docker.exe` 与 `%LocalAppData%\Programs\DockerDesktop\Docker Desktop.exe`，并保留原有 `Programs\Docker\Docker` 与 `ProgramFiles` 布局及找不到时的 `DESKTOP_PG_DOCKER_NOT_FOUND` 中文错误。
2. **R1-B｜初始化异常保护、预检阻断与失败后安全重试**：
   - `_validate_local_docker_environment()`：`DOCKER_CONTEXT` 未指定时，若 `docker context show` 返回非零或空输出，明确抛出 `DESKTOP_PG_CONTEXT_QUERY_FAILED`，不再静默当作本机引擎。
   - `initialize_instance()`：校验 `volume ls` 与 `ps -a` 返回码均为 `0`（失败抛 `DESKTOP_PG_PRECHECK_FAILED`）且无冲突、未取消后才写入临时清单与凭据；`volume create` 后立即调用 `_verify_volume_ownership()` 核实本轮标签再 `docker run`；进入迁移前发生异常时调用 `destroy_managed_instance()` 回滚，**仅在回滚核验 `ok=True` 时清除临时清单允许重试**，若回滚未核实或异常则**保留清单**并抛出 `DesktopCleanupError`（保留原始 `original_error`）；进入迁移后失败同样保留清单（`initialized: False`）。
   - `_verify_ownership()` 对停机容器执行 `docker start` 前先检查 `cancel_event`；`destroy_managed_instance()` 清理前先验证本机 Docker 环境。
3. **R1-C｜桌面关闭与后台重启并发同步**：
   - 在 [scripts/start_desktop.py](../scripts/start_desktop.py) 中引入 `server_lock` 与 `launch_service_if_running()` / `stop_active_service()`，`initialize()` 与 `watch_service()` 在任何阻塞等待（包括 `_resolve_pg_endpoint()`）返回后均检查 `stopping.is_set()`，在锁内检查 `stopping` 与 `service_log.closed` 后再 `Popen`；
   - `watch_service()` 在重启耗尽 3 次或退出时调用 `_show_restart_exhausted()` 更新 `startup.json`（`error_code: "DESKTOP_SERVICE_RESTART_EXHAUSTED"`）并展示可见中文错误界面；主线程 `finally:` 按 `stopping.set()` → `watcher_thread.join(timeout=5)` → `stop_active_service()` → `service_log.close()` 顺序关闭，彻底消除关闭后启动新 API 进程、遗留孤儿进程及向已关闭日志写入的问题。

### 5.2 R1 红绿 TDD、合并回归与清理证据

| 验证环节 | 命令 | 退出码 | 结果摘要 | 耗时 / 证据路径 |
| --- | --- | --- | --- | --- |
| R1-A/B/C 局部红灯 | `python -m pytest -q tests/test_pg_b2_1_desktop_pg.py -k "r1_"` | `1` | R1-A 与 R1-B 预检/回滚/归属、R1-C 耗尽 UI (`4 failed, 1 passed` in `9.98s`)；补齐并发同步后 R1-C 关闭期竞态精确复现 `assert 2 == 1` (`1 failed` in `2.16s`) | `9.98s` / `2.16s` |
| R1-A/B/C 局部绿灯 | `python -m pytest -q tests/test_pg_b2_1_desktop_pg.py -k "r1_"` | `0` | `5 passed, 6 deselected` | `2.66s` |
| 全仓 Ruff 检查 | `.\.testdeps\bin\ruff.exe check --no-cache .` | `0` | `All checks passed!` | — |
| 定稿后桌面合并回归 | `python -m pytest -q -W error::pytest.PytestUnhandledThreadExceptionWarning tests/test_desktop_runtime.py tests/test_desktop_startup.py tests/test_pg_b2_1_desktop_pg.py` | `0` | **`14 passed, 0 warnings`**（原桌面 3 项 + B2.1 主矩阵 6 项 + R1-A/B/C 5 项，全流程与端口变化保持通过） | `26.72s`，日志存 `.pytest-runs/pg04_b2_1_r1_module.log`（写入于 `2026-12-17 10:02:11`，晚于最后修改 `10:00:58`） |
| 宿主机残留核验 | `docker ps -a --filter label=smartpv.desktop_managed=true` / `docker volume ls --filter label=smartpv.desktop_managed=true` | `0` | 均为空（零残留容器与测试卷） | 标准输出 |

- **R1 未验证项**：同第 4 节（真机冷机双击由最终 HITL 验收；未改正式桌面库、未进入 `B2.2`、未跑无关全量或 Node）。已知衔接项（正式切换前 PG 模式忽略 `.env` 后非数据库配置如本机模型目录与知识库路径的保留方式）留待 `B2.3`/`B2.4` 正式切换设计时处理。

---

## 6. PG04-B2.1-R2 局部补修记录（2026-12-17）

依据 [PG04-B2.1 独立验收与 R2 单卡](tier2_p0b_pg04_b2_1_review_codex.md#给-gemini-的-b21-r2-单卡)，在不改动已通过的 R1-A/C 及现有持久化主路径前提下，仅针对初始化流程的两项剩余缺陷完成局部补修（改动限定于 [src/support_agent/desktop_postgres.py](../src/support_agent/desktop_postgres.py) 与 [tests/test_pg_b2_1_desktop_pg.py](../tests/test_pg_b2_1_desktop_pg.py)）。

### 6.1 两项 R2 补修与初始化五阶段生命周期

1. **R2-1｜Docker 自定义上下文空地址防护（共用校验入口）**：
   - 将 `_is_local_docker_host(raw_host, *, allow_empty=False)` 拆分为默认严格模式（空串、空白串与 `<no value>` 一律判定为 `False`）与 `allow_empty=True`（仅用于未设置或空串的 `DOCKER_HOST` 环境变量）。
   - 新增 `_validate_context_endpoint()` 并在 `_validate_local_docker_environment()` 中统一覆写显式 `DOCKER_CONTEXT` 与活动 `docker context show` 两条路径：非内置上下文（`default` / `desktop-linux` 以外）必须经 `docker context inspect` 返回非空且有效本地端点（`npipe://`、`unix://` 或回环地址）；空输出、`"<no value>"` 或查询失败抛 `DESKTOP_PG_CONTEXT_QUERY_FAILED`，非本机端点抛 `DESKTOP_PG_REMOTE_DOCKER_REJECTED`。
   - `initialize_instance()`、`ensure_ready()` 与 `destroy_managed_instance()` 共用同一校验逻辑，未确认本地归属前零次发起资源创建或删除。

2. **R2-2｜初始化五阶段生命周期区分与部分登记文件失败回滚**：
   - 新增 `InitStage(StrEnum)` 显式区分 `initialize_instance()` 五个生命周期阶段，并升级 `_write_json_atomic()` 使用 `tempfile.NamedTemporaryFile(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp", delete=False)` 写入后先关闭句柄再原子替换，捕获 `OSError` 清理自身临时文件并包装为脱敏 `DesktopPostgresError("DESKTOP_PG_REGISTRY_WRITE_FAILED", ...)`，消除固定 `.tmp` 目录冲突与原始系统异常外泄。

| 阶段 | 状态标识 | 本阶段产出资源 | 失败后恢复责任与处理 |
| --- | --- | --- | --- |
| ① 尚未创建任何资源 | `InitStage.NOT_STARTED` | 无（仅只读预检与取消检查） | 既有清单/凭据保持原状并抛 `DESKTOP_PG_ALREADY_INITIALIZED`；预检失败或取消不删既有文件、不调 Docker |
| ② 已写入部分/全部本地登记文件 | `InitStage.LOCAL_REGISTRY_WRITING` | 仅本次新写入的 `postgres-instance.json` / `postgres-credentials.json`（登记于 `written_local_files`） | 绝不调用 Docker 删除；仅逆序精准撤销本次写入的本地文件后抛出脱敏 `DESKTOP_PG_REGISTRY_WRITE_FAILED`，同一目录可直接重试；若本地 `unlink` 失败或残留，抛 `DesktopCleanupError`（`ok=False`，保留原始错误与 `.desktop` 恢复提示） |
| ③ 已创建 Docker 资源 | `InitStage.DOCKER_RESOURCES_CREATING` | 本轮受管命名卷与容器（含已回写 `container_id`） | 调用 `destroy_managed_instance()` 按标签逐名清理；仅在 Docker 清理核验 `ok=True` 且本地文件回滚成功时允许同目录重试；清理异常或未核实则保留登记并抛 `DesktopCleanupError` |
| ④ 已开始数据库迁移 | `InitStage.MIGRATING` | 已建库/执行 `scripts/migrate.py`（`initialized: False`） | **禁止盲目删除或重建** Docker 资源与登记文件；保留现场供排查，后续 `initialize_instance` 报 `DESKTOP_PG_ALREADY_INITIALIZED`、`ensure_ready` 报 `DESKTOP_PG_MIGRATION_INCOMPLETE` |
| ⑤ 已完成初始化 | `InitStage.COMPLETED` | `initialized: True` 且通过结构与 `vector(512)` 校验 | 返回脱敏 `DesktopPostgresEndpoint`；后续禁止重复初始化 |

### 6.2 R2 红绿 TDD、合并回归与清理证据

| 验证环节 | 命令 | 退出码 | 结果摘要 | 耗时 / 证据路径 |
| --- | --- | --- | --- | --- |
| R2 局部红灯（实现前） | `python -m pytest -q tests/test_pg_b2_1_desktop_pg.py -k "r2_"` | `1` | `2 failed, 11 deselected`（复现 `_is_local_docker_host("")` 返回 `True` 及 `_write_json_atomic` 抛出未包装 `OSError`） | `0.72s` |
| R2 局部绿灯（实现后） | `python -m pytest -q tests/test_pg_b2_1_desktop_pg.py -k "r2_"` | `0` | `2 passed, 11 deselected` | `0.20s` |
| 全仓 Ruff 静态检查（定稿） | `.\.testdeps\bin\ruff.exe check --no-cache .` | `0` | `All checks passed!`（已将 `InitStage` 改为 `StrEnum` 并修齐行宽） | — |
| 定稿后桌面三模块回归 | `python -m pytest -q -W error::pytest.PytestUnhandledThreadExceptionWarning tests/test_desktop_runtime.py tests/test_desktop_startup.py tests/test_pg_b2_1_desktop_pg.py` | `0` | **`16 passed, 0 warnings`**（含原桌面 3 项 + B2.1 主矩阵 6 项 + R1-A/B/C 5 项 + R2 2 项；本机 Docker 管道测试于沙盒外执行） | `25.13s`，日志存 `.pytest-runs/pg04_b2_1_r2_module.log`（写入于 `2026-12-17 10:17:21`，晚于最终代码与测试修改 `10:16:22`） |
| 宿主机测试资源清理核验 | `docker ps -a --filter label=smartpv.desktop_managed=true` / `docker volume ls --filter label=smartpv.desktop_managed=true` | `0` | 均为空（零残留测试容器与命名卷，既有 `docker-*` 容器未受影响） | 标准输出 |

- **R2 未验证项**：整机冷启动（实际关闭共享 Docker Desktop 后双击快捷方式）、正式桌面快捷方式切库、真实 ONNX 模型检索与历史 SQLite 业务数据迁移（均属后续 `B2.2`/`B2.3`/`B2.4` 或 HITL 范围，本轮未触碰真实业务库、未改版本号且未提交/推送）。
