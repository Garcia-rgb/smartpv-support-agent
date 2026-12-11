#!/usr/bin/env bash
# Run an installed SmartPV environment under its dedicated service account.
set -euo pipefail
umask 077

if [[ "$(id -u)" == 0 ]]; then
    printf 'Start SmartPV as the dedicated non-root account.\n' >&2
    exit 1
fi

: "${SMARTPV_RELEASE_DIR:?Set the read-only release directory}"
: "${SMARTPV_STATE_DIR:?Set the service-owned state directory}"
: "${SMARTPV_PYTHON:?Set the Python executable from the release environment}"
release="$(cd -- "$SMARTPV_RELEASE_DIR" && pwd -P)"
state="$(cd -- "$SMARTPV_STATE_DIR" && pwd -P)"
if [[ "$state" == "$release" || "$state" == "$release/"* || -w "$release" ]]; then
    printf 'The release must be read-only and separate from state.\n' >&2
    exit 1
fi
app_source="$release/src/support_agent"
if [[ ! -r "$app_source/__init__.py" || -w "$app_source" || -w "$app_source/main.py" ]]; then
    printf 'The service account cannot use a writable or unreadable source tree.\n' >&2
    exit 1
fi
cd "$state"
mkdir -p knowledge_base logs backups
export AUTH_ENABLED=true KNOWLEDGE_ACCESS_ENABLED=true
export PRIVACY_ROUTING_ENABLED=true APPROVED_REMOTE_PAYLOADS='[]' ALLOW_REMOTE_LLM=false
export PYTHONPATH="$release/src" PYTHONDONTWRITEBYTECODE=1
export AGENT_CONFIG_FILE="$release/config/agent.toml" SMARTPV_STATIC_DIR="$release/static"
export DATABASE_URL="${DATABASE_URL:-sqlite+aiosqlite:///$state/support_agent.db}"
export KNOWLEDGE_BASE_DIR="$state/knowledge_base" LOG_DIR="$state/logs" BACKUP_DIR="$state/backups"
exec "$SMARTPV_PYTHON" -m uvicorn support_agent.main:app --host 127.0.0.1 \
    --port "${SMARTPV_PORT:-8000}" --workers 1
