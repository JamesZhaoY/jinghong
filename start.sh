#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "${ROOT_DIR}"

PORT="${WORKBENCH_PORT:-10000}"
HOST="${WORKBENCH_HOST:-127.0.0.1}"

mkdir -p data/sandbox_root/workspace/scripts \
         data/sandbox_root/artifacts \
         data/sandbox_root/mounts

# 1. Prepare Host Python Virtual Environment
if [ ! -d ".venv" ]; then
  echo "[Auto-workbench] Creating host Python virtual environment..."
  if command -v uv >/dev/null 2>&1; then
    uv venv .venv --python python3
    uv pip install --python .venv/bin/python -r requirements-host.txt
  else
    python3 -m venv .venv
    .venv/bin/pip install --upgrade pip
    .venv/bin/pip install -r requirements-host.txt
  fi
fi

# 2. Generate or load shared internal HMAC token for Host <-> Gateway <-> Sandbox
TOKEN_FILE="${ROOT_DIR}/data/.internal_token"
if [ ! -f "${TOKEN_FILE}" ]; then
  .venv/bin/python -c "import secrets; print('awb_' + secrets.token_urlsafe(32))" > "${TOKEN_FILE}"
  chmod 600 "${TOKEN_FILE}"
fi
export WORKBENCH_INTERNAL_TOKEN="$(cat "${TOKEN_FILE}")"

# 3. Build & start Docker Sandbox + Proxy Gateway containers unless --no-docker passed
if [[ "${1:-}" != "--no-docker" ]]; then
  echo "[Auto-workbench] Building & starting isolated Docker Sandbox + Proxy Gateway..."
  docker compose -f compose.yaml up -d --build
fi

echo "[Auto-workbench] Starting Web Console on http://${HOST}:${PORT} ..."
exec .venv/bin/uvicorn host.app:app --host "${HOST}" --port "${PORT}"
