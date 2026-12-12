"""Air-gapped sandbox protocol-layer HTTP client with per-session cookie jars and passive fallback detection."""

from __future__ import annotations

import re
import time
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import httpx

from .path_guard import (
    normalize_session_id,
    resolve_artifact_target,
    resolve_sandbox_path,
    session_matches_scope,
)

_DEFAULT_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:136.0) "
    "Gecko/20100101 Firefox/136.0"
)

_CHALLENGE_BODY_MARKERS = (
    "just a moment...",
    "attention required! | cloudflare",
    "verify you are human",
    "challenges.cloudflare.com/turnstile",
    "cf-turnstile",
    "hcaptcha.com/1/api.js",
    "google.com/recaptcha",
    "enable javascript and cookies to continue",
    "checking if the site connection is secure",
)

_JS_LINK_RE = re.compile(
    r"""(?:src|href)=["']([^"'?#]+\.(?:js|mjs|wasm)(?:\?[^"']*)?)["']""",
    re.IGNORECASE,
)


def _detect_protocol_blocker(status_code: int, headers: dict[str, str], body_preview: str) -> str:
    """Passively detect whether the target requires a real browser JS/TLS environment or human challenge."""
    h_low = {k.lower(): v for k, v in headers.items()}
    if "challenge" in (h_low.get("cf-mitigated") or "").lower():
        return f"HTTP {status_code} with cf-mitigated=challenge (browser environment or human verification required)"
    if status_code in (403, 429, 503):
        b_low = (body_preview or "").lower()
        for marker in _CHALLENGE_BODY_MARKERS:
            if marker in b_low:
                return f"HTTP {status_code} matched interstitial marker '{marker}' (browser fallback recommended)"
    return ""


class ProtocolHttpSessionPool:
    """Maintains isolated cookie jars per `(run_id, browser_id)` for fast protocol-level reverse engineering."""

    def __init__(self) -> None:
        self._jars: dict[str, httpx.Cookies] = {}

    def clear_session(self, session_id: str, *, include_children: bool = False) -> list[str]:
        sid = normalize_session_id(session_id)
        if include_children:
            keys = [k for k in list(self._jars.keys()) if session_matches_scope(k, sid)]
        else:
            keys = [sid] if sid in self._jars else []
        for k in keys:
            self._jars.pop(k, None)
        return keys

    def _get_jar(self, sid: str, *, reset: bool = False) -> httpx.Cookies:
        if reset or sid not in self._jars:
            self._jars[sid] = httpx.Cookies()
        return self._jars[sid]

    async def request(
        self,
        *,
        session_id: str = "",
        method: str = "GET",
        url: str,
        headers: dict[str, str] | None = None,
        params: dict[str, Any] | None = None,
        json_body: Any = None,
        body: str | None = None,
        cookies: dict[str, str] | None = None,
        reset_cookies: bool = False,
        proxy_url: str = "",
        follow_redirects: bool = True,
        save_to_path: str = "",
        timeout_sec: float = 25.0,
    ) -> dict[str, Any]:
        sid = normalize_session_id(session_id)
        clean_url = (url or "").strip()
        sp = urlsplit(clean_url)
        if sp.scheme not in ("http", "https") or not sp.hostname:
            raise ValueError(f"Unsupported protocol URL (must be http/https): {url}")

        verb = (method or "GET").strip().upper()
        if verb not in ("GET", "POST", "PUT", "PATCH", "DELETE", "HEAD", "OPTIONS"):
            raise ValueError(f"Unsupported HTTP method: {method}")

        jar = self._get_jar(sid, reset=reset_cookies)
        if cookies:
            for k, v in cookies.items():
                if str(k).strip():
                    jar.set(str(k).strip(), str(v))

        req_headers = {"User-Agent": _DEFAULT_UA, "Accept": "*/*"}
        if headers:
            for k, v in headers.items():
                if str(k).strip():
                    req_headers[str(k).strip()] = str(v)

        safe_save_target: Path | None = None
        if save_to_path and save_to_path.strip():
            # Keep protocol pulls inside this task's artifact folder, mirroring the browser HAR layout.
            safe_save_target = resolve_artifact_target(save_to_path.strip(), sid)
            safe_save_target.parent.mkdir(parents=True, exist_ok=True)
            safe_save_target = resolve_sandbox_path(safe_save_target, allow_root=False)

        client_kwargs: dict[str, Any] = {
            "timeout": min(max(float(timeout_sec or 25.0), 2.0), 120.0),
            "follow_redirects": bool(follow_redirects),
            "verify": True,
            "trust_env": False,
            "cookies": jar,
        }
        if proxy_url and proxy_url.strip():
            client_kwargs["proxy"] = proxy_url.strip()

        t0 = time.perf_counter()
        async with httpx.AsyncClient(**client_kwargs) as client:
            req_kwargs: dict[str, Any] = {"headers": req_headers}
            if params:
                req_kwargs["params"] = params
            if json_body is not None:
                req_kwargs["json"] = json_body
            elif body is not None:
                req_kwargs["content"] = body.encode("utf-8")

            resp = await client.request(verb, clean_url, **req_kwargs)
            raw_bytes = resp.content
            # Persist updated jar back to session store
            self._jars[sid] = client.cookies

        dur_ms = round((time.perf_counter() - t0) * 1000, 1)
        resp_headers = dict(resp.headers)
        ctype = resp_headers.get("content-type", "")
        saved_path = ""
        if safe_save_target is not None:
            safe_save_target.write_bytes(raw_bytes)
            saved_path = str(safe_save_target)

        text_preview = raw_bytes[:12000].decode("utf-8", errors="replace")
        parsed_json: Any = None
        if "json" in ctype.lower() or text_preview.lstrip().startswith(("{", "[")):
            try:
                parsed_json = resp.json()
            except Exception:
                parsed_json = None

        discovered_assets: list[str] = []
        if "html" in ctype.lower() and text_preview:
            seen: set[str] = set()
            for match in _JS_LINK_RE.findall(text_preview):
                if match not in seen:
                    seen.add(match)
                    discovered_assets.append(match)
                if len(discovered_assets) >= 30:
                    break

        blocker = _detect_protocol_blocker(resp.status_code, resp_headers, text_preview)
        jar_cookies = {k: v for k, v in self._jars[sid].items()}

        out: dict[str, Any] = {
            "session_id": sid,
            "method": verb,
            "url": clean_url,
            "final_url": str(resp.url),
            "status_code": resp.status_code,
            "http_version": resp.http_version,
            "duration_ms": dur_ms,
            "content_type": ctype,
            "body_size": len(raw_bytes),
            "headers": resp_headers,
            "cookies": jar_cookies,
            "protocol_supported": not bool(blocker),
            "fallback_recommended": "browser" if blocker else "",
            "protocol_blocked_reason": blocker,
        }
        if saved_path:
            out["saved_path"] = saved_path
        if parsed_json is not None:
            out["json"] = parsed_json
        else:
            out["body_preview"] = text_preview[:8000]
            out["body_truncated"] = len(raw_bytes) > 8000
        if discovered_assets:
            out["discovered_assets"] = discovered_assets
        return out
