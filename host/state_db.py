"""SQLite state ledger + owner-only (0600) secrets vault on the Host Plane."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import math
import os
import re
import secrets
import sqlite3
import threading
import time
import uuid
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
        self._db_metrics_lock = threading.Lock()
        self._db_metrics: dict[str, float | int] = {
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
        enc_key = hmac.new(self._vault_master_key, b"jinghong-vault-enc-v1", hashlib.sha256).digest()
        mac_key = hmac.new(self._vault_master_key, b"jinghong-vault-mac-v1", hashlib.sha256).digest()
        return enc_key, mac_key

    def encrypt_secret(self, plaintext: str) -> str:
        """Encrypt to `v1:` + base64(nonce ‖ ciphertext ‖ tag); empty input stays empty."""
        if not plaintext:
            return ""
        enc_key, mac_key = self._vault_subkeys()
        data = plaintext.encode("utf-8")
        nonce = secrets.token_bytes(VAULT_NONCE_LEN)
        out = bytearray()
        for block_idx in range((len(data) + 31) // 32):
            stream = hmac.new(
                enc_key, nonce + block_idx.to_bytes(8, "big"), hashlib.sha256
            ).digest()
            chunk = data[block_idx * 32 : (block_idx + 1) * 32]
            out.extend(b ^ k for b, k in zip(chunk, stream))
        ciphertext = bytes(out)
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
        out = bytearray()
        for block_idx in range((len(ciphertext) + 31) // 32):
            stream = hmac.new(
                enc_key, nonce + block_idx.to_bytes(8, "big"), hashlib.sha256
            ).digest()
            chunk = ciphertext[block_idx * 32 : (block_idx + 1) * 32]
            out.extend(b ^ k for b, k in zip(chunk, stream))
        return bytes(out).decode("utf-8")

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
            data.setdefault("icloud_prime_token_bound_url", "")
            data.setdefault("cf_temp_email_providers", {})
            data.setdefault("yescaptcha_client_key", "")
            data.setdefault("yescaptcha_key_api_base", "")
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
    def _connect(self, *, immediate: bool = False) -> Iterator[sqlite3.Connection]:
        started = time.perf_counter()
        busy_error = False
        conn: sqlite3.Connection | None = None
        try:
            try:
                conn = sqlite3.connect(
                    str(self.db_path),
                    timeout=15.0,
                    isolation_level=None if immediate else "",
                    check_same_thread=False,
                )
                conn.row_factory = sqlite3.Row
                conn.execute("PRAGMA busy_timeout=15000;")
                conn.execute("PRAGMA foreign_keys=ON;")
                conn.execute("PRAGMA temp_store=MEMORY;")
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
            except sqlite3.OperationalError as exc:
                msg = str(exc).lower()
                busy_error = "locked" in msg or "busy" in msg
                raise
        finally:
            if conn is not None:
                conn.close()
            self._record_db_metric((time.perf_counter() - started) * 1000.0, busy_error)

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

    def get_db_metrics(self) -> dict[str, float | int]:
        with self._db_metrics_lock:
            metrics = dict(self._db_metrics)
        connections = int(metrics["connections"])
        metrics["avg_ms"] = round(float(metrics["total_ms"]) / connections, 2) if connections else 0.0
        metrics["total_ms"] = round(float(metrics["total_ms"]), 2)
        metrics["max_ms"] = round(float(metrics["max_ms"]), 2)
        return metrics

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
            init_host_state_db(conn)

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
            for eid, sec in self.get_vault_secret_pairs()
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
            except ValueError:
                continue

        sec_data = self._read_secrets()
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
                    plain, _, _ = self._inspect_encrypted_field(notif.get(field))
                    _add(plain)
            providers = sec_data.get("providers")
            if isinstance(providers, dict):
                for pkey in providers.values():
                    plain_blob, _, _ = self._inspect_encrypted_field(pkey)
                    for single_key in parse_api_keys(plain_blob):
                        _add(single_key)
            yc_plain, _, _ = self._inspect_encrypted_field(sec_data.get("yescaptcha_client_key"))
            _add(yc_plain)
            prime_plain, _, _ = self._inspect_encrypted_field(sec_data.get("icloud_prime_token"))
            _add(prime_plain)
            masters = sec_data.get("icloud_masters")
            if isinstance(masters, dict):
                for item in masters.values():
                    if isinstance(item, dict):
                        pw_plain, _, _ = self._inspect_encrypted_field(item.get("app_password"))
                        _add(pw_plain)
            cf_providers = sec_data.get("cf_temp_email_providers")
            if isinstance(cf_providers, dict):
                for item in cf_providers.values():
                    if isinstance(item, dict):
                        for field in ("admin_password_enc", "site_password_enc"):
                            cf_plain, _, _ = self._inspect_encrypted_field(item.get(field))
                            _add(cf_plain)
            proxies = sec_data.get("proxies")
            if isinstance(proxies, dict):
                for pval in proxies.values():
                    s_val = str(pval or "").strip()
                    if "@" in s_val or s_val.startswith("gp_"):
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

        secret_pairs = self._collect_audit_redaction_pairs()
        raw_details: list[dict[str, Any]] = []
        for r in rows:
            detail = self._json_load(r["detail_json"], {})
            if not isinstance(detail, dict):
                detail = {"value": detail}
            raw_details.append(detail)
        # Redact all parsed detail dicts in ONE batched call so secret variants & TOTP
        # parsing are built once per query rather than once per audit row.
        redacted_details: list[dict[str, Any]] = redact_secret_values(
            raw_details,
            secret_pairs,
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
        api_key: str = "",
        api_keys: list[str] | None = None,
        extra_headers: dict[str, str] | None = None,
        proxy_url: str = "",
        max_tokens: int = 0,
        context_window: int = 0,
        input_price_per_1m: float = 0.0,
        output_price_per_1m: float = 0.0,
        is_default: bool = False,
        is_vision: bool = False,
        is_utility: bool | None = None,
        reasoning_effort: str = "",
        reasoning_efforts: list[str] | None = None,
        provider_id: str = "",
    ) -> dict[str, Any]:
        pid = provider_id or f"prov_{uuid.uuid4().hex[:10]}"
        now = time.time()
        headers_json = json.dumps(extra_headers or {}, ensure_ascii=False)
        clean_effort = normalize_reasoning_effort_token(reasoning_effort)
        clean_efforts = normalize_reasoning_efforts(reasoning_efforts) if reasoning_efforts is not None else []
        if clean_efforts and clean_effort and clean_effort not in clean_efforts:
            raise ValueError(
                f"所选思考强度 `{clean_effort}` 不在该模型供应商声明的选项中（{', '.join(clean_efforts)}）"
            )
        efforts_json = json.dumps(clean_efforts, ensure_ascii=False)

        # 0 means "not specified": preserve the existing budget when editing the same model.
        requested_max = int(max_tokens or 0)
        if requested_max <= 0:
            existing = self.get_provider(pid) if provider_id else None
            if existing and existing["model"] == model.strip():
                requested_max = int(existing.get("max_tokens") or 0)
            requested_max = requested_max if requested_max > 0 else DEFAULT_MAX_TOKENS
        requested_max = resolve_max_tokens({"max_tokens": requested_max})
        clean_ctx = self._clean_nonneg_int(context_window, cap=10_000_000)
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
                    new_proto = protocol.strip().lower()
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
            if merged_keys:
                secrets["providers"][pid] = self.encrypt_secret("\n".join(merged_keys))
            elif pid not in secrets["providers"]:
                secrets["providers"][pid] = ""
            self._write_secrets(secrets)

            with self._connect() as conn:
                existing_count = conn.execute("SELECT COUNT(*) FROM ai_providers").fetchone()[0]
                make_def = 1 if (is_default or existing_count == 0) else 0
                if make_def:
                    conn.execute("UPDATE ai_providers SET is_default = 0")
                if is_utility is True:
                    conn.execute("UPDATE ai_providers SET is_utility = 0 WHERE id != ?", (pid,))
                insert_util = 1 if is_utility else 0
                update_util_arg = None if is_utility is None else (1 if is_utility else 0)
                conn.execute(
                    """
                    INSERT INTO ai_providers (
                        id, name, protocol, base_url, model, extra_headers_json,
                        proxy_url, temperature, max_tokens, context_window,
                        input_price_per_1m, output_price_per_1m,
                        is_vision, is_utility, is_default, reasoning_effort, reasoning_efforts_json, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(id) DO UPDATE SET
                        name=excluded.name,
                        protocol=excluded.protocol,
                        base_url=excluded.base_url,
                        model=excluded.model,
                        extra_headers_json=excluded.extra_headers_json,
                        proxy_url=excluded.proxy_url,
                        temperature=excluded.temperature,
                        max_tokens=excluded.max_tokens,
                        context_window=excluded.context_window,
                        input_price_per_1m=excluded.input_price_per_1m,
                        output_price_per_1m=excluded.output_price_per_1m,
                        is_vision=excluded.is_vision,
                        is_utility=CASE WHEN ? IS NULL THEN ai_providers.is_utility ELSE ? END,
                        is_default=CASE WHEN excluded.is_default=1 THEN 1 ELSE ai_providers.is_default END,
                        reasoning_effort=excluded.reasoning_effort,
                        reasoning_efforts_json=excluded.reasoning_efforts_json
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
                        clean_ctx,
                        clean_in_price,
                        clean_out_price,
                        1 if is_vision else 0,
                        insert_util,
                        make_def,
                        clean_effort,
                        efforts_json,
                        now,
                        update_util_arg,
                        update_util_arg,
                    ),
                )
        self.log_audit("ai_provider", "upsert", {"provider_id": pid, "name": name, "protocol": protocol, "model": model})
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
