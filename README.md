# 光伏电站技术支持 Agent

[![version](https://img.shields.io/badge/version-1.20.0-blue)](CHANGELOG.md)
[![python](https://img.shields.io/badge/python-3.11%2B-3776ab)](pyproject.toml)
[![license](https://img.shields.io/badge/license-MIT-yellow)](LICENSE)

面向光伏服务人员的技术支持工具，集中处理 **现场问题排查、课程刷题讲解、点表制作和数采 E 配置包生成**。
支持文字输入、上传或粘贴截图与压缩包/Excel，并提供 admin / user 账号、逐文档资料授权、隐私分流和本机备份。

Windows 桌面客户端使用独立窗口，左侧历史对话、右侧聊天；管理功能在遮罩窗口内打开。新建会话立即保存到数据库。

当前主分支版本 **v1.20.0**，提供 Windows 本机桌面客户端、AutoDL 隐私分流与逐文档授权、对话式数采 E 配置改包、自动备份与恢复校验、离线回答验收和离线安装/升级/回退。适合小范围试用，回答质量与协议解析仍需结合实际资料和现场结果验收。部署步骤见 [本机运行与验收](docs/local_operations.md) 与 [生产试点手册](docs/production_pilot.md)。

### 本机桌面 PostgreSQL 切换（PG04-B2.5）

[隔离验收已通过](docs/tier2_p0b_pg04_b2_5_review_codex.md#b25-final)。未切换的桌面继续使用原 SQLite，日常双击快捷方式不会触发迁移。本机维护入口 `scripts/switch_local_desktop_pg.py` 默认执行只读预检。原 `scripts/switch_desktop_pg.py` 仍限隔离演练。

实际切换需人工确认停写与恢复点。切换后先核对数据和回退条件，再开放登录。已产生新写入或知识库变化时，保留 PG 与受管知识库，禁止手工删除指针或直接切回旧库。详见[操作说明与限制](docs/tier2_p0b_pg04_b2_5_report.md)。

### v1.20.0 PostgreSQL 隔离恢复演练

- **数据库检查**　发现额外唯一索引、唯一约束、意外的服务端默认值及部分索引时，拒绝不匹配的升级、纳管或启动。保留对象和差异类别，隐藏默认表达式及索引过滤条件原文。
- **测试诊断**　验证实际调用处的异常退出、非法 JSON 和合成敏感标记，不在失败报告中直接展开子进程输出。详见 [PG02 最终验收](docs/tier2_p0b_pg02_final_review_codex.md)。
- **隔离恢复**　运行 `python scripts/pg_restore_drill.py --json`，用一次性 PostgreSQL 16 容器验证合成数据恢复、应用回读、中途回滚及清理。见[运行条件](docs/deployment.md#隔离备份与恢复演练)和[独立验收](docs/tier2_p0b_pg03_review_codex.md)。未切换的桌面仍沿用原 SQLite 路径，[PG04-A 测试环境已验收](docs/tier2_p0b_pg04_a_review_codex.md)，[PG04-B2.2 隔离迁移与恢复已通过](docs/tier2_p0b_pg04_b2_2_review_codex.md)。
- **统一 PostgreSQL 入口（[隔离代码已验收](docs/tier2_p0b_pg04_b2_3_4_review_codex.md#closeout-final)，未切真实桌面）**　PostgreSQL 运行入口禁止隐式建表（须先显式运行 `python scripts/migrate.py`）；`docker-compose.yml` 已拆出独立一次性 `migrate` 服务，`api` 仅持非 DDL 运行角色 `agent_runtime`（存量 PG 卷可运行 `python scripts/ensure_runtime_role.py` 幂等补建，口令经环境变量 `POSTGRES_RUNTIME_PASSWORD` 传入），镜像已内置 `postgresql-client`（`pg_dump`/`pg_restore`）。隔离桌面切换 CLI `scripts/switch_desktop_pg.py` 须显式传入 `--verify-spec`（仅含口令环境变量名，禁止明文口令），全程持有 `instance.lock` 与 SQLite `BEGIN IMMEDIATE`（无法取锁一律拒）及发布窗口 PG 18 表固定顺序短事务 `SHARE` 锁，SQLite 源库只读连接使用 RFC 3986 URI 与物理文件身份核验，双向禁止源 KB 与受管目录重叠并拦截软链/Windows 目录联接，生成专属私有冻结 KB 副本 `kb_managed/kb-<token>`（含侧车 `.owner.json` 与日志绑定），切换备份先隔离为 `.backups/.pending/<operation_id>/` 候选经独立 `template0` 恢复与期望摘要核对后再通过三阶段状态机幂等晋升正式登记（收尾前禁启业务），通过回执集合唯一归因探针增量与零兜底严格 v2 证据绑定（启动、恢复与发布共用 `inspect_desktop_switch_state` 与 `validate_switch_record`）。实验脚本 `scripts/chunking_experiment.py` 已改为每组使用独立一次性 PG16 库，`scripts/ingest_smartpv.py --reset` 在 PostgreSQL 下须传 `--confirm-reset-kb-db <库名>`，整批冻结索引、分卷列表及全部字节并收尾复核防 TOCTOU，按严格 `corpus_id` 与 1-to-1 片段身份/受限范围原地更新并保留文档 ID、授权及历史引用片段 ID，禁止按文件名合并权限或删除未涉及文档。详见 [架构设计卡](docs/tier2_p0b_pg04_b2_3_4_design.md)、[第一轮返修卡](docs/tier2_p0b_pg04_b2_3_4_repair.md)、[第二轮联合返修卡](docs/tier2_p0b_pg04_b2_3_4_repair2.md) 与 [交付报告](docs/tier2_p0b_pg04_b2_3_4_report.md)。

### v1.19.0 引入的功能

- **对话与检索**　支持 SSE 流式回答、工具执行进度及数采 E 改包 ZIP 交付。新增可选 OpenTelemetry 追踪和本地 ONNX 精排。
- **任务评测**　分别评估检索、离线回答与应用端到端行为。12 项业务任务中 4 项已实现并通过，8 项待实现。T11 已拒绝十倍数值错误，异常单位后缀仍待修复。
- **数据库迁移**　Alembic 管理 18 张业务表。试点与生产启动只校验版本和结构。隔离 PostgreSQL 16 + pgvector 已验证空库升级、重复升级、受限角色读写及错误版本拦截。详见 [PG01 独立复验](docs/tier2_p0b_pg01_review_codex.md)。

本机默认仍为 SQLite。统一 PostgreSQL 是后续目标。此版本没有迁移历史数据，尚未验收生产恢复流程。旧库请先阅读[数据库部署边界](docs/deployment.md#数据库)。

图片可连续粘贴或多选上传，暂存预览后点击发送；最多6张，逐张本机识图整理后合并分析。发送失败保留草稿。

对话文字与新上传图片保存在服务端配置的数据库，重开页面或服务后自动恢复当前账号上次打开的对话。历史列表可加载更早记录；已明确新建的空白对话不会自动切回旧会话。

### 对话反馈与文件核对

- **连续对话**：直接在聊天里追问并反馈检查结果，结合当前会话上下文检索和回答；实际检查反馈与助手建议分别处理。回答下方可标记“有帮助 / 不准确”，反馈存入数据库供后续改进。
- **文件核对**：本机读取 CSV/XLSX（首行为表头，最多2000行/100列）；选择工作表、匹配字段、数值、单位和倍率，检查缺失、多余、重复、单位/倍率及数值差异。倍率按原始值乘倍率计算，不自动推测转换规则；公式须先粘贴为值。
- **点表检查**：生成前列出必填项、数据类型/寄存器宽度、地址重复与重叠、控制点等检查结果，阻止存在确定错误的点表导出。

目前不自动连接现场平台；文件来源和数据采集时间需手动填写。规则检查通过不等于现场验收通过。

## 参数配置

算法参数统一在 [config/agent.toml](config/agent.toml)，实验覆盖放在 `config/experiments/`；密钥和接口配置保留在本机 `.env`。支持参数校验、生效快照和旧配置迁移，详见 [参数管理与实验](docs/tuning.md)。修改后需重启；当前值为运行基线，不代表已验证的最优解。

## 主要功能

| 业务 | 当前支持 |
|---|---|
| 现场问题 | 从本机资料库检索依据，配置远程模型后整理回答；显示资料引用，支持追问和反馈 |
| 学习刷题 | 识别题干及选项，结合题库、检索资料和模型给出选项与解释；依据不足时提示核对 |
| 点表制作 | 选择南向或北向，上传 Excel / CSV 点表或设备协议 Word / 文字版 PDF，按固定模板提取字段，下载 Excel 核对版或校验后的 CSV |
| 数采 E 改包 | 直接在主聊天框上传 `OAM_backup_*.tar.gz` 底包、南向设备清单（文字/截图/Excel）、多厂家点表与北向调度点表，自动更新南/北向、合成公式及群调算法并生成下载包，支持同会话多轮微调 |
| 账号权限 | admin 管理账号与逐文档授权；user 使用业务功能、查看自己的会话和排查记录、修改密码 |
| 管理中心 | 运行概况、资料版本及分库/逐文档授权管理、启用/停用、操作记录、SQLite 备份下载 |

### 文字和图片使用同一个入口

输入文字，点击「上传图片」，或直接在输入框粘贴截图。图片先在本机 OCR 成文字，再按内容判断：

- 有明确题目和选项结构的内容进入刷题讲解。
- 客户聊天、告警和现场描述进入技术问答。
- 识别文字可核对、修改后重新提交。
- 现场截图会先提取故障描述和型号再检索，界面文字及铭牌规格作为辅助信息；原始输入保留。
- 工作记录中的无效尝试和未解决案例不作为已验证的处理办法，仍需核对资料适用性。

当前图片处理以文字识别为主，不能凭纯设备照片判断故障。分类和识别可能出错，需要核对识别结果。

### 点表需要现场核对

协议解析在本机进行，协议文件不送给 DeepSeek。支持 `.docx`、文字版 PDF 和部分旧 `.doc` 文件；扫描件需先做 OCR。不同协议版式可能需要人工补点。

生成前可修改点位及现场字段。南向地址与北向平台点号分别填写；地址基数、字序、倍率、控制值和设备信息需按现场协议核实。输出为 CSV，当前不在服务端保存生成文件。

### 数采 E 配置包生成

直接在主聊天框通过拖拽、粘贴或上传附件提交以下文件组合，无需切换独立页面：

- **基础底包**：从数采 E（SmartLogger E）导出的 `OAM_backup_*.tar.gz`。
- **南向设备清单**：支持文字描述、合同型号+数量清单、Excel（`.xlsx`/`.csv`）或设备表格截图（支持本机 RapidOCR 识别）；可选附带 SN/ESN。
- **厂家南向点表与北向调度点表**（可选）：支持华为、阳光、锦浪、品联、东芝等多厂家 `.xlsx` 点表与调度 `.xlsx`/`.csv` 点表；未上传南向型号表时自动匹配本地资料库中的已入库型号。

系统在本机以纯 Python 编译更新南向运行时 XML、设备列表归档、`YC_Synthetic.csv` / `YX_Synthetic.csv` 合成公式、北向 `sgcc.yaml` / `sgcc_trd.yaml` 以及群调群控 `algo_yaml`（`XN.yaml` / `XN-algo.yaml`），完整保留原包证书与软链接并执行全归档回读校验，生成后的 `OAM_backup_*.tar.gz` 下载卡片直接返回在聊天消息中。同一会话支持继续发文字增量微调（如修改特定设备地址或容量）。

**工程边界**：静态包回读校验确认压缩结构、证书软链、地址不重叠、公式语法及北向点数闭环，但不替代现场实机导入后的南向真实通讯、遥信极性与主站遥调回执联调（尤其是使用占位 SN/通讯地址先行出包时）。

## 数据与模型如何处理

**本机运行不等于所有数据都留在本机。** 数据库、资料原件、检索和 OCR 在本机；启用远程模型后，部分问答内容会发送到配置的模型服务。

| 内容 | 处理方式 |
|---|---|
| 账号、会话、反馈（另保留旧版服务记录） | 保存到配置的数据库；本机默认 SQLite |
| 导入资料 | 在本机切分、生成向量并检索；新上传原件保存到 `knowledge_base/` |
| 普通 / 隐私资料库与逐文档授权 | 支持库级分类及启用 `KNOWLEDGE_ACCESS_ENABLED` 后的逐文档账号授权；隐私路由启用时，内部资料仅由本地 Qwen 检索回答，未授权账号与撤权后均无法查看或复用 |
| 数采 E 改包文件 | `OAM_backup_*.tar.gz`、证书、私钥和编译后的运行时 XML 严格留在本机处理与保存；仅在需要结构化提取设备清单时，可能将设备文本/表头交由配置的模型解析 |
| 分流后的资料问答 | 将本次问题和命中片段交给远程模型整理，该路径不附带聊天历史 |
| 工具调用等其他模型路径 | 使用独立的 Agent 流程，可能携带近期会话上下文；不能把所有路径都视为无历史外发 |
| 题目截图 | 先本机 OCR，模型兜底可能发送识别出的题目、选项和资料片段 |
| 公开网页搜索 | 需另外配置搜索服务，只发送白名单产品和通用技术词；DeepSeek API 本身不自动联网搜索 |

新克隆项目的 `.env.example` **默认关闭远程模型**；未配置时使用本地规则和检索摘要，生成能力有限。启用远程服务前应确定资料使用范围。关闭远程调用可设置 `ALLOW_REMOTE_LLM=false`。

真实资料、模型密钥、数据库、日志和备份不随仓库分发。详细说明见 [资料分流说明](docs/privacy_routing.md)。

## Windows 本机快速开始

需要 Python 3.11 或更高版本。在项目目录中运行以下步骤；已有环境和 admin 账号可跳过对应初始化步骤。

### 1. 下载和安装

```powershell
git clone https://github.com/Garcia-rgb/smartpv-support-agent.git
cd smartpv-support-agent
python -m venv .venv
.\.venv\Scripts\python.exe -m pip install -e ".[quiz]"
Copy-Item .env.example .env
```

`quiz` 安装本机图片识别所需依赖。首次使用 OCR 时可能需要下载模型文件，请预留网络和磁盘空间。

### 2. 配置模型（可选）

编辑 `.env`，远程问答需要同时配置：

```dotenv
ALLOW_REMOTE_LLM=true
LLM_BASE_URL=https://api.deepseek.com
LLM_MODEL=<你的账号可用的模型名称>
LLM_API_KEY=<你的 API Key>
PRIVACY_ROUTING_ENABLED=true
```

模型名称以服务商及账号实际可用配置为准。不要将真实 Key 写入代码、README 或提交到 Git。

### 3. 创建管理员并启动

```powershell
.\.venv\Scripts\python.exe scripts/create_admin.py --generate
.\.venv\Scripts\python.exe scripts/start_desktop.py
```

记下首次显示的 admin 密码，登录后修改密码。已有 admin 时，创建脚本不会覆盖账号或密码。

默认地址为 **http://127.0.0.1:8000/**；端口被占用时，启动器会尝试其他端口，以窗口显示的地址为准。启动窗口需要保持运行；电脑关机或休眠时服务不可用。

### 4. 添加资料和用户

- admin 登录后，在「管理中心」导入资料，核对所属库、资料版本和启用状态。
- 在「管理用户」创建 user 账号，将一次性初始密码交给对应人员。
- 仓库不包含业务资料，需自行导入后才能验证检索和答题效果。

需要桌面启动入口时运行：

```powershell
.\.venv\Scripts\python.exe scripts/create_desktop_launcher.py
```

生成的 `.cmd` 绑定当前项目路径和 Python 环境；移动项目或更换环境后需要重新生成。当前启动器默认仅本机访问，不会自动向局域网开放。

## 技术栈

| 层次 | 技术 |
|---|---|
| 网页 | HTML / CSS / 原生 JavaScript，目前未使用 Vue 或 React |
| 后端 | Python、FastAPI、Pydantic、Uvicorn |
| 数据存储 | SQLAlchemy、Alembic 数据库迁移管理；本机 SQLite，可选 PostgreSQL / pgvector |
| 检索 | 字符及关键词打分、向量检索、可选本地 ONNX 精排与受控重搜、场景元数据与资料版本提示 |
| 本机推理 | 可选 ONNX Runtime 语义向量/精排；RapidOCR 图片文字识别 |
| 问答与流程 | OpenAI 兼容模型接口、SSE 流式输出、工具调用、LangGraph 状态流程、人工确认 |
| 运行保障 | 服务端会话和角色权限、审计、OpenTelemetry 追踪、轮转日志、缓存与限流；可选 Redis |
| 部署与验证 | Docker Compose、pytest、Ruff、三模式与 12 项多步任务离线评测门禁 |

默认 `hash` 向量用于轻量试用，不具备语义模型的理解能力。启用 ONNX 需安装 `semantic` 可选依赖并另行准备模型文件；切换向量后端后需重新构建对应语料向量，操作前先备份。

## 管理、备份与部署

本机默认持久化位置：

- `support_agent.db`：账号、会话、资料片段等数据库内容。
- `knowledge_base/`：资料原件及本机业务资料。
- `.backups/`：管理员创建的备份。
- `.logs/`：轮转运行日志。

admin 可在管理中心创建和下载 SQLite 在线快照与资料备份。恢复工具会验证校验值、恢复到新目录并撤销旧登录会话。备份含内部资料和账号密码哈希，应妥善保存。自动备份任务目前仅适用于 SQLite，具体启用状态取决于配置。

`/health` 查看服务状态，`/ready` 检查数据库就绪。Docker Compose 提供 PostgreSQL、Redis 和持久化目录配置，正式部署还需落实 HTTPS、独立密钥、备份策略及实际验收。本项目尚未完成企业服务器部署。

操作步骤见 [企业运行框架](docs/enterprise_framework.md) 和 [部署说明](docs/deployment.md)。

## 开发与检查

共享数据库业务测试已统一在临时隔离 PostgreSQL 16 + `pgvector` 容器上执行（见 `tests/conftest.py` 与 `tests/pg_test_support.py`），测试收集与导入阶段不读取本机 `.env` 或外部 `DATABASE_URL`。执行数据库测试需要本机 Docker 引擎与 `pgvector/pgvector:pg16` 镜像就绪，缺少 Docker 会明确失败而非静默回退 SQLite。纯单元测试在无 Docker 环境下仍可直接运行；验证 PG01、PG02 或 PG04-A 时也可定向运行对应测试文件。

```powershell
.\.venv\Scripts\python.exe -m pip install -e ".[dev,quiz]"
.\.venv\Scripts\smartpv-agent.exe doctor
.\.venv\Scripts\python.exe -m pytest -q
.\.venv\Scripts\ruff.exe check --no-cache .
.\.venv\Scripts\python.exe scripts/run_acceptance.py --task-eval tests/fixtures/tier2_task_eval.json --implemented-only-gate --min-task-success-rate 1
.\.venv\Scripts\python.exe scripts/migrate.py --help
```

历史性能、覆盖率和评测结果对应各自的测试环境与语料，不作为当前所有场景的准确率或响应时间保证。具体记录见 [更新日志](CHANGELOG.md) 和 [架构说明](docs/architecture.md)。

## 文档导航

- [更新日志](CHANGELOG.md)：版本与变更记录。
- [第二梯队实施计划](docs/tier2_implementation_v2.md)：第二梯队分阶段开发边界与验收目标。
- [评测体系与门禁说明](docs/tier2_evaluation.md)：三模式离线评测与 12 项多步任务评测口径。
- [B1-PG01 真实隔离 PostgreSQL 验证报告](docs/tier2_p0b_pg01_report.md)：PostgreSQL 16 + pgvector 空库迁移与最小权限启动验证记录。
- [多端与独立客户端规划](docs/remote_client_plan_2026-12-15.md)：账号级数据隔离、跨端同步与桌面端后续规划。
- [生产试点手册](docs/production_pilot.md)：AutoDL 试点部署（无卡/GPU）、凭据轮换、非 root 运行与负载验收。
- [企业运行框架](docs/enterprise_framework.md)：管理中心、备份恢复与本机运行。
- [后续建设计划](docs/enterprise_build_plan.md)：数据质量、业务验收及部署事项。
- [资料分流说明](docs/privacy_routing.md)：本机处理、模型外发和搜索范围。
- [架构说明](docs/architecture.md)：模块、检索及历史评测设计。
- [部署说明](docs/deployment.md)：运行配置与部署检查。
- [安全说明](SECURITY.md)：安全约束和注意事项。
- [API 示例](docs/api_examples.http)：开发联调请求。
- [MCP 接口](docs/mcp.md)：可选工具接口。

## 使用边界

项目用于辅助技术支持和学习。回答需要结合资料版本、设备型号及实际现场核实；点表需完成对点后再导入生产系统。设备档案目前属于项目内的业务框架，未自动连接企业真实系统；工单模块已取消，保留历史数据。

代码采用 [MIT 许可证](LICENSE)。外部协议、课程及公司资料的权利和使用范围由资料提供方确定，不随代码许可证转让。

### 模型侧迭代与评测

检索保留原问题的型号与厂家，同时补充故障术语；未知型号可召回通用核查资料，模型提示明确禁止据此认定专用参数适用。多轮候选去重排序后，最多选4个片段（单来源最多2个），总资料预算6000字符；引用对应实际选用资料。

运行 `python scripts/evaluate_retrieval.py --output 本地文档/检索评测.json` 使用当前资料库执行7条固定检索用例。脚本只读本机资料，不调用模型或联网。指标检查相关资料是否进入可用依据，不代表最终回答正确率；模型回答与现场效果需另外验收。

### 工程工具与业务 Skill

聊天支持本机Modbus报文解析与寄存器解码，提供明确参数表单；缺少字序或乘除含义时先确认。点表制作与现场排查各有项目内业务Skill，实际驱动上传校验流程及模型回答规范。工具不连接或控制设备。示例和限制见 [工程工具与业务Skill](docs/engineering_tools_and_skills.md)。

### 桌面客户端

安装 `pip install -e ".[desktop,quiz,semantic]"` 后运行 `python scripts/start_desktop.py`。Windows 使用 WebView2，需已安装其 Runtime；客户端复用当前版本的本机服务，否则启动可用端口，关闭窗口时停止自己启动的服务。运行 `scripts/setup_client.ps1` 可安装依赖并建立桌面入口。浏览器入口仍可用于兼容和调试。

平台问题允许提供标明为通用核查的只读排查建议，具体菜单、参数及故障结论仍须资料或现场验证。截图数值按空间行保留，列归属不明时不会猜测 PV 对应关系。
