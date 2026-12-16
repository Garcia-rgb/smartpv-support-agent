# SmartPV Linux 试点与正式发布

v1.20.0 试点启动前必须先独立完成数据库迁移。当前仅验证了源码检出目录与一次性 PostgreSQL 实例，详见[部署说明](deployment.md#数据库)。[PG03](tier2_p0b_pg03_review_codex.md) 只验证合成数据的同机恢复，实际备份和异机恢复仍须单独验收。下方历史试点脚本仍使用 SQLite，尚未验收新版本的自动部署。请勿直接用于已有业务库。

## AutoDL 个人验证

在锁定提交的 Linux 检出目录运行 `bash scripts/autodl_pilot.sh`。脚本使用独立的
`/root/autodl-tmp/smartpv-pilot`，启动 screen 会话 `smartpv-pilot`，监听
`127.0.0.1:8000`。远程推理和公开搜索关闭。系统盘上的旧项目和模型无需迁移。
首次创建的管理员密码只保存在状态目录的 `initial-admin-password`，文件权限为 0600。
用 SSH 隧道转发到本机浏览器，首次登录后修改密码。
在状态目录放入仅管理员可读的 `registration-invite-code` 文件并重启，可开启邀请码注册。
注册只创建普通账号。删除或替换邀请码文件后重启，可关闭注册或轮换邀请码。

无卡模式下可设置 `SMARTPV_PILOT_WITH_OCR=0`，先安装基础依赖。
- **无卡模式（CPU-only）适用范围**：代码部署、依赖安装、Web 服务启动、ONNX 语义检索、RapidOCR 图片识字以及**数采 E 对话式改包**（纯 Python 编译 + DeepSeek API）均无需本地 GPU，可先无卡开机完成部署与基础验收。
- **有卡模式（GPU）适用范围**：仅在需要拉起本地 `Qwen3-8B`（vLLM 监听 `127.0.0.1:8001`）承担“内部隐私资料问答”与“本地 Qwen 自动隐私分流”时才必须使用 GPU。
设置 `SMARTPV_PILOT_INDEX_URL` 可选可信 HTTPS 源。
用通过验收的环境导出依赖版本，并由 `SMARTPV_PILOT_CONSTRAINTS` 指定约束文件以复装。
基础部署之后安装 OCR 依赖、重启试点服务，再补做图片冒烟。
`python scripts/deployment_smoke.py --version 1.20.0` 检查登录、会话持久化、请求重试去重、
刷题和点表生成。传入 `--ocr-image` 可增加一张合成 PNG 的图片识别验收。
个人联调的隔离库可加 `--seed-synthetic` 检查带引用的回答。

## AutoDL 有卡时接入 Qwen3-8B

本机已存在 Qwen3-8B 权重和 vLLM 环境。GPU 开机后，先通过 `nvidia-smi` 核对显存，
从已有虚拟环境启动 vLLM，模型只监听服务器回环地址。

```bash
cd /root/autodl-tmp/smartpv-pilot
screen -L -Logfile "$PWD/qwen-vllm.log" -dmS smartpv-qwen \
  env HF_HUB_OFFLINE=1 TRANSFORMERS_OFFLINE=1 VLLM_NO_USAGE_STATS=1 \
  /root/autodl-tmp/industrial-agent/.venv/bin/vllm serve /root/autodl-tmp/models/Qwen3-8B \
  --host 127.0.0.1 --port 8001 --served-model-name qwen3-8b \
  --gpu-memory-utilization 0.78 --max-model-len 8192 --max-num-seqs 8 --enforce-eager
curl -fsS http://127.0.0.1:8001/v1/models
```

确认 Qwen 已就绪后，从候选源码目录启动试点，设置
`LOCAL_LLM_BASE_URL=http://127.0.0.1:8001/v1` 和 `LOCAL_LLM_MODEL=qwen3-8b`。
应用身份及配置问题由服务端回答，通用问答可走本地模型并携带同一会话的近期上下文。
内部资料问答保留检索和引用。

在状态目录旁的私有目录配置 `/root/autodl-tmp/.smartpv-credentials/llm_api_key` 后，
重启启用自动分流。目录权限为 0700，文件权限为 0600，进程环境仅传凭据目录路径。
Qwen 先在本地判断文字是否明确公开，同时应用敏感字段和会话边界规则。只有通过检查的
独立通用问题才发给 DeepSeek，出站请求只包含本轮问题和通用系统提示。附件、内部资料、
旧会话及进入内部路径的会话保留在本地，分类失败或不确定时也走本地。
移除该文件后重启可关掉自动分流。密钥需排除在源码、镜像及备份之外。

## 凭据轮换、模型护栏和非 root 运行

- 新部署设置 `SMARTPV_SECRETS_DIR` 与 `SMARTPV_CREDENTIAL_PROFILE`。目录按
  `development`、`pilot` 和 `production` 分开，每个子目录各放一份
  `llm_api_key`。生产只读取 `production/llm_api_key`，缺少文件时关闭远程生成。
  非 root 部署可用管理员所有的 0750 目录与 0640 文件，读取权限只给 SmartPV 专用组。
  Compose 可用部署覆盖文件将凭据根目录只读挂载到容器，环境中只设置挂载路径和环境名。
- 计划轮换时，在隔离环境用合成公开问题验证新 Key。将新文件放到目标的同一目录，
  设定权限后原子替换，重启应用并核对公开问答，再撤销旧 Key。确认发生泄露时先撤销，
  排查账单和用量期间由 Qwen 承接。若计划切换失败且旧 Key 未泄露、未撤销，
  恢复旧文件并重启。恢复过程同样保持文件权限，旧副本撤销后从凭据目录移走。
- `MODEL_INPUT_MAX_BYTES` 默认 32768，`MODEL_TURN_TOKEN_BUDGET` 默认 65536。
  公共 API 默认每次最多生成 512 token，Qwen 维持原有的 384 上限。
  单轮 HTTP 请求共享预算和截至时间。输入按请求体 UTF-8 字节作保守估算，
  有供应商用量时按实际结算。没有用量或请求结果不明时保留预留 token。
  模型熔断按端点和模型分别计数，默认连续 5 次传输或服务失败打开 30 秒，
  冷却后只放一个探测请求。状态与额度按进程计算，多 worker 部署前需另行验证。
- 日志使用服务端请求编号关联 `privacy_decision`、`knowledge_retrieval`、
  `model_attempt`、`model_fallback`、`tool_call` 与 `turn_outcome`。
  `model_attempt` 带用途、模型、耗时、重试顺序和 token 字段。供应商不报用量时字段为
  `null`，可用估算字段区分。工具只记录允许的名称和结果类型。
- 在 Linux 上将发布目录设为管理员所有且只读，把数据、日志与备份放在服务账号可写的
  独立目录。用专用非 root 账号运行 `scripts/serve_unprivileged.sh`，设置
  `SMARTPV_RELEASE_DIR`、`SMARTPV_STATE_DIR` 和 `SMARTPV_PYTHON`。
  启动后检查实际 UID、日志写入、备份恢复和资料访问，确认服务账号无法写源码。
  注意 AutoDL 上当前的源码和数据在 `/root` 下，切换前先做独立迁移演练。
  启用逐账号资料授权的实例不会提供演示设备状态。实际接入设备平台前另行配置只读授权。

## 试点入口和发布配置

取得允许员工使用的入口和实例资源后，使用 Compose 的 PostgreSQL、Redis 和 HTTPS 反向代理。
保持数据库和 Redis 为私有网络服务。代理上传限制应覆盖多文件上传 20 MB 上限及 multipart
封装，代理超时应覆盖应用输入超时。使用唯一数据库和签名密码，基线检查使用
`scripts/check_schema.py`、`/health`、`/ready` 和已认证冒烟。
部署新版本前，在试点数据库副本上验证结构变更及回滚。

Compose 默认 `APPROVED_REMOTE_PAYLOADS=[]`，表示外发阻断。需要远程生成时，
只将经过审核的完整 JSON 请求体通过 `remote_payload_sha256` 计算摘要，
再把摘要写入部署环境的 JSON 数组。任何问题、资料、历史或模型参数的改动都会改变摘要。
内部问答和内部刷题使用私有模型或本地检索，公开网页搜索在受控模式关闭。
已有本地安装在未指定该变量时沿用旧行为。

`OCR_MAX_IN_FLIGHT`、`POINT_TABLE_MAX_IN_FLIGHT` 和 `MODEL_MAX_IN_FLIGHT`
默认分别为 1、2 和 4，按应用进程计数。超额文件工作返回 429 和重试时间。
多进程总模型额度按进程数乘以每进程配置计算，部署时应保留模型服务容量。
`OCR_CPU_THREADS` 默认每个 OCR 槽位使用 1 个 ONNX 推理线程，按目标 CPU 配额压测后再调整。

## 负载验收和恢复

仅对有独立测试库的准生产环境运行 `scripts/pilot_load.js`。
用 `SMARTPV_TEST_URL` 指定入口，`SMARTPV_TEST_ACCOUNTS` 指向仅测试用途的
账号 JSON 数组文件（对象字段为 `username` 和 `password`），
`SMARTPV_TEST_PNG` 指向可被 OCR 识别的合成 PNG。先跑
`SMARTPV_LOAD_PROFILE=smoke`，再使用 30 个普通测试账号分别跑 `steady` 和 `burst`。
由独立客户端施压。保留 k6 的各业务 P95、错误、繁忙和丢弃迭代指标，同时记录 CPU、
内存、数据库连接、Redis 状态和模型服务的用量。突发测试把 429 和 503 单独计入繁忙率，
结束后再次检查就绪状态。先替换模型供应商做系统容量测试，再用获准数据测试真实模型。

每天对 PostgreSQL 做 `pg_dump --format=custom`，并备份同批知识库原件、点表字典及配置。
发布前在新开隔离数据库用 `pg_restore --exit-on-error` 演练，然后连接隔离应用，
验证登录、会话、资料引用和点表字典。只在结果核对完成后开放新版本。
先按 30 人部门试点收集一周用量，再以试点流量设定正式目标并分批开放。
