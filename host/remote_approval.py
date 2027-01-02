"""Short-lived, single-use signed remote action links for mobile HITL & reference approval.

Security invariants:
- ``GET /remote-action/{token}`` is strictly side-effect-free (safe against Telegram / Feishu / WeCom
  link preview crawlers) and sets ``Referrer-Policy: no-referrer`` + ``Cache-Control: no-store``.
- ``POST /api/public/remote-action/{token}`` requires ``X-Remote-Confirm: 1``, verifies the HMAC-bound
  token in constant time, enforces per-IP rate limiting, consumes the token atomically, and never
  grants a workbench session cookie or exposes plaintext secrets.
"""

from __future__ import annotations

import hashlib
import hmac
import html
import json
import secrets
import threading
import time
from dataclasses import dataclass
from typing import Any, Callable

DEFAULT_TOKEN_TTL_SEC = 900.0  # 15 minutes
MAX_ACTIVE_TOKENS = 256


@dataclass
class RemoteActionRecord:
    token_id: str
    mac_hex: str
    event: str  # waiting_for_human | reference_requested
    run_id: str
    exp_ms: int
    created_at: float
    expires_at: float
    request_id: str = ""
    event_seq: int = 0
    consumed: bool = False


def _extract_watchdog_meta(
    pending_ref: dict[str, Any],
) -> tuple[bool, bool, str, str, str, str, str, str]:
    """Return `(is_cvv, is_watchdog, ref_kind, rule_id, risk_level, risk_note, action_target, reason_text)`."""
    detail = pending_ref.get("detail") if isinstance(pending_ref.get("detail"), dict) else {}
    tool_name = str(pending_ref.get("tool") or "")
    raw_kind = str(pending_ref.get("kind") or "vault")
    is_cvv = tool_name == "vault_card_cvv"
    is_watchdog = raw_kind == "watchdog" or tool_name.startswith("watchdog")
    ref_kind = "watchdog" if is_watchdog else raw_kind
    wd_rule = str(detail.get("rule_id") or "").strip() if is_watchdog else ""
    wd_level = str(detail.get("risk_level") or "").strip() if is_watchdog else ""
    wd_note = (
        str(detail.get("risk_note") or detail.get("reason") or detail.get("summary") or "").strip()
        if is_watchdog
        else ""
    )
    wd_target = str(detail.get("target") or pending_ref.get("target") or "").strip() if is_watchdog else ""
    if is_cvv:
        reason_text = "AI 请求一次性读取银行卡安全码（CVV）"
    elif is_watchdog:
        if wd_rule and wd_note:
            reason_text = f"系统看门狗拦截到高风险动作（{wd_rule}）：{wd_note}；本次确认仅对当前动作生效。"
        elif wd_note:
            reason_text = f"系统看门狗拦截到高风险动作：{wd_note}；本次确认仅对当前动作生效。"
        elif wd_rule:
            reason_text = f"系统看门狗拦截到高风险动作（{wd_rule}）；本次确认仅对当前动作生效。"
        else:
            reason_text = "检测到高风险动作，请人工确认是否仅本次放行。"
    else:
        reason_text = "AI 请求在当前会话中受控引用该条目。"
    return is_cvv, is_watchdog, ref_kind, wd_rule, wd_level, wd_note, wd_target, reason_text


class RemoteActionValidationError(ValueError):
    """Retryable input validation error: the single-use token was NOT consumed."""


def _clean_hitl_options(raw_opts: Any) -> list[dict[str, str]]:
    clean_opts: list[dict[str, str]] = []
    if isinstance(raw_opts, list):
        for item in raw_opts[:12]:
            if isinstance(item, dict):
                val = str(item.get("value") or item.get("label") or "").strip()
                lbl = str(item.get("label") or val).strip()
                if val:
                    # Preserve full option value (engine cap = 200) so long values never collide; truncate display label only.
                    clean_opts.append({"value": val[:200], "label": lbl[:120]})
            elif isinstance(item, str) and item.strip():
                raw_s = item.strip()
                clean_opts.append({"value": raw_s[:200], "label": raw_s[:120]})
    return clean_opts


def _external_sanitizer(orchestrator: Any, run: Any) -> Callable[[Any, int], str]:
    factory = getattr(orchestrator, "_external_sanitizer", None)
    if callable(factory):
        return factory(run)
    sanitize = getattr(orchestrator, "_sanitize_for_external", None)
    if callable(sanitize):
        return lambda value, limit: sanitize(str(value or ""), run, limit=limit)
    return lambda value, limit: str(value or "")[:limit]


class RemoteApprovalManager:
    """Manage ephemeral single-use tokens for mobile human-in-the-loop actions."""

    def __init__(
        self,
        *,
        signing_key: bytes | None = None,
        ttl_sec: float = DEFAULT_TOKEN_TTL_SEC,
        orchestrator: Any = None,
    ) -> None:
        self._key = signing_key if signing_key and len(signing_key) >= 16 else secrets.token_bytes(32)
        self._ttl_sec = max(60.0, min(float(ttl_sec), 3600.0))
        self._orchestrator = orchestrator
        self._lock = threading.RLock()
        self._records: dict[str, RemoteActionRecord] = {}
        self._fail_window: dict[str, list[float]] = {}

    def bind_orchestrator(self, orchestrator: Any) -> None:
        self._orchestrator = orchestrator

    def inspect_records(self, *, now: float | None = None) -> dict[str, Any]:
        """Return a read-only summary of active, expired, consumed approval tokens and stale rate-limit windows."""
        ts = time.time() if now is None else float(now)
        with self._lock:
            total = len(self._records)
            active = 0
            expired = 0
            consumed = 0
            oldest_expired_age = 0.0
            samples: list[dict[str, Any]] = []
            for rec in self._records.values():
                if rec.consumed:
                    consumed += 1
                    if len(samples) < 10:
                        samples.append(
                            {
                                "token_prefix": rec.token_id[:8],
                                "run_id": rec.run_id,
                                "event": rec.event,
                                "reason": "consumed",
                                "age_sec": round(max(0.0, ts - rec.created_at), 1),
                            }
                        )
                elif rec.expires_at <= ts:
                    expired += 1
                    exp_age = max(0.0, ts - rec.expires_at)
                    if exp_age > oldest_expired_age:
                        oldest_expired_age = exp_age
                    if len(samples) < 10:
                        samples.append(
                            {
                                "token_prefix": rec.token_id[:8],
                                "run_id": rec.run_id,
                                "event": rec.event,
                                "reason": "expired",
                                "expired_sec": round(exp_age, 1),
                            }
                        )
                else:
                    active += 1
            rate_keys = len(self._fail_window)
            stale_rate_keys = sum(
                1 for vals in self._fail_window.values() if not vals or (ts - vals[-1]) >= 60.0
            )
        return {
            "total": total,
            "active": active,
            "expired": expired,
            "consumed": consumed,
            "reclaimable": expired + consumed + stale_rate_keys,
            "oldest_expired_age_sec": round(oldest_expired_age, 1),
            "rate_limit_keys": rate_keys,
            "stale_rate_limit_keys": stale_rate_keys,
            "samples": samples,
        }

    def snapshot_reclaimable_targets(self, *, now: float | None = None) -> dict[str, list[str]]:
        """Return exact IDs of currently expired/consumed tokens and stale rate-limit keys for preview snapshots."""
        ts = time.time() if now is None else float(now)
        with self._lock:
            token_ids = [
                tid
                for tid, rec in self._records.items()
                if rec.consumed or rec.expires_at <= ts
            ]
            rate_limit_keys = [
                k
                for k, vals in self._fail_window.items()
                if not vals or (ts - vals[-1]) >= 60.0
            ]
        return {
            "token_ids": token_ids,
            "rate_limit_keys": rate_limit_keys,
        }

    def prune_expired(
        self,
        *,
        now: float | None = None,
        target_token_ids: set[str] | list[str] | None = None,
        target_rate_limit_keys: set[str] | list[str] | None = None,
    ) -> dict[str, Any]:
        """Reclaim expired/consumed approval records and stale rate-limit windows.

        When ``target_token_ids`` or ``target_rate_limit_keys`` is provided (exact preview snapshot mode),
        ONLY those explicitly snapshotted records/keys are eligible; newly expired records added after
        the preview are never deleted.
        """
        ts = time.time() if now is None else float(now)
        exact = target_token_ids is not None or target_rate_limit_keys is not None
        skipped_state_changed: list[str] = []
        with self._lock:
            pruned_consumed = 0
            pruned_expired = 0
            pruned_rl = 0
            if exact:
                for tid in list(target_token_ids or ()):
                    rec = self._records.get(tid)
                    if rec is None:
                        skipped_state_changed.append(f"token:{tid[:8]}")
                        continue
                    if rec.consumed:
                        self._records.pop(tid, None)
                        pruned_consumed += 1
                    elif rec.expires_at <= ts:
                        self._records.pop(tid, None)
                        pruned_expired += 1
                    else:
                        skipped_state_changed.append(f"token:{tid[:8]}")
                for k in list(target_rate_limit_keys or ()):
                    vals = self._fail_window.get(k)
                    if vals is None:
                        skipped_state_changed.append(f"rate_limit:{k[:24]}")
                        continue
                    if not vals or (ts - vals[-1]) >= 60.0:
                        self._fail_window.pop(k, None)
                        pruned_rl += 1
                    else:
                        skipped_state_changed.append(f"rate_limit:{k[:24]}")
            else:
                for tid, rec in list(self._records.items()):
                    if rec.consumed:
                        self._records.pop(tid, None)
                        pruned_consumed += 1
                    elif rec.expires_at <= ts:
                        self._records.pop(tid, None)
                        pruned_expired += 1
                before_rl = len(self._fail_window)
                self._prune_fail_window_unlocked(ts)
                pruned_rl = max(0, before_rl - len(self._fail_window))
            remaining = len(self._records)
        return {
            "pruned_records": pruned_consumed + pruned_expired,
            "pruned_consumed": pruned_consumed,
            "pruned_expired": pruned_expired,
            "pruned_rate_limit_keys": pruned_rl,
            "remaining_active": remaining,
            "skipped_state_changed": skipped_state_changed,
        }

    def _compute_mac(
        self,
        token_id: str,
        event: str,
        run_id: str,
        exp_ms: int,
        request_id: str = "",
        event_seq: int = 0,
    ) -> str:
        msg = f"jh-ract-v1|{token_id}|{event}|{run_id}|{exp_ms}|{request_id}|{event_seq}".encode("utf-8")
        return hmac.new(self._key, msg, hashlib.sha256).hexdigest()[:32]

    def _prune_unlocked(self, now: float) -> None:
        expired = [
            tid for tid, rec in self._records.items()
            if rec.consumed or rec.expires_at <= now
        ]
        for tid in expired:
            self._records.pop(tid, None)
        if len(self._records) >= MAX_ACTIVE_TOKENS:
            oldest = sorted(self._records.values(), key=lambda r: r.created_at)[: len(self._records) - MAX_ACTIVE_TOKENS + 1]
            for r in oldest:
                self._records.pop(r.token_id, None)

    def _prune_fail_window_unlocked(self, now: float) -> None:
        stale = [k for k, vals in self._fail_window.items() if not vals or (now - vals[-1]) >= 60.0]
        for k in stale:
            self._fail_window.pop(k, None)
        if len(self._fail_window) > 2048:
            oldest = sorted(self._fail_window.items(), key=lambda kv: kv[1][-1] if kv[1] else 0.0)[
                : len(self._fail_window) - 2048
            ]
            for k, _ in oldest:
                self._fail_window.pop(k, None)

    def check_rate_limit(self, client_ip: str, *, bucket: str = "remote") -> bool:
        ip = f"{bucket}:{(client_ip or 'unknown').strip()[:80]}"
        now = time.time()
        with self._lock:
            existing = self._fail_window.get(ip)
            if not existing:
                return True
            recent = [ts for ts in existing if now - ts < 60.0]
            if not recent:
                self._fail_window.pop(ip, None)
                return True
            self._fail_window[ip] = recent
            return len(recent) < 15

    def _record_failure_unlocked(self, client_ip: str, now: float, *, bucket: str = "remote") -> None:
        ip = f"{bucket}:{(client_ip or 'unknown').strip()[:80]}"
        recent = [ts for ts in self._fail_window.get(ip, []) if now - ts < 60.0]
        recent.append(now)
        self._fail_window[ip] = recent[-30:]
        if len(self._fail_window) > 2048:
            self._prune_fail_window_unlocked(now)

    def record_failure(self, client_ip: str, *, bucket: str = "remote") -> None:
        now = time.time()
        with self._lock:
            self._record_failure_unlocked(client_ip, now, bucket=bucket)

    def mint_token(
        self,
        *,
        event: str,
        run_id: str,
        request_id: str = "",
        event_seq: int = 0,
    ) -> str:
        clean_ev = (event or "").strip()
        clean_run = (run_id or "").strip()
        clean_req_id = (request_id or "").strip()[:120]
        clean_seq = max(0, int(event_seq or 0))
        if clean_ev not in ("waiting_for_human", "reference_requested") or not clean_run:
            return ""
        now = time.time()
        exp = now + self._ttl_sec
        exp_ms = int(exp * 1000)
        exp_exact = exp_ms / 1000.0
        token_id = secrets.token_urlsafe(18)
        mac_hex = self._compute_mac(token_id, clean_ev, clean_run, exp_ms, clean_req_id, clean_seq)
        with self._lock:
            self._prune_unlocked(now)
            self._records[token_id] = RemoteActionRecord(
                token_id=token_id,
                mac_hex=mac_hex,
                event=clean_ev,
                run_id=clean_run,
                exp_ms=exp_ms,
                created_at=now,
                expires_at=exp_exact,
                request_id=clean_req_id,
                event_seq=clean_seq,
            )
        return f"{token_id}.{exp_ms}.{mac_hex}"

    def build_card_context(
        self, event: str, run_id: str, _cfg: dict[str, Any] | None = None,
        *, sanitizer: Callable[[Any, int], str] | None = None,
    ) -> dict[str, Any]:
        """Mint a single-use token and return non-secret card metadata for IM interactive cards."""
        if event not in ("waiting_for_human", "reference_requested") or not run_id:
            return {}
        req_id = ""
        ev_seq = 0
        orch = self._orchestrator
        run = orch.active_runs.get(run_id) if orch is not None else None
        if run is None:
            return {}
        if event == "reference_requested":
            pref = getattr(run, "pending_reference", None)
            if not isinstance(pref, dict) or not pref.get("request_id") or pref.get("resolved"):
                return {}
            req_id = str(pref.get("request_id") or "").strip()
            detail = pref.get("detail") if isinstance(pref.get("detail"), dict) else {}
            is_cvv, is_watchdog, ref_kind, wd_rule, wd_level, wd_note, wd_target, reason_text = _extract_watchdog_meta(pref)
            tok = self.mint_token(event=event, run_id=run_id, request_id=req_id, event_seq=0)
            if not tok:
                return {}
            _s = sanitizer or _external_sanitizer(orch, run)
            return {
                "token": tok,
                "mode": "reference",
                "request_id": req_id,
                "ref_kind": ref_kind,
                "is_cvv": is_cvv,
                "is_watchdog": is_watchdog,
                "allow_session_scope": not (is_cvv or is_watchdog),
                "target_label": _s(pref.get("label") or pref.get("target") or "", 120),
                "site": _s(detail.get("site") or detail.get("origin") or "", 120),
                "rule_id": _s(wd_rule, 64),
                "risk_level": _s(wd_level, 24),
                "risk_note": _s(wd_note, 400),
                "action_target": _s(wd_target, 160),
                "reason_text": _s(reason_text, 400),
            }

        wait_meta: dict[str, Any] = {}
        for ev in reversed(getattr(run, "events", []) or []):
            if isinstance(ev, dict) and ev.get("kind") in ("human_wait", "waiting_for_human"):
                wait_meta = ev
                break
        if wait_meta.get("manual_takeover"):
            return {}
        ev_seq = int(wait_meta.get("event_seq") or 0)
        if wait_meta.get("secret"):
            return {"mode": "human_wait", "secret": True}
        tok = self.mint_token(event=event, run_id=run_id, request_id="", event_seq=ev_seq)
        if not tok:
            return {}
        _s = sanitizer or _external_sanitizer(orch, run)
        raw_opts = _clean_hitl_options(wait_meta.get("options"))
        clean_opts = [
            {"value": o["value"], "label": _s(o["label"], 120)}
            for o in raw_opts
            if _s(o["value"], 200) == o["value"]
        ]
        options_redacted_all = bool(raw_opts) and not clean_opts
        hitl_kind = str(wait_meta.get("hitl_kind") or "").strip().lower()
        return {
            "token": tok,
            "mode": "human_wait",
            "hitl_kind": hitl_kind,
            "input_mode": str(wait_meta.get("input_mode") or "code"),
            "message": _s(wait_meta.get("reason") or wait_meta.get("message") or "任务暂停，等待输入验证码或确认指令。", 600),
            "options": clean_opts,
            "options_redacted_all": options_redacted_all,
            "allow_custom": bool(wait_meta.get("allow_custom", True)),
            "allow_skip": bool(wait_meta.get("allow_skip", True)),
            "secret": False,
            "skip_label": _s(wait_meta.get("skip_label") or "", 40).strip(),
            "cancel_label": _s(wait_meta.get("cancel_label") or "", 40).strip(),
            "submit_label": _s(wait_meta.get("submit_label") or "", 40).strip(),
        }

    def build_action_url(self, event: str, run_id: str, cfg: dict[str, Any]) -> str:
        if event not in ("waiting_for_human", "reference_requested") or not run_id:
            return ""
        # Feishu/Lark Self-Built App approvals enforce operator allowlists on card callbacks;
        # do not mint anonymous webpage links that bypass that identity check.
        if (
            str(cfg.get("channel") or "").strip().lower() == "feishu"
            and str(cfg.get("feishu_mode") or "webhook").strip().lower() == "app"
        ):
            return ""
        if not cfg.get("remote_action_enabled", True):
            return ""
        base = str(cfg.get("public_base_url") or "").strip().rstrip("/")
        if not base or not base.startswith(("http://", "https://")):
            return ""
        req_id = ""
        ev_seq = 0
        orch = self._orchestrator
        if orch is not None:
            run = orch.active_runs.get(run_id)
            if run is not None:
                if event == "reference_requested":
                    pref = getattr(run, "pending_reference", None)
                    if isinstance(pref, dict):
                        req_id = str(pref.get("request_id") or "").strip()
                elif event == "waiting_for_human":
                    for ev in reversed(getattr(run, "events", []) or []):
                        if isinstance(ev, dict) and ev.get("kind") in ("human_wait", "waiting_for_human"):
                            if ev.get("manual_takeover"):
                                return ""
                            ev_seq = int(ev.get("event_seq") or 0)
                            break
        tok = self.mint_token(event=event, run_id=run_id, request_id=req_id, event_seq=ev_seq)
        if not tok:
            return ""
        return f"{base}/remote-action/{tok}"

    def _verify_raw_token_unlocked(self, raw_token: str, now: float) -> RemoteActionRecord | None:
        parts = (raw_token or "").strip().split(".")
        if len(parts) != 3:
            return None
        token_id, exp_str, mac_given = parts
        if not token_id or not exp_str.isdigit() or len(mac_given) != 32:
            return None
        exp_ms_given = int(exp_str)
        rec = self._records.get(token_id)
        if rec is None or rec.consumed or rec.expires_at <= now or exp_ms_given != rec.exp_ms:
            return None
        expected_mac = self._compute_mac(
            rec.token_id, rec.event, rec.run_id, exp_ms_given, rec.request_id, rec.event_seq
        )
        if not hmac.compare_digest(mac_given, expected_mac) or not hmac.compare_digest(mac_given, rec.mac_hex):
            return None
        return rec

    def inspect_pending_state(self, raw_token: str, orchestrator: Any) -> dict[str, Any] | None:
        now = time.time()
        with self._lock:
            self._prune_unlocked(now)
            rec = self._verify_raw_token_unlocked(raw_token, now)
            if rec is None:
                return None
            run_id = rec.run_id
            ev_kind = rec.event
            bound_req_id = rec.request_id
            bound_ev_seq = rec.event_seq
            expires_at = rec.expires_at

        run = orchestrator.active_runs.get(run_id) if orchestrator is not None else None
        if run is None:
            return {
                "valid": True,
                "active": False,
                "event": ev_kind,
                "run_id": run_id,
                "reason": "该任务已结束或已被其他终端处理",
            }

        # Inspect latest waiting_for_human or reference_request state without exposing any secrets,
        # strictly enforcing token event-kind and request_id / event_seq binding!
        pending_ref = getattr(run, "pending_reference", None)
        has_pending_ref = bool(
            isinstance(pending_ref, dict) and pending_ref.get("request_id") and not pending_ref.get("resolved")
        )

        if ev_kind == "reference_requested":
            if not has_pending_ref:
                return {
                    "valid": True,
                    "active": False,
                    "event": ev_kind,
                    "run_id": run_id,
                    "reason": "该授权请求已被处理或已过期",
                }
            cur_req_id = str(pending_ref.get("request_id") or "")
            if bound_req_id and cur_req_id != bound_req_id:
                return {
                    "valid": True,
                    "active": False,
                    "event": ev_kind,
                    "run_id": run_id,
                    "reason": "该授权请求已被处理，当前等待的是新的授权请求",
                }
            detail = pending_ref.get("detail") if isinstance(pending_ref.get("detail"), dict) else {}
            is_cvv, is_watchdog, ref_kind, wd_rule, wd_level, wd_note, wd_target, reason_text = _extract_watchdog_meta(pending_ref)
            _s = _external_sanitizer(orchestrator, run)
            return {
                "valid": True,
                "active": True,
                "mode": "reference",
                "run_id": run_id,
                "title": _s(getattr(run, "title", "") or "任务授权确认", 160),
                "request_id": cur_req_id,
                "ref_kind": ref_kind,
                "allow_session_scope": not (is_cvv or is_watchdog),
                "target_label": _s(pending_ref.get("label") or pending_ref.get("target") or "", 120),
                "site": _s(detail.get("site") or detail.get("origin") or "", 120),
                "rule_id": _s(wd_rule, 64),
                "risk_level": _s(wd_level, 24),
                "risk_note": _s(wd_note, 400),
                "action_target": _s(wd_target, 160),
                "reason_text": _s(reason_text, 400),
                "expires_at": expires_at,
            }

        # ev_kind == "waiting_for_human": NEVER match if a reference approval is what's actually pending!
        if getattr(run, "status", "") == "waiting_for_human" and not has_pending_ref:
            wait_meta: dict[str, Any] = {}
            for ev in reversed(getattr(run, "events", []) or []):
                if isinstance(ev, dict) and ev.get("kind") in ("human_wait", "waiting_for_human"):
                    wait_meta = ev
                    break
            cur_ev_seq = int(wait_meta.get("event_seq") or 0)
            if bound_ev_seq > 0 and cur_ev_seq != bound_ev_seq:
                return {
                    "valid": True,
                    "active": False,
                    "event": ev_kind,
                    "run_id": run_id,
                    "reason": "该人工等待步骤已被处理，请查看最新通知链接",
                }
            _s = _external_sanitizer(orchestrator, run)
            raw_opts = _clean_hitl_options(wait_meta.get("options"))
            clean_opts = [
                {"value": o["value"], "label": _s(o["label"], 120)}
                for o in raw_opts
                if _s(o["value"], 200) == o["value"]
            ]
            options_redacted_all = bool(raw_opts) and not clean_opts
            return {
                "valid": True,
                "active": True,
                "mode": "human_wait",
                "run_id": run_id,
                "title": _s(getattr(run, "title", "") or "人工协助处理", 160),
                "hitl_kind": str(wait_meta.get("hitl_kind") or ""),
                "input_mode": str(wait_meta.get("input_mode") or "code"),
                "message": _s(wait_meta.get("reason") or wait_meta.get("message") or "任务暂停，等待输入验证码或确认指令。", 600),
                "options": clean_opts,
                "options_redacted_all": options_redacted_all,
                "allow_custom": bool(wait_meta.get("allow_custom", True)),
                "allow_skip": bool(wait_meta.get("allow_skip", True)),
                "secret": bool(wait_meta.get("secret", False)),
                "expires_at": expires_at,
            }

        return {
            "valid": True,
            "active": False,
            "event": ev_kind,
            "run_id": run_id,
            "reason": "当前任务已继续执行，无需重复操作",
        }

    async def submit_action(
        self,
        raw_token: str,
        payload: dict[str, Any],
        *,
        orchestrator: Any,
        store: Any = None,
        client_ip: str = "",
    ) -> dict[str, Any]:
        now = time.time()
        with self._lock:
            self._prune_unlocked(now)
            rec = self._verify_raw_token_unlocked(raw_token, now)
            if rec is None:
                self._record_failure_unlocked(client_ip, now)
                raise PermissionError("审批链接无效、已过期或已使用")
            run_id = rec.run_id
            ev_kind = rec.event
            bound_req_id = rec.request_id
            bound_ev_seq = rec.event_seq

        state = self.inspect_pending_state_for_run(
            run_id,
            orchestrator,
            expected_event=ev_kind,
            expected_request_id=bound_req_id,
            expected_event_seq=bound_ev_seq,
        )
        if not state.get("active"):
            raise ValueError(str(state.get("reason") or "该任务当前不处于等待处理状态"))

        if state.get("mode") == "reference":
            decision = str(payload.get("decision") or "").strip().lower()
            if decision not in ("approve", "deny", "reject"):
                raise RemoteActionValidationError("无效的授权操作，请明确选择允许或拒绝")
            client_req_id = str(payload.get("request_id") or "").strip()
            live_req_id = str(state.get("request_id") or "")
            if client_req_id and client_req_id != live_req_id:
                raise ValueError("当前授权请求已变更，请刷新页面后重新确认")
            raw_scope = str(payload.get("scope") or "once").strip().lower()
            scope = "session" if raw_scope in ("session", "run") and state.get("allow_session_scope", True) else "once"
        else:
            raw_scope = ""
            action = str(payload.get("action") or "").strip().lower()
            if action not in ("submit", "confirm", "skip", "cancel"):
                raise RemoteActionValidationError("无效的人工协助指令")
            if action == "skip" and state.get("allow_skip") is False:
                raise RemoteActionValidationError("当前步骤不允许跳过，请选择选项或提交说明")
            note = str(payload.get("note") or "").strip()[:500]
            custom_text = str(payload.get("custom_text") or "").strip()[:500]
            raw_sel = payload.get("selected")
            if raw_sel is not None and not isinstance(raw_sel, list):
                raise RemoteActionValidationError("选项参数格式无效")
            if isinstance(raw_sel, list) and len(raw_sel) > 12:
                raise RemoteActionValidationError("最多允许选择 12 个选项")
            selected = [str(x).strip()[:200] for x in (raw_sel or []) if str(x).strip()]
            state_opts = state.get("options") if isinstance(state.get("options"), list) else []
            allowed_opt_vals = {str(o.get("value") or "").strip() for o in state_opts if isinstance(o, dict) and str(o.get("value") or "").strip()}
            hitl_kind = str(state.get("hitl_kind") or "").strip().lower()
            is_multi = hitl_kind == "multi_choice"
            allow_custom = bool(state.get("allow_custom", True))
            options_redacted_all = bool(state.get("options_redacted_all", False))
            if action in ("submit", "confirm"):
                if options_redacted_all and not allow_custom:
                    raise RemoteActionValidationError("选项包含敏感信息，请返回 Jinghong 工作台处理此步骤")
                if allowed_opt_vals or hitl_kind in ("choice", "multi_choice"):
                    if not allow_custom and (note or custom_text):
                        raise RemoteActionValidationError("当前步骤不允许自定义输入，请从给定选项中选择")
                    if selected and any(s not in allowed_opt_vals for s in selected):
                        raise RemoteActionValidationError("所选选项无效，请重新选择")
                    if not is_multi and len(selected) > 1:
                        raise RemoteActionValidationError("当前步骤仅支持单选")
                    if not selected and not (allow_custom and (note or custom_text)):
                        raise RemoteActionValidationError("请先选择至少一个选项或填写说明")

        # Atomically consume single-use token only AFTER validating mode, request_id, and payload
        with self._lock:
            rec_commit = self._verify_raw_token_unlocked(raw_token, time.time())
            if rec_commit is None:
                self._record_failure_unlocked(client_ip, time.time())
                raise PermissionError("审批链接无效、已过期或已使用")
            rec_commit.consumed = True

        if state.get("mode") == "reference":
            eff_req_decision = "deny" if decision in ("deny", "reject") else "approve"
            res = orchestrator.resolve_reference_approval(
                run_id,
                decision=eff_req_decision,
                scope=scope,
                request_id=live_req_id,
            )
            eff_decision = str((res or {}).get("decision") or eff_req_decision)
            eff_scope = str((res or {}).get("scope") or (scope if eff_decision == "approve" else "once"))
            if store is not None:
                store.log_audit(
                    "remote_action",
                    "reference_decision",
                    {
                        "run_id": run_id,
                        "request_id": live_req_id,
                        "decision": eff_decision,
                        "scope": eff_scope,
                        "requested_scope": raw_scope or scope,
                        "ip": client_ip[:64],
                    },
                )
            return {"ok": True, "mode": "reference", "result": res}

        note = str(payload.get("note") or "").strip()[:500]
        raw_sel = payload.get("selected")
        selected = [str(x).strip()[:200] for x in (raw_sel or [])[:12] if str(x).strip()] if isinstance(raw_sel, list) else []
        custom_text = str(payload.get("custom_text") or "").strip()[:500]
        res = orchestrator.resume_from_human(
            run_id,
            note=note,
            action=action,
            selected=selected,
            custom_text=custom_text,
        )
        if store is not None:
            store.log_audit(
                "remote_action",
                "human_resume",
                {"run_id": run_id, "action": action, "ip": client_ip[:64]},
            )
        return {"ok": True, "mode": "human_wait", "result": res}

    @staticmethod
    def inspect_pending_state_for_run(
        run_id: str,
        orchestrator: Any,
        *,
        expected_event: str = "",
        expected_request_id: str = "",
        expected_event_seq: int = 0,
    ) -> dict[str, Any]:
        run = orchestrator.active_runs.get(run_id) if orchestrator is not None else None
        if run is None:
            return {"active": False, "reason": "任务已结束"}
        pending_ref = getattr(run, "pending_reference", None)
        has_pending_ref = bool(
            isinstance(pending_ref, dict) and pending_ref.get("request_id") and not pending_ref.get("resolved")
        )
        if expected_event == "reference_requested":
            if not has_pending_ref:
                return {"active": False, "reason": "授权请求已被处理或已过期"}
            cur_req_id = str(pending_ref.get("request_id") or "")
            if expected_request_id and cur_req_id != expected_request_id:
                return {"active": False, "reason": "该授权请求已被处理"}
            is_cvv = pending_ref.get("tool") == "vault_card_cvv"
            is_watchdog = pending_ref.get("kind") == "watchdog" or str(pending_ref.get("tool") or "").startswith("watchdog")
            return {
                "active": True,
                "mode": "reference",
                "request_id": cur_req_id,
                "allow_session_scope": not (is_cvv or is_watchdog),
            }
        if expected_event == "waiting_for_human":
            if has_pending_ref or getattr(run, "status", "") != "waiting_for_human":
                return {"active": False, "reason": "该人工等待步骤已结束或状态已变更"}
            latest_wait: dict[str, Any] = {}
            for ev in reversed(getattr(run, "events", []) or []):
                if isinstance(ev, dict) and ev.get("kind") in ("human_wait", "waiting_for_human"):
                    latest_wait = ev
                    break
            if expected_event_seq > 0:
                cur_seq = int(latest_wait.get("event_seq") or 0)
                if cur_seq != expected_event_seq:
                    return {"active": False, "reason": "该人工等待步骤已被处理"}
            _s = _external_sanitizer(orchestrator, run)
            raw_opts = _clean_hitl_options(latest_wait.get("options"))
            clean_opts = [
                {"value": o["value"], "label": _s(o["label"], 120)}
                for o in raw_opts
                if _s(o["value"], 200) == o["value"]
            ]
            return {
                "active": True,
                "mode": "human_wait",
                "hitl_kind": str(latest_wait.get("hitl_kind") or "").strip().lower(),
                "allow_skip": bool(latest_wait.get("allow_skip", True)),
                "allow_custom": bool(latest_wait.get("allow_custom", True)),
                "options": clean_opts,
                "options_redacted_all": bool(raw_opts) and not clean_opts,
            }
        if has_pending_ref:
            is_cvv = pending_ref.get("tool") == "vault_card_cvv"
            is_watchdog = pending_ref.get("kind") == "watchdog" or str(pending_ref.get("tool") or "").startswith("watchdog")
            return {
                "active": True,
                "mode": "reference",
                "request_id": str(pending_ref.get("request_id") or ""),
                "allow_session_scope": not (is_cvv or is_watchdog),
            }
        if getattr(run, "status", "") == "waiting_for_human":
            latest_wait = {}
            for ev in reversed(getattr(run, "events", []) or []):
                if isinstance(ev, dict) and ev.get("kind") in ("human_wait", "waiting_for_human"):
                    latest_wait = ev
                    break
            _s = _external_sanitizer(orchestrator, run)
            raw_opts = _clean_hitl_options(latest_wait.get("options"))
            clean_opts = [
                {"value": o["value"], "label": _s(o["label"], 120)}
                for o in raw_opts
                if _s(o["value"], 200) == o["value"]
            ]
            return {
                "active": True,
                "mode": "human_wait",
                "hitl_kind": str(latest_wait.get("hitl_kind") or "").strip().lower(),
                "allow_skip": bool(latest_wait.get("allow_skip", True)),
                "allow_custom": bool(latest_wait.get("allow_custom", True)),
                "options": clean_opts,
                "options_redacted_all": bool(raw_opts) and not clean_opts,
            }
        return {"active": False, "reason": "任务已恢复运行"}


def render_mobile_approval_html(raw_token: str, state: dict[str, Any] | None) -> str:
    """Render a self-contained, strict-CSP, XSS-safe mobile HTML page for remote approval."""
    esc = html.escape
    if not state or not state.get("valid"):
        body_html = (
            "<div class='card'><h1>链接无效或已过期</h1>"
            "<p class='muted'>该快捷处理链接已超过 15 分钟有效期或已被使用，请前往工作台查看最新状态。</p></div>"
        )
        boot_json = "{}"
    elif not state.get("active"):
        body_html = (
            f"<div class='card'><h1>无需处理</h1>"
            f"<p class='muted'>{esc(str(state.get('reason') or '该任务已被处理'))}</p></div>"
        )
        boot_json = "{}"
    else:
        title = esc(str(state.get("title") or "Jinghong 远程处理"))
        if state.get("mode") == "reference":
            ref_kind_val = str(state.get("ref_kind") or "")
            kind_lbl = (
                "保险库凭据"
                if ref_kind_val == "vault"
                else (
                    "系统看门狗"
                    if ref_kind_val == "watchdog"
                    else ("源码库脚本" if ref_kind_val == "source" else "研究文档")
                )
            )
            target_lbl = esc(str(state.get("target_label") or "-"))
            site_lbl = esc(str(state.get("site") or "通用"))
            reason_lbl = esc(str(state.get("reason_text") or "AI 请求在当前任务中受控引用该条目。"))
            session_btn = (
                '<button type="button" class="btn" data-ref="approve" data-scope="session">本会话内允许</button>'
                if state.get("allow_session_scope", True)
                else ""
            )
            body_html = f"""
            <div class="card" id="act-card">
              <div class="badge">授权请求 · {esc(kind_lbl)}</div>
              <h1>{title}</h1>
              <p class="desc">{reason_lbl}</p>
              <div class="meta"><div><span>目标：</span><b>{target_lbl}</b></div><div><span>站点：</span><b>{site_lbl}</b></div></div>
              <div class="btn-col">
                <button type="button" class="btn primary" data-ref="approve" data-scope="once">仅本次允许（推荐）</button>
                {session_btn}
                <button type="button" class="btn danger" data-ref="deny" data-scope="once">拒绝访问</button>
              </div>
              <p id="msg" class="status" role="status"></p>
            </div>
            """
        else:
            msg_lbl = esc(str(state.get("message") or ""))
            opts = state.get("options") or []
            opts_html = ""
            if opts:
                btns = "".join(
                    f'<button type="button" class="opt-btn" data-opt="{esc(str(o["value"]))}">{esc(str(o["label"]))}</button>'
                    for o in opts
                )
                opts_html = f'<div class="opts" id="opts">{btns}</div>'
            allow_custom = bool(state.get("allow_custom", True))
            allow_skip = bool(state.get("allow_skip", True))
            options_redacted_all = bool(state.get("options_redacted_all", False))
            if options_redacted_all and not allow_custom:
                notice_html = '<p class="desc">选项包含敏感信息，已在移动端隐藏；请返回 Jinghong 工作台处理此步骤。</p>'
                skip_html = '<button type="button" class="btn" id="btn-skip">跳过此步</button>' if allow_skip else ""
                body_html = f"""
                <div class="card" id="act-card">
                  <div class="badge">等待人工协助</div>
                  <h1>{title}</h1>
                  <p class="desc">{msg_lbl}</p>
                  {notice_html}
                  {f'<div class="btn-row">{skip_html}</div>' if skip_html else ''}
                  <p id="msg" class="status" role="status"></p>
                </div>
                """
            else:
                input_type = "password" if bool(state.get("secret", False)) else "text"
                autocomplete = "new-password" if input_type == "password" else "one-time-code"
                placeholder = "请输入敏感内容" if input_type == "password" else "输入验证码或补充说明（可选）"
                inp_html = (
                    f'<input id="note-in" class="inp" type="{input_type}" autocomplete="{autocomplete}" placeholder="{placeholder}" />'
                    if (allow_custom or not opts)
                    else ""
                )
                skip_html = '<button type="button" class="btn" id="btn-skip">跳过此步</button>' if allow_skip else ""
                redacted_hint = (
                    '<p class="desc">预设选项包含敏感信息，已在移动端隐藏；您可直接输入自定义说明，或返回 Jinghong 工作台查看。</p>'
                    if options_redacted_all
                    else ""
                )
                body_html = f"""
                <div class="card" id="act-card">
                  <div class="badge">等待人工协助</div>
                  <h1>{title}</h1>
                  <p class="desc">{msg_lbl}</p>
                  {redacted_hint}
                  {opts_html}
                  {inp_html}
                  <div class="btn-row">
                    <button type="button" class="btn primary" id="btn-submit">提交并继续</button>
                    {skip_html}
                  </div>
                  <p id="msg" class="status" role="status"></p>
                </div>
                """
        boot_json = json.dumps(
            {
                "token": raw_token,
                "mode": state.get("mode"),
                "request_id": str(state.get("request_id") or ""),
                "is_multi": str(state.get("hitl_kind") or "").strip().lower() == "multi_choice",
            }
        ).replace("<", "\\u003c")

    return f"""<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width,initial-scale=1,maximum-scale=1" />
<meta name="referrer" content="no-referrer" />
<title>Jinghong · 远程快捷审批</title>
<style>
  :root {{ color-scheme: dark; }}
  * {{ box-sizing: border-box; }}
  body {{ margin: 0; min-height: 100vh; display: flex; align-items: center; justify-content: center; padding: 18px; background: #0c0e14; color: #eceff7; font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif; }}
  .card {{ width: 100%; max-width: 420px; background: #141824; border: 1px solid rgba(255,255,255,0.1); border-radius: 16px; padding: 20px; box-shadow: 0 18px 40px rgba(0,0,0,0.45); }}
  .badge {{ display: inline-block; font-size: 11px; padding: 3px 8px; border-radius: 999px; background: rgba(99,112,245,0.18); color: #9aa6ff; margin-bottom: 10px; }}
  h1 {{ font-size: 17px; margin: 0 0 8px; line-height: 1.35; }}
  .desc, .muted {{ font-size: 13px; line-height: 1.55; color: #a7b0c4; margin: 0 0 14px; white-space: pre-wrap; word-break: break-word; }}
  .meta {{ background: #0f121c; border-radius: 10px; padding: 10px 12px; font-size: 12.5px; margin-bottom: 16px; display: grid; gap: 6px; }}
  .meta span {{ color: #8490a8; }}
  .inp {{ width: 100%; padding: 11px 12px; border-radius: 10px; border: 1px solid rgba(255,255,255,0.16); background: #0c0e14; color: #fff; font-size: 15px; margin-bottom: 12px; outline: none; }}
  .inp:focus {{ border-color: #6d7bf7; }}
  .opts {{ display: flex; flex-wrap: wrap; gap: 8px; margin-bottom: 12px; }}
  .opt-btn {{ padding: 8px 12px; border-radius: 9px; border: 1px solid rgba(255,255,255,0.14); background: #1b2030; color: #dde3f2; font-size: 13px; cursor: pointer; }}
  .opt-btn.active {{ border-color: #6d7bf7; background: rgba(109,123,247,0.22); color: #fff; }}
  .btn-col {{ display: grid; gap: 9px; }}
  .btn-row {{ display: grid; grid-template-columns: 1fr auto; gap: 9px; }}
  .btn {{ padding: 11px 14px; border-radius: 10px; border: 1px solid rgba(255,255,255,0.14); background: #1c2233; color: #eef1fa; font-size: 14px; font-weight: 500; cursor: pointer; }}
  .btn.primary {{ background: #5865f2; border-color: #5865f2; color: #fff; }}
  .btn.danger {{ background: rgba(235,87,87,0.14); border-color: rgba(235,87,87,0.35); color: #ff8a8a; }}
  .btn:disabled {{ opacity: 0.5; cursor: not-allowed; }}
  .status {{ font-size: 12.5px; margin: 12px 0 0; min-height: 18px; color: #7ee2b8; }}
  .status.err {{ color: #ff8a8a; }}
</style>
</head>
<body>
{body_html}
<script>
(() => {{
  const boot = {boot_json};
  if (!boot.token) return;
  const msg = document.getElementById('msg');
  const setStatus = (t, err) => {{ if (!msg) return; msg.textContent = t; msg.className = err ? 'status err' : 'status'; }};
  const lockAll = (dis) => document.querySelectorAll('button,input').forEach((el) => {{ el.disabled = dis; }});
  let selectedOpts = [];
  document.querySelectorAll('.opt-btn').forEach((btn) => {{
    btn.addEventListener('click', () => {{
      const v = btn.getAttribute('data-opt') || '';
      if (boot.is_multi) {{
        const idx = selectedOpts.indexOf(v);
        if (idx >= 0) selectedOpts.splice(idx, 1);
        else if (selectedOpts.length < 12) selectedOpts.push(v);
      }} else {{
        selectedOpts = selectedOpts[0] === v ? [] : [v];
      }}
      document.querySelectorAll('.opt-btn').forEach((b) => b.classList.toggle('active', selectedOpts.includes(b.getAttribute('data-opt') || '')));
    }});
  }});
  async function send(body) {{
    lockAll(true);
    setStatus('正在提交…', false);
    try {{
      const res = await fetch('/api/public/remote-action/' + encodeURIComponent(boot.token), {{
        method: 'POST',
        headers: {{ 'Content-Type': 'application/json', 'X-Remote-Confirm': '1' }},
        body: JSON.stringify(body),
      }});
      const data = await res.json().catch(() => ({{}}));
      if (!res.ok) {{
        setStatus(data.detail || '提交失败', true);
        if (res.status === 400 || res.status === 429) lockAll(false);
        return;
      }}
      setStatus('已成功处理，工作台任务正在继续执行！', false);
    }} catch (e) {{
      setStatus('网络请求失败，请重试', true);
      lockAll(false);
    }}
  }}
  document.querySelectorAll('[data-ref]').forEach((btn) => {{
    btn.addEventListener('click', () => send({{
      decision: btn.getAttribute('data-ref'),
      scope: btn.getAttribute('data-scope') || 'once',
      request_id: boot.request_id || '',
    }}));
  }});
  const subBtn = document.getElementById('btn-submit');
  if (subBtn) subBtn.addEventListener('click', () => {{
    const val = (document.getElementById('note-in') || {{}}).value || '';
    send({{ action: 'submit', note: val, selected: selectedOpts.slice(0, 12) }});
  }});
  const skipBtn = document.getElementById('btn-skip');
  if (skipBtn) skipBtn.addEventListener('click', () => send({{ action: 'skip', note: '' }}));
}})();
</script>
</body>
</html>"""
