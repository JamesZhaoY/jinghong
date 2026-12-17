#!/usr/bin/env bash
# Self-reloading service supervisor for jinghong containers (workbench / proxy-gateway / sandbox).
# Enables zero-rebuild in-app hot updates from a shared code overlay volume while preserving
# graceful SIGTERM shutdown, stale-overlay detection after image rebuilds, and crash auto-fallback.
set -euo pipefail

SERVICE_PKG="${1:?Usage: run-service.sh <service_pkg> <uvicorn_target> <bind_host> <bind_port> [extra_args...]}"
UVICORN_TARGET="${2:?Missing uvicorn target}"
BIND_HOST="${3:?Missing bind host}"
BIND_PORT="${4:?Missing bind port}"
shift 4

IMAGE_ROOT="/app"
RUNTIME_DIR="${JINGHONG_RUNTIME_DIR:-/opt/jinghong-runtime}"
RELOAD_FLAG="${JINGHONG_RELOAD_FLAG:-/tmp/jinghong-reload-requested}"

export JINGHONG_IMAGE_ROOT="${IMAGE_ROOT}"
export JINGHONG_RUNTIME_DIR="${RUNTIME_DIR}"
export JINGHONG_RELOAD_FLAG="${RELOAD_FLAG}"

STOPPING=0
CHILD_PID=""
FALLBACK_TO_IMAGE=0

handle_term() {
    STOPPING=1
    if [ -n "${CHILD_PID}" ]; then
        kill -TERM "${CHILD_PID}" 2>/dev/null || true
    fi
}
trap handle_term TERM INT

resolve_code_root() {
    python3 - "${IMAGE_ROOT}" "${RUNTIME_DIR}" "${SERVICE_PKG}" "${FALLBACK_TO_IMAGE}" <<'PY'
import json
import os
import re
import sys
from pathlib import Path

image_root = Path(sys.argv[1]).resolve()
runtime_dir = Path(sys.argv[2])
service_pkg = sys.argv[3]
force_image = sys.argv[4] == "1"

if force_image:
    print(str(image_root))
    sys.exit(0)

cur_link = runtime_dir / "current"
if not cur_link.exists():
    print(str(image_root))
    sys.exit(0)

try:
    cur_real = cur_link.resolve(strict=True)
except OSError:
    print(str(image_root))
    sys.exit(0)

pkg_dir = cur_real / service_pkg
if not (pkg_dir.is_dir() and (pkg_dir / "__init__.py").is_file()):
    print(str(image_root))
    sys.exit(0)

_SEMVER_RE = re.compile(r"^v?(\d+)(?:\.(\d+))?(?:\.(\d+))?(.*)$")

def parse_semver(v: str):
    m = _SEMVER_RE.match((v or "").strip())
    if not m:
        return (0, 0, 0, 0, (v or "").strip())
    suf = (m.group(4) or "").strip()
    return (int(m.group(1) or 0), int(m.group(2) or 0), int(m.group(3) or 0), 0 if suf else 1, suf)

def read_ver(root: Path) -> str:
    vf = root / "VERSION"
    if vf.is_file():
        return vf.read_text(encoding="utf-8").strip().lstrip("v")
    return ""

img_ver = read_ver(image_root)
ovr_ver = read_ver(cur_real)
if img_ver and ovr_ver:
    iv, ov = parse_semver(img_ver), parse_semver(ovr_ver)
    if iv[:4] > ov[:4] or (iv[:4] == ov[:4] and iv[4] > ov[4]):
        sys.stderr.write(
            f"[jinghong-supervisor] Baked-in image v{img_ver} is newer than overlay v{ovr_ver}; booting image baseline.\n"
        )
        print(str(image_root))
        sys.exit(0)

img_fp_path = image_root / ".docker-fingerprint.json"
ovr_meta_path = cur_real / ".update-meta.json"
if img_fp_path.is_file() and ovr_meta_path.is_file():
    try:
        img_fp = json.loads(img_fp_path.read_text(encoding="utf-8")).get("overall_sha256", "")
        ovr_fp = json.loads(ovr_meta_path.read_text(encoding="utf-8")).get("docker_fingerprint", "")
        if img_fp and ovr_fp and img_fp != ovr_fp:
            sys.stderr.write(
                "[jinghong-supervisor] Image Docker fingerprint changed since overlay was installed; booting image baseline.\n"
            )
            print(str(image_root))
            sys.exit(0)
    except Exception:
        pass

print(str(cur_real))
PY
}

while true; do
    rm -f "${RELOAD_FLAG}"
    CODE_ROOT="$(resolve_code_root)"
    export JINGHONG_CODE_ROOT="${CODE_ROOT}"
    export PYTHONPATH="${CODE_ROOT}"

    START_TS="$(date +%s)"
    echo "[jinghong-supervisor] Starting ${UVICORN_TARGET} from ${CODE_ROOT} on ${BIND_HOST}:${BIND_PORT}..."

    (
        cd "${CODE_ROOT}"
        exec uvicorn "${UVICORN_TARGET}" \
            --app-dir "${CODE_ROOT}" \
            --host "${BIND_HOST}" \
            --port "${BIND_PORT}" \
            --ws-per-message-deflate false \
            "$@"
    ) &
    CHILD_PID="$!"

    set +e
    wait "${CHILD_PID}"
    RC=$?
    set -e

    if [ "${STOPPING}" -eq 1 ]; then
        if [ -n "${CHILD_PID}" ]; then
            wait "${CHILD_PID}" 2>/dev/null || true
        fi
        echo "[jinghong-supervisor] Graceful shutdown complete."
        exit 0
    fi
    CHILD_PID=""

    if [ -f "${RELOAD_FLAG}" ]; then
        rm -f "${RELOAD_FLAG}"
        FALLBACK_TO_IMAGE=0
        echo "[jinghong-supervisor] Hot-reload signal detected; restarting ${UVICORN_TARGET}..."
        sleep 0.25
        continue
    fi

    UPTIME=$(( $(date +%s) - START_TS ))
    if [ "${RC}" -ne 0 ] && [ "${CODE_ROOT}" != "${IMAGE_ROOT}" ] && [ "${UPTIME}" -lt 10 ]; then
        echo "[jinghong-supervisor] WARNING: Overlay ${CODE_ROOT} exited with rc=${RC} after ${UPTIME}s; falling back to image baseline ${IMAGE_ROOT}." >&2
        FALLBACK_TO_IMAGE=1
        sleep 0.5
        continue
    fi

    exit "${RC}"
done
