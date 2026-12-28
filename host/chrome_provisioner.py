"""On-demand Chrome 159 runtime provisioner for the Chrome + Patchright engine.

Downloads official Chrome for Testing archives into `data/chrome_cache` on the host.
The sandbox container mounts that directory at `/opt/chrome-cache`, so browser
binaries never need to be baked into the Docker image and never require a license key.
"""

from __future__ import annotations

import asyncio
import json
import os
import platform
import re
import shutil
import stat
import time
import urllib.parse
import uuid
import zipfile
from pathlib import Path
from typing import Any

import httpx

from .camoucat_provisioner import (
    _CONTENT_RANGE_416_RE,
    _CONTENT_RANGE_RE,
    _MAX_REDIRECT_HOPS,
    _ensure_disk_space,
    _extract_strong_validator,
    _parse_positive_int,
    _redact_url_queries,
    _validate_download_url_dns,
    _validator_matches,
)

CHROME_CACHE_DIR_NAME = "chrome_cache"
SANDBOX_CHROME_CACHE = "/opt/chrome-cache"
DEFAULT_CHROME_VERSION = "159.0.8154.112"
CHROME_MAJOR_SERIES = "159."
KNOWN_GOOD_VERSIONS_URL = (
    "https://googlechromelabs.github.io/chrome-for-testing/known-good-versions-with-downloads.json"
)
CFT_DOWNLOAD_BASE = "https://storage.googleapis.com/chrome-for-testing-public"
_MAX_ARCHIVE_BYTES = 4 * 1024 * 1024 * 1024
_VERSION_RE = re.compile(r"^[0-9]+(?:\.[0-9]+){1,3}$")
_RETRYABLE_STATUSES = frozenset({429, 500, 502, 503, 504})
_EXEC_FILES = frozenset(
    {
        "chrome",
        "chrome-wrapper",
        "chrome_crashpad_handler",
        "chrome_sandbox",
        "nacl_helper",
        "nacl_helper_bootstrap",
    }
)


def _platform_spec() -> tuple[str, str]:
    machine = platform.machine().lower()
    if machine in ("arm64", "aarch64"):
        return "linux-arm64", "chrome-linux-arm64"
    if machine in ("x86_64", "amd64"):
        return "linux64", "chrome-linux64"
    raise RuntimeError(f"不支持的 CPU 架构：{platform.machine()}")


def _archive_url(version: str, cft_platform: str) -> str:
    return f"{CFT_DOWNLOAD_BASE}/{version}/{cft_platform}/chrome-{cft_platform}.zip"


def _fix_permissions_sync(install_dir: Path) -> int:
    fixed = 0
    for root_str, dirs, files in os.walk(install_dir):
        os.chmod(root_str, 0o755)
        for d in dirs:
            os.chmod(os.path.join(root_str, d), 0o755)
        for fn in files:
            fp = Path(root_str) / fn
            try:
                st = fp.stat()
            except OSError:
                continue
            if fn in _EXEC_FILES or fn.startswith("chrome") or fn.endswith(".so") or ".so." in fn or (st.st_mode & stat.S_IXUSR):
                if not fp.is_symlink():
                    os.chmod(fp, st.st_mode | 0o755)
                    fixed += 1
            else:
                os.chmod(fp, st.st_mode | 0o644)
    return fixed


def _is_newer_patch(candidate: str, current: str) -> bool:
    try:
        c_parts = [int(x) for x in candidate.split(".")]
        cur_parts = [int(x) for x in current.split(".")]
        return c_parts > cur_parts
    except ValueError:
        return bool(candidate and current and candidate != current)


class ChromeProvisioner:
    """Downloads and verifies the pinned Chrome for Testing bundle for Chrome + Patchright."""

    def __init__(self, data_dir: Path, docker_mgr: Any = None) -> None:
        self.data_dir = data_dir.resolve()
        self.docker_mgr = docker_mgr
        self.cache_root = (self.data_dir / CHROME_CACHE_DIR_NAME).resolve()
        self.chrome_dir = self.cache_root / "chrome"
        self.cache_root.mkdir(parents=True, exist_ok=True)
        self.phase = "idle"
        self.mode = ""
        self.progress = 0
        self.installing_version = ""
        self.message = ""
        self.log: list[str] = []
        self.latest_version = ""
        self.last_checked_at = 0.0
        self.check_error = ""
        init_info = self._inspect_installed_sync()
        self._last_known_installed = bool(init_info["installed"])
        self._last_known_version = str(init_info["version"] or "") if init_info["installed"] else ""
        self._task: asyncio.Task[None] | None = None

    def _active_json_path(self) -> Path:
        return self.cache_root / "active.json"

    def _write_active_sync(self, version: str, binary_rel: str, cft_platform: str, folder_name: str) -> None:
        payload = {
            "version": version,
            "binary_rel": binary_rel,
            "cft_platform": cft_platform,
            "folder_name": folder_name,
            "updated_at": time.time(),
        }
        tmp = self.cache_root / f".active.{uuid.uuid4().hex[:8]}.json"
        tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        tmp.replace(self._active_json_path())

    def _inspect_installed_sync(self) -> dict[str, Any]:
        active_file = self._active_json_path()
        if active_file.is_file():
            try:
                data = json.loads(active_file.read_text(encoding="utf-8"))
                binary_rel = str(data.get("binary_rel") or "").strip()
                version = str(data.get("version") or "").strip()
                binary_path = (self.cache_root / binary_rel).resolve()
                if binary_rel and str(binary_path).startswith(str(self.cache_root) + os.sep) and binary_path.is_file():
                    return {"installed": True, "version": version, "binary_rel": binary_rel}
            except Exception:
                pass
        if self.chrome_dir.is_dir():
            for child in sorted(self.chrome_dir.iterdir(), reverse=True):
                if not child.is_dir() or child.name.startswith("."):
                    continue
                for folder in ("chrome-linux-arm64", "chrome-linux64"):
                    binary = child / folder / "chrome"
                    if binary.is_file():
                        rel = f"{child.relative_to(self.cache_root).as_posix()}/{folder}/chrome"
                        return {"installed": True, "version": child.name.split("-")[0], "binary_rel": rel}
        return {"installed": False, "version": "", "binary_rel": ""}

    def _dir_size_bytes_sync(self) -> int:
        total = 0
        if self.chrome_dir.is_dir():
            for root_str, _, files in os.walk(self.chrome_dir):
                for fn in files:
                    try:
                        total += os.path.getsize(os.path.join(root_str, fn))
                    except OSError:
                        pass
        return total

    async def status_async(self, *, docker_health: dict[str, Any] | None = None) -> dict[str, Any]:
        running = bool(self._task and not self._task.done())
        if running:
            info = {"installed": self._last_known_installed, "version": self._last_known_version}
        else:
            scanned = await asyncio.to_thread(self._inspect_installed_sync)
            # Re-check after awaiting to_thread in case start_install() launched while suspended
            running = bool(self._task and not self._task.done())
            if running:
                info = {"installed": self._last_known_installed, "version": self._last_known_version}
            else:
                info = scanned
                self._last_known_installed = bool(info["installed"])
                self._last_known_version = str(info["version"] or "") if info["installed"] else ""
        installed = bool(info["installed"])
        if not running:
            if installed:
                if self.phase != "error":
                    self.phase = "ready"
            elif self.phase == "ready":
                self.phase = "idle"
                self.message = ""
        latest = self.latest_version or DEFAULT_CHROME_VERSION
        update_available = (
            bool(installed and info["version"] and _is_newer_patch(latest, info["version"]))
            if not running
            else False
        )
        return {
            "phase": self.phase,
            "mode": self.mode if running else "",
            "progress": self.progress if running else (100 if installed else 0),
            "installing": running,
            "installing_version": self.installing_version if running else "",
            "installed": installed,
            "version": info["version"],
            "target_version": DEFAULT_CHROME_VERSION,
            "latest_version": latest,
            "update_available": update_available,
            "size_bytes": await asyncio.to_thread(self._dir_size_bytes_sync),
            "last_checked_at": self.last_checked_at,
            "check_error": self.check_error,
            "home": SANDBOX_CHROME_CACHE,
            "host_home": str(self.cache_root),
            "message": self.message,
            "log": self.log[-120:],
            "running": running,
            "engine": "chrome",
            "runtime": "patchright",
        }

    async def check_update_async(self) -> dict[str, Any]:
        self.check_error = ""
        cft_platform, _ = _platform_spec()
        info = await asyncio.to_thread(self._inspect_installed_sync)
        try:
            async with httpx.AsyncClient(timeout=20.0, follow_redirects=False, trust_env=True) as client:
                cur_url = await _validate_download_url_dns(KNOWN_GOOD_VERSIONS_URL, label="Chrome")
                hops = 0
                while True:
                    resp = await client.get(cur_url, headers={"User-Agent": "jinghong-chrome-provisioner/1.0"})
                    if resp.status_code in (301, 302, 303, 307, 308):
                        loc = (resp.headers.get("location") or "").strip()
                        if not loc or hops >= _MAX_REDIRECT_HOPS:
                            raise RuntimeError("Chrome 版本清单重定向次数过多或缺少 Location 头")
                        cur_url = await _validate_download_url_dns(urllib.parse.urljoin(cur_url, loc), label="Chrome")
                        hops += 1
                        continue
                    resp.raise_for_status()
                    payload = resp.json()
                    break
            versions = payload.get("versions") if isinstance(payload, dict) else []
            best = ""
            for item in versions or []:
                if not isinstance(item, dict):
                    continue
                ver = str(item.get("version") or "").strip()
                if not ver.startswith(CHROME_MAJOR_SERIES):
                    continue
                downloads = (item.get("downloads") or {}).get("chrome") or []
                if not any(isinstance(d, dict) and d.get("platform") == cft_platform for d in downloads):
                    continue
                if not best or _is_newer_patch(ver, best):
                    best = ver
            self.latest_version = best or DEFAULT_CHROME_VERSION
        except Exception as exc:
            self.check_error = _redact_url_queries(str(exc))[:200]
            self.latest_version = DEFAULT_CHROME_VERSION
        self.last_checked_at = time.time()
        if info["installed"]:
            self._say(f"[chrome] 本地 {info['version']} · 159 系列最新 {self.latest_version}")
        else:
            self._say(f"[chrome] 尚未安装 · 目标 {DEFAULT_CHROME_VERSION}")
        return await self.status_async()

    def _say(self, line: str) -> None:
        stamp = time.strftime("%H:%M:%S")
        self.log.append(f"[{stamp}] {line}")
        if len(self.log) > 400:
            self.log = self.log[-400:]
        self.message = line

    def start_install(self, version_tag: str = "", mode: str = "install") -> dict[str, Any]:
        if self._task and not self._task.done():
            return self._sync_status_snapshot(running=True)
        version = (version_tag or "").strip() or self.latest_version or DEFAULT_CHROME_VERSION
        if not _VERSION_RE.fullmatch(version):
            raise ValueError(f"非法的 Chrome 版本号：{version!r}")
        # Refresh disk state before starting so update/repair preserves installed=True & existing version
        # even if start_install() is invoked before the first status_async() poll, and mode always
        # matches actual disk installation state.
        cur_info = self._inspect_installed_sync()
        self._last_known_installed = bool(cur_info["installed"])
        self._last_known_version = str(cur_info["version"] or "") if cur_info["installed"] else ""
        self.phase = "installing"
        self.mode = "update" if self._last_known_installed else "install"
        self.progress = 2
        self.installing_version = version
        self.message = f"准备下载 Chrome {version}…"
        self.log = []
        self.check_error = ""
        self._task = asyncio.create_task(self._install(version))
        return self._sync_status_snapshot(running=True)

    def _sync_status_snapshot(self, *, running: bool) -> dict[str, Any]:
        info = (
            self._inspect_installed_sync()
            if not running
            else {"installed": self._last_known_installed, "version": self._last_known_version}
        )
        installed = bool(info["installed"])
        latest = self.latest_version or DEFAULT_CHROME_VERSION
        return {
            "phase": self.phase,
            "mode": self.mode if running else "",
            "progress": self.progress if running else (100 if installed else 0),
            "installing": running,
            "installing_version": self.installing_version if running else "",
            "installed": installed,
            "version": str(info["version"] or ""),
            "target_version": DEFAULT_CHROME_VERSION,
            "latest_version": latest,
            "update_available": bool(installed and info["version"] and _is_newer_patch(latest, info["version"]))
            if not running
            else False,
            "size_bytes": self._dir_size_bytes_sync(),
            "last_checked_at": self.last_checked_at,
            "check_error": self.check_error,
            "home": SANDBOX_CHROME_CACHE,
            "host_home": str(self.cache_root),
            "message": self.message,
            "log": self.log[-120:],
            "running": running,
            "engine": "chrome",
            "runtime": "patchright",
        }

    async def _download_archive(self, url: str, part_dest: Path, *, max_attempts: int = 6) -> int:
        initial_url = await _validate_download_url_dns(url, label="Chrome")
        validator = ""
        known_total = 0
        last_exc: Exception | None = None
        last_pct = -10
        async with httpx.AsyncClient(timeout=httpx.Timeout(30.0, read=120.0), follow_redirects=False) as client:
            for attempt in range(1, max_attempts + 1):
                try:
                    existing = part_dest.stat().st_size if part_dest.exists() else 0
                    if known_total > 0 and existing == known_total:
                        return existing
                    if known_total > 0 and existing > known_total:
                        part_dest.unlink(missing_ok=True)
                        existing = 0
                        validator = ""
                        last_pct = -10
                    headers: dict[str, str] = {
                        "User-Agent": "jinghong-chrome-provisioner/1.0",
                        "Accept-Encoding": "identity",
                    }
                    if existing > 0:
                        headers["Range"] = f"bytes={existing}-"
                        if validator:
                            headers["If-Range"] = validator
                    cur_url = await _validate_download_url_dns(initial_url, label="Chrome")
                    req_headers = dict(headers)
                    hops = 0
                    while True:
                        async with client.stream("GET", cur_url, headers=req_headers) as resp:
                            if resp.status_code in (301, 302, 303, 307, 308):
                                loc = (resp.headers.get("location") or "").strip()
                                if not loc or hops >= _MAX_REDIRECT_HOPS:
                                    raise RuntimeError("Chrome 下载重定向次数过多或缺少 Location 头")
                                next_url = await _validate_download_url_dns(
                                    urllib.parse.urljoin(cur_url, loc), label="Chrome"
                                )
                                if urllib.parse.urlsplit(next_url).netloc != urllib.parse.urlsplit(cur_url).netloc:
                                    # Cross-host redirects cannot reuse an origin-bound If-Range validator;
                                    # if we were resuming with a validator, restart cleanly from byte 0 on the new host.
                                    req_headers.pop("If-Range", None)
                                    if existing > 0 and validator:
                                        part_dest.unlink(missing_ok=True)
                                        existing = 0
                                        validator = ""
                                        known_total = 0
                                        last_pct = -10
                                        req_headers.pop("Range", None)
                                cur_url = next_url
                                hops += 1
                                continue
                            if resp.status_code in _RETRYABLE_STATUSES:
                                raise httpx.RemoteProtocolError(f"HTTP {resp.status_code}")
                            if resp.status_code == 416:
                                cr416 = _CONTENT_RANGE_416_RE.match((resp.headers.get("content-range") or "").strip())
                                cr416_total = int(cr416.group(1)) if cr416 else 0
                                if (
                                    cr416
                                    and existing > 0
                                    and cr416_total == existing
                                    and (known_total == 0 or cr416_total == known_total)
                                    and _validator_matches(validator, resp.headers)
                                ):
                                    return existing
                                if existing == 0:
                                    raise RuntimeError("Chrome 下载服务端返回 HTTP 416（非断点续传请求）")
                                part_dest.unlink(missing_ok=True)
                                validator = ""
                                known_total = 0
                                last_pct = -10
                                raise httpx.RemoteProtocolError("HTTP 416 range mismatch; restarting from 0")
                            resuming = False
                            if resp.status_code == 206:
                                content_enc = (resp.headers.get("content-encoding") or "").strip().lower()
                                cr_match = _CONTENT_RANGE_RE.match((resp.headers.get("content-range") or "").strip())
                                if existing <= 0 or content_enc not in ("", "identity") or not cr_match:
                                    part_dest.unlink(missing_ok=True)
                                    validator = ""
                                    known_total = 0
                                    last_pct = -10
                                    raise httpx.RemoteProtocolError("invalid HTTP 206 Content-Range or encoding; restarting")
                                cr_start = int(cr_match.group(1))
                                cr_end = int(cr_match.group(2))
                                cr_total_raw = cr_match.group(3)
                                cr_total = int(cr_total_raw) if cr_total_raw.isdigit() else 0
                                if (
                                    cr_start != existing
                                    or cr_end < cr_start
                                    or (known_total > 0 and cr_total > 0 and cr_total != known_total)
                                    or not _validator_matches(validator, resp.headers)
                                ):
                                    part_dest.unlink(missing_ok=True)
                                    validator = ""
                                    known_total = 0
                                    last_pct = -10
                                    raise httpx.RemoteProtocolError("HTTP 206 range/validator mismatch; restarting")
                                if cr_total > 0:
                                    known_total = cr_total
                                else:
                                    cl_206 = _parse_positive_int(resp.headers.get("content-length"))
                                    if cl_206 > 0:
                                        known_total = existing + cl_206
                                if not validator:
                                    validator = _extract_strong_validator(resp.headers) or ""
                                resuming = True
                            elif resp.status_code != 200:
                                raise RuntimeError(f"Chrome 下载返回 HTTP {resp.status_code}")
                            else:
                                if existing > 0:
                                    existing = 0
                                    last_pct = -10
                                validator = _extract_strong_validator(resp.headers) or ""
                                cl = _parse_positive_int(resp.headers.get("content-length"))
                                known_total = cl if cl > 0 else 0
                            if known_total > 0:
                                _ensure_disk_space(part_dest.parent, known_total)
                            mode_flag = "ab" if resuming else "wb"
                            downloaded = existing
                            with part_dest.open(mode_flag) as fh:
                                async for chunk in resp.aiter_bytes(1024 * 256):
                                    if not chunk:
                                        continue
                                    downloaded += len(chunk)
                                    if downloaded > _MAX_ARCHIVE_BYTES:
                                        raise RuntimeError("Chrome 安装包体积超出上限")
                                    fh.write(chunk)
                                    if known_total > 0:
                                        pct = int(downloaded * 100 / known_total)
                                        if pct >= last_pct + 5:
                                            last_pct = pct
                                            self.progress = max(8, min(78, 8 + int(pct * 0.7)))
                                            self._say(f"[chrome] 下载进度 {pct}%（{downloaded // 1048576}/{known_total // 1048576} MB）")
                            break
                    actual = part_dest.stat().st_size
                    if known_total and actual != known_total:
                        raise httpx.RemoteProtocolError(f"下载不完整 ({actual}/{known_total})")
                    return actual
                except (httpx.HTTPError, OSError) as exc:
                    last_exc = exc
                    if attempt >= max_attempts:
                        break
                    wait_s = min(20.0, 2.0 * attempt)
                    self._say(f"[chrome] 连接中断（{_redact_url_queries(str(exc))[:100]}），{wait_s:.0f}s 后断点续传 ({attempt}/{max_attempts})…")
                    await asyncio.sleep(wait_s)
        raise RuntimeError(f"Chrome 下载失败：{_redact_url_queries(str(last_exc))[:200]}")

    def _install_extract_sync(self, zip_path: Path, version: str, folder_name: str, cft_platform: str) -> str:
        target_dir = self.chrome_dir / f"{version}-{uuid.uuid4().hex[:6]}"
        staging_dir = self.chrome_dir / f".staging-{uuid.uuid4().hex[:8]}"
        staging_dir.mkdir(parents=True, exist_ok=False)
        try:
            with zipfile.ZipFile(zip_path) as zf:
                for member in zf.infolist():
                    mpath = Path(member.filename)
                    if mpath.is_absolute() or ".." in mpath.parts:
                        raise RuntimeError(f"安装包包含非法路径：{member.filename}")
                zf.extractall(staging_dir)
            extracted_root = staging_dir / folder_name
            if not (extracted_root / "chrome").is_file():
                raise RuntimeError(f"安装包内未找到 {folder_name}/chrome 可执行文件")
            _fix_permissions_sync(extracted_root)
            self.chrome_dir.mkdir(parents=True, exist_ok=True)
            shutil.move(str(staging_dir), str(target_dir))
            rel = f"{target_dir.relative_to(self.cache_root).as_posix()}/{folder_name}/chrome"
            self._write_active_sync(version, rel, cft_platform, folder_name)
            return rel
        finally:
            if staging_dir.exists():
                shutil.rmtree(staging_dir, ignore_errors=True)
            for old in self.chrome_dir.iterdir() if self.chrome_dir.is_dir() else []:
                if old.is_dir() and old.name.startswith(".staging-"):
                    shutil.rmtree(old, ignore_errors=True)

    async def _install(self, version: str) -> None:
        zip_keep: Path | None = None
        try:
            cft_platform, folder_name = _platform_spec()
            dl_url = _archive_url(version, cft_platform)
            work_dir = self.cache_root / "_downloads"
            work_dir.mkdir(parents=True, exist_ok=True)
            part_dest = work_dir / f"chrome-{version}-{cft_platform}.zip.part"
            self._say(f"[chrome] 开始下载 Chrome {version}（{cft_platform}）…")
            await self._download_archive(dl_url, part_dest)
            zip_path = part_dest.with_suffix("")
            part_dest.replace(zip_path)
            zip_keep = zip_path
            self.progress = 82
            self._say("[chrome] 下载完成，正在解压并对齐可执行权限…")
            binary_rel = await asyncio.to_thread(self._install_extract_sync, zip_path, version, folder_name, cft_platform)
            # active.json and executable binary are now atomically committed on disk; reflect installed
            # immediately so status polls during the sandbox self-check probe stay consistent with disk.
            self._last_known_installed = True
            self._last_known_version = version
            self.phase = "verifying"
            self.progress = 92
            try:
                zip_path.unlink(missing_ok=True)
                zip_keep = None
            except OSError:
                pass
            self._say(f"[chrome] 二进制已就绪：{binary_rel}，正在沙盒内做启动自检…")
            launch_ok, detail = await self._probe_launch(version=version)
            self.progress = 100
            self.phase = "ready" if launch_ok else "error"
            self._say(f"[chrome] 启动自检：{detail}")
            if not launch_ok:
                self.check_error = detail
        except Exception as exc:
            self.phase = "error"
            self.progress = 0
            msg = _redact_url_queries(str(exc))[:300]
            self.check_error = msg
            self._say(f"[chrome] 安装失败：{msg}")
        finally:
            if zip_keep is not None:
                try:
                    zip_keep.unlink(missing_ok=True)
                except OSError:
                    pass

    async def _probe_launch(self, *, version: str = "", timeout_sec: float = 45.0) -> tuple[bool, str]:
        if self.docker_mgr is None:
            return True, "已跳过启动探测（未接入沙盒管理器）"
        probe_sid = f"chrome_probe_{uuid.uuid4().hex[:8]}"
        try:
            res = await asyncio.wait_for(
                self.docker_mgr.sandbox_rpc(
                    "POST",
                    "browser/start",
                    json_body={
                        "session_id": probe_sid,
                        "browser_engine": "chrome",
                        "proxy_url": "",
                        "geo_profile": {},
                        "capture_id": "",
                        "block_heavy_media": True,
                        "fingerprint": {"os": "linux"},
                    },
                    timeout=timeout_sec,
                ),
                timeout=timeout_sec,
            )
            ver_text = str((res or {}).get("browser_version") or version)
            return True, f"Chrome {ver_text} + Patchright 启动成功（沙盒临时会话已回收）"
        except asyncio.TimeoutError:
            return False, f"启动探测超时（{timeout_sec:.0f}s）"
        except Exception as exc:
            return False, f"启动失败：{str(exc)[:300]}"
        finally:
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
                pass

    async def repair_async(self) -> dict[str, Any]:
        if self._task and not self._task.done():
            return await self.status_async()
        def _verify() -> tuple[bool, str, str]:
            info = self._inspect_installed_sync()
            if not info["installed"]:
                return False, "未检测到已安装的 Chrome 运行时，请先点击安装", ""
            binary = (self.cache_root / info["binary_rel"]).resolve()
            fixed = _fix_permissions_sync(binary.parent)
            return True, f"权限与文件校验通过（对齐 {fixed} 项）", info["version"]
        ok, msg, version = await asyncio.to_thread(_verify)
        self._say(f"[chrome] {msg}")
        launch_ok = False
        launch_detail = "已跳过启动探测（文件校验未通过）"
        if ok:
            launch_ok, launch_detail = await self._probe_launch(version=version)
            self._say(f"[chrome] 启动探测：{launch_detail}")
        st = await self.status_async()
        st["ok"] = ok
        st["repair_message"] = msg
        st["launch_ok"] = launch_ok
        st["launch_detail"] = launch_detail
        if ok and launch_ok:
            self.phase = "ready"
            self.check_error = ""
            st["phase"] = "ready"
            st["check_error"] = ""
        elif ok and not launch_ok:
            self.phase = "error"
            self.check_error = launch_detail
            st["phase"] = "error"
            st["check_error"] = launch_detail
        return st
