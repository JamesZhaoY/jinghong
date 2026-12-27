"""CAPTCHA driver and vision-assist mixin."""

from __future__ import annotations

import json
import math
import re
import time
from typing import Any

from .budget import estimate_cost_usd
from .judge_client import JudgeError, normalize_answer, systemone_complete
from .log_utils import log_exception
from .orchestrator_models import ActiveRunState
from .yescaptcha import YesCaptchaError


JUDGE_ROUTE_MIN_CONFIDENCE = 0.6
JUDGE_TILE_THRESHOLD = 0.5
JUDGE_TILE_CONFIRM_BELOW = 0.55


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


def _judge_route_questions() -> dict[str, Any]:
    """System One question asking the judge which path to take for the current challenge."""
    return {
        "next_action": {
            "type": "choice",
            "instructions": (
                "You are the decision model for an authorized browser-automation workbench solving "
                "a human-verification challenge. Choose the single best next action for the "
                "challenge described in the state."
            ),
            "criteria": {
                "direct": "A simple checkbox/anchor or non-interactive gate that only needs one click; no puzzle to read.",
                "vision": "A visual grid, image, text, or slider puzzle that must be read from the screenshot and solved locally.",
                "external": "Local solving is unlikely to succeed; delegate to the configured external captcha service.",
                "human": "Do not automate this challenge; pause and ask the human operator to take over.",
            },
        }
    }


def _judge_tile_questions(tiles: list[dict[str, Any]], instruction: str) -> dict[str, Any]:
    """One noul question per unselected tile: does this tile satisfy the challenge instruction?"""
    questions: dict[str, Any] = {}
    hint = (instruction or "").strip() or "read the challenge instruction from the image"
    for tile in tiles:
        if not isinstance(tile, dict):
            continue
        idx = int(tile.get("index", -1))
        if idx < 0 or tile.get("selected"):
            continue
        questions[f"tile_{idx}"] = {
            "type": "noul",
            "instructions": (
                f"Does tile {idx} (row {tile.get('row')}, col {tile.get('col')}) satisfy the "
                f"challenge instruction: {hint}?"
            ),
            "criteria": {
                "true": "This tile contains content that satisfies the challenge instruction.",
                "false": "This tile does not satisfy the challenge instruction.",
            },
        }
    return questions


def _captcha_state_digest(state: dict[str, Any], *, round_no: int) -> str:
    tiles = state.get("tiles") or []
    selected = [
        int(t.get("index", -1))
        for t in tiles
        if isinstance(t, dict) and t.get("selected")
    ]
    return (
        f"page_url: {state.get('url') or ''}\n"
        f"challenge_kind: {state.get('kind') or ''}\n"
        f"instruction: {state.get('instruction') or ''}\n"
        f"tile_count: {len(tiles)}\n"
        f"tiles_selected: {selected}\n"
        f"checked: {bool(state.get('checked'))}\n"
        f"response_filled: {bool(state.get('response_filled'))}\n"
        f"round: {round_no}"
    )


def _parse_json_object(text: str) -> dict[str, Any] | None:
    raw = (text or "").strip()
    if not raw:
        return None
    if raw.startswith("```"):
        raw = re.sub(r"^```[A-Za-z0-9_-]*\s*", "", raw)
        raw = re.sub(r"\s*```$", "", raw)
    try:
        val = json.loads(raw)
        if isinstance(val, dict):
            return val
    except Exception:
        pass
    start = raw.find("{")
    end = raw.rfind("}")
    if start >= 0 and end > start:
        try:
            val = json.loads(raw[start : end + 1])
            if isinstance(val, dict):
                return val
        except Exception:
            return None
    return None


def _sanitize_judge_structure(node: Any, sanitize_str: Any, *, limit: int = 2000) -> Any:
    """Recursively sanitize both dict keys and string values before sending questions to a judge model."""
    if isinstance(node, str):
        return sanitize_str(node, limit)
    if isinstance(node, dict):
        return {
            sanitize_str(str(k), 512): _sanitize_judge_structure(v, sanitize_str, limit=limit)
            for k, v in node.items()
        }
    if isinstance(node, list):
        return [_sanitize_judge_structure(item, sanitize_str, limit=limit) for item in node]
    if isinstance(node, tuple):
        return [_sanitize_judge_structure(item, sanitize_str, limit=limit) for item in node]
    return node


class CaptchaMixin:
    def _record_judge_usage(
        self,
        run: ActiveRunState,
        raw_usage: Any,
        *,
        provider: dict[str, Any] | None = None,
    ) -> None:
        """Fold auxiliary judge token/cost usage into run totals without overwriting chat context metrics."""
        totals = getattr(run, "usage_totals", None)
        if not isinstance(totals, dict):
            return
        usage = raw_usage if isinstance(raw_usage, dict) else {}
        try:
            prompt_t = max(0, int(usage.get("prompt_tokens") or usage.get("input_tokens") or 0))
            comp_t = max(0, int(usage.get("completion_tokens") or usage.get("output_tokens") or 0))
            cached_t = max(0, int(usage.get("cached_tokens") or usage.get("cache_read_input_tokens") or 0))
        except (TypeError, ValueError):
            prompt_t = comp_t = cached_t = 0
        totals["calls"] = int(totals.get("calls") or 0) + 1
        if prompt_t <= 0 and comp_t <= 0 and cached_t <= 0:
            return
        totals["prompt_tokens"] = int(totals.get("prompt_tokens") or 0) + prompt_t
        totals["completion_tokens"] = int(totals.get("completion_tokens") or 0) + comp_t
        totals["cached_tokens"] = int(totals.get("cached_tokens") or 0) + cached_t
        in_price = float((provider or {}).get("input_price_per_1m") or 0.0)
        out_price = float((provider or {}).get("output_price_per_1m") or 0.0)
        step_cost = estimate_cost_usd(
            prompt_t,
            comp_t,
            cached_tokens=cached_t,
            input_price_per_1m=in_price,
            output_price_per_1m=out_price,
        )
        if step_cost is not None:
            prev_cost = totals.get("estimated_cost_usd")
            base_cost = float(prev_cost) if isinstance(prev_cost, (int, float)) and math.isfinite(float(prev_cost)) else 0.0
            totals["estimated_cost_usd"] = round(base_cost + step_cost, 6)
            if hasattr(run, "turn_cost_usd"):
                run.turn_cost_usd = round(float(getattr(run, "turn_cost_usd", 0.0) or 0.0) + step_cost, 6)
                run.turn_cost_priced = True

    def _judge_provider(self) -> dict[str, Any] | None:
        """Return the operator-designated judge provider (e.g. Jev / TypeSafe System One)."""
        getter = getattr(self.store, "get_judge_provider", None)
        if not callable(getter):
            return None
        try:
            return getter(include_secret=True)
        except Exception as exc:
            log_exception("AgentOrchestrator._judge_provider", exc)
            return None

    async def _judge_ask(
        self,
        run: ActiveRunState,
        provider: dict[str, Any],
        *,
        state_text: str,
        questions: dict[str, Any],
        image_b64: str = "",
        image_mime: str = "image/jpeg",
        timeout: float = 45.0,
    ) -> dict[str, Any]:
        """Ask the judge provider a set of System One questions and return normalized answers.

        `typesafe_systemone` providers use the native structured API; any other protocol falls
        back to the LLM gateway with a strict JSON answer contract so route decisions still work.
        """
        sanitize_factory = getattr(self, "_external_sanitizer", None)
        if callable(sanitize_factory):
            sanitize_str = sanitize_factory(run)
            safe_state = sanitize_str(state_text, 4000)
            safe_questions = _sanitize_judge_structure(questions, sanitize_str, limit=2000)
        else:
            safe_state = str(state_text or "")[:4000]
            safe_questions = questions
        protocol = str(provider.get("protocol") or "openai_chat").strip().lower()
        if protocol == "typesafe_systemone":
            try:
                gw_sysone = getattr(self.llm_gw, "systemone_complete", None)
                if callable(gw_sysone):
                    res = await gw_sysone(
                        provider,
                        state=safe_state,
                        questions=safe_questions,
                        image_b64=image_b64,
                        image_mime=image_mime,
                        timeout=timeout,
                    )
                else:
                    res = await systemone_complete(
                        provider,
                        state=safe_state,
                        questions=safe_questions,
                        image_b64=image_b64,
                        image_mime=image_mime,
                        timeout=timeout,
                    )
            except JudgeError as exc:
                return {"ok": False, "reason": exc.code or "judge_failed", "message": str(exc)[:300]}
            except Exception as exc:
                return {"ok": False, "reason": "judge_failed", "message": f"{type(exc).__name__}: {exc}"[:300]}
            self._record_judge_usage(run, res.get("usage"), provider=provider)
            res["provider"] = str(provider.get("name") or "")
            return res

        # Generic fallback: any text/multimodal model answers a strict JSON contract.
        system_prompt = (
            "You are the JUDGE model of an authorized browser-automation workbench. "
            "Answer the questions about the given STATE with strict JSON only — no prose, no code fences. "
            'Output shape: {"answers": {"<question_name>": {"value": true|false, "confidence": 0..1}}} '
            '(where confidence 0.0 means pure 50/50 guess and 1.0 means completely certain in your value) '
            'for noul questions, or {"answers": {"<question_name>": {"choice": "<criteria key>", "confidence": 0..1}}} '
            "for choice questions. Base every answer only on the state and the criteria."
        )
        user_prompt = (
            f"STATE:\n{safe_state}\n\n"
            f"QUESTIONS (JSON):\n{json.dumps(safe_questions, ensure_ascii=False)}"
        )
        try:
            if image_b64:
                # Never silently strip the screenshot on a generic judge model: `is_vision` is a
                # single-select routing role, not a capability flag. Sending via `vision_complete`
                # lets multimodal judges inspect the image and fails cleanly on text-only models.
                resp = await self.llm_gw.vision_complete(
                    _auxiliary_provider(provider, max_tokens=512),
                    system_prompt=system_prompt,
                    user_prompt=user_prompt,
                    image_b64=image_b64,
                    image_mime=image_mime,
                    timeout=timeout,
                )
            else:
                resp = await self.llm_gw.complete(
                    _auxiliary_provider(provider, max_tokens=512),
                    system_prompt=system_prompt,
                    messages=[{"role": "user", "content": user_prompt}],
                    timeout=timeout,
                )
        except Exception as exc:
            return {"ok": False, "reason": "judge_call_failed", "message": f"{type(exc).__name__}: {exc}"[:300]}
        resp_usage = getattr(resp, "usage", None)
        self._record_judge_usage(run, resp_usage, provider=provider)
        content = str(getattr(resp, "content", "") or "")
        parsed = _parse_json_object(content)
        raw_answers = parsed.get("answers") if isinstance(parsed, dict) else None
        if not isinstance(raw_answers, dict):
            return {"ok": False, "reason": "unparsable_answer", "raw": content[:300]}
        answers: dict[str, Any] = {}
        for name, ans in raw_answers.items():
            if not isinstance(ans, dict):
                continue
            qtype = str((safe_questions.get(name) or {}).get("type") or "").strip().lower()
            if qtype == "choice":
                try:
                    conf = float(ans.get("confidence", 0.0))
                except (TypeError, ValueError):
                    conf = 0.0
                if conf != conf:
                    conf = 0.0
                answers[name] = {
                    "type": "choice",
                    "choice": str(ans.get("choice") or ""),
                    "confidence": max(0.0, min(1.0, conf)),
                    "probabilities": {},
                }
                continue
            if "noul" in ans or "probability" in ans:
                answers[name] = normalize_answer(
                    {"type": "noul", "noul": ans.get("noul", ans.get("probability", 0.5))}
                )
            elif "value" in ans:
                val = ans.get("value")
                if isinstance(val, str):
                    val = val.strip().lower() in {"true", "yes", "1"}
                val = bool(val)
                try:
                    conf = float(ans.get("confidence", 0.5))
                except (TypeError, ValueError):
                    conf = 0.5
                if conf != conf:
                    conf = 0.0
                conf = max(0.0, min(1.0, conf))
                # Map (boolean decision, certainty in [0, 1]) monotonically around 0.5:
                # value=True -> [0.5, 1.0]; value=False -> [0.0, 0.49] (never inverted into >=0.5).
                prob = (0.5 + 0.5 * conf) if val else min(0.49, 0.5 - 0.5 * conf)
                answers[name] = {
                    "type": "noul",
                    "probability": prob,
                    "value": val,
                    "confidence": conf,
                }
        return {
            "ok": True,
            "model": str(getattr(resp, "raw_model", "") or provider.get("model") or ""),
            "answers": answers,
            "usage": resp_usage if isinstance(resp_usage, dict) else {},
            "source": "generic",
            "provider": str(provider.get("name") or ""),
        }

    async def _judge_decide_route(
        self,
        run: ActiveRunState,
        provider: dict[str, Any],
        *,
        state: dict[str, Any],
        round_no: int,
    ) -> dict[str, Any]:
        """Ask the judge which path to take for the detected challenge."""
        shot = state.get("shot") or {}
        res = await self._judge_ask(
            run,
            provider,
            state_text=_captcha_state_digest(state, round_no=round_no),
            questions=_judge_route_questions(),
            image_b64=str(shot.get("image_b64") or ""),
            image_mime=str(shot.get("image_mime") or "image/jpeg"),
        )
        if not res.get("ok"):
            return {"ok": False, "reason": res.get("reason") or "judge_failed", "message": res.get("message") or ""}
        ans = (res.get("answers") or {}).get("next_action") or {}
        action = str(ans.get("choice") or "").strip().lower()
        try:
            confidence = float(ans.get("confidence") or 0.0)
        except (TypeError, ValueError):
            confidence = 0.0
        base = {
            "model": res.get("model") or "",
            "provider": res.get("provider") or "",
            "source": res.get("source") or "",
            "confidence": confidence,
            "action": action,
            "probabilities": ans.get("probabilities") or {},
        }
        if action not in {"direct", "vision", "external", "human"}:
            return {**base, "ok": False, "reason": "bad_judge_answer"}
        if confidence < JUDGE_ROUTE_MIN_CONFIDENCE:
            return {**base, "ok": False, "reason": "low_confidence"}
        return {**base, "ok": True}

    async def _judge_pick_tiles(
        self,
        run: ActiveRunState,
        provider: dict[str, Any],
        *,
        instruction: str,
        state: dict[str, Any],
    ) -> dict[str, Any]:
        """Ask the judge, per unselected tile, whether it matches the challenge instruction."""
        shot = state.get("shot") or {}
        image_b64 = str(shot.get("image_b64") or "")
        if not image_b64:
            return {"ok": False, "reason": "no_grid_image", "message": "驱动未返回裁切图块截图"}
        tiles = [t for t in (state.get("tiles") or []) if isinstance(t, dict)]
        unselected = [t for t in tiles if not t.get("selected")]
        if not unselected:
            return {"ok": True, "tiles": [], "none": True, "source": "judge", "probabilities": {}}
        questions = _judge_tile_questions(unselected, instruction)
        state_text = (
            f"Human-verification grid challenge with {len(tiles)} tiles (zero-based indices, row-major). "
            f"Instruction: {instruction or '(read from the image)'}. "
            "The attached image shows the grid. For each question, decide whether that unselected "
            "tile satisfies the instruction."
        )
        res = await self._judge_ask(
            run,
            provider,
            state_text=state_text,
            questions=questions,
            image_b64=image_b64,
            image_mime=str(shot.get("image_mime") or "image/jpeg"),
        )
        if not res.get("ok"):
            return {"ok": False, "reason": res.get("reason") or "judge_failed", "message": res.get("message") or ""}
        answers = res.get("answers") or {}
        probabilities: dict[int, float] = {}
        tile_confidences: dict[int, float] = {}
        missing_tiles: list[int] = []
        picked: list[int] = []
        for tile in unselected:
            idx = int(tile.get("index", -1))
            ans = answers.get(f"tile_{idx}")
            if not isinstance(ans, dict) or ans.get("probability") is None:
                missing_tiles.append(idx)
                continue
            try:
                prob = float(ans["probability"])
            except (TypeError, ValueError):
                missing_tiles.append(idx)
                continue
            if prob != prob:  # NaN
                missing_tiles.append(idx)
                continue
            prob = max(0.0, min(1.0, prob))
            probabilities[idx] = prob
            # Decisiveness confidence matches System One's `noul` formula: abs(prob - 0.5) * 2.
            tile_confidences[idx] = abs(prob - 0.5) * 2.0
            if prob >= JUDGE_TILE_THRESHOLD and ans.get("value", True) is not False:
                picked.append(idx)
        if missing_tiles:
            return {
                "ok": False,
                "reason": "incomplete_judge_answers",
                "missing_tiles": missing_tiles,
                "message": f"判断模型未返回全部图块判定（缺失 {len(missing_tiles)} 块）",
            }
        picked.sort()
        confidence = min(tile_confidences.values()) if tile_confidences else 0.0
        return {
            "ok": True,
            "tiles": picked,
            "none": not picked,
            "probabilities": probabilities,
            "confidence": max(0.0, min(1.0, confidence)),
            "source": "judge",
            "model": res.get("model") or "",
            "provider": res.get("provider") or "",
        }

    async def _judge_captcha(
        self, run: ActiveRunState, sid: str, args: dict[str, Any]
    ) -> dict[str, Any]:
        """Standalone judge tool: structured decision about the current page / challenge."""
        provider = self._judge_provider()
        if not provider:
            return {
                "ok": False,
                "reason": "no_judge_provider",
                "message": (
                    "未配置判断模型。请在系统设置 → 模型配置中将某个供应商设为「判断模型」"
                    "（如 TypeSafe System One / Jev，或任意支持结构化判定的模型）。"
                ),
            }
        kind = str(args.get("kind") or "yes_no").strip().lower()
        if kind not in {"yes_no", "choice", "tiles"}:
            return {"ok": False, "reason": "bad_kind", "message": "kind 只支持 yes_no / choice / tiles"}
        question = str(args.get("question") or "").strip()
        if not question:
            return {"ok": False, "reason": "missing_question", "message": "question 不能为空"}

        if kind == "tiles":
            try:
                state = await self.docker_mgr.sandbox_rpc(
                    "POST",
                    "browser/captcha-driver",
                    json_body={"session_id": sid, "action": "probe", "level": 1, "include_shot": True},
                    timeout=90.0,
                )
            except Exception as exc:
                return {"ok": False, "reason": "driver_error", "message": str(exc)[:300]}
            picked = await self._judge_pick_tiles(run, provider, instruction=question, state=state)
            if not picked.get("ok"):
                return picked
            return {
                "ok": True,
                "kind": "tiles",
                "question": question,
                "tiles": picked.get("tiles") or [],
                "probabilities": picked.get("probabilities") or {},
                "confidence": picked.get("confidence"),
                "model": picked.get("model") or provider.get("model"),
                "provider": provider.get("name") or "",
                "source": "judge",
            }

        image_b64 = ""
        image_mime = "image/jpeg"
        page_url = ""
        title = ""
        if args.get("include_screenshot", True) is not False:
            try:
                shot = await self.docker_mgr.sandbox_rpc(
                    "GET",
                    "browser/screenshot",
                    params={"session_id": sid, "full_page": "false", "quality": 72},
                )
            except Exception as exc:
                return {"ok": False, "reason": "capture_failed", "message": str(exc)[:300]}
            image_b64 = str(shot.get("image_b64") or "")
            image_mime = str(shot.get("image_mime") or "image/jpeg")
            page_url = str(shot.get("url") or "")
            title = str(shot.get("title") or "")
        valid_options: list[str] = []
        if kind == "choice":
            raw_options = args.get("options")
            raw_clean = (
                [str(o).strip() for o in raw_options if str(o).strip()]
                if isinstance(raw_options, list)
                else []
            )
            sanitize_factory = getattr(self, "_external_sanitizer", None)
            sanitize_str = sanitize_factory(run) if callable(sanitize_factory) else None
            seen_opts: set[str] = set()
            for opt in raw_clean:
                clean_opt = sanitize_str(opt, 512) if callable(sanitize_str) else opt
                if clean_opt and clean_opt not in seen_opts:
                    seen_opts.add(clean_opt)
                    valid_options.append(clean_opt)
            if len(valid_options) < 2:
                return {"ok": False, "reason": "bad_options", "message": "kind='choice' 需要至少 2 个有效且互异的 options"}
            questions = {
                "answer": {
                    "type": "choice",
                    "instructions": question,
                    "criteria": {opt: opt for opt in valid_options},
                }
            }
        else:
            questions = {
                "answer": {
                    "type": "noul",
                    "instructions": question,
                    "criteria": {
                        "true": "Yes — the question/statement is true for this state.",
                        "false": "No — the question/statement is false for this state.",
                    },
                }
            }
        state_text = f"Page: {page_url}\nTitle: {title}\n\n{question}"
        res = await self._judge_ask(
            run,
            provider,
            state_text=state_text,
            questions=questions,
            image_b64=image_b64,
            image_mime=image_mime,
        )
        if not res.get("ok"):
            return res
        ans = (res.get("answers") or {}).get("answer")
        if not isinstance(ans, dict) or not ans:
            return {
                "ok": False,
                "reason": "bad_judge_answer",
                "message": "判断模型未返回有效的 answer 字段",
                "model": res.get("model") or provider.get("model"),
                "provider": provider.get("name") or "",
            }
        if kind == "choice":
            chosen = str(ans.get("choice") or "").strip()
            if chosen not in valid_options:
                return {
                    "ok": False,
                    "reason": "bad_judge_answer",
                    "answer": ans,
                    "options": valid_options,
                    "message": "判断模型返回的选项不在候选列表中",
                    "model": res.get("model") or provider.get("model"),
                    "provider": provider.get("name") or "",
                }
        elif ans.get("probability") is None:
            return {
                "ok": False,
                "reason": "bad_judge_answer",
                "answer": ans,
                "message": "判断模型未返回有效的布尔概率",
                "model": res.get("model") or provider.get("model"),
                "provider": provider.get("name") or "",
            }
        return {
            "ok": True,
            "kind": kind,
            "question": question,
            "answer": ans,
            "answers": res.get("answers") or {},
            "model": res.get("model") or provider.get("model"),
            "provider": provider.get("name") or "",
            "source": res.get("source") or "",
        }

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
        judge_provider = self._judge_provider()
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
        judge_route_kind = ""
        judge_route_decision: dict[str, Any] = {}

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
            # Judge model (e.g. Jev / TypeSafe System One) decides how to handle the challenge
            # before the local heuristics; low confidence or a judge failure falls back cleanly.
            judge_action = ""
            if judge_provider is not None:
                if judge_route_kind != kind:
                    judge_route_decision = await self._judge_decide_route(
                        run, judge_provider, state=state, round_no=round_no
                    )
                    judge_route_kind = kind
                if judge_route_decision.get("ok"):
                    routing = {**decision, "judge": judge_route_decision}
                    judge_action = str(judge_route_decision.get("action") or "")
                    if judge_action == "human":
                        rounds.append(
                            {
                                "round": round_no,
                                "kind": kind,
                                "result": "judge_escalate_human",
                                "judge": judge_route_decision,
                            }
                        )
                        return {
                            "ok": False,
                            "solved": False,
                            "reason": "judge_escalate_human",
                            "rounds": rounds,
                            "routing": routing,
                            "judge": judge_route_decision,
                            "message": (
                                f"判断模型（{judge_route_decision.get('model') or 'judge'}）判定该人机验证不适合自动处理"
                                f"（置信度 {float(judge_route_decision.get('confidence') or 0):.2f}），"
                                "请调用 browser_wait_for_human 请求人工接管。"
                            ),
                        }
                    if judge_action == "external":
                        if auto_external and not external_attempted:
                            fallback = await _try_external_fallback("judge_route_external")
                            if fallback is not None:
                                fallback["judge"] = judge_route_decision
                                return fallback
                        judge_action = ""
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
            picked_by = ""
            direct_kind = kind in {"recaptcha_anchor", "turnstile", "hcaptcha"}
            if direct_kind and judge_action != "vision" and (
                decision.get("path") == "direct" or judge_action == "direct"
            ):
                click_action = {
                    "recaptcha_anchor": "click_anchor",
                    "turnstile": "click_turnstile",
                    "hcaptcha": "click_hcaptcha",
                }[kind]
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
                instruction = str(state.get("instruction") or "")
                picked: dict[str, Any]
                if judge_provider is not None:
                    picked = await self._judge_pick_tiles(
                        run, judge_provider, instruction=instruction, state=state
                    )
                    picked_by = "judge"
                    # A low-confidence judge verdict is confirmed by the vision model when available.
                    if (
                        picked.get("ok")
                        and float(picked.get("confidence") or 0.0) < JUDGE_TILE_CONFIRM_BELOW
                        and provider is not None
                    ):
                        vision_picked = await self._vision_pick_tiles(
                            provider, instruction=instruction, state=state
                        )
                        if vision_picked.get("ok"):
                            picked = vision_picked
                            picked_by = "vision"
                    if not picked.get("ok") and provider is not None:
                        picked = await self._vision_pick_tiles(
                            provider, instruction=instruction, state=state
                        )
                        picked_by = "vision"
                elif provider is not None:
                    picked = await self._vision_pick_tiles(
                        provider, instruction=instruction, state=state
                    )
                    picked_by = "vision"
                else:
                    picked = {
                        "ok": False,
                        "reason": "no_vision_provider",
                        "message": "未配置视觉辅助模型或判断模型。请在系统设置中勾选「视觉辅助模型」或「判断模型」。",
                    }
                if not picked.get("ok"):
                    fallback = await _try_external_fallback(str(picked.get("reason") or "vision_failed"))
                    if fallback is not None:
                        return fallback
                    rounds.append({"round": round_no, "kind": kind, "result": picked, "picked_by": picked_by})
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
                    kind_note = f"clicked tiles {indices} (picked by {picked_by}); waiting for dynamic tile refresh"
                else:
                    commands = [{"action": "click_submit"}, {"action": "wait", "ms": 2800}]
                    kind_note = (
                        f"no unselected matching tiles (picked by {picked_by}, already selected={sorted(selected_set)}); "
                        "clicked submit"
                    )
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
                    "picked_by": picked_by,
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
