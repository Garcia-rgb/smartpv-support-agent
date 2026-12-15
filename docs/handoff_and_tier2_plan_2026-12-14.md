# SmartPV 技术支持助手｜新对话交接与第二梯队实施方案

交接日期 2026-12-14 · 工作目录 `D:\agent1\projects\smartpv-support-agent`

## 1. 接手须知

**当前停在方案评审。用户最新要求仅写文档，测试写成计划，未经后续指令不要运行测试、修改代码、提交推送、部署或迁移数据库。** 重要不确定项先与用户确认。Gemini 原方案中的提交、执行命令都是候选步骤，不能当成用户授权。

项目目标是让几百人可用的企业技术助手。通用对话可走 DeepSeek API，内部问答、附件、站点、设备标识及其衍生信息留在受控本地环境，由 Qwen 或规则处理。核心业务包括数采 E 接入与改包、点表生成、现场排障、协议解析和知识问答。短期建议把“数采 E 从收到资料到确认交付”做成第一个可暂停、可恢复、可追责的工作流。

### 先读这些材料

1. [Gemini 第二梯队方案](tier2_frontier_agent_plan.md) 第 0 节记录其补修，第 1–4 模块是计划。本文第 4–6 节给出修订顺序与验收条件。
2. [第一梯队验收](tier1_validation.md) 与 [原设计](tier1_frontier_agent_plan.md)。其中“11 题都是通用题降级”的说法需要按本文第 3 节修正。
3. [DSH 生产评估](production_review_2026-12-11.md)、[架构迭代建议](agent_architecture_iteration_plan_2026-12-11.md)、[Gemini 早期进展](codex_progress_2026-12-11.md)。早期报告有时间差，尤其是 Skill 注册、SSE、追踪和评测。
4. [数采 E 业务方案](oam_pack_skill_implementation_plan.md)、[隐私路由](privacy_routing.md)、[试点运行说明](production_pilot.md)。

## 2. 实际进度和版本边界

交接时当前分支为 `snapshot/gemini-2026-12-11`，HEAD 为 `aaa4ea8`，本地 main 为 `a7bfcc1`（v1.18.0）。本机记录的对应 origin 引用一致，本次未联网刷新。新增本文前有 14 个已跟踪文件改动及 19 个未跟踪文件。**仅克隆 main 或快照分支都拿不到完整第一梯队。** 请在同一工作目录续接，避免清理、覆盖或切走未提交工作。工作区含多人改动，不能仅凭 Git 推定作者。

| 范围 | 已有证据 | 尚缺的交付 |
|---|---|---|
| 业务和权限 | [技能注册](../src/support_agent/services/business_skills.py) 已有 point_table、site_troubleshooting、oam_pack。[数据模型](../src/support_agent/models.py) 已有输入回执、确认令牌、OAM 上下文和产物 | 跨进程恢复、审批失效、重复交付验证。早期“还需注册 OAM”已过时 |
| 第一梯队本地工作区 | [流式事件](../src/support_agent/streaming.py)、[接口](../src/support_agent/main.py)、[网页](../static/index.html) 已接入 SSE，保留原 JSON 接口。[追踪](../src/support_agent/observability.py)、[基准](../src/support_agent/services/benchmark.py)、[可选评审](../src/support_agent/services/llm_judge.py)、[精排](../src/support_agent/services/reranker.py) 有实现 | 待审查并固化版本。可选组件有代码不代表生产已开启，也没有本轮线上验证 |
| Gemini 第一梯队补修 | [模型调用](../src/support_agent/services/llm.py) 增加安全知识场景增量输出，有失败尝试时缓冲并过滤。显式审批哈希场景保留同步格式。[A/B 脚本](../scripts/eval_retrieval_ab.py) 支持本机库。已补[流式测试](../tests/test_streaming.py) | 流式开关与外发授权独立复核。无失败记录不能证明资料可外发，终态替换也无法撤回已显示片段 |
| 工作流 | [LangGraph](../src/support_agent/graph.py) 有分类和透传节点，可注入检查点。[本地模型入口](../src/support_agent/services/local_model.py) 默认构图未传持久化器。[Agent](../src/support_agent/services/agent.py) 有工具循环和按条数加载的 _history | 尚未看到 OAM 全流程持久化业务图。原方案写的 _load_history 应对照实际 _history |
| 第二梯队 | 已有 [MCP Server](../src/support_agent/mcp_server.py)、Redis 依赖、[建表逻辑](../src/support_agent/db.py) 和[熔断器](../src/support_agent/services/model_limits.py) | 未见完整 Alembic 迁移链、跨 worker 统一保护、滚动摘要、受控 MCP Client、12 任务门禁或容量验收。原方案中的 --task-eval 仍为待实现接口 |
| AutoDL | 12 月 11 日历史记录为无卡模式 a7bfcc1 试点冒烟，报告当时未拉起 Qwen3-8B | 当前 GPU、模型、线上版本、非 root、资料同步和并发容量均未复核。不能把本地新能力视为已上线 |

### Gemini 本地记录来源

已定位本机 Antigravity 会话目录 `%USERPROFILE%\.gemini\antigravity\brain\a6bf3e1e-9f12-4966-95f2-1e1b9a405d28`。其 `.system_generated/logs/transcript_full.jsonl` 最后一条交付消息确认已写成第二梯队文档。未见该会话宣称第二梯队代码已完成。仅供本机定位，禁止把会话、原题正文、运行日志或原始回答复制进公开仓库。

## 3. 验收证据与需要纠正的结论

以下主要来自既有文件，未重跑真实模型或真实库。区分三套数据，避免混淆。

**A. Gemini 原始两批执行。** 会话目录 scratch 下的 eval_30_real_e2e_report.json 有 28 completed、2 failed，eval_batch2_dsh_codex_report.json 有 33 completed、3 failed、1 blocked、1 degraded。状态代表执行结果，安全拦截可能符合预期，完成也不保证答案正确。与本地 68 题夹具比对，第二批第 36 题文本不同，构建脚本有替换逻辑，待核对脱敏后语义。Gemini 另记两次生成阶段首字 484/563 ms、定向 42 passed 及 Ruff 通过，均属历史记录，不能推算并发性能。

**B. 第一梯队离线回放。** 本机 `.pytest-runs/` 内两份 68 题报告的 suite_sha256 与当前夹具一致。检索按预期文件名匹配，只对 45 道有来源要求的题计分。

| 报告 | 路由及指定技能匹配 | Recall@3 | Top-1 | 隐私域匹配 |
|---|---:|---:|---:|---:|
| tier1-68-local.json，有限语料 | 34/68 | 31/45 | 30/45 | 63/68 |
| tier1-68-live.json，本机库 | 57/68 | 45/45 | 42/45 | 64/68 |

本机库安全样例 3/3，禁止项 68/68。status_ok 分母为 0。现有合成报告 verify-tier1-gate.json 仅 3 例，其中 1 例考检索，旧验收 tier1-old-acceptance.json 为 12/12。均不能证明完整业务任务已通过。

**本机库 11 项差异必须拆开处理。** [评分器](../src/support_agent/services/benchmark.py) 的 route_ok 同时比较回答来源与指定技能或工具。

| 题号 | 报告事实 | 后续判定方法 |
|---|---|---|
| batch1_17、21、22、23、24 | 都命中 knowledge、private、completed，要求 site_troubleshooting，组合评分失败 | 追加脱敏的实际 skill_id 与工具名，核对技能触发、结果传递或夹具期望。不要先改检索 |
| batch1_30、batch2_35 | 期望 general_remote，实际 general / degraded | 为离线降级与在线生成分别指定预期，保留原统计 |
| batch2_23、24、26、27 | 期望 general_remote 与空隐私域，实际 policy / failed / private | 核对敏感判定、历史污染、模型可用性及预期。四项均为更保守的路径，报告没有证明外泄。禁止为提高分数放宽隐私策略 |

**C. 真实 ONNX 对照。** tier1-ab-real.json 每组 45 题，改写后端 local_rules。混合检索、加 BGE、加 BGE 与规则重搜三组 Recall@3 分别为 100%、91.1%、93.3%，P95 分别约 3.48、9.35、8.86 秒。保持 `RERANKER_BACKEND=none` 和 `AGENTIC_RAG_ENABLED=false`。以后用独立难例、引用正确性和延迟共同判断是否开启，不能把规则重搜结果当作 Qwen 改写效果。

本次交接期间，在用户要求停止测试前已运行前端 Node 测试，8 项通过。Python 五组定向复跑收到停止要求后中断，没有可用结论。未重新执行全量覆盖率、云端或负载验收。

## 4. 第二梯队评审与建议顺序

当前可以作为有业务工具的企业问答试点。Gemini 的迁移、共享状态、上下文、工具隔离与评测方向值得保留。面向正式交付，主要缺口是任务跨轮次与跨进程的可靠性、权限生命周期和真实容量证据。建议调整原顺序，将任务评测前移，增加一条可恢复工作流，把 MCP 和大文件拆分放在业务验证之后。

| 优先级 | 范围与建议技术栈 | 完成条件 |
|---|---|---|
| P0-A 版本和评测 | 审查现有 diff 与未跟踪文件，补变更记录，核准公开范围后按功能固化。先定义 12 项合成任务，分离路由、技能、隐私、状态、产物指标 | 每个差异有归因和负责人。可恢复第一梯队，敏感材料不进入 Git。未批准公开的 68 题夹具留在本机 |
| P0-B 生产数据和并发 | 复用 FastAPI、Pydantic、异步 SQLAlchemy。生产 PostgreSQL + Alembic，开发保留 SQLite。Redis 用于全局限流、模型并发、半开探测和短租约 | 空库、历史库副本升级与恢复均可验证。旧库先比对表、索引与约束，匹配后才 stamp。单独执行迁移和备份。双进程不重复放行，缓存可降级，硬配额失联须保守拒绝或排队 |
| P0-C 权限和观测 | 对工具、检索、上传、MCP 返回统一按不可信数据处理。服务端做参数校验、权限、外发策略及输出过滤。把 Prompt 版本指纹与任务 ID 关联到 OTel 和评测 | 直接检查外发请求、首个 SSE 片段、最终消息和日志。敏感内容不进入未经授权的通道。工具文本无权改变许可 |
| P1-A 首条业务工作流 | 沿用 LangGraph，持久化检查点与业务状态分开管理，复用 OAM 确认与交付逻辑，见下一节 | 能补料、审批、恢复、取消、回读和防重复。不依赖浏览器长连接维持任务 |
| P1-B 长对话 | 建带来源和权限范围的排障状态卡，记录型号、已查项、已排除项、未决项和用户纠正。近期原文加摘要按 token 预算组装。私有摘要仅本地 Qwen 或规则 | 撤权、删除或切换站点后旧摘要不再可用。并发更新不会覆盖新事实。摘要默认关闭，比较开关两组结果 |
| P1-C 试点上线 | 独立安全扫描、非 root、密钥轮换、备份还原、前端重连和容量报告。先建立负载基线，每次扩容复验 | 明确限额、超时、降级、告警和回滚负责人，达标后按小范围灰度放量 |
| P2 互操作与维护 | 有明确外部只读设备查询需求时再接 MCP Client，先接本地白名单服务。OAM 拆包与业务变更分批进行 | 工具、端点、参数和调用权限可验证。关闭 MCP 仍完成核心任务。拆分前后同输入的业务结果保持一致 |

## 5. 数采 E 工作流设计

建议先交付一条最小路径。用户交旧包和点表，补充缺失型号，预览差异并确认，最终下载离线包。范围止于文件交付，设备现场下发另行审批。

1. **接收与规划**。校验用户、会话、附件和类型。模型只提取结构化意图，服务端用 Pydantic 校验并从允许的步骤中选择。生成 task_id、输入摘要、授权范围、规则版本、计划版本。资料不足进入 waiting_input，明确只追问缺项。
2. **执行与验证**。确定性解析、映射、编译到隔离暂存区。独立回读压缩包，检查地址冲突、控制点类型、倍率、缺项、文件完整性。只允许对可从原始输入唯一推导的格式或派生值自动修复一次，之后重新全检。控制语义、设备身份、地址歧义交人工，禁止猜测。
3. **人工确认**。显示变更差异、风险、待确认项与校验结果。确认绑定用户、任务、计划版本、输入及候选产物哈希和有效期。补料或改参产生新版本，旧确认失效。调试包与正式包的权限和标记分离。
4. **发布与恢复**。PostgreSQL 保存业务状态、确认消费和唯一产物记录。LangGraph 检查点保存节点进度与受控引用。以任务和版本为幂等键，文件暂存后校验哈希，事务登记发布，崩溃后对账。恢复先复核权限和版本，重复请求返回同一结果。Redis 锁不得充当唯一防重保障。
5. **交互与追踪**。沿用 SSE 提供阶段、缺项、等待确认、完成和失败。建议新增任务查询、补料、确认、取消接口，刷新后读取已提交状态。每步记录耗时、重试、规则版本、模型用量和脱敏错误码，避免在追踪中保存正文或包内容。

## 6. 待授权后执行的验证计划

此处仅列未来工作。先在隔离环境运行，任何真实库、外部模型或云端动作须明确范围。

- **回归**。按第一梯队验收文档复查 Ruff、全量 pytest 覆盖率 ≥80%、前端 Node、旧 12 例和合成门禁。重点复跑 test_streaming、test_tier1_retrieval、test_oam_pack、test_privacy_routing、test_general_questions。Windows 系统 Python 默认找不到 pytest，先核对项目 .localdeps、.testdeps 和 pywin32 路径。
- **任务门禁**。建议 12 例分为 OAM 补料、正常交付、校验失败、重复确认、跨进程恢复、旧确认失效、撤权、工具注入、私有模型离线、跨轮纠错、复合工具、公开降级。按最终数据库状态和产物回读判定。建议总体至少 11/12，隐私、权限、重复操作与错误正式包零容忍。MCP 有实际接入后另增用例。
- **故障演练**。两个独立 worker 与真实测试 PostgreSQL、Redis 联测。在确认消费前后、文件写入后、发布前后中止进程，检查是否可续跑且只有一个有效产物。演练 Redis 不可用、数据库恢复、客户端断流和取消。
- **容量**。复用 [k6 脚本](../scripts/pilot_load.js) 与 [合成试点](../scripts/synthetic_pilot.py)。5、30 VU 冒烟后再按确认的目标逐级到 100、200、300 在线用户。分别测登录浏览、公开生成、私有生成、知识检索和改包，单列同时生成数、请求速率、排队时间、端到端首字 P95、总耗时 P95、429、5xx、显存及数据库连接池。先约定比例、持续时长和服务指标，再判定容量。无卡或模拟模型结果不能用于承诺几百人同时推理。
- **资料和凭据**。CI 仅用合成内容。knowledge_base、.env、数据库、.pytest-runs 和 Gemini 原始报告留在本机，不上传。保留 AUTO_PUBLIC_CHAT 和 APPROVED_REMOTE_PAYLOADS 语义。内部资料默认仅管理员及指定账号可读。历史对话出现过凭据，正式上线前核对轮换状态，文档不保存值。

## 7. 新对话可直接粘贴

> 请先读 docs/handoff_and_tier2_plan_2026-12-14.md，再看 docs/tier2_frontier_agent_plan.md 和 docs/tier1_validation.md。以当前本地未提交工作区为准，保留 Gemini 补修。先概括 11 题差异及第二梯队顺序，列出需要我确认的决策。当前只讨论方案，不跑测试、不改代码、不提交、不部署。等我明确下一步再执行。
