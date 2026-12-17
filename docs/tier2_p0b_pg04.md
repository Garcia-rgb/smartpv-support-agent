# B1-PG04｜开发、测试与部署统一 PostgreSQL

2026-12-16 · v1.20.0 / c42a0d7 · [协作方式](agent_workflow.md) · [阶段计划](tier2_implementation_v2.md) · [PG03 验收](tier2_p0b_pg03_review_codex.md)

[PG04-A 已通过](tier2_p0b_pg04_a_review_codex.md)，[PG04-B1 R1 已通过](tier2_p0b_pg04_b1_review_codex.md)。[PG04-B2](tier2_p0b_pg04_b2.md) 已确认桌面同步切换 PostgreSQL，[B2.1 隔离启动通过](tier2_p0b_pg04_b2_1_review_codex.md)，[B2.2 预实验完成，待实现](tier2_p0b_pg04_b2_2.md)。当前用户库尚未切换。

## PG04-A 历史任务

请在 SmartPV 仓库 main 只实现 PG04-A（AFK），读完本卡及上方三份资料再动手。目标是让开发者运行共享数据库测试时使用独立 PostgreSQL 16 + pgvector，在本机存在项目配置时仍能安全、可重复地验证应用请求。PG01 已验证迁移启动，PG02 已验证漂移检查，PG03 已验证合成数据恢复。沿用已有隔离经验，不引入新的服务依赖。

### 现场与范围

tests/conftest.py 在 hermetic_settings 运行前导入应用，db_session 使用临时 SQLite 和 create_all，client 还传入 SQLite 占位地址。先核查 src/support_agent/db.py 的导入行为、应用依赖覆盖和 CI。允许修改共享测试夹具、测试专用启动辅助、直接受影响的业务测试、相应 CI 测试步骤与测试说明。用例显式验证历史 SQLite 迁移、备份或桌面兼容的路径保留，逐项列出理由。若必须改生产行为或需要外部服务，记录最小复现后停下交 Codex 评审。

### 按行为先红后绿

1. 在临时工作目录用虚构无效 DATABASE_URL 与临时 .env 做子进程反例，覆盖 pytest 收集、应用导入及首次请求。先证明现状使用了外部配置或共享会话方言为 sqlite。禁止继承真实配置、连接外部库或打印连接串。收集与纯单元测试无需启动 Docker，实际数据库测试缺少 Docker 要明确失败，不允许静默跳过或回退。
2. 只启动本轮新建的 pgvector/pgvector:pg16 容器，回环随机端口、随机凭据、唯一运行标识。建议每个测试进程复用一个容器，以迁移到 0001 并通过结构检查的无连接模板为每例创建独立库。也可逐库迁移并报告耗时。禁止对外部 URL 执行迁移、删库或清表。验证实际会话使用 PostgreSQL、vector 可用、迁移版本正确，不得靠 create_all 补结构。
3. 通过现有 HTTP 客户端写入中文会话或消息，提交后从独立会话读回。核实配置、依赖与请求指向同一临时库。第二个独立库看不到前一库提交的数据，单独跑或交换顺序结果相同。覆盖异常退出时恢复 overrides、释放连接、清理自建库和容器，按挂载清单核实匿名卷。模拟清理查询失败须报告未验证并使测试失败，保留原故障。不可按公共名称批量清理。
4. 检查其余直接创建 SQLite 的业务测试，能在本卡迁入共享夹具的一起迁入。保留历史兼容测试和 PG01–03 专用隔离环境，不削弱断言。先记录耗时再优化，暂缓新增容器管理框架与并行提速。

### 回归、交付和停止点

局部 TDD 后，由 Gemini 统一跑一次全量 Python 回归（共享 conftest 影响全仓，先确认所有真实库入口均已隔离），使用 python -m pytest -q -W error::pytest.PytestUnhandledThreadExceptionWarning 和 .testdeps/bin/ruff.exe check --no-cache .。全量已覆盖的不再单跑，前端不变免 Node。日志留本地。交付 docs/tier2_p0b_pg04_a_report.md、CHANGELOG Unreleased 与改动清单，列出红绿命令、退出码、通过/跳过/失败数、耗时、隔离与清理证据、剩余 SQLite 路径、未验证项及回退方法。失败时仅撤销本卡自己的变更，保留用户工作。禁止修改 0001、生产配置、默认后端、版本、打包和 Redis，禁止提交、推送、部署或启动下一卡。等 Codex 独立验收。

## 后续顺序（本次不执行）

- PG04-B 统一开发与部署入口。src/support_agent/config.py、.env.example 与 Dockerfile 仍默认 SQLite，docker-compose.yml 已指定 PostgreSQL。建议显式配置 PostgreSQL，缺配置时启动给出脱敏提示，保留离线帮助与版本命令。先核实桌面、CLI、历史备份入口的兼容影响，涉及用户数据或启动方式的选择单独确认。
- PG04 收尾验证源码及 Compose 的空库迁移、重复启动、漂移拒绝与业务回读。回退使用原版本及独立旧配置，禁止自动搬迁或改写旧库。再评估 PG05 打包，B1 通过后才进入 B2。

## PG04-B1 初次交付规格（历史）

AFK，基于已验收 PG04-A。先读 [协作流程](agent_workflow.md) 和本卡。只做开发与部署入口切换前的 doctor 数据库诊断脱敏。当前 src/support_agent/cli.py 的 _database_row 在成功和异常路径拼接完整地址，创建引擎也在异常处理外。切换至含凭据的 PostgreSQL 配置前先处理这一点。

- 仅改数据库诊断实现、tests/test_cli.py 及直接相关测试、交付报告和 CHANGELOG Unreleased。保留 doctor、--strict 的现有退出语义及成功时的文档与片段统计。显示后端、检查结果、可操作建议及安全错误分类，省略连接串、用户名、口令、查询参数、原始异常和 SQL。创建引擎失败也要受控，已创建的引擎要释放。
- 先红后绿。用合成配置与替身制造成功、地址解析失败、连接失败、查询失败、释放失败。检查真实命令路径的 stdout/stderr、退出码和统计，断言已到达对应分支且未回显合成标记。保留临时 SQLite 兼容测试。用 PG04-A 自建临时库补一次成功回读。不要读取开发机配置、连接外部服务或修改真实数据。
- 只跑 CLI 相关回归与全仓 Ruff。交付 docs/tier2_p0b_pg04_b1_report.md，列出变更、红绿命令与退出码、清理、未验项、回退办法。回退仅撤销本卡修改。不提交、推送、部署或改版本。禁止切换默认后端、修改 0001、桌面、备份、Redis、打包。下一步 PG04-B2 再评审入口兼容与用户选择。
