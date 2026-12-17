# PG04-B2.1 独立验收与 R1 执行卡

2026-12-17 · main / a6428d4 · v1.20.0 · [规格与矩阵](tier2_p0b_pg04_b2.md) · [交付](tier2_p0b_pg04_b2_1_report.md)

**R2 最终通过，允许进入 B2.2 隔离迁移演练。** 以下按时间保留初验和返修记录，以末节为准。正式桌面与用户数据仍未切换。

## 证据与分工

- Gemini 的 .pytest-runs/pg04_b2_1_module.log 于 09:49:56 写入，晚于最后修改的测试文件 09:48:59。9 passed in 26.05s。复用无界面窗口替身调用 start_desktop、真实 desktop_server、/ready、登录与会话回读、原桌面回归。Codex 全仓 Ruff 通过。未重跑全量或 Node。
- Codex 在独立临时目录通过 DesktopPostgresManager 新建专属 PG16。写入合成会话、中文消息及 512 维片段，停止该容器再 ensure_ready。端口变化，容器 ID 和卷名保持一致。新建 asyncpg 连接按原 ID 读回消息与全部 512 个分量。另建一张表触发 DESKTOP_PG_SCHEMA_INVALID，表仍在，SQLite 文件 0 个。清理报告容器与卷均 cleaned，独立按 ID 和精确卷名核对均不存在。
- 未停止共享 Docker Desktop、操作已有卷或业务库。未验证整机冷启动、正式快捷方式切库、真实 ONNX 推理、实际历史迁移。以下反例使用进程级临时环境或替身，不代表本机已有数据受损。

## 给 Gemini 的 R1 修订执行卡

沿用原卡与 [协作流程](agent_workflow.md)，原工作区增量修复。先检查下列复现证据，允许更简洁的等价实现和必要关联测试。三个问题一次交付，逐行为先红后绿。

### A｜矩阵 2，实际安装路径缺失

仅在临时子进程清空 PATH，实际 docker.exe 文件存在，resolve_docker_executable 却抛 DESKTOP_PG_DOCKER_NOT_FOUND。本机安装位置为 %LOCALAPPDATA%/Programs/DockerDesktop/resources/bin/docker.exe，代码只覆盖该目录下的 Programs/Docker/Docker 等其他布局。原测试只构造 ProgramFiles 布局。

补齐每用户安装目录，保留既有布局。用临时目录模拟该路径，清空 PATH，从真实解析入口验证可找到 CLI 和对应 Desktop 启动文件。测试不存在时仍有中文分类。不得修改系统 PATH 或实际关闭共享引擎。

### B｜矩阵 3、5、6，预检失败仍创建，失败后无法重试

Codex 用 runner 替身分别令 context show、volume ls、ps 返回非零和空输出，其他探测成功。三组均继续调用 volume create。在 ps 返回时设置取消事件也会继续。模拟创建失败后清单已存在，重新初始化报 ALREADY_INITIALIZED，ensure_ready 报 MIGRATION_INCOMPLETE。未实际操作陌生资源。

- 上下文和资源清单未经确认不得当作本地或空。明确上下文与引擎归属，禁止在查询异常时继续变更资源。创建前再次检查取消；对已登记容器的 start 也要检查。卷创建后核实本轮归属再挂载。测试清理同样只限已核实的本机、本轮资源。
- 用不同子场景覆盖查询失败、确认无资源、同名冲突、查询后取消、创建失败和失败后重试。前置失败不得产生占位清单或凭据。已进入创建阶段时只在能确认本轮资源均未创建或已安全清理时允许重试；状态不明或已有数据时保留登记并给出可操作的恢复提示，保留原问题和清理状态。禁止无条件删除清单、卷或重建库。正常已初始化实例不得再次初始化。

### C｜矩阵 6，关闭窗口后后台仍调用启动

在真实 start_desktop.main 配合窗口和 Popen 替身中，第一次正常加载后模拟 API 退出。第二次 ensure_ready 用事件通知窗口关闭，等待 cancel_event 已设置再返回端点。两次 Popen 调用时取消标志依次为 False、True。watch_service 刷新端点后未再检查停止状态。此处证实的是错误的启动调用，未观察到真实孤儿进程。

同步首次启动、监控重启与退出，完成阻塞等待后检查取消；处理进程创建和关闭交错，确保不遗留子进程或向已关闭日志继续写入。用事件同步，避免用固定睡眠碰运气。对照验证正常崩溃重启重新解析端口，关闭期间重连仅第一次 Popen，初次取消零次 Popen。重试耗尽要有可见的脱敏失败提示，不应仍显示 ready。

## 交付及停止点

只改桌面 PG 管理、启动生命周期及直接相关测试和报告。保留健康路径、原 SQLite 桌面及端口变化验证。定稿后一次执行 python -m pytest -q -W error::pytest.PytestUnhandledThreadExceptionWarning tests/test_desktop_runtime.py tests/test_desktop_startup.py tests/test_pg_b2_1_desktop_pg.py 和 .testdeps/bin/ruff.exe check --no-cache .。新增其他测试节点则一并纳入。追加原报告和 CHANGELOG，列出三组红绿、命令、时间、退出码、清理及未验项；回退只撤销本卡差异。不得使用用户数据、已有卷或真实配置，不部署、不提交、不推送、不切库、不进入 B2.2。

后续衔接，非本次额外阻断：正式切换前核对 PG 模式忽略 .env 后非数据库设置的保留方式，特别是本机模型目录与知识库路径。此次 512 维存储验证不等于真实检索可用。

## R1 独立复验与局部设计复查（2026-12-17）

基线 main / a6428d4。复核 .pytest-runs/pg04_b2_1_r1_module.log 于 10:02:11 写入，晚于最后代码与测试 10:00:58。Gemini 桌面合并回归 14 passed in 26.72s，含真实服务入口和重试耗尽提示。Codex 独立全仓 Ruff 通过，未重复全量或 Node。

- A 通过。沙箱重定向 LOCALAPPDATA，故改在真实用户环境的独立进程中清空 PATH。samefile 确认发现的 docker.exe 与原路径相同（扩展名大小写不同），Docker Desktop 启动文件也可定位。未改系统 PATH 或关闭共享引擎。
- B 原反例通过。替身分别令 context show、volume ls、ps 非零，或在 ps 返回时取消。四组均无建卷调用，未留清单和凭据。另用真实临时命名卷，仅替换容器创建为失败，保留 DESKTOP_PG_CONTAINER_CREATE_FAILED。原卷逐名确认不存在，两份登记均清除，同目录真实重试成功。停止新建容器再拉起，端口变化、容器 ID 和卷名相同，独立连接按原 ID 读回中文消息和 512 个分量。额外表触发 DESKTOP_PG_SCHEMA_INVALID，表保留、无 SQLite。清理后按 ID 和卷名复核无残留。
- C 通过。复用初验事件时序，真实 main 配窗口与进程替身，二次解析等待取消后再返回。启动时取消标志由 [False, True] 变为 [False]。未操作日常客户端。
- 未验项仍为整机冷启、正式快捷方式、真实模型检索及历史迁移。保持原库。以下仅针对原 B 的两条判定，不重做 A、C。

## 给 Gemini 的 B2.1-R2 单卡

按 [协作流程](agent_workflow.md) 先核查两项反例，再按状态边界修正。优先只改 src/support_agent/desktop_postgres.py、tests/test_pg_b2_1_desktop_pg.py、原报告和本卡更新日志。允许等效实现。

1. **本地归属不明确仍创建。** 将 DOCKER_CONTEXT 设为虚构自定义名称，使用纯 runner 替身。context inspect 成功但 stdout 为空，info 和两项清单查询正常。实测进入 volume create，替身在此停止。未接触远端。_is_local_docker_host 把空值当作本地。区分可省略的环境变量与必须有效的查询结果，明确确认实际所选端点在本机后才允许资源操作。覆盖显式与当前上下文、空白/异常结果、已确认本地与非本地对照。初始化、启动、测试清理共用判定，未确认时不得发起资源变更。
2. **本地登记失败导致无法重试。** 两份 JSON 写入位于初始化保护范围外。临时目录中使用只读 Docker 查询替身，令 credentials_path.with_suffix('.tmp') 预先存在同名目录。真实文件写入 PermissionError 后清单存在、凭据缺失。移除测试制造的阻塞后，初始化仍报 DESKTOP_PG_ALREADY_INITIALIZED，ensure_ready 报 DESKTOP_PG_MIGRATION_INCOMPLETE。直接注入第二次写入 OSError 也复现。两次均未建卷。把两份登记作为可恢复的一步，单文件原子替换不足以保证成对完成。测试首份和第二份写入失败、重试、既有登记不覆盖。使用独立临时文件时可用故障注入验证。失败须受控脱敏，尚未创建资源时仅撤销可证实本次写出的文件，不得误删原有文件或调用 Docker 删除。清理不确定时保留原始分类和恢复提示。已经开始迁移的状态继续禁止盲删或重建。

只对这两个边界做局部红绿，定稿合并一次原桌面三个测试模块及全仓 Ruff，复用已有证据。追加实际命令、日志、清理与未验项。禁止操作真实数据、既有卷、关闭 Docker、提交、推送或进入 B2.2。若返修仍受阻，先交付证据并回到方案评审，不继续堆补丁。

## R2 最终独立验收

2026-12-17，main / a6428d4。复核 R2 的阶段划分和异常处理。初始化顺序为预检、写本地登记、创建专属资源、迁移、完成。迁移开始后保留现场，不能沿用创建前的撤销策略。

- Gemini 的 .pytest-runs/pg04_b2_1_r2_module.log 于 10:17:21 完成，晚于代码与测试最后修改时间 10:16:22。桌面三模块 16 passed in 25.13s。复用其完整入口回归及前轮真实重启回读、取消和端口变化证据。Codex 全仓 Ruff 通过。
- Codex 独立检查显式选择和当前选中的自定义 Docker 上下文。空串、空白、缺值占位符和模拟非本机地址均在资源操作前拒绝，已确认本机管道通过。共 10 组替身对照。默认及 desktop-linux 沿用内置名称信任逻辑，本结论限所测自定义端点。
- 分别让首份清单、第二份凭据的原子替换失败，两次都返回 DESKTOP_PG_REGISTRY_WRITE_FAILED，临时登记目录为空。再让第二份失败并叠加清单撤销失败，原分类保留，清理为 unverified，清单留存供排查。
- 独立真实 PG16 实验。第二份写入失败后同目录重试，保留上轮曾造成冲突的同名 .tmp 目录，成功初始化 512 维实例。再次初始化被拒绝，两份登记逐字节未变，ensure_ready 仍指向同一容器。测试结束容器和卷均 cleaned，再按精确 ID 与卷名确认不存在。
- 未重复全量 Python、Node，未停止共享 Docker 或执行实际冷机双击、正式切库、真实 ONNX 推理及历史迁移。后续切换前应验证模型与知识库目录配置保留、真实冷启、备份恢复和用户数据完整性。
