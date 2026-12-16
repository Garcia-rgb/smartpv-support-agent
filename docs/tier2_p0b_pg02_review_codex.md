# B1-PG02 独立验收｜2026-12-16

> 2026-12-16 [最终复验已通过](tier2_p0b_pg02_final_review_codex.md)。以下为当时记录。

**部分通过，退回 PG02。** [任务卡](tier2_p0b_pg02.md) · [Gemini 交付](tier2_p0b_pg02_report.md) · [首张返修卡](tier2_p0b_pg02_r1.md)

复验基线为 snapshot/gemini-2026-12-11 上 b018e1c 的未提交工作区。Gemini 修改 migrations_support.py、迁移测试和更新日志，新增 PG02 测试和报告。agent_workflow.md 是此前协作约定调整。0001 没有变更，无暂存。未授权提交、推送或部署。

## 独立反例

在 tests/test_pg_b1_pg02.py 的一次性容器和临时工作目录中执行，使用真实 scripts/migrate.py、scripts/check_schema.py --json 和应用 lifespan。两个额外容器均从空库初始化，hash 384，随机凭据，无业务数据。下文的生产模式仅指测试进程的 APP_ENV。干净库检查退出 0，diffs 为空，两种模式均正常启动。

### 阻塞 1｜名称过滤让 PG 漏掉额外唯一索引

在 conversations 中插入一条合成会话，再执行：

```sql
CREATE UNIQUE INDEX sqlite_autoindex_probe ON conversations(user_id);
```

第二次写入相同 user_id、不同 id，数据库抛出 IntegrityError。检查却退出 0、ok=true、差异数 0。另一实例在注入前后用相同配置启动，pilot、production 四次均退出 0。另在测试库移除版本表，保留该索引，执行 migrate.py --stamp-legacy-if-match，退出 0，复查仍为 ok=true。预期拒绝纳管并保持无版本状态。

根因在 [migrations_support.py](../src/support_agent/migrations_support.py) 第 315–321 行。按名称排除 SQLite 自动索引的条件也作用于 PostgreSQL。该名称在 PG 上可以是独立索引。检查、启动和纳管复用一个差异列表，导致三条路径一同漏报。属于原卡额外唯一索引验收范围。

### 阻塞 2｜错误输出回显原始默认值

给 conversations.user_id 增加含合成标记的服务端默认值。检查和迁移均退出 1，但两者的输出均含标记。另用完全虚构的连接串作为该列的默认字符串，检查及 pilot、production 均退出 1，输出均包含标记。没有连接该地址，也未使用或发现真实凭据。

第 217–234 行把表达式原文拼入 diffs，后续 CLI 与启动异常直接复用。另用仅含合成标记的 CompletedProcess 触发测试助手 _assert_no_secret_leak，在默认 pytest 断言改写下，失败输出仍含标记。固定提示文字不足以保证脱敏。下一张独立返修应保留表、列、差异类别，去除默认表达式原文；同时核对子进程输出和测试失败报告，使用合成标记验证包含泄漏的失败路径，避免回显原始日志。

### 额外发现｜部分唯一索引会缩小约束范围

在空白测试数据上分别执行以下语句，将全表唯一性改成仅约束启用账号：

```sql
DROP INDEX ix_user_accounts_username;
CREATE UNIQUE INDEX ix_user_accounts_username ON user_accounts(username) WHERE active;
```

插入两条 id 不同、username 相同的停用账号成功，检查仍为 0、ok=true、差异数 0。第 311–332 行只比较名称、列和唯一标志，没有比较索引谓词。这是原卡未明确列出的同名索引替换问题，单独列为 B1 后续补强，不能据此声称已验证完整结构等价。当前基线没有部分索引，最小实践是识别额外的过滤条件，避免引入任意 SQL 等价推理。

## 本次复测记录

在本机 Docker desktop-linux 中使用 pgvector/pgvector:pg16，镜像摘要与 PG01 相同（ccc6e83d6e35…）。默认 URL 设为内存 SQLite，清空 TEST_POSTGRES_URL。专项与全量分别使用新的 --basetemp 目录。未连接历史库、远端模型或生产系统。

| 检查 | Gemini 报告 | Codex 独立实测 |
|---|---|---|
| python -m pytest -q -rs tests/test_pg_b1_pg01.py tests/test_pg_b1_pg02.py tests/test_migrations.py | 16 通过，1 跳过 | 16 通过，1 跳过，32 警告，129.14 秒，退出 0 |
| node --test tests/js/*.cjs | 无 Node，未跑 | 8/8，退出 0 |
| ruff check --no-cache . | 通过 | 通过，退出 0 |
| python -m pytest -q -rs --cov=support_agent --cov-report=term | 473 通过，2 跳过（未统计覆盖率） | 473 通过，2 跳过，32 警告，83.06%，292.74 秒，退出 0 |

跳过项为旧外部 TEST_POSTGRES_URL 测试和 SEMANTIC_MODEL_PATH 真实模型测试，PG01、PG02 的一次性 PostgreSQL 集成测试均实际执行。32 条为 Alembic path_separator 弃用提示。临时日志 .pytest-runs/pg02spec16.log 和 pg02codex16.log。Docker 复核未见 smartpv-b1pg 容器残留。

测试已证明常规 unexpected 唯一索引、额外唯一约束、服务端默认值会被拒绝，PG 约束附带索引未重复报告。正常库允许同用户多会话。相同配置下的正向启动对照、常规异常结构下的拒绝启动和无版本库保护均通过。独立反例不在原 pytest 统计中。

回归建议：同一组消息、同一个 user_id 和相同的索引定义，分别仅改变索引名称为 unexpected 与 sqlite_autoindex_probe，两组应同时失败且保留相同数据。这样可以独立确认是名字影响判定。脱敏另卡用全新合成标记，分别捕获 stdout 和 stderr，外层仅检查退出码及标记是否出现，报告不得写原文。
