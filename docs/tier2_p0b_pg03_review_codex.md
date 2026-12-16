# B1-PG03 独立验收与合并返修｜2026-12-16

**R2 最终通过，允许推进 PG04。** [任务规格](tier2_p0b_pg03.md) · [Gemini 交付](tier2_p0b_pg03_report.md)。下方按时间保留历次结论，以末节为准。

## 可复核证据

Gemini 的 .pytest-runs/pg03_module.log 晚于实现及测试，4 项通过，79.17 秒。其 .pytest-runs/pg03_cli_drill.json 正常结束，31280 毫秒。披露的 A、B/C 初始红灯是导入失败，不能单独证明旧逻辑存在业务错误。Codex 全仓 Ruff 通过，复用既有测试日志，未重跑全量和 Node。

Codex 在 desktop-linux 新建一次性 pgvector/pgvector:pg16，禁用 .env，使用合成数据。按 PgDrillSession → initialize_source_database → seed_synthetic_dataset → snapshot_dataset → dump_pg_archive → restore_pg_archive → verify_restored_database 顺序调用。归档 36638 字节，SHA-256 为 64 位十六进制。干净恢复 ok=true。修改图片一个字节后正确返回 ATTACHMENT_HASH_MISMATCH。独立执行 run_mid_restore_rollback_drill，触发 RESTORE_TRANSACTION_ROLLED_BACK，public 对象归零，结构检查不通过，故障目标已丢弃。源库已采集字段快照相同，临时目录和容器清理成功，未见 PG03 容器残留。未独立核查匿名卷。未接入任何业务数据库。

## 需要返修的四条路径

1. **高｜非空库仍能写入。** src/support_agent/pg_restore_drill.py 第 332–343、394–417 行只查 public 的部分对象和扩展。在本轮新建的 fault_db 中创建 other.probe(id int) 并插入一行，然后恢复正常归档。实际恢复成功，other.probe 仍有 1 行，public.messages 新增 2 行。普通目标必须与全新 template0 基线相符。注意中途回滚测试主动安装 _drill_fault 对象，须只对本轮专属注入库核对已知对象，不能笼统忽略非 public 模式。
2. **高｜资源归属与清理结果。** 第 345–391、1406–1422 行。使用 unittest.mock 模拟 Docker run 与 ps 都返回 1，未启动容器却尝试按名称 rm 两次，查询失败还报告 container_removed=true。模拟前序步骤正常而 cleanup 两个标志均为 false，最终 ok 仍为 true。模拟 Docker 可执行文件不存在时，FileNotFoundError 穿透 finally。以上均为桩测试，未删除任何外部资源。真实成功路径的清理结果不能证明失败路径安全。
3. **中高｜业务快照存在漏比。** 第 767–774、1045–1093 行。恢复后只在合成目标执行 UPDATE source_documents SET checksum=md5(id), filename='edited.txt'。源、目标 documents 快照已不同，验证却返回 ok=true、error_categories=[]。随后改动图片字节也只报附件错误。应比较已经采集的文档字段，分别检测内容、身份关联和时间，避免一个异常掩盖另一个。另外第 989 行将 Bob 的会话数当作消息数，应按实际读取结果统计。
4. **中高｜主进程仍受外部配置影响。** scripts/pg_restore_drill.py 导入演练模块时，该模块顶层从 db 导入 Base，db.py 随即读取 Settings 并构造引擎。独立从干净临时目录执行脚本 --help 退出 0。仅添加 .env 中的虚构无效 DATABASE_URL 或只在进程环境传入同样值，均退出 1，stderr 指向 db.py 和 ArgumentError。证明读取了配置，未证明发生外部连接。子进程清洁环境没有覆盖入口导入阶段。

## PG03-R1｜单批实施，统一验收

AFK，待用户转发。以此节替代另拆四张卡。沿用原任务的隔离边界，只改 PG03 脚本、模块、测试、部署说明、原交付报告和 CHANGELOG。先用上面的反例逐行为红绿，保留已通过的功能。

- 普通恢复前验证目标确由本轮创建、源目标不同、无额外用户对象。覆盖非 public 表和仅含函数的目标。拒绝后比较原对象和内容不变，确认 pg_restore 未调用。保留中途触发器真实生效与事务归零证明。结构检查命令自身出错或 JSON 非法不能当作预期的结构不合格。
- 使用可验证的本轮容器 ID 和所有权标识，创建失败或同名冲突不能删除未知资源。清理集中处理、可重复调用，保留原始失败类别。区分已清理、残留、无法核实。查询失败、残留容器、卷或临时归档均不能返回 PASS。模拟 Docker 缺失、启动冲突、删除/查询失败及目录未清理；只用桩测试失败路径，不碰其他容器。真实正反例核实本轮匿名卷或改用可核实的临时存储。
- 文档文件名和 checksum 分别变化、文档和附件同时变化，均应准确分类。用一会话多消息覆盖 ORM 计数。不得把实际内容或连接参数写入报告。
- 在加载应用配置前隔离入口进程。临时 .env 和继承环境分别提供无效合成 URL，--help 与完整演练均不应受它影响，不能改写宿主配置或更改公共业务默认值。测试中断应返回可解析的脱敏失败报告。
- 先跑局部模拟，最后只跑一次 PG03 模块、Ruff 和有效 CLI 验证。已有 CLI 子进程用例覆盖时直接复用。将结果追加到原报告，记录命令、退出码、未验项、清理证据。失败只回退本轮改动，禁止提交、推送、部署、操作现有库或提前推进 PG04。

## R1 复验与剩余补修

2026-12-16，main / fb0cf4a，v1.19.1 未提交工作区。**原四组反例得到修复，C、D 通过，A、B 在扩展对照中仍有缺口。** 先补下面两项，其他不重做，暂不切换 PG04。

- 核对 .pytest-runs/pg03_r1_module.log 时间晚于 3 个 Python 文件。8 项通过，108.77 秒。Gemini 已包含 CLI 同时面对无效 .env 和继承 URL 的用例。Codex 另跑全仓 Ruff 通过，临时目录 --help 退出 0，真实演练设置无效外部 DATABASE_URL 后仍可完成。未跑全量、Node 或其他数据库阶段。
- Codex 使用一次性容器执行初始迁移、造数、备份、正常还原与实际业务回读，3 条消息与快照相等。同时改动文件名、checksum、图片一个字节，验证准确报告 DOCUMENT_FILENAME_MISMATCH、DOCUMENT_CHECKSUM_MISMATCH 和 ATTACHMENT_HASH_MISMATCH。真实中途回滚通过。注入 other.probe 一行后，恢复前正确返回 RESTORE_TARGET_NOT_EMPTY，原行保留。源库快照未变。模拟缺少 Docker 得到 DOCKER_UNAVAILABLE。正常演练容器、卷与目录状态均 cleaned。
- **A｜普通目标仍可含独立类型。** 仅在本轮 fault_db 移除上一步自建测试表和模式，执行 CREATE TYPE public.drill_state AS ENUM ('new','done')，再运行 restore_pg_archive。实际成功，原类型仍在且新增 3 条消息。第 448–517 行只枚举部分对象种类。普通目标须在调用 pg_restore 前拒绝，并保留类型且无业务表。建议对照刚创建的 template0 空库用户对象基线，或采用能证明全新目标的等效机制。至少覆盖 public 独立枚举和域，排除系统内建对象和自动依赖的误报。保持专属故障库的受控放行，不做任意 DDL 语义推理。
- **B｜卷清单查询失败被当作没有卷。** 第 301–313、567–608 行。独立运行 run_full_drill(include_fault_drills=False)，只对 Docker inspect 挂载查询注入非零返回。外层实际观测到 1 个匿名卷，模块只看到查询失败。实际返回 volume_status=not_created、cleanup.ok=true、ok=true。外层独立检查该卷最终确实已移除，问题是演练报告缺少确认依据。创建成功后区分未获取清单、确认无卷、已记录卷。无法核实则 unverified 且总结果失败，或在删除前重查成功后核实每个卷。保留原始故障分类。当前实现使用 docker run 返回 ID 清理，设置标签但未读回核验，不宜声称已验证标签归属。同步修正报告及更新日志措辞。
- **本批交付。** 沿用原卡，仅改 PG03、相关测试和报告。A 用隔离实例，B 先用桩模拟 inspect 失败及确实无卷的对照。先红后绿，最后一次 PG03 模块和 Ruff，复用已含 CLI 的用例。不重复其他阶段，不操作已有库与卷，不提交或推送。复验通过再评估 v1.20.0。报告内 file:/// 本机链接改为仓库相对链接。

## R2 最终验收

2026-12-16，main 基线 fb0cf4a。PG03 隔离演练通过，纳入 v1.20.0。B1 未结束，默认后端未切换。

- Gemini 的 .pytest-runs/pg03_r2_module.log 于 15:35:12 写入，晚于三个实现及测试文件的最后修改时间 15:30:25。10 项通过，208.40 秒，含 CLI。Codex 复核实现、测试范围和时间，复用本轮独立 Ruff 与以下探针结果。沿用 R1 回滚、篡改和环境隔离证据，未重跑 PG01、PG02、全量 pytest 或 Node。
- Codex 在自建 PG16 目标中分别只创建 ENUM、DOMAIN，均返回 RESTORE_TARGET_NOT_EMPTY，原类型保留且未创建 messages。空库恢复后 ORM 消息 3/3，源快照不变，容器标签核对成功，容器、卷及目录均 cleaned。
- 另一次真实演练中，两次读取挂载均见同一匿名卷，仅向模块模拟查询失败。结果为 query_failed、unverified、CLEANUP_UNVERIFIED、ok=false。外部逐名确认卷已消失，未见本轮容器残留。确认无卷的桩对照为 verified_empty 与 not_created。容器标签不能证明匿名卷已删除。标签读取失败时实现仍可凭本轮创建返回的容器 ID 清理，不能据此声称标签已验证。
- 验收限自建容器与合成数据。未验证生产规模、在线写入、跨主机灾备、角色与 ACL、已有库升级或数据搬迁。
