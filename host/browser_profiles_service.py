"""Browser Profiles Manager service: schema migration, enriched queries, cloning, and cookie import/export."""

from __future__ import annotations

import json
import math
import sqlite3
import time
import uuid
from typing import Any
from urllib.parse import urlsplit

from .document_parser import normalize_document_site
from .state_runs import _normalize_profile_fingerprint

VALID_PROFILE_ENGINES = frozenset({"chrome", "camoucat"})
MAX_PROFILE_TAGS = 12
MAX_IMPORT_COOKIES = 5000
MAX_PROFILE_STATE_BYTES = 4 * 1024 * 1024

_EXTRA_PROFILE_COLUMNS: tuple[tuple[str, str], ...] = (
    ("fingerprint_json", "TEXT NOT NULL DEFAULT '{}'"),
    ("engine", "TEXT NOT NULL DEFAULT 'chrome'"),
    ("proxy_id", "TEXT NOT NULL DEFAULT ''"),
    ("vault_entry_id", "TEXT NOT NULL DEFAULT ''"),
    ("mail_email", "TEXT NOT NULL DEFAULT ''"),
    ("tags_json", "TEXT NOT NULL DEFAULT '[]'"),
    ("last_used_at", "REAL NOT NULL DEFAULT 0"),
)

_ENRICHED_META_COLS = (
    "id, name, site, engine, proxy_region, proxy_id, vault_entry_id, mail_email, "
    "locale, timezone, notes, tags_json, cookie_count, origin_count, "
    "fingerprint_json, last_used_at, created_at, updated_at, "
    "LENGTH(storage_state_enc) AS enc_len, SUBSTR(storage_state_enc, -24) AS enc_tail"
)

_VALID_SAMESITE_MAP = {
    "strict": "Strict",
    "lax": "Lax",
    "none": "None",
    "no_restriction": "None",
    "unspecified": "Lax",
    "": "Lax",
}


def ensure_browser_profiles_extra_schema(conn: sqlite3.Connection) -> None:
    """Idempotently add extended browser_profiles columns for visual profile management."""
    table_exists = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = 'browser_profiles'"
    ).fetchone()
    if not table_exists:
        return
    cols = {str(r["name"] if isinstance(r, sqlite3.Row) else r[1]) for r in conn.execute("PRAGMA table_info(browser_profiles)").fetchall()}
    for col_name, col_ddl in _EXTRA_PROFILE_COLUMNS:
        if col_name not in cols:
            conn.execute(f"ALTER TABLE browser_profiles ADD COLUMN {col_name} {col_ddl}")


def _normalize_engine(raw: Any, *, default: str = "chrome") -> str:
    val = str(raw or "").strip().lower()
    if not val:
        return default
    if val not in VALID_PROFILE_ENGINES:
        raise ValueError(f"不支持的浏览器引擎：{raw!r}（仅支持 chrome 或 camoucat）")
    return val


def _normalize_tags(raw: Any) -> list[str]:
    if not isinstance(raw, list):
        raise ValueError("tags 必须为字符串列表")
    out: list[str] = []
    seen: set[str] = set()
    for item in raw:
        if not isinstance(item, str):
            raise ValueError("tags 列表成员必须为字符串")
        clean = item.strip()[:48]
        if not clean:
            continue
        key = clean.lower()
        if key in seen:
            continue
        seen.add(key)
        out.append(clean)
        if len(out) >= MAX_PROFILE_TAGS:
            break
    return out


def _parse_tags_json(raw: Any) -> list[str]:
    if isinstance(raw, list):
        return [str(x).strip()[:48] for x in raw if str(x or "").strip()][:MAX_PROFILE_TAGS]
    try:
        parsed = json.loads(str(raw or "[]"))
    except Exception:
        return []
    if not isinstance(parsed, list):
        return []
    return [str(x).strip()[:48] for x in parsed if str(x or "").strip()][:MAX_PROFILE_TAGS]


def _parse_fingerprint_json(raw: Any) -> dict[str, Any]:
    if isinstance(raw, dict):
        return raw
    try:
        parsed = json.loads(str(raw or "{}"))
    except Exception:
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _fetch_linked_maps(
    conn: sqlite3.Connection, rows: list[sqlite3.Row]
) -> tuple[dict[str, dict[str, Any]], dict[str, dict[str, Any]], dict[str, dict[str, Any]]]:
    proxy_ids = sorted({str(r["proxy_id"] or "").strip() for r in rows if str(r["proxy_id"] or "").strip()})
    vault_ids = sorted({str(r["vault_entry_id"] or "").strip() for r in rows if str(r["vault_entry_id"] or "").strip()})
    mail_emails = sorted({str(r["mail_email"] or "").strip().lower() for r in rows if str(r["mail_email"] or "").strip()})

    proxies_map: dict[str, dict[str, Any]] = {}
    if proxy_ids:
        ph = ",".join("?" for _ in proxy_ids)
        for pr in conn.execute(
            f"SELECT id, label, protocol, region_default, status, last_exit_ip, last_country, last_latency_ms "
            f"FROM proxy_entries WHERE id IN ({ph})",
            tuple(proxy_ids),
        ).fetchall():
            proxies_map[str(pr["id"])] = {
                "id": str(pr["id"]),
                "label": str(pr["label"] or ""),
                "protocol": str(pr["protocol"] or ""),
                "region_default": str(pr["region_default"] or "any"),
                "status": str(pr["status"] or "unchecked"),
                "exit_ip": str(pr["last_exit_ip"] or ""),
                "country": str(pr["last_country"] or ""),
                "latency_ms": pr["last_latency_ms"],
            }

    vault_map: dict[str, dict[str, Any]] = {}
    if vault_ids:
        ph = ",".join("?" for _ in vault_ids)
        for vr in conn.execute(
            f"SELECT id, site, kind, label, account, status FROM vault_entries WHERE id IN ({ph})",
            tuple(vault_ids),
        ).fetchall():
            vault_map[str(vr["id"])] = {
                "id": str(vr["id"]),
                "site": str(vr["site"] or ""),
                "kind": str(vr["kind"] or "account"),
                "label": str(vr["label"] or ""),
                "account": str(vr["account"] or ""),
                "status": str(vr["status"] or "active"),
            }

    mail_map: dict[str, dict[str, Any]] = {}
    if mail_emails:
        ph = ",".join("?" for _ in mail_emails)
        for mr in conn.execute(
            f"SELECT email, source, kind, label, status FROM mail_accounts WHERE LOWER(email) IN ({ph})",
            tuple(mail_emails),
        ).fetchall():
            em = str(mr["email"] or "").strip()
            mail_map[em.lower()] = {
                "email": em,
                "source": str(mr["source"] or ""),
                "kind": str(mr["kind"] or ""),
                "label": str(mr["label"] or ""),
                "status": str(mr["status"] or "ready"),
            }

    return proxies_map, vault_map, mail_map


def _row_to_enriched_profile(
    store: Any,
    row: sqlite3.Row,
    *,
    proxies_map: dict[str, dict[str, Any]],
    vault_map: dict[str, dict[str, Any]],
    mail_map: dict[str, dict[str, Any]],
    include_state: bool = False,
    preverified_unreadable: bool | None = None,
) -> dict[str, Any]:
    if include_state:
        enc = str(row["storage_state_enc"] or "")
        plain, _, unreadable = store._inspect_encrypted_field(enc)
    elif preverified_unreadable is not None:
        plain = ""
        unreadable = bool(preverified_unreadable)
    else:
        enc = str(row["storage_state_enc"] or "") if "storage_state_enc" in row.keys() else ""
        plain = ""
        _, unreadable = store.verify_encrypted_field(enc)

    raw_engine = str(row["engine"] or "chrome").strip().lower()
    engine = raw_engine if raw_engine in VALID_PROFILE_ENGINES else "chrome"
    proxy_id = str(row["proxy_id"] or "").strip()
    vault_entry_id = str(row["vault_entry_id"] or "").strip()
    mail_email = str(row["mail_email"] or "").strip()
    tags = _parse_tags_json(row["tags_json"])

    item: dict[str, Any] = {
        "id": str(row["id"]),
        "name": str(row["name"] or ""),
        "site": str(row["site"] or ""),
        "engine": engine,
        "proxy_region": str(row["proxy_region"] or "any"),
        "proxy_id": proxy_id,
        "vault_entry_id": vault_entry_id,
        "mail_email": mail_email,
        "locale": str(row["locale"] or "en-US"),
        "timezone": str(row["timezone"] or "UTC"),
        "notes": str(row["notes"] or ""),
        "tags": tags,
        "fingerprint": _parse_fingerprint_json(row["fingerprint_json"]),
        "cookie_count": int(row["cookie_count"] or 0),
        "origin_count": int(row["origin_count"] or 0),
        "state_unreadable": bool(unreadable),
        "last_used_at": float(row["last_used_at"] or 0.0),
        "created_at": float(row["created_at"] or 0.0),
        "updated_at": float(row["updated_at"] or 0.0),
        "linked_proxy": proxies_map.get(proxy_id) if proxy_id else None,
        "linked_vault": vault_map.get(vault_entry_id) if vault_entry_id else None,
        "linked_mail": mail_map.get(mail_email.lower()) if mail_email else None,
    }
    if include_state:
        if unreadable:
            raise ValueError("浏览器环境档案密钥材料已变更或损坏，无法解密存储态")
        parsed = store._json_load(plain, {"cookies": [], "origins": []}) if plain else {"cookies": [], "origins": []}
        item["storage_state"] = parsed if isinstance(parsed, dict) else {"cookies": [], "origins": []}
    return item


def _matches_profile_filters(
    prof: dict[str, Any],
    *,
    clean_site: str,
    raw_site_lower: str,
    clean_tag_lower: str,
    clean_query_lower: str,
) -> bool:
    if clean_site or raw_site_lower:
        psite = str(prof.get("site") or "").strip().lower()
        pnorm = (normalize_document_site(psite) or psite).lower() if psite else ""
        if psite != raw_site_lower and pnorm != clean_site.lower():
            return False
    if clean_tag_lower:
        if not any(str(t).lower() == clean_tag_lower for t in (prof.get("tags") or [])):
            return False
    if clean_query_lower:
        lp = prof.get("linked_proxy") or {}
        lv = prof.get("linked_vault") or {}
        lm = prof.get("linked_mail") or {}
        haystack = " ".join(
            [
                str(prof.get("id") or ""),
                str(prof.get("name") or ""),
                str(prof.get("site") or ""),
                str(prof.get("engine") or ""),
                str(prof.get("notes") or ""),
                str(prof.get("mail_email") or ""),
                str(prof.get("proxy_region") or ""),
                " ".join(str(t) for t in (prof.get("tags") or [])),
                str(lp.get("label") or ""),
                str(lp.get("exit_ip") or ""),
                str(lp.get("country") or ""),
                str(lv.get("label") or ""),
                str(lv.get("account") or ""),
                str(lm.get("label") or ""),
            ]
        ).lower()
        if clean_query_lower not in haystack:
            return False
    return True


def list_enriched_profiles(
    store: Any,
    *,
    site: str = "",
    tag: str = "",
    query: str = "",
) -> list[dict[str, Any]]:
    """List browser profiles with extended fields and non-secret linked resource metadata."""
    raw_site = (site or "").strip()
    clean_site = (normalize_document_site(raw_site) or raw_site).strip().lower() if raw_site else ""
    raw_site_lower = raw_site.lower()
    clean_tag_lower = (tag or "").strip().lower()
    clean_query_lower = (query or "").strip().lower()

    with store._lock, store._connect() as conn:
        ensure_browser_profiles_extra_schema(conn)
        rows = conn.execute(
            f"SELECT {_ENRICHED_META_COLS} FROM browser_profiles ORDER BY updated_at DESC"
        ).fetchall()
        unreadable_map = store._resolve_profile_unreadable_batch(conn, rows)
        proxies_map, vault_map, mail_map = _fetch_linked_maps(conn, rows)

    items = [
        _row_to_enriched_profile(
            store,
            r,
            proxies_map=proxies_map,
            vault_map=vault_map,
            mail_map=mail_map,
            include_state=False,
            preverified_unreadable=unreadable_map.get(str(r["id"]), False),
        )
        for r in rows
    ]
    if not (clean_site or raw_site_lower or clean_tag_lower or clean_query_lower):
        return items
    return [
        p
        for p in items
        if _matches_profile_filters(
            p,
            clean_site=clean_site,
            raw_site_lower=raw_site_lower,
            clean_tag_lower=clean_tag_lower,
            clean_query_lower=clean_query_lower,
        )
    ]


def list_enriched_profiles_with_facets(
    store: Any,
    *,
    site: str = "",
    tag: str = "",
    query: str = "",
) -> dict[str, Any]:
    """Return filtered enriched profiles alongside global site & tag facet lists."""
    all_profiles = list_enriched_profiles(store)
    tag_set: dict[str, str] = {}
    site_set: dict[str, str] = {}
    for p in all_profiles:
        ps = str(p.get("site") or "").strip()
        if ps:
            site_set.setdefault(ps.lower(), ps)
        for t in p.get("tags") or []:
            ts = str(t or "").strip()
            if ts:
                tag_set.setdefault(ts.lower(), ts)

    raw_site = (site or "").strip()
    clean_site = (normalize_document_site(raw_site) or raw_site).strip().lower() if raw_site else ""
    raw_site_lower = raw_site.lower()
    clean_tag_lower = (tag or "").strip().lower()
    clean_query_lower = (query or "").strip().lower()

    if clean_site or raw_site_lower or clean_tag_lower or clean_query_lower:
        filtered = [
            p
            for p in all_profiles
            if _matches_profile_filters(
                p,
                clean_site=clean_site,
                raw_site_lower=raw_site_lower,
                clean_tag_lower=clean_tag_lower,
                clean_query_lower=clean_query_lower,
            )
        ]
    else:
        filtered = all_profiles

    return {
        "profiles": filtered,
        "tags": sorted(tag_set.values(), key=lambda s: s.lower()),
        "sites": sorted(site_set.values(), key=lambda s: s.lower()),
    }


def get_enriched_profile(
    store: Any,
    profile_id: str,
    *,
    include_state: bool = False,
) -> dict[str, Any] | None:
    """Get a single enriched browser profile (decrypted storage_state only when include_state=True)."""
    pid = (profile_id or "").strip()
    if not pid:
        return None
    with store._lock, store._connect() as conn:
        ensure_browser_profiles_extra_schema(conn)
        if include_state:
            row = conn.execute("SELECT * FROM browser_profiles WHERE id = ?", (pid,)).fetchone()
            if not row:
                return None
            proxies_map, vault_map, mail_map = _fetch_linked_maps(conn, [row])
            return _row_to_enriched_profile(
                store,
                row,
                proxies_map=proxies_map,
                vault_map=vault_map,
                mail_map=mail_map,
                include_state=True,
            )
        row = conn.execute(
            f"SELECT {_ENRICHED_META_COLS} FROM browser_profiles WHERE id = ?",
            (pid,),
        ).fetchone()
        if not row:
            return None
        unreadable_map = store._resolve_profile_unreadable_batch(conn, [row])
        proxies_map, vault_map, mail_map = _fetch_linked_maps(conn, [row])
        return _row_to_enriched_profile(
            store,
            row,
            proxies_map=proxies_map,
            vault_map=vault_map,
            mail_map=mail_map,
            include_state=False,
            preverified_unreadable=unreadable_map.get(str(row["id"]), False),
        )


def update_profile_meta(
    store: Any,
    profile_id: str,
    patch: dict[str, Any],
) -> dict[str, Any] | None:
    """Validate and patch metadata, bindings, tags, engine, and fingerprint for an existing profile."""
    if not isinstance(patch, dict):
        raise ValueError("更新内容必须为 JSON 对象")
    pid = (profile_id or "").strip()
    if not pid:
        return None

    updates: dict[str, Any] = {}
    if "name" in patch and patch["name"] is not None:
        clean_name = str(patch["name"]).strip()[:120]
        if not clean_name:
            raise ValueError("环境档案名称不能为空")
        updates["name"] = clean_name
    if "site" in patch and patch["site"] is not None:
        raw_site = str(patch["site"]).strip()
        updates["site"] = (normalize_document_site(raw_site) or raw_site[:120]) if raw_site else ""
    if "engine" in patch and patch["engine"] is not None:
        updates["engine"] = _normalize_engine(patch["engine"])
    if "proxy_region" in patch and patch["proxy_region"] is not None:
        updates["proxy_region"] = str(patch["proxy_region"]).strip().lower()[:32] or "any"
    if "proxy_id" in patch and patch["proxy_id"] is not None:
        updates["proxy_id"] = str(patch["proxy_id"]).strip()[:120]
    if "vault_entry_id" in patch and patch["vault_entry_id"] is not None:
        updates["vault_entry_id"] = str(patch["vault_entry_id"]).strip()[:120]
    if "mail_email" in patch and patch["mail_email"] is not None:
        updates["mail_email"] = str(patch["mail_email"]).strip().lower()[:254]
    if "locale" in patch and patch["locale"] is not None:
        updates["locale"] = str(patch["locale"]).strip()[:32] or "en-US"
    if "timezone" in patch and patch["timezone"] is not None:
        updates["timezone"] = str(patch["timezone"]).strip()[:64] or "UTC"
    if "notes" in patch and patch["notes"] is not None:
        updates["notes"] = str(patch["notes"]).strip()[:1000]
    if "tags" in patch and patch["tags"] is not None:
        clean_tags = _normalize_tags(patch["tags"])
        updates["tags_json"] = json.dumps(clean_tags, ensure_ascii=False)
    if "fingerprint" in patch and patch["fingerprint"] is not None:
        if not isinstance(patch["fingerprint"], dict):
            raise ValueError("fingerprint 必须为 JSON 对象")
        clean_fp = _normalize_profile_fingerprint(patch["fingerprint"])
        fp_json = json.dumps(clean_fp, ensure_ascii=False, sort_keys=True)
        if len(fp_json.encode("utf-8")) > 16_384:
            raise ValueError("浏览器环境档案 fingerprint 超出 16KB 上限")
        updates["fingerprint_json"] = fp_json

    now = time.time()
    with store._lock, store._connect(immediate=True) as conn:
        ensure_browser_profiles_extra_schema(conn)
        existing = conn.execute("SELECT id FROM browser_profiles WHERE id = ?", (pid,)).fetchone()
        if not existing:
            return None
        if updates:
            updates["updated_at"] = now
            set_clauses = ", ".join(f"{col} = ?" for col in updates)
            params = list(updates.values()) + [pid]
            conn.execute(f"UPDATE browser_profiles SET {set_clauses} WHERE id = ?", tuple(params))
            store._insert_audit_in_conn(
                conn,
                "browser_profile",
                "update",
                {"profile_id": pid, "fields": sorted(k for k in updates if k != "updated_at")},
                ts=now,
            )

    return get_enriched_profile(store, pid, include_state=False)


def clone_profile(
    store: Any,
    profile_id: str,
    *,
    new_name: str = "",
    include_cookies: bool = True,
) -> dict[str, Any] | None:
    """Clone an existing browser profile, optionally copying its encrypted storage state."""
    src_id = (profile_id or "").strip()
    if not src_id:
        return None
    now = time.time()
    new_id = f"bprof_{uuid.uuid4().hex[:12]}"

    with store._lock, store._connect(immediate=True) as conn:
        ensure_browser_profiles_extra_schema(conn)
        src = conn.execute("SELECT * FROM browser_profiles WHERE id = ?", (src_id,)).fetchone()
        if not src:
            return None

        clean_name = (new_name or "").strip()[:120]
        if not clean_name:
            base = str(src["name"] or "Profile").strip()
            clean_name = f"{base} (Copy)"[:120]

        if include_cookies:
            state_enc = str(src["storage_state_enc"] or "")
            if not state_enc:
                state_enc = store.encrypt_secret(json.dumps({"cookies": [], "origins": []}))
            cookie_count = int(src["cookie_count"] or 0)
            origin_count = int(src["origin_count"] or 0)
        else:
            state_enc = store.encrypt_secret(json.dumps({"cookies": [], "origins": []}))
            cookie_count = 0
            origin_count = 0

        raw_engine = str(src["engine"] or "chrome").strip().lower()
        engine = raw_engine if raw_engine in VALID_PROFILE_ENGINES else "chrome"

        conn.execute(
            """
            INSERT INTO browser_profiles (
                id, name, site, engine, proxy_region, proxy_id, vault_entry_id, mail_email,
                locale, timezone, notes, tags_json, cookie_count, origin_count,
                storage_state_enc, fingerprint_json, last_used_at, created_at, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                new_id,
                clean_name,
                str(src["site"] or ""),
                engine,
                str(src["proxy_region"] or "any"),
                str(src["proxy_id"] or ""),
                str(src["vault_entry_id"] or ""),
                str(src["mail_email"] or ""),
                str(src["locale"] or "en-US"),
                str(src["timezone"] or "UTC"),
                str(src["notes"] or ""),
                str(src["tags_json"] or "[]"),
                cookie_count,
                origin_count,
                state_enc,
                str(src["fingerprint_json"] or "{}"),
                0.0,
                now,
                now,
            ),
        )
        store._insert_audit_in_conn(
            conn,
            "browser_profile",
            "clone",
            {
                "source_profile_id": src_id,
                "profile_id": new_id,
                "name": clean_name,
                "include_cookies": bool(include_cookies),
                "cookie_count": cookie_count,
            },
            ts=now,
        )

    return get_enriched_profile(store, new_id, include_state=False)


def _normalize_cookie_obj(raw: Any) -> dict[str, Any]:
    if not isinstance(raw, dict):
        raise ValueError("Cookie 条目必须为 JSON 对象")
    name = str(raw.get("name") or "").strip()
    if not name:
        raise ValueError("Cookie 缺少有效的 name 字段")
    value = "" if raw.get("value") is None else str(raw.get("value"))

    domain = str(raw.get("domain") or "").strip()
    if not domain and raw.get("url"):
        try:
            domain = (urlsplit(str(raw["url"])).hostname or "").strip()
        except Exception:
            domain = ""
    if not domain:
        raise ValueError(f"Cookie '{name}' 缺少有效的 domain 字段")

    path = str(raw.get("path") or "/").strip() or "/"
    if not path.startswith("/"):
        path = "/" + path

    raw_exp = raw.get("expires")
    if raw_exp is None and "expirationDate" in raw:
        raw_exp = raw.get("expirationDate")
    if raw.get("session") is True and raw_exp is None:
        expires: float | int = -1
    elif raw_exp is None or raw_exp == "":
        expires = -1
    else:
        try:
            exp_f = float(raw_exp)
        except (TypeError, ValueError) as exc:
            raise ValueError(f"Cookie '{name}' 的 expires 数值无效") from exc
        if not math.isfinite(exp_f) or exp_f <= 0:
            expires = -1
        else:
            expires = int(exp_f) if exp_f.is_integer() else exp_f

    raw_samesite = str(raw.get("sameSite") or "").strip().lower()
    same_site = _VALID_SAMESITE_MAP.get(raw_samesite, "Lax")

    return {
        "name": name,
        "value": value,
        "domain": domain,
        "path": path,
        "expires": expires,
        "httpOnly": bool(raw.get("httpOnly", False)),
        "secure": bool(raw.get("secure", False)),
        "sameSite": same_site,
    }


def _parse_json_cookies(text: str) -> list[dict[str, Any]]:
    try:
        parsed = json.loads(text)
    except json.JSONDecodeError as exc:
        raise ValueError(f"JSON Cookie 格式无效：{exc.msg}") from exc
    if isinstance(parsed, dict):
        raw_list = parsed.get("cookies")
        if not isinstance(raw_list, list):
            raise ValueError("JSON 对象必须包含 cookies 数组")
    elif isinstance(parsed, list):
        raw_list = parsed
    else:
        raise ValueError("Cookie JSON 必须为数组或包含 cookies 字段的对象")

    out: list[dict[str, Any]] = []
    for entry in raw_list[:MAX_IMPORT_COOKIES]:
        out.append(_normalize_cookie_obj(entry))
    if not out:
        raise ValueError("未解析到有效的 Cookie 条目")
    return out


def _parse_netscape_cookies(text: str) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for line_no, raw_line in enumerate(text.splitlines(), start=1):
        line = raw_line.rstrip("\r\n")
        stripped = line.strip()
        if not stripped:
            continue
        l_line = line.lstrip(" ")
        http_only = False
        if l_line[:10].lower() == "#httponly_":
            http_only = True
            line = l_line[10:]
        elif stripped.startswith("#"):
            continue
        parts = line.split("\t", 6)
        if len(parts) != 7:
            raise ValueError(f"Netscape Cookie 第 {line_no} 行格式无效（需要 7 个制表符分隔字段）")
        domain = parts[0].strip()
        path = parts[2].strip() or "/"
        secure = parts[3].strip().upper() in ("TRUE", "1", "YES")
        exp_raw = parts[4].strip()
        name = parts[5].strip()
        value = parts[6]
        if not domain or not name:
            raise ValueError(f"Netscape Cookie 第 {line_no} 行缺少 domain 或 name")
        if not exp_raw or exp_raw == "0":
            expires: float | int = -1
        else:
            try:
                exp_f = float(exp_raw)
            except ValueError as exc:
                raise ValueError(f"Netscape Cookie 第 {line_no} 行过期时间无效：{exp_raw!r}") from exc
            if not math.isfinite(exp_f) or exp_f <= 0:
                expires = -1
            else:
                expires = int(exp_f) if exp_f.is_integer() else exp_f
        out.append(
            {
                "name": name,
                "value": value,
                "domain": domain,
                "path": path if path.startswith("/") else "/" + path,
                "expires": expires,
                "httpOnly": http_only,
                "secure": secure,
                "sameSite": "Lax",
            }
        )
        if len(out) >= MAX_IMPORT_COOKIES:
            break
    if not out:
        raise ValueError("未解析到有效的 Netscape Cookie 条目")
    return out


def parse_cookies_import(raw_text: str, *, fmt: str = "auto") -> list[dict[str, Any]]:
    """Parse Playwright/EditThisCookie JSON, storage_state JSON, or Netscape cookies.txt into Playwright cookies."""
    if not isinstance(raw_text, str):
        raise ValueError("Cookie 导入内容必须为文本")
    cleaned = raw_text.lstrip("\ufeff").strip()
    if not cleaned:
        raise ValueError("Cookie 导入内容不能为空")

    mode = (fmt or "auto").strip().lower()
    if mode not in ("auto", "json", "netscape"):
        raise ValueError(f"不支持的导入格式：{fmt!r}（可选：auto、json、netscape）")

    if mode == "json":
        return _parse_json_cookies(cleaned)
    if mode == "netscape":
        return _parse_netscape_cookies(cleaned)

    # Auto-detect format
    if cleaned[0] in "[{":
        return _parse_json_cookies(cleaned)
    return _parse_netscape_cookies(cleaned)


def export_cookies_format(storage_state: dict[str, Any], *, fmt: str = "json") -> tuple[str, str]:
    """Export storage_state as storage_state JSON, flat cookies JSON, or Netscape cookies.txt."""
    mode = (fmt or "json").strip().lower()
    state = storage_state if isinstance(storage_state, dict) else {"cookies": [], "origins": []}
    raw_cookies = state.get("cookies")
    cookies = [c for c in raw_cookies if isinstance(c, dict)] if isinstance(raw_cookies, list) else []
    raw_origins = state.get("origins")
    origins = [o for o in raw_origins if isinstance(o, dict)] if isinstance(raw_origins, list) else []

    if mode == "json":
        payload = {"cookies": cookies, "origins": origins}
        return json.dumps(payload, ensure_ascii=False, indent=2), "application/json"
    if mode == "cookies_json":
        return json.dumps(cookies, ensure_ascii=False, indent=2), "application/json"
    if mode == "netscape":
        lines = [
            "# Netscape HTTP Cookie File",
            "# Exported by Jinghong Browser Profiles Manager",
            "",
        ]
        for c in cookies:
            domain = str(c.get("domain") or "").strip()
            name = str(c.get("name") or "").strip()
            if not domain or not name:
                continue
            http_only = bool(c.get("httpOnly", False))
            domain_col = f"#HttpOnly_{domain}" if http_only else domain
            include_sub = "TRUE" if domain.startswith(".") else "FALSE"
            path = str(c.get("path") or "/").strip() or "/"
            secure = "TRUE" if c.get("secure") else "FALSE"
            raw_exp = c.get("expires", -1)
            try:
                exp_f = float(raw_exp)
                exp_col = str(int(exp_f)) if math.isfinite(exp_f) and exp_f > 0 else "0"
            except (TypeError, ValueError):
                exp_col = "0"
            value = str(c.get("value") or "").replace("\r", "").replace("\n", "")
            lines.append("\t".join([domain_col, include_sub, path, secure, exp_col, name, value]))
        return "\n".join(lines) + "\n", "text/plain; charset=utf-8"

    raise ValueError(f"不支持的导出格式：{fmt!r}（可选：json、cookies_json、netscape）")


def _cookie_dedup_key(cookie: dict[str, Any]) -> tuple[str, str, str]:
    return (
        str(cookie.get("domain") or "").strip().lower(),
        str(cookie.get("path") or "/").strip() or "/",
        str(cookie.get("name") or "").strip(),
    )


def import_profile_cookies(
    store: Any,
    profile_id: str,
    raw_text: str,
    *,
    fmt: str = "auto",
    merge: bool = True,
) -> dict[str, Any] | None:
    """Import cookies into an existing profile's encrypted storage_state (merge+dedup or replace)."""
    pid = (profile_id or "").strip()
    if not pid:
        return None
    incoming = parse_cookies_import(raw_text, fmt=fmt)

    # Extract optional origins if replacing with a full storage_state JSON object
    incoming_origins: list[dict[str, Any]] | None = None
    cleaned = raw_text.lstrip("\ufeff").strip()
    if cleaned.startswith("{"):
        try:
            obj = json.loads(cleaned)
            if isinstance(obj, dict) and isinstance(obj.get("origins"), list):
                incoming_origins = [o for o in obj["origins"] if isinstance(o, dict)][:200]
        except Exception:
            incoming_origins = None

    now = time.time()
    with store._lock, store._connect(immediate=True) as conn:
        ensure_browser_profiles_extra_schema(conn)
        row = conn.execute("SELECT * FROM browser_profiles WHERE id = ?", (pid,)).fetchone()
        if not row:
            return None

        existing_cookies: list[dict[str, Any]] = []
        existing_origins: list[dict[str, Any]] = []
        if merge:
            enc = str(row["storage_state_enc"] or "")
            plain, _, unreadable = store._inspect_encrypted_field(enc)
            if unreadable:
                raise ValueError("浏览器环境档案密钥材料已变更或损坏，无法解密现有存储态")
            parsed_existing = store._json_load(plain, {"cookies": [], "origins": []}) if plain else {"cookies": [], "origins": []}
            if isinstance(parsed_existing, dict):
                if isinstance(parsed_existing.get("cookies"), list):
                    existing_cookies = [c for c in parsed_existing["cookies"] if isinstance(c, dict)]
                if isinstance(parsed_existing.get("origins"), list):
                    existing_origins = [o for o in parsed_existing["origins"] if isinstance(o, dict)]

        merged_map: dict[tuple[str, str, str], dict[str, Any]] = {}
        if merge:
            for c in existing_cookies:
                merged_map[_cookie_dedup_key(c)] = c
        for c in incoming:
            merged_map[_cookie_dedup_key(c)] = c

        final_cookies = list(merged_map.values())[:MAX_IMPORT_COOKIES]
        if merge:
            final_origins = existing_origins[:200]
        else:
            final_origins = incoming_origins if incoming_origins is not None else []

        normalized_state = {"cookies": final_cookies, "origins": final_origins}
        serialized = json.dumps(normalized_state, ensure_ascii=False)
        if len(serialized.encode("utf-8")) > MAX_PROFILE_STATE_BYTES:
            raise ValueError("浏览器环境档案存储态超出 4MB 上限")

        state_enc = store.encrypt_secret(serialized)
        conn.execute(
            """
            UPDATE browser_profiles
            SET storage_state_enc = ?, cookie_count = ?, origin_count = ?, updated_at = ?
            WHERE id = ?
            """,
            (state_enc, len(final_cookies), len(final_origins), now, pid),
        )
        store._insert_audit_in_conn(
            conn,
            "browser_profile",
            "import_cookies",
            {
                "profile_id": pid,
                "imported_count": len(incoming),
                "cookie_count": len(final_cookies),
                "merge": bool(merge),
            },
            ts=now,
        )
        key_tag = store._get_vault_key_tag()
        if len(store._profile_verify_cache) >= 512:
            store._profile_verify_cache.clear()
        store._profile_verify_cache[(pid, now, len(state_enc), state_enc[-24:], key_tag)] = False

    prof = get_enriched_profile(store, pid, include_state=False)
    assert prof is not None
    return {
        "profile": prof,
        "imported_count": len(incoming),
        "total_cookies": len(final_cookies),
    }


def capture_profile_state(
    store: Any,
    profile_id: str,
    *,
    storage_state: dict[str, Any],
    fingerprint: dict[str, Any] | None = None,
    locale: str = "",
    timezone: str = "",
    site: str = "",
    session_id: str = "",
) -> dict[str, Any] | None:
    """Update an existing profile's storage_state and optional runtime fingerprint/locale/timezone in-place."""
    pid = (profile_id or "").strip()
    if not pid:
        return None
    if not isinstance(storage_state, dict):
        raise ValueError("storage_state 必须为 JSON 对象")

    raw_cookies = storage_state.get("cookies")
    raw_origins = storage_state.get("origins")
    cookies = [c for c in raw_cookies if isinstance(c, dict)][:MAX_IMPORT_COOKIES] if isinstance(raw_cookies, list) else []
    origins = [o for o in raw_origins if isinstance(o, dict)][:200] if isinstance(raw_origins, list) else []
    serialized = json.dumps({"cookies": cookies, "origins": origins}, ensure_ascii=False)
    if len(serialized.encode("utf-8")) > MAX_PROFILE_STATE_BYTES:
        raise ValueError("浏览器环境档案存储态超出 4MB 上限")

    clean_fp_json: str | None = None
    if isinstance(fingerprint, dict) and fingerprint:
        try:
            clean_fp = _normalize_profile_fingerprint(fingerprint)
        except ValueError:
            clean_fp = None
        if clean_fp:
            fp_s = json.dumps(clean_fp, ensure_ascii=False, sort_keys=True)
            if len(fp_s.encode("utf-8")) <= 16_384:
                clean_fp_json = fp_s

    now = time.time()
    with store._lock, store._connect(immediate=True) as conn:
        ensure_browser_profiles_extra_schema(conn)
        existing = conn.execute("SELECT * FROM browser_profiles WHERE id = ?", (pid,)).fetchone()
        if not existing:
            return None

        state_enc = store.encrypt_secret(serialized)
        next_locale = (locale or "").strip()[:32] or str(existing["locale"] or "en-US")
        next_tz = (timezone or "").strip()[:64] or str(existing["timezone"] or "UTC")
        existing_site = str(existing["site"] or "").strip()
        raw_site = (site or "").strip()
        next_site = existing_site or ((normalize_document_site(raw_site) or raw_site[:120]) if raw_site else "")
        next_fp = clean_fp_json if clean_fp_json is not None else str(existing["fingerprint_json"] or "{}")

        conn.execute(
            """
            UPDATE browser_profiles
            SET site = ?, locale = ?, timezone = ?,
                cookie_count = ?, origin_count = ?,
                storage_state_enc = ?, fingerprint_json = ?,
                updated_at = ?
            WHERE id = ?
            """,
            (
                next_site,
                next_locale,
                next_tz,
                len(cookies),
                len(origins),
                state_enc,
                next_fp,
                now,
                pid,
            ),
        )
        store._insert_audit_in_conn(
            conn,
            "browser_profile",
            "capture",
            {
                "profile_id": pid,
                "session_id": session_id,
                "cookie_count": len(cookies),
                "origin_count": len(origins),
            },
            ts=now,
        )
        key_tag = store._get_vault_key_tag()
        if len(store._profile_verify_cache) >= 512:
            store._profile_verify_cache.clear()
        store._profile_verify_cache[(pid, now, len(state_enc), state_enc[-24:], key_tag)] = False

    return get_enriched_profile(store, pid, include_state=False)


def mark_profile_used(store: Any, profile_id: str) -> bool:
    """Update last_used_at timestamp for a browser profile."""
    pid = (profile_id or "").strip()
    if not pid:
        return False
    now = time.time()
    with store._lock, store._connect(immediate=True) as conn:
        ensure_browser_profiles_extra_schema(conn)
        cur = conn.execute(
            "UPDATE browser_profiles SET last_used_at = ? WHERE id = ?",
            (now, pid),
        )
        return cur.rowcount > 0
