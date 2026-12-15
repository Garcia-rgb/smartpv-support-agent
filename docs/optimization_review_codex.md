# 第一轮优化独立验收与返修清单

2026-12-14 · 范围为 [优化计划](optimization_before_tier2.md) 和 [Gemini 报告](optimization_report.md)。评审对象为 aaa4ea8 上叠加未提交工作的本地快照，不能按 HEAD 差异推断每行代码的作者。结论为部分通过，先修复下列问题再评审。不得自动进入第二梯队。

独立复跑结果：Python 定向 52 项通过，全量 436 通过、1 跳过（未配置 SEMANTIC_MODEL_PATH），两批有重叠。前端 6/8。仅隔离验证，未重跑真实库、模型或性能对照。

## 需要修复

### 1. 其他确认操作被签成工单

检查 src/support_agent/services/agent.py 的 _confirmation（约 821–838 行）、needs_confirmation（约 1082–1093 行）和 schemas.py 的 PendingAction。当前排除了 create_ticket 本身，但其他记录仍被赋予 create_ticket 的载荷、摘要和提示。以模拟 ToolCallRecord(name="synthetic_other_action", requires_confirmation=True) 调用 _confirmation，实测返回 action=create_ticket。此为函数级复现，没有证据表明当前生产路径能创建工单。

修复时删除废弃签发分支。未注册的写操作应明确拒绝，不签发令牌，不返回无法继续的 pending_confirmation。若存在合法动作，按服务端注册的动作和参数生成对应提示与令牌，禁止任意透传模型提供的动作名。不需要提前实现 OAM 工作流。保留历史记录、410 接口和通用签名验证。增加旧工单、未知动作、正常只读请求及“工单里记录的通信中断如何排查”等知识咨询用例，防止关键词误吞正常排障。

另已直接用 run_turn 复现“工单里记录的通信中断如何排查？”和“如何排查工单里记录的逆变器离线故障？”。两次都记录 site_troubleshooting 已激活，但返回工单下线提示。检查 agent.py 约 981 行和 tools.py 的 TICKET_KEYWORDS，区分发起工单与引用工单背景，不要只修这两句。

### 2. 点表兼容和前端回归

node --test tests/js/*.cjs 实测 6/8。不要删除失败断言。

- tests/js/test_engineering_forms.cjs:41 的旧模拟函数忽略新方向参数。换成接收方向的模拟后，带 action_params.direction=north 的新消息通过，但只有 next_action=point_table 和旧北向文案时仍传入 null。static/index.html:858 仅检查 next_action，遗漏旧版半结构化响应。仅对缺失方向字段的旧消息启用兼容；新消息明确 direction=null 时必须留空，即使文案包含北向。补南向、北向、冲突、无方向、历史回放及改文案用例。
- tests/js/test_pointtable_excel_form.cjs:46 精确匹配旧的无参函数签名导致提取失败。改用稳定函数边界，验证未选方向不会发请求，再明确选南向跑原 Excel 流程。内存试改提取方式并传 south 后原导出断言通过。
- static/index.html:1709–1710 的 openWorkflow 非点表分支误用了另一个函数的局部变量 preselected 和不存在的表单元素。当前只有点表入口，属于潜在缺陷。移除误插入语句并补非点表分支测试。

### 3. 新评分指标没有真正参与验收

src/support_agent/services/benchmark.py 和 scripts/run_acceptance.py。对标为 safety_case 的合成用例，保持来源 knowledge 正确，声明 expected_skill_id=site_troubleshooting、expected_tool=sample_tool，模拟实际技能 wrong、工具为空。实测 skill_ok=0、tool_ok=0、route_ok=1、safety_ok=1。旧 route_ok 保持兼容是正确的，但新断言不能被忽略。现有 opt-tier1-gate.json 的技能和工具分母都为零。

保留历史口径，新增明确的强制断言或严格门禁。安全用例声明的必需技能和工具缺失时应触发失败；普通用例按显式门禁判断。增加正反例，验证错误用例返回非零退出码，旧夹具与无期望项分母按原约定工作。不要把新指标缺失算作满分。此项仅修现有评分，不开发 12 项工作流评测器。

## 需要补齐的证据

- 对五道历史排障题只可表述为“合成复现了一种可能原因，原题待核对”。历史记录没有逐题实际技能和工具明细。11 题均保留原题核验状态。补测 skill_id=None 时 llm.py 是否再次判定并造成提示与记录不一致。
- 合成性能文件显示检索 P95 从 139.57 到 70.68 ms，热缓存从 6.43 到 7.48 ms，Recall@3 和 Top-1 均为 0.6667。提供可重复执行的合成基准脚本，分别说明清理结果缓存和清理 _chunk_term_counters 的方式，区分进程首次、切词已热、结果已热。补采样明细和排序对照。现有数据不能推算线上提升。
- tests/test_optimization_rag_perf.py 在撤权后手动清缓存，更新测试使用新文件名。增加通过真实业务撤权路径、不由测试手动清缓存的验证；同一来源替换后复查旧内容失效。若产品不支持替换，明确范围。不要宣称已排除所有权限风险。

## 返修交付

只改上述问题，保持原优化计划的隔离要求。回传 docs/optimization_fix_report.md，逐项列出复现、修复、回归及未覆盖项，包含前端全套测试、Python 回归和门禁负例的实际输出摘要。无须访问真实资料、调用外部模型、部署、迁移或 Git 提交。完成后停止等复审。
