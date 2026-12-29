# PG04-B2.3 + B2.4 独立验收与 R1 合并返修卡

2026-12-25 · main / b197e7b · [任务卡](tier2_p0b_pg04_b2_3_4.md) · [交付报告](tier2_p0b_pg04_b2_3_4_report.md) · [协作流程](agent_workflow.md)

**合并验收未通过，禁止切换、部署和发布。** B2.3 的已测常规启动和新卷 Compose 路径保留，实验脚本需修复。B2.4 的迁移、备份和启动保护尚未连通。桌面日常数据与配置不在本次验收范围。截图显示 29 个文件，验收开始实际 Git 为 20 个修改、6 个未跟踪，交付报告回退段漏列报告本身。保留所有工作，勿执行报告中的回退示例。

## 证据和范围

Gemini 本地 .pytest-runs/pg04_b23_4_full_pytest.log 为 572 passed、2 skipped、73 warnings、796.68s，晚于两个新模块及专项测试。未确认跳过项原因。pg04_b23_4_final_targeted.log 8 passed。pg04_b23_compose.log 记录负例迁移失败、正例构建和启动、运行角色 DDL 被拒、wheel 资源可定位、384 维回读、重复迁移与清理。pg04_b24_desktop_e2e.log 支持专属实例重启后端口变化和直接写入的 512 维样本回读。不能据此证明 SQLite 历史迁移或自动备份。Codex 独立 Ruff 17 项与原分类一致，git diff --check 无错误。未重跑全量、Docker 构建、真实 UI 或外部模型。

Codex 在 Windows 临时数据根以最小环境运行 python -B -u .pytest-runs/codex_b234_review.py 和 codex_b234_worker.py（同目录，本机忽略，均退出 0，表示探针完成）。PYTHONPATH 为 src、tests、.localdeps、其 win32 和 win32/lib、.testdeps。复用真实入口配合窗口、进程、数据库替身，不启动实际桌面服务，不向真实库执行 SQL。首次探针类型注解加载失败，修正后重跑。下列实测和代码检查分别列出。

## R1 · AFK · 一轮交付

沿用原卡允许范围与所有禁止项。先审查调用关系，先复现第 1 条，之后按真实入口逐行为红绿。不要只通过给辅助函数传入成功标志来验收。把关键场景写成仓库可复现测试。

1. **阻断，实验入口可能清空业务库。** scripts/chunking_experiment.py 的 run_config 仍传 SQLite 且无兼容标志，取其环境交给校验函数得到 SQLITE_NOT_ALLOWED。直接 --single 的 _worker 在环境 PG 通过结构检查后，甚至在 load_dataset 失败前就已退出清表事务。模拟通过检查并拦截 execute，实测 18 条 DELETE，含 messages 和 user_accounts，未发送到数据库。改成每组独立登记的一次性 PG 库，禁止继承业务目标清表，直接 worker 缺少可信归属即拒绝。用合成对照库证明错误配置、坏输入、重复运行均不影响非实验数据。另审 scripts/ingest_smartpv.py 的显式 --reset，当前可删除全部业务行，应限制到确认可重置的隔离目标，不借改索引破坏账号历史。db.create_schema 在无兼容标志的临时 SQLite 实测仍建 18 表，底层也应校验兼容授权，保留旧桌面和历史测试路径。
2. **阻断，缺少从快照到发布的真实调用链。** 代码检查 .pytest-runs/verify_b24_desktop_e2e.py 仅建 note 表，seed_pg_code 直接构造 PG 行，手动标记完成并发布，重启只调用 manager.ensure_ready。src 与 scripts 未找到调用 publish_runtime_pointer 的切换入口。实测未开始操作、空源摘要、空基线、无验证结果也能发布。请实现只对显式隔离实例启用的完整协调入口。执行停写及任务与草稿检查、一致性快照、B2.2 全表转换、独立 KB、全量内容及权限和检索对账、备份至另一空库恢复抽检，再凭与本次操作和目标绑定的结果发布。禁止先填入预期 PG 数据。用每次随机的源独有 ID 和二进制摘要经实际启动子进程与 /ready、登录 API 证明迁移，补聊天编辑、附件、OAM 多轮及跨重启配置的实测。任一环节失败旧指针不变，未知状态不复用。持久实例严禁套用演练删卷逻辑。
3. **阻断，桌面重启未执行隔离检查。** 真实 start_desktop.main，窗口、经理和 Popen 用替身。先发布再隔离同一身份，匹配端点仍触发 1 次 Popen。保留隔离记录移除指针后再次启动，Popen 1 次且 SUPPORT_AGENT_ALLOW_LEGACY_SQLITE=1。均在进程边界拦截，无真实回落。启动前联合核对完成记录、指针、稳定身份和操作日志。明确区分从未切换、切换前安全失败及已切换后丢指针。隔离、未决、状态损坏或冲突禁止启动错误目标，给出可操作提示。补双进程互斥、发布前后崩溃和重启核对。空统计或同行数且缺一侧内容摘要实测均返回 NO_NEW_WRITES。回退必须证据完整，计数相同的正文、归属、附件、KB 修改以及摘要缺失都要阻断直接回指。
4. **阻断，持续备份未接入且能误报成功。** main.lifespan 仅 SQLite 启动 backup_loop，PG 实测 automatic_backup(force=True) 返回 pg_batch_required。run_pg_automatic_backup 使用仅写空 JSON 清单的创建器、不传验证器，实测 ok、recoverable=True、列表 1 条。抽检失败后仍列出。接通实际应用生命周期、真实归档创建和强制校验、状态告警和可恢复列表。无归档、坏清单、缺验证器禁止成功。损坏批次跨重启不得再被当作最近可恢复批次。用可控时钟驱动真实服务调度，另库恢复验证，覆盖并发、重启、清理失败与上批保留。默认不删除历史，任何文件操作仅限自建且已核实归属的批次。

**配套修正。** core.autocrlf=true，git check-attr eol 显示新 init_runtime_role.sh 未指定，补 .gitattributes 保持 LF 并验证干净检出。新卷的初始化脚本不能证明存量卷已有运行角色，给出隔离旧卷升级或明确阻断指引，勿碰既有卷。更新 README、CHANGELOG 和报告，区分原日志与新实测。

交付时一次运行受影响模块及全量 Python、Ruff，复测受影响的真实镜像、桌面启动和 PG 备份恢复；记录跳过原因、入口、命令、退出码、脱敏日志、清理、未验项。严禁读取真实语料、私有配置、日常库与备份，测试夹具改用合成资料。禁止提交、推送、部署或实际切换。遇到需改变权限或生产策略的决定先列明，其他独立部分继续推进。

## 2026-12-25｜R1 独立复验与 R2 集中返修卡

**未通过。** 本地与 GitHub main 为 b197e7b。允许继续隔离返修，禁止切库、发布、部署。下文优先于上轮历史结论。

### 证据分工

- Gemini 全量日志 .pytest-runs/pg04_b23_4_r1_full_pytest.log 为 578 passed、2 failed、2 skipped。失败分别为子进程找不到 sqlalchemy 和相对路径找不到 answer_acceptance.json。修复后 cwd_fix 日志 23 passed，包括两个失败项。不是最终全量绿灯。跳过项按报告为未提供外部 PG 测试地址及真实语义模型。full_switch 日志 1 passed，覆盖显式注入探针的函数路径。old_vol 日志确认旧卷角色可读、建表被拒和清理。Codex 核查实验脚本已去除全表删除，脚本 LF 生效，Ruff 仍是原 17 项，git diff --check 无报错。
- Codex 独立运行 .pytest-runs/codex_b234_r1.py、codex_b234_r1_edges.py、codex_b234_r1_reset.py，使用上轮环境、Python -B -u、临时目录、合成数据。首项为真实 desktop-linux PG16，清理返回 True、容器与卷 cleaned，临时根退出删除。其余为临时状态与替身，无业务删除。重新执行隔离和丢指针旧样例均零 Popen，回退检查通过，空清单拒绝。未执行真实业务迁移、模型、浏览器、全量或部署。

### R2 · 一轮 Gemini 返修 · AFK

1. **实际切换命令必败。** 复用 tests/test_pg_b2_4_full_switch_e2e.py 的合成 18 表种子，从临时 cwd 用绝对路径运行 scripts/switch_desktop_pg.py，传 --isolated-root、--source-sqlite、--kb-dir，默认 ONNX 512。实测退出 1，SWITCH_APP_READBACK_FAILED，1 个备份、1 个隔离目标、无指针，工作目录留有快照。脚本未传 app_readback_verifier，但协调器要求它。检索参数未传时 rag_ok 默认 True，停写等参数也默认无冲突。首红直接测 CLI。将真实服务回读、权限、源与目标固定查询结果比对和停写检查接入命令入口。仅允许明确登记的隔离根及其合成输入，缺少必要证据在创建实例前拒绝，禁止用恒真回调。验证真实 CLI 成功、重启回读、错误凭据/空召回/源变化不发布，快照保留或清理须有明确归属与状态。测试凭据不进参数及日志。
2. **操作和目标未绑定。** 实测 begin_operation 登记 A，使用该操作号与 B 的匹配证据即可发布 B。仅写 mode 和 target_identity、无日志和验证结果的指针，传匹配端点后启动判断返回 postgres。只有实例清单也返回 postgres。锁内核对进行中操作种类、状态、完整目标身份和发布证据。启动时联合核对完成记录、指针、隔离和端点，缺失/冲突不得启动未验证库。实例初始化与 begin_operation 之间崩溃不得将空库当成已切换。明确区分原 B2.1 显式隔离测试实例。补实际 start_desktop 零 Popen 断言及写指针后未写完日志的恢复用例。
3. **备份完整性与可恢复性混淆。** 用专项已有 _write_real_synthetic_batch 生成只有 PGDMP 前缀的合成字节，摘要匹配，调度返回 ok、列表 1。破坏 dump 后再触发未到期调度，not_due、列表 0，但 last_good_batch 仍指向损坏批次。代码检查 spot_check_pg_registry 未接入实际启动或调度，dump 和逐表计数分开取，期间写入可使清单与归档不同。应区分摘要校验与真实恢复通过，损坏状态和上一有效批次持久一致。用可控时钟走应用 lifespan 真实自动备份，验证独立空库恢复、损坏重启及并发写入。无法运行原生工具时明确告警，验证 Compose 镜像的可用方案。禁止将切换首批的手动强制备份当成周期调度证据。
4. **知识库重置失败会损失原数据。** 已消除实验全表清空，但 ingest_smartpv.py 使用匹配确认库名和不存在的源路径时，模拟连接实测先执行删除授权、片段、文档的三条 SQL，事务正常退出，再抛 ValueError。未向真实库发送 SQL。先验证输入与隔离归属，原数据与授权在导入成功前必须可恢复，采用事务或独立暂存替换，坏输入、中途嵌入失败、重复执行均验证原内容与权限。成功路径验证受限资料不会因重建丢失权限边界。

保持原任务卡范围与四笔优化。只使用隔离源和自建资源，不读取真实资料或私有配置。将以上场景加入可复现测试，先局部红绿，最后一次全量、Ruff、受影响镜像及真实 CLI 和生命周期回归。报告追加实际证据，不把替身结果当成真实调用。未通过时统一列明，禁止提交、推送、真实切换或部署。若 R2 仍失败，先重评设计。

## 2026-12-25｜R2 独立复验，转设计评审

**不放行。** 两轮返修后按协作流程先复盘设计。保留当前工作区，不提交、不推送、不切换。main 与 GitHub 同为 b197e7b。下文为本轮结论，前文 R1/R2 卡保留历史。

### 证据边界

- Gemini 的 .pytest-runs/pg04_b23_4_r2_full_pytest.log 晚于关键模块，586 passed、2 skipped、121 warnings，948.85s。跳过外部 PG 地址及真实语义模型。复用真实 CLI 正反例、受管 PG16 生命周期、并发写入下同快照归档与另库恢复、损坏重启、知识库事务回滚等测试。Compose 日志记录工具 17.12、18 表备份、重启回读与清理。代码中周期任务做完整性检查，另库恢复由切换流程或测试主动触发，不声称定时恢复抽检已上线。
- Codex 复查 git diff --check、LF、Ruff 原 17 条。独立执行本机忽略脚本 .pytest-runs/codex_b234_r2.py，真实 CLI 报 DESKTOP_PG_COMMAND_TIMEOUT。Docker Desktop 报已运行，但引擎版本查询再次限时 8 秒超时。已结束本轮无响应的查询，未重启共享引擎。未独立确认本轮容器和卷清单，未独立跑通真机 CLI、正式数据、外部模型或 UI。以下本机探针按上文 Python 路径运行，退出 0 表示复现完成。
- codex_b234_r2_edges.py 重跑跨目标、最小指针、无完成记录、未验证实例、发布恢复、隔离及丢指针、回退等专项通过。新增对照仅更改完成记录的 source_sqlite_sha256，指针不变，evaluate_desktop_startup_state 仍返回 postgres。判断只比较操作号及目标，未核对源摘要。未启动真实进程。
- codex_b234_r2_mock.py 用真实临时 18 表合成 SQLite、文件和发布代码，替代 PG、检索、备份和服务回读。在模拟回读返回前改知识库一个字节，结果 published True，已发布基线与实际目录摘要不一致。execute_desktop_sqlite_to_pg_switch 最后只复查 SQLite 主文件和 WAL。此为协调器行为复现，未声称 PG 实测。
- **最高优先级** codex_b234_r2_grants.py 使用内存 SQLite 作存储替身，模拟 PG 就绪与暂存输入，运行 ingest_corpus_atomic 的 PG 分支和真实 ORM 授权读写。两文档同名 manual.md、不同校验值，各授权一人。缺源失败后仍为 A→A、B→B。重建仅保留文档 A 后变为 A→A、A→B。直接原因是以 filename 聚合并继承用户集合，模型只约束 checksum 唯一。已证明授权行扩大，未用真实账号读取资料。

### 设计决定与下一次验证条件

1. **文档身份与权限一起保留。** 先用合成 PG16 复现同名不同内容反例。保持未变文档的稳定 ID、校验值与授权，优先在事务中替换片段。纯文件名不得用于合并权限。内容变化或同名冲突缺少可信映射时，默认拒绝自动继承并保留旧库，给出待确认项。另查 reviewed_cases 引用、同名不同路径、重命名、两账号检索与下载、事务中断。验收要求零新增非预期授权、原关联可用。代价是变更内容可能需要显式映射，避免默默改权。
2. **一次切换只认同一份验证结果。** 预检、迁移、备份、回读和发布共用不可变源清单，绑定操作号、稳定目标、含 WAL 的快照内容、独立 KB 清单、恢复批次和基线。发布前对照当前源及已恢复批次，覆盖改写、增删和同长度变化。持有切换与桌面启动互斥直到完成，或使用不可变副本并核实停写。任何变化不发布，旧指针不动。复核隔离根与源的归属，排除仅靠仓库路径黑名单的误操作。
3. **发布、崩溃恢复和启动使用同一套比对规则。** 将同一份证据摘要写入发布意图、指针和完成记录，统一核验，记录缺失或冲突时拒绝启动、无 SQLite 回退。每个写入间隙模拟进程退出。将额外读盘与摘要开销留在切换或恢复阶段，普通启动比对已绑定的历史证据，不将日常新增数据误当损坏。
4. 保留本轮 CLI、MVCC 与原子重置有效实现。先提交设计差异与反例测试供复核，再集中实现，避免继续堆独立条件。安全范围沿用原卡。Docker 恢复后先只读核查本轮资源，再用隔离 PG 做正反例、实际服务权限回读、真 CLI 文件变动、重启及最终全量。真实迁移另行人工放行。

## 2026-12-28｜架构改造后独立验收，未通过

评审对象为 main b197e7b 上第 10 节交付工作区，23 项跟踪修改及 17 项未跟踪，均未暂存。HEAD 与本地 origin/main 一致，未重新查询云端。维持 1.20.0 / Unreleased。本卡、阶段和实际切换均不放行。[本轮唯一返修卡](tier2_p0b_pg04_b2_3_4_repair.md)。保留原地更新、冻结 KB、三阶段发布和统一状态判断。

### 证据对照

- Gemini 第 10 节的 26 通过、1 排除，本次同一组五文件加 -B 和 -k "not real_pg16" 在项目内唯一短 --basetemp 下复得 26 通过、1 排除、20 警告，8.11s，退出 0。默认临时根含 #，首次 22 通过、4 失败、1 排除，9.58s，退出 1。四例止于只读快照打开，未到 KB 断言。日志 .pytest-runs/codex_28_suite.log、codex_28_short.log。额外 10 通过 1 跳过仅引述 Gemini，R2 全量不计本轮。全仓 Ruff --no-cache . --statistics 仍有 14 E501、2 I001、1 F841，数量与报告一致。git diff --check 仅有换行提示。
- Windows Python 3.12，项目根 PowerShell，PYTHONUTF8=1，PYTHONPATH 依次加入根下 src、tests、.localdeps、.localdeps/win32、.localdeps/win32/lib、.testdeps。分别执行 python -B -u .pytest-runs/codex_design_accept.py 和 python -B -u .pytest-runs/codex_28_probe.py。两者退出 0 表示实验完成，包含故意证明错误被接受的用例。脚本仅留本机，正式测试须入 tests。临时目录、合成资料、SQLite 内存外键、模拟 PG，无真实用户数据。原同名授权矩阵、四类 KB 文件变异拦截、v2 字段变异和 v1 拒绝通过。
- 沙箱内外只读 docker --context desktop-linux version 均找不到引擎管道。未创建 Docker 资源，无法盘点已有资源。PG16、真实完整 CLI、Compose、生命周期、服务重启及全量待验。未操作真实资源、未提交推送、未改产品。

### 三个阻断项及关联反例

1. **重建可能重新公开已停用内容。** services/kb_rebuild.py 117–129、200–214、228–286、363–430。相同文档 public 且 enabled=false，无引用。AABB 切为 AA、BB，匿名 RAGService.corpus_index(public) 从 0 到 2。再用合成索引与 Markdown，600 字正文、零重叠，真实 prepare + apply，模拟向量，800 原样重建仍 0，改 300 后为 2。未匹配片段继承 public，丢失 enabled。辅助函数层还确认缺 corpus_id 放行、一个及两个受限片段聚合结果相同，未证明真实受限章节已泄露。解析返回后注入同长文件替换，实测旧正文配新 SHA，文档身份依据也会错。需要冻结输入和逐片段保护。
2. **无法证明恢复后仍是同一份历史。** desktop_switch.py 1831–1874、2134–2213。替换规范化读库返回值，删除旧审计、同 ID 改 detail、允许账号集合为空时插入陌生会话均被接受。main.py 260–265 每次成功登录写会话及审计，整表跳过会吞入非预期修改。静态核对 sqlite_pg_migration.py 1951–2010 只对照清单行数及 KB 等，未计算恢复库 18 表内容摘要。services/pg_continuous_backup.py 497–544 丢弃逐表数，先更新可恢复状态。最终屏障未重读目标业务内容。同数替换可逃过计数比较，未在真实 PG 注入。另实测 sqlite_pg_migration.py 117 直接拼 URI，两个临时库 db、db#2.db 各含标记 1、2，指定后者读到 1。故路径问题可导致核对错误源，不能仅缩短 pytest 临时路径。
3. **缺证据仍可发布。** desktop_switch.py 1250–1279、2185–2236。注册操作后只给标志、批次和清单摘要，省略快照及独立恢复明细，真实发布函数写指针后判断为 start_postgres。另复用仓库 KB 变异夹具，取消变异，真实 SQLite 快照、真实编排、模拟 PG/服务/备份。恢复表数 0、缺字段、返回另一批次与清单及冲突内容摘要三种均 ok=True，指针均记 18。正常编排有传快照，不能据此声称真实 CLI 已绕过。指针和日志一致无法证明上游证据真实。

### 修复方案预实验

在上述第二个脚本做最小正反对照。保守片段匹配原型接受唯一原样映射并拒绝重切。合成已知登录回执构造期望数据，复用项目 canonical digest，合法新增通过，旧审计等行数替换时计数完全相同，在探针后、恢复、最终目标各单独改写均被摘要拦截。显式证据原型接受完整样例，拒绝缺快照、逐项缺恢复字段、0、False、None、18.0 和字符串表数。Path.as_uri() 加 mode=ro 读到正确标记 2。以上是隔离判定实验，尚未实现生产级回执获取、并发停写、归档恢复与真实 PG 事务。优先练习用等行数故障注入检验恢复语义，减少仅断言成功标志的测试。

## 2026-12-29｜联合返修第 11 节独立复验，退回

**阻断放行。** 原有回归通过，新增两个真实 PG16 故障时序仍违反[联合返修卡](tier2_p0b_pg04_b2_3_4_repair.md) B 的持续停写与上一可恢复批次保护。C 的直接发布入口也能接受矛盾证据。保留已通过的实现，集中修复后复验。维持 1.20.0 / Unreleased，未暂存、提交、推送、部署或真实切换。

### 独立证据

- main、HEAD 和本地 origin/main 均指向 b197e7bdffa6254ee508a3eb4f1f99e1c528aeab。24 个跟踪修改、19 个未跟踪，暂存区空。未查询云端。对照 README、CHANGELOG 12-29、报告 11 及本机日志。首红、无 Docker 52 通过 1 跳过 1 排除、特殊路径 26 通过、定向 54 通过 1 失败及单例复跑通过与报告吻合。Compose 日志见客户端 17.12 和 COMPOSE_SNAPSHOT_BACKUP_OK 18 1。全量 618 通过、2 跳过、124 警告、1139.47 秒是 Gemini 日志结果，跳过原因依报告，未重跑全量或 Compose。
- Codex 在 Windows、Python 3.12、Docker desktop-linux 29.7.2 下独立运行。沿用上一节 PYTHONPATH，设 PYTHONUTF8=1、DOCKER_CONTEXT=desktop-linux。命令 python -B -u -m pytest -q --basetemp=.pytest-runs/c29-64b13761 tests/test_pg_b2_3_4_repair_abc.py tests/test_pg_b2_4_full_switch_e2e.py::test_real_switch_cli_end_to_end_and_restart_readback tests/test_pg_b2_3_4_design_switch_v2.py。复跑请换全新空目录。30 passed, 9 warnings in 119.55s，退出 0，见 .pytest-runs/codex_29_review.log。含真实 PG16 导入重切、等行数改写、真实 CLI 切换与服务重启回读、三阶段异常退出。新故障实验另计。
- Ruff 全仓 14 E501、2 I001、1 F841，数量同基线。git diff --check 退出 0。0001、包版本文件、static 对 HEAD 无差异。init_runtime_role.sh 属性 lf 且无 CR。前后只读盘点运行总数均为 15，名称含 smartpv 的容器、卷和网络均为空。未操作 Dify、真实业务数据、快捷方式及私有配置。测试仅用合成根和新实例。
- 本机忽略脚本 python -B -u .pytest-runs/codex29.py pg 和 python -B -u .pytest-runs/codex29_edges.py。前者基于本次 repair_abc 的 PG16 合成夹具注入时序，日志 .pytest-runs/codex29_pg.log。退出 0 表示实验执行完毕。下轮将下列场景固化为正式测试，勿依赖动态抽取夹具的审查脚本。

### B｜两个独立阻断

1. **晚到的源库提交未迁入，系统仍发布。** desktop_switch.py 1738、2166–2210、2298–2306、2488–2526。BEGIN IMMEDIATE 仅覆盖拍摄快照，最终屏障先检查源及 KB，随后等待目标库读取，直至写指针没有源写保护。隔离真实 SQLite WAL、PG16、备份和独立恢复，应用回读用零写替身。在恢复成功后的最终 read_pg_canonical_dataset 实际读取完成、结果交还屏障前，另开 SQLite 连接，timeout=0，更新 eq-m1 正文并提交。写入成功，编排 ok=True，状态 start_postgres，指针源主文件 SHA 与当前源不符。对照实验证明持锁期间第二连接写入返回 database is locked。此为真实编排故障注入，未对真实桌面或 CLI 人为制造并发。

   修复需使停写覆盖快照到指针及完成记录落盘，锁不可用时要求可验证的外部停写或拒绝。现有 CLI 未传任务、草稿及外部写者状态，不能用默认 False 证明停写。目标和冻结副本同样要有受控写入窗口。在最后一次耗时回读后再核实源、快照和 KB。仅调换几次扫描顺序仍有竞态。验收用第二连接在最终读取和发布间隙写入，必须写入被锁拒或不发布，旧指针不动，退出后释放锁。
2. **恢复拒绝后，失败候选仍覆盖上一好批次。** services/pg_continuous_backup.py 505–560、790–800、837–844、877 与 desktop_switch.py 2452–2485。第一批先真实恢复通过，在第二批备份前等行数更新目标消息，第二批独立恢复与原探针基线不同。恢复返回 RESTORED_CONTENT_DIGEST_MISMATCH，编排正确报 SWITCH_RESTORE_CHECK_FAILED，但 last_good_batch 已指向第二批，restore_verified=False、recoverable=True。两批登记分别为 (True,True)、(False,True)。旧归档仍在，受损的是恢复点选择。现有测试对同一已通过批次再次传错期望，无法发现跨批覆盖。

   建议切换专用候选先登记待验证，普通备份路径保持既有语义。将期望计数、内容及 KB 比对贯穿恢复和登记，检查成功再提升候选。失败、异常退出及后续 spot check 均不得把待验候选提升为上一好批次。区分档案损坏和期望不匹配。加两批成功、第二批失败、首次失败无好批、异常重启和再抽检对照。

### C｜直接发布入口仍需补修

- desktop_switch.py 331–370、469–512、593、630–642、1051–1067。临时注册操作后分别传入冲突的 verification_evidence.backup_batch_id / backup_manifest_sha256、基线会话为 0 但探针会话为 8、遗漏两项会话计数、kb_runtime_relpath 为点号。各自均获 start_postgres，点号实际解析为数据根。另删 source_wal_sha256 并重算记录摘要，validate_switch_record 仍接受。以上为函数级证据，正常 CLI 使用生成路径，未证明可经正常 CLI 提交这些值。
- 统一校验原始输入再规范化，删去重复来源或显式拒绝冲突，计数必填且与撤销后的会话基线一致，WAL 键必须存在且允许明确 null。限定目录为本轮 kb_managed 下登记的专属副本。覆盖直接发布、重算摘要、恢复和零业务进程启动。原缺快照、缺恢复明细、错误表数、异批次恢复返回等反例已通过。

### A 与相邻边界

- A 的原阻断已修复。真实 PG 导入拒绝 800→300 重切，单文件正文与校验值使用同一字节串。knowledge_base.py 132–201 实际另有稳定性复读。合成双分卷在解析 M2 时改写 M1，函数返回两份文档，M1 摘要对应旧内容。此为批次稳定性缺口，未复现正文与摘要错配或越权。建议冻结整批或在收尾复核索引与全部分卷清单。
- B 的删除历史、同量篡改和空回执新增会话已拦截。函数级另测 _match_receipts_to_new_rows 重复传入同一回执两次，配两条同账号审计及一条匹配会话、一条陌生会话，仍接受。未证明正常登录生成重复令牌。建议按 token_hash 一次消费并要求集合完全相等。另测 _validate_isolated_paths_and_space 允许源 KB 位于 .backups/child，补双向路径包含关系检查。
- 本轮优先学习和保留的是两批次对照与在最终读写间隙注入并发提交。将验收断言扩展到失败后的持久状态和重启结果。暂缓增加新服务或改动无关架构。用户真实数据、真实 ONNX、冷机双击、浏览器与整机重启仍属未验项。

## 2026-12-29｜第 12 节第二轮联合返修独立验收，退回

**两个原始 PG16 反例在正常切换路径上均已通过。整体不放行。** 在写完指针尚未落完成记录时模拟中断，恢复路径仍能漏掉源库最后一次提交。另发现待办字段缺失会跳过验证和正式恢复点登记。保留正常切换和候选隔离改造，下一轮集中修复恢复与登记边界。[验收卡](tier2_p0b_pg04_b2_3_4_repair2.md) · [交付报告](tier2_p0b_pg04_b2_3_4_report.md)

### 复跑和已通过项

- main / HEAD / 本地 origin/main 为 b197e7b，24 个跟踪修改、21 个未跟踪、暂存区空。Git diff --check 退出 0。脚本属性 lf，0001、包版本和 static 对 HEAD 无差异。独立全仓 Ruff 14 E501、2 I001、1 F841，与存量数量一致。未重新查询云端。
- 核对第 12 节、README、CHANGELOG Unreleased 和 pg04_b23_4_repair2_*.log。Gemini 首红 6 失败，定向 83 通过 3 失败，修后复跑 3 通过，定稿全量 628 通过、2 跳过、145 警告，1066.65 秒。跳过原因按报告为外部 PG 地址和真实模型未配置。全量和既有 Compose 证据未重复执行。
- Codex 独立运行 Python 3.12，Docker desktop-linux，沿用上一节 PYTHONPATH。python -B -u -m pytest -q --basetemp=.pytest-runs/r2ind-fc35dbb tests/test_pg_b2_3_4_repair2.py tests/test_pg_b2_4_full_switch_e2e.py::test_real_switch_cli_end_to_end_and_restart_readback。复跑请使用全新临时目录。退出 0，11 passed, 20 warnings in 169.10s，见 .pytest-runs/codex29_r2_ind.log。
- 正常发布四时点 SQLite 写入被锁拒，退出后可写。真实 PG16 写冲突、DELETE 模式、只读拒绝、正式目录重新恢复、真实 CLI 与服务重启通过。A 经独立恢复后，在 B 生成前改写等行数消息，B 被拒，正式登记只剩 A，两次抽检仍选 A。跨分卷变化、重复回执、目录联接及相互包含、统计和 WAL 字段、候选移动及登记中断幂等恢复均通过既有专项。候选晋升子进程断点使用合成归档。
- 注意 sqlite_pg_migration.py 1379 的函数对象比较会在 read_pg_canonical_dataset 被包装时直接跳过 PG 锁。第一个阻断测试使用了这条替身路径。独立实验另外从进程外写 SQLite、独立 PG 连接更新 messages，验证真实持锁路径，正常意图及指针阶段分别为 LOCKED，PG 写入超时 SQLSTATE 55P03。建议将测试替身移到测试侧，生产代码不因函数被包装而跳过锁定和库名核对。

### P0　崩溃补完未重新建立停写窗口

本机运行 python -B -u .pytest-runs/codex29_r2_recovery.py，见 .pytest-runs/codex29_r2_recovery.log。真实 WAL、PG16、候选归档和独立恢复，应用回读为零写替身。通过 _crash_after_stage='pointer' 模拟指针写完后抛异常，保留现场并复制三套独立日志、候选与运行 KB，分别调用实际 recover_incomplete_publish。以下是函数级故障注入，未模拟物理断电或对真实桌面执行恢复。

1. **未修改日志的恢复。** 确认 recoverable_publish 后，用真实目标连接重新取得 18 表内容摘要，与指针一致。校验返回前另起 Python 进程，timeout=0 更新源 SQLite 的 eq-m1 并提交。实际 COMMITTED，随后 finalized、start_postgres，正式登记 1，源库主文件 SHA 与指针不同。正常入口的锁只覆盖首次切换，desktop_switch.py 1760–1879 恢复时持实例和日志锁，却未重新取得 SQLite 写保留及覆盖完成写盘的 PG 锁。
2. **运行 KB 漂移。** 仅向本次受管冻结副本添加 extra.md，源 KB 未动，实际 PG 摘要仍一致。恢复返回 finalized、start_postgres。当前只对原目录取摘要。应同时核对持有独立归属证明的运行副本及登记清单。
3. **未决日志缺字段。** 在独立现场仅移除 pending_publish_record 中 requires_source_target_recheck 和 pending_backup_registration，未改指针与记录摘要。无源库、KB 或 PG 核验参数仍返回 finalized、start_postgres，正式登记为 0。pending.get 的缺省值绕开了两道门槛。此为损坏记录反例，不表示正常调用会主动删字段。

修复应让首次发布与恢复共享同一套保护。不可凭未绑定的可选布尔值决定跳过校验。把是否需登记、操作、批次、清单和记录摘要绑定到持久证据；缺失、冲突、无法证明的旧未决状态拒绝补完。先锁实例、源和目标，在锁内重读并核对全部证据，写完成记录前复核源与两份 KB。恢复时禁止以单个布尔回调替代锁住的真实目标。拒绝时保留现场、零业务启动、无错误晋升。已完成后的普通启动仍允许新增数据。测试需覆盖正常补完两次、独立进程晚写、目标并发写、仅冻结副本变化和逐字段删除。

### P1　自动备份开启独立恢复时重复取锁

- services/pg_continuous_backup.py 1082、1176、566、1201。run_pg_automatic_backup 先持 PG_BACKUP_LOCK，开启 verify_restore_in_empty_db=True 后，verify_batch_restore_in_empty_db 更新登记时又获取同一非重入文件锁。先用 .pytest-runs/codex29_r2_lock.py 模拟归档成功、保留真实文件锁进行开关对照，关闭通过，开启报 Errno 13。
- 再以 .pytest-runs/codex29_r2_realbackup.py 使用新建 PG16、真实备份与空库恢复验证。初次探针在打印登记时路径表达式写错，已清理后修正并完整重跑。最终日志 .pytest-runs/codex29_r2_realbackup.log。A 单独恢复成功；B 内联恢复报 Permission denied，清理删除 B 目录，正式登记仍将 B 标为 recoverable=True、restore_verified=False。A 仍为上一好批次。探针退出 0 表示观测完成。该可选开关默认关闭，未发现常规调用方启用，和本轮已通过的切换候选路径分开判定。
- 修复用持锁内部函数和单次取锁外层入口，或锁外恢复后持锁重读并核验批次与清单。失败清理必须与登记一致。补真实开关正反例，核对目录、登记、正式列举及再次抽检。另按任务卡去除未核实在线条件的默认放行，CLI 当前没有传入 unverified_online_source，仅调用者主动传 True 才拒绝。

### 现场与决定

Docker 29.7.2 跑前跑后均为 15 个运行容器，按 smartpv 名称过滤的容器、卷、网络均为空。仅使用隔离临时资源，未操作 Dify、私有配置、真实库或快捷方式。未验证真实冷机、物理断电、浏览器和真实模型。保留 main b197e7b / 1.20.0 Unreleased。只追加本评审和本机忽略探针，未修改产品。未达放行条件，未进行发版文档、面试复盘、提交、推送、部署或真实切换。

<a id="closeout-final"></a>

## 2026-12-29｜第 13 节最终独立验收通过

**PG04-B2.3 + B2.4 隔离代码通过，可以提交。** 按[收尾卡](tier2_p0b_pg04_b2_3_4_closeout.md)仅验两类问题。此前退回记录保留为故障历史。真实桌面切换、部署和产品发版需另行安排，继续保留 v1.20.0 和 Unreleased。

| 核验项 | 独立结果 |
|---|---|
| 写指针后中断再恢复 | 模拟写指针后抛异常。真实 SQLite WAL 独立进程写入被锁拒，原消息不变。独立 PG16 连接更新被阻止，额外监听 SQLAlchemy 错误得到 SQLSTATE 55P03。 |
| 两份 KB 与幂等性 | 分别更改受管副本、原目录，均拒绝补完，正式登记为空，保持可恢复。还原后首次 finalized，第二次 already_finalized，启动判断为 postgres，正式登记仅 1 条。 |
| 自动备份 | 默认关闭内联恢复，第一批正常、restore_verified=false。第二批开启真实空库恢复，成功且标记 true。第三批模拟验证失败，保留前两份目录和登记，last_good_batch 及抽检均选第二批。 |

**代码复核。** desktop_switch.py 的 recover_incomplete_publish 只取一次实例锁。对要求复核的未完成发布，依次持 SQLite 写保留、18 表 SHARE 锁，在锁内复读指针和状态并核对目标身份、计数与摘要。临近写盘核查主库、WAL 和两份 KB，完成记录在 PG 事务内由切换日志锁保护。数据库锁释放后，仍持有实例锁，再按切换锁、备份锁顺序晋升。普通已完成状态直接返回，单独登记收尾不重扫数据库。pg_continuous_backup.py 的 _restore_and_verify_batch_in_empty_db 仅使用临时恢复环境，不获取正式备份锁，不写登记和状态。自动备份外层单次持锁，验证通过后才追加登记、执行保留逻辑和更新状态。

**证据分工。** Codex 在 Windows、Python 3.12、Docker desktop-linux 29.7.2、合成数据和新建隔离资源上执行 python -B -u -m pytest -q --basetemp=<全新临时目录> tests/test_pg_b2_3_4_closeout.py，退出 0，2 passed, 13 warnings in 55.08s。另以本机脚本监听同一恢复用例的数据库错误码，退出 0。日志为 .pytest-runs/codex_closeout_final.log、codex_closeout_sqlstate.log。恢复用例应用回读使用零写替身，指针阶段通过异常模拟中断，第三批恢复失败由测试注入。

核对 [Gemini 第 13 节](tier2_p0b_pg04_b2_3_4_report.md)及本机日志，首红 2 失败，定向 38 通过、1 个测试辅助线程问题，修后复跑 1 通过。定稿全量 630 通过、2 跳过、160 警告，1174.66 秒。未重复全量及未变动的 Compose 构建。按交付报告，外部 PG 地址及真实语义模型未配置。三份收尾文件 Ruff 通过，全仓仍为 14 E501、2 I001、1 F841。git diff --check 通过，初始化脚本属性 lf。0001、包版本文件、static 无改动。基线 main 与远端 b197e7b，验收前 47 项工作树变更。Docker 前后运行总数 15，按 smartpv 名称过滤的容器、卷、网络均为空。

**边界。** 未操作 Dify、真实业务数据、私有配置或桌面快捷方式。未验真机冷启动、真实模型和真实历史迁移。沿用收尾卡约定，人工改动内部日志、测试替身分支和多故障组合不作为本轮条件。
