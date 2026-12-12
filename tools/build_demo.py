"""Build the static demo site published to GitHub Pages.

The demo is generated from the real `web/` sources at build time rather than copied into
the repository, so there is exactly one copy of the UI and the demo can never drift from
it. The only thing the build adds is a mock layer that stands in for the FastAPI backend:
every endpoint the console calls answers with realistic fixture data, and the agent loop
is replayed as a scripted event stream.

Usage:
    python tools/build_demo.py --out site
"""

from __future__ import annotations

import argparse
import json
import re
import shutil
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
WEB = ROOT / "web"
ASSETS = WEB / "assets"

# The console calls these paths; the mock answers each one. Kept explicit so a newly added
# endpoint that the demo forgets to mock shows up as a visible 404 instead of silently
# falling through to the static server's index page.
_ENDPOINTS = [
    "GET /api/system/status",
    "GET /api/system/app/version",
    "POST /api/system/app/check-update",
    "POST /api/system/app/update",
    "POST /api/system/app/rollback",
    "GET /api/system/changelog",
    "GET /api/system/camoufox/status",
    "POST /api/system/camoufox/install",
    "POST /api/system/camoufox/repair",
    "GET /api/system/rea/status",
    "POST /api/system/rea/install",
    "POST /api/system/rea/repair",
    "POST /api/system/runtimes/check-updates",
    "PUT /api/system/settings",
    "POST /api/system/docker/up",
    "GET /api/auth/session",
    "GET /api/auth/sessions",
    "POST /api/auth/sessions/revoke",
    "POST /api/auth/sessions/revoke-others",
    "POST /api/auth/password",
    "POST /api/auth/logout",
    "GET /api/providers",
    "POST /api/providers",
    "PUT /api/providers/:id",
    "DELETE /api/providers/:id",
    "POST /api/providers/:id/test",
    "POST /api/providers/fetch-models",
    "GET /api/proxies",
    "POST /api/proxies/import",
    "POST /api/proxies/check-batch",
    "POST /api/proxies/allocate",
    "POST /api/proxies/clear",
    "POST /api/proxies/:id/check",
    "POST /api/proxies/:id/activate",
    "DELETE /api/proxies/:id",
    "GET /api/agent/runs",
    "GET /api/agent/runs/:id",
    "POST /api/agent/start",
    "POST /api/agent/runs/:id/stop",
    "POST /api/agent/runs/:id/resume",
    "PATCH /api/agent/runs/:id",
    "DELETE /api/agent/runs/:id",
    "POST /api/agent/runs/:id/auto-title",
    "GET /api/agent/folders",
    "POST /api/agent/folders",
    "PATCH /api/agent/folders/:id",
    "DELETE /api/agent/folders/:id",
    "GET /api/mail/accounts",
    "POST /api/mail/import",
    "POST /api/mail/messages",
    "GET /api/mail/icloud/masters",
    "POST /api/mail/icloud/masters",
    "DELETE /api/mail/icloud/masters/:id",
    "GET /api/mail/icloud/prime/accounts",
    "POST /api/mail/icloud/prime/create",
    "POST /api/mail/icloud/prime/sync",
    "GET /api/sandbox/fs/list",
    "GET /api/sandbox/fs/read",
    "POST /api/sandbox/fs/cleanup",
    "POST /api/sandbox/fs/delete",
    "POST /api/browser/start",
]


def _read(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def _patch_index(html: str) -> str:
    """Rewrite the SPA's absolute paths so it can be served from a Pages sub-path."""
    # `/static/assets/x` is copied to `assets/x` by this build, so the more specific rule
    # must run first — otherwise the general `/static/` rule doubles the `assets/` segment.
    html = html.replace('="/static/assets/', '="assets/')
    html = html.replace('href="/static/', 'href="assets/')
    html = html.replace('src="/static/', 'src="assets/')
    html = html.replace('href="/manifest.webmanifest"', 'href="manifest.webmanifest"')
    html = html.replace(
        '<link rel="stylesheet" href="assets/styles.css" />',
        '<link rel="stylesheet" href="assets/styles.css" />\n  <link rel="stylesheet" href="demo.css" />',
    )
    # The mock must be a classic script placed before the module: module scripts are
    # deferred, so this is what guarantees `window.__demoFetch` exists when app.js boots.
    html = html.replace(
        '<script type="module" src="assets/app.js"></script>',
        '<script src="demo.js"></script>\n  <script type="module" src="assets/app.js"></script>',
    )
    banner = (
        '<div class="demo-banner" id="demoBanner">'
        "<strong>在线演示</strong>"
        "<span>纯静态预览：所有接口由本地 mock 提供，不会连接 Docker、代理或任何模型。</span>"
        '<button type="button" id="demoBannerClose" aria-label="关闭">×</button>'
        "</div>\n"
    )
    return html.replace("<body>", "<body>\n" + banner, 1)


def _patch_app_js(js: str) -> str:
    """Neutralize the calls that assume a real backend."""
    # Login redirects make no sense in a demo.
    js = js.replace(
        'location.replace("/login" + (nxt && nxt !== "/" ? "?next=" + encodeURIComponent(nxt) : ""));',
        "/* demo: no login */",
    )
    js = js.replace('location.replace("/login");', "/* demo: no logout */")
    js = js.replace('src="/static/assets/logo.svg"', 'src="assets/logo.svg"')
    # The noVNC iframe has no server behind it; show a placeholder pane instead.
    js = js.replace(
        '$("novncFrame").src = `/novnc/viewer.html${qs}`;',
        'const f = $("novncFrame"); f.srcdoc = DEMO_VNC_PLACEHOLDER;',
    )
    # Swap only the socket construction, not the whole function: the console assigns
    # `ws.onmessage` / `ws.onclose` immediately afterwards, and those handlers are what
    # drive rendering. Replacing the function body would disconnect them.
    js = js.replace(
        "const ws = new WebSocket(`${proto}//${location.host}/ws/events`);",
        "const ws = window.__demoSocket();",
    )
    return js


def _patch_app_calls(js: str) -> str:
    """Route `fetch` through the mock instead of the network."""
    js = js.replace(
        "const resp = await fetch(path, opts);",
        "const resp = await window.__demoFetch(path, opts);",
    )
    js = js.replace(
        'const resp = await fetch("/api/system/app/version", { cache: "no-store" });',
        'const resp = await window.__demoFetch("/api/system/app/version", { cache: "no-store" });',
    )
    return js


def build(out_dir: Path) -> None:
    if out_dir.exists():
        shutil.rmtree(out_dir)
    (out_dir / "assets").mkdir(parents=True, exist_ok=True)

    # Static assets the page references.
    for name in ("logo.svg", "camoufox-avatar.png", "rea-avatar.png"):
        src = ASSETS / name
        if src.is_file():
            shutil.copy2(src, out_dir / "assets" / name)

    shutil.copy2(WEB / "styles.css", out_dir / "assets" / "styles.css")
    (out_dir / "assets" / "app.js").write_text(
        _patch_app_calls(_patch_app_js(_read(WEB / "app.js"))), encoding="utf-8", newline="\n"
    )

    manifest = _read(WEB / "manifest.webmanifest")
    (out_dir / "manifest.webmanifest").write_text(manifest, encoding="utf-8", newline="\n")

    html = _patch_index(_read(WEB / "index.html"))
    (out_dir / "index.html").write_text(html, encoding="utf-8", newline="\n")

    (out_dir / "demo.css").write_text(_read(ROOT / "tools" / "demo" / "demo.css"), encoding="utf-8", newline="\n")
    demo_js = (
        _read(ROOT / "tools" / "demo" / "demo_mock.js")
        + "\n\n// Endpoints this build is expected to answer:\n"
        + "window.__DEMO_ENDPOINTS = "
        + json.dumps(_ENDPOINTS, ensure_ascii=False, indent=0)
        + ";\n"
    )
    (out_dir / "demo.js").write_text(demo_js, encoding="utf-8", newline="\n")

    print(f"demo built: {out_dir} ({sum(1 for _ in out_dir.rglob('*') if _.is_file())} files)")


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default=str(ROOT / "site"))
    args = ap.parse_args()
    build(Path(args.out).resolve())


if __name__ == "__main__":
    main()
