# AGENT-01｜精简模型选择和私有问答请求

2026-12-30 · AFK · 待 Gemini 实施，Codex 独立验收。按[协作规范](agent_workflow.md)在 main 上工作。业务基线 `ac1f9a2`，先核对工作区，保留已有改动。本卡即规格。

用户提问或带历史追问时，模型选择、发送内容、引用、状态和失败提示都应与原来一致。只改 [agent.py](../src/support_agent/services/agent.py)，必要时修改 [test_privacy_routing.py](../tests/test_privacy_routing.py)。不新增文件、配置、类或依赖。

## 只做两处

1. 构造函数和 `run_turn`（347、1031 行）共用一份远程工具循环判断。保留开关、远程可用、本地不可用、自动公开关闭、审批列表为 None 五项条件。两处均按当时状态计算，不缓存，不覆盖注入模型。不把普通问答、公开分流或审批放行并入该条件。
2. `_privacy_knowledge_turn`（470–529 行）合并有充分证据与平台排查两处重复的模型请求准备和调用。可用短局部函数。保留分支顺序、证据筛选、模型启用判断和各自异常处理。公共资料分支保持独立。不要为省几行统一所有 TurnOutcome 或提前执行检索、模型调用。

不改准入和外发规则、工具循环、工程意图解析、LangGraph、知识库检索、持久化及其他业务。测试优先复用。若需要空出断言空间，可共享两处相同的私有文档样例准备，保留独立用例和原有断言。不要为了缩行重写无关测试。

## 验收

| 场景 | 必须保持 |
|---|---|
| 隐私分流开启，无注入模型 | 五项满足时允许远程循环。分别关闭开关、禁用远程、启用本地、开启自动公开、设置空审批元组或非空审批名单，均不进入该远程工具循环。保留隐私分流关闭时原行为。 |
| 有历史和当前问题、无历史 | 有历史且有当前问题时用当前问题并传 history，证据上下文仍用上下文化问题。空历史不传 history，保留 skill_id。公开资料路径不携带私有历史。 |
| 私有高分命中，模型失败 | 仍为 completed / knowledge，保留检索摘要、引用、冲突和 model_fallback 追踪。 |
| 平台问题无命中，模型失败或未配置 | 失败返回 degraded / model 和通用排查，无虚构引用。未配置模型时仍为 completed。高分命中优先，普通低证据分支不变。 |

Codex 在基线用替身核对了七组初始化选择和八组私有请求（高分命中或平台无命中 × 有无历史 × 成功或 LLMError）。先用现有用例锁定原行为，针对上述差异用合成输入、AsyncMock 做改前改后对照，记录调用参数、次数和状态。可用内存探针，无需把整套矩阵写入仓库。只用隔离测试库，不访问真实资料或模型。

一级交付回归，在项目测试环境执行一次：

```powershell
python -m pytest -q tests/test_privacy_routing.py tests/test_platform_checks.py tests/test_chat_followups.py tests/test_general_questions.py tests/test_model_guardrails.py tests/test_agent_integration.py
```

对改动文件跑 Ruff 和 `git diff --check`。基线 agent.py 1,402 行，test_privacy_routing.py 310 行，合计 1,712 行，原有两处 E501 在 agent.py。生产代码与两文件合计均须净减少，按 `splitlines()` 统计。保留行为覆盖，不靠删用例、压行或删注释达标，不新增静态问题。若需要更多代码才能保证边界，停下说明取舍。

直接回复改动前后行数、删重位置、正反例、命令、耗时、日志及未验项，不另写报告。遇权限、数据或路由行为变化先停下，回退仅撤本卡改动。不得提交、推送、部署，交 Codex 独立验收。
