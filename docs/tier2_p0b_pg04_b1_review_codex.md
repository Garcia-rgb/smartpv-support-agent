# PG04-B1 独立验收与 R1 返修

2026-12-17 · main / f8fa495 · v1.20.0 · [任务卡](tier2_p0b_pg04.md) · [交付报告](tier2_p0b_pg04_b1_report.md)

**R1 最终通过，可进入 PG04-B2 兼容性评审。** 初验发现的冷启动问题已关闭。下文保留初验与修订过程，最终实测见末节。

## 证据

Gemini 日志 .pytest-runs/pg04_b1_cli.log 于 09:03:35 写入，晚于 cli.py 08:58:51 和 test_cli.py 09:02:42。18 通过，4 警告，11.69 秒。复用 PG04-A 临时 PostgreSQL 的 1 文档 / 2 片段回读及连接、查询、释放替身测试。Codex 全仓 Ruff 通过。未重跑容器、全量 Python 或 Node。

Codex 使用临时空目录和最小环境，每组均重新执行 python -m support_agent doctor 及带 --strict 的命令。沙箱尝试超时，改在沙箱外用相同合成输入复测，8 个进程均返回。未读取项目 .env 或连接业务库。

| 合成输入 | 普通 / 严格退出码 | 实测 |
|---|---|---|
| SQLite 临时库，文件名带标记 | 0 / 1 | 两次正确显示 2 documents / 3 chunks，未回显标记，默认环境存在警告 |
| 非法地址文本 | 1 / 1 | 均出现 ArgumentError 回溯，未输出受控分类 |
| PostgreSQL 不存在的驱动 | 1 / 1 | 均出现 NoSuchModuleError 回溯，未输出受控分类 |
| PostgreSQL 非数字端口，含合成标记 | 1 / 1 | 均出现 ValueError 回溯且输出包含合成标记 |

交付报告第 3 节已指出导入链。cli.py 的 _database_row 可返回警告，但 _collect_rows 随后执行 _cache_row，在 try 之前导入 services.cache，进而加载 models 和 db.py:14，再次以同一配置创建引擎。_render 未执行。进程内已加载模块的测试不能替代首次导入。严格模式即使退出 1 也需要区分正常告警与未捕获异常。非数字端口反例仅证实合成标记回显，未使用真实凭据。

## 2026-12-17 重新评审与对照实验

本节和下方任务卡替代此前 R1 的文件限制和跳过缓存检查建议。此处记录返修前状态。

- 调用关系。doctor → _collect_rows → _database_row 返回受控诊断，随后 _cache_row 导入 services.cache。其顶层 models 导入经 db.py 再次建引擎。get_store、内存探测和 close_store 都不需要 ORM。只有 load_hits_by_id 回查片段时才用 DocumentChunk、SourceDocument。RAG 通过 services/rag.py 调用此函数，必须验证回查与过滤行为。
- 取舍。跳过缓存会丢掉一项独立诊断。整体改造 db.py 会影响服务会话与启动。优先延迟导入两个模型，保持缓存和数据库两行独立，并保留类型信息。暂缓全局会话重构。
- Codex 临时实验。复制当前 src/support_agent 到临时目录，补入仓库 config/agent.toml 作为包默认配置。只在副本中将两个模型改为 TYPE_CHECKING 下导入，并在 load_hits_by_id 构造查询前局部导入。使用最小环境、默认 hash、进程内缓存、每次全新 python -m support_agent doctor。首次副本缺默认配置，补齐后下表 10 次执行均符合预期。所有输出均含缓存 OK 与后续限流行，无回溯和合成标记。未修改仓库源码，未在副本验证真实 PG 回查、Redis 或外部模型。临时目录已清理。

| 输入 | 普通 / 严格 | 副本实测数据库行 |
|---|---|---|
| 非法地址 | 0 / 1 | DATABASE_URL_INVALID |
| 不存在的异步驱动 | 0 / 1 | DATABASE_ENGINE_INIT_FAILED |
| 合成非数字端口 | 0 / 1 | DATABASE_URL_INVALID |
| 内存 SQLite 无业务表 | 0 / 1 | DATABASE_QUERY_FAILED |
| 临时 SQLite 两表已造数 | 0 / 1 | 2 documents / 3 chunks |

正常库严格模式退出 1 来自默认环境的其他警告。验收必须检查具体行和汇总，不能只判断退出码。

## 给 Gemini 的 PG04-B1-R1 修订执行卡

AFK，沿用现工作区。先核实原交付、上表与调用链。有不同判断请说明证据并选择满足相同行为的更小改法，不重复实现。若已按旧卡开工，保留有效测试，撤掉因数据库告警而跳过缓存的临时分支。无需重写现有诊断。

**目标与边界**。数据库配置错误时依然获得完整的真实诊断。允许改 services/cache.py 中 ORM 依赖加载位置与类型导入、必要的 cli.py 诊断代码、直接相关测试、原报告与 CHANGELOG 本卡条目。不得改变 Redis、权限过滤、缓存命中顺序、默认数据库、迁移、桌面或服务启动行为。不得改写外部环境、静默换库、伪造缓存成功或屏蔽异常。若必须变更这些行为，报告最小反例与选项，停下等待评审。

1. 先在未修复代码上复现非数字端口，再覆盖非法地址、缺失驱动。临时目录加最小环境，真实全新 CLI 进程，普通和严格模式。检查数据库分类与操作建议、内存缓存实际检查、后续行和汇总，stdout/stderr 均不含运行时合成标记、明文地址、原始异常、SQL 或回溯。失败断言不打印捕获原文。按上表验证，已有有效成功与缺表用例可复用。
2. 建议按副本做最小修改。通过独立进程或等效观察确认缓存探测不再初始化业务引擎。独立缓存读取故障用替身验证仍为 FAIL、退出 1，已创建存储正常关闭。保留现有数据库释放失败与双故障覆盖。不要用真实 Redis 或业务库。
3. 定稿后合并执行一次 python -m pytest -q -W error::pytest.PytestUnhandledThreadExceptionWarning tests/test_cli.py tests/test_cache.py::test_get_store_reuses_one_instance tests/test_cache.py::test_cached_hits_are_filtered_by_current_metadata tests/test_enterprise_framework.py::test_disabled_document_is_removed_from_queries_and_cached_hits 。若新增用例在其他文件，加入对应节点。使用 PG04-A 自建资源，核对清理。另跑 .testdeps/bin/ruff.exe check --no-cache .。不重复全量、Node 和已包含的 PG 回读。
4. 交付前自行按矩阵对照，追加 docs/tier2_p0b_pg04_b1_report.md 和 CHANGELOG，记录红绿命令、退出码、耗时、关键反例、未验项及清理。原报告回退方式改为仅撤销本卡差异，避免覆盖共享文件。已知阻断须明确标记，不能后移。禁止提交、推送、改版、部署或进入 PG04-B2。

**判定**。真实命令崩溃、回显、错误退出、漏做独立检查或回查过滤回归均阻断。无关文案、额外优化单列，不扩卡。Codex 按同一矩阵一次复验，保留有效证据。

## R1 最终独立验收

2026-12-17，基线 f8fa495。正式工作区通过 PG04-B1，尚未切换默认后端。保留 v1.20.0，变更记入 Unreleased。

- Gemini 将 ORM 的运行时导入移入 load_hits_by_id 的非空回查路径，类型检查仍可用。核对 diff 未改变缓存查询顺序、可见性过滤和 Redis 配置。合并日志 .pytest-runs/pg04_b1_r1_module.log 完成于 09:19:39，晚于最后修改的 cache.py（09:18:41）。28 项通过，4 条 Alembic 配置弃用警告，20.54 秒。复用[交付报告](tier2_p0b_pg04_b1_report.md)中的 PG16 回读（1 文档、2 片段）、回查过滤、停用资料和清理证据。Codex 全仓 Ruff 通过。
- Codex 在临时目录用最小环境和当前 src 重跑上表五种输入 × 两种模式。10/10 均符合对应分类或计数、退出码、缓存 OK、限流行及汇总要求。合并 stdout 和 stderr 未见合成标记、数据库 URL 前缀、原始 SQL 或回溯。原三种无效配置从两种模式均抛异常变为正常返回警告。
- 额外验证两组组合故障。全新进程在非法端口下调用实际 CLI main，注入读取失败的缓存替身，普通及严格模式均报 DATABASE_URL_INVALID 和缓存 FAIL，汇总 1 项失败并退出 1。记录到读取和关闭各一次，单例已清空，未加载业务 db 或 models，未输出端口标记或回溯。
- 本结论限数据库诊断。缓存读取失败仍显示缓存异常文本，后续可独立评估缓存诊断脱敏。未连接真实外部 Redis、ONNX 或业务库，未重复全量、Node 及 PG 容器回归。PG04-B2 先评审现有桌面 SQLite 与开发、部署入口的兼容性，未授权搬迁用户数据。
