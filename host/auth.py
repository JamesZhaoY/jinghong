"""Session-cookie authentication for the jinghong Web Console.

Deliberately dependency-free (stdlib `hashlib.scrypt` + HMAC) so the web image never
changes its Docker fingerprint and in-app hot updates keep working.

Threat model: the console is served over HTTPS by the bundled Caddy reverse proxy, so
cookies are HttpOnly + Secure + SameSite=Lax. Credentials live in the 0600
`data/secrets.json` next to the state DB; session ids are stored only as SHA-256
hashes in SQLite, so reading the DB does not hand out live cookies.
"""

from __future__ import annotations

import fcntl
import hashlib
import hmac
import ipaddress
import logging
import os
import re
import secrets
import threading
import time
from collections import deque
from pathlib import Path
from typing import Any, Iterable
from urllib.parse import urlparse

_AUTH_LOG = logging.getLogger("jinghong.auth")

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
# `/api/auth/setup` is intentionally excluded from static PUBLIC_EXACT and is only
# exposed transiently by `AuthManager.is_public()` while no admin account exists.
PUBLIC_EXACT = {
    "/login",
    "/api/auth/session",
    "/api/auth/login",
    # Caddy's on-demand TLS hook. It must be reachable without a session (no cookie
    # exists yet at that point) and it only answers a boolean, never any data.
    "/api/tls/allow",
    "/favicon.ico",
    "/manifest.webmanifest",
}
PUBLIC_PREFIXES = ("/static/",)

# Legacy API that predates auth; restricted strictly to explicit non-Docker development/test mode.
_DISABLED_ENV = "JINGHONG_AUTH_DISABLED"
_WORKBENCH_ENV = "WORKBENCH_ENV"
_IN_DOCKER_ENV = "WORKBENCH_IN_DOCKER"
_SETUP_TOKEN_ENV = "JINGHONG_SETUP_TOKEN"
_AUTH_DISABLED_ALLOWED_ENVS = frozenset({"development", "dev", "test"})


class AccountAlreadyExistsError(RuntimeError):
    """Raised when attempting to initialize an administrator account that already exists."""


def _truthy_env(name: str) -> bool:
    return os.environ.get(name, "").strip().lower() in {"1", "true", "yes", "on"}


def workbench_env() -> str:
    return os.environ.get(_WORKBENCH_ENV, "").strip().lower()


def auth_disabled() -> bool:
    if not _truthy_env(_DISABLED_ENV):
        return False
    if _truthy_env(_IN_DOCKER_ENV):
        return False
    return workbench_env() in _AUTH_DISABLED_ALLOWED_ENVS


def validate_auth_runtime_config() -> None:
    """Fail-fast on startup if JINGHONG_AUTH_DISABLED is set outside explicit dev/test mode."""
    if not _truthy_env(_DISABLED_ENV):
        return
    if _truthy_env(_IN_DOCKER_ENV):
        raise RuntimeError(
            "安全拒绝启动：容器生产环境（WORKBENCH_IN_DOCKER=1）禁止启用 JINGHONG_AUTH_DISABLED。"
        )
    env_name = workbench_env()
    if env_name not in _AUTH_DISABLED_ALLOWED_ENVS:
        raise RuntimeError(
            "安全拒绝启动：生产模式禁止启用 JINGHONG_AUTH_DISABLED；"
            "仅在显式开发/测试模式（WORKBENCH_ENV=development 或 test）下允许使用。"
        )
    _AUTH_LOG.warning(
        "SECURITY WARNING: JINGHONG_AUTH_DISABLED is active in WORKBENCH_ENV=%s mode; "
        "all session authentication checks are bypassed!",
        env_name,
    )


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

    _MAX_KEYS = 4096

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._failures: dict[str, deque[float]] = {}
        self._locked_until: dict[str, float] = {}

    def _prune_unlocked(self, now: float) -> None:
        if len(self._failures) <= self._MAX_KEYS and len(self._locked_until) <= self._MAX_KEYS:
            return
        for k in [key for key, until in self._locked_until.items() if until <= now]:
            self._locked_until.pop(k, None)
        for k in list(self._failures.keys()):
            bucket = self._failures[k]
            while bucket and now - bucket[0] > LOGIN_WINDOW:
                bucket.popleft()
            if not bucket:
                self._failures.pop(k, None)
        # Hard cap: drop oldest keys if still above ceiling (e.g., distributed spray).
        while len(self._failures) > self._MAX_KEYS:
            self._failures.pop(next(iter(self._failures)), None)
        while len(self._locked_until) > self._MAX_KEYS:
            self._locked_until.pop(next(iter(self._locked_until)), None)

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
            self._prune_unlocked(now)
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

    _SESSION_CACHE_TTL = 30.0
    _SESSION_CACHE_MAX = 512

    def __init__(self, store: Any) -> None:
        self.store = store
        self.throttle = LoginThrottle()
        self._session_cache_lock = threading.Lock()
        self._session_cache: dict[str, tuple[float, float]] = {}
        self._session_cache_gen = 0
        self._setup_token_consumed = False
        self._ensure_secret()

    def invalidate_session_cache(self, sid: str | None = None) -> None:
        with self._session_cache_lock:
            self._session_cache_gen += 1
            if sid is None:
                self._session_cache.clear()
            else:
                self._session_cache.pop(_sha256_hex(sid), None)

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
            if len(user) > MAX_USERNAME_LEN:
                raise ValueError("JINGHONG_ADMIN_USERNAME 过长")
            self._validate_password(boot_pw)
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
        with self.store._lock:
            sec = self._secrets()
            sec["auth"] = {"username": username, **hash_password(password), "updated_at": _now()}
            self._write(sec)
        self.store.log_audit("auth", "account_set", {"username": username})

    def authorize_setup_request(self, request: Any, provided_token: str = "") -> None:
        """Enforce loopback-only or one-time bootstrap token guard before initial admin setup."""
        if self.has_account():
            raise AccountAlreadyExistsError("管理员账号已存在")
        key = f"setup:{client_key(request)}"
        wait = self.throttle.locked_for(key)
        if wait > 0:
            raise PermissionError(f"初始化尝试次数过多，请 {int(wait // 60) + 1} 分钟后再试")

        expected_token = "" if self._setup_token_consumed else os.environ.get(_SETUP_TOKEN_ENV, "").strip()
        if expected_token:
            header_tok = ""
            try:
                header_tok = (request.headers.get("x-setup-token", "") or "").strip()
            except Exception:
                header_tok = ""
            candidate = (provided_token or header_tok).strip()
            if not candidate or not hmac.compare_digest(candidate, expected_token):
                self.throttle.record_failure(key)
                self.store.log_audit("auth", "setup_denied", {"reason": "invalid_token", "ip": request_ip(request)})
                raise PermissionError("初始化口令无效或缺失，请提供正确的 JINGHONG_SETUP_TOKEN")
            return

        if not is_loopback_direct_request(request):
            self.throttle.record_failure(key)
            self.store.log_audit("auth", "setup_denied", {"reason": "non_loopback", "ip": request_ip(request)})
            raise PermissionError(
                "首次初始化仅允许本机回环直连（127.0.0.1 / ::1），或通过环境变量配置一次性 JINGHONG_SETUP_TOKEN"
            )

    def setup_account_once(self, username: str, password: str) -> None:
        """Atomically create the initial administrator account under thread + file lock."""
        username = (username or "").strip() or "admin"
        if len(username) > MAX_USERNAME_LEN:
            raise ValueError("用户名过长")
        self._validate_password(password)
        lock_path = Path(self.store.data_dir) / ".auth_setup.lock"
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        with self.store._lock:
            fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o600)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX)
                try:
                    sec = self._secrets()
                    if (sec.get("auth") or {}).get("hash"):
                        raise AccountAlreadyExistsError("管理员账号已存在")
                    sec["auth"] = {"username": username, **hash_password(password), "updated_at": _now()}
                    self._write(sec)
                    self._setup_token_consumed = True
                finally:
                    fcntl.flock(fd, fcntl.LOCK_UN)
            finally:
                os.close(fd)
        self.store.log_audit("auth", "account_setup", {"username": username})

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
        with self._session_cache_lock:
            gen_before = self._session_cache_gen
            cached = self._session_cache.get(sid_hash)
            if cached is not None:
                cached_until, expires_at = cached
                if now < cached_until and now < expires_at:
                    return True
                self._session_cache.pop(sid_hash, None)
        with self.store._lock, self.store._connect() as conn:
            row = conn.execute(
                "SELECT expires_at, last_seen_at FROM auth_sessions WHERE sid_hash = ? AND revoked = 0",
                (sid_hash,),
            ).fetchone()
            if not row:
                return False
            expires_at = float(row["expires_at"])
            if expires_at <= now:
                conn.execute("DELETE FROM auth_sessions WHERE sid_hash = ?", (sid_hash,))
                return False
            if now - float(row["last_seen_at"]) > TOUCH_INTERVAL:
                conn.execute(
                    "UPDATE auth_sessions SET last_seen_at = ? WHERE sid_hash = ?", (now, sid_hash)
                )
        with self._session_cache_lock:
            # Skip populating cache if any revocation/invalidation raced with our DB read.
            if self._session_cache_gen == gen_before:
                if len(self._session_cache) >= self._SESSION_CACHE_MAX:
                    self._session_cache.clear()
                self._session_cache[sid_hash] = (min(now + self._SESSION_CACHE_TTL, expires_at), expires_at)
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
        self.invalidate_session_cache(sid)

    def revoke_others(self, keep_sid: str) -> int:
        keep = _sha256_hex(keep_sid)
        with self.store._lock, self.store._connect() as conn:
            cur = conn.execute("DELETE FROM auth_sessions WHERE sid_hash != ?", (keep,))
            deleted = cur.rowcount
        self.invalidate_session_cache()
        return deleted

    def revoke_all(self) -> int:
        with self.store._lock, self.store._connect() as conn:
            cur = conn.execute("DELETE FROM auth_sessions")
            deleted = cur.rowcount
        self.invalidate_session_cache()
        return deleted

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
            deleted = cur.rowcount
        self.invalidate_session_cache()
        return deleted

    # --- Request gate --------------------------------------------------------

    def is_public(self, path: str) -> bool:
        if auth_disabled():
            return True
        if path == "/api/auth/setup":
            return not self.has_account()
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
    def is_secure_request(scheme: str, forwarded_proto: str = "", *, peer: str = "") -> bool:
        if (scheme or "").strip().lower() in {"https", "wss"}:
            return True
        if forwarded_proto and (not peer or _is_trusted_proxy_host(peer)):
            first_proto = forwarded_proto.split(",", 1)[0].strip().lower()
            if first_proto == "https":
                return True
        return False

    @staticmethod
    def safe_next(target: str, fallback: str = "/") -> str:
        """Only allow same-origin absolute paths, never protocol-relative URLs."""
        target = (target or "").strip()
        if not target.startswith("/") or target.startswith("//") or "\\" in target:
            return fallback
        if re.match(r"^/[a-zA-Z][a-zA-Z0-9+.-]*:", target):
            return fallback
        return target


_DEFAULT_TRUSTED_PROXY_NETS = (
    ipaddress.ip_network("127.0.0.0/8"),
    ipaddress.ip_network("::1/128"),
)


def _trusted_proxy_networks() -> tuple[ipaddress.IPv4Network | ipaddress.IPv6Network, ...]:
    raw = os.environ.get("JINGHONG_TRUSTED_PROXIES", "").strip()
    if not raw:
        return _DEFAULT_TRUSTED_PROXY_NETS
    nets: list[ipaddress.IPv4Network | ipaddress.IPv6Network] = []
    for part in raw.split(","):
        item = part.strip()
        if not item:
            continue
        try:
            nets.append(ipaddress.ip_network(item, strict=False))
        except ValueError:
            continue
    return tuple(nets) if nets else _DEFAULT_TRUSTED_PROXY_NETS


def _is_trusted_proxy_host(host: str) -> bool:
    clean = (host or "").strip()
    if not clean:
        return False
    if clean in {"localhost", "testclient"}:
        return True
    try:
        addr = ipaddress.ip_address(clean)
    except ValueError:
        return False
    if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped is not None:
        addr = addr.ipv4_mapped
    return any(addr in net for net in _trusted_proxy_networks())


def _normalize_host_header(raw: str, *, default_port: int | None = None) -> tuple[str, int | None]:
    text = (raw or "").strip().split(",", 1)[0].strip()
    if not text:
        return "", None
    has_scheme = "://" in text
    try:
        parsed = urlparse(text if has_scheme else f"http://{text}")
        host = (parsed.hostname or "").lower()
        port = parsed.port
    except ValueError:
        return "", None
    if port is None:
        if has_scheme:
            if parsed.scheme == "https":
                port = 443
            elif parsed.scheme == "http":
                port = 80
            else:
                port = default_port
        else:
            port = default_port if default_port is not None else 80
    return host, port


def is_loopback_direct_request(request: Any) -> bool:
    """Return True only when the peer is loopback AND no reverse-proxy forwarding headers are present."""
    try:
        headers = request.headers
        for hdr in ("x-forwarded-for", "x-real-ip", "forwarded"):
            if (headers.get(hdr, "") or "").strip():
                return False
    except Exception:
        return False
    peer = ""
    try:
        peer = (request.client.host if request.client else "") or ""
    except Exception:
        peer = ""
    clean = peer.strip()
    if not clean:
        return False
    if clean in {"localhost", "testclient"}:
        return True
    try:
        addr = ipaddress.ip_address(clean)
    except ValueError:
        return False
    if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped is not None:
        addr = addr.ipv4_mapped
    return bool(addr.is_loopback)


def is_allowed_ws_origin(
    origin: str,
    host: str,
    forwarded_host: str = "",
    forwarded_proto: str = "",
    *,
    scheme: str = "",
    peer: str = "",
) -> bool:
    """Validate browser WebSocket `Origin` by strict normalized (scheme, host, port) to block CSWSH.

    Forwarded headers (`X-Forwarded-Host`, `X-Forwarded-Proto`) are honored only when `peer` is a
    trusted reverse proxy (or omitted in direct helper tests). Cross-protocol http<->https matches
    are strictly rejected.
    """
    clean_origin = (origin or "").strip()
    if not clean_origin:
        return True
    try:
        parsed = urlparse(clean_origin)
        if parsed.scheme not in {"http", "https"} or not parsed.hostname:
            return False
        orig_scheme = parsed.scheme.lower()
        orig_host = parsed.hostname.lower()
        orig_port = parsed.port or (443 if orig_scheme == "https" else 80)
    except ValueError:
        return False

    trusted_proxy = (not peer) or _is_trusted_proxy_host(peer)
    raw_scheme = (scheme or "").strip().lower()
    expected_scheme = "https" if raw_scheme in {"https", "wss"} else "http"
    if trusted_proxy and forwarded_proto:
        fp = forwarded_proto.split(",", 1)[0].strip().lower()
        if fp in {"http", "https"}:
            expected_scheme = fp

    if orig_scheme != expected_scheme:
        return False

    default_port = 443 if expected_scheme == "https" else 80
    effective_host_hdr = (
        forwarded_host if (trusted_proxy and (forwarded_host or "").strip()) else host
    )
    cand_host, cand_port = _normalize_host_header(effective_host_hdr, default_port=default_port)
    if not cand_host:
        return False
    return orig_host == cand_host and orig_port == cand_port


def client_key(request: Any) -> str:
    """Throttle key: walk X-Forwarded-For right-to-left only when peer is a trusted reverse proxy."""
    peer = ""
    try:
        peer = (request.client.host if request.client else "") or ""
    except Exception:
        peer = ""
    peer = peer.strip()
    if peer and _is_trusted_proxy_host(peer):
        fwd = ""
        try:
            fwd = request.headers.get("x-forwarded-for", "") or ""
        except Exception:
            fwd = ""
        if fwd:
            hops = [h.strip() for h in fwd.split(",") if h.strip()]
            # Walk right-to-left: pick the first hop that is NOT a trusted proxy so a
            # client cannot spoof an arbitrary leftmost X-Forwarded-For value.
            for hop in reversed(hops):
                if not _is_trusted_proxy_host(hop):
                    return hop[:64]
            if hops:
                return hops[0][:64]
    return (peer or "unknown")[:64]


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
