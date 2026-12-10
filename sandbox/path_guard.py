"""Strict filesystem confinement guard for the Sandbox container."""

from __future__ import annotations

import os
from pathlib import Path

SANDBOX_ROOT = Path(os.environ.get("SANDBOX_ROOT", "/sandbox")).resolve()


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
