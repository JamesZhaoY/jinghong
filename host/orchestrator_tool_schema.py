"""Tool JSON schemas exposed to the workbench LLM."""

from __future__ import annotations

from typing import Any

from . import identity_gen, password_gen

# Progressive stage-based tool groups (keeps `browser_open_session` and `browser_wait_for_human`
# always mounted in CORE so protocol-first tasks save ~40-55% fixed schema tokens per step while
# retaining 1-step entry into browser mode whenever fallback is needed).
BROWSER_DETAIL_TOOL_NAMES: frozenset[str] = frozenset(
    {
        "browser_close_session",
        "browser_goto",
        "browser_new_tab",
        "browser_list_tabs",
        "browser_switch_tab",
        "browser_close_tab",
        "browser_snapshot",
        "browser_click",
        "browser_drag",
        "browser_type",
        "browser_press_key",
        "browser_scroll",
        "browser_act_batch",
        "browser_export_artifacts",
        "browser_save_profile",
        "browser_search_network",
        "vision_solve_captcha",
        "judge_captcha",
        "captcha_driver",
        "captcha_solve_external",
    }
)

REA_DETAIL_TOOL_NAMES: frozenset[str] = frozenset(
    {
        "rea_analyze_js_bundle",
        "rea_inspect_har_capture",
        "rea_inspect_evidence_view",
        "rea_call_any_tool",
        "rea_build_agent_env",
    }
)

DOC_PROPOSAL_TOOL_NAMES: frozenset[str] = frozenset({"document_propose_archive"})
SOURCE_PROPOSAL_TOOL_NAMES: frozenset[str] = frozenset({"source_propose_code"})
VAULT_EXT_TOOL_NAMES: frozenset[str] = frozenset({"vault_totp_code", "vault_card_cvv"})
MAIL_DETAIL_TOOL_NAMES: frozenset[str] = frozenset(
    {
        "mail_list_site_usages",
        "mail_read_messages",
        "mail_wait_verification",
        "mail_report_usage",
    }
)

# Teammate subagent control tools. `subagent_spawn` stays in CORE so the Lead can delegate at
# any time; the follow-up controls mount once a subagent exists or the task asks for a team.
SUBAGENT_DETAIL_TOOL_NAMES: frozenset[str] = frozenset(
    {
        "subagent_wait",
        "subagent_list",
        "subagent_send",
        "subagent_stop",
    }
)

# Tools a teammate subagent may call. Deliberately read/analysis-only: no browser, proxy,
# mailbox, vault secret, proposal or human-approval tools (the Lead owns those).
SUBAGENT_ALLOWED_TOOL_NAMES: frozenset[str] = frozenset(
    {
        "sandbox_fs",
        "sandbox_run_python",
        "result_read",
        "rea_analyze_js_bundle",
        "rea_inspect_har_capture",
        "rea_inspect_evidence_view",
        "rea_call_any_tool",
        "rea_build_agent_env",
        "task_plan",
        "task_checkpoint",
        "task_validate",
        "document_search",
        "vault_search",
        "source_search",
        "password_generate",
        "identity_generate",
    }
)


def select_stage_tools_schema(
    tools: list[dict[str, Any]],
    *,
    unlocked_groups: set[str] | frozenset[str],
) -> list[dict[str, Any]]:
    """Filter `tools` deterministically using monotonically unlocked capability groups."""
    selected: list[dict[str, Any]] = []
    has_browser = "browser" in unlocked_groups
    has_rea = "rea" in unlocked_groups
    has_doc_prop = "doc_proposal" in unlocked_groups
    has_src_prop = "source_proposal" in unlocked_groups
    has_vault_ext = "vault_ext" in unlocked_groups
    has_mail_ext = "mail_ext" in unlocked_groups
    has_subagent = "subagent" in unlocked_groups

    for tool in tools:
        name = str(tool.get("name") or "")
        if name in BROWSER_DETAIL_TOOL_NAMES and not has_browser:
            continue
        if name in REA_DETAIL_TOOL_NAMES and not has_rea:
            continue
        if name in DOC_PROPOSAL_TOOL_NAMES and not has_doc_prop:
            continue
        if name in SOURCE_PROPOSAL_TOOL_NAMES and not has_src_prop:
            continue
        if name in VAULT_EXT_TOOL_NAMES and not has_vault_ext:
            continue
        if name in MAIL_DETAIL_TOOL_NAMES and not has_mail_ext:
            continue
        if name in SUBAGENT_DETAIL_TOOL_NAMES and not has_subagent:
            continue
        selected.append(tool)
    return selected


def get_workbench_tools_schema() -> list[dict[str, Any]]:
    _bid_prop = {
        "type": "string",
        "description": "Browser instance ID (default 'default', e.g. 'b1', 'b2') for isolated concurrent sessions.",
    }
    return [
        {
            "name": "proxy_allocate_slot",
            "description": "Allocate or rotate a proxy node (HTTP/HTTPS/SOCKS5/SOCKS5h/SOCKS4 or direct) and probe exit GeoIP.",
            "parameters": {
                "type": "object",
                "properties": {
                    "region": {"type": "string", "description": "Region tag (default 'any')."},
                    "sticky_session": {"type": "string", "description": "Optional sticky session tag."},
                    "browser_id": _bid_prop,
                },
            },
        },
        {
            "name": "protocol_http_request",
            "description": "Protocol-first HTTP client in `/sandbox` (active proxy + per-`browser_id` cookie jar). File downloads (`save_to_path`) & public static assets auto-use host direct egress (0 proxy cost; auto proxy fallback on 401/403/451/WAF) unless `use_active_proxy` is set.",
            "parameters": {
                "type": "object",
                "properties": {
                    "method": {
                        "type": "string",
                        "enum": ["GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"],
                        "description": "HTTP method (default GET).",
                    },
                    "url": {"type": "string", "description": "Target http/https URL."},
                    "headers": {"type": "object", "description": "Request headers."},
                    "params": {"type": "object", "description": "URL query params."},
                    "json_body": {"description": "JSON body."},
                    "body": {"type": "string", "description": "Raw body."},
                    "cookies": {"type": "object", "description": "Cookies to merge into jar."},
                    "reset_cookies": {"type": "boolean", "description": "Clear cookie jar first."},
                    "follow_redirects": {"type": "boolean", "description": "Follow 3xx (default true)."},
                    "save_to_path": {"type": "string", "description": "Save under `/sandbox/artifacts/` for REA."},
                    "use_active_proxy": {
                        "type": "boolean",
                        "description": "Omit for auto host-direct downloads/static assets + proxy APIs; true=force proxy, false=force direct.",
                    },
                    "timeout_sec": {"type": "number", "description": "Timeout sec (default 25)."},
                    "browser_id": _bid_prop,
                },
                "required": ["url"],
            },
        },
        {
            "name": "browser_open_session",
            "description": "Launch or reuse a browser session (`browser_id`, `reset=false` reuses instance & tabs). Pass `initial_url` (+ `auto_solve_captcha=true`) to launch and navigate in one call. Prefer tabs over extra `browser_id`s.",
            "parameters": {
                "type": "object",
                "properties": {
                    "browser_id": _bid_prop,
                    "browser_engine": {
                        "type": "string",
                        "enum": ["chrome", "firefox"],
                        "description": "'chrome' (Chrome 159+Patchright, default os=windows) or 'firefox' (Camoucat). Omit to follow task/default setting.",
                    },
                    "profile_id": {"type": "string", "description": "Saved Browser Profile ID (`bprof_...`) to restore state."},
                    "use_active_proxy": {"type": "boolean", "description": "Bind to active proxy slot (default true)."},
                    "block_heavy_media": {"type": "boolean", "description": "Block heavy media/fonts/analytics."},
                    "block_trackers": {"type": "boolean", "description": "Block 3rd-party trackers/ads & autoplay (default true)."},
                    "humanize": {
                        "type": "string",
                        "enum": ["off", "balanced", "strict"],
                        "description": "Input humanization: 'balanced' (default) curved paths + varied timing; strict slower; off fast.",
                    },
                    "capture_id": {"type": "string", "description": "Sub-folder under `/sandbox/artifacts/run_<id>/`."},
                    "reset": {"type": "boolean", "description": "Force fresh browser process (default false)."},
                    "initial_url": {"type": "string", "description": "Navigate immediately and return live snapshot."},
                    "auto_solve_captcha": {"type": "boolean", "description": "Auto-run bounded captcha resolution if `initial_url` hits verification."},
                    "fingerprint": {
                        "type": "object",
                        "additionalProperties": True,
                        "description": "Fingerprint overrides (restarts if changed): os ('windows'|'macos'|'linux'), window ([w,h]), locale, timezone, geolocation_origins, webgl_config ([vendor,renderer]), cpu ({arch:'x86'|'arm',manufacturer}), fonts, block_webrtc, block_webgl, block_images, disable_coop, canvas_noise, enable_cache, humanize, fingerprint_preset, proxy_dns ('exit'|'doh').",
                    },
                    "firefox_user_prefs": {
                        "type": "object",
                        "additionalProperties": True,
                        "description": "Scalar Firefox `about:config` overrides (security prefs blocked).",
                    },
                    "camou_config": {
                        "type": "object",
                        "additionalProperties": True,
                        "description": "Camoucat native config overrides (e.g. `navigator.userAgent`, `navigator.hardwareConcurrency`, `screen.width`, `window.devicePixelRatio`).",
                    },
                },
            },
        },
        {
            "name": "browser_close_session",
            "description": "Close a specific Camoucat browser instance (`browser_id`, default 'default') in this conversation, flushing its HAR artifacts and freeing memory/virtual display.",
            "parameters": {
                "type": "object",
                "properties": {"browser_id": _bid_prop},
            },
        },
        {
            "name": "browser_goto",
            "description": "Navigate Camoucat to a URL and return a compact accessibility tree, interactive element snapshot, and open tabs list. Set `new_tab=true` to open the URL in a new tab inside the SAME browser instance without disturbing the current page.",
            "parameters": {
                "type": "object",
                "properties": {
                    "url": {"type": "string"},
                    "new_tab": {"type": "boolean", "description": "Open in a new tab inside the same browser instance instead of overwriting the current tab (default false)."},
                    "tab_id": {"type": "string", "description": "Optional target tab ID (e.g. 't1', 't2') to switch to before navigating."},
                    "auto_solve_captcha": {
                        "type": "boolean",
                        "description": "When true and the page triggers human_verification_required, automatically run bounded captcha_driver/external resolution in the same call and return the updated snapshot.",
                    },
                    "browser_id": _bid_prop,
                },
                "required": ["url"],
            },
        },
        {
            "name": "browser_new_tab",
            "description": "Open a new tab inside the SAME Camoucat browser instance (reusing the browser process, cookies, and proxy without rebuilding a new browser). Optionally navigate to `url` immediately.",
            "parameters": {
                "type": "object",
                "properties": {
                    "url": {"type": "string", "description": "Optional URL to load in the new tab."},
                    "switch": {"type": "boolean", "description": "Switch focus to the newly opened tab (default true)."},
                    "browser_id": _bid_prop,
                },
            },
        },
        {
            "name": "browser_list_tabs",
            "description": "List all open tabs (`tab_id`, `index`, `url`, `title`, `active`) inside the current Camoucat browser instance.",
            "parameters": {"type": "object", "properties": {"browser_id": _bid_prop}},
        },
        {
            "name": "browser_switch_tab",
            "description": "Switch the active tab inside the SAME Camoucat browser instance (bringing it to front in noVNC) and return its page snapshot.",
            "parameters": {
                "type": "object",
                "properties": {
                    "tab_id": {"type": "string", "description": "Target tab ID (e.g. 't1', 't2') or 1-based index ('1', '2')."},
                    "browser_id": _bid_prop,
                },
                "required": ["tab_id"],
            },
        },
        {
            "name": "browser_close_tab",
            "description": "Close a tab inside the SAME Camoucat browser instance (defaults to the active tab) and return to the remaining tab without closing the browser process.",
            "parameters": {
                "type": "object",
                "properties": {
                    "tab_id": {"type": "string", "description": "Optional tab ID (e.g. 't2') to close; omit to close the currently active tab."},
                    "browser_id": _bid_prop,
                },
            },
        },
        {
            "name": "browser_snapshot",
            "description": "Capture current page URL, title, accessibility tree, and interactive element refs (e1..eN).",
            "parameters": {"type": "object", "properties": {"browser_id": _bid_prop}},
        },
        {
            "name": "browser_click",
            "description": "Click an interactive element by snapshot ref (e.g. 'e3') or CSS selector.",
            "parameters": {
                "type": "object",
                "properties": {"target": {"type": "string"}, "browser_id": _bid_prop},
                "required": ["target"],
            },
        },
        {
            "name": "browser_drag",
            "description": "Perform a controlled pointer drag with a smooth multi-step human-like trajectory (slider captcha, drag-and-drop, reorder). Start from a snapshot ref / CSS selector (`target`) or viewport pixel coordinates (`start_x`, `start_y`). End at `end_target` (ref/selector), explicit `end_x`/`end_y`, or relative offsets `delta_x`/`delta_y` (offsets are usually best for a slider: get offset from vision_solve_captcha). Always re-snapshot afterwards to verify whether the slider/drag cleared.",
            "parameters": {
                "type": "object",
                "properties": {
                    "target": {"type": "string", "description": "Start element snapshot ref (e.g. 'e5') or CSS selector."},
                    "end_target": {"type": "string", "description": "End element ref or CSS selector (optional if using end_x/end_y or delta_x/delta_y)."},
                    "start_x": {"type": "number", "description": "Start viewport X coordinate (used when target is omitted)."},
                    "start_y": {"type": "number", "description": "Start viewport Y coordinate (used when target is omitted)."},
                    "end_x": {"type": "number", "description": "End viewport X coordinate."},
                    "end_y": {"type": "number", "description": "End viewport Y coordinate."},
                    "delta_x": {"type": "number", "description": "Horizontal offset from start in pixels (positive = right)."},
                    "delta_y": {"type": "number", "description": "Vertical offset from start in pixels (positive = down)."},
                    "duration_ms": {"type": "integer", "description": "Total drag duration in ms (default 600, range 150–4000)."},
                    "steps": {"type": "integer", "description": "Number of pointer move steps (default 24, range 6–80)."},
                    "browser_id": _bid_prop,
                },
            },
        },
        {
            "name": "browser_type",
            "description": "Type text sequentially into an input field (React/Vue controlled-input safe) by ref (e.g. 'e2') or CSS selector.",
            "parameters": {
                "type": "object",
                "properties": {
                    "target": {"type": "string"},
                    "text": {"type": "string"},
                    "clear": {"type": "boolean"},
                    "press_enter": {"type": "boolean"},
                    "browser_id": _bid_prop,
                },
                "required": ["target", "text"],
            },
        },
        {
            "name": "browser_press_key",
            "description": "Press a keyboard key in Camoucat (e.g. 'Enter', 'Tab', 'Escape', 'PageDown').",
            "parameters": {
                "type": "object",
                "properties": {"key": {"type": "string"}, "browser_id": _bid_prop},
                "required": ["key"],
            },
        },
        {
            "name": "browser_scroll",
            "description": "Scroll the Camoucat viewport vertically (`delta_y` positive = down, negative = up).",
            "parameters": {
                "type": "object",
                "properties": {"delta_y": {"type": "integer"}, "browser_id": _bid_prop},
                "required": ["delta_y"],
            },
        },
        {
            "name": "browser_act_batch",
            "description": (
                "Execute 1–10 sequential browser interactions (click, type, press_key, scroll, wait) "
                "in ONE round-trip when element refs/selectors are already known from the current snapshot "
                "(e.g. fill email + password + click submit). Returns one final snapshot after all steps "
                "or stops on the first failing step."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "steps": {
                        "type": "array",
                        "minItems": 1,
                        "maxItems": 10,
                        "description": "Ordered list of 1–10 actions to run sequentially on the active tab.",
                        "items": {
                            "type": "object",
                            "properties": {
                                "action": {
                                    "type": "string",
                                    "enum": ["click", "type", "press_key", "scroll", "wait"],
                                    "description": "Step action type.",
                                },
                                "target": {
                                    "type": "string",
                                    "description": "Snapshot ref (e.g. 'e2') or CSS selector (for click/type).",
                                },
                                "text": {
                                    "type": "string",
                                    "description": "Text to type (for type; supports {{vault:...}} handles).",
                                },
                                "clear": {
                                    "type": "boolean",
                                    "description": "Clear input before typing (default true).",
                                },
                                "press_enter": {
                                    "type": "boolean",
                                    "description": "Press Enter after typing (default false).",
                                },
                                "key": {
                                    "type": "string",
                                    "description": "Key name for press_key (e.g. 'Enter', 'Tab', 'Escape').",
                                },
                                "delta_y": {
                                    "type": "integer",
                                    "description": "Vertical scroll offset in px for scroll (positive = down).",
                                },
                                "ms": {
                                    "type": "integer",
                                    "description": "Wait duration in ms for wait (50–5000).",
                                },
                            },
                            "required": ["action"],
                        },
                    },
                    "browser_id": _bid_prop,
                },
                "required": ["steps"],
            },
        },
        {
            "name": "browser_export_artifacts",
            "description": "Flush captured HTTP traffic (`network.har`), archived frontend JS/SourceMap/WASM files (`web_bundle/`), and an instant non-static `api_summary` endpoint index to `/sandbox/artifacts/run_<id>/<capture_id>/`.",
            "parameters": {"type": "object", "properties": {"browser_id": _bid_prop}},
        },
        {
            "name": "browser_save_profile",
            "description": "Save the active Camoucat browser's cookies, localStorage, locale, timezone, and proxy region into an encrypted reusable Browser Profile (`bprof_...`) for future sessions.",
            "parameters": {
                "type": "object",
                "properties": {
                    "name": {"type": "string", "description": "Human-readable profile name (e.g. 'example.com logged-in US')."},
                    "site": {"type": "string", "description": "Target site domain (e.g. 'example.com')."},
                    "notes": {"type": "string", "description": "Optional notes about login status or account identity."},
                    "profile_id": {"type": "string", "description": "Optional existing profile_id to update in-place."},
                    "browser_id": _bid_prop,
                },
                "required": ["name"],
            },
        },
        {
            "name": "browser_search_network",
            "description": "Filter live browser XHR/Fetch/API traffic in memory (skipping static assets), trace which prior response issued request headers/cookies/CSRF tokens, and generate ready-to-run `protocol_http_request` arguments + `curl_cffi` Python code.",
            "parameters": {
                "type": "object",
                "properties": {
                    "url_keyword": {"type": "string", "description": "Case-insensitive URL substring filter (e.g. '/api/v1/login' or 'graphql')."},
                    "method": {"type": "string", "description": "Optional HTTP method filter (e.g. 'POST')."},
                    "status_code": {"type": "integer", "description": "Optional exact HTTP status code filter (e.g. 200)."},
                    "body_keyword": {"type": "string", "description": "Case-insensitive keyword matched against request body or response text."},
                    "skip_static": {"type": "boolean", "description": "Skip static image/font/css/media noise (default true)."},
                    "limit": {"type": "integer", "description": "Max matched requests to return (default 15, max 50)."},
                    "entry_index": {"type": "integer", "description": "Optional exact entry_index from an earlier search to inspect its token origins and curl_cffi template."},
                    "browser_id": _bid_prop,
                },
            },
        },
        {
            "name": "browser_wait_for_human",
            "description": "Pause with an interactive card for human input, choice, confirmation, OTP, or noVNC browser takeover. Specify `kind` (plus `options` for choice). Try automated captcha/mail tools first; only call for external blockers or missing input.",
            "parameters": {
                "type": "object",
                "properties": {
                    "reason": {"type": "string", "description": "Question or instruction for the operator."},
                    "title": {"type": "string", "description": "Short card title."},
                    "kind": {
                        "type": "string",
                        "enum": ["auto", "choice", "multi_choice", "confirm", "input", "otp", "browser"],
                        "description": "Card type.",
                    },
                    "options": {
                        "type": "array",
                        "description": "Options for choice/multi_choice: string or {value, label, description?, recommended?}.",
                        "items": {
                            "type": "object",
                            "properties": {
                                "value": {"type": "string"},
                                "label": {"type": "string"},
                                "description": {"type": "string"},
                                "recommended": {"type": "boolean"},
                            },
                        },
                    },
                    "allow_custom": {"type": "boolean", "description": "Include 'Other / Custom' input (default true)."},
                    "allow_skip": {"type": "boolean", "description": "Show Skip / Cancel button."},
                    "placeholder": {"type": "string", "description": "Input placeholder."},
                    "submit_label": {"type": "string", "description": "Custom primary button label."},
                    "cancel_label": {"type": "string", "description": "Custom cancel/skip label."},
                    "secret": {"type": "boolean", "description": "Mask `input` and return a single-use secret_handle."},
                    "code_length": {"type": "integer", "description": "Expected OTP length 4..8 (default 6)."},
                    "show_browser": {"type": "boolean", "description": "Show noVNC takeover button."},
                    "browser_id": _bid_prop,
                },
                "required": ["reason"],
            },
        },
        {
            "name": "vision_solve_captcha",
            "description": "Ask the configured auxiliary VISION model to read the current browser screenshot and solve an on-screen challenge (image/arithmetic captcha, 'select all X' grid, slider, or a widget whose answer is only visible visually). Returns the model's reading and a suggested action; you then perform the click/type/drag yourself (`browser_click` / `browser_type` / `browser_drag`). Use this BEFORE browser_wait_for_human whenever a challenge appears — it is cheaper and usually sufficient for simple puzzles.",
            "parameters": {
                "type": "object",
                "properties": {
                    "question": {
                        "type": "string",
                        "description": "What to read from the screenshot, e.g. 'Type the 6 characters shown in the image captcha' or 'Which grid tiles contain traffic lights? Give their indices'.",
                    },
                    "browser_id": _bid_prop,
                    "full_page": {"type": "boolean", "description": "Capture the whole page instead of the viewport (default false)."},
                },
                "required": ["question"],
            },
        },
        {
            "name": "captcha_driver",
            "description": "Controlled Camoucat driver for verification widgets rendered inside iframes (reCAPTCHA anchor/bframe 3x3-4x4 grids, hCaptcha, Turnstile including closed-shadow iframes). It reads the challenge from the frame DOM instead of a slow full-page screenshot, and only performs whitelisted actions inside those frames. PREFER this over vision_solve_captcha: action='solve' runs read → click/vision-pick → dynamic-refresh re-probe → submit automatically, and by default (auto_external=true) falls back to YesCaptcha token injection when local solving fails or YesCaptcha is configured for an hCaptcha overlay; action='probe' just reports state + cropped image; action='apply' runs your whitelisted commands batch.",
            "parameters": {
                "type": "object",
                "properties": {
                    "action": {
                        "type": "string",
                        "enum": ["solve", "probe", "apply"],
                        "description": "solve = automatic loop (default); probe = read-only state + cropped grid; apply = run the commands you pass (or the per-session commands.json).",
                    },
                    "commands": {
                        "type": "array",
                        "description": "For action='apply' only. Whitelisted commands: {action:'click_tile',index} | {action:'click_point',x,y (inside the challenge iframe)} | {action:'click_anchor'} | {action:'click_submit'} | {action:'click_reload'} | {action:'click_audio'} | {action:'type_text',text} | {action:'press_key',key} | {action:'wait',ms}.",
                        "items": {"type": "object"},
                    },
                    "max_rounds": {
                        "type": "integer",
                        "description": "solve mode only: maximum local rounds before external fallback (default 8, capped at 12).",
                    },
                    "auto_external": {
                        "type": "boolean",
                        "description": "solve mode only (default true): if local solving fails or hits an hCaptcha overlay and YesCaptcha is configured, automatically fall back to captcha_solve_external token injection. Re-snapshot/click form submit afterwards to verify the site accepted it.",
                    },
                    "browser_id": _bid_prop,
                },
            },
        },
        {
            "name": "judge_captcha",
            "description": "Ask the configured JUDGE model (e.g. TypeSafe System One / Jev, or any model set as 判断模型) to make a structured decision about the current page / human-verification challenge from the live screenshot. Returns typed answers instead of free-form OCR: yes/no with probability (kind='yes_no'), a single choice with confidence (kind='choice' + options), or which grid tiles match the instruction (kind='tiles'). Use it when you need a decision — is the challenge still present, should it be solved locally / externally / by a human, which tiles match — rather than a visual reading; captcha_driver(action='solve') already consults the judge automatically when configured.",
            "parameters": {
                "type": "object",
                "properties": {
                    "question": {
                        "type": "string",
                        "description": "The decision question, e.g. 'Is a human verification challenge still visible and unsolved?' or the grid instruction for kind='tiles'.",
                    },
                    "kind": {
                        "type": "string",
                        "enum": ["yes_no", "choice", "tiles"],
                        "description": "Question type: yes_no (true/false probability), choice (single choice among options), tiles (which grid tiles satisfy the instruction). Default yes_no.",
                    },
                    "options": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "Candidate choices for kind='choice' (at least 2).",
                    },
                    "include_screenshot": {
                        "type": "boolean",
                        "description": "Attach the current viewport screenshot (default true; ignored for kind='tiles' which uses the cropped grid image).",
                    },
                    "browser_id": _bid_prop,
                },
                "required": ["question"],
            },
        },
        {
            "name": "captcha_solve_external",
            "description": "Fallback captcha solver via the operator-configured YesCaptcha service. For token widgets (recaptcha, recaptcha_v3, hcaptcha, turnstile) it requests a response token, writes it into the page's own response field and fires registered widget callbacks; for image captchas pass kind='image' plus image_b64. Only use after the local captcha_driver / vision_solve_captcha paths fail or return no_vision_provider. Always re-snapshot afterwards to confirm the site accepted the token (and click the form submit button if the page still shows the form).",
            "parameters": {
                "type": "object",
                "properties": {
                    "kind": {
                        "type": "string",
                        "enum": ["recaptcha", "recaptcha_v2", "recaptcha_v3", "hcaptcha", "turnstile", "image"],
                        "description": "Widget family. Use 'image' with image_b64 for picture/text captchas.",
                    },
                    "website_url": {"type": "string", "description": "URL of the page showing the widget (required for token kinds)."},
                    "website_key": {"type": "string", "description": "Widget sitekey. Omit to read it from the live page automatically."},
                    "action": {"type": "string", "description": "reCAPTCHA v3 action, default 'verify'."},
                    "min_score": {"type": "number", "description": "reCAPTCHA v3 minimum score (optional)."},
                    "image_b64": {"type": "string", "description": "Base64 captcha image for kind='image'."},
                    "callback_name": {"type": "string", "description": "Optional global JS callback function name registered by the page for this widget (invoked with the token after injection)."},
                    "inject": {"type": "boolean", "description": "Inject the returned token into the live page (default true for token kinds)."},
                    "browser_id": _bid_prop,
                },
                "required": ["kind"],
            },
        },
        {
            "name": "mail_list_accounts",
            "description": "List local mailboxes, tags, provider counts, and site occupancy summaries (no credentials). Supports tag and site-occupancy filters; set `include_site_usages=true` for full per-account site lists.",
            "parameters": {
                "type": "object",
                "properties": {
                    "search": {"type": "string", "description": "Match email, label, or master email."},
                    "provider": {"type": "string", "enum": ["any", "microsoft", "icloud", "domain"]},
                    "status": {"type": "string", "enum": ["", "ready", "invalid", "missing_token"]},
                    "include_tags": {"type": "array", "items": {"type": "string"}, "description": "Required tag names/IDs."},
                    "exclude_tags": {"type": "array", "items": {"type": "string"}, "description": "Excluded tag names/IDs."},
                    "site_key": {"type": "string", "description": "Filter accounts with usage on this site."},
                    "unused_for_site": {"type": "string", "description": "Filter accounts with no active occupancy on this site."},
                    "usage_status": {"type": "string", "enum": ["", "active", "reserved", "registered", "unknown", "failed"]},
                    "purpose": {"type": "string", "description": "Purpose scope ('register', 'bind', or 'any')."},
                    "include_site_usages": {"type": "boolean", "description": "Attach full `site_usages` per account (default false)."},
                    "limit": {"type": "integer", "description": "Max rows (default 30, max 100)."},
                    "offset": {"type": "integer"},
                },
            },
        },
        {
            "name": "mail_list_site_usages",
            "description": (
                "Query detailed mailbox site-occupancy records (`mail_site_usages`) by mailbox email, site domain, purpose, or status "
                "(`reserved` / `registered` / `unknown` / `failed` / `active`). Returns full per-site details including `usage_id`, "
                "`site_key`, `purpose`, `status`, `note`, `evidence`, and timestamps. Accepts `[EMAIL_*]` placeholders directly in `email`."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "email": {"type": "string", "description": "Optional mailbox address (or `[EMAIL_*]` placeholder) to inspect all its site usages."},
                    "site_key": {"type": "string", "description": "Optional site domain/URL or keyword (e.g. 'github.com') to find all mailboxes used on this site."},
                    "purpose": {"type": "string", "description": "Optional purpose filter (e.g. 'register', 'login', or 'any')."},
                    "status": {"type": "string", "enum": ["", "active", "reserved", "registered", "unknown", "failed"], "description": "Optional status filter ('active' matches reserved/registered/unknown)."},
                    "limit": {"type": "integer", "description": "Max records to return (default 50, max 200)."},
                    "offset": {"type": "integer", "description": "Pagination offset (default 0)."},
                },
            },
        },
        {
            "name": "mail_lease_address",
            "description": "Lease one unused local mailbox (Microsoft, iCloud, or Cloudflare domain with auto-create). Pass `site_key` + `purpose` for cross-run dedupe, or `specific_email` (supports `[EMAIL_*]` placeholders) to bind a specific mailbox.",
            "parameters": {
                "type": "object",
                "properties": {
                    "target_scope": {"type": "string", "description": "Legacy lease scope."},
                    "site_key": {"type": "string", "description": "Canonical target hostname/origin for cross-run dedupe."},
                    "purpose": {"type": "string", "description": "Flow purpose: 'register' (default), 'bind', etc."},
                    "specific_email": {"type": "string", "description": "Exact mailbox (or `[EMAIL_*]` placeholder) to lease."},
                    "provider": {"type": "string", "enum": ["any", "microsoft", "icloud", "domain"]},
                    "domain": {"type": "string", "description": "Preferred domain suffix for domain mailboxes."},
                    "include_tags": {"type": "array", "items": {"type": "string"}, "description": "Required tag names/IDs."},
                    "exclude_tags": {"type": "array", "items": {"type": "string"}, "description": "Excluded tag names/IDs."},
                    "strategy": {"type": "string", "enum": ["cursor", "random"]},
                },
            },
        },
        {
            "name": "mail_report_usage",
            "description": "Explicitly report the final registration/binding outcome for a `usage_id` returned by `mail_lease_address` in this run. Use 'registered' on confirmed success, 'failed' ONLY with clear evidence that no account was created, or 'unknown' when outcome is uncertain.",
            "parameters": {
                "type": "object",
                "properties": {
                    "usage_id": {"type": "string", "description": "The `usage_id` returned by `mail_lease_address`."},
                    "status": {"type": "string", "enum": ["registered", "unknown", "failed"]},
                    "evidence": {"type": "string", "description": "Evidence confirming account creation or confirming failure (required when status='failed')."},
                    "note": {"type": "string", "description": "Optional short status note (never store passwords or secrets)."},
                },
                "required": ["usage_id", "status"],
            },
        },
        {
            "name": "mail_read_messages",
            "description": (
                "Immediately read recent messages (Inbox + JunkEmail) from a local mailbox without waiting/polling, "
                "extracting OTP codes, verification/magic links, and sanitized previews/bodies. "
                "Accepts a literal email or an `[EMAIL_*]` placeholder from `mail_list_accounts` / `mail_lease_address` / operator quick-reference. "
                "Any `[TOKEN_*]` / `[EMAIL_*]` placeholders inside returned verification/magic links are automatically restored by the host "
                "when passed directly to `browser_goto`, `browser_open_session(initial_url=...)`, `browser_new_tab`, or `protocol_http_request`."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "email": {"type": "string", "description": "Local mailbox email address (or `[EMAIL_*]` placeholder)."},
                    "subject_keyword": {"type": "string", "description": "Optional case-insensitive subject filter."},
                    "sender_keyword": {"type": "string", "description": "Optional case-insensitive sender filter."},
                    "top": {"type": "integer", "description": "Max recent messages to return (default 5, max 20)."},
                    "include_body": {"type": "boolean", "description": "Include sanitized body text (default true)."},
                    "since_epoch": {"type": "number", "description": "Optional UTC epoch seconds lower bound."},
                },
                "required": ["email"],
            },
        },
        {
            "name": "mail_wait_verification",
            "description": (
                "Natively poll Inbox + JunkEmail for a verification email (Microsoft Graph OAuth2, iCloud IMAP/Pickup, "
                "or Cloudflare Temp Email domain mailbox) and deterministically extract OTP codes and verification/magic links. "
                "Any `[TOKEN_*]` / `[EMAIL_*]` placeholders inside returned verification/magic links are automatically restored by the host "
                "when passed directly to `browser_goto`, `browser_open_session(initial_url=...)`, `browser_new_tab`, or `protocol_http_request`."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "email": {"type": "string"},
                    "subject_keyword": {"type": "string"},
                    "sender_keyword": {"type": "string"},
                    "timeout_sec": {"type": "number"},
                },
                "required": ["email"],
            },
        },
        {
            "name": "vault_propose_credential",
            "description": (
                "Submit a verified credential for the user's vault (creates ONE pending proposal for review in 待审核; "
                "the agent never writes directly to the vault). Verify site, account, and exact secret BEFORE calling — "
                "NEVER submit placeholders, masked values, or {{vault:...}} handles, and NEVER submit duplicate drafts. "
                "For `kind='bank_card'`, pass `card_number`, `card_expiry` (MM/YY), and `card_cvv` (3-4 digits), with "
                "`account` as optional cardholder name. "
                "Re-submitting for the same (site, kind, account) in the same run updates the existing pending proposal "
                "in-place; to correct a different field (such as a wrong account or site) on an earlier pending proposal "
                "from this run, pass `replace_proposal_id`."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "site": {"type": "string", "description": "Target site domain or card issuer, e.g. 'aws.amazon.com' or 'stripe.com'."},
                    "kind": {"type": "string", "enum": ["account", "api_key", "token", "cookie", "totp", "bank_card"]},
                    "label": {"type": "string", "description": "Entry name shown to the user, e.g. '管理员账号' or 'Visa 主卡'."},
                    "account": {"type": "string", "description": "Email/username/key name (or optional cardholder name for bank_card). NOT the secret itself."},
                    "secret": {"type": "string", "description": "The exact verified secret value (password/token/TOTP seed). Encrypted at rest, never returned."},
                    "card_number": {"type": "string", "description": "For kind='bank_card': 12-19 digit card number (encrypted at rest, displayed masked)."},
                    "card_expiry": {"type": "string", "description": "For kind='bank_card': expiry date in MM/YY format (e.g. '08/28', displayed in plaintext)."},
                    "card_cvv": {"type": "string", "description": "For kind='bank_card': 3-4 digit CVV/CVC security code (encrypted at rest, hidden by default)."},
                    "note": {"type": "string", "description": "Optional usage note for the reviewer."},
                    "replace_proposal_id": {
                        "type": "string",
                        "description": "Optional pending proposal_id from this run to overwrite in-place when correcting an earlier submission.",
                    },
                },
                "required": ["site", "kind", "label"],
            },
        },
        {
            "name": "document_propose_archive",
            "description": (
                "Propose a research document for the Document Library (the ONLY place documentation may be persisted; "
                "NEVER write .md/report files to local /sandbox). STRICT OPT-IN: ONLY call this tool when the operator "
                "explicitly asked to write/save/archive a document or report in this conversation — NEVER call it proactively! "
                "For runnable source code or delivery scripts, use `source_propose_code` instead (never split a script into multiple docs). "
                "The document MUST focus strictly on key analysis, verified conclusions, and minimal core code snippets "
                "(zero plaintext secrets, zero /sandbox/... paths). "
                "To revise or append to an earlier pending document proposal from this run, pass `replace_proposal_id` (and `append_body=true` when appending) instead of creating duplicates."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "site": {"type": "string", "description": "Target site this document belongs to."},
                    "title": {"type": "string"},
                    "summary": {"type": "string", "description": "One or two sentence abstract of key analysis and conclusions."},
                    "evidence_ids": {"type": "array", "items": {"type": "string"}, "maxItems": 6,
                                     "description": "Optional retained evidence IDs from this task supporting the report, separate from its Markdown."},
                    "body_md": {
                        "type": "string",
                        "description": (
                            "Concise Markdown body containing ONLY key analysis, conclusions, and minimal core code "
                            "snippets (e.g. ## 关键信息 / ## 核心代码实现 / ## 操作步骤 / ## 风险与备注). "
                            "No plaintext secrets (use placeholders or vault_xxx IDs) and NO local /sandbox/... evidence paths."
                        ),
                    },
                    "tags": {"type": "array", "items": {"type": "string"}},
                    "confidence": {"type": "string", "enum": ["low", "medium", "high"]},
                    "replace_proposal_id": {
                        "type": "string",
                        "description": "Optional pending proposal_id from this run to overwrite or append in-place.",
                    },
                    "append_body": {
                        "type": "boolean",
                        "description": "When true alongside replace_proposal_id, appends body_md onto the same pending document proposal instead of creating a second proposal.",
                    },
                },
                "required": ["site", "title", "body_md"],
            },
        },
        {
            "name": "source_propose_code",
            "description": (
                "Propose ONE complete, runnable source code script for Source Code Management (源码管理) pending user approval. "
                "STRICT OPT-IN: ONLY call this tool when the operator explicitly asked to deliver, save, write, or store source code/scripts — NEVER call it proactively! "
                "SINGLE-FILE RULE: NEVER split one script into multiple proposals. Best practice: build and test the COMPLETE script inside /sandbox/tmp/run_<id>/ (using sandbox_fs append=true if large) and pass `sandbox_path` so the host ingests the full file directly without max_tokens truncation. "
                "Write Python scripts using standard `argparse` (for dynamic parameter form discovery) and default to jinghong's built-in system proxy (`HTTP_PROXY`/`HTTPS_PROXY` or `jinghong_runtime.get_proxy()`/`rotate_proxy()`) and built-in system mailbox (`jinghong_runtime.lease_email()`/`wait_verification()`). Zero hardcoded plaintext secrets."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "site": {"type": "string", "description": "Target site domain (e.g. example.com) or empty/general for multi-site scripts."},
                    "title": {"type": "string", "description": "Concise human-readable title for the script."},
                    "filename": {"type": "string", "description": "Single-segment filename such as register_bot.py (no slashes or ..)."},
                    "language": {"type": "string", "enum": ["python", "bash", "javascript", "typescript", "other"]},
                    "description": {"type": "string", "description": "Brief summary of what the script does and its key parameters."},
                    "sandbox_path": {
                        "type": "string",
                        "description": "RECOMMENDED: path to the complete tested script inside /sandbox/tmp/run_<id>/ (e.g. 'register_bot.py'). Host reads the full file directly so large scripts never get truncated or split.",
                    },
                    "code": {
                        "type": "string",
                        "description": "Inline source code (optional when sandbox_path is provided; required when append_code=true).",
                    },
                    "tags": {"type": "array", "items": {"type": "string"}},
                    "default_use_proxy": {
                        "type": "boolean",
                        "description": "Whether one-click execution enables jinghong's system proxy pool by default (defaults to true).",
                    },
                    "default_proxy_region": {"type": "string", "description": "Default proxy region (e.g. 'any', 'us', 'jp')."},
                    "default_use_mail": {
                        "type": "boolean",
                        "description": "Whether one-click execution enables jinghong's system mailbox pool by default (defaults to true).",
                    },
                    "default_mail_provider": {
                        "type": "string",
                        "enum": ["any", "microsoft", "icloud", "domain"],
                        "description": "Default system mailbox provider (defaults to 'any').",
                    },
                    "default_mail_domain": {"type": "string", "description": "Optional default domain suffix for domain mailboxes."},
                    "source_id": {
                        "type": "string",
                        "description": "Optional existing source_id (`src_...`) when proposing an upgrade/fix to a saved script; approval snapshots the prior version for rollback and updates the script in-place.",
                    },
                    "replace_proposal_id": {
                        "type": "string",
                        "description": "Optional pending proposal_id from this run to overwrite or append in-place.",
                    },
                    "append_code": {
                        "type": "boolean",
                        "description": "When true alongside replace_proposal_id, appends `code` onto the same pending source proposal instead of splitting into a second proposal.",
                    },
                },
                "required": ["title"],
            },
        },
        {
            "name": "source_search",
            "description": (
                "Search saved scripts in Source Code Management (源码管理). Returns metadata only "
                "(id, site, title, filename, language, description, tags, params_count, last_run_status)."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "site": {"type": "string", "description": "Optional site filter."},
                    "query": {"type": "string", "description": "Optional keyword matching title/filename/description/tags."},
                    "language": {"type": "string", "description": "Optional language filter (python/bash/javascript/typescript/other)."},
                },
            },
        },
        {
            "name": "vault_search",
            "description": (
                "Search vault entries to check whether a credential already exists. Returns metadata only "
                "(site/kind/label/masked account/status); secrets are never returned and cannot be read by the agent."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "site": {"type": "string", "description": "Optional site filter."},
                    "query": {"type": "string", "description": "Optional keyword over label/account."},
                },
            },
        },
        {
            "name": "document_search",
            "description": (
                "Search archived research documents by site or keyword. Returns metadata only "
                "(id/site/title/summary/tags/version), never the body. Use it to find a `doc_xxx`, "
                "then call `document_reference` to read it."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "site": {"type": "string", "description": "Optional site filter."},
                    "query": {"type": "string", "description": "Optional keyword over title/summary."},
                },
            },
        },
        {
            "name": "document_reference",
            "description": (
                "Read an archived research document by id (doc_xxx) so you can reuse prior findings. "
                "Returns the Markdown body, capped at ~18k characters; read large documents in sections with "
                "`offset`/`limit`. When YOU decide to call this, the run pauses for the operator to allow it "
                "once or for the rest of this session. If the operator named the document, it proceeds directly."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "doc_id": {"type": "string", "description": "Document id returned by docs list (doc_xxx)."},
                    "offset": {"type": "integer", "description": "Character offset into body_md. Defaults to 0."},
                    "limit": {"type": "integer", "description": "Max characters to return (<=18000). Defaults to 18000."},
                },
                "required": ["doc_id"],
            },
        },
        {
            "name": "vault_reference",
            "description": (
                "Resolve one vault entry (vault_xxx) into a `{{vault:vault_xxx}}` handle. The plaintext never "
                "enters this conversation: put the handle ONLY in controlled credential-submission tools "
                "(`browser_type` text or `protocol_http_request` headers/body/json_body), never in "
                "`sandbox_run_python` scripts. The executor swaps in the real value right before dispatch and "
                "redacts any echoed secret from responses. A 'once' approval expires after one tool call or "
                "when the turn ends. When YOU decide to call this, the run pauses for the operator to allow "
                "it once or for this entry this session; if the operator picked the entry in the composer, "
                "it proceeds directly for the current turn."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "entry_id": {"type": "string", "description": "Vault entry id (vault_xxx) from vault_search."},
                    "site": {"type": "string", "description": "Optional safety check: must match the entry's site."},
                },
                "required": ["entry_id"],
            },
        },
        {
            "name": "vault_totp_code",
            "description": (
                "Generate the current ephemeral 6- or 8-digit RFC 6238 2FA TOTP code from a `kind='totp'` "
                "vault entry (vault_xxx) without ever exposing the underlying TOTP seed. Requires operator "
                "approval unless the operator pre-selected the entry in the composer."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "entry_id": {"type": "string", "description": "Vault entry id (vault_xxx) with kind='totp'."},
                    "site": {"type": "string", "description": "Optional safety check: must match the entry's site."},
                },
                "required": ["entry_id"],
            },
        },
        {
            "name": "vault_card_cvv",
            "description": (
                "Request dedicated one-time operator approval to obtain a single-use opaque handle "
                "`{{vault:vault_xxx.cvv}}` for a `kind='bank_card'` vault entry's CVV/CVC security code. "
                "ALWAYS pauses the workflow for fresh human approval (never pre-authorized by composer picks "
                "or session grants). Plaintext CVV never enters conversation context; pass the handle ONLY to "
                "controlled submission tools (`browser_type` or `protocol_http_request`)."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "entry_id": {"type": "string", "description": "Vault entry id (vault_xxx) with kind='bank_card'."},
                    "site": {"type": "string", "description": "Optional safety check: must match the entry's site."},
                },
                "required": ["entry_id"],
            },
        },
        {
            "name": "rea_analyze_js_bundle",
            "description": "Run REA `analyze_javascript_application` (summary-first) on a captured `web_bundle` directory or `.asar` inside `/sandbox` to recover module graph, API endpoints, and features.",
            "parameters": {
                "type": "object",
                "properties": {
                    "input_path": {"type": "string", "description": "Path inside /sandbox, e.g. '/sandbox/artifacts/web_bundle' (resolved against this task's run_<id> folder)."},
                    "source_paths": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "Optional specific relative file paths to analyze.",
                    },
                },
                "required": ["input_path"],
            },
        },
        {
            "name": "rea_inspect_har_capture",
            "description": "Run REA `inspect_web_network_capture` offline on a recorded `.har` file inside `/sandbox`.",
            "parameters": {
                "type": "object",
                "properties": {
                    "capture_path": {"type": "string", "description": "Path to .har inside /sandbox."},
                    "record_ordinals": {
                        "type": "array",
                        "items": {"type": "integer"},
                        "description": "Optional specific request indices to inspect in detail.",
                    },
                },
                "required": ["capture_path"],
            },
        },
        {
            "name": "rea_inspect_evidence_view",
            "description": "Page or drill into retained REA Evidence (`ev_...`) via `inspect_analysis_view` without re-running full analysis.",
            "parameters": {
                "type": "object",
                "properties": {
                    "evidence_id": {"type": "string", "description": "Retained parent_evidence_id (`ev_...`)."},
                    "view": {"type": "object", "description": "REA view selector object, e.g. {'kind':'page','collection':'modules','offset':0,'limit':16}."},
                },
                "required": ["evidence_id", "view"],
            },
        },
        {
            "name": "rea_call_any_tool",
            "description": "Invoke any advertised REA MCP tool (e.g. `trace_application_feature`, `inspect_wasm_artifact`, `inspect_sqlite_database`, `open_binary`, `inspect_artifact`) on files inside `/sandbox`.",
            "parameters": {
                "type": "object",
                "properties": {
                    "tool_name": {"type": "string"},
                    "arguments": {"type": "object"},
                },
                "required": ["tool_name", "arguments"],
            },
        },
        {
            "name": "rea_build_agent_env",
            "description": "Build a reusable AgentEnv MCP bundle from a recorded `.har` capture via `rea environment-build`.",
            "parameters": {
                "type": "object",
                "properties": {
                    "har_path": {"type": "string"},
                    "output_dir": {"type": "string", "description": "Destination folder inside /sandbox/workspace/."},
                },
                "required": ["har_path", "output_dir"],
            },
        },
        {
            "name": "sandbox_fs",
            "description": (
                "List/read sandbox paths, or write temporary scripts/data into this task's folder "
                "(/sandbox/tmp/run_<id>/ by default; pass append=true to build a large single script in chunks cleanly; "
                "persist=true goes to /sandbox/workspace/run_<id>/ for explicitly requested non-doc data exports only). "
                "NEVER write documentation/report files (.md/.markdown/report.txt) locally; "
                "for persistent scripts explicitly requested by the operator, test in /sandbox/tmp then submit via source_propose_code(sandbox_path=...)."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "action": {"type": "string", "enum": ["list", "read", "write"]},
                    "path": {"type": "string"},
                    "content": {"type": "string"},
                    "persist": {"type": "boolean", "description": "Write explicitly requested non-doc data exports into /sandbox/workspace/run_<id>/. Defaults to false."},
                    "append": {"type": "boolean", "description": "When action='write', append content to the existing file instead of overwriting (ideal for writing a complete long script cleanly into ONE file)."},
                    "browser_id": _bid_prop,
                },
                "required": ["action", "path"],
            },
        },
        password_gen.tool_schema(),
        identity_gen.tool_schema(),
        {
            "name": "sandbox_run_python",
            "description": "Run Python inside this task's /sandbox/tmp/run_<id>/ folder. Use relative paths there for scripts and intermediate files.",
            "parameters": {
                "type": "object",
                "properties": {
                    "code": {"type": "string"},
                    "script_path": {"type": "string"},
                    "args": {"type": "array", "items": {"type": "string"}, "description": "Optional CLI arguments passed to `script_path`."},
                    "timeout_sec": {"type": "number", "description": "Optional execution timeout in seconds (default 60)."},
                    "use_active_proxy": {"type": "boolean", "description": "Use active proxy slot (Lead only)."},
                    "use_direct_egress": {"type": "boolean", "description": "Use host direct egress (0 proxy cost; Lead only)."},
                    "browser_id": _bid_prop,
                },
            },
        },
        {
            "name": "workflow_run_batch",
            "description": "Host-isolated batch runner (`Explore-1 -> Run-N`): execute `count` (1..20) iterations of a verified `/sandbox/tmp/run_<id>/` Python script with per-case proxy slot, optional leased mailbox, identity, and password, returning a compact summary table.",
            "parameters": {
                "type": "object",
                "properties": {
                    "script_path": {"type": "string", "description": "Python script in `/sandbox/tmp/run_<id>/`."},
                    "count": {"type": "integer", "description": "Iterations (1..20, default 2)."},
                    "concurrency": {"type": "integer", "description": "Max parallel cases (1..4, default 1)."},
                    "delay_ms": {"type": "integer", "description": "Dispatch pacing in ms (0..15000, default 500)."},
                    "script_args": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "CLI templates supporting {case}, {email}, {usage_id}, {password}, {username}, {first_name}, {last_name}, {full_name}, {birth_date}, {country_code}, {city}, {postal_code}, {proxy_ip}, {case_file}.",
                    },
                    "write_case_file": {"type": "boolean", "description": "Stage per-case JSON at `{case_file}`."},
                    "use_proxy": {"type": "boolean", "description": "Isolated proxy slot per case (default true)."},
                    "proxy_region": {"type": "string", "description": "Proxy region filter (default 'any')."},
                    "lease_mail": {"type": "boolean", "description": "Lease deduplicated mailbox per case (default false)."},
                    "mail_provider": {"type": "string", "enum": ["any", "microsoft", "icloud", "domain"]},
                    "mail_domain": {"type": "string", "description": "Domain suffix filter."},
                    "site_key": {"type": "string", "description": "Target domain for mail dedupe & reporting."},
                    "mail_purpose": {"type": "string", "description": "Mail purpose (default 'register')."},
                    "auto_report_mail": {"type": "boolean", "description": "Auto-report mail status from trailing JSON (default true)."},
                    "generate_identity": {"type": "boolean", "description": "Generate proxy-region identity per case."},
                    "generate_password": {"type": "boolean", "description": "Generate distinct password per case."},
                    "password_complexity": {"type": "string", "enum": ["low", "medium", "high", "paranoid", "custom"]},
                    "password_length": {"type": "integer"},
                    "timeout_sec": {"type": "number", "description": "Per-case timeout in s (5..180, default 90)."},
                },
                "required": ["script_path", "count"],
            },
        },
        {
            "name": "result_read",
            "description": (
                "Read back a large tool result that was replaced by a summary. Every oversized result "
                "returns an `evidence_id` plus a structural `summary`; call this to fetch the actual "
                "content at a given path. Prefer reading one field at a time over dumping everything."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "evidence_id": {"type": "string", "description": "`ev_...` id from the summary."},
                    "path": {
                        "type": "string",
                        "description": "Dotted path into the payload, e.g. 'network.entries.3'. Empty = root.",
                    },
                    "offset": {"type": "integer", "description": "Character offset for long values."},
                    "limit": {"type": "integer", "description": "Max characters to return (default 8000)."},
                },
                "required": ["evidence_id"],
            },
        },
        {
            "name": "task_plan",
            "description": (
                "Create, update, or revise the structured multi-step workflow plan shown in the workbench UI. "
                "Pass `steps` to declare or revise the ordered plan (with optional `depends_on` step IDs), "
                "or pass `step_id` + `status` (or `updates`) to advance individual steps as you work. "
                "Returns progress counts and dependency-ready next steps. Never include passwords, tokens, cookies, OTPs, or secrets."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "goal": {"type": "string", "description": "Concise overall goal for this workflow."},
                    "steps": {
                        "type": "array",
                        "description": "Full ordered step list (creates or revises the plan; max 20 steps).",
                        "items": {
                            "type": "object",
                            "properties": {
                                "id": {"type": "string", "description": "Short unique step ID such as 's1', 's2'."},
                                "title": {"type": "string", "description": "Concise actionable step title."},
                                "status": {
                                    "type": "string",
                                    "enum": ["pending", "in_progress", "completed", "blocked", "skipped"],
                                },
                                "depends_on": {
                                    "type": "array",
                                    "items": {"type": "string"},
                                    "description": "Optional prerequisite step IDs.",
                                },
                                "note": {"type": "string", "description": "Optional brief progress or blocker note."},
                            },
                            "required": ["title"],
                        },
                    },
                    "step_id": {"type": "string", "description": "Step ID (or 1-based index) to update incrementally."},
                    "status": {
                        "type": "string",
                        "enum": ["pending", "in_progress", "completed", "blocked", "skipped"],
                        "description": "New status for `step_id`.",
                    },
                    "note": {"type": "string", "description": "Optional progress/blocker note for `step_id`."},
                    "updates": {
                        "type": "array",
                        "description": "Optional batch of incremental step updates.",
                        "items": {
                            "type": "object",
                            "properties": {
                                "step_id": {"type": "string"},
                                "status": {
                                    "type": "string",
                                    "enum": ["pending", "in_progress", "completed", "blocked", "skipped"],
                                },
                                "title": {"type": "string"},
                                "note": {"type": "string"},
                            },
                            "required": ["step_id"],
                        },
                    },
                },
            },
        },
        {
            "name": "task_checkpoint",
            "description": "Save a durable recovery checkpoint after a verified milestone. Do not include passwords, tokens, cookies, OTPs, or other secrets.",
            "parameters": {
                "type": "object",
                "properties": {
                    "label": {"type": "string"},
                    "completed": {"type": "array", "items": {"type": "string"}},
                    "state": {"type": "object"},
                    "next_action": {"type": "string"},
                    "acceptance_criteria": {"type": "array", "items": {"type": "string"}},
                    "fold_exploration": {
                        "type": "boolean",
                        "description": "Fold earlier bulky REA/evidence exploration slices into compact evidence_id pointers upon phase completion (default true).",
                    },
                },
                "required": ["label", "completed", "next_action", "acceptance_criteria"],
            },
        },
        {
            "name": "task_validate",
            "description": "Record evidence-backed final acceptance checks. Every required check must be explicitly passed and cite concrete observed evidence; missing evidence fails the check.",
            "parameters": {
                "type": "object",
                "properties": {
                    "goal": {"type": "string"},
                    "checks": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "properties": {
                                "name": {"type": "string"},
                                "passed": {"type": "boolean"},
                                "evidence": {"type": "string"},
                                "evidence_tool_call_id": {"type": "string", "description": "ID of the successful tool call whose observed output supports this check."},
                                "required": {"type": "boolean"},
                            },
                            "required": ["name", "passed", "evidence", "evidence_tool_call_id"],
                        },
                    },
                },
                "required": ["goal", "checks"],
            },
        },
        {
            "name": "subagent_spawn",
            "description": (
                "Spawn a background teammate subagent with its own context (runs concurrently, returns immediately). "
                "Teammates share this task's sandbox folders (/sandbox/.../run_<id>/) and may only use analysis tools "
                "(sandbox, REA, search, planning) — no browser/proxy/mail/vault/approval tools. Give a self-contained "
                "brief with goal, input paths/evidence_ids and expected report; collect results via subagent_wait. "
                "Use for parallel independent analysis, not for trivial work."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "name": {
                        "type": "string",
                        "description": "Unique teammate id: lowercase letters/digits/hyphens, e.g. 'js-analyst'.",
                    },
                    "task": {
                        "type": "string",
                        "description": "Self-contained task brief: goal, inputs (sandbox paths / evidence_ids), deliverable format.",
                    },
                    "role": {
                        "type": "string",
                        "description": "Optional expert role label, e.g. recon, js-analyst, protocol, verifier.",
                    },
                    "description": {"type": "string", "description": "Optional one-line summary for subagent_list."},
                    "max_steps": {"type": "integer", "description": "Optional step cap (default 24, max 80)."},
                    "provider_id": {
                        "type": "string",
                        "description": "Optional enabled AI provider ID for this teammate (defaults to the Lead's current provider).",
                    },
                },
                "required": ["name", "task"],
            },
        },
        {
            "name": "subagent_wait",
            "description": "Wait (bounded) for one or more teammate subagents to finish and return their status + report. Omit `names` to wait for all teammates of this session.",
            "parameters": {
                "type": "object",
                "properties": {
                    "names": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "Teammate names to wait for; omit to wait for all.",
                    },
                    "timeout_sec": {"type": "number", "description": "Max seconds to block (default 120, max 300)."},
                },
            },
        },
        {
            "name": "subagent_list",
            "description": "List all teammate subagents of this session with status, role, elapsed time and a short result preview.",
            "parameters": {"type": "object", "properties": {}},
        },
        {
            "name": "subagent_send",
            "description": "Send a follow-up instruction to a teammate: queues mid-run steering if it is still running, or resumes a finished teammate with the new instruction.",
            "parameters": {
                "type": "object",
                "properties": {
                    "name": {"type": "string", "description": "Teammate name."},
                    "message": {"type": "string", "description": "Follow-up instruction or additional context."},
                },
                "required": ["name", "message"],
            },
        },
        {
            "name": "subagent_stop",
            "description": "Stop a running teammate subagent.",
            "parameters": {
                "type": "object",
                "properties": {"name": {"type": "string", "description": "Teammate name."}},
                "required": ["name"],
            },
        },
    ]
