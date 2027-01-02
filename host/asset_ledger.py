"""Account Asset Ledger correlation service and safe custom template export engine.

Correlates account assets across `vault_entries`, `mail_accounts`, `mail_tags` /
`mail_account_tags`, `mail_site_usages`, `browser_profiles`, `approval_proposals`,
and `agent_runs` by normalized `(site, account/email)`.

Security invariants:
- `list_ledger_assets` and `list_ledger_sites` NEVER decrypt or expose raw secrets.
- `render_ledger_export(..., mask_secrets=True)` NEVER calls `store.decrypt_secret`.
- Template placeholders are strictly validated against an explicit whitelist with
  nested/unbalanced brace rejection and single-pass rendering.
- CSV exports neutralize spreadsheet formula injection (`=`, `+`, `-`, `@`, `\t`, `\r`).
"""

from __future__ import annotations

import csv
from datetime import datetime, timezone
import io
import json
import re
import sqlite3
import time
from typing import Any, Iterable

from .document_parser import normalize_document_site
from .state_common import json_load
from .totp import generate_totp, parse_totp_input

MAX_TEMPLATE_LEN = 500
MAX_EXPORT_ROWS = 2000
MAX_PREVIEW_ROWS = 10

NON_SECRET_EXPORT_FIELDS: tuple[str, ...] = (
    "site",
    "account",
    "email",
    "username",
    "status",
    "profile_name",
    "profile_id",
    "mail_kind",
    "tags",
    "notes",
    "run_id",
    "updated_at",
)

SECRET_EXPORT_FIELDS: tuple[str, ...] = (
    "password",
    "token",
    "api_key",
    "secret",
    "totp_secret",
    "totp_code",
)

ALLOWED_EXPORT_FIELDS: tuple[str, ...] = NON_SECRET_EXPORT_FIELDS + SECRET_EXPORT_FIELDS
_ALLOWED_EXPORT_FIELD_SET: frozenset[str] = frozenset(ALLOWED_EXPORT_FIELDS)
_SECRET_EXPORT_FIELD_SET: frozenset[str] = frozenset(SECRET_EXPORT_FIELDS)

EXPORT_FIELD_SPECS: list[dict[str, Any]] = [
    {"field": "site", "label": "站点", "label_en": "Site", "secret": False},
    {"field": "account", "label": "账号", "label_en": "Account", "secret": False},
    {"field": "email", "label": "邮箱", "label_en": "Email", "secret": False},
    {"field": "username", "label": "用户名", "label_en": "Username", "secret": False},
    {"field": "status", "label": "状态", "label_en": "Status", "secret": False},
    {"field": "profile_name", "label": "环境名称", "label_en": "Profile Name", "secret": False},
    {"field": "profile_id", "label": "环境 ID", "label_en": "Profile ID", "secret": False},
    {"field": "mail_kind", "label": "邮箱类型", "label_en": "Mail Kind", "secret": False},
    {"field": "tags", "label": "标签", "label_en": "Tags", "secret": False},
    {"field": "notes", "label": "备注", "label_en": "Notes", "secret": False},
    {"field": "run_id", "label": "来源任务", "label_en": "Run ID", "secret": False},
    {"field": "updated_at", "label": "更新时间", "label_en": "Updated At", "secret": False},
    {"field": "password", "label": "密码", "label_en": "Password", "secret": True},
    {"field": "token", "label": "令牌 Token", "label_en": "Token", "secret": True},
    {"field": "api_key", "label": "API Key", "label_en": "API Key", "secret": True},
    {"field": "secret", "label": "主密钥", "label_en": "Primary Secret", "secret": True},
    {"field": "totp_secret", "label": "2FA 种子", "label_en": "TOTP Secret", "secret": True},
    {"field": "totp_code", "label": "实时 2FA 码", "label_en": "Live TOTP Code", "secret": True},
]

DEFAULT_EXPORT_TEMPLATES: list[dict[str, Any]] = [
    {
        "id": "account_pass",
        "name": "邮箱----密码",
        "name_en": "Email----Password",
        "template": "{{email}}----{{password}}",
        "format": "text",
        "uses_secrets": True,
    },
    {
        "id": "full_4part",
        "name": "四段式完整凭据",
        "name_en": "4-Part Credentials",
        "template": "{{email}}----{{password}}----{{token}}----{{totp_secret}}",
        "format": "text",
        "uses_secrets": True,
    },
    {
        "id": "site_cred",
        "name": "站点制表符（含实时 2FA）",
        "name_en": "Tab-Separated with Live TOTP",
        "template": "{{site}}\t{{email}}\t{{password}}\t{{totp_code}}",
        "format": "text",
        "uses_secrets": True,
    },
    {
        "id": "safe_inventory",
        "name": "台账清单元数据（无敏感值）",
        "name_en": "Non-Secret Inventory CSV",
        "template": "{{site}},{{email}},{{status}},{{profile_name}},{{tags}}",
        "format": "csv",
        "uses_secrets": False,
    },
]

_MULTI_PART_PUBLIC_SUFFIXES: frozenset[str] = frozenset(
    {
        "co.uk",
        "org.uk",
        "gov.uk",
        "ac.uk",
        "net.uk",
        "com.cn",
        "net.cn",
        "org.cn",
        "gov.cn",
        "edu.cn",
        "com.hk",
        "com.tw",
        "co.jp",
        "ne.jp",
        "or.jp",
        "go.jp",
        "ac.jp",
        "co.kr",
        "com.au",
        "net.au",
        "org.au",
        "co.nz",
        "com.br",
        "com.mx",
        "co.in",
        "com.sg",
        "co.za",
        "eu.org",
    }
)

_EMAIL_RE = re.compile(r"^[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}$")
_EMAIL_SEARCH_RE = re.compile(r"[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}")
_TOKEN_RE = re.compile(r"\{\{\s*([a-zA-Z0-9_]+)\s*\}\}")
_FILENAME_SLUG_RE = re.compile(r"[^a-zA-Z0-9._\-]+")
_CSV_FORMULA_PREFIXES = ("=", "+", "-", "@", "\t", "\r")
_VAULT_STATUS_PRIORITY = {"active": 3, "review": 2, "expired": 1}
_USAGE_STATUS_PRIORITY = {"registered": 4, "reserved": 3, "unknown": 2, "failed": 1}


def normalize_ledger_site(raw: str) -> str:
    """Normalize a site/origin value consistently across vault, mail_site_usages, and profiles."""
    text = str(raw or "").strip()
    if not text:
        return ""
    norm = ""
    try:
        norm = normalize_document_site(text)
    except ValueError:
        norm = ""
    if norm:
        host = norm
        if host.endswith(":80"):
            host = host[:-3]
        elif host.endswith(":443"):
            host = host[:-4]
        if host.startswith("www."):
            candidate = host[4:]
            if "." in candidate and candidate not in _MULTI_PART_PUBLIC_SUFFIXES:
                host = candidate
        return host.lower()
    fallback = text.lower().strip("/")
    if fallback.startswith("www.") and "." in fallback[4:]:
        candidate = fallback[4:]
        if candidate not in _MULTI_PART_PUBLIC_SUFFIXES:
            fallback = candidate
    return fallback


def _is_email(value: str) -> bool:
    return bool(value and _EMAIL_RE.fullmatch(value.strip()))


def _table_exists(conn: sqlite3.Connection, table_name: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?",
        (table_name,),
    ).fetchone()
    return row is not None


def _table_columns(conn: sqlite3.Connection, table_name: str) -> set[str]:
    if not _table_exists(conn, table_name):
        return set()
    rows = conn.execute(f"PRAGMA table_info({table_name})").fetchall()
    return {str(r["name"]) for r in rows}


def _select_existing_columns(conn: sqlite3.Connection, table_name: str, wanted: list[str]) -> list[str]:
    existing = _table_columns(conn, table_name)
    return [col for col in wanted if col in existing]


def validate_export_template(template: str) -> list[str]:
    """Validate an export template string and return unique referenced fields in order.

    Rejects:
    - non-string or empty templates
    - templates longer than `MAX_TEMPLATE_LEN` (500) chars
    - disallowed control characters (other than `\\t`)
    - nested, malformed, or unbalanced braces (`{{{x}}}`, `{{x}`, `{x}`, `{{x}}}`)
    - unknown placeholder tokens not in `ALLOWED_EXPORT_FIELDS`
    - templates without at least one valid placeholder
    """
    if not isinstance(template, str):
        raise ValueError("导出模板必须为字符串")
    if not template.strip():
        raise ValueError("导出模板不能为空")
    if len(template) > MAX_TEMPLATE_LEN:
        raise ValueError(f"导出模板长度不能超过 {MAX_TEMPLATE_LEN} 个字符")
    for ch in template:
        code = ord(ch)
        if ch in ("\r", "\n"):
            raise ValueError("导出模板不能包含换行符")
        if (code < 0x20 and ch != "\t") or code == 0x7F:
            raise ValueError("导出模板不能包含非法控制字符")

    fields: list[str] = []
    seen: set[str] = set()
    n = len(template)
    i = 0
    while i < n:
        ch = template[i]
        if ch == "{":
            if i + 1 >= n or template[i + 1] != "{":
                raise ValueError("模板包含未配对的大括号 '{'，请使用 {{field}} 格式")
            start = i + 2
            if start < n and template[start] == "{":
                raise ValueError("模板不支持嵌套大括号")
            end = template.find("}}", start)
            if end == -1:
                raise ValueError("模板占位符未闭合（缺少 '}}'）")
            inner = template[start:end]
            if "{" in inner or "}" in inner:
                raise ValueError("模板不支持嵌套或畸形大括号")
            after_close = end + 2
            if after_close < n and template[after_close] == "}":
                raise ValueError("模板包含多余的闭合大括号 '}'")
            field_name = inner.strip()
            if not field_name:
                raise ValueError("模板包含空的占位符 '{{}}'")
            if not re.fullmatch(r"[a-zA-Z0-9_]+", field_name):
                raise ValueError(f"模板占位符格式非法: {field_name}")
            if field_name not in _ALLOWED_EXPORT_FIELD_SET:
                raise ValueError(f"不支持的导出字段占位符: {field_name}")
            if field_name not in seen:
                seen.add(field_name)
                fields.append(field_name)
            i = after_close
            continue
        if ch == "}":
            raise ValueError("模板包含未配对的大括号 '}'，请使用 {{field}} 格式")
        i += 1

    if not fields:
        raise ValueError("模板至少需要包含一个有效字段占位符（例如 {{email}}）")
    return fields


def template_uses_secrets(fields: Iterable[str]) -> bool:
    """Return True if any referenced template field accesses a secret value."""
    return any(str(f).strip() in _SECRET_EXPORT_FIELD_SET for f in fields)


def neutralize_csv_cell(value: str) -> str:
    """Prefix spreadsheet formula trigger characters with `'` to prevent CSV formula injection."""
    text = str(value or "")
    if not text:
        return ""
    stripped = text.lstrip(" ")
    if text[0] in _CSV_FORMULA_PREFIXES or (stripped and stripped[0] in ("=", "+", "-", "@")):
        return "'" + text
    return text


def normalize_output_format(raw_format: str) -> str:
    fmt = str(raw_format or "text").strip().lower()
    if fmt in ("text", "txt"):
        return "text"
    if fmt in ("csv", "jsonl"):
        return fmt
    raise ValueError(f"不支持的导出格式: {raw_format}（仅支持 text / csv / jsonl）")


def _vault_priority_key(entry: dict[str, Any]) -> tuple[int, int, float]:
    has_sec = 1 if entry.get("has_secret") else 0
    st = _VAULT_STATUS_PRIORITY.get(str(entry.get("status") or "").lower(), 0)
    upd = float(entry.get("updated_at") or 0.0)
    return (has_sec, st, upd)


def _merge_notes(parts: Iterable[str]) -> str:
    out: list[str] = []
    seen: set[str] = set()
    for part in parts:
        cleaned = str(part or "").strip()
        if cleaned and cleaned not in seen:
            seen.add(cleaned)
            out.append(cleaned)
    return " | ".join(out)


def _resolve_unified_status(
    vault_entries: list[dict[str, Any]],
    usage_status: str,
    mail_status: str,
) -> str:
    if vault_entries:
        statuses = [str(e.get("status") or "").strip().lower() for e in vault_entries if str(e.get("status") or "").strip()]
        if statuses:
            if all(s == "expired" for s in statuses):
                return "expired"
            if "review" in statuses:
                return "review"
            if "active" in statuses:
                return "active"
            return statuses[0]
    if usage_status:
        return usage_status.lower()
    if mail_status:
        return mail_status.lower()
    return "active"


def _format_iso_utc(ts: float) -> str:
    if not ts or ts <= 0:
        return ""
    try:
        return datetime.fromtimestamp(float(ts), tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    except (OSError, OverflowError, ValueError):
        return ""


def _collect_ledger_data(
    store: Any,
    *,
    include_secret_refs: bool = False,
) -> tuple[list[dict[str, Any]], dict[str, dict[str, Any]], list[dict[str, Any]]]:
    """Read correlated records across tables under a single store lock snapshot.

    Returns `(assets, site_rollups, secret_refs_not_returned_in_assets)`.
    When `include_secret_refs=True`, attaches an internal `_secret_refs` dict mapping
    secret kind -> encrypted ciphertext string (`secret_enc`) on each asset dict (NEVER
    returned by public `list_ledger_assets`).
    """
    with store._lock, store._connect() as conn:
        # 1. Vault entries
        vault_rows: list[dict[str, Any]] = []
        vault_cols = _select_existing_columns(
            conn,
            "vault_entries",
            [
                "id",
                "site",
                "kind",
                "label",
                "account",
                "secret_enc",
                "meta_json",
                "note",
                "status",
                "source",
                "created_at",
                "updated_at",
                "last_used_at",
                "run_id",
                "source_run_id",
            ],
        )
        if vault_cols:
            order_col = "updated_at DESC" if "updated_at" in vault_cols else "id ASC"
            raw_vaults = conn.execute(
                f"SELECT {', '.join(vault_cols)} FROM vault_entries ORDER BY {order_col}"
            ).fetchall()
            vault_rows = [dict(r) for r in raw_vaults]

        # 2. Mail accounts
        mail_by_email: dict[str, dict[str, Any]] = {}
        mail_cols = _select_existing_columns(
            conn,
            "mail_accounts",
            ["email", "source", "kind", "master_email", "label", "status", "last_error", "has_token", "synced_at"],
        )
        if mail_cols and "email" in mail_cols:
            for r in conn.execute(f"SELECT {', '.join(mail_cols)} FROM mail_accounts").fetchall():
                d = dict(r)
                em = str(d.get("email") or "").strip().lower()
                if em:
                    mail_by_email[em] = d

        # 3. Mail tags (optional tables)
        tags_by_email: dict[str, list[str]] = {}
        if _table_exists(conn, "mail_account_tags") and _table_exists(conn, "mail_tags"):
            tag_rows = conn.execute(
                """
                SELECT LOWER(TRIM(mat.email)) AS email, mt.name AS tag_name
                FROM mail_account_tags mat
                JOIN mail_tags mt ON mt.id = mat.tag_id
                ORDER BY mt.sort_order ASC, mt.name ASC
                """
            ).fetchall()
            for r in tag_rows:
                em = str(r["email"] or "").strip()
                tname = str(r["tag_name"] or "").strip()
                if em and tname:
                    bucket = tags_by_email.setdefault(em, [])
                    if tname not in bucket:
                        bucket.append(tname)

        # 4. Mail site usages (table is `mail_site_usages`, with fallback to `mail_site_usage`)
        usage_rows: list[dict[str, Any]] = []
        usage_table = (
            "mail_site_usages"
            if _table_exists(conn, "mail_site_usages")
            else ("mail_site_usage" if _table_exists(conn, "mail_site_usage") else "")
        )
        if usage_table:
            usage_cols = _select_existing_columns(
                conn,
                usage_table,
                [
                    "id",
                    "email",
                    "site_key",
                    "site",
                    "purpose",
                    "status",
                    "run_id",
                    "browser_id",
                    "note",
                    "registered_at",
                    "created_at",
                    "updated_at",
                ],
            )
            if usage_cols:
                order_col = "updated_at DESC" if "updated_at" in usage_cols else "id ASC"
                usage_rows = [
                    dict(r)
                    for r in conn.execute(
                        f"SELECT {', '.join(usage_cols)} FROM {usage_table} ORDER BY {order_col}"
                    ).fetchall()
                ]

        # 5. Browser profiles (handle both pre- and post-extended columns dynamically)
        profile_rows: list[dict[str, Any]] = []
        bp_cols = _select_existing_columns(
            conn,
            "browser_profiles",
            [
                "id",
                "name",
                "site",
                "proxy_region",
                "locale",
                "timezone",
                "notes",
                "cookie_count",
                "origin_count",
                "created_at",
                "updated_at",
                # Optional extended columns from sibling features:
                "mail_email",
                "email",
                "account",
                "vault_entry_id",
                "run_id",
                "status",
                "tags_json",
            ],
        )
        if bp_cols:
            order_col = "updated_at DESC" if "updated_at" in bp_cols else "id ASC"
            profile_rows = [
                dict(r)
                for r in conn.execute(
                    f"SELECT {', '.join(bp_cols)} FROM browser_profiles ORDER BY {order_col}"
                ).fetchall()
            ]

        # 6. Approval proposals mapping vault_entry_id -> run_id
        proposal_run_by_target: dict[str, str] = {}
        if _table_exists(conn, "approval_proposals"):
            prop_cols = _table_columns(conn, "approval_proposals")
            if {"target_id", "run_id"}.issubset(prop_cols):
                for r in conn.execute(
                    """
                    SELECT target_id, run_id
                    FROM approval_proposals
                    WHERE target_id <> '' AND run_id <> ''
                    ORDER BY updated_at DESC
                    """
                ).fetchall():
                    tid = str(r["target_id"] or "").strip()
                    rid = str(r["run_id"] or "").strip()
                    if tid and rid and tid not in proposal_run_by_target:
                        proposal_run_by_target[tid] = rid

        # 7. Agent runs metadata
        runs_by_id: dict[str, dict[str, Any]] = {}
        run_cols = _select_existing_columns(conn, "agent_runs", ["id", "title", "status", "updated_at"])
        if run_cols and "id" in run_cols:
            for r in conn.execute(f"SELECT {', '.join(run_cols)} FROM agent_runs").fetchall():
                d = dict(r)
                rid = str(d.get("id") or "").strip()
                if rid:
                    runs_by_id[rid] = d

    # --- Correlate into unified account buckets keyed by (norm_site, norm_account_key) ---
    groups: dict[tuple[str, str], dict[str, Any]] = {}

    def _ensure_group(norm_site: str, norm_acct_key: str, *, display_account: str = "", email: str = "") -> dict[str, Any]:
        gkey = (norm_site, norm_acct_key)
        bucket = groups.get(gkey)
        if bucket is None:
            asset_key = f"{norm_site}::{norm_acct_key}"
            bucket = {
                "asset_key": asset_key,
                "site": norm_site,
                "account": display_account,
                "email": email.lower() if email else "",
                "username": "",
                "label": "",
                "vault_entries": [],
                "usages": [],
                "profiles": [],
                "run_ids": [],
                "notes_parts": [],
                "tags": [],
                "updated_at": 0.0,
            }
            groups[gkey] = bucket
        else:
            if not bucket["account"] and display_account:
                bucket["account"] = display_account
            if not bucket["email"] and email:
                bucket["email"] = email.lower()
        return bucket

    # Process vault entries
    known_emails = set(mail_by_email.keys()) | {
        str(u.get("email") or "").strip().lower()
        for u in usage_rows
        if str(u.get("email") or "").strip()
    }
    for row in vault_rows:
        eid = str(row.get("id") or "").strip()
        raw_site = str(row.get("site") or "").strip()
        norm_site = normalize_ledger_site(raw_site)
        raw_account = str(row.get("account") or "").strip()
        meta = json_load(str(row.get("meta_json") or "{}"), {})
        if not isinstance(meta, dict):
            meta = {}

        # Resolve email / account grouping key
        email_cand = ""
        if _is_email(raw_account):
            email_cand = raw_account.lower()
        else:
            meta_email = str(meta.get("email") or "").strip()
            if _is_email(meta_email):
                email_cand = meta_email.lower()
            else:
                note_text = str(row.get("note") or "")
                found_emails = _EMAIL_SEARCH_RE.findall(note_text)
                for fe in found_emails:
                    if fe.lower() in known_emails:
                        email_cand = fe.lower()
                        break

        if raw_account:
            norm_acct_key = raw_account.lower()
            display_account = raw_account
        elif email_cand:
            norm_acct_key = email_cand
            display_account = email_cand
        else:
            norm_acct_key = f"entry:{eid}"
            display_account = str(row.get("label") or "").strip()

        bucket = _ensure_group(norm_site, norm_acct_key, display_account=display_account, email=email_cand)
        meta_username = str(meta.get("username") or "").strip()
        if meta_username and not bucket["username"]:
            bucket["username"] = meta_username
        elif raw_account and not _is_email(raw_account) and not bucket["username"]:
            bucket["username"] = raw_account

        enc = str(row.get("secret_enc") or "")
        entry_rec = {
            "id": eid,
            "site": raw_site,
            "kind": str(row.get("kind") or "account").strip().lower(),
            "label": str(row.get("label") or "").strip(),
            "account": raw_account,
            "status": str(row.get("status") or "active").strip().lower(),
            "note": str(row.get("note") or "").strip(),
            "has_secret": bool(enc),
            "updated_at": float(row.get("updated_at") or 0.0),
            "_secret_enc": enc if include_secret_refs else "",
        }
        bucket["vault_entries"].append(entry_rec)
        if not bucket["label"] and entry_rec["label"]:
            bucket["label"] = entry_rec["label"]
        if entry_rec["note"]:
            bucket["notes_parts"].append(entry_rec["note"])
        bucket["updated_at"] = max(bucket["updated_at"], entry_rec["updated_at"])

        for cand_run in (
            str(row.get("run_id") or "").strip(),
            str(row.get("source_run_id") or "").strip(),
            str(meta.get("run_id") or "").strip(),
            str(meta.get("source_run_id") or "").strip(),
            proposal_run_by_target.get(eid, ""),
        ):
            if cand_run and cand_run not in bucket["run_ids"]:
                bucket["run_ids"].append(cand_run)

    # Index groups by (norm_site, email) so mail_site_usages attach even when vault account was username
    email_group_index: dict[tuple[str, str], dict[str, Any]] = {}
    for bucket in groups.values():
        if bucket["email"]:
            email_group_index[(bucket["site"], bucket["email"])] = bucket

    # Process mail_site_usages
    for urow in usage_rows:
        u_email = str(urow.get("email") or "").strip().lower()
        u_raw_site = str(urow.get("site_key") or urow.get("site") or "").strip()
        norm_site = normalize_ledger_site(u_raw_site)
        if not u_email or not norm_site:
            continue
        bucket = groups.get((norm_site, u_email)) or email_group_index.get((norm_site, u_email))
        if bucket is None:
            bucket = _ensure_group(norm_site, u_email, display_account=u_email, email=u_email)
            email_group_index[(norm_site, u_email)] = bucket
        bucket["usages"].append(urow)
        u_note = str(urow.get("note") or "").strip()
        if u_note:
            bucket["notes_parts"].append(u_note)
        u_run = str(urow.get("run_id") or "").strip()
        if u_run and u_run not in bucket["run_ids"]:
            bucket["run_ids"].append(u_run)
        u_upd = float(urow.get("updated_at") or urow.get("registered_at") or urow.get("created_at") or 0.0)
        bucket["updated_at"] = max(bucket["updated_at"], u_upd)

    # Match browser_profiles to groups
    vault_id_to_bucket: dict[str, dict[str, Any]] = {}
    usage_browser_to_bucket: dict[str, dict[str, Any]] = {}
    for bucket in groups.values():
        for ve in bucket["vault_entries"]:
            vault_id_to_bucket[ve["id"]] = bucket
        for u in bucket["usages"]:
            bid = str(u.get("browser_id") or "").strip()
            if bid:
                usage_browser_to_bucket[bid] = bucket

    for prow in profile_rows:
        pid = str(prow.get("id") or "").strip()
        if not pid:
            continue
        p_site = normalize_ledger_site(str(prow.get("site") or ""))
        p_name = str(prow.get("name") or "").strip()
        p_notes = str(prow.get("notes") or "").strip()
        p_mail_email = str(prow.get("mail_email") or prow.get("email") or "").strip().lower()
        p_account = str(prow.get("account") or "").strip().lower()
        p_vault_id = str(prow.get("vault_entry_id") or "").strip()

        matched_buckets: list[dict[str, Any]] = []

        # Priority 1: explicit vault_entry_id foreign link
        if p_vault_id and p_vault_id in vault_id_to_bucket:
            matched_buckets.append(vault_id_to_bucket[p_vault_id])

        # Priority 2: explicit browser_id link from mail_site_usages
        if not matched_buckets and pid in usage_browser_to_bucket:
            matched_buckets.append(usage_browser_to_bucket[pid])

        # Priority 3: explicit extended mail_email / email / account column
        if not matched_buckets and (p_mail_email or p_account):
            for bucket in groups.values():
                if p_site and bucket["site"] and p_site != bucket["site"]:
                    continue
                b_email = bucket["email"].lower()
                b_acct = bucket["account"].lower()
                if (p_mail_email and p_mail_email in (b_email, b_acct)) or (
                    p_account and p_account in (b_email, b_acct)
                ):
                    matched_buckets.append(bucket)

        # Priority 4: same site + email/account/vault_id mentioned in profile notes or name
        if not matched_buckets and p_site:
            haystack = f"{p_name}\n{p_notes}".lower()
            for bucket in groups.values():
                if bucket["site"] != p_site:
                    continue
                b_email = bucket["email"].lower()
                b_acct = bucket["account"].lower()
                b_vids = [ve["id"].lower() for ve in bucket["vault_entries"]]
                if (
                    (b_email and b_email in haystack)
                    or (b_acct and len(b_acct) >= 3 and b_acct in haystack)
                    or any(vid and vid in haystack for vid in b_vids)
                ):
                    matched_buckets.append(bucket)

        # Attach profile to matched buckets
        for bucket in matched_buckets:
            if not any(existing["id"] == pid for existing in bucket["profiles"]):
                bucket["profiles"].append(prow)
            p_run = str(prow.get("run_id") or "").strip()
            if p_run and p_run not in bucket["run_ids"]:
                bucket["run_ids"].append(p_run)
            bucket["updated_at"] = max(bucket["updated_at"], float(prow.get("updated_at") or 0.0))

    # Build final sanitized asset records + per-site rollups
    assets: list[dict[str, Any]] = []
    site_rollups: dict[str, dict[str, Any]] = {}
    site_emails_seen: dict[str, set[str]] = {}

    def _ensure_site_rollup(norm_site: str) -> dict[str, Any]:
        rec = site_rollups.get(norm_site)
        if rec is None:
            rec = {
                "site": norm_site,
                "accounts_count": 0,
                "vault_count": 0,
                "mail_count": 0,
                "profile_count": 0,
                "latest_updated_at": 0.0,
            }
            site_rollups[norm_site] = rec
            site_emails_seen[norm_site] = set()
        return rec

    for bucket in groups.values():
        ves: list[dict[str, Any]] = bucket["vault_entries"]

        # Pick best vault entry per capability kind
        best_by_role: dict[str, dict[str, Any]] = {}
        for ve in ves:
            k = ve["kind"]
            roles: list[str] = []
            if k in ("account", "password"):
                roles.append("password")
            elif k == "token":
                roles.append("token")
            elif k == "api_key":
                roles.append("api_key")
            elif k == "totp":
                roles.append("totp")
            elif k == "bank_card":
                roles.append("bank_card")
            elif k == "cookie":
                roles.append("cookie")
            for role in roles:
                prev = best_by_role.get(role)
                if prev is None or _vault_priority_key(ve) > _vault_priority_key(prev):
                    best_by_role[role] = ve

        has_password = bool(best_by_role.get("password") and best_by_role["password"]["has_secret"])
        has_token = bool(best_by_role.get("token") and best_by_role["token"]["has_secret"])
        has_api_key = bool(best_by_role.get("api_key") and best_by_role["api_key"]["has_secret"])
        has_totp = bool(best_by_role.get("totp") and best_by_role["totp"]["has_secret"])
        has_bank_card = bool(best_by_role.get("bank_card") and best_by_role["bank_card"]["has_secret"])
        has_cookie = bool(best_by_role.get("cookie") and best_by_role["cookie"]["has_secret"])
        totp_entry_id = str(best_by_role["totp"]["id"]) if has_totp else None

        # Mail info & tags
        email_val = bucket["email"]
        mail_acc = mail_by_email.get(email_val) if email_val else None
        mail_tags = list(tags_by_email.get(email_val, [])) if email_val else []

        # Pick best usage row (prefer highest-priority status, then latest updated_at)
        best_usage: dict[str, Any] | None = None
        for u in bucket["usages"]:
            u_key = (
                _USAGE_STATUS_PRIORITY.get(str(u.get("status") or "").lower(), 0),
                float(u.get("updated_at") or u.get("registered_at") or u.get("created_at") or 0.0),
            )
            if best_usage is None:
                best_usage = u
                best_usage_key = u_key
            elif u_key > best_usage_key:
                best_usage = u
                best_usage_key = u_key

        usage_status = str(best_usage.get("status") or "").strip().lower() if best_usage else ""
        usage_purpose = str(best_usage.get("purpose") or "").strip().lower() if best_usage else ""
        registered_at = (
            float(best_usage["registered_at"])
            if best_usage and best_usage.get("registered_at") is not None
            else None
        )

        mail_info: dict[str, Any] | None = None
        if mail_acc is not None or best_usage is not None:
            mail_info = {
                "email": email_val,
                "kind": str(mail_acc.get("kind") or "") if mail_acc else "",
                "source": str(mail_acc.get("source") or "") if mail_acc else "",
                "mail_status": str(mail_acc.get("status") or "") if mail_acc else "",
                "label": str(mail_acc.get("label") or "") if mail_acc else "",
                "tags": mail_tags,
                "usage_status": usage_status,
                "usage_purpose": usage_purpose,
                "registered_at": registered_at,
            }
            if mail_acc and mail_acc.get("synced_at"):
                bucket["updated_at"] = max(bucket["updated_at"], float(mail_acc.get("synced_at") or 0.0))

        # Profile info (pick most recently updated matched profile)
        profiles_sorted = sorted(
            bucket["profiles"],
            key=lambda p: float(p.get("updated_at") or 0.0),
            reverse=True,
        )
        profile_info: dict[str, Any] | None = None
        profile_ids: list[str] = [str(p["id"]) for p in profiles_sorted]
        if profiles_sorted:
            p0 = profiles_sorted[0]
            profile_info = {
                "id": str(p0.get("id") or ""),
                "name": str(p0.get("name") or ""),
                "site": normalize_ledger_site(str(p0.get("site") or "")),
                "proxy_region": str(p0.get("proxy_region") or "any"),
                "locale": str(p0.get("locale") or ""),
                "timezone": str(p0.get("timezone") or ""),
                "cookie_count": int(p0.get("cookie_count") or 0),
                "origin_count": int(p0.get("origin_count") or 0),
                "updated_at": float(p0.get("updated_at") or 0.0),
            }
            p_notes = str(p0.get("notes") or "").strip()
            if p_notes:
                bucket["notes_parts"].append(p_notes)

        # Source run info
        primary_run_id = bucket["run_ids"][0] if bucket["run_ids"] else ""
        run_rec = runs_by_id.get(primary_run_id) if primary_run_id else None
        run_title = str(run_rec.get("title") or "")[:200] if run_rec else ""
        run_info = (
            {
                "id": primary_run_id,
                "title": run_title,
                "status": str(run_rec.get("status") or "") if run_rec else "",
            }
            if primary_run_id
            else None
        )

        # Username fallback
        username_val = bucket["username"]
        if not username_val:
            if email_val:
                username_val = email_val.split("@", 1)[0]
            elif bucket["account"]:
                username_val = bucket["account"]

        # Tags merge
        merged_tags: list[str] = []
        for t in mail_tags:
            if t and t not in merged_tags:
                merged_tags.append(t)
        for p in profiles_sorted:
            raw_ptags = p.get("tags_json")
            if raw_ptags:
                parsed_ptags = json_load(str(raw_ptags), [])
                if isinstance(parsed_ptags, list):
                    for pt in parsed_ptags:
                        ts = str(pt or "").strip()
                        if ts and ts not in merged_tags:
                            merged_tags.append(ts)

        unified_status = _resolve_unified_status(
            ves,
            usage_status,
            str(mail_acc.get("status") or "") if mail_acc else "",
        )

        vault_entry_ids = [ve["id"] for ve in ves]
        vault_entries_summary = [
            {
                "id": ve["id"],
                "kind": ve["kind"],
                "label": ve["label"],
                "status": ve["status"],
                "has_secret": ve["has_secret"],
                "updated_at": ve["updated_at"],
            }
            for ve in ves
        ]

        asset_obj: dict[str, Any] = {
            "asset_key": bucket["asset_key"],
            "site": bucket["site"],
            "account": bucket["account"] or email_val,
            "email": email_val,
            "username": username_val,
            "label": bucket["label"] or (str(mail_acc.get("label") or "") if mail_acc else ""),
            "status": unified_status,
            "has_password": has_password,
            "has_token": has_token,
            "has_api_key": has_api_key,
            "has_totp": has_totp,
            "has_bank_card": has_bank_card,
            "has_cookie": has_cookie,
            "has_profile": profile_info is not None,
            "has_mail": mail_info is not None,
            "totp_entry_id": totp_entry_id,
            "vault_entry_ids": vault_entry_ids,
            "vault_entries_summary": vault_entries_summary,
            "mail_info": mail_info,
            "profile_info": profile_info,
            "profile_ids": profile_ids,
            "run_id": primary_run_id,
            "run_title": run_title,
            "run_info": run_info,
            "notes": _merge_notes(bucket["notes_parts"]),
            "tags": merged_tags,
            "updated_at": float(bucket["updated_at"]),
        }

        if include_secret_refs:
            secret_refs: dict[str, str] = {}
            for role in ("password", "token", "api_key", "totp", "cookie"):
                best_ve = best_by_role.get(role)
                if best_ve and best_ve.get("_secret_enc"):
                    secret_refs[role] = str(best_ve["_secret_enc"])
            asset_obj["_secret_refs"] = secret_refs

        assets.append(asset_obj)

        # Rollup per site
        if bucket["site"]:
            rollup = _ensure_site_rollup(bucket["site"])
            rollup["accounts_count"] += 1
            rollup["vault_count"] += len(ves)
            rollup["latest_updated_at"] = max(rollup["latest_updated_at"], float(bucket["updated_at"]))
            if email_val and (mail_acc is not None or best_usage is not None):
                site_emails_seen[bucket["site"]].add(email_val)

    # Also count all browser profiles per site in site_rollups (including unbound ones)
    for prow in profile_rows:
        p_site = normalize_ledger_site(str(prow.get("site") or ""))
        if not p_site:
            continue
        rollup = _ensure_site_rollup(p_site)
        rollup["profile_count"] += 1
        rollup["latest_updated_at"] = max(rollup["latest_updated_at"], float(prow.get("updated_at") or 0.0))

    for s_key, rollup in site_rollups.items():
        rollup["mail_count"] = len(site_emails_seen.get(s_key, set()))

    assets.sort(key=lambda a: (-float(a["updated_at"]), str(a["site"]), str(a["account"]), str(a["asset_key"])))
    return assets, site_rollups, profile_rows


def _filter_assets(
    assets: list[dict[str, Any]],
    *,
    site: str = "",
    status: str = "",
    query: str = "",
    has_profile: bool | None = None,
    has_totp: bool | None = None,
    asset_keys: list[str] | None = None,
) -> list[dict[str, Any]]:
    norm_site = normalize_ledger_site(site) if (site or "").strip() else ""
    status_low = (status or "").strip().lower()
    kw = (query or "").strip().lower()
    key_set = {str(k).strip() for k in asset_keys if str(k).strip()} if asset_keys else None

    out: list[dict[str, Any]] = []
    for asset in assets:
        if key_set is not None and asset["asset_key"] not in key_set:
            continue
        if norm_site and asset["site"] != norm_site:
            continue
        if status_low:
            a_st = str(asset.get("status") or "").lower()
            u_st = str((asset.get("mail_info") or {}).get("usage_status") or "").lower()
            if a_st != status_low and u_st != status_low:
                continue
        if has_profile is True and asset.get("profile_info") is None:
            continue
        if has_profile is False and asset.get("profile_info") is not None:
            continue
        if has_totp is True and not asset.get("has_totp"):
            continue
        if has_totp is False and asset.get("has_totp"):
            continue
        if kw:
            pinfo = asset.get("profile_info") or {}
            minfo = asset.get("mail_info") or {}
            searchable = " ".join(
                [
                    str(asset.get("site") or ""),
                    str(asset.get("account") or ""),
                    str(asset.get("email") or ""),
                    str(asset.get("username") or ""),
                    str(asset.get("label") or ""),
                    str(asset.get("status") or ""),
                    str(asset.get("notes") or ""),
                    str(asset.get("run_id") or ""),
                    str(asset.get("run_title") or ""),
                    " ".join(asset.get("tags") or []),
                    str(pinfo.get("name") or ""),
                    str(pinfo.get("id") or ""),
                    str(minfo.get("kind") or ""),
                    str(minfo.get("usage_status") or ""),
                ]
            ).lower()
            if kw not in searchable:
                continue
        out.append(asset)
    return out


def list_ledger_sites(store: Any) -> list[dict[str, Any]]:
    """Return per-site rollup counts across unified account assets, vault, mail, and profiles."""
    _assets, site_rollups, _profiles = _collect_ledger_data(store, include_secret_refs=False)
    sites = list(site_rollups.values())
    sites.sort(key=lambda r: (-float(r["latest_updated_at"]), str(r["site"])))
    return sites


def list_ledger_assets(
    store: Any,
    *,
    site: str = "",
    status: str = "",
    query: str = "",
    has_profile: bool | None = None,
    has_totp: bool | None = None,
    limit: int = 200,
    offset: int = 0,
) -> dict[str, Any]:
    """Return correlated unified account assets without ever exposing raw secrets."""
    safe_limit = max(1, min(int(limit or 200), 1000))
    safe_offset = max(0, int(offset or 0))
    all_assets, _rollups, _profiles = _collect_ledger_data(store, include_secret_refs=False)
    filtered = _filter_assets(
        all_assets,
        site=site,
        status=status,
        query=query,
        has_profile=has_profile,
        has_totp=has_totp,
    )
    total = len(filtered)
    sliced = filtered[safe_offset : safe_offset + safe_limit]
    return {
        "assets": sliced,
        "total": total,
        "limit": safe_limit,
        "offset": safe_offset,
    }


def _resolve_asset_field_values(
    store: Any,
    asset: dict[str, Any],
    fields: list[str],
    *,
    mask_secrets: bool,
    now_ts: float,
) -> dict[str, str]:
    values: dict[str, str] = {}
    pinfo = asset.get("profile_info") or {}
    minfo = asset.get("mail_info") or {}
    secret_refs: dict[str, str] = asset.get("_secret_refs") or {}
    decrypted_cache: dict[str, str] = {}

    def _decrypt_role(role: str) -> str:
        if role in decrypted_cache:
            return decrypted_cache[role]
        enc = secret_refs.get(role, "")
        if not enc:
            decrypted_cache[role] = ""
            return ""
        try:
            plain = str(store.decrypt_secret(enc) or "")
        except ValueError:
            plain = ""
        decrypted_cache[role] = plain
        return plain

    for field in fields:
        if field == "site":
            values[field] = str(asset.get("site") or "")
        elif field == "account":
            values[field] = str(asset.get("account") or "")
        elif field == "email":
            values[field] = str(asset.get("email") or "")
        elif field == "username":
            values[field] = str(asset.get("username") or "")
        elif field == "status":
            values[field] = str(asset.get("status") or "")
        elif field == "profile_name":
            values[field] = str(pinfo.get("name") or "")
        elif field == "profile_id":
            values[field] = str(pinfo.get("id") or "")
        elif field == "mail_kind":
            values[field] = str(minfo.get("kind") or "")
        elif field == "tags":
            values[field] = ",".join(str(t) for t in (asset.get("tags") or []) if str(t))
        elif field == "notes":
            values[field] = str(asset.get("notes") or "")
        elif field == "run_id":
            values[field] = str(asset.get("run_id") or "")
        elif field == "updated_at":
            values[field] = _format_iso_utc(float(asset.get("updated_at") or 0.0))
        elif field == "password":
            if mask_secrets:
                values[field] = "••••••••" if asset.get("has_password") else ""
            else:
                values[field] = _decrypt_role("password")
        elif field == "token":
            if mask_secrets:
                values[field] = "••••••••" if asset.get("has_token") else ""
            else:
                values[field] = _decrypt_role("token")
        elif field == "api_key":
            if mask_secrets:
                values[field] = "••••••••" if asset.get("has_api_key") else ""
            else:
                values[field] = _decrypt_role("api_key")
        elif field == "totp_secret":
            if mask_secrets:
                values[field] = "••••••••" if asset.get("has_totp") else ""
            else:
                values[field] = _decrypt_role("totp")
        elif field == "totp_code":
            if mask_secrets:
                values[field] = "••••••" if asset.get("has_totp") else ""
            else:
                raw_totp = _decrypt_role("totp").strip()
                if raw_totp:
                    try:
                        values[field] = str(generate_totp(raw_totp, now=now_ts)["code"])
                    except ValueError:
                        values[field] = ""
                else:
                    values[field] = ""
        elif field == "secret":
            if mask_secrets:
                has_any = any(
                    bool(asset.get(flag))
                    for flag in ("has_password", "has_token", "has_api_key", "has_cookie", "has_totp")
                )
                values[field] = "••••••••" if has_any else ""
            else:
                resolved = ""
                for role in ("password", "token", "api_key", "cookie", "totp"):
                    cand = _decrypt_role(role)
                    if cand:
                        resolved = cand
                        break
                values[field] = resolved
        else:
            values[field] = ""
    return values


def _sanitize_text_field_value(value: str) -> str:
    return str(value or "").replace("\r\n", " ").replace("\r", " ").replace("\n", " ")


def _build_export_filename(site: str, fmt: str, now_ts: float) -> str:
    ext = {"text": ".txt", "csv": ".csv", "jsonl": ".jsonl"}[fmt]
    stamp = datetime.fromtimestamp(now_ts, tz=timezone.utc).strftime("%Y%m%d-%H%M%S")
    norm_site = normalize_ledger_site(site) if (site or "").strip() else ""
    if norm_site:
        slug = _FILENAME_SLUG_RE.sub("-", norm_site).strip("-")[:48]
        if slug:
            return f"jinghong-ledger-{slug}-{stamp}{ext}"
    return f"jinghong-ledger-{stamp}{ext}"


def render_ledger_export(
    store: Any,
    *,
    asset_keys: list[str] | None = None,
    site: str = "",
    status: str = "",
    query: str = "",
    has_profile: bool | None = None,
    has_totp: bool | None = None,
    template: str = "{{email}}----{{password}}",
    output_format: str = "text",
    mask_secrets: bool = False,
    include_header: bool = False,
    max_rows: int = MAX_EXPORT_ROWS,
) -> dict[str, Any]:
    """Render correlated account assets using a validated custom template.

    When `mask_secrets=True`, secret ciphertexts are NEVER loaded or decrypted.
    """
    fields = validate_export_template(template)
    fmt = normalize_output_format(output_format)
    uses_secrets = template_uses_secrets(fields)
    safe_max = max(1, min(int(max_rows or MAX_EXPORT_ROWS), MAX_EXPORT_ROWS))

    need_secret_refs = (not mask_secrets) and uses_secrets
    all_assets, _rollups, _profiles = _collect_ledger_data(store, include_secret_refs=need_secret_refs)
    matched = _filter_assets(
        all_assets,
        site=site,
        status=status,
        query=query,
        has_profile=has_profile,
        has_totp=has_totp,
        asset_keys=asset_keys,
    )
    total_matched = len(matched)
    truncated = total_matched > safe_max
    selected = matched[:safe_max]

    now_ts = time.time()
    rendered_rows = [
        _resolve_asset_field_values(store, asset, fields, mask_secrets=bool(mask_secrets), now_ts=now_ts)
        for asset in selected
    ]

    if fmt == "text":
        lines: list[str] = []
        if include_header:
            lines.append(_TOKEN_RE.sub(lambda m: m.group(1).strip(), template))
        for row_vals in rendered_rows:
            line = _TOKEN_RE.sub(
                lambda m, rv=row_vals: _sanitize_text_field_value(rv.get(m.group(1).strip(), "")),
                template,
            )
            lines.append(line)
        content = "\n".join(lines)
        media_type = "text/plain; charset=utf-8"
    elif fmt == "csv":
        buf = io.StringIO()
        writer = csv.writer(buf, lineterminator="\n")
        if include_header:
            writer.writerow(fields)
        for row_vals in rendered_rows:
            writer.writerow([neutralize_csv_cell(row_vals.get(f, "")) for f in fields])
        content = buf.getvalue()
        if content.endswith("\n"):
            content = content[:-1]
        media_type = "text/csv; charset=utf-8"
    else:  # jsonl
        lines = [
            json.dumps({f: row_vals.get(f, "") for f in fields}, ensure_ascii=False)
            for row_vals in rendered_rows
        ]
        content = "\n".join(lines)
        media_type = "application/x-ndjson; charset=utf-8"

    return {
        "filename": _build_export_filename(site, fmt, now_ts),
        "media_type": media_type,
        "format": fmt,
        "fields": fields,
        "uses_secrets": uses_secrets,
        "masked": bool(mask_secrets),
        "count": len(selected),
        "total_matched": total_matched,
        "truncated": truncated,
        "content": content,
    }


# ---------------------------------------------------------------------------
# One-Click Batch Import Engine (Auto / Custom Template / CSV-TSV / JSON-JSONL)
# ---------------------------------------------------------------------------

MAX_IMPORT_ROWS = 2000
MAX_IMPORT_BYTES = 2 * 1024 * 1024

ALLOWED_IMPORT_FIELDS: tuple[str, ...] = (
    "site",
    "account",
    "email",
    "username",
    "password",
    "token",
    "api_key",
    "totp_secret",
    "status",
    "notes",
)

DEFAULT_IMPORT_TEMPLATES: list[dict[str, str]] = [
    {
        "id": "email_pass",
        "name": "邮箱----密码",
        "name_en": "Email ---- Password",
        "template": "{{email}}----{{password}}",
    },
    {
        "id": "full_4part",
        "name": "邮箱----密码----Token----TOTP",
        "name_en": "Email ---- Password ---- Token ---- TOTP",
        "template": "{{email}}----{{password}}----{{token}}----{{totp_secret}}",
    },
    {
        "id": "site_email_pass",
        "name": "站点----邮箱----密码",
        "name_en": "Site ---- Email ---- Password",
        "template": "{{site}}----{{email}}----{{password}}",
    },
    {
        "id": "account_pass_totp",
        "name": "账号----密码----TOTP",
        "name_en": "Account ---- Password ---- TOTP",
        "template": "{{account}}----{{password}}----{{totp_secret}}",
    },
]

_IMPORT_FIELD_ALIASES: dict[str, str] = {
    "site": "site",
    "domain": "site",
    "host": "site",
    "origin": "site",
    "website": "site",
    "url": "site",
    "account": "account",
    "login": "account",
    "user": "account",
    "email": "email",
    "mail": "email",
    "email_address": "email",
    "username": "username",
    "password": "password",
    "pass": "password",
    "passwd": "password",
    "pwd": "password",
    "secret": "password",
    "token": "token",
    "access_token": "token",
    "auth_token": "token",
    "session_token": "token",
    "refresh_token": "token",
    "api_key": "api_key",
    "apikey": "api_key",
    "api-key": "api_key",
    "key": "api_key",
    "totp_secret": "totp_secret",
    "totp": "totp_secret",
    "otp": "totp_secret",
    "otp_secret": "totp_secret",
    "2fa": "totp_secret",
    "mfa": "totp_secret",
    "status": "status",
    "notes": "notes",
    "note": "notes",
    "remark": "notes",
    "memo": "notes",
}

_VALID_IMPORT_STATUSES = frozenset({"active", "review", "expired"})
_IMPORT_CRED_KIND_MAP: tuple[tuple[str, str, str], ...] = (
    ("password", "account", "账号密码"),
    ("token", "token", "Token"),
    ("api_key", "api_key", "API Key"),
    ("totp_secret", "totp", "TOTP"),
)


def _normalize_import_key(raw: str) -> str:
    clean = str(raw or "").strip().lower().replace(" ", "_")
    return _IMPORT_FIELD_ALIASES.get(clean, "")


def _compile_import_template(template: str) -> tuple[list[str], list[str]]:
    """Validate an import template and return `(fields, literal_separators)`."""
    if not isinstance(template, str) or not template.strip():
        raise ValueError("导入模板不能为空")
    if len(template) > MAX_TEMPLATE_LEN:
        raise ValueError(f"导入模板长度不能超过 {MAX_TEMPLATE_LEN} 个字符")
    if "\r" in template or "\n" in template:
        raise ValueError("导入模板不能包含换行符")
    fields: list[str] = []
    seps: list[str] = []
    pos = 0
    for m in _TOKEN_RE.finditer(template):
        sep = template[pos : m.start()]
        raw_field = m.group(1).strip()
        norm_field = _IMPORT_FIELD_ALIASES.get(raw_field.lower(), "")
        if not norm_field or norm_field not in ALLOWED_IMPORT_FIELDS:
            raise ValueError(f"导入模板不支持占位符 '{{{{{raw_field}}}}}'")
        if fields and not sep:
            raise ValueError("导入模板相邻占位符之间必须包含分隔符（例如 ---- 或 ,）")
        seps.append(sep)
        fields.append(norm_field)
        pos = m.end()
    tail = template[pos:]
    seps.append(tail)
    if not fields:
        raise ValueError("导入模板至少需要包含一个有效字段占位符")
    return fields, seps


def _split_line_by_template(line: str, fields: list[str], seps: list[str]) -> dict[str, str] | None:
    prefix = seps[0]
    suffix = seps[-1]
    s = line
    if prefix:
        if not s.startswith(prefix):
            return None
        s = s[len(prefix) :]
    if suffix:
        if not s.endswith(suffix):
            return None
        s = s[: len(s) - len(suffix)]

    out: dict[str, str] = {}
    cur = s
    n_fields = len(fields)
    for idx, field in enumerate(fields):
        if idx == n_fields - 1:
            out[field] = cur.strip()
            break
        sep = seps[idx + 1]
        pos = cur.find(sep)
        if pos == -1:
            # Allow trailing optional fields to be omitted cleanly
            out[field] = cur.strip()
            cur = ""
        else:
            out[field] = cur[:pos].strip()
            cur = cur[pos + len(sep) :]
    return out


def _normalize_import_row(
    raw: dict[str, Any],
    *,
    line_no: int,
    default_site: str,
    default_status: str,
) -> tuple[dict[str, Any] | None, str]:
    cleaned: dict[str, str] = {}
    for k, v in raw.items():
        nk = _normalize_import_key(str(k))
        if not nk:
            continue
        if v is None or isinstance(v, (bool, dict, list)):
            continue
        sv = str(v).strip()
        if sv and not cleaned.get(nk):
            cleaned[nk] = sv

    site_raw = cleaned.get("site") or default_site
    norm_site = normalize_ledger_site(site_raw)
    if not norm_site:
        return None, "缺少站点（请在每行提供 site 或填写默认站点）"

    email_val = cleaned.get("email", "")
    account_val = cleaned.get("account", "")
    username_val = cleaned.get("username", "")
    if not account_val:
        account_val = email_val or username_val
    if not email_val and _is_email(account_val):
        email_val = account_val.lower()
    if not account_val:
        return None, "缺少账号或邮箱"

    password = cleaned.get("password", "")
    token = cleaned.get("token", "")
    api_key = cleaned.get("api_key", "")
    totp_secret = cleaned.get("totp_secret", "")

    if not any((password, token, api_key, totp_secret)):
        return None, "至少需要提供密码、Token、API Key 或 TOTP 密钥中的一项"

    if totp_secret:
        try:
            parse_totp_input(totp_secret)
        except ValueError as exc:
            return None, f"TOTP 密钥格式无效：{exc}"

    raw_status = (cleaned.get("status") or default_status or "active").strip().lower()
    status_val = raw_status if raw_status in _VALID_IMPORT_STATUSES else "active"
    notes_val = cleaned.get("notes", "")[:500]

    capabilities: list[str] = []
    if password:
        capabilities.append("password")
    if token:
        capabilities.append("token")
    if api_key:
        capabilities.append("api_key")
    if totp_secret:
        capabilities.append("totp")

    return (
        {
            "line": line_no,
            "site": norm_site,
            "account": account_val[:200],
            "email": email_val.lower()[:200] if email_val else "",
            "password": password,
            "token": token,
            "api_key": api_key,
            "totp_secret": totp_secret,
            "status": status_val,
            "notes": notes_val,
            "capabilities": capabilities,
        },
        "",
    )


def _auto_split_delimited_line(line: str) -> dict[str, str] | None:
    parts: list[str] = []
    for delim in ("----", "\t", "|", "｜"):
        if delim in line:
            parts = [p.strip() for p in line.split(delim)]
            break
    if not parts and ":" in line and "://" not in line:
        cand = [p.strip() for p in line.split(":")]
        if len(cand) in (2, 3, 4):
            parts = cand
    if not parts and "," in line:
        try:
            parsed = next(csv.reader([line]))
            if len(parsed) >= 2:
                parts = [p.strip() for p in parsed]
        except Exception:
            parts = []
    if len(parts) < 2:
        return None
    if len(parts) == 2:
        return {"account": parts[0], "password": parts[1]}
    if len(parts) == 3:
        first_looks_site = "." in parts[0] and "@" not in parts[0] and " " not in parts[0]
        if first_looks_site:
            return {"site": parts[0], "account": parts[1], "password": parts[2]}
        # Check if 3rd looks like a TOTP secret (Base32 / otpauth)
        p2 = parts[2]
        if p2.lower().startswith("otpauth://") or (len(p2) in (16, 26, 32) and re.fullmatch(r"[A-Za-z2-7=]+", p2)):
            return {"account": parts[0], "password": parts[1], "totp_secret": p2}
        return {"account": parts[0], "password": parts[1], "token": p2}
    # 4+ parts
    first_looks_site = "." in parts[0] and "@" not in parts[0] and " " not in parts[0]
    if first_looks_site:
        rec = {"site": parts[0], "account": parts[1], "password": parts[2]}
        if len(parts) >= 4 and parts[3]:
            p3 = parts[3]
            if p3.lower().startswith("otpauth://"):
                rec["totp_secret"] = p3
            else:
                rec["token"] = p3
        if len(parts) >= 5 and parts[4]:
            rec["totp_secret"] = parts[4]
        return rec
    rec = {"account": parts[0], "password": parts[1], "token": parts[2], "totp_secret": parts[3]}
    if len(parts) >= 5 and parts[4]:
        rec["notes"] = parts[4]
    return rec


def parse_ledger_import(
    content: str,
    *,
    fmt: str = "auto",
    template: str = "",
    default_site: str = "",
    default_status: str = "active",
    max_rows: int = MAX_IMPORT_ROWS,
) -> dict[str, Any]:
    """Parse pasted or uploaded text/CSV/TSV/JSON/JSONL into validated asset import records."""
    if not isinstance(content, str):
        raise ValueError("导入内容必须为字符串")
    raw_bytes = content.encode("utf-8", errors="ignore")
    if len(raw_bytes) > MAX_IMPORT_BYTES:
        raise ValueError("单次导入内容不能超过 2 MB")
    text = content.lstrip("\ufeff").strip()
    if not text:
        raise ValueError("导入内容不能为空")

    mode = (fmt or "auto").strip().lower()
    if mode not in ("auto", "template", "csv", "jsonl", "json"):
        raise ValueError("不支持的导入格式，仅支持 auto / template / csv / jsonl")

    safe_max = max(1, min(int(max_rows or MAX_IMPORT_ROWS), MAX_IMPORT_ROWS))
    clean_default_site = normalize_ledger_site(default_site)
    clean_default_status = (default_status or "active").strip().lower()
    if clean_default_status not in _VALID_IMPORT_STATUSES:
        clean_default_status = "active"

    detected_format = mode
    raw_items: list[tuple[int, dict[str, Any] | None, str]] = []

    if mode == "template":
        fields, seps = _compile_import_template(template)
        for line_no, raw_line in enumerate(text.splitlines(), 1):
            stripped = raw_line.strip()
            if not stripped or stripped.startswith("#"):
                continue
            parsed = _split_line_by_template(stripped, fields, seps)
            if parsed is None:
                raw_items.append((line_no, None, "该行与所选模板前缀/后缀不匹配"))
            else:
                raw_items.append((line_no, parsed, ""))
    elif mode in ("json", "jsonl") or (mode == "auto" and text[0] in "[{"):
        detected_format = "jsonl"
        parsed_json_array = False
        if text[0] == "[":
            try:
                loaded = json.loads(text)
                if isinstance(loaded, list):
                    detected_format = "json"
                    parsed_json_array = True
                    for idx, item in enumerate(loaded, 1):
                        if not isinstance(item, dict):
                            raw_items.append((idx, None, "JSON 数组元素必须为对象"))
                        else:
                            raw_items.append((idx, item, ""))
            except json.JSONDecodeError as exc:
                if mode in ("json", "jsonl"):
                    raise ValueError(f"JSON 解析失败：{exc.msg}") from exc
        if not parsed_json_array:
            for line_no, raw_line in enumerate(text.splitlines(), 1):
                stripped = raw_line.strip()
                if not stripped:
                    continue
                try:
                    obj = json.loads(stripped)
                except json.JSONDecodeError:
                    raw_items.append((line_no, None, "JSONL 行格式无效"))
                    continue
                if not isinstance(obj, dict):
                    raw_items.append((line_no, None, "JSONL 每行必须是 JSON 对象"))
                else:
                    raw_items.append((line_no, obj, ""))
    else:
        # CSV/TSV or delimited text
        lines_raw = [ln for ln in text.splitlines() if ln.strip() and not ln.strip().startswith("#")]
        first_line = lines_raw[0] if lines_raw else ""
        csv_delim = "\t" if ("\t" in first_line and "," not in first_line) else ","
        use_csv_header = False
        header_cols: list[str] = []
        if mode == "csv" or (mode == "auto" and (csv_delim in first_line) and "----" not in first_line):
            try:
                cand_hdr = [c.strip() for c in next(csv.reader([first_line], delimiter=csv_delim))]
                recognized = [_normalize_import_key(c) for c in cand_hdr]
                if sum(1 for r in recognized if r) >= 2:
                    use_csv_header = True
                    header_cols = cand_hdr
            except Exception:
                use_csv_header = False

        if use_csv_header:
            detected_format = "csv"
            reader = csv.reader(io.StringIO(text), delimiter=csv_delim)
            first_seen = False
            for line_no, row in enumerate(reader, 1):
                if not any(cell.strip() for cell in row):
                    continue
                if not first_seen:
                    first_seen = True
                    continue
                obj: dict[str, Any] = {}
                for col_idx, col_name in enumerate(header_cols):
                    if col_idx < len(row):
                        obj[col_name] = row[col_idx]
                raw_items.append((line_no, obj, ""))
        elif mode == "csv":
            raise ValueError("CSV/TSV 首行未识别到有效字段表头（例如 site,email,password,token,totp_secret）")
        elif template.strip():
            detected_format = "template"
            fields, seps = _compile_import_template(template)
            for line_no, raw_line in enumerate(text.splitlines(), 1):
                stripped = raw_line.strip()
                if not stripped or stripped.startswith("#"):
                    continue
                parsed = _split_line_by_template(stripped, fields, seps)
                if parsed is None:
                    raw_items.append((line_no, None, "该行与模板格式不匹配"))
                else:
                    raw_items.append((line_no, parsed, ""))
        else:
            detected_format = "text"
            for line_no, raw_line in enumerate(text.splitlines(), 1):
                stripped = raw_line.strip()
                if not stripped or stripped.startswith("#"):
                    continue
                parsed = _auto_split_delimited_line(stripped)
                if parsed is None:
                    raw_items.append((line_no, None, "无法识别分隔符（支持 ---- / Tab / | / CSV / JSON）"))
                else:
                    raw_items.append((line_no, parsed, ""))

    if len(raw_items) > safe_max:
        raise ValueError(f"单次最多导入 {safe_max} 条记录，当前共 {len(raw_items)} 条")

    records: list[dict[str, Any]] = []
    errors: list[dict[str, Any]] = []
    for line_no, raw_obj, pre_err in raw_items:
        if pre_err or raw_obj is None:
            errors.append({"line": line_no, "reason": pre_err or "行解析失败"})
            continue
        norm_rec, err_msg = _normalize_import_row(
            raw_obj,
            line_no=line_no,
            default_site=clean_default_site,
            default_status=clean_default_status,
        )
        if err_msg or norm_rec is None:
            errors.append({"line": line_no, "reason": err_msg or "字段校验失败"})
        else:
            records.append(norm_rec)

    return {
        "detected_format": detected_format,
        "total_rows": len(raw_items),
        "records": records,
        "errors": errors,
    }


def _load_existing_vault_index(store: Any) -> dict[tuple[str, str, str], str]:
    existing: dict[tuple[str, str, str], str] = {}
    with store._lock, store._connect() as conn:
        if not _table_exists(conn, "vault_entries"):
            return existing
        rows = conn.execute(
            "SELECT id, site, kind, account FROM vault_entries ORDER BY updated_at DESC"
        ).fetchall()
        for r in rows:
            key = (
                normalize_ledger_site(str(r["site"] or "")),
                str(r["account"] or "").strip().lower(),
                str(r["kind"] or "").strip().lower(),
            )
            if key not in existing:
                existing[key] = str(r["id"])
    return existing


def preview_ledger_import(
    store: Any,
    content: str,
    *,
    fmt: str = "auto",
    template: str = "",
    default_site: str = "",
    default_status: str = "active",
    on_conflict: str = "skip",
) -> dict[str, Any]:
    """Return a sanitized, secret-free preview of a batch ledger import."""
    conflict_mode = (on_conflict or "skip").strip().lower()
    if conflict_mode not in ("skip", "overwrite"):
        raise ValueError("冲突策略必须是 skip 或 overwrite")

    parsed = parse_ledger_import(
        content,
        fmt=fmt,
        template=template,
        default_site=default_site,
        default_status=default_status,
    )
    existing_idx = _load_existing_vault_index(store)

    preview_rows: list[dict[str, Any]] = []
    will_create = 0
    will_update = 0
    will_skip = 0

    for rec in parsed["records"]:
        row_create = 0
        row_existing = 0
        for field_name, vault_kind, _label_suffix in _IMPORT_CRED_KIND_MAP:
            if not rec.get(field_name):
                continue
            k = (rec["site"], rec["account"].lower(), vault_kind)
            if k in existing_idx:
                row_existing += 1
            else:
                row_create += 1
        will_create += row_create
        if conflict_mode == "overwrite":
            will_update += row_existing
        else:
            will_skip += row_existing

        if row_create > 0 and row_existing == 0:
            row_action = "create"
        elif row_existing > 0 and row_create == 0:
            row_action = "update" if conflict_mode == "overwrite" else "skip"
        else:
            row_action = "merge"

        if len(preview_rows) < 20:
            preview_rows.append(
                {
                    "line": rec["line"],
                    "site": rec["site"],
                    "account": rec["account"],
                    "email": rec["email"],
                    "capabilities": list(rec["capabilities"]),
                    "status": rec["status"],
                    "notes": rec["notes"],
                    "action": row_action,
                }
            )

    return {
        "detected_format": parsed["detected_format"],
        "total_rows": parsed["total_rows"],
        "valid_rows": len(parsed["records"]),
        "invalid_rows": len(parsed["errors"]),
        "will_create_entries": will_create,
        "will_update_entries": will_update,
        "will_skip_entries": will_skip,
        "preview": preview_rows,
        "errors": parsed["errors"][:50],
    }


def import_ledger_assets(
    store: Any,
    content: str,
    *,
    fmt: str = "auto",
    template: str = "",
    default_site: str = "",
    default_status: str = "active",
    on_conflict: str = "skip",
) -> dict[str, Any]:
    """Batch import account credentials into encrypted vault_entries (and correlate in ledger)."""
    conflict_mode = (on_conflict or "skip").strip().lower()
    if conflict_mode not in ("skip", "overwrite"):
        raise ValueError("冲突策略必须是 skip 或 overwrite")

    parsed = parse_ledger_import(
        content,
        fmt=fmt,
        template=template,
        default_site=default_site,
        default_status=default_status,
    )
    existing_idx = _load_existing_vault_index(store)

    created_entries = 0
    updated_entries = 0
    skipped_entries = 0
    rows_imported = 0
    errors: list[dict[str, Any]] = list(parsed["errors"])

    for rec in parsed["records"]:
        row_touched = False
        row_failed = False
        for field_name, vault_kind, label_suffix in _IMPORT_CRED_KIND_MAP:
            raw_val = str(rec.get(field_name) or "").strip()
            if not raw_val:
                continue
            key = (rec["site"], rec["account"].lower(), vault_kind)
            existing_id = existing_idx.get(key)
            try:
                if existing_id:
                    if conflict_mode == "overwrite":
                        patch: dict[str, Any] = {
                            "secret": raw_val,
                            "status": rec["status"],
                        }
                        if rec["notes"]:
                            patch["note"] = rec["notes"]
                        store.update_vault_entry(existing_id, patch)
                        updated_entries += 1
                        row_touched = True
                    else:
                        skipped_entries += 1
                else:
                    label = f"{rec['site']} {label_suffix}"
                    created = store.create_vault_entry(
                        site=rec["site"],
                        kind=vault_kind,
                        label=label,
                        account=rec["account"],
                        secret=raw_val,
                        note=rec["notes"],
                        status=rec["status"],
                        source="manual",
                    )
                    existing_idx[key] = str(created["id"])
                    created_entries += 1
                    row_touched = True
            except Exception as exc:
                row_failed = True
                errors.append({"line": rec["line"], "reason": str(exc)[:200]})
        if row_touched and not row_failed:
            rows_imported += 1

    return {
        "ok": True,
        "detected_format": parsed["detected_format"],
        "total_rows": parsed["total_rows"],
        "valid_rows": len(parsed["records"]),
        "rows_imported": rows_imported,
        "created_entries": created_entries,
        "updated_entries": updated_entries,
        "skipped_entries": skipped_entries,
        "failed_rows": len(errors),
        "errors": errors[:50],
    }


__all__ = [
    "ALLOWED_EXPORT_FIELDS",
    "ALLOWED_IMPORT_FIELDS",
    "DEFAULT_EXPORT_TEMPLATES",
    "DEFAULT_IMPORT_TEMPLATES",
    "EXPORT_FIELD_SPECS",
    "MAX_EXPORT_ROWS",
    "MAX_IMPORT_ROWS",
    "MAX_PREVIEW_ROWS",
    "MAX_TEMPLATE_LEN",
    "NON_SECRET_EXPORT_FIELDS",
    "SECRET_EXPORT_FIELDS",
    "import_ledger_assets",
    "list_ledger_assets",
    "list_ledger_sites",
    "neutralize_csv_cell",
    "normalize_ledger_site",
    "normalize_output_format",
    "parse_ledger_import",
    "preview_ledger_import",
    "render_ledger_export",
    "template_uses_secrets",
    "validate_export_template",
]
