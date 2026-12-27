"""Opt-in extended analyzer toolchain for REA (downloaded on demand, never baked into images).

The base sandbox image ships with `wabt` and `sqlite3` only. External engines that REA
can drive (Ghidra, jadx-headless-mcp, Apktool, Rizin) are intentionally NOT part of the
image. They are an independent, opt-in configuration (`rea_extended_tools`, default
off): enabling it downloads the toolchain into `data/rea_env/tools`, which the sandbox
already bind-mounts read-only at `/opt/rea` (so `/opt/rea/tools` appears immediately,
without rebuilding or restarting the container). Disabling removes the directory again
so the base runtime behaves exactly as before.

The sandbox REA client (`sandbox/rea_client.py`) injects the matching
`JAVA_HOME` / `GHIDRA_INSTALL_DIR` / `REA_*_COMMAND` variables only when
`/opt/rea/tools/manifest.json` exists and the corresponding binaries are executable.
"""

from __future__ import annotations

import asyncio
import hashlib
import inspect
import ipaddress
import json
import os
import platform
import re
import shutil
import socket
import stat
import tarfile
import threading
import time
import urllib.parse
import urllib.request
import uuid
import zipfile
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any, Callable

import httpx

from .cf_temp_email import _is_non_global_ip, _is_tun_fake_ip
from .rea_provisioner import rea_home_for

TOOLS_DIR_NAME = "tools"
SANDBOX_TOOLS_HOME = "/opt/rea/tools"

_MAX_DOWNLOAD_BYTES = int(1.5 * 1024 * 1024 * 1024)  # 1.5 GiB per archive
_MAX_EXTRACT_ENTRIES = 150_000
_MAX_EXTRACT_BYTES = 4 * 1024 * 1024 * 1024  # 4 GiB total extracted per archive
_MAX_REDIRECT_HOPS = 6
_DOWNLOAD_CHUNK_BYTES = 256 * 1024
_JAVA_DEPENDENT_IDS = frozenset({"jadx-mcp", "apktool", "ghidra"})
_SAFE_JAR_NAME_RE = re.compile(r"^[A-Za-z0-9._-]+\.jar$")
_URL_QUERY_REDACT_RE = re.compile(r"(https?://[^\s'\"?]+)\?[^\s'\"]+")
_BEARER_REDACT_RE = re.compile(r"(?i)(Bearer\s+)[A-Za-z0-9._~+/-]+=*")

_BLOCKED_DOWNLOAD_HOSTS = frozenset(
    {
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
        "caddy",
        "postgres",
    }
)
_BLOCKED_DOWNLOAD_SUFFIXES = (".localhost", ".local", ".localdomain", ".internal")
_ALLOWED_DOWNLOAD_HOSTS = frozenset(
    {
        "github.com",
        "api.github.com",
        "api.adoptium.net",
        "objects.githubusercontent.com",
        "github-releases.githubusercontent.com",
        "release-assets.githubusercontent.com",
        "codeload.github.com",
    }
)
_ALLOWED_DOWNLOAD_SUFFIXES = (".githubusercontent.com", ".adoptium.net")

# --- Pinned fallbacks -------------------------------------------------------
# Preferred source of truth is the installed REA release itself (its dist files pin
# the exact jadx-headless-mcp JAR + SHA-256 and the supported Ghidra/JDK line). The
# constants below are only used when those files are absent or unparseable.
_FALLBACK_JADX = {
    "version": "0.8.0",
    "url": "https://github.com/1013503897/jadx-headless-mcp/releases/download/v0.8.0/jadx-headless-mcp-0.8.0-all.jar",
    "sha256": "4b9a01c23845c123c217840182d2b5f2c26a7ca20dec3d08810b310fc80a2372",
}
_FALLBACK_GHIDRA_VERSION = "12.2"
_FALLBACK_JAVA_MAJOR = 25
_FALLBACK_GHIDRA_ASSETS = {
    "12.2": "https://github.com/NationalSecurityAgency/ghidra/releases/download/Ghidra_12.2_build/ghidra_12.2_PUBLIC_20261016.zip",
}
APKTOOL_VERSION = "3.0.3"
APKTOOL_URL = (
    "https://github.com/iBotPeaches/Apktool/releases/download/v3.0.3/apktool_3.0.3.jar"
)
RIZIN_VERSION = "0.9.1"
RIZIN_URL_X64 = (
    "https://github.com/rizinorg/rizin/releases/download/v0.9.1/rizin-v0.9.1-static-x86_64.tar.xz"
)


def tools_home_for(data_dir: Path) -> Path:
    return rea_home_for(data_dir) / TOOLS_DIR_NAME


def host_arch() -> str:
    return "arm64" if platform.machine().lower() in ("arm64", "aarch64") else "x64"


def _extra_mirror_hosts() -> frozenset[str]:
    raw = (
        os.environ.get("JINGHONG_REA_TOOLS_MIRROR_HOSTS")
        or os.environ.get("JINGHONG_REA_TOOLS_MIRROR_HOST")
        or ""
    ).strip()
    if not raw:
        return frozenset()
    hosts: set[str] = set()
    for part in raw.split(","):
        item = part.strip()
        if not item:
            continue
        if "://" in item:
            h = (urllib.parse.urlsplit(item).hostname or "").strip().lower().rstrip(".")
        else:
            h = item.split("/", 1)[0].split(":", 1)[0].strip().lower().rstrip(".")
        if h:
            hosts.add(h)
    return frozenset(hosts)


def _redact_secret_text(text: str) -> str:
    out = _URL_QUERY_REDACT_RE.sub(r"\1?<redacted>", str(text or ""))
    out = _BEARER_REDACT_RE.sub(r"\1<redacted>", out)
    tok = (os.environ.get("JINGHONG_GITHUB_TOKEN") or "").strip()
    if len(tok) >= 4 and tok in out:
        out = out.replace(tok, "<redacted>")
    return out


def _validate_tools_download_url(raw_url: str, *, check_dns: bool = False) -> str:
    """Validate that a toolchain download URL is HTTPS, public, and on the allowed host list."""
    url = (raw_url or "").strip()
    parsed = urllib.parse.urlsplit(url)
    if (parsed.scheme or "").lower() != "https" or not parsed.netloc:
        raise RuntimeError("工具下载链接必须为有效的 HTTPS 地址")
    if parsed.username or parsed.password:
        raise RuntimeError("工具下载链接禁止包含内嵌认证凭据")
    host = (parsed.hostname or "").strip().lower().rstrip(".")
    if not host or "%" in host or host in _BLOCKED_DOWNLOAD_HOSTS or host.endswith(_BLOCKED_DOWNLOAD_SUFFIXES):
        raise RuntimeError(f"工具下载目标主机不被允许：{host or '(empty)'}")
    try:
        ip = ipaddress.ip_address(host)
        if _is_non_global_ip(ip):
            raise RuntimeError(f"工具下载目标 IP 不被允许：{host}")
        raise RuntimeError(f"工具下载目标不允许直接使用 IP 地址：{host}")
    except ValueError:
        pass

    allowed_exact = _ALLOWED_DOWNLOAD_HOSTS | _extra_mirror_hosts()
    if host not in allowed_exact and not any(host.endswith(sfx) for sfx in _ALLOWED_DOWNLOAD_SUFFIXES):
        raise RuntimeError(f"工具下载目标主机不在白名单中：{host}")

    if check_dns:
        try:
            infos = socket.getaddrinfo(host, None, 0, socket.SOCK_STREAM)
        except OSError:
            infos = []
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
                raise RuntimeError(f"工具下载域名解析到非公网或受限 IP，已拒绝连接：{host}")
    return url


def _ensure_disk_space(target_dir: Path, required_bytes: int) -> None:
    if required_bytes <= 0:
        return
    try:
        free_bytes = shutil.disk_usage(target_dir).free
    except OSError:
        return
    if free_bytes < required_bytes:
        raise RuntimeError(
            f"磁盘剩余空间不足（可用 {_fmt_bytes(free_bytes)}，需至少 {_fmt_bytes(required_bytes)}）"
        )


def _is_executable_file(path: Path) -> bool:
    return path.is_file() and os.access(path, os.X_OK)


def _sanitize_jar_name(raw_url: str, fallback: str) -> str:
    candidate = Path(urllib.parse.urlsplit(str(raw_url or "")).path).name
    if candidate and _SAFE_JAR_NAME_RE.fullmatch(candidate):
        return candidate
    cleaned_fb = Path(fallback).name
    if _SAFE_JAR_NAME_RE.fullmatch(cleaned_fb):
        return cleaned_fb
    safe = re.sub(r"[^A-Za-z0-9._-]", "_", cleaned_fb).strip("._-") or "tool"
    return safe if safe.endswith(".jar") else f"{safe}.jar"


@dataclass(frozen=True)
class ToolComponent:
    id: str
    name: str
    version: str
    url: str
    archive: str  # "zip" | "tar.gz" | "tar.xz" | "file"
    dest: str  # directory name (archives) or relative file path ("file") under tools/
    verify: str = ""  # executable path relative to the installed directory
    sha256: str = ""
    approx_bytes: int = 0
    extra_verify: tuple[str, ...] = ()  # additional executable paths relative to installed directory


def _rea_package_root(data_dir: Path) -> Path | None:
    root = rea_home_for(data_dir) / "current" / "node_modules" / "rea-agents"
    return root if root.is_dir() else None


def read_rea_pins(rea_root: Path | None) -> dict[str, Any]:
    """Read the provider versions pinned by the installed REA release."""
    pins: dict[str, Any] = {
        "jadx": dict(_FALLBACK_JADX),
        "ghidra_version": _FALLBACK_GHIDRA_VERSION,
        "java_major": _FALLBACK_JAVA_MAJOR,
    }
    if rea_root is None:
        return pins
    try:
        text = (rea_root / "dist" / "android" / "JadxRelease.js").read_text(encoding="utf-8")
        block = re.search(r"JADX_RELEASE\s*=\s*Object\.freeze\(\{(.*?)\}\)", text, re.S)
        if block:
            body = block.group(1)
            ver = re.search(r'version:\s*"([^"]+)"', body)
            url = re.search(r'url:\s*"([^"]+)"', body)
            sha = re.search(r'sha256:\s*"([0-9a-fA-F]{64})"', body)
            if url:
                pins["jadx"] = {
                    "version": ver.group(1) if ver else _FALLBACK_JADX["version"],
                    "url": url.group(1),
                    "sha256": sha.group(1).lower() if sha else "",
                }
    except OSError:
        pass
    try:
        text = (rea_root / "dist" / "ghidra" / "GhidraReleasePolicy.js").read_text(encoding="utf-8")
        m = re.search(r'SUPPORTED_GHIDRA_VERSION\s*=\s*"([^"]+)"', text)
        if m:
            pins["ghidra_version"] = m.group(1)
        m = re.search(r"SUPPORTED_GHIDRA_JAVA_MAJOR\s*=\s*(\d+)", text)
        if m:
            pins["java_major"] = int(m.group(1))
    except OSError:
        pass
    return pins


def build_manifest(arch: str, rea_root: Path | None = None) -> list[ToolComponent]:
    """Return the extended toolchain for `arch` ("arm64" | "x64").

    Official NSA Ghidra releases and Rizin static Linux releases only ship x86_64
    native binaries (`linux_x86_64/decompile` and `static-x86_64`), so both are
    gated to `x64`. `jdk`, `jadx-mcp`, and `apktool` are provisioned on both
    `arm64` and `x64`.
    """
    pins = read_rea_pins(rea_root)
    arch_tag = "aarch64" if arch == "arm64" else "x64"
    jadx = pins["jadx"]
    ghidra_ver = str(pins["ghidra_version"])
    java_major = int(pins["java_major"])
    safe_jadx_ver = re.sub(r"[^A-Za-z0-9._-]", "_", str(jadx.get("version") or _FALLBACK_JADX["version"]))
    jadx_jar_name = _sanitize_jar_name(str(jadx["url"]), f"jadx-headless-mcp-{safe_jadx_ver}-all.jar")
    apktool_jar_name = _sanitize_jar_name(APKTOOL_URL, f"apktool_{APKTOOL_VERSION}.jar")

    items: list[ToolComponent] = [
        ToolComponent(
            id="jdk",
            name=f"Temurin JDK {java_major}",
            version=str(java_major),
            url=(
                f"https://api.adoptium.net/v3/binary/latest/{java_major}/ga/linux/{arch_tag}"
                "/jdk/hotspot/normal/eclipse"
            ),
            archive="tar.gz",
            dest="jdk",
            verify="bin/java",
            approx_bytes=200 * 1024 * 1024,
        ),
    ]
    if arch == "x64":
        items.append(
            ToolComponent(
                id="ghidra",
                name="Ghidra",
                version=ghidra_ver,
                url=_FALLBACK_GHIDRA_ASSETS.get(ghidra_ver, ""),
                archive="zip",
                dest="ghidra",
                verify="support/analyzeHeadless",
                extra_verify=("Ghidra/Features/Decompiler/os/linux_x86_64/decompile",),
                approx_bytes=570 * 1024 * 1024,
            )
        )
    items.extend(
        [
            ToolComponent(
                id="jadx-mcp",
                name="jadx-headless-mcp",
                version=str(jadx["version"]),
                url=str(jadx["url"]),
                archive="file",
                dest=f"jadx-mcp/{jadx_jar_name}",
                sha256=str(jadx.get("sha256") or ""),
                approx_bytes=45 * 1024 * 1024,
            ),
            ToolComponent(
                id="apktool",
                name="Apktool",
                version=APKTOOL_VERSION,
                url=APKTOOL_URL,
                archive="file",
                dest=f"apktool/{apktool_jar_name}",
                approx_bytes=16 * 1024 * 1024,
            ),
        ]
    )
    if arch == "x64":
        items.append(
            ToolComponent(
                id="rizin",
                name="Rizin",
                version=RIZIN_VERSION,
                url=RIZIN_URL_X64,
                archive="tar.xz",
                dest="rizin",
                verify="bin/rizin",
                approx_bytes=140 * 1024 * 1024,
            )
        )
    return items


def _fmt_bytes(n: int) -> str:
    if n >= 1 << 30:
        return f"{n / (1 << 30):.2f} GB"
    if n >= 1 << 20:
        return f"{n / (1 << 20):.1f} MB"
    if n >= 1 << 10:
        return f"{n / (1 << 10):.1f} KB"
    return f"{n} B"


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _single_top_dir(root: Path) -> Path:
    entries = [p for p in root.iterdir() if p.name != "__MACOSX"]
    if len(entries) == 1 and entries[0].is_dir() and not entries[0].is_symlink():
        return entries[0]
    return root


def _normalize_permissions(root: Path) -> None:
    """Normalize permissions to `a+rX` (`0o755` dirs/executables, `0o644` regular files), stripping `0o7000`."""
    if not root.exists() or root.is_symlink():
        return
    if root.is_dir():
        os.chmod(root, 0o755)
    for root_str, dirs, files in os.walk(root, followlinks=False):
        root_p = Path(root_str)
        if not root_p.is_symlink():
            os.chmod(root_p, 0o755)
        for d in dirs:
            dp = root_p / d
            if not dp.is_symlink():
                os.chmod(dp, 0o755)
        for fn in files:
            fp = root_p / fn
            if fp.is_symlink():
                continue
            try:
                st = os.lstat(fp)
            except OSError:
                continue
            if not stat.S_ISREG(st.st_mode):
                continue
            perm = stat.S_IMODE(st.st_mode) & 0o777
            os.chmod(fp, 0o755 if (perm & 0o111) else 0o644)


def _assert_no_symlink_components(base: Path, target: Path) -> None:
    rel = target.relative_to(base)
    cur = base
    for part in rel.parts:
        cur = cur / part
        if cur.is_symlink():
            raise RuntimeError(f"压缩包路径穿越了符号链接：{rel.as_posix()}")


def _extract_archive(
    archive: Path,
    dest: Path,
    kind: str,
    *,
    max_entries: int = _MAX_EXTRACT_ENTRIES,
    max_total_bytes: int = _MAX_EXTRACT_BYTES,
) -> None:
    dest_root = dest.resolve()
    dest_root.mkdir(parents=True, exist_ok=True)

    if kind == "zip":
        with zipfile.ZipFile(archive) as zf:
            infos = zf.infolist()
            if len(infos) > max_entries:
                raise RuntimeError(f"压缩包条目数超出上限（{len(infos)} > {max_entries}）")
            total_written = 0
            for zi in infos:
                raw_name = zi.filename
                if not raw_name or "\x00" in raw_name:
                    raise RuntimeError("压缩包包含非法空路径或 NUL 字符")
                norm_name = raw_name.replace("\\", "/")
                if norm_name.startswith("/") or (len(norm_name) >= 2 and norm_name[1] == ":"):
                    raise RuntimeError(f"压缩包包含非法绝对路径：{raw_name}")
                raw_parts = PurePosixPath(norm_name).parts
                if ".." in raw_parts:
                    raise RuntimeError(f"压缩包包含非法越界路径：{raw_name}")
                rel_parts = [p for p in raw_parts if p not in ("", ".")]
                if not rel_parts:
                    continue
                target = dest_root.joinpath(*rel_parts).resolve()
                if target != dest_root and not target.is_relative_to(dest_root):
                    raise RuntimeError(f"压缩包包含非法越界路径：{raw_name}")

                unix_attr = zi.external_attr >> 16
                ftype = stat.S_IFMT(unix_attr)
                if ftype in (stat.S_IFBLK, stat.S_IFCHR, stat.S_IFIFO, stat.S_IFSOCK):
                    raise RuntimeError(f"压缩包包含不受支持的特殊条目：{raw_name}")
                if stat.S_ISLNK(unix_attr):
                    with zf.open(zi, "r") as zfh:
                        raw_link = zfh.read(4097)
                    if not raw_link or len(raw_link) > 4096 or b"\x00" in raw_link:
                        raise RuntimeError(f"压缩包包含非法符号链接：{raw_name}")
                    link_target = raw_link.decode("utf-8", errors="strict")
                    if link_target.startswith(("/", "\\")):
                        raise RuntimeError(f"压缩包包含绝对路径符号链接：{raw_name}")
                    resolved_link = (target.parent / link_target).resolve()
                    if resolved_link != dest_root and not resolved_link.is_relative_to(dest_root):
                        raise RuntimeError(f"压缩包包含越界符号链接：{raw_name}")
                    _assert_no_symlink_components(dest_root, target.parent)
                    target.parent.mkdir(parents=True, exist_ok=True)
                    if target.exists() or target.is_symlink():
                        target.unlink()
                    os.symlink(link_target, target)
                    continue

                if zi.is_dir() or norm_name.endswith("/"):
                    _assert_no_symlink_components(dest_root, target)
                    target.mkdir(parents=True, exist_ok=True)
                    os.chmod(target, 0o755)
                    continue

                if zi.file_size < 0 or total_written + zi.file_size > max_total_bytes:
                    raise RuntimeError("压缩包解压体积超出上限")
                _assert_no_symlink_components(dest_root, target.parent)
                target.parent.mkdir(parents=True, exist_ok=True)
                if target.is_symlink():
                    raise RuntimeError(f"压缩包试图覆盖符号链接：{raw_name}")
                with zf.open(zi, "r") as src_fh, open(target, "wb") as dst_fh:
                    while True:
                        chunk = src_fh.read(1 << 20)
                        if not chunk:
                            break
                        total_written += len(chunk)
                        if total_written > max_total_bytes:
                            raise RuntimeError("压缩包解压体积超出上限")
                        dst_fh.write(chunk)
                perm = unix_attr & 0o777
                os.chmod(target, 0o755 if (perm & 0o111) else 0o644)
        _normalize_permissions(dest_root)
        return

    with tarfile.open(archive, "r:*") as tf:
        members = tf.getmembers()
        if len(members) > max_entries:
            raise RuntimeError(f"压缩包条目数超出上限（{len(members)} > {max_entries}）")
        total_bytes = 0
        for m in members:
            if m.size < 0:
                raise RuntimeError(f"压缩包条目大小无效：{m.name}")
            if m.isfile():
                total_bytes += m.size
                if total_bytes > max_total_bytes:
                    raise RuntimeError("压缩包解压体积超出上限")
        try:
            tf.extractall(dest_root, members=members, filter="data")
        except tarfile.FilterError as exc:
            raise RuntimeError(f"压缩包包含不安全条目：{exc}") from exc
    _normalize_permissions(dest_root)


def _post_extract_fixups(comp_id: str, target: Path) -> None:
    if comp_id == "ghidra":
        for rel in ("support/analyzeHeadless", "support/launch.sh"):
            p = target / rel
            if p.is_file() and not p.is_symlink():
                os.chmod(p, 0o755)
        for p in target.glob("Ghidra/Features/Decompiler/os/*/decompile"):
            if p.is_file() and not p.is_symlink():
                os.chmod(p, 0o755)


def _apply_java_dependency_health(components: list[dict[str, Any]]) -> list[dict[str, Any]]:
    out = [dict(c) for c in components]
    has_jdk = any(c.get("id") == "jdk" for c in out)
    if not has_jdk:
        return out
    jdk_ok = any(c.get("id") == "jdk" and bool(c.get("installed")) for c in out)
    if not jdk_ok:
        for c in out:
            if c.get("id") in _JAVA_DEPENDENT_IDS:
                c["installed"] = False
                if not c.get("error"):
                    c["error"] = "依赖 JDK 未安装"
    return out


class _SafeToolsRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Validates every redirect target against the HTTPS + host allowlist + DNS guard."""

    max_redirections = _MAX_REDIRECT_HOPS
    max_repeats = 2

    def __init__(self) -> None:
        super().__init__()
        self._hops = 0

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # type: ignore[override]
        self._hops += 1
        if self._hops > _MAX_REDIRECT_HOPS:
            raise RuntimeError(f"工具下载重定向次数超过上限（{_MAX_REDIRECT_HOPS}）")
        resolved = urllib.parse.urljoin(req.full_url, newurl)
        _validate_tools_download_url(resolved, check_dns=True)
        redirected = super().redirect_request(req, fp, code, msg, headers, resolved)
        if redirected is not None:
            old_host = (urllib.parse.urlsplit(req.full_url).hostname or "").strip().lower()
            new_host = (urllib.parse.urlsplit(resolved).hostname or "").strip().lower()
            if old_host != new_host:
                redirected.remove_header("Authorization")
        return redirected


class ReaToolsProvisioner:
    """Downloads / removes the opt-in extended analyzer toolchain under `data/rea_env/tools`."""

    def __init__(
        self,
        data_dir: Path,
        *,
        docker_mgr: Any = None,
        enabled_getter: Callable[[], bool] | None = None,
    ) -> None:
        self.data_dir = data_dir.resolve()
        self.home = tools_home_for(self.data_dir)
        self.docker_mgr = docker_mgr
        self._enabled_getter = enabled_getter or (lambda: False)
        self.phase = "idle"
        self.progress = 0
        self.message = ""
        self.log: list[str] = []
        self._task: asyncio.Task[None] | None = None
        self._op_lock = asyncio.Lock()
        self._cancel_event: threading.Event | None = None
        self._download_thread_done: asyncio.Event | None = None
        self._last_failed_components: list[dict[str, Any]] | None = None
        self._last_error: str = ""
        self._cached_manifest: dict[str, Any] | None = None
        self._cached_manifest_mtime = -1.0
        self._cached_size_mtime = -1.0
        self._cached_size_bytes = 0

    # --- helpers -----------------------------------------------------------
    @property
    def manifest_path(self) -> Path:
        return self.home / "manifest.json"

    def _say(self, line: str) -> None:
        clean = _redact_secret_text(line)
        stamp = time.strftime("%H:%M:%S")
        self.log.append(f"[{stamp}] {clean}")
        if len(self.log) > 400:
            self.log = self.log[-400:]
        self.message = clean

    def _invalidate_caches(self) -> None:
        self._cached_manifest = None
        self._cached_manifest_mtime = -1.0
        self._cached_size_mtime = -1.0
        self._cached_size_bytes = 0

    def _read_manifest(self) -> dict[str, Any] | None:
        path = self.manifest_path
        try:
            mtime = path.stat().st_mtime
        except OSError:
            self._cached_manifest = None
            self._cached_manifest_mtime = -1.0
            return None
        if self._cached_manifest is not None and mtime == self._cached_manifest_mtime:
            return self._cached_manifest
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                self._cached_manifest = data
                self._cached_manifest_mtime = mtime
                return data
        except (OSError, ValueError):
            pass
        self._cached_manifest = None
        self._cached_manifest_mtime = -1.0
        return None

    def _planned_components(self) -> list[dict[str, Any]]:
        return [
            {
                "id": c.id,
                "name": c.name,
                "version": c.version,
                "installed": False,
                "size_bytes": c.approx_bytes,
                "error": "",
                "approx": True,
            }
            for c in build_manifest(host_arch(), _rea_package_root(self.data_dir))
        ]

    def _dir_size(self) -> int:
        if not self.home.is_dir():
            self._cached_size_mtime = -1.0
            self._cached_size_bytes = 0
            return 0
        mpath = self.manifest_path
        try:
            mtime = mpath.stat().st_mtime if mpath.exists() else self.home.stat().st_mtime
        except OSError:
            mtime = 0.0
        if mtime > 0 and mtime == self._cached_size_mtime and self._cached_size_bytes >= 0:
            return self._cached_size_bytes
        total = 0
        for root_str, _, files in os.walk(self.home):
            for fn in files:
                try:
                    total += os.path.getsize(os.path.join(root_str, fn))
                except OSError:
                    pass
        self._cached_size_mtime = mtime
        self._cached_size_bytes = total
        return total

    def _is_current_install_valid(self) -> bool:
        manifest = self._read_manifest()
        if not manifest:
            return False
        raw_comps = manifest.get("components")
        if not isinstance(raw_comps, list) or not raw_comps:
            return False
        arch = host_arch()
        if manifest.get("arch") != arch:
            return False
        expected = build_manifest(arch, _rea_package_root(self.data_dir))
        comp_by_id = {str(c.get("id") or ""): c for c in raw_comps if isinstance(c, dict)}
        if set(comp_by_id.keys()) != {e.id for e in expected}:
            return False
        for e in expected:
            c = comp_by_id.get(e.id)
            if not c or not c.get("installed") or str(c.get("version") or "") != e.version:
                return False
            target = self.home / e.dest
            if e.archive == "file":
                if not target.is_file():
                    return False
                if e.id == "apktool" and not _is_executable_file(self.home / "bin" / "apktool"):
                    return False
            else:
                if not target.is_dir():
                    return False
                for rel_v in (e.verify, *e.extra_verify):
                    if rel_v and not _is_executable_file(target / rel_v):
                        return False
                if e.id == "rizin" and not _is_executable_file(self.home / "bin" / "rizin"):
                    return False
        return True

    # --- status ------------------------------------------------------------
    def status(self) -> dict[str, Any]:
        running = bool(self._task and not self._task.done())
        enabled = bool(self._enabled_getter())
        manifest = None if running else self._read_manifest()
        disk_has_manifest = bool(manifest and manifest.get("components"))

        if running:
            components = self._planned_components()
            installed = False
            phase = "installing"
        elif self._last_failed_components is not None:
            components = _apply_java_dependency_health(self._last_failed_components)
            installed = disk_has_manifest
            phase = "error"
        elif disk_has_manifest:
            raw_comps = [
                {
                    "id": c.get("id", ""),
                    "name": c.get("name", ""),
                    "version": c.get("version", ""),
                    "installed": bool(c.get("installed")),
                    "size_bytes": int(c.get("size_bytes") or 0),
                    "error": str(c.get("error") or ""),
                }
                for c in (manifest or {}).get("components", [])
                if isinstance(c, dict)
            ]
            components = _apply_java_dependency_health(raw_comps)
            installed = any(c["installed"] for c in components)
            if self._last_error or any(c.get("error") or not c.get("installed") for c in components):
                phase = "error"
            else:
                phase = "ready"
        else:
            components = self._planned_components()
            installed = False
            phase = "error" if self._last_error else "idle"

        return {
            "enabled": enabled,
            "phase": phase,
            "running": running,
            "progress": self.progress if running else (100 if installed and phase == "ready" else 0),
            "message": self.message,
            "installed": installed,
            "arch": host_arch(),
            "size_bytes": self._dir_size() if disk_has_manifest and not running else 0,
            "installed_at": float((manifest or {}).get("installed_at") or 0.0),
            "components": components,
            "log": self.log[-120:],
            "host_home": str(self.home),
            "sandbox_home": SANDBOX_TOOLS_HOME,
        }

    async def status_async(self) -> dict[str, Any]:
        return await asyncio.to_thread(self.status)

    # --- lifecycle ---------------------------------------------------------
    def cleanup_stale_dirs(self) -> int:
        """Remove leftover staging/backup/removed temp directories under `data/rea_env/`."""
        parent = self.home.parent
        if not parent.is_dir():
            return 0
        removed = 0
        prefixes = (".tools_staging_", ".tools_old_", ".tools_removed_")
        try:
            entries = list(parent.iterdir())
        except OSError:
            return 0
        for child in entries:
            if not any(child.name.startswith(p) for p in prefixes):
                continue
            try:
                if child.is_symlink() or child.is_file():
                    child.unlink(missing_ok=True)
                else:
                    shutil.rmtree(child, ignore_errors=True)
                if not child.exists():
                    removed += 1
            except OSError:
                pass
        return removed

    async def shutdown(self) -> None:
        """Cancel any active download task cleanly during host shutdown."""
        if self._cancel_event is not None:
            self._cancel_event.set()
        task = self._task
        if task and not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        self._task = None
        self._cancel_event = None

    # --- install / remove --------------------------------------------------
    def start_install(self, *, force: bool = False) -> dict[str, Any]:
        if self._task and not self._task.done():
            return self.status()
        if not force and self._is_current_install_valid():
            return self.status()
        self.phase = "installing"
        self.progress = 2
        self.message = "准备下载扩展分析工具…"
        self.log = []
        self._last_failed_components = None
        self._last_error = ""
        self._invalidate_caches()
        cancel_event = threading.Event()
        self._cancel_event = cancel_event
        self._task = asyncio.create_task(self._install(cancel_event))
        return self.status()

    async def remove_async(self) -> dict[str, Any]:
        if self._cancel_event is not None:
            self._cancel_event.set()
        task = self._task
        if task and not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        async with self._op_lock:
            self._task = None
            self._cancel_event = None
            self.phase = "idle"
            self.progress = 0
            self.message = ""
            self.log = []
            self._last_failed_components = None
            self._last_error = ""
            self._invalidate_caches()
            if self.home.exists():
                trash = self.home.parent / f".tools_removed_{uuid.uuid4().hex[:8]}"
                moved = False
                try:
                    os.replace(self.home, trash)
                    moved = True
                except OSError:
                    moved = False
                if moved:
                    await asyncio.to_thread(shutil.rmtree, trash, True)
                else:
                    await asyncio.to_thread(shutil.rmtree, self.home, False)
                if self.home.exists():
                    raise RuntimeError(f"无法移除扩展工具目录：{self.home}")
        await self._notify_sandbox_restart()
        return await self.status_async()

    async def _resolve_ghidra_url(self, version: str) -> str:
        pinned = _FALLBACK_GHIDRA_ASSETS.get(version)
        if pinned:
            return await asyncio.to_thread(_validate_tools_download_url, pinned, check_dns=True)
        tag = f"Ghidra_{version}_build"
        api_url = f"https://api.github.com/repos/NationalSecurityAgency/ghidra/releases/tags/{tag}"
        await asyncio.to_thread(_validate_tools_download_url, api_url, check_dns=True)
        headers = {
            "Accept": "application/vnd.github+json",
            "User-Agent": "jinghong/1.0",
        }
        token = (os.environ.get("JINGHONG_GITHUB_TOKEN") or "").strip()
        if token:
            headers["Authorization"] = f"Bearer {token}"
        try:
            async with httpx.AsyncClient(timeout=20.0, follow_redirects=False) as client:
                resp = await client.get(api_url, headers=headers)
                if resp.status_code == 200:
                    for asset in resp.json().get("assets", []):
                        name = str(asset.get("name") or "")
                        if name.startswith(f"ghidra_{version}_PUBLIC") and name.endswith(".zip"):
                            cand = str(asset.get("browser_download_url") or "")
                            if cand:
                                return await asyncio.to_thread(_validate_tools_download_url, cand, check_dns=True)
        except Exception:
            pass
        return ""

    async def _run_download(self, url: str, dest: Path, cancel_event: threading.Event) -> None:
        dl_fn = self._download
        try:
            sig = inspect.signature(dl_fn)
            accepts_cancel = "cancel_event" in sig.parameters or any(
                p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()
            )
        except (TypeError, ValueError):
            accepts_cancel = False

        done_ev = asyncio.Event()
        self._download_thread_done = done_ev
        loop = asyncio.get_running_loop()

        def _worker() -> None:
            if accepts_cancel:
                dl_fn(url, dest, cancel_event)
            else:
                dl_fn(url, dest)

        fut = loop.run_in_executor(None, _worker)
        fut.add_done_callback(lambda _f: loop.call_soon_threadsafe(done_ev.set))
        await fut

    async def _install(self, cancel_event: threading.Event | None = None) -> None:
        ev = cancel_event or threading.Event()
        async with self._op_lock:
            staging_root = self.data_dir / "rea_env" / f".tools_staging_{uuid.uuid4().hex[:8]}"
            tools_dir = staging_root / "tools"
            dl_dir = staging_root / "downloads"
            results: list[dict[str, Any]] = []
            try:
                tools_dir.mkdir(parents=True, exist_ok=True)
                dl_dir.mkdir(parents=True, exist_ok=True)
                arch = host_arch()
                manifest = build_manifest(arch, _rea_package_root(self.data_dir))
                total = max(1, len(manifest))
                for idx, comp in enumerate(manifest):
                    if ev.is_set():
                        raise asyncio.CancelledError()
                    self._say(f"[tools] ({idx + 1}/{total}) {comp.name} {comp.version} …")
                    self.progress = 4 + int(76 * idx / total)
                    try:
                        url = comp.url
                        if comp.id == "ghidra":
                            resolved = await self._resolve_ghidra_url(comp.version)
                            if resolved:
                                url = resolved
                        if not url:
                            raise RuntimeError("无法解析下载地址（请更新 jinghong 以匹配当前 REA 版本）")
                        required_bytes = (
                            comp.approx_bytes * 2 + 256 * 1024 * 1024
                            if comp.approx_bytes > 0
                            else 64 * 1024 * 1024
                        )
                        _ensure_disk_space(dl_dir, required_bytes)
                        archive = dl_dir / f"{comp.id}.download"
                        await self._run_download(url, archive, ev)
                        if ev.is_set():
                            raise asyncio.CancelledError()
                        if comp.sha256:
                            got = await asyncio.to_thread(_sha256_file, archive)
                            if got.lower() != comp.sha256.lower():
                                raise RuntimeError(
                                    f"SHA-256 校验失败（期望 {comp.sha256[:12]}…，实际 {got[:12]}…）"
                                )
                        size = archive.stat().st_size
                        target = tools_dir / comp.dest
                        if comp.archive == "file":
                            target.parent.mkdir(parents=True, exist_ok=True)
                            shutil.move(str(archive), str(target))
                            if comp.id == "apktool":
                                if size <= 1024 or not await asyncio.to_thread(zipfile.is_zipfile, target):
                                    raise RuntimeError("apktool.jar 校验失败（文件损坏或不是有效的 JAR 包）")
                        else:
                            extract_tmp = staging_root / f"extract_{comp.id}"
                            extract_tmp.mkdir(parents=True, exist_ok=True)
                            await asyncio.to_thread(_extract_archive, archive, extract_tmp, comp.archive)
                            src = _single_top_dir(extract_tmp)
                            target.parent.mkdir(parents=True, exist_ok=True)
                            if target.exists():
                                await asyncio.to_thread(shutil.rmtree, target, True)
                            shutil.move(str(src), str(target))
                            archive.unlink(missing_ok=True)
                            await asyncio.to_thread(shutil.rmtree, extract_tmp, True)
                            await asyncio.to_thread(_post_extract_fixups, comp.id, target)
                        for rel_v in (comp.verify, *comp.extra_verify):
                            if not rel_v:
                                continue
                            check_p = target / rel_v
                            if not check_p.is_file():
                                raise RuntimeError(f"解压结果缺少 {rel_v}")
                            if not os.access(check_p, os.X_OK):
                                raise RuntimeError(f"解压结果缺少可执行权限：{rel_v}")
                        results.append(
                            {
                                "id": comp.id,
                                "name": comp.name,
                                "version": comp.version,
                                "installed": True,
                                "size_bytes": size,
                                "error": "",
                            }
                        )
                        self._say(f"[tools] {comp.name} 就绪（{_fmt_bytes(size)}）")
                    except asyncio.CancelledError:
                        raise
                    except Exception as exc:
                        err_text = _redact_secret_text(str(exc))
                        results.append(
                            {
                                "id": comp.id,
                                "name": comp.name,
                                "version": comp.version,
                                "installed": False,
                                "size_bytes": 0,
                                "error": err_text,
                            }
                        )
                        self._say(f"[tools] {comp.name} 失败：{err_text}")
                    self.progress = 4 + int(76 * (idx + 1) / total)

                results = _apply_java_dependency_health(results)
                self._write_launchers(tools_dir, results)
                for r in results:
                    if not r["installed"]:
                        continue
                    if r["id"] == "apktool" and not _is_executable_file(tools_dir / "bin" / "apktool"):
                        r["installed"] = False
                        r["error"] = "apktool 启动脚本不可执行"
                    elif r["id"] == "rizin" and not _is_executable_file(tools_dir / "bin" / "rizin"):
                        r["installed"] = False
                        r["error"] = "rizin 沙盒包装脚本不可执行"
                results = _apply_java_dependency_health(results)

                manifest_doc = {"arch": arch, "installed_at": time.time(), "components": results}
                manifest_file = tools_dir / "manifest.json"
                manifest_file.write_text(
                    json.dumps(manifest_doc, ensure_ascii=False, indent=2), encoding="utf-8"
                )
                await asyncio.to_thread(_normalize_permissions, tools_dir)

                any_ok = any(r["installed"] for r in results)
                if any_ok:
                    old: Path | None = None
                    moved_old = False
                    try:
                        if self.home.exists():
                            old = self.home.parent / f".tools_old_{uuid.uuid4().hex[:8]}"
                            os.replace(self.home, old)
                            moved_old = True
                        os.replace(tools_dir, self.home)
                    except Exception:
                        if moved_old and old is not None and old.exists() and not self.home.exists():
                            try:
                                os.replace(old, self.home)
                            except OSError:
                                pass
                        raise
                    if old is not None:
                        await asyncio.to_thread(shutil.rmtree, old, True)
                    self._last_failed_components = None
                    self._last_error = ""
                    self._invalidate_caches()
                    self.progress = 96
                    await self._notify_sandbox_restart()
                else:
                    self._last_failed_components = results
                    self._last_error = "扩展分析工具下载失败，详见日志"

                failed = [r for r in results if not r["installed"]]
                self.progress = 100
                if not any_ok:
                    self.phase = "error"
                    self.message = self._last_error
                elif failed:
                    self.phase = "error"
                    self.message = "部分工具安装失败：" + "、".join(r["name"] for r in failed)
                else:
                    self.phase = "ready"
                    self.message = "扩展分析工具已就绪"
                self._say(f"[tools] {self.message}")
            except asyncio.CancelledError:
                ev.set()
                self._say("[tools] 已取消下载")
                raise
            except Exception as exc:
                err_text = _redact_secret_text(str(exc))
                self.phase = "error"
                self.message = err_text
                self._last_error = err_text
                if results:
                    self._last_failed_components = _apply_java_dependency_health(results)
                self._say(f"[tools] 失败：{err_text}")
            finally:
                ev.set()
                done_ev = self._download_thread_done
                if done_ev is not None and not done_ev.is_set():
                    try:
                        await asyncio.wait_for(asyncio.shield(done_ev.wait()), timeout=5.0)
                    except (asyncio.TimeoutError, asyncio.CancelledError, Exception):
                        pass
                self._download_thread_done = None
                await asyncio.to_thread(shutil.rmtree, staging_root, True)

    @staticmethod
    def _write_launchers(tools_dir: Path, results: list[dict[str, Any]]) -> None:
        bin_dir = tools_dir / "bin"
        bin_dir.mkdir(parents=True, exist_ok=True)
        ok_ids = {r["id"] for r in results if r["installed"]}
        if "apktool" in ok_ids:
            jar = next((tools_dir / "apktool").glob("apktool_*.jar"), None)
            if jar is not None:
                script = bin_dir / "apktool"
                script.write_text(
                    "#!/bin/sh\n"
                    'BASE="$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)"\n'
                    'JAVA="$BASE/jdk/bin/java"\n'
                    '[ -x "$JAVA" ] || JAVA=java\n'
                    f'exec "$JAVA" -jar "$BASE/apktool/{jar.name}" "$@"\n',
                    encoding="utf-8",
                )
                script.chmod(0o755)
        if "rizin" in ok_ids and _is_executable_file(tools_dir / "rizin" / "bin" / "rizin"):
            script = bin_dir / "rizin"
            script.write_text(
                "#!/bin/sh\n"
                "set -eu\n"
                'BASE="$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)"\n'
                'REAL_RIZIN="$BASE/rizin/bin/rizin"\n'
                'if [ "$#" -eq 1 ]; then\n'
                '  case "$1" in\n'
                "    -v|-V|--version|-h|--help)\n"
                '      exec "$REAL_RIZIN" "$1"\n'
                "      ;;\n"
                "  esac\n"
                "fi\n"
                'for arg in "$@"; do\n'
                '  case "$arg" in\n'
                "    *[Cc][Ff][Gg].[Ss][Aa][Nn][Dd][Bb][Oo][Xx]*)\n"
                '      case "$arg" in\n'
                "        cfg.sandbox=true|-ecfg.sandbox=true|cfg.sandbox=1|-ecfg.sandbox=1)\n"
                "          ;;\n"
                "        *)\n"
                '          echo "rizin wrapper: disabling cfg.sandbox is not permitted" >&2\n'
                "          exit 126\n"
                "          ;;\n"
                "      esac\n"
                "      ;;\n"
                "  esac\n"
                "done\n"
                'exec "$REAL_RIZIN" -e cfg.sandbox=true "$@"\n',
                encoding="utf-8",
            )
            script.chmod(0o755)

    @staticmethod
    def _download(
        url: str,
        dest: Path,
        cancel_event: threading.Event | None = None,
    ) -> None:
        safe_url = _validate_tools_download_url(url, check_dns=True)
        tmp = dest.parent / (dest.name + ".part")
        req = urllib.request.Request(safe_url, headers={"User-Agent": "jinghong/1.0"})
        opener = urllib.request.build_opener(_SafeToolsRedirectHandler())
        downloaded = 0
        try:
            with opener.open(req, timeout=300) as resp:  # noqa: S310
                cl_raw = (resp.headers.get("Content-Length") or "").strip()
                if cl_raw.isdigit() and int(cl_raw) > _MAX_DOWNLOAD_BYTES:
                    raise RuntimeError(
                        f"下载文件体积超出上限（{_fmt_bytes(int(cl_raw))} > {_fmt_bytes(_MAX_DOWNLOAD_BYTES)}）"
                    )
                with open(tmp, "wb") as fh:
                    while True:
                        if cancel_event is not None and cancel_event.is_set():
                            raise RuntimeError("下载已取消")
                        chunk = resp.read(_DOWNLOAD_CHUNK_BYTES)
                        if not chunk:
                            break
                        downloaded += len(chunk)
                        if downloaded > _MAX_DOWNLOAD_BYTES:
                            raise RuntimeError(
                                f"下载文件体积超出上限（>{_fmt_bytes(_MAX_DOWNLOAD_BYTES)}）"
                            )
                        fh.write(chunk)
            if cancel_event is not None and cancel_event.is_set():
                raise RuntimeError("下载已取消")
            tmp.replace(dest)
        except Exception:
            tmp.unlink(missing_ok=True)
            raise

    async def _notify_sandbox_restart(self) -> None:
        if self.docker_mgr is None:
            return
        try:
            await self.docker_mgr.sandbox_rpc("POST", "rea/restart", timeout=20.0)
            self._say("[tools] 已通知沙盒重启 REA 会话以加载新环境")
        except Exception as exc:
            self._say(f"[tools] 沙盒通知失败（下次调用 REA 时会自动重连）：{exc}")
