"""SQLite state ledger + owner-only (0600) secrets vault on the Host Plane."""

from __future__ import annotations

import json
import os
import sqlite3
import threading
import time
import uuid
from pathlib import Path
from typing import Any

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DATA_DIR = Path(os.environ.get("WORKBENCH_DATA_DIR", str(PROJECT_ROOT / "data"))).resolve()
SANDBOX_HOST_ROOT = DATA_DIR / "sandbox_root"
DB_PATH = DATA_DIR / "host_state.db"
SECRETS_PATH = DATA_DIR / "secrets.json"


def mask_secret(val: str) -> str:
    s = (val or "").strip()
    if not s:
        return ""
    if len(s) <= 8:
        return s[:2] + "***"
    return f"{s[:6]}...{s[-4:]}"


class HostStateStore:
    """Thread-safe SQLite database and 0600 file secret store (secrets never enter sandbox)."""

    def __init__(self, data_dir: Path | None = None) -> None:
        self.data_dir = (data_dir or DATA_DIR).resolve()
        self.sandbox_root = self.data_dir / "sandbox_root"
        self.db_path = self.data_dir / "host_state.db"
        self.secrets_path = self.data_dir / "secrets.json"
        self._lock = threading.RLock()

        self.data_dir.mkdir(parents=True, exist_ok=True)
        for sub in ("workspace", "workspace/scripts", "artifacts", "mounts"):
            (self.sandbox_root / sub).mkdir(parents=True, exist_ok=True)

        self._init_secrets_file()
        self._init_db()

    def _init_secrets_file(self) -> None:
        if not self.secrets_path.exists():
            self._write_secrets({"providers": {}, "proxies": {}, "settings": {}})
        else:
            os.chmod(self.secrets_path, 0o600)

    def _read_secrets(self) -> dict[str, Any]:
        with self._lock:
            try:
                data = json.loads(self.secrets_path.read_text(encoding="utf-8"))
                if not isinstance(data, dict):
                    return {"providers": {}, "proxies": {}, "settings": {}}
                data.setdefault("providers", {})
                data.setdefault("proxies", {})
                data.setdefault("settings", {})
                return data
            except Exception:
                return {"providers": {}, "proxies": {}, "settings": {}}

    def _write_secrets(self, payload: dict[str, Any]) -> None:
        with self._lock:
            tmp = self.secrets_path.with_suffix(".json.tmp")
            fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(payload, f, ensure_ascii=False, indent=2)
            os.replace(str(tmp), str(self.secrets_path))
            os.chmod(self.secrets_path, 0o600)

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), timeout=15.0, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA foreign_keys=ON;")
        return conn

    def _init_db(self) -> None:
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
                    max_tokens INTEGER NOT NULL DEFAULT 4096,
                    is_default INTEGER NOT NULL DEFAULT 0,
                    created_at REAL NOT NULL
                );

                CREATE TABLE IF NOT EXISTS proxy_entries (
                    id TEXT PRIMARY KEY,
                    kind TEXT NOT NULL,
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
                    checked_at REAL DEFAULT NULL
                );

                CREATE TABLE IF NOT EXISTS mail_accounts (
                    email TEXT PRIMARY KEY,
                    source TEXT NOT NULL DEFAULT 'hotmail',
                    has_token INTEGER NOT NULL DEFAULT 1,
                    synced_at REAL NOT NULL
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

                CREATE TABLE IF NOT EXISTS mount_grants (
                    id TEXT PRIMARY KEY,
                    host_path TEXT NOT NULL,
                    sandbox_rel_path TEXT NOT NULL,
                    mode TEXT NOT NULL,
                    reason TEXT NOT NULL,
                    requested_by TEXT NOT NULL,
                    status TEXT NOT NULL,
                    ttl_seconds INTEGER NOT NULL DEFAULT 3600,
                    file_count INTEGER NOT NULL DEFAULT 0,
                    total_bytes INTEGER NOT NULL DEFAULT 0,
                    created_at REAL NOT NULL,
                    decided_at REAL DEFAULT NULL,
                    expires_at REAL DEFAULT NULL
                );

                CREATE TABLE IF NOT EXISTS audit_logs (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    ts REAL NOT NULL,
                    category TEXT NOT NULL,
                    action TEXT NOT NULL,
                    detail_json TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS agent_runs (
                    id TEXT PRIMARY KEY,
                    title TEXT NOT NULL,
                    provider_id TEXT NOT NULL,
                    status TEXT NOT NULL,
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL,
                    messages_json TEXT NOT NULL DEFAULT '[]',
                    events_json TEXT NOT NULL DEFAULT '[]'
                );
                """
            )

    def log_audit(self, category: str, action: str, detail: dict[str, Any]) -> None:
        with self._lock, self._connect() as conn:
            conn.execute(
                "INSERT INTO audit_logs (ts, category, action, detail_json) VALUES (?, ?, ?, ?)",
                (time.time(), category, action, json.dumps(detail, ensure_ascii=False)),
            )

    def list_audit_logs(self, limit: int = 100) -> list[dict[str, Any]]:
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                "SELECT id, ts, category, action, detail_json FROM audit_logs ORDER BY id DESC LIMIT ?",
                (limit,),
            ).fetchall()
        out = []
        for r in rows:
            d = dict(r)
            try:
                d["detail"] = json.loads(d.pop("detail_json"))
            except Exception:
                d["detail"] = {}
            out.append(d)
        return out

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
        max_tokens: int = 4096,
        is_default: bool = False,
        provider_id: str = "",
    ) -> dict[str, Any]:
        pid = provider_id or f"prov_{uuid.uuid4().hex[:10]}"
        now = time.time()
        headers_json = json.dumps(extra_headers or {}, ensure_ascii=False)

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
                        proxy_url, temperature, max_tokens, is_default, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(id) DO UPDATE SET
                        name=excluded.name,
                        protocol=excluded.protocol,
                        base_url=excluded.base_url,
                        model=excluded.model,
                        extra_headers_json=excluded.extra_headers_json,
                        proxy_url=excluded.proxy_url,
                        temperature=excluded.temperature,
                        max_tokens=excluded.max_tokens,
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
                        int(max_tokens),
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
        item["extra_headers"] = json.loads(item.pop("extra_headers_json", "{}") or "{}")
        raw_key = self._read_secrets().get("providers", {}).get(item["id"], "")
        item["has_api_key"] = bool(raw_key)
        item["masked_api_key"] = mask_secret(raw_key)
        if include_secret:
            item["api_key"] = raw_key
        return item

    def set_default_provider(self, provider_id: str) -> None:
        with self._lock, self._connect() as conn:
            conn.execute("UPDATE ai_providers SET is_default = 0")
            conn.execute("UPDATE ai_providers SET is_default = 1 WHERE id = ?", (provider_id,))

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

    # --- GhostProxies & Custom Proxy Vault ---
    def add_proxy_entries_bulk(self, raw_text: str, region_default: str = "any") -> dict[str, Any]:
        """Parse multi-line input supporting:
        1. Raw GhostProxies keys (`gp_<hex>`)
        2. 4-part ledger lines from ghostproxies-register (`email----password----gp_xxxx----timestamp`)
        3. Standard proxy URLs (`socks5h://...`, `socks5://...`, `http://...`, `https://...`)
        """
        added = 0
        skipped = 0
        now = time.time()
        with self._lock:
            secrets = self._read_secrets()
            existing_raw = set(secrets["proxies"].values())
            with self._connect() as conn:
                for raw_line in (raw_text or "").splitlines():
                    line = raw_line.strip()
                    if not line or line.startswith("#"):
                        continue

                    kind = ""
                    secret_val = ""
                    label = ""

                    if "----" in line:
                        parts = [p.strip() for p in line.split("----") if p.strip()]
                        gp_match = next((p for p in parts if p.startswith("gp_")), "")
                        if gp_match:
                            kind = "ghostproxies_key"
                            secret_val = gp_match
                            label = parts[0] if "@" in parts[0] else f"GP-{gp_match[:10]}"
                    elif line.startswith("gp_"):
                        kind = "ghostproxies_key"
                        secret_val = line.split()[0]
                        label = f"GhostKey ({secret_val[:10]})"
                    elif line.startswith(("socks5://", "socks5h://", "http://", "https://")):
                        # If it's a gate.ghostproxies.net URL, we can still keep it as custom_url or extract gp_ key
                        kind = "custom_url"
                        secret_val = line
                        label = line.split("@")[-1] if "@" in line else line

                    if not kind or not secret_val or secret_val in existing_raw:
                        skipped += 1
                        continue

                    pid = f"px_{uuid.uuid4().hex[:10]}"
                    secrets["proxies"][pid] = secret_val
                    existing_raw.add(secret_val)
                    conn.execute(
                        """
                        INSERT INTO proxy_entries (id, kind, label, masked_value, region_default, status, created_at)
                        VALUES (?, ?, ?, ?, ?, 'unchecked', ?)
                        """,
                        (pid, kind, label[:80], mask_secret(secret_val), region_default or "any", now),
                    )
                    added += 1
            self._write_secrets(secrets)
        self.log_audit("proxy_pool", "import", {"added": added, "skipped": skipped})
        return {"added": added, "skipped": skipped}

    def list_proxies(self) -> list[dict[str, Any]]:
        with self._lock, self._connect() as conn:
            rows = conn.execute("SELECT * FROM proxy_entries ORDER BY created_at DESC").fetchall()
        return [dict(r) for r in rows]

    def get_proxy_secret(self, proxy_id: str) -> tuple[dict[str, Any] | None, str]:
        with self._lock, self._connect() as conn:
            row = conn.execute("SELECT * FROM proxy_entries WHERE id = ?", (proxy_id,)).fetchone()
        if not row:
            return None, ""
        secret = self._read_secrets().get("proxies", {}).get(proxy_id, "")
        return dict(row), secret

    def pick_usable_proxy(self) -> tuple[dict[str, Any] | None, str]:
        with self._lock, self._connect() as conn:
            row = conn.execute(
                """
                SELECT * FROM proxy_entries
                WHERE status IN ('active', 'unchecked')
                ORDER BY CASE WHEN status='active' THEN 0 ELSE 1 END, created_at ASC
                LIMIT 1
                """
            ).fetchone()
        if not row:
            return None, ""
        d = dict(row)
        return d, self._read_secrets().get("proxies", {}).get(d["id"], "")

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
            "maildesk_base_url": os.environ.get("MAILDESK_BASE_URL", "http://127.0.0.1:7777"),
            "allow_direct_egress_fallback": False,
            "default_proxy_region": "any",
            "block_heavy_media_default": False,
        }
        saved = self._read_secrets().get("settings", {})
        return {**defaults, **saved}

    def update_settings(self, patch: dict[str, Any]) -> dict[str, Any]:
        with self._lock:
            secrets = self._read_secrets()
            cur = secrets.get("settings", {})
            for k in (
                "maildesk_base_url",
                "allow_direct_egress_fallback",
                "default_proxy_region",
                "block_heavy_media_default",
            ):
                if k in patch:
                    cur[k] = patch[k]
            secrets["settings"] = cur
            self._write_secrets(secrets)
        return self.get_settings()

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
    ) -> None:
        now = time.time()
        with self._lock, self._connect() as conn:
            conn.execute(
                """
                INSERT INTO agent_runs (id, title, provider_id, status, created_at, updated_at, messages_json, events_json)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET
                    status=excluded.status,
                    updated_at=excluded.updated_at,
                    messages_json=excluded.messages_json,
                    events_json=excluded.events_json
                """,
                (
                    run_id,
                    title[:120],
                    provider_id,
                    status,
                    now,
                    now,
                    json.dumps(messages, ensure_ascii=False),
                    json.dumps(events[-300:], ensure_ascii=False),
                ),
            )

    def list_agent_runs(self, limit: int = 30) -> list[dict[str, Any]]:
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                "SELECT id, title, provider_id, status, created_at, updated_at FROM agent_runs ORDER BY updated_at DESC LIMIT ?",
                (limit,),
            ).fetchall()
        return [dict(r) for r in rows]

    def get_agent_run(self, run_id: str) -> dict[str, Any] | None:
        with self._lock, self._connect() as conn:
            row = conn.execute("SELECT * FROM agent_runs WHERE id = ?", (run_id,)).fetchone()
        if not row:
            return None
        d = dict(row)
        d["messages"] = json.loads(d.pop("messages_json", "[]"))
        d["events"] = json.loads(d.pop("events_json", "[]"))
        return d
