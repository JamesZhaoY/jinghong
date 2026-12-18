"""On-demand Camoufox browser runtime provisioner.

Instead of running `python -m camoufox fetch` during every Docker image build,
this provisioner downloads and extracts the exact pinned Camoufox browser release
into `data/camoufox_cache/camoufox`, which `jinghong-sandbox` mounts at
`/opt/camoufox-cache` (`XDG_CACHE_HOME=/opt/camoufox-cache`).

As long as `data/camoufox_cache` stays on disk, rebuilding the sandbox image
never re-downloads Camoufox and loads the cached browser immediately.
"""

from __future__ import annotations

import asyncio
import hashlib
import ipaddress
import json
import os
import platform
import re
import shutil
import socket
import time
import urllib.parse
import uuid
import zipfile
from pathlib import Path
from typing import Any

import httpx

from .app_updater import is_newer_version
from .cf_temp_email import _is_non_global_ip, _is_tun_fake_ip

CAMOUFOX_CACHE_DIR_NAME = "camoufox_cache"
SANDBOX_CAMOUFOX_CACHE = "/opt/camoufox-cache"

# Default pin matching camoufox>=0.4.11; dynamically overridden by sandbox `/health` pin when reachable.
DEFAULT_PIN: dict[str, str] = {
    "tag": "v158.0.1-beta.41",
    "repo": "daijro/camoufox",
    "repo_name": "official",
    "version": "158.0.1",
    "build": "beta.41",
}

# Non-Windows font directories skipped during extraction (~1.06 GB saved; Camoufox launches with os="windows").
_SKIP_FONT_PREFIXES = ("fonts/L/", "fonts/LM/", "fonts/M/")
_SHA8_SUFFIX_RE = re.compile(r"-[0-9a-f]{8}$", re.IGNORECASE)
_CONTENT_RANGE_RE = re.compile(r"^bytes\s+(\d+)-(\d+)/(\d+|\*)$", re.IGNORECASE)
_CONTENT_RANGE_416_RE = re.compile(r"^bytes\s+\*/(\d+)$", re.IGNORECASE)
_URL_QUERY_REDACT_RE = re.compile(r"(https?://[^\s'\"?]+)\?[^\s'\"]+")
_MAX_CAMOUFOX_ARCHIVE_BYTES = 4 * 1024 * 1024 * 1024  # 4 GiB hard ceiling
_RETRYABLE_HTTP_STATUSES = frozenset({429, 500, 502, 503, 504})
_MAX_REDIRECT_HOPS = 6
_BLOCKED_DOWNLOAD_HOSTS = frozenset({
    "localhost",
    "localhost.localdomain",
    "host.docker.internal",
    "metadata.google.internal",
    "metadata",
    "sandbox",
    "gateway",
    "proxy-gateway",
    "workbench",
    "redis",
    "maildesk",
    "icloud-prime",
})
_BLOCKED_DOWNLOAD_SUFFIXES = (".localhost", ".local", ".localdomain", ".internal")


def _redact_url_queries(text: str) -> str:
    return _URL_QUERY_REDACT_RE.sub(r"\1?<redacted>", str(text or ""))


def _validate_download_url(raw_url: str) -> str:
    url = (raw_url or "").strip()
    parsed = urllib.parse.urlsplit(url)
    if (parsed.scheme or "").lower() != "https" or not parsed.netloc:
        raise RuntimeError("Camoufox 下载链接必须为有效的 HTTPS 地址")
    host = (parsed.hostname or "").strip().lower().rstrip(".")
    if not host or "%" in host or host in _BLOCKED_DOWNLOAD_HOSTS or host.endswith(_BLOCKED_DOWNLOAD_SUFFIXES):
        raise RuntimeError(f"Camoufox 下载目标主机不被允许：{host or '(empty)'}")
    try:
        ip = ipaddress.ip_address(host)
        if _is_non_global_ip(ip):
            raise RuntimeError(f"Camoufox 下载目标 IP 不被允许：{host}")
    except ValueError:
        pass
    return url


async def _validate_download_url_dns(raw_url: str) -> str:
    url = _validate_download_url(raw_url)
    host = (urllib.parse.urlsplit(url).hostname or "").strip().lower().rstrip(".")
    try:
        ipaddress.ip_address(host)
        return url
    except ValueError:
        pass
    try:
        infos = await asyncio.to_thread(socket.getaddrinfo, host, None, 0, socket.SOCK_STREAM)
    except OSError:
        return url
    for info in infos:
        sockaddr = info[4]
        if not sockaddr:
            continue
        ip_text = str(sockaddr[0]).split("%", 1)[0]
        try:
            ip_obj = ipaddress.ip_address(ip_text)
        except ValueError:
            continue
        if _is_non_global_ip(ip_obj) and not _is_tun_fake_ip(ip_obj):
            raise RuntimeError(f"Camoufox 下载域名解析到非公网或受限 IP，已拒绝连接：{host}")
    return url


def _ensure_disk_space(target_dir: Path, known_total: int) -> None:
    if known_total <= 0:
        return
    try:
        free_bytes = shutil.disk_usage(target_dir).free
    except OSError:
        return
    required_bytes = known_total + 64 * 1024 * 1024
    if free_bytes < required_bytes:
        raise RuntimeError(
            f"磁盘剩余空间不足（可用 {free_bytes // 1048576} MB，需至少 {required_bytes // 1048576} MB）"
        )


def _parse_positive_int(raw: str | None) -> int:
    s = (raw or "").strip()
    return int(s) if s.isdigit() else 0


def _extract_strong_validator(headers: httpx.Headers) -> str:
    etag = (headers.get("etag") or "").strip()
    if etag and not etag.startswith("W/") and not etag.startswith("w/"):
        return etag
    last_mod = (headers.get("last-modified") or "").strip()
    return last_mod


def _validator_matches(expected: str, headers: httpx.Headers) -> bool:
    if not expected:
        return True
    if expected.startswith('"') or expected.startswith("'"):
        got = (headers.get("etag") or "").strip()
        return not got or got == expected
    got_lm = (headers.get("last-modified") or "").strip()
    return not got_lm or got_lm == expected


def _parse_retry_after(headers: httpx.Headers, fallback: float) -> float:
    raw = (headers.get("retry-after") or "").strip()
    if raw.isdigit():
        return min(max(0.0, float(int(raw))), 15.0)
    return fallback


def _is_compatible_camoufox_asset(name: str, suffix: str) -> bool:
    """Only match `camoufox-*` release archives compatible with the sandbox `camoufox-bin` launcher.

    Upstream `daijro/camoufox` transitioned newer tags (e.g. beta.45+) to `camoucat-*` zips that
    ship `camoucat-bin` instead of `camoufox-bin`, which the installed `camoufox` Python package
    cannot launch.
    """
    low = (name or "").strip().lower()
    return low.startswith("camoufox-") and low.endswith(suffix.lower())


class CamoufoxProvisioner:
    """Downloads, prunes, and activates the Camoufox browser bundle inside `data/camoufox_cache`."""

    def __init__(self, data_dir: Path, docker_mgr: Any = None) -> None:
        self.data_dir = data_dir.resolve()
        self.docker_mgr = docker_mgr
        self.cache_root = (self.data_dir / CAMOUFOX_CACHE_DIR_NAME).resolve()
        self.camoufox_dir = self.cache_root / "camoufox"
        self.cache_root.mkdir(parents=True, exist_ok=True)
        self.phase = "idle"  # idle | installing | ready | error
        self.mode = ""  # "" | install | update | repair
        self.progress = 0
        self.installing_version = ""
        self.message = ""
        self.log: list[str] = []
        self.latest_version = ""
        self.latest_tag = ""
        self.last_checked_at = 0.0
        self.check_error = ""
        self._last_known_version = ""
        self._cached_size_mtime = -1.0
        self._cached_size_bytes = 0
        self._task: asyncio.Task[None] | None = None
        self._lock = asyncio.Lock()

    def _calc_dir_size_sync(self) -> int:
        if not self.camoufox_dir.exists():
            self._cached_size_mtime = -1.0
            self._cached_size_bytes = 0
            return 0
        cfg = self.camoufox_dir / "config.json"
        mtime = 0.0
        try:
            mtime = cfg.stat().st_mtime if cfg.exists() else self.camoufox_dir.stat().st_mtime
        except OSError:
            mtime = 0.0
        if mtime and mtime == self._cached_size_mtime and self._cached_size_bytes > 0:
            return self._cached_size_bytes
        total = 0
        for root_str, _, files in os.walk(self.camoufox_dir):
            for fn in files:
                try:
                    total += os.path.getsize(os.path.join(root_str, fn))
                except OSError:
                    pass
        self._cached_size_mtime = mtime
        self._cached_size_bytes = total
        return total

    def _inspect_installed_sync(self) -> dict[str, Any]:
        cfg_path = self.camoufox_dir / "config.json"
        if not cfg_path.is_file():
            return {"installed": False, "version": "", "active_rel": ""}
        try:
            cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
        except Exception:
            return {"installed": False, "version": "", "active_rel": ""}
        active_rel = str(cfg.get("active_version") or "").strip()
        if not active_rel:
            return {"installed": False, "version": "", "active_rel": ""}
        install_dir = (self.camoufox_dir / active_rel).resolve()
        if not str(install_dir).startswith(str(self.camoufox_dir.resolve()) + os.sep):
            return {"installed": False, "version": "", "active_rel": ""}
        bin_ok = (install_dir / "camoufox-bin").is_file() or (install_dir / "camoufox").is_file()
        if not bin_ok:
            return {"installed": False, "version": "", "active_rel": ""}

        ver_label = _SHA8_SUFFIX_RE.sub("", install_dir.name)
        ver_file = install_dir / "version.json"
        if ver_file.is_file():
            try:
                vmeta = json.loads(ver_file.read_text(encoding="utf-8"))
                v = str(vmeta.get("version") or "").strip()
                b = str(vmeta.get("build") or "").strip()
                if v and b:
                    ver_label = f"{v}-{b}"
                elif v:
                    ver_label = v
            except Exception:
                pass
        return {"installed": True, "version": ver_label, "active_rel": active_rel}

    async def _resolve_target_pin(self) -> dict[str, str]:
        if self.docker_mgr is not None:
            try:
                st = await self.docker_mgr.health()
                pin = (st.get("sandbox") or {}).get("camoufox_pin")
                if isinstance(pin, dict) and pin.get("tag") and pin.get("repo"):
                    return {
                        "tag": str(pin["tag"]),
                        "repo": str(pin["repo"]),
                        "repo_name": str(pin.get("repo_name") or "official").lower(),
                        "version": str(pin.get("version") or ""),
                        "build": str(pin.get("build") or ""),
                    }
            except Exception:
                pass
        return dict(DEFAULT_PIN)

    async def status_async(self) -> dict[str, Any]:
        running = bool(self._task and not self._task.done())
        if running:
            info = {"installed": bool(self._last_known_version), "version": self._last_known_version, "active_rel": ""}
            size_bytes = self._cached_size_bytes
        else:
            info, size_bytes = await asyncio.to_thread(
                lambda: (self._inspect_installed_sync(), self._calc_dir_size_sync())
            )
            self._last_known_version = info["version"] if info["installed"] else ""
        installed = bool(info["installed"])
        if installed and not running:
            self.phase = "ready"
        elif not installed and self.phase == "ready":
            self.phase = "idle"
            self.message = ""
        pin = await self._resolve_target_pin()
        target_spec = (
            f"{pin['version']}-{pin['build']}"
            if pin.get("version") and pin.get("build")
            else pin["tag"].lstrip("v")
        )
        if self.latest_version:
            latest = self.latest_version
        elif installed and info["version"] and not is_newer_version(target_spec, info["version"]):
            latest = info["version"]
        else:
            latest = target_spec
        update_available = bool(installed and latest and info["version"] and is_newer_version(latest, info["version"]))
        return {
            "phase": self.phase,
            "mode": self.mode if running else "",
            "progress": self.progress if running else (100 if installed else 0),
            "installing_version": self.installing_version if running else "",
            "installed": installed,
            "version": info["version"],
            "target_version": target_spec,
            "latest_version": latest,
            "update_available": update_available,
            "size_bytes": size_bytes,
            "last_checked_at": self.last_checked_at,
            "check_error": self.check_error,
            "home": SANDBOX_CAMOUFOX_CACHE,
            "host_home": str(self.cache_root),
            "message": self.message,
            "log": self.log[-120:],
            "running": running,
        }

    def start_install(self, version_tag: str = "", mode: str = "install") -> dict[str, Any]:
        if self._task and not self._task.done():
            return {
                "phase": self.phase,
                "mode": self.mode,
                "progress": self.progress,
                "installing_version": self.installing_version,
                "installed": bool(self._last_known_version),
                "version": self._last_known_version,
                "target_version": f"{DEFAULT_PIN['version']}-{DEFAULT_PIN['build']}",
                "latest_version": self.latest_version or f"{DEFAULT_PIN['version']}-{DEFAULT_PIN['build']}",
                "update_available": False,
                "size_bytes": self._cached_size_bytes,
                "last_checked_at": self.last_checked_at,
                "check_error": self.check_error,
                "home": SANDBOX_CAMOUFOX_CACHE,
                "message": self.message,
                "log": self.log[-120:],
                "running": True,
            }
        effective_tag = version_tag.strip()
        if not effective_tag and mode == "update" and (self.latest_tag or self.latest_version):
            effective_tag = self.latest_tag or self.latest_version
        self.phase = "installing"
        self.mode = mode or "install"
        self.progress = 2
        self.installing_version = effective_tag.lstrip("v") or f"{DEFAULT_PIN['version']}-{DEFAULT_PIN['build']}"
        self.message = "准备下载 Camoufox 浏览器…"
        self.log = []
        self._cached_size_mtime = -1.0
        self._task = asyncio.create_task(self._install(override_tag=effective_tag))
        return {
            "phase": self.phase,
            "mode": self.mode,
            "progress": self.progress,
            "installing_version": self.installing_version,
            "installed": bool(self._last_known_version),
            "version": self._last_known_version,
            "target_version": f"{DEFAULT_PIN['version']}-{DEFAULT_PIN['build']}",
            "latest_version": self.latest_version or f"{DEFAULT_PIN['version']}-{DEFAULT_PIN['build']}",
            "update_available": False,
            "size_bytes": self._cached_size_bytes,
            "last_checked_at": self.last_checked_at,
            "check_error": self.check_error,
            "home": SANDBOX_CAMOUFOX_CACHE,
            "message": self.message,
            "log": self.log[-120:],
            "running": True,
        }

    def _github_headers(self) -> dict[str, str]:
        headers = {"Accept": "application/vnd.github+json", "User-Agent": "jinghong/1.0"}
        token = (os.environ.get("JINGHONG_GITHUB_TOKEN") or os.environ.get("GITHUB_TOKEN") or "").strip()
        if token:
            headers["Authorization"] = f"Bearer {token}"
        return headers

    async def check_update_async(self) -> dict[str, Any]:
        pin = await self._resolve_target_pin()
        repo = pin["repo"]
        arch = "arm64" if platform.machine().lower() in ("arm64", "aarch64") else "x86_64"
        suffix = f"lin.{arch}.zip"
        info = await asyncio.to_thread(self._inspect_installed_sync)
        best_ver = ""
        best_tag = ""
        self.check_error = ""
        try:
            headers = self._github_headers()
            async with httpx.AsyncClient(timeout=15.0, follow_redirects=True) as client:
                resp = await client.get(f"https://api.github.com/repos/{repo}/releases?per_page=30", headers=headers)
                if resp.status_code == 200:
                    payload = resp.json()
                    if isinstance(payload, list):
                        for rel in payload:
                            if not isinstance(rel, dict) or rel.get("draft"):
                                continue
                            assets = rel.get("assets") or []
                            if not any(_is_compatible_camoufox_asset(str(a.get("name") or ""), suffix) for a in assets):
                                continue
                            cand_tag = str(rel.get("tag_name") or "").strip()
                            cand_ver = cand_tag.lstrip("v")
                            if cand_ver and (not best_ver or is_newer_version(cand_ver, best_ver)):
                                best_tag = cand_tag
                                best_ver = cand_ver
                elif resp.status_code == 403:
                    self.check_error = "GitHub API 触发匿名限流（HTTP 403），可配置 JINGHONG_GITHUB_TOKEN 后重试"
                    self._say(f"[camoufox] 检查上游版本失败：{self.check_error}")
                else:
                    self.check_error = f"GitHub API 返回 HTTP {resp.status_code}"
                    self._say(f"[camoufox] 检查上游版本失败：{self.check_error}")
        except Exception as exc:
            self.check_error = str(exc)
            self._say(f"[camoufox] 检查上游版本失败：{exc}")
        if best_ver:
            self.latest_version = best_ver
            self.latest_tag = best_tag
        elif not self.latest_version and not self.check_error:
            self.latest_version = (
                f"{pin['version']}-{pin['build']}" if pin.get("version") and pin.get("build") else pin["tag"].lstrip("v")
            )
            self.latest_tag = pin["tag"]
        self.last_checked_at = time.time()
        if not self.check_error:
            if info["installed"]:
                self._say(f"[camoufox] 本地 {info['version']} · 上游 {self.latest_version or info['version']}")
            else:
                self._say(f"[camoufox] 尚未安装 · 目标 {self.latest_version}")
        return await self.status_async()

    async def repair_async(self) -> dict[str, Any]:
        if self._task and not self._task.done():
            return await self.status_async()

        def _verify_and_fix() -> tuple[bool, str]:
            info = self._inspect_installed_sync()
            if not info["installed"]:
                return False, "未检测到已安装的 Camoufox 缓存，请先初始化"
            install_dir = (self.camoufox_dir / info["active_rel"]).resolve()
            (self.camoufox_dir / ".0.5_FLAG").touch()
            fixed = 0
            for root_str, dirs, files in os.walk(install_dir):
                os.chmod(root_str, 0o755)
                for d in dirs:
                    os.chmod(os.path.join(root_str, d), 0o755)
                for fn in files:
                    fp = os.path.join(root_str, fn)
                    if fn in ("camoufox-bin", "camoufox", "plugin-container", "updater"):
                        os.chmod(fp, 0o755)
                        fixed += 1
            return True, f"校验通过 · Camoufox {info['version']}（权限已对齐 {fixed} 项，无需重下）"

        self._say("[camoufox] 开始校验 config.json 与二进制权限…")
        ok, msg = await asyncio.to_thread(_verify_and_fix)
        self._say(f"[camoufox] {msg}")

        # Files and permissions can be intact while the browser still refuses to launch
        # (missing shared library, stale X display, corrupt profile). Ask the sandbox to
        # start a throwaway session and close it immediately. This never touches the host
        # process tree: the browser only ever runs inside the sandbox container.
        launch_ok = False
        launch_detail = "已跳过启动探测（基础校验未通过）"
        if ok:
            launch_ok, launch_detail = await self._probe_launch()
            self._say(f"[camoufox] 启动探测：{launch_detail}")

        self._cached_size_mtime = -1.0
        st = await self.status_async()
        st["ok"] = ok
        st["repair_message"] = msg
        st["launch_ok"] = launch_ok
        st["launch_detail"] = launch_detail
        return st

    async def _probe_launch(self, timeout_sec: float = 20.0) -> tuple[bool, str]:
        """Start a disposable sandbox browser session to prove Camoufox actually launches.

        Uses a dedicated session id so a probe can never disturb an operator's live
        session. The probe session is always closed, even when startup fails.
        """
        if self.docker_mgr is None:
            return False, "未接入沙箱管理器，无法探测启动"

        probe_sid = f"selfcheck_{uuid.uuid4().hex[:8]}"
        try:
            # No proxy, no capture: the probe must not consume a proxy slot or write artifacts.
            await asyncio.wait_for(
                self.docker_mgr.sandbox_rpc(
                    "POST",
                    "browser/start",
                    json_body={
                        "session_id": probe_sid,
                        "proxy_url": "",
                        "geo_profile": {},
                        "capture_id": "",
                        "block_heavy_media": True,
                    },
                    timeout=timeout_sec,
                ),
                timeout=timeout_sec,
            )
            return True, "启动成功（沙箱临时会话已就绪）"
        except asyncio.TimeoutError:
            return False, f"启动探测超时（{timeout_sec:.0f}s，浏览器未在时限内就绪）"
        except Exception as exc:
            detail = str(exc).strip() or type(exc).__name__
            return False, f"启动失败：{detail[:300]}"
        finally:
            # Always release the probe session and its resources.
            try:
                await asyncio.wait_for(
                    self.docker_mgr.sandbox_rpc(
                        "POST",
                        "browser/close",
                        json_body={"session_id": probe_sid, "include_children": True},
                        timeout=10.0,
                    ),
                    timeout=10.0,
                )
            except Exception:
                self._say(f"[camoufox] 探测会话 {probe_sid} 清理超时，已忽略")

    def _say(self, line: str) -> None:
        stamp = time.strftime("%H:%M:%S")
        self.log.append(f"[{stamp}] {line}")
        if len(self.log) > 400:
            self.log = self.log[-400:]
        self.message = line

    async def _download_asset_resumable(
        self,
        dl_url: str,
        zip_dest: Path,
        *,
        total_size: int = 0,
        expected_sha256: str = "",
        max_attempts: int = 8,
        retry_delay_sec: float = 2.0,
    ) -> tuple[str, int]:
        """Download a large release archive with validated HTTP Range resume and atomic `.part` swap."""
        target_url = await _validate_download_url_dns(dl_url)
        known_total = max(0, int(total_size or 0))
        if known_total > _MAX_CAMOUFOX_ARCHIVE_BYTES:
            raise RuntimeError(f"Camoufox 安装包体积超出上限（{known_total} 字节）")
        disk_checked_for = 0
        if known_total > 0:
            _ensure_disk_space(zip_dest.parent, known_total)
            disk_checked_for = known_total

        part_dest = zip_dest.with_name(f"{zip_dest.name}.part")
        eff_attempts = max(1, int(max_attempts))
        last_pct_logged = -5
        last_exc: Exception | None = None
        validator = ""

        for attempt in range(1, eff_attempts + 1):
            existing = part_dest.stat().st_size if part_dest.exists() else 0
            if known_total > 0 and existing == known_total:
                last_exc = None
                break
            if known_total > 0 and existing > known_total:
                part_dest.unlink(missing_ok=True)
                existing = 0
                validator = ""
                last_pct_logged = -5

            req_headers: dict[str, str] = {
                "User-Agent": "jinghong/1.0",
                "Accept-Encoding": "identity",
            }
            if existing > 0:
                req_headers["Range"] = f"bytes={existing}-"
                if validator:
                    req_headers["If-Range"] = validator

            try:
                async with httpx.AsyncClient(
                    timeout=httpx.Timeout(30.0, read=180.0),
                    follow_redirects=False,
                ) as client:
                    cur_url = target_url
                    hops = 0
                    while True:
                        async with client.stream("GET", cur_url, headers=req_headers) as r:
                            if r.status_code in (301, 302, 303, 307, 308):
                                loc = (r.headers.get("location") or "").strip()
                                if not loc or hops >= _MAX_REDIRECT_HOPS:
                                    raise RuntimeError("Camoufox 下载重定向次数过多或缺少 Location 头")
                                cur_url = await _validate_download_url_dns(urllib.parse.urljoin(cur_url, loc))
                                hops += 1
                                continue

                            if r.status_code == 416:
                                cr416 = _CONTENT_RANGE_416_RE.match((r.headers.get("content-range") or "").strip())
                                cr416_total = int(cr416.group(1)) if cr416 else 0
                                if (
                                    cr416
                                    and existing > 0
                                    and cr416_total == existing
                                    and (known_total == 0 or cr416_total == known_total)
                                    and _validator_matches(validator, r.headers)
                                ):
                                    known_total = existing
                                    last_exc = None
                                    break
                                if existing == 0:
                                    raise RuntimeError("服务端返回 HTTP 416（非断点续传请求）")
                                part_dest.unlink(missing_ok=True)
                                validator = ""
                                last_pct_logged = -5
                                raise httpx.RemoteProtocolError("HTTP 416 range not satisfiable; restarting from 0")

                            if r.status_code in _RETRYABLE_HTTP_STATUSES:
                                wait_override = _parse_retry_after(r.headers, 0.0)
                                exc = httpx.RemoteProtocolError(f"transient HTTP {r.status_code}")
                                exc._retry_after = wait_override  # type: ignore[attr-defined]
                                raise exc

                            if r.status_code not in (200, 206):
                                raise RuntimeError(f"Camoufox 下载失败 (HTTP {r.status_code})")

                            resuming = False
                            if r.status_code == 206:
                                content_enc = (r.headers.get("content-encoding") or "").strip().lower()
                                cr_match = _CONTENT_RANGE_RE.match((r.headers.get("content-range") or "").strip())
                                if existing <= 0 or content_enc not in ("", "identity") or not cr_match:
                                    part_dest.unlink(missing_ok=True)
                                    validator = ""
                                    last_pct_logged = -5
                                    raise httpx.RemoteProtocolError("invalid HTTP 206 Content-Range or encoding; restarting")
                                cr_start = int(cr_match.group(1))
                                cr_end = int(cr_match.group(2))
                                cr_total_raw = cr_match.group(3)
                                cr_total = int(cr_total_raw) if cr_total_raw.isdigit() else 0
                                if (
                                    cr_start != existing
                                    or cr_end < cr_start
                                    or (known_total > 0 and cr_total > 0 and cr_total != known_total)
                                    or not _validator_matches(validator, r.headers)
                                ):
                                    part_dest.unlink(missing_ok=True)
                                    validator = ""
                                    last_pct_logged = -5
                                    raise httpx.RemoteProtocolError(
                                        f"mismatched HTTP 206 range ({cr_start}-{cr_end}/{cr_total_raw}) or validator; restarting"
                                    )
                                if not known_total and cr_total > 0:
                                    known_total = cr_total
                                if not validator:
                                    validator = _extract_strong_validator(r.headers)
                                resuming = True
                            else:
                                # HTTP 200: full body overwrite from offset 0
                                cl = _parse_positive_int(r.headers.get("content-length"))
                                if known_total > 0 and cl > 0 and cl != known_total:
                                    part_dest.unlink(missing_ok=True)
                                    validator = ""
                                    last_pct_logged = -5
                                    raise httpx.RemoteProtocolError(
                                        f"mismatched HTTP 200 Content-Length ({cl} != {known_total}); restarting"
                                    )
                                existing = 0
                                last_pct_logged = -5
                                validator = _extract_strong_validator(r.headers)
                                if not known_total and cl > 0:
                                    known_total = cl

                            if known_total > _MAX_CAMOUFOX_ARCHIVE_BYTES:
                                part_dest.unlink(missing_ok=True)
                                raise RuntimeError(f"Camoufox 安装包体积超出上限（{known_total} 字节）")
                            if known_total > disk_checked_for:
                                _ensure_disk_space(zip_dest.parent, known_total)
                                disk_checked_for = known_total

                            max_allowed = (
                                min(_MAX_CAMOUFOX_ARCHIVE_BYTES, known_total)
                                if known_total > 0
                                else _MAX_CAMOUFOX_ARCHIVE_BYTES
                            )
                            mode = "ab" if resuming else "wb"
                            downloaded = existing
                            with part_dest.open(mode) as fh:
                                async for chunk in r.aiter_bytes():
                                    if not chunk:
                                        continue
                                    downloaded += len(chunk)
                                    if downloaded > _MAX_CAMOUFOX_ARCHIVE_BYTES:
                                        fh.close()
                                        part_dest.unlink(missing_ok=True)
                                        raise RuntimeError(
                                            f"Camoufox 安装包流式体积超出上限（>{_MAX_CAMOUFOX_ARCHIVE_BYTES} 字节）"
                                        )
                                    if downloaded > max_allowed:
                                        fh.close()
                                        part_dest.unlink(missing_ok=True)
                                        validator = ""
                                        last_pct_logged = -5
                                        raise httpx.RemoteProtocolError(
                                            f"download exceeded expected ceiling ({downloaded} > {max_allowed} bytes)"
                                        )
                                    fh.write(chunk)
                                    if known_total > 0:
                                        pct = int(downloaded * 100 / known_total)
                                        self.progress = max(8, min(72, 8 + int(pct * 0.64)))
                                        if pct >= last_pct_logged + 5:
                                            last_pct_logged = pct
                                            self._say(
                                                f"[camoufox] 下载进度：{pct}%（{downloaded // 1048576} / {known_total // 1048576} MB）"
                                            )
                            break

                actual = part_dest.stat().st_size if part_dest.exists() else 0
                if known_total > 0 and actual < known_total:
                    raise httpx.RemoteProtocolError(
                        f"incomplete download ({actual}/{known_total} bytes)"
                    )
                if actual <= 0:
                    raise httpx.RemoteProtocolError("empty download body")
                last_exc = None
                break
            except (
                httpx.NetworkError,
                httpx.TimeoutException,
                httpx.ProtocolError,
                httpx.ProxyError,
            ) as exc:
                last_exc = exc
                safe_detail = _redact_url_queries(str(exc) or type(exc).__name__)
                actual = part_dest.stat().st_size if part_dest.exists() else 0
                if attempt >= eff_attempts:
                    raise RuntimeError(
                        f"下载 Camoufox 在重试 {eff_attempts} 次后仍中断（已下 {actual // 1048576} MB）：{safe_detail}"
                    ) from exc
                self._say(
                    f"[camoufox] 连接中断，已保留 {actual // 1048576} MB，准备断点续传（第 {attempt + 1}/{eff_attempts} 次）…"
                )
                retry_after = float(getattr(exc, "_retry_after", 0.0) or 0.0)
                if retry_delay_sec > 0 or retry_after > 0:
                    delay = retry_after if retry_after > 0 else min(retry_delay_sec * (2 ** (attempt - 1)), 30.0)
                    await asyncio.sleep(delay)

        if last_exc is not None:
            raise RuntimeError(f"下载 Camoufox 失败：{_redact_url_queries(str(last_exc))}") from last_exc

        final_size = part_dest.stat().st_size if part_dest.exists() else 0
        if final_size <= 0 or (known_total > 0 and final_size != known_total):
            part_dest.unlink(missing_ok=True)
            raise RuntimeError(f"安装包大小校验失败（期望 {known_total}，实际 {final_size} 字节）")

        def _hash_file() -> str:
            hasher = hashlib.sha256()
            with part_dest.open("rb") as fh:
                while True:
                    block = fh.read(4 * 1024 * 1024)
                    if not block:
                        break
                    hasher.update(block)
            return hasher.hexdigest()

        sha256_hex = await asyncio.to_thread(_hash_file)
        clean_expected = (expected_sha256 or "").strip().lower()
        if clean_expected.startswith("sha256:"):
            clean_expected = clean_expected[7:].strip()
        if clean_expected and sha256_hex.lower() != clean_expected:
            part_dest.unlink(missing_ok=True)
            raise RuntimeError("安装包 SHA-256 校验失败，已丢弃损坏文件")

        part_dest.replace(zip_dest)
        return sha256_hex, final_size

    async def _install(self, override_tag: str = "") -> None:
        async with self._lock:
            staging = self.data_dir / f".camoufox_staging_{uuid.uuid4().hex[:8]}"
            install_path: Path | None = None
            tmp_extract: Path | None = None
            try:
                staging.mkdir(parents=True, exist_ok=True)
                self.camoufox_dir.mkdir(parents=True, exist_ok=True)

                pin = await self._resolve_target_pin()
                repo = pin["repo"]
                repo_name = pin["repo_name"].lower()
                tag = override_tag or pin["tag"]
                if tag and not tag.startswith("v"):
                    tag = f"v{tag}"
                arch = "arm64" if platform.machine().lower() in ("arm64", "aarch64") else "x86_64"
                self.progress = 5
                self._say(f"[camoufox] 查询 GitHub Release: {repo} @ {tag} (lin.{arch})…")

                api_url = f"https://api.github.com/repos/{repo}/releases/tags/{tag}"
                headers = self._github_headers()
                async with httpx.AsyncClient(timeout=30.0, follow_redirects=True) as client:
                    resp = await client.get(api_url, headers=headers)
                    if resp.status_code != 200:
                        raise RuntimeError(f"拉取 Camoufox Release 失败 (HTTP {resp.status_code}): {resp.text[:200]}")
                    release = resp.json()

                suffix = f"lin.{arch}.zip"
                asset = next(
                    (a for a in release.get("assets", []) if _is_compatible_camoufox_asset(str(a.get("name") or ""), suffix)),
                    None,
                )
                if not asset:
                    raise RuntimeError(f"Release {tag} 中未找到兼容的 Camoufox 安装包 (camoufox-*{suffix})")

                dl_url = str(asset["browser_download_url"])
                asset_name = str(asset["name"])
                total_size = int(asset.get("size") or 0)
                expected_digest = str(asset.get("digest") or "").strip()
                zip_dest = staging / asset_name
                self._say(
                    f"下载 {asset_name}（{round(total_size / (1024 * 1024), 1)} MB）…"
                    if total_size
                    else f"下载 {asset_name}…"
                )

                sha256_hex, downloaded = await self._download_asset_resumable(
                    dl_url,
                    zip_dest,
                    total_size=total_size,
                    expected_sha256=expected_digest,
                )
                if not zipfile.is_zipfile(zip_dest):
                    raise RuntimeError("下载的 Camoufox 安装包不是有效的 ZIP 文件")
                sha8 = sha256_hex[:8]
                stripped_tag = tag.lstrip("v")
                if override_tag:
                    version = stripped_tag.split("-", 1)[0]
                    build = stripped_tag.split("-", 1)[1] if "-" in stripped_tag else "release"
                else:
                    version = pin["version"] or stripped_tag.split("-", 1)[0]
                    build = pin["build"] or (stripped_tag.split("-", 1)[1] if "-" in stripped_tag else "release")
                folder_name = f"{version}-{build}-{sha8}"
                browsers_repo_dir = self.camoufox_dir / "browsers" / repo_name
                browsers_repo_dir.mkdir(parents=True, exist_ok=True)
                install_path = browsers_repo_dir / folder_name
                tmp_extract = browsers_repo_dir / f".tmp_{folder_name}_{uuid.uuid4().hex[:6]}"

                self.progress = 76
                self._say("[camoufox] 正在解压并自动裁剪非 Windows 字体组（节省 ~1.06 GB）…")

                def _extract_pruned() -> int:
                    extracted = 0
                    tmp_extract.mkdir(parents=True, exist_ok=True)
                    with zipfile.ZipFile(zip_dest, "r") as zf:
                        for info in zf.infolist():
                            rel = info.filename.lstrip("/")
                            if not rel or ".." in Path(rel).parts:
                                continue
                            if any(rel.startswith(pref) for pref in _SKIP_FONT_PREFIXES):
                                continue
                            dest = (tmp_extract / rel).resolve()
                            if not str(dest).startswith(str(tmp_extract.resolve()) + os.sep) and dest != tmp_extract.resolve():
                                continue
                            if info.is_dir():
                                dest.mkdir(parents=True, exist_ok=True)
                            else:
                                dest.parent.mkdir(parents=True, exist_ok=True)
                                with zf.open(info, "r") as src, dest.open("wb") as dst:
                                    shutil.copyfileobj(src, dst)
                                extracted += 1
                    # Apply 0755 permissions matching Camoufox's own installer
                    for root_str, dirs, files in os.walk(tmp_extract):
                        os.chmod(root_str, 0o755)
                        for d in dirs:
                            os.chmod(os.path.join(root_str, d), 0o755)
                        for fn in files:
                            os.chmod(os.path.join(root_str, fn), 0o755)
                    return extracted

                count = await asyncio.to_thread(_extract_pruned)
                if not (tmp_extract / "camoufox-bin").exists():
                    raise RuntimeError("解压后的 Camoufox 目录缺少 camoufox-bin 可执行文件")
                self.progress = 92
                self._say(f"[camoufox] 解压完成（{count} 个文件），写入版本清单…")

                meta = {
                    "version": version,
                    "build": build,
                    "prerelease": bool(release.get("prerelease", False)),
                    "asset_id": asset.get("id"),
                    "asset_size": total_size or downloaded,
                    "asset_updated_at": asset.get("updated_at") or "",
                    "sha256": sha256_hex,
                    "created_at": asset.get("created_at") or release.get("published_at") or "",
                    "interface": 1,
                }
                (tmp_extract / "version.json").write_text(json.dumps(meta, ensure_ascii=False), encoding="utf-8")

                # Swap inside `browsers/<repo_name>` without touching `self.cache_root` inode
                if install_path.exists():
                    old_same = browsers_repo_dir / f".old_{uuid.uuid4().hex[:6]}"
                    install_path.rename(old_same)
                    tmp_extract.rename(install_path)
                    shutil.rmtree(old_same, ignore_errors=True)
                else:
                    tmp_extract.rename(install_path)

                (self.camoufox_dir / ".0.5_FLAG").touch()
                active_rel = f"browsers/{repo_name}/{folder_name}"
                cfg_payload: dict[str, Any] = {"active_version": active_rel}
                pin_spec = f"{pin['version']}-{pin['build']}" if pin.get("version") and pin.get("build") else pin["tag"].lstrip("v")
                installed_spec = f"{version}-{build}"
                if override_tag or (pin_spec and installed_spec != pin_spec):
                    cfg_payload["pinned"] = installed_spec
                    cfg_payload["pinned_sha"] = sha256_hex
                cfg_tmp = self.camoufox_dir / f".config.{uuid.uuid4().hex[:6]}.json"
                cfg_tmp.write_text(
                    json.dumps(cfg_payload, ensure_ascii=False, indent=2) + "\n",
                    encoding="utf-8",
                )
                cfg_tmp.replace(self.camoufox_dir / "config.json")

                # Prune older browser versions to keep volume slim
                for child in browsers_repo_dir.iterdir():
                    if child.name != folder_name:
                        shutil.rmtree(child, ignore_errors=True)

                self._last_known_version = installed_spec
                self._cached_size_mtime = -1.0
                self.progress = 100
                self.phase = "ready"
                self.mode = ""
                self._say(f"[camoufox] 安装完成：Camoufox {version}-{build}（沙盒已立即可用）")
            except Exception as exc:
                if tmp_extract is not None and tmp_extract.exists():
                    shutil.rmtree(tmp_extract, ignore_errors=True)
                if install_path is not None and not (install_path / "version.json").exists():
                    shutil.rmtree(install_path, ignore_errors=True)
                safe_msg = _redact_url_queries(str(exc))
                self.phase = "error"
                self.mode = ""
                self.message = safe_msg
                self._say(f"[camoufox] 失败：{safe_msg}")
            finally:
                shutil.rmtree(staging, ignore_errors=True)
