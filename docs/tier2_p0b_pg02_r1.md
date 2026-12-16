# B1-PG02-R1｜按数据库类型识别额外唯一索引

> 2026-12-16 [最终复验已通过](tier2_p0b_pg02_final_review_codex.md)。以下为当时记录。

待用户转发 · AFK · 只处理 [独立验收反例 1](tier2_p0b_pg02_review_codex.md)。依赖 [PG02](tier2_p0b_pg02.md) 当前工作区，保留 Gemini 已有改动和协作规范，沿用 [开发流程](agent_workflow.md)。

用户应能连续创建多个会话。若数据库意外限制每人只能创建一个会话，维护人员须在接管或启动前看到具体索引名。不能仅因为 PG 索引名称类似 SQLite 内部对象就忽略它。

1. 复用 tests/test_pg_b1_pg02.py 的隔离夹具。先验证干净库同一用户可以创建两个会话，准备仅一条会话的合成数据后建立 sqlite_autoindex_probe 唯一索引。先证实数据库确实拒绝第二条，再断言 check_schema.py --json 应退出 1、ok=false、只报告该额外唯一索引一次。记录未修复时检查退出 0 的红灯。
2. 最小改动 src/support_agent/migrations_support.py 的索引识别逻辑，按方言和实际约束归属处理。保留正常 PG 约束支撑索引去重、普通 unexpected 索引检测、已有 SQLite 回归。禁止按另一个特定名称打补丁。
3. 对 head 和无版本两种状态分别验证 upgrade 与显式 stamp 拒绝，比较版本表是否存在、版本值、消息内容、会话与索引定义前后不变。相同配置下 pilot 和 production 正常库能启动，异常库均因该索引失败。仅限新建可销毁容器，结束后核实清理。
4. 仅改相关判定、测试、CHANGELOG Unreleased 及 docs/tier2_p0b_pg02_r1_report.md。记录真实红绿结果、命令、退出码和未验项。复跑 PG01、PG02、迁移专项、全量 pytest、Node 及全仓 Ruff。失败回退只撤本卡修改。禁止操作已有库、改 0001、提交、推送或部署。默认值脱敏及部分索引另卡处理。完成后停止等待复验。
