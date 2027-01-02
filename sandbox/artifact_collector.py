"""Live HAR 1.2 & JS/WASM artifact collector shared across browser engines."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import re
import shutil
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, urlsplit

from playwright.async_api import BrowserContext, Request, Response

from . import path_guard as _path_guard
from .path_guard import parse_session_key, resolve_sandbox_path, session_artifact_dir


def _iso_now(ts: float | None = None) -> str:
    dt = datetime.fromtimestamp(ts if ts is not None else time.time(), tz=timezone.utc)
    return dt.isoformat(timespec="milliseconds").replace("+00:00", "Z")


def _safe_rel_asset_path(url: str, content_type: str) -> Path | None:
    """Determine relative save path under web_bundle/ if response is a reverse-engineerable asset."""
    try:
        sp = urlsplit(url)
    except Exception:
        return None
    if sp.scheme not in ("http", "https") or not sp.hostname:
        return None

    ct = (content_type or "").lower()
    path_lower = (sp.path or "").lower()

    is_js = (
        "javascript" in ct
        or "ecmascript" in ct
        or path_lower.endswith((".js", ".mjs", ".cjs"))
    )
    is_map = "sourcemap" in ct or path_lower.endswith(".map")
    is_wasm = "application/wasm" in ct or path_lower.endswith(".wasm")

    if not (is_js or is_map or is_wasm):
        return None

    host_clean = re.sub(r"[^a-zA-Z0-9._-]", "_", sp.hostname)
    raw_parts = [re.sub(r"[^a-zA-Z0-9._-]", "_", seg) for seg in sp.path.split("/") if seg and seg not in (".", "..")]
    if not raw_parts:
        raw_parts = ["index.js" if is_js else ("module.wasm" if is_wasm else "bundle.map")]

    filename = raw_parts[-1]
    if is_js and not filename.endswith((".js", ".mjs", ".cjs")):
        filename += ".js"
    elif is_wasm and not filename.endswith(".wasm"):
        filename += ".wasm"
    elif is_map and not filename.endswith(".map"):
        filename += ".map"

    if sp.query:
        q_hash = hashlib.sha1(sp.query.encode()).hexdigest()[:8]
        stem, dot, ext = filename.rpartition(".")
        filename = f"{stem}_{q_hash}.{ext}" if dot else f"{filename}_{q_hash}"

    raw_parts[-1] = filename[:140]
    return Path(host_clean, *raw_parts[:8])


class LiveArtifactCollector:
    """Incrementally records valid HAR 1.2 traffic and archives JS/SourceMap/WASM files for REA."""

    DEFAULT_MAX_BODY_BYTES = 64 * 1024 * 1024

    def __init__(
        self,
        capture_id: str,
        session_id: str = "",
        *,
        browser_id: str = "",
        max_body_bytes: int = DEFAULT_MAX_BODY_BYTES,
    ) -> None:
        self.capture_id = re.sub(r"[^a-zA-Z0-9._-]", "_", capture_id or f"run_{int(time.time())}")
        if (session_id or "").strip():
            parsed_run, parsed_bid = parse_session_key(session_id)
            self.session_id = parsed_run
            self.browser_id = (browser_id or "").strip() or ("" if parsed_bid == "default" else parsed_bid)
        else:
            self.session_id = ""
            self.browser_id = (browser_id or "").strip()
        if self.session_id:
            # Artifacts live under this task's own folder: /sandbox/artifacts/run_<id>[/browsers/<browser_id>]/<capture_id>/
            self.base_dir = session_artifact_dir(self.session_id, self.capture_id, browser_id=self.browser_id)
        else:
            self.base_dir = resolve_sandbox_path(_path_guard.SANDBOX_ROOT / "artifacts" / self.capture_id)
        self.bundle_dir = self.base_dir / "web_bundle"
        self.screenshots_dir = self.base_dir / "screenshots"
        self.har_path = self.base_dir / "network.har"
        self.manifest_path = self.base_dir / "manifest.json"

        self.base_dir.mkdir(parents=True, exist_ok=True)
        self.bundle_dir.mkdir(parents=True, exist_ok=True)
        self.screenshots_dir.mkdir(parents=True, exist_ok=True)

        self.started_at = time.time()
        self._req_start: dict[int, float] = {}
        self.entries: list[dict[str, Any]] = []
        self.saved_assets: dict[str, dict[str, Any]] = {}
        self._tasks: set[asyncio.Task[Any]] = set()
        self._max_body_bytes: int = max(0, int(max_body_bytes))
        self._body_bytes_used: int = 0

    def attach(self, context: BrowserContext) -> None:
        context.on("request", self._on_request)
        context.on("response", self._on_response)
        try:
            context.on("requestfailed", self._on_request_failed)
        except Exception:
            pass

    def detach(self, context: BrowserContext) -> None:
        for ev_name, handler in (
            ("request", self._on_request),
            ("response", self._on_response),
            ("requestfailed", self._on_request_failed),
        ):
            try:
                context.remove_listener(ev_name, handler)
            except Exception:
                pass

    async def release_memory(self) -> dict[str, int]:
        """Cancel pending capture tasks and release in-memory HAR entries & asset indices."""
        pending = [t for t in list(self._tasks) if not t.done()]
        for t in pending:
            t.cancel()
        if pending:
            try:
                await asyncio.wait_for(asyncio.gather(*pending, return_exceptions=True), timeout=2.0)
            except Exception:
                pass
        cleared_entries = len(self.entries)
        cleared_assets = len(self.saved_assets)
        self._tasks.clear()
        self._req_start.clear()
        self.entries.clear()
        self.saved_assets.clear()
        self._body_bytes_used = 0
        return {"cleared_entries": cleared_entries, "cleared_assets": cleared_assets}

    def remove_if_empty(self) -> bool:
        """Delete empty capture directory when no HAR entries, assets, or screenshots were recorded."""
        if self.entries or self.saved_assets:
            return False
        try:
            if self.screenshots_dir.is_dir() and any(self.screenshots_dir.iterdir()):
                return False
            if self.bundle_dir.is_dir() and any(self.bundle_dir.iterdir()):
                return False
            if self.har_path.exists():
                return False
            shutil.rmtree(self.base_dir, ignore_errors=True)
            return not self.base_dir.exists()
        except OSError:
            return False

    def _on_request(self, req: Request) -> None:
        self._req_start[id(req)] = time.time()

    def _on_request_failed(self, req: Request) -> None:
        self._req_start.pop(id(req), None)

    def _on_response(self, resp: Response) -> None:
        task = asyncio.create_task(self._capture_response(resp))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def _capture_response(self, resp: Response) -> None:
        req = resp.request
        t_start = self._req_start.pop(id(req), time.time())
        elapsed_ms = max(1.0, round((time.time() - t_start) * 1000, 2))

        try:
            req_headers = [{"name": k, "value": v} for k, v in (await req.all_headers()).items()]
        except Exception:
            req_headers = [{"name": k, "value": v} for k, v in req.headers.items()]

        try:
            resp_headers_dict = await resp.all_headers()
        except Exception:
            resp_headers_dict = resp.headers
        resp_headers = [{"name": k, "value": v} for k, v in resp_headers_dict.items()]
        content_type = resp_headers_dict.get("content-type", "")

        sp = urlsplit(req.url)
        query_list = [{"name": k, "value": v} for k, v in parse_qsl(sp.query, keep_blank_values=True)]

        post_data_obj: dict[str, Any] | None = None
        try:
            pd = req.post_data
            if pd:
                post_data_obj = {
                    "mimeType": req.headers.get("content-type", "application/octet-stream"),
                    "text": pd[:262144],
                }
        except Exception:
            post_data_obj = None

        body_bytes = b""
        ct_low = content_type.lower().strip()
        path_low = (sp.path or "").lower()
        is_css = ct_low.startswith("text/css") or path_low.endswith(".css")
        skip_heavy_body = is_css or ct_low.startswith(("image/", "font/", "audio/", "video/"))
        if not skip_heavy_body and resp.status not in (204, 301, 302, 303, 304, 307, 308):
            try:
                body_bytes = await asyncio.wait_for(resp.body(), timeout=8.0)
            except Exception:
                body_bytes = b""

        declared_size = len(body_bytes)
        if skip_heavy_body:
            try:
                declared_size = max(0, int(resp_headers_dict.get("content-length") or 0))
            except (TypeError, ValueError):
                declared_size = 0

        # Persist static JS / SourceMap / WASM artifacts to web_bundle/ first so we never
        # duplicate them inline inside in-memory HAR entries.
        persisted_asset_rel = ""
        if body_bytes and len(body_bytes) <= 15 * 1024 * 1024 and 200 <= resp.status < 300:
            rel_asset = _safe_rel_asset_path(req.url, content_type)
            if rel_asset is not None:
                dest = resolve_sandbox_path(self.bundle_dir / rel_asset)

                def _write_asset() -> str:
                    dest.parent.mkdir(parents=True, exist_ok=True)
                    dest.write_bytes(body_bytes)
                    return hashlib.sha256(body_bytes).hexdigest()

                sha256 = await asyncio.to_thread(_write_asset)
                persisted_asset_rel = str(dest.relative_to(self.bundle_dir))
                self.saved_assets[persisted_asset_rel] = {
                    "relative_path": persisted_asset_rel,
                    "absolute_path": str(dest),
                    "url": req.url,
                    "content_type": content_type,
                    "size_bytes": len(body_bytes),
                    "sha256": sha256,
                }

        content_obj: dict[str, Any] = {
            "size": declared_size,
            "mimeType": content_type or "application/octet-stream",
        }
        if persisted_asset_rel:
            content_obj["comment"] = f"persisted:web_bundle/{persisted_asset_rel}"
        elif (
            body_bytes
            and not is_css
            and len(body_bytes) <= 2 * 1024 * 1024
            and (self._body_bytes_used + len(body_bytes)) <= self._max_body_bytes
        ):
            if any(t in ct_low for t in ("json", "text", "javascript", "xml", "html", "urlencoded", "graphql")):
                content_obj["text"] = body_bytes.decode("utf-8", errors="replace")
            else:
                content_obj["text"] = base64.b64encode(body_bytes).decode("ascii")
                content_obj["encoding"] = "base64"
            self._body_bytes_used += len(body_bytes)

        har_req: dict[str, Any] = {
            "method": req.method,
            "url": req.url,
            "httpVersion": "HTTP/1.1",
            "cookies": [],
            "headers": req_headers,
            "queryString": query_list,
            "headersSize": -1,
            "bodySize": len(post_data_obj["text"]) if post_data_obj else 0,
        }
        if post_data_obj:
            har_req["postData"] = post_data_obj

        entry = {
            "startedDateTime": _iso_now(t_start),
            "time": elapsed_ms,
            "request": har_req,
            "response": {
                "status": resp.status,
                "statusText": resp.status_text or "",
                "httpVersion": "HTTP/1.1",
                "cookies": [],
                "headers": resp_headers,
                "content": content_obj,
                "redirectURL": resp_headers_dict.get("location", ""),
                "headersSize": -1,
                "bodySize": len(body_bytes),
            },
            "cache": {},
            "timings": {"send": 0, "wait": elapsed_ms, "receive": 0},
        }
        if len(self.entries) < 5000:
            self.entries.append(entry)

    @staticmethod
    def _summarize_har_api_endpoints(entries_snap: list[dict[str, Any]]) -> dict[str, Any]:
        """Build a compact, secret-free API endpoint index so callers can inspect key XHRs without full HAR scans."""
        static_exts = (
            ".png", ".jpg", ".jpeg", ".gif", ".webp", ".svg", ".ico",
            ".woff", ".woff2", ".ttf", ".otf", ".eot", ".css",
            ".mp4", ".webm", ".mp3", ".wav", ".map",
        )
        noise_mimes = ("image/", "font/", "audio/", "video/", "text/css")
        interesting_hdrs = {
            "authorization", "x-csrf-token", "x-xsrf-token", "csrf-token",
            "x-api-key", "x-auth-token", "x-token", "x-request-token",
        }
        domain_counts: dict[str, int] = {}
        auth_signals: set[str] = set()
        endpoint_map: dict[tuple[str, str], dict[str, Any]] = {}
        api_count = 0

        for idx, ent in enumerate(entries_snap):
            req = ent.get("request") or {}
            resp = ent.get("response") or {}
            raw_url = str(req.get("url") or "").strip()
            if not raw_url:
                continue
            sp = urlsplit(raw_url)
            if sp.scheme not in ("http", "https") or not sp.hostname:
                continue
            path_low = (sp.path or "/").lower()
            mime = str(((resp.get("content") or {}).get("mimeType")) or "").lower()
            if path_low.endswith(static_exts) or mime.startswith(noise_mimes):
                continue
            # Skip static JS bundles from API endpoint summary (already listed in `assets`)
            if ("javascript" in mime or path_low.endswith((".js", ".mjs", ".cjs"))) and str(req.get("method") or "GET").upper() == "GET":
                continue

            api_count += 1
            host = sp.hostname.lower()
            domain_counts[host] = domain_counts.get(host, 0) + 1

            for h in req.get("headers") or []:
                hname = str(h.get("name") or "").strip()
                hlow = hname.lower()
                if hlow in interesting_hdrs or (hlow.startswith("x-") and ("token" in hlow or "sign" in hlow or "auth" in hlow)):
                    auth_signals.add(f"header:{hname}")
                elif hlow == "cookie":
                    hval = str(h.get("value") or "")
                    for part in hval.split(";")[:12]:
                        if "=" in part:
                            ck_name = part.split("=", 1)[0].strip()
                            if ck_name and any(t in ck_name.lower() for t in ("sess", "token", "csrf", "xsrf", "auth", "jwt", "sid", "cf_")):
                                auth_signals.add(f"cookie:{ck_name[:40]}")

            method = str(req.get("method") or "GET").upper()
            clean_url = f"{sp.scheme}://{host}{sp.path or '/'}"[:180]
            q_keys = sorted({k[:32] for k, _ in parse_qsl(sp.query, keep_blank_values=True)})[:8] if sp.query else []
            key = (method, clean_url)
            existing = endpoint_map.get(key)
            status_code = int(resp.get("status") or 0)
            has_post = bool((req.get("postData") or {}).get("text"))
            if existing is None:
                endpoint_map[key] = {
                    "method": method,
                    "url": clean_url,
                    "calls": 1,
                    "last_status": status_code,
                    "mime_type": mime.split(";", 1)[0][:64],
                    "has_post_body": has_post,
                    "query_keys": q_keys,
                    "last_entry_index": idx,
                }
            else:
                existing["calls"] = int(existing["calls"]) + 1
                existing["last_status"] = status_code
                existing["has_post_body"] = bool(existing["has_post_body"] or has_post)
                existing["last_entry_index"] = idx

        # Rank mutating / JSON / auth endpoints ahead of plain HTML document loads.
        ranked = sorted(
            endpoint_map.values(),
            key=lambda item: (
                0 if item["method"] != "GET" else (1 if "json" in item["mime_type"] else 2),
                -int(item["last_entry_index"]),
            ),
        )[:15]
        top_domains = [
            {"domain": d, "requests": c}
            for d, c in sorted(domain_counts.items(), key=lambda kv: (-kv[1], kv[0]))[:10]
        ]
        return {
            "api_entry_count": api_count,
            "domains": top_domains,
            "auth_signals": sorted(auth_signals)[:16],
            "top_endpoints": ranked,
        }

    async def flush_to_disk(self) -> dict[str, Any]:
        """Atomically write network.har and manifest.json so REA can inspect immediately."""
        if self._tasks:
            await asyncio.wait(list(self._tasks), timeout=3.0)

        entries_snap = list(self.entries)
        assets_snap = list(self.saved_assets.values())
        api_summary = self._summarize_har_api_endpoints(entries_snap)
        har_doc = {
            "log": {
                "version": "1.2",
                "creator": {"name": "jinghong Camoucat Collector", "version": "1.0.0"},
                "pages": [
                    {
                        "startedDateTime": _iso_now(self.started_at),
                        "id": "page_1",
                        "title": self.capture_id,
                        "pageTimings": {"onContentLoad": -1, "onLoad": -1},
                    }
                ],
                "entries": entries_snap,
            }
        }
        manifest_doc = {
            "capture_id": self.capture_id,
            "updated_at": _iso_now(),
            "har_path": str(self.har_path),
            "bundle_dir": str(self.bundle_dir),
            "entry_count": len(entries_snap),
            "asset_count": len(assets_snap),
            "assets": assets_snap,
            "api_summary": api_summary,
        }

        def _write_files() -> None:
            # Ensure artifact dirs still exist if an earlier completed turn auto-cleaned intermediates.
            self.base_dir.mkdir(parents=True, exist_ok=True)
            self.bundle_dir.mkdir(parents=True, exist_ok=True)
            har_tmp = self.har_path.with_suffix(".har.tmp")
            with har_tmp.open("w", encoding="utf-8") as fh:
                json.dump(har_doc, fh, ensure_ascii=False)
            har_tmp.replace(self.har_path)
            m_tmp = self.manifest_path.with_suffix(".json.tmp")
            with m_tmp.open("w", encoding="utf-8") as fh:
                json.dump(manifest_doc, fh, ensure_ascii=False, indent=2)
            m_tmp.replace(self.manifest_path)

        await asyncio.to_thread(_write_files)
        return manifest_doc

    def search_network(
        self,
        *,
        url_keyword: str = "",
        method: str = "",
        status_code: int = 0,
        body_keyword: str = "",
        skip_static: bool = True,
        limit: int = 15,
        entry_index: int = -1,
    ) -> dict[str, Any]:
        """Filter captured XHR/API traffic, trace upstream token/cookie origins, and emit curl_cffi template."""
        static_exts = (
            ".png", ".jpg", ".jpeg", ".gif", ".webp", ".svg", ".ico", ".avif",
            ".woff", ".woff2", ".ttf", ".otf", ".eot", ".css", ".mp4", ".webm", ".mp3", ".map",
        )
        noise_mime_prefixes = ("image/", "font/", "audio/", "video/", "text/css")
        kw_url = (url_keyword or "").strip().lower()
        kw_method = (method or "").strip().upper()
        kw_body = (body_keyword or "").strip().lower()
        capped_limit = max(1, min(int(limit or 15), 50))

        snapshot_entries = list(self.entries)
        matched: list[tuple[int, dict[str, Any]]] = []

        if entry_index >= 0:
            if entry_index < len(snapshot_entries):
                matched.append((entry_index, snapshot_entries[entry_index]))
        else:
            for idx in range(len(snapshot_entries) - 1, -1, -1):
                ent = snapshot_entries[idx]
                req = ent.get("request") or {}
                resp = ent.get("response") or {}
                u = str(req.get("url") or "")
                m = str(req.get("method") or "GET").upper()
                st = int(resp.get("status") or 0)
                content = resp.get("content") or {}
                mime = str(content.get("mimeType") or "").lower()
                if skip_static:
                    path_low = urlsplit(u).path.lower()
                    if path_low.endswith(static_exts) or mime.startswith(noise_mime_prefixes):
                        continue
                if kw_url and kw_url not in u.lower():
                    continue
                if kw_method and m != kw_method:
                    continue
                if status_code > 0 and st != status_code:
                    continue
                if kw_body:
                    post_txt = str((req.get("postData") or {}).get("text") or "").lower()
                    resp_txt = str(content.get("text") or "")[:65536].lower()
                    if kw_body not in post_txt and kw_body not in resp_txt:
                        continue
                matched.append((idx, ent))
                if len(matched) >= capped_limit:
                    break

        def _trace_token_origins(target_idx: int, req_obj: dict[str, Any]) -> list[dict[str, Any]]:
            candidates: list[tuple[str, str]] = []
            interesting_hdrs = {
                "authorization", "x-csrf-token", "x-xsrf-token", "csrf-token",
                "x-api-key", "x-auth-token", "x-token", "x-request-token",
            }
            for h in req_obj.get("headers") or []:
                hname = str(h.get("name") or "").strip()
                hval = str(h.get("value") or "").strip()
                hlow = hname.lower()
                if not hval or len(hval) < 8:
                    continue
                if hlow in interesting_hdrs or (hlow.startswith("x-") and "token" in hlow):
                    tok = hval.split(" ", 1)[-1].strip() if hlow == "authorization" and " " in hval else hval
                    if len(tok) >= 8:
                        candidates.append((f"header:{hname}", tok[:96]))
                elif hlow == "cookie":
                    for part in hval.split(";"):
                        if "=" not in part:
                            continue
                        ck_k, ck_v = part.split("=", 1)
                        ck_k, ck_v = ck_k.strip(), ck_v.strip()
                        if len(ck_v) >= 8 and any(t in ck_k.lower() for t in ("sess", "token", "csrf", "xsrf", "auth", "jwt", "sid")):
                            candidates.append((f"cookie:{ck_k}", ck_v[:96]))

            traces: list[dict[str, Any]] = []
            seen_labels: set[str] = set()
            for label, needle in candidates[:8]:
                if label in seen_labels:
                    continue
                for prev_i in range(target_idx - 1, -1, -1):
                    prev_ent = snapshot_entries[prev_i]
                    prev_resp = prev_ent.get("response") or {}
                    prev_url = str((prev_ent.get("request") or {}).get("url") or "")
                    found_in = ""
                    for rh in prev_resp.get("headers") or []:
                        if str(rh.get("name") or "").lower() == "set-cookie" and needle in str(rh.get("value") or ""):
                            found_in = "response.set-cookie"
                            break
                    if not found_in:
                        prev_body = str((prev_resp.get("content") or {}).get("text") or "")[:131072]
                        if needle in prev_body:
                            found_in = "response.body"
                    if found_in:
                        seen_labels.add(label)
                        traces.append(
                            {
                                "target": label,
                                "origin_entry_index": prev_i,
                                "origin_url": prev_url,
                                "origin_method": str((prev_ent.get("request") or {}).get("method") or "GET"),
                                "found_in": found_in,
                            }
                        )
                        break
            return traces

        def _build_templates(req_obj: dict[str, Any]) -> dict[str, Any]:
            skip_hdrs = {
                "host", "content-length", "connection", "accept-encoding",
                "sec-ch-ua", "sec-ch-ua-mobile", "sec-ch-ua-platform",
                "sec-fetch-dest", "sec-fetch-mode", "sec-fetch-site", "sec-fetch-user",
                "upgrade-insecure-requests", "priority", "te",
            }
            clean_headers: dict[str, str] = {}
            cookies_dict: dict[str, str] = {}
            for h in req_obj.get("headers") or []:
                hn = str(h.get("name") or "").strip()
                hv = str(h.get("value") or "").strip()
                if not hn or hn.startswith(":") or hn.lower() in skip_hdrs:
                    continue
                if hn.lower() == "cookie":
                    for part in hv.split(";"):
                        if "=" in part:
                            ck, cv = part.split("=", 1)
                            cookies_dict[ck.strip()] = cv.strip()
                    continue
                clean_headers[hn] = hv

            m = str(req_obj.get("method") or "GET").upper()
            u = str(req_obj.get("url") or "")
            pd = (req_obj.get("postData") or {}).get("text")
            parsed_json: Any = None
            if isinstance(pd, str) and pd.strip():
                ct = str((req_obj.get("postData") or {}).get("mimeType") or "").lower()
                if "json" in ct or pd.lstrip().startswith(("{", "[")):
                    try:
                        parsed_json = json.loads(pd)
                    except Exception:
                        parsed_json = None

            proto_args: dict[str, Any] = {
                "method": m,
                "url": u,
                "headers": clean_headers,
            }
            if cookies_dict:
                proto_args["cookies"] = cookies_dict
            if parsed_json is not None:
                proto_args["json_body"] = parsed_json
            elif isinstance(pd, str) and pd:
                proto_args["body"] = pd[:4096]

            py_lines = [
                "from curl_cffi import requests",
                "import jinghong_runtime as jh",
                "",
                "proxy = jh.get_proxy()",
                "proxies = {'http': proxy, 'https': proxy} if proxy else None",
                f"headers = {repr(clean_headers)}",
            ]
            if cookies_dict:
                py_lines.append(f"cookies = {repr(cookies_dict)}")
            call_kw = ["headers=headers", "impersonate='firefox'", "proxies=proxies", "timeout=30"]
            if cookies_dict:
                call_kw.append("cookies=cookies")
            if parsed_json is not None:
                py_lines.append(f"payload = {repr(parsed_json)}")
                call_kw.append("json=payload")
            elif isinstance(pd, str) and pd:
                py_lines.append(f"raw_body = {repr(pd[:4096])}")
                call_kw.append("data=raw_body")
            py_lines.append(f"resp = requests.request({repr(m)}, {repr(u)}, {', '.join(call_kw)})")
            py_lines.append("print(resp.status_code, resp.text[:500])")
            return {
                "protocol_http_request_args": proto_args,
                "curl_cffi_python": "\n".join(py_lines),
            }

        items: list[dict[str, Any]] = []
        for idx, ent in matched:
            req = ent.get("request") or {}
            resp = ent.get("response") or {}
            content = resp.get("content") or {}
            resp_text = str(content.get("text") or "")
            if content.get("encoding") == "base64":
                resp_preview = f"[binary base64, {content.get('size', 0)} bytes]"
            else:
                resp_preview = resp_text[:1200]
            post_preview = str((req.get("postData") or {}).get("text") or "")[:800]
            row_item: dict[str, Any] = {
                "entry_index": idx,
                "method": str(req.get("method") or "GET"),
                "url": str(req.get("url") or ""),
                "status": int(resp.get("status") or 0),
                "mime_type": str(content.get("mimeType") or ""),
                "time_ms": ent.get("time", 0),
                "request_body_preview": post_preview,
                "response_preview": resp_preview,
            }
            if len(items) == 0:
                row_item["token_origins"] = _trace_token_origins(idx, req)
                row_item["templates"] = _build_templates(req)
            items.append(row_item)

        return {
            "total_captured": len(snapshot_entries),
            "matched_count": len(items),
            "matches": items,
        }

