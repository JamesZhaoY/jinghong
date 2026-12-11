"""Session-cookie authentication for the jinghong Web Console.

Deliberately dependency-free (stdlib `hashlib.scrypt` + HMAC) so the web image never
changes its Docker fingerprint and in-app hot updates keep working.

Threat model: the console is served over HTTPS by the bundled Caddy reverse proxy, so
cookies are HttpOnly + Secure + SameSite=Lax. Credentials live in the 0600
`data/secrets.json` next to the state DB; session ids are stored only as SHA-256
hashes in SQLite, so reading the DB does not hand out live cookies.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import secrets
import threading
import time
from collections import deque
from typing import Any, Iterable

COOKIE_NAME = "jh_sid"
SESSION_TTL = 7 * 24 * 3600
SESSION_TTL_REMEMBER = 30 * 24 * 3600
TOUCH_INTERVAL = 3600
LOGIN_WINDOW = 15 * 60
LOGIN_MAX_FAILURES = 10
LOCKOUT_SECONDS = 15 * 60
FAILURE_DELAY = 0.35
MIN_PASSWORD_LEN = 8
MAX_PASSWORD_LEN = 256
MAX_USERNAME_LEN = 64

# Paths reachable without a session. Everything else needs one.
PUBLIC_EXACT = {
    "/login",
    "/api/auth/session",
    "/api/auth/login",
    "/api/auth/setup",
    # Caddy's on-demand TLS hook. It must be reachable without a session (no cookie
    # exists yet at that point) and it only answers a boolean, never any data.
    "/api/tls/allow",
    "/favicon.ico",
    "/manifest.webmanifest",
}
PUBLIC_PREFIXES = ("/static/",)

# Legacy API that predates auth; kept public only when explicitly asked for.
_DISABLED_ENV = "JINGHONG_AUTH_DISABLED"


def auth_disabled() -> bool:
    return os.environ.get(_DISABLED_ENV, "").strip().lower() in {"1", "true", "yes", "on"}


def _now() -> float:
    return time.time()


def _sha256_hex(val: str) -> str:
    return hashlib.sha256(val.encode("utf-8")).hexdigest()


def hash_password(password: str, *, salt: str | None = None, n: int = 2**14) -> dict[str, Any]:
    salt = salt or secrets.token_hex(16)
    digest = hashlib.scrypt(
        password.encode("utf-8"),
        salt=salt.encode("utf-8"),
        n=n,
        r=8,
        p=1,
        dklen=32,
    )
    return {"salt": salt, "hash": digest.hex(), "scrypt_n": n}


def verify_password(password: str, record: dict[str, Any]) -> bool:
    try:
        salt = str(record.get("salt") or "")
        expected = str(record.get("hash") or "")
        n = int(record.get("scrypt_n") or 2**14)
    except Exception:
        return False
    if not salt or not expected:
        return False
    try:
        actual = hashlib.scrypt(
            password.encode("utf-8"), salt=salt.encode("utf-8"), n=n, r=8, p=1, dklen=32
        ).hex()
    except Exception:
        return False
    return hmac.compare_digest(actual, expected)


class LoginThrottle:
    """In-memory sliding-window failure counter keyed by client identity."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._failures: dict[str, deque[float]] = {}
        self._locked_until: dict[str, float] = {}

    def locked_for(self, key: str) -> float:
        with self._lock:
            until = self._locked_until.get(key, 0.0)
            remaining = until - _now()
            if remaining <= 0 and key in self._locked_until:
                self._locked_until.pop(key, None)
                return 0.0
            return max(0.0, remaining)

    def record_failure(self, key: str) -> None:
        now = _now()
        with self._lock:
            bucket = self._failures.setdefault(key, deque())
            bucket.append(now)
            while bucket and now - bucket[0] > LOGIN_WINDOW:
                bucket.popleft()
            if len(bucket) >= LOGIN_MAX_FAILURES:
                self._locked_until[key] = now + LOCKOUT_SECONDS
                bucket.clear()

    def clear(self, key: str) -> None:
        with self._lock:
            self._failures.pop(key, None)
            self._locked_until.pop(key, None)


class AuthManager:
    """Owns credentials, sessions and the request-level gate."""

    def __init__(self, store: Any) -> None:
        self.store = store
        self.throttle = LoginThrottle()
        self._ensure_secret()

    # --- Secrets file (0600) -------------------------------------------------

    def _secrets(self) -> dict[str, Any]:
        return self.store._read_secrets()

    def _write(self, payload: dict[str, Any]) -> None:
        self.store._write_secrets(payload)

    def _ensure_secret(self) -> None:
        sec = self._secrets()
        changed = False
        if not str(sec.get("session_secret") or ""):
            sec["session_secret"] = secrets.token_urlsafe(48)
            changed = True
        boot_pw = os.environ.get("JINGHONG_ADMIN_PASSWORD", "").strip()
        if boot_pw and not sec.get("auth"):
            user = os.environ.get("JINGHONG_ADMIN_USERNAME", "").strip() or "admin"
            sec["auth"] = {"username": user, **hash_password(boot_pw), "updated_at": _now()}
            changed = True
        if changed:
            self._write(sec)

    @property
    def session_secret(self) -> str:
        return str(self._secrets().get("session_secret") or "")

    # --- Credentials ---------------------------------------------------------

    def has_account(self) -> bool:
        auth = self._secrets().get("auth") or {}
        return bool(auth.get("hash"))

    def username(self) -> str:
        return str((self._secrets().get("auth") or {}).get("username") or "admin")

    def set_account(self, username: str, password: str) -> None:
        username = (username or "").strip() or "admin"
        if len(username) > MAX_USERNAME_LEN:
            raise ValueError("用户名过长")
        self._validate_password(password)
        sec = self._secrets()
        sec["auth"] = {"username": username, **hash_password(password), "updated_at": _now()}
        self._write(sec)
        self.store.log_audit("auth", "account_set", {"username": username})

    def change_password(self, old_password: str, new_password: str) -> None:
        auth = self._secrets().get("auth") or {}
        if not verify_password(old_password, auth):
            raise ValueError("当前密码不正确")
        self.set_account(self.username(), new_password)

    @staticmethod
    def _validate_password(password: str) -> None:
        if len(password) < MIN_PASSWORD_LEN:
            raise ValueError(f"密码至少需要 {MIN_PASSWORD_LEN} 位")
        if len(password) > MAX_PASSWORD_LEN:
            raise ValueError("密码过长")

    def check_login(self, username: str, password: str, client_key: str) -> bool:
        """Verify credentials. Returns False on failure; the caller applies the delay."""
        wait = self.throttle.locked_for(client_key)
        if wait > 0:
            raise PermissionError(f"尝试次数过多，请 {int(wait // 60) + 1} 分钟后再试")
        auth = self._secrets().get("auth") or {}
        user_ok = hmac.compare_digest(username.strip(), str(auth.get("username") or "admin"))
        pass_ok = verify_password(password, auth)
        if not (user_ok and pass_ok):
            self.throttle.record_failure(client_key)
            self.store.log_audit("auth", "login_failed", {"username": username.strip()[:MAX_USERNAME_LEN]})
            return False
        self.throttle.clear(client_key)
        self.store.log_audit("auth", "login_ok", {"username": username.strip()[:MAX_USERNAME_LEN]})
        return True

    # --- Sessions ------------------------------------------------------------

    def create_session(self, *, ua: str = "", ip: str = "", remember: bool = False) -> str:
        sid = secrets.token_urlsafe(32)
        ttl = SESSION_TTL_REMEMBER if remember else SESSION_TTL
        now = _now()
        with self.store._lock, self.store._connect() as conn:
            self._prune_sessions(conn)
            conn.execute(
                "INSERT INTO auth_sessions (sid_hash, created_at, last_seen_at, expires_at, ua, ip)"
                " VALUES (?, ?, ?, ?, ?, ?)",
                (_sha256_hex(sid), now, now, now + ttl, ua[:400], ip[:64]),
            )
        return sid

    def validate_session(self, sid: str) -> bool:
        if not sid:
            return False
        now = _now()
        sid_hash = _sha256_hex(sid)
        with self.store._lock, self.store._connect() as conn:
            row = conn.execute(
                "SELECT expires_at, last_seen_at FROM auth_sessions WHERE sid_hash = ? AND revoked = 0",
                (sid_hash,),
            ).fetchone()
            if not row:
                return False
            if float(row["expires_at"]) <= now:
                conn.execute("DELETE FROM auth_sessions WHERE sid_hash = ?", (sid_hash,))
                return False
            if now - float(row["last_seen_at"]) > TOUCH_INTERVAL:
                conn.execute(
                    "UPDATE auth_sessions SET last_seen_at = ? WHERE sid_hash = ?", (now, sid_hash)
                )
        return True

    def session_expiry(self, sid: str) -> float:
        with self.store._lock, self.store._connect() as conn:
            row = conn.execute(
                "SELECT expires_at FROM auth_sessions WHERE sid_hash = ?", (_sha256_hex(sid),)
            ).fetchone()
        return float(row["expires_at"]) if row else 0.0

    def revoke_session(self, sid: str) -> None:
        with self.store._lock, self.store._connect() as conn:
            conn.execute("DELETE FROM auth_sessions WHERE sid_hash = ?", (_sha256_hex(sid),))

    def revoke_others(self, keep_sid: str) -> int:
        keep = _sha256_hex(keep_sid)
        with self.store._lock, self.store._connect() as conn:
            cur = conn.execute("DELETE FROM auth_sessions WHERE sid_hash != ?", (keep,))
            return cur.rowcount

    def revoke_all(self) -> int:
        with self.store._lock, self.store._connect() as conn:
            cur = conn.execute("DELETE FROM auth_sessions")
            return cur.rowcount

    def list_sessions(self) -> list[dict[str, Any]]:
        now = _now()
        out: list[dict[str, Any]] = []
        with self.store._lock, self.store._connect() as conn:
            rows = conn.execute(
                "SELECT sid_hash, created_at, last_seen_at, expires_at, ua, ip FROM auth_sessions"
                " WHERE revoked = 0 AND expires_at > ? ORDER BY last_seen_at DESC",
                (now,),
            ).fetchall()
        for r in rows:
            out.append(
                {
                    "id": str(r["sid_hash"])[:12],
                    "created_at": float(r["created_at"]),
                    "last_seen_at": float(r["last_seen_at"]),
                    "expires_at": float(r["expires_at"]),
                    "ua": str(r["ua"]),
                    "ip": str(r["ip"]),
                }
            )
        return out

    @staticmethod
    def _prune_sessions(conn: Any) -> None:
        conn.execute("DELETE FROM auth_sessions WHERE expires_at <= ? OR revoked = 1", (_now() - 86400,))

    def revoke_by_prefix(self, prefix: str) -> int:
        prefix = prefix.strip()
        if len(prefix) < 6:
            raise ValueError("会话标识无效")
        with self.store._lock, self.store._connect() as conn:
            cur = conn.execute(
                "DELETE FROM auth_sessions WHERE substr(sid_hash, 1, ?) = ?", (len(prefix), prefix)
            )
            return cur.rowcount

    # --- Request gate --------------------------------------------------------

    @staticmethod
    def is_public(path: str) -> bool:
        if auth_disabled():
            return True
        if path in PUBLIC_EXACT:
            return True
        return any(path.startswith(p) for p in PUBLIC_PREFIXES)

    def sid_from_cookie(self, cookie_header: str) -> str:
        if not cookie_header:
            return ""
        for part in cookie_header.split(";"):
            name, _, value = part.strip().partition("=")
            if name == COOKIE_NAME:
                return value.strip()
        return ""

    def build_cookie(self, sid: str, *, max_age: int, secure: bool) -> str:
        bits = [
            f"{COOKIE_NAME}={sid}",
            "Path=/",
            "HttpOnly",
            "SameSite=Lax",
            f"Max-Age={max_age}",
        ]
        if secure:
            bits.append("Secure")
        return "; ".join(bits)

    @staticmethod
    def clear_cookie(secure: bool) -> str:
        bits = [f"{COOKIE_NAME}=", "Path=/", "HttpOnly", "SameSite=Lax", "Max-Age=0"]
        if secure:
            bits.append("Secure")
        return "; ".join(bits)

    @staticmethod
    def is_secure_request(scheme: str, forwarded_proto: str) -> bool:
        if (forwarded_proto or "").strip().lower() == "https":
            return True
        return (scheme or "").lower() == "https"

    @staticmethod
    def safe_next(target: str, fallback: str = "/") -> str:
        """Only allow same-origin absolute paths, never protocol-relative URLs."""
        target = (target or "").strip()
        if not target.startswith("/") or target.startswith("//") or "\\" in target:
            return fallback
        if re.match(r"^/[a-zA-Z][a-zA-Z0-9+.-]*:", target):
            return fallback
        return target


def client_key(request: Any) -> str:
    """Throttle key: real client IP when behind the reverse proxy, else the socket peer."""
    fwd = ""
    try:
        fwd = request.headers.get("x-forwarded-for", "") or ""
    except Exception:
        fwd = ""
    if fwd:
        return fwd.split(",")[0].strip()[:64]
    try:
        return (request.client.host if request.client else "") or "unknown"
    except Exception:
        return "unknown"


def request_ip(request: Any) -> str:
    return client_key(request)


def _iter_cookie_parts(header: str) -> Iterable[str]:
    return header.split(";") if header else []


def reset_password(new_password: str, username: str = "") -> str:
    """Offline recovery used from the host shell when the console is locked out."""
    from .state_db import HostStateStore

    store = HostStateStore()
    mgr = AuthManager(store)
    mgr.set_account(username or mgr.username(), new_password)
    revoked = mgr.revoke_all()
    return f"password updated for '{username or mgr.username()}'; {revoked} session(s) revoked"


def _main(argv: list[str]) -> int:
    if len(argv) < 2 or argv[0] != "reset-password":
        print("usage: python -m host.auth reset-password <new-password> [username]")
        return 2
    print(reset_password(argv[1], argv[2] if len(argv) > 2 else ""))
    return 0


if __name__ == "__main__":
    import sys

    raise SystemExit(_main(sys.argv[1:]))


__all__ = [
    "AuthManager",
    "LoginThrottle",
    "auth_disabled",
    "client_key",
    "hash_password",
    "request_ip",
    "reset_password",
    "verify_password",
]
