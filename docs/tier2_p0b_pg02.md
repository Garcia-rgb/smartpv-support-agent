# B1-PG02｜拒绝结构异常的 PostgreSQL 库

> 2026-12-16 [最终复验已通过](tier2_p0b_pg02_final_review_codex.md)。以下为当时记录。

待用户转发实施 · AFK · 依赖 [PG01](tier2_p0b_pg01_review_codex.md)。沿用 [工作流程](agent_workflow.md) 和本机一次性容器。仅修改结构比对、相关迁移保护、对应测试与报告。禁止改写 0001、真实库、自动修复数据、提前切换默认后端或开展 B2。

## 验收场景

维护人员检查一个已在 head 的 PG 库时，新增的唯一索引可能让同一用户无法创建第二个会话。启动前应能发现并指出异常对象，保留原版本和数据。

1. 首个失败测试。在已迁移的合成库写入会话，添加 UNIQUE INDEX unexpected ON conversations(user_id)。运行 scripts/check_schema.py --json，预期退出 1 并报告额外索引。记录实际红灯，再最小修复。干净库退出 0，相同用户可创建两个会话。
2. 分别添加额外唯一约束与列服务端 DEFAULT，验证逐项拒绝。PG 为约束自动创建的索引不能重复报错。区分 Python default 与数据库默认值。用独立实例覆盖 head 和无版本旧库，异常结构禁止 stamp 或升级，已有消息、版本和结构保持不变。
3. 相同配置下先确认正常 pilot 和 production 可以启动，再验证漂移导致拒绝。断言具体原因，输出不得回显密码、连接串或原始子进程日志。只操作本轮自建实例，结束后检查容器清理。回退只撤本卡改动。

逐行为红灯、绿灯、重构。复跑 PG01、迁移专项、全量 pytest、Node 和全仓 Ruff，报告命令、退出码、用例差异和待验项至 docs/tier2_p0b_pg02_report.md，更新 CHANGELOG 的 Unreleased 后停止等待独立复验。不得提交、推送或部署。
