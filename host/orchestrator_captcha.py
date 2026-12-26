"""CAPTCHA driver and vision-assist mixin."""

from __future__ import annotations

import re
import time
from typing import Any

from .log_utils import log_exception
from .orchestrator_models import ActiveRunState
from .yescaptcha import YesCaptchaError


_SAFE_CALLBACK_NAME_RE = re.compile(r"^[A-Za-z_$][A-Za-z0-9_$]*(?:\.[A-Za-z_$][A-Za-z0-9_$]*){0,3}$")
_BLOCKED_CALLBACK_NAMES = frozenset(
    {
        "eval",
        "function",
        "asyncfunction",
        "generatorfunction",
        "settimeout",
        "setinterval",
        "setimmediate",
        "requestanimationframe",
        "queuemicrotask",
        "open",
        "openwindow",
        "close",
        "print",
        "alert",
        "confirm",
        "prompt",
        "postmessage",
        "import",
        "execscript",
        "navigate",
        "location",
        "reload",
        "assign",
        "replace",
        "document",
        "write",
        "writeln",
        "execcommand",
        "fetch",
        "xmlhttprequest",
        "sendbeacon",
        "navigator",
        "history",
        "pushstate",
        "replacestate",
        "localstorage",
        "sessionstorage",
        "indexeddb",
        "caches",
        "crypto",
        "console",
        "call",
        "apply",
        "bind",
        "constructor",
        "__proto__",
        "prototype",
    }
)


def _callback_name_allowed(name: str) -> bool:
    clean = (name or "").strip()
    if not _SAFE_CALLBACK_NAME_RE.match(clean):
        return False
    parts = clean.lower().split(".")
    return not any(part in _BLOCKED_CALLBACK_NAMES for part in parts)


_CODE_STOPWORDS = {
    "answer", "steps", "code", "enter", "input", "type", "click", "button", "text",
    "field", "captcha", "image", "characters", "character", "into", "submit", "verify",
    "verification", "shown", "below", "then", "with", "from", "that", "this", "your",
}


def extract_captcha_answer(raw: str) -> str:
    """Extract a compact captcha code even when the model ignores the ANSWER: format."""
    text = (raw or "").strip()
    m = re.search(r"ANSWER:\s*[`'\"]*([A-Za-z0-9][A-Za-z0-9\s\-]{1,30}?)[`'\"]*(?:\n|$)", text, re.I)
    if m:
        cand = re.sub(r"[\s\-]", "", m.group(1))
        if 3 <= len(cand) <= 10 and cand.lower() not in _CODE_STOPWORDS:
            return cand
    quoted = re.findall(r"[`'\"]([A-Za-z0-9]{3,10})[`'\"]", text)
    mixed = re.findall(r"(?=[A-Za-z0-9]*[A-Za-z])(?=[A-Za-z0-9]*\d)[A-Za-z0-9]{3,10}", text)
    all_tokens = [t for t in re.findall(r"\b[A-Za-z0-9]{3,10}\b", text) if t.lower() not in _CODE_STOPWORDS]
    for pool in (quoted, mixed, all_tokens):
        for cand in pool:
            if cand.lower() not in _CODE_STOPWORDS:
                return cand
    return ""


def _auxiliary_provider(prov: dict[str, Any], *, max_tokens: int | None = None) -> dict[str, Any]:
    """Return a copy of `prov` tuned for fast auxiliary calls without injecting unsupported `reasoning_effort`."""
    out = dict(prov)
    if max_tokens is not None and max_tokens > 0:
        try:
            existing_mt = int(out.get("max_tokens") or 0)
        except (TypeError, ValueError):
            existing_mt = 0
        out["max_tokens"] = min(existing_mt, max_tokens) if existing_mt > 0 else max_tokens
    cur_effort = str(out.get("reasoning_effort") or "").strip().lower()
    if cur_effort and cur_effort not in ("off", "none"):
        raw_efforts = out.get("reasoning_efforts") or out.get("supported_efforts") or []
        supported_efforts = {
            str(e).strip().lower()
            for e in (raw_efforts if isinstance(raw_efforts, (list, tuple, set)) else [])
            if str(e).strip()
        }
        if "off" in supported_efforts or "none" in supported_efforts:
            out["reasoning_effort"] = "off"
        elif "minimal" in supported_efforts:
            out["reasoning_effort"] = "minimal"
        elif "low" in supported_efforts:
            out["reasoning_effort"] = "low"
        else:
            out["reasoning_effort"] = ""
    return out


def _extract_reusable_applied_state(applied: Any) -> dict[str, Any] | None:
    """Reuse `apply()`'s post-action probe state (plus `shot`) for the next round without re-probing.

    Returns `None` for minimal test stubs that omit `url` or grid `tiles`/`shot`, or for
    `recaptcha_challenge` (where async tiles haven't rendered yet), so the next round issues a
    fresh `probe()` RPC.
    """
    if not isinstance(applied, dict):
        return None
    after = applied.get("state")
    if not isinstance(after, dict) or not after.get("kind"):
        return None
    if not str(after.get("url") or "").strip():
        return None
    merged = dict(after)
    shot = applied.get("shot") or after.get("shot")
    if isinstance(shot, dict) and shot:
        merged["shot"] = shot
    kind = str(merged.get("kind") or "")
    if kind == "recaptcha_challenge":
        return None
    if kind == "recaptcha_grid":
        tiles = merged.get("tiles")
        if not isinstance(tiles, list) or not tiles:
            return None
        if not any(isinstance(t, dict) and t.get("loading") for t in tiles):
            if not (isinstance(merged.get("shot"), dict) and merged["shot"].get("image_b64")):
                return None
    return merged


class CaptchaMixin:
    async def _vision_solve_captcha(
        self, run: ActiveRunState, sid: str, args: dict[str, Any]
    ) -> dict[str, Any]:
        """Screenshot the live page and let the auxiliary vision model read the challenge.

        Returns the model's plain-text answer plus guidance so the main model performs the
        final click/type. Never pauses the run; a missing vision provider is a clean error the
        model can act on (fall through to browser_wait_for_human).
        """
        provider = self.store.get_vision_provider(include_secret=True)
        if not provider:
            return {
                "ok": False,
                "reason": "no_vision_provider",
                "message": "未配置视觉辅助模型。请在系统设置中为某个供应商勾选「视觉模型」，之后重试或调用 browser_wait_for_human。",
            }
        shot = await self.docker_mgr.sandbox_rpc(
            "GET",
            "browser/screenshot",
            params={
                "session_id": sid,
                "full_page": "true" if args.get("full_page") else "false",
                "quality": 72,
            },
        )
        image_b64 = str(shot.get("image_b64") or "")
        if not image_b64:
            return {"ok": False, "reason": "capture_failed", "message": "未能获取页面截图，请先调用 browser_snapshot 确认页面状态。"}

        question = str(args.get("question") or "Reading the challenge in this screenshot, give the exact answer and where to enter it.")
        system_prompt = (
            "You are the vision assistant of an authorized browser-automation workbench. "
            "The operator owns this session and asks you to read a human-verification widget "
            "so the automation can complete a routine QA sign-up flow. Answer only about what "
            "is visible in the screenshot. Be terse and actionable: give the exact characters, "
            "tile indices, or slider offset, then one short instruction for where to apply it."
        )
        user_prompt = (
            f"Page: {shot.get('url', '')}\nTitle: {shot.get('title', '')}\n\n"
            f"{question}\n\n"
            "Reply in this shape:\nANSWER: <exact answer or action>\nSTEPS: <one short line on where/how to input it>"
        )
        vprov = _auxiliary_provider(provider, max_tokens=512)
        resp = await self.llm_gw.vision_complete(
            vprov,
            system_prompt=system_prompt,
            user_prompt=user_prompt,
            image_b64=image_b64,
            image_mime=str(shot.get("image_mime") or "image/jpeg"),
            timeout=90.0,
        )
        answer = str(resp.content or "").strip()
        if not answer:
            return {
                "ok": False,
                "reason": "empty_answer",
                "finish_reason": resp.finish_reason or "",
                "message": "视觉模型未返回可用内容。可换用 full_page=true 重新截图，或调用 browser_wait_for_human。",
            }
        return {
            "ok": True,
            "model": resp.raw_model or provider.get("model"),
            "provider": provider.get("name"),
            "answer": answer,
            "code": extract_captcha_answer(answer),
            "image_size": f"{shot.get('width')}x{shot.get('height')}",
        }

    async def _captcha_driver(self, run: ActiveRunState, sid: str, args: dict[str, Any]) -> dict[str, Any]:
        """Drive a verification iframe through the sandbox's controlled, command-file based driver.

        `solve` loops probe → vision-pick → apply → re-probe without asking the main model to
        reason pixel by pixel. The vision model only ever answers "which tiles match this
        instruction", using the cropped grid image, and every click stays whitelisted inside
        the challenge iframe.
        """
        action = str(args.get("action") or "solve").strip().lower()
        if action not in {"solve", "probe", "apply"}:
            return {"ok": False, "reason": "bad_action", "message": "action 只支持 solve / probe / apply"}

        if action in {"probe", "apply"}:
            payload: dict[str, Any] = {"session_id": sid, "action": action, "level": 1}
            if args.get("include_shot") is False:
                payload["include_shot"] = False
            if action == "apply" and isinstance(args.get("commands"), list):
                # Never forward model-supplied `allow_token_injection`; token injection is
                # restricted to `_captcha_solve_external` below.
                sanitized_cmds: list[dict[str, Any]] = []
                for cmd in args["commands"]:
                    if not isinstance(cmd, dict):
                        return {
                            "ok": False,
                            "reason": "bad_commands",
                            "message": "captcha_driver commands 中的每条命令必须是 JSON 对象。",
                        }
                    if str(cmd.get("action") or "").strip().lower() == "inject_token":
                        return {
                            "ok": False,
                            "reason": "token_injection_forbidden",
                            "message": "captcha_driver 不允许直接注入 token；请改用 captcha_solve_external 或点击交互动作。",
                        }
                    sanitized_cmds.append({k: v for k, v in cmd.items() if k != "allow_token_injection"})
                payload["commands"] = sanitized_cmds
            try:
                res = await self.docker_mgr.sandbox_rpc(
                    "POST", "browser/captcha-driver", json_body=payload, timeout=90.0
                )
            except Exception as exc:
                return {"ok": False, "reason": "driver_error", "message": str(exc)[:400]}
            shot = res.pop("shot", None) if isinstance(res, dict) else None
            if isinstance(res, dict) and shot:
                res["grid"] = f"{shot.get('width')}x{shot.get('height')} px"
            return res

        # The vision provider is resolved lazily: a `direct` challenge (a bare checkbox or a
        # non-interactive widget) needs only a click, so it must not be blocked by a missing
        # vision model. Only the grid/text paths below require one.
        provider = self.store.get_vision_provider(include_secret=True)
        requested_rounds = int(args.get("max_rounds") or 8)
        max_rounds = max(1, min(requested_rounds, 12))
        auto_external = args.get("auto_external", True) is not False
        grid_budget_sec = max(15.0, min(float(args.get("grid_time_budget_sec") or 60.0), 180.0))
        started_at = time.monotonic()
        external_attempted = False
        rounds: list[dict[str, Any]] = []
        routing: dict[str, Any] = {}
        page_url = ""
        last_kind = ""
        last_sitekey = ""
        applied_any = False
        grid_rounds = 0
        cached_state: dict[str, Any] | None = None

        async def _try_external_fallback(reason: str) -> dict[str, Any] | None:
            nonlocal external_attempted
            if external_attempted or not auto_external:
                return None
            ext_kind = {
                "recaptcha_anchor": "recaptcha_v2",
                "recaptcha_grid": "recaptcha_v2",
                "recaptcha_challenge": "recaptcha_v2",
                "hcaptcha": "hcaptcha",
                "hcaptcha_challenge": "hcaptcha",
                "turnstile": "turnstile",
            }.get(last_kind, "recaptcha_v2")
            try:
                client = self.yescaptcha_client()
            except Exception:
                return None
            if not client.configured:
                return None
            external_attempted = True
            ext_args: dict[str, Any] = {"kind": ext_kind, "inject": True}
            if page_url:
                ext_args["website_url"] = page_url
            if last_sitekey:
                ext_args["website_key"] = last_sitekey
            ext = await self._captcha_solve_external(run, sid, ext_args)
            if ext.get("injected"):
                ext["ok"] = True
                ext["solved"] = False
                ext["widget_cleared"] = False
            ext["fallback_from"] = reason
            ext["local_rounds"] = len(rounds)
            return ext

        for round_no in range(1, max_rounds + 1):
            if cached_state is not None:
                state = cached_state
                cached_state = None
            else:
                try:
                    state = await self.docker_mgr.sandbox_rpc(
                        "POST",
                        "browser/captcha-driver",
                        json_body={
                            "session_id": sid,
                            "action": "probe",
                            "level": round_no,
                            "include_shot": True,
                        },
                        timeout=90.0,
                    )
                except Exception as exc:
                    self._record_captcha_outcome(page_url, "", ok=False, sitekey=last_sitekey)
                    return {"ok": False, "reason": "driver_error", "message": str(exc)[:400], "rounds": rounds, "routing": routing}

            page_url = page_url or str(state.get("url") or "")
            if state.get("sitekey"):
                last_sitekey = str(state.get("sitekey") or "")
            kind = str(state.get("kind") or "none")
            if kind == "none":
                if not applied_any and not state.get("response_filled"):
                    rounds.append({"round": round_no, "kind": kind, "result": "widget not detected"})
                    return {
                        "ok": False,
                        "solved": False,
                        "reason": "widget_not_detected",
                        "rounds": rounds,
                        "routing": routing,
                        "sitekey": last_sitekey,
                        "message": (
                            "驱动在当前页面未探测到可见的验证 iframe/控件（可能为隐藏/托管挑战、已勾选后跳转，"
                            "或 iframe 嵌套在特殊结构中）。请勿直接判定已通过：可尝试 captcha_solve_external"
                            "（传入 website_url 和 website_key），或用 vision_solve_captcha 查看整页截图确认。"
                        ),
                    }
                rounds.append({"round": round_no, "kind": kind, "result": "challenge gone"})
                # Remember the kind that actually cleared, not the now-empty probe, so the
                # next visit on this host can take the shortcut.
                self._record_captcha_outcome(page_url, last_kind, ok=True, sitekey=last_sitekey)
                return {"ok": True, "solved": True, "rounds": rounds, "routing": routing}

            last_kind = kind
            tiles = state.get("tiles") or []
            shot = state.get("shot") or {}
            if kind == "hcaptcha_challenge":
                fallback = await _try_external_fallback("hcaptcha_interactive_overlay")
                if fallback is not None:
                    return fallback
                self._record_captcha_outcome(page_url, kind, ok=False, sitekey=last_sitekey)
                return {
                    "ok": False,
                    "solved": False,
                    "reason": "hcaptcha_overlay_needs_external",
                    "rounds": rounds,
                    "routing": routing,
                    "sitekey": last_sitekey,
                    "message": (
                        "hCaptcha 已弹出交互挑战层。本地驱动无法直接点选该弹层，请调用 "
                        "captcha_solve_external(kind='hcaptcha', inject=True)，完成后点击页面 Submit 按钮验证。"
                    ),
                }
            if applied_any and kind == "hcaptcha":
                # Checkbox click opened a popup that intercepts pointer events on the checkbox
                # itself; do not click the checkbox again in pure-local mode.
                fallback = await _try_external_fallback("hcaptcha_popup_blocking_checkbox")
                if fallback is not None:
                    return fallback
                self._record_captcha_outcome(page_url, kind, ok=False, sitekey=last_sitekey)
                return {
                    "ok": False,
                    "solved": False,
                    "reason": "hcaptcha_popup_blocking_checkbox",
                    "rounds": rounds,
                    "routing": routing,
                    "sitekey": last_sitekey,
                    "message": (
                        "已点击 hCaptcha 复选框，但弹出的交互挑战层阻挡了原复选框，纯本地模式无法继续点选。"
                        "建议启用 YesCaptcha（captcha_solve_external(kind='hcaptcha')）或人工接管。"
                    ),
                }
            # If an external token was injected or a widget already reported checked,
            # but its iframe is still present on screen, do NOT blindly press Enter (that
            # could submit the wrong form or re-trigger the widget). Report cleanly so the
            # model can submit the actual form and re-snapshot.
            if kind in ("recaptcha_anchor", "hcaptcha", "turnstile") and (
                state.get("response_filled") or state.get("checked")
            ):
                return {
                    "ok": False,
                    "solved": False,
                    "widget_cleared": False,
                    "reason": "widget_checked_awaiting_submit",
                    "rounds": rounds,
                    "routing": routing,
                    "message": f"{kind} 已完成勾选/token 已写入（response_filled={bool(state.get('response_filled'))}, checked={bool(state.get('checked'))}），但验证框仍在页面。请点击页面的注册/登录/提交按钮，然后重新 browser_snapshot 确认已放行，不要重复点击复选框。",
                }
            # Ask the site memory which path this host+sitekey usually serves, then let the live probe
            # override it: a driver that just reported `turnstile` is authoritative even if
            # history said `grid`.
            decision = self._decide_captcha_route(page_url, kind, sitekey=last_sitekey)
            routing = decision
            # Fast-track directly to external token solver when site history shows repeated local failures.
            if (
                round_no == 1
                and auto_external
                and not external_attempted
                and kind in {"recaptcha_anchor", "recaptcha_grid", "recaptcha_challenge", "hcaptcha", "turnstile"}
                and self._policy_prefers_external_fast_track(page_url, sitekey=last_sitekey)
            ):
                fallback = await _try_external_fallback("policy_repeated_local_failures")
                if fallback is not None:
                    return fallback
            if decision.get("path") == "direct":
                click_action = {
                    "recaptcha_anchor": "click_anchor",
                    "turnstile": "click_turnstile",
                    "hcaptcha": "click_hcaptcha",
                }.get(kind, "click_anchor")
                commands = [{"action": click_action}, {"action": "wait", "ms": 1800}]
                kind_note = f"fast path: clicked {kind} without vision"
            elif kind == "recaptcha_anchor" or kind in {"hcaptcha", "turnstile"}:
                # Direct kinds reached here only when history disagreed; still avoid vision.
                click_action = {
                    "recaptcha_anchor": "click_anchor",
                    "turnstile": "click_turnstile",
                    "hcaptcha": "click_hcaptcha",
                }[kind]
                commands = [{"action": click_action}, {"action": "wait", "ms": 1800}]
                kind_note = "clicked the checkbox anchor"
            elif tiles and any(t.get("loading") for t in tiles):
                commands = [{"action": "wait", "ms": 1800}]
                kind_note = "tiles still refreshing; waiting before vision pick"
            elif tiles:
                grid_rounds += 1
                if grid_rounds > 8 or (time.monotonic() - started_at) > grid_budget_sec:
                    fallback = await _try_external_fallback("grid_round_limit")
                    if fallback is not None:
                        return fallback
                    self._record_captcha_outcome(page_url, kind, ok=False, sitekey=last_sitekey)
                    return {
                        "ok": False,
                        "solved": False,
                        "reason": "grid_round_limit",
                        "rounds": rounds,
                        "routing": routing,
                        "message": "宫格动态替换轮次过多仍未收敛，建议改用 captcha_solve_external(kind='recaptcha_v2') 或人工接管。",
                    }
                if not provider:
                    fallback = await _try_external_fallback("no_vision_provider")
                    if fallback is not None:
                        return fallback
                    return {
                        "ok": False,
                        "reason": "no_vision_provider",
                        "message": "该挑战需要视觉模型判图。请在系统设置中勾选「视觉辅助模型」。",
                        "rounds": rounds,
                        "routing": routing,
                    }
                picked = await self._vision_pick_tiles(
                    provider, instruction=str(state.get("instruction") or ""), state=state
                )
                if not picked.get("ok"):
                    fallback = await _try_external_fallback(str(picked.get("reason") or "vision_failed"))
                    if fallback is not None:
                        return fallback
                    rounds.append({"round": round_no, "kind": kind, "result": picked})
                    self._record_captcha_outcome(page_url, kind, ok=False, sitekey=last_sitekey)
                    return {"ok": False, "reason": picked.get("reason"), "rounds": rounds, "routing": routing}
                selected_set = {int(t["index"]) for t in tiles if t.get("selected")}
                indices = [i for i in picked["tiles"] if i not in selected_set]
                if indices:
                    # Never submit in the same batch as tile clicks: dynamic tiles replace
                    # themselves asynchronously and must be re-probed/re-picked first.
                    commands = [{"action": "click_tile", "index": i} for i in indices] + [
                        {"action": "wait", "ms": 2800}
                    ]
                    kind_note = f"clicked tiles {indices}; waiting for dynamic tile refresh"
                else:
                    commands = [{"action": "click_submit"}, {"action": "wait", "ms": 2800}]
                    kind_note = f"no unselected matching tiles (already selected={sorted(selected_set)}); clicked submit"
            else:
                # `tiles` is empty (`[]`): never invoke `_vision_pick_tiles` on a 0-tile grid
                # (which wastes a full vision LLM call and always fails with `no_valid_tiles`).
                fallback = await _try_external_fallback("unstructured_challenge")
                if fallback is not None:
                    return fallback
                rounds.append({"round": round_no, "kind": kind, "result": "challenge without tiles; needs manual read"})
                self._record_captcha_outcome(page_url, kind, ok=False, sitekey=last_sitekey)
                return {
                    "ok": False,
                    "reason": "unstructured_challenge",
                    "rounds": rounds,
                    "routing": routing,
                    "grid": f"{shot.get('width')}x{shot.get('height')} px" if shot else "",
                    "message": "该挑战没有可点选的图块（可能是滑块或文字题），请改用 vision_solve_captcha 或 browser_wait_for_human。",
                }

            apply_include_shot = kind in {"recaptcha_grid", "recaptcha_anchor"}
            try:
                applied = await self.docker_mgr.sandbox_rpc(
                    "POST",
                    "browser/captcha-driver",
                    json_body={
                        "session_id": sid,
                        "action": "apply",
                        "commands": commands,
                        "level": round_no,
                        "include_shot": apply_include_shot,
                    },
                    timeout=90.0,
                )
            except Exception as exc:
                self._record_captcha_outcome(page_url, kind, ok=False, sitekey=last_sitekey)
                return {"ok": False, "reason": "driver_error", "message": str(exc)[:400], "rounds": rounds, "routing": routing}
            applied_any = True
            after_state = applied.get("state") or {}
            if after_state.get("sitekey"):
                last_sitekey = str(after_state.get("sitekey") or "")
            rounds.append(
                {
                    "round": round_no,
                    "kind": kind,
                    "instruction": str(state.get("instruction") or "")[:160],
                    "action": kind_note,
                    "executed": applied.get("executed"),
                    "state_after": after_state.get("kind"),
                }
            )
            if after_state.get("kind") == "none":
                self._record_captcha_outcome(page_url, kind, ok=True, sitekey=last_sitekey)
                return {"ok": True, "solved": True, "rounds": rounds, "routing": routing}
            if after_state.get("kind") in ("recaptcha_anchor", "hcaptcha", "turnstile") and (
                after_state.get("response_filled") or after_state.get("checked")
            ):
                self._record_captcha_outcome(page_url, kind, ok=True, sitekey=last_sitekey)
                return {
                    "ok": False,
                    "solved": False,
                    "widget_cleared": False,
                    "reason": "widget_checked_awaiting_submit",
                    "rounds": rounds,
                    "routing": routing,
                    "message": (
                        f"{after_state.get('kind')} 已完成勾选/token 已写入"
                        f"（response_filled={bool(after_state.get('response_filled'))}, checked={bool(after_state.get('checked'))}），"
                        "但验证框仍在页面。请点击页面的注册/登录/提交按钮并重新 browser_snapshot 确认放行。"
                    ),
                }
            if not applied.get("ok") or after_state.get("kind") == "hcaptcha_challenge":
                fallback = await _try_external_fallback("local_command_failed")
                if fallback is not None:
                    return fallback
                self._record_captcha_outcome(page_url, kind, ok=False, sitekey=last_sitekey)
                if not applied.get("ok"):
                    return {"ok": False, "reason": "command_failed", "rounds": rounds, "routing": routing}
            cached_state = _extract_reusable_applied_state(applied)

        fallback = await _try_external_fallback("max_rounds")
        if fallback is not None:
            return fallback
        self._record_captcha_outcome(page_url, last_kind, ok=False, sitekey=last_sitekey)
        return {
            "ok": False,
            "reason": "max_rounds",
            "rounds": rounds,
            "routing": routing,
            "message": f"连续 {max_rounds} 轮仍未通过，建议 browser_wait_for_human 或换代理/IP 重试。",
        }

    async def _captcha_solve_external(self, run: ActiveRunState, sid: str, args: dict[str, Any]) -> dict[str, Any]:
        """Solve a widget through YesCaptcha, then inject the token into the page's own field.

        This is a fallback helper: the returned token is only a claim. The caller must still
        re-snapshot and let the site itself accept or reject it.
        """
        kind = str(args.get("kind") or "").strip().lower()
        callback_name = str(args.get("callback_name") or "").strip()
        if callback_name and not _callback_name_allowed(callback_name):
            return {
                "ok": False,
                "reason": "invalid_callback_name",
                "injected": False,
                "message": "callback_name 必须是合法的普通 JS 函数名（如 onCaptchaSuccess），不能包含表达式或原生危险函数。",
            }

        try:
            client = self.yescaptcha_client()
        except YesCaptchaError as exc:
            return {"ok": False, "reason": "yescaptcha_error", "error_code": exc.error_code, "message": str(exc)}
        if not client.configured:
            return {
                "ok": False,
                "reason": "yescaptcha_not_configured",
                "message": "尚未配置 YesCaptcha clientKey，请在系统设置 → 模型配置中填写。",
            }

        if kind in {"image", "image_to_text", "text"}:
            try:
                solved = await client.solve_image(str(args.get("image_b64") or ""))
            except YesCaptchaError as exc:
                return {"ok": False, "reason": "yescaptcha_error", "error_code": exc.error_code, "message": str(exc)}
            return {**solved, "provider": "yescaptcha", "note": "将识别文本填入页面输入框后再让页面自行校验。"}

        website_url = str(args.get("website_url") or "").strip()
        website_key = str(args.get("website_key") or "").strip()
        page_state: dict[str, Any] = {}
        if not website_key or not website_url:
            try:
                page_state = await self.docker_mgr.sandbox_rpc(
                    "POST",
                    "browser/captcha-driver",
                    json_body={"session_id": sid, "action": "probe", "level": 1, "include_shot": False},
                    timeout=90.0,
                )
            except Exception as exc:
                return {"ok": False, "reason": "driver_error", "message": str(exc)[:400]}
            website_url = website_url or str(page_state.get("url") or "")
            website_key = website_key or str(page_state.get("sitekey") or "")
        if not website_key:
            return {
                "ok": False,
                "reason": "sitekey_not_found",
                "message": "页面中未找到 sitekey，请显式传入 website_key（以及 website_url）。",
            }

        try:
            solved = await client.solve_token(
                kind=kind,
                website_url=website_url,
                website_key=website_key,
                action=str(args.get("action") or ""),
                min_score=args.get("min_score") if isinstance(args.get("min_score"), (int, float)) else None,
            )
        except YesCaptchaError as exc:
            return {"ok": False, "reason": "yescaptcha_error", "error_code": exc.error_code, "message": str(exc)}

        inject = bool(args.get("inject", True))
        if not inject:
            return {**solved, "provider": "yescaptcha", "injected": False}
        inject_cmd: dict[str, Any] = {
            "action": "inject_token",
            "token": solved.get("token", ""),
            "kind": kind,
        }
        if callback_name:
            inject_cmd["callback_name"] = callback_name
        try:
            applied = await self.docker_mgr.sandbox_rpc(
                "POST",
                "browser/captcha-driver",
                json_body={
                    "session_id": sid,
                    "action": "apply",
                    "commands": [inject_cmd],
                    "level": 1,
                    "allow_token_injection": True,
                    "include_shot": False,
                },
                timeout=90.0,
            )
        except Exception as exc:
            return {
                **solved,
                "ok": False,
                "reason": "inject_error",
                "provider": "yescaptcha",
                "injected": False,
                "inject_error": str(exc)[:400],
            }
        state = applied.get("state") or {}
        applied_ok = bool(applied.get("ok"))
        out: dict[str, Any] = {
            **solved,
            "ok": applied_ok,
            "provider": "yescaptcha",
            "injected": applied_ok,
            "executed": applied.get("executed"),
            "page_state_after": {
                "kind": state.get("kind"),
                "url": state.get("url"),
            },
            "note": (
                "token 已写入页面字段；必须重新快照并确认站点自身校验通过。"
                if applied_ok
                else "外部服务已返回 token，但写入页面字段失败，请检查 executed 错误详情或改用其他验证路径。"
            ),
        }
        if not applied_ok:
            out["reason"] = "inject_failed"
        return out

    def _decide_captcha_route(self, url: str, kind: str, *, sitekey: str = "") -> dict[str, Any]:
        """Site memory lookup wrapped so a policy failure never breaks the challenge flow."""
        try:
            return self.captcha_policy.decide(url, sitekey=sitekey, probe_kind=kind).to_dict()
        except Exception as exc:
            log_exception("AgentOrchestrator._decide_captcha_route", exc)
            return {"site": "", "path": "unknown", "source": "default", "confidence": 0.0, "note": "policy unavailable"}

    def _policy_prefers_external_fast_track(self, url: str, *, sitekey: str = "") -> bool:
        """Return True when fresh site+sitekey history shows repeated local failures (>=2 consecutive)."""
        if not url:
            return False
        try:
            decision = self.captcha_policy.decide(url, sitekey=sitekey)
            note = str(getattr(decision, "note", "") or "").lower()
            if "history expired" in note:
                return False
            rec = getattr(decision, "record", None)
            if rec is None:
                return False
            ttl = getattr(self.captcha_policy, "_ttl", None)
            now_fn = getattr(self.captcha_policy, "_now", time.time)
            if isinstance(ttl, (int, float)) and ttl > 0:
                last_seen = float(getattr(rec, "last_seen_at", 0.0) or 0.0)
                if last_seen > 0 and (float(now_fn()) - last_seen) > float(ttl):
                    return False
            if int(getattr(rec, "consecutive_failures", 0) or 0) >= 2:
                return True
        except Exception as exc:
            log_exception("AgentOrchestrator._policy_prefers_external_fast_track", exc)
        return False

    def _record_captcha_outcome(self, url: str, kind: str, *, ok: bool, sitekey: str = "") -> None:
        """Remember how a challenge ended so the next visit on this host can take a shortcut."""
        if not url:
            return
        try:
            if ok:
                self.captcha_policy.record_success(url, sitekey=sitekey, kind=kind)
            elif kind:
                self.captcha_policy.record_failure(url, sitekey=sitekey, kind=kind)
        except Exception as exc:
            log_exception("AgentOrchestrator._record_captcha_outcome", exc)

    async def _vision_pick_tiles(
        self, provider: dict[str, Any], *, instruction: str, state: dict[str, Any]
    ) -> dict[str, Any]:
        """Ask the vision model which tiles match the instruction; return zero-based indices."""
        shot = state.get("shot") or {}
        image_b64 = str(shot.get("image_b64") or "")
        if not image_b64:
            return {"ok": False, "reason": "no_grid_image", "message": "驱动未返回裁切图块截图"}
        tiles = state.get("tiles") or []
        listing = "\n".join(
            f"- tile {t['index']}: row {t['row']}, col {t['col']}"
            + (" [ALREADY SELECTED — do NOT select again]" if t.get("selected") else "")
            for t in tiles
        )
        system_prompt = (
            "You are the vision assistant of an authorized browser-automation workbench. "
            "You are shown a cropped screenshot of a verification challenge grid. Decide which "
            "UNSELECTED tiles still satisfy the instruction, reading left-to-right, top-to-bottom. "
            "Tiles marked [ALREADY SELECTED] are already ticked — never include them in your list; "
            "if all matching tiles are already selected, reply TILES: none."
        )
        user_prompt = (
            f"Challenge instruction: {instruction or '(not readable; infer from the image)'}\n"
            f"Grid layout ({len(tiles)} tiles):\n{listing}\n\n"
            "Reply with exactly one line: TILES: 0,3,5 (zero-based indices), or TILES: none"
        )
        vprov = _auxiliary_provider(provider, max_tokens=512)
        try:
            resp = await self.llm_gw.vision_complete(
                vprov,
                system_prompt=system_prompt,
                user_prompt=user_prompt,
                image_b64=image_b64,
                image_mime=str(shot.get("image_mime") or "image/jpeg"),
                timeout=180.0,
            )
        except Exception as exc:
            return {"ok": False, "reason": "vision_call_failed", "message": f"{type(exc).__name__}: {exc}"[:300]}
        text = str(resp.content or "")
        match = re.search(r"TILES:\s*([0-9][0-9,\s]*)", text, re.I)
        if not match:
            if re.search(r"TILES:\s*none", text, re.I):
                return {"ok": True, "tiles": [], "none": True, "raw": text[:300]}
            return {"ok": False, "reason": "unparsable_answer", "raw": text[:300]}
        indices = sorted({int(x) for x in re.findall(r"\d+", match.group(1))})
        valid = {int(t["index"]) for t in tiles}
        indices = [i for i in indices if i in valid]
        if not indices:
            return {"ok": False, "reason": "no_valid_tiles", "raw": text[:300]}
        return {"ok": True, "tiles": indices, "raw": text[:300]}
