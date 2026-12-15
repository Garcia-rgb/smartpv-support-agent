# SmartPV 技术支持 Agent 当前进度同步（供 Codex 评审）

同步日期：2026-12-11  
对应交接基线：`docs/gemini_handoff.md`（交接日 2026-12-10，基线 `6a15af7` / `v1.17.1`）

---

## 1. 当前版本与代码基线

- **仓库与分支**：`D:\agent1\projects\smartpv-support-agent`（`Garcia-rgb/smartpv-support-agent`，`main`）
- **最新提交**：`a7bfcc1`（**v1.18.0**，已推送至 `origin/main`）
- **版本说明与文档同步**：已更新 `src/support_agent/__init__.py`、`README.md`、`CHANGELOG.md`、`docs/production_pilot.md`、`docs/privacy_routing.md` 和 `docs/gemini_handoff.md`。
- **安全排除确认**：`.env`、`support_agent.db`、`knowledge_base/`、`.backups/`、`.logs/` 均在 `.gitignore` 外，未进入 Git 历史，也未包含任何凭据或私钥。

---

## 2. 已完成事项与验收结果

### 2.1 四项 P0 生产治理加固（本地验收通过）

- **凭据管理**：`development` / `pilot` / `production` 环境目录隔离加载与权限校验，Compose 去除明文 Key。
- **模型上限与准入控制**：`services/model_limits.py`、`services/admission.py`、`config/agent.toml` 落地单轮共享 token 预算、超时保护、Qwen/DeepSeek 独立熔断与并发准入。
- **权限与托管环境隔离**：`scripts/serve_unprivileged.sh` 支持 Linux 非 root 只读源码部署；启用资料 ACL 或生产配置时隐藏模拟设备工具。
- **可观测性与负载校验**：`observability.py` 补齐 `request_id`、`privacy_decision`、`knowledge_retrieval`、`model_attempt`、`model_fallback`、`tool_call`、`turn_outcome` 脱敏 trace；本地跑通 `scripts/synthetic_pilot.py`（`smoke` 20/20 请求 200 OK、备份恢复一致、日志无敏感明文泄露）。

### 2.2 数采 E（SmartLogger E）对话式改包功能

直接在主聊天框 `POST /input`（[static/index.html](file:///D:/agent1/projects/smartpv-support-agent/static/index.html) 支持按钮、拖拽、粘贴上传 `.tar.gz`/`.xlsx`/`.csv`/图片）完成改包并直接在对话气泡内返回下载卡片，不另开独立页面或表单：

- **纯 Python 多厂家点表编译器**（[oam_models.py](file:///D:/agent1/projects/smartpv-support-agent/src/support_agent/services/oam_models.py)）：
  - 不依赖本机 Java 或上位机 JAR，直接把多厂家南向 `.xlsx` 编译为运行时 `backup/point/{n}.xml`。
  - 使用当地 **5 份不同厂家真实点表**（华为 `SUN2000_3.0` / `5.0`、阳光 `SG100-150K系列_V1.1.29`、锦浪 `JDZGL80K-230K_V05` / `JDZGL_BD7`，合计 **1,489 个运行 Tag**）与上位机原生导出的运行 `.xml` 逐标签比对：**差异为 0**。
- **改包流水线与安全回读校验**（[oam_pack.py](file:///D:/agent1/projects/smartpv-support-agent/src/support_agent/services/oam_pack.py)、[main.py](file:///D:/agent1/projects/smartpv-support-agent/src/support_agent/main.py)）：
  - 完整保留原包证书与 `cert_requests` 软链接，仅更新 `south_device.xml`、嵌套 `{esn}_device_list.tar.gz`、`logger_device.xml` `<SouthInfo>`、`PointSelectionQueryConfig.json`、两路北向 `sgcc.yaml` / `sgcc_trd.yaml`、`YC_Synthetic.csv` / `YX_Synthetic.csv` 合成公式及 `algo_yaml`（`XN.yaml` / `XN-algo.yaml`）。
  - 群调控制点严格筛选 `Type=7` 可写遥调点，防止误绑 `Type=1` 遥测只读点。
  - 支持同会话多轮对话增量微调（如 `"把NB02的通讯地址改成12，容量改成110kW"`），下载接口 `/oam-packages/{package_id}` 按用户账号严格隔离，拒绝包含 `..` 路径穿越的异常归档。
- **测试与真实数据实测结果**：
  - 全量后端测试：**400 passed, 1 skipped（0 失败）**；前端 JS 契约测试：**6/6 通过**；`src` 及 [test_oam_pack.py](file:///D:/agent1/projects/smartpv-support-agent/tests/test_oam_pack.py) Ruff 检查通过。
  - **阳光 15 台无 SN 扩包回归**：自动按合同 `型号×数量` 展开 `NB01–NB15`、重算不重叠 `StartAddress` 与 `55001–55015` 告警地址、更新 `YC_Synthetic.csv` 与 `XN.yaml` / `XN-algo.yaml`。
  - **真实场站包 + 真实 Excel / 截图 OCR 实测**：使用真机底包 `CLD2611E3R90142TF`（87 条目）+ 滁州 11 台设备表/现场截图 + 滁州 4 表北向点表，自动调用本地入库型号库，双通道各生成 **184 点、0 未匹配**；已修复 RapidOCR 多行单列拆表造成的识别错位，11 台设备型号、通讯地址（`7,6,4,5,3,2,1,8,9,10,11`）和 ESN 均 100% 还原。

### 2.3 本地数采 E 资料库与向量检索（仅保留在本机）

- 本地 `knowledge_base/数采E/` 已整理入 **17 份**南向型号 `.xlsx` 点表（`scan_model_library` 均正常加载）、**2 份**北向点表样例与 **5 份**指导书/对点规范（已切分为 **106 个文本块**，`onnx:512` 入库本机 `support_agent.db`）。
- 实测语义检索（如群调群控容量定值点位）Top 3 全部命中新入库资料。

### 2.4 AutoDL 无卡模式（CPU-only）部署与冒烟验收

- **备份与部署**：原 `/root/autodl-tmp/smartpv-pilot` 的 `support_agent.db` 及凭据文件已备份至 `/root/autodl-tmp/smartpv-pilot-backup-20261211/`（`chmod 700`）；代码拉取 `a7bfcc1` 至 `/root/autodl-tmp/smartpv-v1.18.0`，更新安装 `smartpv-support-agent-1.18.0` 至试点 `venv`。
- **运行与冒烟**：screen 会话 `1258.smartpv-pilot` 在 `127.0.0.1:8000` 运行正常，`/ready` 返回 `{"status":"ready","version":"1.18.0","instance":"b35beabaf991c176"}`；试点 `venv` 已验证可导入 `oam_models`、`oam_pack`、`rapidocr`、`pyyaml` 等模块；使用临时隔离库跑通 `scripts/deployment_smoke.py --version 1.18.0 --ocr-image ... --seed-synthetic`（`/`、`/health`、`/ready`、OCR、合成检索与点表导出全部 200 OK，未污染真实库）。
- **无卡模式模型边界**：由于当前无 GPU 未启动 `Qwen3-8B`（`127.0.0.1:8001`），按安全路由规则 `/health` 中 `local_llm_enabled`、`public_chat_enabled`、`llm_enabled` 均保持 `false`（外发阻断）；本地 `knowledge_base/数采E/` 也尚未上传至 AutoDL。

---

## 3. 待与 Codex 探讨的下一步决策点

1. **是否将数采 E 改包封装注册为标准业务 Skill（`oam_pack`）**
   - 现状：[business_skills.py](file:///D:/agent1/projects/smartpv-support-agent/src/support_agent/services/business_skills.py) 目前只注册了 `point_table`（拦截+表单）和 `site_troubleshooting`（用户事实账本+注入 `SKILL.md`）；数采 E 改包目前直接挂在 [main.py](file:///D:/agent1/projects/smartpv-support-agent/src/support_agent/main.py) 的 `POST /input` 流程里。
   - 建议方案：采用 **“规范层 + 确定性工具层”** 封装——新增 `src/support_agent/business_skills/oam_pack/SKILL.md` 并注册进 `SKILLS`，使纯文字咨询数采 E 接入时也能加载规范引导并统一记录 `business_skill_activated` 审计日志，实际改包继续走 `oam_models.py` / `oam_pack.py` 确定性执行（必要时可另行导出通用 `SKILL.md` + 脚本包供外部 Agent 复用）。
2. **AutoDL 有卡切换与资料同步策略**
   - 待 GPU 实例恢复后拉起 `Qwen3-8B`（`127.0.0.1:8001`），恢复 DeepSeek/Qwen 自动分流与私有问答。
   - 确认哪些通用南向型号 `.xlsx` 需要同步到 AutoDL（公开厂家点表 vs 客户私有点表/项目文件）。
3. **非 root 运行迁移与正式库升级**
   - 评估何时将 AutoDL 试点从 `/root` 下的 screen 进程迁移到 `scripts/serve_unprivileged.sh` 非 root 只读目录布局，并完成真机现场导入验证（通讯、遥信极性与主站 AGC/AVC 遥调回执联调）。
