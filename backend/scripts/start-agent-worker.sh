#!/bin/sh
set -eu
BACKEND_ROOT=$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)
export DJANGO_SETTINGS_MODULE="${DJANGO_SETTINGS_MODULE:-config.settings.development}"
export AGENT_SERVER_BASE_URL="${AGENT_SERVER_BASE_URL:-http://127.0.0.1:9002}"
export AGENT_SERVER_USERNAME="${AGENT_SERVER_USERNAME:-opencode}"
export AGENT_WORKSPACE_ROOT="${AGENT_WORKSPACE_ROOT:-$BACKEND_ROOT/data/agent_workspaces}"
export AGENT_RUNTIME_WORKSPACE_ROOT="${AGENT_RUNTIME_WORKSPACE_ROOT:-/home/opencode/workspaces}"
cd "$BACKEND_ROOT"
exec uv run --no-sync python -m celery -A config worker -Q celery,agent -P prefork -c 4 -n worker@%h -l info
