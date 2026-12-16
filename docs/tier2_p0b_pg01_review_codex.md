# B1-PG01 独立复验｜2026-12-16

**本卡通过，B1 继续，暂缓 B2 和生产切换。** [任务卡](tier2_p0b_pg01.md) · [Gemini 交付](tier2_p0b_pg01_report.md) · [下一张卡](tier2_p0b_pg02.md)

复验对象为开发分支的 3f78a17 和 44cdfb0。前者合并多轮开发，不能将全部变更归入 PG01。后者更新 README。当前版本由 1.18.0 调至 1.19.0，表示功能增量，不代表主分支已发布。Git 不收录本地真实问答集。

## 证据

Windows、Python 3.12.10、Docker Engine 29.7.2。使用 desktop-linux 本机引擎，已核对 pgvector/pgvector:pg16 摘要与交付报告一致。测试创建随机容器和凭据、回环临时端口，不使用项目命名卷。复验后按 smartpv-b1pg01- 前缀查询无残留。

- 全量基线运行 python -m pytest -q -rs --cov=support_agent --cov-report=term，467 通过、2 跳过，退出 0，覆盖率 83.11%。旧 TEST_POSTGRES_URL 入口与 SEMANTIC_MODEL_PATH 真实模型未配置。32 条 Alembic path_separator 弃用告警。该轮在版本调整前启动。
- 修改版本和测试导入空行后，python -m support_agent version 显示 1.19.0。单独运行 pytest tests/test_pg_b1_pg01.py tests/test_migrations.py tests/test_cli.py tests/test_api.py，29 通过、1 跳过（同一旧外部库入口），退出 0。三项真实 PG 容器测试均执行。
- node --test tests/js/*.cjs 通过 8/8。ruff check --no-cache . 初次发现 31 个 I001，30 个测试文件仅插入导入分隔空行后通过。README 中已实现任务门禁退出 0，4/4 通过，全量 4/12，8 项未实现，外发违规 0。
- 本地日志位于 .pytest-runs 的 codex16pg.log、cdx16v119.log 和 cdx16task.json，不纳入版本管理。

## 结论与局限

从空库运行迁移建立 18 张业务表、vector(384)、15 个外键及预期索引。受限账号能启动试点服务并写入合成消息，建表操作被拒绝。重复升级保留数据。错误版本下 pilot 与 production 子进程失败，版本和行数不变。迁移账号与运行账号分开后，正常处理请求无需建表权限。

代码审查保留三项测试改进。错误版本用例只断言非零退出，应增加相同配置的正向启动对照和错误原因断言。泄漏检测失败消息会插入匹配到的临时口令，部分断言也会打印子进程原文，须使用固定脱敏提示。镜像按标签启动，本轮手动核对摘要，后续 CI 应锁定摘要并核实清理结果。

未验证生产库、历史数据搬迁、备份恢复、Linux CI 矩阵、wheel 和 Docker 安装启动。PG01 仅证明干净实例的已测路径。旧库漂移、默认 SQLite、安装包迁移资源及 T11 异常单位后缀继续跟踪。原 [B1 验收](tier2_p0b_b1_review_codex.md) 中的 SQLite 返修已按用户决定取消。
