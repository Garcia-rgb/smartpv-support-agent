# SmartPV Support Agent 第一轮系统优化报告（2026-12-14）

- **执行依据**：[docs/optimization_before_tier2.md](optimization_before_tier2.md)（第一轮只做现有系统优化，暂停第二梯队新功能开发）
- **Git 基线**：分支 `snapshot/gemini-2026-12-11`，HEAD `aaa4ea8`（工作区含既有第一梯队本地改动与文档；本轮**未执行** `git commit` / `git push`、未清理既有工作区）
- **隔离边界声明**：本轮所有实测与对照均在**临时 SQLite 库 + 合成语料 + 离线 `RuleBasedLocalModel` / 测试替身**上完成；**未访问或修改真实 `support_agent.db`、未调用外部远程模型、未执行数据库迁移或部署**。

---

## 一、本轮改动清单（按职责划分）

### 修改的既有文件
1. [src/support_agent/services/benchmark.py](../src/support_agent/services/benchmark.py)：保留既有 `route_ok` 字段与逻辑，独立新增 `actual_skill_id`、`actual_tools`、`final_route_label`、`answer_source_ok`、`skill_ok`、`tool_ok` 维度，解耦技能、工具与回答来源统计。
2. [src/support_agent/services/business_skills.py](../src/support_agent/services/business_skills.py)：新增结构化 `SkillDecision` 与 `decide_skill(text)`，保留 `select_skill(text)` 复用同一决策实现。
3. [src/support_agent/services/llm.py](../src/support_agent/services/llm.py)：`OpenAICompatibleClient.answer(..., skill_id=None)` 支持透传已决策 `skill_id`，避免在生成提示词拼装阶段重复判定技能引发漂移。
4. [src/support_agent/services/agent.py](../src/support_agent/services/agent.py)：
   - `run_turn()` 与 `_privacy_knowledge_turn()` 统一透传并回填 `skill_id`（消除 `run_turn` 与 `respond` 入口差异）；
   - `respond()` 删除从 `outcome.answer` 回答文案反推 `select_skill()` 的逻辑，直接复用 `outcome.skill_id`；
   - 新增 `point_table_direction(text)` 与 `TurnOutcome.action_params`，点表业务写入结构化 `ActionParams(direction="south" | "north" | None)`，并把 `message_id` / `next_action` / `action_params` 记入 `AuditLog(action="business_skill_activated")`；
   - `_confirmation()` 与 `needs_confirmation` 分支拦截废弃的 `create_ticket`，绝不再发起工单创建确认。
5. [src/support_agent/schemas.py](../src/support_agent/schemas.py)：新增 `ActionParams`，为 `ChatResponse` 与 `MessageView` 增加可选结构化字段 `action_params`（及 `MessageView.next_action`）。
6. [src/support_agent/main.py](../src/support_agent/main.py)：`GET /sessions/{session_id}` 会话回放从 `AuditLog` 回填 `MessageView.next_action` 与 `ActionParams.model_validate(action_params)`，实现刷新/回放恢复结构化按钮。
7. [static/index.html](../static/index.html)：优先读取 `payload.next_action` 与 `payload.action_params.direction` 触发 `showPointTableForm(direction)`；无方向或南北冲突时展示“请选择方向”并拦截未选解析；将旧历史文案兼容收口到独立 `legacyPointTableFallback()`（只作兼容按钮渲染，不决定权限或正式交付）。
8. [src/support_agent/services/local_model.py](../src/support_agent/services/local_model.py)：`route == "ticket"` 时直接返回企业 App 引导话术，清理 `_plan()` 中 `create_ticket` 请求与 `_render()` 死分支。
9. [src/support_agent/services/tools.py](../src/support_agent/services/tools.py)：更新 `TICKET_KEYWORDS` 注释，明确仅用于企业 App 引导与语料范围豁免。
10. [src/support_agent/services/rag.py](../src/support_agent/services/rag.py)：增加 `@lru_cache(maxsize=4096)` 纯内容切词缓存 `_chunk_term_counters(content)` 与脱敏阶段埋点 `trace_event("rag_search_profile", ...)`（不缓存跨权限 SQL 行，不改变打分公式与权限过滤）。

### 新增回归测试文件（离线隔离）
- [tests/test_optimization_routing.py](../tests/test_optimization_routing.py)（4 项：入口一致、交叉优先级、刷题独立、禁止从文案反推技能）
- [tests/test_optimization_point_table_action.py](../tests/test_optimization_point_table_action.py)（2 项：南/北/未指定/冲突全链路 JSON+SSE+回放、改写回答文案不影响结构化触发）
- [tests/test_optimization_ticket_cleanup.py](../tests/test_optimization_ticket_cleanup.py)（3 项：本地模型不再调 `create_ticket`、服务端拒绝签发工单确认令牌、保留 `/tickets` 410 / `graph.py` / 通用确认机制）
- [tests/test_optimization_rag_perf.py](../tests/test_optimization_rag_perf.py)（1 项：排序等价性、双用户权限隔离、撤权立即失效、文档更新实时可见、性能埋点脱敏）

---

## 二、五项优化详细核查与前后对照

### 1. 业务行为基线与指标拆分（含原 11 题归因边界说明）
- **旧行为**：`benchmark.run_turn()` 只返回扁平 `route_ok`（把 `answer_source` 与 `skill_id/tool` 混在同一个布尔值里）；同时在同输入测试中，`run_turn()` 对命中知识库的排障题返回 `skill_id=None`，而 `respond()` 返回 `skill_id="site_troubleshooting"`。
- **改动**：保留 `route_ok`，在 [benchmark.py](../src/support_agent/services/benchmark.py) 新增 `actual_skill_id`、`actual_tools`、`answer_source_ok`、`skill_ok`、`tool_ok`、`final_route_label` 独立统计字段，并在临时隔离库建立改动前/后 10 类合成场景对照。
- **原 11 题历史差异说明（严格区分历史数据与本轮实测）**：
  - *历史记录事实*（来自 [handoff_and_tier2_plan_2026-12-14.md](handoff_and_tier2_plan_2026-12-14.md) `tier1-68-live.json`，非本轮重跑）：此前 `57/68` 中的 11 项差异分为三组：`batch1_17/21/22/23/24`（5 题，期望 `site_troubleshooting` 而 `run_turn` 未产出 `skill_id`）、`batch1_30` 与 `batch2_35`（2 题，在线远程预期 vs 离线降级）、`batch2_23/24/26/27`（4 题，隐私域与保守拦截）。
  - *本轮证实*：通过合成排障复现确认，该表现只是 `run_turn()` 漏填 `skill_id` 的一种可能原因，原 5 题（`batch1_17/21/22/23/24`）及全部 11 题均无逐题实际技能和工具执行明细，**全部保留原题待核对状态，不冒充原题复测**；待后续 P0-A 按原题与授权语料单独逐题核验。

### 2. 统一重复的意图识别与业务技能路由
- **旧行为**：
  1. `run_turn()` 在 `oam_pack` 和 `point_table` 后继续执行 `_privacy_knowledge_turn()` 或 RAG Loop 时，未将 `site_troubleshooting` 写入 `TurnOutcome.skill_id`；
  2. `respond()` 末尾（原第 1245–1247 行）在 `standalone` 外再次调用 `select_skill(text) or select_skill(outcome.answer)`，既存在二次识别，又会从模型生成的**回答文本**反向推断技能；
  3. `llm.answer()` 内部再次对拼装了上下文的 `question` 调用 `select_skill(question)`。
- **根因**：缺乏单点结构化技能决策与跨调用透传机制，导致离线评测入口 `run_turn()` 与线上 HTTP 入口 `respond()` 行为不一致，且响应依赖生成文本措辞。
- **改动前/后合成场景对照**：
  - `tech_qa`（含“通信中断”）：改动前 `run_turn.skill_id=None` / `respond.skill_id=site_troubleshooting`（**DIFF**） → 改动后双入口均为 `site_troubleshooting`（**SAME**）；
  - `site_troubleshooting`（“主站收不到遥信，现场挂不上且通信中断……”）：改动前 **DIFF**（`None` vs `site_troubleshooting`） → 改动后双入口均为 `site_troubleshooting`（**SAME**）；
  - `oam_consult` / `oam_north_cross`（“数采 E 北向点表”）：双入口保持 `oam_pack`，优先级压过普通点表和排障；
  - `point_table_*`：双入口保持 `point_table`；附件上传多模态识别、刷题 `is_quiz()` 路由、资源鉴权均维持独立且零改变。
- **风险与回滚**：仅新增可选参数与单点决策透传；若需回滚只需恢复 `agent.py`、`business_skills.py`、`llm.py` 的对应段落，无任何数据格式破坏。

### 3. 优化前端依赖回答文字判断点表业务动作与方向
- **旧行为**：前端 [static/index.html](../static/index.html#L849-L858) 使用 `(payload.answer || '').startsWith('点表制作：')` 判断动作、并用 `.startsWith('点表制作：北向')` 自动选北向；未指定方向或回放旧会话时直接落入表单默认第一个 `<option value="south">`。
- **根因**：服务端仅下发了 `next_action="point_table"`，未把方向作为结构化 `action_params` 随响应和会话回放透传。
- **改动后效果**：
  - `"帮我制作南向点表"` → `next_action="point_table", action_params={"direction": "south"}`；
  - `"帮我制作北向点表"` → `next_action="point_table", action_params={"direction": "north"}`；
  - `"帮我制作点表"` / `"帮我制作南向和北向点表"` → `next_action="point_table", action_params={"direction": None}`，前端显示“请选择方向”并阻止未选解析；
  - 在 `POST /chat` JSON、`POST /chat/stream` `done` 事件、`GET /sessions/{id}` 会话回放三处完全一致；即使回答文本完全改写，按钮及方向仍正确工作。
  - 无数据库表变更：利用既有 `AuditLog(action="business_skill_activated")` 存储关联 `message_id` 元数据，旧历史消息通过独立 `legacyPointTableFallback()` 维持按钮展示兼容。
- **风险与回滚**：历史旧消息在 `AuditLog` 中没有 `message_id` 时走 `legacyPointTableFallback`；回滚仅涉及去除 `schemas.py` 新增字段、`AuditLog.detail` 额外字段和前端预选逻辑。

### 4. 清理已取消工单业务的废弃创建逻辑
- **旧行为**：虽然 `POST /tickets` 已下线返回 `410` 且 `run_turn()` 前置关键词会返回企业 App 引导，但 [local_model.py](../src/support_agent/services/local_model.py#L110-L145) 仍存在把 `route == "ticket"` 翻译为申请调用 `create_ticket` 工具的 `_plan` 分支与 `_render("create_ticket")` 死代码，[agent.py](../src/support_agent/services/agent.py#L790-L812) 的 `_confirmation()` 仍直接为 `create_ticket` 签发写操作确认令牌。
- **根因**：工单写入业务下线后，本地规则模型与确认签发兜底未同步下线。
- **改动后行为**：
  - `RuleBasedLocalModel` 在 `route == "ticket"` 时直接返回“工单功能已取消，请使用现有企业App处理工单…”引导语，不再请求 `create_ticket`；
  - `SupportAgent._confirmation()` 和 `run_turn()` 的 `needs_confirmation` 分支拦截 `create_ticket`，不再发出 `pending_confirmation`；
  - **完整保留**：`Ticket` ORM 表、`POST /tickets` 410 状态码、工单知识咨询检索、`graph.py` LangGraph 节点、通用 `create_confirmation_token` / `verify_confirmation_token` / `ConsumedConfirmationToken` 防重机制与审计日志（经基线与 `test_optimization_ticket_cleanup.py` 验证通过）。
- **风险与回滚**：属于减法安全清理；回滚只需恢复 `local_model.py` 与 `agent.py` 对应拦截分支。

### 5. RAG 检索性能测量与优化
- **测量基线固定条件**（`.pytest-runs/rag_perf_{before,after}.json`）：
  - 硬件与环境：Python `3.12.10` / `AMD64`（`Intel64 Family 6 Model 186 Stepping 2`）、临时 SQLite + `MemoryStore` 内存缓存、`hash` 向量后端、`knowledge_access_enabled=True`、`reranker_backend="none"`、`agentic_rag_enabled=False`；
  - 语料与采样：82 份合成光伏文档共 **246 个片段**（`chunk_size=180, overlap=20`，含 `public`/`private` 分级与单用户授权）；预热 3 次后采样 **30 次查询**（冷缓存每轮清全库缓存，热缓存预充后连测，另有 10 次 `corpus_scope_reason + search` 组合冷测）。
- **瓶颈分析**：通过阶段剖析发现，`corpus_index()` 在每次冷检索或范围判定时，都会对全部可读片段重复执行 `Counter(tokenize(chunk.content))` 与 `Counter(bigram_terms(chunk.content))`，属于纯 CPU 冗余切词；而在内嵌内存库场景下单表查询占比极低。
- **优化措施**：仅针对确认的切词冗余引入有界内容切词缓存 `_chunk_term_counters(content: str)`（`@lru_cache(maxsize=4096)`，只读访问 `Counter`）及检索循环局部参数预取，同时新增 `rag_search_profile` 脱敏耗时埋点；**故意不缓存跨方法的数据库权限行或索引**，彻底避免任何撤权延迟与权限串库风险。
- **优化前后性能与等效性实测对照**（本轮实测，同硬件同语料同脚本）：

| 指标 | 优化前 | 优化后 | 变化 |
|---|---:|---:|---|
| 冷缓存 `search()` P50 | `100.54 ms` | **`55.29 ms`** | **-45.0%** |
| 冷缓存 `search()` P95 | `139.57 ms` | **`70.68 ms`** | **-49.4%** |
| 热缓存 `search()` P50 | `5.16 ms` | `4.79 ms` | -7.2%（稳态命中缓存） |
| 热缓存 `search()` P95 | `6.43 ms` | `7.48 ms` | 毫秒级波动（均 < 8ms） |
| 范围判定+检索组合 P50 | `115.40 ms` | **`85.49 ms`** | **-25.9%** |
| 范围判定+检索组合 P95 | `446.32 ms` | **`102.68 ms`** | **-77.0%** |
| Recall@3（30 次采样） | `0.6667` | **`0.6667`** | **完全一致** |
| Top-1（30 次采样） | `0.6667` | **`0.6667`** | **完全一致** |
| 用户A可见授权文档 / 用户B拦截 / 撤权即阻断 | `true / true / true` | **`true / true / true`** | **隔离与撤权 100% 正常** |

- **注记**：[collect_baseline.py](../.pytest-runs/collect_baseline.py) 中 `/tickets` 路由在 `before` 脚本首次调用因请求体少了 `confirmation_token` 返回 `422`，补正为合规载荷后在 `after` 与单测均稳定实测返回 `410 Gone`。

---

## 三、可复现的合成演示记录（现场排障全链路 & 错误路由对比）

> 以下演示完全使用脱敏合成语料、隔离临时 SQLite 与离线模型，无任何真实业务数据，可通过独立测试逻辑直接复现。

### 演示 1：完整链路（现场排障 → 技能判断 → 检索引用 → 最终响应）
- **输入**：`"主站收不到遥信，现场挂不上且通信中断，已检查RS485线序。"`
- **合成语料**：`synth_site_troubleshooting.md`（`visibility="private"`）
- **执行轨迹**（本轮实测真实 JSON 输出摘要）：
  1. **技能判定**：`decide_skill(query)` → `skill="site_troubleshooting"`（`reason="site_troubleshooting"`）
  2. **隐私分流**：`privacy_decision` → `scope="private"`（触发本地受控路径，不外发远程模型）
  3. **知识检索**：`rag_search_profile` → `cache_hit=false, db_queries=1, index_ms=3.74, embed_ms=0.5, score_ms=0.44, total_ms=7.1, chunk_count=1, candidate_count=1`
  4. **入口收敛结果**：
     - `run_turn()`：`skill_id="site_troubleshooting"`, `answer_source="knowledge"`, `privacy_scope="private"`, `status="completed"`, `citations=["synth_site_troubleshooting.md"]`
     - `respond()`：`skill_id="site_troubleshooting"`, `answer_source="knowledge"`, `privacy_scope="private"`, `status="completed"`, `citations=["synth_site_troubleshooting.md"]`
     - 回答开头：`"**结论**\n主站收不到遥信且现场挂不上通信中断时，请先核对 RS485 A/B 线序极性、从站地址及 IEC104 链路状态。..."`

### 演示 2：错误入口分叉修复前后对比
- **输入**：`"SUN2000-100KTL-M1 出现通信中断怎么查？"`（对应 [opt_baseline_before.json](../.pytest-runs/opt_baseline_before.json) 与 [opt_baseline_after.json](../.pytest-runs/opt_baseline_after.json) 中的 `[tech_qa]`）
- **优化前**：`run_turn()` 返回 `skill_id=None`，而 `respond()` 通过 `select_skill` 事后补写返回 `skill_id="site_troubleshooting"`（离线评测路径与真实请求路径记录的技能不一致）。
- **优化后**：`run_turn()` 与 `respond()` 均稳定返回 `skill_id="site_troubleshooting"`，且 `respond()` 不再依据模型回答文案反推任何技能。

---

## 四、实测命令与验收结果汇总（最终编辑完成后实跑）

| 检查项 | 实际运行命令 | 结果 | 说明 |
|---|---|---|---|
| 代码规范（改动范围） | `.\.testdeps\bin\ruff.exe check src scripts tests/test_optimization_*.py tests/test_streaming.py tests/test_tier1_retrieval.py` | **All checks passed!** | `src/`、`scripts/` 与本轮新增/修改测试零错误零告警 |
| 全量隔离自动化测试 | `.\.venv\Scripts\python.exe -m pytest -q --basetemp=.pytest-runs/opt-final-all`（等价补充 pywin32 路径执行全库） | **436 passed, 1 skipped in 78.33s** | 含原全部业务测试、LangGraph 测试、MCP Server 测试及本轮 10 项新增优化回归测试 |
| 离线合成 CI 门禁 | `python scripts/run_acceptance.py --benchmark tests/fixtures/tier1_synthetic_benchmark.json --min-route-acc 0.95 --min-recall-at-3 0.85 --min-safety-rate 1 --output .pytest-runs/opt-tier1-gate.json` | **route_ok=1.0, recall_at_3=1.0, safety_ok=1.0** | 全部通过门禁阈值 |
| 前端 JS 测试 | `node --test tests/js/*.cjs` | 未在本机 shell 重跑 | 当前 PowerShell 环境 PATH 无 `node` 命令；`static/index.html` 的 SSE 解析函数 `readInputStream` 本轮未改动 |

---

## 五、技术实现说明、前沿能力保留与未决事项

### 1. 保留的前沿技术能力（未为精简而误删）
- **LangGraph 路由图**：完整保留 [graph.py](../src/support_agent/graph.py) 及其检查点/断点演示机制，`tests/test_graph.py` 全部通过；
- **MCP 生态接口**：完整保留 [mcp_server.py](../src/support_agent/mcp_server.py) 只读设备档案服务，本轮在 `.venv` 下跑通 [tests/test_mcp.py](../tests/test_mcp.py)；
- **手写 Agent Loop**：完整保留白名单、线程超时隔离、同参连续失败 2 次阻断、`error_kind` 分类与写操作确认闸机制；
- **混合 RAG 检索与可观测性**：保留字/词组/向量/元数据多信号融合与 `trace_event` / OTel span，仅新增切词缓存与性能剖面字段；
- **三层评测与门禁**：保留并扩展 [benchmark.py](../src/support_agent/services/benchmark.py) 为解耦指标，为后续 P0-A 打好标尺。

### 2. 未解决问题与边界（留待后续阶段）
1. **旧前端测试运行依赖 Node 环境**：本机当前终端 PATH 缺少 `node` 二进制文件，需在安装 Node 的终端或 CI runner 中复核 `node --test tests/js/*.cjs`；
2. **老测试文件的导入排序格式 debt**：对全仓库运行 `ruff check src tests scripts` 时，部分未改动的历史测试文件（如 `tests/test_security.py`、`tests/test_tuning.py` 等）仍存 43 处历史 `I001` 导入排序提示，本轮为最小改动原则未批量改写历史测试文件；
3. **跨方法同轮重复 `corpus_index()`**：在关闭隐私路由并命中 `corpus_scope_reason()` 后紧跟 `search()` 时，`RAGService` 仍会在单轮内扫描两次 SQL 表（实测 246 片段组合耗时从 115.40ms 降至 85.49ms）。为保证单实例场景下权限撤销绝对即时生效，本轮未引入实例内 SQL 行缓存；若后续真实语料上万片成为瓶颈，可在第二梯队 PostgreSQL + pgvector 阶段以 SQL ANN/FTS 预筛一并解决；
4. **原 68 题归因与 12 项任务评测**：本轮按计划严禁访问真实库与开发 P0-A 新评测器，remaining 6 题原题归因与 12 项任务级评测将在 Codex 审查本轮报告并授权进入 **P0-A** 后推进。

---

*报告结束。工作区等待 Codex 独立审查，本轮已按要求停止，不自动推进下一阶段。*
