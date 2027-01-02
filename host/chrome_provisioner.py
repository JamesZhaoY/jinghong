"""On-demand official Google Chrome Stable runtime provisioner for Chrome + Patchright.

Downloads official `google-chrome-stable` Debian packages from Google's Linux APT
repository (`https://dl.google.com/linux/chrome/deb`, supporting native `arm64` and
`amd64`) into `data/chrome_cache` on the host, verifies SHA-256 checksums, and
extracts `/opt/google/chrome` without requiring root privileges. The sandbox
container mounts `data/chrome_cache` at `/opt/chrome-cache`.
"""

from __future__ import annotations

import asyncio
import hashlib
import io
import json
import os
import platform
import re
import shutil
import stat
import subprocess
import tarfile
import threading
import time
import urllib.parse
import uuid
import weakref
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
GOOGLE_CHROME_DEB_BASE = "https://dl.google.com/linux/chrome/deb"
GOOGLE_CHROME_PACKAGE = "google-chrome-stable"
GOOGLE_CHROME_FOLDER = "google-chrome"
_MAX_ARCHIVE_BYTES = 4 * 1024 * 1024 * 1024
_VERSION_RE = re.compile(r"^[0-9]+(?:\.[0-9]+){1,3}$")
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_RETRYABLE_STATUSES = frozenset({429, 500, 502, 503, 504})
_EXEC_FILES = frozenset(
    {
        "chrome",
        "google-chrome",
        "chrome-wrapper",
        "chrome_crashpad_handler",
        "chrome-sandbox",
        "chrome_sandbox",
        "chrome-management-service",
        "nacl_helper",
        "nacl_helper_bootstrap",
    }
)


def _platform_spec() -> tuple[str, str]:
    machine = platform.machine().lower()
    if machine in ("arm64", "aarch64"):
        return "arm64", GOOGLE_CHROME_FOLDER
    if machine in ("x86_64", "amd64"):
        return "amd64", GOOGLE_CHROME_FOLDER
    raise RuntimeError(f"不支持的 CPU 架构：{platform.machine()}")


def _packages_index_url(deb_arch: str) -> str:
    return f"{GOOGLE_CHROME_DEB_BASE}/dists/stable/main/binary-{deb_arch}/Packages"


def _archive_url(version: str, deb_arch: str, *, filename: str = "") -> str:
    clean_fn = str(filename or "").strip().lstrip("/")
    if clean_fn:
        if ".." in Path(clean_fn).parts:
            raise ValueError(f"非法的 Chrome 安装包路径：{filename!r}")
        return f"{GOOGLE_CHROME_DEB_BASE}/{clean_fn}"
    deb_ver = version if "-" in version else f"{version}-1"
    return f"{GOOGLE_CHROME_DEB_BASE}/pool/main/g/{GOOGLE_CHROME_PACKAGE}/{GOOGLE_CHROME_PACKAGE}_{deb_ver}_{deb_arch}.deb"


def _normalize_deb_version(raw: str) -> str:
    text = str(raw or "").strip()
    if ":" in text:
        text = text.split(":", 1)[1]
    if "-" in text:
        text = text.split("-", 1)[0]
    return text.strip()


def _parse_deb_packages_index(
    text: str,
    *,
    package: str = GOOGLE_CHROME_PACKAGE,
    arch: str = "",
) -> dict[str, Any] | None:
    """Parse Debian `Packages` stanzas and return the newest matching package entry."""
    best: dict[str, Any] | None = None
    want_arch = str(arch or "").strip().lower()
    for block in re.split(r"\r?\n\r?\n+", text or ""):
        fields: dict[str, str] = {}
        last_key = ""
        for line in block.splitlines():
            if not line.strip():
                continue
            if line[0] in (" ", "\t"):
                if last_key:
                    fields[last_key] = f"{fields[last_key]}\n{line.strip()}"
                continue
            if ":" not in line:
                continue
            k, v = line.split(":", 1)
            last_key = k.strip().lower()
            fields[last_key] = v.strip()
        if fields.get("package") != package:
            continue
        entry_arch = fields.get("architecture", "").strip().lower()
        if want_arch and entry_arch and entry_arch != want_arch:
            continue
        deb_ver = fields.get("version", "").strip()
        ver = _normalize_deb_version(deb_ver)
        filename = fields.get("filename", "").strip().lstrip("/")
        sha256 = fields.get("sha256", "").strip().lower()
        if not ver or not _VERSION_RE.fullmatch(ver):
            continue
        if not filename or not filename.startswith("pool/") or ".." in Path(filename).parts:
            continue
        if sha256 and not _SHA256_RE.fullmatch(sha256):
            sha256 = ""
        size = _parse_positive_int(fields.get("size"))
        cand = {
            "package": package,
            "version": ver,
            "deb_version": deb_ver,
            "deb_arch": entry_arch or want_arch,
            "filename": filename,
            "sha256": sha256,
            "size": size,
        }
        if best is None or _is_newer_patch(cand["version"], best["version"]):
            best = cand
    return best


class _BoundedFileSlice(io.RawIOBase):
    """Read-only, seekable window into an already-open binary file (O(1) memory)."""

    def __init__(self, fh: Any, start: int, length: int) -> None:
        self._fh = fh
        self._start = start
        self._length = length
        self._pos = 0
        self._fh.seek(start)

    def readable(self) -> bool:
        return True

    def seekable(self) -> bool:
        return True

    def tell(self) -> int:
        return self._pos

    def seek(self, offset: int, whence: int = io.SEEK_SET) -> int:
        if whence == io.SEEK_SET:
            target = offset
        elif whence == io.SEEK_CUR:
            target = self._pos + offset
        elif whence == io.SEEK_END:
            target = self._length + offset
        else:
            raise ValueError(f"Unsupported whence: {whence}")
        if target < 0:
            raise ValueError("Negative seek position")
        self._pos = min(target, self._length)
        self._fh.seek(self._start + self._pos)
        return self._pos

    def read(self, size: int = -1) -> bytes:
        rem = self._length - self._pos
        if rem <= 0:
            return b""
        to_read = rem if (size is None or size < 0) else min(size, rem)
        self._fh.seek(self._start + self._pos)
        chunk = self._fh.read(to_read)
        self._pos += len(chunk)
        return chunk

    def readinto(self, b: Any) -> int:
        data = self.read(len(b))
        n = len(data)
        b[:n] = data
        return n


def _sha256_file_sync(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        while True:
            chunk = fh.read(1024 * 256)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest().lower()


def _extract_chrome_tar_members(tf: tarfile.TarFile, dest_dir: Path) -> int:
    """Safely extract `opt/google/chrome/*` members from a tar stream into `dest_dir`."""
    dest_resolved = dest_dir.resolve()
    dest_prefix = str(dest_resolved) + os.sep
    extracted = 0
    prefix = "opt/google/chrome/"
    pending_hardlinks: list[tuple[Path, Path]] = []

    for member in tf:
        raw_name = member.name.lstrip("./")
        if raw_name == "opt/google/chrome":
            continue
        if not raw_name.startswith(prefix):
            continue
        sub_rel = raw_name[len(prefix) :].strip("/")
        if not sub_rel:
            continue
        rel_path = Path(sub_rel)
        if rel_path.is_absolute() or ".." in rel_path.parts:
            raise RuntimeError(f"安装包包含非法路径：{member.name}")
        target_path = dest_resolved / rel_path
        if not str(target_path).startswith(dest_prefix):
            raise RuntimeError(f"安装包路径越界：{member.name}")

        if member.isdir():
            target_path.mkdir(parents=True, exist_ok=True)
            continue

        target_path.parent.mkdir(parents=True, exist_ok=True)
        if member.isfile():
            src_fh = tf.extractfile(member)
            if src_fh is None:
                continue
            with src_fh, target_path.open("wb") as out_fh:
                shutil.copyfileobj(src_fh, out_fh, length=1024 * 256)
            mode = 0o755 if (member.mode & 0o111) else 0o644
            os.chmod(target_path, mode)
            extracted += 1
        elif member.issym():
            link_target = member.linkname
            if not link_target or link_target.startswith("/"):
                raise RuntimeError(f"安装包包含非法绝对符号链接：{member.name} -> {link_target}")
            resolved_link = (target_path.parent / link_target).resolve()
            if resolved_link != dest_resolved and not str(resolved_link).startswith(dest_prefix):
                raise RuntimeError(f"安装包符号链接越界：{member.name} -> {link_target}")
            if target_path.exists() or target_path.is_symlink():
                target_path.unlink()
            target_path.symlink_to(link_target)
            extracted += 1
        elif member.islnk():
            lnk_raw = member.linkname.lstrip("./")
            if not lnk_raw.startswith(prefix):
                raise RuntimeError(f"安装包硬链接目标越界：{member.name} -> {member.linkname}")
            lnk_rel = Path(lnk_raw[len(prefix) :].strip("/"))
            if lnk_rel.is_absolute() or ".." in lnk_rel.parts:
                raise RuntimeError(f"安装包硬链接路径非法：{member.linkname}")
            lnk_target = dest_resolved / lnk_rel
            if not str(lnk_target).startswith(dest_prefix):
                raise RuntimeError(f"安装包硬链接越界：{member.linkname}")
            pending_hardlinks.append((target_path, lnk_target))

    for dst_path, src_path in pending_hardlinks:
        if not src_path.is_file():
            raise RuntimeError(f"安装包硬链接源缺失：{src_path.name}")
        if dst_path.exists() or dst_path.is_symlink():
            dst_path.unlink()
        shutil.copy2(src_path, dst_path)
        extracted += 1

    return extracted


def _extract_chrome_deb_sync(deb_path: Path, dest_dir: Path) -> None:
    """Extract `/opt/google/chrome` from an official `google-chrome-stable` `.deb` archive."""
    dest_dir.mkdir(parents=True, exist_ok=True)
    with deb_path.open("rb") as fh:
        magic = fh.read(8)
        if magic != b"!<arch>\n":
            raise RuntimeError("安装包不是有效的 Debian .deb 归档文件")
        data_member: tuple[str, int, int] | None = None
        while True:
            hdr = fh.read(60)
            if not hdr:
                break
            if len(hdr) < 60 or hdr[58:60] != b"`\n":
                raise RuntimeError("Debian .deb 归档头损坏")
            name = hdr[:16].decode("ascii", errors="replace").strip().rstrip("/")
            size_raw = hdr[48:58].decode("ascii", errors="replace").strip()
            try:
                size = int(size_raw)
            except ValueError as exc:
                raise RuntimeError(f"Debian .deb 成员大小异常：{size_raw!r}") from exc
            payload_offset = fh.tell()
            if name.startswith("data.tar"):
                data_member = (name, payload_offset, size)
                break
            fh.seek(payload_offset + size + (size % 2))

        if data_member is None:
            raise RuntimeError("Debian .deb 归档中未找到 data.tar.* 载荷")

        member_name, offset, size = data_member
        tar_mode_map = {
            "data.tar": "r:",
            "data.tar.xz": "r:xz",
            "data.tar.gz": "r:gz",
            "data.tar.bz2": "r:bz2",
        }
        tar_mode = tar_mode_map.get(member_name)
        if tar_mode is not None:
            slice_fh = io.BufferedReader(_BoundedFileSlice(fh, offset, size))
            with tarfile.open(fileobj=slice_fh, mode=tar_mode) as tf:
                extracted = _extract_chrome_tar_members(tf, dest_dir)
            if extracted == 0 or not (dest_dir / "chrome").is_file():
                raise RuntimeError("安装包内未找到 opt/google/chrome/chrome 可执行文件")
            return

    # Fallback for zstd-compressed .deb if Google switches compression in the future.
    dpkg_bin = shutil.which("dpkg-deb")
    if dpkg_bin:
        tmp_root = dest_dir.parent / f".deb-tmp-{uuid.uuid4().hex[:8]}"
        tmp_root.mkdir(parents=True, exist_ok=True)
        try:
            proc = subprocess.run(
                [dpkg_bin, "-x", str(deb_path), str(tmp_root)],
                capture_output=True,
                text=True,
                timeout=180,
                check=False,
            )
            if proc.returncode != 0:
                raise RuntimeError(f"dpkg-deb 解包失败：{(proc.stderr or proc.stdout).strip()[:200]}")
            src_chrome = tmp_root / "opt" / "google" / "chrome"
            if not (src_chrome / "chrome").is_file():
                raise RuntimeError("安装包内未找到 opt/google/chrome/chrome 可执行文件")
            shutil.rmtree(dest_dir, ignore_errors=True)
            shutil.move(str(src_chrome), str(dest_dir))
            return
        finally:
            shutil.rmtree(tmp_root, ignore_errors=True)
    raise RuntimeError(f"不支持的 .deb 压缩格式：{data_member[0]}")


def _fix_permissions_sync(install_dir: Path) -> int:
    fixed = 0
    for root_str, dirs, files in os.walk(install_dir):
        os.chmod(root_str, 0o755)
        for d in dirs:
            dp = os.path.join(root_str, d)
            if not os.path.islink(dp):
                os.chmod(dp, 0o755)
        for fn in files:
            fp = Path(root_str) / fn
            if fp.is_symlink():
                continue
            try:
                st = fp.stat()
            except OSError:
                continue
            if (
                fn in _EXEC_FILES
                or fn.startswith("chrome")
                or fn.endswith(".so")
                or ".so." in fn
                or (st.st_mode & stat.S_IXUSR)
            ):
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


_LIVE_CHROME_PROVISIONERS_LOCK = threading.Lock()
_LIVE_CHROME_PROVISIONERS: weakref.WeakSet[ChromeProvisioner] = weakref.WeakSet()


def get_live_chrome_provisioners(data_dir: Path) -> list[ChromeProvisioner]:
    target = data_dir.resolve()
    with _LIVE_CHROME_PROVISIONERS_LOCK:
        return [p for p in list(_LIVE_CHROME_PROVISIONERS) if p.data_dir == target]


def _is_unsafe_version_name(name: str) -> bool:
    if not name or name in (".", "..", "_downloads"):
        return True
    if name.startswith(".") or "/" in name or "\\" in name or "\x00" in name:
        return True
    return False


def _safe_dir_size_bytes(path: Path) -> int:
    total = 0
    if path.is_symlink() or not path.is_dir():
        return 0
    for root_str, _, files in os.walk(path, followlinks=False):
        for fn in files:
            fp = os.path.join(root_str, fn)
            try:
                st = os.lstat(fp)
                if stat.S_ISREG(st.st_mode):
                    total += st.st_size
            except OSError:
                pass
    return total


def _format_reclaimed_bytes(num_bytes: int) -> str:
    n = max(0, int(num_bytes or 0))
    if n >= 1024 * 1024:
        return f"{n / (1024 * 1024):.1f} MB"
    if n >= 1024:
        return f"{n / 1024:.1f} KB"
    return f"{n} B"


def _resolve_chrome_active_dir_name_sync(cache_root: Path) -> str | None:
    """Resolve the active version directory name under `<cache_root>/chrome` from `active.json`.

    Fails closed (returns `None`) if `active.json` is missing/corrupt, traverses symlinks,
    escapes `<cache_root>/chrome`, or points to a missing binary.
    """
    if not cache_root.exists() or cache_root.is_symlink() or not cache_root.is_dir():
        return None
    cache_resolved = cache_root.resolve()
    chrome_dir = cache_root / "chrome"
    if not chrome_dir.exists() or chrome_dir.is_symlink() or not chrome_dir.is_dir():
        return None
    chrome_resolved = chrome_dir.resolve()
    if chrome_resolved != cache_resolved / "chrome":
        return None

    active_file = cache_root / "active.json"
    if not active_file.exists() or active_file.is_symlink() or not active_file.is_file():
        return None
    try:
        data = json.loads(active_file.read_text(encoding="utf-8"))
    except Exception:
        return None
    if not isinstance(data, dict):
        return None
    binary_rel = str(data.get("binary_rel") or "").strip()
    if not binary_rel or binary_rel.startswith("/") or "\\" in binary_rel or "\x00" in binary_rel:
        return None
    rel_parts = Path(binary_rel).parts
    if len(rel_parts) < 2 or ".." in rel_parts or rel_parts[0] != "chrome":
        return None
    active_name = rel_parts[1]
    if _is_unsafe_version_name(active_name):
        return None

    active_dir = chrome_dir / active_name
    if not active_dir.exists() or active_dir.is_symlink() or not active_dir.is_dir():
        return None
    active_dir_resolved = active_dir.resolve()
    if active_dir_resolved != chrome_resolved / active_name:
        return None

    try:
        binary_path = (cache_root / binary_rel).resolve(strict=True)
    except OSError:
        return None
    if not str(binary_path).startswith(str(active_dir_resolved) + os.sep) or not binary_path.is_file():
        return None
    return active_name


def scan_chrome_stale_versions_sync(cache_root: Path) -> list[dict[str, Any]]:
    """Read-only scan for inactive Chrome version directories under `<cache_root>/chrome`."""
    active_name = _resolve_chrome_active_dir_name_sync(cache_root)
    if active_name is None:
        return []
    chrome_dir = cache_root / "chrome"
    chrome_resolved = chrome_dir.resolve()
    stale: list[dict[str, Any]] = []
    try:
        children = sorted(chrome_dir.iterdir(), key=lambda p: p.name)
    except OSError:
        return []
    for child in children:
        name = child.name
        if name == active_name or _is_unsafe_version_name(name):
            continue
        if child.is_symlink() or not child.is_dir():
            continue
        try:
            resolved = child.resolve()
            if resolved.parent != chrome_resolved:
                continue
            mtime = float(child.lstat().st_mtime)
        except OSError:
            continue
        stale.append(
            {
                "runtime": "chrome",
                "name": name,
                "path": str(resolved),
                "size_bytes": _safe_dir_size_bytes(child),
                "mtime": mtime,
            }
        )
    return stale


def prune_chrome_stale_versions_sync(
    cache_root: Path,
    *,
    keep_names: set[str] | None = None,
    target_names: list[str] | None = None,
) -> dict[str, Any]:
    """Safely remove verified inactive Chrome version directories under `<cache_root>/chrome`."""
    removed: list[str] = []
    reclaimed_bytes = 0
    skipped: list[str] = []
    errors: list[str] = []

    keep_set = {str(x).strip() for x in (keep_names or set()) if str(x).strip()}
    candidates = scan_chrome_stale_versions_sync(cache_root)
    cand_by_name = {item["name"]: item for item in candidates}

    plan: list[dict[str, Any]] = []
    if target_names is not None:
        seen: set[str] = set()
        for raw_name in target_names:
            name = str(raw_name or "").strip()
            if not name or name in seen:
                continue
            seen.add(name)
            if _is_unsafe_version_name(name) or name in keep_set or name not in cand_by_name:
                skipped.append(name)
                continue
            plan.append(cand_by_name[name])
    else:
        for cand in candidates:
            if cand["name"] in keep_set:
                skipped.append(cand["name"])
                continue
            plan.append(cand)

    if not plan:
        return {
            "removed": removed,
            "reclaimed_bytes": reclaimed_bytes,
            "skipped": skipped,
            "errors": errors,
        }

    chrome_dir = cache_root / "chrome"
    chrome_resolved = chrome_dir.resolve() if chrome_dir.is_dir() and not chrome_dir.is_symlink() else None
    for cand in plan:
        name = cand["name"]
        # Re-check active pointer immediately before deleting so a concurrent switch is never removed.
        fresh_active = _resolve_chrome_active_dir_name_sync(cache_root)
        if fresh_active is None or name == fresh_active or chrome_resolved is None:
            skipped.append(name)
            continue
        if chrome_dir.is_symlink() or not chrome_dir.is_dir() or chrome_dir.resolve() != chrome_resolved:
            skipped.append(name)
            continue
        cand_path = chrome_dir / name
        if not cand_path.exists() and not cand_path.is_symlink():
            skipped.append(name)
            continue
        if cand_path.is_symlink() or not cand_path.is_dir():
            skipped.append(name)
            continue
        try:
            if cand_path.resolve().parent != chrome_resolved:
                skipped.append(name)
                continue
        except OSError:
            skipped.append(name)
            continue
        sz = _safe_dir_size_bytes(cand_path)
        try:
            shutil.rmtree(cand_path)
        except FileNotFoundError:
            skipped.append(name)
        except OSError as exc:
            errors.append(f"{name}: {exc}")
        else:
            removed.append(name)
            reclaimed_bytes += sz

    return {
        "removed": removed,
        "reclaimed_bytes": reclaimed_bytes,
        "skipped": skipped,
        "errors": errors,
    }


class ChromeProvisioner:
    """Downloads and verifies official Google Chrome Stable for Chrome + Patchright."""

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
        self._latest_meta: dict[str, Any] = {}
        init_info = self._inspect_installed_sync()
        self._last_known_installed = bool(init_info["installed"])
        self._last_known_version = str(init_info["version"] or "") if init_info["installed"] else ""
        self._task: asyncio.Task[None] | None = None
        self._prune_lock = threading.Lock()
        with _LIVE_CHROME_PROVISIONERS_LOCK:
            _LIVE_CHROME_PROVISIONERS.add(self)

    def is_installing(self) -> bool:
        return bool(self._task and not self._task.done())

    def scan_stale_versions(self) -> list[dict[str, Any]]:
        """Read-only list of inactive Chrome version directories under `chrome/`."""
        return scan_chrome_stale_versions_sync(self.cache_root)

    def prune_stale_versions(
        self,
        *,
        keep_names: set[str] | None = None,
        target_names: list[str] | None = None,
        _allow_while_installing: bool = False,
    ) -> dict[str, Any]:
        """Safely remove verified inactive Chrome version directories."""
        if not _allow_while_installing and self.is_installing():
            skipped = (
                [str(x).strip() for x in target_names if str(x).strip()]
                if target_names is not None
                else [item["name"] for item in self.scan_stale_versions()]
            )
            return {
                "removed": [],
                "reclaimed_bytes": 0,
                "skipped": skipped,
                "errors": [],
            }
        with self._prune_lock:
            return prune_chrome_stale_versions_sync(
                self.cache_root,
                keep_names=keep_names,
                target_names=target_names,
            )

    def _active_json_path(self) -> Path:
        return self.cache_root / "active.json"

    def _write_active_sync(self, version: str, binary_rel: str, deb_arch: str, folder_name: str) -> None:
        payload = {
            "version": version,
            "binary_rel": binary_rel,
            "deb_arch": deb_arch,
            "channel": "stable",
            "distribution": GOOGLE_CHROME_PACKAGE,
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
                if (
                    binary_rel
                    and str(binary_path).startswith(str(self.cache_root) + os.sep)
                    and binary_path.is_file()
                    and binary_path.parent.name == GOOGLE_CHROME_FOLDER
                ):
                    return {"installed": True, "version": version, "binary_rel": binary_rel}
            except Exception:
                pass
        if self.chrome_dir.is_dir():
            for child in sorted(self.chrome_dir.iterdir(), reverse=True):
                if not child.is_dir() or child.name.startswith("."):
                    continue
                binary = child / GOOGLE_CHROME_FOLDER / "chrome"
                if binary.is_file():
                    rel = f"{child.relative_to(self.cache_root).as_posix()}/{GOOGLE_CHROME_FOLDER}/chrome"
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
            "target_version": latest,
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
            "distribution": GOOGLE_CHROME_PACKAGE,
        }

    async def _fetch_packages_meta_async(self, deb_arch: str) -> dict[str, Any]:
        index_url = _packages_index_url(deb_arch)
        async with httpx.AsyncClient(timeout=20.0, follow_redirects=False, trust_env=True) as client:
            cur_url = await _validate_download_url_dns(index_url, label="Chrome")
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
                text = resp.text
                break
        parsed = _parse_deb_packages_index(text, package=GOOGLE_CHROME_PACKAGE, arch=deb_arch)
        if not parsed:
            raise RuntimeError(f"Google Chrome 官方仓库中未找到 {GOOGLE_CHROME_PACKAGE} ({deb_arch})")
        return parsed

    async def check_update_async(self) -> dict[str, Any]:
        self.check_error = ""
        deb_arch, _ = _platform_spec()
        info = await asyncio.to_thread(self._inspect_installed_sync)
        try:
            meta = await self._fetch_packages_meta_async(deb_arch)
            self._latest_meta = dict(meta)
            self.latest_version = str(meta["version"])
        except Exception as exc:
            self.check_error = _redact_url_queries(str(exc))[:200]
            self.latest_version = self.latest_version or DEFAULT_CHROME_VERSION
        self.last_checked_at = time.time()
        if info["installed"]:
            self._say(f"[chrome] 本地 {info['version']} · Google Chrome Stable 最新 {self.latest_version}")
        else:
            self._say(f"[chrome] 尚未安装 · 目标 Google Chrome Stable {self.latest_version}")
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
        raw_ver = (version_tag or "").strip()
        explicit_version = bool(raw_ver)
        version = _normalize_deb_version(raw_ver) if raw_ver else (self.latest_version or DEFAULT_CHROME_VERSION)
        if not _VERSION_RE.fullmatch(version):
            raise ValueError(f"非法的 Chrome 版本号：{version!r}")
        cur_info = self._inspect_installed_sync()
        self._last_known_installed = bool(cur_info["installed"])
        self._last_known_version = str(cur_info["version"] or "") if cur_info["installed"] else ""
        self.phase = "installing"
        self.mode = "update" if self._last_known_installed else "install"
        self.progress = 2
        self.installing_version = version
        self.message = f"准备下载 Google Chrome {version}…"
        self.log = []
        self.check_error = ""
        self._task = asyncio.create_task(self._install(version, explicit_version=explicit_version))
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
            "target_version": latest,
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
            "distribution": GOOGLE_CHROME_PACKAGE,
        }

    async def _resolve_download_target(
        self,
        requested_version: str,
        deb_arch: str,
        *,
        explicit_version: bool = False,
    ) -> tuple[str, str, str]:
        """Resolve `(effective_version, download_url, expected_sha256)` from Google's APT index."""
        cached = self._latest_meta if self._latest_meta.get("deb_arch") == deb_arch else None
        if cached and cached.get("version") == requested_version and cached.get("filename"):
            return (
                str(cached["version"]),
                _archive_url(str(cached["version"]), deb_arch, filename=str(cached["filename"])),
                str(cached.get("sha256") or ""),
            )
        try:
            meta = await self._fetch_packages_meta_async(deb_arch)
            self._latest_meta = dict(meta)
            self.latest_version = str(meta["version"])
            if not explicit_version or meta["version"] == requested_version:
                eff_ver = str(meta["version"])
                return (
                    eff_ver,
                    _archive_url(eff_ver, deb_arch, filename=str(meta["filename"])),
                    str(meta.get("sha256") or ""),
                )
        except Exception as exc:
            self._say(f"[chrome] 仓库元数据查询失败，回退直链下载：{_redact_url_queries(str(exc))[:120]}")
        return (requested_version, _archive_url(requested_version, deb_arch), "")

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
                                            self._say(
                                                f"[chrome] 下载进度 {pct}%（{downloaded // 1048576}/{known_total // 1048576} MB）"
                                            )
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
                    self._say(
                        f"[chrome] 连接中断（{_redact_url_queries(str(exc))[:100]}），{wait_s:.0f}s 后断点续传 ({attempt}/{max_attempts})…"
                    )
                    await asyncio.sleep(wait_s)
        raise RuntimeError(f"Chrome 下载失败：{_redact_url_queries(str(last_exc))[:200]}")

    def _install_extract_sync(
        self,
        deb_path: Path,
        version: str,
        folder_name: str,
        deb_arch: str,
        *,
        expected_sha256: str = "",
    ) -> str:
        if expected_sha256:
            actual_sha256 = _sha256_file_sync(deb_path)
            if actual_sha256 != expected_sha256.lower():
                raise RuntimeError(
                    f"Google Chrome 安装包 SHA-256 校验失败（期望 {expected_sha256[:12]}…，实际 {actual_sha256[:12]}…）"
                )
        target_dir = self.chrome_dir / f"{version}-{uuid.uuid4().hex[:6]}"
        staging_dir = self.chrome_dir / f".staging-{uuid.uuid4().hex[:8]}"
        staging_dir.mkdir(parents=True, exist_ok=False)
        try:
            extracted_root = staging_dir / folder_name
            _extract_chrome_deb_sync(deb_path, extracted_root)
            if not (extracted_root / "chrome").is_file():
                raise RuntimeError(f"安装包内未找到 {folder_name}/chrome 可执行文件")
            _fix_permissions_sync(extracted_root)
            self.chrome_dir.mkdir(parents=True, exist_ok=True)
            shutil.move(str(staging_dir), str(target_dir))
            rel = f"{target_dir.relative_to(self.cache_root).as_posix()}/{folder_name}/chrome"
            self._write_active_sync(version, rel, deb_arch, folder_name)
            return rel
        finally:
            if staging_dir.exists():
                shutil.rmtree(staging_dir, ignore_errors=True)
            for old in self.chrome_dir.iterdir() if self.chrome_dir.is_dir() else []:
                if old.is_dir() and old.name.startswith(".staging-"):
                    shutil.rmtree(old, ignore_errors=True)

    async def _install(self, version: str, *, explicit_version: bool = False) -> None:
        deb_keep: Path | None = None
        try:
            deb_arch, folder_name = _platform_spec()
            eff_version, dl_url, expected_sha256 = await self._resolve_download_target(
                version, deb_arch, explicit_version=explicit_version
            )
            self.installing_version = eff_version
            work_dir = self.cache_root / "_downloads"
            work_dir.mkdir(parents=True, exist_ok=True)
            part_dest = work_dir / f"{GOOGLE_CHROME_PACKAGE}_{eff_version}_{deb_arch}.deb.part"
            self._say(f"[chrome] 开始下载官方 Google Chrome Stable {eff_version}（{deb_arch}）…")
            await self._download_archive(dl_url, part_dest)
            deb_path = part_dest.with_suffix("")
            part_dest.replace(deb_path)
            deb_keep = deb_path
            self.progress = 82
            self._say("[chrome] 下载完成，正在校验 SHA-256 并解包 /opt/google/chrome…")
            binary_rel = await asyncio.to_thread(
                self._install_extract_sync,
                deb_path,
                eff_version,
                folder_name,
                deb_arch,
                expected_sha256=expected_sha256,
            )
            self._last_known_installed = True
            self._last_known_version = eff_version
            self.phase = "verifying"
            self.progress = 92
            try:
                deb_path.unlink(missing_ok=True)
                deb_keep = None
            except OSError:
                pass
            self._say(f"[chrome] 二进制已就绪：{binary_rel}，正在沙盒内做启动自检…")
            launch_ok, detail = await self._probe_launch(version=eff_version)
            self.progress = 100
            self.phase = "ready" if launch_ok else "error"
            self._say(f"[chrome] 启动自检：{detail}")
            if not launch_ok:
                self.check_error = detail
            else:
                await self._auto_prune_stale_versions_async(allow_while_installing=True)
        except Exception as exc:
            self.phase = "error"
            self.progress = 0
            msg = _redact_url_queries(str(exc))[:300]
            self.check_error = msg
            self._say(f"[chrome] 安装失败：{msg}")
        finally:
            if deb_keep is not None:
                try:
                    deb_keep.unlink(missing_ok=True)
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
            return True, f"Google Chrome {ver_text} + Patchright 启动成功（沙盒临时会话已回收）"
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

    async def _auto_prune_stale_versions_async(self, *, allow_while_installing: bool = False) -> None:
        try:
            active_name = await asyncio.to_thread(_resolve_chrome_active_dir_name_sync, self.cache_root)
            if not active_name:
                return
            prune_res = await asyncio.to_thread(
                self.prune_stale_versions,
                keep_names={active_name},
                _allow_while_installing=allow_while_installing,
            )
            removed = prune_res.get("removed") or []
            if removed:
                reclaimed = int(prune_res.get("reclaimed_bytes") or 0)
                self._say(
                    f"[chrome] 已自动清理 {len(removed)} 个旧版本缓存，"
                    f"释放 {_format_reclaimed_bytes(reclaimed)}"
                )
            if prune_res.get("errors"):
                self._say(f"[chrome] 自动清理旧版本缓存遇到非致命错误：{prune_res['errors'][0]}")
        except Exception as exc:
            self._say(f"[chrome] 自动清理旧版本缓存跳过：{exc}")

    async def repair_async(self) -> dict[str, Any]:
        if self._task and not self._task.done():
            return await self.status_async()

        def _verify() -> tuple[bool, str, str]:
            info = self._inspect_installed_sync()
            if not info["installed"]:
                return False, "未检测到已安装的 Google Chrome 运行时，请先点击安装", ""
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
            if launch_ok:
                await self._auto_prune_stale_versions_async(allow_while_installing=False)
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
