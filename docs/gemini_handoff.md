# SmartPV 技术支持助手交接给 Gemini

交接日期：2026-12-10。用户要求暂停开发和部署，先交接。接手时从本地工作区核对和验收，AutoDL 可以保持关闭。涉及需求、权限、资料范围或部署方式的任何不确定事项，按用户要求先确认。

## 1. 接手位置和产品目标

- 本地仓库在 `D:\agent1\projects\smartpv-support-agent`，GitHub 仓库为 `Garcia-rgb/smartpv-support-agent`。本地 `main` 的提交基线是 `6a15af7`（v1.17.1）。工作区还有大量已修改和未跟踪的文件，包括近期隐私、知识库授权及 P0 改动。先查看 `git status --short --branch` 和 `git diff --stat`，接着检查未跟踪文件。保留工作区现状，避免用 GitHub 的基线覆盖当前改动。
- 产品应能正常聊天，也能利用公司内部资料回答光伏技术支持问题。独立且明确公开的问题走 DeepSeek API。涉及隐私、使用内部上下文或分类存疑的问题走 AutoDL 上的本地 Qwen。依赖 Qwen 分类加规则判断，分类失败时采用私有路径。远程模型只接收本轮获准外发的问题和通用提示词，内部资料、附件、相关私有对话历史均须留在本地模型侧。
- 第一批知识库权限已经确认，仅管理员和用户指定的账号可见，验收先用合成资料。此前本地只读盘点有 74 份来源文档、2,284 个切片，这批资料未上传 AutoDL。真实资料导入范围须另行向用户确认。

## 2. 当前部署与本地改动

当前 AutoDL 是通过 SSH 隧道访问的私有试点。此前试点包含邀请注册、DeepSeek/Qwen 分流和逐文档授权，已做过真实模型联通和文档权限冒烟测试。历史试点回归记录为 390 项通过、1 项跳过。前端应用监听远端 `127.0.0.1:8000`，Qwen3-8B/vLLM 监听 `127.0.0.1:8001`，原隧道入口为 `http://127.0.0.1:18000/`。试点目录为 `/root/autodl-tmp/smartpv-pilot`，上次运行版本在其 `candidate-doc-access` 子目录，持久化使用 SQLite。上次有约 32 GB 显存，GPU 当前状态待重新确认。

下表描述本地工作树。最新版 P0 未部署。

| P0 项 | 已落地到本地代码 | 接手后验证 |
| --- | --- | --- |
| Key 管理 | `config.py`、`docker-compose.yml` 支持 `development`、`pilot`、`production` 凭据配置。生产从独立目录读取凭据，拒绝不安全的 POSIX 权限和符号链接，缺少有效生产凭据时停用远程模型。Compose 去掉了应用环境中的明文 Key 传递。 | 在独立试点验证文件所有者、权限、读取和轮换。此前聊中过的 Key 由用户授权后更换，测试和生产使用独立凭据。 |
| 模型上限 | `services/model_limits.py`、`services/llm.py`、`config/agent.toml` 实现每轮共享预算和截止时间、分模型输出上限、有限重试及 Qwen/DeepSeek 独立熔断。发送前用保守估算做预算预留，有供应商 usage 时另记实际值。 | 验证真实供应商的 usage、超时、限流和恢复。熔断目前是进程内状态，涉及多 worker 时需要明确共享策略。 |
| 工具权限 | `scripts/serve_unprivileged.sh` 拒绝 root、可写源码和位于发布目录内的状态目录。Docker 应用源码保持只读权限布局。开启资料 ACL 或生产配置时不再提供模拟设备状态工具。 | 用 Linux 非 root 账号验证启动、状态目录写入和源文件权限。线上试点从原 root 服务迁移仍未实施。验证给定账号授权、撤权、缓存重查、历史重放和工作台展示。 |
| 每轮 trace | `observability.py`、`services/llm.py`、`services/agent.py`、`services/agent_loop.py` 补上服务端请求编号、隐私路由、检索、模型尝试与重试、回退、工具调用及结果事件。记录可用的 token 用量、估算与耗时，审计去掉了原始工具参数。 | 用合成数据验证完整链路，同时检查日志中无原文、密码、Key 和私有工具参数。生产日志采集和告警还需配置。 |

## 3. 验证记录

- 本地 Windows 较早快照，模型治理、重试和入口限额相关测试 18 项通过。排除 MCP 模块的回归为 390 项通过、1 项跳过。首次全量尝试在收集 MCP 测试时因 `pywintypes` 导入失败。用 `site.addsitedir()` 加载 `.localdeps` 的全量补跑结果未确认，接手后重新执行。
- 此后还有模型网络异常捕获、重试 trace、工具取消 trace 和托管环境隐藏模拟工具的补丁。以当前工作树重新跑全量为准。此前 Bash 启动脚本通过 `bash -n`，Compose 配置检查和 Ruff 也曾通过。Linux 容器和非 root 启动尚未实测。
- `scripts/synthetic_pilot.py` 尚无验收报告。几百人同时使用的容量需要按真实流量模型压测，目前没有通过证据。

## 4. 建议接手顺序

1. **本地验收。** 保留所有工作区改动，核对本地分支和未跟踪文件。用项目测试环境重新跑全量及 P0 回归。若沿用 Windows `.localdeps`，通过 `site.addsitedir()` 处理其中的 `.pth`。测试仅使用合成资料及模拟凭据。验证公开问题走 DeepSeek、内部和未确定问题走 Qwen、权限撤销后无法从缓存或历史继续拿到资料。
2. **试点候选。** 本地验收通过后，和用户确认试点窗口、凭据轮换方式和部署范围。获准后在 AutoDL 准备隔离的候选目录，备份并检查可恢复性。用专用非 root 账号、受限凭据和独立状态目录启动候选。完成 DeepSeek/Qwen、合成资料授权、撤权、trace 和故障回退冒烟后，再按确认的窗口切换。候选失败时用旧服务与兼容状态回滚。
3. **上线容量。** 先明确峰值在线会话数、同时生成数、请求量，以及首 token、端到端耗时和错误率目标。以合成负载逐级测试，区分应用入口、DeepSeek 限额、Qwen 推理队列和数据库瓶颈。按压测结果推进入口 TLS、共享限流和队列、必要的 PostgreSQL/Redis 迁移、告警、备份恢复以及 GPU 不可用时的私有路径降级。扩大试点和开放生产入口由用户确认。

参考同仓库的 `docs/privacy_routing.md`、`docs/production_pilot.md`、`scripts/deployment_smoke.py`、`scripts/pilot_load.js`。交接时给 Gemini 本文和当前工作区访问权。凭据、真实资料、运行数据库及含敏感信息的日志留在原受控位置，按用户批准的方式处理。

## 5. 接手完成状态（2026-12-11）

- 本地工作区已完成 4 项 P0 治理改动与合成试点验证（`synthetic_pilot.py`、`deployment_smoke.py`、Ruff 零告警、全量 pytest 通过）。
- 已新增并验证数采 E（SmartLogger E）对话式配置改包功能（[oam_models.py](../src/support_agent/services/oam_models.py)、[oam_pack.py](../src/support_agent/services/oam_pack.py)）及本地数采 E 资料库入库，版本号更新至 **v1.18.0**。
