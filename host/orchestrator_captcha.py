"""CAPTCHA driver and vision-assist mixin."""

from __future__ import annotations

import re
from typing import Any

from .log_utils import log_exception
from .orchestrator_models import ActiveRunState
from .yescaptcha import YesCaptchaError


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
        resp = await self.llm_gw.vision_complete(
            provider,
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
            if action == "apply" and isinstance(args.get("commands"), list):
                payload["commands"] = args["commands"]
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
        max_rounds = max(1, min(int(args.get("max_rounds") or 4), 8))
        rounds: list[dict[str, Any]] = []
        routing: dict[str, Any] = {}
        page_url = ""
        last_kind = ""
        for round_no in range(1, max_rounds + 1):
            try:
                state = await self.docker_mgr.sandbox_rpc(
                    "POST", "browser/captcha-driver",
                    json_body={"session_id": sid, "action": "probe", "level": round_no},
                    timeout=90.0,
                )
            except Exception as exc:
                self._record_captcha_outcome(page_url, "", ok=False)
                return {"ok": False, "reason": "driver_error", "message": str(exc)[:400], "rounds": rounds, "routing": routing}

            page_url = page_url or str(state.get("url") or "")
            kind = str(state.get("kind") or "none")
            if kind == "none":
                rounds.append({"round": round_no, "kind": kind, "result": "challenge gone"})
                # Remember the kind that actually cleared, not the now-empty probe, so the
                # next visit on this host can take the shortcut.
                self._record_captcha_outcome(page_url, last_kind, ok=True)
                return {"ok": True, "solved": True, "rounds": rounds, "routing": routing}

            last_kind = kind
            tiles = state.get("tiles") or []
            shot = state.get("shot") or {}
            # Ask the site memory which path this host usually serves, then let the live probe
            # override it: a driver that just reported `turnstile` is authoritative even if
            # history said `grid`.
            decision = self._decide_captcha_route(page_url, kind)
            routing = decision
            if decision.get("path") == "direct":
                commands = [
                    {
                        "action": "click_anchor" if kind == "recaptcha_anchor" else "click_point",
                        "x": 28,
                        "y": 28,
                    }
                ]
                kind_note = f"fast path: clicked {kind} without vision"
            elif kind == "recaptcha_anchor" or kind in {"hcaptcha", "turnstile"}:
                # Direct kinds reached here only when history disagreed; still avoid vision.
                commands = [{"action": "click_anchor" if kind == "recaptcha_anchor" else "click_point", "x": 28, "y": 28}]
                kind_note = "clicked the checkbox anchor"
            elif tiles:
                if not provider:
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
                    rounds.append({"round": round_no, "kind": kind, "result": picked})
                    self._record_captcha_outcome(page_url, kind, ok=False)
                    return {"ok": False, "reason": picked.get("reason"), "rounds": rounds, "routing": routing}
                indices = picked["tiles"]
                commands = [{"action": "click_tile", "index": i} for i in indices] + [{"action": "click_submit"}]
                kind_note = f"clicked tiles {indices} and submitted"
            else:
                rounds.append({"round": round_no, "kind": kind, "result": "challenge without tiles; needs manual read"})
                self._record_captcha_outcome(page_url, kind, ok=False)
                return {
                    "ok": False,
                    "reason": "unstructured_challenge",
                    "rounds": rounds,
                    "routing": routing,
                    "grid": f"{shot.get('width')}x{shot.get('height')} px" if shot else "",
                    "message": "该挑战没有可点选的图块（可能是滑块或文字题），请改用 vision_solve_captcha 或 browser_wait_for_human。",
                }

            try:
                applied = await self.docker_mgr.sandbox_rpc(
                    "POST", "browser/captcha-driver",
                    json_body={"session_id": sid, "action": "apply", "commands": commands, "level": round_no},
                    timeout=90.0,
                )
            except Exception as exc:
                self._record_captcha_outcome(page_url, kind, ok=False)
                return {"ok": False, "reason": "driver_error", "message": str(exc)[:400], "rounds": rounds, "routing": routing}
            rounds.append(
                {
                    "round": round_no,
                    "kind": kind,
                    "instruction": str(state.get("instruction") or "")[:160],
                    "action": kind_note,
                    "executed": applied.get("executed"),
                    "state_after": (applied.get("state") or {}).get("kind"),
                }
            )
            if not applied.get("ok"):
                self._record_captcha_outcome(page_url, kind, ok=False)
                return {"ok": False, "reason": "command_failed", "rounds": rounds, "routing": routing}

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
                    "POST", "browser/captcha-driver",
                    json_body={"session_id": sid, "action": "probe", "level": 1},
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
        try:
            applied = await self.docker_mgr.sandbox_rpc(
                "POST",
                "browser/captcha-driver",
                json_body={
                    "session_id": sid,
                    "action": "apply",
                    "commands": [{"action": "inject_token", "token": solved.get("token", ""), "kind": kind}],
                    "level": 1,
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

    def _decide_captcha_route(self, url: str, kind: str) -> dict[str, Any]:
        """Site memory lookup wrapped so a policy failure never breaks the challenge flow."""
        try:
            return self.captcha_policy.decide(url, probe_kind=kind).to_dict()
        except Exception as exc:
            log_exception("AgentOrchestrator._decide_captcha_route", exc)
            return {"site": "", "path": "unknown", "source": "default", "confidence": 0.0, "note": "policy unavailable"}

    def _record_captcha_outcome(self, url: str, kind: str, *, ok: bool) -> None:
        """Remember how a challenge ended so the next visit on this host can take a shortcut."""
        if not url:
            return
        try:
            if ok:
                self.captcha_policy.record_success(url, kind=kind)
            elif kind:
                self.captcha_policy.record_failure(url, kind=kind)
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
            f"- tile {t['index']}: row {t['row']}, col {t['col']}" for t in tiles
        )
        system_prompt = (
            "You are the vision assistant of an authorized browser-automation workbench. "
            "You are shown a cropped screenshot of a verification challenge grid. Decide which "
            "tiles satisfy the instruction, reading the image left-to-right, top-to-bottom. "
            "Answer with tile indices only, in the exact format requested."
        )
        user_prompt = (
            f"Challenge instruction: {instruction or '(not readable; infer from the image)'}\n"
            f"Grid layout ({len(tiles)} tiles):\n{listing}\n\n"
            "Reply with exactly one line: TILES: 0,3,5 (zero-based indices), or TILES: none"
        )
        try:
            resp = await self.llm_gw.vision_complete(
                provider,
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
                return {"ok": False, "reason": "vision_says_none", "raw": text[:300]}
            return {"ok": False, "reason": "unparsable_answer", "raw": text[:300]}
        indices = sorted({int(x) for x in re.findall(r"\d+", match.group(1))})
        valid = {int(t["index"]) for t in tiles}
        indices = [i for i in indices if i in valid]
        if not indices:
            return {"ok": False, "reason": "no_valid_tiles", "raw": text[:300]}
        return {"ok": True, "tiles": indices, "raw": text[:300]}
