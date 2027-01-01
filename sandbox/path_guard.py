"""Strict filesystem confinement guard for the Sandbox container."""

from __future__ import annotations

import errno
import os
import re
import secrets
import shutil
import stat
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any, Sequence

_NOFOLLOW_FLAGS = getattr(os, "O_NOFOLLOW", 0)
_DIRECTORY_FLAGS = getattr(os, "O_DIRECTORY", 0)
_CLOEXEC_FLAGS = getattr(os, "O_CLOEXEC", 0)
_SYMLINK_ERRNOS = {errno.ELOOP}
if hasattr(errno, "EMLINK"):
    _SYMLINK_ERRNOS.add(errno.EMLINK)

SANDBOX_ROOT = Path(os.environ.get("SANDBOX_ROOT", "/sandbox")).resolve()
# Ephemeral Source Code Management runs live on container-local filesystem (never on host bind-mount
# VirtioFS/fakeowner where Linux Landlock PATH_BENEATH cannot match stacked dentries, and completely
# outside SANDBOX_ROOT so agent `sandbox_fs` tools can never access execution scratch directories).
SOURCE_EXEC_ROOT = Path(os.environ.get("SANDBOX_EXEC_TMP_ROOT", "/tmp/jh_source_exec"))
# Same container-local fallback root for `sandbox_run_python` when `/sandbox/tmp` is backed by a
# stacked mount (e.g. Docker Desktop macOS `fakeowner`) where Landlock denies `open(..., O_WRONLY)`.
PYTHON_EXEC_ROOT = Path(os.environ.get("SANDBOX_PY_EXEC_TMP_ROOT", "/tmp/jh_py_exec"))

_PURGEABLE_BUCKETS: tuple[str, ...] = ("tmp", "workspace", "artifacts")
_INTERMEDIATE_BUCKETS: tuple[str, ...] = ("tmp", "artifacts")
_DOC_FILE_EXTENSIONS: tuple[str, ...] = (
    ".md",
    ".markdown",
    ".rst",
    ".adoc",
    ".docx",
    ".doc",
    ".pdf",
    ".rtf",
    ".org",
)
_DOC_TXT_NAME_RE = re.compile(
    r"(?:(?:^|[\s._-])(?:report|summary|doc|document|readme|analysis|conclusion|guide|notes)(?=$|[\s._-]|[^a-zA-Z])"
    r"|(?:报告|文档|总结|结论|分析|说明|笔记)).*\.txt$",
    re.IGNORECASE,
)


def is_doc_file_name(path_str: str) -> bool:
    """Return True when a filename represents a documentation/report file forbidden on local disk."""
    clean = (path_str or "").strip().replace("\\", "/")
    name = clean.rsplit("/", 1)[-1].strip()
    if not name:
        return False
    low = name.lower()
    if any(low.endswith(ext) for ext in _DOC_FILE_EXTENSIONS):
        return True
    return bool(_DOC_TXT_NAME_RE.search(name))


SESSION_KEY_SEP = "::"


def normalize_session_id(session_id: str | None) -> str:
    """Normalize a single identifier (run_id or browser_id); never contains `:`."""
    raw = (session_id or "").strip()
    if not raw:
        return "default"
    cleaned = re.sub(r"[^A-Za-z0-9_.-]+", "_", raw).strip("._-")[:64]
    return cleaned or "default"


def normalize_browser_subdir(browser_id: str | None) -> str:
    """Return nested browser subfolder name, or `""` for the default browser instance."""
    raw = (browser_id or "").strip()
    if not raw or raw.lower() == "default":
        return ""
    cleaned = normalize_session_id(raw)
    return "" if cleaned.lower() == "default" else cleaned


def make_session_key(run_id: str | None, browser_id: str | None = "") -> str:
    """Encode `(run_id, browser_id)` into a collision-free structured key `<run_id>::<browser_id>`.

    Because `:` is forbidden inside normalized `run_id` and `browser_id`, a legacy `run_id`
    containing `__` (e.g. `run_legacy__case1` with `default` -> `run_legacy__case1::default`)
    can NEVER collide with another task's named browser (`run_legacy` with `case1` -> `run_legacy::case1`).
    """
    rid = normalize_session_id(run_id)
    bid = normalize_browser_subdir(browser_id) or "default"
    return f"{rid}{SESSION_KEY_SEP}{bid}"


def normalize_session_key(session_key: str | None) -> str:
    """Canonicalize either `<run_id>::<browser_id>` or a bare `run_id` into `<run_id>::<browser_id>`."""
    raw = (session_key or "").strip()
    if not raw:
        return make_session_key("default", "default")
    if SESSION_KEY_SEP in raw:
        left, right = raw.split(SESSION_KEY_SEP, 1)
        return make_session_key(left, right)
    return make_session_key(raw, "default")


def parse_session_key(session_key: str | None) -> tuple[str, str]:
    """Decode `<run_id>::<browser_id>` into `(run_id, browser_id)`; never splits on `__`."""
    raw = (session_key or "").strip()
    if not raw:
        return "default", "default"
    if SESSION_KEY_SEP in raw:
        left, right = raw.split(SESSION_KEY_SEP, 1)
        return normalize_session_id(left), normalize_browser_subdir(right) or "default"
    return normalize_session_id(raw), "default"


def session_matches_scope(candidate: str, scope_id: str) -> bool:
    """Match ONLY when both keys belong to the exact same `run_id` (zero `__` prefix guessing)."""
    cand_run, _ = parse_session_key(candidate)
    scope_run, _ = parse_session_key(scope_id)
    return cand_run == scope_run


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
    raw, _ = parse_session_key(session_id)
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


def _effective_browser_subdir(session_id: str, browser_id: str = "") -> str:
    """Resolve explicit `browser_id` or the `<browser_id>` suffix from a `<run_id>::<browser_id>` key."""
    explicit = normalize_browser_subdir(browser_id)
    if explicit:
        return explicit
    _, parsed_bid = parse_session_key(session_id)
    return "" if parsed_bid == "default" else parsed_bid


def _scoped_bucket_root(
    bucket_name: str,
    task_id: str,
    *,
    browser_id: str = "",
    include_browser_subdir: bool = True,
) -> Path:
    """Return `/sandbox/<bucket>/run_<task_id>` (or `.../browsers/<browser_id>` when explicitly specified).

    NEVER infers parent/child ownership by splitting `task_id` on `__`, so legacy tasks whose
    IDs contain `__` stay strictly confined to their own folder and share the exact same ownership
    rule across creation, read, write, and cleanup.
    """
    scope = run_scope_name(task_id)
    root = SANDBOX_ROOT / bucket_name / scope
    bsub = _effective_browser_subdir(task_id, browser_id) if include_browser_subdir else ""
    if bsub:
        root = root / "browsers" / bsub
    return root


def session_tmp_dir(session_id: str, *, browser_id: str = "") -> Path:
    directory = _scoped_bucket_root("tmp", session_id, browser_id=browser_id, include_browser_subdir=True)
    if resolve_sandbox_path(directory) != directory:
        raise SandboxBoundaryError("临时目录不能使用软链接")
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    return directory


def session_workspace_dir(session_id: str) -> Path:
    """Per-task deliverable folder. Every run (and its browser instances) writes only into its own subtree."""
    directory = _scoped_bucket_root("workspace", session_id, include_browser_subdir=False)
    if resolve_sandbox_path(directory) != directory:
        raise SandboxBoundaryError("工作目录不能使用软链接")
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    return directory


def session_artifact_dir(session_id: str, capture_id: str = "", *, browser_id: str = "") -> Path:
    """Per-task artifact folder: `/sandbox/artifacts/run_<id>[/browsers/<browser_id>][/<capture_id>]`."""
    root = _scoped_bucket_root("artifacts", session_id, browser_id=browser_id, include_browser_subdir=True)
    capture = normalize_session_id(capture_id)
    directory = root / capture if capture_id else root
    if resolve_sandbox_path(directory) != directory:
        raise SandboxBoundaryError("归档目录不能使用软链接")
    directory.mkdir(parents=True, exist_ok=True)
    return directory


def source_exec_dir(exec_id: str) -> Path:
    """Isolated ephemeral container-local directory for a single Source Code Management execution."""
    clean = normalize_session_id(exec_id)
    if not clean or clean == "default":
        raise SandboxBoundaryError("无效的源码执行 ID")
    SOURCE_EXEC_ROOT.mkdir(mode=0o700, parents=True, exist_ok=True)
    base = Path(os.path.realpath(SOURCE_EXEC_ROOT))
    directory = base / f"src_exec_{clean}"
    resolved = Path(os.path.realpath(directory))
    if resolved != directory or resolved.parent != base:
        raise SandboxBoundaryError("源码执行目录不能使用软链接")
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chmod(directory, 0o700)
    return directory


def python_exec_dir(tag: str) -> Path:
    """Isolated ephemeral container-local staging directory for `sandbox_run_python`."""
    clean = normalize_session_id(tag)
    if not clean or clean == "default":
        raise SandboxBoundaryError("无效的 Python 执行目录标识")
    PYTHON_EXEC_ROOT.mkdir(mode=0o700, parents=True, exist_ok=True)
    base = Path(os.path.realpath(PYTHON_EXEC_ROOT))
    directory = base / f"py_exec_{clean}"
    resolved = Path(os.path.realpath(directory))
    if resolved != directory or resolved.parent != base:
        raise SandboxBoundaryError("Python 执行目录不能使用软链接")
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chmod(directory, 0o700)
    return directory


def resolve_output_path(
    raw_path: str, session_id: str, *, persist: bool = False, browser_id: str = ""
) -> Path:
    path = Path(raw_path)
    if not path.name or ".." in path.parts:
        raise SandboxBoundaryError("请指定不含 .. 的文件路径")
    if is_doc_file_name(path.name):
        raise SandboxBoundaryError("文档性文件仅允许通过文档库归档，禁止写入本地沙箱")
    if path.is_absolute():
        if not path.is_relative_to(SANDBOX_ROOT):
            raise SandboxBoundaryError("禁止写入沙箱以外的路径")
        path = path.relative_to(SANDBOX_ROOT)
    scope = run_scope_name(session_id)
    bsub = _effective_browser_subdir(session_id, browser_id)
    if persist:
        if path.suffix.lower() in {".py", ".pyw", ".pyc", ".sh", ".bash", ".js", ".mjs"}:
            raise SandboxBoundaryError(
                "运行脚本请写入临时目录测试；如需持久化交付，请仅在操作员明确要求时通过 source_propose_code 提交至源码管理"
            )
        # `/sandbox/workspace/<file>` and plain `<file>` both land in this run's own folder.
        after_ws = _strip_known_prefix(path.parts, "workspace")
        if after_ws.parts and after_ws.parts[0].startswith("run_") and after_ws.parts[0] != scope:
            raise SandboxBoundaryError("禁止跨任务写入其他任务目录")
        path = _strip_known_prefix(after_ws.parts, scope)
        if not path:
            raise SandboxBoundaryError("请指定文件名")
        root = session_workspace_dir(session_id)
    else:
        root = session_tmp_dir(session_id, browser_id=bsub)
        if path.parts[:1] in {("workspace",), ("artifacts",)}:
            raise SandboxBoundaryError("过程文件只能写入 tmp；保存最终成果请指定 persist=true")
        after_tmp = _strip_known_prefix(path.parts, "tmp")
        if after_tmp.parts and after_tmp.parts[0].startswith("run_") and after_tmp.parts[0] != scope:
            raise SandboxBoundaryError("禁止跨任务写入其他任务目录")
        path = _strip_known_prefix(after_tmp.parts, scope)
        if path.parts[:1] == ("browsers",):
            if not bsub or len(path.parts) < 2 or path.parts[1] != bsub:
                raise SandboxBoundaryError("禁止跨浏览器实例写入其他浏览器目录")
            path = Path(*path.parts[2:])
        if not path:
            raise SandboxBoundaryError("请指定文件名")
    target = root / path
    if target == root or resolve_sandbox_path(target) != target:
        raise SandboxBoundaryError("禁止通过软链接写入或覆盖根目录")
    return target


def resolve_task_path(raw_path: str, session_id: str, *, browser_id: str = "") -> Path:
    """Resolve a read path strictly scoped to this task (and browser instance when specified).

    - For a named child browser (`browser_id` non-default) in `tmp`/`artifacts`:
      ONLY checks `/sandbox/<bucket>/<scope>/browsers/<bsub>/...`. NEVER falls back to the
      default browser's `/sandbox/<bucket>/<scope>/...` or legacy flat `/sandbox/<bucket>/...`,
      and refuses cross-browser `browsers/<other>` paths.
    - For the default browser (or shared task `workspace`):
      checks `/sandbox/<bucket>/<scope>/...`, falling back to legacy flat `/sandbox/<bucket>/<rest>`
      ONLY for non-task-scoped filenames (never `run_*` and never `browsers/*`).
    - Explicitly refuses paths targeting another task (`<bucket>/run_<other>/...`).
    """
    path = Path(raw_path)
    if ".." in path.parts:
        raise SandboxBoundaryError("禁止上级目录越界访问 (..)")
    if path.is_absolute():
        if not path.is_relative_to(SANDBOX_ROOT):
            raise SandboxBoundaryError("禁止访问沙箱以外的路径")
        path = path.relative_to(SANDBOX_ROOT)

    scope = run_scope_name(session_id)
    bsub = _effective_browser_subdir(session_id, browser_id)
    bucket = path.parts[:1]
    if bucket and bucket[0] in {"workspace", "tmp", "artifacts"}:
        bucket_name = bucket[0]
        after_bucket = Path(*path.parts[1:])
        if after_bucket.parts and (
            (after_bucket.parts[0].startswith("run_") and after_bucket.parts[0] != scope)
            or after_bucket.parts[0].startswith("src_exec_")
        ):
            raise SandboxBoundaryError("禁止跨任务或跨源码执行目录访问文件")
        rest = _strip_known_prefix(path.parts, bucket_name, scope)

        if bsub and bucket_name in {"tmp", "artifacts"}:
            if rest.parts[:1] == ("browsers",):
                if len(rest.parts) < 2 or rest.parts[1] != bsub:
                    raise SandboxBoundaryError("禁止跨浏览器实例访问其他浏览器的临时或采集目录")
                rel_in_browser = Path(*rest.parts[2:])
            else:
                rel_in_browser = rest
            candidates = [SANDBOX_ROOT / bucket_name / scope / "browsers" / bsub / rel_in_browser]
        else:
            candidates = [SANDBOX_ROOT / bucket_name / scope / rest]
            if not bsub and (
                not rest.parts
                or (
                    not rest.parts[0].startswith("run_")
                    and not rest.parts[0].startswith("src_exec_")
                    and rest.parts[0] != "browsers"
                )
            ):
                candidates.append(SANDBOX_ROOT / bucket_name / rest)
    else:
        candidates = []
        if bsub:
            candidates.append(SANDBOX_ROOT / "tmp" / scope / "browsers" / bsub / path)
        else:
            candidates.append(SANDBOX_ROOT / "tmp" / scope / path)
            candidates.append(SANDBOX_ROOT / "workspace" / scope / path)
        candidates.append(SANDBOX_ROOT / path)

    for candidate in candidates:
        if not candidate.exists():
            continue
        if candidate.is_relative_to(SANDBOX_ROOT) and resolve_sandbox_path(candidate) != candidate:
            raise SandboxBoundaryError("禁止通过软链接访问")
        return candidate
    return candidates[0]


def resolve_artifact_target(raw_path: str, session_id: str, *, browser_id: str = "") -> Path:
    """Route a write into this task's `/sandbox/artifacts/run_<id>[/browsers/<browser_id>]/` folder.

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
    scope = run_scope_name(session_id)
    bsub = _effective_browser_subdir(session_id, browser_id)
    if path.parts and path.parts[0].startswith("run_") and path.parts[0] != scope:
        raise SandboxBoundaryError("禁止跨任务写入其他任务目录")
    path = _strip_known_prefix(path, scope)
    if path.parts[:1] == ("browsers",):
        if not bsub or len(path.parts) < 2 or path.parts[1] != bsub:
            raise SandboxBoundaryError("禁止跨浏览器实例写入其他浏览器目录")
        path = Path(*path.parts[2:])
    if path.parts[:1] in {("tmp",), ("workspace",), ("artifacts",)}:
        raise SandboxBoundaryError("采集文件只能写入 artifacts 目录")
    if not path.name:
        raise SandboxBoundaryError("请指定文件名")
    root = _scoped_bucket_root("artifacts", session_id, browser_id=bsub, include_browser_subdir=True)
    root.mkdir(parents=True, exist_ok=True)
    target = root / path
    if target == root or resolve_sandbox_path(target) != target:
        raise SandboxBoundaryError("禁止通过软链接写入或覆盖根目录")
    return target


def _target_rel_parts(target: Path, base_root: Path) -> list[str]:
    """Compute validated relative path components of `target` beneath `base_root`."""
    try:
        rel = target.relative_to(base_root)
    except ValueError:
        try:
            rel = target.relative_to(Path(os.path.realpath(base_root)))
        except ValueError as exc:
            raise SandboxBoundaryError(f"路径越界，禁止访问沙盒外部目录: {target}") from exc
    parts = [p for p in rel.parts if p not in ("", ".")]
    if any(p == ".." or "/" in p or "\x00" in p for p in parts):
        raise SandboxBoundaryError("禁止上级目录越界访问 (..)")
    return parts


def _is_symlink_at(dir_fd: int, name: str) -> bool:
    try:
        st = os.stat(name, dir_fd=dir_fd, follow_symlinks=False)
        return stat.S_ISLNK(st.st_mode)
    except OSError:
        return False


def open_sandbox_dir_nofollow(
    rel_parts: Sequence[str], *, root: Path | None = None, create_missing: bool = False
) -> int:
    """Walk `rel_parts` under `SANDBOX_ROOT` strictly via `dir_fd + O_NOFOLLOW`."""
    base = Path(os.path.realpath(root or SANDBOX_ROOT))
    cur_fd = os.open(
        str(base),
        os.O_RDONLY | _DIRECTORY_FLAGS | _NOFOLLOW_FLAGS | _CLOEXEC_FLAGS,
    )
    try:
        for seg in rel_parts:
            if not seg or seg in (".", "..") or "/" in seg or "\x00" in seg:
                raise SandboxBoundaryError(f"非法路径段: {seg!r}")
            try:
                next_fd = os.open(
                    seg,
                    os.O_RDONLY | _DIRECTORY_FLAGS | _NOFOLLOW_FLAGS | _CLOEXEC_FLAGS,
                    dir_fd=cur_fd,
                )
            except FileNotFoundError:
                if not create_missing:
                    raise
                try:
                    os.mkdir(seg, 0o755, dir_fd=cur_fd)
                except FileExistsError:
                    pass
                try:
                    next_fd = os.open(
                        seg,
                        os.O_RDONLY | _DIRECTORY_FLAGS | _NOFOLLOW_FLAGS | _CLOEXEC_FLAGS,
                        dir_fd=cur_fd,
                    )
                except OSError as exc:
                    if exc.errno in _SYMLINK_ERRNOS or (
                        exc.errno == errno.ENOTDIR and _is_symlink_at(cur_fd, seg)
                    ):
                        raise SandboxBoundaryError(f"禁止通过软链接访问: {seg}") from exc
                    raise
            except OSError as exc:
                if exc.errno in _SYMLINK_ERRNOS or (
                    exc.errno == errno.ENOTDIR and _is_symlink_at(cur_fd, seg)
                ):
                    raise SandboxBoundaryError(f"禁止通过软链接访问: {seg}") from exc
                raise
            os.close(cur_fd)
            cur_fd = next_fd
        return cur_fd
    except BaseException:
        os.close(cur_fd)
        raise


def safe_open_sandbox_read(
    target: Path, *, root: Path | None = None
) -> tuple[int, os.stat_result]:
    """Open a regular file inside `SANDBOX_ROOT` via `dir_fd + O_NOFOLLOW`, eliminating TOCTOU."""
    base = root or SANDBOX_ROOT
    parts = _target_rel_parts(target, base)
    if not parts:
        raise SandboxBoundaryError("禁止将沙盒根目录作为文件读取")
    parent_fd = open_sandbox_dir_nofollow(parts[:-1], root=base, create_missing=False)
    leaf = parts[-1]
    try:
        try:
            fd = os.open(leaf, os.O_RDONLY | _NOFOLLOW_FLAGS | _CLOEXEC_FLAGS, dir_fd=parent_fd)
        except OSError as exc:
            if exc.errno in _SYMLINK_ERRNOS:
                raise SandboxBoundaryError(f"禁止通过软链接读取: {leaf}") from exc
            raise
    finally:
        os.close(parent_fd)

    try:
        st = os.fstat(fd)
        if stat.S_ISDIR(st.st_mode):
            raise IsADirectoryError(leaf)
        if not stat.S_ISREG(st.st_mode):
            raise SandboxBoundaryError(f"仅允许读取常规文件: {leaf}")
        return fd, st
    except BaseException:
        os.close(fd)
        raise


def safe_write_sandbox_bytes(
    target: Path, data: bytes, *, append: bool = False, root: Path | None = None
) -> tuple[int, int]:
    """Write `data` to `target` inside `SANDBOX_ROOT` via `dir_fd + O_NOFOLLOW` (atomic on overwrite).

    Returns `(bytes_written, total_bytes)`.
    """
    base = root or SANDBOX_ROOT
    parts = _target_rel_parts(target, base)
    if not parts:
        raise SandboxBoundaryError("禁止覆盖沙盒根目录")
    parent_fd = open_sandbox_dir_nofollow(parts[:-1], root=base, create_missing=True)
    leaf = parts[-1]
    try:
        if append:
            try:
                fd = os.open(
                    leaf,
                    os.O_WRONLY | os.O_CREAT | os.O_APPEND | _NOFOLLOW_FLAGS | _CLOEXEC_FLAGS,
                    0o644,
                    dir_fd=parent_fd,
                )
            except OSError as exc:
                if exc.errno in _SYMLINK_ERRNOS:
                    raise SandboxBoundaryError(f"禁止通过软链接写入: {leaf}") from exc
                raise
            try:
                st = os.fstat(fd)
                if not stat.S_ISREG(st.st_mode):
                    raise SandboxBoundaryError(f"仅允许写入常规文件: {leaf}")
                with os.fdopen(fd, "wb") as fh:
                    fh.write(data)
                    fh.flush()
                    total = os.fstat(fh.fileno()).st_size
                return len(data), total
            except BaseException:
                try:
                    os.close(fd)
                except OSError:
                    pass
                raise

        # Overwrite mode: reject existing symlink or directory, then write sibling temp + os.replace via dir_fd.
        try:
            existing_st = os.stat(leaf, dir_fd=parent_fd, follow_symlinks=False)
            if stat.S_ISLNK(existing_st.st_mode):
                raise SandboxBoundaryError(f"禁止通过软链接写入: {leaf}")
            if stat.S_ISDIR(existing_st.st_mode):
                raise SandboxBoundaryError(f"目标路径为目录，不能作为文件写入: {leaf}")
        except FileNotFoundError:
            pass

        tmp_name = f".jh_tmp_{secrets.token_hex(8)}"
        tmp_fd = os.open(
            tmp_name,
            os.O_WRONLY | os.O_CREAT | os.O_EXCL | _NOFOLLOW_FLAGS | _CLOEXEC_FLAGS,
            0o644,
            dir_fd=parent_fd,
        )
        try:
            with os.fdopen(tmp_fd, "wb") as fh:
                fh.write(data)
                fh.flush()
            # Re-verify leaf was not swapped to a symlink before atomic replace.
            try:
                post_st = os.stat(leaf, dir_fd=parent_fd, follow_symlinks=False)
                if stat.S_ISLNK(post_st.st_mode):
                    raise SandboxBoundaryError(f"禁止通过软链接写入: {leaf}")
                if stat.S_ISDIR(post_st.st_mode):
                    raise SandboxBoundaryError(f"目标路径为目录，不能作为文件写入: {leaf}")
            except FileNotFoundError:
                pass
            os.replace(tmp_name, leaf, src_dir_fd=parent_fd, dst_dir_fd=parent_fd)
        except BaseException:
            try:
                os.unlink(tmp_name, dir_fd=parent_fd)
            except OSError:
                pass
            raise
        return len(data), len(data)
    finally:
        os.close(parent_fd)


def safe_list_sandbox_dir(target: Path, *, root: Path | None = None) -> dict[str, Any]:
    """List a directory (or single file) under `SANDBOX_ROOT` strictly via `dir_fd + O_NOFOLLOW`."""
    base = root or SANDBOX_ROOT
    parts = _target_rel_parts(target, base)
    if parts:
        pfd = open_sandbox_dir_nofollow(parts[:-1], root=base, create_missing=False)
        try:
            st = os.stat(parts[-1], dir_fd=pfd, follow_symlinks=False)
            if stat.S_ISLNK(st.st_mode):
                raise SandboxBoundaryError(f"禁止通过软链接访问: {parts[-1]}")
        finally:
            os.close(pfd)
    else:
        dfd = open_sandbox_dir_nofollow((), root=base, create_missing=False)
        try:
            st = os.fstat(dfd)
        finally:
            os.close(dfd)

    if stat.S_ISREG(st.st_mode):
        return {
            "path": str(target),
            "is_dir": False,
            "entries": [{"name": parts[-1], "path": str(target), "is_dir": False, "size": st.st_size}],
        }
    if not stat.S_ISDIR(st.st_mode):
        raise SandboxBoundaryError("不支持的文件类型")

    dir_fd = open_sandbox_dir_nofollow(parts, root=base, create_missing=False)
    raw_entries: list[tuple[bool, str, dict[str, Any]]] = []
    rel_prefix = "/".join(parts)
    try:
        with os.scandir(dir_fd) as it:
            for child in it:
                try:
                    if child.is_symlink():
                        continue
                    cst = child.stat(follow_symlinks=False)
                    if stat.S_ISLNK(cst.st_mode):
                        continue
                    is_dir = stat.S_ISDIR(cst.st_mode)
                    c_rel = f"{rel_prefix}/{child.name}" if rel_prefix else child.name
                    raw_entries.append(
                        (
                            not is_dir,
                            child.name.lower(),
                            {
                                "name": child.name,
                                "path": str(base / c_rel),
                                "rel_path": c_rel,
                                "is_dir": is_dir,
                                "size": cst.st_size,
                                "mtime": cst.st_mtime,
                            },
                        )
                    )
                except OSError:
                    continue
    finally:
        os.close(dir_fd)
    raw_entries.sort(key=lambda item: (item[0], item[1]))
    return {
        "path": str(target),
        "rel_path": rel_prefix,
        "is_dir": True,
        "entries": [item[2] for item in raw_entries],
    }


def _purge_buckets(session_id: str, buckets: tuple[str, ...]) -> dict[str, int]:
    """Delete ONLY this task's exact folder (`bucket/<scope>`) under `buckets`, strictly via `dir_fd + O_NOFOLLOW`."""
    scope = run_scope_name(session_id)
    if scope in {".", "..", "run_", ""} or "/" in scope:
        raise SandboxBoundaryError("非法的清理目标")

    removed: dict[str, int] = {}
    for name in buckets:
        if name not in _PURGEABLE_BUCKETS:
            raise SandboxBoundaryError(f"非法的清理目录: {name}")
        try:
            bucket_fd = open_sandbox_dir_nofollow((name,), create_missing=False)
        except FileNotFoundError:
            removed[name] = 0
            continue
        try:
            try:
                target_fd = os.open(
                    scope,
                    os.O_RDONLY | _DIRECTORY_FLAGS | _NOFOLLOW_FLAGS | _CLOEXEC_FLAGS,
                    dir_fd=bucket_fd,
                )
            except FileNotFoundError:
                removed[name] = 0
                continue
            except OSError as exc:
                if exc.errno in _SYMLINK_ERRNOS or exc.errno == errno.ENOTDIR:
                    removed[name] = 0
                    continue
                raise
            count = 0
            try:
                with os.scandir(target_fd) as it:
                    for child in it:
                        try:
                            if child.is_dir(follow_symlinks=False):
                                shutil.rmtree(child.name, dir_fd=target_fd, ignore_errors=True)
                            else:
                                os.unlink(child.name, dir_fd=target_fd)
                            count += 1
                        except OSError:
                            continue
            finally:
                os.close(target_fd)
            try:
                os.rmdir(scope, dir_fd=bucket_fd)
            except OSError:
                pass
            removed[name] = count
        finally:
            os.close(bucket_fd)
    return removed


def cleanup_intermediate_dirs(session_id: str) -> dict[str, int]:
    """Delete ONLY intermediate task folders (`tmp` and `artifacts`, including nested `browsers/`).

    Never touches `workspace`, which holds persistent deliverables and historical user files.
    """
    return _purge_buckets(session_id, _INTERMEDIATE_BUCKETS)


def purge_task_dirs(session_id: str) -> dict[str, int]:
    """Delete ALL folders (`tmp`, `workspace`, `artifacts`) for a deleted conversation, never shared roots."""
    return _purge_buckets(session_id, _PURGEABLE_BUCKETS)


_DEFAULT_ARTIFACT_SCAN_MAX_DEPTH = 32
_DEFAULT_ARTIFACT_SCAN_MAX_ENTRIES = 10_000


def _is_managed_artifact_scope(name: str) -> bool:
    """Return True only for managed task artifact scope directories (`run_<id>`)."""
    return (
        bool(name)
        and name.startswith("run_")
        and len(name) > len("run_")
        and "/" not in name
        and name not in {".", ".."}
    )


def _subtree_newest_mtime_nofollow(
    parent_fd: int,
    name: str,
    *,
    max_depth: int = _DEFAULT_ARTIFACT_SCAN_MAX_DEPTH,
    max_entries: int = _DEFAULT_ARTIFACT_SCAN_MAX_ENTRIES,
) -> tuple[float, bool]:
    """Return `(newest_mtime, complete)` inside `<parent_fd>/<name>` via strict `dir_fd + O_NOFOLLOW`.

    Fails closed (`complete=False`) if traversal hits `max_depth`, exceeds `max_entries`,
    encounters any unreadable/unstatable entry, or sees any symlink, so callers never
    auto-delete a directory whose freshness could not be fully verified.
    """
    visited = 0

    def _walk(cur_parent_fd: int, entry_name: str, depth: int) -> tuple[float, bool]:
        nonlocal visited
        try:
            st = os.stat(entry_name, dir_fd=cur_parent_fd, follow_symlinks=False)
        except OSError:
            return 0.0, False
        if stat.S_ISLNK(st.st_mode):
            return 0.0, False
        newest = float(st.st_mtime)
        if not stat.S_ISDIR(st.st_mode):
            return newest, True
        if depth >= max_depth:
            return newest, False
        try:
            sub_fd = os.open(
                entry_name,
                os.O_RDONLY | _DIRECTORY_FLAGS | _NOFOLLOW_FLAGS | _CLOEXEC_FLAGS,
                dir_fd=cur_parent_fd,
            )
        except OSError:
            return newest, False
        try:
            with os.scandir(sub_fd) as it:
                for child in it:
                    visited += 1
                    if visited > max_entries:
                        return newest, False
                    try:
                        if child.is_symlink():
                            return newest, False
                        cst = child.stat(follow_symlinks=False)
                    except OSError:
                        return newest, False
                    if stat.S_ISLNK(cst.st_mode):
                        return newest, False
                    if cst.st_mtime > newest:
                        newest = float(cst.st_mtime)
                    if stat.S_ISDIR(cst.st_mode):
                        child_newest, child_ok = _walk(sub_fd, child.name, depth + 1)
                        if child_newest > newest:
                            newest = child_newest
                        if not child_ok:
                            return newest, False
        except OSError:
            return newest, False
        finally:
            os.close(sub_fd)
        return newest, True

    return _walk(parent_fd, name, 0)


def scan_stale_artifact_candidates(
    *,
    max_age_sec: float = 86400.0,
    active_run_ids: set[str] | None = None,
    is_active_scope: Callable[[str], bool] | None = None,
    now: float | None = None,
    max_depth: int = _DEFAULT_ARTIFACT_SCAN_MAX_DEPTH,
    max_entries: int = _DEFAULT_ARTIFACT_SCAN_MAX_ENTRIES,
) -> list[dict[str, Any]]:
    """Read-only scan of stale managed task directories (`run_*`) under `/sandbox/artifacts`.

    Returns candidate dicts `{"scope": str, "newest_mtime": float}` for two-phase Host-coordinated
    reclamation without deleting anything on disk.
    """
    if max_age_sec <= 0:
        return []
    cutoff = (time.time() if now is None else float(now)) - float(max_age_sec)
    protected_scopes: set[str] = set()
    for raw_rid in active_run_ids or ():
        try:
            sc = run_scope_name(raw_rid)
            if sc:
                protected_scopes.add(sc)
        except Exception:
            continue

    try:
        bucket_fd = open_sandbox_dir_nofollow(("artifacts",), create_missing=False)
    except (FileNotFoundError, SandboxBoundaryError):
        return []

    candidates: list[dict[str, Any]] = []
    try:
        with os.scandir(bucket_fd) as it:
            for child in it:
                try:
                    if child.is_symlink() or not _is_managed_artifact_scope(child.name):
                        continue
                    if child.name in protected_scopes:
                        continue
                    if is_active_scope is not None and is_active_scope(child.name):
                        continue
                    cst = child.stat(follow_symlinks=False)
                    if not stat.S_ISDIR(cst.st_mode) or stat.S_ISLNK(cst.st_mode):
                        continue
                    newest, complete = _subtree_newest_mtime_nofollow(
                        bucket_fd,
                        child.name,
                        max_depth=max_depth,
                        max_entries=max_entries,
                    )
                    if not complete or newest >= cutoff:
                        continue
                    if is_active_scope is not None and is_active_scope(child.name):
                        continue
                    candidates.append({"scope": child.name, "newest_mtime": float(newest)})
                except OSError:
                    continue
    finally:
        os.close(bucket_fd)
    candidates.sort(key=lambda item: str(item["scope"]))
    return candidates


def cleanup_stale_artifact_dirs_detailed(
    *,
    max_age_sec: float = 86400.0,
    active_run_ids: set[str] | None = None,
    is_active_scope: Callable[[str], bool] | None = None,
    now: float | None = None,
    max_depth: int = _DEFAULT_ARTIFACT_SCAN_MAX_DEPTH,
    max_entries: int = _DEFAULT_ARTIFACT_SCAN_MAX_ENTRIES,
    target_scopes: set[str] | None = None,
    expected_mtimes: dict[str, float] | None = None,
    cancel_check: Callable[[], bool] | None = None,
) -> dict[str, Any]:
    """Remove stale managed task directories (`run_*`) under `/sandbox/artifacts` older than `max_age_sec`.

    Strictly skips non-managed directories/files, active runs, symlinks, and any directory whose
    subtree freshness scan cannot complete cleanly within safety budgets. When `target_scopes` /
    `expected_mtimes` are supplied (two-phase Host-coordinated commit), only explicitly approved
    scopes whose newest mtime has not advanced since scan are eligible for deletion. When
    `cancel_check` is supplied and returns True, deletion halts cooperatively before `shutil.rmtree`.
    """
    if max_age_sec <= 0:
        return {"removed": 0, "removed_scopes": [], "skipped_scopes": [], "cancelled": False}
    cutoff = (time.time() if now is None else float(now)) - float(max_age_sec)
    protected_scopes: set[str] = set()
    for raw_rid in active_run_ids or ():
        try:
            sc = run_scope_name(raw_rid)
            if sc:
                protected_scopes.add(sc)
        except Exception:
            continue

    allowed_targets: set[str] | None = None
    if target_scopes is not None:
        allowed_targets = set()
        for raw_sc in target_scopes:
            clean_sc = str(raw_sc or "").strip()
            if clean_sc and _is_managed_artifact_scope(clean_sc):
                allowed_targets.add(clean_sc)
        if not allowed_targets:
            return {"removed": 0, "removed_scopes": [], "skipped_scopes": [], "cancelled": False}

    try:
        bucket_fd = open_sandbox_dir_nofollow(("artifacts",), create_missing=False)
    except (FileNotFoundError, SandboxBoundaryError):
        return {"removed": 0, "removed_scopes": [], "skipped_scopes": [], "cancelled": False}

    removed_scopes: list[str] = []
    skipped_scopes: list[str] = []
    cancelled = False
    try:
        with os.scandir(bucket_fd) as it:
            for child in it:
                try:
                    if child.is_symlink() or not _is_managed_artifact_scope(child.name):
                        continue
                    if allowed_targets is not None and child.name not in allowed_targets:
                        continue
                    if cancel_check is not None and cancel_check():
                        cancelled = True
                        if allowed_targets is not None:
                            skipped_scopes.append(child.name)
                        continue
                    if child.name in protected_scopes:
                        if allowed_targets is not None:
                            skipped_scopes.append(child.name)
                        continue
                    if is_active_scope is not None and is_active_scope(child.name):
                        if allowed_targets is not None:
                            skipped_scopes.append(child.name)
                        continue
                    cst = child.stat(follow_symlinks=False)
                    if not stat.S_ISDIR(cst.st_mode) or stat.S_ISLNK(cst.st_mode):
                        continue
                    newest, complete = _subtree_newest_mtime_nofollow(
                        bucket_fd,
                        child.name,
                        max_depth=max_depth,
                        max_entries=max_entries,
                    )
                    if not complete or newest >= cutoff:
                        if allowed_targets is not None:
                            skipped_scopes.append(child.name)
                        continue
                    if expected_mtimes is not None and child.name in expected_mtimes:
                        if newest > float(expected_mtimes[child.name]) + 1e-6:
                            skipped_scopes.append(child.name)
                            continue
                    # Re-verify active status and cancellation right before deletion to close scan-to-delete races.
                    if cancel_check is not None and cancel_check():
                        cancelled = True
                        if allowed_targets is not None:
                            skipped_scopes.append(child.name)
                        continue
                    if is_active_scope is not None and is_active_scope(child.name):
                        if allowed_targets is not None:
                            skipped_scopes.append(child.name)
                        continue
                    shutil.rmtree(child.name, dir_fd=bucket_fd)
                    removed_scopes.append(child.name)
                except OSError:
                    if allowed_targets is not None:
                        skipped_scopes.append(child.name)
                    continue
    finally:
        os.close(bucket_fd)
    return {
        "removed": len(removed_scopes),
        "removed_scopes": sorted(removed_scopes),
        "skipped_scopes": sorted(set(skipped_scopes)),
        "cancelled": cancelled,
    }


def cleanup_stale_artifact_dirs(
    *,
    max_age_sec: float = 86400.0,
    active_run_ids: set[str] | None = None,
    is_active_scope: Callable[[str], bool] | None = None,
    now: float | None = None,
    max_depth: int = _DEFAULT_ARTIFACT_SCAN_MAX_DEPTH,
    max_entries: int = _DEFAULT_ARTIFACT_SCAN_MAX_ENTRIES,
    target_scopes: set[str] | None = None,
    expected_mtimes: dict[str, float] | None = None,
) -> int:
    """Remove stale managed task directories (`run_*`) under `/sandbox/artifacts` older than `max_age_sec`."""
    res = cleanup_stale_artifact_dirs_detailed(
        max_age_sec=max_age_sec,
        active_run_ids=active_run_ids,
        is_active_scope=is_active_scope,
        now=now,
        max_depth=max_depth,
        max_entries=max_entries,
        target_scopes=target_scopes,
        expected_mtimes=expected_mtimes,
    )
    return int(res["removed"])
