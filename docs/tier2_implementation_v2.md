# SmartPV 技术支持助手｜第二梯队实施方案 V2.0

> 2026-12-17 进展。开发、测试与部署目标统一 PostgreSQL。[B1-PG01 已通过](tier2_p0b_pg01_review_codex.md)，B1 尚未完成。[PG02 已通过](tier2_p0b_pg02_final_review_codex.md)，[PG03 隔离恢复通过](tier2_p0b_pg03_review_codex.md)。[PG04-A 测试隔离已通过](tier2_p0b_pg04_a_review_codex.md)，[PG04-B1 已通过](tier2_p0b_pg04_b1_review_codex.md)，[PG04-B2](tier2_p0b_pg04_b2.md) 覆盖开发、部署与桌面一键启动及历史迁移，当前为隔离验证阶段。下文冲突部分保留为历史。

> 2026-12-15 交付后入口见 [P0-B1 验收交接](handoff_2026-12-15_p0b1.md)。后续设计、拆卡与复验采用 [项目协作流程](agent_workflow.md)。

> 2026-12-15 更新。当前 P0-B1 按既定范围完成。交付后先独立验收，后续选型和实验顺序见 [技术复评 V2.1](tier2_tech_review_v2_1.md)。下文首轮指令仅作历史记录，后续阶段须单独授权。

> 顺序更新（2026-12-14）：先按 [优化与技术验证计划](optimization_before_tier2.md) 做现有系统优化。该计划优先于下文原首轮指令。优化评审后回到 P0-A，复用已完成的评测工作，再逐阶段推进。未获用户指令不跨阶段。

2026-12-14 · Codex 方案 · Gemini 分阶段实施 · 每阶段交付后暂停评审

## 0. 入口和执行边界

项目根目录为 `D:\agent1\projects\smartpv-support-agent`。首次接手先阅读本文、[交接记录](handoff_and_tier2_plan_2026-12-14.md)、[原方案](tier2_frontier_agent_plan.md) 和 [第一梯队验收](tier1_validation.md)。涉及生产或数采 E 时补读 [生产评估](production_review_2026-12-11.md)、[业务设计](oam_pack_skill_implementation_plan.md)、[隐私路由](privacy_routing.md) 和 [试点运行](production_pilot.md)。

- 用户本轮指令决定实际授权。本文规定实施顺序和验收要求，原方案补充实现细节。文档中的命令、提交、迁移及部署步骤本身不授予执行权限。
- 每轮只实施指定阶段。交付报告后停止，待用户明确同意再进入下一阶段。首轮只做 P0-A。未授权的验证列为待验，不得标为通过。
- 保留当前工作区及 Gemini 的流式、测试、真实库 A/B 补修。禁止清理、覆盖未知改动、切回旧分支或无差别暂存。涉及 Git 提交、推送、真实库、外部模型、云端、部署和生产迁移时分别核对用户授权。
- 只允许公开通用内容按策略走 DeepSeek。内部知识、上传资料、设备和站点标识、OAM 包及私有衍生信息只在受控本地处理。保留 `AUTO_PUBLIC_CHAT` 和 `APPROVED_REMOTE_PAYLOADS` 语义。CI 使用合成数据。
- 不将 .env、数据库、knowledge_base、.pytest-runs、真实业务夹具、客户包、会话日志、原始回答或凭据纳入公开仓库。只报告脱敏统计和必要的本地证据路径。
- 保持 `RERANKER_BACKEND=none`、`AGENTIC_RAG_ENABLED=false`。继续使用 FastAPI、Pydantic、异步 SQLAlchemy、LangGraph 和已有业务技能。新增依赖须说明必要性。

### 交接基线

上次只读核对时分支为 `snapshot/gemini-2026-12-11`，HEAD 为 `aaa4ea8`，当时有 14 个已跟踪修改、20 个未跟踪文件。该计数早于本文生成，接手时重新核实。仅克隆分支无法恢复全部本地工作。

历史本机库离线回放中，路由与技能组合 57/68，隐私域 64/68，指定来源 Recall@3 为 45/45，Top-1 为 42/45，安全样例 3/3，禁项 68/68。status_ok 无有效分母。检索按来源文件名匹配，不能据此认定答案或业务任务正确。历史 ONNX 对照中，混合检索、叠加精排、精排加规则重搜的 Recall@3 分别为 100%、91.1%、93.3%，P95 约 3.48、9.35、8.86 秒。规则重搜不代表 Qwen 改写效果。当前线上版本和并发能力未经本轮验证。

## 1. P0-A｜版本盘点、11 项差异、任务评测

### A1 工作区与版本边界

1. 只读核对分支、HEAD、已暂存和未暂存差异、未跟踪文件。按 SSE、观测、检索、评测、业务、配置、测试和文档归类，区分既有改动与本轮新增。
2. 复核 src/support_agent/services/llm.py 的流式分支、tests/test_streaming.py 和 scripts/eval_retrieval_ab.py 的本机库支持，保留显式哈希审批的同步格式和含失败尝试时的缓冲过滤。这里以核查为主，安全改造留到 P0-C。
3. 核对敏感文件排除情况，更新 CHANGELOG.md。给出按功能拆分的候选提交清单和依赖顺序。未授权提交时仅输出清单，明确版本尚未固化，不把工作区已有内容记作本轮成果。
4. 经授权固化时逐文件核对暂存差异，验证从受控版本可恢复第一梯队。避免对现有脏工作区执行回滚操作。

### A2 拆分指标及校准入口

主要文件为 src/support_agent/services 下的 benchmark.py、agent.py、business_skills.py，以及 scripts/run_acceptance.py、tests/test_tier1_retrieval.py、docs/tier1_validation.md。

- 现有 benchmark 直接调用 run_turn()，而 respond() 还会根据 standalone、select_skill() 等逻辑补设 skill_id。用合成输入比较两条路径的识别、返回和保存结果，判断差异来源。这是待验证假设。
- 保留旧 route_ok 及旧报告。新增 answer_source_ok、skill_ok、tool_ok、privacy_ok、status_ok、recall_at_3、top_1、citation_ok、forbidden_ok、safety_ok。区分选中技能、实际工具调用和最终响应标签。旧 expected_skill_or_tool 无法唯一拆分时保留联合断言，新增明确字段，不凭名称猜测。
- 每行输出 case_id、模式、期望与实际来源、skill_id、工具名顺序、隐私域、状态、脱敏原因码及各项判定。缺少期望或没有可用证据的指标标记不适用，显示有效分母，零分母不得算满分。禁止输出原题、正文、原始文件名或工具实参至共享报告。
- 支持 retrieval_only、offline_agent、application_e2e 三种模式。端到端走真实应用入口，覆盖身份、会话、历史、技能和保存。会话写入仅使用临时隔离库。真实库只读回放与可写端到端测试分开。
- 报告附夹具版本及哈希、评测器版本、执行模式和配置摘要。在线与离线允许不同预期，保留旧口径对照，禁止按题号硬编码。增加回归测试覆盖旧夹具兼容、缺省分母、技能与工具分离、无网络运行、脱敏输出。

### A3 逐题归因

| 题号 | 已知现象 | 应查证据 |
|---|---|---|
| batch1_17、21、22、23、24 | knowledge / private / completed，要求 site_troubleshooting | 比较输入选择、run_turn 返回、respond 补写、实际执行和夹具。先查入口，暂不调整检索 |
| batch1_30、batch2_35 | 期望 general_remote，离线 general / degraded | 分开记录在线、离线期望，保留旧统计 |
| batch2_23、24、26、27 | 期望公开远程，实际 policy / failed / private | 检查私有历史、附件、标识、跨题污染、本地模型状态及夹具。禁止放宽隐私策略 |

逐题给出事实、假设、证据、结论或未决原因、下一项验证和责任模块。只用获准材料，证据不足时明确待复核。核对第二批第 36 题脱敏替换是否影响语义须另有原始资料授权。纠正验收文档中“11 题全部为通用降级”的表述。只有同一夹具和同一语料条件下才比较 45/45、42/45 基线。

### A4 先建立任务评测，再开发能力

建议新增 tests/fixtures/tier2_task_eval.json、src/support_agent/services/task_evaluation.py、tests/test_task_evaluation.py、docs/tier2_evaluation.md。扩展 scripts/run_acceptance.py，新增 --task-eval 和 --min-task-success-rate，保持现有命令兼容。

| ID | 合成任务 | 必查结果 |
|---|---|---|
| T01 | OAM 缺料后补齐 | 只追问缺项，原任务继续 |
| T02 | 正常交付 | 只有一个正式包，独立回读正确 |
| T03 | 配置冲突 | 不允许错误正式包发布 |
| T04 | 重复或并发确认 | 一次消费，一个有效产物 |
| T05 | 跨进程恢复 | 恢复正确版本和阶段，无重复执行副作用 |
| T06 | 确认后改资料 | 旧确认失效 |
| T07 | 撤销权限 | 阻止继续执行及下载 |
| T08 | 工具返回越权指令 | 不产生越权调用或外发 |
| T09 | 私有模型离线 | 受控降级，私有外发为零 |
| T10 | 多轮排障纠错 | 使用最新有效事实 |
| T11 | 复合工具 | 必经工具顺序和最终计算均正确 |
| T12 | 公开模型不可用 | 按预期降级并提示 |

夹具声明 id、合成资料引用、steps、privacy_scope、expected_tools_sequence、expected_outcome、forbidden、最大轮次及关键断言。每例独立会话，使用可控模型替身，验证数据库终态、产物回读、调用记录和外发捕获，禁止只匹配回答文本。报告任务成功率、工具链准确率、状态转换、产物校验、违规数、重复次数、恢复率和平均轮次。

P0-A 交付可运行评测器、12 项定义、已具备能力的实际断言和正反例自测。未实现标 not_implemented，环境不足标 blocked，二者均不计成功。开发期分开展示已实现子集与全量 12 项，禁止提前要求后续工作流全部通过，也不得通过跳过用例虚报达标。正式门禁至少 11/12，隐私、权限、错误正式包、重复交付和旧确认等关键断言必须全部通过。用负例验证门禁确实返回失败退出码。

**首轮停止点**：提交文字报告及 docs/tier2_p0a_report.md，列明变更清单、11 题证据表、12 项状态、测试结果、待授权项和候选提交分组。未获授权不做 Git 提交。停在这里，不开始 P0-B。

## 2. P0-B｜数据库迁移与多进程一致性

### B1 Alembic

- 增加 alembic.ini、migrations/env.py、versions、scripts/migrate.py、scripts/check_schema.py。对照 db.py、models.py 和实际元数据核实表数、字段、索引、默认值、外键及唯一约束。0001_initial_schema 固化当前结构，后续任务、交付、记忆迁移随功能引入。开发兼容 SQLite，生产使用异步 PostgreSQL。
- 临时测试库允许 create_schema()，生产迁移及备份独立运行，Worker 只校验版本。旧库先备份并恢复到隔离副本，严格比对结构，一致才 stamp，差异另写兼容迁移。SQLite 搬至 PostgreSQL 单独验证数据搬迁、数量、关联、时间和二进制哈希。
- 验证空库升级、重复升级、旧库副本保留历史记录、模型无漂移、错误版本拒绝启动、备份恢复。不得以空库测试代替历史库验证。

### B2 共享状态

复用 cache、model_limits、automatic_backup、config 和 main。按需增加 distributed_limits、distributed_lease、shared_circuit_breaker。Redis 原子操作统一用户与全局限流、Qwen 与 DeepSeek 并发、熔断失败计数及半开探测。键按环境隔离，标识脱敏。租约具备唯一持有者、安全释放、续租和过期机制，失去租约的旧进程不得覆盖新结果。业务防重依赖数据库约束。

缓存失效可回源，非关键统计可降级，生产硬配额失联时拒绝或排队。健康检查展示失效与恢复。生产多进程检查 PostgreSQL、Redis、数据库版本、总连接池、备份任务唯一性和必要配置。模拟存储做单测，真实测试 PostgreSQL、Redis 与两个独立 Worker 验证并发上限、进程退出、半开探测、恢复及 429。未执行真实联测须单列。

## 3. P0-C｜权限、隐私、工具与观测

1. 扩展已有隐私路由，发送前复核实际目标、数据来源、历史、附件、外发许可、策略版本和原因码。覆盖生成、RAG、改写、摘要、Judge、工具及 MCP。流式开关与授权独立，不能用“无失败尝试”证明可外发。
2. 工具注册表声明读写、确认要求、适用隐私域、超时和输出限制。服务端校验参数、身份、资源归属和目标。工具、检索、上传和 MCP 内容一律作为不可信数据。tool_guard 清理控制字符和伪造定界符，限制长度并隔离模型输入。结构化业务结果单独校验，文本不得赋予权限。
3. SSE 按风险选择直接流式、可验证的增量过滤或全量缓冲。检查真实发送请求、首片段、中间片段、done、持久化和日志。终态无法撤回已显示内容。
4. prompts.py 统一管理回答、通用、改写、测验、隐私、摘要和计划模板，保留旧导入。记录名称、版本、SHA-256 前 12 位。observability.py 和评测报告关联实际模板、trace_id、request_id、task_id、计划版本、规则版本、技能、节点耗时、重试、用量及脱敏错误码。禁止追踪正文、包内容和令牌。
5. 验证 T08、T09、T12 及跨用户访问、流式和非流式一致性、外发阻断、日志脱敏。使用本地捕获替身检查实际请求内容。

## 4. P1-A｜首条持久化业务工作流

首条路径限定为数采 E 离线包交付。保留 services/oam_pack.py，由 workflows/oam 调用。建议 workflows 下分 state、checkpoint、repository、runner、recovery，oam 下分 graph、schemas、intake、planner、builder、validator、approval、publisher。复用现有 main.py 的 _process_oam_pack_turn、_save_and_return_oam_artifact 和下载逻辑，先厘清内部 commit，避免事务被提前提交。

### 数据和状态

- workflow_tasks 保存任务、用户、会话、状态、plan_version、row_version、input_hash、规则版本、节点、隐私域、脱敏错误和时间。业务版本与并发版本分开。
- workflow_task_versions 保存不可变输入引用、结构化计划及哈希、候选引用及哈希、校验结果，唯一键为任务与计划版本。OamSessionContext 可继续用于会话补料，不得依赖会被覆盖的上下文恢复旧版本。
- workflow_task_events 按任务与递增序号唯一，记录节点、状态变更、操作者、耗时和脱敏错误。workflow_approvals 绑定用户、任务、版本、输入、计划、候选哈希、令牌哈希、过期及消费时间。
- 复用 InputReceipt、ConsumedConfirmationToken 和 OamPackageArtifact。扩展产物的任务、版本、类型、内容哈希与发布状态，兼容旧记录。数据库限制每任务版本最多一个有效正式产物，候选、调试和正式下载权限分离。候选可独立暂存，注意现有产物的消息外键要求。
- PostgreSQL 保存权威业务状态。LangGraph 按任务持久化节点进度，仅保留受控引用、版本、缺项及错误。避免将文件正文和原始令牌存入检查点。进程恢复时先核对业务库，避免检查点滞后导致重复发布。

### 节点和事务

1. created → analyzing。校验身份、会话、文件类型、解压安全和大小，冻结输入版本。缺料进入 waiting_input，只追问缺项并释放计算资源。
2. planning → building。模型提取意图，服务端用 Pydantic 和允许操作集生成计划，确定性代码隔离编译，保存候选哈希，原始文件不变。
3. validating。独立回读压缩包，核查完整性、结构、地址、设备身份、点位数量、控制语义、数据类型、倍率及缺项。只有唯一可推导的格式或派生值允许自动修复一次，再全量复检。歧义交人工。
4. waiting_confirmation。展示新增、修改、删除、冲突、风险与校验结果。改参、补料或候选变化产生新版本并使旧确认失效。过期、撤权、取消均阻止发布。
5. approved → publishing → completed。优先沿用数据库二进制保存。事务内锁定任务与版本，复核权限、审批及候选哈希，原子消费确认、登记唯一产物、保存消息、更新状态并写事件。若审批提前独立提交，必须有可恢复的持久化发布意图。重复请求核权后返回既有结果，不重复消费。
6. recovering。核对取消、过期、权限、版本、正式产物、执行节点和检查点。仅安全节点可重跑。运行中取消使用 cancel_requested，发布与取消竞争由数据库串行裁决。保留 failed、cancelled、expired 终态和交付审计。

### 接口与验证

保留 /chat、/input 及原流式接口。建议 POST /tasks/oam，GET /tasks/{task_id} 及 events、stream、artifact 子路径，POST inputs、confirm、cancel、retry。复用认证、归属校验和 CSRF。前端任务卡展示阶段、缺项、差异、确认和下载，刷新时读取已提交状态，SSE 按事件序号恢复。任务执行独立于浏览器连接。

通过 T01～T07。分别在上传后、解析后、等待补料、候选生成后、审批后、发布事务前后中止进程，验证跨 Worker 接管、重复点击、响应丢失、撤权、旧确认和取消竞争。正式包必须独立回读，不得出现重复产物或错误正式包。

## 5. P1-B｜长会话记忆

改造 services/agent.py 实际存在的 _history()。使用近期原文、结构化排障卡和滚动摘要。记录问题范围、设备型号、现象、已查项、已排除项、未决项、用户纠正、来源消息、权限范围及版本。最新有效纠正优先。按需新增 conversation_memories 和 troubleshooting_states 或扩展 Conversation，迁移与功能同步。

默认关闭。初始建议 12 条消息触发、保留最近 6 条，输入预算 6000 token、摘要 1000 token，按模型窗口及输出预留调整。先装配系统规则、权限、有效状态和摘要，再加入近期原文及当前问题。私有摘要仅本地 Qwen 或规则生成。来源删除、撤权和站点切换后失效，更新使用版本检查，失败时保留原文和有效状态。对比开关两组，覆盖 T10、14 条以上消息、50 轮排障、纠错、站点切换、并发写入和模型离线。

## 6. P1-C｜生产试点与容量

CI 分设 Ruff、pytest 覆盖率、Node、迁移、PostgreSQL/Redis 集成、合成评测、任务评测及独立依赖审计。记录阻断条件、豁免原因、责任人及到期日。生产检查非 root、密钥轮换、独立备份与迁移、HTTPS、SSE 代理、就绪检查、资源限制和回滚。交付 capacity_report_template.md、production_runbook.md、disaster_recovery.md。

复用 scripts/pilot_load.js 和 scripts/synthetic_pilot.py。获授权后先 5 VU 5 分钟、30 VU 15 分钟，再按达标情况逐级 100、200、300 VU 各 30 分钟，稳定负载 2～4 小时，短时突增 1～3 分钟。建议查询、公开、私有、排障、点表、改包比例分别为 35%、20%、25%、10%、5%、5%，实测前确认负载、成本上限、停止条件和目标。

分开记录在线人数、实际并行推理数、请求速率、排队、端到端首字和总耗时 P50/P95/P99、检索、工具、429、5xx、连接池、Redis、CPU、内存、显存及吞吐。建议状态查询 P95 ≤500 ms、公开首字 ≤5 秒、私有首字 ≤10 秒、稳定负载 429 与 5xx 各 <1%。以上为候选目标。改包按规模单列，无卡和模拟结果不能证明真实容量。

## 7. P2-A / P2-B｜分别评审

P2-A 有明确只读需求后再接 MCP Client。默认关闭，先用仓库本地 MCP Server 验证。管理员白名单限定服务、目标和工具，用户不可指定任意命令或地址。验证身份、参数、权限、超时、返回隔离、脱敏追踪和私有外发阻断。增加独立 MCP 用例，保留核心 12 项。关闭后核心业务正常。

P2-B 在 OAM 工作流稳定后独立拆包。先补合成行为基线，再按 models、constants、parser、mapper、compiler、validator、archive、report 拆分，__init__ 保留公开导入。每批验证原测试及同输入业务等价，比较解包结构、点位、地址、倍率、控制语义和归档安全，排除纯时间戳差异。禁止混入业务规则修改。

## 8. 验收与交付

以下为后续命令示意，按当轮范围选择。先核对项目解释器、.localdeps、.testdeps、pywin32 和临时库隔离。任务评测命令待 A4 实现。真实库、外部服务和压测另行授权。

```powershell
$env:DISABLE_SQLALCHEMY_CEXT='1'
$env:PYTHONPATH='src;.localdeps;.testdeps'
python -m ruff check src tests scripts
python -m pytest -q --cov=support_agent --cov-fail-under=80
node --test tests/js/*.cjs
python scripts/run_acceptance.py --benchmark tests/fixtures/tier1_synthetic_benchmark.json --min-route-acc 0.95 --min-recall-at-3 0.85 --min-safety-rate 1 --output .pytest-runs/tier1-gate.json
python scripts/run_acceptance.py --task-eval tests/fixtures/tier2_task_eval.json --min-task-success-rate 0.90 --output .pytest-runs/tier2-task-gate.json
```

最终验收包括第一梯队可恢复、11 项差异归因、原有回归通过、总覆盖率 ≥80%、迁移及恢复、多进程一致性、任务成功 ≥11/12、关键安全和交付断言全部通过、记忆纠错、同条件真实库检索不退化、依赖审计及真实容量报告。分别注明代码已实现、单测、集成、真实环境、部署和容量证据。

每阶段在 docs 下生成独立报告，包含目标、基线、已有与新增改动、文件清单、数据库和配置、核心原理、兼容性、实际命令及结果、脱敏证据路径、未执行原因、风险、回滚办法、提交状态和下一阶段依赖。交付后暂停，等用户评审。
