"""Mailbox credentials, tags, site-usage and lease persistence mixin."""

from __future__ import annotations

import json
import sqlite3
import time
import uuid
from typing import Any
from .state_common import (
    _EMAIL_BASIC_RE,
    _UUID_CLIENT_RE,
)
from .cf_temp_email import (
    CfTempEmailError,
    extract_base_url_host,
    normalize_cf_email_base_url,
    normalize_domain_name,
)
from .document_parser import normalize_document_site
from .mail_site_usage import (
    ACTIVE_USAGE_STATUSES,
    MAX_EMAILS_PER_BATCH,
    MAX_TAGS_PER_BATCH,
    MAX_USAGE_EVIDENCE_LEN,
    MAX_USAGE_NOTE_LEN,
    MailSiteUsageConflictError,
    SYSTEM_TAG_PAUSE_ID,
    SYSTEM_TAG_PAUSE_NAME,
    SYSTEM_TAG_PREFER_ID,
    SYSTEM_TAG_PREFER_NAME,
    normalize_purpose,
    normalize_site_key,
    normalize_tag_name,
    normalize_usage_status,
    try_parse_legacy_scope_to_site_key,
    validate_tag_color,
)


class MailMixin:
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
            ms_cred: dict[str, Any] = {
                "kind": "microsoft",
                "client_id": client_id,
                "refresh_token": refresh_tok,
            }
            raw_scope = str(row.get("scope") or row.get("oauth_scope") or "").strip()
            if raw_scope:
                ms_cred["oauth_scope"] = raw_scope[:400]
            cred_items.append((email_addr, ms_cred))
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
        cleaned_raw = (raw_text or "").lstrip("\ufeff")
        stripped = cleaned_raw.strip()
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

            for idx, raw_line in enumerate(cleaned_raw.splitlines(), start=1):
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

                # Case C2: Cloudflare Temp Email Single-Address JWT
                # Format: email----https://worker-api.example.com----<jwt>[----<site_password>]
                if (
                    len(parts) in (3, 4)
                    and parts[1].lower().startswith("https://")
                    and parts[2]
                ):
                    try:
                        norm_cf_base = normalize_cf_email_base_url(parts[1])
                    except CfTempEmailError:
                        invalid_lines.append(idx)
                        continue
                    cf_cred: dict[str, Any] = {
                        "kind": "cf_temp_email_jwt",
                        "base_url": norm_cf_base,
                        "jwt_enc": self.encrypt_secret(parts[2]),
                    }
                    if len(parts) == 4 and parts[3]:
                        cf_cred["site_password_enc"] = self.encrypt_secret(parts[3])
                    cred_items.append((email_addr, cf_cred))
                    db_rows.append(
                        (
                            email_addr,
                            "domain",
                            "cf_temp_email_jwt",
                            extract_base_url_host(norm_cf_base),
                            "域名邮箱 JWT",
                            1,
                            now,
                        )
                    )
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
        eff_kind = str(cred.get("kind") or meta.get("kind") or "")
        if eff_kind in ("cf_temp_email", "cf_temp_email_jwt"):
            jwt_plain, _, jwt_bad = self._inspect_encrypted_field(cred.get("jwt_enc") or cred.get("jwt"))
            site_plain, _, site_bad = self._inspect_encrypted_field(
                cred.get("site_password_enc") or cred.get("site_password")
            )
            if jwt_plain:
                cred["jwt"] = jwt_plain
            if jwt_bad:
                cred["jwt_unreadable"] = True
            if site_plain:
                cred["site_password"] = site_plain
            if site_bad:
                cred["site_password_unreadable"] = True
        elif eff_kind == "icloud_imap" or str(meta.get("source") or "").lower() == "icloud":
            m_email = cred.get("master_email") or meta.get("master_email") or ""
            if m_email:
                masters = self._read_secrets().get("icloud_masters", {})
                if m_email in masters:
                    m_info = masters[m_email]
                    cred.setdefault("app_password", m_info.get("app_password", ""))
                    cred.setdefault("imap_host", m_info.get("imap_host", "imap.mail.me.com"))
                    cred.setdefault("imap_port", m_info.get("imap_port", 993))
        return meta, cred

    def update_microsoft_refresh_token(
        self,
        email: str,
        new_refresh_token: str = "",
        *,
        oauth_scope: str | None = None,
    ) -> None:
        addr = email.strip().lower()
        new_rt = (new_refresh_token or "").strip()
        clean_scope = oauth_scope.strip()[:400] if isinstance(oauth_scope, str) else None
        if not new_rt and clean_scope is None:
            return
        with self._lock, self._connect_mail_vault() as vconn:
            vrow = vconn.execute("SELECT kind, cred_json FROM mail_credentials WHERE email = ?", (addr,)).fetchone()
            if not vrow:
                return
            cred = json.loads(vrow["cred_json"])
            if isinstance(cred, dict):
                changed = False
                if new_rt and cred.get("refresh_token") != new_rt:
                    cred["refresh_token"] = new_rt
                    changed = True
                if clean_scope is not None and cred.get("oauth_scope") != clean_scope:
                    if clean_scope:
                        cred["oauth_scope"] = clean_scope
                    else:
                        cred.pop("oauth_scope", None)
                    changed = True
                if changed:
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

    def delete_mailbox_with_report(self, email: str) -> dict[str, Any]:
        """Delete local mailbox credentials and tag links while preserving `mail_site_usages` history."""
        addr = email.strip().lower()
        with self._lock:
            with self._connect_mail_vault() as vconn:
                vconn.execute("DELETE FROM mail_credentials WHERE email = ?", (addr,))
            with self._connect(immediate=True) as conn:
                usage_stats = conn.execute(
                    """
                    SELECT
                        COUNT(*) AS total_cnt,
                        COALESCE(SUM(CASE WHEN status IN ('reserved', 'registered', 'unknown') THEN 1 ELSE 0 END), 0) AS active_cnt
                    FROM mail_site_usages
                    WHERE email = ?
                    """,
                    (addr,),
                ).fetchone()
                conn.execute("DELETE FROM mail_account_tags WHERE email = ?", (addr,))
                cur = conn.execute("DELETE FROM mail_accounts WHERE email = ?", (addr,))
                return {
                    "deleted": cur.rowcount > 0,
                    "preserved_usage_count": int(usage_stats["total_cnt"] or 0) if usage_stats else 0,
                    "active_usage_count": int(usage_stats["active_cnt"] or 0) if usage_stats else 0,
                }

    def delete_mailbox(self, email: str) -> bool:
        return bool(self.delete_mailbox_with_report(email)["deleted"])

    def stage_unowned_mailbox_for_cleanup(
        self,
        email: str,
        *,
        expected_provider_id: str,
        expected_remote_address_id: Any = None,
    ) -> dict[str, Any]:
        """Atomically verify ownership + mark `cleanup_pending` BEFORE remote deletion (preserving credentials)."""
        addr = email.strip().lower()
        exp_pid = str(expected_provider_id or "").strip()
        exp_rid_ok = (
            isinstance(expected_remote_address_id, int)
            and not isinstance(expected_remote_address_id, bool)
            and expected_remote_address_id > 0
        )
        exp_rid = expected_remote_address_id if exp_rid_ok else None
        if not addr or not exp_pid:
            return {"staged": False, "reason": "ownership_unverified"}

        with self._lock:
            with self._connect(immediate=True) as conn:
                acct = conn.execute("SELECT email FROM mail_accounts WHERE email = ?", (addr,)).fetchone()
                if not acct:
                    return {"staged": False, "reason": "missing_local_account"}
                active_usage = conn.execute(
                    """
                    SELECT COUNT(*) AS cnt FROM mail_site_usages
                    WHERE email = ? AND status IN ('reserved', 'registered', 'unknown')
                    """,
                    (addr,),
                ).fetchone()
                if active_usage and int(active_usage["cnt"] or 0) > 0:
                    return {"staged": False, "reason": "active_site_usage"}
                active_lease = conn.execute(
                    "SELECT COUNT(*) AS cnt FROM mail_leases WHERE email = ? AND status != 'released'",
                    (addr,),
                ).fetchone()
                if active_lease and int(active_lease["cnt"] or 0) > 0:
                    return {"staged": False, "reason": "active_lease"}

                with self._connect_mail_vault() as vconn:
                    vrow = vconn.execute(
                        "SELECT cred_json FROM mail_credentials WHERE email = ?",
                        (addr,),
                    ).fetchone()
                if not vrow or not vrow["cred_json"]:
                    return {"staged": False, "reason": "ownership_unverified"}
                try:
                    cred = json.loads(str(vrow["cred_json"]))
                except Exception:
                    return {"staged": False, "reason": "ownership_unverified"}
                if not isinstance(cred, dict):
                    return {"staged": False, "reason": "ownership_unverified"}
                stored_pid = str(cred.get("provider_id") or "").strip()
                if stored_pid != exp_pid:
                    return {"staged": False, "reason": "provider_mismatch"}
                stored_rid = cred.get("remote_address_id")
                if exp_rid is not None and stored_rid != exp_rid:
                    return {"staged": False, "reason": "remote_id_mismatch"}
                verified_rid = (
                    stored_rid
                    if (isinstance(stored_rid, int) and not isinstance(stored_rid, bool) and stored_rid > 0)
                    else exp_rid
                )
                conn.execute(
                    "UPDATE mail_accounts SET status = 'cleanup_pending' WHERE email = ?",
                    (addr,),
                )
        return {"staged": True, "remote_address_id": verified_rid}

    def mark_mailbox_cleanup_failed(self, email: str, error: str) -> None:
        addr = email.strip().lower()
        if not addr:
            return
        with self._lock, self._connect(immediate=True) as conn:
            conn.execute(
                "UPDATE mail_accounts SET status = 'invalid', last_error = ? WHERE email = ?",
                (f"远端清理失败：{str(error or '')[:200]}", addr),
            )

    def claim_and_delete_unowned_mailbox(
        self,
        email: str,
        *,
        expected_provider_id: str,
        expected_remote_address_id: Any = None,
    ) -> dict[str, Any]:
        """Atomically delete a local mailbox ONLY when it has no active owner and matches creation identity."""
        staged = self.stage_unowned_mailbox_for_cleanup(
            email,
            expected_provider_id=expected_provider_id,
            expected_remote_address_id=expected_remote_address_id,
        )
        if not staged.get("staged"):
            return {"deleted": False, "reason": str(staged.get("reason") or "ownership_unverified")}
        addr = email.strip().lower()
        with self._lock:
            with self._connect(immediate=True) as conn:
                conn.execute("DELETE FROM mail_account_tags WHERE email = ?", (addr,))
                conn.execute("DELETE FROM mail_accounts WHERE email = ?", (addr,))
            with self._connect_mail_vault() as vconn:
                vconn.execute("DELETE FROM mail_credentials WHERE email = ?", (addr,))
        return {"deleted": True, "remote_address_id": staged.get("remote_address_id")}

    def _ensure_system_mail_tags_seeded(self) -> None:
        with self._lock, self._connect(immediate=True) as conn:
            seeded = conn.execute("SELECT value FROM mail_meta WHERE key = 'tags_seeded_v1'").fetchone()
            if seeded:
                return
            now = time.time()
            conn.execute(
                """
                INSERT OR IGNORE INTO mail_tags (id, name_norm, name, color, sort_order, is_system, created_at, updated_at)
                VALUES (?, ?, ?, 'emerald', -20, 1, ?, ?)
                """,
                (SYSTEM_TAG_PREFER_ID, SYSTEM_TAG_PREFER_NAME.casefold(), SYSTEM_TAG_PREFER_NAME, now, now),
            )
            conn.execute(
                """
                INSERT OR IGNORE INTO mail_tags (id, name_norm, name, color, sort_order, is_system, created_at, updated_at)
                VALUES (?, ?, ?, 'rose', -10, 1, ?, ?)
                """,
                (SYSTEM_TAG_PAUSE_ID, SYSTEM_TAG_PAUSE_NAME.casefold(), SYSTEM_TAG_PAUSE_NAME, now, now),
            )
            conn.execute(
                "INSERT OR REPLACE INTO mail_meta (key, value) VALUES ('tags_seeded_v1', '1')"
            )

    @staticmethod
    def _format_mail_tag_row(row: sqlite3.Row | dict[str, Any], *, account_count: int | None = None) -> dict[str, Any]:
        out = {
            "id": str(row["id"]),
            "name": str(row["name"]),
            "name_norm": str(row["name_norm"]),
            "color": str(row["color"] or "slate"),
            "sort_order": int(row["sort_order"] or 0),
            "is_system": bool(row["is_system"]),
            "created_at": float(row["created_at"] or 0.0),
            "updated_at": float(row["updated_at"] or 0.0),
        }
        if account_count is not None:
            out["account_count"] = int(account_count)
        return out

    def list_mail_tags(self) -> list[dict[str, Any]]:
        self._ensure_system_mail_tags_seeded()
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                """
                SELECT
                    t.*,
                    COUNT(at.email) AS account_count
                FROM mail_tags t
                LEFT JOIN mail_account_tags at ON at.tag_id = t.id
                GROUP BY t.id
                ORDER BY t.sort_order ASC, t.created_at ASC, t.name_norm ASC
                """
            ).fetchall()
        return [self._format_mail_tag_row(r, account_count=int(r["account_count"] or 0)) for r in rows]

    def create_mail_tag(self, name: str, *, color: str = "slate", sort_order: int = 0) -> dict[str, Any]:
        self._ensure_system_mail_tags_seeded()
        name_norm, display = normalize_tag_name(name)
        clean_color = validate_tag_color(color)
        order = max(-10000, min(int(sort_order or 0), 10000))
        now = time.time()
        tag_id = f"mtag_{uuid.uuid4().hex[:10]}"
        with self._lock, self._connect(immediate=True) as conn:
            dup = conn.execute("SELECT id, name FROM mail_tags WHERE name_norm = ?", (name_norm,)).fetchone()
            if dup:
                raise ValueError(f"标签「{dup['name']}」已存在（名称不区分大小写）")
            conn.execute(
                """
                INSERT INTO mail_tags (id, name_norm, name, color, sort_order, is_system, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, 0, ?, ?)
                """,
                (tag_id, name_norm, display, clean_color, order, now, now),
            )
            row = conn.execute("SELECT * FROM mail_tags WHERE id = ?", (tag_id,)).fetchone()
        self.log_audit("mail_tag", "create", {"tag_id": tag_id, "name": display, "color": clean_color})
        return self._format_mail_tag_row(row, account_count=0)

    def update_mail_tag(
        self,
        tag_id: str,
        *,
        name: str | None = None,
        color: str | None = None,
        sort_order: int | None = None,
    ) -> dict[str, Any]:
        self._ensure_system_mail_tags_seeded()
        tid = str(tag_id or "").strip()
        if not tid:
            raise ValueError("标签 ID 不能为空")
        with self._lock, self._connect(immediate=True) as conn:
            cur_row = conn.execute("SELECT * FROM mail_tags WHERE id = ?", (tid,)).fetchone()
            if not cur_row:
                raise KeyError(f"标签不存在：{tid}")
            next_name = str(cur_row["name"])
            next_norm = str(cur_row["name_norm"])
            if name is not None:
                next_norm, next_name = normalize_tag_name(name)
                if bool(cur_row["is_system"]) and next_norm != str(cur_row["name_norm"]):
                    raise ValueError("系统预设标签名称不可更改（如需自定义请新建标签）")
                dup = conn.execute(
                    "SELECT id, name FROM mail_tags WHERE name_norm = ? AND id != ?",
                    (next_norm, tid),
                ).fetchone()
                if dup:
                    raise ValueError(f"标签「{dup['name']}」已存在（名称不区分大小写）")
            next_color = validate_tag_color(color) if color is not None else str(cur_row["color"])
            next_order = (
                max(-10000, min(int(sort_order), 10000))
                if sort_order is not None
                else int(cur_row["sort_order"] or 0)
            )
            conn.execute(
                """
                UPDATE mail_tags
                SET name_norm = ?, name = ?, color = ?, sort_order = ?, updated_at = ?
                WHERE id = ?
                """,
                (next_norm, next_name, next_color, next_order, time.time(), tid),
            )
            row = conn.execute(
                """
                SELECT t.*, (SELECT COUNT(*) FROM mail_account_tags WHERE tag_id = t.id) AS account_count
                FROM mail_tags t WHERE t.id = ?
                """,
                (tid,),
            ).fetchone()
        self.log_audit("mail_tag", "update", {"tag_id": tid, "name": next_name, "color": next_color})
        return self._format_mail_tag_row(row, account_count=int(row["account_count"] or 0))

    def delete_mail_tag(self, tag_id: str) -> dict[str, Any]:
        self._ensure_system_mail_tags_seeded()
        tid = str(tag_id or "").strip()
        if not tid:
            raise ValueError("标签 ID 不能为空")
        with self._lock, self._connect(immediate=True) as conn:
            row = conn.execute("SELECT id, name, is_system FROM mail_tags WHERE id = ?", (tid,)).fetchone()
            if not row:
                raise KeyError(f"标签不存在：{tid}")
            detached = int(
                conn.execute("SELECT COUNT(*) FROM mail_account_tags WHERE tag_id = ?", (tid,)).fetchone()[0]
            )
            # Foreign key `ON DELETE CASCADE` removes `mail_account_tags` only;
            # `mail_site_usages` is completely independent and unaffected.
            conn.execute("DELETE FROM mail_tags WHERE id = ?", (tid,))
        self.log_audit("mail_tag", "delete", {"tag_id": tid, "name": str(row["name"]), "detached_count": detached})
        return {"deleted": True, "tag_id": tid, "detached_count": detached}

    def resolve_mail_tag_ids(self, values: list[str] | None, *, conn: sqlite3.Connection | None = None) -> list[str]:
        """Resolve tag IDs or tag names strictly; raises ValueError for empty or unknown entries."""
        if not values:
            return []
        if conn is None:
            self._ensure_system_mail_tags_seeded()
        cleaned: list[str] = []
        for item in values:
            raw = str(item or "").strip()
            if not raw:
                raise ValueError("标签参数不能包含空值")
            if raw not in cleaned:
                cleaned.append(raw)
        if len(cleaned) > MAX_TAGS_PER_BATCH:
            raise ValueError(f"单次最多指定 {MAX_TAGS_PER_BATCH} 个标签")

        def _query(c: sqlite3.Connection) -> list[str]:
            resolved: list[str] = []
            for raw in cleaned:
                row = c.execute(
                    "SELECT id FROM mail_tags WHERE id = ? OR name_norm = ?",
                    (raw, raw.casefold()),
                ).fetchone()
                if not row:
                    raise ValueError(f"标签不存在：{raw}")
                tid = str(row["id"])
                if tid not in resolved:
                    resolved.append(tid)
            return resolved

        if conn is not None:
            return _query(conn)
        with self._lock, self._connect() as c:
            return _query(c)

    def get_mail_tags_map(self, emails: list[str]) -> dict[str, list[dict[str, Any]]]:
        addrs = [str(e or "").strip().lower() for e in emails if str(e or "").strip()]
        if not addrs:
            return {}
        out: dict[str, list[dict[str, Any]]] = {a: [] for a in addrs}
        with self._lock, self._connect() as conn:
            for idx in range(0, len(addrs), 400):
                chunk = addrs[idx : idx + 400]
                placeholders = ",".join("?" for _ in chunk)
                rows = conn.execute(
                    f"""
                    SELECT at.email, t.id, t.name, t.name_norm, t.color, t.sort_order, t.is_system, t.created_at, t.updated_at
                    FROM mail_account_tags at
                    JOIN mail_tags t ON t.id = at.tag_id
                    WHERE at.email IN ({placeholders})
                    ORDER BY t.sort_order ASC, t.name_norm ASC
                    """,
                    tuple(chunk),
                ).fetchall()
                for r in rows:
                    em = str(r["email"])
                    out.setdefault(em, []).append(self._format_mail_tag_row(r))
        return out

    def set_mail_account_tags(self, email: str, tag_ids: list[str]) -> list[dict[str, Any]]:
        addr = str(email or "").strip().lower()
        if not addr:
            raise ValueError("邮箱地址不能为空")
        self._ensure_system_mail_tags_seeded()
        with self._lock, self._connect(immediate=True) as conn:
            exists = conn.execute("SELECT 1 FROM mail_accounts WHERE email = ?", (addr,)).fetchone()
            if not exists:
                raise KeyError(f"邮箱不存在：{addr}")
            resolved = self.resolve_mail_tag_ids(tag_ids, conn=conn) if tag_ids else []
            conn.execute("DELETE FROM mail_account_tags WHERE email = ?", (addr,))
            now = time.time()
            for tid in resolved:
                conn.execute(
                    "INSERT INTO mail_account_tags (email, tag_id, created_at) VALUES (?, ?, ?)",
                    (addr, tid, now),
                )
        self.log_audit("mail_tag", "set_account_tags", {"email": addr, "tag_count": len(resolved)})
        return self.get_mail_tags_map([addr]).get(addr, [])

    def batch_update_mail_account_tags(
        self,
        *,
        emails: list[str],
        add_tag_ids: list[str] | None = None,
        remove_tag_ids: list[str] | None = None,
    ) -> dict[str, Any]:
        self._ensure_system_mail_tags_seeded()
        clean_emails: list[str] = []
        for e in emails or []:
            addr = str(e or "").strip().lower()
            if not addr:
                raise ValueError("批量操作不能包含空邮箱地址")
            if addr not in clean_emails:
                clean_emails.append(addr)
        if not clean_emails:
            raise ValueError("请至少选择一个邮箱地址")
        if len(clean_emails) > MAX_EMAILS_PER_BATCH:
            raise ValueError(f"单次批量操作最多支持 {MAX_EMAILS_PER_BATCH} 个邮箱")
        if not add_tag_ids and not remove_tag_ids:
            raise ValueError("请至少选择一个要添加或移除的标签")

        with self._lock, self._connect(immediate=True) as conn:
            resolved_add = self.resolve_mail_tag_ids(add_tag_ids, conn=conn) if add_tag_ids else []
            resolved_rm = self.resolve_mail_tag_ids(remove_tag_ids, conn=conn) if remove_tag_ids else []
            overlap = set(resolved_add) & set(resolved_rm)
            if overlap:
                raise ValueError("不能在同一次操作中既添加又移除同一个标签")

            missing_emails: list[str] = []
            for idx in range(0, len(clean_emails), 400):
                chunk = clean_emails[idx : idx + 400]
                placeholders = ",".join("?" for _ in chunk)
                found = {
                    str(r["email"])
                    for r in conn.execute(
                        f"SELECT email FROM mail_accounts WHERE email IN ({placeholders})",
                        tuple(chunk),
                    ).fetchall()
                }
                missing_emails.extend(e for e in chunk if e not in found)
            if missing_emails:
                raise KeyError(f"以下邮箱不存在，批量操作已整体回滚：{', '.join(missing_emails[:5])}")

            now = time.time()
            added_links = 0
            removed_links = 0
            for addr in clean_emails:
                for tid in resolved_add:
                    cur = conn.execute(
                        "INSERT OR IGNORE INTO mail_account_tags (email, tag_id, created_at) VALUES (?, ?, ?)",
                        (addr, tid, now),
                    )
                    added_links += max(0, cur.rowcount)
                for tid in resolved_rm:
                    cur = conn.execute(
                        "DELETE FROM mail_account_tags WHERE email = ? AND tag_id = ?",
                        (addr, tid),
                    )
                    removed_links += max(0, cur.rowcount)

        self.log_audit(
            "mail_tag",
            "batch_update",
            {
                "emails_count": len(clean_emails),
                "added_links": added_links,
                "removed_links": removed_links,
                "add_tag_ids": resolved_add,
                "remove_tag_ids": resolved_rm,
            },
        )
        return {
            "updated_emails": len(clean_emails),
            "added_links": added_links,
            "removed_links": removed_links,
            "add_tag_ids": resolved_add,
            "remove_tag_ids": resolved_rm,
        }

    @staticmethod
    def _format_site_usage_row(row: sqlite3.Row | dict[str, Any]) -> dict[str, Any]:
        return {
            "id": str(row["id"]),
            "email": str(row["email"]),
            "site_key": str(row["site_key"]),
            "purpose": str(row["purpose"]),
            "status": str(row["status"]),
            "run_id": str(row["run_id"] or ""),
            "browser_id": str(row["browser_id"] or ""),
            "lease_id": str(row["lease_id"] or ""),
            "note": str(row["note"] or ""),
            "evidence": str(row["evidence"] or ""),
            "registered_at": float(row["registered_at"]) if row["registered_at"] is not None else None,
            "created_at": float(row["created_at"] or 0.0),
            "updated_at": float(row["updated_at"] or 0.0),
        }

    def get_mail_usage_summary_map(self, emails: list[str]) -> dict[str, dict[str, Any]]:
        addrs = [str(e or "").strip().lower() for e in emails if str(e or "").strip()]
        if not addrs:
            return {}
        out: dict[str, dict[str, Any]] = {
            a: {
                "total": 0,
                "reserved": 0,
                "registered": 0,
                "unknown": 0,
                "failed": 0,
                "active": 0,
                "recent_sites": [],
            }
            for a in addrs
        }
        with self._lock, self._connect() as conn:
            for idx in range(0, len(addrs), 400):
                chunk = addrs[idx : idx + 400]
                placeholders = ",".join("?" for _ in chunk)
                rows = conn.execute(
                    f"""
                    SELECT email, site_key, purpose, status, updated_at
                    FROM mail_site_usages
                    WHERE email IN ({placeholders})
                    ORDER BY updated_at DESC
                    """,
                    tuple(chunk),
                ).fetchall()
                for r in rows:
                    em = str(r["email"])
                    st = str(r["status"])
                    bucket = out.setdefault(
                        em,
                        {
                            "total": 0,
                            "reserved": 0,
                            "registered": 0,
                            "unknown": 0,
                            "failed": 0,
                            "active": 0,
                            "recent_sites": [],
                        },
                    )
                    bucket["total"] += 1
                    if st in bucket:
                        bucket[st] += 1
                    if st in ACTIVE_USAGE_STATUSES:
                        bucket["active"] += 1
                    if len(bucket["recent_sites"]) < 3:
                        sk = str(r["site_key"])
                        if not any(item["site_key"] == sk and item["purpose"] == str(r["purpose"]) for item in bucket["recent_sites"]):
                            bucket["recent_sites"].append(
                                {"site_key": sk, "purpose": str(r["purpose"]), "status": st}
                            )
        return out

    def get_mail_site_usages_map(
        self, emails: list[str], *, limit_per_email: int = 50
    ) -> dict[str, list[dict[str, Any]]]:
        addrs = [str(e or "").strip().lower() for e in emails if str(e or "").strip()]
        if not addrs:
            return {}
        cap = max(1, min(int(limit_per_email or 50), 200))
        out: dict[str, list[dict[str, Any]]] = {a: [] for a in addrs}
        with self._lock, self._connect() as conn:
            for idx in range(0, len(addrs), 400):
                chunk = addrs[idx : idx + 400]
                placeholders = ",".join("?" for _ in chunk)
                rows = conn.execute(
                    f"""
                    SELECT *
                    FROM mail_site_usages
                    WHERE email IN ({placeholders})
                    ORDER BY updated_at DESC, created_at DESC
                    """,
                    tuple(chunk),
                ).fetchall()
                for r in rows:
                    em = str(r["email"])
                    bucket = out.setdefault(em, [])
                    if len(bucket) < cap:
                        bucket.append(self._format_site_usage_row(r))
        return out

    def count_mail_site_usages(self, email: str) -> dict[str, int]:
        addr = str(email or "").strip().lower()
        with self._lock, self._connect() as conn:
            row = conn.execute(
                """
                SELECT
                    COUNT(*) AS total,
                    COALESCE(SUM(CASE WHEN status = 'reserved' THEN 1 ELSE 0 END), 0) AS reserved,
                    COALESCE(SUM(CASE WHEN status = 'registered' THEN 1 ELSE 0 END), 0) AS registered,
                    COALESCE(SUM(CASE WHEN status = 'unknown' THEN 1 ELSE 0 END), 0) AS unknown,
                    COALESCE(SUM(CASE WHEN status = 'failed' THEN 1 ELSE 0 END), 0) AS failed
                FROM mail_site_usages WHERE email = ?
                """,
                (addr,),
            ).fetchone()
        return {
            "total": int(row["total"] or 0),
            "reserved": int(row["reserved"] or 0),
            "registered": int(row["registered"] or 0),
            "unknown": int(row["unknown"] or 0),
            "failed": int(row["failed"] or 0),
            "active": int(row["reserved"] or 0) + int(row["registered"] or 0) + int(row["unknown"] or 0),
        }

    def get_mail_site_usage(self, usage_id: str) -> dict[str, Any] | None:
        uid = str(usage_id or "").strip()
        if not uid:
            return None
        with self._lock, self._connect() as conn:
            row = conn.execute("SELECT * FROM mail_site_usages WHERE id = ?", (uid,)).fetchone()
        return self._format_site_usage_row(row) if row else None

    def list_mail_site_usages(
        self,
        *,
        email: str = "",
        site_key: str = "",
        purpose: str = "",
        status: str = "",
        run_id: str = "",
        limit: int = 60,
        offset: int = 0,
    ) -> dict[str, Any]:
        lim = max(1, min(int(limit or 60), 200))
        off = max(0, int(offset or 0))
        clauses: list[str] = []
        params: list[Any] = []
        if email.strip():
            clauses.append("email = ?")
            params.append(email.strip().lower())
        if site_key.strip():
            raw_sk = site_key.strip()
            try:
                norm_sk = normalize_site_key(raw_sk)
                clauses.append("site_key = ?")
                params.append(norm_sk)
            except ValueError:
                clauses.append("site_key LIKE ?")
                params.append(f"%{raw_sk.lower()}%")
        if purpose.strip() and purpose.strip().lower() != "any":
            clauses.append("purpose = ?")
            params.append(normalize_purpose(purpose))
        if status.strip():
            st_raw = status.strip().lower()
            if st_raw == "active":
                clauses.append("status IN ('reserved', 'registered', 'unknown')")
            else:
                clauses.append("status = ?")
                params.append(normalize_usage_status(st_raw))
        if run_id.strip():
            clauses.append("run_id = ?")
            params.append(run_id.strip())
        where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        with self._lock, self._connect() as conn:
            total = int(conn.execute(f"SELECT COUNT(*) FROM mail_site_usages {where_sql}", params).fetchone()[0])
            rows = conn.execute(
                f"SELECT * FROM mail_site_usages {where_sql} ORDER BY updated_at DESC, created_at DESC LIMIT ? OFFSET ?",
                [*params, lim, off],
            ).fetchall()
        return {
            "usages": [self._format_site_usage_row(r) for r in rows],
            "total": total,
            "limit": lim,
            "offset": off,
        }

    def release_mail_lease(self, lease_id: str) -> dict[str, Any]:
        """Release a temporary OTP-receiving lease ONLY; never releases `mail_site_usages`."""
        lid = str(lease_id or "").strip()
        if not lid:
            raise ValueError("lease_id 不能为空")
        with self._lock, self._connect(immediate=True) as conn:
            row = conn.execute("SELECT id, email, target_scope, status FROM mail_leases WHERE id = ?", (lid,)).fetchone()
            if not row:
                raise KeyError(f"租约不存在：{lid}")
            conn.execute("UPDATE mail_leases SET status = 'released' WHERE id = ?", (lid,))
            active_usages = int(
                conn.execute(
                    """
                    SELECT COUNT(*) FROM mail_site_usages
                    WHERE email = ? AND status IN ('reserved', 'registered', 'unknown')
                    """,
                    (str(row["email"]),),
                ).fetchone()[0]
            )
        self.log_audit("mailbox", "release_lease", {"lease_id": lid, "email": str(row["email"]), "active_site_usages_kept": active_usages})
        return {"released": True, "lease_id": lid, "email": str(row["email"]), "active_site_usages_kept": active_usages}

    def report_mail_site_usage(
        self,
        *,
        usage_id: str,
        status: str,
        run_id: str = "",
        actor: str = "operator",
        evidence: str = "",
        note: str = "",
        allow_manual_override: bool = False,
    ) -> dict[str, Any]:
        """Idempotently transition a `mail_site_usages` record with authorization & terminal locks."""
        uid = str(usage_id or "").strip()
        if not uid:
            raise ValueError("usage_id 不能为空")
        next_status = normalize_usage_status(status)
        clean_evidence = str(evidence or "").strip()[:MAX_USAGE_EVIDENCE_LEN]
        clean_note = str(note or "").strip()[:MAX_USAGE_NOTE_LEN]
        caller_run = str(run_id or "").strip()

        with self._lock, self._connect(immediate=True) as conn:
            row = conn.execute("SELECT * FROM mail_site_usages WHERE id = ?", (uid,)).fetchone()
            if not row:
                raise KeyError(f"站点注册记录不存在：{uid}")
            cur_status = str(row["status"])
            row_run = str(row["run_id"] or "")

            # Task-scoped callers MUST present a non-empty `run_id` matching the record's bound `run_id`.
            if not allow_manual_override:
                if not caller_run:
                    raise PermissionError("任务上报必须提供非空 run_id；人工更正请通过操作员接口提交")
                if not row_run:
                    raise PermissionError("该记录未绑定任务 run_id，请通过邮箱管理界面由操作员核实更新")
                if caller_run != row_run:
                    raise PermissionError("无权更新其他任务的站点注册记录")

            # Idempotent repeat report
            if next_status == cur_status:
                if clean_note or clean_evidence:
                    conn.execute(
                        """
                        UPDATE mail_site_usages
                        SET note = CASE WHEN ? != '' THEN ? ELSE note END,
                            evidence = CASE WHEN ? != '' THEN ? ELSE evidence END,
                            updated_at = ?
                        WHERE id = ?
                        """,
                        (clean_note, clean_note, clean_evidence, clean_evidence, time.time(), uid),
                    )
                    row = conn.execute("SELECT * FROM mail_site_usages WHERE id = ?", (uid,)).fetchone()
                return {"updated": False, "reason": "idempotent", "usage": self._format_site_usage_row(row)}

            # Strict monotonic one-way transitions for task callers:
            # - `registered` and `failed` are terminal and locked even for the same `run_id`.
            # - `unknown` cannot regress back to `reserved`.
            if not allow_manual_override:
                if cur_status in ("registered", "failed"):
                    return {"updated": False, "reason": "terminal_state_locked", "usage": self._format_site_usage_row(row)}
                if cur_status == "unknown" and next_status == "reserved":
                    return {"updated": False, "reason": "invalid_backward_transition", "usage": self._format_site_usage_row(row)}
                if next_status == "failed" and not clean_evidence:
                    raise ValueError("标记为 failed 必须提供明确未建立账号的证据；结果不确定请上报 unknown")
            else:
                if cur_status == "registered" and not (clean_note or clean_evidence):
                    raise ValueError("操作员更正已注册（registered）终态记录时必须填写原因说明或核实依据")

            now = time.time()
            reg_at = row["registered_at"]
            if next_status == "registered" and reg_at is None:
                reg_at = now
            try:
                conn.execute(
                    """
                    UPDATE mail_site_usages
                    SET status = ?,
                        note = CASE WHEN ? != '' THEN ? ELSE note END,
                        evidence = CASE WHEN ? != '' THEN ? ELSE evidence END,
                        registered_at = ?,
                        updated_at = ?
                    WHERE id = ?
                    """,
                    (
                        next_status,
                        clean_note,
                        clean_note,
                        clean_evidence,
                        clean_evidence,
                        reg_at,
                        now,
                        uid,
                    ),
                )
            except sqlite3.IntegrityError as exc:
                raise MailSiteUsageConflictError(
                    f"邮箱 {row['email']} 在 {row['site_key']} ({row['purpose']}) 已存在另一条有效占用记录，无法恢复为 {next_status}",
                    email=str(row["email"]),
                    site_key=str(row["site_key"]),
                    purpose=str(row["purpose"]),
                ) from exc
            updated = conn.execute("SELECT * FROM mail_site_usages WHERE id = ?", (uid,)).fetchone()

        self.log_audit(
            "mail_site_usage",
            "report_status",
            {
                "usage_id": uid,
                "email": str(updated["email"]),
                "site_key": str(updated["site_key"]),
                "purpose": str(updated["purpose"]),
                "prev_status": cur_status,
                "new_status": next_status,
                "actor": actor,
                "manual_override": bool(allow_manual_override),
            },
        )
        return {"updated": True, "prev_status": cur_status, "usage": self._format_site_usage_row(updated)}

    def mark_run_reserved_usages_unknown(self, run_id: str, *, note: str = "") -> int:
        """Transition still-`reserved` records for an interrupted/stopped run to `unknown` (never `failed`)."""
        rid = str(run_id or "").strip()
        if not rid:
            return 0
        clean_note = (note or "任务已中断或结束但未上报结果，请人工核实。").strip()[:MAX_USAGE_NOTE_LEN]
        now = time.time()
        with self._lock, self._connect(immediate=True) as conn:
            cur = conn.execute(
                """
                UPDATE mail_site_usages
                SET status = 'unknown',
                    note = CASE WHEN note = '' THEN ? ELSE note END,
                    updated_at = ?
                WHERE run_id = ? AND status = 'reserved'
                """,
                (clean_note, now, rid),
            )
            changed = max(0, cur.rowcount)
        if changed:
            self.log_audit("mail_site_usage", "mark_unknown", {"run_id": rid, "count": changed})
        return changed

    def acquire_mail_lease_atomic(
        self,
        *,
        target_scope: str = "general",
        site_key: str = "",
        purpose: str = "register",
        strategy: str = "cursor",
        specific_email: str = "",
        candidate_email: str = "",
        provider: str = "any",
        domain: str = "",
        include_tag_ids: list[str] | None = None,
        exclude_tag_ids: list[str] | None = None,
        run_id: str = "",
        browser_id: str = "",
        auto_created: bool = False,
        reuse_existing: bool = True,
    ) -> dict[str, Any]:
        """Atomically reserve an email, temporary lease, and site usage inside ONE `BEGIN IMMEDIATE` transaction."""
        self._ensure_system_mail_tags_seeded()
        scope = (target_scope or "general").strip().lower()
        explicit_site = str(site_key or "").strip()
        eff_site_key = normalize_site_key(explicit_site) if explicit_site else try_parse_legacy_scope_to_site_key(scope)
        site_dedup_enabled = bool(eff_site_key)
        eff_purpose = normalize_purpose(purpose)
        prov = (provider or "any").strip().lower()
        raw_domain = (domain or "").strip().lstrip("@")
        req_domain = normalize_domain_name(raw_domain) if raw_domain else ""
        if raw_domain and not req_domain:
            raise ValueError(f"指定的邮箱域名格式无效: {domain}")
        clean_run_id = str(run_id or "").strip()[:80]
        clean_browser_id = str(browser_id or "").strip()[:64]
        spec_email = (specific_email or "").strip().lower()
        cand_email = (candidate_email or "").strip().lower()
        forced_email = spec_email or cand_email

        src_clause = ""
        if prov in ("microsoft", "hotmail", "outlook"):
            src_clause = "AND a.source = 'hotmail'"
        elif prov == "icloud":
            src_clause = "AND a.source = 'icloud'"
        elif prov in ("domain", "cf_temp_email", "cloudflare"):
            src_clause = "AND a.source = 'domain'"

        now_ts = time.time()
        with self._lock, self._connect(immediate=True) as conn:
            inc_ids = self.resolve_mail_tag_ids(include_tag_ids, conn=conn) if include_tag_ids else []
            exc_ids = self.resolve_mail_tag_ids(exclude_tag_ids, conn=conn) if exclude_tag_ids else []

            # 1. Same-run resume: return existing incomplete (`reserved`/`unknown`) reservation instead of grabbing a second mailbox.
            # NEVER reuse `registered` rows (a completed registration must allocate a fresh mailbox for subsequent accounts),
            # and skip entirely when caller passes `reuse_existing=False` (e.g. batch source scripts).
            if reuse_existing and site_dedup_enabled and clean_run_id and not cand_email:
                if spec_email:
                    existing_run_row = conn.execute(
                        """
                        SELECT * FROM mail_site_usages
                        WHERE run_id = ? AND email = ? AND site_key = ? AND purpose = ?
                          AND status IN ('reserved', 'unknown')
                        LIMIT 1
                        """,
                        (clean_run_id, spec_email, eff_site_key, eff_purpose),
                    ).fetchone()
                else:
                    existing_run_row = conn.execute(
                        """
                        SELECT * FROM mail_site_usages
                        WHERE run_id = ? AND site_key = ? AND purpose = ?
                          AND status IN ('reserved', 'unknown')
                        ORDER BY created_at DESC
                        LIMIT 1
                        """,
                        (clean_run_id, eff_site_key, eff_purpose),
                    ).fetchone()
                if existing_run_row is not None:
                    reused_email = str(existing_run_row["email"])
                    acct_exists = conn.execute(
                        "SELECT 1 FROM mail_accounts WHERE email = ?",
                        (reused_email,),
                    ).fetchone()
                    if acct_exists is None:
                        raise MailSiteUsageConflictError(
                            f"该任务已为站点 {eff_site_key}（用途：{eff_purpose}）占用的邮箱 {reused_email} 已在本地删除，无法继续续用；请先在「邮箱管理」核实后再操作。",
                            email=reused_email,
                            site_key=eff_site_key,
                            purpose=eff_purpose,
                            existing_status=str(existing_run_row["status"]),
                        )
                    reused_lease_id = str(existing_run_row["lease_id"] or "")
                    lease_is_active = False
                    if reused_lease_id:
                        bound_lease = conn.execute(
                            "SELECT id, status FROM mail_leases WHERE id = ?",
                            (reused_lease_id,),
                        ).fetchone()
                        lease_is_active = bound_lease is not None and str(bound_lease["status"]) != "released"
                    if not lease_is_active:
                        lease_row = conn.execute(
                            """
                            SELECT id FROM mail_leases
                            WHERE email = ? AND target_scope = ? AND status != 'released'
                            ORDER BY leased_at DESC LIMIT 1
                            """,
                            (reused_email, scope),
                        ).fetchone()
                        if lease_row:
                            reused_lease_id = str(lease_row["id"])
                        else:
                            reused_lease_id = f"mail_{uuid.uuid4().hex[:10]}"
                            conn.execute(
                                "INSERT INTO mail_leases (id, email, target_scope, status, leased_at) VALUES (?, ?, ?, 'leased', ?)",
                                (reused_lease_id, reused_email, scope, now_ts),
                            )
                        conn.execute(
                            "UPDATE mail_site_usages SET lease_id = ?, updated_at = ? WHERE id = ?",
                            (reused_lease_id, now_ts, str(existing_run_row["id"])),
                        )
                    return {
                        "exhausted": False,
                        "lease_id": reused_lease_id,
                        "email": reused_email,
                        "target_scope": scope,
                        "auto_created": False,
                        "usage_id": str(existing_run_row["id"]),
                        "site_key": eff_site_key,
                        "purpose": eff_purpose,
                        "usage_status": str(existing_run_row["status"]),
                        "site_dedup_enabled": True,
                        "first_allocated": False,
                        "reused": True,
                    }

            chosen_email = ""
            if forced_email:
                if spec_email:
                    acct_row = conn.execute(
                        "SELECT email, status, has_token FROM mail_accounts WHERE email = ?",
                        (spec_email,),
                    ).fetchone()
                    if acct_row is None:
                        raise ValueError(f"指定的邮箱 {spec_email} 不存在，请先在「邮箱管理」导入后再分配。")
                    if int(acct_row["has_token"] or 0) != 1 or str(acct_row["status"] or "") in (
                        "invalid",
                        "pending_lease",
                        "cleanup_pending",
                    ):
                        raise ValueError(f"指定的邮箱 {spec_email} 当前不可用（状态：{acct_row['status']}）。")
                    paused_hit = conn.execute(
                        """
                        SELECT 1 FROM mail_account_tags pat
                        JOIN mail_tags pt ON pt.id = pat.tag_id
                        WHERE pat.email = ? AND (pt.id = ? OR pt.name_norm = ?)
                        LIMIT 1
                        """,
                        (spec_email, SYSTEM_TAG_PAUSE_ID, SYSTEM_TAG_PAUSE_NAME.casefold()),
                    ).fetchone()
                    if paused_hit is not None:
                        raise ValueError(f"指定的邮箱 {spec_email} 已标记「暂停使用」，无法分配。")
                    for tid in inc_ids:
                        has_inc = conn.execute(
                            "SELECT 1 FROM mail_account_tags WHERE email = ? AND tag_id = ? LIMIT 1",
                            (spec_email, tid),
                        ).fetchone()
                        if has_inc is None:
                            raise ValueError(f"指定的邮箱 {spec_email} 不满足所选包含标签条件。")
                    for tid in exc_ids:
                        has_exc = conn.execute(
                            "SELECT 1 FROM mail_account_tags WHERE email = ? AND tag_id = ? LIMIT 1",
                            (spec_email, tid),
                        ).fetchone()
                        if has_exc is not None:
                            raise ValueError(f"指定的邮箱 {spec_email} 命中了排除标签条件，无法分配。")
                    if not site_dedup_enabled:
                        active_l = conn.execute(
                            "SELECT id FROM mail_leases WHERE email = ? AND target_scope = ? AND status != 'released' LIMIT 1",
                            (spec_email, scope),
                        ).fetchone()
                        if active_l is not None:
                            raise MailSiteUsageConflictError(
                                f"邮箱 {spec_email} 在作用域 {scope} 已有未释放租约，不能重复分配。",
                                email=spec_email,
                                site_key=eff_site_key,
                                purpose=eff_purpose,
                                existing_status="leased",
                            )
                if site_dedup_enabled:
                    dup = conn.execute(
                        """
                        SELECT id, status, run_id FROM mail_site_usages
                        WHERE email = ? AND site_key = ? AND purpose = ?
                          AND status IN ('reserved', 'registered', 'unknown')
                        LIMIT 1
                        """,
                        (forced_email, eff_site_key, eff_purpose),
                    ).fetchone()
                    if dup is not None:
                        raise MailSiteUsageConflictError(
                            f"邮箱 {forced_email} 在站点 {eff_site_key}（用途：{eff_purpose}）已被占用（状态：{dup['status']}），不能重复分配。",
                            email=forced_email,
                            site_key=eff_site_key,
                            purpose=eff_purpose,
                            existing_status=str(dup["status"]),
                        )
                chosen_email = forced_email
            else:
                where_parts: list[str] = [
                    "a.has_token = 1",
                    "a.status NOT IN ('invalid', 'pending_lease', 'cleanup_pending')",
                ]
                params: list[Any] = []
                stats_site = eff_site_key or (normalize_document_site(scope) or scope).strip().lower()
                if src_clause:
                    where_parts.append(src_clause.removeprefix("AND ").strip())
                if req_domain:
                    where_parts.append("a.email LIKE ?")
                    params.append(f"%@{req_domain}")
                # System preset tag policy: `暂停使用` strictly excludes (higher priority than `优先使用`).
                where_parts.append(
                    """
                    NOT EXISTS (
                        SELECT 1 FROM mail_account_tags pat
                        JOIN mail_tags pt ON pt.id = pat.tag_id
                        WHERE pat.email = a.email AND (pt.id = ? OR pt.name_norm = ?)
                    )
                    """
                )
                params.extend([SYSTEM_TAG_PAUSE_ID, SYSTEM_TAG_PAUSE_NAME.casefold()])
                for tid in inc_ids:
                    where_parts.append(
                        "EXISTS (SELECT 1 FROM mail_account_tags iat WHERE iat.email = a.email AND iat.tag_id = ?)"
                    )
                    params.append(tid)
                for tid in exc_ids:
                    where_parts.append(
                        "NOT EXISTS (SELECT 1 FROM mail_account_tags eat WHERE eat.email = a.email AND eat.tag_id = ?)"
                    )
                    params.append(tid)
                where_parts.append(
                    "NOT EXISTS (SELECT 1 FROM mail_leases l WHERE l.email = a.email AND l.target_scope = ? AND l.status != 'released')"
                )
                params.append(scope)
                if site_dedup_enabled:
                    where_parts.append(
                        """
                        NOT EXISTS (
                            SELECT 1 FROM mail_site_usages u
                            WHERE u.email = a.email AND u.site_key = ? AND u.purpose = ?
                              AND u.status IN ('reserved', 'registered', 'unknown')
                        )
                        """
                    )
                    params.extend([eff_site_key, eff_purpose])

                order_clause = "RANDOM()" if strategy == "random" else "a.email ASC"
                row = conn.execute(
                    f"""
                    SELECT a.email FROM mail_accounts a
                    LEFT JOIN site_resource_stats srs
                      ON srs.kind = 'mail_domain'
                     AND srs.resource_key = LOWER(SUBSTR(a.email, INSTR(a.email, '@') + 1))
                     AND LOWER(srs.site) = LOWER(?)
                    WHERE {' AND '.join(where_parts)}
                    ORDER BY
                        CASE WHEN EXISTS (
                            SELECT 1 FROM mail_account_tags prat
                            JOIN mail_tags prt ON prt.id = prat.tag_id
                            WHERE prat.email = a.email AND (prt.id = ? OR prt.name_norm = ?)
                        ) THEN 0 ELSE 1 END ASC,
                        CASE WHEN COALESCE(srs.cooldown_until, 0) > ? THEN 1 ELSE 0 END ASC,
                        COALESCE(srs.consecutive_fails, 0) ASC,
                        COALESCE(srs.ok_count, 0) DESC,
                        {order_clause}
                    LIMIT 1
                    """,
                    [
                        stats_site,
                        *params,
                        SYSTEM_TAG_PREFER_ID,
                        SYSTEM_TAG_PREFER_NAME.casefold(),
                        now_ts,
                    ],
                ).fetchone()
                if row:
                    chosen_email = str(row["email"])

            if not chosen_email:
                return {
                    "exhausted": True,
                    "site_key": eff_site_key,
                    "purpose": eff_purpose,
                    "site_dedup_enabled": site_dedup_enabled,
                }

            lease_id = f"mail_{uuid.uuid4().hex[:10]}"
            usage_id = ""
            if site_dedup_enabled:
                usage_id = f"musg_{uuid.uuid4().hex[:12]}"
                try:
                    conn.execute(
                        """
                        INSERT INTO mail_site_usages
                            (id, email, site_key, purpose, status, run_id, browser_id, lease_id, created_at, updated_at)
                        VALUES (?, ?, ?, ?, 'reserved', ?, ?, ?, ?, ?)
                        """,
                        (
                            usage_id,
                            chosen_email,
                            eff_site_key,
                            eff_purpose,
                            clean_run_id or None,
                            clean_browser_id or None,
                            lease_id,
                            now_ts,
                            now_ts,
                        ),
                    )
                except sqlite3.IntegrityError as exc:
                    raise MailSiteUsageConflictError(
                        f"邮箱 {chosen_email} 在站点 {eff_site_key}（用途：{eff_purpose}）已被并发任务占用，请重试分配其他邮箱。",
                        email=chosen_email,
                        site_key=eff_site_key,
                        purpose=eff_purpose,
                    ) from exc

            if cand_email:
                conn.execute(
                    "UPDATE mail_accounts SET status = 'ready' WHERE email = ? AND status = 'pending_lease'",
                    (cand_email,),
                )
            conn.execute(
                """
                INSERT INTO mail_leases (id, email, target_scope, status, leased_at)
                VALUES (?, ?, ?, 'leased', ?)
                """,
                (lease_id, chosen_email, scope, now_ts),
            )

        return {
            "exhausted": False,
            "lease_id": lease_id,
            "email": chosen_email,
            "target_scope": scope,
            "auto_created": auto_created,
            "usage_id": usage_id,
            "site_key": eff_site_key,
            "purpose": eff_purpose,
            "usage_status": "reserved" if site_dedup_enabled else "",
            "site_dedup_enabled": site_dedup_enabled,
            "first_allocated": True,
            "reused": False,
        }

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
