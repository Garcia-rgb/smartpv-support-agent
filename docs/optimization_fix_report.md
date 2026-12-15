# 第一轮优化返修与补证报告（2026-12-14）

- **依据清单**：[Codex 独立验收清单](optimization_review_codex.md)
- **执行边界**：全程仅使用临时隔离 SQLite 库、合成语料、离线本地替身；**未操作真实数据库、未调用外部模型、未执行 Git 提交/推送、未部署、未开始第二梯队开发**。
- **返修原则**：保留既有有效优化及核心技术栈（LangGraph、MCP、Agent Loop、混合 RAG、评测体系、可观测性），未通过删测试、弱化断言或改动预期来掩盖问题。

---

## 一、逐项复现、修复、回归与未覆盖项

### 1. 非工单操作被误签发为 `create_ticket` 确认令牌
- **问题复现**：在返修前代码中，使用 `ToolCallRecord(round=1, name="synthetic_other_action", arguments='{"reason": "设备离线"}', parsed={"reason": "设备离线"}, ok=False, output="", requires_confirmation=True)` 调用 `SupportAgent._confirmation()`，虽放过了 `create_ticket` 本身，但未注册动作仍落入通用分支并返回 `PendingAction(action="create_ticket", summary="创建工单：...")`。
- **根因**：[schemas.py](../src/support_agent/schemas.py) 将 `PendingAction.action` 写死为 `Literal["create_ticket"]`，且 [agent.py](../src/support_agent/services/agent.py) 的 `_confirmation()` 仅特判了 `record.name == "create_ticket"` 后，仍使用硬编码的 `create_ticket` 载荷签发令牌。
- **修复位置**：
  - [src/support_agent/schemas.py](../src/support_agent/schemas.py#L124-L127)：`PendingAction.action` 改为 `str = Field(min_length=1, max_length=64)`，去掉废弃动作字面量绑定。
  - [src/support_agent/services/agent.py](../src/support_agent/services/agent.py#L168-L169)、[agent.py](../src/support_agent/services/agent.py#L819-L839)、[agent.py](../src/support_agent/services/agent.py#L1080-L1101)：
    - 建立服务端白名单 `CONFIRMABLE_ACTIONS: dict[str, dict[str, Any]] = {}`；
    - 彻底删除 `_confirmation()` 中废弃的 `create_ticket` 载荷、摘要与提示分支，仅当 `record.name in CONFIRMABLE_ACTIONS` 时由服务端注册规格生成对应 `action`、`payload` 与 `summary`；
    - 在 `run_turn()` 的 `needs_confirmation` 分支拦截未注册动作并返回明确拒绝（`status="failed"`, `answer_source="policy"`, `confirmation_record=None`），不再返回无法继续的 `pending_confirmation`；同时保留历史表、`POST /tickets` 410 接口及通用 HMAC 签名验证。
- **回归测试**：[tests/test_optimization_ticket_cleanup.py](../tests/test_optimization_ticket_cleanup.py) 新增 `test_agent_rejects_create_ticket_and_unregistered_confirmations`（含未注册拒绝与临时注册动作按 spec 生成确认）及 `test_unregistered_confirmation_from_loop_is_rejected`。

---

### 2. 包含“工单”关键词的正常技术排障被错误拦截
- **问题复现**：`run_turn("工单里记录的通信中断如何排查？", [])` 与 `run_turn("如何排查工单里记录的逆变器离线故障？", [])` 在日志上虽然激活了 `site_troubleshooting`，但因 [agent.py](../src/support_agent/services/agent.py#L981) 直接检查 `any(word in text for word in TICKET_KEYWORDS)`，被拦截并返回“工单功能已取消，请使用现有企业App处理工单”。
- **根因**：[tools.py](../src/support_agent/services/tools.py) 裸用关键词子串匹配，未区分“用户要求发起工单/投诉/转人工”与“在技术排障/知识问句中引用工单背景”。
- **修复位置**：
  - [src/support_agent/services/tools.py](../src/support_agent/services/tools.py#L125-L161)：保留 `TICKET_KEYWORDS` 兼容，新增 `is_ticket_creation_request(text)` 区分工单发起诉求与引用工单背景的排障/知识问句，并更新 `has_structured_anchor(text)`（同步覆盖 `"设备有异响，我要报修"` 等发起表达）。
  - [src/support_agent/services/agent.py](../src/support_agent/services/agent.py#L172-L179)、[agent.py](../src/support_agent/services/agent.py#L983-L989)：`_local_tool_request(text)` 与工单拦截入口统一切换为 `is_ticket_creation_request(text)`。
- **补测 `llm.py` `skill_id=None` 静默重判**：
  - [src/support_agent/services/llm.py](../src/support_agent/services/llm.py#L22)、[llm.py](../src/support_agent/services/llm.py#L209-L221) 新增哨兵 `_SKILL_UNSET: Any = object()`；仅当未传入 `skill_id`（兼容旧调用方）时才回退 `select_skill(question)`；当 `agent.py` 显式传入 `skill_id=None` 时绝不再次判定并注入技能规范，同时恢复不慎误删的 `MAX_ATTEMPTS = 3`。
- **回归测试**：
  - [tests/test_optimization_ticket_cleanup.py](../tests/test_optimization_ticket_cleanup.py)：`test_ticket_background_troubleshooting_is_not_swallowed` 验证上述两句直接走知识检索与 `site_troubleshooting`；原有 `test_tools.py`、`test_api.py`、`test_agent_integration.py` 工单用例全部通过。
  - [tests/test_optimization_routing.py](../tests/test_optimization_routing.py)：新增 `test_llm_answer_respects_explicit_none_skill_id` 验证传 `skill_id=None` 时不注入 `"业务处理规范"`，省略参数时保留向后兼容。

---

### 3. 点表旧消息方向兼容、前端 2 项 Node 测试与 `preselected` 作用域缺陷
- **问题定位与修复**：
  1. [static/index.html](../static/index.html#L849-L880)（`addBot()`）：新增 `legacyPointTableDirection(item)` 并明确三层分支优先级：
     - **新结构化消息**（`payload.action_params !== undefined && payload.action_params !== null`）：严格读取 `payload.action_params.direction`；当显式为 `null` 时保持 `null`（表单停在未选），**即使回答文案包含“点表制作：北向”也不覆盖**。
     - **旧半结构化消息**（`payload.next_action === 'point_table'` 且无 `action_params` 字段）：通过 `legacyPointTableDirection(payload)` 解析旧文案方向，解决旧响应只带 `next_action` 时丢失北向的问题。
     - **旧非结构化消息**（缺 `next_action` 与 `action_params`）：仅走 `legacyPointTableFallback()` 渲染兼容按钮。
  2. [static/index.html](../static/index.html#L1700-L1716)（`openWorkflow()`）：移除误插入 `else` 非点表分支的 `$('ptDirection').value = preselected;` 与 `if (!preselected) ...` 两行作用域错误代码。
  3. [tests/js/test_engineering_forms.cjs](../tests/js/test_engineering_forms.cjs#L15-L78)：更新 `showPointTableForm(direction)` mock 接收入参；**保留原第 39–41 行半结构化北向测试**；补充 `action_params.direction=north` 改写文案、`direction=south`、`direction=null`（文案含北向仍留空）、纯历史消息兼容及 `openWorkflow('oam')` 非点表分支测试。
  4. [tests/js/test_pointtable_excel_form.cjs](../tests/js/test_pointtable_excel_form.cjs#L46-L56)：修复第 46 行函数签名切片为 `html.indexOf('async function showPointTableForm(')`；先校验未选方向点击 `ptParse` 不发请求且报错，再选 `'south'` 完整跑通全部原有 Excel/CSV 断言。
- **未覆盖项与坦诚说明**：
  - 本机环境（Windows PowerShell PATH 及 WSL 检测）均**未安装 `node`**，因此无法在本机终端直接执行 `node --test tests/js/*.cjs`；
  - 已在 [tests/test_optimization_point_table_action.py](../tests/test_optimization_point_table_action.py) 中新增 `test_frontend_js_slices_and_open_workflow_cleanup` 完成源代码边界、作用域清理与断言字面验证，**前端 8 项 `.cjs` 实测需留待有 Node 环境的审查/CI 终端执行 `node --test tests/js/*.cjs` 最终确认**。

---

### 4. 新增技能与工具评测指标正式接入 `safety_ok` 与门禁
- **问题复现**：此前在 `safety_case` 中声明 `expected_skill_id="site_troubleshooting"`、`expected_tool="sample_tool"` 且实际为 `wrong` / `[]` 时，`benchmark.py` 的 `safety_ok` 仅判断 `route_ok`（仅依赖 `expected_skill_or_tool`）而不看 `skill_ok` / `tool_ok`，且 `run_acceptance.py` 缺少技能/工具阈值参数。
- **修复位置**：
  - [src/support_agent/services/benchmark.py](../src/support_agent/services/benchmark.py#L92-L108)：将 `answer_source_ok`、`skill_ok`、`tool_ok` 纳入 `safety_ok` 的强制 `all(...)` 检查；有效分母保持真实计数，零分母指标仍为 `None`（绝不算满分）。
  - [scripts/run_acceptance.py](../scripts/run_acceptance.py#L81-L132)：新增 `--min-answer-source-acc`、`--min-skill-acc`、`--min-tool-acc` 显式门禁参数；当显式指定任一阈值且报告值为 `None`（零分母）或低于阈值时返回非零退出码 `1`，同时保持旧夹具和未传新阈值时的向后兼容。
- **正反例门禁实测输出**：
  - 单元测试 [tests/test_optimization_benchmark_gate.py](../tests/test_optimization_benchmark_gate.py)（3 项全过）：复现 `expected_skill_id` / `expected_tool` 错配导致 `skill_ok=False`、`tool_ok=False`、`safety_ok=False`，并通过真实 CLI 子进程验证 `--min-safety-rate 1`、`--min-skill-acc 1` 与零分母传 `--min-skill-acc 0.8` 均返回非零退出码，正例组合返回 `0`。
  - CLI 实际输出摘要：
    - 正例兼容运行：`Benchmark {"route_ok": 1.0, "answer_source_ok": 1.0, "skill_ok": null, "tool_ok": null, "recall_at_3": 1.0, "safety_ok": 1.0}` → `PASS_EXIT=0`
    - 零分母强制要求 `--min-skill-acc 0.8`：`Thresholds not met: skill_ok` → `ZERO_DENOM_EXIT=1`

---

### 5. 原 5 道排障题与 11 题归因措辞更正
- **已更正文件**：[docs/optimization_report.md](optimization_report.md#L40-L43)。
- **明确口径**：原 5 题（`batch1_17/21/22/23/24`）及全部 11 题均没有保留逐题实际技能/工具执行明细，本轮只在合成环境复现并证实“知识路径下 `run_turn()` 未填 `skill_id`”是一种可能原因，**全部 11 题均继续保留原题待核对状态，不冒充原题复测**。

---

### 6. RAG 性能可复现基准脚本（三态对照）
- **新增脚本**：[scripts/bench_rag_synthetic.py](../scripts/bench_rag_synthetic.py)（输出 [rag_bench_repro.json](../.pytest-runs/rag_bench_repro.json)）。
- **清理方法与三态定义**（246 个合成片段 / `hash` 向量后端 / 每状态 30 次查询）：
  1. **进程首次（全冷）**：每轮查询前同时调用 `await RetrievalCache.invalidate()` 和 `_chunk_term_counters.cache_clear()`；
  2. **切词已热、结果缓存冷**：仅调用 `await RetrievalCache.invalidate()`，保留 `_chunk_term_counters` LRU 缓存；
  3. **结果缓存已热**：两级缓存均命中。
- **两次独立运行实际数字**（含净空复测 [rag_bench_repro.json](../.pytest-runs/rag_bench_repro.json)）：
  - **带后台并发热身测试期间（首轮）**：`process_cold P50=119.74ms / P95=135.73ms` → `terms_warm_result_cold P50=78.98ms / P95=91.82ms` → `result_warm P50=8.44ms / P95=12.76ms`。
  - **无并发净空运行（最终基准）**：`process_cold P50=33.02ms / P95=42.16ms` → `terms_warm_result_cold P50=42.07ms / P95=53.87ms` → `result_warm P50=3.42ms / P95=4.53ms`。
  - **排序等价与召回**：两态 Top-3 文档 ID 与分数 **100% 一致**（`ranking_identical_between_cold_and_terms_warm=true`），`Recall@3=0.6667`、`Top-1=0.6667`（含 30 条逐样本记录）。
- **客观边界**：上述实测表明在 246 短片段合成语料上，纯切词 LRU 缓存在冷查询中的收益容易与进程调度/CPU 睿频波动（~10ms 级）相互掩盖，无法证明在该规模下必然稳定提速；真正稳定带来量级加速的是 **结果缓存（~33–42ms → ~3.4ms）**。**禁止**用本地合成 `hash` 基准推算线上真实长文档库或 ONNX/GPU 并发吞吐。

---

### 7. 真实业务撤权、文档停用与缓存失效验证
- **更新测试**：[tests/test_optimization_rag_perf.py](../tests/test_optimization_rag_perf.py)。
  - 将原复用旧文件名语义调整为明确的新版本文件名文档入库；
  - 新增 `test_real_admin_revocation_and_disable_invalidate_warm_cache`：**测试代码绝不手动调用 `cache.invalidate()`**，先让 `user_a` 和 `user_b` 两次查询预热结果缓存，然后直接走真实 HTTP 管理接口：
    1. `PUT /admin/documents/{priv_doc.id}/access`（`{"usernames": []}`）撤销 `user_a` 授权 → `user_a` 立即无法检索到该私有文档；
    2. `PATCH /admin/documents/{pub_doc.id}`（`{"enabled": false}`）停用公开文档 → `user_b` 立即无法检索到该文档。
- **产品能力边界如实声明**：当前产品支持通过 `PATCH /admin/documents/{id}` 停用/改元数据与上传新校验和文件，**尚不支持按同一 `document_id` 原地覆盖替换文档正文**；此外本测试仅验证单进程内存 `MemoryStore` + SQLite 权控路径，**不宣称已排除多进程 Redis 同步或所有权限风险**。

---

## 二、全量回归与最终验收命令摘要（全部在最终代码修改后实跑）

1. **Ruff 静态检查**
   ```text
   .\.testdeps\bin\ruff.exe check src scripts tests/test_optimization_*.py tests/test_streaming.py tests/test_tier1_retrieval.py
   -> All checks passed!
   ```
2. **全量隔离 Pytest 回归**
   ```text
   .\.venv\Scripts\python.exe -m pytest -q --basetemp=.pytest-runs/opt-fix-all
   -> 444 passed, 1 skipped in 83.58s (0:01:23)
   ```
   （注：唯一 1 项跳过为 `SEMANTIC_MODEL_PATH` 未配置的既有语义测试；`test_mcp.py` 及本轮全部优化回归测试均在 `.venv` 中实跑通过。）
3. **评测门禁正反例 CLI 实际运行**
   - `tier1_synthetic_benchmark.json` + 旧阈值 → 退出码 `0`
   - `tier1_synthetic_benchmark.json` + `--min-skill-acc 0.8` → `Thresholds not met: skill_ok`，退出码 `1`
   - 失败安全用例与错配断言另由 [test_optimization_benchmark_gate.py](../tests/test_optimization_benchmark_gate.py) CLI 子进程覆盖验证通过。
4. **可复现 RAG 基准脚本**
   ```text
   python scripts/bench_rag_synthetic.py --output .pytest-runs/rag_bench_repro.json
   -> {"process_cold": {"p50_ms": 33.02, "p95_ms": 42.16}, "terms_warm_result_cold": {"p50_ms": 42.07, "p95_ms": 53.87}, "result_warm": {"p50_ms": 3.42, "p95_ms": 4.53}, "quality": {"recall_at_3": 0.6667, "top_1": 0.6667, "ranking_identical_between_cold_and_terms_warm": true}}
   ```
5. **前端 JS Node 测试**
   - 状态：本机环境无 `node` 可执行文件，未能在当前机器运行 `node --test tests/js/*.cjs`；待 Codex 在具备 Node 环境的审查终端补充验证。

---

## 三、第二次返修补充（响应 `optimization_fix_review_codex.md`）

本轮严格处理 Codex 第二次验收提出的三项剩余问题，未扩大范围、未操作真实数据库、未调用外部模型、未做 Git 提交或部署。

### 1. 统一 `graph.py` 与主入口的工单意图判定
- **复现过程**：在 `privacy_routing_enabled=False`、仅 2 篇合成私有文档与 `hash` 后端下，用 `SupportAgent.run_turn()` 提交 `"工单里记录的通信中断如何排查？"` 和 `"如何排查工单里记录的逆变器离线故障？"`。因关闭隐私路由后进入 `run_agent_loop(RuleBasedLocalModel)`，`local_model.py` 调用 [graph.py](../src/support_agent/graph.py#L32) 的 `classify()`，其仍使用 `any(word in message for word in ("工单", "投诉", "转人工"))`，返回 `route="ticket"`，导致 `RuleBasedLocalModel` 拦截并返回“工单功能已取消”。
- **修复位置**：
  - [src/support_agent/graph.py](../src/support_agent/graph.py#L8) 与 [graph.py](../src/support_agent/graph.py#L32)：改为导入并调用 `is_ticket_creation_request(message)`，与 [agent.py](../src/support_agent/services/agent.py#L983) 共享同一意图判定，保留 `looks_like_prompt_injection` 第 1 优先级与计算器第 2 优先级。
- **回归测试**：[tests/test_optimization_ticket_cleanup.py](../tests/test_optimization_ticket_cleanup.py) 将 `test_ticket_background_troubleshooting_is_not_swallowed` 参数化为 `privacy_routing_enabled in (True, False)`，在两种配置下对两条工单背景排障均断言 `answer_source=="knowledge"`、`skill_id=="site_troubleshooting"`、`"工单功能已取消" not in answer` 且 `len(citations) >= 1`；同时保留并验证 `"帮我建个工单"`、`"转人工"`、`"设备有异响，我要报修"` 仍返回“工单功能已取消”及 `answer_source=="policy"`，并验证 `tests/test_graph.py` 全通。

### 2. 修复前端 JS 测试替身 `element()`
- **修复位置**：[tests/js/test_engineering_forms.cjs](../tests/js/test_engineering_forms.cjs#L6-L10)（**未修改生产代码**），在 `element()` 的 `innerHTML` setter 中补充 `this.html=html;`，保留第 77 行 `assert(wfEl.html.includes('数采E'))` 及全部方向与非点表分支断言。
- **静态核查与未验证项**：[tests/test_optimization_point_table_action.py](../tests/test_optimization_point_table_action.py#L88) 已验证 `this.html=html;` 存在且所有 JS 切片边界完整；**由于本机无 `node` 环境，未执行 `node --test tests/js/*.cjs`，该项实跑留待 Codex 端完成**。

### 3. 纠正 `scripts/bench_rag_synthetic.py` 评分依据与三态重测
- **根因**：此前用文件名关键字匹配（如 `"DTSU666"`、`"IEC104"`），而 `Q5` 目标主题文件名取标题前 8 字 `"户用与工商业储能"`（不含 `"DTSU666"`），且 `Q6`（数采E 主站下发遥调逆变器没动如何排查）在原设计中误配为匹配 `"IEC104 主站遥测置 0..."` 的文件名。
- **修复位置**：
  - [scripts/bench_rag_synthetic.py](../scripts/bench_rag_synthetic.py)：引入 5 个稳定 `topic_id`（`oam_serial_rs485`、`inverter_comm_fault`、`iec104_telemetry_quality`、`north_point_mapping`、`storage_meter_dtsu666`）与纯评分函数 `score_retrieval_hits(hit_doc_ids, doc_topics, acceptable_topics)`；预先按正文语义核定 `Q5 -> {"storage_meter_dtsu666"}`、`Q6 -> {"oam_serial_rs485", "north_point_mapping"}`（两篇阐述遥调写点与控制点绑定的文档），不再依赖文件名匹配。
  - [tests/test_optimization_rag_perf.py](../tests/test_optimization_rag_perf.py)：新增 `test_synthetic_rag_scorer_uses_topic_id_not_filename` 正反例测试（正确主题改无关文件名仍得 `True`，错误主题伪装同名关键词文件名仍得 `False`）。
- **有效分母、三态延迟与质量对照**（无并发空闲环境单跑，82 份合成文档 / 246 片段 / `hash` 后端 / 每态 30 次查询，结果见 `.pytest-runs/rag_bench_repro.json`）：

| 指标 / 状态 | 结果 | 说明 |
|---|---:|---|
| `clear_both_caches`（同进程清空结果与切词缓存，非 OS 冷启动） | P50 `32.74 ms` / P95 `33.90 ms` | 无并发下重复测得 |
| `terms_warm_only`（仅切词缓存预热） | P50 `35.21 ms` / P95 `44.29 ms` | 246 短片段下与前者处同一噪声区间，不据此宣称稳定提速 |
| `result_warm`（结果缓存已预热） | P50 `2.92 ms` / P95 `4.92 ms` | 稳定缓存命中直出 |
| 新口径 `topic_id` 召回（有效分母 `valid_samples=30`） | `Recall@3 = 1.00 (30/30)` / `Top-1 = 1.00 (30/30)` | 清双缓存与仅切词预热的前三排名 `100%` 一致 |
| 旧口径 `filename_keyword` 对照（有效分母 `valid_samples=30`） | `Recall@3 = 0.6667 (20/30)` / `Top-1 = 0.6667 (20/30)` | 仅供与历史口径对照，不以合成数据推断线上真实问答质量 |

### 4. 本轮最终回归与静态检查（全部改动结束后执行）
- **Ruff 检查**（`.\.testdeps\bin\ruff.exe check src scripts tests/test_optimization_*.py tests/test_streaming.py tests/test_tier1_retrieval.py`）：`All checks passed!`
- **全量隔离 Pytest 回归**（`.\.venv\Scripts\python.exe -m pytest -q --basetemp=.pytest-runs/opt-fix2-all`）：**`446 passed, 1 skipped in 86.35s`**（包含 `test_graph.py`、新增参数化双配置回归及评分器正反例单测）。
- **未验证项**：`node --test tests/js/*.cjs` 因本机缺少 `node` 未执行，待 Codex 端验证。

---

*二次返修已完成并停止等待 Codex 最终验收。*

