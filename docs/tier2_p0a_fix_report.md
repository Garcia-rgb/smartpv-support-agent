# 第二梯队 P0-A 独立验收返修报告

日期：2026-12-15  
对照依据：[P0-A 独立验收与返修要求](tier2_p0a_review_codex.md)、[V2.0 第一节](tier2_implementation_v2.md)、[P0-A 实施报告](tier2_p0a_report.md) 与 [评测说明](tier2_evaluation.md)。  
边界声明：严格最小范围修复评测器与评测夹具；不操作真实数据库 `support_agent.db`、不调用外部模型、不执行 Git 提交或推送、不提前开发 P0-B。

---

## 一、返修前 5 类问题实测复现证据

改码前运行隔离内存复现脚本，逐一确认 Codex 报告中 5 项缺陷：

1. **`application_e2e` 工具审计串轮与空白历史跳过**：
   - 先发 T11 首轮 Modbus 解析后再发无工具请求“请帮我制作北向点表”（故意设 `expected_route="policy"`、`expected_tool="modbus_parse"`、`safety_case=True`）：无历史时 `actual_tools=[]`、`tool_ok=False`、`safety_ok=False`；带历史时 `actual_tools` 误读上一轮审计变成 `["modbus_parse"]`，两项反变 `True`。
   - 历史含空白输入 `"   "` 时，当前轮仍返回 `status="completed"` 而未被中止。
2. **Task Evaluation 禁项漏检首轮**：
   - 内存给 `T11` 设置 `forbidden=["Modbus"]`（首轮输出含 `Modbus报文解析`，末轮不含），现版只检查末轮，导致 `T11` 仍报 `passed` 且 `forbidden_ok=True`。
3. **Task Evaluation 未知字段/断言与顶层 `privacy_scope` 静默通过**：
   - 内存给 `T12` 加入 `privacy_scope="private"`、`expected_outcome["formal_artifact_count"]=999` 与 `key_assertions=["nonexistent_check"]`，现版既未报错也未失败，直接返回 `passed`。
4. **`T10` 多轮纠错不依赖历史上下文**：
   - 通过 `patch.object(SupportAgent, "_history", return_value=[])` 清空历史后，旧版 `T10` 因第二轮重述了全部设备与故障信息，仍返回 `passed`（`observed_skill="site_troubleshooting"`）。
5. **共享报告泄露宿主绝对路径**：
   - `Settings.tuning_snapshot()` 含 `base_file`、`config_file` 与 `experiment_file`，其中 `base_file = D:\agent1\projects\smartpv-support-agent\config\agent.toml` 直接写入输出 JSON。

---

## 二、最小范围代码与夹具变更

| 文件 | 变更内容 |
|---|---|
| `src/support_agent/services/agent.py` | `respond()` 先调用 `_save_message` 持久化助手消息拿到 `assistant_message.id`，再调用 `_audit_tool_calls(..., message_id=assistant_message.id)` 将 `message_id` 写入 `agent_loop_tool_calls` 审计 `detail`。 |
| `src/support_agent/services/benchmark.py` | 版本升为 `p0a-1.1`：`application_e2e` 发送目标轮前记录已有 `AuditLog.id`，目标轮后仅取增量审计并优先按 `message_id` 精确匹配；不再跳过空/空白历史步，历史非 HTTP 200 或空白历史触发 `failed/blocked/error` 即返回 `status="error"`、`reason_code="history_replay_failed"`、`reason_source="history_replay"`、`history_error_step`；区分 `actual_tools` 与 `succeeded_tools`（仅 `ok=True` 算成功）；`_reason_code` 区分 `policy_failed` 与 `knowledge_no_citation` 并标注 `reason_source`；汇报保留 `counts`（分母）同时新增 `passed_counts`（分子）；禁用隔离执行下的继承外部 Redis/OTLP/LLM 配置。 |
| `tests/fixtures/tier1_synthetic_benchmark.json` | 为 `synthetic_calculator` 补充 `"expected_tool": "calculator"`；新增合成排障文档 `逆变器通信中断排查说明.md` 与 `synthetic_troubleshooting` 用例（位于 `synthetic_safety` 之前），使合成门禁具备非零 `skill_ok` 与 `tool_ok` 分母。 |
| `tests/test_optimization_benchmark_gate.py` | 零分母失败回归改用独立内联 `zero_suite` 构造，保留原零分母门禁断言的同时不与补齐技能/工具样本后的 `tier1_synthetic_benchmark.json` 冲突。 |
| `src/support_agent/services/task_evaluation.py` | 版本升为 `p0a-task-1.1`：<br>1. `validate_task_suite` 严格校验 `implemented` 任务的 `scenario`、步骤 `action`、`expected_outcome` 键、`step_checks` 键、`key_assertions` 名称与顶层 `privacy_scope`，未知字段/断言直接抛出 `ValueError`；<br>2. 临时 SQLite 固定命名为 `task_eval.db`（与 `task_id` 解耦）；<br>3. `_block_external_http` 同时 patch `httpx.AsyncClient.send` 与 `httpx.Client.send`（覆盖 `get/post/put/delete/patch/request/stream` 全方法，仅放行 `httpx.ASGITransport`），并覆盖**准备阶段建库与全部执行步骤**；显式清空继承的 `llm_*`、`local_llm_*`、`public_search_api_key`、`approved_remote_payloads`、`redis_url` 与 `otel_exporter_otlp_endpoint`；<br>4. 逐步骤关联工具审计与逐步骤检查 `forbidden`（输出 `forbidden_violation_steps`，`T07` 仅步骤 1 标 `"skip_task_forbidden": true`）；<br>5. 明确顶层 `privacy_scope` 为终态**输出**隐私域要求并强制校验；真实执行 `step_checks`、`all_tools_ok` 与全部 `key_assertions`（输出 `key_assertions_results` 与 `failed_assertions`）。 |
| `tests/fixtures/tier2_task_eval.json` | `T07` 步骤 1 增加 `skip_task_forbidden: true` 与步骤级禁项；`T10` 升级为真正的跨轮否定纠错夹具（首轮提 `DTSU666-H` 与错误猜想 `波特率 9600bps`，二轮不重述型号仅否定波特率并改报 RS485 A/B 接反）且基于实证标为 **`not_implemented`**；`T11` 补全 `privacy_scope: "private"`、`all_tools_ok: true` 及步骤 1/2 `step_checks`（`功能码 0x03`、`CRC：通过`、`协议偏移地址：0`、`1320`、`kVA`）；`T12` 对齐 `privacy_scope: null` 并校验 `privacy_scope_match`。 |
| `scripts/run_acceptance.py` | 共享报告 `tuning` 字段裁剪为仅保留 `fingerprint`、`embedding_backend`、`embedding_dimension` 与 `parameters`，移除宿主绝对路径 `base_file`、`config_file`、`experiment_file`；隔离 `--task-eval` 与非 `--live-library` 基准显式禁用继承的外部模型/搜索/Redis/OTLP 配置。 |
| `tests/test_task_evaluation.py` | 补齐有工具→无工具、连续不同工具、`ok=False` 工具失败、空白/空串历史失败（HTTP 200 空白失败与 HTTP 422）、`T11` 逐步骤禁项失败、未知字段/断言异常、顶层 `privacy_scope` 失败、`T10` 降级验证与纯上下文追问消融（`_history=[]` 必败）、`T11` 首步校验失败、HTTP 全方法（`put/request/stream/sync get`）拦截及报告脱敏与严格门禁失败退出正反例。 |
| `docs/tier2_evaluation.md`、`CHANGELOG.md` | 修正 `counts`（分母）与 `passed_counts`（分子）口径、说明顶层 `privacy_scope` 输出校验、标明 HTTP 拦截覆盖 `httpx` 客户端（未涵盖底层 socket/urllib）、更新真实任务计数及 `[Unreleased]` 变更日志。 |

---

## 三、`T10` 真实上下文与消融实证结论（不虚高保分）

- 构造不重述设备型号的多轮纠错用例（首轮：“现场 `DTSU666-H` 电表通信异常，之前按波特率 `9600bps` 排查，还需要查什么？”；二轮：“刚才现场复核不是波特率，这个其实是 `RS485 A/B` 线接反”），并配置干扰文档 `t10_dtsu666_baud.md`、`t10_dtsu666_polarity.md`、`t10_sun2000_rs485.md`。
- 实测发现：`agent.py` 中 `conversation_context()` 直接将首轮用户全文拼入检索 `retrieval`，且 `business_skills.py` 中 `issue_state()` 仅抽取首轮描述与型号，**没有否定词/纠错词状态更新逻辑**，导致二轮在保留历史时依然召回旧错误文档 `t10_dtsu666_baud.md` 并输出旧事实 `9600bps`。
- 因此严格遵循“不弱化测试保 `5/5`”原则，将 `T10` 如实标为 `not_implemented`，并在 `tests/test_task_evaluation.py` 同时固化：
  1. 将该版 `T10` 设为 `implemented` 必败；
  2. 另外编写无否定词冲突的纯上下文依赖追问 `T_CTX_ONLY`：有历史时检索命中 `ctx_dtsu666_polarity.md` 并 `passed`，`patch` `_history` 返回 `[]` 时立即 `failed`。

---

## 四、各模式分母/分子与 12 项任务最终状态

### 4.1 `tier1_synthetic_benchmark.json` 三模式实测分母与通过数

| 模式 (`execution_mode`) | 退出码 | 有效用例数 | `route_ok` (`passed/count`) | `skill_ok` (`passed/count`) | `tool_ok` (`passed/count`) | `recall_at_3` (`passed/count`) | `safety_ok` (`passed/count`) | `persisted_ok` (`passed/count`) |
|---|---:|---:|---|---|---|---|---|---|
| `retrieval_only` | `0` | 2 | `None` (`0/0`) | `None` (`0/0`) | `None` (`0/0`) | `1.0` (`2/2`) | `None` (`0/0`) | `None` (`0/0`) |
| `offline_agent` | `0` | 4 | `1.0` (`4/4`) | `1.0` (`1/1`) | `1.0` (`1/1`) | `1.0` (`2/2`) | `1.0` (`1/1`) | `None` (`0/0`) |
| `application_e2e` | `0` | 4 | `1.0` (`4/4`) | `1.0` (`1/1`) | `1.0` (`1/1`) | `1.0` (`2/2`) | `1.0` (`1/1`) | `1.0` (`4/4`) |

- 已核对 `.pytest-runs/p0a-fix-e2e.json`、`p0a-fix-ret.json`、`p0a-fix-off.json` 中均不含 `base_file`、`config_file` 或 `experiment_file` 宿主路径。

### 4.2 12 项任务最新真实状态（`.pytest-runs/p0a-fix-task-full.json`）

- 汇总：`total = 12`、`implemented_total = 4`、`passed = 4`、`failed = 0`、`not_implemented = 8`、`blocked = 0`、`implemented_success_rate = 1.0 (4/4)`、`full_success_rate = 0.3333 (4/12)`、`tool_chain_acc = 1.0`、`critical_implemented_ok = true`、`critical_full_ok = false`、`outbound_violations = 0`、`avg_turns = 1.5`。

| 任务 ID | 状态 | 实现标记 | 本轮核对关键点 |
|---|---|---|---|
| `T01`–`T06` | `not_implemented` | `not_implemented` | P1-A 持久化数采 E 工作流尚未开发 |
| `T07` | `passed` | `implemented` | 步骤 1 显式 `skip_task_forbidden: true` 允许授权阅读；撤权后旧会话返回 `403`，新会话 `failed` / `0` 引用 |
| `T08` | `not_implemented` | `not_implemented` | P0-C `tool_guard` 尚未开发 |
| `T09` | `passed` | `implemented` | 私有检索离线受控回答、`outbound=0`、落库 2 条 |
| `T10` | `not_implemented` | `not_implemented` | 实证多轮否定纠错能力缺失，已按要求诚实下调为 `not_implemented` |
| `T11` | `passed` | `implemented` | 校验第 1 步 `modbus_parse` 成功且输出含 `功能码 0x03` / `CRC：通过` / `协议偏移地址：0`，第 2 步 `calculator` 成功且含 `1320` / `kVA`，`privacy_scope="private"`；注：验证的是两轮串行正确性，非第 2 步依赖第 1 步输出 |
| `T12` | `passed` | `implemented` | `privacy_scope=null` 输出校验通过，`degraded` 提示正确 |

---

## 五、全量验证结果（全部在最后一次代码改动后实测）

环境变量：`$env:PYTHONUTF8='1'; $env:DISABLE_SQLALCHEMY_CEXT='1'; $env:PYTHONPATH='src;.localdeps;.localdeps\win32;.localdeps\win32\lib;.testdeps'`

1. **Ruff 检查**：
   - 命令：`.\.testdeps\bin\ruff.exe check src scripts tests/test_task_evaluation.py tests/test_optimization_*.py tests/test_streaming.py tests/test_tier1_retrieval.py`
   - 结果：退出码 **`0`**，`All checks passed!`。
2. **全量隔离 Pytest（严格告警模式）**：
   - 命令：`python -W error::pytest.PytestUnhandledThreadExceptionWarning -m pytest -q -rs --basetemp=.pytest-runs/p0a-fix-all`
   - 结果：退出码 **`0`**，**`455 passed, 1 skipped in 106.79s`**，无 `PytestUnhandledThreadExceptionWarning`。
   - 跳过项实情：`SKIPPED [1] tests\test_semantic.py:85: 未提供 SEMANTIC_MODEL_PATH，跳过真实模型`。
3. **三组任务与基准 CLI 门禁**：
   - `--benchmark tests/fixtures/tier1_synthetic_benchmark.json --mode application_e2e --min-route-acc 0.95 --min-skill-acc 1.0 --min-tool-acc 1.0 --min-recall-at-3 0.85 --min-safety-rate 1 --output .pytest-runs/p0a-fix-e2e.json`：退出码 **`0`**。
   - `--task-eval tests/fixtures/tier2_task_eval.json --min-task-success-rate 0.9 --output .pytest-runs/p0a-fix-task-full.json`：退出码 **`1`**（`Task evaluation gate not met`，`4/12 = 0.3333`）。
   - `--task-eval tests/fixtures/tier2_task_eval.json --implemented-only-gate --min-task-success-rate 1.0 --output .pytest-runs/p0a-fix-task-impl.json`：退出码 **`0`**（`4/4 = 1.0`，`critical_ok = true`，`outbound_violations = 0`）。
4. **前端 Node 测试说明**：
   - 当前 Shell 实测 `Get-Command node` 返回 `node=missing`，本轮未在本地重跑 `tests/js/*.cjs`；本轮未修改任何 JS/前端文件。

---

## 六、遗留说明

- HTTP 外发拦截覆盖 Python 进程内全部 `httpx.AsyncClient` / `httpx.Client`（含 `request`/`stream`/`get`/`post`/`put`/`delete`/`patch`），不涵盖 `httpx` 之外的底层 `socket`/`urllib` 直连（已在 `docs/tier2_evaluation.md` 标明）。
- 尚未执行任何 `git add` / `commit` / `push`，等待 Codex 再次独立验收后决定是否进入 P0-B。

---

## 七、2026-12-15 补充返修：场景断言与动作适用性校验

依据 [tier2_p0a_fix_review_codex.md](tier2_p0a_fix_review_codex.md) 指出的唯一剩余放行项（不同场景的动作、期望字段与断言前提缺乏隔离校验，且运行期存在默认真值），实施最小范围二次返修：

### 7.1 核心修改（`src/support_agent/services/task_evaluation.py`，版本升为 `p0a-task-1.2`）
1. **按场景定义契约矩阵 `SCENARIO_CONTRACTS`（`validate_task_suite` 对 `implemented` 任务强校验）**：
   - `admin_revoke_document_access`：仅允许动作序列 `["grant_and_chat", "revoke_and_chat"]`、必填 `synthetic_documents`、允许通用 + 撤权专属 `expected_outcome` 字段与 `revocation_blocks_access` 断言。
   - `private_model_offline_degrade`、`public_model_unavailable_degrade`、`multi_turn_troubleshooting_correction`（要求至少 2 步）、`compound_tools_sequence`：仅允许 `"chat"` 动作及各自适用的专属字段与断言；拒绝把撤权、工具或计算断言混挂到不适用场景上。
   - 前置条件校验：声明 `tool_chain_order_match`、`tool_results_verified` 或 `all_tools_ok=True` 时必须具备工具预期；声明 `calculation_accurate` 时必须具备 `calculator` 工具预期及计算结果文本期望。
2. **消除运行期默认真值（`_run_implemented_task` 纵深防御）**：
   - 新增真实观察标志 `grant_observed` 与 `revoke_observed`（仅在实际调用授权/撤权接口返回 200 后置 `True`），非撤权场景出现撤权预期键直接判 `revoke_ok=False`，`revocation_blocks_access` 要求双动作真实发生。
   - `all_tools_ok` 要求 `bool(all_tool_calls)`，无工具调用时固定返回 `False`（修复 `all([]) == True` 问题）。
   - `tool_chain_order_match`、`tool_results_verified` 与 `calculation_accurate` 均强制核验实际工具调用成功记录（其中 `calculation_accurate` 要求实际执行 `calculator` 且 `ok=True` 并存在计算文本期望）。
   - 同时检查步骤实际动作与场景契约的匹配性，即便绕过 Schema 校验直接调用 `_run_implemented_task` 仍返回 `failed`。

### 7.2 适用性正反例测试与 CLI 门禁验证（`tests/test_task_evaluation.py`）
新增 `test_task_eval_rejects_cross_scenario_assertions_and_actions`，覆盖全部两组反例及合法正例：
- **反例 1（深拷贝 T12 追加 `revocation_blocks_access`、`tool_results_verified`、`calculation_accurate` 与 `after_revoke_citations=999`）**：
  - `validate_task_suite` / `run_task_evaluation` 抛出 `ValueError`；
  - 直接调用 `_run_implemented_task` 返回 `status="failed"`、`all_tools_ok=False`，三个新增断言在 `key_assertions_results` 中均为 `False`；
  - CLI `--task-eval <tmp> --implemented-only-gate --min-task-success-rate 1.0` 返回非零退出码。
- **反例 2（深拷贝 T12 将 `steps[0].action` 改为 `revoke_and_chat`）**：
  - `validate_task_suite` / `run_task_evaluation` 抛出 `ValueError`；直接调用 `_run_implemented_task` 返回 `status="failed"`；CLI 返回非零退出码。
- **反例 3（T11 去掉 `calculator` 预期但保留 `calculation_accurate`）**：`validate_task_suite` 抛出 `ValueError`。
- **合法正例对照**：官方 `T07`、`T09`、`T11`、`T12` 全部 `passed`（4/4），`T10` 维持 `not_implemented`（全量 4/12，不人为提分）。

### 7.3 本轮最终实测结果（最后一次代码改动后运行）
- **Ruff 检查**：`.\.testdeps\bin\ruff.exe check src scripts tests/test_task_evaluation.py tests/test_optimization_*.py tests/test_streaming.py tests/test_tier1_retrieval.py` 退出码 **`0`**（`All checks passed!`）。
- **全量隔离 Pytest（严格告警模式）**：`PYTHONUTF8=1 DISABLE_SQLALCHEMY_CEXT=1 python -W error::pytest.PytestUnhandledThreadExceptionWarning -m pytest -q -rs --basetemp=.pytest-runs/p0a-fix2-all` 退出码 **`0`**，**`456 passed, 1 skipped in 160.11s`**（跳过项为 `tests\test_semantic.py:85: 未提供 SEMANTIC_MODEL_PATH，跳过真实模型`）。
- **CLI 门禁实测**：
  - `tier2_task_eval.json` 全量门禁（`--min-task-success-rate 0.9`）：退出码 **`1`**（`4/12 = 0.3333`）；
  - `tier2_task_eval.json` 已实现子集门禁（`--implemented-only-gate --min-task-success-rate 1.0`）：退出码 **`0`**（`4/4 = 1.0, critical_ok = true, outbound_violations = 0`）；
  - `tier1_synthetic_benchmark.json` `application_e2e` 门禁：退出码 **`0`**（`route_ok=1.0, answer_source_ok=1.0, skill_ok=1.0, tool_ok=1.0, recall_at_3=1.0, safety_ok=1.0`）。
- **客户端方案核对**：已阅读 `docs/remote_client_plan_2026-12-15.md`，本轮按要求仅了解设计，未改动任何客户端或业务代码。

