"""Product version metadata and GitHub Releases update checker for jinghong."""

from __future__ import annotations

import os
import re
import time
from pathlib import Path
from typing import Any

import httpx

APP_NAME = "jinghong"
DEFAULT_GITHUB_REPO = "JamesZhaoY/jinghong"
DEFAULT_VERSION = "1.0.1"

_SEMVER_RE = re.compile(r"^v?(\d+)(?:\.(\d+))?(?:\.(\d+))?(.*)$")


def read_app_version(project_root: Path | None = None) -> str:
    root = project_root or Path(__file__).resolve().parent.parent
    ver_file = root / "VERSION"
    if ver_file.is_file():
        txt = ver_file.read_text(encoding="utf-8").strip()
        if txt:
            return txt.lstrip("v")
    return DEFAULT_VERSION


def _parse_semver(ver: str) -> tuple[int, int, int, int, str]:
    """Return sortable tuple; final release (1) sorts higher than prerelease (0) of same base."""
    s = (ver or "").strip()
    m = _SEMVER_RE.match(s)
    if not m:
        return (0, 0, 0, 0, s)
    major = int(m.group(1) or 0)
    minor = int(m.group(2) or 0)
    patch = int(m.group(3) or 0)
    suffix = (m.group(4) or "").strip()
    is_final = 0 if suffix else 1
    return (major, minor, patch, is_final, suffix)


def is_newer_version(latest: str, current: str) -> bool:
    if not latest or not current:
        return False
    a = _parse_semver(latest)
    b = _parse_semver(current)
    if a[:4] != b[:4]:
        return a[:4] > b[:4]
    return a[4] != b[4] and a[4] > b[4]


class AppReleaseChecker:
    """Checks JamesZhaoY/jinghong GitHub Releases for newer versions of jinghong."""

    def __init__(self, project_root: Path | None = None) -> None:
        self.project_root = project_root or Path(__file__).resolve().parent.parent
        self.current_version = read_app_version(self.project_root)
        self.repo = (os.environ.get("JINGHONG_GITHUB_REPO") or DEFAULT_GITHUB_REPO).strip().strip("/")
        self.latest_version = ""
        self.latest_tag = ""
        self.release_name = ""
        self.release_url = ""
        self.release_notes = ""
        self.published_at = ""
        self.last_checked_at = 0.0
        self.check_error = ""
        self.log: list[str] = []

    def _say(self, line: str) -> None:
        stamp = time.strftime("%H:%M:%S")
        self.log.append(f"[{stamp}] [jinghong] {line}")
        if len(self.log) > 60:
            self.log = self.log[-60:]

    def status(self) -> dict[str, Any]:
        releases_url = f"https://github.com/{self.repo}/releases"
        update_available = is_newer_version(self.latest_version, self.current_version)
        return {
            "name": APP_NAME,
            "current_version": self.current_version,
            "repo": self.repo,
            "repo_url": f"https://github.com/{self.repo}",
            "releases_url": releases_url,
            "latest_version": self.latest_version,
            "latest_tag": self.latest_tag,
            "release_name": self.release_name,
            "release_url": self.release_url or releases_url,
            "release_notes": self.release_notes,
            "published_at": self.published_at,
            "update_available": update_available,
            "last_checked_at": self.last_checked_at,
            "check_error": self.check_error,
            "log": self.log[-40:],
        }

    async def check_update_async(self) -> dict[str, Any]:
        self.check_error = ""
        token = (os.environ.get("JINGHONG_GITHUB_TOKEN") or os.environ.get("GITHUB_TOKEN") or "").strip()
        headers = {
            "Accept": "application/vnd.github+json",
            "User-Agent": f"{APP_NAME}/{self.current_version}",
        }
        if token:
            headers["Authorization"] = f"Bearer {token}"

        rel: dict[str, Any] | None = None
        try:
            async with httpx.AsyncClient(timeout=15.0, follow_redirects=True) as client:
                resp = await client.get(f"https://api.github.com/repos/{self.repo}/releases/latest", headers=headers)
                if resp.status_code == 200:
                    rel = resp.json()
                elif resp.status_code == 404:
                    # Fallback to listing releases (e.g. prerelease-only or private/empty)
                    r2 = await client.get(
                        f"https://api.github.com/repos/{self.repo}/releases?per_page=5", headers=headers
                    )
                    if r2.status_code == 200:
                        items = [x for x in r2.json() if not x.get("draft")]
                        if items:
                            rel = items[0]
                        else:
                            self.check_error = "仓库尚未发布 Release"
                    else:
                        self.check_error = "暂未发现公开 Release（私有仓库可配置 JINGHONG_GITHUB_TOKEN 或直接前往仓库 Releases 查看）"
                else:
                    self.check_error = f"GitHub API 返回 HTTP {resp.status_code}"
        except Exception as exc:
            self.check_error = f"检查 Release 失败：{exc}"

        self.last_checked_at = time.time()
        if rel:
            tag = str(rel.get("tag_name") or "").strip()
            self.latest_tag = tag
            self.latest_version = tag.lstrip("v")
            self.release_name = str(rel.get("name") or tag).strip()
            self.release_url = str(rel.get("html_url") or f"https://github.com/{self.repo}/releases").strip()
            self.published_at = str(rel.get("published_at") or "").strip()
            body = str(rel.get("body") or "").strip()
            self.release_notes = body[:1200] + ("…" if len(body) > 1200 else "")
            if is_newer_version(self.latest_version, self.current_version):
                self._say(f"发现新版本 v{self.latest_version}（当前 v{self.current_version}），可前往 GitHub Releases 更新")
            else:
                self._say(f"已是最新版本 v{self.current_version}（上游 Release {tag or self.latest_version}）")
        else:
            self._say(self.check_error or f"当前版本 v{self.current_version}")

        return self.status()
