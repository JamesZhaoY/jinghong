"""Provider, proxy, settings, notification, iCloud and temp-email persistence mixin."""

from __future__ import annotations

import ipaddress
import json
import math
import os
import re
import time
import urllib.parse
import uuid
from typing import Any
from .state_common import (
    DEFAULT_ICLOUD_PRIME_URL,
    MIN_REDACT_SECRET_LEN,
    VAULT_PREFIX,
    _EMAIL_BASIC_RE,
    mask_secret,
    normalize_icloud_prime_url,
    normalize_proxy_chain_mode,
    normalize_proxy_chain_url,
    parse_api_keys,
    parse_proxy_pool_line,
    validate_icloud_prime_token,
)
from .budget import normalize_budget_limits, resolve_context_window
from .cf_temp_email import (
    CfTempEmailError,
    DEFAULT_LOCAL_PART_LEN,
    extract_base_url_host,
    normalize_cf_email_base_url,
    normalize_domain_name,
)
from .document_parser import normalize_document_site
from .feishu_app import (
    DEFAULT_FEISHU_CALLBACK_MODE,
    DEFAULT_FEISHU_DOMAIN,
    DEFAULT_FEISHU_MODE,
    DEFAULT_FEISHU_RECEIVE_ID_TYPE,
    normalize_feishu_allowed_open_ids,
    normalize_feishu_callback_mode,
    normalize_feishu_domain,
    normalize_feishu_mode,
    normalize_feishu_receive_id_type,
    validate_feishu_app_id,
    validate_feishu_receive_id,
)
from .llm_gateway import normalize_reasoning_efforts
from .llm_key_pool import provider_key_id
from .notifications import (
    DEFAULT_NOTIFICATION_CHANNEL,
    DEFAULT_NOTIFICATION_EVENTS,
    SIGNING_CHANNELS,
    mask_webhook_url,
    normalize_channel,
    normalize_events,
    normalize_public_base_url,
    normalize_webhook_url,
    validate_telegram_chat_id,
    validate_telegram_token,
)
from .yescaptcha import DEFAULT_API_BASE as YESCAPTCHA_DEFAULT_API_BASE, normalize_api_base as normalize_yescaptcha_api_base

MAX_PROXY_DIRECT_DOMAINS = 64
PROVIDER_MODEL_SEP = "::"
MAX_PROVIDER_MODELS = 100
MAX_KEY_NOTE_CHARS = 80
MAX_KEY_BALANCE_NOTE_CHARS = 48


def split_provider_model_ref(provider_ref: str) -> tuple[str, str]:
    """Split a composite `provider_id::model_id` selection into `(provider_id, model_override)`."""
    raw = str(provider_ref or "").strip()
    if not raw:
        return "", ""
    if PROVIDER_MODEL_SEP in raw:
        pid, model = raw.split(PROVIDER_MODEL_SEP, 1)
        return pid.strip(), model.strip()
    return raw, ""


def normalize_provider_models(
    primary_model: str,
    models: Any = None,
    model_configs: Any = None,
) -> tuple[str, list[str], dict[str, dict[str, Any]]]:
    """Normalize a provider's enabled model list and per-model config map.

    Guarantees `primary_model` is included first (or promoted from `models[0]` when omitted),
    deduplicates up to `MAX_PROVIDER_MODELS`, and sanitizes per-model metadata.
    """
    clean_primary = str(primary_model or "").strip()
    ordered: list[str] = []
    seen: set[str] = set()

    def _push(raw_mid: Any) -> None:
        mid = str(raw_mid or "").strip()
        if not mid or mid in seen or len(ordered) >= MAX_PROVIDER_MODELS:
            return
        seen.add(mid)
        ordered.append(mid)

    if isinstance(models, (list, tuple)):
        for item in models:
            if isinstance(item, dict):
                _push(item.get("id") or item.get("model"))
            else:
                _push(item)

    if clean_primary:
        if clean_primary not in seen:
            ordered.insert(0, clean_primary)
            seen.add(clean_primary)
            if len(ordered) > MAX_PROVIDER_MODELS:
                ordered = ordered[:MAX_PROVIDER_MODELS]
                seen = set(ordered)
    elif ordered:
        clean_primary = ordered[0]

    raw_cfg = model_configs if isinstance(model_configs, dict) else {}
    clean_cfg: dict[str, dict[str, Any]] = {}
    for mid in ordered:
        entry = raw_cfg.get(mid)
        if not isinstance(entry, dict):
            continue
        item_cfg: dict[str, Any] = {}
        lbl = str(entry.get("label") or "").strip()[:160]
        if lbl and lbl != mid:
            item_cfg["label"] = lbl
        try:
            ctx = int(entry.get("context_window") or 0)
            if ctx > 0:
                item_cfg["context_window"] = min(ctx, 10_000_000)
        except (TypeError, ValueError):
            pass
        try:
            mot = int(entry.get("max_output_tokens") or entry.get("max_tokens") or 0)
            if mot > 0:
                item_cfg["max_output_tokens"] = min(mot, 1_000_000)
        except (TypeError, ValueError):
            pass
        try:
            efforts = normalize_reasoning_efforts(entry.get("reasoning_efforts") or [])
            if efforts:
                item_cfg["reasoning_efforts"] = efforts
        except (TypeError, ValueError):
            pass
        for price_key in ("input_price_per_1m", "output_price_per_1m"):
            try:
                pv = float(entry.get(price_key)) if entry.get(price_key) is not None else -1.0
                if math.isfinite(pv) and pv >= 0.0:
                    item_cfg[price_key] = min(round(pv, 6), 10_000.0)
            except (TypeError, ValueError):
                pass
        if entry.get("free") is True:
            item_cfg["free"] = True
        if item_cfg:
            clean_cfg[mid] = item_cfg
    return clean_primary, ordered, clean_cfg


def normalize_provider_key_meta(
    raw_meta: Any,
    *,
    valid_key_ids: set[str] | None = None,
) -> dict[str, dict[str, Any]]:
    """Sanitize non-secret per-key metadata keyed by deterministic `key_<hex>` IDs."""
    if not isinstance(raw_meta, dict):
        return {}
    out: dict[str, dict[str, Any]] = {}
    primary_seen = False
    for raw_kid, raw_entry in raw_meta.items():
        kid = str(raw_kid or "").strip()
        if not kid or not isinstance(raw_entry, dict):
            continue
        if valid_key_ids is not None and kid not in valid_key_ids:
            continue
        enabled = True if raw_entry.get("enabled") is None else bool(raw_entry.get("enabled"))
        is_primary = bool(raw_entry.get("is_primary", False)) and not primary_seen
        if is_primary:
            primary_seen = True
        note = str(raw_entry.get("note") or "").strip()[:MAX_KEY_NOTE_CHARS]
        bal = str(raw_entry.get("balance_note") or "").strip()[:MAX_KEY_BALANCE_NOTE_CHARS]
        allowed_raw = raw_entry.get("allowed_models")
        allowed_models: list[str] = []
        if isinstance(allowed_raw, (list, tuple)):
            seen_m: set[str] = set()
            for m in allowed_raw:
                ms = str(m or "").strip()
                if ms and ms not in seen_m:
                    seen_m.add(ms)
                    allowed_models.append(ms)
        try:
            max_conc = max(0, min(int(raw_entry.get("max_concurrency") or 0), 1000))
        except (TypeError, ValueError):
            max_conc = 0
        try:
            spend_lim = float(raw_entry.get("spend_limit") or 0.0)
            spend_lim = min(round(spend_lim, 4), 1_000_000.0) if (math.isfinite(spend_lim) and spend_lim > 0) else 0.0
        except (TypeError, ValueError):
            spend_lim = 0.0
        out[kid] = {
            "id": kid,
            "note": note,
            "enabled": enabled,
            "is_primary": is_primary,
            "allowed_models": allowed_models,
            "max_concurrency": max_conc,
            "balance_note": bal,
            "spend_limit": spend_lim,
        }
    return out


def build_provider_key_items(
    keys: list[str],
    key_meta: dict[str, dict[str, Any]],
    *,
    pool_statuses: dict[str, dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """Build non-secret visual key rows combining masked keys, stored metadata, and live pool statuses."""
    statuses = pool_statuses if isinstance(pool_statuses, dict) else {}
    items: list[dict[str, Any]] = []
    for idx, raw_k in enumerate(keys):
        kid = provider_key_id(raw_k)
        if not kid:
            continue
        meta = key_meta.get(kid) if isinstance(key_meta.get(kid), dict) else {}
        st = statuses.get(kid) if isinstance(statuses.get(kid), dict) else {}
        items.append(
            {
                "id": kid,
                "index": idx,
                "masked": mask_secret(raw_k),
                "note": str(meta.get("note") or ""),
                "enabled": True if meta.get("enabled") is None else bool(meta.get("enabled")),
                "is_primary": bool(meta.get("is_primary", False)),
                "allowed_models": list(meta.get("allowed_models") or []),
                "max_concurrency": int(meta.get("max_concurrency") or 0),
                "balance_note": str(meta.get("balance_note") or ""),
                "spend_limit": float(meta.get("spend_limit") or 0.0),
                "cooling_sec": int(st.get("cooling_sec") or 0),
                "is_hard_failed": bool(st.get("is_hard_failed", False)),
                "last_error": str(st.get("last_error") or ""),
                "success_count": int(st.get("success_count") or 0),
                "fail_count": int(st.get("fail_count") or 0),
                "in_flight": int(st.get("in_flight") or 0),
            }
        )
    return items
_PROXY_DIRECT_DOMAIN_RE = re.compile(
    r"^[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)+$"
)
_PROXY_DIRECT_BLOCKED_HOSTS = frozenset(
    {
        "localhost",
        "localhost.localdomain",
        "sandbox",
        "proxy-gateway",
        "workbench",
        "caddy",
        "redis",
        "postgres",
        "jinghong-sandbox",
        "jinghong-gateway",
        "jinghong-web",
        "autoworkbench-sandbox",
        "autoworkbench-gateway",
        "host.docker.internal",
        "gateway.docker.internal",
        "metadata.google.internal",
        "metadata",
    }
)
_PROXY_DIRECT_BLOCKED_SUFFIXES = (
    ".local",
    ".internal",
    ".localhost",
    ".lan",
    ".home.arpa",
    ".docker",
    ".svc",
    ".cluster.local",
)


def normalize_proxy_direct_domains(raw: Any) -> list[str]:
    """Validate and normalize user-configured direct-egress bypass domains.

    Accepts a list/tuple of strings or a comma/newline/semicolon-separated string,
    strips URL scheme/path/port and leading `*.` / `.`, validates public hostnames,
    rejects internal/localhost/Docker/IP hosts, deduplicates, and caps at 64 entries.
    """
    if raw is None:
        return []
    if isinstance(raw, str):
        tokens = [t.strip() for t in re.split(r"[\r\n,;\s]+", raw) if t.strip()]
    elif isinstance(raw, (list, tuple)):
        tokens = []
        for item in raw:
            if not isinstance(item, str):
                raise ValueError("proxy_direct_domains 列表项须为字符串")
            for part in re.split(r"[\r\n,;\s]+", item):
                cleaned = part.strip()
                if cleaned:
                    tokens.append(cleaned)
    else:
        raise ValueError("proxy_direct_domains 须为域名列表或逗号分隔文本")

    out: list[str] = []
    seen: set[str] = set()
    for token in tokens:
        if len(token) > 512 or any(ord(ch) < 32 for ch in token):
            raise ValueError(f"无效的直连域名：{token}")
        host = ""
        if "://" in token:
            try:
                parsed = urllib.parse.urlsplit(token)
            except ValueError as exc:
                raise ValueError(f"无效的直连域名 URL：{token}") from exc
            host = (parsed.hostname or "").strip()
        else:
            stripped = token
            if stripped.startswith("*."):
                stripped = stripped[2:]
            stripped = stripped.lstrip(".")
            stripped = stripped.split("/", 1)[0].split("?", 1)[0].split("#", 1)[0].strip()
            if "@" in stripped:
                stripped = stripped.rsplit("@", 1)[-1]
            if ":" in stripped and stripped.count(":") == 1:
                host_part, port_part = stripped.split(":", 1)
                if port_part.isdigit():
                    stripped = host_part
            host = stripped

        if host.startswith("*."):
            host = host[2:]
        host = host.strip().strip("[]").lower().rstrip(".")
        if host.startswith("."):
            host = host.lstrip(".")
        if not host:
            raise ValueError(f"无效的直连域名：{token}")

        try:
            ipaddress.ip_address(host)
        except ValueError:
            pass
        else:
            raise ValueError(f"直连域名仅支持公网域名，不支持 IP 地址：{host}")

        if host in _PROXY_DIRECT_BLOCKED_HOSTS or any(host.endswith(suf) for suf in _PROXY_DIRECT_BLOCKED_SUFFIXES):
            raise ValueError(f"禁止将本机或容器内网主机加入直连域名：{host}")

        if len(host) > 253 or not _PROXY_DIRECT_DOMAIN_RE.fullmatch(host):
            raise ValueError(f"无效的直连域名格式：{token}")
        if host.rsplit(".", 1)[-1].isdigit():
            raise ValueError(f"无效的直连域名顶级域：{host}")

        if host not in seen:
            seen.add(host)
            out.append(host)

    return out[:MAX_PROXY_DIRECT_DOMAINS]


class ProvidersMixin:
    def _hydrate_provider_row(
        self,
        row: Any,
        *,
        secrets_map: dict[str, Any],
        model_override: str = "",
        include_secret: bool = False,
        include_key_list: bool = False,
    ) -> dict[str, Any]:
        item = dict(row)
        item.pop("temperature", None)
        item["is_default"] = bool(item["is_default"])
        item["is_vision"] = bool(item.get("is_vision", 0))
        item["is_utility"] = bool(item.get("is_utility", 0))
        item["is_judge"] = bool(item.get("is_judge", 0))
        item["vision_model"] = str(item.get("vision_model") or "").strip()
        item["utility_model"] = str(item.get("utility_model") or "").strip()
        item["judge_model"] = str(item.get("judge_model") or "").strip()
        item["extra_headers"] = json.loads(item.pop("extra_headers_json", "{}") or "{}")
        try:
            base_efforts = normalize_reasoning_efforts(
                json.loads(item.pop("reasoning_efforts_json", "[]") or "[]")
            )
        except (TypeError, ValueError):
            base_efforts = []
        raw_models_val = item.pop("models_json", "[]")
        raw_mcfg_val = item.pop("model_configs_json", "{}")
        raw_kmeta_val = item.pop("key_meta_json", "{}")
        try:
            parsed_models = json.loads(raw_models_val or "[]")
        except (TypeError, ValueError):
            parsed_models = []
        try:
            parsed_mcfg = json.loads(raw_mcfg_val or "{}")
        except (TypeError, ValueError):
            parsed_mcfg = {}
        try:
            parsed_kmeta = json.loads(raw_kmeta_val or "{}")
        except (TypeError, ValueError):
            parsed_kmeta = {}

        primary_model, enabled_models, model_configs = normalize_provider_models(
            str(item.get("model") or ""),
            parsed_models,
            parsed_mcfg,
        )
        item["default_model"] = primary_model
        item["models"] = enabled_models
        item["model_configs"] = model_configs

        # Apply optional `provider_id::model_id` selection cleanly while preserving the shared provider `id`.
        eff_model = primary_model
        clean_override = str(model_override or "").strip()
        if clean_override and (clean_override == primary_model or clean_override in enabled_models):
            eff_model = clean_override
        item["model"] = eff_model
        item["selection_id"] = f"{item['id']}{PROVIDER_MODEL_SEP}{eff_model}" if clean_override else str(item["id"])

        per_mcfg = model_configs.get(eff_model) if isinstance(model_configs.get(eff_model), dict) else {}
        eff_explicit_ctx = int(per_mcfg.get("context_window") or 0) or (
            int(item.get("context_window") or 0) if eff_model == primary_model else 0
        )
        res_win, res_est = resolve_context_window(eff_model, eff_explicit_ctx)
        item["context_window"] = eff_explicit_ctx
        item["resolved_context_window"] = res_win
        item["context_window_estimated"] = res_est
        if int(per_mcfg.get("max_output_tokens") or 0) > 0:
            item["max_tokens"] = int(per_mcfg["max_output_tokens"])
        if per_mcfg.get("reasoning_efforts"):
            item["reasoning_efforts"] = list(per_mcfg["reasoning_efforts"])
        else:
            item["reasoning_efforts"] = base_efforts if eff_model == primary_model else []
        if "input_price_per_1m" in per_mcfg:
            item["input_price_per_1m"] = float(per_mcfg["input_price_per_1m"])
        if "output_price_per_1m" in per_mcfg:
            item["output_price_per_1m"] = float(per_mcfg["output_price_per_1m"])

        keys = self._decrypt_provider_keys(secrets_map.get(item["id"], ""))
        valid_kids = {provider_key_id(k) for k in keys if k}
        key_meta = normalize_provider_key_meta(parsed_kmeta, valid_key_ids=valid_kids)
        key_items = build_provider_key_items(keys, key_meta)
        enabled_key_count = sum(1 for ki in key_items if ki["enabled"])

        item["has_api_key"] = bool(keys)
        item["key_count"] = len(keys)
        item["enabled_key_count"] = enabled_key_count
        item["key_meta"] = key_meta
        item["key_items"] = key_items
        item["masked_api_keys"] = [mask_secret(k) for k in keys[:10]]
        item["masked_api_key"] = (
            f"{mask_secret(keys[0])} ({len(keys)} keys)"
            if len(keys) > 1
            else (mask_secret(keys[0]) if keys else "")
        )
        if include_secret:
            item["api_key"] = keys[0] if keys else ""
            item["api_keys"] = keys
        if include_key_list:
            item["_keys_internal"] = keys
        return item

    def set_default_provider(self, provider_id: str, *, model: str = "") -> bool:
        from .judge_client import is_judge_only_protocol

        base_pid, ref_model = split_provider_model_ref(provider_id)
        target_model = (model or ref_model).strip()
        with self._lock, self._connect() as conn:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                "SELECT protocol, model, context_window, models_json, model_configs_json FROM ai_providers WHERE id = ?",
                (base_pid,),
            ).fetchone()
            if row is None:
                return False
            if is_judge_only_protocol(row["protocol"]):
                raise ValueError("TypeSafe System One 仅支持作为判断模型，不能设为默认主模型。")
            conn.execute(
                "UPDATE ai_providers SET is_default = (id = ?) WHERE is_default = 1 OR id = ?",
                (base_pid, base_pid),
            )
            if target_model:
                try:
                    cur_models = json.loads(row["models_json"] or "[]")
                except (TypeError, ValueError):
                    cur_models = []
                try:
                    cur_mcfg = json.loads(row["model_configs_json"] or "{}")
                except (TypeError, ValueError):
                    cur_mcfg = {}
                cur_primary = str(row["model"] or "").strip()
                legacy_ctx = int(row["context_window"] or 0)
                if cur_primary and legacy_ctx > 0:
                    cur_primary_cfg = cur_mcfg.get(cur_primary)
                    if not isinstance(cur_primary_cfg, dict) or int(cur_primary_cfg.get("context_window") or 0) <= 0:
                        cur_mcfg.setdefault(cur_primary, {})["context_window"] = legacy_ctx
                merged_models = list(cur_models) if isinstance(cur_models, list) else []
                if cur_primary and cur_primary not in merged_models:
                    merged_models.insert(0, cur_primary)
                new_primary, norm_models, norm_mcfg = normalize_provider_models(
                    target_model, merged_models, cur_mcfg
                )
                next_primary_ctx = int((norm_mcfg.get(new_primary) or {}).get("context_window") or 0)
                conn.execute(
                    "UPDATE ai_providers SET model = ?, context_window = ?, models_json = ?, model_configs_json = ? WHERE id = ?",
                    (
                        new_primary,
                        next_primary_ctx,
                        json.dumps(norm_models, ensure_ascii=False),
                        json.dumps(norm_mcfg, ensure_ascii=False),
                        base_pid,
                    ),
                )
        self.log_audit("ai_provider", "set_default", {"provider_id": base_pid, "model": target_model})
        return True

    def _decrypt_provider_keys(self, raw_stored: Any) -> list[str]:
        plain_blob, _, _ = self._inspect_encrypted_field(raw_stored)
        return parse_api_keys(plain_blob)

    def _migrate_plaintext_provider_keys(self) -> int:
        """One-time migration: encrypt legacy plaintext `secrets['providers'][pid]` entries at rest."""
        migrated = 0
        with self._lock:
            sec = self._read_secrets()
            provs = sec.get("providers")
            if not isinstance(provs, dict):
                return 0
            changed = False
            for pid, raw in list(provs.items()):
                s = str(raw or "").strip()
                if not s or s.startswith(VAULT_PREFIX):
                    continue
                provs[pid] = self.encrypt_secret(s)
                migrated += 1
                changed = True
            if changed:
                self._write_secrets(sec)
        return migrated

    def get_provider_secret_pairs_checked(self) -> tuple[list[tuple[str, str]], bool, int]:
        """Return `(pairs, complete, failed_count)` for in-memory output/trace redaction."""
        def _load() -> tuple[list[tuple[str, str]], int]:
            provs = self._read_secrets(strict=True).get("providers", {})
            if not isinstance(provs, dict):
                return [], 1
            pairs: list[tuple[str, str]] = []
            seen: set[str] = set()
            failed = 0
            for pid, raw in provs.items():
                plain_blob, _has_val, unreadable = self._inspect_encrypted_field(raw)
                if unreadable:
                    failed += 1
                    continue
                for single_key in parse_api_keys(plain_blob):
                    if len(single_key) >= MIN_REDACT_SECRET_LEN and single_key not in seen:
                        seen.add(single_key)
                        pairs.append((f"provider:{pid}", single_key))
            return pairs, failed

        return self._get_cached_secret_pairs_checked("providers", _load)

    def get_provider_secret_pairs(self) -> list[tuple[str, str]]:
        """Return `(provider_id, api_key)` pairs solely for in-memory output/trace redaction."""
        pairs, _complete, _failed = self.get_provider_secret_pairs_checked()
        return pairs

    def update_provider_context_window(
        self, provider_id: str, context_window: int, *, model: str = "", only_if_unset: bool = True
    ) -> bool:
        clean_ctx = self._clean_nonneg_int(context_window, cap=10_000_000)
        if clean_ctx < 1024:
            return False
        base_pid, ref_model = split_provider_model_ref(provider_id)
        with self._lock, self._connect() as conn:
            row = conn.execute(
                "SELECT model, context_window, models_json, model_configs_json FROM ai_providers WHERE id = ?",
                (base_pid,),
            ).fetchone()
            if not row:
                return False
            cur_primary = str(row["model"] or "").strip()
            target_model = (model or ref_model or cur_primary).strip()
            if not target_model:
                return False
            try:
                cur_models = json.loads(row["models_json"] or "[]")
            except (TypeError, ValueError):
                cur_models = []
            try:
                cur_mcfg = json.loads(row["model_configs_json"] or "{}")
            except (TypeError, ValueError):
                cur_mcfg = {}
            if not isinstance(cur_mcfg, dict):
                cur_mcfg = {}
            existing_per_model = int((cur_mcfg.get(target_model) or {}).get("context_window") or 0)
            existing_eff = existing_per_model or (
                int(row["context_window"] or 0) if target_model == cur_primary else 0
            )
            if only_if_unset and existing_eff > 0:
                return False
            entry = dict(cur_mcfg.get(target_model) or {})
            entry["context_window"] = clean_ctx
            cur_mcfg[target_model] = entry
            merged_models = list(cur_models) if isinstance(cur_models, list) else []
            if target_model not in merged_models:
                merged_models.append(target_model)
            _, norm_models, norm_mcfg = normalize_provider_models(cur_primary, merged_models, cur_mcfg)
            next_primary_ctx = int((norm_mcfg.get(cur_primary) or {}).get("context_window") or 0)
            cur = conn.execute(
                "UPDATE ai_providers SET context_window = ?, models_json = ?, model_configs_json = ? WHERE id = ?",
                (
                    next_primary_ctx,
                    json.dumps(norm_models, ensure_ascii=False),
                    json.dumps(norm_mcfg, ensure_ascii=False),
                    base_pid,
                ),
            )
            return cur.rowcount > 0

    def count_providers(self) -> int:
        with self._lock, self._connect() as conn:
            row = conn.execute("SELECT COUNT(*) FROM ai_providers").fetchone()
            return int(row[0]) if row else 0

    def list_providers(self, *, include_key_list: bool = False) -> list[dict[str, Any]]:
        secrets_map = self._read_secrets().get("providers", {})
        with self._lock, self._connect() as conn:
            rows = conn.execute("SELECT * FROM ai_providers ORDER BY is_default DESC, created_at ASC").fetchall()
        return [
            self._hydrate_provider_row(r, secrets_map=secrets_map, include_key_list=include_key_list)
            for r in rows
        ]

    def get_provider(self, provider_id: str = "", *, include_secret: bool = False) -> dict[str, Any] | None:
        base_pid, model_override = split_provider_model_ref(provider_id)
        with self._lock, self._connect() as conn:
            if base_pid:
                row = conn.execute("SELECT * FROM ai_providers WHERE id = ?", (base_pid,)).fetchone()
            else:
                row = conn.execute(
                    "SELECT * FROM ai_providers WHERE LOWER(protocol) != 'typesafe_systemone' "
                    "ORDER BY is_default DESC, created_at ASC LIMIT 1"
                ).fetchone()
        if not row:
            return None
        secrets_map = self._read_secrets().get("providers", {})
        return self._hydrate_provider_row(
            row,
            secrets_map=secrets_map,
            model_override=model_override,
            include_secret=include_secret,
        )

    def get_vision_provider(self, *, include_secret: bool = True) -> dict[str, Any] | None:
        """Return the designated auxiliary vision provider, or None when the operator has not set one."""
        with self._lock, self._connect() as conn:
            row = conn.execute(
                "SELECT id, vision_model FROM ai_providers WHERE is_vision = 1 ORDER BY created_at ASC LIMIT 1"
            ).fetchone()
        if not row:
            return None
        vm = str(row["vision_model"] or "").strip()
        ref = f"{row['id']}{PROVIDER_MODEL_SEP}{vm}" if vm else str(row["id"])
        return self.get_provider(ref, include_secret=include_secret)

    def get_utility_provider(self, *, include_secret: bool = True) -> dict[str, Any] | None:
        """Return the designated lightweight utility provider (used for context compaction & summaries)."""
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                "SELECT id, utility_model FROM ai_providers WHERE is_utility = 1 ORDER BY created_at ASC"
            ).fetchall()
        for row in rows:
            um = str(row["utility_model"] or "").strip()
            ref = f"{row['id']}{PROVIDER_MODEL_SEP}{um}" if um else str(row["id"])
            prov = self.get_provider(ref, include_secret=include_secret)
            if prov and prov.get("has_api_key"):
                return prov
        return None

    def get_judge_provider(self, *, include_secret: bool = True) -> dict[str, Any] | None:
        """Return the designated decision/judge model provider (e.g. Jev / TypeSafe System One)."""
        with self._lock, self._connect() as conn:
            rows = conn.execute(
                "SELECT id, judge_model FROM ai_providers WHERE is_judge = 1 ORDER BY created_at ASC"
            ).fetchall()
        for row in rows:
            jm = str(row["judge_model"] or "").strip()
            ref = f"{row['id']}{PROVIDER_MODEL_SEP}{jm}" if jm else str(row["id"])
            prov = self.get_provider(ref, include_secret=include_secret)
            if prov and prov.get("has_api_key"):
                return prov
        return None

    def list_provider_keys(self, provider_id: str) -> tuple[list[dict[str, Any]], list[str]]:
        """Return `(non_secret_key_items, raw_keys)` for a single provider."""
        base_pid, _ = split_provider_model_ref(provider_id)
        with self._lock, self._connect() as conn:
            row = conn.execute("SELECT key_meta_json FROM ai_providers WHERE id = ?", (base_pid,)).fetchone()
        if not row:
            raise KeyError(f"供应商不存在：{base_pid}")
        keys = self._decrypt_provider_keys(self._read_secrets().get("providers", {}).get(base_pid, ""))
        try:
            raw_meta = json.loads(row["key_meta_json"] or "{}")
        except (TypeError, ValueError):
            raw_meta = {}
        key_meta = normalize_provider_key_meta(raw_meta, valid_key_ids={provider_key_id(k) for k in keys if k})
        return build_provider_key_items(keys, key_meta), keys

    def add_provider_keys(
        self,
        provider_id: str,
        *,
        entries: list[dict[str, Any]] | None = None,
        raw_keys: str = "",
    ) -> dict[str, Any]:
        """Append one or more API keys (with optional per-key metadata) to an existing provider."""
        from .state_common import validate_provider_api_keys

        base_pid, _ = split_provider_model_ref(provider_id)
        incoming: list[tuple[str, dict[str, Any]]] = []
        for item in entries or []:
            if not isinstance(item, dict):
                continue
            parsed = parse_api_keys(item.get("api_key") or "")
            for k in parsed:
                incoming.append((k, item))
        if raw_keys.strip():
            for k in parse_api_keys(raw_keys):
                incoming.append((k, {}))
        if not incoming:
            raise ValueError("请至少填写一个有效 API Key")
        validate_provider_api_keys([k for k, _ in incoming])

        with self._lock:
            with self._connect() as conn:
                row = conn.execute("SELECT key_meta_json FROM ai_providers WHERE id = ?", (base_pid,)).fetchone()
                if not row:
                    raise KeyError(f"供应商不存在：{base_pid}")
                try:
                    cur_meta = json.loads(row["key_meta_json"] or "{}")
                except (TypeError, ValueError):
                    cur_meta = {}
            secrets = self._read_secrets()
            existing_keys = self._decrypt_provider_keys(secrets.get("providers", {}).get(base_pid, ""))
            existing_set = set(existing_keys)
            merged_keys = list(existing_keys)
            added = 0
            skipped = 0
            next_meta = dict(cur_meta) if isinstance(cur_meta, dict) else {}
            for raw_k, meta_in in incoming:
                kid = provider_key_id(raw_k)
                if raw_k in existing_set:
                    skipped += 1
                    continue
                existing_set.add(raw_k)
                merged_keys.append(raw_k)
                added += 1
                if meta_in:
                    if meta_in.get("is_primary"):
                        for ex_m in next_meta.values():
                            if isinstance(ex_m, dict):
                                ex_m["is_primary"] = False
                    next_meta[kid] = {
                        "id": kid,
                        "note": str(meta_in.get("note") or "").strip()[:MAX_KEY_NOTE_CHARS],
                        "enabled": True if meta_in.get("enabled") is None else bool(meta_in.get("enabled")),
                        "is_primary": bool(meta_in.get("is_primary", False)),
                        "allowed_models": list(meta_in.get("allowed_models") or []),
                        "max_concurrency": int(meta_in.get("max_concurrency") or 0),
                        "balance_note": str(meta_in.get("balance_note") or "").strip()[:MAX_KEY_BALANCE_NOTE_CHARS],
                        "spend_limit": float(meta_in.get("spend_limit") or 0.0),
                    }
            validate_provider_api_keys(merged_keys)
            norm_meta = normalize_provider_key_meta(
                next_meta, valid_key_ids={provider_key_id(k) for k in merged_keys if k}
            )
            secrets.setdefault("providers", {})[base_pid] = self.encrypt_secret("\n".join(merged_keys))
            self._write_secrets(secrets)
            with self._connect() as conn:
                conn.execute(
                    "UPDATE ai_providers SET key_meta_json = ? WHERE id = ?",
                    (json.dumps(norm_meta, ensure_ascii=False), base_pid),
                )
        self.log_audit("ai_provider", "add_keys", {"provider_id": base_pid, "added": added, "skipped": skipped})
        return {
            "added": added,
            "skipped": skipped,
            "provider": self.get_provider(base_pid, include_secret=False),
        }

    def update_provider_key(self, provider_id: str, key_id: str, patch: dict[str, Any]) -> dict[str, Any]:
        """Update per-key metadata (note, enabled, is_primary, allowed_models, concurrency, balance, spend) or rotate key secret."""
        from .state_common import validate_provider_api_keys

        base_pid, _ = split_provider_model_ref(provider_id)
        target_kid = str(key_id or "").strip()
        with self._lock:
            with self._connect() as conn:
                row = conn.execute("SELECT key_meta_json FROM ai_providers WHERE id = ?", (base_pid,)).fetchone()
                if not row:
                    raise KeyError(f"供应商不存在：{base_pid}")
                try:
                    cur_meta = json.loads(row["key_meta_json"] or "{}")
                except (TypeError, ValueError):
                    cur_meta = {}
            secrets = self._read_secrets()
            keys = self._decrypt_provider_keys(secrets.get("providers", {}).get(base_pid, ""))
            idx = next((i for i, k in enumerate(keys) if provider_key_id(k) == target_kid), -1)
            if idx < 0:
                raise KeyError(f"密钥不存在：{target_kid}")

            next_meta = dict(cur_meta) if isinstance(cur_meta, dict) else {}
            cur_entry = dict(next_meta.get(target_kid) or {"id": target_kid, "enabled": True})
            active_kid = target_kid

            new_raw_key = str(patch.get("api_key") or "").strip()
            if new_raw_key:
                parsed_new = validate_provider_api_keys(parse_api_keys(new_raw_key))
                if len(parsed_new) != 1:
                    raise ValueError("单条编辑仅支持替换为 1 个 API Key")
                replacement = parsed_new[0]
                if replacement != keys[idx]:
                    if replacement in keys:
                        raise ValueError("该 API Key 已存在于当前供应商密钥池中")
                    keys[idx] = replacement
                    active_kid = provider_key_id(replacement)
                    next_meta.pop(target_kid, None)
                    cur_entry["id"] = active_kid
                    secrets.setdefault("providers", {})[base_pid] = self.encrypt_secret("\n".join(keys))
                    self._write_secrets(secrets)

            if "note" in patch and patch["note"] is not None:
                cur_entry["note"] = str(patch["note"]).strip()[:MAX_KEY_NOTE_CHARS]
            if "enabled" in patch and patch["enabled"] is not None:
                cur_entry["enabled"] = bool(patch["enabled"])
            if "is_primary" in patch and patch["is_primary"] is not None:
                want_primary = bool(patch["is_primary"])
                if want_primary:
                    for ex_k, ex_m in next_meta.items():
                        if isinstance(ex_m, dict):
                            ex_m["is_primary"] = False
                cur_entry["is_primary"] = want_primary
            if "allowed_models" in patch and patch["allowed_models"] is not None:
                cur_entry["allowed_models"] = [
                    str(m).strip() for m in (patch["allowed_models"] or []) if str(m).strip()
                ]
            if "max_concurrency" in patch and patch["max_concurrency"] is not None:
                cur_entry["max_concurrency"] = max(0, min(int(patch["max_concurrency"]), 1000))
            if "balance_note" in patch and patch["balance_note"] is not None:
                cur_entry["balance_note"] = str(patch["balance_note"]).strip()[:MAX_KEY_BALANCE_NOTE_CHARS]
            if "spend_limit" in patch and patch["spend_limit"] is not None:
                val = float(patch["spend_limit"])
                cur_entry["spend_limit"] = min(round(val, 4), 1_000_000.0) if (math.isfinite(val) and val > 0) else 0.0

            next_meta[active_kid] = cur_entry
            norm_meta = normalize_provider_key_meta(
                next_meta, valid_key_ids={provider_key_id(k) for k in keys if k}
            )
            with self._connect() as conn:
                conn.execute(
                    "UPDATE ai_providers SET key_meta_json = ? WHERE id = ?",
                    (json.dumps(norm_meta, ensure_ascii=False), base_pid),
                )
        self.log_audit("ai_provider", "update_key", {"provider_id": base_pid, "key_id": active_kid})
        return {
            "key_id": active_kid,
            "provider": self.get_provider(base_pid, include_secret=False),
        }

    def delete_provider_key(self, provider_id: str, key_id: str) -> dict[str, Any]:
        """Remove a single API key and its metadata from a provider."""
        base_pid, _ = split_provider_model_ref(provider_id)
        target_kid = str(key_id or "").strip()
        with self._lock:
            with self._connect() as conn:
                row = conn.execute("SELECT key_meta_json FROM ai_providers WHERE id = ?", (base_pid,)).fetchone()
                if not row:
                    raise KeyError(f"供应商不存在：{base_pid}")
                try:
                    cur_meta = json.loads(row["key_meta_json"] or "{}")
                except (TypeError, ValueError):
                    cur_meta = {}
            secrets = self._read_secrets()
            keys = self._decrypt_provider_keys(secrets.get("providers", {}).get(base_pid, ""))
            remaining = [k for k in keys if provider_key_id(k) != target_kid]
            if len(remaining) == len(keys):
                raise KeyError(f"密钥不存在：{target_kid}")
            next_meta = dict(cur_meta) if isinstance(cur_meta, dict) else {}
            next_meta.pop(target_kid, None)
            norm_meta = normalize_provider_key_meta(
                next_meta, valid_key_ids={provider_key_id(k) for k in remaining if k}
            )
            secrets.setdefault("providers", {})[base_pid] = (
                self.encrypt_secret("\n".join(remaining)) if remaining else ""
            )
            self._write_secrets(secrets)
            with self._connect() as conn:
                conn.execute(
                    "UPDATE ai_providers SET key_meta_json = ? WHERE id = ?",
                    (json.dumps(norm_meta, ensure_ascii=False), base_pid),
                )
        self.log_audit("ai_provider", "delete_key", {"provider_id": base_pid, "key_id": target_kid})
        return {
            "deleted": True,
            "key_id": target_kid,
            "provider": self.get_provider(base_pid, include_secret=False),
        }

    def get_provider_for_single_key(
        self, provider_id: str, key_id: str, *, model: str = ""
    ) -> dict[str, Any] | None:
        """Return a provider dict restricted strictly to one specific stored key for connectivity testing."""
        base_pid, ref_model = split_provider_model_ref(provider_id)
        eff_ref = f"{base_pid}{PROVIDER_MODEL_SEP}{(model or ref_model).strip()}" if (model or ref_model).strip() else base_pid
        prov = self.get_provider(eff_ref, include_secret=True)
        if not prov:
            return None
        target_kid = str(key_id or "").strip()
        matched_key = next((k for k in (prov.get("api_keys") or []) if provider_key_id(k) == target_kid), "")
        if not matched_key:
            raise KeyError(f"密钥不存在：{target_kid}")
        return {
            **prov,
            "api_key": matched_key,
            "api_keys": [matched_key],
            "key_meta": {},
        }

    def delete_provider(self, provider_id: str) -> bool:
        with self._lock:
            secrets = self._read_secrets()
            secrets["providers"].pop(provider_id, None)
            self._write_secrets(secrets)
            with self._connect() as conn:
                cur = conn.execute("DELETE FROM ai_providers WHERE id = ?", (provider_id,))
                deleted = cur.rowcount > 0
                if deleted:
                    rem = conn.execute(
                        "SELECT id FROM ai_providers WHERE LOWER(protocol) != 'typesafe_systemone' "
                        "ORDER BY created_at ASC LIMIT 1"
                    ).fetchone()
                    has_def = conn.execute(
                        "SELECT COUNT(*) FROM ai_providers WHERE is_default = 1 AND LOWER(protocol) != 'typesafe_systemone'"
                    ).fetchone()[0]
                    if rem and not has_def:
                        conn.execute("UPDATE ai_providers SET is_default = 1 WHERE id = ?", (rem["id"],))
                return deleted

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
        - Optional `# remark` suffix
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
                            re.sub(r"^([a-z0-9]+://).*@", r"\1***@", parsed["masked"]),
                            region_default or "any",
                            now,
                        ),
                    )
                    added += 1
            self._write_secrets(secrets)
        self.log_audit("proxy_pool", "import", {"added": added, "skipped": skipped, "default_protocol": default_protocol})
        return {"added": added, "skipped": skipped, "invalid_lines": invalid_lines[:20]}

    def count_proxies(self) -> int:
        with self._lock, self._connect() as conn:
            row = conn.execute("SELECT COUNT(*) FROM proxy_entries").fetchone()
            return int(row[0]) if row else 0

    def list_proxies(self) -> list[dict[str, Any]]:
        with self._lock, self._connect() as conn:
            rows = conn.execute("SELECT * FROM proxy_entries ORDER BY created_at DESC").fetchall()
        out = []
        for r in rows:
            d = dict(r)
            d["masked_value"] = re.sub(r"^([a-z0-9]+://).*@", r"\1***@", d.get("masked_value") or "")
            if not d.get("protocol"):
                d["protocol"] = "http"
            out.append(d)
        return out

    def get_proxy_secret(self, proxy_id: str) -> tuple[dict[str, Any] | None, str]:
        with self._lock, self._connect() as conn:
            row = conn.execute("SELECT * FROM proxy_entries WHERE id = ?", (proxy_id,)).fetchone()
        if not row:
            return None, ""
        secret = self._read_secrets().get("proxies", {}).get(proxy_id, "")
        return dict(row), secret

    def pick_usable_proxy(self, strategy: str = "", *, site: str = "") -> tuple[dict[str, Any] | None, str]:
        strat = (strategy or self.get_settings().get("proxy_rotation_strategy") or "round_robin").strip().lower()
        base_order = (
            "CASE WHEN proxy_entries.status='active' THEN 0 ELSE 1 END, RANDOM()"
            if strat == "random"
            else "proxy_entries.last_used_at ASC, CASE WHEN proxy_entries.status='active' THEN 0 ELSE 1 END, proxy_entries.created_at ASC"
        )
        raw_site = (site or "").strip()
        clean_site = (normalize_document_site(raw_site) or raw_site.lower()[:120]) if raw_site else ""
        if clean_site in ("通用", "general", "manual", "default"):
            clean_site = ""
        now = time.time()
        with self._lock, self._connect() as conn:
            if clean_site:
                row = conn.execute(
                    f"""
                    SELECT proxy_entries.*
                    FROM proxy_entries
                    LEFT JOIN site_resource_stats srs
                      ON srs.kind = 'proxy'
                     AND srs.resource_key = proxy_entries.id
                     AND LOWER(srs.site) = LOWER(?)
                    WHERE proxy_entries.status IN ('active', 'unchecked')
                    ORDER BY
                        CASE WHEN COALESCE(srs.cooldown_until, 0) > ? THEN 1 ELSE 0 END ASC,
                        COALESCE(srs.consecutive_fails, 0) ASC,
                        COALESCE(srs.ok_count, 0) DESC,
                        {base_order}
                    LIMIT 1
                    """,
                    (clean_site, now),
                ).fetchone()
            else:
                row = conn.execute(
                    f"""
                    SELECT * FROM proxy_entries
                    WHERE status IN ('active', 'unchecked')
                    ORDER BY {base_order}
                    LIMIT 1
                    """
                ).fetchone()
            if not row:
                return None, ""
            d = dict(row)
            conn.execute("UPDATE proxy_entries SET last_used_at = ? WHERE id = ?", (now, d["id"]))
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
                    last_exit_ip = CASE WHEN ? != '' OR ? = 'geo_unavailable' THEN ? ELSE last_exit_ip END,
                    last_country = CASE WHEN ? != '' OR ? = 'geo_unavailable' THEN ? ELSE last_country END,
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
                    last_error,
                    last_exit_ip,
                    last_country,
                    last_error,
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

    @staticmethod
    def _normalize_dedupe_exit_ip(raw_ip: Any) -> str:
        text = str(raw_ip or "").strip()
        if not text:
            return ""
        try:
            addr = ipaddress.ip_address(text)
        except ValueError:
            return ""
        if isinstance(addr, ipaddress.IPv6Address) and addr.ipv4_mapped is not None:
            addr = addr.ipv4_mapped
        if (
            not addr.is_global
            or addr.is_loopback
            or addr.is_private
            or addr.is_link_local
            or addr.is_multicast
            or addr.is_unspecified
            or addr.is_reserved
        ):
            return ""
        return addr.compressed

    def dedupe_proxies_by_exit_ip(
        self,
        *,
        protected_ids: set[str] | frozenset[str] | None = None,
        dry_run: bool = False,
    ) -> dict[str, Any]:
        """Atomically deduplicate tested static proxies sharing the same public `last_exit_ip`.

        - Validates and normalizes IPs (skipping private/loopback/link-local/invalid values).
        - Never deletes proxies listed in `protected_ids` (e.g. active gateway slot leases).
        """
        status_rank = {
            "active": 0,
            "ok": 1,
            "ready": 1,
            "unchecked": 2,
            "pending": 2,
            "error": 3,
            "failed": 3,
        }
        protected = {str(pid).strip() for pid in (protected_ids or ()) if str(pid or "").strip()}
        with self._lock, self._connect(immediate=not dry_run) as conn:
            rows = conn.execute(
                """
                SELECT id, kind, status, last_exit_ip, last_latency_ms, checked_at, created_at
                FROM proxy_entries
                WHERE TRIM(COALESCE(last_exit_ip, '')) != ''
                """
            ).fetchall()
            groups: dict[str, list[dict[str, Any]]] = {}
            for r in rows:
                norm_ip = self._normalize_dedupe_exit_ip(r["last_exit_ip"])
                if norm_ip:
                    groups.setdefault(norm_ip, []).append(dict(r))

            to_remove: list[str] = []
            skipped_protected = 0
            for entries in groups.values():
                if len(entries) <= 1:
                    continue

                def _rank(item: dict[str, Any]) -> tuple[int, int, float, float, float, str]:
                    pid = str(item.get("id") or "")
                    is_prot = 0 if pid in protected else 1
                    st = str(item.get("status") or "").strip().lower()
                    lat = item.get("last_latency_ms")
                    lat_val = (
                        float(lat)
                        if isinstance(lat, (int, float))
                        and not isinstance(lat, bool)
                        and math.isfinite(lat)
                        and lat > 0
                        else float("inf")
                    )
                    checked = float(item.get("checked_at") or 0.0)
                    created = float(item.get("created_at") or 0.0)
                    return (is_prot, status_rank.get(st, 3), lat_val, -checked, created, pid)

                entries.sort(key=_rank)
                for candidate in entries[1:]:
                    cid = str(candidate["id"])
                    if cid in protected:
                        skipped_protected += 1
                    else:
                        to_remove.append(cid)

            if to_remove and not dry_run:
                conn.executemany("DELETE FROM proxy_entries WHERE id = ?", [(pid,) for pid in to_remove])
                self._insert_audit_in_conn(
                    conn,
                    "proxy_pool",
                    "dedupe_exit_ip",
                    {
                        "removed": len(to_remove),
                        "unique_ips": len(groups),
                        "skipped_protected": skipped_protected,
                    },
                )
                secrets = self._read_secrets()
                for pid in to_remove:
                    secrets["proxies"].pop(pid, None)
                self._write_secrets(secrets)

            return {
                "removed": len(to_remove),
                "unique_ips": len(groups),
                "kept": len(groups) + skipped_protected,
                "skipped_protected": skipped_protected,
                "dry_run": bool(dry_run),
            }

    def _effective_stored_icloud_prime_url(self, sec: dict[str, Any]) -> str:
        raw_url = str((sec.get("settings") or {}).get("icloud_prime_url") or "").strip()
        if not raw_url:
            raw_url = str(os.environ.get("ICLOUD_PRIME_URL") or "").strip() or DEFAULT_ICLOUD_PRIME_URL
        try:
            return normalize_icloud_prime_url(raw_url)
        except ValueError:
            return DEFAULT_ICLOUD_PRIME_URL

    def _migrate_plaintext_icloud_prime_token(self) -> bool:
        """One-time migration: encrypt legacy plaintext `icloud_prime_token` and bind it to its stored URL."""
        with self._lock:
            sec = self._read_secrets()
            raw = str(sec.get("icloud_prime_token") or "").strip()
            if not raw:
                return False
            changed = False
            if not raw.startswith(VAULT_PREFIX):
                sec["icloud_prime_token"] = self.encrypt_secret(raw)
                changed = True
            if not str(sec.get("icloud_prime_token_bound_url") or "").strip():
                sec["icloud_prime_token_bound_url"] = self._effective_stored_icloud_prime_url(sec)
                changed = True
            if changed:
                self._write_secrets(sec)
            return changed

    def _effective_stored_yescaptcha_base(self, sec: dict[str, Any]) -> str:
        raw_base = str((sec.get("settings") or {}).get("yescaptcha_api_base") or "").strip()
        if not raw_base:
            return YESCAPTCHA_DEFAULT_API_BASE
        try:
            return normalize_yescaptcha_api_base(raw_base)
        except Exception:
            return raw_base.rstrip("/")

    def _migrate_plaintext_yescaptcha_key(self) -> bool:
        """One-time migration: encrypt legacy plaintext `yescaptcha_client_key` and bind it to its stored base."""
        with self._lock:
            sec = self._read_secrets()
            raw = str(sec.get("yescaptcha_client_key") or "").strip()
            if not raw:
                return False
            changed = False
            if not raw.startswith(VAULT_PREFIX):
                sec["yescaptcha_client_key"] = self.encrypt_secret(raw)
                changed = True
            if not str(sec.get("yescaptcha_key_api_base") or "").strip():
                sec["yescaptcha_key_api_base"] = self._effective_stored_yescaptcha_base(sec)
                changed = True
            if changed:
                self._write_secrets(sec)
            return changed

    def _inspect_yescaptcha_key(self, raw_stored: Any) -> tuple[str, str]:
        """Inspect stored `yescaptcha_client_key` and return `(plaintext_key, status)`.

        Status is one of:
        - `"missing"`: no key stored
        - `"configured"`: stored key decrypted (or legacy plaintext) and usable
        - `"corrupted"`: ciphertext is stored (`v1:...`) but cannot be decrypted (e.g. vault master key rotated)
        """
        raw = str(raw_stored or "").strip()
        if not raw:
            return "", "missing"
        if raw.startswith(VAULT_PREFIX):
            try:
                plain = self.decrypt_secret(raw).strip()
            except ValueError:
                return "", "corrupted"
            return (plain, "configured") if plain else ("", "missing")
        # Legacy plaintext fallback if file was edited outside startup migration.
        return raw, "configured"

    def _unseal_yescaptcha_key(self, raw_stored: Any) -> str:
        plain, _ = self._inspect_yescaptcha_key(raw_stored)
        return plain

    def get_yescaptcha_key_api_base(self) -> str:
        """Return the normalized API Base the currently saved YesCaptcha key is bound to."""
        sec = self._read_secrets()
        if not self._unseal_yescaptcha_key(sec.get("yescaptcha_client_key")):
            return ""
        bound = str(sec.get("yescaptcha_key_api_base") or "").strip()
        if bound:
            try:
                return normalize_yescaptcha_api_base(bound)
            except Exception:
                return bound.rstrip("/")
        return self._effective_stored_yescaptcha_base(sec)

    def get_watchdog_settings(self) -> dict[str, Any]:
        """Zero-crypto fast path returning only watchdog settings without decrypting tokens."""
        sec = self._read_secrets(readonly=True)
        saved = sec.get("settings")
        if not isinstance(saved, dict):
            saved = {}
        action_gate = (
            bool(saved.get("watchdog_action_gate", False))
            if "watchdog_gate_default_v2" in saved
            else False
        )
        return {
            "watchdog_mode": saved.get("watchdog_mode", "protect"),
            "watchdog_inbound_isolation": bool(saved.get("watchdog_inbound_isolation", True)),
            "watchdog_action_gate": action_gate,
            "watchdog_redact_pii": bool(saved.get("watchdog_redact_pii", True)),
            "watchdog_log_allowed": bool(saved.get("watchdog_log_allowed", False)),
        }

    def get_settings(self) -> dict[str, Any]:
        defaults = {
            "icloud_prime_url": DEFAULT_ICLOUD_PRIME_URL,
            "allow_direct_egress_fallback": True,
            "default_proxy_region": "any",
            "default_proxy_protocol": "socks5h",
            "proxy_rotation_strategy": "round_robin",
            "proxy_chain_mode": "auto",
            "proxy_chain_url": "",
            "block_heavy_media_default": False,
            "default_browser_engine": "firefox",
            "default_chrome_os": "windows",
            "humanize_default": "",
            "proxy_direct_downloads": True,
            "proxy_direct_static_cdns": True,
            "proxy_direct_domains": [],
            "proxy_block_trackers": False,
            "rea_extended_tools": False,
            "yescaptcha_api_base": YESCAPTCHA_DEFAULT_API_BASE,
            "default_max_steps_per_run": 0,
            "default_max_tokens_per_run": 0,
            "default_max_cost_usd_per_run": 0.0,
            "watchdog_mode": "protect",
            "watchdog_inbound_isolation": True,
            "watchdog_action_gate": False,
            "watchdog_redact_pii": True,
            "watchdog_log_allowed": False,
        }
        sec = self._read_secrets()
        saved = sec.get("settings", {})
        merged = {**defaults, **saved}
        if not isinstance(merged.get("proxy_direct_domains"), list):
            merged["proxy_direct_domains"] = []
        else:
            merged["proxy_direct_domains"] = [
                str(d).strip().lower() for d in merged["proxy_direct_domains"] if str(d or "").strip()
            ][:MAX_PROXY_DIRECT_DOMAINS]
        if "watchdog_gate_default_v2" not in saved:
            # One-time product default migration: keep automatic LLM egress redaction and
            # inbound isolation on, while making high-risk action approval opt-in.
            merged["watchdog_action_gate"] = False
            merged["watchdog_gate_default_v2"] = True
        if not str(merged.get("yescaptcha_api_base") or "").strip():
            merged["yescaptcha_api_base"] = YESCAPTCHA_DEFAULT_API_BASE
        current_prime_url = self._effective_stored_icloud_prime_url(sec)
        merged["icloud_prime_url"] = current_prime_url
        prime_tok, _, prime_tok_bad = self._inspect_encrypted_field(sec.get("icloud_prime_token"))
        raw_prime_bound = str(sec.get("icloud_prime_token_bound_url") or "").strip()
        prime_bound_url = ""
        if raw_prime_bound:
            try:
                prime_bound_url = normalize_icloud_prime_url(raw_prime_bound)
            except ValueError:
                prime_bound_url = raw_prime_bound.rstrip("/")
        prime_tok_mismatch = bool(prime_tok) and not prime_tok_bad and bool(
            prime_bound_url and prime_bound_url != current_prime_url
        )
        prime_tok_valid = bool(prime_tok) and not prime_tok_bad and not prime_tok_mismatch
        merged["has_icloud_prime_token"] = prime_tok_valid
        merged["icloud_prime_token_unreadable"] = prime_tok_bad
        merged["icloud_prime_token_mismatch"] = prime_tok_mismatch
        merged["masked_icloud_prime_token"] = mask_secret(prime_tok) if prime_tok_valid else ""
        current_base = self._effective_stored_yescaptcha_base(sec)
        yc_key, yc_status = self._inspect_yescaptcha_key(sec.get("yescaptcha_client_key"))
        raw_bound = str(sec.get("yescaptcha_key_api_base") or "").strip()
        bound_base = ""
        if raw_bound:
            try:
                bound_base = normalize_yescaptcha_api_base(raw_bound)
            except Exception:
                bound_base = raw_bound.rstrip("/")
        if yc_status == "configured" and bound_base and bound_base != current_base:
            yc_status = "base_mismatch"
        merged["has_yescaptcha_key"] = yc_status == "configured"
        merged["yescaptcha_key_status"] = yc_status
        merged["yescaptcha_key_unreadable"] = yc_status == "corrupted"
        merged["yescaptcha_key_bound_base"] = bound_base if yc_status == "base_mismatch" else ""
        merged["masked_yescaptcha_key"] = mask_secret(yc_key) if yc_status == "configured" else ""
        return merged

    def update_settings(self, patch: dict[str, Any]) -> dict[str, Any]:
        with self._lock:
            secrets = self._read_secrets()
            cur = secrets.get("settings", {})
            old_base = self._effective_stored_yescaptcha_base(secrets)
            existing_raw_key = str(secrets.get("yescaptcha_client_key") or "").strip()
            existing_key = self._unseal_yescaptcha_key(existing_raw_key)
            existing_bound_base = str(secrets.get("yescaptcha_key_api_base") or "").strip() or (
                old_base if existing_raw_key else ""
            )
            if existing_bound_base:
                try:
                    existing_bound_base = normalize_yescaptcha_api_base(existing_bound_base)
                except Exception:
                    existing_bound_base = existing_bound_base.rstrip("/")

            new_base = old_base
            if "yescaptcha_api_base" in patch:
                new_base = normalize_yescaptcha_api_base(str(patch["yescaptcha_api_base"] or ""))

            clear_yc = bool(patch.get("clear_yescaptcha_client_key"))
            incoming_yc_key = (
                str(patch["yescaptcha_client_key"]).strip()
                if "yescaptcha_client_key" in patch and patch["yescaptcha_client_key"] is not None
                else ""
            )
            if (
                "yescaptcha_api_base" in patch
                and existing_raw_key
                and not clear_yc
                and not incoming_yc_key
                and new_base != existing_bound_base
            ):
                raise ValueError("修改 YesCaptcha API Base 时请重新输入 clientKey 或先清除原密钥，已保存密钥仅绑定原服务地址")

            old_prime_url = self._effective_stored_icloud_prime_url(secrets)
            existing_raw_prime_tok = str(secrets.get("icloud_prime_token") or "").strip()
            existing_prime_tok, _, _ = self._inspect_encrypted_field(existing_raw_prime_tok)
            existing_prime_bound = str(secrets.get("icloud_prime_token_bound_url") or "").strip() or (
                old_prime_url if existing_raw_prime_tok else ""
            )
            if existing_prime_bound:
                try:
                    existing_prime_bound = normalize_icloud_prime_url(existing_prime_bound)
                except ValueError:
                    existing_prime_bound = existing_prime_bound.rstrip("/")

            new_prime_url = old_prime_url
            if "icloud_prime_url" in patch:
                new_prime_url = normalize_icloud_prime_url(patch["icloud_prime_url"])

            clear_prime_tok = bool(patch.get("clear_icloud_prime_token"))
            incoming_prime_tok = (
                validate_icloud_prime_token(str(patch["icloud_prime_token"]))
                if "icloud_prime_token" in patch and patch["icloud_prime_token"] is not None
                else ""
            )
            if (
                "icloud_prime_url" in patch
                and existing_raw_prime_tok
                and not clear_prime_tok
                and not incoming_prime_tok
                and new_prime_url != existing_prime_bound
            ):
                raise ValueError("修改 iCloud Prime 服务地址时请重新输入访问令牌或先清除原令牌，已保存令牌仅绑定原服务地址")

            for k in (
                "allow_direct_egress_fallback",
                "default_proxy_region",
                "default_proxy_protocol",
                "proxy_rotation_strategy",
                "block_heavy_media_default",
            ):
                if k in patch:
                    cur[k] = patch[k]
            if "default_browser_engine" in patch:
                be_val = str(patch["default_browser_engine"] or "").strip().lower()
                if be_val not in ("chrome", "firefox"):
                    raise ValueError("default_browser_engine 仅支持 chrome 或 firefox")
                cur["default_browser_engine"] = be_val
            if "default_chrome_os" in patch:
                cos_val = str(patch["default_chrome_os"] or "").strip().lower()
                if cos_val not in ("windows", "linux", "macos"):
                    raise ValueError("default_chrome_os 仅支持 windows、linux 或 macos")
                cur["default_chrome_os"] = cos_val
            if "humanize_default" in patch:
                hz_val = str(patch["humanize_default"] or "").strip().lower()
                if hz_val not in ("", "off", "balanced", "strict"):
                    raise ValueError("humanize_default 仅支持 off、balanced 或 strict")
                cur["humanize_default"] = hz_val
            for pk in ("proxy_direct_downloads", "proxy_direct_static_cdns", "proxy_block_trackers"):
                if pk in patch:
                    pv = patch[pk]
                    if isinstance(pv, bool):
                        cur[pk] = pv
                    elif isinstance(pv, int) and pv in (0, 1):
                        cur[pk] = bool(pv)
                    else:
                        raise ValueError(f"代理流量优化开关 {pk} 须为布尔值")
            if "proxy_direct_domains" in patch:
                cur["proxy_direct_domains"] = normalize_proxy_direct_domains(patch["proxy_direct_domains"])
            if "rea_extended_tools" in patch:
                rv = patch["rea_extended_tools"]
                if isinstance(rv, bool):
                    cur["rea_extended_tools"] = rv
                elif isinstance(rv, int) and rv in (0, 1):
                    cur["rea_extended_tools"] = bool(rv)
                else:
                    raise ValueError("rea_extended_tools 须为布尔值")
            if "proxy_chain_mode" in patch:
                cur["proxy_chain_mode"] = normalize_proxy_chain_mode(patch["proxy_chain_mode"])
            if "proxy_chain_url" in patch:
                cur["proxy_chain_url"] = normalize_proxy_chain_url(patch["proxy_chain_url"])
            if "icloud_prime_url" in patch:
                cur["icloud_prime_url"] = new_prime_url
            if "yescaptcha_api_base" in patch:
                cur["yescaptcha_api_base"] = new_base
            if any(
                k in patch
                for k in ("default_max_steps_per_run", "default_max_tokens_per_run", "default_max_cost_usd_per_run")
            ):
                normalized_budget = normalize_budget_limits(
                    max_steps=patch.get("default_max_steps_per_run", cur.get("default_max_steps_per_run", 0)),
                    max_tokens=patch.get("default_max_tokens_per_run", cur.get("default_max_tokens_per_run", 0)),
                    max_cost_usd=patch.get(
                        "default_max_cost_usd_per_run", cur.get("default_max_cost_usd_per_run", 0.0)
                    ),
                )
                cur["default_max_steps_per_run"] = normalized_budget.max_steps
                cur["default_max_tokens_per_run"] = normalized_budget.max_tokens
                cur["default_max_cost_usd_per_run"] = normalized_budget.max_cost_usd
            if "watchdog_mode" in patch:
                wd_mode = str(patch["watchdog_mode"] or "").strip().lower()
                if wd_mode not in ("protect", "audit", "strict"):
                    raise ValueError(f"无效的看门狗模式：{patch['watchdog_mode']}（仅支持 protect / audit / strict）")
                cur["watchdog_mode"] = wd_mode
            for wk in (
                "watchdog_inbound_isolation",
                "watchdog_action_gate",
                "watchdog_redact_pii",
                "watchdog_log_allowed",
            ):
                if wk in patch:
                    wv = patch[wk]
                    if isinstance(wv, bool):
                        cur[wk] = wv
                    elif isinstance(wv, int) and wv in (0, 1):
                        cur[wk] = bool(wv)
                    else:
                        raise ValueError(f"看门狗开关项 {wk} 须为布尔值")
            if any(
                k in patch
                for k in (
                    "watchdog_mode",
                    "watchdog_inbound_isolation",
                    "watchdog_action_gate",
                    "watchdog_redact_pii",
                    "watchdog_log_allowed",
                )
            ):
                if "watchdog_gate_default_v2" not in cur and "watchdog_action_gate" not in patch:
                    # Preserve the v2 migrated effective state (False) when the user edits
                    # an unrelated watchdog setting without explicitly toggling action_gate.
                    cur["watchdog_action_gate"] = False
                cur["watchdog_gate_default_v2"] = True
            if clear_prime_tok:
                secrets["icloud_prime_token"] = ""
                secrets["icloud_prime_token_bound_url"] = ""
            elif incoming_prime_tok:
                secrets["icloud_prime_token"] = self.encrypt_secret(incoming_prime_tok)
                secrets["icloud_prime_token_bound_url"] = new_prime_url
            elif existing_prime_tok:
                if not existing_raw_prime_tok.startswith(VAULT_PREFIX):
                    secrets["icloud_prime_token"] = self.encrypt_secret(existing_prime_tok)
                if not str(secrets.get("icloud_prime_token_bound_url") or "").strip():
                    secrets["icloud_prime_token_bound_url"] = existing_prime_bound
            if clear_yc:
                secrets["yescaptcha_client_key"] = ""
                secrets["yescaptcha_key_api_base"] = ""
            elif incoming_yc_key:
                secrets["yescaptcha_client_key"] = self.encrypt_secret(incoming_yc_key)
                secrets["yescaptcha_key_api_base"] = new_base
            elif existing_key:
                # Also migrate legacy plaintext keys on any settings save.
                if not existing_raw_key.startswith(VAULT_PREFIX):
                    secrets["yescaptcha_client_key"] = self.encrypt_secret(existing_key)
                if not str(secrets.get("yescaptcha_key_api_base") or "").strip():
                    secrets["yescaptcha_key_api_base"] = existing_bound_base
            secrets["settings"] = cur
            self._write_secrets(secrets)
        return self.get_settings()

    def get_icloud_prime_token(self, *, service_url: str = "") -> str:
        sec = self._read_secrets()
        plain, _, unreadable = self._inspect_encrypted_field(sec.get("icloud_prime_token"))
        if unreadable or not plain:
            return ""
        target_url = (
            normalize_icloud_prime_url(service_url)
            if (service_url or "").strip()
            else self._effective_stored_icloud_prime_url(sec)
        )
        raw_bound = str(sec.get("icloud_prime_token_bound_url") or "").strip()
        if raw_bound:
            try:
                bound_url = normalize_icloud_prime_url(raw_bound)
            except ValueError:
                bound_url = raw_bound.rstrip("/")
            if bound_url and bound_url != target_url:
                return ""
        return plain

    def get_yescaptcha_client_key(self, *, api_base: str = "") -> str:
        sec = self._read_secrets()
        key = self._unseal_yescaptcha_key(sec.get("yescaptcha_client_key"))
        if not key:
            return ""
        if (api_base or "").strip():
            target = normalize_yescaptcha_api_base(api_base)
            bound = self.get_yescaptcha_key_api_base()
            if bound and target != bound:
                return ""
        return key

    def _inspect_encrypted_field(self, raw_stored: Any) -> tuple[str, bool, bool]:
        """Return `(plaintext, has_stored, unreadable)` for an encrypted secrets.json field."""
        raw = str(raw_stored or "").strip()
        if not raw:
            return "", False, False
        if raw.startswith(VAULT_PREFIX):
            try:
                plain = self.decrypt_secret(raw).strip()
            except ValueError:
                return "", True, True
            return (plain, True, False) if plain else ("", False, False)
        return raw, True, False

    def get_notification_settings(self, *, include_secrets: bool = False) -> dict[str, Any]:
        sec = self._read_secrets()
        raw = sec.get("notifications")
        stored = raw if isinstance(raw, dict) else {}
        try:
            channel = normalize_channel(str(stored.get("channel") or DEFAULT_NOTIFICATION_CHANNEL))
        except Exception:
            channel = DEFAULT_NOTIFICATION_CHANNEL
        events = normalize_events(stored.get("events") if isinstance(stored.get("events"), dict) else None)
        url_plain, _, url_bad = self._inspect_encrypted_field(stored.get("webhook_url_enc"))
        sig_plain, _, sig_bad = self._inspect_encrypted_field(stored.get("signing_secret_enc"))
        tok_plain, _, tok_bad = self._inspect_encrypted_field(stored.get("bot_token_enc"))
        f_sec_plain, _, f_sec_bad = self._inspect_encrypted_field(stored.get("feishu_app_secret_enc"))
        f_vtok_plain, _, f_vtok_bad = self._inspect_encrypted_field(stored.get("feishu_verification_token_enc"))
        f_ekey_plain, _, f_ekey_bad = self._inspect_encrypted_field(stored.get("feishu_encrypt_key_enc"))
        try:
            feishu_mode = normalize_feishu_mode(str(stored.get("feishu_mode") or DEFAULT_FEISHU_MODE))
        except Exception:
            feishu_mode = DEFAULT_FEISHU_MODE
        try:
            feishu_domain = normalize_feishu_domain(str(stored.get("feishu_domain") or DEFAULT_FEISHU_DOMAIN))
        except Exception:
            feishu_domain = DEFAULT_FEISHU_DOMAIN
        try:
            feishu_callback_mode = normalize_feishu_callback_mode(
                str(stored.get("feishu_callback_mode") or DEFAULT_FEISHU_CALLBACK_MODE)
            )
        except Exception:
            feishu_callback_mode = DEFAULT_FEISHU_CALLBACK_MODE
        try:
            feishu_receive_id_type = normalize_feishu_receive_id_type(
                str(stored.get("feishu_receive_id_type") or DEFAULT_FEISHU_RECEIVE_ID_TYPE)
            )
        except Exception:
            feishu_receive_id_type = DEFAULT_FEISHU_RECEIVE_ID_TYPE
        try:
            feishu_allowed_open_ids = normalize_feishu_allowed_open_ids(stored.get("feishu_allowed_open_ids"))
        except Exception:
            feishu_allowed_open_ids = []
        feishu_app_id = str(stored.get("feishu_app_id") or "").strip()
        feishu_receive_id = str(stored.get("feishu_receive_id") or "").strip()
        chat_id = str(stored.get("telegram_chat_id") or "").strip()
        pub_url_raw = str(stored.get("public_base_url") or "").strip()
        try:
            pub_url = normalize_public_base_url(pub_url_raw) if pub_url_raw else ""
        except Exception:
            pub_url = ""
        out: dict[str, Any] = {
            "enabled": bool(stored.get("enabled", False)),
            "channel": channel,
            "has_webhook_url": bool(url_plain),
            "masked_webhook_url": mask_webhook_url(url_plain) if url_plain else "",
            "webhook_url_unreadable": url_bad,
            "has_signing_secret": bool(sig_plain),
            "masked_signing_secret": mask_secret(sig_plain) if sig_plain else "",
            "signing_secret_unreadable": sig_bad,
            "has_bot_token": bool(tok_plain),
            "masked_bot_token": mask_secret(tok_plain) if tok_plain else "",
            "bot_token_unreadable": tok_bad,
            "telegram_chat_id": chat_id,
            "feishu_mode": feishu_mode,
            "feishu_domain": feishu_domain,
            "feishu_callback_mode": feishu_callback_mode,
            "feishu_app_id": feishu_app_id,
            "has_feishu_app_secret": bool(f_sec_plain),
            "masked_feishu_app_secret": mask_secret(f_sec_plain) if f_sec_plain else "",
            "feishu_app_secret_unreadable": f_sec_bad,
            "feishu_receive_id_type": feishu_receive_id_type,
            "feishu_receive_id": feishu_receive_id,
            "has_feishu_verification_token": bool(f_vtok_plain),
            "masked_feishu_verification_token": mask_secret(f_vtok_plain) if f_vtok_plain else "",
            "feishu_verification_token_unreadable": f_vtok_bad,
            "has_feishu_encrypt_key": bool(f_ekey_plain),
            "masked_feishu_encrypt_key": mask_secret(f_ekey_plain) if f_ekey_plain else "",
            "feishu_encrypt_key_unreadable": f_ekey_bad,
            "feishu_allowed_open_ids": feishu_allowed_open_ids,
            "public_base_url": pub_url,
            "remote_action_enabled": bool(stored.get("remote_action_enabled", True)),
            "events": events,
        }
        if include_secrets:
            out["webhook_url"] = url_plain
            out["signing_secret"] = sig_plain
            out["bot_token"] = tok_plain
            out["feishu_app_secret"] = f_sec_plain
            out["feishu_verification_token"] = f_vtok_plain
            out["feishu_encrypt_key"] = f_ekey_plain
        return out

    def update_notification_settings(self, patch: dict[str, Any]) -> dict[str, Any]:
        if not isinstance(patch, dict):
            raise ValueError("通知配置必须是 JSON 对象")
        with self._lock:
            sec = self._read_secrets()
            raw = sec.get("notifications")
            cur = dict(raw) if isinstance(raw, dict) else {}
            try:
                old_channel = normalize_channel(str(cur.get("channel") or DEFAULT_NOTIFICATION_CHANNEL))
            except Exception:
                old_channel = DEFAULT_NOTIFICATION_CHANNEL

            next_channel = (
                normalize_channel(str(patch.get("channel") or DEFAULT_NOTIFICATION_CHANNEL))
                if "channel" in patch and patch["channel"] is not None
                else old_channel
            )
            channel_changed = next_channel != old_channel

            next_enabled = bool(patch["enabled"]) if "enabled" in patch else bool(cur.get("enabled", False))
            next_events = (
                normalize_events(patch["events"])
                if "events" in patch and isinstance(patch["events"], dict)
                else normalize_events(cur.get("events") if isinstance(cur.get("events"), dict) else DEFAULT_NOTIFICATION_EVENTS)
            )
            next_chat_id = (
                str(patch["telegram_chat_id"]).strip()
                if "telegram_chat_id" in patch and patch["telegram_chat_id"] is not None
                else ("" if channel_changed else str(cur.get("telegram_chat_id") or "").strip())
            )
            if next_channel == "telegram" and next_chat_id:
                next_chat_id = validate_telegram_chat_id(next_chat_id)
            elif next_channel != "telegram":
                next_chat_id = ""

            old_url_plain, _, old_url_bad = self._inspect_encrypted_field(cur.get("webhook_url_enc"))

            # Never reuse stored webhook/secret/token across different channels.
            next_url_enc = "" if channel_changed else str(cur.get("webhook_url_enc") or "")
            next_sig_enc = "" if channel_changed else str(cur.get("signing_secret_enc") or "")
            next_tok_enc = "" if channel_changed else str(cur.get("bot_token_enc") or "")

            next_feishu_mode = (
                normalize_feishu_mode(str(patch.get("feishu_mode") or DEFAULT_FEISHU_MODE))
                if "feishu_mode" in patch and patch["feishu_mode"] is not None
                else (DEFAULT_FEISHU_MODE if channel_changed else str(cur.get("feishu_mode") or DEFAULT_FEISHU_MODE))
            )
            if next_channel != "feishu":
                next_feishu_mode = DEFAULT_FEISHU_MODE
            next_feishu_domain = (
                normalize_feishu_domain(str(patch.get("feishu_domain") or DEFAULT_FEISHU_DOMAIN))
                if "feishu_domain" in patch and patch["feishu_domain"] is not None
                else (DEFAULT_FEISHU_DOMAIN if channel_changed else str(cur.get("feishu_domain") or DEFAULT_FEISHU_DOMAIN))
            )
            next_feishu_cb_mode = (
                normalize_feishu_callback_mode(str(patch.get("feishu_callback_mode") or DEFAULT_FEISHU_CALLBACK_MODE))
                if "feishu_callback_mode" in patch and patch["feishu_callback_mode"] is not None
                else (
                    DEFAULT_FEISHU_CALLBACK_MODE
                    if channel_changed
                    else str(cur.get("feishu_callback_mode") or DEFAULT_FEISHU_CALLBACK_MODE)
                )
            )
            next_feishu_app_id = (
                str(patch.get("feishu_app_id") or "").strip()
                if "feishu_app_id" in patch and patch["feishu_app_id"] is not None
                else ("" if channel_changed else str(cur.get("feishu_app_id") or "").strip())
            )
            if next_channel == "feishu" and next_feishu_app_id:
                next_feishu_app_id = validate_feishu_app_id(next_feishu_app_id)
            elif next_channel != "feishu":
                next_feishu_app_id = ""
            next_feishu_recv_type = (
                normalize_feishu_receive_id_type(str(patch.get("feishu_receive_id_type") or DEFAULT_FEISHU_RECEIVE_ID_TYPE))
                if "feishu_receive_id_type" in patch and patch["feishu_receive_id_type"] is not None
                else (
                    DEFAULT_FEISHU_RECEIVE_ID_TYPE
                    if channel_changed
                    else str(cur.get("feishu_receive_id_type") or DEFAULT_FEISHU_RECEIVE_ID_TYPE)
                )
            )
            next_feishu_recv_id = (
                str(patch.get("feishu_receive_id") or "").strip()
                if "feishu_receive_id" in patch and patch["feishu_receive_id"] is not None
                else ("" if channel_changed else str(cur.get("feishu_receive_id") or "").strip())
            )
            if next_channel == "feishu" and next_feishu_recv_id:
                next_feishu_recv_id = validate_feishu_receive_id(next_feishu_recv_id, next_feishu_recv_type)
            elif next_channel != "feishu":
                next_feishu_recv_id = ""
            next_feishu_allowed = (
                normalize_feishu_allowed_open_ids(patch.get("feishu_allowed_open_ids"))
                if "feishu_allowed_open_ids" in patch
                else ([] if channel_changed else normalize_feishu_allowed_open_ids(cur.get("feishu_allowed_open_ids")))
            )
            if next_channel != "feishu":
                next_feishu_allowed = []

            next_f_sec_enc = "" if next_channel != "feishu" or channel_changed else str(cur.get("feishu_app_secret_enc") or "")
            next_f_vtok_enc = "" if next_channel != "feishu" or channel_changed else str(cur.get("feishu_verification_token_enc") or "")
            next_f_ekey_enc = "" if next_channel != "feishu" or channel_changed else str(cur.get("feishu_encrypt_key_enc") or "")

            old_app_id = str(cur.get("feishu_app_id") or "").strip()
            old_domain = str(cur.get("feishu_domain") or DEFAULT_FEISHU_DOMAIN).strip().lower()
            if next_channel == "feishu" and (next_feishu_app_id != old_app_id or next_feishu_domain != old_domain):
                # Never bind an old app's secret or callback credentials to a different app_id or region.
                next_f_sec_enc = ""
                next_f_vtok_enc = ""
                next_f_ekey_enc = ""

            if patch.get("clear_feishu_app_secret"):
                next_f_sec_enc = ""
            elif "feishu_app_secret" in patch and patch["feishu_app_secret"] is not None:
                raw_fs = str(patch["feishu_app_secret"]).strip()
                if raw_fs:
                    next_f_sec_enc = self.encrypt_secret(raw_fs)

            if patch.get("clear_feishu_verification_token"):
                next_f_vtok_enc = ""
            elif "feishu_verification_token" in patch and patch["feishu_verification_token"] is not None:
                raw_vt = str(patch["feishu_verification_token"]).strip()
                if raw_vt:
                    next_f_vtok_enc = self.encrypt_secret(raw_vt)

            if patch.get("clear_feishu_encrypt_key"):
                next_f_ekey_enc = ""
            elif "feishu_encrypt_key" in patch and patch["feishu_encrypt_key"] is not None:
                raw_ek = str(patch["feishu_encrypt_key"]).strip()
                if raw_ek:
                    next_f_ekey_enc = self.encrypt_secret(raw_ek)

            if patch.get("clear_webhook_url"):
                next_url_enc = ""
                # Never leave an orphaned signing secret bound to a future replacement webhook URL.
                next_sig_enc = ""
            elif "webhook_url" in patch and patch["webhook_url"] is not None:
                raw_url = str(patch["webhook_url"]).strip()
                if raw_url:
                    norm_new_url = normalize_webhook_url(raw_url)
                    if channel_changed or old_url_bad or norm_new_url != old_url_plain:
                        next_sig_enc = ""
                    next_url_enc = self.encrypt_secret(norm_new_url)

            if patch.get("clear_signing_secret"):
                next_sig_enc = ""
            elif "signing_secret" in patch and patch["signing_secret"] is not None:
                raw_sig = str(patch["signing_secret"]).strip()
                if raw_sig:
                    next_sig_enc = self.encrypt_secret(raw_sig)

            if patch.get("clear_bot_token"):
                next_tok_enc = ""
            elif "bot_token" in patch and patch["bot_token"] is not None:
                raw_tok = str(patch["bot_token"]).strip()
                if raw_tok:
                    next_tok_enc = self.encrypt_secret(validate_telegram_token(raw_tok))

            url_plain, _, url_bad = self._inspect_encrypted_field(next_url_enc)
            tok_plain, _, tok_bad = self._inspect_encrypted_field(next_tok_enc)
            _, _, sig_bad = self._inspect_encrypted_field(next_sig_enc)
            f_sec_plain, _, f_sec_bad = self._inspect_encrypted_field(next_f_sec_enc)
            f_vtok_plain, _, f_vtok_bad = self._inspect_encrypted_field(next_f_vtok_enc)
            f_ekey_plain, _, f_ekey_bad = self._inspect_encrypted_field(next_f_ekey_enc)
            if next_enabled:
                if next_channel == "telegram":
                    if tok_bad:
                        raise ValueError("已保存的 Bot Token 无法解密，请先清除或重新填写")
                    if not tok_plain or not next_chat_id:
                        raise ValueError("启用 Telegram 推送前请先填写 Bot Token 与 Chat ID")
                    validate_telegram_chat_id(next_chat_id)
                elif next_channel == "feishu" and next_feishu_mode == "app":
                    if f_sec_bad:
                        raise ValueError("已保存的飞书/Lark App Secret 无法解密，请先清除或重新填写")
                    if not next_feishu_app_id or not f_sec_plain or not next_feishu_recv_id:
                        raise ValueError("启用飞书/Lark 自建应用模式前，请填写 App ID、App Secret 与接收对象 ID")
                    if next_feishu_recv_type != "open_id" and not next_feishu_allowed:
                        raise ValueError("接收对象为群聊、邮箱或 user_id 时，必须填写至少一个允许审批的成员 Open ID")
                    if next_feishu_cb_mode == "webhook":
                        if f_vtok_bad or f_ekey_bad:
                            raise ValueError("已保存的回调凭据无法解密，请先清除或重新填写")
                        if not f_vtok_plain and not f_ekey_plain:
                            raise ValueError("HTTP 回调模式必须配置 Verification Token 或 Encrypt Key")
                else:
                    if url_bad:
                        raise ValueError("已保存的 Webhook 地址无法解密，请先清除或重新填写")
                    if not url_plain:
                        raise ValueError("启用推送前请先配置 Webhook 地址")
                    if next_channel in SIGNING_CHANNELS and sig_bad:
                        raise ValueError("已保存的签名密钥无法解密，请先清除或重新填写")

            next_pub_url = (
                normalize_public_base_url(str(patch.get("public_base_url") or ""))
                if "public_base_url" in patch and patch["public_base_url"] is not None
                else str(cur.get("public_base_url") or "").strip()
            )
            if next_pub_url:
                next_pub_url = normalize_public_base_url(next_pub_url)
            next_remote_action = (
                bool(patch["remote_action_enabled"])
                if "remote_action_enabled" in patch and patch["remote_action_enabled"] is not None
                else bool(cur.get("remote_action_enabled", True))
            )

            sec["notifications"] = {
                "enabled": next_enabled,
                "channel": next_channel,
                "webhook_url_enc": next_url_enc,
                "signing_secret_enc": next_sig_enc,
                "bot_token_enc": next_tok_enc,
                "telegram_chat_id": next_chat_id,
                "feishu_mode": next_feishu_mode,
                "feishu_domain": next_feishu_domain,
                "feishu_callback_mode": next_feishu_cb_mode,
                "feishu_app_id": next_feishu_app_id,
                "feishu_app_secret_enc": next_f_sec_enc,
                "feishu_receive_id_type": next_feishu_recv_type,
                "feishu_receive_id": next_feishu_recv_id,
                "feishu_verification_token_enc": next_f_vtok_enc,
                "feishu_encrypt_key_enc": next_f_ekey_enc,
                "feishu_allowed_open_ids": next_feishu_allowed,
                "public_base_url": next_pub_url,
                "remote_action_enabled": next_remote_action,
                "events": next_events,
            }
            self._write_secrets(sec)
        self.log_audit(
            "notification",
            "update",
            {
                "enabled": next_enabled,
                "channel": next_channel,
                "feishu_mode": next_feishu_mode if next_channel == "feishu" else "",
                "feishu_domain": next_feishu_domain if next_channel == "feishu" else "",
                "feishu_callback_mode": next_feishu_cb_mode if next_channel == "feishu" else "",
                "events": next_events,
            },
        )
        return self.get_notification_settings(include_secrets=False)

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

    def _serialize_cf_provider(
        self,
        item: dict[str, Any],
        *,
        include_secrets: bool = False,
    ) -> dict[str, Any]:
        admin_plain, admin_stored, admin_bad = self._inspect_encrypted_field(item.get("admin_password_enc"))
        site_plain, site_stored, site_bad = self._inspect_encrypted_field(item.get("site_password_enc"))

        def _pw_state(plain: str, stored: bool, bad: bool) -> str:
            if bad:
                return "undecryptable"
            if plain:
                return "configured"
            return "missing" if not stored else "missing"

        raw_domains = item.get("domains") if isinstance(item.get("domains"), list) else []
        domains: list[str] = []
        seen_d: set[str] = set()
        for d in raw_domains:
            nd = normalize_domain_name(str(d or ""))
            if nd and nd not in seen_d:
                seen_d.add(nd)
                domains.append(nd)

        raw_rand = item.get("random_subdomain_domains") if isinstance(item.get("random_subdomain_domains"), list) else []
        rand_domains: list[str] = []
        seen_r: set[str] = set()
        for d in raw_rand:
            nd = normalize_domain_name(str(d or ""))
            if nd and nd not in seen_r:
                seen_r.add(nd)
                rand_domains.append(nd)

        default_domain = normalize_domain_name(str(item.get("default_domain") or ""))
        if not default_domain and domains:
            default_domain = domains[0]
        base_url = str(item.get("base_url") or "").strip()
        out: dict[str, Any] = {
            "id": str(item.get("id") or "").strip(),
            "name": str(item.get("name") or "").strip() or extract_base_url_host(base_url),
            "base_url": base_url,
            "host": extract_base_url_host(base_url),
            "default_domain": default_domain,
            "domains": domains,
            "random_subdomain_domains": rand_domains,
            "enable_prefix": bool(item.get("enable_prefix", True)),
            "enable_random_subdomain": bool(item.get("enable_random_subdomain", False)),
            "name_prefix": str(item.get("name_prefix") or "").strip()[:16],
            "name_length": max(4, min(int(item.get("name_length") or DEFAULT_LOCAL_PART_LEN), 30)),
            "auto_create_on_lease": bool(item.get("auto_create_on_lease", True)),
            "enabled": bool(item.get("enabled", True)),
            "disable_admin_password_check": bool(item.get("disable_admin_password_check", False)),
            "server_version": str(item.get("server_version") or "").strip()[:40],
            "last_tested_at": float(item.get("last_tested_at") or 0),
            "last_error": str(item.get("last_error") or "")[:300],
            "created_at": float(item.get("created_at") or 0),
            "updated_at": float(item.get("updated_at") or 0),
            "has_admin_password": bool(admin_plain),
            "admin_password_state": _pw_state(admin_plain, admin_stored, admin_bad),
            "masked_admin_password": mask_secret(admin_plain) if admin_plain else "",
            "has_site_password": bool(site_plain),
            "site_password_state": _pw_state(site_plain, site_stored, site_bad),
            "masked_site_password": mask_secret(site_plain) if site_plain else "",
        }
        if include_secrets:
            out["admin_password"] = admin_plain
            out["site_password"] = site_plain
        return out

    def list_cf_temp_email_providers(self, *, include_secrets: bool = False) -> list[dict[str, Any]]:
        raw = self._read_secrets().get("cf_temp_email_providers")
        if not isinstance(raw, dict):
            return []
        items = [
            self._serialize_cf_provider(v, include_secrets=include_secrets)
            for v in raw.values()
            if isinstance(v, dict) and str(v.get("id") or "").strip()
        ]
        items.sort(key=lambda item: (item.get("created_at") or 0.0, item.get("id") or ""))
        return items

    def get_cf_temp_email_provider(
        self, provider_id: str, *, include_secrets: bool = False
    ) -> dict[str, Any] | None:
        pid = (provider_id or "").strip()
        if not pid:
            return None
        raw = self._read_secrets().get("cf_temp_email_providers")
        if not isinstance(raw, dict):
            return None
        item = raw.get(pid)
        if not isinstance(item, dict):
            return None
        return self._serialize_cf_provider(item, include_secrets=include_secrets)

    def upsert_cf_temp_email_provider(
        self,
        *,
        provider_id: str = "",
        name: str = "",
        base_url: str,
        admin_password: str = "",
        clear_admin_password: bool = False,
        site_password: str = "",
        clear_site_password: bool = False,
        default_domain: str = "",
        domains: list[str] | None = None,
        random_subdomain_domains: list[str] | None = None,
        enable_prefix: bool = True,
        enable_random_subdomain: bool = False,
        name_prefix: str = "",
        name_length: int = DEFAULT_LOCAL_PART_LEN,
        auto_create_on_lease: bool = True,
        enabled: bool = True,
        disable_admin_password_check: bool | None = None,
        server_version: str | None = None,
        last_tested_at: float | None = None,
        last_error: str | None = None,
    ) -> dict[str, Any]:
        try:
            norm_base = normalize_cf_email_base_url(base_url)
        except CfTempEmailError as exc:
            raise ValueError(str(exc)) from exc

        clean_name = (name or "").strip()[:60] or extract_base_url_host(norm_base)
        clean_prefix = re.sub(r"[^a-z0-9]", "", (name_prefix or "").strip().lower())[:16]
        try:
            clean_len = max(4, min(int(name_length or DEFAULT_LOCAL_PART_LEN), 30))
        except (TypeError, ValueError):
            clean_len = DEFAULT_LOCAL_PART_LEN

        with self._lock:
            sec = self._read_secrets()
            providers = sec.get("cf_temp_email_providers")
            if not isinstance(providers, dict):
                providers = {}
                sec["cf_temp_email_providers"] = providers

            pid = (provider_id or "").strip()
            existing = providers.get(pid) if (pid and isinstance(providers.get(pid), dict)) else None
            if not pid:
                pid = f"cf_{uuid.uuid4().hex[:8]}"
            now = time.time()
            url_changed = bool(existing and str(existing.get("base_url") or "").strip() != norm_base)

            def _resolve_secret(
                *,
                new_val: str,
                clear_flag: bool,
                existing_enc: Any,
                label: str,
            ) -> str:
                clean_new = (new_val or "").strip()
                if clear_flag:
                    return ""
                if clean_new:
                    return self.encrypt_secret(clean_new)
                if not existing_enc:
                    return ""
                if url_changed:
                    raise ValueError(f"修改服务地址后不可复用旧{label}，请重新填写或先清除")
                _, _, unreadable = self._inspect_encrypted_field(existing_enc)
                if unreadable:
                    raise ValueError(f"已保存的{label}无法使用当前主密钥解密，请重新填写或清除")
                return str(existing_enc)

            next_admin_enc = _resolve_secret(
                new_val=admin_password,
                clear_flag=clear_admin_password,
                existing_enc=existing.get("admin_password_enc") if existing else "",
                label="管理员密码",
            )
            next_site_enc = _resolve_secret(
                new_val=site_password,
                clear_flag=clear_site_password,
                existing_enc=existing.get("site_password_enc") if existing else "",
                label="站点访问密码",
            )

            norm_domains: list[str] = []
            seen_d: set[str] = set()
            src_domains = domains if domains is not None else (existing.get("domains") if (existing and not url_changed) else [])
            if isinstance(src_domains, list):
                for d in src_domains:
                    nd = normalize_domain_name(str(d or ""))
                    if nd and nd not in seen_d:
                        seen_d.add(nd)
                        norm_domains.append(nd)

            norm_rand_domains: list[str] = []
            seen_r: set[str] = set()
            src_rand = (
                random_subdomain_domains
                if random_subdomain_domains is not None
                else (existing.get("random_subdomain_domains") if (existing and not url_changed) else [])
            )
            if isinstance(src_rand, list):
                for d in src_rand:
                    nd = normalize_domain_name(str(d or ""))
                    if nd and nd not in seen_r:
                        seen_r.add(nd)
                        norm_rand_domains.append(nd)

            norm_default = normalize_domain_name(default_domain) if default_domain else ""
            if default_domain.strip() and not norm_default:
                raise ValueError("默认域名格式无效，请输入类似 example.com 的域名")
            if norm_default and norm_default not in seen_d:
                norm_domains.append(norm_default)
                seen_d.add(norm_default)
            if not norm_default and norm_domains:
                norm_default = norm_domains[0]

            record: dict[str, Any] = {
                "id": pid,
                "name": clean_name,
                "base_url": norm_base,
                "admin_password_enc": next_admin_enc,
                "site_password_enc": next_site_enc,
                "default_domain": norm_default,
                "domains": norm_domains,
                "random_subdomain_domains": norm_rand_domains,
                "enable_prefix": bool(enable_prefix),
                "enable_random_subdomain": bool(enable_random_subdomain),
                "name_prefix": clean_prefix,
                "name_length": clean_len,
                "auto_create_on_lease": bool(auto_create_on_lease),
                "enabled": bool(enabled),
                "disable_admin_password_check": (
                    bool(disable_admin_password_check)
                    if disable_admin_password_check is not None
                    else bool(existing.get("disable_admin_password_check", False)) if (existing and not url_changed) else False
                ),
                "server_version": (
                    str(server_version or "").strip()[:40]
                    if server_version is not None
                    else (str(existing.get("server_version") or "").strip()[:40] if (existing and not url_changed) else "")
                ),
                "last_tested_at": (
                    float(last_tested_at)
                    if last_tested_at is not None
                    else (float(existing.get("last_tested_at") or 0.0) if (existing and not url_changed) else 0.0)
                ),
                "last_error": (
                    str(last_error or "")[:300]
                    if last_error is not None
                    else (str(existing.get("last_error") or "")[:300] if (existing and not url_changed) else "")
                ),
                "created_at": float(existing.get("created_at") or now) if existing else now,
                "updated_at": now,
            }
            providers[pid] = record
            self._write_secrets(sec)

        self.log_audit(
            "mail_vault",
            "upsert_cf_provider",
            {"provider_id": pid, "base_url": norm_base, "domains": norm_domains[:10], "enabled": bool(enabled)},
        )
        return self._serialize_cf_provider(record, include_secrets=False)

    def update_cf_temp_email_provider_probe(
        self,
        provider_id: str,
        *,
        domains: list[str] | None = None,
        random_subdomain_domains: list[str] | None = None,
        default_domain: str = "",
        server_version: str = "",
        disable_admin_password_check: bool | None = None,
        last_error: str = "",
    ) -> dict[str, Any] | None:
        pid = (provider_id or "").strip()
        if not pid:
            return None
        with self._lock:
            sec = self._read_secrets()
            providers = sec.get("cf_temp_email_providers")
            if not isinstance(providers, dict) or not isinstance(providers.get(pid), dict):
                return None
            rec = dict(providers[pid])
            now = time.time()
            if domains is not None:
                norm_d = [nd for d in domains if (nd := normalize_domain_name(str(d or "")))]
                rec["domains"] = list(dict.fromkeys(norm_d))
            if random_subdomain_domains is not None:
                norm_r = [nd for d in random_subdomain_domains if (nd := normalize_domain_name(str(d or "")))]
                rec["random_subdomain_domains"] = list(dict.fromkeys(norm_r))
            if default_domain:
                nd = normalize_domain_name(default_domain)
                if nd:
                    rec["default_domain"] = nd
            elif rec.get("domains") and not rec.get("default_domain"):
                rec["default_domain"] = rec["domains"][0]
            if server_version:
                rec["server_version"] = server_version.strip()[:40]
            if disable_admin_password_check is not None:
                rec["disable_admin_password_check"] = bool(disable_admin_password_check)
            rec["last_tested_at"] = now
            rec["last_error"] = (last_error or "")[:300]
            rec["updated_at"] = now
            providers[pid] = rec
            self._write_secrets(sec)
        return self._serialize_cf_provider(rec, include_secrets=False)

    def delete_cf_temp_email_provider(self, provider_id: str) -> bool:
        pid = (provider_id or "").strip()
        if not pid:
            return False
        with self._lock:
            sec = self._read_secrets()
            providers = sec.get("cf_temp_email_providers")
            if not isinstance(providers, dict):
                return False
            existed = providers.pop(pid, None) is not None
            if existed:
                self._write_secrets(sec)
        if existed:
            self.log_audit("mail_vault", "delete_cf_provider", {"provider_id": pid})
        return existed

    def get_mailbox_meta_map(self, emails: list[str]) -> dict[str, dict[str, Any]]:
        """Return safe non-secret metadata (``provider_id``, ``remote_address_id``) for a page of emails."""
        clean = [e.strip().lower() for e in emails if (e or "").strip()]
        if not clean:
            return {}
        placeholders = ",".join("?" for _ in clean)
        with self._lock, self._connect_mail_vault() as vconn:
            rows = vconn.execute(
                f"SELECT email, kind, cred_json FROM mail_credentials WHERE email IN ({placeholders})",
                clean,
            ).fetchall()
        out: dict[str, dict[str, Any]] = {}
        for r in rows:
            try:
                cred = json.loads(r["cred_json"])
            except Exception:
                continue
            if not isinstance(cred, dict):
                continue
            out[str(r["email"])] = {
                "kind": str(cred.get("kind") or r["kind"] or ""),
                "provider_id": str(cred.get("provider_id") or ""),
                "remote_address_id": cred.get("remote_address_id"),
            }
        return out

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
