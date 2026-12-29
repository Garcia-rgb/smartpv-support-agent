FROM python:3.12-slim

LABEL org.opencontainers.image.title="SmartPV Support Agent" \
      org.opencontainers.image.description="Photovoltaic plant technical support agent: RAG, tool calling, human confirmation and offline evaluation" \
      org.opencontainers.image.licenses="MIT" \
      org.opencontainers.image.source="https://github.com/Garcia-rgb/smartpv-support-agent"

ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1
WORKDIR /app

# 安装 PostgreSQL 原生客户端（Debian 13 trixie 含 pg_dump/pg_restore，兼容 PG16）。
RUN apt-get update \
    && apt-get install -y --no-install-recommends postgresql-client \
    && rm -rf /var/lib/apt/lists/*

COPY pyproject.toml README.md LICENSE ./
COPY src ./src
# static、alembic.ini 与 migrations 必须排在 pip install 之前：
# pyproject 的 hatch force-include 会把它们一并打进 wheel（包内 fallback 路径）。
COPY static ./static
COPY config ./config
COPY alembic.ini ./alembic.ini
COPY migrations ./migrations
COPY scripts/migrate.py scripts/check_schema.py ./scripts/
RUN pip install --no-cache-dir ".[quiz]"

# 不以 root 运行：容器进程监听 8000 > 1024，不需要特权。
# PostgreSQL 运行入口不再默认内置 SQLite，须由外部显式注入 DATABASE_URL。
RUN useradd --create-home --uid 10001 appuser \
    && mkdir -p /app/operations /app/knowledge_base \
    && chown appuser:appuser /app/operations /app/knowledge_base
ENV HOME=/home/appuser \
    BACKUP_DIR=/app/operations/backups \
    LOG_DIR=/app/operations/logs \
    AUTO_CREATE_SCHEMA=false
USER appuser

# 知识库语料不进镜像：容器起来后用 POST /documents 或挂载目录导入。
EXPOSE 8000
HEALTHCHECK --interval=30s --timeout=3s --start-period=10s \
  CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/ready', timeout=2)"
CMD ["uvicorn", "support_agent.main:app", "--host", "0.0.0.0", "--port", "8000"]
