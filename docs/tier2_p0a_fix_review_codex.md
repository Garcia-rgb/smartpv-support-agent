# P0-A 返修复验｜2026-12-15

**结论：当前 12 项定义的分组与执行结果可复现。正式放行 P0-B 前还需修正一处断言适用性问题。** 可先讨论客户端和数据模型，不要求提前实现未完成的 8 项任务。对照 [上次清单](tier2_p0a_review_codex.md) 和 [本次交付](tier2_p0a_fix_report.md)。工作区 HEAD 为 aaa4ea8，变更未提交。

## 已验证

- Python 全量 455 通过，1 跳过（未设置 SEMANTIC_MODEL_PATH），148.70 秒，线程异常告警按错误处理。Node 8/8。本轮 Ruff 检查 src、scripts、任务评测、优化、流式与第一梯队检索测试均通过。
- 临时 SQLite 独立执行原任务集，T07、T09、T11、T12 通过，开发子集 4/4，全部 4/12。T01–06、T08、T10 明确标为未实现。T10 之前的题目允许只读最后一条，完整纠错尚不能稳定完成，保留为 P1-B 验收目标。正式门禁失败符合现阶段计划。
- 独立内存反例中，T11 把 Modbus 设为禁项后在第 1 步失败。T12 加入 formal_artifact_count=999 或不存在的 impossible_assertion 均被拒绝。工具日志按本轮隔离，成功和尝试分开。HTTPX 拦截不代表操作系统级断网。
- T07 只证明合成文档授权和撤销场景，T11 为两个按顺序执行的工具，未证明数据传递。未跑真实库、真实模型、云端或容量验证。

## 唯一剩余放行项：适用性与执行证据

在 [task_evaluation.py](../src/support_agent/services/task_evaluation.py) 检查 validate_task_suite、场景分支和 assertion_evaluators。全局允许列表能拒绝未知名称，却允许其他场景的合法名称。约 560 行 revoke_ok 初始为真，约 525 行空工具列表 all() 得到真，约 614 行 calculation_accurate 复用通用文字检查。因此可在未执行某项操作的情况下获得该项通过。未发现实际业务撤权或审批发生错误，问题在评分层。

用内存深拷贝 T12，保持原任务不动，每个反例单独运行：
1. 给 key_assertions 追加 revocation_blocks_access、tool_results_verified、calculation_accurate，同时添加 expected_outcome.after_revoke_citations=999。实测仍 passed，三个新增断言全部 true。
2. 将 T12 第一项 steps[0].action 改为 revoke_and_chat。实测仍 passed，实际只执行普通聊天。

**仅返修这一个根因。** 对已实现场景声明可用动作、合法顺序、专属期望字段和断言前提。撤权必须有实际授权与撤销的观测；工具验证要求有对应的成功工具记录；计算正确要求有计算结果及对应期望。未知、错配或缺少必要证据应拒绝或失败，不能用默认真值代替。未实现条目仍可声明未来能力。补两组反例的 schema、运行及 CLI 非零退出回归，并覆盖合法 T07、T11 和普通 T12。保持原全量/子集语义，不能按题号写特例。

交付时将结果追加至 tier2_p0a_fix_report.md。仅用合成数据、临时库，暂不进入 P0-B，不修改业务客户端、真实库，不提交或部署。
