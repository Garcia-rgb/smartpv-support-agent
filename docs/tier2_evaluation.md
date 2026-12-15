# 第二梯队多模式与任务级评测说明（P0-A）

本文档说明 `benchmark.py` 三种独立评测模式与 `task_evaluation.py` 12 项多步任务级评测的协议、门禁口径、隔离范围及脱敏规则。

## 一、三种单轮评测模式（`scripts/run_acceptance.py --benchmark`）

| 模式 (`--mode`) | 执行对象 | 说明 | 允许联接真实库（`--live-library`） |
|---|---|---|---|
| `retrieval_only` | `RAGService` + 重搜逻辑 | 只评估有检索来源要求的用例，输出 `recall_at_3`、`top_1`、`p50_ms` / `p95_ms` | 支持只读回放 |
| `offline_agent`（默认） | `SupportAgent.run_turn()` | 离线确定性测试主入口，记录分项指标与成功工具集合 | 支持只读回放 |
| `application_e2e` | FastAPI `POST /chat` + `GET /sessions/{id}` | 临时隔离 SQLite 下端到端验证路由响应、请求级/消息级工具审计关联与落库（`persisted_ok`）；历史回放失败直接中止并返回 `status="error"` | **禁止**（防写入真实库） |

- **工具关联与成功区分**：`application_e2e` 按当前请求前后的 `AuditLog` 增量与 `message_id` 精确关联本轮工具调用，杜绝将上一轮工具误算到当前轮次；`actual_tools` 记录调用轨迹，`succeeded_tools` 仅计入 `ok=True` 的调用，`tool_ok` 与 `route_ok` 只认执行成功的工具。
- **统计口径**：报告中的 `counts` 为各指标有效**分母**，`passed_counts` 为对应**分子**；零分母指标在汇总中返回 `null`（Python `None`）。
- **脱敏要求**：共享报告禁止输出原题、正文、原始文件名、工具实参及宿主配置文件绝对路径（`tuning` 仅保留 `fingerprint`、`embedding_backend`、`embedding_dimension` 与 `parameters`）；`reason_code` 区分 `policy_failed` 与 `knowledge_no_citation`，并通过 `reason_source`（`inferred_from_status` / `history_replay`）明示原因来源。

## 二、12 项多步任务级评测（`--task-eval`）

夹具位置：[tests/fixtures/tier2_task_eval.json](../tests/fixtures/tier2_task_eval.json)（`T01`–`T12`）。

### 任务状态与当前盘点
- `passed`：已实现任务在独立隔离库（固定文件名 `task_eval.db`，与任务 ID 解耦）+ 外部配置禁用 + HTTP 隔离环境下全部状态、逐步骤禁项、工具成功轨迹、步骤级断言、`key_assertions` 与数据库落库均通过。当前共有 **4 项**：`T07`、`T09`、`T11`、`T12`。
- `failed`：已实现任务未满足预期终态、步骤禁项违规、隐私域不符、工具失败或关键断言失败。
- `not_implemented`：对应阶段或能力尚未完整实现，**禁止计入 `passed`**。当前共有 **8 项**：
  - `T01`–`T06`（P1-A 持久化数采 E 工作流与状态检查点/确认版本机制尚未开发）
  - `T08`（P0-C `tool_guard` 工具返回不可信内容边界隔离尚未开发）
  - `T10`（实测 `conversation_context()` 直接拼接首轮全文，无法在纠正后剔除旧错误词如“波特率 9600bps”，完整多轮纠错能力尚未实现）
- `blocked`：环境不足导致无法验证，**禁止计入 `passed`**。

### 严格字段校验与语义约定
- **顶层 `privacy_scope`**：表示对任务终态**输出** `privacy_scope` 的强制断言（`"private"`、`"public"` 或 `null`）；例如纯工具计算 `T11` 与通用降级 `T12` 的输出 `privacy_scope` 为 `null`，若改为 `"private"` 将直接判失败。
- **未知断言拒绝静默通过**：`validate_task_suite` 对 `implemented` 任务严格按 `SCENARIO_CONTRACTS` 校验 `scenario`、步骤 `action` 与顺序、`expected_outcome` 键、`step_checks` 键（含 `expected_calculation` 结构化数值/`Decimal`/单位检验）以及适用的 `key_assertions`；`calculation_accurate` 必须绑定声明 `calculator` 的步骤与精确结果比较（杜绝 `13200` 匹配 `1320`）。
- **逐步骤禁项**：`forbidden` 默认检查所有步骤的回答、引用文件名与撤权错误详情，并输出 `forbidden_violation_steps`；仅当步骤显式声明 `"skip_task_forbidden": true`（如 `T07` 撤权前授权访问阶段）才跳过任务级禁项。

### 隔离范围说明
- 任务执行全程（含准备阶段资料入库与多轮对话执行）通过 `_block_external_http` 统一拦截 `httpx.AsyncClient.send` 与 `httpx.Client.send`（覆盖 `get/post/put/delete/patch/request/stream`），仅放行指向进程内 FastAPI 的 `httpx.ASGITransport`；同时在 `Settings` 显式清空外部 `llm_*`、`local_llm_*`、`public_search_api_key`、`approved_remote_payloads`、`redis_url` 与 `otel_exporter_otlp_endpoint`。
- **边界声明**：该 Python 进程内传输守卫覆盖所有通过 `httpx` 客户端发起的同步/异步外网请求；若未来引入 `urllib`、第三方 C 扩展直连或独立子进程，需配合操作系统防火墙/网络命名空间做 OS 级隔离（当前实现未覆盖 `httpx` 之外的底层 socket 直连）。

### 双口径汇报与门禁命令
- **正式门禁（全量 12 项口径，当前因 8 项待实现仅 `4/12 = 0.3333` 预期返回退出码 `1`）**：
  ```powershell
  $env:PYTHONUTF8='1'
  $env:DISABLE_SQLALCHEMY_CEXT='1'
  $env:PYTHONPATH='src;.localdeps;.localdeps\win32;.localdeps\win32\lib;.testdeps'
  python scripts/run_acceptance.py --task-eval tests/fixtures/tier2_task_eval.json --min-task-success-rate 0.90 --output .pytest-runs/tier2-task-full.json
  ```
- **开发期已实现子集门禁（4 项已实现任务 `T07/T09/T11/T12` 须 100% 通过且无关键失败，返回退出码 `0`）**：
  ```powershell
  python scripts/run_acceptance.py --task-eval tests/fixtures/tier2_task_eval.json --implemented-only-gate --min-task-success-rate 1.0 --output .pytest-runs/tier2-task-impl.json
  ```
