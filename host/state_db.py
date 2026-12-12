"""SQLite state ledger + owner-only (0600) secrets vault on the Host Plane."""

from __future__ import annotations

import json
import os
import re
import sqlite3
import threading
import time
import urllib.parse
import uuid
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DATA_DIR = Path(os.environ.get("WORKBENCH_DATA_DIR", str(PROJECT_ROOT / "data"))).resolve()
SANDBOX_HOST_ROOT = DATA_DIR / "sandbox_root"
DB_PATH = DATA_DIR / "host_state.db"
SECRETS_PATH = DATA_DIR / "secrets.json"


SUPPORTED_PROXY_PROTOCOLS = ("http", "https", "socks5", "socks5h", "socks4", "socks4a")
_UUID_CLIENT_RE = re.compile(r"^[a-f\d]{8}-(?:[a-f\d]{4}-){3}[a-f\d]{12}$", re.IGNORECASE)
_EMAIL_BASIC_RE = re.compile(r"^[^\s@]+@[^\s@]+\.[^\s@]+$")


def mask_secret(val: str) -> str:
    s = (val or "").strip()
    if not s:
        return ""
    if len(s) <= 8:
        return s[:2] + "***"
    return f"{s[:6]}...{s[-4:]}"


def parse_proxy_pool_line(raw_line: str, default_protocol: str = "socks5h") -> dict[str, Any] | None:
    """Parse a flexible multi-protocol proxy line into `{kind, protocol, label, secret_url, masked}`."""
    line = (raw_line or "").strip()
    if not line or line.startswith("#"):
        return None

    remark = ""
    if " #" in line:
        line, remark = line.split(" #", 1)
        line, remark = line.strip(), remark.strip()

    proto_def = default_protocol.lower().strip()
    if proto_def not in SUPPORTED_PROXY_PROTOCOLS:
        proto_def = "socks5h"

    # Optional backward compatibility with GhostProxies ledger line or bare gp_* token
    if "----" in line:
        parts = [p.strip() for p in line.split("----") if p.strip()]
        gp_match = next((p for p in parts if p.startswith("gp_")), "")
        if gp_match:
            lbl = remark or (parts[0] if "@" in parts[0] else f"GP-{gp_match[:10]}")
            return {
                "kind": "ghostproxies_key",
                "protocol": "socks5h",
                "label": lbl[:80],
                "secret": gp_match,
                "masked": mask_secret(gp_match),
            }
    if line.startswith("gp_") and "://" not in line and ":" not in line:
        tok = line.split()[0]
        return {
            "kind": "ghostproxies_key",
            "protocol": "socks5h",
            "label": (remark or f"GP ({tok[:10]})")[:80],
            "secret": tok,
            "masked": mask_secret(tok),
        }

    # 1. Explicit protocol URI: http://, https://, socks5://, socks5h://, socks4://, socks4a://
    if "://" in line:
        try:
            sp = urllib.parse.urlsplit(line)
            scheme = sp.scheme.lower()
            port_val = sp.port
        except ValueError:
            return None
        if scheme not in SUPPORTED_PROXY_PROTOCOLS or not sp.hostname or not port_val:
            return None
        host_port = f"{sp.hostname}:{port_val}"
        lbl = remark or host_port
        masked_netloc = f"{sp.username}:***@{host_port}" if (sp.username or sp.password) else host_port
        return {
            "kind": "custom_url",
            "protocol": scheme,
            "label": lbl[:80],
            "secret": line,
            "masked": f"{scheme}://{masked_netloc}",
        }

    # 2. host:port or host:port:user:pass (checked before '@' so '@' inside passwords works cleanly)
    segs = line.split(":")
    if len(segs) == 2 and segs[0].strip() and "@" not in segs[0] and segs[1].strip().isdigit():
        host, port_s = segs[0].strip(), segs[1].strip()
        port_n = int(port_s)
        if not (1 <= port_n <= 65535):
            return None
        url = f"{proto_def}://{host}:{port_n}"
        return {
            "kind": "custom_url",
            "protocol": proto_def,
            "label": (remark or f"{host}:{port_n}")[:80],
            "secret": url,
            "masked": url,
        }

    if len(segs) >= 4 and segs[0].strip() and "@" not in segs[0] and segs[1].strip().isdigit():
        host, port_s = segs[0].strip(), segs[1].strip()
        port_n = int(port_s)
        if not (1 <= port_n <= 65535):
            return None
        user = segs[2]
        pwd = ":".join(segs[3:])
        u_enc = urllib.parse.quote(user, safe="")
        p_enc = urllib.parse.quote(pwd, safe="")
        url = f"{proto_def}://{u_enc}:{p_enc}@{host}:{port_n}"
        return {
            "kind": "custom_url",
            "protocol": proto_def,
            "label": (remark or f"{host}:{port_n}")[:80],
            "secret": url,
            "masked": f"{proto_def}://{user}:***@{host}:{port_n}",
        }

    # 3. user:pass@host:port (without scheme; split on last '@' so '@' inside password works)
    if "@" in line:
        creds_part, host_port_part = line.rsplit("@", 1)
        if ":" not in host_port_part:
            return None
        h_raw, p_raw = host_port_part.rsplit(":", 1)
        host = h_raw.strip()
        if not host or not p_raw.strip().isdigit():
            return None
        port_n = int(p_raw.strip())
        if not (1 <= port_n <= 65535):
            return None
        if ":" in creds_part:
            u_raw, pwd_raw = creds_part.split(":", 1)
        else:
            u_raw, pwd_raw = creds_part, ""
        u_enc = urllib.parse.quote(u_raw, safe="")
        p_enc = urllib.parse.quote(pwd_raw, safe="")
        candidate = f"{proto_def}://{u_enc}:{p_enc}@{host}:{port_n}" if pwd_raw else f"{proto_def}://{u_enc}@{host}:{port_n}"
        return {
            "kind": "custom_url",
            "protocol": proto_def,
            "label": (remark or f"{host}:{port_n}")[:80],
            "secret": candidate,
            "masked": f"{proto_def}://{u_raw or '***'}:***@{host}:{port_n}",
        }

    return None


class HostStateStore:
    """Thread-safe SQLite database and 0600 file secret store (secrets never enter sandbox)."""

    def __init__(self, data_dir: Path | None = None) -> None:
        self.data_dir = (data_dir or DATA_DIR).resolve()
        self.sandbox_root = self.data_dir / "sandbox_root"
        self.db_path = self.data_dir / "host_state.db"
        self.mail_vault_path = self.data_dir / "mail_vault.db"
        self.secrets_path = self.data_dir / "secrets.json"
        self._lock = threading.RLock()

        self.data_dir.mkdir(parents=True, exist_ok=True)
        for sub in ("workspace", "tmp", "artifacts"):
            (self.sandbox_root / sub).mkdir(parents=True, exist_ok=True)

        self._init_secrets_file()
        self._init_db()
        self._init_mail_vault()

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
                    "auth": {},
                    "session_secret": "",
                }
            )
        else:
            os.chmod(self.secrets_path, 0o600)

    def _read_secrets(self) -> dict[str, Any]:
        with self._lock:
            try:
                data = json.loads(self.secrets_path.read_text(encoding="utf-8"))
                if not isinstance(data, dict):
                    data = {}
            except Exception:
                data = {}
            data.setdefault("providers", {})
            data.setdefault("proxies", {})
            data.setdefault("settings", {})
            data.setdefault("mail_credentials", {})
            data.setdefault("icloud_masters", {})
            data.setdefault("icloud_prime_token", "")
            data.setdefault("auth", {})
            data.setdefault("session_secret", "")
            return data

    def _write_secrets(self, payload: dict[str, Any]) -> None:
        with self._lock:
            tmp = self.secrets_path.with_suffix(".json.tmp")
            fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(payload, f, ensure_ascii=False, indent=2)
            os.replace(str(tmp), str(self.secrets_path))
            os.chmod(self.secrets_path, 0o600)

    @staticmethod
    def _configure_sqlite_journal(db_path: Path) -> None:
        """Switch to rollback DELETE journal once on init (avoids Docker VirtioFS WAL -shm/mmap disk I/O errors)."""
        conn = sqlite3.connect(str(db_path), timeout=15.0, check_same_thread=False)
        try:
            conn.execute("PRAGMA busy_timeout=15000;")
            conn.execute("PRAGMA journal_mode=DELETE;")
            conn.execute("PRAGMA synchronous=NORMAL;")
        finally:
            conn.close()

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        conn = sqlite3.connect(str(self.db_path), timeout=15.0, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("PRAGMA busy_timeout=15000;")
            conn.execute("PRAGMA foreign_keys=ON;")
            conn.execute("PRAGMA temp_store=MEMORY;")
            with conn:
                yield conn
        finally:
            conn.close()

    @contextmanager
    def _connect_mail_vault(self) -> Iterator[sqlite3.Connection]:
        if not self.mail_vault_path.exists():
            fd = os.open(str(self.mail_vault_path), os.O_WRONLY | os.O_CREAT, 0o600)
            os.close(fd)
        conn = sqlite3.connect(str(self.mail_vault_path), timeout=15.0, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("PRAGMA busy_timeout=15000;")
            conn.execute("PRAGMA temp_store=MEMORY;")
            with conn:
                yield conn
        finally:
            conn.close()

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
        with self._lock:
            self._configure_sqlite_journal(self.db_path)
        with self._lock, self._connect() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS ai_providers (
                    id TEXT PRIMARY KEY,
                    name TEXT NOT NULL,
                    protocol TEXT NOT NULL,
                    base_url TEXT NOT NULL,
                    model TEXT NOT NULL,
                    extra_headers_json TEXT NOT NULL DEFAULT '{}',
                    proxy_url TEXT NOT NULL DEFAULT '',
                    temperature REAL NOT NULL DEFAULT 0.2,
                    max_tokens INTEGER NOT NULL DEFAULT 8192,
                    is_vision INTEGER NOT NULL DEFAULT 0,
                    is_default INTEGER NOT NULL DEFAULT 0,
                    created_at REAL NOT NULL
                );

                CREATE TABLE IF NOT EXISTS proxy_entries (
                    id TEXT PRIMARY KEY,
                    kind TEXT NOT NULL,
                    protocol TEXT NOT NULL DEFAULT 'socks5h',
                    label TEXT NOT NULL,
                    masked_value TEXT NOT NULL,
                    region_default TEXT NOT NULL DEFAULT 'any',
                    status TEXT NOT NULL DEFAULT 'unchecked',
                    quota_remaining_gb REAL DEFAULT NULL,
                    plan_name TEXT NOT NULL DEFAULT '',
                    last_exit_ip TEXT NOT NULL DEFAULT '',
                    last_country TEXT NOT NULL DEFAULT '',
                    last_latency_ms REAL DEFAULT NULL,
                    last_error TEXT NOT NULL DEFAULT '',
                    created_at REAL NOT NULL,
                    checked_at REAL DEFAULT NULL,
                    last_used_at REAL NOT NULL DEFAULT 0
                );

                CREATE TABLE IF NOT EXISTS mail_accounts (
                    email TEXT PRIMARY KEY,
                    source TEXT NOT NULL DEFAULT 'hotmail',
                    kind TEXT NOT NULL DEFAULT 'microsoft',
                    master_email TEXT NOT NULL DEFAULT '',
                    label TEXT NOT NULL DEFAULT '',
                    status TEXT NOT NULL DEFAULT 'ready',
                    last_error TEXT NOT NULL DEFAULT '',
                    has_token INTEGER NOT NULL DEFAULT 1,
                    synced_at REAL NOT NULL,
                    last_checked_at REAL DEFAULT NULL
                );

                CREATE TABLE IF NOT EXISTS mail_leases (
                    id TEXT PRIMARY KEY,
                    email TEXT NOT NULL,
                    target_scope TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'leased',
                    leased_at REAL NOT NULL,
                    last_subject TEXT NOT NULL DEFAULT '',
                    last_code TEXT NOT NULL DEFAULT '',
                    last_link TEXT NOT NULL DEFAULT ''
                );
                CREATE INDEX IF NOT EXISTS idx_mail_leases_email_scope ON mail_leases(email, target_scope);

                CREATE TABLE IF NOT EXISTS audit_logs (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    ts REAL NOT NULL,
                    category TEXT NOT NULL,
                    action TEXT NOT NULL,
                    detail_json TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS run_folders (
                    id TEXT PRIMARY KEY,
                    name TEXT NOT NULL,
                    sort_order INTEGER NOT NULL DEFAULT 0,
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL
                );

                CREATE TABLE IF NOT EXISTS auth_sessions (
                    sid_hash TEXT PRIMARY KEY,
                    created_at REAL NOT NULL,
                    last_seen_at REAL NOT NULL,
                    expires_at REAL NOT NULL,
                    ua TEXT NOT NULL DEFAULT '',
                    ip TEXT NOT NULL DEFAULT '',
                    revoked INTEGER NOT NULL DEFAULT 0
                );
                CREATE INDEX IF NOT EXISTS idx_auth_sessions_expiry ON auth_sessions(expires_at);

                CREATE TABLE IF NOT EXISTS agent_runs (
                    id TEXT PRIMARY KEY,
                    title TEXT NOT NULL,
                    provider_id TEXT NOT NULL,
                    status TEXT NOT NULL,
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL,
                    is_pinned INTEGER NOT NULL DEFAULT 0,
                    is_archived INTEGER NOT NULL DEFAULT 0,
                    folder_id TEXT NOT NULL DEFAULT '',
                    messages_json TEXT NOT NULL DEFAULT '[]',
                    events_json TEXT NOT NULL DEFAULT '[]',
                    usage_json TEXT NOT NULL DEFAULT '{}',
                    checkpoint_json TEXT NOT NULL DEFAULT '{}'
                );
                DROP INDEX IF EXISTS idx_agent_runs_list;
                CREATE INDEX IF NOT EXISTS idx_agent_runs_list
                    ON agent_runs(is_archived, is_pinned DESC, updated_at DESC);
                """
            )
            # Idempotent schema migrations for existing SQLite databases
            px_cols = {r["name"] for r in conn.execute("PRAGMA table_info(proxy_entries)").fetchall()}
            if "protocol" not in px_cols:
                conn.execute("ALTER TABLE proxy_entries ADD COLUMN protocol TEXT NOT NULL DEFAULT 'socks5h'")
            if "last_used_at" not in px_cols:
                conn.execute("ALTER TABLE proxy_entries ADD COLUMN last_used_at REAL NOT NULL DEFAULT 0")

            mail_cols = {r["name"] for r in conn.execute("PRAGMA table_info(mail_accounts)").fetchall()}
            if "kind" not in mail_cols:
                conn.execute("ALTER TABLE mail_accounts ADD COLUMN kind TEXT NOT NULL DEFAULT 'microsoft'")
            if "master_email" not in mail_cols:
                conn.execute("ALTER TABLE mail_accounts ADD COLUMN master_email TEXT NOT NULL DEFAULT ''")
            if "label" not in mail_cols:
                conn.execute("ALTER TABLE mail_accounts ADD COLUMN label TEXT NOT NULL DEFAULT ''")
            if "status" not in mail_cols:
                conn.execute("ALTER TABLE mail_accounts ADD COLUMN status TEXT NOT NULL DEFAULT 'ready'")
            if "last_error" not in mail_cols:
                conn.execute("ALTER TABLE mail_accounts ADD COLUMN last_error TEXT NOT NULL DEFAULT ''")
            if "last_checked_at" not in mail_cols:
                conn.execute("ALTER TABLE mail_accounts ADD COLUMN last_checked_at REAL DEFAULT NULL")

            run_cols = {r["name"] for r in conn.execute("PRAGMA table_info(agent_runs)").fetchall()}
            if "is_pinned" not in run_cols:
                conn.execute("ALTER TABLE agent_runs ADD COLUMN is_pinned INTEGER NOT NULL DEFAULT 0")
            if "is_archived" not in run_cols:
                conn.execute("ALTER TABLE agent_runs ADD COLUMN is_archived INTEGER NOT NULL DEFAULT 0")
            if "folder_id" not in run_cols:
                conn.execute("ALTER TABLE agent_runs ADD COLUMN folder_id TEXT NOT NULL DEFAULT ''")
            if "usage_json" not in run_cols:
                conn.execute("ALTER TABLE agent_runs ADD COLUMN usage_json TEXT NOT NULL DEFAULT '{}'")
            if "checkpoint_json" not in run_cols:
                conn.execute("ALTER TABLE agent_runs ADD COLUMN checkpoint_json TEXT NOT NULL DEFAULT '{}'")

            prov_cols = {r["name"] for r in conn.execute("PRAGMA table_info(ai_providers)").fetchall()}
            if "is_vision" not in prov_cols:
                conn.execute("ALTER TABLE ai_providers ADD COLUMN is_vision INTEGER NOT NULL DEFAULT 0")

    def log_audit(self, category: str, action: str, detail: dict[str, Any]) -> None:
        with self._lock, self._connect() as conn:
            conn.execute(
                "INSERT INTO audit_logs (ts, category, action, detail_json) VALUES (?, ?, ?, ?)",
                (time.time(), category, action, json.dumps(detail, ensure_ascii=False)),
            )

    # --- AI Providers CRUD ---
    def upsert_provider(
        self,
        *,
        name: str,
        protocol: str,
        base_url: str,
        model: str,
        api_key: str = "",
        extra_headers: dict[str, str] | None = None,
        proxy_url: str = "",
        max_tokens: int = 0,
        is_default: bool = False,
        is_vision: bool = False,
        provider_id: str = "",
    ) -> dict[str, Any]:
        pid = provider_id or f"prov_{uuid.uuid4().hex[:10]}"
        now = time.time()
        headers_json = json.dumps(extra_headers or {}, ensure_ascii=False)

        # 0 means "not specified": keep whatever the row already holds so editing a provider
        # without touching the field cannot silently reset its output budget; brand-new rows
        # fall back to the shared default.
        requested_max = int(max_tokens or 0)
        if requested_max <= 0:
            existing = self.get_provider(pid) if provider_id else None
            requested_max = int((existing or {}).get("max_tokens") or 0) or 8192
        requested_max = max(1024, min(65536, requested_max))

        with self._lock:
            secrets = self._read_secrets()
            if api_key.strip():
                secrets["providers"][pid] = api_key.strip()
            elif pid not in secrets["providers"]:
                secrets["providers"][pid] = ""
            self._write_secrets(secrets)

            with self._connect() as conn:
                existing_count = conn.execute("SELECT COUNT(*) FROM ai_providers").fetchone()[0]
                make_def = 1 if (is_default or existing_count == 0) else 0
                if make_def:
                    conn.execute("UPDATE ai_providers SET is_default = 0")
                conn.execute(
                    """
                    INSERT INTO ai_providers (
                        id, name, protocol, base_url, model, extra_headers_json,
                        proxy_url, temperature, max_tokens, is_vision, is_default, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(id) DO UPDATE SET
                        name=excluded.name,
                        protocol=excluded.protocol,
                        base_url=excluded.base_url,
                        model=excluded.model,
                        extra_headers_json=excluded.extra_headers_json,
                        proxy_url=excluded.proxy_url,
                        temperature=excluded.temperature,
                        max_tokens=excluded.max_tokens,
                        is_vision=excluded.is_vision,
                        is_default=CASE WHEN excluded.is_default=1 THEN 1 ELSE ai_providers.is_default END
                    """,
                    (
                        pid,
                        name.strip(),
                        protocol.strip(),
                        base_url.strip().rstrip("/"),
                        model.strip(),
                        headers_json,
                        proxy_url.strip(),
                        0.0,
                        requested_max,
                        1 if is_vision else 0,
                        make_def,
                        now,
                    ),
                )
        self.log_audit("ai_provider", "upsert", {"provider_id": pid, "name": name, "protocol": protocol, "model": model})
        return self.get_provider(pid, include_secret=False)  # type: ignore[return-value]

    def list_providers(self) -> list[dict[str, Any]]:
        secrets = self._read_secrets().get("providers", {})
        with self._lock, self._connect() as conn:
            rows = conn.execute("SELECT * FROM ai_providers ORDER BY is_default DESC, created_at ASC").fetchall()
        result = []
        for r in rows:
            item = dict(r)
            item.pop("temperature", None)
            item["is_default"] = bool(item["is_default"])
            item["extra_headers"] = json.loads(item.pop("extra_headers_json", "{}") or "{}")
            raw_key = secrets.get(item["id"], "")
            item["has_api_key"] = bool(raw_key)
            item["masked_api_key"] = mask_secret(raw_key)
            result.append(item)
        return result

    def get_provider(self, provider_id: str = "", *, include_secret: bool = False) -> dict[str, Any] | None:
        with self._lock, self._connect() as conn:
            if provider_id:
                row = conn.execute("SELECT * FROM ai_providers WHERE id = ?", (provider_id,)).fetchone()
            else:
                row = conn.execute("SELECT * FROM ai_providers ORDER BY is_default DESC, created_at ASC LIMIT 1").fetchone()
        if not row:
            return None
        item = dict(row)
        item.pop("temperature", None)
        item["is_default"] = bool(item["is_default"])
        item["is_vision"] = bool(item.get("is_vision", 0))
        item["extra_headers"] = json.loads(item.pop("extra_headers_json", "{}") or "{}")
        raw_key = self._read_secrets().get("providers", {}).get(item["id"], "")
        item["has_api_key"] = bool(raw_key)
        item["masked_api_key"] = mask_secret(raw_key)
        if include_secret:
            item["api_key"] = raw_key
        return item

    def get_vision_provider(self, *, include_secret: bool = True) -> dict[str, Any] | None:
        """Return the designated auxiliary vision provider, or None when the operator has not set one."""
        with self._lock, self._connect() as conn:
            row = conn.execute(
                "SELECT id FROM ai_providers WHERE is_vision = 1 ORDER BY created_at ASC LIMIT 1"
            ).fetchone()
        if not row:
            return None
        return self.get_provider(str(row["id"]), include_secret=include_secret)

    def delete_provider(self, provider_id: str) -> bool:
        with self._lock:
            secrets = self._read_secrets()
            secrets["providers"].pop(provider_id, None)
            self._write_secrets(secrets)
            with self._connect() as conn:
                cur = conn.execute("DELETE FROM ai_providers WHERE id = ?", (provider_id,))
                deleted = cur.rowcount > 0
                if deleted:
                    rem = conn.execute("SELECT id FROM ai_providers ORDER BY created_at ASC LIMIT 1").fetchone()
                    has_def = conn.execute("SELECT COUNT(*) FROM ai_providers WHERE is_default = 1").fetchone()[0]
                    if rem and not has_def:
                        conn.execute("UPDATE ai_providers SET is_default = 1 WHERE id = ?", (rem["id"],))
                return deleted

    # --- Multi-Protocol Custom Proxy Pool Vault ---
    def add_proxy_entries_bulk(
        self,
        raw_text: str,
        region_default: str = "any",
        default_protocol: str = "socks5h",
    ) -> dict[str, Any]:
        """Parse multi-line custom proxy pool supporting:
        - `http://`, `https://`, `socks5://`, `socks5h://`, `socks4://`, `socks4a://`
        - `host:port`
        - `host:port:username:password`
        - `username:password@host:port`
        - Optional `# remark` suffix & legacy `gp_*` tokens
        """
        added = 0
        skipped = 0
        invalid_lines: list[int] = []
        now = time.time()
        with self._lock:
            secrets = self._read_secrets()
            existing_raw = set(secrets["proxies"].values())
            with self._connect() as conn:
                for idx, raw_line in enumerate((raw_text or "").splitlines(), start=1):
                    stripped = raw_line.strip()
                    if not stripped or stripped.startswith("#"):
                        continue
                    parsed = parse_proxy_pool_line(stripped, default_protocol=default_protocol)
                    if not parsed:
                        skipped += 1
                        invalid_lines.append(idx)
                        continue
                    secret_val = parsed["secret"]
                    if secret_val in existing_raw:
                        skipped += 1
                        continue

                    pid = f"px_{uuid.uuid4().hex[:10]}"
                    secrets["proxies"][pid] = secret_val
                    existing_raw.add(secret_val)
                    conn.execute(
                        """
                        INSERT INTO proxy_entries (
                            id, kind, protocol, label, masked_value, region_default, status, created_at, last_used_at
                        )
                        VALUES (?, ?, ?, ?, ?, ?, 'unchecked', ?, 0)
                        """,
                        (
                            pid,
                            parsed["kind"],
                            parsed["protocol"],
                            parsed["label"],
                            parsed["masked"],
                            region_default or "any",
                            now,
                        ),
                    )
                    added += 1
            self._write_secrets(secrets)
        self.log_audit("proxy_pool", "import", {"added": added, "skipped": skipped, "default_protocol": default_protocol})
        return {"added": added, "skipped": skipped, "invalid_lines": invalid_lines[:20]}

    def list_proxies(self) -> list[dict[str, Any]]:
        with self._lock, self._connect() as conn:
            rows = conn.execute("SELECT * FROM proxy_entries ORDER BY created_at DESC").fetchall()
        out = []
        for r in rows:
            d = dict(r)
            if not d.get("protocol"):
                d["protocol"] = "socks5h" if d.get("kind") == "ghostproxies_key" else "http"
            out.append(d)
        return out

    def get_proxy_secret(self, proxy_id: str) -> tuple[dict[str, Any] | None, str]:
        with self._lock, self._connect() as conn:
            row = conn.execute("SELECT * FROM proxy_entries WHERE id = ?", (proxy_id,)).fetchone()
        if not row:
            return None, ""
        secret = self._read_secrets().get("proxies", {}).get(proxy_id, "")
        return dict(row), secret

    def pick_usable_proxy(self, strategy: str = "") -> tuple[dict[str, Any] | None, str]:
        strat = (strategy or self.get_settings().get("proxy_rotation_strategy") or "round_robin").strip().lower()
        order_sql = (
            "CASE WHEN status='active' THEN 0 ELSE 1 END, RANDOM()"
            if strat == "random"
            else "last_used_at ASC, CASE WHEN status='active' THEN 0 ELSE 1 END, created_at ASC"
        )
        with self._lock, self._connect() as conn:
            row = conn.execute(
                f"""
                SELECT * FROM proxy_entries
                WHERE status IN ('active', 'unchecked')
                ORDER BY {order_sql}
                LIMIT 1
                """
            ).fetchone()
            if not row:
                return None, ""
            d = dict(row)
            conn.execute("UPDATE proxy_entries SET last_used_at = ? WHERE id = ?", (time.time(), d["id"]))
        return d, self._read_secrets().get("proxies", {}).get(d["id"], "")

    def mark_proxy_used(self, proxy_id: str) -> None:
        with self._lock, self._connect() as conn:
            conn.execute("UPDATE proxy_entries SET last_used_at = ? WHERE id = ?", (time.time(), proxy_id))

    def clear_proxies(self, only_failed: bool = False) -> int:
        with self._lock:
            secrets = self._read_secrets()
            with self._connect() as conn:
                if only_failed:
                    rows = conn.execute("SELECT id FROM proxy_entries WHERE status = 'error'").fetchall()
                else:
                    rows = conn.execute("SELECT id FROM proxy_entries").fetchall()
                ids = [r["id"] for r in rows]
                if not ids:
                    return 0
                for pid in ids:
                    secrets["proxies"].pop(pid, None)
                if only_failed:
                    conn.execute("DELETE FROM proxy_entries WHERE status = 'error'")
                else:
                    conn.execute("DELETE FROM proxy_entries")
            self._write_secrets(secrets)
            return len(ids)

    def update_proxy_health(
        self,
        proxy_id: str,
        *,
        status: str,
        quota_remaining_gb: float | None = None,
        plan_name: str = "",
        last_exit_ip: str = "",
        last_country: str = "",
        last_latency_ms: float | None = None,
        last_error: str = "",
    ) -> None:
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                UPDATE proxy_entries SET
                    status = ?,
                    quota_remaining_gb = COALESCE(?, quota_remaining_gb),
                    plan_name = CASE WHEN ? != '' THEN ? ELSE plan_name END,
                    last_exit_ip = CASE WHEN ? != '' THEN ? ELSE last_exit_ip END,
                    last_country = CASE WHEN ? != '' THEN ? ELSE last_country END,
                    last_latency_ms = COALESCE(?, last_latency_ms),
                    last_error = ?,
                    checked_at = ?
                WHERE id = ?
                """,
                (
                    status,
                    quota_remaining_gb,
                    plan_name,
                    plan_name,
                    last_exit_ip,
                    last_exit_ip,
                    last_country,
                    last_country,
                    last_latency_ms,
                    last_error[:300],
                    time.time(),
                    proxy_id,
                ),
            )

    def delete_proxy(self, proxy_id: str) -> bool:
        with self._lock:
            secrets = self._read_secrets()
            secrets["proxies"].pop(proxy_id, None)
            self._write_secrets(secrets)
            with self._connect() as conn:
                cur = conn.execute("DELETE FROM proxy_entries WHERE id = ?", (proxy_id,))
                return cur.rowcount > 0

    # --- Settings ---
    def get_settings(self) -> dict[str, Any]:
        defaults = {
            "icloud_prime_url": os.environ.get("ICLOUD_PRIME_URL", "http://127.0.0.1:8081"),
            "allow_direct_egress_fallback": True,
            "default_proxy_region": "any",
            "default_proxy_protocol": "socks5h",
            "proxy_rotation_strategy": "round_robin",
            "block_heavy_media_default": False,
        }
        sec = self._read_secrets()
        saved = sec.get("settings", {})
        merged = {**defaults, **saved}
        merged["has_icloud_prime_token"] = bool(sec.get("icloud_prime_token"))
        merged["masked_icloud_prime_token"] = mask_secret(str(sec.get("icloud_prime_token") or ""))
        return merged

    def update_settings(self, patch: dict[str, Any]) -> dict[str, Any]:
        with self._lock:
            secrets = self._read_secrets()
            cur = secrets.get("settings", {})
            for k in (
                "icloud_prime_url",
                "allow_direct_egress_fallback",
                "default_proxy_region",
                "default_proxy_protocol",
                "proxy_rotation_strategy",
                "block_heavy_media_default",
            ):
                if k in patch:
                    cur[k] = patch[k]
            if "icloud_prime_token" in patch and patch["icloud_prime_token"] is not None:
                tok = str(patch["icloud_prime_token"]).strip()
                if tok or patch.get("clear_icloud_prime_token"):
                    secrets["icloud_prime_token"] = tok
            secrets["settings"] = cur
            self._write_secrets(secrets)
        return self.get_settings()

    def get_icloud_prime_token(self) -> str:
        return str(self._read_secrets().get("icloud_prime_token") or "").strip()

    # --- Built-in Mailbox Vault (Microsoft Graph OAuth2 + iCloud IMAP / Pickup / Prime) ---
    def upsert_icloud_master(
        self,
        *,
        email: str,
        app_password: str,
        imap_host: str = "imap.mail.me.com",
        imap_port: int = 993,
    ) -> dict[str, Any]:
        addr = email.strip().lower()
        if not _EMAIL_BASIC_RE.match(addr):
            raise ValueError("请输入有效的 iCloud 主邮箱地址")
        clean_pwd = app_password.strip()
        host = (imap_host or "imap.mail.me.com").strip()
        port = int(imap_port or 993)

        with self._lock:
            secrets = self._read_secrets()
            existing = secrets["icloud_masters"].get(addr, {})
            final_pwd = clean_pwd or existing.get("app_password", "")
            if not final_pwd:
                raise ValueError("请输入 iCloud 应用专用密码 (xxxx-xxxx-xxxx-xxxx)")
            secrets["icloud_masters"][addr] = {
                "email": addr,
                "app_password": final_pwd,
                "imap_host": host,
                "imap_port": port,
                "updated_at": time.time(),
            }
            self._write_secrets(secrets)
            # Also register the master address itself as a directly readable mailbox
            self.upsert_mailbox_credentials(
                [
                    (
                        addr,
                        {
                            "kind": "icloud_imap",
                            "master_email": addr,
                            "imap_host": host,
                            "imap_port": port,
                        },
                    )
                ]
            )

            with self._connect() as conn:
                conn.execute(
                    """
                    INSERT INTO mail_accounts (email, source, kind, master_email, label, status, has_token, synced_at)
                    VALUES (?, 'icloud', 'icloud_imap', ?, 'iCloud 主邮箱', 'ready', 1, ?)
                    ON CONFLICT(email) DO UPDATE SET
                        source='icloud',
                        kind='icloud_imap',
                        master_email=excluded.master_email,
                        status='ready',
                        has_token=1,
                        synced_at=excluded.synced_at
                    """,
                    (addr, addr, time.time()),
                )
        return {
            "email": addr,
            "imap_host": host,
            "imap_port": port,
            "masked_password": mask_secret(final_pwd),
        }

    def list_icloud_masters(self) -> list[dict[str, Any]]:
        masters = self._read_secrets().get("icloud_masters", {})
        out = []
        for addr, info in sorted(masters.items()):
            out.append(
                {
                    "email": addr,
                    "imap_host": info.get("imap_host", "imap.mail.me.com"),
                    "imap_port": info.get("imap_port", 993),
                    "masked_password": mask_secret(info.get("app_password", "")),
                    "updated_at": info.get("updated_at", 0),
                }
            )
        return out

    def delete_icloud_master(self, email: str) -> bool:
        addr = email.strip().lower()
        with self._lock:
            secrets = self._read_secrets()
            existed = secrets["icloud_masters"].pop(addr, None) is not None
            self._write_secrets(secrets)
        return existed

    def upsert_mailbox_credentials(self, items: list[tuple[str, dict[str, Any]]]) -> int:
        if not items:
            return 0
        now = time.time()
        rows = [
            (
                addr.strip().lower(),
                str(cred.get("kind") or "microsoft"),
                json.dumps(cred, ensure_ascii=False),
                now,
            )
            for addr, cred in items
            if addr.strip()
        ]
        if not rows:
            return 0
        with self._lock, self._connect_mail_vault() as vconn:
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
        return len(rows)

    def import_maildesk_accounts_records(self, records: list[dict[str, Any]]) -> dict[str, Any]:
        """Fast atomic import of graph-maildesk `accounts.json` records into indexed 0600 vault + mail_accounts."""
        now = time.time()
        cred_items: list[tuple[str, dict[str, Any]]] = []
        db_rows: list[tuple[str, str, str, str, str, int, float]] = []
        skipped = 0

        for row in records:
            if not isinstance(row, dict):
                skipped += 1
                continue
            email_addr = str(row.get("email") or "").strip().lower()
            client_id = str(row.get("client") or row.get("client_id") or "").strip().lower()
            refresh_tok = str(row.get("refreshToken") or row.get("refresh_token") or "").strip()
            if not _EMAIL_BASIC_RE.match(email_addr) or not client_id or not refresh_tok:
                skipped += 1
                continue
            cred_items.append(
                (
                    email_addr,
                    {
                        "kind": "microsoft",
                        "client_id": client_id,
                        "refresh_token": refresh_tok,
                    },
                )
            )
            db_rows.append((email_addr, "hotmail", "microsoft", "", "", 1, now))

        with self._lock:
            self.upsert_mailbox_credentials(cred_items)
            if db_rows:
                with self._connect() as conn:
                    conn.executemany(
                        """
                        INSERT INTO mail_accounts (
                            email, source, kind, master_email, label, status, last_error, has_token, synced_at
                        )
                        VALUES (?, ?, ?, ?, ?, 'ready', '', ?, ?)
                        ON CONFLICT(email) DO UPDATE SET
                            source=excluded.source,
                            kind=excluded.kind,
                            status='ready',
                            last_error='',
                            has_token=1,
                            synced_at=excluded.synced_at
                        """,
                        db_rows,
                    )

        self.log_audit("mail_vault", "import_maildesk_json", {"imported": len(db_rows), "skipped": skipped})
        return {"imported": len(db_rows), "skipped": skipped}

    def import_mailboxes_bulk(
        self,
        raw_text: str,
        *,
        default_kind: str = "auto",
        icloud_master_email: str = "",
    ) -> dict[str, Any]:
        """Import Microsoft Graph OAuth2 records and iCloud Hide-My-Email / IMAP / Pickup mailboxes:
        - Maildesk JSON array: `[{"email", "client", "refreshToken"}, ...]`
        - Microsoft 4-part: `email----password----client_id----refresh_token`
        - Microsoft 3-part: `email----client_id----refresh_token`
        - iCloud Pickup URL: `alias@icloud.com----https://.../api/pickup/<64hex>`
        - iCloud Standalone IMAP: `alias@icloud.com----master@icloud.com----app_password` or `master@icloud.com----app_password`
        - iCloud Alias bound to saved master: `alias@icloud.com` (with `icloud_master_email` selected)
        """
        stripped = (raw_text or "").strip()
        if stripped.startswith("["):
            try:
                parsed = json.loads(stripped)
                if isinstance(parsed, list):
                    res = self.import_maildesk_accounts_records(parsed)
                    return {"imported": res["imported"], "invalid_lines": []}
            except Exception:
                pass

        added_or_updated = 0
        invalid_lines: list[int] = []
        now = time.time()
        master_default = icloud_master_email.strip().lower()

        with self._lock:
            secrets = self._read_secrets()
            masters = secrets["icloud_masters"]
            masters_dirty = False
            cred_items: list[tuple[str, dict[str, Any]]] = []
            db_rows: list[tuple[str, str, str, str, str, int, float]] = []

            for idx, raw_line in enumerate((raw_text or "").splitlines(), start=1):
                line = raw_line.strip()
                if not line or line.startswith("#"):
                    continue

                parts = [p.strip() for p in line.split("----")] if "----" in line else [line]
                email_addr = parts[0].lower()
                if not _EMAIL_BASIC_RE.match(email_addr) or len(email_addr) > 254:
                    invalid_lines.append(idx)
                    continue

                # Case A: Microsoft 4-part (email----pwd----client_id----refresh_token)
                if len(parts) >= 4 and _UUID_CLIENT_RE.match(parts[2]) and parts[3]:
                    client_id = parts[2].lower()
                    refresh_tok = "----".join(parts[3:]).strip()
                    cred_items.append(
                        (
                            email_addr,
                            {
                                "kind": "microsoft",
                                "client_id": client_id,
                                "refresh_token": refresh_tok,
                            },
                        )
                    )
                    db_rows.append((email_addr, "hotmail", "microsoft", "", "", 1, now))
                    added_or_updated += 1
                    continue

                # Case B: Microsoft 3-part (email----client_id----refresh_token)
                if len(parts) == 3 and _UUID_CLIENT_RE.match(parts[1]) and parts[2]:
                    cred_items.append(
                        (
                            email_addr,
                            {
                                "kind": "microsoft",
                                "client_id": parts[1].lower(),
                                "refresh_token": parts[2],
                            },
                        )
                    )
                    db_rows.append((email_addr, "hotmail", "microsoft", "", "", 1, now))
                    added_or_updated += 1
                    continue

                # Case C: iCloud Pickup URL (alias----http(s)://.../api/pickup/...)
                if len(parts) == 2 and parts[1].startswith(("http://", "https://")):
                    cred_items.append(
                        (
                            email_addr,
                            {
                                "kind": "icloud_pickup",
                                "pickup_url": parts[1],
                            },
                        )
                    )
                    db_rows.append((email_addr, "icloud", "icloud_pickup", "", "固定取件链接", 1, now))
                    added_or_updated += 1
                    continue

                # Case D: iCloud Alias + Master + App Password (alias----master@icloud.com----xxxx-xxxx-xxxx-xxxx)
                if len(parts) == 3 and _EMAIL_BASIC_RE.match(parts[1].lower()) and parts[2]:
                    m_addr = parts[1].lower()
                    app_pwd = parts[2]
                    masters[m_addr] = {
                        "email": m_addr,
                        "app_password": app_pwd,
                        "imap_host": masters.get(m_addr, {}).get("imap_host", "imap.mail.me.com"),
                        "imap_port": int(masters.get(m_addr, {}).get("imap_port", 993)),
                        "updated_at": now,
                    }
                    masters_dirty = True
                    cred_items.append(
                        (
                            email_addr,
                            {
                                "kind": "icloud_imap",
                                "master_email": m_addr,
                            },
                        )
                    )
                    db_rows.append((email_addr, "icloud", "icloud_imap", m_addr, "iCloud 隐藏邮箱", 1, now))
                    added_or_updated += 1
                    continue

                # Case E: iCloud Master + App Password (master@icloud.com----xxxx-xxxx-xxxx-xxxx)
                if len(parts) == 2 and parts[1] and not _UUID_CLIENT_RE.match(parts[1]):
                    app_pwd = parts[1]
                    masters[email_addr] = {
                        "email": email_addr,
                        "app_password": app_pwd,
                        "imap_host": masters.get(email_addr, {}).get("imap_host", "imap.mail.me.com"),
                        "imap_port": int(masters.get(email_addr, {}).get("imap_port", 993)),
                        "updated_at": now,
                    }
                    masters_dirty = True
                    cred_items.append(
                        (
                            email_addr,
                            {
                                "kind": "icloud_imap",
                                "master_email": email_addr,
                            },
                        )
                    )
                    db_rows.append((email_addr, "icloud", "icloud_imap", email_addr, "iCloud 邮箱", 1, now))
                    added_or_updated += 1
                    continue

                # Case F: Single email address (bind to selected iCloud master if available)
                if len(parts) == 1:
                    chosen_master = master_default
                    if not chosen_master and len(masters) == 1:
                        chosen_master = next(iter(masters.keys()))
                    if chosen_master and chosen_master in masters:
                        cred_items.append(
                            (
                                email_addr,
                                {
                                    "kind": "icloud_imap",
                                    "master_email": chosen_master,
                                },
                            )
                        )
                        db_rows.append(
                            (email_addr, "icloud", "icloud_imap", chosen_master, "iCloud 隐藏邮箱", 1, now)
                        )
                        added_or_updated += 1
                        continue
                    if default_kind == "icloud":
                        invalid_lines.append(idx)
                        continue

                invalid_lines.append(idx)

            if masters_dirty:
                self._write_secrets(secrets)
            if cred_items:
                self.upsert_mailbox_credentials(cred_items)
            if db_rows:
                with self._connect() as conn:
                    conn.executemany(
                        """
                        INSERT INTO mail_accounts (
                            email, source, kind, master_email, label, status, last_error, has_token, synced_at
                        )
                        VALUES (?, ?, ?, ?, ?, 'ready', '', ?, ?)
                        ON CONFLICT(email) DO UPDATE SET
                            source=excluded.source,
                            kind=excluded.kind,
                            master_email=excluded.master_email,
                            label=CASE WHEN excluded.label != '' THEN excluded.label ELSE mail_accounts.label END,
                            status='ready',
                            last_error='',
                            has_token=excluded.has_token,
                            synced_at=excluded.synced_at
                        """,
                        db_rows,
                    )

        self.log_audit("mail_vault", "import", {"count": added_or_updated, "invalid": len(invalid_lines)})
        return {"imported": added_or_updated, "invalid_lines": invalid_lines[:30]}

    def get_mailbox_credential(self, email: str) -> tuple[dict[str, Any] | None, dict[str, Any]]:
        addr = email.strip().lower()
        with self._lock:
            with self._connect() as conn:
                row = conn.execute("SELECT * FROM mail_accounts WHERE email = ?", (addr,)).fetchone()
            if not row:
                return None, {}
            meta = dict(row)
            with self._connect_mail_vault() as vconn:
                vrow = vconn.execute("SELECT cred_json FROM mail_credentials WHERE email = ?", (addr,)).fetchone()
        cred: dict[str, Any] = json.loads(vrow["cred_json"]) if vrow else {}
        m_email = cred.get("master_email") or meta.get("master_email") or ""
        if m_email:
            masters = self._read_secrets().get("icloud_masters", {})
            if m_email in masters:
                m_info = masters[m_email]
                cred.setdefault("app_password", m_info.get("app_password", ""))
                cred.setdefault("imap_host", m_info.get("imap_host", "imap.mail.me.com"))
                cred.setdefault("imap_port", m_info.get("imap_port", 993))
        return meta, cred

    def update_microsoft_refresh_token(self, email: str, new_refresh_token: str) -> None:
        addr = email.strip().lower()
        new_rt = new_refresh_token.strip()
        if not new_rt:
            return
        with self._lock, self._connect_mail_vault() as vconn:
            vrow = vconn.execute("SELECT kind, cred_json FROM mail_credentials WHERE email = ?", (addr,)).fetchone()
            if not vrow:
                return
            cred = json.loads(vrow["cred_json"])
            if isinstance(cred, dict):
                cred["refresh_token"] = new_rt
                vconn.execute(
                    "UPDATE mail_credentials SET cred_json = ?, updated_at = ? WHERE email = ?",
                    (json.dumps(cred, ensure_ascii=False), time.time(), addr),
                )

    def update_mailbox_status(self, email: str, *, status: str, last_error: str = "") -> None:
        addr = email.strip().lower()
        with self._lock, self._connect() as conn:
            conn.execute(
                "UPDATE mail_accounts SET status = ?, last_error = ?, last_checked_at = ? WHERE email = ?",
                (status, last_error[:300], time.time(), addr),
            )

    def delete_mailbox(self, email: str) -> bool:
        addr = email.strip().lower()
        with self._lock:
            with self._connect_mail_vault() as vconn:
                vconn.execute("DELETE FROM mail_credentials WHERE email = ?", (addr,))
            with self._connect() as conn:
                cur = conn.execute("DELETE FROM mail_accounts WHERE email = ?", (addr,))
                return cur.rowcount > 0

    # --- Conversation Folders ---
    def list_run_folders(self) -> list[dict[str, Any]]:
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                """
                SELECT
                    f.id, f.name, f.sort_order, f.created_at, f.updated_at,
                    COALESCE(SUM(CASE WHEN r.is_archived = 0 THEN 1 ELSE 0 END), 0) AS run_count
                FROM run_folders f
                LEFT JOIN agent_runs r ON r.folder_id = f.id
                GROUP BY f.id
                ORDER BY f.sort_order ASC, f.created_at ASC
                """
            ).fetchall()
        return [
            {
                "id": r["id"],
                "name": r["name"],
                "sort_order": int(r["sort_order"]),
                "created_at": r["created_at"],
                "updated_at": r["updated_at"],
                "run_count": int(r["run_count"] or 0),
            }
            for r in rows
        ]

    def create_run_folder(self, name: str) -> dict[str, Any]:
        cleaned = (name or "").strip()[:60]
        if not cleaned:
            raise ValueError("目录名称不能为空")
        fid = f"fld_{uuid.uuid4().hex[:8]}"
        now = time.time()
        with self._lock, self._connect() as conn:
            max_ord = conn.execute("SELECT COALESCE(MAX(sort_order), -1) FROM run_folders").fetchone()[0]
            conn.execute(
                "INSERT INTO run_folders (id, name, sort_order, created_at, updated_at) VALUES (?, ?, ?, ?, ?)",
                (fid, cleaned, int(max_ord) + 1, now, now),
            )
        self.log_audit("run_folder", "create", {"folder_id": fid, "name": cleaned})
        return {
            "id": fid,
            "name": cleaned,
            "sort_order": int(max_ord) + 1,
            "created_at": now,
            "updated_at": now,
            "run_count": 0,
        }

    def rename_run_folder(self, folder_id: str, name: str) -> dict[str, Any] | None:
        cleaned = (name or "").strip()[:60]
        if not cleaned:
            raise ValueError("目录名称不能为空")
        now = time.time()
        with self._lock, self._connect() as conn:
            cur = conn.execute(
                "UPDATE run_folders SET name = ?, updated_at = ? WHERE id = ?",
                (cleaned, now, folder_id),
            )
            if cur.rowcount == 0:
                return None
            row = conn.execute(
                """
                SELECT
                    f.id, f.name, f.sort_order, f.created_at, f.updated_at,
                    COALESCE(SUM(CASE WHEN r.is_archived = 0 THEN 1 ELSE 0 END), 0) AS run_count
                FROM run_folders f
                LEFT JOIN agent_runs r ON r.folder_id = f.id
                WHERE f.id = ?
                GROUP BY f.id
                """,
                (folder_id,),
            ).fetchone()
        self.log_audit("run_folder", "rename", {"folder_id": folder_id, "name": cleaned})
        return dict(row) if row else None

    def delete_run_folder(self, folder_id: str) -> bool:
        with self._lock, self._connect() as conn:
            conn.execute("UPDATE agent_runs SET folder_id = '' WHERE folder_id = ?", (folder_id,))
            cur = conn.execute("DELETE FROM run_folders WHERE id = ?", (folder_id,))
            deleted = cur.rowcount > 0
        if deleted:
            self.log_audit("run_folder", "delete", {"folder_id": folder_id})
        return deleted

    # --- Agent Run Persistence ---
    def save_agent_run(
        self,
        run_id: str,
        *,
        title: str,
        provider_id: str,
        status: str,
        messages: list[dict[str, Any]],
        events: list[dict[str, Any]],
        folder_id: str | None = None,
        usage: dict[str, Any] | None = None,
        checkpoint: dict[str, Any] | None = None,
    ) -> None:
        now = time.time()
        clean_folder = (folder_id or "").strip()
        with self._lock, self._connect() as conn:
            if clean_folder:
                exists = conn.execute("SELECT 1 FROM run_folders WHERE id = ?", (clean_folder,)).fetchone()
                if not exists:
                    clean_folder = ""
            conn.execute(
                """
                INSERT INTO agent_runs (id, title, provider_id, status, created_at, updated_at, folder_id, messages_json, events_json, usage_json, checkpoint_json)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET
                    status=excluded.status,
                    updated_at=excluded.updated_at,
                    messages_json=excluded.messages_json,
                    events_json=excluded.events_json,
                    usage_json=excluded.usage_json,
                    checkpoint_json=CASE WHEN excluded.checkpoint_json = '{}' THEN agent_runs.checkpoint_json ELSE excluded.checkpoint_json END
                """,
                (
                    run_id,
                    title[:120],
                    provider_id,
                    status,
                    now,
                    now,
                    clean_folder,
                    json.dumps(messages, ensure_ascii=False),
                    json.dumps(events[-300:], ensure_ascii=False),
                    json.dumps(usage or {}, ensure_ascii=False),
                    json.dumps(checkpoint or {}, ensure_ascii=False),
                ),
            )

    def update_agent_run_checkpoint(self, run_id: str, checkpoint: dict[str, Any]) -> bool:
        with self._lock, self._connect() as conn:
            cur = conn.execute(
                "UPDATE agent_runs SET checkpoint_json = ?, updated_at = ? WHERE id = ?",
                (json.dumps(checkpoint, ensure_ascii=False), time.time(), run_id),
            )
            return cur.rowcount > 0

    def list_interrupted_agent_runs(self) -> list[dict[str, Any]]:
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                "SELECT id, title, provider_id, status FROM agent_runs WHERE status IN ('running', 'waiting_for_human')"
            ).fetchall()
        return [dict(row) for row in rows]

    @staticmethod
    def _format_run_row(row: Any) -> dict[str, Any]:
        d = dict(row)
        d["is_pinned"] = bool(d.get("is_pinned", 0))
        d["is_archived"] = bool(d.get("is_archived", 0))
        d["folder_id"] = str(d.get("folder_id") or "")
        return d

    def list_agent_runs(
        self,
        *,
        archived: bool = False,
        include_all: bool = False,
        search: str = "",
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if not include_all:
            clauses.append("is_archived = ?")
            params.append(1 if archived else 0)
        kw = search.strip()
        if kw:
            clauses.append("title LIKE ?")
            params.append(f"%{kw}%")
        where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        params.append(max(1, min(limit, 200)))
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                f"""
                SELECT id, title, provider_id, status, created_at, updated_at, is_pinned, is_archived, folder_id
                FROM agent_runs
                {where_sql}
                ORDER BY is_pinned DESC, updated_at DESC
                LIMIT ?
                """,
                tuple(params),
            ).fetchall()
        return [self._format_run_row(r) for r in rows]

    def count_agent_runs(self) -> dict[str, int]:
        with self._lock, self._connect() as conn:
            row = conn.execute(
                """
                SELECT
                    COALESCE(SUM(CASE WHEN is_archived = 0 THEN 1 ELSE 0 END), 0) AS active_cnt,
                    COALESCE(SUM(CASE WHEN is_archived = 1 THEN 1 ELSE 0 END), 0) AS archived_cnt,
                    COALESCE(SUM(CASE WHEN is_archived = 0 AND is_pinned = 1 THEN 1 ELSE 0 END), 0) AS pinned_cnt
                FROM agent_runs
                """
            ).fetchone()
        return {
            "active": int(row["active_cnt"] if row else 0),
            "archived": int(row["archived_cnt"] if row else 0),
            "pinned": int(row["pinned_cnt"] if row else 0),
        }

    def get_agent_run_meta(self, run_id: str) -> dict[str, Any] | None:
        with self._lock, self._connect() as conn:
            row = conn.execute(
                "SELECT id, title, provider_id, status, created_at, updated_at, is_pinned, is_archived, folder_id FROM agent_runs WHERE id = ?",
                (run_id,),
            ).fetchone()
        return self._format_run_row(row) if row else None

    def get_agent_run(self, run_id: str, *, include_messages: bool = True) -> dict[str, Any] | None:
        message_column = ", messages_json" if include_messages else ""
        with self._lock, self._connect() as conn:
            row = conn.execute(
                f"SELECT id, title, provider_id, status, created_at, updated_at, is_pinned, is_archived, folder_id, events_json, usage_json, checkpoint_json{message_column} FROM agent_runs WHERE id = ?",
                (run_id,),
            ).fetchone()
        if not row:
            return None
        d = self._format_run_row(row)
        if include_messages:
            d["messages"] = json.loads(d.pop("messages_json", "[]"))
        d["events"] = json.loads(d.pop("events_json", "[]"))
        try:
            d["usage"] = json.loads(d.pop("usage_json", "{}") or "{}")
        except (TypeError, ValueError):
            d["usage"] = {}
        try:
            d["checkpoint"] = json.loads(d.pop("checkpoint_json", "{}") or "{}")
        except (TypeError, ValueError):
            d["checkpoint"] = {}
        return d

    def update_agent_run_meta(
        self,
        run_id: str,
        *,
        title: str | None = None,
        is_pinned: bool | None = None,
        is_archived: bool | None = None,
        folder_id: str | None = None,
    ) -> dict[str, Any] | None:
        cleaned_title: str | None = None
        if title is not None:
            cleaned_title = title.strip()[:120]
            if not cleaned_title:
                raise ValueError("会话名称不能为空")

        with self._lock, self._connect() as conn:
            row = conn.execute(
                "SELECT id, title, provider_id, status, created_at, updated_at, is_pinned, is_archived, folder_id FROM agent_runs WHERE id = ?",
                (run_id,),
            ).fetchone()
            if not row:
                return None

            next_title = cleaned_title if cleaned_title is not None else row["title"]
            next_pinned = int(bool(is_pinned)) if is_pinned is not None else int(row["is_pinned"])
            next_archived = int(bool(is_archived)) if is_archived is not None else int(row["is_archived"])
            next_folder = str(row["folder_id"] or "")
            if folder_id is not None:
                cand = folder_id.strip()
                if cand:
                    exists = conn.execute("SELECT 1 FROM run_folders WHERE id = ?", (cand,)).fetchone()
                    if not exists:
                        raise ValueError("目标目录不存在")
                next_folder = cand

            if is_archived is True and is_pinned is None:
                next_pinned = 0
            elif is_pinned is True and is_archived is None:
                next_archived = 0

            conn.execute(
                "UPDATE agent_runs SET title = ?, is_pinned = ?, is_archived = ?, folder_id = ? WHERE id = ?",
                (next_title, next_pinned, next_archived, next_folder, run_id),
            )
            updated = conn.execute(
                "SELECT id, title, provider_id, status, created_at, updated_at, is_pinned, is_archived, folder_id FROM agent_runs WHERE id = ?",
                (run_id,),
            ).fetchone()

        result = self._format_run_row(updated)
        self.log_audit(
            "agent_run",
            "update_meta",
            {
                "run_id": run_id,
                "title": result["title"],
                "is_pinned": result["is_pinned"],
                "is_archived": result["is_archived"],
                "folder_id": result["folder_id"],
            },
        )
        return result

    def delete_agent_run(self, run_id: str) -> bool:
        with self._lock, self._connect() as conn:
            cur = conn.execute("DELETE FROM agent_runs WHERE id = ?", (run_id,))
            deleted = cur.rowcount > 0
        if deleted:
            self.log_audit("agent_run", "delete", {"run_id": run_id})
        return deleted
