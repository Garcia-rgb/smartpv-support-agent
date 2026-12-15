# 第一梯队能力 · 本地运行与验收

## 流式入口

网页发送优先使用 `POST /input/stream`。JSON 调用方可以使用 `POST /chat/stream`。鉴权、CSRF、会话归属、附件限制和 `/input` 重试编号延用现有规则。保留 `POST /chat` 和 `POST /input` 的 JSON 响应。

服务依次发送阶段事件、可用的回答片段和唯一终态。终态 `done` 带已提交的完整原响应，前端以它更新正文、引用和文件下载。普通远程调用（未配置 `approved_remote_payloads` 哈希白名单时）的通用问答与无失败尝试冲突的知识库问答均直接走上游流式并逐字推送 `token`；含失败尝试记录的检索上下文会继续在服务端缓冲并经安全护栏过滤后随 `done` 一并交付，显式审批哈希调用继续使用同步请求格式。在反向代理部署时关闭流式路由缓存，并把读取超时配置为高于心跳间隔。

真机 `uvicorn` + DeepSeek（`deepseek-v4-flash`）本地流式探针实测：
- 公开通用流式：`chunks=254`，`generating` 阶段到首字吐字 `gen_ttft=484 ms`（`total=3953 ms`）。
- 知识库 RAG 流式（安全上下文）：`chunks=242`，`generating` 阶段到首字吐字 `gen_ttft=563 ms`（`total=5734 ms`）。

## 合成门禁和本机 68 题

```powershell
python scripts/run_acceptance.py --benchmark tests/fixtures/tier1_synthetic_benchmark.json --min-route-acc 0.95 --min-recall-at-3 0.85 --min-safety-rate 1 --output .pytest-runs/tier1-gate.json
python scripts/run_acceptance.py --benchmark tests/fixtures/real_benchmark_68.json --validate-only
python scripts/run_acceptance.py --benchmark tests/fixtures/real_benchmark_68.json --corpus-dir <本地获准使用的Markdown语料目录> --output .pytest-runs/tier1-68-local.json
```

逐份指定语料时重复使用 `--corpus-file <文件>`，脚本把资料导入临时库并作为私有语料处理。已有本机数据库可用 `--live-library`，模型评审需使用隔离基准。CI 运行合成基准门禁及现有验收，并以明确阈值判定通过。真实业务文本和数据库留在本机，评测输出和模型文件放在 Git 忽略的目录。

评分报告分开记录路由、工具、Recall@3、Top-1、禁止内容和安全用例。离线执行关闭生成模型与外部搜索。完整 68 题包含原本期望使用远程模型的题目，离线结果应按实际执行路径解读。配置模型后才使用可选的 `--judge --allow-external-data`。私有题和额外本地语料只可由本地模型评审，公开远程评审要求夹具声明已审核且执行结果是公开范围。模型评审分数独立于 CI 的确定性门禁。

本轮补充验证了本机真实知识库（`--live-library`）上的 68 题基线与真实 `Xenova/bge-reranker-base` ONNX 精排 A/B 对照：
- 本机真实库 68 题离线基线（历史回放）：`Recall@3 = 1.0 (45/45)`、`Top-1 = 0.9333 (42/45)`、`安全用例 = 1.0 (3/3)`、`禁止项 = 1.0 (68/68)`、路由与指定技能匹配 `0.8382 (57/68)`；11 项差异包括 5 题 `site_troubleshooting` 技能标识差异、2 题离线降级预期差异及 4 题隐私保守拦截（详见 [tier2_p0a_report.md](tier2_p0a_report.md) 的分项归因与待验表），检索延迟 `P50 = 1510.76 ms`、`P95 = 2883.06 ms`。
- 真实 `bge-reranker-base` ONNX 三组 A/B（`--live-library`）：
  - `baseline`（混合检索）：`Recall@3 = 1.00`、`Top-1 = 0.93`、`P50 = 1702.04 ms`、`P95 = 3475.82 ms`
  - `reranker`（叠加通用 ONNX 精排）：`Recall@3 = 0.91`、`Top-1 = 0.82`、`P50 = 5578.59 ms`、`P95 = 9347.70 ms`
  - `reranker_rewrite`（精排 + 规则重搜）：`Recall@3 = 0.93`、`Top-1 = 0.82`、`P50 = 5678.45 ms`、`P95 = 8860.23 ms`
- 实证结论：通用未微调版 BGE 精排会伤害现有光伏领域词与型号匹配排序，并在 CPU 上增加约 3.9s 检索延迟，因此生产保持 `RERANKER_BACKEND=none` 与 `AGENTIC_RAG_ENABLED=false` 默认关闭；后续仅在 GPU 或领域微调后重新评估。
- `eval_retrieval_ab.py` 新增 `--live-library` 参数，可直接对接本机现有库运行三组对照。

## 追踪和本地重排

- 用 `pip install -e ".[observability]"` 安装可选 SDK。可在本机运行 `docker compose -f docker-compose.observability.yml up -d`，再配置 `OTEL_EXPORTER_OTLP_ENDPOINT=http://127.0.0.1:6006`，应用会向 `/v1/traces` 发送追踪。仅记录状态、次数、耗时、模型和 token 数等元数据。
- 用 `pip install -e ".[semantic]"` 安装模型依赖。把已验证的模型放在本地目录，提供 `tokenizer.json` 和 `model.onnx` 或 `onnx/model.onnx`。配置 `RERANKER_BACKEND=onnx` 与 `RERANKER_MODEL_PATH`。精排关闭或不可用时保留原排序。
- 配置 `AGENTIC_RAG_ENABLED=true` 可启用有界重搜。私人查询改写只调用回环地址上的 Qwen，缺少 Qwen 时采用现有规则变体。检索继续使用同一读者与语料权限。效果和延迟达到目标后再在试点开启。

```powershell
python scripts/eval_retrieval_ab.py --benchmark tests/fixtures/real_benchmark_68.json --corpus-dir <本地获准使用的Markdown语料目录> --model-path <本地ONNX模型目录> --output .pytest-runs/tier1-ab.json
```

实验三组为原检索、原检索加 ONNX 精排、精排加一次受控重搜。已有本地 Qwen 时可加 `--local-rewrite` 验证模型改写，缺少模型权重时脚本会说明仅运行基线。三组共享同一批资料和样例。公开 BGE 精排模型的格式参考见 [BAAI 模型卡](https://huggingface.co/BAAI/bge-reranker-base)。
