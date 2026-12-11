#!/usr/bin/env bash
set -euo pipefail

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
cd "${ROOT_DIR}"

echo "[Auto-workbench] Stopping Docker containers (workbench, proxy-gateway, sandbox)..."
docker compose -f compose.yaml down
echo "[Auto-workbench] Containers stopped."
