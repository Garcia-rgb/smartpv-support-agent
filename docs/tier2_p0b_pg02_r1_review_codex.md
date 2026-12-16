# B1-PG02-R1 独立验收｜2026-12-16

> 2026-12-16 [最终复验已通过](tier2_p0b_pg02_final_review_codex.md)。以下为当时记录。

**R1 通过。** 允许进入 [PG02 收尾](tier2_p0b_pg02_finish.md)，不放行整个 B1 或生产迁移。[原反例](tier2_p0b_pg02_review_codex.md) · [Gemini 报告](tier2_p0b_pg02_r1_report.md)

开发分支 snapshot/gemini-2026-12-11，基线 b018e1c，v1.19.0。PG02 与 R1 同在未提交工作区。已核对更新日志和差异，未改 0001、连接管理、业务接口或前端。无暂存。建议在 PG02 收尾复验后分组保存迁移检查及回归、验收记录和协作流程。排除临时日志、真实题集、数据库和凭据。

## 复测

Gemini 在 migrations_support.py 的 _is_constraint_backing_index 中只对 SQLite 使用自动索引名称过滤。PG 上依据约束归属排除配套索引，独立索引即使有相同前缀也会参加比较。业务目标是发现异常并停止操作，未自动修改用户数据库。

- 已核对本地 .pytest-runs/pg02_r1_module.log，日志晚于两份实现及测试文件。PG01、PG02、迁移模块 19 通过、1 跳过，152.32 秒，32 条 Alembic 配置弃用警告。跳过的是旧 TEST_POSTGRES_URL 入口，含三项 R1 在内的容器测试均通过。红灯过程据交付报告，未回退代码复演。Codex 独立运行全仓 Ruff 通过。
- Codex 另起一次性 pgvector/pgvector:pg16 容器，复用隔离夹具，调用真实 migrate.py、check_schema.py --json 及应用 lifespan。hash 384。正常检查返回 0、0001_initial_schema、0 差异，同用户可插入两条会话。保留一条后仅新增 CREATE UNIQUE INDEX sqlite_autoindex_conversations_97 ON conversations(user_id)。名称与开发用例不同。
- 同一用户再写入确实被数据库拒绝。检查退出 1，ok=false，仅一条差异，包含表、列及索引名。pilot、production 在相同测试配置下注入前均退出 0，注入后均退出 1 并指明该索引。head 升级退出 1。
- 在该合成库移除版本表模拟旧库，显式 --stamp-legacy-if-match 退出 1。复查版本为空，版本表未重建，原会话与异常索引仍在。消息内容与索引定义前后相等的验证来自 Gemini 模块测试。测试结束无 PG02 容器残留。
- 本轮采用模块回归，未重复执行整套模块、全量 pytest 或 Node。未连接生产实例。默认值回显、pytest 失败输出和部分索引问题不在 R1 范围，仍待收尾。
