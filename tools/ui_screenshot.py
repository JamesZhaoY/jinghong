#!/usr/bin/env python3
"""Capture the console UI with headless Chromium and check for regressions.

The script builds (or reuses) the same static demo site that is published to
GitHub Pages, serves it on an ephemeral local port, then walks every primary
view at desktop and mobile widths in both themes. Each run writes screenshots
plus a JSON report, and fails on:

  * console errors, uncaught page errors, failed requests or HTTP >= 400
  * horizontal overflow of the page viewport
  * blank views
  * optional pixel diffs against a baseline directory

Examples:
    python3 tools/ui_screenshot.py --out artifacts/ui-screenshots
    python3 tools/ui_screenshot.py --site /tmp/jinghong-demo --out /tmp/shots
    python3 tools/ui_screenshot.py --baseline tests/visual/baseline
    python3 tools/ui_screenshot.py --update-baseline tests/visual/baseline

Requires Playwright for Python (``pip install playwright pillow`` and
``playwright install chromium``). The runtime container does not need any of
this; it is a development / CI tool only.
"""

from __future__ import annotations

import argparse
import functools
import http.server
import json
import shutil
import socketserver
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
BUILD_DEMO = ROOT / "tools" / "build_demo.py"

VIEW_LABELS: dict[str, str] = {
    "home": "首页",
    "chat": "工作台",
    "space": "工作空间",
    "vault": "保险库",
    "docs": "文档管理",
    "sources": "源码管理",
    "review": "待审核",
    "mail": "邮箱管理",
    "settings": "系统设置",
}
MOBILE_PRIMARY = {"home", "chat", "vault", "docs"}
VIEWPORTS: dict[str, dict[str, int]] = {
    "desktop": {"width": 1440, "height": 900},
    "mobile": {"width": 390, "height": 844},
}
THEMES = ("dark", "light")


def _parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    source = parser.add_mutually_exclusive_group()
    source.add_argument("--site", type=Path, help="reuse a prebuilt demo site instead of building one")
    source.add_argument("--url", help="screenshot a running server instead (auth must be disabled or pre-authorized)")
    parser.add_argument("--out", type=Path, default=ROOT / "artifacts" / "ui-screenshots", help="directory for screenshots and report.json")
    parser.add_argument("--baseline", type=Path, help="baseline directory to compare screenshots against")
    parser.add_argument("--update-baseline", type=Path, help="write the captured screenshots into this baseline directory")
    parser.add_argument("--views", default=",".join(VIEW_LABELS), help="comma-separated view ids (default: all)")
    parser.add_argument("--viewports", default="desktop,mobile", help="comma-separated: desktop,mobile")
    parser.add_argument("--themes", default="dark,light", help="comma-separated: dark,light")
    parser.add_argument("--max-diff-ratio", type=float, default=0.001, help="allowed fraction of changed pixels (default 0.001)")
    parser.add_argument("--pixel-threshold", type=int, default=12, help="per-pixel luminance delta counted as changed (default 12)")
    parser.add_argument("--timeout", type=float, default=15.0, help="navigation timeout in seconds")
    parser.add_argument("--allow-horizontal-overflow", action="store_true", help="record but do not fail on horizontal page overflow")
    parser.add_argument("--keep-open", action="store_true", help="leave the temporary demo server running (prints URL)")
    return parser.parse_args()


def _validate_choices(values: str, allowed: dict[str, str] | tuple[str, ...], label: str) -> list[str]:
    items = [item.strip() for item in values.split(",") if item.strip()]
    unknown = [item for item in items if item not in allowed]
    if unknown or not items:
        raise SystemExit(f"invalid {label}: {', '.join(unknown) or '(empty)'}; expected one of {', '.join(allowed)}")
    return items


class _QuietHandler(http.server.SimpleHTTPRequestHandler):
    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        pass


class _ReusableTCPServer(socketserver.ThreadingTCPServer):
    allow_reuse_address = True
    daemon_threads = True


def _serve(directory: Path) -> tuple[_ReusableTCPServer, str]:
    handler = functools.partial(_QuietHandler, directory=str(directory))
    server = _ReusableTCPServer(("127.0.0.1", 0), handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    host, port = server.server_address[:2]
    return server, f"http://{host}:{port}/"


def _build_demo() -> tuple[tempfile.TemporaryDirectory[str], Path]:
    temp = tempfile.TemporaryDirectory(prefix="jinghong-ui-shots-")
    out = Path(temp.name)
    subprocess.run([sys.executable, str(BUILD_DEMO), "--out", str(out)], cwd=ROOT, check=True)
    return temp, out


def _diff_ratio(current: Path, baseline: Path, pixel_threshold: int) -> tuple[float, Any]:
    from PIL import Image, ImageChops

    current_image = Image.open(current).convert("RGB")
    baseline_image = Image.open(baseline).convert("RGB")
    if current_image.size != baseline_image.size:
        return 1.0, None
    difference = ImageChops.difference(current_image, baseline_image).convert("L")
    histogram = difference.histogram()
    changed = sum(histogram[pixel_threshold + 1 :])
    total = current_image.size[0] * current_image.size[1]
    mask = difference.point(lambda value: 255 if value > pixel_threshold else 0)
    return changed / total, mask


def _click_view(page: Any, view: str, mobile: bool) -> None:
    label = VIEW_LABELS[view]
    nav = page.locator('nav[aria-label="主导航"]')
    if not mobile:
        nav.locator(f'button[aria-label="{label}"]').first.click()
    elif view in MOBILE_PRIMARY:
        nav.locator(f'button[aria-label="{label}"]').first.click()
    else:
        nav.locator('button[aria-label^="更多"]').first.click()
        page.wait_for_timeout(120)
        page.locator(f'button[aria-label="{label}"]').first.click()
    page.wait_for_function(
        """(label) => {
            const active = document.querySelector('[aria-current="page"]');
            if (active && active.getAttribute('aria-label') === label) return true;
            const headings = [...document.querySelectorAll('main h1, main h2')]
                .map((node) => (node.textContent || '').trim());
            return headings.some((text) => text === label || text.includes(label));
        }""",
        arg=label,
        timeout=5000,
    )
    page.wait_for_timeout(350)


def _capture_one(page: Any, *, view: str, mobile: bool, theme: str, out_dir: Path, base_url: str, timeout: float) -> dict[str, Any]:
    console_errors: list[str] = []
    page_errors: list[str] = []
    failed_requests: list[str] = []

    def on_console(message: Any) -> None:
        if message.type == "error":
            console_errors.append(message.text)

    def on_response(response: Any) -> None:
        if response.status >= 400:
            failed_requests.append(f"{response.status} {response.url}")

    def on_request_failed(request: Any) -> None:
        if "ERR_ABORTED" not in (request.failure or ""):
            failed_requests.append(f"{request.method} {request.url} ({request.failure})")

    page.on("console", on_console)
    page.on("pageerror", lambda error: page_errors.append(str(error)))
    page.on("response", on_response)
    page.on("requestfailed", on_request_failed)

    page.goto(base_url, wait_until="domcontentloaded", timeout=timeout * 1000)
    page.wait_for_selector('nav[aria-label="主导航"]', timeout=timeout * 1000)
    page.wait_for_timeout(300)
    close_banner = page.locator("#demoBannerClose")
    if close_banner.count():
        close_banner.first.click()
        page.wait_for_timeout(80)

    _click_view(page, view, mobile)
    metrics = page.evaluate(
        """() => ({
            scrollWidth: document.documentElement.scrollWidth,
            clientWidth: document.documentElement.clientWidth,
            visibleTextLength: (document.querySelector('main')?.innerText || '').trim().length,
            theme: document.documentElement.dataset.theme || '',
        })"""
    )
    filename = f"{'mobile' if mobile else 'desktop'}-{theme}-{view}.png"
    path = out_dir / filename
    page.screenshot(path=str(path), animations="disabled", caret="hide")

    return {
        "name": path.stem,
        "file": filename,
        "view": view,
        "viewport": "mobile" if mobile else "desktop",
        "theme": theme,
        "console_errors": console_errors,
        "page_errors": page_errors,
        "failed_requests": failed_requests,
        "metrics": metrics,
        "overflow": metrics["scrollWidth"] > metrics["clientWidth"] + 1,
        "blank": metrics["visibleTextLength"] == 0,
        "theme_matches": metrics["theme"] == theme,
    }


def main() -> int:
    args = _parse_args()
    views = _validate_choices(args.views, VIEW_LABELS, "views")
    viewports = _validate_choices(args.viewports, VIEWPORTS, "viewports")
    themes = _validate_choices(args.themes, THEMES, "themes")

    try:
        from playwright.sync_api import sync_playwright
    except ImportError:
        print(
            "缺少 Playwright：请先执行 `python -m pip install playwright pillow` 和 `playwright install chromium`。",
            file=sys.stderr,
        )
        return 2

    temp_dir: tempfile.TemporaryDirectory[str] | None = None
    server: _ReusableTCPServer | None = None
    try:
        if args.url:
            base_url = args.url.rstrip("/") + "/"
        else:
            if args.site:
                site_dir = args.site.resolve()
                if not (site_dir / "index.html").is_file():
                    raise SystemExit(f"{site_dir} 不是有效的演示站点（缺少 index.html）")
            else:
                temp_dir, site_dir = _build_demo()
            server, base_url = _serve(site_dir)

        out_dir = args.out.resolve()
        out_dir.mkdir(parents=True, exist_ok=True)
        diff_dir = out_dir / "diffs"

        captures: list[dict[str, Any]] = []
        with sync_playwright() as playwright:
            browser = playwright.chromium.launch()
            try:
                for viewport_name in viewports:
                    for theme in themes:
                        context = browser.new_context(
                            viewport=VIEWPORTS[viewport_name],
                            device_scale_factor=1,
                            reduced_motion="reduce",
                            locale="zh-CN",
                            color_scheme=theme,
                        )
                        context.add_init_script(
                            f"""
                            try {{
                              localStorage.setItem("awb.theme", {json.dumps(theme)});
                              localStorage.setItem("jh.motion", "reduced");
                              localStorage.setItem("jh.locale", "zh-CN");
                            }} catch (e) {{}}
                            """
                        )
                        try:
                            for view in views:
                                page = context.new_page()
                                try:
                                    captures.append(
                                        _capture_one(
                                            page,
                                            view=view,
                                            mobile=viewport_name == "mobile",
                                            theme=theme,
                                            out_dir=out_dir,
                                            base_url=base_url,
                                            timeout=args.timeout,
                                        )
                                    )
                                finally:
                                    page.close()
                        finally:
                            context.close()
            finally:
                browser.close()

        comparisons: list[dict[str, Any]] = []
        if args.baseline:
            baseline_dir = args.baseline.resolve()
            for capture in captures:
                baseline_file = baseline_dir / capture["file"]
                current_file = out_dir / capture["file"]
                if not baseline_file.is_file():
                    comparisons.append({"name": capture["name"], "status": "missing-baseline"})
                    continue
                ratio, mask = _diff_ratio(current_file, baseline_file, args.pixel_threshold)
                entry: dict[str, Any] = {
                    "name": capture["name"],
                    "status": "ok" if ratio <= args.max_diff_ratio else "diff",
                    "diff_ratio": round(ratio, 6),
                }
                if ratio > args.max_diff_ratio:
                    diff_dir.mkdir(parents=True, exist_ok=True)
                    if mask is not None:
                        mask.save(diff_dir / capture["file"])
                    entry["diff_image"] = f"diffs/{capture['file']}"
                comparisons.append(entry)

        if args.update_baseline:
            baseline_dir = args.update_baseline.resolve()
            baseline_dir.mkdir(parents=True, exist_ok=True)
            for capture in captures:
                shutil.copy2(out_dir / capture["file"], baseline_dir / capture["file"])

        failures: list[str] = []
        for capture in captures:
            if capture["console_errors"]:
                failures.append(f"{capture['name']}: console errors: {capture['console_errors'][:3]}")
            if capture["page_errors"]:
                failures.append(f"{capture['name']}: page errors: {capture['page_errors'][:3]}")
            if capture["failed_requests"]:
                failures.append(f"{capture['name']}: failed requests: {capture['failed_requests'][:3]}")
            if capture["blank"]:
                failures.append(f"{capture['name']}: view rendered no visible text")
            if capture["overflow"] and not args.allow_horizontal_overflow:
                failures.append(
                    f"{capture['name']}: horizontal overflow "
                    f"({capture['metrics']['scrollWidth']} > {capture['metrics']['clientWidth']})"
                )
            if not capture["theme_matches"]:
                failures.append(f"{capture['name']}: expected theme {capture['theme']}, got {capture['metrics']['theme']!r}")
        for comparison in comparisons:
            if comparison["status"] == "missing-baseline":
                failures.append(f"{comparison['name']}: missing baseline image")
            elif comparison["status"] == "diff":
                failures.append(f"{comparison['name']}: pixel diff {comparison['diff_ratio']:.4%}")

        report = {
            "generated_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "base_url": base_url,
            "ok": not failures,
            "captures": captures,
            "comparisons": comparisons,
            "failures": failures,
        }
        (out_dir / "report.json").write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")

        print(f"captured {len(captures)} screenshots -> {out_dir}")
        if comparisons:
            changed = sum(1 for item in comparisons if item["status"] != "ok")
            print(f"baseline comparisons: {len(comparisons)} checked, {changed} changed/missing")
        if failures:
            print(f"FAILED ({len(failures)}):", file=sys.stderr)
            for failure in failures[:40]:
                print(f"  - {failure}", file=sys.stderr)
            return 1
        print("all checks passed")
        return 0
    finally:
        if args.keep_open and server is not None:
            print(f"serving {base_url} (Ctrl+C to stop)")
            try:
                while True:
                    time.sleep(3600)
            except KeyboardInterrupt:
                pass
        if server is not None:
            server.shutdown()
            server.server_close()
        if temp_dir is not None:
            temp_dir.cleanup()


if __name__ == "__main__":
    raise SystemExit(main())
