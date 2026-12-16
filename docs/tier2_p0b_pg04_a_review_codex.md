# PG04-A 独立验收与 R1 返修

2026-12-16 · main / 4d5c0df · v1.20.0 · [规格](tier2_p0b_pg04.md) · [交付](tier2_p0b_pg04_a_report.md)

**R1 最终通过。** 以下为初验记录，最终结论见末节。 限共享测试环境，未操作已有库或部署。保留 Gemini 工作区。

## 已验证

- Gemini 全量日志 .pytest-runs/pg04_a_full.log 于 16:36:49 写入，晚于 tests 下最后修改的 test_semantic.py（16:23:53）。503 通过、2 跳过、42 条警告，746.56 秒。复用该结果，Codex 独立运行 .testdeps/bin/ruff.exe check --no-cache . 通过。未验证 GitHub Actions、外部 ONNX 或 Node。
- Codex 在 desktop-linux 新建一次性集群，继承虚构无效 DATABASE_URL。真实 Alembic 0001 初始化，两个克隆库同时存活。A 库通过共享客户端 POST /chat 返回 200。按同一会话 ID 用独立引擎依次查 B、A、B，消息数 0、2、0。依赖覆盖复原，两个库删除调用成功，容器标签核对成功，容器及卷均 cleaned。只证明持久化和隔离，空知识库下回答事件为 failed，未评估回答质量。

## 给 Gemini 的 R1 执行卡（AFK）

沿用原规格与 docs/agent_workflow.md。只修以下三项，限 tests/conftest.py、tests/pg_test_support.py、tests/test_pg_b1_pg04_a.py、直接受影响测试及报告和 CHANGELOG。每项先复现失败再最小修改。

1. **高优先级，失败报告泄露连接串。** 用临时 pytest 文件导入真实 pg_test_db_url，提供已标记启动的模拟 PgTestCluster，固定虚构口令、端口，替换 _exec_psql 为空操作。测试只接收该夹具并 assert False。python -m pytest -q 退出 1，捕获 stdout 同时含驱动 URL 前缀和合成口令。无需真实 Docker。检查 conftest.py 的明文字符串夹具、集群 dataclass 的 password repr、test_pg_b1_pg04_a.py 直接比较完整 URL 的断言。改用默认展示脱敏的对象，真实连接仅在必要调用点生成，断言使用安全布尔值或脱敏字段。子进程分别验证普通断言失败和配置不匹配，确认到达指定失败点且 stdout/stderr 均无合成口令或明文连接串。禁止用关闭回溯、削弱断言或回显捕获原文解决。
2. **高优先级，启动异常掩盖清理状态。** 在 tests/pg_test_support.py 的 start 中，Docker 返回模拟 ID，标签匹配，挂载查询持续失败，端口查询失败，rm 与 ps 成功。真实 start 只抛 CONTAINER_PORT_FAILED，原因链为空，内部报告却含 VOLUME_INVENTORY_UNVERIFIED。当前 except 丢弃 cleanup 返回值及异常，夹具也尚未进入 yield。要求对调用方同时呈现脱敏原始分类和 CLEANUP_UNVERIFIED，保留原异常、报告与异常链。覆盖清理自身抛错、清理正常只保留启动错误、重复清理不重复删除。无需真实故障注入。
3. **中优先级，测试收集受外部配置影响。** 子进程同时设置无效 DATABASE_URL 和 RATE_LIMIT_REQUESTS=codex-invalid，运行 python -m pytest --collect-only -q tests/test_pg_b1_pg04_a.py，退出 4，出现 rate_limit_requests 校验错误。conftest.py 手工名单遗漏 Settings 字段。按实际配置源在导入应用前隔离，保留 Docker、系统、测试专用开关和用例内显式覆盖。补充另一个布尔字段与临时 .env 对照，收集及纯单测无需 Docker，首次数据库请求仍指向自建库。

局部验证后，若改共享配置隔离或夹具接口，由 Gemini 在定稿后统一跑一次全量 Python（沿用原卡命令），全量含专项不重复跑。另跑 Ruff。交付时追加原报告，记录红绿、时间、退出码、清理与未验项，不提交日志。原报告回退建议中的整目录 checkout 会覆盖他人工作，改成只撤销本卡改动。禁止触碰真实库、生产代码、默认配置、0001 或版本，不提交、推送、部署或进入 PG04-B。等待独立复验。

## R1 最终复验

2026-12-16，基线 4d5c0df。三个初验问题关闭，PG04-A 通过。只影响测试、CI 和文档，应用继续使用 v1.20.0。开发与部署默认入口尚未切换。

- Gemini 日志 .pytest-runs/pg04_a_r1_full.log 完成于 17:03:54，晚于 tests 下最后修改时间 16:51:00。511 通过、2 跳过、42 警告，735.89 秒。包含污染环境下首次数据库请求。复用该结果及初验跨库对照，未重复全量或容器演练。Codex 单独运行全仓 Ruff 通过。
- Codex 子进程加载真实夹具与模拟集群，合成标记通过环境注入。普通失败和使用实际 matches_settings 调用的错库失败均到达断言，pytest 退出 1，两个预期失败均出现，合并输出无合成口令和连接串前缀。结论限本次默认 pytest 输出。
- 模拟端口失败叠加卷清单持续不可读、清理抛 ValueError，两次均可追溯原启动异常及 CLEANUP_UNVERIFIED，报告分别保留 VOLUME_INVENTORY_UNVERIFIED 和 CLEANUP_EXCEPTION:ValueError。清理成功对照仅报 CONTAINER_PORT_FAILED。
- 同时注入无效 DATABASE_URL、RATE_LIMIT_REQUESTS、AUTH_ENABLED、CACHE_TTL_SECONDS，专项收集退出 0，共 20 项。未验证 Linux CI、外部 ONNX 与 Node。下一步见 [PG04-B](tier2_p0b_pg04.md)。
