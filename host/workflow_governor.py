"""Deterministic per-run workflow governor to prevent model improvisation & analysis loops.

Enforces structured execution and analysis discipline at the host orchestrator layer
without relying on prose compliance alone:

1. **Protocol-blocker short-circuit**: stops repeated HTTP probes against hosts that
   already returned `protocol_supported: false` (Cloudflare/WAF/JS interstitials),
   steering immediately to Camoucat fallback or proxy rotation.
2. **Heavy analysis deduplication**: caches completed REA bundle/HAR analyses per
   artifact epoch so the model cannot waste 30-180s re-running full scans on unchanged
   artifacts instead of paging retained `evidence_id` views.
3. **Unchanged-page stagnation & redundant-snapshot breaker**: computes deterministic
   DOM/URL signatures per `browser_id` and blocks identical actions that leave the
   page unchanged (even when interleaved with mail polling or snapshots).
4. **Mail verification poll-loop breaker**: tracks consecutive `found=False` misses
   per mailbox independently of intervening clicks (preventing resend/poll spin loops).
5. **Blind post-navigation snapshot-ref guard**: prevents intra-turn speculative clicks
   using `e1..eN` refs after an earlier navigation/tab switch in the same turn.
6. **Human-verification hint deduplication**: ensures challenge guidance is emitted
   at most once per unique `(browser_id, url, verification_reason)` instead of flooding
   conversation history with repeated user prompt turns.
"""

from __future__ import annotations

import ast
import hashlib
import json
import os
import re
from pathlib import Path
from typing import Any, Callable, Iterable, Sequence
from urllib.parse import urlsplit

from .failure_guard import fingerprint as tool_fingerprint
from .tool_dag import normalize_browser_id

_SNAPSHOT_REF_RE = re.compile(r"^@?[eE]\d+$")

_NAV_TOOLS = frozenset(
    {
        "browser_goto",
        "browser_switch_tab",
        "browser_close_tab",
    }
)

_REF_ACTION_TOOLS = frozenset({"browser_click", "browser_type", "browser_drag"})

_BROWSER_SNAPSHOT_TOOLS = frozenset(
    {
        "browser_goto",
        "browser_snapshot",
        "browser_click",
        "browser_type",
        "browser_act_batch",
        "browser_press_key",
        "browser_scroll",
        "browser_drag",
        "browser_switch_tab",
        "browser_close_tab",
    }
)

_REPEATABLE_INTERACTION_TOOLS = frozenset(
    {
        "browser_click",
        "browser_act_batch",
        "browser_press_key",
        "browser_drag",
        "browser_goto",
    }
)

_HEAVY_ANALYSIS_TOOLS = frozenset(
    {
        "rea_analyze_js_bundle",
        "rea_inspect_har_capture",
    }
)

_NON_STAGNATION_PRESS_KEYS = frozenset(
    {
        "pagedown",
        "pageup",
        "arrowdown",
        "arrowup",
        "arrowleft",
        "arrowright",
        "home",
        "end",
        "tab",
        "shift+tab",
        "backspace",
        "delete",
        "space",
        " ",
        "escape",
        "esc",
    }
)

_MAX_GOVERNOR_MAP_ENTRIES = 256


def _is_constant_expr(node: ast.AST) -> bool:
    if isinstance(node, ast.Constant):
        return True
    if isinstance(node, ast.JoinedStr):
        return all(_is_constant_expr(v) for v in node.values)
    if isinstance(node, ast.FormattedValue):
        return _is_constant_expr(node.value)
    if isinstance(node, (ast.Tuple, ast.List, ast.Set)):
        return all(_is_constant_expr(elt) for elt in node.elts)
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, (ast.UAdd, ast.USub, ast.Not)):
        return _is_constant_expr(node.operand)
    return False


def _is_trivial_noop_python(raw_code: str) -> bool:
    """Return True when inline Python code performs zero real work (only pass / literals / constant print)."""
    code = str(raw_code or "").strip()
    if not code or len(code) > 600:
        return False
    try:
        tree = ast.parse(code)
    except SyntaxError:
        return False
    body = tree.body
    if not body or len(body) > 5:
        return False
    for stmt in body:
        if isinstance(stmt, ast.Pass):
            continue
        if isinstance(stmt, ast.Expr):
            val = stmt.value
            if _is_constant_expr(val):
                continue
            if (
                isinstance(val, ast.Call)
                and isinstance(val.func, ast.Name)
                and val.func.id == "print"
                and all(_is_constant_expr(a) for a in val.args)
                and all(_is_constant_expr(kw.value) for kw in val.keywords)
            ):
                continue
        return False
    return True


def _is_stagnation_exempt_interaction(tool: str, args: dict[str, Any]) -> bool:
    if tool == "browser_press_key":
        key = str(args.get("key") or "").strip().lower()
        return key in _NON_STAGNATION_PRESS_KEYS
    return False


def _trim_map(mapping: dict[Any, Any], limit: int = _MAX_GOVERNOR_MAP_ENTRIES) -> None:
    while len(mapping) > limit:
        oldest = next(iter(mapping))
        mapping.pop(oldest, None)


def _normalize_url_scope(raw_url: str) -> tuple[str, str]:
    """Return `(host, normalized_path_prefix)` for protocol-blocker tracking."""
    clean = str(raw_url or "").strip()
    if not clean:
        return "", ""
    sp = urlsplit(clean)
    host = (sp.hostname or "").strip().lower()
    segs = [s for s in (sp.path or "/").split("/") if s][:2]
    path_prefix = "/" + "/".join(segs)
    return host, path_prefix


def _normalize_artifact_path(raw_path: Any) -> str:
    text = str(raw_path or "").strip().replace("\\", "/")
    while text.startswith("./"):
        text = text[2:]
    if text.startswith("/sandbox/"):
        text = text[len("/sandbox/") :]
    elif text.startswith("sandbox/"):
        text = text[len("sandbox/") :]
    return "/".join(p for p in text.lstrip("/").split("/") if p and p != ".")


def _paths_overlap(a: str, b: str) -> bool:
    if not a or not b:
        return False
    return a == b or a.startswith(f"{b}/") or b.startswith(f"{a}/")


def compute_sandbox_artifact_fingerprint(
    sandbox_root: Path | str | None,
    raw_path: str,
    *,
    run_id: str = "",
    browser_id: str = "",
) -> str:
    """Compute a fast `(size, mtime_ns)` / directory tree fingerprint for a sandbox artifact.

    Resolves both direct `/sandbox/...` paths and per-run `artifacts/run_<id>/...` targets
    strictly within `sandbox_root`. Returns `""` when the path does not exist on disk.
    """
    if not sandbox_root:
        return ""
    norm = _normalize_artifact_path(raw_path)
    if not norm or ".." in norm.split("/"):
        return ""
    try:
        root = Path(sandbox_root).resolve()
    except OSError:
        return ""

    candidates: list[Path] = [root / norm]
    if run_id:
        clean_run = re.sub(r"[^A-Za-z0-9_-]", "_", str(run_id).strip())
        if clean_run.startswith("run_"):
            clean_run = clean_run[len("run_") :]
        run_dir = f"run_{clean_run}" if clean_run else ""
        clean_bid = normalize_browser_id(browser_id)
        has_bid_sub = bool(clean_bid and clean_bid != "default")

        if run_dir:
            for bucket in ("artifacts", "tmp", "workspace"):
                prefix = f"{bucket}/"
                if norm.startswith(prefix) and not norm.startswith(f"{bucket}/{run_dir}/"):
                    rel_sub = norm[len(prefix) :]
                    if has_bid_sub and bucket in ("artifacts", "tmp"):
                        candidates.insert(0, root / bucket / run_dir / "browsers" / clean_bid / rel_sub)
                        candidates.append(root / bucket / run_dir / rel_sub)
                    else:
                        candidates.insert(0, root / bucket / run_dir / rel_sub)
                    break
            else:
                if has_bid_sub:
                    candidates.append(root / "artifacts" / run_dir / "browsers" / clean_bid / norm)
                    candidates.append(root / "tmp" / run_dir / "browsers" / clean_bid / norm)
                candidates.append(root / "artifacts" / run_dir / norm)
                candidates.append(root / "tmp" / run_dir / norm)
                candidates.append(root / "workspace" / run_dir / norm)

    target: Path | None = None
    for cand in candidates:
        try:
            resolved = cand.resolve()
            resolved.relative_to(root)
        except (OSError, ValueError):
            continue
        if resolved.exists():
            target = resolved
            break
    if target is None:
        return ""

    try:
        st = target.stat()
        if target.is_file():
            # Hash full content for <= 1 MiB files; sample head + tail 64 KiB for larger captures.
            h = hashlib.blake2b(digest_size=8)
            with open(target, "rb") as fh:
                if st.st_size <= 1_048_576:
                    h.update(fh.read())
                else:
                    h.update(fh.read(65_536))
                    fh.seek(max(0, st.st_size - 65_536))
                    h.update(fh.read(65_536))
            return f"f:{st.st_size}:{st.st_mtime_ns}:{h.hexdigest()}"
        if target.is_dir():
            count = 0
            total_size = 0
            max_mtime_ns = st.st_mtime_ns
            h = hashlib.blake2b(digest_size=8)
            capped = False
            for dirpath, dirnames, filenames in os.walk(target):
                dirnames.sort()
                filenames.sort()
                for fname in filenames:
                    count += 1
                    if count > 2500:
                        capped = True
                        break
                    fpath = os.path.join(dirpath, fname)
                    try:
                        fst = os.stat(fpath)
                    except OSError:
                        continue
                    total_size += fst.st_size
                    if fst.st_mtime_ns > max_mtime_ns:
                        max_mtime_ns = fst.st_mtime_ns
                    rel = os.path.relpath(fpath, target)
                    h.update(f"{rel}|{fst.st_size}|{fst.st_mtime_ns}\n".encode("utf-8", errors="ignore"))
                    if fst.st_size <= 65_536:
                        try:
                            with open(fpath, "rb") as sfh:
                                h.update(sfh.read(4096))
                        except OSError:
                            pass
                if capped:
                    break
            cap_tag = ":capped" if capped else ""
            return f"d:{count}:{total_size}:{max_mtime_ns}:{h.hexdigest()}{cap_tag}"
    except OSError:
        return ""
    return ""


def compute_page_signature(result: Any) -> str:
    """Compute a stable short digest representing visible page URL, title, and DOM state.

    Returns `""` when `result` does not look like a browser page snapshot.
    """
    if not isinstance(result, dict):
        return ""
    if "url" not in result:
        return ""
    if not any(k in result for k in ("interactive_elements", "aria_snapshot", "text_preview")):
        return ""

    url = str(result.get("url") or "").strip()
    title = str(result.get("title") or "").strip()
    active_tab = str(result.get("active_tab_id") or "").strip()
    hv = bool(result.get("human_verification_required"))
    hv_reason = str(result.get("verification_reason") or "").strip()
    elems = result.get("interactive_elements")
    elem_sigs: list[str] = []
    if isinstance(elems, list):
        for item in elems[:80]:
            if not isinstance(item, dict):
                continue
            state_bits: list[str] = []
            for sk in ("checked", "selected", "disabled", "expanded", "aria_checked", "aria-checked"):
                if sk in item and item.get(sk) is not None:
                    state_bits.append(f"{sk}={item.get(sk)}")
            val_preview = str(item.get("value") or "")[:60]
            elem_sigs.append(
                "|".join(
                    (
                        str(item.get("ref") or ""),
                        str(item.get("tag") or item.get("role") or ""),
                        str(item.get("type") or ""),
                        str(item.get("text") or item.get("label") or item.get("placeholder") or "")[:50],
                        str(item.get("href") or "")[:60],
                        val_preview,
                        ",".join(state_bits),
                    )
                )
            )
    full_text = str(result.get("text_preview") or "")
    text_digest = hashlib.sha1(full_text.encode("utf-8", errors="ignore")).hexdigest()[:12] if full_text else ""
    aria_text = str(result.get("aria_snapshot") or "")
    aria_digest = hashlib.sha1(aria_text.encode("utf-8", errors="ignore")).hexdigest()[:12] if aria_text else ""
    scroll_pos = [
        result.get("scroll_x", result.get("scrollX")),
        result.get("scroll_y", result.get("scrollY")),
    ]
    raw_sig = json.dumps(
        {
            "u": url,
            "t": title,
            "tab": active_tab,
            "hv": hv,
            "hvr": hv_reason,
            "ec": len(elems) if isinstance(elems, list) else 0,
            "es": elem_sigs,
            "tx": full_text[:400],
            "txh": text_digest,
            "arh": aria_digest,
            "sc": scroll_pos,
        },
        ensure_ascii=False,
        sort_keys=True,
    )
    return hashlib.sha1(raw_sig.encode("utf-8", errors="ignore")).hexdigest()[:16]


def find_blind_post_nav_refs(tool_calls: Sequence[Any]) -> dict[str, str]:
    """Identify intra-turn calls that blindly guess snapshot `e#` refs after a navigation.

    Returns `{tool_call_id: reason}` for calls that must be rejected before execution.
    CSS selectors (e.g. `input[name="email"]`) remain allowed.
    """
    navigated_bids: set[str] = set()
    flagged: dict[str, str] = {}
    for idx, call in enumerate(tool_calls):
        cid = str(getattr(call, "id", "") or f"call_{idx}")
        tname = str(getattr(call, "name", "") or "").strip()
        args = getattr(call, "arguments", None)
        args_dict = args if isinstance(args, dict) else {}
        bid = normalize_browser_id(args_dict.get("browser_id"))

        if tname in _REF_ACTION_TOOLS and bid in navigated_bids:
            targets = [str(args_dict.get("target") or "").strip()]
            if tname == "browser_drag":
                targets.append(str(args_dict.get("end_target") or "").strip())
            bad_refs = [t for t in targets if t and _SNAPSHOT_REF_RE.fullmatch(t)]
            if bad_refs:
                flagged[cid] = (
                    f"同轮前置导航/切页将刷新页面 DOM，禁止在同一轮里盲猜旧元素 ref（{', '.join(bad_refs)}）；"
                    "请先等待本轮导航返回的最新快照，再按新 ref 操作（或使用明确 CSS 选择器）。"
                )
                continue
        elif tname == "browser_act_batch" and bid in navigated_bids:
            raw_steps = args_dict.get("steps")
            if isinstance(raw_steps, list):
                bad_refs = []
                for step in raw_steps:
                    if not isinstance(step, dict):
                        continue
                    act = str(step.get("action") or "").strip().lower()
                    if act in ("click", "type"):
                        st_target = str(step.get("target") or "").strip()
                        if st_target and _SNAPSHOT_REF_RE.fullmatch(st_target) and st_target not in bad_refs:
                            bad_refs.append(st_target)
                if bad_refs:
                    flagged[cid] = (
                        f"同轮前置导航/切页将刷新页面 DOM，禁止在同一轮里盲猜旧元素 ref（{', '.join(bad_refs)}）；"
                        "请先等待本轮导航返回的最新快照，再按新 ref 操作（或使用明确 CSS 选择器）。"
                    )
                    continue

        if (
            tname in _NAV_TOOLS
            or (
                tname == "browser_open_session"
                and (bool(args_dict.get("reset")) or bool(str(args_dict.get("initial_url") or "").strip()))
            )
            or (tname == "browser_new_tab" and args_dict.get("switch", True) is not False)
        ):
            navigated_bids.add(bid)
    return flagged


class WorkflowGovernor:
    """Per-run deterministic guardrail and analysis-efficiency tracker."""

    def __init__(
        self,
        *,
        protocol_block_limit: int = 2,
        no_progress_limit: int = 2,
        redundant_snapshot_limit: int = 2,
        mail_miss_limit: int = 2,
        noop_python_limit: int = 3,
        artifact_fingerprint_fn: Callable[[str], str] | None = None,
    ) -> None:
        self.protocol_block_limit = max(2, int(protocol_block_limit))
        self.no_progress_limit = max(2, int(no_progress_limit))
        self.redundant_snapshot_limit = max(2, int(redundant_snapshot_limit))
        self.mail_miss_limit = max(2, int(mail_miss_limit))
        self.noop_python_limit = max(2, int(noop_python_limit))
        self._artifact_fingerprint_fn = artifact_fingerprint_fn

        self.stage: str = "idle"
        self._proxy_epoch: dict[str, int] = {}
        # Targeted per-path mutation versions (used alongside real filesystem fingerprints
        # so writing an unrelated script never invalidates unrelated REA analysis caches).
        self._path_versions: dict[str, int] = {}
        # `(bid, host, path_prefix, proxy_epoch)` -> consecutive protocol_supported=False hits
        self._protocol_blocks: dict[tuple[str, str, str, int], tuple[int, str]] = {}
        # `(tool, norm_path, subset_fp)` -> cached `{evidence_id, parent_evidence_id, fs_fp, path_ver}`
        self._analysis_cache: dict[tuple[str, str, str], dict[str, Any]] = {}
        # `browser_id` -> latest page signature and URL
        self._page_sigs: dict[str, str] = {}
        self._page_urls: dict[str, str] = {}
        # `(browser_id, page_sig, action_fp)` -> count of times action left page_sig unchanged
        self._no_progress_counts: dict[tuple[str, str, str], int] = {}
        # `browser_id` -> consecutive unchanged `browser_snapshot` count
        self._snapshot_streaks: dict[str, int] = {}
        # `(email_lower, subject_kw_lower, sender_kw_lower)` -> consecutive found=False misses
        self._mail_misses: dict[tuple[str, str, str], int] = {}
        # `email_lower` -> total consecutive found=False misses across filter tweaks
        self._mail_email_misses: dict[str, int] = {}
        # `browser_id` -> last emitted `(url, verification_reason)` to avoid spamming [提示]
        self._last_hv_hint: dict[str, tuple[str, str]] = {}
        # Consecutive trivial print/pass-only inline `sandbox_run_python` spin-loop count
        self._noop_python_streak: int = 0

    def set_artifact_fingerprint_fn(self, fn: Callable[..., str] | None) -> None:
        """Attach a host-side filesystem fingerprinter for per-artifact REA cache invalidation."""
        self._artifact_fingerprint_fn = fn

    def _artifact_fs_fingerprint(self, norm_path: str, browser_id: str = "default") -> str:
        fn = self._artifact_fingerprint_fn
        if fn is None or not norm_path:
            return ""
        try:
            try:
                return str(fn(norm_path, browser_id) or "")
            except TypeError:
                return str(fn(norm_path) or "")
        except Exception:
            return ""

    def reset_for_new_turn(self) -> None:
        """Clear transient stagnation, snapshot, and mail-miss counters at the start of a new user turn."""
        self._no_progress_counts.clear()
        self._snapshot_streaks.clear()
        self._mail_misses.clear()
        self._mail_email_misses.clear()
        self._noop_python_streak = 0
        self._last_hv_hint.clear()
        self._protocol_blocks.clear()

    def _artifact_path_version(self, norm_path: str) -> int:
        if not norm_path:
            return 0
        ver = 0
        for mutated_path, count in self._path_versions.items():
            if _paths_overlap(norm_path, mutated_path):
                ver += count
        return ver

    def _bump_mutated_paths(self, paths: Iterable[str]) -> None:
        seen: set[str] = set()
        for raw in paths:
            norm = _normalize_artifact_path(raw)
            if not norm or norm in seen:
                continue
            seen.add(norm)
            self._path_versions[norm] = self._path_versions.get(norm, 0) + 1
            for key in list(self._analysis_cache.keys()):
                if _paths_overlap(key[1], norm):
                    self._analysis_cache.pop(key, None)

    def _analysis_key(self, tool: str, args: dict[str, Any]) -> tuple[str, str, str] | None:
        if tool == "rea_analyze_js_bundle":
            path = _normalize_artifact_path(args.get("input_path"))
            if not path:
                return None
            subset = sorted(str(x).strip() for x in (args.get("source_paths") or []) if str(x).strip())
            return (tool, path, ",".join(subset))
        if tool == "rea_inspect_har_capture":
            path = _normalize_artifact_path(args.get("capture_path"))
            if not path:
                return None
            ords = sorted(int(x) for x in (args.get("record_ordinals") or []) if isinstance(x, int) and not isinstance(x, bool))
            return (tool, path, ",".join(str(x) for x in ords))
        return None

    def _clear_browser_stagnation(self, bid: str) -> None:
        self._page_sigs.pop(bid, None)
        self._page_urls.pop(bid, None)
        self._snapshot_streaks.pop(bid, None)
        self._last_hv_hint.pop(bid, None)
        for k in [k for k in self._no_progress_counts if k[0] == bid]:
            self._no_progress_counts.pop(k, None)

    def preflight(self, tool: str, arguments: dict[str, Any] | None) -> dict[str, Any] | None:
        """Return a short-circuit payload (skipping sandbox execution) when a guardrail trips."""
        args = arguments if isinstance(arguments, dict) else {}
        bid = normalize_browser_id(args.get("browser_id"))

        # 1. Protocol-blocked host short-circuit
        if tool == "protocol_http_request":
            host, path_prefix = _normalize_url_scope(str(args.get("url") or ""))
            if host:
                pe = self._proxy_epoch.get(bid, 0)
                hit = self._protocol_blocks.get((bid, host, path_prefix, pe))
                if hit and hit[0] >= self.protocol_block_limit:
                    return {
                        "ok": False,
                        "error": (
                            f"目标 {host}{path_prefix} 在当前代理下已连续 {hit[0]} 次触发协议层拦截"
                            f"（{hit[1] or 'protocol_supported=false'}），系统已中止继续试探纯 HTTP。"
                        ),
                        "error_kind": "workflow_protocol_blocked",
                        "protocol_supported": False,
                        "fallback_recommended": "browser",
                        "retryable": False,
                        "hint": (
                            "不要继续用 protocol_http_request 反复试探被拦截接口："
                            "请直接调用 browser_open_session + browser_goto 进行 Camoucat 探索/执行，"
                            "或先调用 proxy_allocate_slot 更换出口 IP 后再测。"
                        ),
                    }

        # 2. Heavy REA analysis deduplication cache (per-artifact fingerprint + targeted invalidation)
        if tool in _HEAVY_ANALYSIS_TOOLS:
            akey = self._analysis_key(tool, args)
            if akey and akey in self._analysis_cache:
                cached = self._analysis_cache[akey]
                cur_path_ver = self._artifact_path_version(akey[1])
                cached_path_ver = int(cached.get("path_ver") or 0)
                if self._artifact_fingerprint_fn is not None:
                    cur_fs_fp = self._artifact_fs_fingerprint(akey[1], bid)
                    cached_fs_fp = str(cached.get("fs_fp") or "")
                    cache_valid = bool(cur_fs_fp) and bool(cached_fs_fp) and cur_fs_fp == cached_fs_fp and cur_path_ver == cached_path_ver
                else:
                    cache_valid = cur_path_ver == cached_path_ver
                if cache_valid:
                    return {
                        "ok": True,
                        "cached_by_workflow": True,
                        "already_analyzed": True,
                        "tool": tool,
                        "evidence_id": cached.get("evidence_id", ""),
                        "parent_evidence_id": cached.get("parent_evidence_id", ""),
                        "target_path": akey[1],
                        "hint": (
                            "该产物已在本轮完成分析且文件指纹未发生变化，系统已跳过重复全量扫描以保证分析性能；"
                            "请直接使用 rea_inspect_evidence_view（传入 parent_evidence_id / evidence_id）"
                            "或 result_read 按需分页读取所需字段。"
                        ),
                    }
                # Underlying file changed (or could not be verified on disk) -> drop stale cache entry and re-analyze.
                self._analysis_cache.pop(akey, None)

        # 3. Redundant consecutive `browser_snapshot` on an unchanged page
        if tool == "browser_snapshot":
            streak = self._snapshot_streaks.get(bid, 0)
            if streak >= self.redundant_snapshot_limit:
                cur_url = self._page_urls.get(bid, "")
                return {
                    "ok": False,
                    "error": (
                        f"页面（{cur_url or bid}）在连续 {streak} 次快照中无任何变化，"
                        "已跳过重复的 browser_snapshot 调用。"
                    ),
                    "error_kind": "workflow_no_progress",
                    "retryable": False,
                    "hint": (
                        "不要连续空轮询 browser_snapshot（browser_goto/click/type/drag 本身已返回最新快照）。"
                        "请直接基于当前页面执行下一步动作、切换策略或调用 browser_wait_for_human。"
                    ),
                }

        # 4. Identical no-progress browser interaction on the exact same unchanged DOM
        if tool in _REPEATABLE_INTERACTION_TOOLS and not _is_stagnation_exempt_interaction(tool, args):
            sig = self._page_sigs.get(bid, "")
            if sig:
                act_fp = tool_fingerprint(tool, args)
                cnt = self._no_progress_counts.get((bid, sig, act_fp), 0)
                if cnt >= self.no_progress_limit:
                    return {
                        "ok": False,
                        "error": (
                            f"{tool} 在当前未变化的页面状态下已连续执行 {cnt} 次且 DOM/URL 无任何变化，"
                            "系统已阻止再次重复同一动作。"
                        ),
                        "error_kind": "workflow_no_progress",
                        "retryable": False,
                        "hint": (
                            "同一操作在未变化的页面上反复执行不会推进进度。"
                            "请检查是否被验证码/校验提示/按钮禁用阻塞，改为更换操作目标、检查网络请求，或调用 browser_wait_for_human。"
                        ),
                    }

        # 5. Mail verification poll-loop breaker
        if tool == "mail_wait_verification":
            email = str(args.get("email") or "").strip().lower()
            if email:
                mkey = (
                    email,
                    str(args.get("subject_keyword") or "").strip().lower(),
                    str(args.get("sender_keyword") or "").strip().lower(),
                )
                exact_misses = self._mail_misses.get(mkey, 0)
                total_misses = self._mail_email_misses.get(email, 0)
                if exact_misses >= self.mail_miss_limit or total_misses >= self.mail_miss_limit + 1:
                    return {
                        "ok": False,
                        "error": (
                            f"邮箱 {email} 已连续 {max(exact_misses, total_misses)} 次未收到验证邮件，"
                            "系统已中止继续盲目轮询/重发循环。"
                        ),
                        "error_kind": "workflow_mail_stalled",
                        "retryable": False,
                        "hint": (
                            "请停止「重发 → 轮询」死循环：先核对目标页面是否真正发送成功、是否触发站点限流或邮箱被拒；"
                            "如需更换邮箱请重新 mail_lease_address，或调用 browser_wait_for_human(kind='otp' 或 'browser') 请求操作员协助。"
                        ),
                    }

        # 6. Trivial/no-op inline `sandbox_run_python` spin-loop breaker
        if (
            tool == "sandbox_run_python"
            and not str(args.get("script_path") or "").strip()
            and _is_trivial_noop_python(str(args.get("code") or ""))
            and self._noop_python_streak >= self.noop_python_limit
        ):
            return {
                "ok": False,
                "error": (
                    f"检测到连续 {self._noop_python_streak} 次无实际操作的空跑 Python 调用（仅 print/pass），"
                    "已中止继续空转以避免浪费上下文与步数。"
                ),
                "error_kind": "workflow_noop_loop",
                "retryable": False,
                "hint": (
                    "禁止再调用空跑 print/pass 的 sandbox_run_python。"
                    "请直接调用目标工具完成操作；若所需工具确实不可用或任务已受阻，请立即停止工具调用并向操作员如实汇报当前状态与解决方案。"
                ),
            }

        return None

    def observe(self, tool: str, arguments: dict[str, Any] | None, result: Any) -> dict[str, Any] | None:
        """Record a completed tool call and optionally return a concise workflow directive."""
        args = arguments if isinstance(arguments, dict) else {}
        bid = normalize_browser_id(args.get("browser_id"))
        res_dict = result if isinstance(result, dict) else {}
        directive: dict[str, Any] | None = None

        # Track workflow stage transitions
        if tool == "protocol_http_request":
            self.stage = "protocol"
        elif tool in _HEAVY_ANALYSIS_TOOLS or tool in ("rea_inspect_evidence_view", "rea_call_any_tool", "result_read"):
            self.stage = "analysis"
        elif tool in _BROWSER_SNAPSHOT_TOOLS or tool == "browser_open_session":
            self.stage = "browser"
        elif tool == "task_validate":
            self.stage = "verification"

        # Proxy rotation resets protocol-block counters for that browser_id
        if tool == "proxy_allocate_slot" and not res_dict.get("error") and res_dict.get("ok") is not False:
            self._proxy_epoch[bid] = self._proxy_epoch.get(bid, 0) + 1

        # Targeted file / capture writes invalidate ONLY overlapping REA analysis cache entries.
        if not res_dict.get("error") and res_dict.get("ok") is not False:
            if tool == "browser_export_artifacts":
                mutated: list[str] = ["artifacts"]
                for k in ("har", "har_path", "bundle_dir", "web_bundle", "output_dir", "capture_dir"):
                    val = str(res_dict.get(k) or "").strip()
                    if val:
                        mutated.append(val)
                self._bump_mutated_paths(mutated)
            elif tool == "sandbox_fs" and str(args.get("action") or args.get("op") or "").strip().lower() in {
                "write",
                "append",
                "delete",
                "remove",
                "move",
                "rename",
            }:
                mutated = [str(args.get("path") or ""), str(res_dict.get("path") or "")]
                self._bump_mutated_paths(mutated)
            elif tool == "sandbox_run_python" and self._artifact_fingerprint_fn is None:
                # Without a live filesystem fingerprinter, defensively bump workspace/tmp/artifacts
                # when a script runs cleanly and may have rewritten local files.
                if res_dict.get("exit_code") in (0, None):
                    self._bump_mutated_paths(["tmp", "workspace"])
            elif tool == "protocol_http_request" and bool(str(args.get("save_to_path") or "").strip()):
                mutated = [str(args.get("save_to_path") or ""), str(res_dict.get("saved_path") or "")]
                self._bump_mutated_paths(mutated)
            _trim_map(self._path_versions)

        # Human takeover or fresh browser lifecycle clears stagnation & mail loop counters
        if tool == "browser_wait_for_human" and res_dict.get("resumed_by_human"):
            self._clear_browser_stagnation(bid)
            self._mail_misses.clear()
            self._mail_email_misses.clear()
            return None
        if tool == "browser_close_session" or (tool == "browser_open_session" and bool(args.get("reset"))):
            self._clear_browser_stagnation(bid)
            return None

        # Record protocol blockers
        if tool == "protocol_http_request":
            host, path_prefix = _normalize_url_scope(str(args.get("url") or ""))
            if host:
                pe = self._proxy_epoch.get(bid, 0)
                pkey = (bid, host, path_prefix, pe)
                if res_dict.get("protocol_supported") is False:
                    prev_cnt = self._protocol_blocks.get(pkey, (0, ""))[0]
                    new_cnt = prev_cnt + 1
                    reason = str(res_dict.get("protocol_blocked_reason") or "JS/TLS/人机拦截")[:160]
                    self._protocol_blocks[pkey] = (new_cnt, reason)
                    _trim_map(self._protocol_blocks)
                    directive = {
                        "code": "protocol_fallback_required",
                        "blocked_count": new_cnt,
                        "action": (
                            "协议层已被拦截，请立即改用 browser_open_session 抓包/执行，或先 proxy_allocate_slot 切换代理槽位；"
                            "不要重复试探同一被拦截 HTTP 接口。"
                        ),
                    }
                elif not res_dict.get("error") and int(res_dict.get("status_code") or 0) < 400:
                    self._protocol_blocks.pop(pkey, None)

        # Cache successful heavy REA analyses keyed by artifact path + real file fingerprint
        if tool in _HEAVY_ANALYSIS_TOOLS and not res_dict.get("error") and res_dict.get("ok") is not False and not res_dict.get("is_error"):
            akey = self._analysis_key(tool, args)
            if akey:
                ev_id = str(res_dict.get("evidence_id") or "")
                parent_ev_id = str(res_dict.get("parent_evidence_id") or "")
                if ev_id or parent_ev_id:
                    fs_fp = self._artifact_fs_fingerprint(akey[1], bid)
                    if self._artifact_fingerprint_fn is None or fs_fp:
                        self._analysis_cache[akey] = {
                            "evidence_id": ev_id,
                            "parent_evidence_id": parent_ev_id,
                            "fs_fp": fs_fp,
                            "path_ver": self._artifact_path_version(akey[1]),
                        }
                        _trim_map(self._analysis_cache)

        # Track browser page signatures & stagnation
        if tool in _BROWSER_SNAPSHOT_TOOLS or (tool == "browser_open_session" and "url" in res_dict):
            prev_sig = self._page_sigs.get(bid, "")
            new_sig = compute_page_signature(res_dict)
            if new_sig:
                self._page_sigs[bid] = new_sig
                self._page_urls[bid] = str(res_dict.get("url") or "")[:200]
                if not res_dict.get("human_verification_required"):
                    self._last_hv_hint.pop(bid, None)

                if new_sig != prev_sig:
                    # Real forward progress: clear old page's stagnation counters.
                    self._snapshot_streaks[bid] = 0
                    for k in [k for k in self._no_progress_counts if k[0] == bid and k[1] != new_sig]:
                        self._no_progress_counts.pop(k, None)
                    # If an interaction changed the page DOM/URL (e.g. fixed form or triggered a real resend state),
                    # clear previous mail-poll lockouts so the agent can verify the newly sent email.
                    if prev_sig and tool in ("browser_click", "browser_type", "browser_act_batch", "browser_press_key", "browser_goto"):
                        self._mail_misses.clear()
                        self._mail_email_misses.clear()
                else:
                    # Page DOM/URL did not change at all.
                    if tool == "browser_snapshot":
                        streak = self._snapshot_streaks.get(bid, 0) + 1
                        self._snapshot_streaks[bid] = streak
                        if streak >= self.redundant_snapshot_limit:
                            directive = {
                                "code": "redundant_snapshot",
                                "unchanged_count": streak,
                                "action": "页面内容与上次快照完全一致；禁止继续重复 browser_snapshot，请直接执行下一步操作或切换策略。",
                            }
                    elif tool in _REPEATABLE_INTERACTION_TOOLS and not _is_stagnation_exempt_interaction(tool, args):
                        self._snapshot_streaks[bid] = 0
                        act_fp = tool_fingerprint(tool, args)
                        np_key = (bid, new_sig, act_fp)
                        cnt = self._no_progress_counts.get(np_key, 0) + 1
                        self._no_progress_counts[np_key] = cnt
                        _trim_map(self._no_progress_counts)
                        if cnt >= self.no_progress_limit:
                            directive = {
                                "code": "no_progress_action",
                                "tool": tool,
                                "unchanged_count": cnt,
                                "action": (
                                    f"{tool} 连续 {cnt} 次未引起页面 URL/DOM 变化；"
                                    "切勿再次重复相同操作，请排查失败原因、换用其他控件/通道或调用 browser_wait_for_human。"
                                ),
                            }
                    else:
                        self._snapshot_streaks[bid] = 0

        # Track mail_wait_verification misses across turns
        if tool == "mail_wait_verification":
            email = str(args.get("email") or "").strip().lower()
            if email:
                mkey = (
                    email,
                    str(args.get("subject_keyword") or "").strip().lower(),
                    str(args.get("sender_keyword") or "").strip().lower(),
                )
                if res_dict.get("found") is True:
                    self._mail_misses.pop(mkey, None)
                    self._mail_email_misses.pop(email, None)
                elif res_dict.get("found") is False:
                    exact = self._mail_misses.get(mkey, 0) + 1
                    total = self._mail_email_misses.get(email, 0) + 1
                    self._mail_misses[mkey] = exact
                    self._mail_email_misses[email] = total
                    _trim_map(self._mail_misses)
                    _trim_map(self._mail_email_misses)
                    if exact >= self.mail_miss_limit or total >= self.mail_miss_limit:
                        directive = {
                            "code": "mail_verification_stalled",
                            "email": email,
                            "misses": max(exact, total),
                            "action": (
                                f"邮箱 {email} 已连续 {max(exact, total)} 次未收到验证邮件；"
                                "请停止盲目重发与轮询，核对目标站点是否限流/邮箱被拒，更换邮箱或请求人工协助。"
                            ),
                        }

        # Track trivial/no-op inline `sandbox_run_python` spin-loops
        if (
            tool == "sandbox_run_python"
            and not str(args.get("script_path") or "").strip()
            and _is_trivial_noop_python(str(args.get("code") or ""))
        ):
            self._noop_python_streak += 1
            if self._noop_python_streak >= max(2, self.noop_python_limit - 1):
                directive = {
                    "code": "noop_python_loop",
                    "streak": self._noop_python_streak,
                    "action": (
                        f"已连续 {self._noop_python_streak} 次执行无实际效果的空跑 Python（仅 print/pass）；"
                        "请立即停止空跑，直接调用真实目标工具，或结束工具调用并向操作员汇报阻塞原因。"
                    ),
                }
        else:
            self._noop_python_streak = 0

        return directive

    def should_emit_hv_hint(self, browser_id: str, url: str, reason: str) -> bool:
        """Return True at most once per unique `(browser_id, url, verification_reason)`."""
        bid = normalize_browser_id(browser_id)
        key = (str(url or "").split("?", 1)[0][:200], str(reason or "").strip()[:160])
        if self._last_hv_hint.get(bid) == key:
            return False
        self._last_hv_hint[bid] = key
        return True
