"""On-demand REA (Reverse Engineer Anything) runtime provisioner.

The sandbox image ships without REA to keep image size and rebuild time small.
The control plane provisions Node.js + `rea-agents` into `data/rea_env`, which
the sandbox bind-mounts read-only at `/opt/rea`.

IMPORTANT: Never replace/rename `self.home` itself (`data/rea_env`), because
Docker bind mounts track the directory inode. Instead, install into
`self.home/releases/<release_id>` and atomically flip the relative symlink
`self.home/current` so the running sandbox sees the update immediately without
restarting containers.
"""

from __future__ import annotations

import asyncio
import json
import os
import platform
import shutil
import subprocess
import tarfile
import time
import urllib.request
import uuid
from pathlib import Path
from typing import Any

import httpx

from .app_updater import is_newer_version

REA_PACKAGE = "rea-agents"
REA_VERSION = "7.1.0"
NODE_VERSION = "v24.22.3"
NODE_DIST_BASE = os.environ.get("REA_NODE_DIST_BASE", "https://nodejs.org/dist")
REA_INSTALL_ROOT_NAME = "rea_env"
SANDBOX_REA_HOME = "/opt/rea"


def rea_home_for(data_dir: Path) -> Path:
    return (data_dir / REA_INSTALL_ROOT_NAME).resolve()


class ReaProvisioner:
    """Installs pruned Node.js + rea-agents into `data/rea_env` on demand."""

    def __init__(self, data_dir: Path) -> None:
        self.data_dir = data_dir.resolve()
        self.home = rea_home_for(self.data_dir)
        self.home.mkdir(parents=True, exist_ok=True)
        self.phase = "idle"  # idle | installing | ready | error
        self.mode = ""  # "" | install | update | repair
        self.progress = 0
        self.message = ""
        self.log: list[str] = []
        self.latest_version = ""
        self.last_checked_at = 0.0
        self._task: asyncio.Task[None] | None = None
        self._lock = asyncio.Lock()
        self._cached_ver_mtime: float = -1.0
        self._cached_version: str = ""
        self._cached_node_version: str = ""
        self._cached_size_mtime: float = -1.0
        self._cached_size_bytes: int = 0

    def _calc_dir_size_sync(self) -> int:
        if not self.home.exists():
            self._cached_size_mtime = -1.0
            self._cached_size_bytes = 0
            return 0
        vfile = self.version_file
        mtime = 0.0
        try:
            mtime = vfile.stat().st_mtime if vfile.exists() else self.home.stat().st_mtime
        except OSError:
            mtime = 0.0
        if mtime and mtime == self._cached_size_mtime and self._cached_size_bytes > 0:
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

    @property
    def wrapper(self) -> Path:
        return self.home / "bin" / "rea"

    @property
    def version_file(self) -> Path:
        return self.home / "current" / "VERSION"

    def _probe_versions_sync(self) -> tuple[str, str]:
        """Verify installed wrapper and cache version keyed by VERSION mtime."""
        if not self.wrapper.exists():
            self._cached_ver_mtime = -1.0
            self._cached_version = ""
            self._cached_node_version = ""
            return "", ""

        v_mtime = 0.0
        if self.version_file.exists():
            try:
                v_mtime = self.version_file.stat().st_mtime
            except OSError:
                v_mtime = 0.0
        if v_mtime and v_mtime == self._cached_ver_mtime and self._cached_version:
            return self._cached_version, self._cached_node_version

        rea_ver = ""
        try:
            proc = subprocess.run(
                [str(self.wrapper), "--version"],
                capture_output=True,
                text=True,
                timeout=20,
                env={**os.environ, "REA_WABT_BIN_DIRECTORY": "/usr/bin"},
            )
            if proc.returncode == 0:
                out = (proc.stdout or proc.stderr or "").strip()
                rea_ver = out.splitlines()[-1].strip() if out else ""
        except (OSError, subprocess.SubprocessError):
            rea_ver = ""

        node_ver = ""
        node_bin = self.home / "current" / "node" / "bin" / "node"
        if not node_bin.exists():
            node_bin = self.home / "node" / "bin" / "node"
        if node_bin.exists():
            try:
                np = subprocess.run([str(node_bin), "--version"], capture_output=True, text=True, timeout=10)
                if np.returncode == 0:
                    node_ver = (np.stdout or "").strip()
            except (OSError, subprocess.SubprocessError):
                node_ver = ""

        if rea_ver and v_mtime:
            self._cached_ver_mtime = v_mtime
            self._cached_version = rea_ver
            self._cached_node_version = node_ver
        return rea_ver, node_ver

    def _build_status(self, version: str, node_ver: str, size_bytes: int = 0) -> dict[str, Any]:
        running = bool(self._task and not self._task.done())
        if version and not running:
            self.phase = "ready"
        elif not version and self.phase == "ready":
            self.phase = "idle"
            self.message = ""
        latest = self.latest_version or REA_VERSION
        update_available = bool(version and latest and is_newer_version(latest, version))
        return {
            "phase": self.phase,
            "mode": self.mode if running else "",
            "progress": self.progress if running else (100 if version else 0),
            "installed": bool(version),
            "version": version,
            "target_version": REA_VERSION,
            "latest_version": latest,
            "update_available": update_available,
            "size_bytes": size_bytes,
            "last_checked_at": self.last_checked_at,
            "node_version": node_ver,
            "home": SANDBOX_REA_HOME,
            "host_home": str(self.home),
            "message": self.message,
            "log": self.log[-120:],
            "running": running,
        }

    def status(self) -> dict[str, Any]:
        running = bool(self._task and not self._task.done())
        if running:
            return self._build_status("", "", self._cached_size_bytes)
        ver, nver = self._probe_versions_sync()
        sz = self._calc_dir_size_sync()
        return self._build_status(ver, nver, sz)

    async def status_async(self) -> dict[str, Any]:
        running = bool(self._task and not self._task.done())
        if running:
            return self._build_status("", "", self._cached_size_bytes)
        (ver, nver), sz = await asyncio.to_thread(lambda: (self._probe_versions_sync(), self._calc_dir_size_sync()))
        return self._build_status(ver, nver, sz)

    def start_install(self, target_version: str = "", mode: str = "install") -> dict[str, Any]:
        if self._task and not self._task.done():
            return self.status()
        self.phase = "installing"
        self.mode = mode or "install"
        self.progress = 3
        self.message = "准备安装…"
        self.log = []
        self._cached_ver_mtime = -1.0
        self._cached_size_mtime = -1.0
        self._task = asyncio.create_task(self._install(target_version=target_version.strip()))
        return self._build_status("", "", self._cached_size_bytes)

    async def check_update_async(self) -> dict[str, Any]:
        ver, _ = await asyncio.to_thread(self._probe_versions_sync)
        found = ""
        try:
            async with httpx.AsyncClient(timeout=15.0, follow_redirects=True) as client:
                resp = await client.get(f"https://registry.npmjs.org/{REA_PACKAGE}/latest")
                if resp.status_code == 200:
                    data = resp.json()
                    found = str(data.get("version") or "").strip()
        except Exception as exc:
            self._say(f"[rea] 检查 npm 上游版本失败：{exc}")
        if found:
            self.latest_version = found
        elif not self.latest_version:
            self.latest_version = REA_VERSION
        self.last_checked_at = time.time()
        if ver:
            self._say(f"[rea] 本地 {ver} · 上游 {self.latest_version}")
        else:
            self._say(f"[rea] 尚未安装 · 上游 {self.latest_version}")
        return await self.status_async()

    async def repair_async(self) -> dict[str, Any]:
        if self._task and not self._task.done():
            return await self.status_async()

        def _verify_and_fix() -> tuple[bool, str]:
            if not self.wrapper.exists():
                return False, "未检测到已安装的 REA wrapper，请先初始化"
            try:
                self.wrapper.chmod(0o755)
            except OSError:
                pass
            node_bin = self.home / "current" / "node" / "bin" / "node"
            if node_bin.exists():
                try:
                    node_bin.chmod(0o755)
                except OSError:
                    pass
            self._cached_ver_mtime = -1.0
            ver, nver = self._probe_versions_sync()
            if not ver:
                return False, "REA 自检未通过，建议重新安装"
            return True, f"校验通过 · REA {ver}{f' ({nver})' if nver else ''}，无需重装"

        self._say("[rea] 开始校验 node 与 rea 可执行文件…")
        ok, msg = await asyncio.to_thread(_verify_and_fix)
        self._say(f"[rea] {msg}")
        self._cached_size_mtime = -1.0
        st = await self.status_async()
        st["ok"] = ok
        st["repair_message"] = msg
        return st

    def _say(self, line: str) -> None:
        stamp = time.strftime("%H:%M:%S")
        self.log.append(f"[{stamp}] {line}")
        if len(self.log) > 400:
            self.log = self.log[-400:]
        self.message = line

    async def _run(self, *cmd: str, cwd: Path | None = None, env: dict[str, str] | None = None) -> str:
        self._say("$ " + " ".join(cmd))
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            cwd=str(cwd) if cwd else None,
            env=env,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
        )
        assert proc.stdout is not None
        chunks: list[str] = []
        while True:
            line = await proc.stdout.readline()
            if not line:
                break
            text = line.decode("utf-8", errors="replace").rstrip()
            if text:
                chunks.append(text)
                self._say(text[:400])
        await proc.wait()
        if proc.returncode != 0:
            raise RuntimeError(f"命令失败（exit {proc.returncode}）：{cmd[0]}")
        return "\n".join(chunks)

    @staticmethod
    def _prune_runtime_tree(release_dir: Path) -> None:
        """Strip non-runtime bloat (frida native injector, npm, sourcemaps, docs, tests)."""
        for rm_rel in (
            "node_modules/frida",
            "node/lib/node_modules/npm",
            "node/lib/node_modules/corepack",
            "node/include",
            "node/share",
        ):
            target = release_dir / rm_rel
            if target.exists():
                shutil.rmtree(target, ignore_errors=True)
        for rm_bin in ("node/bin/npm", "node/bin/npx", "node/bin/corepack"):
            bp = release_dir / rm_bin
            if bp.exists() or bp.is_symlink():
                bp.unlink(missing_ok=True)

        nm_root = release_dir / "node_modules"
        if nm_root.exists():
            for root_str, dirs, files in os.walk(nm_root, topdown=True):
                root_p = Path(root_str)
                for d in list(dirs):
                    if d in ("test", "tests", "docs", "example", "examples", "__tests__"):
                        shutil.rmtree(root_p / d, ignore_errors=True)
                        dirs.remove(d)
                for fn in files:
                    if fn.endswith((".map", ".d.ts", ".tsbuildinfo")):
                        (root_p / fn).unlink(missing_ok=True)

    async def _install(self, target_version: str = "") -> None:
        async with self._lock:
            install_ver = target_version or REA_VERSION
            self.home.mkdir(parents=True, exist_ok=True)
            releases_dir = self.home / "releases"
            releases_dir.mkdir(parents=True, exist_ok=True)
            staging = self.data_dir / f".rea_staging_{uuid.uuid4().hex[:8]}"
            release_id = f"{install_ver}_{uuid.uuid4().hex[:8]}"
            release_dir = releases_dir / release_id

            try:
                staging.mkdir(parents=True, exist_ok=True)
                arch = "arm64" if platform.machine().lower() in ("arm64", "aarch64") else "x64"
                self.progress = 12
                self._say(f"[node] 准备 Node.js {NODE_VERSION}（linux/{arch}）…")
                node_prefix = await self._fetch_node(staging, arch)
                npm_cli = node_prefix / "lib" / "node_modules" / "npm" / "bin" / "npm-cli.js"
                if not npm_cli.exists():
                    raise RuntimeError("Node.js 运行时缺少 npm。")

                self.progress = 38
                self._say(f"[rea] 安装 {REA_PACKAGE}@{install_ver}（目标平台 linux/{arch}）…")
                env = dict(os.environ)
                env.update(
                    {
                        "npm_config_cache": str(staging / ".npm-cache"),
                        "PLAYWRIGHT_SKIP_BROWSER_DOWNLOAD": "1",
                        "npm_config_update_notifier": "false",
                        "PATH": f"{node_prefix / 'bin'}:{env.get('PATH', '')}",
                    }
                )
                (staging / "package.json").write_text('{"name":"rea-runtime","private":true}\n', encoding="utf-8")
                await self._run(
                    str(node_prefix / "bin" / "node"),
                    str(npm_cli),
                    "install",
                    f"{REA_PACKAGE}@{install_ver}",
                    "--omit=dev",
                    "--no-audit",
                    "--no-fund",
                    "--os=linux",
                    f"--cpu={arch}",
                    "--libc=glibc",
                    "--ignore-scripts",
                    cwd=staging,
                    env=env,
                )

                pkg_dir = staging / "node_modules" / REA_PACKAGE
                if not (pkg_dir / "scripts" / "rea.mjs").exists():
                    raise RuntimeError("安装结果缺少 rea.mjs，安装包可能已变更。")

                self.progress = 76
                self._say("[rea] 整理并瘦身运行时目录（剥离 frida / npm / sourcemap）…")
                release_dir.mkdir(parents=True, exist_ok=True)
                shutil.move(str(staging / "node_modules"), str(release_dir / "node_modules"))
                shutil.move(str(node_prefix), str(release_dir / "node"))
                await asyncio.to_thread(self._prune_runtime_tree, release_dir)
                (release_dir / "VERSION").write_text(install_ver + "\n", encoding="utf-8")

                # Verify directly before flipping symlink
                self.progress = 88
                verify = await asyncio.create_subprocess_exec(
                    str(release_dir / "node" / "bin" / "node"),
                    str(release_dir / "node_modules" / REA_PACKAGE / "scripts" / "rea.mjs"),
                    "--version",
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.STDOUT,
                )
                out, _ = await verify.communicate()
                got = out.decode("utf-8", errors="replace").strip().splitlines()
                got_ver = got[-1].strip() if got else ""
                if verify.returncode != 0 or not got_ver:
                    raise RuntimeError(f"运行时自检失败：{got_ver or '无输出'}")

                self.progress = 95
                self._say(f"[rea] 原子切换运行时至 {SANDBOX_REA_HOME}（rea {got_ver}）…")
                # Keep self.home inode intact so sandbox's `/opt/rea:ro` bind mount sees changes immediately
                bin_dir = self.home / "bin"
                bin_dir.mkdir(exist_ok=True)
                wrapper_tmp = bin_dir / f".rea.{uuid.uuid4().hex[:6]}"
                wrapper_tmp.write_text(
                    "#!/bin/sh\n"
                    'BASE="$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)"\n'
                    'exec "$BASE/current/node/bin/node" '
                    '"$BASE/current/node_modules/rea-agents/scripts/rea.mjs" "$@"\n',
                    encoding="utf-8",
                )
                wrapper_tmp.chmod(0o755)
                wrapper_tmp.replace(bin_dir / "rea")

                link_tmp = self.home / f".current.{uuid.uuid4().hex[:6]}"
                os.symlink(f"releases/{release_id}", link_tmp)
                os.replace(link_tmp, self.home / "current")

                # Clean up older releases and any legacy top-level dirs
                for child in releases_dir.iterdir():
                    if child.name != release_id:
                        shutil.rmtree(child, ignore_errors=True)
                for legacy in ("node", "node_modules", "VERSION"):
                    lp = self.home / legacy
                    if lp.is_dir() and not lp.is_symlink():
                        shutil.rmtree(lp, ignore_errors=True)
                    elif lp.exists() or lp.is_symlink():
                        lp.unlink(missing_ok=True)

                self._cached_ver_mtime = -1.0
                self._cached_size_mtime = -1.0
                self.progress = 100
                self.phase = "ready"
                self.mode = ""
                self._say(f"[rea] 安装完成：REA {got_ver}（沙盒已立即可用）")
            except Exception as exc:
                shutil.rmtree(release_dir, ignore_errors=True)
                self.phase = "error"
                self.mode = ""
                self.message = str(exc)
                self._say(f"[rea] 失败：{exc}")
            finally:
                shutil.rmtree(staging, ignore_errors=True)

    async def _fetch_node(self, staging: Path, arch: str) -> Path:
        """Download Node.js tarball for linux/<arch> into staging and extract."""
        node_dir = staging / "node-dist"
        node_dir.mkdir(parents=True, exist_ok=True)
        tar_name = f"node-{NODE_VERSION}-linux-{arch}.tar.xz"
        url = f"{NODE_DIST_BASE}/{NODE_VERSION}/{tar_name}"
        archive = node_dir / tar_name

        self._say(f"下载 {url} …")
        await asyncio.to_thread(self._download, url, archive)
        self._say(f"下载完成（{archive.stat().st_size // 1048576} MB），正在解压…")

        def _extract() -> None:
            with tarfile.open(archive, "r:xz") as tf:
                tf.extractall(node_dir, filter="data")

        await asyncio.to_thread(_extract)
        archive.unlink(missing_ok=True)
        prefix = node_dir / f"node-{NODE_VERSION}-linux-{arch}"
        if not (prefix / "bin" / "node").exists():
            raise RuntimeError("Node.js 解压结果不完整。")
        return prefix

    @staticmethod
    def _download(url: str, dest: Path) -> None:
        tmp = dest.parent / (dest.name + ".part")
        with urllib.request.urlopen(url, timeout=180) as resp, open(tmp, "wb") as fh:  # noqa: S310
            shutil.copyfileobj(resp, fh)
        tmp.replace(dest)
