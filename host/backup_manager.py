"""End-to-end password-encrypted backup export & cross-machine restore for Jinghong.

Format ``jhbak1:<base64(salt_16 ‖ nonce_16 ‖ ciphertext ‖ hmac_sha256_32)>``:
- Pure Python 3.12 stdlib (zero third-party C dependencies; CI & hot-update compatible).
- PBKDF2-HMAC-SHA256 (310,000 iterations, 64-byte split key: 32B enc + 32B MAC).
- Strict Encrypt-then-MAC verified in constant time *before* touching ``zlib`` decompression,
  plus bounded ``decompressobj().decompress(..., max_length=64 MiB)`` against zip bombs.
- Re-encrypts vault secrets, provider API keys, browser profiles, and proxy secrets using the
  backup password on export and the destination host's ``vault.key`` on import, so migrations
  across servers with different ``vault.key`` files work seamlessly.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import secrets
import time
import uuid
import zlib
from typing import Any, Literal

from .state_db import HostStateStore

BACKUP_PREFIX = "jhbak1:"
SALT_LEN = 16
NONCE_LEN = 16
TAG_LEN = 32
PBKDF2_ITERATIONS = 310_000
MAX_BUNDLE_BYTES = 32 * 1024 * 1024  # 32 MiB encoded
MAX_DECOMPRESSED_BYTES = 64 * 1024 * 1024  # 64 MiB uncompressed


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


def seal_backup_payload(payload: dict[str, Any], password: str) -> str:
    pw = _validate_password(password)
    raw_json = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    compressed = zlib.compress(raw_json, level=6)
    salt = secrets.token_bytes(SALT_LEN)
    nonce = secrets.token_bytes(NONCE_LEN)
    enc_key, mac_key = _derive_keys(pw, salt)
    ciphertext = _xor_keystream(enc_key, nonce, compressed)
    mac_input = b"jhbak1-auth|" + salt + nonce + ciphertext
    tag = hmac.new(mac_key, mac_input, hashlib.sha256).digest()
    return BACKUP_PREFIX + base64.b64encode(salt + nonce + ciphertext + tag).decode("ascii")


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
    except ValueError:
        raise
    except Exception as exc:
        raise ValueError("备份包解压失败") from exc

    try:
        parsed = json.loads(raw_json.decode("utf-8"))
    except Exception as exc:
        raise ValueError("备份包 JSON 结构损坏") from exc
    if not isinstance(parsed, dict) or parsed.get("schema") != "jinghong_backup_v1":
        raise ValueError("不受支持的备份包版本")
    return parsed


def export_encrypted_backup(store: HostStateStore, *, password: str) -> dict[str, Any]:
    """Export encrypted backup bundle covering providers, vault, docs, sources, browser profiles, proxies, and settings."""
    pw = _validate_password(password)

    # 1. Providers (with decrypted API keys)
    providers_out: list[dict[str, Any]] = []
    for p in store.list_providers():
        full_p = store.get_provider(str(p["id"]), include_secret=True)
        if full_p:
            providers_out.append(
                {
                    "id": full_p["id"],
                    "name": full_p["name"],
                    "protocol": full_p["protocol"],
                    "base_url": full_p["base_url"],
                    "model": full_p["model"],
                    "api_keys": list(full_p.get("api_keys") or []),
                    "extra_headers": dict(full_p.get("extra_headers") or {}),
                    "proxy_url": full_p.get("proxy_url") or "",
                    "max_tokens": int(full_p.get("max_tokens") or 0),
                    "context_window": int(full_p.get("context_window") or 0),
                    "input_price_per_1m": float(full_p.get("input_price_per_1m") or 0.0),
                    "output_price_per_1m": float(full_p.get("output_price_per_1m") or 0.0),
                    "is_default": bool(full_p.get("is_default")),
                    "is_vision": bool(full_p.get("is_vision")),
                    "is_utility": bool(full_p.get("is_utility")),
                }
            )

    # 2. Vault entries (decrypted via store.get_vault_entry(..., reveal=True) without mutating last_used_at)
    vault_out: list[dict[str, Any]] = []
    with store._lock, store._connect() as conn:
        v_rows = conn.execute(
            "SELECT id, site, kind, label, account, secret_enc, meta_json, note, status, source FROM vault_entries ORDER BY created_at ASC"
        ).fetchall()
    for r in v_rows:
        plain_sec, _, bad = store._inspect_encrypted_field(r["secret_enc"])
        if bad:
            continue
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
            }
        )

    # 3. Research documents
    docs_out: list[dict[str, Any]] = []
    for d_summary in store.list_documents():
        full_d = store.get_document(str(d_summary["id"]))
        if full_d:
            docs_out.append(full_d)

    # 4. Source scripts + revisions
    sources_out: list[dict[str, Any]] = []
    for s_summary in store.list_source_scripts():
        full_s = store.get_source_script(str(s_summary["id"]))
        if full_s:
            revs = [
                store.get_source_revision(full_s["id"], str(rv["id"]))
                for rv in store.list_source_revisions(full_s["id"], limit=10)
            ]
            sources_out.append({**full_s, "revisions": [rv for rv in revs if rv]})

    # 5. Browser profiles (with decrypted storage_state)
    profiles_out: list[dict[str, Any]] = []
    for bp in store.list_browser_profiles():
        try:
            full_bp = store.get_browser_profile(str(bp["id"]), include_state=True)
        except Exception:
            full_bp = None
        if full_bp:
            profiles_out.append(full_bp)

    # 6. Proxies (raw proxy lines)
    proxies_out: list[dict[str, Any]] = []
    for px in store.list_proxies():
        _, raw_px_secret = store.get_proxy_secret(str(px["id"]))
        if raw_px_secret:
            proxies_out.append(
                {
                    "raw": raw_px_secret,
                    "protocol": str(px.get("protocol") or "socks5h"),
                    "region_default": str(px.get("region_default") or "any"),
                }
            )

    # 7. Non-secret system settings
    raw_settings = store.get_settings()
    safe_settings = {
        k: raw_settings[k]
        for k in (
            "allow_direct_egress_fallback",
            "default_proxy_region",
            "default_proxy_protocol",
            "proxy_rotation_strategy",
            "block_heavy_media_default",
            "default_max_steps_per_run",
            "default_max_tokens_per_run",
            "default_max_cost_usd_per_run",
        )
        if k in raw_settings
    }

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
    }
    bundle = seal_backup_payload(payload, pw)
    counts = {
        "providers": len(providers_out),
        "vault_entries": len(vault_out),
        "documents": len(docs_out),
        "sources": len(sources_out),
        "browser_profiles": len(profiles_out),
        "proxies": len(proxies_out),
    }
    store.log_audit("backup", "export", counts)
    return {
        "bundle": bundle,
        "exported_at": now,
        "counts": counts,
    }


def import_encrypted_backup(
    store: HostStateStore,
    *,
    bundle: str,
    password: str,
    mode: Literal["merge", "replace"] = "merge",
) -> dict[str, Any]:
    """Verify, decrypt, and restore a ``jhbak1:`` backup bundle into ``store``."""
    if mode not in ("merge", "replace"):
        raise ValueError("恢复模式仅支持 merge（合并）或 replace（覆盖）")
    payload = unseal_backup_payload(bundle, password)

    restored = {
        "providers": 0,
        "vault_entries": 0,
        "documents": 0,
        "sources": 0,
        "browser_profiles": 0,
        "proxies": 0,
    }

    if mode == "replace":
        for p in store.list_providers():
            store.delete_provider(str(p["id"]))
        for v in store.list_vault_entries():
            store.delete_vault_entry(str(v["id"]))
        for d in store.list_documents():
            store.delete_document(str(d["id"]))
        for s in store.list_source_scripts():
            store.delete_source_script(str(s["id"]))
        for bp in store.list_browser_profiles():
            store.delete_browser_profile(str(bp["id"]))
        store.clear_proxies(only_failed=False)

    for p in payload.get("providers") or []:
        if not isinstance(p, dict) or not p.get("name") or not p.get("base_url") or not p.get("model"):
            continue
        pid = str(p.get("id") or "")
        if mode == "merge" and pid and store.get_provider(pid):
            continue
        keys = [str(k) for k in (p.get("api_keys") or []) if str(k).strip()]
        try:
            store.upsert_provider(
                provider_id=pid,
                name=str(p["name"]),
                protocol=str(p.get("protocol") or "openai_chat"),
                base_url=str(p["base_url"]),
                model=str(p["model"]),
                api_key=keys[0] if keys else "",
                api_keys=keys,
                extra_headers=p.get("extra_headers") if isinstance(p.get("extra_headers"), dict) else {},
                proxy_url=str(p.get("proxy_url") or ""),
                max_tokens=int(p.get("max_tokens") or 0),
                context_window=int(p.get("context_window") or 0),
                input_price_per_1m=float(p.get("input_price_per_1m") or 0.0),
                output_price_per_1m=float(p.get("output_price_per_1m") or 0.0),
                is_default=bool(p.get("is_default")),
                is_vision=bool(p.get("is_vision")),
                is_utility=bool(p.get("is_utility")),
            )
            restored["providers"] += 1
        except Exception:
            continue

    existing_vault_keys = {
        (str(v.get("site") or "").lower(), str(v.get("kind") or ""), str(v.get("label") or "").lower(), str(v.get("account") or "").lower())
        for v in store.list_vault_entries()
    }
    for v in payload.get("vault_entries") or []:
        if not isinstance(v, dict) or not v.get("site") or not v.get("secret"):
            continue
        dedupe_k = (
            str(v.get("site") or "").lower(),
            str(v.get("kind") or "account"),
            str(v.get("label") or "").lower(),
            str(v.get("account") or "").lower(),
        )
        if mode == "merge" and dedupe_k in existing_vault_keys:
            continue
        kind = str(v.get("kind") or "account")
        sec_raw = str(v.get("secret") or "")
        src_tag = str(v.get("source") or "backup")
        if src_tag not in store.VAULT_SOURCES:
            src_tag = "backup"
        try:
            if kind == "bank_card" and sec_raw.startswith("{"):
                card_obj = json.loads(sec_raw)
                store.create_vault_entry(
                    site=str(v["site"]),
                    kind="bank_card",
                    label=str(v.get("label") or "Bank Card"),
                    account=str(v.get("account") or ""),
                    card_number=str(card_obj.get("card_number") or ""),
                    card_expiry=str(card_obj.get("expiry") or ""),
                    card_cvv=str(card_obj.get("cvv") or ""),
                    note=str(v.get("note") or ""),
                    status=str(v.get("status") or "active"),
                    source=src_tag,
                )
            else:
                store.create_vault_entry(
                    site=str(v["site"]),
                    kind=kind,
                    label=str(v.get("label") or v.get("account") or "Credential"),
                    account=str(v.get("account") or ""),
                    secret=sec_raw,
                    note=str(v.get("note") or ""),
                    status=str(v.get("status") or "active"),
                    source=src_tag,
                )
            existing_vault_keys.add(dedupe_k)
            restored["vault_entries"] += 1
        except Exception:
            continue

    existing_doc_keys = {
        (str(d.get("site") or "").lower(), str(d.get("title") or "").lower())
        for d in store.list_documents()
    }
    for d in payload.get("documents") or []:
        if not isinstance(d, dict) or not d.get("title"):
            continue
        dk = (str(d.get("site") or "").lower(), str(d.get("title") or "").lower())
        if mode == "merge" and dk in existing_doc_keys:
            continue
        try:
            store.create_document(
                site=str(d.get("site") or ""),
                title=str(d["title"]),
                summary=str(d.get("summary") or d["title"]),
                body_md=str(d.get("body_md") or ""),
                tags=d.get("tags") if isinstance(d.get("tags"), list) else [],
                confidence=str(d.get("confidence") or "medium"),
            )
            existing_doc_keys.add(dk)
            restored["documents"] += 1
        except Exception:
            continue

    existing_src_keys = {
        (str(s.get("site") or "").lower(), str(s.get("filename") or "").lower(), str(s.get("title") or "").lower())
        for s in store.list_source_scripts()
    }
    for s in payload.get("sources") or []:
        if not isinstance(s, dict) or not s.get("title") or not s.get("code"):
            continue
        sk = (
            str(s.get("site") or "").lower(),
            str(s.get("filename") or "").lower(),
            str(s.get("title") or "").lower(),
        )
        if mode == "merge" and sk in existing_src_keys:
            continue
        try:
            created_s = store.create_source_script(
                site=str(s.get("site") or ""),
                title=str(s["title"]),
                filename=str(s.get("filename") or ""),
                language=str(s.get("language") or "python"),
                description=str(s.get("description") or ""),
                code=str(s["code"]),
                tags=s.get("tags") if isinstance(s.get("tags"), list) else [],
                default_use_proxy=bool(s.get("default_use_proxy", True)),
                default_proxy_region=str(s.get("default_proxy_region") or "any"),
                default_use_mail=bool(s.get("default_use_mail", True)),
                default_mail_provider=str(s.get("default_mail_provider") or "any"),
                default_mail_domain=str(s.get("default_mail_domain") or ""),
            )
            if s.get("schedule_enabled") or s.get("schedule_interval_min") or s.get("schedule_params"):
                store.update_source_script(
                    created_s["id"],
                    {
                        "schedule_enabled": bool(s.get("schedule_enabled")),
                        "schedule_interval_min": int(s.get("schedule_interval_min") or 0),
                        "schedule_params": s.get("schedule_params") if isinstance(s.get("schedule_params"), dict) else {},
                    },
                )
            restored_ver = max(1, int(s.get("version") or 1))
            raw_revs = s.get("revisions") if isinstance(s.get("revisions"), list) else []
            if restored_ver > 1 or raw_revs:
                with store._lock, store._connect() as conn:
                    if restored_ver > 1:
                        conn.execute(
                            "UPDATE source_scripts SET version = ? WHERE id = ?",
                            (restored_ver, created_s["id"]),
                        )
                    for rv in raw_revs[:20]:
                        if not isinstance(rv, dict) or rv.get("code") is None:
                            continue
                        rv_id = f"srev_{uuid.uuid4().hex[:12]}"
                        conn.execute(
                            """
                            INSERT INTO source_revisions (
                                id, source_id, version, title, filename, language,
                                description, code, tags_json, reason, created_at
                            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                            """,
                            (
                                rv_id,
                                created_s["id"],
                                max(1, int(rv.get("version") or 1)),
                                str(rv.get("title") or created_s["title"])[:200],
                                str(rv.get("filename") or created_s["filename"])[:120],
                                str(rv.get("language") or created_s["language"])[:32],
                                str(rv.get("description") or "")[:2000],
                                str(rv.get("code") or ""),
                                json.dumps(rv.get("tags") if isinstance(rv.get("tags"), list) else [], ensure_ascii=False),
                                str(rv.get("reason") or "backup")[:120],
                                float(rv.get("created_at") or time.time()),
                            ),
                        )
            existing_src_keys.add(sk)
            restored["sources"] += 1
        except Exception:
            continue

    existing_bp_ids = {str(bp.get("id") or "") for bp in store.list_browser_profiles()}
    for bp in payload.get("browser_profiles") or []:
        if not isinstance(bp, dict) or not bp.get("name"):
            continue
        bpid = str(bp.get("id") or "")
        if mode == "merge" and bpid and bpid in existing_bp_ids:
            continue
        try:
            store.upsert_browser_profile(
                profile_id=bpid,
                name=str(bp["name"]),
                site=str(bp.get("site") or ""),
                proxy_region=str(bp.get("proxy_region") or "any"),
                locale=str(bp.get("locale") or "en-US"),
                timezone=str(bp.get("timezone") or "America/New_York"),
                notes=str(bp.get("notes") or ""),
                storage_state=bp.get("storage_state") if isinstance(bp.get("storage_state"), dict) else {"cookies": [], "origins": []},
            )
            restored["browser_profiles"] += 1
        except Exception:
            continue

    for px in payload.get("proxies") or []:
        if not isinstance(px, dict) or not px.get("raw"):
            continue
        try:
            imp = store.add_proxy_entries_bulk(
                str(px["raw"]),
                region_default=str(px.get("region_default") or "any"),
                default_protocol=str(px.get("protocol") or "socks5h"),
            )
            restored["proxies"] += int(imp.get("added") or 0)
        except Exception:
            continue

    saved_settings = payload.get("settings")
    if isinstance(saved_settings, dict) and saved_settings:
        try:
            store.update_settings(saved_settings)
        except Exception:
            pass

    store.log_audit("backup", "import", {"mode": mode, "restored": restored})
    return {"ok": True, "mode": mode, "restored": restored, "exported_at": payload.get("exported_at")}
