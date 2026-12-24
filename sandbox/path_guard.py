"""Strict filesystem confinement guard for the Sandbox container."""

from __future__ import annotations

import os
import re
import shutil
from pathlib import Path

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


def _purge_buckets(session_id: str, buckets: tuple[str, ...]) -> dict[str, int]:
    """Delete ONLY this task's exact folder (`bucket/<scope>`) under `buckets`, never siblings or shared roots.

    Multi-browser sessions live under `bucket/<scope>/browsers/<browser_id>`, so deleting the
    exact task directory cleans all browser instances belonging to this task without ever using
    sibling name-prefix matching.
    """
    scope = run_scope_name(session_id)
    if scope in {".", "..", "run_", ""} or "/" in scope:
        raise SandboxBoundaryError("非法的清理目标")

    removed: dict[str, int] = {}
    for name in buckets:
        if name not in _PURGEABLE_BUCKETS:
            raise SandboxBoundaryError(f"非法的清理目录: {name}")
        bucket = SANDBOX_ROOT / name
        target = bucket / scope
        # The bucket itself must stay inside the sandbox and `target` must be its exact direct child,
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


def cleanup_intermediate_dirs(session_id: str) -> dict[str, int]:
    """Delete ONLY intermediate task folders (`tmp` and `artifacts`, including nested `browsers/`).

    Never touches `workspace`, which holds persistent deliverables and historical user files.
    """
    return _purge_buckets(session_id, _INTERMEDIATE_BUCKETS)


def purge_task_dirs(session_id: str) -> dict[str, int]:
    """Delete ALL folders (`tmp`, `workspace`, `artifacts`) for a deleted conversation, never shared roots."""
    return _purge_buckets(session_id, _PURGEABLE_BUCKETS)
