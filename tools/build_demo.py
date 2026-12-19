"""Build the static demo site published to GitHub Pages.

The demo is the *same* React application as the real console, built with
`VITE_DEMO=1 VITE_BASE=./` so every chunk, stylesheet and `url()` resolves
relative to the published sub-path. A mock script (`tools/demo/demo_mock.js`)
stands in for the FastAPI backend behind three explicit hooks:

    window.__demoFetch(path, opts)  -> fetch replacement
    window.__demoSocket()           -> WebSocket replacement
    window.__DEMO_MODE__            -> banner + noVNC placeholder

There is exactly one copy of the UI (`frontend/`), so the demo can never drift
from what the app ships. Node is only required here, never in the runtime image.

Usage:
    python3 tools/build_demo.py --out site
"""

from __future__ import annotations

import argparse
import os
import shutil
import subprocess
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
FRONTEND = ROOT / "frontend"
MOCK = ROOT / "tools" / "demo" / "demo_mock.js"
DEMO_CSS = ROOT / "tools" / "demo" / "demo.css"


def _run(cmd: list[str], cwd: Path, env: dict[str, str] | None = None) -> None:
    subprocess.run(cmd, cwd=cwd, check=True, env=env)


def build(out_dir: Path) -> None:
    if not (FRONTEND / "node_modules").is_dir():
        raise SystemExit(
            "frontend/node_modules 不存在：请先在 frontend/ 执行 `npm install`，"
            "或改由 CI 构建（Demo 需要 Node，运行镜像不需要）。"
        )

    if out_dir.exists():
        shutil.rmtree(out_dir)

    env = dict(os.environ)
    env["VITE_DEMO"] = "1"
    env["VITE_BASE"] = "./"
    _run(
        ["npx", "vite", "build", "--outDir", str(out_dir), "--emptyOutDir"],
        cwd=FRONTEND,
        env=env,
    )

    html = out_dir / "index.html"
    if not html.is_file():
        raise SystemExit("Vite 构建未产出 index.html")

    # 演示只注入 mock，业务代码一行不改。
    shutil.copy2(MOCK, out_dir / "demo.js")
    shutil.copy2(DEMO_CSS, out_dir / "demo.css")

    text = html.read_text(encoding="utf-8")
    text = text.replace(
        '<script type="module"',
        '<script src="./demo.js"></script>\n    <link rel="stylesheet" href="./demo.css" />\n    <script type="module"',
        1,
    )
    with html.open("w", encoding="utf-8", newline="\n") as handle:
        handle.write(text)

    files = sum(1 for p in out_dir.rglob("*") if p.is_file())
    print(f"demo built: {out_dir} ({files} files)")


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default=str(ROOT / "site"))
    args = ap.parse_args()
    build(Path(args.out).resolve())


if __name__ == "__main__":
    main()
