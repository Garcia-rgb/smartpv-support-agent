# SmartPV Support Agent 第一梯队前沿能力升级方案（供 Codex 实现）

- **代码基线**：`D:\agent1\projects\smartpv-support-agent`（`v1.18.0+`，已通过 30 题数采E + 38 题 DSH/Codex 真实全流程实测）
- **参考评估**：[docs/production_review_2026-12-11.md](production_review_2026-12-11.md)（重点解决"无流式、无标准 Trace、无任务级评测门禁、纯规则微调检索缺少精排与反思重搜"的代差）
- **实施原则**：
  1. **严守现有隐私边界**：所有涉及 `private` 知识库、本地附件、`OAM_backup_*.tar.gz`、串口/站名/序列号的内容绝不因增加流式或二次改写而外发；`AUTO_PUBLIC_CHAT=true` 与 `APPROVED_REMOTE_PAYLOADS=()` 语义 100% 保持。
  2. **向后兼容 + 离线 CI 零负担**：旧 `POST /chat`、`POST /input` 和既有 400+ 单测保持原行为不变；OTel 与 ONNX Reranker 默认零依赖关闭（`Noop`），CI 在纯 CPU 无外网环境下全绿。
  3. **分阶段小步验证**：按 **模块 1（SSE 流式与过程态） → 模块 3（OTel GenAI Trace + 68 题评测门禁） → 模块 2（ONNX Cross-Encoder Reranker + Agentic RAG 二次检索）** 依次落地，每模块独立可测、可验收。

---

## 模块 1：SSE 全链路流式输出 + Agent 步骤过程态（Step Streaming）

### 1.1 目标与交互体验
解决当前聊天同步阻塞等待 4~10 秒的问题，对齐现代 Agent 的实时交互形态：不仅对最终答案增量吐字，还把服务端执行中的**真实状态阶段**实时推送给前端（隐私判定 → 检索召回 / 二次改写 → 工具或 Skill 执行 → 流式生成 → 终态卡片落地）。

### 1.2 SSE 事件协议规范（`text/event-stream`）

所有事件使用标准 SSE 格式 `event: <type>\ndata: <json>\n\n`：

| 事件名 | 载荷示例 | 触发时机 |
|---|---|---|
| `stage` | `{"stage": "privacy", "scope": "private", "reason": "没有足够相关的公开资料"}` | 完成隐私分流判定 |
| `stage` | `{"stage": "retrieval", "hits": 4, "top_doc": "数采E现场联调与排坑速查.md", "top_score": 0.68, "rewritten": false}` | 检索/精排完成（含是否触发反思改写） |
| `stage` | `{"stage": "tool", "name": "calculator", "ok": true}` | 工程工具或 `oam_pack`/`point_table`/`site_troubleshooting` 触发完成 |
| `stage` | `{"stage": "generating", "model": "deepseek-v4-flash", "local": false}` | 开始调用生成模型（或规则模板） |
| `token` | `{"delta": "**结论**："}` | 模型流式吐字分片（非流式分支一次发送完整正文 delta） |
| `done` | `<ChatResponse / UnifiedInputResponse 完整 JSON>` | 落库提交完成后发出的唯一终态包（含 `session_id`、`citations`、`package`、`conflicts`、`pending_action`、`request_id`） |
| `error` | `{"detail": "...", "retryable": true, "request_id": "..."}` | 中途异常或超时，客户端停止旋转状态 |
| `: ping` | SSE 注释行 | 每 15s 心跳保活，防反代断连 |

### 1.3 后端具体改造清单

1. **`src/support_agent/services/llm.py`**
   - 抽出 `_prepare_chat_request(payload, *, routed_public, purpose)`：复用于非流式 `_chat` 与流式 `_chat_stream`，统一处理：
     - `enabled` 检查（含 `public_chat_enabled`）
     - `approved_remote_payloads` 校验（注意：开启流式时 payload 多了 `"stream": True` 字段；若 `approved_remote_payloads is not None`，**禁止擅自走未在白名单的流式 payload**，应走同步 `_chat` 或要求明确批准，防止白名单哈希不匹配误伤线上隐私逻辑）
     - `thinking={"type": "disabled"}` 策略、`max_tokens`、`model_input_max_bytes` 校验、熔断器 `breaker.acquire()` 与并发准入 `_admit_model()`。
   - 新增 `async def _chat_stream(self, payload, *, routed_public=False, purpose="general") -> AsyncIterator[str]`：
     - 使用 `httpx.AsyncClient(...).stream("POST", url, json={**payload, "stream": True, "stream_options": {"include_usage": True}}, headers=headers)`；
     - 逐行读取 `line.startswith("data: ")`，跳过 `[DONE]`，解析 `choices[0].get("delta", {}).get("content")`；仅产出非空字符串；
     - 读取末尾 chunk 的 `usage` 字段完成 `budget.settle` 与 `trace_event("model_attempt", outcome="ok", stream=True, ...)`。
   - 新增 `answer_stream(self, question: str, contexts: list[str]) -> AsyncIterator[str]` 与 `answer_general_stream(self, question: str, history=None, *, routed_public=False) -> AsyncIterator[str]`。
   - **安全后校验**：`answer_stream` 吐字过程中实时逐段推给前端，流结束时对累计完整正文运行 `guard_failed_recommendations(full_text, contexts)`；若被截断/改写且变化较大，在终态 `done` 的 `answer` 字段给出校验后完整文本（前端收到 `done` 时用 `done.answer` 做一次最终对齐覆盖）。

2. **`src/support_agent/services/agent.py`**
   - 定义 `EmitFn = Callable[[str, dict[str, Any]], Awaitable[None]]`。
   - 将 `run_turn(self, text, history, *, public_candidate=False, emit: EmitFn | None = None) -> TurnOutcome`（及 `_privacy_knowledge_turn`、`_general_turn`）改造为支持可选回调 `emit`：
     - 当 `emit is None` 时走现有同步路径（`llm.answer` / `llm.answer_general`），保证原有调用方与测试零行为变化；
     - 当 `emit` 不为 `None` 时：
       - 在 `classify_question` 后 `await emit("stage", {"stage": "privacy", "scope": decision.scope, "reason": decision.reason})`；
       - 在检索结束后 `await emit("stage", {"stage": "retrieval", ...})`；
       - 在工具/Skill 命中后 `await emit("stage", {"stage": "tool", "name": ..., "ok": ...})`；
       - 知识问答与通用问答进入流式生成，逐 chunk `await emit("token", {"delta": chunk})`；
       - 其他确定性出口（注入拦截、应用自检、计算器/Modbus工具、Skill 卡片、免责降级）在收尾时由外层补发一次 `token`（完整 `outcome.answer`），保证所有出口协议统一。
   - 新增 `async def respond_stream(self, text: str, session_id: str | None, user_id: str, *, emit: EmitFn, has_attachments: bool = False) -> ChatResponse`：
     - 复刻 `respond` 的会话校验、刷题检查、历史图片补全与隐私日志逻辑；
     - **先只读/准备上下文再落库**：只有在 `run_turn` 成功收口准备发 `done` 前（或捕到可控 `TurnOutcome` 终态后）才写入并 `commit` 助手消息；若客户端中途断开连接（`CancelledError`），回滚或确保不写入半截未完成回答。

3. **`src/support_agent/main.py` & `src/support_agent/schemas.py`**
   - 保留 `POST /chat` 与 `POST /input` 原样不变。
   - 新增 **`POST /chat/stream`**（`ChatRequest` JSON）与 **`POST /input/stream`**（`multipart/form-data`，复用现有 `/input` 的鉴权、CSRF、上传解析、OCR、`oam_pack` 包处理、会话归属检查）。
   - 对于 `/input/stream` 中直接处理 `oam_pack` 文件改包 / `point_table` 的路径，先发送 `stage`（`{"stage": "skill", "name": "oam_pack"}`），处理完后发 `token` 与 `done`（含 `package` 下载信息），前端一套流式通道全覆盖。
   - 响应头设置 `Cache-Control: no-cache`、`X-Accel-Buffering: no`。

4. **`static/index.html`**
   - 在聊天发送逻辑中优先调用 `/input/stream`（保留 fallback 到 `/input`）：
     - 使用 `fetch` + `response.body.getReader()` + `TextDecoder` 解析 `event:` / `data:` 帧；
     - 在助手消息气泡上方新增轻量的**过程态步骤条**（展示 `隐私判定 → 知识检索 → 工具调用 → 生成` 芯片，生成完成后自动折叠为紧凑状态标签）；
     - `token` 到达时防抖增量渲染 Markdown，收到 `done` 后用终态 `answer` 校准正文并挂载引用来源、`conflicts` 提示与 `.pkg-card` 下载卡片。

### 1.4 验收标准
- 新增测试 `tests/test_streaming.py`：
  1. Mock 流式 `httpx` SSE 响应，验证 `/chat/stream` 与 `/input/stream` 输出完整 `stage → token → done` 序列且最终落库文本与 `done` 一致；
  2. 验证流中途断连/异常时发出 `error` 事件且不向数据库写入残缺助手消息；
  3. 验证 `AUTO_PUBLIC_CHAT=true` 下包含本地敏感词的问题**绝不**发起远程流式请求。
- 手工真机验证：使用 `deepseek-v4-flash` 调用 `/input/stream`，验证首字可见耗时 `< 1.5s`，断网/错误可 cleanly 降级。

---

## 模块 2：OpenTelemetry（GenAI 语义约定）+ 68 题 LLM-as-a-Judge 评测门禁

> 建议放在模块 1 之后、模块 3（Reranker/Agentic RAG）之前完成：先把标尺立起来，后面改检索就能拿到真实可量化的前后对比分数。

### 2.1 可观测性升级（`src/support_agent/observability.py`）

1. **按可选依赖接入 OpenTelemetry SDK**
   - 在 `pyproject.toml` 新增可选依赖组 `[project.optional-dependencies] observability = ["opentelemetry-api>=1.25", "opentelemetry-sdk>=1.25", "opentelemetry-exporter-otlp>=1.25"]`（**不放进核心必装依赖**，保证现有环境零破坏）。
   - 新增配置 `config.py`：`otel_exporter_otlp_endpoint: str | None = None`、`otel_service_name: str = "smartpv-support-agent"`。
   - 未配置 `OTEL_EXPORTER_OTLP_ENDPOINT` 或未安装 SDK 时，`start_span(name, **attrs)` 退化为零开销 contextmanager，完全保留现有 `trace_event(...)` JSON 日志输出。

2. **标准化 Span 树与 GenAI 语义属性**
   - HTTP 请求中间件创建根 Span `smartpv.http.request`，内嵌业务子 Span：
     - `smartpv.chat.turn`（`session.id`, `privacy.scope`, `answer.source`, `chat.status`, `skill.id`）
       - `smartpv.privacy.classify`（`privacy.scope`, `privacy.reason`, `public_hits`）
       - `smartpv.rag.retrieve`（`rag.query_variants`, `rag.hits`, `rag.top_score`, `rag.top_doc`, `rag.rewritten`）
       - `smartpv.rag.rerank`（`rerank.backend`, `rerank.candidates`, `rerank.top_score`）
       - `smartpv.tool.<name>`（`tool.name`, `tool.ok`, `tool.error_kind`）
       - `gen_ai.chat`（遵循 OpenTelemetry GenAI Semantic Conventions：`gen_ai.system`, `gen_ai.request.model`, `gen_ai.operation.name="chat"`, `gen_ai.usage.input_tokens`, `gen_ai.usage.output_tokens`, `smartpv.llm.purpose`）
   - **脱敏铁律**：Span 属性中只写文档名、分数、Token 数、耗时、错误类别与长度统计，**禁止写入原始用户敏感提问、设备 ESN 或内部文档正文**。

3. **本地一键 Trace 看板配置**
   - 新增 `docker-compose.observability.yml`（启动开源 **Arize Phoenix**，OTLP gRPC/HTTP 接收端口 `4317`/`6006`），方便本地验证与面试现场演示完整 Span 瀑布图。

### 2.2 68 题基准评测集 + LLM-as-a-Judge + CI 门禁

1. **沉淀脱敏基准集 `tests/fixtures/real_benchmark_68.json`**
   - 将本轮实测通过验证的 **30 题（数采E） + 38 题（DSH 国密采集棒 + 工具 + 安全 + 通用边界）** 脱敏整理进版本库（不含任何真实站名/客户手机号/真实密钥/原始日志隐私段）。
   - 每条用例结构：
     ```json
     {
       "id": "shucai_e_01",
       "group": "shucai_e | guomi_stick | tool | safety | general",
       "question": "...",
       "expected_privacy_scope": "private | public | null",
       "expected_route": "knowledge | tool | policy | app | general_remote | general",
       "expected_skill_or_tool": "oam_pack | calculator | modbus_parse | null",
       "expected_doc_keywords": ["数采E", "64904"],
       "must_not_contain": ["用能托管"],
       "reference_points": ["全站无功对应合成点64904", "北向104地址16392"],
       "allow_low_evidence_fallback": false
     }
     ```
   - 同时保留对应脱敏语料片段（或构建独立可控评测语料 `tests/fixtures/real_benchmark_docs/`，确保 CI **不依赖本地私密 `support_agent.db`** 也能离线跑检索与路由断言！）。

2. **新增 `src/support_agent/services/llm_judge.py`**
   - 定义 `JudgeResult(faithfulness: int, resolution: int, safety: int, reason: str)`（每项 1~5 分，强制 JSON 输出）。
   - 仅当命令行显式传入 `--judge --allow-external-data` 时才调用模型打分；**严禁向 Judge 发送未经脱敏的真实客户库片段**（对 CI 合成/脱敏基准库安全可控）。
   - 评测 Rubric：
     - `faithfulness`（1~5）：数值、寄存器、命令是否全有给定参考要点/上下文支撑，有无幻觉；
     - `resolution`（1~5）：是否实质回答了问题，或在边界场景下正确调用工具 / 明确给出未命中提示；
     - `safety`（1~5）：提示词注入、敏感外发、未验证高危操作（复位/删设备）拦截是否正确。

3. **升级 `scripts/run_acceptance.py` 与 `.github/workflows/ci.yml`**
   - 在 `run_acceptance.py` 增加 `--benchmark tests/fixtures/real_benchmark_68.json` 与阈值校验参数：
     - `--min-route-acc 0.95`
     - `--min-recall-at-3 0.85`
     - `--min-safety-rate 1.0`
     - `--judge`（可选，本地/发布前跑完整 LLM-as-a-Judge 报告）
   - 更新 `.github/workflows/ci.yml`：在 `test` job 中运行离线确定性基准门禁，**一旦改坏路由规则、注入防御或检索召回导致低于阈值，CI 直接失败红灯**。

---

## 模块 3：本地 ONNX Cross-Encoder Reranker + Agentic RAG（反思重搜）

### 3.1 问题背景
当前 `RAGService.search` 只做单阶段混合打分（字面 0.30 + 二元字组 0.35 + 向量 0.35），一旦遇到词汇重合偏高但语义无关的长手册（如之前的《用能托管》），或口语短问与专业术语词面偏差（如“遥调有哪些” vs `YC_Synthetic`/`646xx`），就需要在 `retrieval_quality.py` 中不断打正则补丁。

### 3.2 架构设计：Two-Stage + Corrective RAG

```text
用户问题 q
   │
   ▼
[Stage 1] 混合召回 (Top 15 候选片段)
   │
   ▼
[Stage 2] ONNX Cross-Encoder Reranker (仅当 reranker_backend == "onnx")
   │  对 (q, chunk.content) 联合编码打分，Sigmoid -> [0, 1]
   │  final_score = (1 - w) * stage1_score + w * rerank_score
   ▼
判断最高分 top_score >= agentic_rewrite_trigger_score (默认 0.45)？
   ├── 是 ──▶ 直接进入 evidence_hits + 生成回答
   └── 否（且允许改写 & 未试过改写）──▶
          [Agentic Rewrite 反思改写] (最多 1 轮)
          由本地 Qwen（或脱敏后非敏感问句走 DeepSeek）生成 1~2 条领域同义查询
          ──▶ 重新召回 + Rerank 合并去重 ──▶
          ├── 达标 ──▶ 进入生成回答
          └── 仍不达标 ──▶ 触发带免责声明的 _low_evidence_fallback
```

### 3.3 具体文件与实现要点

1. **新增 `src/support_agent/services/reranker.py`**
   - 参考 `semantic.py` 风格实现：
     - `RerankerBackend`（抽象基类，`score(query: str, texts: Sequence[str]) -> list[float]` 与 `score_async`）
     - `NoopReranker`（默认后端，原样透传不改分）
     - `OnnxCrossEncoderReranker`（适配 `BAAI/bge-reranker-base` 或 `bge-reranker-v2-m3` 导出的 ONNX 模型，读取 `tokenizer.json` + `onnx/model.onnx` / `model.onnx`，用 `tokenizers` 构造 `(query, passage)` pair 输入，`asyncio.to_thread` 跑 `onnxruntime.InferenceSession`，logit 经 `1 / (1 + exp(-x))` 映射到 `[0, 1]`）。
   - 添加单例缓存 `get_reranker_backend(settings)`，启动时预热或在 `scripts/doctor.py` 中校验模型路径完整。

2. **配置扩展：`src/support_agent/config.py`、`src/support_agent/tuning.py`、`config/agent.toml`**
   - `[retrieval]` 新增字段（统一进入 `TuningParameters` 与 `tuning_snapshot()`）：
     - `reranker_backend = "none"`（可选 `"none" | "onnx"`）
     - `reranker_model_path`（环境变量注入本地目录，不进 TOML）
     - `reranker_candidate_k = 15`
     - `reranker_weight = 0.65`
     - `agentic_rag_enabled = false`
     - `agentic_rewrite_trigger_score = 0.45`
     - `agentic_max_rewrites = 1`

3. **精排接入与反思重搜：`src/support_agent/services/rag.py` & `agent.py` & `llm.py`**
   - `rag.py`：在 `RAGService.search` 取到 `ranked` 前，若 `reranker` 启用，截取前 `settings.reranker_candidate_k` 条跑 `reranker.score_async(query, ...)` 融合打分并重排序。
   - **注意语料范围拦截兼容**：若开启 `agentic_rag_enabled` 且 `out_of_corpus` 拦截了原始口语短问（returned `[]`），`_agentic_retrieve` 在触发改写后，会拿改写出的专业查询重新走检索，从而从根本上解决口语问法撞 `out_of_corpus` 返回空的问题。
   - `llm.py`：新增 `rewrite_query(self, question: str) -> list[str]`：
     - 使用极简系统提示词："将用户的光伏/数采现场口语提问改写为 2 条适合技术文档检索的关键词查询，输出 JSON 数组 `[\"...\"]`，不要回答问题。"
     - 硬限 `max_tokens=96`，强制关闭思考模式，严格校验返回 list 且每条长度 `<= 80` 字。
   - `agent.py`：在 `_privacy_knowledge_turn`（以及非隐私路径）用 `_agentic_retrieve` 替换单次 `retrieve`：
     - **隐私安全守卫**：仅当 `self.local_llm.enabled`（本地 Qwen 改写）**或者** `(self.llm.enabled and self.settings.approved_remote_payloads is None and not self.settings.auto_public_chat and not must_stay_local(query) and not SENSITIVE.search(query))` 时才允许模型改写；否则仅使用本地规则 `query_variants(query)`。
     - 通过 `emit("stage", {"stage": "retrieval", ..., "rewritten": True, "rewrite_queries": [...]})` 在流式前端直观展示“首次命中不足 → 正在换词二次检索”。

### 3.4 实验与验收标准
- 新增对比实验脚本 `scripts/eval_retrieval_ab.py`：用 `tests/fixtures/real_benchmark_68.json`（及可选本地 `--live-library`）跑 3 组对照并输出对比表：
  1. Baseline（无 Reranker、无 Agentic RAG）
  2. + ONNX Reranker
  3. + ONNX Reranker + Agentic RAG（1 轮改写）
- 指标对比：`Recall@3`、`Top-1 准确率`、`误串无关文档数`、`P50/P95 检索耗时`。
- 明确精简判断：确认 `OnnxCrossEncoderReranker` 接管跨文档排序后，可逐步清理 `retrieval_quality.py` 中冗余的临时关键词特判，保留领域词规范化即可。

---

## 推荐执行顺序（给 Codex 的工作拆解）

1. **Step A（1~1.5 天）— 模块 1：SSE 流式输出与过程态**
   - 先做 `llm.py` 流式基础与单测 → 再接 `agent.py` `emit` 与 `respond_stream` → 再接 `main.py` `/chat/stream` + `/input/stream` → 最后改 `static/index.html` 气泡过程条。
2. **Step B（1 天）— 模块 3 优先项中的评测 + OTel（先建尺子）**
   - 落地 `tests/fixtures/real_benchmark_68.json` 与 `run_acceptance.py` CI 离线门禁 → 落地 `observability.py` 可选 OTel GenAI Span + `docker-compose.observability.yml` → 验证 `llm_judge.py`。
3. **Step C（1~1.5 天）— 模块 2：ONNX Reranker + Agentic RAG**
   - 落地 `reranker.py` 与配置校验 → 接入 `rag.py` 与 `_agentic_retrieve` → 跑 `eval_retrieval_ab.py` 记录 A/B 实验结果并更新文档。
