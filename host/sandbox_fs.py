"""Race-resistant (dir_fd + O_NOFOLLOW) Host-side sandbox filesystem helpers.

Every traversal walks segment-by-segment from an anchored real `sandbox_root`
using `O_RDONLY | O_DIRECTORY | O_NOFOLLOW` so symlinks swapped concurrently
inside the sandbox cannot escape into the host filesystem (eliminating TOCTOU).
"""

from __future__ import annotations

import errno
import os
import re
import shutil
import stat
from pathlib import Path
from typing import Any, Sequence

_SAFE_RUN_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,119}$")
_SKIP_SOURCE_DIRS = frozenset({".git", "__pycache__", "node_modules", ".venv"})


class SandboxPathError(ValueError):
    """Raised when a path escapes the sandbox root or traverses a symlink."""


_NOFOLLOW_FLAGS = getattr(os, "O_NOFOLLOW", 0)
_DIRECTORY_FLAGS = getattr(os, "O_DIRECTORY", 0)
_CLOEXEC_FLAGS = getattr(os, "O_CLOEXEC", 0)
_SYMLINK_ERRNOS = {errno.ELOOP}
if hasattr(errno, "EMLINK"):
    _SYMLINK_ERRNOS.add(errno.EMLINK)


def parse_sandbox_rel_parts(raw_path: str, *, allow_root: bool = True) -> list[str]:
    """Parse a `/sandbox/...` or relative path into safe single-segment parts."""
    raw = (raw_path or "").strip()
    if "\x00" in raw:
        raise SandboxPathError("路径包含非法空字节")
    if raw in ("", ".", "/", "/sandbox"):
        sub = ""
    elif raw.startswith("/sandbox/"):
        sub = raw[len("/sandbox/") :]
    elif raw.startswith("/"):
        raise SandboxPathError(f"禁止访问沙盒外部路径: {raw}")
    else:
        sub = raw

    parts: list[str] = []
    for seg in sub.split("/"):
        if seg in ("", "."):
            continue
        if seg == "..":
            raise SandboxPathError("禁止上级目录越界访问 (..)")
        parts.append(seg)

    if not allow_root and not parts:
        raise SandboxPathError("请选择具体文件而非根目录")
    return parts


def _is_symlink_at(dir_fd: int, name: str) -> bool:
    try:
        st = os.stat(name, dir_fd=dir_fd, follow_symlinks=False)
        return stat.S_ISLNK(st.st_mode)
    except OSError:
        return False


def open_sandbox_dir_fd(
    root: Path, rel_parts: Sequence[str], *, create_missing: bool = False
) -> int:
    """Walk `rel_parts` under `root` strictly via `dir_fd + O_NOFOLLOW` and return the final dir fd."""
    root_real = Path(os.path.realpath(root))
    cur_fd = os.open(
        str(root_real),
        os.O_RDONLY | _DIRECTORY_FLAGS | _NOFOLLOW_FLAGS | _CLOEXEC_FLAGS,
    )
    try:
        for seg in rel_parts:
            if not seg or seg in (".", "..") or "/" in seg or "\x00" in seg:
                raise SandboxPathError(f"非法路径段: {seg!r}")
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
                        raise SandboxPathError(f"禁止访问沙盒软链接: {seg}") from exc
                    raise
            except OSError as exc:
                if exc.errno in _SYMLINK_ERRNOS or (
                    exc.errno == errno.ENOTDIR and _is_symlink_at(cur_fd, seg)
                ):
                    raise SandboxPathError(f"禁止访问沙盒软链接: {seg}") from exc
                raise
            os.close(cur_fd)
            cur_fd = next_fd
        return cur_fd
    except BaseException:
        os.close(cur_fd)
        raise


def safe_open_read_fd(root: Path, rel_parts: Sequence[str]) -> tuple[int, os.stat_result]:
    """Open a regular file inside `root` strictly via `dir_fd + O_NOFOLLOW` and return `(fd, fstat)`."""
    if not rel_parts:
        raise SandboxPathError("请选择具体文件而非根目录")
    parent_fd = open_sandbox_dir_fd(root, rel_parts[:-1])
    leaf = rel_parts[-1]
    try:
        try:
            fd = os.open(leaf, os.O_RDONLY | _NOFOLLOW_FLAGS | _CLOEXEC_FLAGS, dir_fd=parent_fd)
        except OSError as exc:
            if exc.errno in _SYMLINK_ERRNOS:
                raise SandboxPathError(f"禁止访问沙盒软链接: {leaf}") from exc
            raise
    finally:
        os.close(parent_fd)

    try:
        st = os.fstat(fd)
        if stat.S_ISDIR(st.st_mode):
            raise IsADirectoryError(leaf)
        if not stat.S_ISREG(st.st_mode):
            raise SandboxPathError(f"仅允许读取常规文件: {leaf}")
        return fd, st
    except BaseException:
        os.close(fd)
        raise


def safe_stat_nofollow(root: Path, rel_parts: Sequence[str]) -> os.stat_result:
    """Stat a file or directory under `root` without following any symlink along the path."""
    if not rel_parts:
        dir_fd = open_sandbox_dir_fd(root, ())
        try:
            return os.fstat(dir_fd)
        finally:
            os.close(dir_fd)
    parent_fd = open_sandbox_dir_fd(root, rel_parts[:-1])
    leaf = rel_parts[-1]
    try:
        st = os.stat(leaf, dir_fd=parent_fd, follow_symlinks=False)
        if stat.S_ISLNK(st.st_mode):
            raise SandboxPathError(f"禁止访问沙盒软链接: {leaf}")
        return st
    finally:
        os.close(parent_fd)


def _dir_size_nofollow_ex(dir_fd: int, *, max_depth: int = 64) -> tuple[int, bool]:
    """Compute recursive directory size using lazy DFS (at most O(depth) open FDs), never following symlinks.

    Returns ``(total_bytes, truncated)`` where ``truncated`` is True if ``max_depth`` was exceeded
    or any subdirectory/entry could not be read.
    """
    total = 0
    truncated = False

    def _walk(cur_fd: int, depth: int) -> None:
        nonlocal total, truncated
        if depth > max_depth:
            truncated = True
            return
        subdirs: list[str] = []
        try:
            with os.scandir(cur_fd) as it:
                for entry in it:
                    try:
                        if entry.is_symlink():
                            continue
                        if entry.is_dir(follow_symlinks=False):
                            subdirs.append(entry.name)
                        elif entry.is_file(follow_symlinks=False):
                            total += entry.stat(follow_symlinks=False).st_size
                    except OSError:
                        truncated = True
                        continue
        except OSError:
            truncated = True
            return
        for dname in subdirs:
            try:
                child_fd = os.open(
                    dname,
                    os.O_RDONLY | _DIRECTORY_FLAGS | _NOFOLLOW_FLAGS | _CLOEXEC_FLAGS,
                    dir_fd=cur_fd,
                )
            except OSError:
                truncated = True
                continue
            try:
                _walk(child_fd, depth + 1)
            finally:
                try:
                    os.close(child_fd)
                except OSError:
                    pass

    _walk(dir_fd, 0)
    return total, truncated


def _dir_size_nofollow(dir_fd: int, *, max_depth: int = 64) -> int:
    """Compute recursive directory size using lazy DFS (at most O(depth) open FDs), never following symlinks."""
    total, _ = _dir_size_nofollow_ex(dir_fd, max_depth=max_depth)
    return total


def safe_list_sandbox(root: Path, rel_parts: Sequence[str]) -> dict[str, Any]:
    """List a sandbox directory (or stat a single regular file) strictly via `dir_fd + O_NOFOLLOW`."""
    rel_path = "/".join(rel_parts)
    st = safe_stat_nofollow(root, rel_parts)
    if stat.S_ISREG(st.st_mode):
        sb_path = f"/sandbox/{rel_path}"
        return {
            "path": sb_path,
            "rel_path": rel_path,
            "parent_rel_path": "/".join(rel_parts[:-1]),
            "is_dir": False,
            "entries": [
                {
                    "name": rel_parts[-1],
                    "path": sb_path,
                    "rel_path": rel_path,
                    "is_dir": False,
                    "size": st.st_size,
                    "mtime": st.st_mtime,
                }
            ],
        }
    if not stat.S_ISDIR(st.st_mode):
        raise SandboxPathError("不支持的文件类型")

    dir_fd = open_sandbox_dir_fd(root, rel_parts)
    raw_entries: list[tuple[bool, str, dict[str, Any]]] = []
    try:
        with os.scandir(dir_fd) as it:
            for child in it:
                name = child.name
                if name == ".DS_Store" or child.is_symlink():
                    continue
                try:
                    cst = child.stat(follow_symlinks=False)
                    if stat.S_ISLNK(cst.st_mode):
                        continue
                    is_dir = stat.S_ISDIR(cst.st_mode)
                    size_truncated = False
                    if is_dir:
                        try:
                            sub_fd = os.open(
                                name,
                                os.O_RDONLY | _DIRECTORY_FLAGS | _NOFOLLOW_FLAGS | _CLOEXEC_FLAGS,
                                dir_fd=dir_fd,
                            )
                        except OSError:
                            continue
                        try:
                            sz, size_truncated = _dir_size_nofollow_ex(sub_fd)
                        finally:
                            os.close(sub_fd)
                    else:
                        sz = cst.st_size
                    c_rel = f"{rel_path}/{name}" if rel_path else name
                    entry_info: dict[str, Any] = {
                        "name": name,
                        "path": f"/sandbox/{c_rel}",
                        "rel_path": c_rel,
                        "is_dir": is_dir,
                        "size": sz,
                        "mtime": cst.st_mtime,
                    }
                    if is_dir:
                        entry_info["size_complete"] = not size_truncated
                        entry_info["size_truncated"] = size_truncated
                    raw_entries.append((not is_dir, name.lower(), entry_info))
                except OSError:
                    continue
    finally:
        os.close(dir_fd)

    raw_entries.sort(key=lambda item: (item[0], item[1]))
    parent_rel = None if not rel_parts else "/".join(rel_parts[:-1])
    return {
        "path": f"/sandbox/{rel_path}" if rel_path else "/sandbox",
        "rel_path": rel_path,
        "parent_rel_path": parent_rel,
        "is_dir": True,
        "entries": [item[2] for item in raw_entries],
    }


def safe_delete_nofollow(root: Path, rel_parts: Sequence[str]) -> bool:
    """Delete a file, symlink itself, or directory under `root` strictly via `dir_fd + O_NOFOLLOW`.

    Returns `True` if a directory was removed, `False` for a file or symlink.
    """
    if not rel_parts:
        raise SandboxPathError("不允许删除沙盒根目录")
    parent_fd = open_sandbox_dir_fd(root, rel_parts[:-1])
    leaf = rel_parts[-1]
    try:
        st = os.stat(leaf, dir_fd=parent_fd, follow_symlinks=False)
        if stat.S_ISDIR(st.st_mode):
            shutil.rmtree(leaf, dir_fd=parent_fd)
            return True
        # Regular file or symlink itself: unlink removes only the link entry, never the target.
        os.unlink(leaf, dir_fd=parent_fd)
        return False
    finally:
        os.close(parent_fd)


def walk_zip_entries_nofollow(
    root: Path,
    entry_rel_parts: Sequence[str],
    arc_prefix: str,
    *,
    on_error: Any = None,
    max_depth: int = 64,
):
    """Yield `(arcname, fd, size)` for every regular file under `entry_rel_parts`, pinned via `O_NOFOLLOW`.

    Uses lazy depth-first traversal so at most O(depth) directory FDs are held open at once.
    Callers MUST close every yielded `fd` (e.g. via `os.fdopen(fd, "rb")`).
    If `on_error` is provided, unreadable directories/files are reported as `on_error(arcname, reason, 0)`.
    """
    if not entry_rel_parts:
        return

    def _report_err(rel_path: str, reason: str) -> None:
        if callable(on_error):
            label = f"{arc_prefix}/{rel_path}" if (arc_prefix and rel_path) else (arc_prefix or rel_path or entry_rel_parts[-1])
            on_error(label, reason, 0)

    try:
        st = safe_stat_nofollow(root, entry_rel_parts)
    except (FileNotFoundError, OSError, SandboxPathError) as exc:
        _report_err("", f"stat_error:{type(exc).__name__}")
        return

    if stat.S_ISREG(st.st_mode):
        try:
            fd, fst = safe_open_read_fd(root, entry_rel_parts)
        except (OSError, SandboxPathError) as exc:
            _report_err("", f"open_error:{type(exc).__name__}")
            return
        yield (arc_prefix or entry_rel_parts[-1]), fd, fst.st_size
        return

    if not stat.S_ISDIR(st.st_mode):
        return

    try:
        base_fd = open_sandbox_dir_fd(root, entry_rel_parts)
    except (OSError, SandboxPathError) as exc:
        _report_err("", f"open_dir_error:{type(exc).__name__}")
        return

    def _walk_dir(cur_fd: int, rel_prefix: str, depth: int):
        if depth > max_depth:
            _report_err(rel_prefix, "max_depth_exceeded")
            return
        subdirs: list[tuple[str, str]] = []
        files: list[str] = []
        try:
            with os.scandir(cur_fd) as it:
                for item in it:
                    try:
                        if item.is_symlink():
                            continue
                        if item.is_dir(follow_symlinks=False):
                            subdirs.append((item.name, f"{rel_prefix}/{item.name}" if rel_prefix else item.name))
                        elif item.is_file(follow_symlinks=False):
                            files.append(item.name)
                    except OSError as exc:
                        item_rel = f"{rel_prefix}/{item.name}" if rel_prefix else item.name
                        _report_err(item_rel, f"entry_error:{getattr(exc, 'errno', None) or type(exc).__name__}")
                        continue
        except OSError as exc:
            _report_err(rel_prefix, f"scandir_error:{getattr(exc, 'errno', None) or type(exc).__name__}")
            return

        files.sort()
        subdirs.sort(key=lambda x: x[0])

        for fn in files:
            rel = f"{rel_prefix}/{fn}" if rel_prefix else fn
            try:
                ffd = os.open(fn, os.O_RDONLY | _NOFOLLOW_FLAGS | _CLOEXEC_FLAGS, dir_fd=cur_fd)
            except OSError as exc:
                _report_err(rel, f"open_file_error:{getattr(exc, 'errno', None) or type(exc).__name__}")
                continue
            try:
                fst = os.fstat(ffd)
                if not stat.S_ISREG(fst.st_mode):
                    os.close(ffd)
                    continue
            except OSError as exc:
                try:
                    os.close(ffd)
                except OSError:
                    pass
                _report_err(rel, f"stat_file_error:{getattr(exc, 'errno', None) or type(exc).__name__}")
                continue
            arcname = f"{arc_prefix}/{rel}" if arc_prefix else rel
            yield arcname, ffd, fst.st_size

        for dname, drel in subdirs:
            try:
                sub_fd = os.open(
                    dname,
                    os.O_RDONLY | _DIRECTORY_FLAGS | _NOFOLLOW_FLAGS | _CLOEXEC_FLAGS,
                    dir_fd=cur_fd,
                )
            except OSError as exc:
                _report_err(drel, f"open_dir_error:{getattr(exc, 'errno', None) or type(exc).__name__}")
                continue
            try:
                yield from _walk_dir(sub_fd, drel, depth + 1)
            finally:
                try:
                    os.close(sub_fd)
                except OSError:
                    pass

    try:
        yield from _walk_dir(base_fd, "", 0)
    finally:
        try:
            os.close(base_fd)
        except OSError:
            pass


def _validate_run_id_segment(run_id: str) -> str:
    clean = str(run_id or "").strip()
    if not clean or clean in (".", "..") or not _SAFE_RUN_ID_RE.fullmatch(clean):
        raise SandboxPathError(f"无效的任务标识: {run_id!r}")
    return clean


def safe_list_run_source_files(
    root: Path,
    run_id: str,
    *,
    max_files: int = 100,
    max_depth: int = 12,
) -> list[dict[str, Any]]:
    """List regular files strictly inside `<root>/workspace/<run_id>` and `<root>/artifacts/<run_id>` via dir_fd + O_NOFOLLOW."""
    clean_run_id = _validate_run_id_segment(run_id)
    results: list[dict[str, Any]] = []
    limit = max(1, min(int(max_files or 100), 200))

    for scope in ("workspace", "artifacts"):
        if len(results) >= limit:
            break
        try:
            base_fd = open_sandbox_dir_fd(root, [scope, clean_run_id], create_missing=False)
        except (FileNotFoundError, NotADirectoryError, SandboxPathError, OSError):
            continue

        def _scan(cur_fd: int, rel_prefix: str, depth: int) -> None:
            if depth > max_depth or len(results) >= limit:
                return
            try:
                names = sorted(os.listdir(cur_fd))
            except OSError:
                return
            subdirs: list[tuple[str, str]] = []
            for name in names:
                if len(results) >= limit:
                    return
                if not name or name in (".", "..") or name in _SKIP_SOURCE_DIRS:
                    continue
                try:
                    st = os.stat(name, dir_fd=cur_fd, follow_symlinks=False)
                except OSError:
                    continue
                if stat.S_ISLNK(st.st_mode):
                    continue
                rel = f"{rel_prefix}/{name}" if rel_prefix else name
                if stat.S_ISDIR(st.st_mode):
                    if depth < max_depth:
                        subdirs.append((name, rel))
                elif stat.S_ISREG(st.st_mode):
                    results.append(
                        {
                            "path": f"/sandbox/{scope}/{clean_run_id}/{rel}",
                            "rel_path": rel,
                            "scope": scope,
                            "name": name,
                            "size": int(st.st_size),
                            "mtime": float(st.st_mtime),
                        }
                    )
            for dname, drel in subdirs:
                if len(results) >= limit:
                    return
                try:
                    sub_fd = os.open(
                        dname,
                        os.O_RDONLY | _DIRECTORY_FLAGS | _NOFOLLOW_FLAGS | _CLOEXEC_FLAGS,
                        dir_fd=cur_fd,
                    )
                except OSError:
                    continue
                try:
                    _scan(sub_fd, drel, depth + 1)
                finally:
                    try:
                        os.close(sub_fd)
                    except OSError:
                        pass

        try:
            _scan(base_fd, "", 0)
        finally:
            try:
                os.close(base_fd)
            except OSError:
                pass

    results.sort(key=lambda item: (-float(item.get("mtime") or 0.0), str(item.get("path") or "")))
    return results


def safe_read_run_source_file(
    root: Path,
    source_run_id: str,
    raw_path: str,
    *,
    max_text_chars: int = 12_000,
    max_read_bytes: int = 256 * 1024,
) -> dict[str, Any]:
    """Read a regular file strictly bound to `<root>/{workspace,artifacts}/<source_run_id>/...` via dir_fd + O_NOFOLLOW."""
    clean_run_id = _validate_run_id_segment(source_run_id)
    parts = parse_sandbox_rel_parts(raw_path, allow_root=False)
    if len(parts) < 3 or parts[0] not in ("workspace", "artifacts") or parts[1] != clean_run_id:
        raise SandboxPathError("仅允许引用来源任务所属工作空间或产出目录内的文件")
    fd, st = safe_open_read_fd(root, parts)
    try:
        chunks: list[bytes] = []
        remaining = max(1, int(max_read_bytes)) + 1
        while remaining > 0:
            block = os.read(fd, min(65536, remaining))
            if not block:
                break
            chunks.append(block)
            remaining -= len(block)
        raw = b"".join(chunks)
    finally:
        try:
            os.close(fd)
        except OSError:
            pass

    truncated_bytes = len(raw) > max_read_bytes
    if truncated_bytes:
        raw = raw[:max_read_bytes]
    is_text = b"\x00" not in raw[:8192]
    content = ""
    truncated = truncated_bytes
    if is_text:
        decoded = raw.decode("utf-8", errors="replace")
        if len(decoded) > max_text_chars:
            content = decoded[:max_text_chars]
            truncated = True
        else:
            content = decoded

    scope = parts[0]
    rel_path = "/".join(parts[2:])
    return {
        "path": f"/sandbox/{scope}/{clean_run_id}/{rel_path}",
        "scope": scope,
        "rel_path": rel_path,
        "name": parts[-1],
        "size": int(st.st_size),
        "is_text": is_text,
        "content": content,
        "truncated": truncated,
    }
