"""End-to-end password-encrypted backup export & cross-machine restore for Jinghong.

Format ``jhbak1:<base64(salt_16 ‖ nonce_16 ‖ ciphertext ‖ hmac_sha256_32)>``:
- Pure Python 3.12 stdlib (zero third-party C dependencies; CI & hot-update compatible).
- PBKDF2-HMAC-SHA256 (310,000 iterations, 64-byte split key: 32B enc + 32B MAC).
- Strict Encrypt-then-MAC verified in constant time *before* touching ``zlib`` decompression,
  plus symmetric export/import size limits (32 MiB encoded / 64 MiB uncompressed), complete
  deflate-stream trailer verification, and post-export round-trip recoverability verification.
- Transactional restore via an isolated temporary staging SQLite database + staged secrets,
  pre-restore safety snapshots, post-write integrity/count verification, and atomic file switch
  with automatic rollback on any write or validation failure.
- Preserves original record IDs in ``replace`` mode and non-colliding ``merge`` mode; uses
  original ID + canonical SHA-256 content hashes in ``merge`` mode to preserve divergent versions
  idempotently, returns structured ``conflicts`` & ``id_map``, and synchronizes dangling references.
"""

from __future__ import annotations

import base64
import contextlib
import copy
import errno
import hashlib
import hmac
import json
import math
import os
import re
import secrets
import shutil
import sqlite3
import time
import uuid
import zlib
from pathlib import Path
from typing import Any, Literal

from .bank_card import parse_bank_card_secret, serialize_bank_card_secret
from .budget import normalize_budget_limits
from .document_parser import normalize_document_site
from .llm_gateway import (
    DEFAULT_MAX_TOKENS,
    normalize_reasoning_effort_token,
    normalize_reasoning_efforts,
    resolve_max_tokens,
)
from .mail_site_usage import normalize_purpose, normalize_site_key, normalize_tag_name
from .source_params import infer_language_from_filename, normalize_source_filename
from .state_common import normalize_proxy_chain_mode, normalize_proxy_chain_url
from .state_providers import normalize_proxy_direct_domains
from .state_db import (
    SUPPORTED_PROXY_PROTOCOLS,
    HostStateStore,
    parse_api_keys,
    parse_proxy_pool_line,
    validate_provider_api_keys,
)
from .totp import parse_totp_input

BACKUP_PREFIX = "jhbak1:"
SALT_LEN = 16
NONCE_LEN = 16
TAG_LEN = 32
PBKDF2_ITERATIONS = 310_000
MAX_BUNDLE_BYTES = 32 * 1024 * 1024  # 32 MiB encoded
MAX_DECOMPRESSED_BYTES = 64 * 1024 * 1024  # 64 MiB uncompressed
MAX_RESTORE_SNAPSHOTS = 3

_SAFE_RECORD_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{1,63}$")
_SQLITE_SIDECAR_SUFFIXES = ("-journal", "-wal", "-shm")

SAFE_SETTING_KEYS = (
    "allow_direct_egress_fallback",
    "default_proxy_region",
    "default_proxy_protocol",
    "proxy_rotation_strategy",
    "proxy_chain_mode",
    "proxy_chain_url",
    "block_heavy_media_default",
    "proxy_direct_downloads",
    "proxy_direct_static_cdns",
    "proxy_direct_domains",
    "proxy_block_trackers",
    "default_max_steps_per_run",
    "default_max_tokens_per_run",
    "default_max_cost_usd_per_run",
)
SAFE_BACKUP_KEYS = SAFE_SETTING_KEYS


class BackupRestoreError(RuntimeError):
    """Raised when a transactional backup restore fails at the storage/verification layer and rolls back."""


def _reject_json_constant(val: str) -> Any:
    raise ValueError(f"备份包 JSON 包含非法数值常量：{val}")


def _safe_int(val: Any, field: str, default: int = 0) -> int:
    if val is None or val == "":
        return default
    if isinstance(val, bool) or not isinstance(val, (int, float, str)):
        raise ValueError(f"备份包字段 {field} 类型无效（需要整数）")
    if isinstance(val, float) and not math.isfinite(val):
        raise ValueError(f"备份包字段 {field} 数值非法")
    try:
        return int(val)
    except (TypeError, ValueError, OverflowError) as exc:
        raise ValueError(f"备份包字段 {field} 数值格式无效") from exc


def _safe_float(val: Any, field: str, default: float = 0.0) -> float:
    if val is None or val == "":
        return default
    if isinstance(val, bool) or not isinstance(val, (int, float, str)):
        raise ValueError(f"备份包字段 {field} 类型无效（需要数值）")
    try:
        fval = float(val)
    except (TypeError, ValueError, OverflowError) as exc:
        raise ValueError(f"备份包字段 {field} 数值格式无效") from exc
    if not math.isfinite(fval):
        raise ValueError(f"备份包字段 {field} 包含非有限浮点数")
    return fval


def _derive_keys(password: str, salt: bytes) -> tuple[bytes, bytes]:
    dk = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, PBKDF2_ITERATIONS, dklen=64)
    return dk[:32], dk[32:]


def _xor_keystream(enc_key: bytes, nonce: bytes, data: bytes) -> bytes:
    out = bytearray(len(data))
    mv = memoryview(data)
    for block_idx in range((len(data) + 31) // 32):
        stream = hmac.new(
            enc_key,
            b"jhbak1-ctr|" + nonce + block_idx.to_bytes(8, "big"),
            hashlib.sha256,
        ).digest()
        start = block_idx * 32
        chunk = mv[start : start + 32]
        for i, b in enumerate(chunk):
            out[start + i] = b ^ stream[i]
    return bytes(out)


def _validate_password(password: str) -> str:
    pw = password or ""
    if len(pw) < 8:
        raise ValueError("备份加密密码长度至少需要 8 位")
    if len(pw) > 256:
        raise ValueError("备份加密密码长度不能超过 256 位")
    return pw


def _stable_hash(obj: Any) -> str:
    canonical = json.dumps(obj, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _sanitize_record_id(raw_id: Any, prefix: str, *, hex_len: int = 12) -> tuple[str, str]:
    """Return ``(raw_id_str, candidate_id)``. Mints a fresh safe ID if ``raw_id`` is missing or unsafe."""
    orig = str(raw_id or "").strip() if not isinstance(raw_id, (dict, list, bool)) else ""
    if orig and _SAFE_RECORD_ID_RE.fullmatch(orig):
        return orig, orig
    fresh = f"{prefix}_{uuid.uuid4().hex[:hex_len]}"
    return orig, fresh


def _normalize_storage_state(raw_state: Any) -> dict[str, list[dict[str, Any]]]:
    if raw_state is None:
        return {"cookies": [], "origins": []}
    if not isinstance(raw_state, dict):
        raise ValueError("浏览器环境档案 storage_state 必须为 JSON 对象")
    raw_cookies = raw_state.get("cookies")
    raw_origins = raw_state.get("origins")
    cookies = [c for c in raw_cookies if isinstance(c, dict)] if isinstance(raw_cookies, list) else []
    origins = [o for o in raw_origins if isinstance(o, dict)] if isinstance(raw_origins, list) else []
    normalized = {"cookies": cookies[:2000], "origins": origins[:200]}
    serialized = json.dumps(normalized, ensure_ascii=False)
    if len(serialized.encode("utf-8")) > 2 * 1024 * 1024:
        raise ValueError("浏览器环境档案存储态超出 2MB 上限")
    return normalized


def _canonicalize_vault_secret(
    kind_val: str,
    *,
    raw_secret: str,
    card_number: str = "",
    card_expiry: str = "",
    card_cvv: str = "",
) -> str:
    clean_secret = (raw_secret or "").strip()
    if kind_val == "totp":
        if not clean_secret:
            raise ValueError("TOTP 条目密钥不能为空")
        parse_totp_input(clean_secret)
        return clean_secret
    if kind_val == "bank_card":
        if (card_number or "").strip() or (card_expiry or "").strip() or (card_cvv or "").strip():
            canon, _ = serialize_bank_card_secret(
                card_number=card_number,
                expiry=card_expiry,
                cvv=card_cvv,
                require_cvv=True,
            )
            return canon
        parsed = parse_bank_card_secret(clean_secret, require_cvv=True)
        canon, _ = serialize_bank_card_secret(
            card_number=parsed.card_number,
            expiry=parsed.expiry,
            cvv=parsed.cvv,
            require_cvv=True,
        )
        return canon
    # Passwordless / OAuth / SSO / magic-link entries in HostStateStore may legitimately have secret=""
    return clean_secret


def _normalize_vault_secret_for_hash(kind_val: str, raw_secret: str) -> str:
    s = (raw_secret or "").strip()
    if not s:
        return ""
    if kind_val == "totp":
        try:
            cfg = parse_totp_input(s)
            return f"totp:{cfg.secret_b32}:{cfg.digits}:{cfg.period}:{cfg.algorithm}"
        except ValueError:
            return s
    if kind_val == "bank_card":
        try:
            card = parse_bank_card_secret(s, require_cvv=False)
            canon, _ = serialize_bank_card_secret(
                card_number=card.card_number,
                expiry=card.expiry,
                cvv=card.cvv,
                require_cvv=False,
            )
            return canon
        except ValueError:
            return s
    return s


def _provider_content_hash(
    *,
    name: str,
    protocol: str,
    base_url: str,
    model: str,
    api_keys: list[str],
    extra_headers: dict[str, Any],
    proxy_url: str,
    max_tokens: int,
    context_window: int,
    input_price_per_1m: float,
    output_price_per_1m: float,
    is_vision: bool,
    reasoning_effort: str = "",
    reasoning_efforts: list[str] | None = None,
) -> str:
    """Hash provider configuration excluding singleton host-routing flags (``is_default`` / ``is_utility``)."""
    return _stable_hash(
        {
            "name": name.strip(),
            "protocol": protocol.strip().lower(),
            "base_url": base_url.strip().rstrip("/"),
            "model": model.strip(),
            "api_keys": list(api_keys),
            "extra_headers": {str(k): str(v) for k, v in (extra_headers or {}).items()},
            "proxy_url": proxy_url.strip(),
            "max_tokens": int(max_tokens or 0),
            "context_window": int(context_window or 0),
            "input_price_per_1m": round(float(input_price_per_1m or 0.0), 6),
            "output_price_per_1m": round(float(output_price_per_1m or 0.0), 6),
            "is_vision": bool(is_vision),
            "reasoning_effort": normalize_reasoning_effort_token(reasoning_effort),
            "reasoning_efforts": normalize_reasoning_efforts(reasoning_efforts),
        }
    )


def _vault_content_hash(
    *,
    site: str,
    kind: str,
    label: str,
    account: str,
    canonical_secret: str,
    note: str,
) -> str:
    kind_clean = kind.strip()
    return _stable_hash(
        {
            "site": site.strip().lower(),
            "kind": kind_clean,
            "label": label.strip(),
            "account": account.strip(),
            "secret": _normalize_vault_secret_for_hash(kind_clean, canonical_secret),
            "note": note.strip(),
        }
    )


def _document_content_hash(
    *,
    site: str,
    title: str,
    summary: str,
    body_md: str,
    tags: list[str],
    confidence: str,
) -> str:
    return _stable_hash(
        {
            "site": site.strip().lower(),
            "title": title.strip(),
            "summary": summary.strip(),
            "body_md": body_md or "",
            "tags": [t.strip() for t in tags if t.strip()],
            "confidence": confidence.strip() or "medium",
        }
    )


def _source_content_hash(
    *,
    site: str,
    title: str,
    filename: str,
    language: str,
    description: str,
    code: str,
    tags: list[str],
) -> str:
    return _stable_hash(
        {
            "site": site.strip().lower(),
            "title": title.strip(),
            "filename": filename.strip().lower(),
            "language": language.strip().lower(),
            "description": description.strip(),
            "code": code or "",
            "tags": [t.strip() for t in tags if t.strip()],
        }
    )


def _profile_content_hash(
    *,
    name: str,
    site: str,
    proxy_region: str,
    locale: str,
    timezone: str,
    notes: str,
    storage_state: dict[str, Any],
    fingerprint: dict[str, Any] | None = None,
) -> str:
    payload: dict[str, Any] = {
        "name": name.strip(),
        "site": site.strip().lower(),
        "proxy_region": proxy_region.strip().lower() or "any",
        "locale": locale.strip() or "en-US",
        "timezone": timezone.strip() or "UTC",
        "notes": notes.strip(),
        "storage_state": storage_state,
    }
    if isinstance(fingerprint, dict) and fingerprint:
        payload["fingerprint"] = fingerprint
    return _stable_hash(payload)


def seal_backup_payload(payload: dict[str, Any], password: str) -> str:
    pw = _validate_password(password)
    raw_json = json.dumps(
        payload,
        ensure_ascii=False,
        allow_nan=False,
        separators=(",", ":"),
    ).encode("utf-8")
    if len(raw_json) > MAX_DECOMPRESSED_BYTES:
        raise ValueError("备份原始数据体积超出 64MB 安全上限，请精简历史版本或大体积数据后重试")
    compressed = zlib.compress(raw_json, level=6)
    salt = secrets.token_bytes(SALT_LEN)
    nonce = secrets.token_bytes(NONCE_LEN)
    enc_key, mac_key = _derive_keys(pw, salt)
    ciphertext = _xor_keystream(enc_key, nonce, compressed)
    mac_input = b"jhbak1-auth|" + salt + nonce + ciphertext
    tag = hmac.new(mac_key, mac_input, hashlib.sha256).digest()
    bundle = BACKUP_PREFIX + base64.b64encode(salt + nonce + ciphertext + tag).decode("ascii")
    if len(bundle) > MAX_BUNDLE_BYTES:
        raise ValueError("备份包体积超出 32MB 安全上限，请精简历史版本或大体积数据后重试")
    return bundle


def unseal_backup_payload(bundle: str, password: str) -> dict[str, Any]:
    pw = _validate_password(password)
    text = (bundle or "").strip()
    if len(text) > MAX_BUNDLE_BYTES:
        raise ValueError("备份包体积超出 32MB 安全上限")
    if not text.startswith(BACKUP_PREFIX):
        raise ValueError("备份包格式不受支持（缺少 jhbak1 标识头）")
    try:
        blob = base64.b64decode(text[len(BACKUP_PREFIX) :], validate=True)
    except Exception as exc:
        raise ValueError("备份包 Base64 解码失败") from exc
    if len(blob) < SALT_LEN + NONCE_LEN + TAG_LEN + 2:
        raise ValueError("备份包已损坏（长度非法）")
    salt = blob[:SALT_LEN]
    nonce = blob[SALT_LEN : SALT_LEN + NONCE_LEN]
    tag = blob[-TAG_LEN:]
    ciphertext = blob[SALT_LEN + NONCE_LEN : -TAG_LEN]

    enc_key, mac_key = _derive_keys(pw, salt)
    expected_tag = hmac.new(mac_key, b"jhbak1-auth|" + salt + nonce + ciphertext, hashlib.sha256).digest()
    if not hmac.compare_digest(tag, expected_tag):
        raise ValueError("备份密码错误或备份包已被篡改")

    compressed = _xor_keystream(enc_key, nonce, ciphertext)
    decomp = zlib.decompressobj()
    try:
        raw_json = decomp.decompress(compressed, MAX_DECOMPRESSED_BYTES)
        if decomp.unconsumed_tail:
            raise ValueError("备份包解压体积超出 64MB 安全上限")
        raw_json += decomp.flush()
        if not decomp.eof:
            raise ValueError("备份包压缩流不完整或已截断")
        if len(raw_json) > MAX_DECOMPRESSED_BYTES:
            raise ValueError("备份包解压体积超出 64MB 安全上限")
    except ValueError:
        raise
    except Exception as exc:
        raise ValueError("备份包解压失败") from exc

    try:
        parsed = json.loads(raw_json.decode("utf-8"), parse_constant=_reject_json_constant)
    except ValueError as exc:
        if "非法数值常量" in str(exc):
            raise
        raise ValueError("备份包 JSON 结构损坏") from exc
    except Exception as exc:
        raise ValueError("备份包 JSON 结构损坏") from exc
    if not isinstance(parsed, dict) or parsed.get("schema") != "jinghong_backup_v1":
        raise ValueError("不受支持的备份包版本")
    return parsed


def export_encrypted_backup(store: HostStateStore, *, password: str) -> dict[str, Any]:
    """Export encrypted backup bundle covering providers, vault, docs, sources, browser profiles, proxies, and settings."""
    pw = _validate_password(password)

    with store._lock:
        # 1. Providers (with decrypted API keys; fail loudly if stored key ciphertext is corrupted)
        raw_prov_secrets = store._read_secrets().get("providers", {})
        providers_out: list[dict[str, Any]] = []
        for p in store.list_providers():
            pid = str(p["id"])
            _, _, bad_prov = store._inspect_encrypted_field(
                raw_prov_secrets.get(pid, "") if isinstance(raw_prov_secrets, dict) else ""
            )
            if bad_prov:
                raise ValueError(f"模型供应商 {p.get('name') or pid} 密钥材料损坏，无法生成完整备份")
            full_p = store.get_provider(pid, include_secret=True)
            if full_p:
                providers_out.append(
                    {
                        "id": full_p["id"],
                        "name": full_p["name"],
                        "protocol": full_p["protocol"],
                        "base_url": full_p["base_url"],
                        "model": full_p["model"],
                        "models": list(full_p.get("models") or []),
                        "model_configs": dict(full_p.get("model_configs") or {}),
                        "api_keys": list(full_p.get("api_keys") or []),
                        "key_meta": dict(full_p.get("key_meta") or {}),
                        "extra_headers": dict(full_p.get("extra_headers") or {}),
                        "proxy_url": full_p.get("proxy_url") or "",
                        "max_tokens": int(full_p.get("max_tokens") or 0),
                        "context_window": int(full_p.get("context_window") or 0),
                        "input_price_per_1m": float(full_p.get("input_price_per_1m") or 0.0),
                        "output_price_per_1m": float(full_p.get("output_price_per_1m") or 0.0),
                        "is_default": bool(full_p.get("is_default")),
                        "is_vision": bool(full_p.get("is_vision")),
                        "vision_model": str(full_p.get("vision_model") or ""),
                        "is_utility": bool(full_p.get("is_utility")),
                        "utility_model": str(full_p.get("utility_model") or ""),
                        "is_judge": bool(full_p.get("is_judge")),
                        "judge_model": str(full_p.get("judge_model") or ""),
                        "reasoning_effort": str(full_p.get("reasoning_effort") or ""),
                        "reasoning_efforts": list(full_p.get("reasoning_efforts") or []),
                        "created_at": float(full_p.get("created_at") or 0.0),
                    }
                )

        # 2. Vault entries + Source schedule_params raw ciphertext inspection
        vault_out: list[dict[str, Any]] = []
        src_sched_raw_by_id: dict[str, str] = {}
        with store._connect() as conn:
            v_rows = conn.execute(
                """
                SELECT id, site, kind, label, account, secret_enc, meta_json, note, status, source,
                       created_at, updated_at, last_used_at
                FROM vault_entries ORDER BY created_at ASC
                """
            ).fetchall()
            s_sched_rows = conn.execute(
                "SELECT id, title, schedule_params_json FROM source_scripts"
            ).fetchall()

        for r in v_rows:
            plain_sec, _, bad = store._inspect_encrypted_field(r["secret_enc"])
            if bad:
                raise ValueError(f"保险库条目 {r['label'] or r['id']} 密文损坏，无法生成完整备份")
            vault_out.append(
                {
                    "id": str(r["id"]),
                    "site": str(r["site"] or ""),
                    "kind": str(r["kind"] or "account"),
                    "label": str(r["label"] or ""),
                    "account": str(r["account"] or ""),
                    "secret": plain_sec,
                    "note": str(r["note"] or ""),
                    "status": str(r["status"] or "active"),
                    "source": str(r["source"] or "manual"),
                    "created_at": float(r["created_at"] or 0.0),
                    "updated_at": float(r["updated_at"] or 0.0),
                    "last_used_at": float(r["last_used_at"] or 0.0),
                }
            )

        for sr in s_sched_rows:
            raw_sp = str(sr["schedule_params_json"] or "").strip()
            if raw_sp and raw_sp != "{}":
                _, _, bad_sp = store._inspect_encrypted_field(raw_sp)
                if bad_sp:
                    raise ValueError(f"源码脚本 {sr['title'] or sr['id']} 定时参数密文损坏，无法生成完整备份")
            src_sched_raw_by_id[str(sr["id"])] = raw_sp

        # 3. Research documents
        docs_out: list[dict[str, Any]] = []
        for d_summary in store.list_documents():
            full_d = store.get_document(str(d_summary["id"]))
            if full_d:
                docs_out.append(full_d)

        # 4. Source scripts + revisions (up to 25 revisions matching DB retention limit)
        sources_out: list[dict[str, Any]] = []
        for s_summary in store.list_source_scripts():
            sid = str(s_summary["id"])
            full_s = store.get_source_script(sid)
            if full_s:
                revs = [
                    store.get_source_revision(sid, str(rv["id"]))
                    for rv in store.list_source_revisions(sid, limit=25)
                ]
                sources_out.append({**full_s, "revisions": [rv for rv in revs if rv]})

        # 5. Browser profiles (with decrypted storage_state; raises ValueError if unreadable)
        profiles_out: list[dict[str, Any]] = []
        for bp in store.list_browser_profiles():
            full_bp = store.get_browser_profile(str(bp["id"]), include_state=True)
            if full_bp:
                profiles_out.append(full_bp)

        # 6. Proxies (raw proxy lines + original IDs)
        proxies_out: list[dict[str, Any]] = []
        for px in store.list_proxies():
            px_id = str(px["id"])
            _, raw_px_secret = store.get_proxy_secret(px_id)
            if raw_px_secret:
                proxies_out.append(
                    {
                        "id": px_id,
                        "raw": raw_px_secret,
                        "protocol": str(px.get("protocol") or "socks5h"),
                        "region_default": str(px.get("region_default") or "any"),
                        "created_at": float(px.get("created_at") or 0.0),
                    }
                )

        # 7. Non-secret system settings
        raw_settings = store.get_settings()
        safe_settings = {k: raw_settings[k] for k in SAFE_BACKUP_KEYS if k in raw_settings}
        # 8. Mailbox tags, tag associations, and site usage facts (never raw mailbox credentials!)
        mail_tags_out: list[dict[str, Any]] = []
        mail_account_tags_out: list[dict[str, Any]] = []
        mail_site_usages_out: list[dict[str, Any]] = []
        mail_tags_seeded = False
        with store._lock, store._connect() as conn:
            seeded_row = conn.execute("SELECT value FROM mail_meta WHERE key = 'tags_seeded_v1'").fetchone()
            mail_tags_seeded = bool(seeded_row and str(seeded_row["value"] or "") == "1")
            for r in conn.execute(
                "SELECT id, name_norm, name, color, sort_order, is_system, created_at, updated_at FROM mail_tags ORDER BY sort_order ASC, created_at ASC"
            ).fetchall():
                mail_tags_out.append(dict(r))
            for r in conn.execute(
                "SELECT email, tag_id, created_at FROM mail_account_tags ORDER BY email ASC, tag_id ASC"
            ).fetchall():
                mail_account_tags_out.append(dict(r))
            for r in conn.execute(
                """
                SELECT id, email, site_key, purpose, status, run_id, browser_id, lease_id, note, evidence, registered_at, created_at, updated_at
                FROM mail_site_usages
                ORDER BY created_at ASC, id ASC
                """
            ).fetchall():
                mail_site_usages_out.append(dict(r))
        now = time.time()

    payload = {
        "schema": "jinghong_backup_v1",
        "exported_at": now,
        "providers": providers_out,
        "vault_entries": vault_out,
        "documents": docs_out,
        "sources": sources_out,
        "browser_profiles": profiles_out,
        "proxies": proxies_out,
        "settings": safe_settings,
        "mail_tags": mail_tags_out,
        "mail_tags_seeded": mail_tags_seeded,
        "mail_account_tags": mail_account_tags_out,
        "mail_site_usages": mail_site_usages_out,
    }
    bundle = seal_backup_payload(payload, pw)

    # Round-trip recoverability verification before handing the backup bundle to the operator
    verified = unseal_backup_payload(bundle, pw)
    counts = {
        "providers": len(providers_out),
        "vault_entries": len(vault_out),
        "documents": len(docs_out),
        "sources": len(sources_out),
        "browser_profiles": len(profiles_out),
        "proxies": len(proxies_out),
    }
    for key, expected_len in counts.items():
        actual_list = verified.get(key)
        if not isinstance(actual_list, list) or len(actual_list) != expected_len:
            raise ValueError(f"备份包可恢复性自检失败（{key} 数量不一致）")

    store.log_audit("backup", "export", counts)
    return {
        "bundle": bundle,
        "exported_at": now,
        "counts": counts,
    }


def _unlink_sqlite_with_sidecars(db_file: Path) -> None:
    for candidate in (db_file, *(Path(f"{db_file}{suf}") for suf in _SQLITE_SIDECAR_SUFFIXES)):
        try:
            candidate.unlink(missing_ok=True)
        except OSError:
            pass


def _sqlite_copy_db(src_path: Path, dst_path: Path) -> None:
    """Copy a SQLite database file consistently (preserving tables, indexes, and triggers) with 0o600 mode."""
    dst_path.parent.mkdir(parents=True, exist_ok=True)
    _unlink_sqlite_with_sidecars(dst_path)
    fd = os.open(str(dst_path), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    os.close(fd)
    src_conn = sqlite3.connect(str(src_path), timeout=15.0, check_same_thread=False)
    dst_conn = sqlite3.connect(str(dst_path), timeout=15.0, check_same_thread=False)
    try:
        src_conn.execute("PRAGMA busy_timeout=15000;")
        dst_conn.execute("PRAGMA busy_timeout=15000;")
        try:
            src_jm = str((src_conn.execute("PRAGMA journal_mode;").fetchone() or [""])[0]).strip().lower()
            if src_jm == "wal":
                src_conn.execute("PRAGMA wal_checkpoint(PASSIVE);")
        except sqlite3.OperationalError:
            pass
        src_conn.backup(dst_conn)
        dst_conn.execute("PRAGMA journal_mode=DELETE;")
    finally:
        dst_conn.close()
        src_conn.close()
    os.chmod(dst_path, 0o600)


def _write_json_atomic_0600(target_path: Path, payload: dict[str, Any]) -> None:
    tmp_path = target_path.with_name(f".{target_path.name}.{uuid.uuid4().hex[:8]}.tmp")
    fd = os.open(str(tmp_path), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False, indent=2)
            f.flush()
            os.fsync(f.fileno())
        os.replace(str(tmp_path), str(target_path))
        os.chmod(target_path, 0o600)
    finally:
        tmp_path.unlink(missing_ok=True)


def _atomic_copy_file_0600(src_path: Path, dst_path: Path) -> None:
    """Atomically replace ``dst_path`` with a copy of ``src_path`` without ever truncating ``dst_path`` in place."""
    tmp_path = dst_path.with_name(f".{dst_path.name}.rollback_{uuid.uuid4().hex[:8]}.tmp")
    fd = os.open(str(tmp_path), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with open(src_path, "rb") as rf, os.fdopen(fd, "wb") as wf:
            shutil.copyfileobj(rf, wf)
            wf.flush()
            os.fsync(wf.fileno())
        os.replace(str(tmp_path), str(dst_path))
        os.chmod(dst_path, 0o600)
    finally:
        tmp_path.unlink(missing_ok=True)


def _atomic_replace_sqlite(src_db: Path, dst_db: Path, *, keep_src: bool = False) -> None:
    """Atomically switch ``dst_db`` to ``src_db`` (with online-backup fallback for single-file bind mounts)."""
    work_src = src_db
    if keep_src:
        work_src = dst_db.parent / f".{dst_db.name}.rollback_{uuid.uuid4().hex[:8]}.tmp"
        shutil.copy2(str(src_db), str(work_src))
        os.chmod(work_src, 0o600)
    try:
        try:
            os.replace(str(work_src), str(dst_db))
            os.chmod(dst_db, 0o600)
        except OSError as exc:
            if exc.errno not in (errno.EBUSY, errno.EXDEV):
                raise
            # Single-file Docker bind mount fallback: online page copy into dst_db
            s_conn = sqlite3.connect(str(work_src), timeout=15.0, check_same_thread=False)
            d_conn = sqlite3.connect(str(dst_db), timeout=15.0, check_same_thread=False)
            try:
                s_conn.execute("PRAGMA busy_timeout=15000;")
                d_conn.execute("PRAGMA busy_timeout=15000;")
                s_conn.backup(d_conn)
                d_conn.execute("PRAGMA journal_mode=DELETE;")
            finally:
                d_conn.close()
                s_conn.close()
            os.chmod(dst_db, 0o600)
        for suffix in _SQLITE_SIDECAR_SUFFIXES:
            sidecar = Path(f"{dst_db}{suffix}")
            try:
                sidecar.unlink(missing_ok=True)
            except OSError:
                pass
    finally:
        if work_src.exists() and (keep_src or work_src != dst_db):
            _unlink_sqlite_with_sidecars(work_src)


def _prune_old_snapshots(snap_dir: Path, *, keep: int = MAX_RESTORE_SNAPSHOTS) -> None:
    if not snap_dir.exists():
        return
    db_snaps = sorted(snap_dir.glob("pre_restore_*.db"), key=lambda p: p.stat().st_mtime, reverse=True)
    for stale_db in db_snaps[keep:]:
        stem = stale_db.name[: -len(".db")]
        _unlink_sqlite_with_sidecars(stale_db)
        try:
            (snap_dir / f"{stem}.secrets.json").unlink(missing_ok=True)
        except OSError:
            pass


def _replace_vault_placeholders(text: str, vault_map: dict[str, str]) -> tuple[str, bool]:
    """Rewrite ``{{vault:<id>}}``, ``{{vault:<id>.card_number}}``, and ``{{vault:<id>.cvv}}`` handles."""
    if not vault_map or "{{vault:" not in text:
        return text, False
    out = text
    changed = False
    for old_id, new_id in vault_map.items():
        for suffix in ("", ".card_number", ".cvv"):
            old_tok = f"{{{{vault:{old_id}{suffix}}}}}"
            if old_tok in out:
                out = out.replace(old_tok, f"{{{{vault:{new_id}{suffix}}}}}")
                changed = True
    return out, changed


def _remap_provider_ref(value: str, prov_map: dict[str, str]) -> str | None:
    if not value or not prov_map:
        return None
    direct = prov_map.get(value)
    if direct is not None:
        return direct
    if "::" in value:
        base_id, sep, model = value.partition("::")
        mapped_base = prov_map.get(base_id)
        if mapped_base is not None:
            return f"{mapped_base}{sep}{model}"
    return None


def _remap_structured_node(
    value: Any,
    *,
    doc_map: dict[str, str],
    vault_map: dict[str, str],
    src_map: dict[str, str],
    prov_map: dict[str, str],
    entity_union_map: dict[str, str],
    needles: tuple[str, ...],
    in_ref_or_evidence: bool = False,
    allow_bare_entity_id: bool = False,
) -> tuple[Any, bool]:
    """Safely remap structured reference IDs and ``{{vault:...}}`` tokens without mutating non-ID prose/enums."""
    if isinstance(value, str):
        if allow_bare_entity_id and value in entity_union_map:
            return entity_union_map[value], True
        return _replace_vault_placeholders(value, vault_map)

    if isinstance(value, list):
        changed_list = False
        out_list = []
        for item in value:
            next_item, item_changed = _remap_structured_node(
                item,
                doc_map=doc_map,
                vault_map=vault_map,
                src_map=src_map,
                prov_map=prov_map,
                entity_union_map=entity_union_map,
                needles=needles,
                in_ref_or_evidence=in_ref_or_evidence,
                allow_bare_entity_id=in_ref_or_evidence and isinstance(item, str),
            )
            out_list.append(next_item)
            if item_changed:
                changed_list = True
        return (out_list if changed_list else value), changed_list

    if isinstance(value, dict):
        changed_dict = False
        out_dict: dict[str, Any] = {}
        node_kind = str(value.get("kind") or "").strip().lower()
        is_tool_msg = str(value.get("role") or "").strip().lower() == "tool"

        for k, v in value.items():
            if isinstance(v, str):
                mapped: str | None = None
                if k == "doc_id":
                    mapped = doc_map.get(v)
                elif k in ("entry_id", "vault_id"):
                    mapped = vault_map.get(v)
                elif k == "source_id":
                    mapped = src_map.get(v)
                elif k == "provider_id":
                    mapped = _remap_provider_ref(v, prov_map)
                elif k == "target_id":
                    if node_kind == "document":
                        mapped = doc_map.get(v)
                    elif node_kind in ("vault", "credential"):
                        mapped = vault_map.get(v)
                    elif node_kind in ("source", "source_code"):
                        mapped = src_map.get(v)
                    elif in_ref_or_evidence:
                        mapped = entity_union_map.get(v)
                elif k == "id" and (in_ref_or_evidence or node_kind in ("document", "vault", "credential", "source", "source_code")):
                    if node_kind == "document":
                        mapped = doc_map.get(v)
                    elif node_kind in ("vault", "credential"):
                        mapped = vault_map.get(v)
                    elif node_kind in ("source", "source_code"):
                        mapped = src_map.get(v)
                    elif in_ref_or_evidence:
                        mapped = entity_union_map.get(v)

                if mapped is not None and mapped != v:
                    out_dict[k] = mapped
                    changed_dict = True
                    continue

                # Remap serialized JSON tool outputs (e.g. role=="tool" content or tool_end result JSON)
                if (
                    ((is_tool_msg and k == "content") or k in ("result", "result_preview"))
                    and needles
                    and v.lstrip().startswith(("{", "["))
                    and any(n in v for n in needles)
                ):
                    try:
                        parsed_inner = json.loads(v)
                    except Exception:
                        parsed_inner = None
                    if isinstance(parsed_inner, (dict, list)):
                        remapped_inner, inner_changed = _remap_structured_node(
                            parsed_inner,
                            doc_map=doc_map,
                            vault_map=vault_map,
                            src_map=src_map,
                            prov_map=prov_map,
                            entity_union_map=entity_union_map,
                            needles=needles,
                            in_ref_or_evidence=False,
                        )
                        if inner_changed:
                            out_dict[k] = json.dumps(remapped_inner, ensure_ascii=False)
                            changed_dict = True
                            continue

                next_str, str_changed = _replace_vault_placeholders(v, vault_map)
                out_dict[k] = next_str
                if str_changed:
                    changed_dict = True
            else:
                child_in_ref = in_ref_or_evidence or k in ("references", "evidence")
                next_v, v_changed = _remap_structured_node(
                    v,
                    doc_map=doc_map,
                    vault_map=vault_map,
                    src_map=src_map,
                    prov_map=prov_map,
                    entity_union_map=entity_union_map,
                    needles=needles,
                    in_ref_or_evidence=child_in_ref,
                )
                out_dict[k] = next_v
                if v_changed:
                    changed_dict = True
        return (out_dict if changed_dict else value), changed_dict

    return value, False


def _sync_associated_references_in_conn(
    store: HostStateStore,
    conn: sqlite3.Connection,
    *,
    id_map: dict[str, dict[str, str]],
    now: float,
) -> int:
    """Synchronize dangling cross-table references (``agent_runs``, ``approval_proposals``, ``source_executions``)
    when ``merge`` (or sanitized ``replace``) remapped an old ID that does not exist in post-restore tables.
    """
    live_tables = {
        "providers": "ai_providers",
        "vault_entries": "vault_entries",
        "documents": "research_documents",
        "sources": "source_scripts",
    }
    dangling_by_section: dict[str, dict[str, str]] = {}
    flat_dangling: dict[str, str] = {}
    for section, table in live_tables.items():
        sec_map = id_map.get(section) or {}
        remaps = {old: new for old, new in sec_map.items() if old and new and old != new}
        if not remaps:
            continue
        live_ids = {str(r["id"]) for r in conn.execute(f"SELECT id FROM {table}").fetchall()}
        sec_dangling = {old: new for old, new in remaps.items() if old not in live_ids and new in live_ids}
        if sec_dangling:
            dangling_by_section[section] = sec_dangling
            flat_dangling.update(sec_dangling)

    if not flat_dangling:
        return 0

    prov_dangling = dangling_by_section.get("providers") or {}
    vault_dangling = dangling_by_section.get("vault_entries") or {}
    doc_dangling = dangling_by_section.get("documents") or {}
    src_dangling = dangling_by_section.get("sources") or {}
    entity_union = {**src_dangling, **doc_dangling, **vault_dangling}
    needles = tuple(flat_dangling.keys())

    updated_rows = 0

    # 1. agent_runs (provider_id, messages_json references & {{vault:...}}, events_json references)
    run_rows = conn.execute("SELECT id, provider_id, updated_at, messages_json, events_json FROM agent_runs").fetchall()
    for r in run_rows:
        rid = str(r["id"])
        cur_prov = str(r["provider_id"] or "")
        next_prov = _remap_provider_ref(cur_prov, prov_dangling) or cur_prov
        raw_msgs = str(r["messages_json"] or "[]")
        raw_evs = str(r["events_json"] or "[]")
        msgs_changed = False
        evs_changed = False
        if needles and any(n in raw_msgs for n in needles):
            parsed_msgs = store._json_load(raw_msgs, [])
            if parsed_msgs:
                remapped_msgs, msgs_changed = _remap_structured_node(
                    parsed_msgs,
                    doc_map=doc_dangling,
                    vault_map=vault_dangling,
                    src_map=src_dangling,
                    prov_map=prov_dangling,
                    entity_union_map=entity_union,
                    needles=needles,
                )
                if msgs_changed:
                    raw_msgs = json.dumps(remapped_msgs, ensure_ascii=False)
        if needles and any(n in raw_evs for n in needles):
            parsed_evs = store._json_load(raw_evs, [])
            if parsed_evs:
                remapped_evs, evs_changed = _remap_structured_node(
                    parsed_evs,
                    doc_map=doc_dangling,
                    vault_map=vault_dangling,
                    src_map=src_dangling,
                    prov_map=prov_dangling,
                    entity_union_map=entity_union,
                    needles=needles,
                )
                if evs_changed:
                    raw_evs = json.dumps(remapped_evs, ensure_ascii=False)
        if next_prov != cur_prov or msgs_changed or evs_changed:
            bumped_ts = max(float(r["updated_at"] or 0.0) + 0.001, now)
            conn.execute(
                "UPDATE agent_runs SET provider_id = ?, messages_json = ?, events_json = ?, updated_at = ? WHERE id = ?",
                (next_prov, raw_msgs, raw_evs, bumped_ts, rid),
            )
            updated_rows += 1

    # 2. approval_proposals (kind-scoped target_id, payload.source_id, payload.evidence)
    prop_rows = conn.execute(
        "SELECT id, kind, title, site, summary, status, target_id, payload_json, secret_enc FROM approval_proposals"
    ).fetchall()
    for pr in prop_rows:
        pid = str(pr["id"])
        p_kind = str(pr["kind"] or "").strip()
        cur_target = str(pr["target_id"] or "")
        if p_kind == "document":
            next_target = doc_dangling.get(cur_target, cur_target)
        elif p_kind == "credential":
            next_target = vault_dangling.get(cur_target, cur_target)
        elif p_kind == "source_code":
            next_target = src_dangling.get(cur_target, cur_target)
        else:
            next_target = cur_target

        raw_payload = str(pr["payload_json"] or "{}")
        payload_changed = False
        if p_kind == "source_code" and src_dangling and any(n in raw_payload for n in src_dangling):
            p_obj = store._json_load(raw_payload, {})
            if isinstance(p_obj.get("source_id"), str) and p_obj["source_id"] in src_dangling:
                p_obj = dict(p_obj)
                p_obj["source_id"] = src_dangling[p_obj["source_id"]]
                raw_payload = json.dumps(p_obj, ensure_ascii=False, sort_keys=True)
                payload_changed = True
        elif p_kind == "document" and entity_union and any(n in raw_payload for n in entity_union):
            p_obj = store._json_load(raw_payload, {})
            if isinstance(p_obj.get("evidence"), list):
                next_ev, ev_changed = _remap_structured_node(
                    p_obj["evidence"],
                    doc_map=doc_dangling,
                    vault_map=vault_dangling,
                    src_map=src_dangling,
                    prov_map=prov_dangling,
                    entity_union_map=entity_union,
                    needles=needles,
                    in_ref_or_evidence=True,
                )
                if ev_changed:
                    p_obj = dict(p_obj)
                    p_obj["evidence"] = next_ev
                    raw_payload = json.dumps(p_obj, ensure_ascii=False, sort_keys=True)
                    payload_changed = True

        if next_target != cur_target or payload_changed:
            if payload_changed and str(pr["status"]) == "pending":
                next_hash = store._proposal_hash(
                    p_kind,
                    raw_payload,
                    str(pr["secret_enc"] or ""),
                    title=str(pr["title"] or ""),
                    site=str(pr["site"] or ""),
                    summary=str(pr["summary"] or ""),
                )
                conn.execute(
                    "UPDATE approval_proposals SET target_id = ?, payload_json = ?, content_hash = ? WHERE id = ?",
                    (next_target, raw_payload, next_hash, pid),
                )
            else:
                conn.execute(
                    "UPDATE approval_proposals SET target_id = ?, payload_json = ? WHERE id = ?",
                    (next_target, raw_payload, pid),
                )
            updated_rows += 1

    # 3. source_executions (source_id)
    for old_src_id, new_src_id in src_dangling.items():
        cur = conn.execute(
            "UPDATE source_executions SET source_id = ? WHERE source_id = ?",
            (new_src_id, old_src_id),
        )
        updated_rows += int(cur.rowcount or 0)

    return updated_rows


def _verify_staged_restore(
    conn: sqlite3.Connection,
    staged_secrets: dict[str, Any],
    *,
    expected_totals: dict[str, int],
    restored_ids: dict[str, list[str]],
) -> None:
    qc = conn.execute("PRAGMA quick_check").fetchone()
    if not qc or str(qc[0]).lower() != "ok":
        raise BackupRestoreError(f"恢复后临时数据库完整性校验失败：{qc[0] if qc else 'unknown'}")

    table_map = {
        "providers": "ai_providers",
        "vault_entries": "vault_entries",
        "documents": "research_documents",
        "sources": "source_scripts",
        "browser_profiles": "browser_profiles",
        "proxies": "proxy_entries",
    }
    for section, table in table_map.items():
        actual_count = int(conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0])
        if actual_count != expected_totals[section]:
            raise BackupRestoreError(
                f"恢复后数据行数校验不一致（{section}: 期望 {expected_totals[section]}，实际 {actual_count}）"
            )
        for rid in restored_ids[section]:
            exists = conn.execute(f"SELECT 1 FROM {table} WHERE id = ?", (rid,)).fetchone()
            if exists is None:
                raise BackupRestoreError(f"恢复后关键记录缺失（{section}: {rid}）")

    prov_sec = staged_secrets.get("providers")
    if not isinstance(prov_sec, dict):
        raise BackupRestoreError("恢复后供应商密钥字典结构异常")
    for pid in restored_ids["providers"]:
        if pid not in prov_sec:
            raise BackupRestoreError(f"恢复后供应商密钥缺失（{pid}）")

    px_sec = staged_secrets.get("proxies")
    if not isinstance(px_sec, dict):
        raise BackupRestoreError("恢复后代理池密钥字典结构异常")
    for px_id in restored_ids["proxies"]:
        if not px_sec.get(px_id):
            raise BackupRestoreError(f"恢复后代理密钥缺失（{px_id}）")


def _apply_safe_settings(staged_secrets: dict[str, Any], raw_settings: dict[str, Any]) -> None:
    cur = dict(staged_secrets.get("settings") or {})
    if "allow_direct_egress_fallback" in raw_settings:
        cur["allow_direct_egress_fallback"] = bool(raw_settings["allow_direct_egress_fallback"])
    if "default_proxy_region" in raw_settings:
        cur["default_proxy_region"] = str(raw_settings["default_proxy_region"] or "any").strip().lower()[:32] or "any"
    if "default_proxy_protocol" in raw_settings:
        proto = str(raw_settings["default_proxy_protocol"] or "socks5h").strip().lower()
        if proto not in SUPPORTED_PROXY_PROTOCOLS:
            raise ValueError(f"备份包中包含不支持的默认代理协议：{proto}")
        cur["default_proxy_protocol"] = proto
    if "proxy_rotation_strategy" in raw_settings:
        strat = str(raw_settings["proxy_rotation_strategy"] or "round_robin").strip().lower()
        if strat not in ("round_robin", "random", "sticky"):
            strat = "round_robin"
        cur["proxy_rotation_strategy"] = strat
    if "proxy_chain_mode" in raw_settings:
        cur["proxy_chain_mode"] = normalize_proxy_chain_mode(raw_settings["proxy_chain_mode"])
    if "proxy_chain_url" in raw_settings:
        cur["proxy_chain_url"] = normalize_proxy_chain_url(raw_settings["proxy_chain_url"])
    if "block_heavy_media_default" in raw_settings:
        cur["block_heavy_media_default"] = bool(raw_settings["block_heavy_media_default"])
    for pk in ("proxy_direct_downloads", "proxy_direct_static_cdns", "proxy_block_trackers"):
        if pk in raw_settings:
            pv = raw_settings[pk]
            if isinstance(pv, bool):
                cur[pk] = pv
            elif isinstance(pv, int) and pv in (0, 1):
                cur[pk] = bool(pv)
            else:
                raise ValueError(f"备份包设置项 {pk} 类型无效（需要布尔值）")
    if "proxy_direct_domains" in raw_settings:
        cur["proxy_direct_domains"] = normalize_proxy_direct_domains(raw_settings["proxy_direct_domains"])
    if any(
        k in raw_settings
        for k in ("default_max_steps_per_run", "default_max_tokens_per_run", "default_max_cost_usd_per_run")
    ):
        s_steps = _safe_int(
            raw_settings.get("default_max_steps_per_run", cur.get("default_max_steps_per_run", 0)),
            "settings.default_max_steps_per_run",
            0,
        )
        s_toks = _safe_int(
            raw_settings.get("default_max_tokens_per_run", cur.get("default_max_tokens_per_run", 0)),
            "settings.default_max_tokens_per_run",
            0,
        )
        s_cost = _safe_float(
            raw_settings.get("default_max_cost_usd_per_run", cur.get("default_max_cost_usd_per_run", 0.0)),
            "settings.default_max_cost_usd_per_run",
            0.0,
        )
        normalized_budget = normalize_budget_limits(max_steps=s_steps, max_tokens=s_toks, max_cost_usd=s_cost)
        cur["default_max_steps_per_run"] = normalized_budget.max_steps
        cur["default_max_tokens_per_run"] = normalized_budget.max_tokens
        cur["default_max_cost_usd_per_run"] = normalized_budget.max_cost_usd
    staged_secrets["settings"] = cur


def import_encrypted_backup(
    store: HostStateStore,
    *,
    bundle: str,
    password: str,
    mode: Literal["merge", "replace"] = "merge",
    evidence_center: Any | None = None,
) -> dict[str, Any]:
    """Verify, decrypt, and transactionally restore a ``jhbak1:`` backup bundle into ``store``."""
    if mode not in ("merge", "replace"):
        raise ValueError("恢复模式仅支持 merge（合并）或 replace（覆盖）")
    payload = unseal_backup_payload(bundle, password)

    for list_section in (
        "providers",
        "vault_entries",
        "documents",
        "sources",
        "browser_profiles",
        "proxies",
        "mail_tags",
        "mail_account_tags",
        "mail_site_usages",
    ):
        sec_val = payload.get(list_section)
        if sec_val is not None and not isinstance(sec_val, list):
            raise ValueError(f"备份包结构损坏：{list_section} 必须为数组")
    if payload.get("settings") is not None and not isinstance(payload.get("settings"), dict):
        raise ValueError("备份包结构损坏：settings 必须为对象")

    restored = {
        "providers": 0,
        "vault_entries": 0,
        "documents": 0,
        "sources": 0,
        "browser_profiles": 0,
        "proxies": 0,
    }
    skipped = {
        "providers": 0,
        "vault_entries": 0,
        "documents": 0,
        "sources": 0,
        "browser_profiles": 0,
        "proxies": 0,
    }
    id_map: dict[str, dict[str, str]] = {
        "providers": {},
        "vault_entries": {},
        "documents": {},
        "sources": {},
        "browser_profiles": {},
        "proxies": {},
    }
    restored_ids: dict[str, list[str]] = {k: [] for k in restored}
    conflicts: list[dict[str, Any]] = []

    with store._lock, contextlib.ExitStack() as restore:
        if not os.access(str(store.data_dir), os.W_OK | os.X_OK):
            raise BackupRestoreError("数据目录无写入权限，恢复已中止")
        if store.db_path.exists() and not os.access(str(store.db_path), os.W_OK):
            raise BackupRestoreError("数据库文件只读，恢复已中止")
        if store.secrets_path.exists() and not os.access(str(store.secrets_path), os.W_OK):
            raise BackupRestoreError("密钥存储文件只读，恢复已中止")

        try:
            restore.enter_context(store.suspend_connections_for_swap())
        except TimeoutError as exc:
            raise BackupRestoreError(str(exc)) from exc

        now = time.time()
        snap_dir = store.data_dir / "backup_snapshots"
        snap_id = f"pre_restore_{int(now * 1000)}_{mode}_{uuid.uuid4().hex[:6]}"
        snap_db_path = snap_dir / f"{snap_id}.db"
        snap_secrets_path = snap_dir / f"{snap_id}.secrets.json"
        stage_db_path = store.data_dir / f".host_state.restore_{uuid.uuid4().hex[:10]}.db"

        try:
            snap_dir.mkdir(parents=True, exist_ok=True)
            os.chmod(snap_dir, 0o700)
            orig_secrets = copy.deepcopy(store._read_secrets())
            _sqlite_copy_db(store.db_path, snap_db_path)
            _write_json_atomic_0600(snap_secrets_path, orig_secrets)
            _prune_old_snapshots(snap_dir, keep=MAX_RESTORE_SNAPSHOTS)

            _sqlite_copy_db(snap_db_path, stage_db_path)
            staged_secrets = copy.deepcopy(orig_secrets)
        except ValueError:
            raise
        except Exception as exc:
            _unlink_sqlite_with_sidecars(stage_db_path)
            raise BackupRestoreError(f"创建恢复前快照或临时数据库失败：{exc}") from exc

        try:
            stage_conn = sqlite3.connect(
                str(stage_db_path),
                timeout=15.0,
                isolation_level=None,
                check_same_thread=False,
            )
            stage_conn.row_factory = sqlite3.Row
            try:
                stage_conn.execute("PRAGMA busy_timeout=15000;")
                stage_conn.execute("PRAGMA foreign_keys=ON;")
                stage_conn.execute("PRAGMA temp_store=MEMORY;")
                stage_conn.execute("BEGIN IMMEDIATE")

                if mode == "replace":
                    staged_secrets["providers"] = {}
                    staged_secrets["proxies"] = {}
                    stage_conn.execute("DELETE FROM ai_providers")
                    stage_conn.execute("DELETE FROM vault_entries")
                    stage_conn.execute("DELETE FROM research_documents")
                    stage_conn.execute("DELETE FROM source_revisions")
                    stage_conn.execute("DELETE FROM source_scripts")
                    stage_conn.execute("DELETE FROM browser_profiles")
                    stage_conn.execute("DELETE FROM proxy_entries")
                    pre_counts = {k: 0 for k in restored}
                else:
                    pre_counts = {
                        "providers": int(stage_conn.execute("SELECT COUNT(*) FROM ai_providers").fetchone()[0]),
                        "vault_entries": int(stage_conn.execute("SELECT COUNT(*) FROM vault_entries").fetchone()[0]),
                        "documents": int(stage_conn.execute("SELECT COUNT(*) FROM research_documents").fetchone()[0]),
                        "sources": int(stage_conn.execute("SELECT COUNT(*) FROM source_scripts").fetchone()[0]),
                        "browser_profiles": int(stage_conn.execute("SELECT COUNT(*) FROM browser_profiles").fetchone()[0]),
                        "proxies": int(stage_conn.execute("SELECT COUNT(*) FROM proxy_entries").fetchone()[0]),
                    }

                # --- 1. Providers ---
                existing_provs_by_id: dict[str, str] = {}
                existing_provs_by_meta: dict[tuple[str, str, str, str], list[tuple[str, str]]] = {}
                has_default_prov = False
                has_utility_prov = False
                has_judge_prov = False
                for r in stage_conn.execute("SELECT * FROM ai_providers").fetchall():
                    epid = str(r["id"])
                    raw_ep_sec = staged_secrets.get("providers", {}).get(epid, "")
                    plain_ep_sec, _, bad_ep_sec = store._inspect_encrypted_field(raw_ep_sec)
                    if bad_ep_sec:
                        ehash = f"unreadable:{raw_ep_sec}"
                    else:
                        ekeys = parse_api_keys(plain_ep_sec)
                        ehdrs = store._json_load(r["extra_headers_json"], {})
                        r_keys = r.keys() if hasattr(r, "keys") else ()
                        e_effort = str(r["reasoning_effort"] or "") if "reasoning_effort" in r_keys else ""
                        e_efforts = (
                            normalize_reasoning_efforts(store._json_load(r["reasoning_efforts_json"], []))
                            if "reasoning_efforts_json" in r_keys
                            else []
                        )
                        ehash = _provider_content_hash(
                            name=str(r["name"] or ""),
                            protocol=str(r["protocol"] or ""),
                            base_url=str(r["base_url"] or ""),
                            model=str(r["model"] or ""),
                            api_keys=ekeys,
                            extra_headers=ehdrs,
                            proxy_url=str(r["proxy_url"] or ""),
                            max_tokens=int(r["max_tokens"] or 0),
                            context_window=int(r["context_window"] or 0),
                            input_price_per_1m=float(r["input_price_per_1m"] or 0.0),
                            output_price_per_1m=float(r["output_price_per_1m"] or 0.0),
                            is_vision=bool(r["is_vision"]),
                            reasoning_effort=e_effort,
                            reasoning_efforts=e_efforts,
                        )
                    existing_provs_by_id[epid] = ehash
                    meta_k = (
                        str(r["protocol"] or "").strip().lower(),
                        str(r["base_url"] or "").strip().rstrip("/").lower(),
                        str(r["model"] or "").strip().lower(),
                        str(r["name"] or "").strip().lower(),
                    )
                    existing_provs_by_meta.setdefault(meta_k, []).append((epid, ehash))
                    if r["is_default"]:
                        has_default_prov = True
                    if r["is_utility"]:
                        has_utility_prov = True
                    if r["is_judge"]:
                        has_judge_prov = True

                for p in payload.get("providers") or []:
                    if not isinstance(p, dict):
                        raise ValueError("备份包供应商记录格式无效")
                    p_name = str(p.get("name") or "").strip()
                    p_base = str(p.get("base_url") or "").strip().rstrip("/")
                    p_model = str(p.get("model") or "").strip()
                    p_proto = str(p.get("protocol") or "openai_chat").strip()
                    if not p_name or not p_base or not p_model:
                        raise ValueError("备份包供应商记录缺少必填字段（name / base_url / model）")
                    orig_pid, cand_pid = _sanitize_record_id(p.get("id"), "prov", hex_len=10)
                    raw_keys_in = p.get("api_keys")
                    if raw_keys_in is not None and not isinstance(raw_keys_in, (list, str)):
                        raise ValueError("备份包供应商 api_keys 格式无效")
                    keys = validate_provider_api_keys(parse_api_keys(raw_keys_in or []))
                    ehdrs = p.get("extra_headers") if isinstance(p.get("extra_headers"), dict) else {}
                    p_proxy = str(p.get("proxy_url") or "").strip()
                    req_max = _safe_int(p.get("max_tokens"), "provider.max_tokens", 0)
                    resolved_max = resolve_max_tokens({"max_tokens": req_max if req_max > 0 else DEFAULT_MAX_TOKENS})
                    clean_ctx = store._clean_nonneg_int(
                        _safe_int(p.get("context_window"), "provider.context_window", 0),
                        cap=10_000_000,
                    )
                    clean_in_p = store._clean_nonneg_float(
                        _safe_float(p.get("input_price_per_1m"), "provider.input_price_per_1m", 0.0),
                        cap=10_000.0,
                    )
                    clean_out_p = store._clean_nonneg_float(
                        _safe_float(p.get("output_price_per_1m"), "provider.output_price_per_1m", 0.0),
                        cap=10_000.0,
                    )
                    from .judge_client import is_judge_only_protocol

                    is_judge_only = is_judge_only_protocol(p_proto)
                    want_vision = False if is_judge_only else bool(p.get("is_vision"))
                    want_utility = False if is_judge_only else bool(p.get("is_utility"))
                    want_judge = bool(p.get("is_judge"))
                    want_default = False if is_judge_only else bool(p.get("is_default"))
                    p_efforts = normalize_reasoning_efforts(p.get("reasoning_efforts"))
                    p_effort = normalize_reasoning_effort_token(p.get("reasoning_effort"))
                    if p_effort and p_efforts and p_effort not in p_efforts:
                        p_effort = ""

                    phash = _provider_content_hash(
                        name=p_name,
                        protocol=p_proto,
                        base_url=p_base,
                        model=p_model,
                        api_keys=keys,
                        extra_headers=ehdrs,
                        proxy_url=p_proxy,
                        max_tokens=resolved_max,
                        context_window=clean_ctx,
                        input_price_per_1m=clean_in_p,
                        output_price_per_1m=clean_out_p,
                        is_vision=want_vision,
                        reasoning_effort=p_effort,
                        reasoning_efforts=p_efforts,
                    )
                    meta_k = (p_proto.lower(), p_base.lower(), p_model.lower(), p_name.lower())

                    def _sync_singleton_roles(existing_pid: str) -> None:
                        nonlocal has_default_prov, has_utility_prov, has_judge_prov
                        if want_default and not has_default_prov and not is_judge_only:
                            stage_conn.execute("UPDATE ai_providers SET is_default = 1 WHERE id = ?", (existing_pid,))
                            has_default_prov = True
                        if want_utility and not has_utility_prov and not is_judge_only:
                            stage_conn.execute("UPDATE ai_providers SET is_utility = 1 WHERE id = ?", (existing_pid,))
                            has_utility_prov = True
                        if want_judge and not has_judge_prov:
                            stage_conn.execute("UPDATE ai_providers SET is_judge = 1 WHERE id = ?", (existing_pid,))
                            has_judge_prov = True

                    target_pid = cand_pid
                    if cand_pid in existing_provs_by_id:
                        if existing_provs_by_id[cand_pid] == phash:
                            _sync_singleton_roles(cand_pid)
                            skipped["providers"] += 1
                            if orig_pid:
                                id_map["providers"][orig_pid] = cand_pid
                            continue
                        if mode == "merge" and meta_k in existing_provs_by_meta:
                            already_p = next((eid for eid, eh in existing_provs_by_meta[meta_k] if eh == phash), "")
                            if already_p:
                                _sync_singleton_roles(already_p)
                                skipped["providers"] += 1
                                if orig_pid:
                                    id_map["providers"][orig_pid] = already_p
                                continue
                        target_pid = f"prov_{uuid.uuid4().hex[:10]}"
                        while target_pid in existing_provs_by_id:
                            target_pid = f"prov_{uuid.uuid4().hex[:10]}"
                        conflicts.append(
                            {
                                "kind": "provider",
                                "reason": "id_content_diverged",
                                "original_id": orig_pid or cand_pid,
                                "existing_id": cand_pid,
                                "restored_id": target_pid,
                                "title": p_name,
                            }
                        )
                    elif mode == "merge" and meta_k in existing_provs_by_meta:
                        same_p = next((eid for eid, eh in existing_provs_by_meta[meta_k] if eh == phash), "")
                        if same_p:
                            _sync_singleton_roles(same_p)
                            skipped["providers"] += 1
                            if orig_pid:
                                id_map["providers"][orig_pid] = same_p
                            continue
                        first_ex_pid = existing_provs_by_meta[meta_k][0][0]
                        conflicts.append(
                            {
                                "kind": "provider",
                                "reason": "metadata_collision_preserved_both",
                                "original_id": orig_pid or target_pid,
                                "existing_id": first_ex_pid,
                                "restored_id": target_pid,
                                "title": p_name,
                            }
                        )

                    make_def = 1 if (want_default and not has_default_prov and not is_judge_only) else 0
                    if make_def:
                        has_default_prov = True
                    make_util = 1 if (want_utility and not has_utility_prov and not is_judge_only) else 0
                    if make_util:
                        has_utility_prov = True
                    make_judge = 1 if (want_judge and not has_judge_prov) else 0
                    if make_judge:
                        has_judge_prov = True
                    p_created = _safe_float(p.get("created_at"), "provider.created_at", now) or now
                    from .llm_key_pool import provider_key_id
                    from .state_providers import normalize_provider_key_meta, normalize_provider_models

                    p_primary_m, p_models_norm, p_mcfg_norm = normalize_provider_models(
                        p_model, p.get("models"), p.get("model_configs")
                    )
                    p_kmeta_norm = normalize_provider_key_meta(
                        p.get("key_meta"), valid_key_ids={provider_key_id(k) for k in keys if k}
                    )
                    p_vision_m = str(p.get("vision_model") or "").strip() if want_vision else ""
                    if p_vision_m and p_vision_m not in p_models_norm:
                        p_vision_m = ""
                    p_util_m = str(p.get("utility_model") or "").strip() if make_util else ""
                    if p_util_m and p_util_m not in p_models_norm:
                        p_util_m = ""
                    p_judge_m = str(p.get("judge_model") or "").strip() if make_judge else ""
                    if p_judge_m and p_judge_m not in p_models_norm:
                        p_judge_m = ""

                    staged_secrets.setdefault("providers", {})[target_pid] = (
                        store.encrypt_secret("\n".join(keys)) if keys else ""
                    )
                    stage_conn.execute(
                        """
                        INSERT INTO ai_providers (
                            id, name, protocol, base_url, model, models_json, model_configs_json, key_meta_json,
                            extra_headers_json, proxy_url, temperature, max_tokens, context_window,
                            input_price_per_1m, output_price_per_1m,
                            is_vision, vision_model, is_utility, utility_model, is_judge, judge_model,
                            is_default, reasoning_effort, reasoning_efforts_json, created_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0.0, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            target_pid,
                            p_name,
                            p_proto,
                            p_base,
                            p_primary_m,
                            json.dumps(p_models_norm, ensure_ascii=False),
                            json.dumps(p_mcfg_norm, ensure_ascii=False),
                            json.dumps(p_kmeta_norm, ensure_ascii=False),
                            json.dumps(ehdrs, ensure_ascii=False),
                            p_proxy,
                            resolved_max,
                            clean_ctx,
                            clean_in_p,
                            clean_out_p,
                            1 if want_vision else 0,
                            p_vision_m,
                            make_util,
                            p_util_m,
                            make_judge,
                            p_judge_m,
                            make_def,
                            p_effort,
                            json.dumps(p_efforts, ensure_ascii=False),
                            p_created,
                        ),
                    )
                    existing_provs_by_id[target_pid] = phash
                    existing_provs_by_meta.setdefault(meta_k, []).append((target_pid, phash))
                    if orig_pid:
                        id_map["providers"][orig_pid] = target_pid
                    restored_ids["providers"].append(target_pid)
                    restored["providers"] += 1

                if not has_default_prov and restored_ids["providers"]:
                    row_def = stage_conn.execute(
                        "SELECT id FROM ai_providers WHERE LOWER(protocol) != 'typesafe_systemone' "
                        "ORDER BY created_at ASC LIMIT 1"
                    ).fetchone()
                    if row_def is not None:
                        stage_conn.execute("UPDATE ai_providers SET is_default = 1 WHERE id = ?", (row_def["id"],))

                # --- 2. Proxies ---
                existing_px_by_id: dict[str, str] = {}
                existing_px_by_secret: dict[str, str] = {}
                for r in stage_conn.execute("SELECT id FROM proxy_entries").fetchall():
                    ex_px_id = str(r["id"])
                    ex_raw = str(staged_secrets.get("proxies", {}).get(ex_px_id, ""))
                    existing_px_by_id[ex_px_id] = ex_raw
                    if ex_raw:
                        existing_px_by_secret.setdefault(ex_raw, ex_px_id)

                for px in payload.get("proxies") or []:
                    if not isinstance(px, dict):
                        raise ValueError("备份包代理记录格式无效")
                    raw_text = str(px.get("raw") or "").strip()
                    if not raw_text:
                        raise ValueError("备份包代理记录缺少 raw 配置")
                    def_proto = str(px.get("protocol") or "socks5h").strip().lower()
                    reg_def = str(px.get("region_default") or "any").strip() or "any"
                    px_created = _safe_float(px.get("created_at"), "proxy.created_at", now) or now
                    raw_lines = [ln.strip() for ln in raw_text.splitlines() if ln.strip() and not ln.strip().startswith("#")]
                    if not raw_lines:
                        raise ValueError("备份包代理记录不包含有效代理行")
                    orig_px_id, cand_px_id = _sanitize_record_id(px.get("id"), "px", hex_len=10)
                    for idx_ln, line in enumerate(raw_lines):
                        parsed_px = parse_proxy_pool_line(line, default_protocol=def_proto)
                        if not parsed_px:
                            raise ValueError(f"备份包中包含无法解析的代理行（第 {idx_ln + 1} 行）")
                        sec_val = str(parsed_px["secret"])
                        line_orig_id = orig_px_id if idx_ln == 0 else ""
                        line_cand_id = cand_px_id if idx_ln == 0 else f"px_{uuid.uuid4().hex[:10]}"

                        if sec_val in existing_px_by_secret:
                            ex_id = existing_px_by_secret[sec_val]
                            skipped["proxies"] += 1
                            if line_orig_id:
                                id_map["proxies"][line_orig_id] = ex_id
                            continue

                        target_px_id = line_cand_id
                        if target_px_id in existing_px_by_id:
                            prev_collision_id = target_px_id
                            target_px_id = f"px_{uuid.uuid4().hex[:10]}"
                            while target_px_id in existing_px_by_id:
                                target_px_id = f"px_{uuid.uuid4().hex[:10]}"
                            conflicts.append(
                                {
                                    "kind": "proxy",
                                    "reason": "id_content_diverged",
                                    "original_id": line_orig_id or prev_collision_id,
                                    "existing_id": prev_collision_id,
                                    "restored_id": target_px_id,
                                    "title": str(parsed_px["label"]),
                                }
                            )

                        staged_secrets.setdefault("proxies", {})[target_px_id] = sec_val
                        stage_conn.execute(
                            """
                            INSERT INTO proxy_entries (
                                id, kind, protocol, label, masked_value, region_default, status, created_at, last_used_at
                            ) VALUES (?, ?, ?, ?, ?, ?, 'unchecked', ?, 0)
                            """,
                            (
                                target_px_id,
                                parsed_px["kind"],
                                parsed_px["protocol"],
                                parsed_px["label"],
                                parsed_px["masked"],
                                reg_def,
                                px_created,
                            ),
                        )
                        existing_px_by_id[target_px_id] = sec_val
                        existing_px_by_secret[sec_val] = target_px_id
                        if line_orig_id:
                            id_map["proxies"][line_orig_id] = target_px_id
                        restored_ids["proxies"].append(target_px_id)
                        restored["proxies"] += 1

                # --- 3. Vault Entries ---
                existing_vault_by_id: dict[str, str] = {}
                existing_vault_by_meta: dict[tuple[str, str, str, str], list[tuple[str, str]]] = {}
                for r in stage_conn.execute(
                    "SELECT id, site, kind, label, account, secret_enc, note FROM vault_entries"
                ).fetchall():
                    ev_id = str(r["id"])
                    plain_v, _, bad_v = store._inspect_encrypted_field(r["secret_enc"])
                    v_hash = (
                        f"unreadable:{r['secret_enc']}"
                        if bad_v
                        else _vault_content_hash(
                            site=str(r["site"] or ""),
                            kind=str(r["kind"] or "account"),
                            label=str(r["label"] or ""),
                            account=str(r["account"] or ""),
                            canonical_secret=plain_v,
                            note=str(r["note"] or ""),
                        )
                    )
                    existing_vault_by_id[ev_id] = v_hash
                    v_meta = (
                        str(r["site"] or "").strip().lower(),
                        str(r["kind"] or "account").strip(),
                        str(r["label"] or "").strip().lower(),
                        str(r["account"] or "").strip().lower(),
                    )
                    existing_vault_by_meta.setdefault(v_meta, []).append((ev_id, v_hash))

                for v in payload.get("vault_entries") or []:
                    if not isinstance(v, dict):
                        raise ValueError("备份包保险库记录格式无效")
                    v_site = str(v.get("site") or "").strip()
                    v_kind = str(v.get("kind") or "account").strip() or "account"
                    v_account = str(v.get("account") or "").strip()
                    v_label = str(v.get("label") or v_account or ("Bank Card" if v_kind == "bank_card" else "Credential")).strip()
                    v_note = str(v.get("note") or "").strip()
                    v_status = str(v.get("status") or "active").strip() or "active"
                    v_src = str(v.get("source") or "backup").strip() or "backup"
                    if v_src not in store.VAULT_SOURCES:
                        v_src = "backup"
                    raw_sec_obj = v.get("secret")
                    if raw_sec_obj is not None and not isinstance(raw_sec_obj, str):
                        raise ValueError("备份包保险库 secret 字段必须为字符串")
                    raw_sec = str(raw_sec_obj or "")
                    card_num = str(v.get("card_number") or "")
                    card_exp = str(v.get("card_expiry") or "")
                    card_cvv = str(v.get("card_cvv") or "")
                    canon_sec = _canonicalize_vault_secret(
                        v_kind,
                        raw_secret=raw_sec,
                        card_number=card_num,
                        card_expiry=card_exp,
                        card_cvv=card_cvv,
                    )
                    v_hash = _vault_content_hash(
                        site=v_site,
                        kind=v_kind,
                        label=v_label,
                        account=v_account,
                        canonical_secret=canon_sec,
                        note=v_note,
                    )
                    orig_vid, cand_vid = _sanitize_record_id(v.get("id"), "vault")
                    v_meta = (v_site.lower(), v_kind, v_label.lower(), v_account.lower())

                    target_vid = cand_vid
                    if cand_vid in existing_vault_by_id:
                        if existing_vault_by_id[cand_vid] == v_hash:
                            skipped["vault_entries"] += 1
                            if orig_vid:
                                id_map["vault_entries"][orig_vid] = cand_vid
                            continue
                        if mode == "merge" and v_meta in existing_vault_by_meta:
                            already_v = next((eid for eid, eh in existing_vault_by_meta[v_meta] if eh == v_hash), "")
                            if already_v:
                                skipped["vault_entries"] += 1
                                if orig_vid:
                                    id_map["vault_entries"][orig_vid] = already_v
                                continue
                        target_vid = f"vault_{uuid.uuid4().hex[:12]}"
                        while target_vid in existing_vault_by_id:
                            target_vid = f"vault_{uuid.uuid4().hex[:12]}"
                        conflicts.append(
                            {
                                "kind": "vault_entry",
                                "reason": "id_content_diverged",
                                "original_id": orig_vid or cand_vid,
                                "existing_id": cand_vid,
                                "restored_id": target_vid,
                                "site": v_site,
                                "title": v_label,
                            }
                        )
                    elif mode == "merge" and v_meta in existing_vault_by_meta:
                        same_hash_match = next(
                            (eid for eid, eh in existing_vault_by_meta[v_meta] if eh == v_hash),
                            "",
                        )
                        if same_hash_match:
                            skipped["vault_entries"] += 1
                            if orig_vid:
                                id_map["vault_entries"][orig_vid] = same_hash_match
                            continue
                        first_existing_id = existing_vault_by_meta[v_meta][0][0]
                        conflicts.append(
                            {
                                "kind": "vault_entry",
                                "reason": "metadata_collision_preserved_both",
                                "original_id": orig_vid or target_vid,
                                "existing_id": first_existing_id,
                                "restored_id": target_vid,
                                "site": v_site,
                                "title": v_label,
                            }
                        )

                    v_created = _safe_float(v.get("created_at"), "vault.created_at", now) or now
                    v_updated = _safe_float(v.get("updated_at"), "vault.updated_at", v_created) or v_created
                    v_used = _safe_float(v.get("last_used_at"), "vault.last_used_at", 0.0)
                    inserted_vid, _, _ = store._insert_vault_entry_in_conn(
                        stage_conn,
                        entry_id=target_vid,
                        site=v_site,
                        kind=v_kind,
                        label=v_label,
                        account=v_account,
                        secret=canon_sec,
                        note=v_note,
                        status=v_status,
                        source=v_src,
                        now=now,
                        created_at=v_created,
                        updated_at=v_updated,
                        last_used_at=v_used,
                    )
                    existing_vault_by_id[inserted_vid] = v_hash
                    existing_vault_by_meta.setdefault(v_meta, []).append((inserted_vid, v_hash))
                    if orig_vid:
                        id_map["vault_entries"][orig_vid] = inserted_vid
                    restored_ids["vault_entries"].append(inserted_vid)
                    restored["vault_entries"] += 1

                # --- 4. Source Scripts + Revisions ---
                existing_src_by_id: dict[str, str] = {}
                existing_src_by_meta: dict[tuple[str, str, str], list[tuple[str, str]]] = {}
                existing_rev_ids: set[str] = {
                    str(r["id"]) for r in stage_conn.execute("SELECT id FROM source_revisions").fetchall()
                }
                for r in stage_conn.execute(
                    "SELECT id, site, title, filename, language, description, code, tags_json FROM source_scripts"
                ).fetchall():
                    es_id = str(r["id"])
                    es_tags = store._normalize_tags(store._json_load(r["tags_json"], []))
                    es_hash = _source_content_hash(
                        site=str(r["site"] or ""),
                        title=str(r["title"] or ""),
                        filename=str(r["filename"] or ""),
                        language=str(r["language"] or "python"),
                        description=str(r["description"] or ""),
                        code=str(r["code"] or ""),
                        tags=es_tags,
                    )
                    existing_src_by_id[es_id] = es_hash
                    s_meta = (
                        str(r["site"] or "").strip().lower(),
                        str(r["filename"] or "").strip().lower(),
                        str(r["title"] or "").strip().lower(),
                    )
                    existing_src_by_meta.setdefault(s_meta, []).append((es_id, es_hash))

                for s in payload.get("sources") or []:
                    if not isinstance(s, dict):
                        raise ValueError("备份包源码记录格式无效")
                    raw_s_site = str(s.get("site") or "").strip()
                    s_site = (normalize_document_site(raw_s_site) or raw_s_site[:120]) if raw_s_site else ""
                    s_title = str(s.get("title") or "").strip()
                    s_lang = infer_language_from_filename(str(s.get("filename") or ""), explicit=str(s.get("language") or ""))
                    s_fname = normalize_source_filename(str(s.get("filename") or ""), language=s_lang, title=s_title)
                    s_desc = str(s.get("description") or "").strip()
                    if s.get("code") is not None and not isinstance(s.get("code"), str):
                        raise ValueError("备份包源码 code 字段必须为字符串")
                    s_code = str(s.get("code") or "")
                    s_tags = store._normalize_tags(s.get("tags") if isinstance(s.get("tags"), list) else [])
                    s_hash = _source_content_hash(
                        site=s_site,
                        title=s_title,
                        filename=s_fname,
                        language=s_lang,
                        description=s_desc,
                        code=s_code,
                        tags=s_tags,
                    )
                    orig_sid, cand_sid = _sanitize_record_id(s.get("id"), "src")
                    s_meta = (s_site.lower(), s_fname.lower(), s_title.lower())

                    target_sid = cand_sid
                    if cand_sid in existing_src_by_id:
                        if existing_src_by_id[cand_sid] == s_hash:
                            skipped["sources"] += 1
                            if orig_sid:
                                id_map["sources"][orig_sid] = cand_sid
                            continue
                        if mode == "merge" and s_meta in existing_src_by_meta:
                            already_s = next((eid for eid, eh in existing_src_by_meta[s_meta] if eh == s_hash), "")
                            if already_s:
                                skipped["sources"] += 1
                                if orig_sid:
                                    id_map["sources"][orig_sid] = already_s
                                continue
                        target_sid = f"src_{uuid.uuid4().hex[:12]}"
                        while target_sid in existing_src_by_id:
                            target_sid = f"src_{uuid.uuid4().hex[:12]}"
                        conflicts.append(
                            {
                                "kind": "source",
                                "reason": "id_content_diverged",
                                "original_id": orig_sid or cand_sid,
                                "existing_id": cand_sid,
                                "restored_id": target_sid,
                                "site": s_site,
                                "title": s_title,
                                "filename": s_fname,
                            }
                        )
                    elif mode == "merge" and s_meta in existing_src_by_meta:
                        same_hash_src = next(
                            (eid for eid, eh in existing_src_by_meta[s_meta] if eh == s_hash),
                            "",
                        )
                        if same_hash_src:
                            skipped["sources"] += 1
                            if orig_sid:
                                id_map["sources"][orig_sid] = same_hash_src
                            continue
                        first_ex_sid = existing_src_by_meta[s_meta][0][0]
                        conflicts.append(
                            {
                                "kind": "source",
                                "reason": "metadata_collision_preserved_both",
                                "original_id": orig_sid or target_sid,
                                "existing_id": first_ex_sid,
                                "restored_id": target_sid,
                                "site": s_site,
                                "title": s_title,
                                "filename": s_fname,
                            }
                        )

                    s_created = _safe_float(s.get("created_at"), "source.created_at", now) or now
                    s_updated = _safe_float(s.get("updated_at"), "source.updated_at", s_created) or s_created
                    s_ver = max(1, _safe_int(s.get("version"), "source.version", 1))
                    s_sched_int = _safe_int(s.get("schedule_interval_min"), "source.schedule_interval_min", 0)
                    s_last_sched = _safe_float(s.get("last_scheduled_at"), "source.last_scheduled_at", 0.0)
                    s_next_run = _safe_float(s.get("next_run_at"), "source.next_run_at", 0.0)
                    s_last_run = _safe_float(s.get("last_run_at"), "source.last_run_at", 0.0)
                    if s.get("revisions") is not None and not isinstance(s.get("revisions"), list):
                        raise ValueError("备份包源码历史版本列表格式无效")
                    inserted_sid, _ = store._insert_source_script_in_conn(
                        stage_conn,
                        source_id=target_sid,
                        site=s_site,
                        title=s_title,
                        filename=s_fname,
                        language=s_lang,
                        description=s_desc,
                        code=s_code,
                        tags=s_tags,
                        default_use_proxy=bool(s.get("default_use_proxy", True)),
                        default_proxy_region=str(s.get("default_proxy_region") or "any"),
                        default_use_mail=bool(s.get("default_use_mail", True)),
                        default_mail_provider=str(s.get("default_mail_provider") or "any"),
                        default_mail_domain=str(s.get("default_mail_domain") or ""),
                        source_run_id=str(s.get("source_run_id") or ""),
                        version=s_ver,
                        schedule_enabled=bool(s.get("schedule_enabled", False)),
                        schedule_interval_min=s_sched_int,
                        schedule_params=s.get("schedule_params") if isinstance(s.get("schedule_params"), dict) else {},
                        last_scheduled_at=s_last_sched,
                        next_run_at=s_next_run,
                        last_run_at=s_last_run,
                        last_run_status=str(s.get("last_run_status") or ""),
                        now=now,
                        created_at=s_created,
                        updated_at=s_updated,
                    )

                    raw_revs = s.get("revisions") if isinstance(s.get("revisions"), list) else []
                    for rv in raw_revs[:25]:
                        if not isinstance(rv, dict):
                            raise ValueError("备份包源码历史版本格式无效")
                        if rv.get("code") is None:
                            continue
                        if not isinstance(rv.get("code"), str):
                            raise ValueError("备份包源码历史版本 code 必须为字符串")
                        _, cand_rvid = _sanitize_record_id(rv.get("id"), "srev")
                        if cand_rvid in existing_rev_ids:
                            cand_rvid = f"srev_{uuid.uuid4().hex[:12]}"
                            while cand_rvid in existing_rev_ids:
                                cand_rvid = f"srev_{uuid.uuid4().hex[:12]}"
                        rv_ver = max(1, _safe_int(rv.get("version"), "source_revision.version", 1))
                        rv_created = _safe_float(rv.get("created_at"), "source_revision.created_at", s_created) or s_created
                        stage_conn.execute(
                            """
                            INSERT INTO source_revisions (
                                id, source_id, version, title, filename, language,
                                description, code, tags_json, reason, created_at
                            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                            """,
                            (
                                cand_rvid,
                                inserted_sid,
                                rv_ver,
                                str(rv.get("title") or s_title)[:200],
                                str(rv.get("filename") or s_fname)[:120],
                                str(rv.get("language") or s_lang)[:32],
                                str(rv.get("description") or "")[:2000],
                                rv["code"],
                                json.dumps(rv.get("tags") if isinstance(rv.get("tags"), list) else [], ensure_ascii=False),
                                str(rv.get("reason") or "backup")[:120],
                                rv_created,
                            ),
                        )
                        existing_rev_ids.add(cand_rvid)

                    existing_src_by_id[inserted_sid] = s_hash
                    existing_src_by_meta.setdefault(s_meta, []).append((inserted_sid, s_hash))
                    if orig_sid:
                        id_map["sources"][orig_sid] = inserted_sid
                    restored_ids["sources"].append(inserted_sid)
                    restored["sources"] += 1

                # --- 5. Research Documents ---
                existing_doc_by_id: dict[str, str] = {}
                existing_doc_by_meta: dict[tuple[str, str], list[tuple[str, str]]] = {}
                for r in stage_conn.execute(
                    "SELECT id, site, title, summary, body_md, tags_json, confidence FROM research_documents"
                ).fetchall():
                    ed_id = str(r["id"])
                    ed_tags = [str(t).strip() for t in store._json_load(r["tags_json"], []) if str(t).strip()]
                    ed_hash = _document_content_hash(
                        site=str(r["site"] or ""),
                        title=str(r["title"] or ""),
                        summary=str(r["summary"] or ""),
                        body_md=str(r["body_md"] or ""),
                        tags=ed_tags,
                        confidence=str(r["confidence"] or "medium"),
                    )
                    existing_doc_by_id[ed_id] = ed_hash
                    d_meta = (
                        str(r["site"] or "").strip().lower(),
                        str(r["title"] or "").strip().lower(),
                    )
                    existing_doc_by_meta.setdefault(d_meta, []).append((ed_id, ed_hash))

                ev_vault_map = {o: n for o, n in id_map["vault_entries"].items() if o != n}
                ev_src_map = {o: n for o, n in id_map["sources"].items() if o != n}
                ev_union_pre = {**ev_src_map, **ev_vault_map}
                ev_needles_pre = tuple(ev_union_pre.keys())

                inserted_doc_evidence_ids: list[str] = []
                for d in payload.get("documents") or []:
                    if not isinstance(d, dict):
                        raise ValueError("备份包研究文档记录格式无效")
                    raw_d_site = str(d.get("site") or "").strip()
                    d_site = normalize_document_site(raw_d_site) if raw_d_site else ""
                    if not d_site:
                        raise ValueError(f"备份包研究文档站点无效：{raw_d_site or '<empty>'}")
                    d_title = str(d.get("title") or "").strip()
                    d_summary = str(d.get("summary") or "").strip()
                    if d.get("body_md") is not None and not isinstance(d.get("body_md"), str):
                        raise ValueError("备份包研究文档 body_md 必须为字符串")
                    d_body = str(d.get("body_md") or "")
                    d_tags = [str(t).strip() for t in (d.get("tags") if isinstance(d.get("tags"), list) else []) if str(t).strip()]
                    d_conf = str(d.get("confidence") or "medium").strip() or "medium"
                    d_hash = _document_content_hash(
                        site=d_site,
                        title=d_title,
                        summary=d_summary,
                        body_md=d_body,
                        tags=d_tags,
                        confidence=d_conf,
                    )
                    orig_did, cand_did = _sanitize_record_id(d.get("id"), "doc")
                    d_meta = (d_site.lower(), d_title.lower())

                    target_did = cand_did
                    if cand_did in existing_doc_by_id:
                        if existing_doc_by_id[cand_did] == d_hash:
                            skipped["documents"] += 1
                            if orig_did:
                                id_map["documents"][orig_did] = cand_did
                            continue
                        if mode == "merge" and d_meta in existing_doc_by_meta:
                            already_d = next((eid for eid, eh in existing_doc_by_meta[d_meta] if eh == d_hash), "")
                            if already_d:
                                skipped["documents"] += 1
                                if orig_did:
                                    id_map["documents"][orig_did] = already_d
                                continue
                        target_did = f"doc_{uuid.uuid4().hex[:12]}"
                        while target_did in existing_doc_by_id:
                            target_did = f"doc_{uuid.uuid4().hex[:12]}"
                        conflicts.append(
                            {
                                "kind": "document",
                                "reason": "id_content_diverged",
                                "original_id": orig_did or cand_did,
                                "existing_id": cand_did,
                                "restored_id": target_did,
                                "site": d_site,
                                "title": d_title,
                            }
                        )
                    elif mode == "merge" and d_meta in existing_doc_by_meta:
                        same_hash_doc = next(
                            (eid for eid, eh in existing_doc_by_meta[d_meta] if eh == d_hash),
                            "",
                        )
                        if same_hash_doc:
                            skipped["documents"] += 1
                            if orig_did:
                                id_map["documents"][orig_did] = same_hash_doc
                            continue
                        first_ex_did = existing_doc_by_meta[d_meta][0][0]
                        conflicts.append(
                            {
                                "kind": "document",
                                "reason": "metadata_collision_preserved_both",
                                "original_id": orig_did or target_did,
                                "existing_id": first_ex_did,
                                "restored_id": target_did,
                                "site": d_site,
                                "title": d_title,
                            }
                        )

                    raw_ev = d.get("evidence") if isinstance(d.get("evidence"), list) else []
                    remapped_ev, _ = (
                        _remap_structured_node(
                            raw_ev,
                            doc_map={},
                            vault_map=ev_vault_map,
                            src_map=ev_src_map,
                            prov_map={},
                            entity_union_map=ev_union_pre,
                            needles=ev_needles_pre,
                            in_ref_or_evidence=True,
                        )
                        if raw_ev and ev_union_pre
                        else (raw_ev, False)
                    )
                    d_created = _safe_float(d.get("created_at"), "document.created_at", now) or now
                    d_updated = _safe_float(d.get("updated_at"), "document.updated_at", d_created) or d_created
                    d_ver = max(1, _safe_int(d.get("version"), "document.version", 1))
                    inserted_did, _ = store._insert_document_in_conn(
                        stage_conn,
                        doc_id=target_did,
                        site=d_site,
                        title=d_title,
                        summary=d_summary,
                        body_md=d_body,
                        tags=d_tags,
                        confidence=d_conf,
                        source_run_id=str(d.get("source_run_id") or ""),
                        evidence=remapped_ev,
                        version=d_ver,
                        now=now,
                        created_at=d_created,
                        updated_at=d_updated,
                    )
                    existing_doc_by_id[inserted_did] = d_hash
                    existing_doc_by_meta.setdefault(d_meta, []).append((inserted_did, d_hash))
                    if orig_did:
                        id_map["documents"][orig_did] = inserted_did
                    if raw_ev:
                        inserted_doc_evidence_ids.append(inserted_did)
                    restored_ids["documents"].append(inserted_did)
                    restored["documents"] += 1

                # Second-pass evidence remap if one imported document referenced another remapped document ID
                doc_only_remap = {o: n for o, n in id_map["documents"].items() if o != n}
                if doc_only_remap and inserted_doc_evidence_ids:
                    doc_needles = tuple(doc_only_remap.keys())
                    for did in inserted_doc_evidence_ids:
                        ev_row = stage_conn.execute(
                            "SELECT evidence_json FROM research_documents WHERE id = ?", (did,)
                        ).fetchone()
                        if ev_row:
                            ev_list = store._json_load(ev_row["evidence_json"], [])
                            next_ev, ev_changed = _remap_structured_node(
                                ev_list,
                                doc_map=doc_only_remap,
                                vault_map={},
                                src_map={},
                                prov_map={},
                                entity_union_map=doc_only_remap,
                                needles=doc_needles,
                                in_ref_or_evidence=True,
                            )
                            if ev_changed:
                                stage_conn.execute(
                                    "UPDATE research_documents SET evidence_json = ? WHERE id = ?",
                                    (json.dumps(next_ev, ensure_ascii=False), did),
                                )

                # --- 6. Browser Profiles ---
                existing_bp_by_id: dict[str, str] = {}
                existing_bp_by_meta: dict[tuple[str, str], list[tuple[str, str]]] = {}
                for r in stage_conn.execute("SELECT * FROM browser_profiles").fetchall():
                    ebp_id = str(r["id"])
                    plain_st, _, bad_st = store._inspect_encrypted_field(r["storage_state_enc"])
                    if bad_st:
                        bp_hash = f"unreadable:{r['storage_state_enc']}"
                    else:
                        parsed_st = store._json_load(plain_st, {"cookies": [], "origins": []}) if plain_st else {"cookies": [], "origins": []}
                        norm_st = _normalize_storage_state(parsed_st if isinstance(parsed_st, dict) else {})
                        raw_efp = str(r["fingerprint_json"] or "{}") if "fingerprint_json" in r.keys() else "{}"
                        parsed_efp = store._json_load(raw_efp, {})
                        bp_hash = _profile_content_hash(
                            name=str(r["name"] or ""),
                            site=str(r["site"] or ""),
                            proxy_region=str(r["proxy_region"] or "any"),
                            locale=str(r["locale"] or "en-US"),
                            timezone=str(r["timezone"] or "UTC"),
                            notes=str(r["notes"] or ""),
                            storage_state=norm_st,
                            fingerprint=parsed_efp if isinstance(parsed_efp, dict) else {},
                        )
                    existing_bp_by_id[ebp_id] = bp_hash
                    bp_meta = (str(r["site"] or "").strip().lower(), str(r["name"] or "").strip().lower())
                    existing_bp_by_meta.setdefault(bp_meta, []).append((ebp_id, bp_hash))

                for bp in payload.get("browser_profiles") or []:
                    if not isinstance(bp, dict):
                        raise ValueError("备份包浏览器环境档案记录格式无效")
                    bp_name = str(bp.get("name") or "").strip()[:120]
                    if not bp_name:
                        raise ValueError("备份包浏览器环境档案名称不能为空")
                    raw_bp_site = str(bp.get("site") or "").strip()
                    bp_site = (normalize_document_site(raw_bp_site) or raw_bp_site[:120]) if raw_bp_site else ""
                    bp_region = str(bp.get("proxy_region") or "any").strip().lower()[:32] or "any"
                    bp_locale = str(bp.get("locale") or "en-US").strip()[:32] or "en-US"
                    bp_tz = str(bp.get("timezone") or "UTC").strip()[:64] or "UTC"
                    bp_notes = str(bp.get("notes") or "").strip()[:1000]
                    bp_fp = bp.get("fingerprint") if isinstance(bp.get("fingerprint"), dict) else {}
                    norm_state = _normalize_storage_state(bp.get("storage_state"))
                    bp_hash = _profile_content_hash(
                        name=bp_name,
                        site=bp_site,
                        proxy_region=bp_region,
                        locale=bp_locale,
                        timezone=bp_tz,
                        notes=bp_notes,
                        storage_state=norm_state,
                        fingerprint=bp_fp,
                    )
                    orig_bpid, cand_bpid = _sanitize_record_id(bp.get("id"), "bprof")
                    bp_meta = (bp_site.lower(), bp_name.lower())

                    target_bpid = cand_bpid
                    if cand_bpid in existing_bp_by_id:
                        if existing_bp_by_id[cand_bpid] == bp_hash:
                            skipped["browser_profiles"] += 1
                            if orig_bpid:
                                id_map["browser_profiles"][orig_bpid] = cand_bpid
                            continue
                        if mode == "merge" and bp_meta in existing_bp_by_meta:
                            already_bp = next((eid for eid, eh in existing_bp_by_meta[bp_meta] if eh == bp_hash), "")
                            if already_bp:
                                skipped["browser_profiles"] += 1
                                if orig_bpid:
                                    id_map["browser_profiles"][orig_bpid] = already_bp
                                continue
                        target_bpid = f"bprof_{uuid.uuid4().hex[:12]}"
                        while target_bpid in existing_bp_by_id:
                            target_bpid = f"bprof_{uuid.uuid4().hex[:12]}"
                        conflicts.append(
                            {
                                "kind": "browser_profile",
                                "reason": "id_content_diverged",
                                "original_id": orig_bpid or cand_bpid,
                                "existing_id": cand_bpid,
                                "restored_id": target_bpid,
                                "site": bp_site,
                                "title": bp_name,
                            }
                        )
                    elif mode == "merge" and bp_meta in existing_bp_by_meta:
                        same_hash_bp = next(
                            (eid for eid, eh in existing_bp_by_meta[bp_meta] if eh == bp_hash),
                            "",
                        )
                        if same_hash_bp:
                            skipped["browser_profiles"] += 1
                            if orig_bpid:
                                id_map["browser_profiles"][orig_bpid] = same_hash_bp
                            continue
                        first_ex_bp = existing_bp_by_meta[bp_meta][0][0]
                        conflicts.append(
                            {
                                "kind": "browser_profile",
                                "reason": "metadata_collision_preserved_both",
                                "original_id": orig_bpid or target_bpid,
                                "existing_id": first_ex_bp,
                                "restored_id": target_bpid,
                                "site": bp_site,
                                "title": bp_name,
                            }
                        )

                    state_enc = store.encrypt_secret(json.dumps(norm_state, ensure_ascii=False))
                    bp_fp_json = json.dumps(bp_fp, ensure_ascii=False, sort_keys=True) if bp_fp else "{}"
                    bp_created = _safe_float(bp.get("created_at"), "browser_profile.created_at", now) or now
                    bp_updated = _safe_float(bp.get("updated_at"), "browser_profile.updated_at", bp_created) or bp_created
                    stage_conn.execute(
                        """
                        INSERT INTO browser_profiles (
                            id, name, site, proxy_region, locale, timezone, notes,
                            cookie_count, origin_count, storage_state_enc, fingerprint_json, created_at, updated_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            target_bpid,
                            bp_name,
                            bp_site,
                            bp_region,
                            bp_locale,
                            bp_tz,
                            bp_notes,
                            len(norm_state["cookies"]),
                            len(norm_state["origins"]),
                            state_enc,
                            bp_fp_json,
                            bp_created,
                            bp_updated,
                        ),
                    )
                    existing_bp_by_id[target_bpid] = bp_hash
                    existing_bp_by_meta.setdefault(bp_meta, []).append((target_bpid, bp_hash))
                    if orig_bpid:
                        id_map["browser_profiles"][orig_bpid] = target_bpid
                    restored_ids["browser_profiles"].append(target_bpid)
                    restored["browser_profiles"] += 1

                # --- 7. Settings ---
                saved_settings = payload.get("settings")
                if isinstance(saved_settings, dict) and saved_settings:
                    _apply_safe_settings(staged_secrets, saved_settings)

                # --- 7b. Mailbox Tags & Site Usages (backward-compatible: skip if legacy backup lacks keys) ---
                has_mail_tags_sec = isinstance(payload.get("mail_tags"), list)
                has_mail_links_sec = isinstance(payload.get("mail_account_tags"), list)
                has_mail_usages_sec = isinstance(payload.get("mail_site_usages"), list)
                if mode == "replace" and has_mail_tags_sec:
                    stage_conn.execute("DELETE FROM mail_account_tags")
                    stage_conn.execute("DELETE FROM mail_tags")
                    src_seeded = bool(payload.get("mail_tags_seeded"))
                    has_nonempty_tags = any(isinstance(t, dict) and str(t.get("name") or "").strip() for t in (payload.get("mail_tags") or []))
                    if src_seeded or has_nonempty_tags:
                        stage_conn.execute("INSERT OR REPLACE INTO mail_meta (key, value) VALUES ('tags_seeded_v1', '1')")
                    else:
                        stage_conn.execute("DELETE FROM mail_meta WHERE key = 'tags_seeded_v1'")
                if mode == "replace" and has_mail_usages_sec:
                    stage_conn.execute("DELETE FROM mail_site_usages")

                tag_id_map: dict[str, str] = {}
                if has_mail_tags_sec:
                    existing_tags_by_norm = {
                        str(r["name_norm"]): str(r["id"])
                        for r in stage_conn.execute("SELECT id, name_norm FROM mail_tags").fetchall()
                    }
                    existing_tag_ids = set(existing_tags_by_norm.values())
                    for t in payload.get("mail_tags") or []:
                        if not isinstance(t, dict):
                            continue
                        raw_tid = str(t.get("id") or "").strip()
                        _, clean_tid = _sanitize_record_id(raw_tid, "mtag", hex_len=10)
                        orig_tid = clean_tid if raw_tid else ""
                        try:
                            t_norm, t_name = normalize_tag_name(str(t.get("name") or ""))
                        except ValueError:
                            continue
                        if not t_name or not t_norm:
                            continue
                        if t_norm in existing_tags_by_norm:
                            if raw_tid:
                                tag_id_map[raw_tid] = existing_tags_by_norm[t_norm]
                            if orig_tid:
                                tag_id_map[orig_tid] = existing_tags_by_norm[t_norm]
                            continue
                        target_tid = orig_tid if (orig_tid and orig_tid not in existing_tag_ids) else f"mtag_{uuid.uuid4().hex[:10]}"
                        t_color = str(t.get("color") or "slate").strip().lower()
                        if t_color not in ("slate", "blue", "teal", "emerald", "amber", "orange", "rose", "violet"):
                            t_color = "slate"
                        stage_conn.execute(
                            """
                            INSERT INTO mail_tags (id, name_norm, name, color, sort_order, is_system, created_at, updated_at)
                            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                            """,
                            (
                                target_tid,
                                t_norm,
                                t_name[:40],
                                t_color,
                                _safe_int(t.get("sort_order"), "mail_tag.sort_order", 0),
                                1 if t.get("is_system") else 0,
                                _safe_float(t.get("created_at"), "mail_tag.created_at", now) or now,
                                _safe_float(t.get("updated_at"), "mail_tag.updated_at", now) or now,
                            ),
                        )
                        existing_tags_by_norm[t_norm] = target_tid
                        existing_tag_ids.add(target_tid)
                        if raw_tid:
                            tag_id_map[raw_tid] = target_tid
                        if orig_tid:
                            tag_id_map[orig_tid] = target_tid

                if has_mail_links_sec:
                    valid_tag_ids = {
                        str(r["id"]) for r in stage_conn.execute("SELECT id FROM mail_tags").fetchall()
                    }
                    for lnk in payload.get("mail_account_tags") or []:
                        if not isinstance(lnk, dict):
                            continue
                        em = str(lnk.get("email") or "").strip().lower()
                        raw_tid = str(lnk.get("tag_id") or "").strip()
                        mapped_tid = tag_id_map.get(raw_tid, raw_tid)
                        if not em or mapped_tid not in valid_tag_ids:
                            continue
                        stage_conn.execute(
                            "INSERT OR IGNORE INTO mail_account_tags (email, tag_id, created_at) VALUES (?, ?, ?)",
                            (em, mapped_tid, _safe_float(lnk.get("created_at"), "mail_account_tag.created_at", now) or now),
                        )

                if has_mail_usages_sec:
                    existing_usages_by_id: dict[str, dict[str, Any]] = {
                        str(r["id"]): dict(r)
                        for r in stage_conn.execute(
                            "SELECT id, email, site_key, purpose, status, note, evidence, registered_at, updated_at FROM mail_site_usages"
                        ).fetchall()
                    }
                    existing_usage_ids = set(existing_usages_by_id.keys())
                    normalized_usages: list[dict[str, Any]] = []
                    for u in payload.get("mail_site_usages") or []:
                        if not isinstance(u, dict):
                            continue
                        raw_uid = str(u.get("id") or "").strip()
                        _, clean_uid = _sanitize_record_id(raw_uid, "musg", hex_len=12)
                        orig_uid = clean_uid if raw_uid else ""
                        em = str(u.get("email") or "").strip().lower()
                        raw_sk = str(u.get("site_key") or "").strip()
                        sk = normalize_site_key(raw_sk)
                        purp = normalize_purpose(str(u.get("purpose") or "register"))
                        st = str(u.get("status") or "unknown").strip().lower()
                        u_note = str(u.get("note") or "")[:300]
                        u_ev = str(u.get("evidence") or "")[:500]
                        u_reg_at = (
                            _safe_float(u.get("registered_at"), "mail_site_usage.registered_at", None)
                            if u.get("registered_at") is not None
                            else None
                        )
                        u_cre_at = _safe_float(u.get("created_at"), "mail_site_usage.created_at", now) or now
                        u_upd_at = _safe_float(u.get("updated_at"), "mail_site_usage.updated_at", now) or now
                        if not em or not sk or st not in ("reserved", "registered", "unknown", "failed"):
                            continue
                        normalized_usages.append(
                            {
                                "orig_uid": orig_uid,
                                "em": em,
                                "sk": sk,
                                "purp": purp,
                                "st": st,
                                "note": u_note,
                                "ev": u_ev,
                                "reg_at": u_reg_at,
                                "cre_at": u_cre_at,
                                "upd_at": u_upd_at,
                                "run_id": str(u.get("run_id") or "") or None,
                                "browser_id": str(u.get("browser_id") or "") or None,
                                "lease_id": str(u.get("lease_id") or "") or None,
                            }
                        )

                    # Two-pass merge:
                    # Pass 1 applies all existing-ID UPDATEs first (e.g. `reserved -> failed`),
                    # freeing active unique slots BEFORE Pass 2 inserts new retry records (`registered`).
                    pending_inserts: list[dict[str, Any]] = []
                    for item in normalized_usages:
                        orig_uid = item["orig_uid"]
                        em = item["em"]
                        sk = item["sk"]
                        purp = item["purp"]
                        st = item["st"]
                        u_note = item["note"]
                        u_ev = item["ev"]
                        u_reg_at = item["reg_at"]
                        u_upd_at = item["upd_at"]
                        if mode == "merge" and orig_uid and orig_uid in existing_usages_by_id:
                            cur_u = existing_usages_by_id[orig_uid]
                            cur_em = str(cur_u["email"] or "").strip().lower()
                            cur_sk = str(cur_u["site_key"] or "").strip().lower()
                            cur_purp = str(cur_u["purpose"] or "register").strip().lower()
                            cur_st = str(cur_u["status"] or "unknown").strip().lower()
                            cur_note = str(cur_u.get("note") or "")
                            cur_ev = str(cur_u.get("evidence") or "")
                            cur_reg_at = float(cur_u["registered_at"]) if cur_u.get("registered_at") is not None else None
                            cur_upd_at = float(cur_u.get("updated_at") or 0.0)
                            if (cur_em, cur_sk, cur_purp) != (em, sk, purp):
                                conflicts.append(
                                    {
                                        "kind": "mail_site_usage",
                                        "reason": "id_content_diverged",
                                        "original_id": orig_uid,
                                        "existing_id": orig_uid,
                                        "restored_id": "",
                                        "site": sk,
                                        "title": f"{em} ({purp})",
                                    }
                                )
                                continue
                            if (cur_st, cur_note, cur_ev, cur_reg_at) == (st, u_note, u_ev, u_reg_at):
                                continue
                            # Monotonic state merge precedence:
                            # reserved -> {unknown, failed, registered}; unknown -> registered
                            safe_upgrade = (
                                (cur_st == "reserved" and st in ("unknown", "failed", "registered"))
                                or (cur_st == "unknown" and st == "registered")
                            )
                            if safe_upgrade:
                                next_note = u_note or cur_note
                                next_ev = u_ev or cur_ev
                                next_reg_at = u_reg_at if u_reg_at is not None else (cur_reg_at if cur_reg_at is not None else (now if st == "registered" else None))
                                next_upd_at = max(cur_upd_at, u_upd_at)
                                stage_conn.execute(
                                    """
                                    UPDATE mail_site_usages
                                    SET status = ?, note = ?, evidence = ?, registered_at = ?, updated_at = ?
                                    WHERE id = ?
                                    """,
                                    (st, next_note, next_ev, next_reg_at, next_upd_at, orig_uid),
                                )
                                existing_usages_by_id[orig_uid] = {
                                    **cur_u,
                                    "status": st,
                                    "note": next_note,
                                    "evidence": next_ev,
                                    "registered_at": next_reg_at,
                                    "updated_at": next_upd_at,
                                }
                                continue
                            if cur_st == st and u_upd_at > cur_upd_at:
                                next_note = u_note or cur_note
                                next_ev = u_ev or cur_ev
                                next_reg_at = u_reg_at if u_reg_at is not None else cur_reg_at
                                stage_conn.execute(
                                    """
                                    UPDATE mail_site_usages
                                    SET note = ?, evidence = ?, registered_at = ?, updated_at = ?
                                    WHERE id = ?
                                    """,
                                    (next_note, next_ev, next_reg_at, u_upd_at, orig_uid),
                                )
                                existing_usages_by_id[orig_uid] = {
                                    **cur_u,
                                    "note": next_note,
                                    "evidence": next_ev,
                                    "registered_at": next_reg_at,
                                    "updated_at": u_upd_at,
                                }
                                continue
                            # Contradictory or regressive state: keep existing record and explicitly surface conflict.
                            if cur_st != st or (u_note != cur_note and u_note) or (u_ev != cur_ev and u_ev):
                                conflicts.append(
                                    {
                                        "kind": "mail_site_usage",
                                        "reason": "state_conflict",
                                        "original_id": orig_uid,
                                        "existing_id": orig_uid,
                                        "restored_id": "",
                                        "site": sk,
                                        "title": f"{em} ({purp}: {cur_st} vs {st})",
                                    }
                                )
                            continue
                        pending_inserts.append(item)

                    for item in pending_inserts:
                        orig_uid = item["orig_uid"]
                        em = item["em"]
                        sk = item["sk"]
                        purp = item["purp"]
                        st = item["st"]
                        u_note = item["note"]
                        u_ev = item["ev"]
                        u_reg_at = item["reg_at"]
                        u_cre_at = item["cre_at"]
                        u_upd_at = item["upd_at"]
                        target_uid = orig_uid if (orig_uid and orig_uid not in existing_usage_ids) else f"musg_{uuid.uuid4().hex[:12]}"
                        try:
                            stage_conn.execute(
                                """
                                INSERT INTO mail_site_usages
                                    (id, email, site_key, purpose, status, run_id, browser_id, lease_id, note, evidence, registered_at, created_at, updated_at)
                                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                                """,
                                (
                                    target_uid,
                                    em,
                                    sk,
                                    purp,
                                    st,
                                    item["run_id"],
                                    item["browser_id"],
                                    item["lease_id"],
                                    u_note,
                                    u_ev,
                                    u_reg_at,
                                    u_cre_at,
                                    u_upd_at,
                                ),
                            )
                            existing_usage_ids.add(target_uid)
                            existing_usages_by_id[target_uid] = {
                                "id": target_uid,
                                "email": em,
                                "site_key": sk,
                                "purpose": purp,
                                "status": st,
                                "note": u_note,
                                "evidence": u_ev,
                                "registered_at": u_reg_at,
                                "updated_at": u_upd_at,
                            }
                        except sqlite3.IntegrityError as exc:
                            if mode == "replace":
                                raise ValueError(
                                    f"备份包中存在重复或冲突的邮箱站点占用记录：{em} @ {sk} ({purp})"
                                ) from exc
                            conflicts.append(
                                {
                                    "kind": "mail_site_usage",
                                    "reason": "active_usage_exists",
                                    "original_id": orig_uid,
                                    "existing_id": "",
                                    "restored_id": "",
                                    "site": sk,
                                    "title": f"{em} ({purp})",
                                }
                            )

                # --- 8. Synchronize Dangling Historical References, THEN Prune Orphan Executions ---
                updated_references = _sync_associated_references_in_conn(
                    store,
                    stage_conn,
                    id_map=id_map,
                    now=now,
                )
                if mode == "replace":
                    stage_conn.execute(
                        "DELETE FROM source_executions WHERE source_id NOT IN (SELECT id FROM source_scripts)"
                    )

                # --- 9. Audit Log & Full Post-Restore Verification ---
                store._insert_audit_in_conn(
                    stage_conn,
                    "backup",
                    "import",
                    {
                        "mode": mode,
                        "snapshot_id": snap_id,
                        "restored": restored,
                        "skipped": skipped,
                        "conflicts_count": len(conflicts),
                        "updated_references": updated_references,
                    },
                    ts=now,
                )
                expected_totals = {k: pre_counts[k] + restored[k] for k in restored}
                _verify_staged_restore(
                    stage_conn,
                    staged_secrets,
                    expected_totals=expected_totals,
                    restored_ids=restored_ids,
                )
                stage_conn.execute("COMMIT")
            except BaseException:
                if stage_conn.in_transaction:
                    try:
                        stage_conn.execute("ROLLBACK")
                    except Exception:
                        pass
                raise
            finally:
                stage_conn.close()

            os.chmod(stage_db_path, 0o600)

            # --- 10. Atomic Switch with Automatic Snapshot Rollback ---
            secrets_tmp_path = store.data_dir / f".secrets.restore_{uuid.uuid4().hex[:10]}.tmp"
            restore.callback(secrets_tmp_path.unlink, missing_ok=True)
            fd = os.open(str(secrets_tmp_path), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as sf:
                json.dump(staged_secrets, sf, ensure_ascii=False, indent=2)
                sf.flush()
                os.fsync(sf.fileno())

            ev_center = evidence_center if evidence_center is not None else getattr(store, "evidence_center", None)
            db_switched = False
            secrets_switched = False
            if hasattr(store, "reset_connections"):
                store.reset_connections()
            if ev_center is not None and hasattr(ev_center, "reset_connections"):
                ev_center.reset_connections()
            try:
                _atomic_replace_sqlite(stage_db_path, store.db_path)
                db_switched = True
                os.replace(str(secrets_tmp_path), str(store.secrets_path))
                secrets_switched = True
                os.chmod(store.secrets_path, 0o600)
                if hasattr(store, "_configure_sqlite_journal"):
                    try:
                        store._journal_mode = store._configure_sqlite_journal(store.db_path)
                    except Exception:
                        pass
                if hasattr(store, "reset_connections"):
                    store.reset_connections()
                if ev_center is not None and hasattr(ev_center, "reset_connections"):
                    ev_center.reset_connections()
                if hasattr(store, "bump_secrets_version"):
                    store.bump_secrets_version()
            except BaseException as switch_exc:
                rollback_errors: list[str] = []
                if hasattr(store, "reset_connections"):
                    store.reset_connections()
                if ev_center is not None and hasattr(ev_center, "reset_connections"):
                    ev_center.reset_connections()
                if db_switched:
                    try:
                        _atomic_replace_sqlite(snap_db_path, store.db_path, keep_src=True)
                        if hasattr(store, "_configure_sqlite_journal"):
                            store._journal_mode = store._configure_sqlite_journal(store.db_path)
                    except Exception as rb_db_exc:
                        rollback_errors.append(f"db: {rb_db_exc}")
                if secrets_switched or not store.secrets_path.exists():
                    try:
                        _atomic_copy_file_0600(snap_secrets_path, store.secrets_path)
                    except Exception as rb_sec_exc:
                        rollback_errors.append(f"secrets: {rb_sec_exc}")
                if hasattr(store, "reset_connections"):
                    store.reset_connections()
                if ev_center is not None and hasattr(ev_center, "reset_connections"):
                    ev_center.reset_connections()
                if hasattr(store, "bump_secrets_version"):
                    store.bump_secrets_version()
                if rollback_errors:
                    raise BackupRestoreError(
                        f"原子切换恢复数据失败，且自动回滚出现异常（快照 {snap_id}）：{switch_exc}；回滚错误：{'; '.join(rollback_errors)}"
                    ) from switch_exc
                raise BackupRestoreError(
                    f"原子切换恢复数据失败，已自动回滚至恢复前快照（{snap_id}）：{switch_exc}"
                ) from switch_exc
        except (ValueError, BackupRestoreError):
            raise
        except Exception as exc:
            raise BackupRestoreError(f"备份恢复写入失败，原数据保持完整未变更：{exc}") from exc
        finally:
            _unlink_sqlite_with_sidecars(stage_db_path)

    return {
        "ok": True,
        "mode": mode,
        "exported_at": payload.get("exported_at"),
        "snapshot_id": snap_id,
        "restored": restored,
        "skipped": skipped,
        "conflicts": conflicts,
        "id_map": id_map,
        "updated_references": updated_references,
    }
