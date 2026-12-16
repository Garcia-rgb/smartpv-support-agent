# 部署说明

[README](../README.md) 讲的是「怎么在开发机上跑起来」，这份讲「怎么把它放到一台服务器上、怎么升级、怎么回滚」。
内容全部对应仓库里实际存在的文件与命令，没有设想中的组件。

## v1.20.0 适用范围

| 场景 | 数据库 | 当前验证范围 |
|---|---|---|
| 本地开发 | 默认仍为 SQLite | 历史过渡路径，不能据此确认 PG 兼容 |
| 源码试点 | PostgreSQL 16 + pgvector | 一次性空库、单 Worker 启动、合成消息读写 |
| 正式部署 | 目标为 PostgreSQL + Redis | 等待备份恢复、打包与多 Worker 联测 |

## 安装和启动

使用与目标版本相同的源码检出目录。当前 wheel 和 Docker 构建清单没有完整收录根目录的迁移资源，尚不能单靠安装包执行本页流程。Compose 使用持久化卷，不能作为一次性验收环境。

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install -e .
```

先按下文配置环境和迁移数据库，再用受限运行账号执行自检并启动单进程。默认仅监听本机。接入代理前验证身份认证、密钥与日志脱敏。

```powershell
smartpv-agent doctor --strict
smartpv-agent serve --host 127.0.0.1 --port 8000
```

## 配置注入

配置从环境变量读，也可以放 `.env`（`config.py` 的 `env_file`）。生产建议用环境变量或密钥管理服务注入，
不要把 `.env` 复制到服务器上——它已经在 `.gitignore` 里，说明它不该离开开发机。

| 变量 | 生产取值 | 说明 |
|---|---|---|
| `CONFIRMATION_SECRET` | 随机值，≥32 字节 | **必改**。默认值 `development-only-secret` 只适合本地，泄漏等于令牌可伪造 |
| `DATABASE_URL` | `postgresql+asyncpg://user:pass@host:5432/db` | 未配置时仍默认 SQLite，试点需显式配置 |
| `REDIS_URL` | `redis://host:6379/0` | 多 worker 必配 |
| `APP_ENV` | `production` | 生产启用配置校验，试点和生产均禁止自动建表 |
| `PRIVACY_ROUTING_ENABLED` | `true` | 普通/隐私资料分流；生产部署必须显式开启 |
| `ALLOW_REMOTE_LLM` | 默认 `false` | 仅普通资料获准外发后设为 `true` |
| `LOCAL_LLM_BASE_URL` / `LOCAL_LLM_MODEL` | 本机回环地址与模型名 | 保留的本地模型配置；当前隐私问答并不因此改走本地 |
| `PUBLIC_SEARCH_API_KEY` | 可留空 | 隐私问题本地无依据时，用安全短查询查公开网页 |
| `LLM_BASE_URL` / `LLM_MODEL` / `LLM_API_KEY` | 三项**同时**非空 | 缺一项就退回本地规则模型 |
| `EMBEDDING_BACKEND` / `EMBEDDING_MODEL_PATH` / `EMBEDDING_DIMENSION` | **与建库时一致** | 换后端必须重建索引，否则向量空间对不上 |
| `RETRIEVAL_CORPUS_ID` | 与导入时一致 | 留空表示检索全部语料 |
| `RATE_LIMIT_REQUESTS` / `RATE_LIMIT_WINDOW_SECONDS` | 按容量定 | 0 表示不限流 |
| `MAX_UPLOAD_BYTES` | 与反向代理的 `client_max_body_size` 对齐 | 默认 5MB |

生成密钥：

```powershell
python -c "import secrets; print(secrets.token_urlsafe(32))"
```

## 数据库

### 复现空库验证

在干净的开发环境安装开发依赖并启动本机 Docker（确认 `pgvector/pgvector:pg16` 可用）。运行 `python -m pytest -q` 时，共享数据库测试夹具会自动启动本轮唯一的隔离 PostgreSQL 16 + pgvector 容器、用真实 Alembic 迁移初始化模板库，并为每条用例克隆独立测试库；运行 `python -m pytest -q tests/test_pg_b1_pg01.py tests/test_pg_b1_pg02.py` 也会各自使用一次性隔离容器。测试不会读取本机 `.env`、真实业务库或 `TEST_POSTGRES_URL`，缺少 Docker 时数据库测试会明确失败。详见 [PG01 复验](tier2_p0b_pg01_review_codex.md)。

### 首次初始化独立空库

仅适用于已确认的空白试点库。用进程环境变量 DATABASE_URL 注入迁移账号连接，使用 postgresql+asyncpg 驱动，避免将口令写入命令行和版本库。确认目标主机、端口、库名和扩展权限。将 EMBEDDING_BACKEND 和 EMBEDDING_DIMENSION 同时传给迁移进程和服务。已验组合为 hash 与 384。

```powershell
python scripts/migrate.py
if ($LASTEXITCODE -ne 0) { throw "迁移失败，停止启动" }
python scripts/check_schema.py --json
if ($LASTEXITCODE -ne 0) { throw "结构校验失败，停止启动" }
```

预期版本为 0001_initial_schema，18 张业务表，ok 为 true。切换至独立运行账号，仅授予模式使用权、所需业务表读写和 alembic_version 读取权限。重跑结构检查后启动服务。版本错误时检查迁移历史，禁止靠手改版本号绕过检查。

已有数据的库不适用上述空库流程。[PG02](tier2_p0b_pg02_final_review_codex.md) 已验证额外唯一约束、未声明的过滤条件及数据库默认值漂移。结构合格不代表历史数据完整，不能单凭 ok 自动纳管旧库。不要对历史 SQLite 文件执行原地迁移。

### 隔离备份与恢复演练

> [PG03 隔离验收通过](tier2_p0b_pg03_review_codex.md)。仅限独立开发环境和演练自建资源。检查退出码、总结果和清理明细。容器核对运行标签，匿名卷按挂载清单逐名核实。清单持续查询失败时即使容器已删除，仍判定清理未验证，演练失败。

确认本机 Docker Engine 与 `pgvector/pgvector:pg16` 镜像可用后，可运行单命令完成 PostgreSQL 隔离备份、独立空库恢复、业务与 ORM 层回读校验以及故障注入演练（不连接真实库、不加载 `.env`、不挂载已有数据卷）：

```powershell
python scripts/pg_restore_drill.py --json
```

该工具使用一次性容器（前缀 `smartpv-b1pg03-`）与 `template0` 独立空库，恢复参数固定为 `pg_restore --single-transaction --exit-on-error --no-owner --no-privileges`。演练通过证明归档结构、向量与关系数据可正确还原并经应用层回读，但**不恢复原库角色所有者与 `GRANT`/`REVOKE` ACL**，也不替代生产库跨主机灾备、并发写入压测或真实权限切换验收。

## 语料

语料既不进仓库也不进镜像（它随资料更新而变，也可能含内部材料）。容器起步时知识库是空的，要显式导入：

```powershell
# 整批分卷（需要目录里有 index.json 与 知识库分卷/）
python scripts/ingest_smartpv.py --source "<资料目录>" --reset

# 零散单份（docx / md / txt）
python scripts/ingest_document.py --file "<文件>" --dry-run   # 先预览章节切分
```

容器模式是从宿主机把语料导进映射出来的端口：

```powershell
# 从受控环境注入指向目标库的 DATABASE_URL，核实实例后再执行重建
python scripts/ingest_smartpv.py --source "<资料目录>" --reset
```

**这四种情况下必须重建索引**（`--reset`）：

| 情况 | 原因 |
|---|---|
| 换了 `EMBEDDING_BACKEND` 或维度 | 向量空间不同，新旧向量不可比 |
| 改了切块参数 `CHUNK_SIZE` / `CHUNK_OVERLAP` | 切块只影响新导入的文档，旧文档按校验和整份跳过 |
| 改了行业标签抽取规则 | 导入按校验和去重，内容没变就不会更新元数据 |
| 改了列名或表结构 | 先 `check_schema.py`，再重建 |

导入完成后**清一次缓存**：宿主机导入不会通知正在运行的服务，语料代次没变，300 秒 TTL 内仍会读到旧结果。

```powershell
docker compose exec redis redis-cli FLUSHALL
```

## 反向代理

`/chat` 一次请求可能触发多轮模型往返，耗时远超普通接口。Nginx 示例：

```nginx
server {
    listen 443 ssl;
    client_max_body_size 5m;          # 与 MAX_UPLOAD_BYTES 对齐

    location / {
        proxy_pass http://127.0.0.1:8000;
        proxy_set_header Host $host;
        proxy_set_header X-Real-IP $remote_addr;
        proxy_read_timeout 120s;      # 默认 60s 会在长回答上截断
        proxy_send_timeout 120s;
    }
}
```

**首次部署需建立管理员账号。** 在应用工作目录运行 `python scripts/create_admin.py --generate`，保存只显示一次的密码。
页面登录后服务端签发 HttpOnly 会话 Cookie；聊天、会话、导入和评测接口均按服务器验证的身份授权。
admin 可在页面的「管理用户」创建、停用和重置 user 账号；user 只能使用问答、刷题、反馈、工单和自己的会话。
生产环境仍需使用 HTTPS，并设置随机的 `CONFIRMATION_SECRET`。见 [SECURITY.md](../SECURITY.md)。

## 健康检查

```powershell
curl -f http://127.0.0.1:8000/health
```

返回的每个字段都对应一类故障：

| 字段 | 看什么 |
|---|---|
| `version` | 升级后确认跑的确实是新版本，别靠记忆 |
| `embedding_backend` / `embedding_dimension` | 与建库时不一致 → 检索结果不可解释，需要重建索引 |
| `cache.degraded` | `true` 表示 Redis 不可达、已熔断降级。**接口仍可用**，但命中率与限流额度都会打折 |
| `llm_enabled` | `false` 表示在跑本地规则模型，回答质量与线上不同 |
| `rate_limit` | 当前生效的额度 |

容器与 compose 都已内置 healthcheck；K8s 里可以直接用它当 liveness 探针。

## 上线检查清单

- [ ] `CONFIRMATION_SECRET` 已换成随机值，不是默认的两个占位值
- [ ] `.env` 没有进仓库、也没有打进镜像
- [ ] `smartpv-agent doctor --strict` 全绿
- [ ] `scripts/check_schema.py` 两侧都没有漂移
- [ ] `/health` 的 `embedding_backend` / `embedding_dimension` 与建库时一致
- [ ] 语料已导入，`doctor` 报出的文档与片段数符合预期
- [ ] 已创建 admin 账号，能登录、修改密码，未登录业务请求返回 401
- [ ] 代理超时 ≥ 120s，`client_max_body_size` 与 `MAX_UPLOAD_BYTES` 对齐
- [ ] 跑通一次冒烟：知识问答返回 `completed` / `knowledge`，写操作返回 `pending_confirmation`

## 升级与回滚

[PG03](tier2_p0b_pg03.md) 已在临时容器验证正常恢复与事务回滚，限本轮合成样本。已有数据的升级尚未通过本版本验收。先记录应用提交、数据库版本和向量维度。安排停写窗口并用 pg_dump 备份 PostgreSQL，在独立空库完成 pg_restore 演练，核对消息、关联、时间及附件哈希。SQLite 历史数据须保留一致快照，WAL 模式下单独复制主文件可能遗漏已提交的数据。

演练通过后才制定实际切换计划。升级失败时停止写入，核对旧应用和数据库版本兼容性，再恢复匹配的应用与已验证的数据副本。保留失败现场与原备份。共享 Redis 不得整库清空。
