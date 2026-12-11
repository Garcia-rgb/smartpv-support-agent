#!/usr/bin/env bash
# Run from a pinned SmartPV checkout on the isolated AutoDL test instance.
set -euo pipefail
umask 077

app_dir="${SMARTPV_PILOT_APP_DIR:-$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)}"
app_dir="$(cd -- "$app_dir" && pwd)"
state_dir="${SMARTPV_PILOT_STATE_DIR:-/root/autodl-tmp/smartpv-pilot}"
port=8000
session=smartpv-pilot

mkdir -p "$state_dir"
cd "$state_dir"
if [[ -e .env && ! -f .smartpv-pilot ]]; then
    printf 'Refusing to reuse a directory with an existing application configuration.\n' >&2
    exit 1
fi
touch .smartpv-pilot
if [[ ! -x venv/bin/python ]]; then
    python -m venv venv
fi
venv="$PWD/venv"
if [[ "${SMARTPV_PILOT_SKIP_INSTALL:-0}" != 1 ]]; then
    package="$app_dir"
    constraint_args=()
    if [[ "${SMARTPV_PILOT_WITH_OCR:-1}" == 1 ]]; then
        package="$app_dir[quiz]"
    fi
    if [[ -n "${SMARTPV_PILOT_CONSTRAINTS:-}" ]]; then
        constraint_args=(--constraint "$SMARTPV_PILOT_CONSTRAINTS")
    fi
    PIP_CONFIG_FILE=/dev/null PIP_INDEX_URL="${SMARTPV_PILOT_INDEX_URL:-https://pypi.org/simple}" \
        "$venv/bin/python" -m pip --disable-pip-version-check install \
        --timeout 25 --retries 2 --cache-dir "${SMARTPV_PILOT_PIP_CACHE:-$state_dir/pip-cache}" \
        "${constraint_args[@]}" "$package"
fi

# The SSH tunnel terminates at an HTTP loopback origin.
export AUTH_ENABLED=true APP_ENV=development ALLOW_REMOTE_LLM=false AUTO_PUBLIC_CHAT=false
export KNOWLEDGE_ACCESS_ENABLED=true
export APPROVED_REMOTE_PAYLOADS='[]'
secret_dir="${SMARTPV_PILOT_SECRETS_DIR:-/root/autodl-tmp/.smartpv-credentials}"
if [[ -s "$secret_dir/llm_api_key" ]]; then
    unset LLM_API_KEY
    export SMARTPV_SECRETS_DIR="$secret_dir"
    export AUTO_PUBLIC_CHAT=true
    export LLM_BASE_URL=https://api.deepseek.com LLM_MODEL=deepseek-flash
fi
export PUBLIC_SEARCH_API_KEY='' PRIVACY_ROUTING_ENABLED=true
export LOCAL_LLM_BASE_URL="${LOCAL_LLM_BASE_URL:-}" LOCAL_LLM_MODEL="${LOCAL_LLM_MODEL:-}"
export DATABASE_URL="sqlite+aiosqlite:///$PWD/support_agent.db" REDIS_URL=''
export KNOWLEDGE_BASE_DIR="$PWD/knowledge_base" LOG_DIR="$PWD/logs" BACKUP_DIR="$PWD/backups"
export SUPPORT_AGENT_DATA_DIR="$PWD"
export AGENT_CONFIG_FILE="$app_dir/config/agent.toml" AGENT_EXPERIMENT_FILE=''
export OMP_NUM_THREADS=1 OPENBLAS_NUM_THREADS=1

if [[ ! -f confirmation-secret ]]; then
    "$venv/bin/python" -c 'import secrets; print(secrets.token_urlsafe(48))' > confirmation-secret
fi
CONFIRMATION_SECRET="$(<confirmation-secret)"
export CONFIRMATION_SECRET
if [[ -s registration-invite-code ]]; then
    REGISTRATION_INVITE_CODE="$(<registration-invite-code)"
    export REGISTRATION_INVITE_CODE
fi

"$venv/bin/python" - "$app_dir" <<'PY'
import asyncio
import os
import runpy
import secrets
import sys
from pathlib import Path

namespace = runpy.run_path(str(Path(sys.argv[1]) / "scripts" / "create_admin.py"))
path = Path("initial-admin-password")
if not path.exists():
    password = secrets.token_urlsafe(24)
    if asyncio.run(namespace["create_admin"](password)):
        descriptor = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        with os.fdopen(descriptor, "w") as stream:
            stream.write(password + "\n")
PY

if ! screen -ls | awk -v target="$session" '$1 ~ ("[.]" target "$") { found=1 } END { exit !found }'
then
    if curl --noproxy '*' -s --connect-timeout 1 -o /dev/null "http://127.0.0.1:$port/"; then
        printf 'Port %s already responds. Check the existing service.\n' "$port" >&2
        exit 1
    fi
    screen -L -Logfile "$PWD/server.log" -dmS "$session" "$venv/bin/python" -m uvicorn \
        support_agent.main:app --host 127.0.0.1 --port "$port"
fi

for (( attempt=1; attempt<=45; attempt++ )); do
    if response="$(curl --noproxy '*' -fsS --max-time 2 "http://127.0.0.1:$port/ready" 2>/dev/null)"
    then
        "$venv/bin/python" -c \
            'import json,sys; from support_agent import __version__
if json.loads(sys.argv[1]).get("version") != __version__:
    sys.exit("Running app version differs from installed app version")
print(sys.argv[1])' "$response"
        printf '\nPilot is ready on 127.0.0.1:%s. State: %s\n' "$port" "$PWD"
        exit 0
    fi
    sleep 1
done
printf 'Pilot did not become ready. Check %s/server.log.\n' "$PWD" >&2
exit 1
