# 2026-12-14｜第一轮优化返修复验

**结论：部分通过，先处理以下三项，再评审是否进入 P0-A。** 对照 [Gemini 返修说明](optimization_fix_report.md) 和 [首轮验收清单](optimization_review_codex.md)。当前工作区基于 aaa4ea8，未提交，未使用线上资料。

## 独立验证

- 全量 pytest 444 通过，1 跳过（未提供 SEMANTIC_MODEL_PATH），91.39 秒。包含未注册确认拒绝、技能与工具错配、要求阈值但无有效样本的 CLI 非零退出、真实管理接口在临时库撤权与停用文档等回归。未注册动作不再误签工单。当前 CONFIRMABLE_ACTIONS 为空，未验证将来新业务的审批闭环。
- Node 全套 7/8。原 Excel 解析导出已通过，旧版北向、新版南北向、显式 null 等断言均已执行通过。剩余失败见第二项。
- 合成基准已独立执行。原 11 题继续待获准回放。未调用外部模型、未部署。

## 返修范围

### 1. 统一规则模型和主入口的工单意图判断

复用 tests/test_optimization_ticket_cleanup.py 的 test_ticket_background_troubleshooting_is_not_swallowed，两篇合成文档、hash 向量、禁用远程模型。在同一临时库中分别设置 privacy_routing_enabled=True 和 False，向 SupportAgent.run_turn 提交以下输入。

- 工单里记录的通信中断如何排查？
- 如何排查工单里记录的逆变器离线故障？

开启时两题通过。关闭时两题均为 model / site_troubleshooting，正文却是工单功能已取消。services/agent.py 调用 is_ticket_creation_request，但 graph.py:32 仍宽泛匹配“工单”，services/local_model.py:95 再次改道。两个入口共用同一意图判断，保留注入拦截优先级和真实创建诉求的下线提示。不要修改部署开关规避问题。为两种配置添加同输入回归，断言实际回答、来源及引用，保留新建工单、转人工、报修对照。

### 2. 修复前端测试替身

tests/js/test_engineering_forms.cjs:77 读取 wfEl.html，但 element() 的 innerHTML setter 没保存 html，导致 undefined.includes。仅在内存为 setter 增加 this.html=html 后原断言全部通过。请修正测试替身并保留数采 E 标题及方向断言，不要修改生产代码迎合模拟对象。复跑 node --test tests/js/*.cjs，要求无失败。

### 3. 纠正合成 RAG 评分依据

scripts/bench_rag_synthetic.py:69–79、115、143–144 用文件名包含关键词作为命中条件。Q5 的 DTSU666 出现在正文，文件名只有标题前八个字符。实测前三均为对应储能资料，仍全部记错。改用预先定义的文档主题 ID 与可接受来源集合，核查 Q6 的 IEC104 期望与数采 E 遥调问题是否一致。不能按实测排名反向指定答案。添加正确来源改名仍得分、错误来源同名不得分的正反例，保留旧口径记录并重新跑三态对照。

本次脚本使用 82 份合成文档、246 片段、6 个不同问题各重复 5 次。旧口径 Recall@3、Top-1 都为 66.67%，不能据此推断真实问答质量。两种结果未命中状态的前三排名一致。

| 状态 | P50 毫秒 | P95 毫秒 |
|---|---:|---:|
| 清空结果与切词缓存 | 85.28 | 99.89 |
| 仅切词缓存预热 | 61.05 | 135.83 |
| 结果缓存已预热 | 3.70 | 4.55 |

同进程清缓存不等于进程冷启动。本轮与部分 Python 回归并行，延迟仅作诊断，不据此宣称稳定提速或退化。建议空闲环境交错重复测量。原始数据保留在本机 .pytest-runs/codex-recheck-12220d88-1517-47bb-b5d7-7e4fb6b4684d.json。

只处理上述三项，沿用隔离与隐私边界。将复现、修复、有效分母、测试结果和未验证项追加至 optimization_fix_report.md。停止等复验，不提交推送、迁移、部署或推进下一阶段。
