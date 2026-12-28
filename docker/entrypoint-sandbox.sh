#!/usr/bin/env bash
set -euo pipefail

export DISPLAY="${DISPLAY:-:99}"
export SCREEN_RES="${SCREEN_RES:-1440x900x24}"
export HOME="${HOME:-/home/sandbox}"
export SANDBOX_ROOT="${SANDBOX_ROOT:-/sandbox}"

mkdir -p "${SANDBOX_ROOT}/workspace" \
         "${SANDBOX_ROOT}/tmp" \
         "${SANDBOX_ROOT}/artifacts" \
         "${HOME}/.fluxbox"

# Clean stale Xvfb lock files if container restarted cleanly
rm -f /tmp/.X99-lock /tmp/.X11-unix/X99 2>/dev/null || true

# Configure Fluxbox for borderless 100% maximized browser windows and dark studio backdrop
cat > "${HOME}/.fluxbox/init" <<'EOF'
session.screen0.toolbar.visible: false
session.screen0.workspaces: 1
session.screen0.defaultDeco: NONE
session.screen0.focusNewWindows: true
session.appsFile: ~/.fluxbox/apps
session.styleOverlay: ~/.fluxbox/overlay
EOF

cat > "${HOME}/.fluxbox/overlay" <<'EOF'
background: flat
background.color: #0f0f12
EOF

cat > "${HOME}/.fluxbox/apps" <<'EOF'
[app] (name=jh-taskbar-strut)
  [Deco]        {NONE}
  [Layer]       {12}
  [Maximized]   {no}
  [FocusHidden] {yes}
[end]
[app] (name=.*)
  [Deco]        {NONE}
  [Position]    (UPPERLEFT) {0 0}
  [Dimensions]  {100% 100%}
  [Maximized]   {yes}
[end]
EOF

echo "[sandbox] Starting Xvfb on ${DISPLAY} (${SCREEN_RES})..."
env -u SANDBOX_RPC_TOKEN -u WORKBENCH_INTERNAL_TOKEN \
    Xvfb "${DISPLAY}" -screen 0 "${SCREEN_RES}" -dpi 96 -ac +extension GLX +render -noreset >/tmp/xvfb.log 2>&1 &

for _ in $(seq 1 30); do
    if [ -S "/tmp/.X11-unix/X99" ]; then
        break
    fi
    sleep 0.2
done

echo "[sandbox] Starting Fluxbox window manager..."
env -u SANDBOX_RPC_TOKEN -u WORKBENCH_INTERNAL_TOKEN \
    fluxbox -display "${DISPLAY}" >/tmp/fluxbox.log 2>&1 &

echo "[sandbox] Starting x11vnc on 127.0.0.1:5900..."
env -u SANDBOX_RPC_TOKEN -u WORKBENCH_INTERNAL_TOKEN \
    x11vnc -display "${DISPLAY}" -forever -shared -nopw -rfbport 5900 -localhost -xkb -noxdamage \
    -wait 16 -defer 16 -nobell -nodpms -noscr -nowf -nowcr >/tmp/x11vnc.log 2>&1 &

if [ "${1:-}" = "--setup-display-only" ]; then
    exit 0
fi

echo "[sandbox] Starting Sandbox RPC + native noVNC/WebSockify bridge on 0.0.0.0:9500..."
exec /app/run-service.sh sandbox sandbox.server:app 0.0.0.0 9500 --log-level info
