"""SystemWatchdog coordinator facade integrating policy, detectors, outbound, inbound, and ledger."""

from __future__ import annotations

import logging
import re
import threading
import time
import urllib.parse
from typing import Any

from .detectors import InboundFinding, detect_secrets, secret_digest
from .inbound import isolate_uploaded_attachment_text, normalize_and_isolate_external_content
from .ledger import WatchdogLedger
from .outbound import (
    OutboundFindingRecord,
    WatchdogScope,
    current_watchdog_scope,
    sanitize_for_outbound,
)
from .policy import (
    GateDecision,
    WatchdogConfig,
    evaluate_action_gate,
    normalize_mode,
    validate_config_patch,
)

_logger = logging.getLogger("jinghong.watchdog")
_PROXY_AUTH_RE = re.compile(r"//([^:/\s]+):([^@/\s]+)@")
_SENSITIVE_COOKIE_NAME_RE = re.compile(
    r"(?i)(?:session|sess|sid|token|auth|jwt|csrf|xsrf|access|refresh|id_token)"
)
_MAIL_LINK_QUERY_KEYS = (
    "token",
    "code",
    "oob",
    "sig",
    "signature",
    "key",
    "auth",
    "secret",
    "magic",
    "ticket",
    "verify",
    "otp",
    "nonce",
    "hash",
    "jwt",
)
_HTTP_URL_SCAN_RE = re.compile(r"https?://[^\s<>\"')\]]+", re.IGNORECASE)
_NO_STAT_KEY = ()


class SystemWatchdog:
    """Host-side independent security policy service for jinghong."""

    def __init__(self, store: Any | None = None, *, ledger: WatchdogLedger | None = None) -> None:
        self.store = store
        self.ledger = ledger or WatchdogLedger(store=store)
        self._cfg_lock = threading.Lock()
        self._fallback_config = WatchdogConfig(action_gate=False)
        self._cfg_cache_key: tuple[int, Any] | None = None
        self._cfg_cache_val: WatchdogConfig | None = None
        self._known_cache_lock = threading.Lock()
        self._known_cache_ver: int = -1
        self._known_cache_pairs: list[tuple[str, str]] = []
        self._mail_link_cache_at: float = 0.0
        self._mail_link_cache_pairs: list[tuple[str, str]] = []

    def get_config(self) -> WatchdogConfig:
        if self.store is not None:
            store_ver = getattr(self.store, "secrets_version", None)
            stat_fn = getattr(self.store, "_secrets_file_stat_key", None)
            stat_key: Any = stat_fn() if callable(stat_fn) else _NO_STAT_KEY
            cache_key = (store_ver, stat_key) if (isinstance(store_ver, int) and stat_key is not None) else None
            if cache_key is not None:
                with self._cfg_lock:
                    if self._cfg_cache_key == cache_key and self._cfg_cache_val is not None:
                        return self._cfg_cache_val
            getter = getattr(self.store, "get_watchdog_settings", None)
            if not callable(getter):
                getter = getattr(self.store, "get_settings", None)
            if callable(getter):
                try:
                    settings = getter()
                    if isinstance(settings, dict):
                        cfg = WatchdogConfig(
                            mode=normalize_mode(settings.get("watchdog_mode", "protect")),
                            inbound_isolation=bool(settings.get("watchdog_inbound_isolation", True)),
                            action_gate=bool(settings.get("watchdog_action_gate", False)),
                            redact_pii=bool(settings.get("watchdog_redact_pii", True)),
                            log_allowed=bool(settings.get("watchdog_log_allowed", False)),
                        )
                        if cache_key is not None:
                            post_ver = getattr(self.store, "secrets_version", None)
                            post_stat = stat_fn() if callable(stat_fn) else _NO_STAT_KEY
                            if post_ver == store_ver and post_stat == stat_key:
                                with self._cfg_lock:
                                    self._cfg_cache_key = cache_key
                                    self._cfg_cache_val = cfg
                        return cfg
                except Exception:
                    pass
        with self._cfg_lock:
            return self._fallback_config

    def update_config(self, patch: dict[str, Any], *, actor: str = "host_api") -> dict[str, Any]:
        validated = validate_config_patch(patch, actor=actor)
        if not validated:
            return self.status()
        prev = self.get_config()
        if self.store is not None and callable(getattr(self.store, "update_settings", None)):
            self.store.update_settings(validated)
            with self._cfg_lock:
                self._cfg_cache_key = None
                self._cfg_cache_val = None
        else:
            with self._cfg_lock:
                self._cfg_cache_key = None
                self._cfg_cache_val = None
                self._fallback_config = WatchdogConfig(
                    mode=normalize_mode(validated.get("watchdog_mode", prev.mode)),
                    inbound_isolation=bool(validated.get("watchdog_inbound_isolation", prev.inbound_isolation)),
                    action_gate=bool(validated.get("watchdog_action_gate", prev.action_gate)),
                    redact_pii=bool(validated.get("watchdog_redact_pii", prev.redact_pii)),
                    log_allowed=bool(validated.get("watchdog_log_allowed", prev.log_allowed)),
                )
        nxt = self.get_config()
        self.ledger.record(
            direction="config",
            action="updated",
            rule_id="WD-CFG-UPDATE",
            data_type="policy",
            target="watchdog_config",
            digest_sha256=secret_digest(f"{prev.mode}->{nxt.mode}"),
            mode=nxt.mode,
            outcome="applied",
            detail={
                "prev_mode": prev.mode,
                "new_mode": nxt.mode,
                "inbound_isolation": nxt.inbound_isolation,
                "action_gate": nxt.action_gate,
                "redact_pii": nxt.redact_pii,
            },
        )
        if self.store is not None and callable(getattr(self.store, "log_audit", None)):
            try:
                self.store.log_audit(
                    "watchdog",
                    "config_update",
                    {
                        "prev_mode": prev.mode,
                        "new_mode": nxt.mode,
                        "inbound_isolation": nxt.inbound_isolation,
                        "action_gate": nxt.action_gate,
                        "redact_pii": nxt.redact_pii,
                    },
                )
            except Exception:
                pass
        return self.status()

    def collect_known_secrets(
        self,
        *,
        extra_pairs: list[tuple[str, str]] | None = None,
    ) -> list[tuple[str, str]]:
        """Gather known secret values in memory for exact outbound matching.

        Never persists or exposes the returned list outside the in-memory watchdog scope.
        """
        out: list[tuple[str, str]] = []
        seen: set[tuple[str, str]] = set()

        def _add(label: str, val: Any) -> None:
            s = str(val or "")
            if len(s) < 4:
                return
            key = (str(label or "secret"), s)
            if key not in seen:
                seen.add(key)
                out.append(key)

        if self.store is not None:
            store_ver = getattr(self.store, "secrets_version", None)
            loaded_from_cache = False
            if isinstance(store_ver, int):
                with self._known_cache_lock:
                    if self._known_cache_ver == store_ver:
                        for lbl, val in self._known_cache_pairs:
                            _add(lbl, val)
                        loaded_from_cache = True
            if not loaded_from_cache:
                had_error = False
                # 1. Vault secrets
                if callable(getattr(self.store, "get_vault_secret_pairs_checked", None)):
                    try:
                        v_pairs, v_complete, v_failed = self.store.get_vault_secret_pairs_checked()
                        for eid, sec in v_pairs:
                            _add(f"vault:{eid}", sec)
                        if not v_complete or v_failed:
                            had_error = True
                    except Exception:
                        had_error = True
                elif callable(getattr(self.store, "get_vault_secret_pairs", None)):
                    try:
                        for eid, sec in self.store.get_vault_secret_pairs():
                            _add(f"vault:{eid}", sec)
                    except Exception:
                        had_error = True
                # 2. AI provider API keys
                if callable(getattr(self.store, "get_provider_secret_pairs_checked", None)):
                    try:
                        p_pairs, p_complete, p_failed = self.store.get_provider_secret_pairs_checked()
                        for pid, key in p_pairs:
                            _add(str(pid), key)
                        if not p_complete or p_failed:
                            had_error = True
                    except Exception:
                        had_error = True
                elif callable(getattr(self.store, "get_provider_secret_pairs", None)):
                    try:
                        for pid, key in self.store.get_provider_secret_pairs():
                            _add(str(pid), key)
                    except Exception:
                        had_error = True
                # 3. Proxy credentials, notification secrets, YesCaptcha / iCloud Prime tokens
                try:
                    read_secrets = self.store._read_secrets
                    try:
                        sec_data = read_secrets(strict=True)
                    except TypeError:
                        sec_data = read_secrets()
                    if isinstance(sec_data, dict):
                        proxies = sec_data.get("proxies")
                        if isinstance(proxies, dict):
                            for pid, raw in proxies.items():
                                sraw = str(raw or "").strip()
                                if not sraw:
                                    continue
                                m = _PROXY_AUTH_RE.search(sraw)
                                if m:
                                    _add(f"proxy:{pid}", m.group(2))
                                elif len(sraw) >= 12 and "://" not in sraw:
                                    _add(f"proxy:{pid}", sraw)
                        notif = sec_data.get("notifications")
                        if isinstance(notif, dict):
                            for fld in (
                                "webhook_url_enc",
                                "signing_secret_enc",
                                "bot_token_enc",
                                "feishu_app_secret_enc",
                                "feishu_verification_token_enc",
                                "feishu_encrypt_key_enc",
                            ):
                                plain, _, unreadable = self.store._inspect_encrypted_field(notif.get(fld))
                                if unreadable:
                                    had_error = True
                                elif plain:
                                    _add(f"notification:{fld}", plain)
                        for fld, lbl in (
                            ("yescaptcha_client_key", "yescaptcha:key"),
                            ("icloud_prime_token", "icloud_prime:token"),
                        ):
                            plain, _, unreadable = self.store._inspect_encrypted_field(sec_data.get(fld))
                            if unreadable:
                                had_error = True
                            elif plain:
                                _add(lbl, plain)
                except Exception:
                    had_error = True
                if not had_error:
                    if isinstance(store_ver, int):
                        with self._known_cache_lock:
                            if getattr(self.store, "secrets_version", None) == store_ver:
                                self._known_cache_ver = store_ver
                                self._known_cache_pairs = list(out)
                else:
                    _logger.warning(
                        "watchdog known-secrets load incomplete; retaining prior cache without advancing version"
                    )
                    # Retain last known complete cache as fallback and leave _known_cache_ver
                    # unchanged so the next call retries loading from the recovered store.
                    with self._known_cache_lock:
                        fallback_pairs = list(self._known_cache_pairs)
                    for lbl, val in fallback_pairs:
                        _add(lbl, val)
            # 4. Active (unreleased, recent) mail verification link tokens only (2s micro-cache).
            # Do NOT load historical 4-8 digit OTPs globally across unrelated runs (prevents false-positive
            # redaction of years/ports like 2026/8080 and cross-run restorable OTP leakage; active runs
            # register their own mail_code/mail_token strictly inside their per-run WatchdogScope).
            try:
                now_mono = time.monotonic()
                cached_mail_links: list[tuple[str, str]] | None = None
                with self._known_cache_lock:
                    if now_mono - self._mail_link_cache_at < 2.0:
                        cached_mail_links = list(self._mail_link_cache_pairs)
                if cached_mail_links is not None:
                    for lbl, val in cached_mail_links:
                        _add(lbl, val)
                elif hasattr(self.store, "_lock") and hasattr(self.store, "_connect"):
                    cutoff = time.time() - 1800.0
                    fresh_links: list[tuple[str, str]] = []
                    with self.store._lock, self.store._connect() as conn:
                        rows = conn.execute(
                            "SELECT last_link FROM mail_leases WHERE status != 'released' AND leased_at >= ? AND last_link != ''",
                            (cutoff,),
                        ).fetchall()
                    for r in rows:
                        link = str(r["last_link"] or "").strip()
                        if link and "?" in link:
                            parsed = urllib.parse.urlsplit(link)
                            for k, vals in urllib.parse.parse_qs(parsed.query).items():
                                if any(tok in k.lower() for tok in ("token", "code", "oob", "sig", "key")):
                                    for v in vals:
                                        if len(v) >= 10:
                                            fresh_links.append(("mail_token", v))
                                            _add("mail_token", v)
                    with self._known_cache_lock:
                        self._mail_link_cache_at = now_mono
                        self._mail_link_cache_pairs = fresh_links
            except Exception:
                pass

        for lbl, val in extra_pairs or []:
            _add(lbl, val)
        return out

    @staticmethod
    def _extract_mail_link_secrets(raw_url: str) -> tuple[str, list[str], list[str]]:
        """Extract `(origin, token_values, email_values)` that Watchdog may redact in a mail link."""
        clean = str(raw_url or "").strip()
        if not clean or "://" not in clean:
            return "", [], []
        try:
            parsed = urllib.parse.urlsplit(clean)
        except ValueError:
            return "", [], []
        scheme = (parsed.scheme or "").lower()
        if scheme not in ("http", "https") or not parsed.netloc:
            return "", [], []
        origin = f"{scheme}://{parsed.netloc.lower()}"

        tokens: list[str] = []
        emails: list[str] = []
        seen_tok: set[str] = set()
        seen_em: set[str] = set()

        def _add_tok(val: str) -> None:
            s = str(val or "").strip()
            if len(s) >= 4 and s not in seen_tok:
                seen_tok.add(s)
                tokens.append(s)

        def _add_em(val: str) -> None:
            s = str(val or "").strip()
            if s and s not in seen_em:
                seen_em.add(s)
                emails.append(s)

        # 1. Capture every exact span that Watchdog's structural/PII detectors would redact from raw_url
        #    (covers JWTs in path/query/fragment, query secrets, Firebase apiKey, embedded emails, etc.).
        for finding in detect_secrets(clean, redact_pii=True):
            val = str(finding.value or "").strip()
            if not val:
                continue
            if finding.placeholder_prefix == "EMAIL":
                _add_em(val)
                for enc in (urllib.parse.quote(val, safe=""), urllib.parse.quote_plus(val)):
                    if enc != val and enc in clean:
                        _add_em(enc)
            else:
                _add_tok(val)

        # 2. Capture both raw and URL-decoded query/fragment auth parameters (e.g. ?code=..., ?oobCode=...).
        for seg in (parsed.query, parsed.fragment):
            if not seg or "=" not in seg:
                continue
            for pair in seg.split("&"):
                if "=" not in pair:
                    continue
                raw_k, raw_v = pair.split("=", 1)
                low_k = urllib.parse.unquote_plus(raw_k).strip().lower()
                dec_v = urllib.parse.unquote_plus(raw_v).strip()
                raw_v_clean = raw_v.strip()
                if "email" in low_k or ("@" in dec_v and "." in dec_v):
                    if "@" in dec_v and "." in dec_v:
                        _add_em(dec_v)
                        if raw_v_clean and raw_v_clean != dec_v:
                            _add_em(raw_v_clean)
                elif any(t in low_k for t in _MAIL_LINK_QUERY_KEYS):
                    if len(raw_v_clean) >= 6:
                        _add_tok(raw_v_clean)
                    if len(dec_v) >= 6:
                        _add_tok(dec_v)

        return origin, tokens, emails

    @classmethod
    def extract_mail_runtime_artifacts(cls, tool_name: str, result: Any) -> dict[str, Any]:
        """Extract structured OTP codes and origin-bound verification/magic links from mail tool results."""
        out: dict[str, Any] = {"codes": [], "links": []}
        if tool_name not in ("mail_wait_verification", "mail_read_messages") or not isinstance(result, dict):
            return out

        msg_dicts: list[dict[str, Any]] = [result]
        single_msg = result.get("message")
        if isinstance(single_msg, dict):
            msg_dicts.append(single_msg)
        many_msgs = result.get("messages")
        if isinstance(many_msgs, list):
            for item in many_msgs:
                if isinstance(item, dict):
                    msg_dicts.append(item)

        seen_codes: set[str] = set()
        seen_urls: set[str] = set()
        raw_urls: list[str] = []

        def _add_code(raw_val: Any) -> None:
            val = str(raw_val or "").strip()
            if len(val) >= 4 and val not in seen_codes:
                seen_codes.add(val)
                out["codes"].append(val)

        def _collect_url(raw_val: Any) -> None:
            u = str(raw_val or "").strip()
            if not u or u in seen_urls or "://" not in u:
                return
            seen_urls.add(u)
            raw_urls.append(u)

        for m in msg_dicts:
            for k in ("primary_code", "code", "verification_code", "otp"):
                _add_code(m.get(k))
            raw_codes = m.get("otp_codes")
            if isinstance(raw_codes, list):
                for c in raw_codes:
                    _add_code(c)
            for k in ("primary_link", "link", "verification_link", "url"):
                _collect_url(m.get(k))
            raw_links = m.get("verification_links")
            if isinstance(raw_links, list):
                for lnk in raw_links:
                    _collect_url(lnk)
            for body_key in ("sanitized_body", "sanitized_preview"):
                body_txt = m.get(body_key)
                if isinstance(body_txt, str) and "://" in body_txt:
                    for found_u in _HTTP_URL_SCAN_RE.findall(body_txt):
                        _collect_url(found_u.rstrip(".,;:'\"!)"))

        for u in raw_urls:
            origin, tokens, emails = cls._extract_mail_link_secrets(u)
            if not origin:
                continue
            matched_codes: list[str] = []
            for c in out["codes"]:
                if c in u or urllib.parse.quote(c, safe="") in u:
                    matched_codes.append(c)
            if tokens or emails or matched_codes:
                out["links"].append(
                    {
                        "url": u,
                        "origin": origin,
                        "tokens": tokens,
                        "emails": emails,
                        "codes": matched_codes,
                    }
                )

        return out

    @classmethod
    def extract_runtime_secrets_from_tool_result(cls, tool_name: str, result: Any) -> list[tuple[str, str]]:
        """Extract transient in-memory tokens/cookies/OTPs from tool outputs for exact matching."""
        found: list[tuple[str, str]] = []
        if not isinstance(result, dict):
            return found

        if tool_name in ("mail_wait_verification", "mail_read_messages"):
            artifacts = cls.extract_mail_runtime_artifacts(tool_name, result)
            seen_pairs: set[tuple[str, str]] = set()
            for code in artifacts["codes"]:
                pair = ("mail_code", code)
                if pair not in seen_pairs:
                    seen_pairs.add(pair)
                    found.append(pair)
            for link_info in artifacts["links"]:
                for tok in link_info["tokens"]:
                    pair = ("mail_token", tok)
                    if pair not in seen_pairs:
                        seen_pairs.add(pair)
                        found.append(pair)

        elif tool_name in ("protocol_http_request", "browser_search_network"):
            headers = result.get("headers") or result.get("response_headers")
            if isinstance(headers, dict):
                for hk, hv in headers.items():
                    low = str(hk or "").lower()
                    if low == "set-cookie":
                        raw_vals = hv if isinstance(hv, list) else [hv]
                        for item in raw_vals:
                            cookie_part = str(item or "").split(";", 1)[0].strip()
                            if "=" in cookie_part:
                                ck, cv = cookie_part.split("=", 1)
                                if len(cv.strip()) >= 8 and _SENSITIVE_COOKIE_NAME_RE.search(ck):
                                    found.append(("cookie", cv.strip()))
                    elif low == "authorization":
                        sv = str(hv or "").strip()
                        parts = sv.split(None, 1)
                        token = parts[1].strip() if len(parts) == 2 else sv
                        if len(token) >= 8:
                            found.append(("token", token))
            cookies = result.get("cookies")
            if isinstance(cookies, dict):
                for ck, cv in cookies.items():
                    scv = str(cv or "").strip()
                    if len(scv) >= 8 and _SENSITIVE_COOKIE_NAME_RE.search(str(ck or "")):
                        found.append(("cookie", scv))
        return found

    def inspect_outbound(
        self,
        payload: Any,
        *,
        scope: WatchdogScope | None = None,
        known_secrets: list[tuple[str, str]] | None = None,
        target: str = "llm",
        field_path: str = "payload",
        source_trust: str = "unknown",
    ) -> tuple[Any, list[OutboundFindingRecord]]:
        cfg = self.get_config()
        active_scope = scope or current_watchdog_scope() or WatchdogScope()
        if known_secrets:
            active_scope.merge_known_secrets(known_secrets)
        try:
            sanitized, findings = sanitize_for_outbound(
                payload,
                scope=active_scope,
                mode=cfg.mode,
                known_secrets=known_secrets,
                redact_pii=cfg.redact_pii,
                field_path=field_path,
                source_trust=source_trust,
            )
        except Exception as exc:
            exc_findings = getattr(exc, "findings", None)
            if isinstance(exc_findings, list) and exc_findings:
                buckets_err: dict[tuple[str, str, str], list[OutboundFindingRecord]] = {}
                for f in exc_findings:
                    buckets_err.setdefault((f.rule_id, f.data_type, f.action), []).append(f)
                for (rule_id, data_type, action), items in buckets_err.items():
                    first = items[0]
                    self.ledger.record(
                        direction="outbound",
                        action=action,
                        rule_id=rule_id,
                        data_type=data_type,
                        target=target,
                        digest_sha256=first.digest_sha256,
                        run_id=active_scope.run_id,
                        mode=cfg.mode,
                        outcome="blocked" if action == "blocked" else "applied",
                        detail={"count": len(items), "field_path": first.field_path},
                    )
            raise
        if findings:
            # Aggregate by `(rule_id, data_type, action)` per request to keep ledger readable.
            buckets: dict[tuple[str, str, str], list[OutboundFindingRecord]] = {}
            for f in findings:
                buckets.setdefault((f.rule_id, f.data_type, f.action), []).append(f)
            for (rule_id, data_type, action), items in buckets.items():
                first = items[0]
                self.ledger.record(
                    direction="outbound",
                    action=action,
                    rule_id=rule_id,
                    data_type=data_type,
                    target=target,
                    digest_sha256=first.digest_sha256,
                    run_id=active_scope.run_id,
                    mode=cfg.mode,
                    outcome="sanitized" if action == "redacted" else "observed",
                    detail={
                        "count": len(items),
                        "field_paths": sorted({x.field_path for x in items})[:8],
                        "placeholders": sorted({x.placeholder for x in items if x.placeholder})[:8],
                    },
                )
        return sanitized, findings

    def isolate_inbound(
        self,
        tool_name: str,
        result: Any,
        *,
        run_id: str = "",
        fetched_at: float | None = None,
    ) -> tuple[Any, list[InboundFinding]]:
        cfg = self.get_config()
        isolated, findings = normalize_and_isolate_external_content(
            tool_name,
            result,
            mode=cfg.mode,
            inbound_isolation=cfg.inbound_isolation,
            fetched_at=fetched_at,
        )
        for f in findings:
            action = "flagged" if (cfg.mode == "audit" or not cfg.inbound_isolation) else "isolated"
            self.ledger.record(
                direction="inbound",
                action=action,
                rule_id=f.rule_id,
                data_type=f.kind,
                target=tool_name,
                digest_sha256=f.digest_sha256,
                run_id=run_id,
                mode=cfg.mode,
                outcome=f.severity,
                detail={"count": f.count, "summary": f.summary},
            )
        return isolated, findings

    def isolate_attachment(
        self,
        filename: str,
        text: str,
        *,
        run_id: str = "",
    ) -> tuple[str, list[InboundFinding]]:
        cfg = self.get_config()
        cleaned, findings = isolate_uploaded_attachment_text(
            filename,
            text,
            mode=cfg.mode,
            inbound_isolation=cfg.inbound_isolation,
        )
        for f in findings:
            action = "flagged" if (cfg.mode == "audit" or not cfg.inbound_isolation) else "isolated"
            self.ledger.record(
                direction="inbound",
                action=action,
                rule_id=f.rule_id,
                data_type=f.kind,
                target=str(filename or "attachment")[:120],
                digest_sha256=f.digest_sha256,
                run_id=run_id,
                mode=cfg.mode,
                outcome=f.severity,
                detail={"count": f.count, "summary": f.summary},
            )
        return cleaned, findings

    def evaluate_gate(
        self,
        tool_name: str,
        args: dict[str, Any] | None,
        *,
        run_id: str = "",
        page_context: dict[str, Any] | None = None,
    ) -> GateDecision:
        cfg = self.get_config()
        decision = evaluate_action_gate(tool_name, args, config=cfg, page_context=page_context)
        should_log = decision.decision != "allow" or cfg.log_allowed
        if should_log:
            action_map = {
                "allow": "allowed",
                "allow_with_notice": "noticed",
                "require_approval": "approval_required",
                "block": "blocked",
                "flag": "flagged",
            }
            self.ledger.record(
                direction="gate",
                action=action_map.get(decision.decision, decision.decision),
                rule_id=decision.rule_id,
                data_type=decision.category,
                target=f"{tool_name}:{decision.target}" if decision.target and decision.target != tool_name else tool_name,
                digest_sha256=secret_digest(f"{tool_name}:{decision.target}:{decision.category}"),
                run_id=run_id,
                mode=cfg.mode,
                outcome=decision.risk_level,
                detail=decision.to_detail(),
            )
        return decision

    def restore_tool_args(
        self,
        tool_name: str,
        args: dict[str, Any],
        *,
        scope: WatchdogScope | None = None,
        run_id: str = "",
        target_context: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        active_scope = scope or current_watchdog_scope()
        if active_scope is None:
            return args
        cfg = self.get_config()
        patched, events = active_scope.restore_for_action(tool_name, args, target_context=target_context)
        for ev in events:
            self.ledger.record(
                direction="outbound",
                action=str(ev.get("action") or "denied_restore"),
                rule_id="WD-RESTORE-CTRL" if ev.get("action") == "restored_controlled" else "WD-RESTORE-DENY",
                data_type=str(ev.get("data_type") or "placeholder"),
                target=f"{tool_name}.{ev.get('field', '')}",
                run_id=run_id or active_scope.run_id,
                mode=cfg.mode,
                outcome="ok" if ev.get("action") == "restored_controlled" else "denied",
                detail={"count": int(ev.get("count") or 0)},
            )
        return patched

    def status(self) -> dict[str, Any]:
        cfg = self.get_config()
        return {
            "enabled": cfg.mode != "audit",
            "mode": cfg.mode,
            "config": cfg.to_dict(),
            "model_can_disable": False,
            "policy_notes": [
                "看门狗策略在宿主控制面强制执行，提示词不是安全边界，模型无法关闭或降级保护。",
                "支持纵深防护（出口敏感值占位脱敏、入站隔离与注入检测、动作门禁与人工审批），不承诺绝对零泄露。",
                "不启用 HTTPS 中间人解密代理，也不对网站做破坏性全站关键词封禁。",
            ],
            "summary": self.ledger.summary(),
            "ledger_health": self.ledger.health(),
        }

    def list_ledger(
        self,
        *,
        direction: str = "",
        action: str = "",
        rule_id: str = "",
        run_id: str = "",
        query: str = "",
        limit: int = 50,
        offset: int = 0,
    ) -> dict[str, Any]:
        return self.ledger.list_events(
            direction=direction,
            action=action,
            rule_id=rule_id,
            run_id=run_id,
            query=query,
            limit=limit,
            offset=offset,
        )
