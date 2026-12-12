"""Strict filesystem confinement guard for the Sandbox container."""

from __future__ import annotations

import os
import re
import shutil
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


def run_scope_name(session_id: str) -> str:
    """Folder name that binds sandbox files to one conversation/run (`run_<id>`)."""
    raw = normalize_session_id(session_id)
    if raw.startswith("run_"):
        raw = raw[len("run_") :]
    return f"run_{raw}"


def _strip_known_prefix(parts: tuple[str, ...] | Path, *prefixes: str) -> Path:
    """Drop leading `workspace`/`tmp`/`run_<id>` segments, returning a relative path.

    Repeated segments are unwrapped too, so `tmp/run_a/x.py` and `run_a/x.py` both
    resolve to `x.py` for task `run_a`.
    """
    rest = Path(*parts) if not isinstance(parts, Path) else parts
    while rest.parts and rest.parts[0] in prefixes:
        rest = Path(*rest.parts[1:])
    return rest


def session_tmp_dir(session_id: str) -> Path:
    directory = SANDBOX_ROOT / "tmp" / run_scope_name(session_id)
    if resolve_sandbox_path(directory) != directory:
        raise SandboxBoundaryError("临时目录不能使用软链接")
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    return directory


def session_workspace_dir(session_id: str) -> Path:
    """Per-task deliverable folder. Every run writes only into its own subtree."""
    directory = SANDBOX_ROOT / "workspace" / run_scope_name(session_id)
    if resolve_sandbox_path(directory) != directory:
        raise SandboxBoundaryError("工作目录不能使用软链接")
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    return directory


def session_artifact_dir(session_id: str, capture_id: str = "") -> Path:
    """Per-task artifact folder: `/sandbox/artifacts/<run_id>/<capture_id>`."""
    scope = run_scope_name(session_id)
    root = SANDBOX_ROOT / "artifacts" / scope
    capture = normalize_session_id(capture_id)
    directory = root / capture if capture_id else root
    if resolve_sandbox_path(directory) != directory:
        raise SandboxBoundaryError("归档目录不能使用软链接")
    directory.mkdir(parents=True, exist_ok=True)
    return directory


def resolve_output_path(raw_path: str, session_id: str, *, persist: bool = False) -> Path:
    path = Path(raw_path)
    if not path.name or ".." in path.parts:
        raise SandboxBoundaryError("请指定不含 .. 的文件路径")
    if path.is_absolute():
        if not path.is_relative_to(SANDBOX_ROOT):
            raise SandboxBoundaryError("禁止写入沙箱以外的路径")
        path = path.relative_to(SANDBOX_ROOT)
    scope = run_scope_name(session_id)
    if persist:
        if path.suffix.lower() in {".py", ".pyw", ".pyc", ".sh", ".bash", ".js", ".mjs"}:
            raise SandboxBoundaryError("运行脚本只能写入临时目录")
        # `/sandbox/workspace/<file>` and plain `<file>` both land in this run's own folder.
        path = _strip_known_prefix(path.parts, "workspace", scope)
        if not path:
            raise SandboxBoundaryError("请指定文件名")
        root = session_workspace_dir(session_id)
    else:
        root = session_tmp_dir(session_id)
        if path.parts[:1] in {("workspace",), ("artifacts",)}:
            raise SandboxBoundaryError("过程文件只能写入 tmp；保存最终成果请指定 persist=true")
        path = _strip_known_prefix(path.parts, "tmp", scope)
        if not path:
            raise SandboxBoundaryError("请指定文件名")
    target = root / path
    if target == root or resolve_sandbox_path(target) != target:
        raise SandboxBoundaryError("禁止通过软链接写入或覆盖根目录")
    return target


def resolve_task_path(raw_path: str, session_id: str) -> Path:
    """Resolve a read path, preferring this run's own folder over a legacy flat location.

    Older runs wrote straight into `/sandbox/workspace` or `/sandbox/tmp`; those files must
    stay readable, so the per-run location is tried first and the classic path second.
    Absolute paths outside the sandbox and `..` traversal are still rejected.
    """
    path = Path(raw_path)
    if ".." in path.parts:
        raise SandboxBoundaryError("禁止上级目录越界访问 (..)")
    if path.is_absolute():
        if not path.is_relative_to(SANDBOX_ROOT):
            raise SandboxBoundaryError("禁止访问沙箱以外的路径")
        path = path.relative_to(SANDBOX_ROOT)

    scope = run_scope_name(session_id)
    bucket = path.parts[:1]
    if bucket and bucket[0] in {"workspace", "tmp", "artifacts"}:
        rest = _strip_known_prefix(path.parts, bucket[0], scope)
        candidates = [SANDBOX_ROOT / bucket[0] / scope / rest, SANDBOX_ROOT / bucket[0] / rest]
    else:
        candidates = [SANDBOX_ROOT / path]

    for candidate in candidates:
        if not candidate.exists():
            continue
        if candidate.is_relative_to(SANDBOX_ROOT) and resolve_sandbox_path(candidate) != candidate:
            raise SandboxBoundaryError("禁止通过软链接访问")
        return candidate
    return candidates[0]


def resolve_artifact_target(raw_path: str, session_id: str) -> Path:
    """Route a write into this task's `/sandbox/artifacts/run_<id>/` folder.

    Agents pass friendly paths like `/sandbox/artifacts/web_bundle/app.js` (or just
    `web_bundle/app.js`); the per-task segment is added here so callers never have to know it.
    Paths outside `artifacts/` are refused rather than silently relocated.
    """
    path = Path(raw_path)
    if ".." in path.parts:
        raise SandboxBoundaryError("禁止上级目录越界访问 (..)")
    if path.is_absolute():
        if path.is_relative_to(SANDBOX_ROOT):
            path = path.relative_to(SANDBOX_ROOT)
        elif "sandbox" in path.parts[:2]:
            # Agents address files as `/sandbox/...`; the mounted root itself may be elsewhere.
            tail = path.parts[path.parts.index("sandbox") + 1 :]
            path = Path(*tail)
        else:
            raise SandboxBoundaryError("禁止写入沙箱以外的路径")
    if path.parts[:1] == ("artifacts",):
        path = Path(*path.parts[1:])
    path = _strip_known_prefix(path, run_scope_name(session_id))
    if path.parts[:1] in {("tmp",), ("workspace",), ("artifacts",)}:
        raise SandboxBoundaryError("采集文件只能写入 artifacts 目录")
    if not path.name:
        raise SandboxBoundaryError("请指定文件名")
    root = SANDBOX_ROOT / "artifacts" / run_scope_name(session_id)
    root.mkdir(parents=True, exist_ok=True)
    target = root / path
    if target == root or resolve_sandbox_path(target) != target:
        raise SandboxBoundaryError("禁止通过软链接写入或覆盖根目录")
    return target


def purge_task_dirs(session_id: str) -> dict[str, int]:
    """Delete this task's own folders under tmp/workspace/artifacts, never the shared roots."""
    scope = run_scope_name(session_id)
    if scope in {".", "..", "run_", ""} or "/" in scope:
        raise SandboxBoundaryError("非法的清理目标")
    removed: dict[str, int] = {}
    for name in ("tmp", "workspace", "artifacts"):
        bucket = SANDBOX_ROOT / name
        target = bucket / scope
        # The bucket itself must stay inside the sandbox and `target` must be its direct child,
        # so a crafted id (e.g. `..`, or a symlinked bucket) can never widen the deletion.
        if resolve_sandbox_path(bucket) != bucket or target.parent != bucket:
            raise SandboxBoundaryError("清理目标越界")
        if not target.is_dir() or target.is_symlink():
            removed[name] = 0
            continue
        count = 0
        for child in list(target.iterdir()):
            if child.is_symlink() or child.is_file():
                child.unlink(missing_ok=True)
            else:
                shutil.rmtree(child, ignore_errors=True)
            count += 1
        try:
            target.rmdir()
        except OSError:
            pass
        removed[name] = count
    return removed
