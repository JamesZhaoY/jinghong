#!/usr/bin/env python3
"""Non-dumpable PID-1 init & hot-reloading supervisor for jinghong-sandbox.

Replaces tini + bash supervisor so PID 1 sets PR_SET_DUMPABLE=0 immediately on
boot, pops SANDBOX_RPC_TOKEN from os.environ, launches display daemons without
any secret environment variables, delivers SANDBOX_RPC_TOKEN to uvicorn solely
over a one-shot anonymous pipe FD (so no process exposes it in /proc/*/environ),
reaps orphaned zombies, and preserves full hot-reload overlay support.
"""

from __future__ import annotations

import ctypes
import json
import os
import re
import signal
import subprocess
import sys
import time
from pathlib import Path

PR_SET_DUMPABLE = 4
_SEMVER_RE = re.compile(r"^v?(\d+)(?:\.(\d+))?(?:\.(\d+))?(.*)$")

_stopping = False
_child_proc: subprocess.Popen[bytes] | None = None


def _disable_dumpable() -> None:
    if sys.platform == "linux":
        libc = ctypes.CDLL(None, use_errno=True)
        res = libc.prctl(PR_SET_DUMPABLE, 0, 0, 0, 0)
        if res < 0:
            err = ctypes.get_errno()
            raise OSError(err, os.strerror(err))


def _parse_semver(v: str) -> tuple[int, int, int, int, str]:
    m = _SEMVER_RE.match((v or "").strip())
    if not m:
        return (0, 0, 0, 0, (v or "").strip())
    suf = (m.group(4) or "").strip()
    return (int(m.group(1) or 0), int(m.group(2) or 0), int(m.group(3) or 0), 0 if suf else 1, suf)


def _read_ver(root: Path) -> str:
    vf = root / "VERSION"
    if vf.is_file():
        return vf.read_text(encoding="utf-8").strip().lstrip("v")
    return ""


def _resolve_code_root(image_root: Path, runtime_dir: Path, force_image: bool) -> Path:
    if force_image:
        return image_root
    cur_link = runtime_dir / "current"
    if not cur_link.exists():
        return image_root
    try:
        cur_real = cur_link.resolve(strict=True)
    except OSError:
        return image_root
    pkg_dir = cur_real / "sandbox"
    if not (pkg_dir.is_dir() and (pkg_dir / "__init__.py").is_file()):
        return image_root

    img_ver = _read_ver(image_root)
    ovr_ver = _read_ver(cur_real)
    if img_ver and ovr_ver:
        iv, ov = _parse_semver(img_ver), _parse_semver(ovr_ver)
        if iv[:4] > ov[:4] or (iv[:4] == ov[:4] and iv[4] > ov[4]):
            print(
                f"[jinghong-supervisor] Baked-in image v{img_ver} is newer than overlay v{ovr_ver}; booting image baseline.",
                file=sys.stderr,
                flush=True,
            )
            return image_root

    img_fp_path = image_root / ".docker-fingerprint.json"
    ovr_meta_path = cur_real / ".update-meta.json"
    if img_fp_path.is_file() and ovr_meta_path.is_file():
        try:
            img_fp = json.loads(img_fp_path.read_text(encoding="utf-8")).get("overall_sha256", "")
            ovr_fp = json.loads(ovr_meta_path.read_text(encoding="utf-8")).get("docker_fingerprint", "")
            if img_fp and ovr_fp and img_fp != ovr_fp:
                print(
                    "[jinghong-supervisor] Image Docker fingerprint changed since overlay was installed; booting image baseline.",
                    file=sys.stderr,
                    flush=True,
                )
                return image_root
        except Exception:
            pass
    return cur_real


def _handle_term(signum: int, _frame: object) -> None:
    global _stopping
    _stopping = True
    if _child_proc is not None and _child_proc.poll() is None:
        try:
            _child_proc.send_signal(signal.SIGTERM)
        except OSError:
            pass


def main() -> int:
    global _child_proc
    # 1. Immediately disable /proc/1/environ & /proc/1/mem reads by untrusted sandbox code.
    _disable_dumpable()

    # 2. Pop RPC tokens into private memory so no child ever inherits them via env.
    rpc_token = os.environ.pop("SANDBOX_RPC_TOKEN", "").strip()
    wb_token = os.environ.pop("WORKBENCH_INTERNAL_TOKEN", "").strip()
    effective_token = rpc_token or wb_token

    signal.signal(signal.SIGTERM, _handle_term)
    signal.signal(signal.SIGINT, _handle_term)

    # 3. Bootstrap Xvfb / Fluxbox / x11vnc via entrypoint.sh with a completely token-free environment.
    bootstrap_rc = subprocess.call(["/app/entrypoint.sh", "--setup-display-only"], env=dict(os.environ))
    if bootstrap_rc != 0:
        return bootstrap_rc

    image_root = Path("/app").resolve()
    runtime_dir = Path(os.environ.get("JINGHONG_RUNTIME_DIR", "/opt/jinghong-runtime"))
    reload_flag = Path(os.environ.get("JINGHONG_RELOAD_FLAG", "/tmp/jinghong-reload-requested"))
    fallback_to_image = False

    while True:
        try:
            reload_flag.unlink(missing_ok=True)
        except OSError:
            pass

        code_root = _resolve_code_root(image_root, runtime_dir, fallback_to_image)
        start_ts = time.monotonic()
        print(
            f"[jinghong-supervisor] Starting sandbox.server:app from {code_root} on 0.0.0.0:9500...",
            flush=True,
        )

        child_env = dict(os.environ)
        child_env["JINGHONG_IMAGE_ROOT"] = str(image_root)
        child_env["JINGHONG_RUNTIME_DIR"] = str(runtime_dir)
        child_env["JINGHONG_RELOAD_FLAG"] = str(reload_flag)
        child_env["JINGHONG_CODE_ROOT"] = str(code_root)
        child_env["PYTHONPATH"] = str(code_root)

        pass_fds: tuple[int, ...] = ()
        r_fd = -1
        try:
            if effective_token:
                r_fd, w_fd = os.pipe()
                try:
                    os.write(w_fd, effective_token.encode("utf-8"))
                finally:
                    os.close(w_fd)
                os.set_inheritable(r_fd, True)
                pass_fds = (r_fd,)
                child_env["SANDBOX_RPC_TOKEN_FD"] = str(r_fd)

            _child_proc = subprocess.Popen(
                [
                    "uvicorn",
                    "sandbox.server:app",
                    "--app-dir",
                    str(code_root),
                    "--host",
                    "0.0.0.0",
                    "--port",
                    "9500",
                    "--ws-per-message-deflate",
                    "false",
                    "--log-level",
                    "info",
                ],
                cwd=str(code_root),
                env=child_env,
                pass_fds=pass_fds,
            )
        finally:
            if r_fd >= 0:
                try:
                    os.close(r_fd)
                except OSError:
                    pass

        # Wait on the tracked uvicorn child while periodically reaping any orphaned zombies.
        rc: int | None = None
        while rc is None:
            rc = _child_proc.poll()
            if rc is not None:
                break
            # Reap unrelated zombie grandchildren (PID 1 responsibility).
            while True:
                try:
                    waited_pid, waited_status = os.waitpid(-1, os.WNOHANG)
                    if waited_pid <= 0:
                        break
                    if waited_pid == _child_proc.pid:
                        rc = os.waitstatus_to_exitcode(waited_status)
                        _child_proc.returncode = rc
                        break
                except ChildProcessError:
                    break
                except OSError:
                    break
            if rc is None:
                time.sleep(0.1)

        _child_proc = None

        if _stopping:
            print("[jinghong-supervisor] Graceful shutdown complete.", flush=True)
            return 0

        if reload_flag.is_file():
            try:
                reload_flag.unlink(missing_ok=True)
            except OSError:
                pass
            fallback_to_image = False
            print("[jinghong-supervisor] Hot-reload signal detected; restarting sandbox.server:app...", flush=True)
            time.sleep(0.25)
            continue

        uptime = time.monotonic() - start_ts
        if rc != 0 and code_root != image_root and uptime < 10.0:
            print(
                f"[jinghong-supervisor] WARNING: Overlay {code_root} exited with rc={rc} after {uptime:.1f}s; falling back to image baseline {image_root}.",
                file=sys.stderr,
                flush=True,
            )
            fallback_to_image = True
            time.sleep(0.5)
            continue

        return int(rc)


if __name__ == "__main__":
    sys.exit(main())
