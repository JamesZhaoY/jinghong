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
from typing import Any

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

    def check_rate_limit(self, client_ip: str) -> bool:
        ip = (client_ip or "unknown").strip()[:80]
        now = time.time()
        with self._lock:
            recent = [ts for ts in self._fail_window.get(ip, []) if now - ts < 60.0]
            if len(recent) >= 15:
                self._fail_window[ip] = recent
                return False
            self._fail_window[ip] = recent
            return True

    def _record_failure_unlocked(self, client_ip: str, now: float) -> None:
        ip = (client_ip or "unknown").strip()[:80]
        recent = [ts for ts in self._fail_window.get(ip, []) if now - ts < 60.0]
        recent.append(now)
        self._fail_window[ip] = recent[-30:]

    def record_failure(self, client_ip: str) -> None:
        now = time.time()
        with self._lock:
            self._record_failure_unlocked(client_ip, now)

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

    def build_action_url(self, event: str, run_id: str, cfg: dict[str, Any]) -> str:
        if event not in ("waiting_for_human", "reference_requested") or not run_id:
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
            is_cvv = pending_ref.get("tool") == "vault_card_cvv"
            return {
                "valid": True,
                "active": True,
                "mode": "reference",
                "run_id": run_id,
                "title": str(getattr(run, "title", "") or "任务授权确认")[:160],
                "request_id": cur_req_id,
                "ref_kind": str(pending_ref.get("kind") or "vault"),
                "allow_session_scope": not is_cvv,
                "target_label": str(pending_ref.get("label") or pending_ref.get("target") or ""),
                "site": str(detail.get("site") or ""),
                "reason_text": "AI 请求一次性读取银行卡安全码（CVV）" if is_cvv else "AI 请求在当前会话中受控引用该条目。",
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
            raw_opts = wait_meta.get("options")
            clean_opts: list[dict[str, str]] = []
            if isinstance(raw_opts, list):
                for item in raw_opts[:12]:
                    if isinstance(item, dict):
                        val = str(item.get("value") or item.get("label") or "").strip()
                        lbl = str(item.get("label") or val).strip()
                        if val:
                            clean_opts.append({"value": val[:120], "label": lbl[:120]})
                    elif isinstance(item, str) and item.strip():
                        clean_opts.append({"value": item.strip()[:120], "label": item.strip()[:120]})
            return {
                "valid": True,
                "active": True,
                "mode": "human_wait",
                "run_id": run_id,
                "title": str(getattr(run, "title", "") or "人工协助处理")[:160],
                "input_mode": str(wait_meta.get("input_mode") or "code"),
                "message": str(wait_meta.get("reason") or wait_meta.get("message") or "任务暂停，等待输入验证码或确认指令。")[:600],
                "options": clean_opts,
                "allow_custom": bool(wait_meta.get("allow_custom", True)),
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
                raise ValueError("无效的授权操作，请明确选择允许或拒绝")
            client_req_id = str(payload.get("request_id") or "").strip()
            live_req_id = str(state.get("request_id") or "")
            if client_req_id and client_req_id != live_req_id:
                raise ValueError("当前授权请求已变更，请刷新页面后重新确认")
            raw_scope = str(payload.get("scope") or "once").strip().lower()
            scope = "session" if raw_scope in ("session", "run") and state.get("allow_session_scope", True) else "once"
        else:
            action = str(payload.get("action") or "").strip().lower()
            if action not in ("submit", "confirm", "skip", "cancel"):
                raise ValueError("无效的人工协助指令")

        # Atomically consume single-use token only AFTER validating mode, request_id, and payload
        with self._lock:
            rec_commit = self._verify_raw_token_unlocked(raw_token, time.time())
            if rec_commit is None:
                self._record_failure_unlocked(client_ip, time.time())
                raise PermissionError("审批链接无效、已过期或已使用")
            rec_commit.consumed = True

        if state.get("mode") == "reference":
            res = orchestrator.resolve_reference_approval(
                run_id,
                decision="deny" if decision in ("deny", "reject") else "approve",
                scope=scope,
                request_id=live_req_id,
            )
            if store is not None:
                store.log_audit(
                    "remote_action",
                    "reference_decision",
                    {"run_id": run_id, "decision": decision, "scope": scope, "ip": client_ip[:64]},
                )
            return {"ok": True, "mode": "reference", "result": res}

        note = str(payload.get("note") or "").strip()[:500]
        raw_sel = payload.get("selected")
        selected = [str(x).strip()[:200] for x in raw_sel[:10] if str(x).strip()] if isinstance(raw_sel, list) else []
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
            return {
                "active": True,
                "mode": "reference",
                "request_id": cur_req_id,
                "allow_session_scope": not is_cvv,
            }
        if expected_event == "waiting_for_human":
            if has_pending_ref or getattr(run, "status", "") != "waiting_for_human":
                return {"active": False, "reason": "该人工等待步骤已结束或状态已变更"}
            if expected_event_seq > 0:
                cur_seq = 0
                for ev in reversed(getattr(run, "events", []) or []):
                    if isinstance(ev, dict) and ev.get("kind") in ("human_wait", "waiting_for_human"):
                        cur_seq = int(ev.get("event_seq") or 0)
                        break
                if cur_seq != expected_event_seq:
                    return {"active": False, "reason": "该人工等待步骤已被处理"}
            return {"active": True, "mode": "human_wait"}
        if has_pending_ref:
            is_cvv = pending_ref.get("tool") == "vault_card_cvv"
            return {
                "active": True,
                "mode": "reference",
                "request_id": str(pending_ref.get("request_id") or ""),
                "allow_session_scope": not is_cvv,
            }
        if getattr(run, "status", "") == "waiting_for_human":
            return {"active": True, "mode": "human_wait"}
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
            kind_lbl = "保险库凭据" if state.get("ref_kind") == "vault" else "研究文档"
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
            body_html = f"""
            <div class="card" id="act-card">
              <div class="badge">等待人工协助</div>
              <h1>{title}</h1>
              <p class="desc">{msg_lbl}</p>
              {opts_html}
              <input id="note-in" class="inp" type="text" autocomplete="one-time-code" placeholder="输入验证码或补充说明（可选）" />
              <div class="btn-row">
                <button type="button" class="btn primary" id="btn-submit">提交并继续</button>
                <button type="button" class="btn" id="btn-skip">跳过此步</button>
              </div>
              <p id="msg" class="status" role="status"></p>
            </div>
            """
        boot_json = json.dumps(
            {
                "token": raw_token,
                "mode": state.get("mode"),
                "request_id": str(state.get("request_id") or ""),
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
  let selectedOpt = '';
  document.querySelectorAll('.opt-btn').forEach((btn) => {{
    btn.addEventListener('click', () => {{
      const v = btn.getAttribute('data-opt') || '';
      selectedOpt = selectedOpt === v ? '' : v;
      document.querySelectorAll('.opt-btn').forEach((b) => b.classList.toggle('active', b.getAttribute('data-opt') === selectedOpt));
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
    send({{ action: 'submit', note: val, selected: selectedOpt ? [selectedOpt] : [] }});
  }});
  const skipBtn = document.getElementById('btn-skip');
  if (skipBtn) skipBtn.addEventListener('click', () => send({{ action: 'skip', note: '' }}));
}})();
</script>
</body>
</html>"""
