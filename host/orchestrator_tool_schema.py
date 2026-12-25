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
        "browser_export_artifacts",
        "browser_save_profile",
        "browser_search_network",
        "vision_solve_captcha",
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
        selected.append(tool)
    return selected


def get_workbench_tools_schema() -> list[dict[str, Any]]:
    _bid_prop = {
        "type": "string",
        "description": "Optional browser instance ID within this conversation (default 'default', e.g. 'b1', 'b2') to isolate multiple concurrent Camoucat processes.",
    }
    return [
        {
            "name": "proxy_allocate_slot",
            "description": "Allocate or rotate a proxy node from the custom multi-protocol proxy pool (HTTP/HTTPS/SOCKS5/SOCKS5h/SOCKS4) or direct mode, probing its exit GeoIP (IP, country, timezone, locale, coordinates).",
            "parameters": {
                "type": "object",
                "properties": {
                    "region": {"type": "string", "description": "Optional region tag (default 'any')."},
                    "sticky_session": {"type": "string", "description": "Optional sticky session tag."},
                    "browser_id": _bid_prop,
                },
            },
        },
        {
            "name": "protocol_http_request",
            "description": "Preferred protocol-first HTTP/HTTPS client inside `/sandbox` (routed through the active proxy slot with an isolated per-`browser_id` cookie jar). Use BEFORE launching Camoucat to probe pages/APIs, test auth/register endpoints, download JS/WASM bundles (`save_to_path`) for REA, and automatically detect whether browser fallback is needed (`protocol_supported` / `fallback_recommended`).",
            "parameters": {
                "type": "object",
                "properties": {
                    "method": {
                        "type": "string",
                        "enum": ["GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"],
                        "description": "HTTP method (default 'GET').",
                    },
                    "url": {"type": "string", "description": "Target http/https URL."},
                    "headers": {"type": "object", "description": "Optional request headers dict."},
                    "params": {"type": "object", "description": "Optional URL query parameters dict."},
                    "json_body": {"description": "Optional JSON request body (object/array/primitive)."},
                    "body": {"type": "string", "description": "Optional raw string request body (e.g. form-urlencoded)."},
                    "cookies": {"type": "object", "description": "Optional cookies to merge into this session's cookie jar."},
                    "reset_cookies": {"type": "boolean", "description": "Clear this session's cookie jar before sending (useful between isolated batch test cases)."},
                    "follow_redirects": {"type": "boolean", "description": "Follow 3xx redirects (default true)."},
                    "save_to_path": {"type": "string", "description": "Optional path inside /sandbox to save raw response bytes. Prefer '/sandbox/artifacts/web_bundle/app.js'; the sandbox redirects it into this task's /sandbox/artifacts/run_<id>/ folder for REA."},
                    "use_active_proxy": {"type": "boolean", "description": "Route request through the active proxy slot (default true)."},
                    "timeout_sec": {"type": "number", "description": "Request timeout in seconds (default 25)."},
                    "browser_id": _bid_prop,
                },
                "required": ["url"],
            },
        },
        {
            "name": "browser_open_session",
            "description": "Launch a Camoucat browser instance (or reuse the already-running instance for this browser_id when `reset` is false and proxy/geo/fingerprint config is compatible, preserving all open tabs and cookies). Supports controlled Camoucat fingerprint overrides (`fingerprint`, `firefox_user_prefs`, `camou_config`); passing different overrides automatically restarts with the requested config. Pass `reset=true` when you intentionally want a clean fresh browser. Prefer reusing the same browser_id with tabs (`browser_new_tab` / `browser_goto(new_tab=true)`) over spawning a second browser_id.",
            "parameters": {
                "type": "object",
                "properties": {
                    "browser_id": _bid_prop,
                    "profile_id": {
                        "type": "string",
                        "description": "Optional saved Browser Profile ID (`bprof_...`) to restore persisted login cookies, localStorage, and region/timezone settings.",
                    },
                    "use_active_proxy": {"type": "boolean", "description": "Bind browser traffic to the active proxy slot (default true)."},
                    "block_heavy_media": {"type": "boolean", "description": "Block heavy media/fonts/analytics to save residential proxy bandwidth."},
                    "capture_id": {"type": "string", "description": "Optional sub-folder name; artifacts are written under this task's /sandbox/artifacts/run_<id>/<capture_id>/."},
                    "reset": {"type": "boolean", "description": "Destroy and recreate a fresh browser process even if already running (default false: reuse existing running browser and its tabs)."},
                    "initial_url": {
                        "type": "string",
                        "description": "Optional http/https URL to navigate to immediately in the SAME call (returns the live page snapshot directly, saving an extra browser_goto round-trip).",
                    },
                    "auto_solve_captcha": {
                        "type": "boolean",
                        "description": "When `initial_url` lands on a human-verification challenge, automatically run bounded iframe/external challenge resolution and return the post-attempt snapshot.",
                    },
                    "fingerprint": {
                        "type": "object",
                        "description": "Optional controlled Camoucat fingerprint & launch overrides (automatically restarts browser when changed).",
                        "properties": {
                            "os": {"type": "string", "enum": ["windows", "macos", "linux"], "description": "Target OS fingerprint (default 'windows'; note non-Windows bundled fonts are pruned by default)."},
                            "window": {
                                "type": "array",
                                "items": {"type": "integer"},
                                "minItems": 2,
                                "maxItems": 2,
                                "description": "Fixed [width, height] window size (320..3840 x 320..2160; defaults to sandbox SCREEN_RES to align screen/window/VNC dimensions).",
                            },
                            "locale": {"type": "string", "description": "Override browser locale (e.g. 'en-US', 'ja-JP', 'zh-CN')."},
                            "timezone": {"type": "string", "description": "Override IANA timezone (e.g. 'America/Los_Angeles', 'Asia/Tokyo')."},
                            "geolocation_origins": {
                                "type": "array",
                                "items": {"type": "string"},
                                "description": "Explicit http(s)://origin list granted browser geolocation permission when coordinates are present (cleared on session close).",
                            },
                            "webgl_config": {
                                "type": "array",
                                "items": {"type": "string"},
                                "minItems": 2,
                                "maxItems": 2,
                                "description": "Explicit [vendor, renderer] WebGL pair supported by Camoucat for the target OS.",
                            },
                            "cpu": {
                                "type": "object",
                                "properties": {
                                    "arch": {"type": "string", "enum": ["x86", "arm"]},
                                    "manufacturer": {"type": "string", "description": "Lowercase CPU vendor (e.g. 'intel', 'amd', 'qualcomm', 'apple')."},
                                },
                            },
                            "fonts": {"type": "array", "items": {"type": "string"}, "description": "Extra font family names to expose (validated against OS whitelist and installed fonts)."},
                            "block_webrtc": {"type": "boolean", "description": "Block WebRTC completely."},
                            "block_webgl": {"type": "boolean", "description": "Disable WebGL."},
                            "block_images": {"type": "boolean", "description": "Block image loading at engine level."},
                            "disable_coop": {"type": "boolean", "description": "Disable Cross-Origin-Opener-Policy (helps cross-origin Turnstile/challenge iframes)."},
                            "canvas_noise": {"type": "boolean", "description": "Enable/disable deterministic profile-seeded Camoucat canvas noise (default off)."},
                            "enable_cache": {"type": "boolean", "description": "Enable browser disk cache."},
                            "humanize": {"type": "boolean", "description": "Toggle driver-side humanization (default true)."},
                            "fingerprint_preset": {"type": "boolean", "description": "When true, use a real bundled Camoucat device preset instead of fpgen."},
                            "proxy_dns": {"type": "string", "enum": ["exit", "doh"], "description": "DNS resolution behind SOCKS5 proxy ('exit' default)."},
                        },
                    },
                    "firefox_user_prefs": {
                        "type": "object",
                        "description": "Optional Firefox `about:config` preferences merged onto Camoucat defaults (scalar values only; security-critical prefs like `network.proxy.*`, `network.trr.*`, `security.sandbox.*`, `marionette.*` are blocked).",
                    },
                    "camou_config": {
                        "type": "object",
                        "description": "Optional Camoucat native C++ fingerprint config overrides (e.g. `navigator.userAgent`, `navigator.hardwareConcurrency`, `screen.width`, `screen.height`, `window.devicePixelRatio`, `canvas:aaOffset`, `fonts:spacing_seed`, `headers.Accept-Language`).",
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
            "description": "Pause and render an adaptive interactive card requesting human input, a choice, confirmation, OTP code, or manual browser takeover in noVNC. Always specify `kind` (`choice` | `multi_choice` | `confirm` | `input` | `otp` | `browser`) and structured `options` when asking the operator to choose (an 'Other / custom' input option is shown automatically when `allow_custom` is true). Before calling for a browser challenge, ALWAYS first try captcha_driver / vision_solve_captcha / mail_wait_verification; never pause for routine clicks or email OTPs you can fetch yourself.",
            "parameters": {
                "type": "object",
                "properties": {
                    "reason": {"type": "string", "description": "Clear question or instruction displayed to the operator."},
                    "title": {"type": "string", "description": "Optional concise card heading (e.g. '选择注册方案' or '输入短信验证码')."},
                    "kind": {
                        "type": "string",
                        "enum": ["auto", "choice", "multi_choice", "confirm", "input", "otp", "browser"],
                        "description": "Interaction card style: choice (single-select + optional custom input), multi_choice (multi-select + custom), confirm (confirm/cancel), input (free text or password), otp (4-8 char verification code), browser (live noVNC takeover), or auto.",
                    },
                    "options": {
                        "type": "array",
                        "description": "Selectable options for kind='choice' or 'multi_choice'. Each item can be a string or {value, label, description?, recommended?}.",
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
                    "allow_custom": {
                        "type": "boolean",
                        "description": "For choice/multi_choice: include an 'Other / Custom' input option (default true).",
                    },
                    "allow_skip": {
                        "type": "boolean",
                        "description": "Whether to show a secondary Skip / Cancel action button.",
                    },
                    "placeholder": {"type": "string", "description": "Placeholder text for input or custom-choice field."},
                    "submit_label": {"type": "string", "description": "Optional custom label for the primary submit/confirm button."},
                    "cancel_label": {"type": "string", "description": "Optional custom label for the secondary cancel/skip button."},
                    "secret": {"type": "boolean", "description": "For kind='input': mask the input and return only a single-use secret_handle, never the plaintext."},
                    "code_length": {"type": "integer", "description": "For kind='otp': expected code length between 4 and 8 (default 6)."},
                    "show_browser": {"type": "boolean", "description": "Whether to show the live noVNC browser takeover button."},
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
            "name": "mail_lease_address",
            "description": "Lease one unused email address from the built-in Workbench Mailbox Manager (supports Microsoft Hotmail/Outlook, iCloud Mail/Hide-My-Email, and self-hosted Cloudflare Temp Email domain mailboxes with on-demand auto-creation). Pass structured `site_key` (bare hostname or origin) and `purpose` ('register', 'bind', etc.) to enforce cross-run deduplication.",
            "parameters": {
                "type": "object",
                "properties": {
                    "target_scope": {"type": "string", "description": "Legacy target scope identifier for OTP lease isolation."},
                    "site_key": {"type": "string", "description": "Canonical target hostname or bare origin (e.g. 'example.com' or 'https://example.com') for persistent cross-run deduplication."},
                    "purpose": {"type": "string", "description": "Account flow purpose such as 'register' (default) or 'bind'."},
                    "provider": {"type": "string", "enum": ["any", "microsoft", "icloud", "domain"], "description": "Optional mailbox type filter ('domain' uses self-hosted Cloudflare domain mailboxes)."},
                    "domain": {"type": "string", "description": "Optional preferred domain suffix (e.g. 'example.com') when using domain mailboxes."},
                    "include_tags": {"type": "array", "items": {"type": "string"}, "description": "Optional mailbox tag names or IDs that the leased address must carry."},
                    "exclude_tags": {"type": "array", "items": {"type": "string"}, "description": "Optional mailbox tag names or IDs to exclude from selection."},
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
            "name": "mail_wait_verification",
            "description": "Natively poll Inbox + JunkEmail for a verification email (Microsoft Graph OAuth2, iCloud IMAP/Pickup, or Cloudflare Temp Email domain mailbox) and deterministically extract OTP codes and verification links.",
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
                    "use_active_proxy": {"type": "boolean"},
                    "browser_id": _bid_prop,
                },
            },
        },
        {
            "name": "workflow_run_batch",
            "description": (
                "Host-isolated parameterized batch runner (`Explore-1 -> Run-N`). After verifying 1 case and "
                "writing a reusable Python script in `/sandbox/tmp/run_<id>/`, call this tool to run `count` (1..20) "
                "isolated iterations in O(1) context: each case automatically gets its own rotated proxy slot, "
                "optional deduplicated leased mailbox (`site_key`), region-matched identity, and generated password, "
                "returning one compact per-case summary table."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "script_path": {"type": "string", "description": "Verified Python script path inside `/sandbox/tmp/run_<id>/`."},
                    "count": {"type": "integer", "description": "Number of isolated cases to execute (1..20, default 2)."},
                    "concurrency": {"type": "integer", "description": "Max parallel cases (1..4, default 1 for sequential anti-rate-limit pacing)."},
                    "delay_ms": {"type": "integer", "description": "Pacing delay between cases in ms (0..15000, default 500)."},
                    "script_args": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "CLI argument templates supporting `{case}`, `{email}`, `{usage_id}`, `{password}`, `{username}`, `{first_name}`, `{last_name}`, `{full_name}`, `{birth_date}`, `{country_code}`, `{city}`, `{postal_code}`, `{proxy_ip}`, `{case_file}`.",
                    },
                    "write_case_file": {"type": "boolean", "description": "Write per-case resource JSON file (`{case_file}`) into workdir during execution."},
                    "use_proxy": {"type": "boolean", "description": "Allocate an isolated proxy slot per case (default true)."},
                    "proxy_region": {"type": "string", "description": "Optional proxy region filter (default 'any')."},
                    "lease_mail": {"type": "boolean", "description": "Lease a separate deduplicated mailbox per case (default false)."},
                    "mail_provider": {"type": "string", "enum": ["any", "microsoft", "icloud", "domain"]},
                    "mail_domain": {"type": "string", "description": "Optional domain suffix filter for leased mailboxes."},
                    "site_key": {"type": "string", "description": "Target site domain for cross-run mailbox deduplication & usage reporting."},
                    "mail_purpose": {"type": "string", "description": "Mailbox usage purpose (default 'register')."},
                    "auto_report_mail": {"type": "boolean", "description": "Auto-report mailbox usage from script trailing JSON `{\"ok\": bool, \"mail_status\": ...}` (default true)."},
                    "generate_identity": {"type": "boolean", "description": "Generate a proxy-region-aligned identity per case (default false)."},
                    "generate_password": {"type": "boolean", "description": "Generate a distinct strong password per case (default false)."},
                    "password_complexity": {"type": "string", "enum": ["low", "medium", "high", "paranoid", "custom"]},
                    "password_length": {"type": "integer"},
                    "timeout_sec": {"type": "number", "description": "Per-case timeout in seconds (5..180, default 90)."},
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
    ]
