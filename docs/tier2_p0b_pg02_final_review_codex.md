# PG02 最终复验｜v1.19.1 · 2026-12-16

**通过 PG02，允许进入 [PG03 隔离演练](tier2_p0b_pg03.md)。** 目标分支 snapshot/gemini-2026-12-11，起点 b018e1c。未切换默认后端或部署。证据见 [上次反例](tier2_p0b_pg02_finish_review_codex.md) 与 [Gemini 报告第 6 节](tier2_p0b_pg02_finish_report.md)。

上次 A、C 已验证，默认值和索引谓词不再原样拼入错误信息。PG 能检出特殊名称额外唯一索引、额外约束和当前模型未声明的部分索引。未做任意 SQL 条件等价判断。本次 B 的改动集中在 PG01 和 PG02 测试。真实调用处先检测泄漏，再校验精确退出码、解析 JSON 和检查预期诊断。避免 pytest 在断言中展开子进程对象，避免解析异常上下文附带原文。

## Codex 独立故障注入

临时 pytest 插件替换测试容器上下文与子进程执行器，直接运行真实测试入口。外层检查内层 pytest 必须退出 1，保留预期分类，输出不能包含随机口令标记或 CompletedProcess 对象。五组均满足。故意失败是本轮预期行为。

| 入口 | 注入 | 实测分类 |
|---|---|---|
| PG01 空库启动 | 意外成功，stderr 含标记 | SECRET_LEAK_DETECTED |
| PG02 finish_a | 迁移失败，stderr 含标记 | SECRET_LEAK_DETECTED |
| PG02 finish_a | 迁移失败，stdout 含标记 | SECRET_LEAK_DETECTED |
| PG01 结构检查 | 实际 2，要求 1 | SUBPROCESS_EXIT_MISMATCH |
| PG02 finish_a | 退出 0，JSON 无效 | SUBPROCESS_JSON_INVALID |

## 分批验证

已核对 .pytest-runs/pg02_finish_b_patch.log，定稿后的 PG01 和 PG02 共 15 项通过，209.78 秒。Gemini 的红灯记录见交付报告，未回退重跑旧代码。Codex 全仓 Ruff 通过。数据库默认值、部分索引和测试失败输出的验收仅覆盖已测路径，不等于所有生产日志均已审计。PG03 的正常与损坏归档预实验另见任务卡。

版本调整后 Codex 执行 python -m pytest -q -rs --ignore=tests/test_pg_b1_pg01.py --ignore=tests/test_pg_b1_pg02.py，465 通过，2 跳过，32 条 Alembic 配置弃用警告，149.13 秒，退出 0。跳过旧外部 TEST_POSTGRES_URL 测试与 SEMANTIC_MODEL_PATH 模型测试。日志 .pytest-runs/cdx1191nonpg.log。两批互斥用例合计 480 通过、2 跳过，未做单次全量覆盖率统计。版本命令返回 1.19.1。未改前端，未复跑 Node、远端 CI 或部署。
