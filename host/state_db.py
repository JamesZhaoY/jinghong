"""SQLite state ledger + owner-only (0600) secrets vault on the Host Plane."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import logging
import math
import os
import re
import secrets
import sqlite3
import sys
import threading
import time
import uuid
import weakref
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator

from .llm_gateway import (
    DEFAULT_MAX_TOKENS,
    normalize_reasoning_effort_token,
    normalize_reasoning_efforts,
    resolve_max_tokens,
)
from .state_common import (
    PROJECT_ROOT,
    DATA_DIR,
    SANDBOX_HOST_ROOT,
    DB_PATH,
    SECRETS_PATH,
    VAULT_KEY_ENV,
    VAULT_KEY_FILENAME,
    VAULT_PREFIX,
    VAULT_TAG_LEN,
    VAULT_NONCE_LEN,
    SUPPORTED_PROXY_PROTOCOLS,
    MIN_REDACT_SECRET_LEN,
    AUDIT_MIN_REDACT_SECRET_LEN,
    DEFAULT_ICLOUD_PRIME_URL,
    normalize_icloud_prime_url,
    validate_icloud_prime_token,
    mask_secret,
    validate_provider_api_keys,
    parse_api_keys,
    mask_totp_secret,
    redact_secret_values,
    build_secret_redactor,
    parse_proxy_pool_line,
    json_load,
)
from .state_schema import init_host_state_db
from .state_providers import ProvidersMixin
from .state_mail import MailMixin
from .state_runs import RunsMixin
from .state_vault import VaultMixin
from .state_sources import SourcesMixin



class RedactionUnavailable(RuntimeError):
    pass


_ORIG_SQLITE_CONNECT = sqlite3.connect
_DEFAULT_BUSY_TIMEOUT_MS = 15000
_logger = logging.getLogger("jinghong.state_db")


def _clone_json_obj(node: Any) -> Any:
    """Fast container-only clone for parsed JSON dicts/lists (immutable scalars shared)."""
    t = type(node)
    if t is str or t is int or t is float or t is bool or node is None:
        return node
    if t is dict:
        return {k: _clone_json_obj(v) for k, v in node.items()}
    if t is list:
        return [_clone_json_obj(item) for item in node]
    if isinstance(node, dict):
        return {k: _clone_json_obj(v) for k, v in node.items()}
    if isinstance(node, list):
        return [_clone_json_obj(item) for item in node]
    return node


def _apply_secrets_defaults(data: dict[str, Any]) -> dict[str, Any]:
    data.setdefault("providers", {})
    data.setdefault("proxies", {})
    data.setdefault("settings", {})
    data.setdefault("mail_credentials", {})
    data.setdefault("icloud_masters", {})
    data.setdefault("icloud_prime_token", "")
    data.setdefault("icloud_prime_token_bound_url", "")
    data.setdefault("cf_temp_email_providers", {})
    data.setdefault("yescaptcha_client_key", "")
    data.setdefault("yescaptcha_key_api_base", "")
    data.setdefault("auth", {})
    data.setdefault("session_secret", "")
    return data


class _PooledSqliteConn:
    """Thread-local SQLite connection holder that auto-closes when its thread exits."""

    __slots__ = ("conn", "gen", "db_id", "in_use", "closed", "__weakref__")

    def __init__(
        self,
        conn: sqlite3.Connection,
        gen: int,
        db_id: tuple[int, int] | None = None,
    ) -> None:
        self.conn = conn
        self.gen = gen
        self.db_id = db_id
        self.in_use = False
        self.closed = False

    def close(self) -> None:
        if self.closed:
            return
        self.closed = True
        try:
            self.conn.close()
        except Exception:
            pass

    def __del__(self) -> None:
        self.close()


class HostStateStore(ProvidersMixin, MailMixin, RunsMixin, VaultMixin, SourcesMixin):
    """Thread-safe SQLite database and 0600 file secret store (secrets never enter sandbox)."""

    def __init__(self, data_dir: Path | None = None) -> None:
        self.data_dir = (data_dir or DATA_DIR).resolve()
        self.sandbox_root = self.data_dir / "sandbox_root"
        self.db_path = self.data_dir / "host_state.db"
        self.mail_vault_path = self.data_dir / "mail_vault.db"
        self.secrets_path = self.data_dir / "secrets.json"
        self.vault_key_path = self.data_dir / VAULT_KEY_FILENAME
        self._lock = threading.RLock()
        self._tls = threading.local()
        self._conn_pool_lock = threading.RLock()
        self._conn_pool_cond = threading.Condition(self._conn_pool_lock)
        self._conn_generation = 0
        self._pool_suspended = False
        self._swap_owner_tid: int | None = None
        self._active_conns = 0
        self._open_conns: weakref.WeakSet[_PooledSqliteConn] = weakref.WeakSet()
        self._open_mail_conns: weakref.WeakSet[_PooledSqliteConn] = weakref.WeakSet()
        self._secret_cache_lock = threading.Lock()
        self._secrets_version = 1
        self._secret_pairs_cache: dict[str, tuple[int, list[tuple[str, str]]]] = {}
        self._secrets_file_cache: tuple[tuple[int, int, int, int], dict[str, Any]] | None = None
        self._secrets_own_write_stat: tuple[int, int, int, int] | None = None
        self._last_db_id: tuple[int, int] | None = None
        self._profile_verify_cache: dict[tuple[str, float, int, str, bytes], bool] = {}
        self._db_metrics_lock = threading.Lock()
        self._journal_mode = "delete"
        self._db_fs_type = ""
        self._db_metrics: dict[str, float | int | str] = {
            "connections": 0,
            "total_ms": 0.0,
            "max_ms": 0.0,
            "slow_connections": 0,
            "busy_errors": 0,
        }

        self.data_dir.mkdir(parents=True, exist_ok=True)
        for sub in ("workspace", "tmp", "artifacts"):
            (self.sandbox_root / sub).mkdir(parents=True, exist_ok=True)

        self._vault_master_key = self._load_vault_key()
        self._vault_subkeys_master: bytes | None = None
        self._vault_enc_key: bytes = b""
        self._vault_mac_key: bytes = b""
        self._vault_master_key_tag: bytes = b""
        self._vault_subkeys()
        self._init_secrets_file()
        self._migrate_plaintext_yescaptcha_key()
        self._migrate_plaintext_icloud_prime_token()
        self._migrate_plaintext_provider_keys()
        self._init_db()
        self._init_mail_vault()

    # --- Vault encryption (stdlib-only HMAC-SHA256 counter stream) ---
    def _load_vault_key(self) -> bytes:
        """Resolve the vault master key: `JINGHONG_VAULT_KEY` (hex/base64) → `data/vault.key` (0600)."""
        raw = (os.environ.get(VAULT_KEY_ENV) or "").strip()
        if raw:
            return self._decode_vault_key(raw)
        with self._lock:
            if not self.vault_key_path.exists():
                tmp = self.vault_key_path.with_suffix(".key.tmp")
                fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
                with os.fdopen(fd, "wb") as f:
                    f.write(secrets.token_bytes(32))
                os.replace(str(tmp), str(self.vault_key_path))
            os.chmod(self.vault_key_path, 0o600)
            key = self.vault_key_path.read_bytes()
        if len(key) != 32:
            raise ValueError(f"{self.vault_key_path} 内容非法：需要 32 字节主密钥")
        return key

    @staticmethod
    def _decode_vault_key(raw: str) -> bytes:
        """Accept a 64-char hex string or a base64-encoded 32-byte key."""
        if re.fullmatch(r"[0-9a-fA-F]{64}", raw):
            return bytes.fromhex(raw)
        try:
            key = base64.b64decode(raw, validate=True)
        except Exception as exc:
            raise ValueError(f"{VAULT_KEY_ENV} 需为 64 位 hex 或 base64 编码的 32 字节密钥") from exc
        if len(key) != 32:
            raise ValueError(f"{VAULT_KEY_ENV} 需为 64 位 hex 或 base64 编码的 32 字节密钥")
        return key

    def _vault_subkeys(self) -> tuple[bytes, bytes]:
        master = self._vault_master_key
        if master is self._vault_subkeys_master and self._vault_enc_key and self._vault_mac_key:
            return self._vault_enc_key, self._vault_mac_key
        enc_key = hmac.new(master, b"jinghong-vault-enc-v1", hashlib.sha256).digest()
        mac_key = hmac.new(master, b"jinghong-vault-mac-v1", hashlib.sha256).digest()
        self._vault_enc_key = enc_key
        self._vault_mac_key = mac_key
        self._vault_master_key_tag = hashlib.sha256(master).digest()[:8]
        self._vault_subkeys_master = master
        return enc_key, mac_key

    def _get_vault_key_tag(self) -> bytes:
        if self._vault_master_key is not self._vault_subkeys_master or not self._vault_master_key_tag:
            self._vault_subkeys()
        return self._vault_master_key_tag

    @staticmethod
    def _xor_stream(enc_key: bytes, nonce: bytes, data: bytes) -> bytes:
        n = len(data)
        if n == 0:
            return b""
        base_mac = hmac.new(enc_key, nonce, hashlib.sha256)
        full_blocks = n // 32
        rem = n % 32
        chunks: list[bytes] = []
        mv = memoryview(data)
        from_bytes = int.from_bytes
        to_bytes = int.to_bytes
        for block_idx in range(full_blocks):
            m = base_mac.copy()
            m.update(block_idx.to_bytes(8, "big"))
            stream = m.digest()
            off = block_idx * 32
            xored = from_bytes(mv[off : off + 32], "big") ^ from_bytes(stream, "big")
            chunks.append(to_bytes(xored, 32, "big"))
        if rem:
            m = base_mac.copy()
            m.update(full_blocks.to_bytes(8, "big"))
            stream = m.digest()
            off = full_blocks * 32
            xored = from_bytes(mv[off:], "big") ^ from_bytes(stream[:rem], "big")
            chunks.append(to_bytes(xored, rem, "big"))
        return b"".join(chunks)

    def encrypt_secret(self, plaintext: str) -> str:
        """Encrypt to `v1:` + base64(nonce ‖ ciphertext ‖ tag); empty input stays empty."""
        if not plaintext:
            return ""
        enc_key, mac_key = self._vault_subkeys()
        data = plaintext.encode("utf-8")
        nonce = secrets.token_bytes(VAULT_NONCE_LEN)
        ciphertext = self._xor_stream(enc_key, nonce, data)
        tag = hmac.new(mac_key, nonce + ciphertext, hashlib.sha256).digest()[:VAULT_TAG_LEN]
        return VAULT_PREFIX + base64.b64encode(nonce + ciphertext + tag).decode("ascii")

    def decrypt_secret(self, token: str) -> str:
        """Reverse `encrypt_secret`; any tampering or malformed input raises ValueError."""
        raw = (token or "").strip()
        if not raw:
            return ""
        if not raw.startswith(VAULT_PREFIX):
            raise ValueError("密文格式不受支持")
        try:
            blob = base64.b64decode(raw[len(VAULT_PREFIX) :], validate=True)
        except Exception as exc:
            raise ValueError("密文解码失败") from exc
        if len(blob) < VAULT_NONCE_LEN + VAULT_TAG_LEN:
            raise ValueError("密文长度非法")
        nonce = blob[:VAULT_NONCE_LEN]
        tag = blob[-VAULT_TAG_LEN:]
        ciphertext = blob[VAULT_NONCE_LEN:-VAULT_TAG_LEN]
        enc_key, mac_key = self._vault_subkeys()
        expected = hmac.new(mac_key, nonce + ciphertext, hashlib.sha256).digest()[:VAULT_TAG_LEN]
        if not hmac.compare_digest(tag, expected):
            raise ValueError("密文校验失败（可能已被篡改或密钥不匹配）")
        return self._xor_stream(enc_key, nonce, ciphertext).decode("utf-8")

    def verify_encrypted_field(self, raw: Any) -> tuple[bool, bool]:
        """Verify HMAC integrity of an encrypted field without running the XOR decryption loop.

        Returns `(present, unreadable)`.
        """
        s = str(raw or "").strip()
        if not s:
            return False, False
        if not s.startswith(VAULT_PREFIX):
            return True, False
        try:
            blob = base64.b64decode(s[len(VAULT_PREFIX) :], validate=True)
        except Exception:
            return True, True
        if len(blob) < VAULT_NONCE_LEN + VAULT_TAG_LEN:
            return True, True
        nonce = blob[:VAULT_NONCE_LEN]
        tag = blob[-VAULT_TAG_LEN:]
        ciphertext = blob[VAULT_NONCE_LEN:-VAULT_TAG_LEN]
        _, mac_key = self._vault_subkeys()
        expected = hmac.new(mac_key, nonce + ciphertext, hashlib.sha256).digest()[:VAULT_TAG_LEN]
        return True, (not hmac.compare_digest(tag, expected))

    def _init_secrets_file(self) -> None:
        if not self.secrets_path.exists():
            self._write_secrets(
                {
                    "providers": {},
                    "proxies": {},
                    "settings": {},
                    "mail_credentials": {},
                    "icloud_masters": {},
                    "icloud_prime_token": "",
                    "icloud_prime_token_bound_url": "",
                    "cf_temp_email_providers": {},
                    "yescaptcha_client_key": "",
                    "yescaptcha_key_api_base": "",
                    "auth": {},
                    "session_secret": "",
                }
            )
        else:
            os.chmod(self.secrets_path, 0o600)

    def _secrets_file_stat_key(self) -> tuple[int, int, int, int] | None:
        """Return cacheable stat key `(dev, ino, mtime_ns, size)` for `secrets.json`, or `None` if racy/missing."""
        try:
            st = os.stat(self.secrets_path)
        except OSError:
            return None
        stat_key = (st.st_dev, st.st_ino, st.st_mtime_ns, st.st_size)
        if self._secrets_own_write_stat == stat_key:
            return stat_key
        if abs(time.time_ns() - st.st_mtime_ns) < 2_000_000_000:
            return None
        return stat_key

    def _read_secrets(self, *, strict: bool = False, readonly: bool = False) -> dict[str, Any]:
        with self._lock:
            stat_key: tuple[int, int, int, int] | None = None
            try:
                st = os.stat(self.secrets_path)
                stat_key = (st.st_dev, st.st_ino, st.st_mtime_ns, st.st_size)
                is_racy = (
                    self._secrets_own_write_stat != stat_key
                    and abs(time.time_ns() - st.st_mtime_ns) < 2_000_000_000
                )
                cached = self._secrets_file_cache
                if not is_racy and cached is not None and cached[0] == stat_key:
                    return cached[1] if readonly else _clone_json_obj(cached[1])
                if self._secrets_own_write_stat != stat_key:
                    self._secrets_own_write_stat = None
            except FileNotFoundError:
                self._secrets_file_cache = None
                self._secrets_own_write_stat = None
                if strict:
                    raise
                return _apply_secrets_defaults({})
            except Exception:
                self._secrets_file_cache = None
                self._secrets_own_write_stat = None
                if strict:
                    raise
                return _apply_secrets_defaults({})

            try:
                raw_text = self.secrets_path.read_text(encoding="utf-8")
                if stat_key is None:
                    st = os.stat(self.secrets_path)
                    stat_key = (st.st_dev, st.st_ino, st.st_mtime_ns, st.st_size)
            except FileNotFoundError:
                self._secrets_file_cache = None
                self._secrets_own_write_stat = None
                if strict:
                    raise
                return _apply_secrets_defaults({})
            except Exception:
                self._secrets_file_cache = None
                self._secrets_own_write_stat = None
                if strict:
                    raise
                return _apply_secrets_defaults({})

            try:
                parsed = json.loads(raw_text)
                if not isinstance(parsed, dict):
                    self._secrets_file_cache = None
                    self._secrets_own_write_stat = None
                    if strict:
                        raise ValueError("secrets.json root must be a JSON object")
                    return _apply_secrets_defaults({})
            except Exception:
                self._secrets_file_cache = None
                self._secrets_own_write_stat = None
                if strict:
                    raise
                return _apply_secrets_defaults({})

            _apply_secrets_defaults(parsed)
            if stat_key is not None:
                self._secrets_file_cache = (stat_key, parsed)
            return parsed if readonly else _clone_json_obj(parsed)

    @property
    def secrets_version(self) -> int:
        with self._secret_cache_lock:
            return self._secrets_version

    def bump_secrets_version(self) -> int:
        with self._secret_cache_lock:
            self._secrets_version += 1
            return self._secrets_version

    def require_redaction_pairs(self) -> list[tuple[str, str]]:
        version = self.secrets_version
        try:
            vault, vault_ok, vault_failed = self.get_vault_secret_pairs_checked()
            providers, providers_ok, providers_failed = self.get_provider_secret_pairs_checked()
        except (ValueError, OSError, sqlite3.Error) as exc:
            raise RedactionUnavailable from exc
        if not vault_ok or not providers_ok or vault_failed or providers_failed or version != self.secrets_version:
            raise RedactionUnavailable
        return vault + providers

    def _get_cached_secret_pairs_checked(
        self, bucket: str, loader: Any
    ) -> tuple[list[tuple[str, str]], bool, int]:
        """Cache secret pairs ONLY when all stored ciphertexts decrypted cleanly.

        Returns `(pairs, complete, failed_count)`. When `failed_count > 0`, the cache is NOT
        advanced so subsequent calls retry once the underlying key/file recovers, while any
        previously cached complete pairs are merged in as a safety fallback.
        """
        ver = self.secrets_version
        prev_pairs: list[tuple[str, str]] = []
        with self._secret_cache_lock:
            cached = self._secret_pairs_cache.get(bucket)
            if cached is not None:
                if cached[0] == ver:
                    return list(cached[1]), True, 0
                prev_pairs = list(cached[1])
        raw_pairs, failed_count = loader()
        pairs = list(raw_pairs)
        failed = max(0, int(failed_count))
        if failed == 0:
            with self._secret_cache_lock:
                if self._secrets_version == ver:
                    self._secret_pairs_cache[bucket] = (ver, list(pairs))
            return pairs, True, 0
        if prev_pairs:
            seen = set(pairs)
            for item in prev_pairs:
                if item not in seen:
                    seen.add(item)
                    pairs.append(item)
        _logger.warning(
            "secret cache bucket=%s loaded incompletely (%d unreadable item(s)); skipping cache write",
            bucket,
            failed,
        )
        return pairs, False, failed

    def _get_cached_secret_pairs(
        self, bucket: str, loader: Any
    ) -> list[tuple[str, str]]:
        pairs, _complete, _failed = self._get_cached_secret_pairs_checked(
            bucket, lambda: (list(loader()), 0)
        )
        return pairs

    def _write_secrets(self, payload: dict[str, Any]) -> None:
        with self._lock:
            tmp = self.secrets_path.with_suffix(".json.tmp")
            fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            serialized = json.dumps(payload, ensure_ascii=False, indent=2)
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                f.write(serialized)
            os.replace(str(tmp), str(self.secrets_path))
            os.chmod(self.secrets_path, 0o600)
            try:
                st = os.stat(self.secrets_path)
                written_stat = (st.st_dev, st.st_ino, st.st_mtime_ns, st.st_size)
                cached_copy = _apply_secrets_defaults(_clone_json_obj(payload))
                self._secrets_file_cache = (written_stat, cached_copy)
                self._secrets_own_write_stat = written_stat
            except OSError:
                self._secrets_file_cache = None
                self._secrets_own_write_stat = None
        self.bump_secrets_version()

    _WAL_UNSAFE_FSTYPES = frozenset(
        {
            "fakeowner",
            "virtiofs",
            "fuse",
            "fuse.grpcfuse",
            "fuse.osxfs",
            "fuse.sshfs",
            "9p",
            "nfs",
            "nfs4",
            "cifs",
            "smb",
            "smb3",
            "vboxsf",
        }
    )

    @classmethod
    def _detect_mount_fstype(cls, target_path: Path, *, mountinfo_path: Path | None = None) -> str:
        """Detect the underlying mount filesystem type on Linux via `/proc/self/mountinfo`."""
        mi_path = mountinfo_path or Path("/proc/self/mountinfo")
        if mountinfo_path is None and sys.platform != "linux":
            return sys.platform
        try:
            resolved = str(target_path.resolve())
        except OSError:
            resolved = str(target_path)
        try:
            lines = mi_path.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            return ""
        best_len = -1
        best_fs = ""
        for line in lines:
            if " - " not in line:
                continue
            left, right = line.split(" - ", 1)
            lparts = left.split()
            rparts = right.split()
            if len(lparts) < 5 or not rparts:
                continue
            # Unescape octal sequences in mountinfo paths (e.g. `\040` for space).
            mp = re.sub(r"\\([0-7]{3})", lambda m: chr(int(m.group(1), 8)), lparts[4])
            if resolved == mp or (mp == "/" and resolved.startswith("/")) or resolved.startswith(mp.rstrip("/") + "/"):
                if len(mp) > best_len:
                    best_len = len(mp)
                    best_fs = rparts[0].strip().lower()
        return best_fs

    @classmethod
    def _is_wal_safe_filesystem(cls, target_path: Path, *, mountinfo_path: Path | None = None) -> tuple[bool, str]:
        """Return `(wal_safe, fs_type)`. Docker Desktop VirtioFS (`fakeowner`/`virtiofs`/FUSE) and
        network filesystems stay off WAL to avoid `-shm` mmap `disk I/O error`s."""
        fstype = cls._detect_mount_fstype(target_path, mountinfo_path=mountinfo_path)
        if not fstype:
            return True, ""
        if fstype in cls._WAL_UNSAFE_FSTYPES or fstype.startswith(("fuse.", "nfs", "smb", "cifs")):
            return False, fstype
        return True, fstype

    @classmethod
    def _configure_sqlite_journal(cls, db_path: Path, *, mountinfo_path: Path | None = None) -> str:
        """Select optimal SQLite journal mode with VirtioFS/network-FS safety:
        - Native filesystems (Linux ext4/xfs/btrfs/overlay/tmpfs, macOS APFS): `WAL` (+ `wal_autocheckpoint=1000`)
          so concurrent reads never block writers.
        - VirtioFS / FUSE / network mounts (`fakeowner`, `virtiofs`, `9p`, `nfs`, `smb`): `TRUNCATE`
          (zero `-shm` mmap sidecars while avoiding per-commit journal `unlink()` churn), with `DELETE` fallback.
        Override with `JINGHONG_SQLITE_JOURNAL_MODE=auto|wal|truncate|delete`.
        """
        raw_pref = (os.environ.get("JINGHONG_SQLITE_JOURNAL_MODE") or "auto").strip().lower()
        if raw_pref not in ("auto", "wal", "truncate", "delete"):
            raw_pref = "auto"

        if raw_pref == "auto":
            wal_safe, _ = cls._is_wal_safe_filesystem(db_path, mountinfo_path=mountinfo_path)
            candidates = ("wal", "truncate", "delete") if wal_safe else ("truncate", "delete")
        elif raw_pref == "wal":
            candidates = ("wal", "truncate", "delete")
        elif raw_pref == "truncate":
            candidates = ("truncate", "delete")
        else:
            candidates = ("delete",)

        conn = sqlite3.connect(str(db_path), timeout=15.0, check_same_thread=False)
        try:
            conn.execute("PRAGMA busy_timeout=15000;")
            conn.execute("PRAGMA synchronous=NORMAL;")
            active_mode = "delete"
            for mode in candidates:
                try:
                    row = conn.execute(f"PRAGMA journal_mode={mode.upper()};").fetchone()
                    actual = str(row[0] if row else "").strip().lower()
                    if actual == mode:
                        if mode == "wal":
                            conn.execute("PRAGMA wal_autocheckpoint=1000;")
                        active_mode = actual
                        break
                except sqlite3.OperationalError:
                    continue
            return active_mode
        finally:
            conn.close()

    @staticmethod
    def checkpoint_sqlite_wal(db_path: Path, *, mode: str = "TRUNCATE") -> bool:
        """Flush WAL frames back into the main `.db` file before snapshots or atomic swaps."""
        if not db_path.exists():
            return False
        ck_mode = mode.strip().upper()
        if ck_mode not in ("PASSIVE", "FULL", "RESTART", "TRUNCATE"):
            ck_mode = "TRUNCATE"
        conn = sqlite3.connect(str(db_path), timeout=15.0, check_same_thread=False)
        try:
            conn.execute("PRAGMA busy_timeout=15000;")
            cur_jm = str((conn.execute("PRAGMA journal_mode;").fetchone() or [""])[0]).strip().lower()
            if cur_jm != "wal":
                return False
            conn.execute(f"PRAGMA wal_checkpoint({ck_mode});")
            return True
        except sqlite3.OperationalError:
            return False
        finally:
            conn.close()

    def _db_file_id(self) -> tuple[int, int] | None:
        try:
            st = os.stat(self.db_path)
            return (st.st_dev, st.st_ino)
        except OSError:
            return None

    def _mail_vault_file_id(self) -> tuple[int, int] | None:
        try:
            st = os.stat(self.mail_vault_path)
            return (st.st_dev, st.st_ino)
        except OSError:
            return None

    def reset_connections(self) -> None:
        """Close all idle pooled SQLite connections (host_state + mail_vault) and mark active ones stale."""
        with self._lock:
            self._secrets_file_cache = None
            self._secrets_own_write_stat = None
            self._profile_verify_cache.clear()
        self.bump_secrets_version()
        with self._secret_cache_lock:
            self._secret_pairs_cache.clear()
        with self._conn_pool_lock:
            self._conn_generation += 1
            self._last_db_id = None
            holders = list(self._open_conns)
            mail_holders = list(self._open_mail_conns)
            for h in holders:
                if not h.in_use:
                    self._open_conns.discard(h)
            for mh in mail_holders:
                if not mh.in_use:
                    self._open_mail_conns.discard(mh)
        for h in holders:
            if not h.in_use:
                h.close()
        for mh in mail_holders:
            if not mh.in_use:
                mh.close()
        cur_holder = getattr(self._tls, "holder", None)
        if cur_holder is not None and not cur_holder.in_use:
            self._tls.holder = None
            cur_holder.close()
        cur_mail_holder = getattr(self._tls, "mail_holder", None)
        if cur_mail_holder is not None and not cur_mail_holder.in_use:
            self._tls.mail_holder = None
            cur_mail_holder.close()

    @contextmanager
    def suspend_connections_for_swap(self, *, drain_timeout: float = 5.0) -> Iterator[None]:
        """Block new SQLite acquisitions and drain in-flight connections across atomic DB file swaps.

        Raises `TimeoutError` (and restores pool availability cleanly) if active connections from
        other threads do not drain within `drain_timeout`, preventing forced DB replacement underneath
        an open write transaction.
        """
        tid = threading.get_ident()
        nested = False
        suspended_by_us = False
        try:
            timed_out_active = 0
            with self._conn_pool_cond:
                while self._pool_suspended and self._swap_owner_tid != tid:
                    self._conn_pool_cond.wait()
                if self._pool_suspended and self._swap_owner_tid == tid:
                    nested = True
                else:
                    self._pool_suspended = True
                    self._swap_owner_tid = tid
                    self._conn_generation += 1
                    suspended_by_us = True
                    own_depth = int(getattr(self._tls, "active_depth", 0) or 0)
                    deadline = time.monotonic() + max(0.01, float(drain_timeout))
                    while self._active_conns > own_depth:
                        rem = deadline - time.monotonic()
                        if rem <= 0:
                            timed_out_active = self._active_conns - own_depth
                            break
                        self._conn_pool_cond.wait(timeout=rem)
            if timed_out_active > 0:
                raise TimeoutError(
                    f"数据库仍有 {timed_out_active} 个活动连接未在 {float(drain_timeout):.2f}s 内释放，已中止切换以保护在途事务"
                )
            if nested:
                yield
                return
            self.reset_connections()
            self.checkpoint_sqlite_wal(self.db_path, mode="TRUNCATE")
            self.checkpoint_sqlite_wal(self.mail_vault_path, mode="TRUNCATE")
            yield
        finally:
            if suspended_by_us:
                with self._conn_pool_cond:
                    self._conn_generation += 1
                    holders = [h for h in list(self._open_conns) if not h.in_use]
                    mail_holders = [mh for mh in list(self._open_mail_conns) if not mh.in_use]
                    for h in holders:
                        self._open_conns.discard(h)
                    for mh in mail_holders:
                        self._open_mail_conns.discard(mh)
                    self._pool_suspended = False
                    self._swap_owner_tid = None
                    self._conn_pool_cond.notify_all()
                for h in holders:
                    try:
                        h.close()
                    except Exception:
                        pass
                for mh in mail_holders:
                    try:
                        mh.close()
                    except Exception:
                        pass
                cur_holder = getattr(self._tls, "holder", None)
                if cur_holder is not None and not cur_holder.in_use:
                    self._tls.holder = None
                    try:
                        cur_holder.close()
                    except Exception:
                        pass
                cur_mail_holder = getattr(self._tls, "mail_holder", None)
                if cur_mail_holder is not None and not cur_mail_holder.in_use:
                    self._tls.mail_holder = None
                    try:
                        cur_mail_holder.close()
                    except Exception:
                        pass

    def _open_configured_conn(self, *, immediate: bool = False) -> sqlite3.Connection:
        conn = sqlite3.connect(
            str(self.db_path),
            timeout=15.0,
            isolation_level=None if immediate else "",
            check_same_thread=False,
        )
        conn.row_factory = sqlite3.Row
        conn.execute(f"PRAGMA busy_timeout={_DEFAULT_BUSY_TIMEOUT_MS};")
        conn.execute("PRAGMA synchronous=NORMAL;")
        conn.execute("PRAGMA foreign_keys=ON;")
        conn.execute("PRAGMA temp_store=MEMORY;")
        conn.execute("PRAGMA cache_size=-16000;")
        return conn

    def _evict_holder(self, holder: _PooledSqliteConn) -> None:
        if getattr(self._tls, "holder", None) is holder:
            self._tls.holder = None
        with self._conn_pool_lock:
            self._open_conns.discard(holder)
        holder.close()

    @contextmanager
    def _connect(
        self,
        *,
        immediate: bool = False,
        busy_timeout_ms: int | None = None,
    ) -> Iterator[sqlite3.Connection]:
        started = time.perf_counter()
        busy_error = False
        pooled = False
        holder: _PooledSqliteConn | None = None
        conn: sqlite3.Connection | None = None
        tid = threading.get_ident()
        with self._conn_pool_cond:
            while self._pool_suspended and self._swap_owner_tid != tid:
                self._conn_pool_cond.wait()
            self._active_conns += 1
            pool_suspended_for_self = self._pool_suspended
        self._tls.active_depth = int(getattr(self._tls, "active_depth", 0) or 0) + 1
        cur_holder: _PooledSqliteConn | None = getattr(self._tls, "holder", None)
        can_pool = (
            sqlite3.connect is _ORIG_SQLITE_CONNECT
            and not pool_suspended_for_self
            and not (cur_holder is not None and cur_holder.in_use)
        )
        try:
            try:
                if can_pool:
                    cur_db_id = self._db_file_id()
                    inode_changed = False
                    with self._conn_pool_lock:
                        open_gen = self._conn_generation
                        if cur_db_id is not None:
                            if self._last_db_id is not None and self._last_db_id != cur_db_id:
                                inode_changed = True
                            self._last_db_id = cur_db_id
                        if (
                            cur_holder is not None
                            and cur_db_id is not None
                            and cur_holder.db_id is not None
                            and cur_holder.db_id != cur_db_id
                        ):
                            inode_changed = True
                        if (
                            cur_holder is not None
                            and not cur_holder.closed
                            and cur_holder.gen == open_gen
                            and (cur_db_id is None or cur_holder.db_id == cur_db_id)
                        ):
                            holder = cur_holder
                            holder.in_use = True
                    if inode_changed:
                        self._profile_verify_cache.clear()
                    if holder is None:
                        if cur_holder is not None:
                            self._evict_holder(cur_holder)
                        raw_conn = self._open_configured_conn(immediate=False)
                        opened_db_id = self._db_file_id()
                        if cur_db_id is not None and opened_db_id is not None and cur_db_id != opened_db_id:
                            open_gen = -1
                            self._profile_verify_cache.clear()
                        with self._conn_pool_lock:
                            if opened_db_id is not None:
                                if self._last_db_id is not None and self._last_db_id != opened_db_id:
                                    self._profile_verify_cache.clear()
                                self._last_db_id = opened_db_id
                            holder = _PooledSqliteConn(raw_conn, open_gen, opened_db_id)
                            holder.in_use = True
                            self._open_conns.add(holder)
                        self._tls.holder = holder
                    conn = holder.conn
                    pooled = True
                    if busy_timeout_ms is not None:
                        try:
                            conn.execute(f"PRAGMA busy_timeout={max(1, int(busy_timeout_ms))};")
                        except Exception:
                            pass
                    if immediate:
                        prev_iso = conn.isolation_level
                        conn.isolation_level = None
                        try:
                            conn.execute("BEGIN IMMEDIATE")
                            try:
                                yield conn
                            except BaseException:
                                if conn.in_transaction:
                                    conn.execute("ROLLBACK")
                                raise
                            else:
                                if conn.in_transaction:
                                    conn.execute("COMMIT")
                        finally:
                            if conn.in_transaction:
                                try:
                                    conn.execute("ROLLBACK")
                                except Exception:
                                    pass
                            if conn.in_transaction:
                                self._evict_holder(holder)
                            else:
                                try:
                                    conn.isolation_level = prev_iso
                                except Exception:
                                    self._evict_holder(holder)
                    else:
                        with conn:
                            yield conn
                else:
                    conn = self._open_configured_conn(immediate=immediate)
                    if busy_timeout_ms is not None:
                        try:
                            conn.execute(f"PRAGMA busy_timeout={max(1, int(busy_timeout_ms))};")
                        except Exception:
                            pass
                    if immediate:
                        conn.execute("BEGIN IMMEDIATE")
                        try:
                            yield conn
                        except BaseException:
                            if conn.in_transaction:
                                conn.execute("ROLLBACK")
                            raise
                        else:
                            if conn.in_transaction:
                                conn.execute("COMMIT")
                    else:
                        with conn:
                            yield conn
            except sqlite3.DatabaseError as exc:
                msg = str(exc).lower()
                busy_error = "locked" in msg or "busy" in msg
                if pooled and holder is not None and ("closed" in msg or "malformed" in msg or "disk i/o" in msg):
                    self._evict_holder(holder)
                raise
        finally:
            if pooled and holder is not None:
                if not holder.closed and busy_timeout_ms is not None:
                    try:
                        holder.conn.execute(f"PRAGMA busy_timeout={_DEFAULT_BUSY_TIMEOUT_MS};")
                    except Exception:
                        self._evict_holder(holder)
                stale = False
                with self._conn_pool_cond:
                    holder.in_use = False
                    if holder.gen != self._conn_generation or self._pool_suspended:
                        stale = True
                        self._open_conns.discard(holder)
                if stale:
                    if getattr(self._tls, "holder", None) is holder:
                        self._tls.holder = None
                    holder.close()
            elif conn is not None:
                conn.close()
            self._tls.active_depth = max(0, int(getattr(self._tls, "active_depth", 1) or 1) - 1)
            with self._conn_pool_cond:
                self._active_conns = max(0, self._active_conns - 1)
                if self._pool_suspended:
                    self._conn_pool_cond.notify_all()
            self._record_db_metric((time.perf_counter() - started) * 1000.0, busy_error)

    def run_maintenance(
        self,
        *,
        max_audit_rows: int = 50000,
        max_diag_rows: int = 50000,
        diag_ttl_days: int = 30,
        max_source_exec_rows: int = 5000,
        max_watchdog_rows: int = 50000,
        watchdog_ttl_days: int = 30,
        released_lease_ttl_days: int = 30,
    ) -> dict[str, int]:
        """Periodic retention pruning on append-only telemetry tables plus `PRAGMA optimize`."""
        pruned_audit = 0
        pruned_diag = 0
        pruned_exec = 0
        pruned_watchdog = 0
        pruned_leases = 0
        now = time.time()
        with self._lock, self._connect() as conn:
            try:
                cur = conn.execute(
                    """
                    DELETE FROM audit_logs
                    WHERE rowid NOT IN (
                        SELECT rowid FROM audit_logs ORDER BY ts DESC LIMIT ?
                    )
                    """,
                    (max(1000, int(max_audit_rows)),),
                )
                pruned_audit = max(0, cur.rowcount)
            except sqlite3.OperationalError:
                pass
            try:
                cutoff = now - max(1, int(diag_ttl_days)) * 86400.0
                cur = conn.execute(
                    """
                    DELETE FROM ai_diagnostics_traces
                    WHERE status != 'running' AND (
                        started_at < ? OR id NOT IN (
                            SELECT id FROM ai_diagnostics_traces ORDER BY started_at DESC LIMIT ?
                        )
                    )
                    """,
                    (cutoff, max(1000, int(max_diag_rows))),
                )
                pruned_diag = max(0, cur.rowcount)
            except sqlite3.OperationalError:
                pass
            try:
                cur = conn.execute(
                    """
                    DELETE FROM source_executions
                    WHERE status != 'running' AND id NOT IN (
                        SELECT id FROM source_executions ORDER BY started_at DESC LIMIT ?
                    )
                    """,
                    (max(200, int(max_source_exec_rows)),),
                )
                pruned_exec = max(0, cur.rowcount)
            except sqlite3.OperationalError:
                pass
            try:
                wd_cutoff = now - max(1, int(watchdog_ttl_days)) * 86400.0
                cur = conn.execute(
                    """
                    DELETE FROM watchdog_events
                    WHERE ts < ? OR id NOT IN (
                        SELECT id FROM watchdog_events ORDER BY ts DESC, id DESC LIMIT ?
                    )
                    """,
                    (wd_cutoff, max(1, int(max_watchdog_rows))),
                )
                pruned_watchdog = max(0, cur.rowcount)
            except sqlite3.OperationalError:
                pass
            try:
                lease_cutoff = now - max(1, int(released_lease_ttl_days)) * 86400.0
                cur = conn.execute(
                    """
                    DELETE FROM mail_leases
                    WHERE status = 'released' AND leased_at < ?
                    """,
                    (lease_cutoff,),
                )
                pruned_leases = max(0, cur.rowcount)
            except sqlite3.OperationalError:
                pass
            try:
                conn.execute("PRAGMA optimize;")
            except sqlite3.OperationalError:
                pass
        return {
            "pruned_audit": pruned_audit,
            "pruned_diag": pruned_diag,
            "pruned_source_executions": pruned_exec,
            "pruned_watchdog_events": pruned_watchdog,
            "pruned_mail_leases": pruned_leases,
        }

    def _record_db_metric(self, duration_ms: float, busy_error: bool = False) -> None:
        with self._db_metrics_lock:
            metrics = self._db_metrics
            metrics["connections"] = int(metrics["connections"]) + 1
            metrics["total_ms"] = float(metrics["total_ms"]) + duration_ms
            metrics["max_ms"] = max(float(metrics["max_ms"]), duration_ms)
            if duration_ms >= 100.0:
                metrics["slow_connections"] = int(metrics["slow_connections"]) + 1
            if busy_error:
                metrics["busy_errors"] = int(metrics["busy_errors"]) + 1

    @staticmethod
    def _inspect_sqlite_storage(db_path: Path) -> dict[str, int]:
        """Read live file size and SQLite page/freelist stats without mutating connection pool metrics."""
        stats = {
            "size_bytes": 0,
            "page_size": 0,
            "page_count": 0,
            "freelist_pages": 0,
            "freelist_bytes": 0,
        }
        try:
            if not db_path.exists():
                return stats
            size_bytes = int(os.stat(db_path).st_size)
            wal_path = Path(f"{db_path}-wal")
            try:
                if wal_path.exists():
                    size_bytes += int(os.stat(wal_path).st_size)
            except OSError:
                pass
            stats["size_bytes"] = max(0, size_bytes)
        except OSError:
            return stats

        conn: sqlite3.Connection | None = None
        try:
            conn = sqlite3.connect(str(db_path), timeout=2.0, check_same_thread=False)
            conn.execute("PRAGMA busy_timeout=2000;")
            ps_row = conn.execute("PRAGMA page_size;").fetchone()
            pc_row = conn.execute("PRAGMA page_count;").fetchone()
            fl_row = conn.execute("PRAGMA freelist_count;").fetchone()
            page_size = max(0, int(ps_row[0])) if ps_row and ps_row[0] is not None else 0
            page_count = max(0, int(pc_row[0])) if pc_row and pc_row[0] is not None else 0
            freelist_pages = max(0, int(fl_row[0])) if fl_row and fl_row[0] is not None else 0
            stats["page_size"] = page_size
            stats["page_count"] = page_count
            stats["freelist_pages"] = freelist_pages
            stats["freelist_bytes"] = freelist_pages * page_size
        except Exception:
            pass
        finally:
            if conn is not None:
                try:
                    conn.close()
                except Exception:
                    pass
        return stats

    @classmethod
    def _vacuum_sqlite_file(
        cls,
        db_path: Path,
        *,
        pre_stats: dict[str, int] | None = None,
    ) -> dict[str, Any]:
        if not db_path.exists():
            return {
                "exists": False,
                "before_size_bytes": 0,
                "after_size_bytes": 0,
                "reclaimed_bytes": 0,
                "before_page_count": 0,
                "after_page_count": 0,
                "before_freelist_pages": 0,
                "after_freelist_pages": 0,
                "before_freelist_bytes": 0,
                "after_freelist_bytes": 0,
            }
        drained = cls._inspect_sqlite_storage(db_path)
        before_size = max(
            int(pre_stats["size_bytes"]) if pre_stats is not None else 0,
            drained["size_bytes"],
        )
        before_page_count = drained["page_count"]
        before_freelist_pages = drained["freelist_pages"]
        before_freelist_bytes = drained["freelist_bytes"]

        conn = sqlite3.connect(
            str(db_path),
            timeout=15.0,
            isolation_level=None,
            check_same_thread=False,
        )
        try:
            conn.execute(f"PRAGMA busy_timeout={_DEFAULT_BUSY_TIMEOUT_MS};")
            conn.execute("VACUUM;")
            conn.execute("PRAGMA optimize;")
            try:
                cur_jm = str((conn.execute("PRAGMA journal_mode;").fetchone() or [""])[0]).strip().lower()
                if cur_jm == "wal":
                    conn.execute("PRAGMA wal_checkpoint(TRUNCATE);")
            except sqlite3.OperationalError:
                pass
        finally:
            conn.close()

        after = cls._inspect_sqlite_storage(db_path)
        return {
            "exists": True,
            "before_size_bytes": before_size,
            "after_size_bytes": after["size_bytes"],
            "reclaimed_bytes": max(0, before_size - after["size_bytes"]),
            "before_page_count": before_page_count,
            "after_page_count": after["page_count"],
            "before_freelist_pages": before_freelist_pages,
            "after_freelist_pages": after["freelist_pages"],
            "before_freelist_bytes": before_freelist_bytes,
            "after_freelist_bytes": after["freelist_bytes"],
        }

    def compact_database(self, *, include_mail_vault: bool = True) -> dict[str, Any]:
        """Run SQLite VACUUM + PRAGMA optimize safely by draining and resetting pooled connections."""
        if int(getattr(self._tls, "active_depth", 0) or 0) > 0:
            raise RuntimeError("不能在活动数据库事务中执行 VACUUM 压缩")
        started = time.perf_counter()
        with self._lock:
            main_pre = self._inspect_sqlite_storage(self.db_path)
            mail_pre = self._inspect_sqlite_storage(self.mail_vault_path) if include_mail_vault else None
            with self.suspend_connections_for_swap():
                main_res = self._vacuum_sqlite_file(self.db_path, pre_stats=main_pre)
                mail_res: dict[str, Any] | None = None
                if include_mail_vault:
                    mail_res = self._vacuum_sqlite_file(self.mail_vault_path, pre_stats=mail_pre)
                    if mail_res["exists"]:
                        try:
                            os.chmod(self.mail_vault_path, 0o600)
                        except OSError:
                            pass
        elapsed_ms = round((time.perf_counter() - started) * 1000.0, 2)
        mail_before_size = int(mail_res["before_size_bytes"]) if mail_res else 0
        mail_after_size = int(mail_res["after_size_bytes"]) if mail_res else 0
        mail_reclaimed = int(mail_res["reclaimed_bytes"]) if mail_res else 0
        mail_before_fl_pages = int(mail_res["before_freelist_pages"]) if mail_res else 0
        mail_after_fl_pages = int(mail_res["after_freelist_pages"]) if mail_res else 0
        mail_before_fl_bytes = int(mail_res["before_freelist_bytes"]) if mail_res else 0
        mail_after_fl_bytes = int(mail_res["after_freelist_bytes"]) if mail_res else 0
        return {
            "ok": True,
            "duration_ms": elapsed_ms,
            "before_size_bytes": int(main_res["before_size_bytes"]) + mail_before_size,
            "after_size_bytes": int(main_res["after_size_bytes"]) + mail_after_size,
            "reclaimed_bytes": int(main_res["reclaimed_bytes"]) + mail_reclaimed,
            "before_freelist_pages": int(main_res["before_freelist_pages"]) + mail_before_fl_pages,
            "after_freelist_pages": int(main_res["after_freelist_pages"]) + mail_after_fl_pages,
            "before_freelist_bytes": int(main_res["before_freelist_bytes"]) + mail_before_fl_bytes,
            "after_freelist_bytes": int(main_res["after_freelist_bytes"]) + mail_after_fl_bytes,
            "main": main_res,
            "mail_vault": mail_res,
        }

    def get_db_metrics(self) -> dict[str, float | int | str]:
        with self._db_metrics_lock:
            metrics: dict[str, float | int | str] = dict(self._db_metrics)
        connections = int(metrics["connections"])
        metrics["avg_ms"] = round(float(metrics["total_ms"]) / connections, 2) if connections else 0.0
        metrics["total_ms"] = round(float(metrics["total_ms"]), 2)
        metrics["max_ms"] = round(float(metrics["max_ms"]), 2)
        metrics["journal_mode"] = str(getattr(self, "_journal_mode", "delete"))
        if getattr(self, "_db_fs_type", ""):
            metrics["fs_type"] = str(self._db_fs_type)
        main_stats = self._inspect_sqlite_storage(self.db_path)
        mail_stats = self._inspect_sqlite_storage(self.mail_vault_path)
        metrics["db_size_bytes"] = main_stats["size_bytes"]
        metrics["page_size"] = main_stats["page_size"]
        metrics["page_count"] = main_stats["page_count"]
        metrics["freelist_pages"] = main_stats["freelist_pages"]
        metrics["freelist_bytes"] = main_stats["freelist_bytes"]
        metrics["mail_vault_size_bytes"] = mail_stats["size_bytes"]
        metrics["mail_vault_freelist_bytes"] = mail_stats["freelist_bytes"]
        return metrics

    def _open_mail_vault_conn(self) -> sqlite3.Connection:
        if not self.mail_vault_path.exists():
            fd = os.open(str(self.mail_vault_path), os.O_WRONLY | os.O_CREAT, 0o600)
            os.close(fd)
        conn = sqlite3.connect(str(self.mail_vault_path), timeout=15.0, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        conn.execute(f"PRAGMA busy_timeout={_DEFAULT_BUSY_TIMEOUT_MS};")
        conn.execute("PRAGMA synchronous=NORMAL;")
        conn.execute("PRAGMA temp_store=MEMORY;")
        conn.execute("PRAGMA cache_size=-4000;")
        return conn

    def _evict_mail_holder(self, holder: _PooledSqliteConn) -> None:
        if getattr(self._tls, "mail_holder", None) is holder:
            self._tls.mail_holder = None
        with self._conn_pool_lock:
            self._open_mail_conns.discard(holder)
        holder.close()

    @contextmanager
    def _connect_mail_vault(self) -> Iterator[sqlite3.Connection]:
        pooled = False
        holder: _PooledSqliteConn | None = None
        conn: sqlite3.Connection | None = None
        tid = threading.get_ident()
        with self._conn_pool_cond:
            while self._pool_suspended and self._swap_owner_tid != tid:
                self._conn_pool_cond.wait()
            self._active_conns += 1
            pool_suspended_for_self = self._pool_suspended
        self._tls.active_depth = int(getattr(self._tls, "active_depth", 0) or 0) + 1
        cur_holder: _PooledSqliteConn | None = getattr(self._tls, "mail_holder", None)
        can_pool = (
            sqlite3.connect is _ORIG_SQLITE_CONNECT
            and not pool_suspended_for_self
            and not (cur_holder is not None and cur_holder.in_use)
        )
        try:
            try:
                if can_pool:
                    cur_db_id = self._mail_vault_file_id()
                    with self._conn_pool_lock:
                        open_gen = self._conn_generation
                        if (
                            cur_holder is not None
                            and not cur_holder.closed
                            and cur_holder.gen == open_gen
                            and cur_db_id is not None
                            and cur_holder.db_id == cur_db_id
                        ):
                            holder = cur_holder
                            holder.in_use = True
                    if holder is None:
                        if cur_holder is not None:
                            self._evict_mail_holder(cur_holder)
                        raw_conn = self._open_mail_vault_conn()
                        opened_db_id = self._mail_vault_file_id()
                        if cur_db_id is not None and opened_db_id is not None and cur_db_id != opened_db_id:
                            open_gen = -1
                        with self._conn_pool_lock:
                            holder = _PooledSqliteConn(raw_conn, open_gen, opened_db_id)
                            holder.in_use = True
                            self._open_mail_conns.add(holder)
                        self._tls.mail_holder = holder
                    conn = holder.conn
                    pooled = True
                    with conn:
                        yield conn
                else:
                    conn = self._open_mail_vault_conn()
                    with conn:
                        yield conn
            except sqlite3.DatabaseError as exc:
                msg = str(exc).lower()
                if pooled and holder is not None and ("closed" in msg or "malformed" in msg or "disk i/o" in msg):
                    self._evict_mail_holder(holder)
                raise
        finally:
            if pooled and holder is not None:
                stale = False
                with self._conn_pool_cond:
                    holder.in_use = False
                    if holder.gen != self._conn_generation or self._pool_suspended:
                        stale = True
                        self._open_mail_conns.discard(holder)
                if stale:
                    if getattr(self._tls, "mail_holder", None) is holder:
                        self._tls.mail_holder = None
                    holder.close()
            elif conn is not None:
                conn.close()
            self._tls.active_depth = max(0, int(getattr(self._tls, "active_depth", 1) or 1) - 1)
            with self._conn_pool_cond:
                self._active_conns = max(0, self._active_conns - 1)
                if self._pool_suspended:
                    self._conn_pool_cond.notify_all()

    def _init_mail_vault(self) -> None:
        with self._lock:
            if not self.mail_vault_path.exists():
                fd = os.open(str(self.mail_vault_path), os.O_WRONLY | os.O_CREAT, 0o600)
                os.close(fd)
            self._configure_sqlite_journal(self.mail_vault_path)
            with self._connect_mail_vault() as vconn:
                vconn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS mail_credentials (
                        email TEXT PRIMARY KEY,
                        kind TEXT NOT NULL,
                        cred_json TEXT NOT NULL,
                        updated_at REAL NOT NULL
                    );
                    """
                )
            os.chmod(self.mail_vault_path, 0o600)

            # One-time migration of legacy mail_credentials from secrets.json into indexed mail_vault.db
            secrets = self._read_secrets()
            legacy_creds = secrets.get("mail_credentials")
            if isinstance(legacy_creds, dict) and legacy_creds:
                now = time.time()
                rows = [
                    (
                        str(addr).strip().lower(),
                        str(cred.get("kind") or "microsoft"),
                        json.dumps(cred, ensure_ascii=False),
                        now,
                    )
                    for addr, cred in legacy_creds.items()
                    if isinstance(cred, dict) and str(addr).strip()
                ]
                if rows:
                    with self._connect_mail_vault() as vconn:
                        vconn.executemany(
                            """
                            INSERT INTO mail_credentials (email, kind, cred_json, updated_at)
                            VALUES (?, ?, ?, ?)
                            ON CONFLICT(email) DO UPDATE SET
                                kind=excluded.kind,
                                cred_json=excluded.cred_json,
                                updated_at=excluded.updated_at
                            """,
                            rows,
                        )
                secrets["mail_credentials"] = {}
                self._write_secrets(secrets)

    def _init_db(self) -> None:
        from .executions import init_execution_schema
        from .knowledge import init_knowledge_schema
        from .project_service import init_project_schema

        with self._lock:
            _, fs_type = self._is_wal_safe_filesystem(self.db_path)
            self._db_fs_type = fs_type
            self._journal_mode = self._configure_sqlite_journal(self.db_path)
        with self._lock, self._connect() as conn:
            if conn.execute("PRAGMA quick_check(1)").fetchone()[0] != "ok":
                raise sqlite3.DatabaseError("SQLite integrity check failed before startup; restore a verified backup")
            init_host_state_db(conn)
            init_execution_schema(conn)
            init_project_schema(conn)
            init_knowledge_schema(conn)

    @staticmethod
    def _insert_audit_in_conn(
        conn: sqlite3.Connection, category: str, action: str, detail: dict[str, Any], ts: float | None = None
    ) -> None:
        conn.execute(
            "INSERT INTO audit_logs (ts, category, action, detail_json) VALUES (?, ?, ?, ?)",
            (time.time() if ts is None else ts, category, action, json.dumps(detail, ensure_ascii=False)),
        )

    def log_audit(self, category: str, action: str, detail: dict[str, Any]) -> None:
        with self._lock, self._connect() as conn:
            self._insert_audit_in_conn(conn, category, action, detail)

    def _collect_audit_redaction_pairs(self) -> list[tuple[str, str]]:
        """Gather vault, proposal, and system secrets for defense-in-depth audit log redaction."""
        pairs: list[tuple[str, str]] = [
            (eid, sec)
            for eid, sec in self.require_redaction_pairs()
            if len(sec) >= AUDIT_MIN_REDACT_SECRET_LEN
        ]
        seen_vals: set[str] = {sec for _, sec in pairs}

        def _add(val: Any) -> None:
            s = str(val or "").strip()
            if len(s) >= AUDIT_MIN_REDACT_SECRET_LEN and s not in seen_vals:
                seen_vals.add(s)
                pairs.append(("", s))

        with self._lock, self._connect() as conn:
            prop_rows = conn.execute(
                "SELECT secret_enc FROM approval_proposals WHERE secret_enc <> ''"
            ).fetchall()
        for r in prop_rows:
            enc = str(r["secret_enc"] or "")
            if not enc:
                continue
            try:
                _add(self.decrypt_secret(enc))
            except ValueError as exc:
                raise RedactionUnavailable from exc

        def _read_field(value: Any) -> str:
            plain, _, unreadable = self._inspect_encrypted_field(value)
            if unreadable:
                raise RedactionUnavailable
            return plain

        sec_data = self._read_secrets(strict=True)
        if isinstance(sec_data, dict):
            notif = sec_data.get("notifications")
            if isinstance(notif, dict):
                for field in (
                    "webhook_url_enc",
                    "signing_secret_enc",
                    "bot_token_enc",
                    "feishu_app_secret_enc",
                    "feishu_verification_token_enc",
                    "feishu_encrypt_key_enc",
                ):
                    _add(_read_field(notif.get(field)))
            providers = sec_data.get("providers")
            if isinstance(providers, dict):
                for pkey in providers.values():
                    plain_blob = _read_field(pkey)
                    for single_key in parse_api_keys(plain_blob):
                        _add(single_key)
            _add(_read_field(sec_data.get("yescaptcha_client_key")))
            _add(_read_field(sec_data.get("icloud_prime_token")))
            masters = sec_data.get("icloud_masters")
            if isinstance(masters, dict):
                for item in masters.values():
                    if isinstance(item, dict):
                        _add(_read_field(item.get("app_password")))
            cf_providers = sec_data.get("cf_temp_email_providers")
            if isinstance(cf_providers, dict):
                for item in cf_providers.values():
                    if isinstance(item, dict):
                        for field in ("admin_password_enc", "site_password_enc"):
                            _add(_read_field(item.get(field)))
            proxies = sec_data.get("proxies")
            if isinstance(proxies, dict):
                for pval in proxies.values():
                    s_val = str(pval or "").strip()
                    if "@" in s_val:
                        _add(s_val)
        return pairs

    def list_audit_logs(
        self,
        *,
        category: str = "",
        action: str = "",
        query: str = "",
        limit: int = 60,
        offset: int = 0,
    ) -> dict[str, Any]:
        cat_val = (category or "").strip()
        act_val = (action or "").strip()
        q_val = (query or "").strip()
        safe_limit = max(1, min(int(limit or 60), 200))
        safe_offset = max(0, min(int(offset or 0), 1_000_000))
        clauses: list[str] = []
        params: list[Any] = []
        if cat_val:
            clauses.append("category = ?")
            params.append(cat_val)
        if act_val:
            clauses.append("action = ?")
            params.append(act_val)
        where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""

        with self._lock, self._connect() as conn:
            cats = [
                str(r["category"])
                for r in conn.execute(
                    "SELECT DISTINCT category FROM audit_logs WHERE category <> '' ORDER BY category ASC"
                ).fetchall()
            ]
            if not q_val:
                total = int(conn.execute(f"SELECT COUNT(*) FROM audit_logs {where_sql}", params).fetchone()[0])
                rows = conn.execute(
                    f"""
                    SELECT id, ts, category, action, detail_json
                    FROM audit_logs
                    {where_sql}
                    ORDER BY ts DESC, id DESC
                    LIMIT ? OFFSET ?
                    """,
                    [*params, safe_limit, safe_offset],
                ).fetchall()
            else:
                # Never filter against unredacted detail_json in SQL (prevents raw-secret search oracle
                # and avoids SQLite LIKE wildcard ambiguity on '_' and '%').
                rows = conn.execute(
                    f"""
                    SELECT id, ts, category, action, detail_json
                    FROM audit_logs
                    {where_sql}
                    ORDER BY ts DESC, id DESC
                    LIMIT 10000
                    """,
                    params,
                ).fetchall()
                total = 0

        if not rows:
            return {"logs": [], "total": 0 if q_val else total, "categories": cats}

        try:
            secret_pairs = self._collect_audit_redaction_pairs()
        except (RedactionUnavailable, OSError, ValueError, sqlite3.Error):
            _logger.warning("Audit details hidden because redaction data is unavailable")
            secret_pairs = None
        raw_details: list[dict[str, Any]] = []
        for r in rows:
            if secret_pairs is None:
                raw_details.append({"redacted": True})
                continue
            detail = self._json_load(r["detail_json"], {})
            if not isinstance(detail, dict):
                detail = {"value": detail}
            raw_details.append(detail)
        # Redact all parsed detail dicts in ONE batched call so secret variants & TOTP
        # parsing are built once per query rather than once per audit row.
        redacted_details: list[dict[str, Any]] = redact_secret_values(
            raw_details,
            secret_pairs or [],
            min_len=AUDIT_MIN_REDACT_SECRET_LEN,
            apply_patterns=True,
        )
        if not q_val:
            logs: list[dict[str, Any]] = [
                {
                    "id": int(r["id"]),
                    "ts": float(r["ts"]),
                    "category": str(r["category"]),
                    "action": str(r["action"]),
                    "detail": detail,
                }
                for r, detail in zip(rows, redacted_details)
            ]
            return {"logs": logs, "total": total, "categories": cats}

        q_lower = q_val.lower()
        matched: list[dict[str, Any]] = []
        for r, detail in zip(rows, redacted_details):
            cat_s = str(r["category"])
            act_s = str(r["action"])
            detail_s = json.dumps(detail, ensure_ascii=False).lower()
            if q_lower in cat_s.lower() or q_lower in act_s.lower() or q_lower in detail_s:
                matched.append(
                    {
                        "id": int(r["id"]),
                        "ts": float(r["ts"]),
                        "category": cat_s,
                        "action": act_s,
                        "detail": detail,
                    }
                )
        return {
            "logs": matched[safe_offset : safe_offset + safe_limit],
            "total": len(matched),
            "categories": cats,
        }

    @staticmethod
    def _clean_nonneg_int(raw: Any, *, cap: int = 10_000_000) -> int:
        if isinstance(raw, bool) or raw is None or raw == "":
            return 0
        try:
            val = int(raw)
        except (TypeError, ValueError):
            return 0
        return max(0, min(val, cap))

    @staticmethod
    def _clean_nonneg_float(raw: Any, *, cap: float = 10_000.0) -> float:
        if isinstance(raw, bool) or raw is None or raw == "":
            return 0.0
        try:
            val = float(raw)
        except (TypeError, ValueError):
            return 0.0
        if not math.isfinite(val) or val < 0:
            return 0.0
        return min(round(val, 6), cap)

    # --- AI Providers CRUD ---
    def upsert_provider(
        self,
        *,
        name: str,
        protocol: str,
        base_url: str,
        model: str,
        models: list[str] | None = None,
        model_configs: dict[str, dict[str, Any]] | None = None,
        api_key: str = "",
        api_keys: list[str] | None = None,
        key_meta: dict[str, dict[str, Any]] | None = None,
        extra_headers: dict[str, str] | None = None,
        proxy_url: str = "",
        max_tokens: int = 0,
        context_window: int = 0,
        input_price_per_1m: float = 0.0,
        output_price_per_1m: float = 0.0,
        is_default: bool = False,
        is_vision: bool = False,
        vision_model: str | None = None,
        is_utility: bool | None = None,
        utility_model: str | None = None,
        is_judge: bool | None = None,
        judge_model: str | None = None,
        reasoning_effort: str = "",
        reasoning_efforts: list[str] | None = None,
        provider_id: str = "",
    ) -> dict[str, Any]:
        from .judge_client import is_judge_only_protocol
        from .llm_key_pool import provider_key_id
        from .state_providers import normalize_provider_key_meta, normalize_provider_models, split_provider_model_ref

        base_pid, _ = split_provider_model_ref(provider_id)
        pid = base_pid or f"prov_{uuid.uuid4().hex[:10]}"
        now = time.time()
        clean_proto = protocol.strip()
        judge_only = is_judge_only_protocol(clean_proto)
        if judge_only and (is_default or is_vision or is_utility is True):
            raise ValueError("TypeSafe System One 仅支持作为判断模型，不能设为默认主模型、视觉辅助或轻量辅助模型。")
        headers_json = json.dumps(extra_headers or {}, ensure_ascii=False)
        clean_effort = normalize_reasoning_effort_token(reasoning_effort)
        clean_efforts = normalize_reasoning_efforts(reasoning_efforts) if reasoning_efforts is not None else []
        if clean_efforts and clean_effort and clean_effort not in clean_efforts:
            raise ValueError(
                f"所选思考强度 `{clean_effort}` 不在该模型供应商声明的选项中（{', '.join(clean_efforts)}）"
            )
        efforts_json = json.dumps(clean_efforts, ensure_ascii=False)

        existing = self.get_provider(pid) if base_pid else None
        in_models = (
            models
            if models is not None
            else (
                existing.get("models")
                if (existing and existing.get("model") == model.strip() and existing.get("models"))
                else []
            )
        )
        in_mcfg = (
            model_configs
            if model_configs is not None
            else (existing.get("model_configs") if existing else {})
        )
        clean_primary_model, norm_models, norm_mcfg = normalize_provider_models(model, in_models, in_mcfg)
        if not clean_primary_model:
            raise ValueError("模型不能为空")

        clean_ctx = 0 if judge_only else self._clean_nonneg_int(context_window, cap=10_000_000)
        if not judge_only:
            primary_cfg = norm_mcfg.get(clean_primary_model)
            if isinstance(primary_cfg, dict) and int(primary_cfg.get("context_window") or 0) > 0:
                # Per-model config is the source of truth; keep legacy column mirrored to primary model.
                clean_ctx = int(primary_cfg["context_window"])
            elif clean_ctx > 0:
                # Legacy API caller provided top-level context_window: bind it to the primary model.
                norm_mcfg.setdefault(clean_primary_model, {})["context_window"] = clean_ctx
        models_json = json.dumps(norm_models, ensure_ascii=False)
        mcfg_json = json.dumps(norm_mcfg, ensure_ascii=False)

        # 0 means "not specified": preserve the existing budget when editing the same model.
        requested_max = int(max_tokens or 0)
        if requested_max <= 0:
            if existing and existing["model"] == clean_primary_model:
                requested_max = int(existing.get("max_tokens") or 0)
            requested_max = requested_max if requested_max > 0 else DEFAULT_MAX_TOKENS
        requested_max = resolve_max_tokens({"max_tokens": requested_max})
        clean_in_price = self._clean_nonneg_float(input_price_per_1m, cap=10_000.0)
        clean_out_price = self._clean_nonneg_float(output_price_per_1m, cap=10_000.0)
        merged_keys = validate_provider_api_keys(parse_api_keys([*(api_keys or []), api_key]))

        with self._lock:
            secrets = self._read_secrets()
            existing_saved_keys = self._decrypt_provider_keys(secrets.get("providers", {}).get(pid, ""))
            if not merged_keys and existing_saved_keys:
                with self._connect() as conn:
                    existing_row = conn.execute(
                        "SELECT protocol, base_url, proxy_url, extra_headers_json FROM ai_providers WHERE id = ?",
                        (pid,),
                    ).fetchone()
                if existing_row is not None:
                    old_proto = str(existing_row["protocol"] or "").strip().lower()
                    old_base = str(existing_row["base_url"] or "").strip().rstrip("/")
                    old_proxy = str(existing_row["proxy_url"] or "").strip()
                    try:
                        old_headers = json.loads(existing_row["extra_headers_json"] or "{}")
                        if not isinstance(old_headers, dict):
                            old_headers = {}
                    except Exception:
                        old_headers = {}
                    new_proto = clean_proto.lower()
                    new_base = base_url.strip().rstrip("/")
                    new_proxy = proxy_url.strip()
                    new_headers = dict(extra_headers or {})
                    if (
                        new_proto != old_proto
                        or new_base != old_base
                        or new_proxy != old_proxy
                        or (bool(new_headers) and new_headers != old_headers)
                    ):
                        raise ValueError(
                            "已修改 Base URL、协议类型、代理地址或自定义请求头，请重新输入 API Key 后再保存，以防密钥发送至新地址。"
                        )
            effective_keys = merged_keys if merged_keys else existing_saved_keys
            if merged_keys:
                secrets["providers"][pid] = self.encrypt_secret("\n".join(merged_keys))
            elif pid not in secrets["providers"]:
                secrets["providers"][pid] = ""
            self._write_secrets(secrets)

            valid_kids = {provider_key_id(k) for k in effective_keys if k}
            base_kmeta = (
                key_meta
                if key_meta is not None
                else (existing.get("key_meta") if isinstance(existing, dict) else {})
            )
            norm_kmeta = normalize_provider_key_meta(base_kmeta, valid_key_ids=valid_kids)
            kmeta_json = json.dumps(norm_kmeta, ensure_ascii=False)

            def _resolve_role_model(raw_rm: str | None, existing_rm: str, enabled: bool) -> str:
                if not enabled:
                    return ""
                cand = (existing_rm if raw_rm is None else str(raw_rm or "")).strip()
                if cand and cand in norm_models:
                    return cand
                return ""

            eff_vision_on = False if judge_only else bool(is_vision)
            eff_util_on = False if judge_only else (bool(existing.get("is_utility")) if (is_utility is None and existing) else bool(is_utility))
            eff_judge_on = bool(existing.get("is_judge")) if (is_judge is None and existing) else bool(is_judge)
            clean_vision_model = _resolve_role_model(
                vision_model, str((existing or {}).get("vision_model") or ""), eff_vision_on
            )
            clean_utility_model = _resolve_role_model(
                utility_model, str((existing or {}).get("utility_model") or ""), eff_util_on
            )
            clean_judge_model = _resolve_role_model(
                judge_model, str((existing or {}).get("judge_model") or ""), eff_judge_on
            )

            with self._connect() as conn:
                non_judge_count = conn.execute(
                    "SELECT COUNT(*) FROM ai_providers WHERE LOWER(protocol) != 'typesafe_systemone'"
                ).fetchone()[0]
                make_def = 0 if judge_only else (1 if (is_default or non_judge_count == 0) else 0)
                if make_def:
                    conn.execute("UPDATE ai_providers SET is_default = 0")
                if is_utility is True:
                    conn.execute("UPDATE ai_providers SET is_utility = 0, utility_model = '' WHERE id != ?", (pid,))
                if is_judge is True:
                    conn.execute("UPDATE ai_providers SET is_judge = 0, judge_model = '' WHERE id != ?", (pid,))
                insert_util = 0 if judge_only else (1 if is_utility else 0)
                update_util_arg = 0 if judge_only else (None if is_utility is None else (1 if is_utility else 0))
                insert_judge = 1 if is_judge else 0
                update_judge_arg = None if is_judge is None else (1 if is_judge else 0)
                conn.execute(
                    """
                    INSERT INTO ai_providers (
                        id, name, protocol, base_url, model, models_json, model_configs_json, key_meta_json,
                        extra_headers_json, proxy_url, temperature, max_tokens, context_window,
                        input_price_per_1m, output_price_per_1m,
                        is_vision, vision_model, is_utility, utility_model, is_judge, judge_model,
                        is_default, reasoning_effort, reasoning_efforts_json, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(id) DO UPDATE SET
                        name=excluded.name,
                        protocol=excluded.protocol,
                        base_url=excluded.base_url,
                        model=excluded.model,
                        models_json=excluded.models_json,
                        model_configs_json=excluded.model_configs_json,
                        key_meta_json=excluded.key_meta_json,
                        extra_headers_json=excluded.extra_headers_json,
                        proxy_url=excluded.proxy_url,
                        temperature=excluded.temperature,
                        max_tokens=excluded.max_tokens,
                        context_window=excluded.context_window,
                        input_price_per_1m=excluded.input_price_per_1m,
                        output_price_per_1m=excluded.output_price_per_1m,
                        is_vision=excluded.is_vision,
                        vision_model=excluded.vision_model,
                        is_utility=CASE WHEN ? IS NULL THEN ai_providers.is_utility ELSE ? END,
                        utility_model=excluded.utility_model,
                        is_judge=CASE WHEN ? IS NULL THEN ai_providers.is_judge ELSE ? END,
                        judge_model=excluded.judge_model,
                        is_default=CASE
                            WHEN LOWER(excluded.protocol) = 'typesafe_systemone' THEN 0
                            WHEN excluded.is_default=1 THEN 1
                            ELSE ai_providers.is_default
                        END,
                        reasoning_effort=excluded.reasoning_effort,
                        reasoning_efforts_json=excluded.reasoning_efforts_json
                    """,
                    (
                        pid,
                        name.strip(),
                        clean_proto,
                        base_url.strip().rstrip("/"),
                        clean_primary_model,
                        models_json,
                        mcfg_json,
                        kmeta_json,
                        headers_json,
                        proxy_url.strip(),
                        0.0,
                        requested_max,
                        clean_ctx,
                        clean_in_price,
                        clean_out_price,
                        1 if eff_vision_on else 0,
                        clean_vision_model,
                        insert_util,
                        clean_utility_model,
                        insert_judge,
                        clean_judge_model,
                        make_def,
                        clean_effort,
                        efforts_json,
                        now,
                        update_util_arg,
                        update_util_arg,
                        update_judge_arg,
                        update_judge_arg,
                    ),
                )
        self.log_audit(
            "ai_provider",
            "upsert",
            {"provider_id": pid, "name": name, "protocol": protocol, "model": clean_primary_model, "models_count": len(norm_models)},
        )
        return self.get_provider(pid, include_secret=False)  # type: ignore[return-value]

    # --- Vault / Document / Proposal Constants & Overview ---
    VAULT_KINDS = ("account", "api_key", "token", "cookie", "totp", "bank_card")
    VAULT_STATUSES = ("active", "review", "expired")
    VAULT_SOURCES = ("manual", "agent", "source_exec", "backup")
    CONFIDENCE_LEVELS = ("low", "medium", "high")
    PROPOSAL_KINDS = ("document", "credential", "source_code")
    PROPOSAL_STATUSES = ("pending", "approved", "rejected")

    @staticmethod
    def _json_load(raw: Any, fallback: Any) -> Any:
        return json_load(raw, fallback)

    def overview_counts(self) -> dict[str, int]:
        now = time.time()
        local_midnight = time.mktime(time.localtime(now)[:3] + (0, 0, 0, 0, 0, -1))
        with self._lock, self._connect() as conn:
            row = conn.execute(
                """
                SELECT
                    (SELECT COUNT(*) FROM agent_runs
                        WHERE is_archived = 0 AND status IN ('running', 'waiting_for_human')) AS runs_active,
                    (SELECT COUNT(*) FROM agent_runs
                        WHERE created_at >= ? OR updated_at >= ?) AS runs_today,
                    (SELECT COUNT(*) FROM agent_runs) AS runs_total,
                    (SELECT COUNT(*) FROM approval_proposals WHERE status = 'pending') AS pending_approvals,
                    (SELECT COUNT(*) FROM research_documents) AS documents,
                    (SELECT COUNT(*) FROM source_scripts) AS source_scripts,
                    (SELECT COUNT(*) FROM vault_entries) AS vault_entries,
                    (SELECT COUNT(DISTINCT site) FROM vault_entries) AS vault_sites
                """,
                (local_midnight, local_midnight),
            ).fetchone()
        return {
            "runs_active": int(row["runs_active"] or 0),
            "runs_today": int(row["runs_today"] or 0),
            "runs_total": int(row["runs_total"] or 0),
            "pending_approvals": int(row["pending_approvals"] or 0),
            "documents": int(row["documents"] or 0),
            "source_scripts": int(row["source_scripts"] or 0),
            "vault_entries": int(row["vault_entries"] or 0),
            "vault_sites": int(row["vault_sites"] or 0),
        }

    _GENERIC_SOURCE_FILENAMES = frozenset({
        "script.py",
        "main.py",
        "index.js",
        "script.sh",
        "script.js",
        "script.ts",
        "script.txt",
    })


__all__ = [
    "AUDIT_MIN_REDACT_SECRET_LEN",
    "DATA_DIR",
    "DB_PATH",
    "DEFAULT_ICLOUD_PRIME_URL",
    "HostStateStore",
    "MIN_REDACT_SECRET_LEN",
    "PROJECT_ROOT",
    "SANDBOX_HOST_ROOT",
    "SECRETS_PATH",
    "SUPPORTED_PROXY_PROTOCOLS",
    "VAULT_KEY_ENV",
    "VAULT_KEY_FILENAME",
    "VAULT_NONCE_LEN",
    "VAULT_PREFIX",
    "VAULT_TAG_LEN",
    "build_secret_redactor",
    "json_load",
    "mask_secret",
    "mask_totp_secret",
    "normalize_icloud_prime_url",
    "parse_api_keys",
    "parse_proxy_pool_line",
    "redact_secret_values",
    "validate_icloud_prime_token",
    "validate_provider_api_keys",
]
