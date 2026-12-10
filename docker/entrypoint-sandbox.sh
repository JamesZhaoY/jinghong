#!/usr/bin/env bash
set -euo pipefail

export DISPLAY="${DISPLAY:-:99}"
export HOME="${HOME:-/home/sandbox}"
export SANDBOX_ROOT="${SANDBOX_ROOT:-/sandbox}"

mkdir -p "${SANDBOX_ROOT}/workspace" \
         "${SANDBOX_ROOT}/workspace/scripts" \
         "${SANDBOX_ROOT}/artifacts" \
         "${SANDBOX_ROOT}/mounts" \
         "${HOME}/.fluxbox"

# Clean stale Xvfb lock files if container restarted cleanly
rm -f /tmp/.X99-lock /tmp/.X11-unix/X99 2>/dev/null || true

# Configure Fluxbox to start cleanly without toolbar clutter and maximize windows nicely
cat > "${HOME}/.fluxbox/init" <<'EOF'
session.screen0.toolbar.visible: false
session.screen0.workspaces: 1
session.screen0.defaultDeco: NORMAL
EOF

echo "[sandbox] Starting Xvfb on ${DISPLAY} (1920x1080x24)..."
Xvfb "${DISPLAY}" -screen 0 1920x1080x24 -ac +extension GLX +render -noreset >/tmp/xvfb.log 2>&1 &

for _ in $(seq 1 30); do
    if [ -S "/tmp/.X11-unix/X99" ]; then
        break
    fi
    sleep 0.2
done

echo "[sandbox] Starting Fluxbox window manager..."
fluxbox -display "${DISPLAY}" >/tmp/fluxbox.log 2>&1 &

echo "[sandbox] Starting x11vnc on 127.0.0.1:5900..."
x11vnc -display "${DISPLAY}" -forever -shared -nopw -rfbport 5900 -localhost -xkb -noxdamage >/tmp/x11vnc.log 2>&1 &

echo "[sandbox] Starting websockify + noVNC on 0.0.0.0:6080..."
websockify --web /usr/share/novnc 0.0.0.0:6080 127.0.0.1:5900 >/tmp/websockify.log 2>&1 &

echo "[sandbox] Starting Sandbox RPC API on 0.0.0.0:9500..."
exec uvicorn sandbox.server:app --host 0.0.0.0 --port 9500 --log-level info
