"""Strict filesystem confinement guard for the Sandbox container."""

from __future__ import annotations

import os
import re
from pathlib import Path

SANDBOX_ROOT = Path(os.environ.get("SANDBOX_ROOT", "/sandbox")).resolve()


def normalize_session_id(session_id: str | None) -> str:
    raw = (session_id or "").strip()
    if not raw:
        return "default"
    cleaned = re.sub(r"[^A-Za-z0-9_.-]+", "_", raw).strip("._-")[:64]
    return cleaned or "default"


def session_matches_scope(candidate: str, scope_id: str) -> bool:
    """Match an exact session key or any child browser instance (`<run_id>__<browser_id>`)."""
    scope = normalize_session_id(scope_id)
    cand = normalize_session_id(candidate)
    return cand == scope or cand.startswith(f"{scope}__")


class SandboxBoundaryError(PermissionError):
    """Raised when a path escapes /sandbox."""


def resolve_sandbox_path(raw_path: str | Path, *, allow_root: bool = True) -> Path:
    """Resolve `raw_path` strictly inside `SANDBOX_ROOT`.

    Accepts either paths relative to `/sandbox` (e.g. `workspace/foo.py`)
    or absolute `/sandbox/...` paths. Any `..` traversal or symlink pointing
    outside `/sandbox` raises `SandboxBoundaryError`.
    """
    root_real = os.path.realpath(SANDBOX_ROOT)
    p = Path(raw_path)
    if p.is_absolute():
        candidate = p
    else:
        candidate = SANDBOX_ROOT / p

    resolved = os.path.realpath(candidate)
    if resolved == root_real:
        if not allow_root:
            raise SandboxBoundaryError("Operation not permitted directly on sandbox root")
        return Path(resolved)

    if not resolved.startswith(root_real + os.sep):
        raise SandboxBoundaryError(
            f"Access denied: path '{raw_path}' resolves outside sandbox boundary ({root_real})"
        )
    return Path(resolved)


def session_tmp_dir(session_id: str) -> Path:
    directory = SANDBOX_ROOT / "tmp" / normalize_session_id(session_id)
    if resolve_sandbox_path(directory) != directory:
        raise SandboxBoundaryError("临时目录不能使用软链接")
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    return directory


def resolve_output_path(raw_path: str, session_id: str, *, persist: bool = False) -> Path:
    path = Path(raw_path)
    if not path.name or ".." in path.parts:
        raise SandboxBoundaryError("请指定不含 .. 的文件路径")
    if path.is_absolute():
        if not path.is_relative_to(SANDBOX_ROOT):
            raise SandboxBoundaryError("禁止写入沙箱以外的路径")
        path = path.relative_to(SANDBOX_ROOT)
    if persist:
        if path.suffix.lower() in {".py", ".pyw", ".pyc", ".sh", ".bash", ".js", ".mjs"}:
            raise SandboxBoundaryError("运行脚本只能写入临时目录")
        root = SANDBOX_ROOT / "workspace"
        if path.parts[:1] == ("workspace",):
            path = path.relative_to("workspace")
    else:
        root = session_tmp_dir(session_id)
        if path.parts[:1] == ("tmp",):
            path = path.relative_to("tmp")
            if path.parts[:1] == (root.name,):
                path = path.relative_to(root.name)
        elif path.parts[:1] in {("workspace",), ("artifacts",)}:
            raise SandboxBoundaryError("过程文件只能写入 tmp；保存最终成果请指定 persist=true")
    target = root / path
    if target == root or resolve_sandbox_path(target) != target:
        raise SandboxBoundaryError("禁止通过软链接写入或覆盖根目录")
    return target
