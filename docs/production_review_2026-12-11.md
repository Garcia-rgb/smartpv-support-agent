# SmartPV 生产化评估与待办

| 项目 | 内容 |
|---|---|
| 评估对象 | `D:\agent1\projects\smartpv-support-agent`（`Garcia-rgb/smartpv-support-agent`, `main`） |
| 代码基线 | `a7bfcc1`（v1.18.0）+ **未提交工作区约 +2033/−275 行** |
| 评估日期 | 2026-12-11 |
| 评估目的 | ① 判断距"实际生产应用"还差什么 ② 核对技术栈与主流 Agent 工程的贴合度 ③ 界定求职/汇报口径 |
| 交给谁 | Codex（作为下一轮的输入，按第 4、6 节的条目执行） |

## 0. 先读这五条

1. **工作区有 2033 行未提交改动，这是当前第一风险。** 内容为今早的数采 E 隐私旁路修复、正式包门槛、`oam_pack` Skill 注册。
2. **项目定位是"单机 + AutoDL 个人云主机试点"，不是生产系统。** README 自己写了"本项目尚未完成企业服务器部署"。
3. **技术栈贴合"企业 LLM 应用 / RAG 应用工程师"，不贴合"前沿 Agent 框架 / 多智能体"。** 详见第 3 节。
4. **最大的架构短板不是功能，是"进程内状态"**：熔断、限流、检索缓存、备份循环都绑在单进程上，多 worker 即失效。
5. **本文件里的每条事实都标了核对状态**：✅ 表示评估时直接读到代码/配置；⚠️ 表示来自项目文档、未独立复核。动手前请自己再验一遍。

---

## 1. 当前工程状态

### 1.1 已经成立的部分（✅ 已核对）

| 维度 | 现状 |
|---|---|
| 代码规模 | `src/support_agent` 约 60 个模块；最大单文件 `services/oam_pack.py` 2819 行、`main.py` 1553 行、`static/index.html` 1746 行 |
| 测试 | 49 个测试文件、**362 个 `def test_` 函数**；`pyproject.toml` 覆盖率门限 `fail_under = 80` |
| CI | `.github/workflows/ci.yml` 四个 job：`lint`（ruff）、`test`（3.11/3.12/3.13 矩阵 + coverage + 验收脚本 + doctor）、`package`（构建 wheel 后干净环境冒烟）、`docker`（构建镜像并跑 `/health`） |
| 部署物 | `Dockerfile`、`docker-compose.yml`（PG + Redis + 持久化卷）、`scripts/serve_unprivileged.sh`（非 root、拒绝可写源码） |
| 可观测性 | `observability.py` 输出 `request_id` / `privacy_decision` / `knowledge_retrieval` / `model_attempt` / `model_fallback` / `tool_call` / `turn_outcome`，工具参数已脱敏 |
| 安全 | 提示词注入前置拦截、语料范围判据、工具白名单 + 参数校验、写操作四道闸（HMAC 签名 / 10 分钟有效期 / 归属 / `consumed_confirmation_tokens` 主键防重放）、PBKDF2-SHA256 600k、登录按来源限流 |
| 备份 | `services/automatic_backup.py` 有自动备份循环（进程内、5 分钟 tick、按 `automatic_backup_interval_hours` 判断到期、保留 N 份、只清理校验过的自动归档），但**仅在 SQLite 且开关打开时启动** |

### 1.2 未成立 / 未验证的部分（⚠️ 未独立复核）

| 项 | 说明 |
|---|---|
| 全量测试结果 | 文档记录"400 passed, 1 skipped"。评估会话中**无法复跑**：当前工作区 Windows 权限异常，pytest 临时目录创建被拒（详见第 7 节） |
| 真实部署 | 只有 AutoDL `/root` + `screen` + SSH 隧道 + 单 SQLite 的个人试点 |
| 现场联调 | 真机导入后的南向通讯、遥信极性、主站 AGC/AVC 遥调回执，均未验收 |
| 容量 | `scripts/pilot_load.js` 存在但**没有跑过的报告**；`synthetic_pilot.py` 只做了 20 请求冒烟 |
| 上游 CI | 未确认 GitHub Actions 最近一次运行状态 |

### 1.3 未提交工作区（✅ 已核对 `git diff --stat`）

```
src/support_agent/main.py                      +505 -
src/support_agent/services/oam_pack.py         +868 -
src/support_agent/services/agent.py            +164 -
tests/test_oam_pack.py                         +512 (新)
docs/codex_progress_2026-12-11.md              (未跟踪)
docs/oam_pack_skill_implementation_plan.md     (未跟踪)
src/support_agent/business_skills/oam_pack/    (未跟踪)
```

内容对应 `docs/oam_pack_skill_implementation_plan.md` 的 P0/P1：隐私旁路修复、正式包生成门槛、四种交付类型、Skill 注册。

---

## 2. 技术栈清单

| 层 | 技术 | 判断 |
|---|---|---|
| 前端 | 原生 HTML/CSS/JS，无框架无构建；`index.html` 单文件 1746 行 + 4 个工具 JS | 可维护性差，是长期债 |
| 后端 | Python 3.11+ / FastAPI / Pydantic v2 / Uvicorn / Starlette | 主流 |
| 数据 | SQLAlchemy 2 async；默认 SQLite，可选 PostgreSQL + pgvector（`Vector(512)` 列但**无 ANN 索引**） | 主流，但缺迁移工具 |
| 建表 | `db.py` 直接 `Base.metadata.create_all` | **无 Alembic**，结构变更靠手工 |
| 检索 | 自研混合打分：单字重叠 0.30 + 二元字组 0.35 + 向量余弦 0.35；700/100 切块；场景/机型/版本元数据加权 ±；IDF 依赖全语料词频 | 有实验支撑（切块对照实验），但**无 BM25 / 无 reranker / 无 ANN**，全量扫在 Python 里 |
| 向量 | 默认 hash 384 维；可选 ONNX 512 维本地语义模型（`[CLS]` 池化） | 离线零成本，选型诚实（换后端必须重建库） |
| 模型 | OpenAI 兼容接口；DeepSeek（公开路径）+ 本地 Qwen3-8B / vLLM（隐私路径）双路分流 | 项目真正的差异点 |
| Agent | **手写 Agent Loop**：最多 5 轮、工具白名单、同步工具 `to_thread` 后独立超时、7 种 `error_kind`、同参失败 2 次阻断 | 比套框架的实现更扎实 |
| 编排 | LangGraph：`graph.py` 71 行，1 个 `classify` 节点 + 5 个占位 `passthrough` 节点，条件边分流；**仅在未配置远程模型、走 `RuleBasedLocalModel` 时生效** | 名义 LangGraph，实际是演示/测试脚手架 |
| 工具协议 | MCP Server 72 行，只读工具；**无 MCP 客户端消费** | 有接口，无生态 |
| 评测 | 三层（检索 / 工具选择 / 最终回答），复用线上 `run_turn`；40 余条标注样本 + 7 条检索用例 | 结构对，样本小，未进门禁 |
| 工程 | pytest / Ruff（E,F,I,B,UP, line 100）/ hatchling / Docker Compose / GitHub Actions | 主流 |

---

## 3. 与主流 Agent 工程的贴合度

### 3.1 已经贴合的部分

- OpenAI 兼容接口 + tool calling，模型只"申请"、服务端"执行"的权限分离
- RAG 全链路：解析 → 切块 → 向量 → 混合打分 → 引用 → 多轮追问
- 人机确认（HITL）+ 幂等防重放，落在数据库约束而不是应用层判重
- 隐私分级路由（公开走远程、内部走本地），并处理分类失败时的保守回退
- 离线评测 + CI + 容器 + 非 root 运行
- MCP 服务端暴露只读工具

### 3.2 明确缺失的部分（按主流做法逐条对照）

| 缺口 | 事实（✅） | 影响 |
|---|---|---|
| **无流式输出** | 全项目 0 处 `StreamingResponse` / SSE；`llm.py` 无 `stream` 参数 | 首字延迟体验落后一代，是面试最容易被点到的"没做" |
| **无标准 trace 导出** | 无 OpenTelemetry SDK、无 Prometheus、无日志聚合；只有自研 `trace_event` 落文本日志 | trace 无法进 Jaeger/Langfuse，排障只能 grep |
| **无多 worker 共享状态** | 熔断、限流、检索缓存均为进程内；`production_pilot.md` 自己写了"状态与额度按进程计算" | 扩容即失效，是 P0 |
| **无上下文工程** | 无摘要记忆、无压缩、无历史裁剪策略、无 prompt 版本管理 | 长会话质量下降，prompt 改动无法回归 |
| **无 task-level 评测** | 评测是单轮 question→answer，不是多步任务成功率；无 LLM-as-judge | 无法回答"你的 Agent 完成率多少" |
| **无沙箱执行 / 代码工具** | 工具只有检索、计算器、设备查询、Modbus 解码、点表、改包 | 与编码 Agent / computer use 赛道无关 |
| **无多 Agent 编排** | 单 loop + 规则路由，无 planner/executor/reflection | 与多智能体赛道无关 |

### 3.3 分赛道打分（判断，非事实）

| 赛道 | 贴合度 | 理由 |
|---|---|---|
| 企业 LLM 应用 / RAG 应用工程师 | **85%** | 主流 JD 的词汇它几乎全覆盖，且有真实业务闭环 |
| Agent 平台 / 框架开发 | **55%** | 原理懂（手写 loop），但无编排层、无 MCP 客户端、无沙箱 |
| 前沿 Agent（编码 Agent / 多智能体 / computer use） | **30%** | 无流式、无沙箱、无记忆、无任务级评测 |

---

## 4. 生产化待办

> 每条给出：问题 → 位置 → 动作 → 验收标准。P0 不完成不应对外称"生产可用"。

### P0（阻断上线）

**P0-1 提交并锁定当前工作区**
- 问题：2033 行未提交，含隐私修复与生成门槛，丢失即返工。
- 动作：跑全量测试 → 更新 CHANGELOG → 拆成 2–3 个语义化 commit（隐私修复 / 生成门槛 / Skill 注册）→ 推送。
- 验收：`git status` 干净；`pytest -q` 全绿；CHANGELOG 有对应版本条目。

**P0-2 进程内状态外置**
- 问题：熔断、限流、检索缓存、备份循环、准入槽位（`OCR_MAX_IN_FLIGHT` 等）全部按进程计数。
- 位置：`services/cache.py`、`services/model_limits.py`、`services/admission.py`、`services/automatic_backup.py`。
- 动作：Redis 接管限流与缓存（`ResilientStore` 已具备降级路径）；熔断改共享计数或明确"仅单 worker 支持"并在启动时校验 worker 数；备份循环改为独立进程或外部 cron。
- 验收：起 2 个 worker，同一账号并发触发 > 阈值时全局 429 生效；Redis 挂掉后自动降级且 `/health.cache.degraded` 翻真。

**P0-3 数据库迁移**
- 问题：`create_all` 建表，加列/改类型在生产会静默失败（历史上已发生过一次 PG 旧列导致 500）。
- 动作：引入 Alembic，把现有 schema 固化为初始 revision，后续变更走 migration；启动脚本做 `alembic upgrade head`。
- 验收：空库 → `upgrade head` → 全量测试通过；旧库 → 迁移后数据不丢。

**P0-4 部署形态**
- 问题：AutoDL `/root` + `screen` + SSH 隧道，root 运行，单 SQLite。
- 动作：按 `docs/production_pilot.md` 落地 Compose（PG + Redis + HTTPS 反代）、非 root、状态目录外置、上传限制/超时对齐、密钥目录只读挂载。
- 验收：非 root 账号启动；服务账号无法写源码；外部 HTTPS 入口可用；重启后会话与资料仍在。

**P0-5 容量证据**
- 问题：`pilot_load.js` 存在但无报告。
- 动作：30 个测试账号跑 `smoke` → `steady` → `burst`，记录 P95、错误率、429/503 繁忙率、CPU/内存/DB 连接/Redis 状态。
- 验收：一份可复现的压测报告，写明瓶颈在哪一层（入口 / DeepSeek 限额 / Qwen 队列 / DB）。

### P1（上线前应有）

| 编号 | 问题 | 动作 | 验收 |
|---|---|---|---|
| P1-1 | 无流式 | 给 `/chat`、`/input` 加 SSE；模型层加 `stream=True` 分支；前端做增量渲染 | 首 token < 2s 可见；断流有明确终态 |
| P1-2 | 评测不成门禁 | `run_acceptance.py` 之外加检索/回答阈值，低于基线即 CI 失败 | 改坏检索逻辑能让 CI 变红 |
| P1-3 | 观测不出门 | 接 OpenTelemetry（GenAI 语义约定）或至少 JSON 日志 + 采集管道 | 任一轮请求可在 trace 系统里串起来 |
| P1-4 | 依赖安全 | 加 `pip-audit` 或 Dependabot；补 SAST | CI 出漏洞报告 |
| P1-5 | 工具结果未做内容隔离 | 工具返回文本按不可信输入处理（长度截断 + 分隔标记） | 文档里藏注入指令不能改变模型行为 |
| P1-6 | 前端单文件 | 至少拆模块 + 加构建，或迁移到轻框架 | 单文件 < 300 行 |
| P1-7 | 无 MFA / 无登录失败锁定 | 评估是否引入 TOTP 或企业 SSO | 按安全要求给出结论（可明确"不做"并记录理由） |

### P2（长期）

- 检索上 ANN：**前提是先把 df 落库**（`corpus_index()` 依赖全语料词频），否则接不了预筛。
- reranker（bge-reranker 之类）替代纯加权。
- 上下文工程：摘要记忆、历史压缩、prompt 版本化 + 回归。
- 多租户 / 组织架构 / SLA 与告警值班。
- `oam_pack.py` 2819 行拆分（编译 / 映射 / 归档 / 报告四块）。

---

## 5. 对外陈述边界（求职与汇报共用）

> 简历与面试中的说法必须能被代码和验证记录支撑。以下是评估中发现的**高风险表述**。

| 不要这样说 | 事实 | 建议表述 |
|---|---|---|
| "用 LangGraph 做了状态化工作流 / 有检查点恢复" | `graph.py` 71 行，1 个真节点 + 5 个占位；只在无远程模型时生效 | "熟悉 LangGraph 的 State/Node/条件边/checkpointer，在离线规则模型路径上做了路由图；线上的 Agent Loop 是手写的，因为需要精确控制工具白名单、超时和确认闸" |
| "400 个测试全过" | 362 个测试函数；本轮未复跑 | "362 个测试函数，覆盖率门限 80%，CI 跑三版本矩阵"——说之前先自己跑一遍 |
| "已部署生产 / 服务几百人" | AutoDL 个人试点，SSH 隧道，单 SQLite | "做了个人云主机试点，跑通了部署与冒烟；生产化还差 P0 那几项" |
| "做了多智能体 / Agent 编排" | 单 loop + 规则路由 | "单 Agent + 工具调用；多 Agent 是下一步" |
| "自研 RAG 检索引擎" | 混合打分 300 行，无 ANN 无 reranker | "实现了字符+二元字组+向量的混合检索，并用对照实验选定切块参数" |
| "熟悉多进程 / 高并发" | 状态全是进程内 | 不要说。说了必被追问 worker 与共享状态 |

**可以大胆讲的三个深水区**（有代码、有实验、有取舍）：

1. **语料范围判据**：为什么拒答不靠分数阈值（库内库外分布恒重叠，哈希与语义都试过），为什么误拦改成追问而不是拒答，为什么要给结构化锚点豁免。
2. **Agent Loop 的工具容错**：同步工具不丢线程则 `wait_for` 是假超时；同参失败两次即阻断是控成本不是补能力；7 种 `error_kind` 让审计可按类型统计。
3. **写操作四道闸**：验签必须排在判重之前（否则判重结果本身泄露"令牌存在过"）；防重放交给数据库主键冲突而不是"先查再写"。

---

## 6. 建议执行顺序

| 顺序 | 事项 | 时间盒 | 产出 |
|---|---|---|---|
| 1 | P0-1 提交工作区 | 0.5 天 | 干净分支 + CHANGELOG |
| 2 | 复跑全量测试并记录 | 0.5 天 | 测试报告（含通过/跳过/环境） |
| 3 | P1-1 流式 | 1–2 天 | 首 token 可见的聊天 |
| 4 | P1-2 评测门禁 | 0.5 天 | CI 会因质量回退变红 |
| 5 | P0-5 压测报告 | 0.5–1 天 | 一页容量结论 |
| 6 | P0-2 + P0-3（Redis 共享状态 + Alembic） | 2–3 天 | 可起多 worker |
| 7 | P0-4 部署形态 | 3–5 天 | 非 root + HTTPS + PG |
| 8 | P1-3 / P1-4 / P1-5 | 3 天 | 可观测、可审计、可扫描 |

> 前 5 项加起来约 3 天，产出的"可讲证据"比后面 3 周的运维改造对求职更有用。先做前 5 项。

---

## 7. 附录

### 7.1 复核命令

```powershell
cd D:\agent1\projects\smartpv-support-agent
.\.venv\Scripts\python.exe -m pytest -q
.\.venv\Scripts\ruff.exe check src tests
node --test tests/js/*.cjs
git status --short --branch
git diff --stat
```

### 7.2 评估环境的已知问题（不影响代码，影响复跑）

作业环境里工作区的 Windows 权限被改坏过：`D:\agent1` 根目录缺少当前用户的写 DAC 权限，`.pytest-runs/` 等下级目录出现"拒绝访问"。已修复根目录，但项目子目录仍无法创建文件，导致：

- `pytest` 的 `tmp_path` fixture 创建临时目录时报 `WinError 5`；
- 14 个依赖临时目录的用例在 setup 阶段 error，另有 5 个不依赖 tmp 的用例通过。

**这不是代码失败。** 复跑前请确认当前用户对项目目录有完整控制权，然后用上表命令在正常终端执行。

### 7.3 相关文档

- [README.md](../README.md)：能力边界与快速开始
- [docs/architecture.md](architecture.md)：模块、检索、评测、工具容错、四道闸
- [docs/state_graph.md](state_graph.md)：LangGraph 路由图与其生效条件
- [docs/production_pilot.md](production_pilot.md)：试点、凭据轮换、非 root、压测与恢复
- [docs/codex_progress_2026-12-11.md](codex_progress_2026-12-11.md)：上一轮进度同步
- [docs/oam_pack_skill_implementation_plan.md](oam_pack_skill_implementation_plan.md)：未完成工作的实施方案
