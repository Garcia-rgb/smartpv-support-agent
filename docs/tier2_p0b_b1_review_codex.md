# P0-B1 独立验收｜2026-12-15

对照 [原规格第 2 节](tier2_implementation_v2.md)、[P0-A 交接](tier2_p0a_final_review_codex.md) 和 [Gemini 报告](tier2_p0b_b1_report.md)。Gemini 实现，Codex 独立复验。无可核对的历史红灯过程。**B1 退回，暂停 B2，禁止据此迁移真实库或上线。** 先做 [B1-R1](tier2_p0b_b1_r1.md)，再单卡复核漂移、单位及交付路径。

## 阻塞证据

1. 高风险，备份缺数据。src/support_agent/migrations_support.py 第 66–95、335–353 行。临时 SQLite 执行 0001，开启 WAL、关闭自动检查点，保持连接打开，在 conversations 插入一行并提交。调用 backup_sqlite_file 后独立打开副本，原库 1 行，副本 0 行。提交可以先写入 WAL，copy2 只复制主文件，恢复时还删除旁文件。未在活动库上执行覆盖。另对匹配旧库只传 stamp_legacy_if_match=True，实际返回 stamped_legacy_and_upgraded、backup_path=None。当前逻辑未强制备份、隔离恢复验证。后检自身抛异常也在恢复保护之外，无备份时仍可能提示已恢复。报告第 4、5 节的保证不成立。
2. 高风险，漂移被认可。第 137–235 行与 upgrade_database。三份临时 0001 分别去掉版本表，显式允许 stamp。A 增加 CREATE UNIQUE INDEX unexpected ON conversations(user_id)，B 在建表 SQL 给该列加 DEFAULT 'x'，C 删除 ix_conversations_user_id。A、B 均写入版本且 ok=True，C 被拒且文件字节不变。A 会阻止同用户创建第二个会话。比较器只查缺少的索引和唯一约束，漏掉额外限制及服务端默认值。下一张 R2 应独立对照冻结的 0001，双向比对，三个反例均须拒绝且不改库。不要以未来 ORM 代替旧版本。还应覆盖只有陌生表的非空库、已在 head 的漂移与错误版本。
3. 中风险，T11 原反例通过，单位边界有遗漏。services/task_evaluation.py 第 30–72、267–279、625–651 行按步骤读取成功工具和回答，用 Decimal 比较绝对误差。8 台通过，80、9 台、kW、删计算期望、将计算检查移到第一步均失败或被拒；80 台严格 CLI 非零。独立探针以 1320 kVA、容差 0.01 验证 1320.01 通过、1320.02 拒绝。但显式文本“计算结果：1320 kVA2”被 _match_expected_calculation 接受，正则在数字前截断。R3 单独补完整单位边界、前轮正确末轮错误、冲突结果和正常中文标点。仅验证判分器，未证明线上模型可靠。
4. 交付风险。migrations_support.py 第 21–48 行从源码根找迁移资源，pyproject.toml 的 wheel 清单和 Dockerfile COPY 均未包含根目录 migrations 与 alembic.ini。生产校验依赖 get_head_revision。需独立做安装后从非仓库目录读取 head 和试点启动测试，当前仅静态发现，未实测镜像。PG 维度还要核对 Settings 读取 .env 与迁移直接读进程环境的差异。

## 独立复测记录

Windows，Python 3.12.10，pytest 8.4.2，Alembic 1.20.1，Node 24.24.0。PYTHONPATH 含 src、.localdeps、.testdeps、.localdeps 下 win32、win32/lib、pywin32_system32。默认 DATABASE_URL 指向内存 SQLite，各测试独立临时文件。首轮缺 pywintypes 收集退出 2，补本地路径。沙箱内 asyncio 创建 socketpair 阻塞，外部复跑。试点探针首次清理日志受 Windows 文件锁影响，换独立日志目录复跑通过。未使用真实业务库、现场问答或外部模型。

|命令或场景|结果|
|---|---|
|python -m pytest -q -rs tests/test_migrations.py tests/test_task_evaluation.py|18 通过，1 跳过，退出 0|
|python -m pytest -q -rs --cov=support_agent --cov-report=term|464 通过，2 跳过，83.11%，164.93 秒，退出 0。未提供 TEST_POSTGRES_URL 和 SEMANTIC_MODEL_PATH。32 条 Alembic path_separator 弃用警告|
|node --test tests/js/*.cjs|8/8 通过|
|ruff check --no-cache .|退出 1，31 个 I001。限定 src scripts migrations tests/test_migrations.py tests/test_task_evaluation.py tests/test_streaming.py tests/test_tier1_retrieval.py 退出 0。未改全仓导入|
|python scripts/run_acceptance.py 默认及 CI 合成 benchmark|默认离线 12/12，另跑 4 题 offline_agent 六项均 1.0，均退出 0。临时目录 doctor 退出 0|
|[任务门禁两条命令](tier2_evaluation.md)|已实现 4/4 退出 0，全量 4/12 退出 1，8 项未实现含 T10，外发违规 0。与默认离线 12 题分开统计|

本地证据在 .pytest-runs/cdxB1all15c.log、cdxB1c-1 至 4.json、cdxB1s15c。未跑 Linux CI、其他 Python 版本、wheel 和 Docker 作业。

- 0001 静态声明表结构。SQLite 离线 SQL 落临时库，18 张业务表另加版本表，Alembic compare_metadata 启用 compare_server_default 返回空差异，核对列、索引、约束和默认值。ORM 的 Python default 不等于数据库 DEFAULT。专项覆盖空库、重复升级、降级、旧库与模拟删表失败恢复。独立将普通旧库备份还原到另一目录，18 表逐行一致，7 表各 1 行，消息、关联、时间、图片及 OAM 二进制一致，SHA-256 前八位 a520a534、5239c3cc，完整性正常，外键异常 0。
- production 未迁移拒绝、迁移后可启动。pilot 未迁移独立复测拒绝。main.py 第 166 行两者只校验，开发可保留 create_schema。版本正确仍受上述漂移漏检影响。
- PostgreSQL 仅离线生成 CREATE EXTENSION IF NOT EXISTS vector 及 hash VECTOR(384)、onnx VECTOR(512)。未提供明确可销毁实例，现有 PG 测试直接升级传入 URL，未验证隔离。真实扩展权限、重复升级、旧库恢复、跨库搬迁数量/关联/时间/哈希均待验。不能据离线 SQL 放行生产。缺 PG 可单列，当前阻止 B2 的实证来自 SQLite。

## Git 与后续

验收前 snapshot/gemini-2026-12-11，aaa4ea8，24 个跟踪修改、53 个未跟踪文件、无暂存。涉及多轮。建议现在单独盘点前期稳定成果，返修复验后再分 T11、迁移基线、文档建立回滚点。逐块检查共享配置、CI、run_acceptance、CHANGELOG 和依赖，排除 real_benchmark_68.json、凭据、现场资料、数据库、备份、日志、缓存及本地依赖。未提交、打标签、推送。B1 通过后再按 [V2.1 A](tier2_tech_review_v2_1.md) 复核三对评测样本，暂缓 Redis。

> 2026-12-16 进展。开发、测试与部署目标统一 PostgreSQL。[B1-PG01 已通过](tier2_p0b_pg01_review_codex.md)，B1 尚未完成。[PG02 已通过](tier2_p0b_pg02_final_review_codex.md)，下一步为 [PG03 隔离恢复](tier2_p0b_pg03.md)。下文冲突部分保留为历史。
