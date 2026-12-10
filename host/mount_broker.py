"""Host External Directory Authorization Broker.

Enforces zero unauthorized host filesystem access:
- Hard blocklist prevents exposing sensitive system or credential directories (~/.ssh, .maildesk, etc.).
- AI-initiated requests ALWAYS enter `pending` state and require explicit human approval in the Web Console.
- Approved directories/files are safely staged into `/sandbox/mounts/<grant_id>` with symlink-escape rejection,
  read-only permission enforcement for `ro` grants, TTL expiration, and one-click revocation.
"""

from __future__ import annotations

import os
import shutil
import stat
import time
import uuid
from pathlib import Path
from typing import Any, Callable

from .state_db import HostStateStore

_FORBIDDEN_COMPONENT_NAMES = {
    ".ssh",
    ".gnupg",
    ".aws",
    ".kube",
    ".docker",
    ".gemini",
    ".claude",
    ".codex",
    ".cursor",
    ".maildesk",
    ".docker-data",
    "keychains",
    ".npmrc",
    ".pypirc",
    ".netrc",
    ".git-credentials",
}

_FORBIDDEN_EXACT_PATHS = {
    "/",
    "/System",
    "/Library",
    "/Users",
    "/home",
    "/root",
    "/etc",
    "/private",
    "/private/etc",
    "/var",
    "/private/var",
    "/usr",
    "/bin",
    "/sbin",
    "/dev",
    "/Volumes",
}

MAX_STAGED_BYTES = 512 * 1024 * 1024  # 512 MiB per grant safety cap
MAX_STAGED_FILES = 5000


class HostAccessDeniedError(PermissionError):
    """Raised when a host path violates security policy."""


class HostMountBroker:
    def __init__(
        self,
        store: HostStateStore,
        event_callback: Callable[[str, dict[str, Any]], None] | None = None,
    ) -> None:
        self.store = store
        self._emit = event_callback or (lambda _ev, _data: None)

    def validate_host_path(self, raw_path: str) -> Path:
        if not raw_path or not raw_path.strip():
            raise HostAccessDeniedError("Host path cannot be empty")
        expanded = os.path.expanduser(raw_path.strip())
        resolved = Path(os.path.realpath(expanded))

        if not resolved.exists():
            raise FileNotFoundError(f"Host path does not exist: {resolved}")

        home_dir = Path(os.path.realpath(os.path.expanduser("~")))
        if resolved == home_dir:
            raise HostAccessDeniedError("Mounting the entire user home directory is forbidden; select a specific subfolder")

        res_str = str(resolved)
        if res_str in _FORBIDDEN_EXACT_PATHS:
            raise HostAccessDeniedError(f"System directory '{res_str}' is permanently blocked")

        for sys_prefix in ("/System/", "/private/etc/", "/etc/", "/dev/", "/proc/"):
            if res_str.startswith(sys_prefix):
                raise HostAccessDeniedError(f"System path '{res_str}' is permanently blocked")

        # Block workbench's own internal database & secrets directory
        data_real = str(self.store.data_dir)
        if res_str == data_real or res_str.startswith(data_real + os.sep):
            raise HostAccessDeniedError("Mounting Auto-workbench internal state/secrets directory is forbidden")

        for part in resolved.parts:
            if part.lower() in _FORBIDDEN_COMPONENT_NAMES:
                raise HostAccessDeniedError(f"Credential/sensitive path component '{part}' is permanently blocked")

        return resolved

    def request_access(
        self,
        *,
        host_path: str,
        mode: str = "ro",
        reason: str = "",
        requested_by: str = "ai_agent",
        ttl_seconds: int = 3600,
        auto_approve: bool = False,
    ) -> dict[str, Any]:
        if mode not in ("ro", "rw"):
            raise ValueError("mode must be 'ro' or 'rw'")
        resolved = self.validate_host_path(host_path)
        ttl = min(max(int(ttl_seconds), 60), 86400)

        # AI requests can NEVER auto-approve!
        if requested_by != "user_ui":
            auto_approve = False

        grant_id = f"mnt_{uuid.uuid4().hex[:10]}"
        rel_mount = f"mounts/{grant_id}"
        now = time.time()

        with self.store._lock, self.store._connect() as conn:
            conn.execute(
                """
                INSERT INTO mount_grants (
                    id, host_path, sandbox_rel_path, mode, reason, requested_by,
                    status, ttl_seconds, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, 'pending', ?, ?)
                """,
                (grant_id, str(resolved), rel_mount, mode, reason[:300], requested_by, ttl, now),
            )

        self.store.log_audit(
            "mount_broker",
            "request_created",
            {"grant_id": grant_id, "host_path": str(resolved), "mode": mode, "requested_by": requested_by, "reason": reason},
        )

        if auto_approve:
            return self.approve_grant(grant_id)

        grant = self.get_grant(grant_id)
        assert grant is not None
        self._emit("mount_request_pending", grant)
        return grant

    def approve_grant(self, grant_id: str) -> dict[str, Any]:
        grant = self.get_grant(grant_id)
        if not grant:
            raise KeyError(f"Grant not found: {grant_id}")
        if grant["status"] not in ("pending",):
            raise ValueError(f"Grant {grant_id} is in state '{grant['status']}', cannot approve")

        src = self.validate_host_path(grant["host_path"])
        dest_root = (self.store.sandbox_root / grant["sandbox_rel_path"]).resolve()
        if dest_root.exists():
            self._force_remove_tree(dest_root)
        dest_root.mkdir(parents=True, exist_ok=True)

        file_count, total_bytes = self._stage_safe_copy(src, dest_root, read_only=(grant["mode"] == "ro"))
        now = time.time()
        expires_at = now + int(grant["ttl_seconds"])

        with self.store._lock, self.store._connect() as conn:
            conn.execute(
                """
                UPDATE mount_grants
                SET status = 'approved', file_count = ?, total_bytes = ?, decided_at = ?, expires_at = ?
                WHERE id = ?
                """,
                (file_count, total_bytes, now, expires_at, grant_id),
            )

        updated = self.get_grant(grant_id)
        assert updated is not None
        self.store.log_audit(
            "mount_broker",
            "approved",
            {"grant_id": grant_id, "host_path": str(src), "mode": grant["mode"], "files": file_count, "bytes": total_bytes},
        )
        self._emit("mount_grant_updated", updated)
        return updated

    def deny_grant(self, grant_id: str) -> dict[str, Any]:
        grant = self.get_grant(grant_id)
        if not grant:
            raise KeyError(f"Grant not found: {grant_id}")
        now = time.time()
        with self.store._lock, self.store._connect() as conn:
            conn.execute(
                "UPDATE mount_grants SET status = 'denied', decided_at = ? WHERE id = ?",
                (now, grant_id),
            )
        updated = self.get_grant(grant_id)
        assert updated is not None
        self.store.log_audit("mount_broker", "denied", {"grant_id": grant_id, "host_path": grant["host_path"]})
        self._emit("mount_grant_updated", updated)
        return updated

    def revoke_grant(self, grant_id: str, reason: str = "manual_revoke") -> dict[str, Any]:
        grant = self.get_grant(grant_id)
        if not grant:
            raise KeyError(f"Grant not found: {grant_id}")
        dest_root = (self.store.sandbox_root / grant["sandbox_rel_path"]).resolve()
        if dest_root.exists():
            self._force_remove_tree(dest_root)

        new_status = "expired" if reason == "ttl_expired" else "revoked"
        with self.store._lock, self.store._connect() as conn:
            conn.execute("UPDATE mount_grants SET status = ? WHERE id = ?", (new_status, grant_id))

        updated = self.get_grant(grant_id)
        assert updated is not None
        self.store.log_audit("mount_broker", new_status, {"grant_id": grant_id, "host_path": grant["host_path"]})
        self._emit("mount_grant_updated", updated)
        return updated

    def sync_back_rw_grant(self, grant_id: str) -> dict[str, Any]:
        """Explicitly commit changes from `/sandbox/mounts/<grant_id>` back to host directory (rw mode only)."""
        grant = self.get_grant(grant_id)
        if not grant:
            raise KeyError(f"Grant not found: {grant_id}")
        if grant["status"] != "approved":
            raise ValueError("Only active approved grants can be synced back")
        if grant["mode"] != "rw":
            raise HostAccessDeniedError("Read-only grant cannot write back to host")

        host_target = self.validate_host_path(grant["host_path"])
        staged_root = (self.store.sandbox_root / grant["sandbox_rel_path"]).resolve()
        if not staged_root.exists():
            raise FileNotFoundError("Staged mount folder missing")

        synced_files = 0
        if host_target.is_file():
            staged_file = staged_root / host_target.name
            if staged_file.is_symlink():
                raise HostAccessDeniedError("Refusing to sync symlink back to host")
            if staged_file.is_file():
                shutil.copy2(staged_file, host_target)
                synced_files = 1
        else:
            for root, dirs, files in os.walk(staged_root, followlinks=False):
                rel_dir = Path(root).relative_to(staged_root)
                # Skip forbidden names if created inside sandbox
                if any(p.lower() in _FORBIDDEN_COMPONENT_NAMES for p in rel_dir.parts):
                    dirs[:] = []
                    continue
                target_dir = host_target / rel_dir
                target_dir.mkdir(parents=True, exist_ok=True)
                for fname in files:
                    if fname.lower() in _FORBIDDEN_COMPONENT_NAMES:
                        continue
                    s_file = Path(root) / fname
                    if s_file.is_symlink():
                        continue
                    d_file = target_dir / fname
                    if d_file.is_symlink():
                        continue
                    shutil.copy2(s_file, d_file)
                    synced_files += 1

        self.store.log_audit(
            "mount_broker",
            "rw_sync_back",
            {"grant_id": grant_id, "host_path": str(host_target), "synced_files": synced_files},
        )
        return {"grant_id": grant_id, "synced_files": synced_files}

    def cleanup_expired(self) -> int:
        now = time.time()
        with self.store._lock, self.store._connect() as conn:
            rows = conn.execute(
                "SELECT id FROM mount_grants WHERE status = 'approved' AND expires_at IS NOT NULL AND expires_at <= ?",
                (now,),
            ).fetchall()
        count = 0
        for r in rows:
            self.revoke_grant(r["id"], reason="ttl_expired")
            count += 1
        return count

    def get_grant(self, grant_id: str) -> dict[str, Any] | None:
        with self.store._lock, self.store._connect() as conn:
            row = conn.execute("SELECT * FROM mount_grants WHERE id = ?", (grant_id,)).fetchone()
        if not row:
            return None
        d = dict(row)
        d["sandbox_path"] = f"/sandbox/{d['sandbox_rel_path']}"
        return d

    def list_grants(self) -> list[dict[str, Any]]:
        self.cleanup_expired()
        with self.store._lock, self.store._connect() as conn:
            rows = conn.execute("SELECT * FROM mount_grants ORDER BY created_at DESC LIMIT 100").fetchall()
        out = []
        for r in rows:
            d = dict(r)
            d["sandbox_path"] = f"/sandbox/{d['sandbox_rel_path']}"
            out.append(d)
        return out

    def _stage_safe_copy(self, src: Path, dest_root: Path, *, read_only: bool) -> tuple[int, int]:
        files_copied = 0
        bytes_copied = 0
        base_real = os.path.realpath(src)

        if src.is_file():
            if src.is_symlink():
                raise HostAccessDeniedError("Symlink files cannot be mounted directly")
            sz = src.stat().st_size
            if sz > MAX_STAGED_BYTES:
                raise HostAccessDeniedError(f"File exceeds {MAX_STAGED_BYTES // (1024 * 1024)} MiB staging cap")
            dst_file = dest_root / src.name
            shutil.copy2(src, dst_file)
            if read_only:
                os.chmod(dst_file, 0o444)
                os.chmod(dest_root, 0o555)
            return 1, sz

        for root, dirs, files in os.walk(src, followlinks=False):
            # Filter out symlinks and sensitive nested folders
            dirs[:] = [
                d
                for d in dirs
                if d.lower() not in _FORBIDDEN_COMPONENT_NAMES
                and d not in ("__pycache__", "node_modules", ".git", ".venv")
                and not (Path(root) / d).is_symlink()
            ]
            rel = Path(root).relative_to(src)
            cur_dst_dir = dest_root / rel
            cur_dst_dir.mkdir(parents=True, exist_ok=True)

            for fname in files:
                if fname.lower() in _FORBIDDEN_COMPONENT_NAMES:
                    continue
                s_file = Path(root) / fname
                if s_file.is_symlink():
                    continue
                s_real = os.path.realpath(s_file)
                if not s_real.startswith(base_real + os.sep):
                    continue
                st = s_file.stat()
                if not stat.S_ISREG(st.st_mode):
                    continue
                if files_copied + 1 > MAX_STAGED_FILES or (bytes_copied + st.st_size) > MAX_STAGED_BYTES:
                    raise HostAccessDeniedError("Directory exceeds staging file/byte safety limit; select a narrower subfolder")
                d_file = cur_dst_dir / fname
                shutil.copy2(s_file, d_file)
                if read_only:
                    os.chmod(d_file, 0o444)
                files_copied += 1
                bytes_copied += st.st_size

        if read_only:
            for root, dirs, _files in os.walk(dest_root, topdown=False):
                for d in dirs:
                    os.chmod(Path(root) / d, 0o555)
                os.chmod(Path(root), 0o555)

        return files_copied, bytes_copied

    @staticmethod
    def _force_remove_tree(target: Path) -> None:
        if not target.exists():
            return
        for root, dirs, files in os.walk(target, topdown=False):
            os.chmod(root, 0o700)
            for f in files:
                fp = Path(root) / f
                if not fp.is_symlink():
                    try:
                        os.chmod(fp, 0o600)
                    except OSError:
                        pass
            for d in dirs:
                dp = Path(root) / d
                if not dp.is_symlink():
                    try:
                        os.chmod(dp, 0o700)
                    except OSError:
                        pass
        shutil.rmtree(target, ignore_errors=True)
