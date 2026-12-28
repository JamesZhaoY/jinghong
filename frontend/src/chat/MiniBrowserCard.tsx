import { tr } from "@/i18n";
import { memo, useCallback, useEffect, useMemo, useRef, useState } from "react";
import { ExternalLink, Globe, Hand, MonitorPlay, RefreshCw, Sparkles } from "lucide-react";
import { get } from "@/lib/api";
import { fmtRelative } from "@/lib/format";
import { useEvents, type BrowserPreviewState } from "@/stores/events";
import { onRunRemoved } from "@/stores/runs";
import { useUi } from "@/stores/ui";
import { cn } from "@/components/ui/cn";
import type { ToolCall } from "@/lib/types";
import { describeTool, toolMeta } from "./toolMeta";

const BROWSER_OPEN_TOOLS = new Set([
  "browser_open_session",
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
  "browser_wait_for_human",
  "vision_solve_captcha",
  "judge_captcha",
  "captcha_driver",
  "captcha_solve_external",
]);

interface PreviewResp {
  preview?: {
    browser_id?: string;
    url?: string;
    title?: string;
    action?: string;
    engine?: string;
    ts?: number;
    seq?: number;
    has_image?: boolean;
    active?: boolean;
  } | null;
}

export type NormalizedBrowserEngine = "chrome" | "firefox" | "";

export function normalizeBrowserEngine(raw: unknown): NormalizedBrowserEngine {
  const s = typeof raw === "string" ? raw.trim().toLowerCase() : "";
  if (s === "chrome" || s === "chromium" || s === "patchright") return "chrome";
  if (s === "firefox" || s === "camoucat" || s === "camoufox") return "firefox";
  return "";
}

function browserEngineLabel(raw: unknown): string {
  const eng = normalizeBrowserEngine(raw);
  if (eng === "chrome") return "Chrome";
  if (eng === "firefox") return "Camoucat";
  return tr("内置浏览器");
}

export function extractEngineFromToolCall(call: ToolCall, args: Record<string, unknown>): NormalizedBrowserEngine {
  if (call.name !== "browser_open_session") return "";
  if (typeof call.result === "string" && call.result.includes('"engine"')) {
    try {
      const parsed = JSON.parse(call.result) as { engine?: unknown };
      const fromRes = normalizeBrowserEngine(parsed?.engine);
      if (fromRes) return fromRes;
    } catch {
      const m = call.result.match(/^\s*\{\s*"engine"\s*:\s*"([^"]+)"/);
      if (m) {
        const fromRegex = normalizeBrowserEngine(m[1]);
        if (fromRegex) return fromRegex;
      }
    }
  }
  return normalizeBrowserEngine(args.browser_engine);
}

export type InferredBrowser = {
  browserId: string;
  url: string;
  action: string;
  engine?: NormalizedBrowserEngine;
  ts: number;
  active: boolean;
};

export function inferBrowsersFromTools(tools: ToolCall[]): Map<string, InferredBrowser> {
  const byId = new Map<string, InferredBrowser>();
  for (const call of tools) {
    const args = (call.args && typeof call.args === "object" ? call.args : {}) as Record<string, unknown>;
    const bid = typeof args.browser_id === "string" && args.browser_id.trim() ? args.browser_id.trim() : "default";
    if (call.name === "browser_close_session") {
      const prev = byId.get(bid);
      if (prev) byId.set(bid, { ...prev, url: "", engine: "", active: false });
      continue;
    }
    if (!BROWSER_OPEN_TOOLS.has(call.name)) continue;
    if (call.name === "browser_open_session" && (call.status === "fail" || call.status === "skipped")) continue;
    const prev = byId.get(bid);
    const activePrev = prev?.active ? prev : undefined;
    const meta = toolMeta(call.name);
    const desc = describeTool(call.name, call.args);
    const argUrl = typeof args.url === "string" ? args.url : "";
    const callEngine = extractEngineFromToolCall(call, args);
    const isResetOpen = call.name === "browser_open_session" && args.reset === true;
    byId.set(bid, {
      browserId: bid,
      url: argUrl || activePrev?.url || "",
      action: desc ? `${meta.label} · ${desc}` : meta.label,
      engine: callEngine || (isResetOpen ? "" : activePrev?.engine) || "",
      ts: call.endedAt || call.startedAt || activePrev?.ts || 0,
      active: true,
    });
  }
  return byId;
}

const autoOpenedRounds = new Set<string>();
onRunRemoved((removedRunId) => {
  if (!removedRunId) return;
  for (const key of autoOpenedRounds) {
    if (key.startsWith(`${removedRunId}:`)) autoOpenedRounds.delete(key);
  }
});

export const MiniBrowserCard = memo(function MiniBrowserCard({
  runId,
  tools,
  isLive,
}: {
  runId: string;
  tools: ToolCall[];
  isLive: boolean;
}) {
  const previewsMap = useEvents((s) => s.byRun[runId]?.browserPreviews);
  const actionsMap = useEvents((s) => s.byRun[runId]?.browserActions);
  const runStatus = useEvents((s) => s.byRun[runId]?.status);
  const takingOver = useEvents((s) => Boolean(s.byRun[runId]?.takingOver));
  const takeoverPending = useEvents((s) => Boolean(s.byRun[runId]?.takeoverPending));
  const latestRoundIdx = useEvents((s) => s.byRun[runId]?.planRounds?.length ?? 0);
  const usedBrowserEarlier = useEvents((s) => Boolean(s.byRun[runId]?.historyWindow?.toolSummary?.usedBrowser));
  const setBrowserPreview = useEvents((s) => s.setBrowserPreview);
  const openStage = useUi((s) => s.openStage);
  const stageOpen = useUi((s) => s.stageOpen);
  const stageRunId = useUi((s) => s.stageRunId);
  const stageBrowserId = useUi((s) => s.stageBrowserId);
  const activeRunId = useUi((s) => s.activeRunId);
  const [selectedBid, setSelectedBid] = useState("");
  const [refreshing, setRefreshing] = useState(false);
  const [inView, setInView] = useState(true);
  const [imgFailedKey, setImgFailedKey] = useState("");
  const [imgRetryNonce, setImgRetryNonce] = useState(0);
  const [loadedFrame, setLoadedFrame] = useState<{ runId: string; browserId: string; src: string } | null>(null);
  const [, setClockTick] = useState(0);
  const cardRef = useRef<HTMLDivElement | null>(null);
  const hydratedKeysRef = useRef<Set<string>>(new Set());
  const mountedRef = useRef(true);
  const refreshInFlightRef = useRef(false);
  const consecutiveErrsRef = useRef(0);
  const prevSyncedRef = useRef(false);
  const lastWsFrameAtRef = useRef(0);
  const lastPollSeqRef = useRef(0);

  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
    };
  }, []);

  // Reset per-run UI state whenever switching sessions while keeping the component mounted.
  useEffect(() => {
    setSelectedBid("");
    setImgFailedKey("");
    setImgRetryNonce(0);
    setLoadedFrame(null);
    consecutiveErrsRef.current = 0;
    lastWsFrameAtRef.current = 0;
    lastPollSeqRef.current = 0;
  }, [runId]);

  const inferredMap = useMemo(() => inferBrowsersFromTools(tools), [tools]);

  const activeBrowsers = useMemo<BrowserPreviewState[]>(() => {
    const ids = new Set<string>();
    if (previewsMap) {
      for (const bid of Object.keys(previewsMap)) ids.add(bid);
    }
    for (const bid of inferredMap.keys()) ids.add(bid);
    const list: BrowserPreviewState[] = [];
    for (const bid of ids) {
      const server = previewsMap?.[bid];
      const inf = inferredMap.get(bid);
      if (server) {
        if (!server.active) continue;
        const mergedEngine = normalizeBrowserEngine(server.engine) || inf?.engine || "";
        list.push(mergedEngine && server.engine !== mergedEngine ? { ...server, engine: mergedEngine } : server);
      } else if (inf && inf.active) {
        list.push({
          browserId: inf.browserId,
          url: inf.url,
          title: "",
          action: inf.action,
          ...(inf.engine ? { engine: inf.engine } : {}),
          ts: inf.ts,
          seq: 0,
          hasImage: false,
          active: true,
        });
      }
    }
    list.sort((a, b) => (b.ts || 0) - (a.ts || 0) || a.browserId.localeCompare(b.browserId));
    return list;
  }, [previewsMap, inferredMap]);

  // Hydrate each inferred-active browser once per (runId, browserId). Never read
  // `hydratedKeysRef` inside `useMemo` (otherwise any parent re-render flips the dep key
  // and aborts the in-flight request via effect cleanup). Guard tombstones against fresher
  // live WS `browser_frame` updates so a slow null response never hides a newly opened browser.
  const inferredActiveKey = useMemo(() => {
    const out: string[] = [];
    for (const [bid, inf] of inferredMap.entries()) {
      if (inf.active) out.push(bid);
    }
    // Under `tail_rounds=1`, an earlier unloaded round may have opened a browser that is still active.
    // Probe `default` once (backend falls back to any active named browser for this run).
    if (out.length === 0 && usedBrowserEarlier) {
      out.push("default");
    }
    return out.sort().join(",");
  }, [inferredMap, usedBrowserEarlier]);

  useEffect(() => {
    if (!runId || !inferredActiveKey) return;
    const bids = inferredActiveKey.split(",").filter(Boolean);
    for (const bid of bids) {
      const hKey = `${runId}::${bid}`;
      if (hydratedKeysRef.current.has(hKey)) continue;
      if (useEvents.getState().byRun[runId]?.browserPreviews?.[bid]) {
        hydratedKeysRef.current.add(hKey);
        continue;
      }
      hydratedKeysRef.current.add(hKey);
      get<PreviewResp>(
        `/api/agent/runs/${encodeURIComponent(runId)}/browser-preview?browser_id=${encodeURIComponent(bid)}`
      )
        .then((res) => {
          if (!mountedRef.current) return;
          const p = res?.preview;
          if (!p || p.active === false) {
            if (useEvents.getState().byRun[runId]?.browserPreviews?.[bid]?.active) return;
            setBrowserPreview(runId, {
              browserId: bid,
              url: "",
              title: "",
              action: "",
              ts: Number(p?.ts || 0),
              seq: Number(p?.seq || 0),
              hasImage: false,
              active: false,
            });
            return;
          }
          const resolvedBid = String(p.browser_id || bid);
          const nextSeq = Number(p.seq || 0);
          const livePreviews = useEvents.getState().byRun[runId]?.browserPreviews;
          // If backend fell back from `default` to a named browser (e.g. `case2`), tombstone
          // `default` so a phantom inactive tab never lingers.
          if (resolvedBid !== bid && !livePreviews?.[bid]?.active) {
            setBrowserPreview(runId, {
              browserId: bid,
              url: "",
              title: "",
              action: "",
              ts: 0,
              seq: 0,
              hasImage: false,
              active: false,
            });
          }
          // Do not overwrite a closed state or fresher WS frame that arrived while hydration was in flight.
          const existing = livePreviews?.[resolvedBid];
          if (existing && (!existing.active || existing.seq >= nextSeq)) return;
          const hydratedEngine = normalizeBrowserEngine(p.engine) || normalizeBrowserEngine(existing?.engine) || "";
          setBrowserPreview(runId, {
            browserId: resolvedBid,
            url: String(p.url || ""),
            title: String(p.title || ""),
            action: String(p.action || ""),
            ...(hydratedEngine ? { engine: hydratedEngine } : {}),
            ts: Number(p.ts || Date.now() / 1000),
            seq: nextSeq,
            hasImage: Boolean(p.has_image),
            active: true,
          });
        })
        .catch(() => {
          /* allow retry on next mount */
          hydratedKeysRef.current.delete(hKey);
        });
    }
  }, [runId, inferredActiveKey, setBrowserPreview]);

  const stageMatchesRun = stageOpen && (stageRunId ? stageRunId === runId : activeRunId === runId);
  const activePreview = useMemo(() => {
    if (stageMatchesRun && stageBrowserId) {
      const staged = activeBrowsers.find((b) => b.browserId === stageBrowserId);
      if (staged) return staged;
    }
    return activeBrowsers.find((b) => b.browserId === selectedBid) ?? activeBrowsers[0] ?? null;
  }, [activeBrowsers, selectedBid, stageMatchesRun, stageBrowserId]);
  const activePreviewRef = useRef<BrowserPreviewState | null>(activePreview);
  activePreviewRef.current = activePreview;

  // Record arrival time whenever a fresh WS `browser_frame` advances `seq` outside our own poll.
  useEffect(() => {
    const seq = activePreview?.seq ?? 0;
    if (seq > 0 && seq !== lastPollSeqRef.current && !refreshInFlightRef.current) {
      lastWsFrameAtRef.current = Date.now();
    }
  }, [activePreview?.seq, activePreview?.ts, runId, activePreview?.browserId]);

  const hasActiveBrowsers = activeBrowsers.length > 0;
  const browserId = activePreview?.browserId || "default";
  const isSyncedInStage =
    stageMatchesRun && (!stageBrowserId || stageBrowserId === browserId || activeBrowsers.length <= 1);
  const frameKey = activePreview ? `${runId}:${browserId}:${activePreview.seq}:${imgRetryNonce}` : "";
  const imgUrl = activePreview
    ? `/api/agent/runs/${encodeURIComponent(runId)}/browser-frame?browser_id=${encodeURIComponent(browserId)}&v=${activePreview.seq}${imgRetryNonce ? `&r=${imgRetryNonce}` : ""}`
    : "";

  // Observe card visibility so off-screen previews pause background polling cleanly.
  useEffect(() => {
    if (!hasActiveBrowsers || typeof IntersectionObserver === "undefined") {
      setInView(true);
      return;
    }
    const el = cardRef.current;
    if (!el) return;
    const obs = new IntersectionObserver(
      (entries) => {
        const entry = entries[0];
        if (entry) setInView(entry.isIntersecting);
      },
      { threshold: 0.05 }
    );
    obs.observe(el);
    return () => obs.disconnect();
  }, [hasActiveBrowsers]);

  // Double-buffered image swap: keep the previous decoded frame visible while preloading
  // the next frame so periodic/WS updates never flash white or jump. Skip preloading while
  // the right-side built-in browser pane is already displaying this session.
  useEffect(() => {
    const matchesCurrent =
      Boolean(loadedFrame) && loadedFrame!.runId === runId && loadedFrame!.browserId === browserId;
    if (isSyncedInStage) return;
    if (!activePreview?.hasImage || !imgUrl) {
      if (matchesCurrent) setLoadedFrame(null);
      return;
    }
    if (matchesCurrent && loadedFrame!.src === imgUrl) {
      return;
    }
    // Switching sessions or browser tabs drops the other buffer immediately.
    if (loadedFrame && !matchesCurrent) {
      setLoadedFrame(null);
      return;
    }
    // First paint for this (runId, browserId) renders directly on <img> (onLoad populates loadedFrame);
    // subsequent updates preload off-screen and swap atomically on load.
    if (!loadedFrame) return;

    let cancelled = false;
    const preloader = new Image();
    preloader.onload = () => {
      const commit = () => {
        if (cancelled || !mountedRef.current) return;
        setImgFailedKey("");
        setLoadedFrame({ runId, browserId, src: imgUrl });
      };
      if (typeof preloader.decode === "function") {
        void preloader.decode().then(commit, commit);
      } else {
        commit();
      }
    };
    preloader.onerror = () => {
      if (cancelled || !mountedRef.current) return;
      setImgFailedKey(frameKey);
    };
    preloader.src = imgUrl;
    return () => {
      cancelled = true;
      preloader.onload = null;
      preloader.onerror = null;
    };
  }, [isSyncedInStage, activePreview?.hasImage, imgUrl, runId, browserId, frameKey, loadedFrame]);

  const refreshFrame = useCallback(
    async ({ silent = false, metadataOnly = false }: { silent?: boolean; metadataOnly?: boolean } = {}) => {
      const cur = activePreviewRef.current;
      if (!cur || refreshInFlightRef.current) return;
      const reqBid = cur.browserId || "default";
      const reqSeq = cur.seq;
      const beforePreviews = useEvents.getState().byRun[runId]?.browserPreviews;
      refreshInFlightRef.current = true;
      if (!silent) setRefreshing(true);
      try {
        const refreshFlag = metadataOnly ? "0" : "1";
        const res = await get<PreviewResp>(
          `/api/agent/runs/${encodeURIComponent(runId)}/browser-preview?browser_id=${encodeURIComponent(reqBid)}&refresh=${refreshFlag}`
        );
        if (!mountedRef.current) return;
        const p = res?.preview;
        const livePreviews = useEvents.getState().byRun[runId]?.browserPreviews;
        if (!p || p.active === false) {
          const liveCur = livePreviews?.[reqBid];
          if (liveCur?.active && liveCur.seq > reqSeq) return;
          setBrowserPreview(runId, {
            browserId: reqBid,
            url: "",
            title: "",
            action: "",
            ts: Number(p?.ts || 0),
            seq: Math.max(Number(p?.seq || 0), reqSeq + 1),
            hasImage: false,
            active: false,
          });
          return;
        }
        const resolvedBid = String(p.browser_id || reqBid);
        const sameBrowser = resolvedBid === reqBid;
        if (!sameBrowser) {
          const liveReq = livePreviews?.[reqBid];
          if (!(liveReq?.active && liveReq.seq > reqSeq)) {
            setBrowserPreview(runId, {
              browserId: reqBid,
              url: "",
              title: "",
              action: "",
              ts: 0,
              seq: reqSeq + 1,
              hasImage: false,
              active: false,
            });
          }
        }
        const existing = livePreviews?.[resolvedBid];
        const prevSeqForResolved = beforePreviews?.[resolvedBid]?.seq ?? 0;
        const nextSeq = Number(p.seq || (sameBrowser ? reqSeq : 1));
        if (existing && !existing.active && existing.seq > prevSeqForResolved) return;
        if (existing && existing.active && existing.seq > nextSeq) return;
        consecutiveErrsRef.current = 0;
        if (nextSeq > reqSeq || !silent) {
          setImgFailedKey("");
          if (!silent && nextSeq === reqSeq && Boolean(p.has_image)) {
            setImgRetryNonce((n) => (n + 1) & 0xffff);
          }
        }
        lastPollSeqRef.current = nextSeq;
        const existingEngine = existing?.active ? normalizeBrowserEngine(existing.engine) : "";
        const refreshedEngine = normalizeBrowserEngine(p.engine) || existingEngine || "";
        setBrowserPreview(runId, {
          browserId: resolvedBid,
          url: String(p.url || (sameBrowser ? cur.url : existing?.url || "")),
          title: String(p.title || (sameBrowser ? cur.title : existing?.title || "")),
          action: String(p.action || (sameBrowser ? cur.action : existing?.action || "")),
          ...(refreshedEngine ? { engine: refreshedEngine } : {}),
          ts: Number(p.ts || Date.now() / 1000),
          seq: nextSeq,
          hasImage: Boolean(p.has_image),
          active: true,
        });
      } catch {
        consecutiveErrsRef.current = Math.min(consecutiveErrsRef.current + 1, 5);
      } finally {
        refreshInFlightRef.current = false;
        if (mountedRef.current && !silent) setRefreshing(false);
      }
    },
    [runId, setBrowserPreview]
  );

  // Immediately sync thumbnail when closing or switching away from the full built-in browser pane.
  useEffect(() => {
    const wasSynced = prevSyncedRef.current;
    prevSyncedRef.current = isSyncedInStage;
    if (wasSynced && !isSyncedInStage && hasActiveBrowsers) {
      void refreshFrame({ silent: true });
    }
  }, [isSyncedInStage, hasActiveBrowsers, refreshFrame]);

  // Smart auto-open on wide single-pane desktop the first time a live round opens a browser,
  // unless the user explicitly closed the browser panel for this run or has Inspector / multi-pane open.
  useEffect(() => {
    if (!hasActiveBrowsers || !isLive || runStatus !== "running" || !runId) return;
    const roundKey = `${runId}:${latestRoundIdx}`;
    if (autoOpenedRounds.has(roundKey)) return;
    if (typeof window === "undefined" || typeof window.matchMedia !== "function") return;
    if (!window.matchMedia("(min-width: 1200px)").matches) return;
    const ui = useUi.getState();
    if (ui.stageOpen || ui.inspectorOpen || ui.panes.length > 0 || ui.dismissedStageByRun[runId]) return;
    if (ui.activeRunId !== runId) return;
    autoOpenedRounds.add(roundKey);
    ui.openStage(browserId, runId);
  }, [hasActiveBrowsers, isLive, runStatus, runId, latestRoundIdx, browserId]);

  // Adaptive non-overlapping real-time auto-refresh (paused while THIS session's built-in browser pane is open,
  // tab hidden, or off-screen). Skips `?refresh=1` polling whenever WS `browser_frame` already pushed a frame.
  useEffect(() => {
    if (!hasActiveBrowsers || !inView || isSyncedInStage) return;
    let cancelled = false;
    let timer: number | undefined;
    const intervalMs = isLive ? 1800 : 45000;
    const maxBackoffMs = isLive ? 15000 : 90000;

    const nextDelay = () => {
      const errs = consecutiveErrsRef.current;
      return errs > 0 ? Math.min(intervalMs * Math.pow(2, errs), maxBackoffMs) : intervalMs;
    };

    const schedule = (delayMs: number) => {
      if (cancelled) return;
      timer = window.setTimeout(async () => {
        if (cancelled) return;
        const freshFromWs = Date.now() - lastWsFrameAtRef.current < intervalMs;
        if (!document.hidden && !freshFromWs) {
          await refreshFrame({ silent: true, metadataOnly: !isLive });
        }
        schedule(nextDelay());
      }, delayMs);
    };

    const onVisibility = () => {
      if (cancelled || document.hidden) return;
      if (timer !== undefined) window.clearTimeout(timer);
      const freshFromWs = Date.now() - lastWsFrameAtRef.current < intervalMs;
      if (freshFromWs) {
        schedule(nextDelay());
        return;
      }
      void refreshFrame({ silent: true, metadataOnly: !isLive }).finally(() => schedule(nextDelay()));
    };

    schedule(intervalMs);
    document.addEventListener("visibilitychange", onVisibility);
    return () => {
      cancelled = true;
      if (timer !== undefined) window.clearTimeout(timer);
      document.removeEventListener("visibilitychange", onVisibility);
    };
  }, [hasActiveBrowsers, inView, isSyncedInStage, isLive, browserId, refreshFrame]);

  // Keep relative update timestamp fresh without polling the server.
  useEffect(() => {
    if (!hasActiveBrowsers || !inView) return;
    const t = window.setInterval(() => {
      if (!document.hidden) setClockTick((n) => (n + 1) & 0xffff);
    }, 10000);
    return () => window.clearInterval(t);
  }, [hasActiveBrowsers, inView]);

  if (!activePreview) return null;

  const liveAction = actionsMap?.[browserId];
  const engineLabel = browserEngineLabel(activePreview.engine);
  const isAgentControlling = runStatus === "running";
  const takeoverBusy =
    takingOver ||
    takeoverPending ||
    Boolean(liveAction?.active && liveAction.action === "takeover_requested");
  const displayUrl = (liveAction?.url || activePreview.url || "").trim();
  const displayAction =
    (liveAction?.active && liveAction.label) ||
    activePreview.action ||
    activePreview.title ||
    tr("内置浏览器运行中");

  // When the right-side built-in browser pane is already open for this run, collapse into a sleek
  // single-line synced status pill so we never duplicate the browser view in chat.
  if (isSyncedInStage) {
    return (
      <div ref={cardRef} className="my-2">
        <div
          data-mini-browser-synced
          className={cn(
            "flex items-center justify-between gap-2 rounded-lg border px-2.5 py-1.5 text-[11px]",
            isAgentControlling
              ? "border-accent/35 bg-accent/8 text-tx"
              : "border-line-strong bg-panel text-tx2"
          )}
        >
          <div className="flex min-w-0 flex-1 items-center gap-2">
            <span
              className={cn(
                "h-2 w-2 shrink-0 rounded-full",
                isAgentControlling ? "animate-[breath_1.3s_ease-in-out_infinite] bg-accent" : "bg-teal"
              )}
            />
            {activeBrowsers.length > 1 ? (
              <div className="flex min-w-0 max-w-[55%] items-center gap-1 overflow-x-auto">
                {activeBrowsers.map((item) => {
                  const itemEng = normalizeBrowserEngine(item.engine);
                  const itemLabel = itemEng ? `${browserEngineLabel(itemEng)} · ${item.browserId}` : item.browserId;
                  return (
                    <button
                      key={item.browserId}
                      type="button"
                      title={itemLabel}
                      onClick={() => {
                        setSelectedBid(item.browserId);
                        openStage(item.browserId, runId);
                      }}
                      className={cn(
                        "inline-flex shrink-0 items-center whitespace-nowrap rounded px-1.5 py-0.5 font-mono text-[10px] font-medium transition-colors",
                        item.browserId === browserId
                          ? "bg-accent/18 text-accent"
                          : "bg-panel2 text-tx3 hover:text-tx2"
                      )}
                    >
                      {itemLabel}
                    </button>
                  );
                })}
              </div>
            ) : (
              <span
                title={browserId === "default" ? engineLabel : `${engineLabel} · ${browserId}`}
                className="inline-flex max-w-[160px] shrink-0 items-center gap-1 whitespace-nowrap font-mono text-[10px] font-medium text-accent"
              >
                <Globe size={11} strokeWidth={1.9} className="shrink-0" />
                <span className="truncate">
                  {browserId === "default" ? engineLabel : `${engineLabel} · ${browserId}`}
                </span>
              </span>
            )}
            <span className="min-w-0 truncate text-[11px] text-tx" title={displayAction}>
              {displayAction}
            </span>
            {displayUrl && (
              <span className="hidden min-w-0 truncate font-mono text-[10px] text-tx3 sm:inline" title={displayUrl}>
                {displayUrl.replace(/^https?:\/\//i, "")}
              </span>
            )}
          </div>
          <div className="flex shrink-0 items-center gap-1.5">
            {isAgentControlling && (
              <button
                type="button"
                disabled={takeoverBusy}
                onClick={() => {
                  openStage(browserId, runId);
                  void useEvents.getState().requestTakeover(runId, browserId);
                }}
                className="inline-flex h-[22px] items-center gap-1 rounded-md border border-accent/40 bg-accent/14 px-2 text-[10px] font-semibold text-accent hover:bg-accent/24 disabled:opacity-50"
              >
                <Hand size={10} strokeWidth={2} />
                {takeoverBusy ? tr("暂停中…") : tr("接管")}
              </button>
            )}
            <span className="text-[10px] text-tx3 whitespace-nowrap">{tr("右侧已展开")}</span>
          </div>
        </div>
      </div>
    );
  }

  const hasCurrentLoaded =
    Boolean(loadedFrame) && loadedFrame!.runId === runId && loadedFrame!.browserId === browserId;
  const displayedSrc = hasCurrentLoaded ? loadedFrame!.src : imgUrl;
  const showImg = activePreview.hasImage && (hasCurrentLoaded || imgFailedKey !== frameKey);
  const subtitle =
    activePreview.title && displayAction && activePreview.title !== displayAction
      ? activePreview.title
      : "";

  return (
    <div ref={cardRef} className="@container my-2.5">
      <div
        data-mini-browser
        className={cn(
          "grid overflow-hidden rounded-[12px] border bg-panel transition-colors @[460px]:grid-cols-[216px_minmax(0,1fr)]",
          isAgentControlling
            ? "border-accent/45 hover:border-accent/65"
            : "border-line-strong hover:border-accent/40"
        )}
      >
        <button
          type="button"
          onClick={() => openStage(browserId, runId)}
          title={tr("打开内置浏览器")}
          className="group relative flex aspect-[16/10] w-full items-center justify-center overflow-hidden border-b border-[var(--jh-line)] bg-[var(--jh-canvas)] text-left @[460px]:h-full @[460px]:min-h-[124px] @[460px]:border-b-0 @[460px]:border-r"
        >
          {showImg ? (
            <img
              src={displayedSrc}
              alt={tr("内置浏览器缩略图")}
              onLoad={() => {
                if (displayedSrc === imgUrl) {
                  setImgFailedKey("");
                  setLoadedFrame({ runId, browserId, src: imgUrl });
                }
              }}
              onError={() => {
                if (!hasCurrentLoaded) {
                  setImgFailedKey(frameKey);
                }
              }}
              className="h-full w-full bg-[var(--jh-canvas)] object-contain object-center transition-transform duration-200 group-hover:scale-[1.02]"
            />
          ) : (
            <div className="flex flex-col items-center gap-1.5 px-3 text-center text-tx3">
              <Globe size={20} strokeWidth={1.6} className="text-accent/70" />
              <span className="line-clamp-2 font-mono text-[10px]">
                {displayUrl || tr("内置浏览器已就绪")}
              </span>
            </div>
          )}
          <span
            className={cn(
              "absolute left-2 top-2 inline-flex items-center gap-1 whitespace-nowrap rounded-full border bg-[var(--jh-sidebar)]/95 px-1.5 py-0.5 text-[9.5px] font-semibold shadow-[var(--jh-sheen)]",
              isAgentControlling
                ? "border-accent/50 text-accent"
                : "border-teal/40 text-teal"
            )}
          >
            {isAgentControlling ? (
              <Sparkles size={9.5} strokeWidth={2.1} className="animate-pulse" />
            ) : (
              <span
                className={cn(
                  "h-1.5 w-1.5 rounded-full bg-teal",
                  isLive && !isSyncedInStage && "animate-[breath_1.8s_ease-in-out_infinite]"
                )}
              />
            )}
            {isAgentControlling ? tr("Agent 控制中") : "LIVE"}
          </span>
          <span className="pointer-events-none absolute inset-x-0 bottom-0 flex items-center justify-end bg-gradient-to-t from-[var(--jh-overlay-bg)] to-transparent px-2 py-1.5 opacity-0 transition-opacity duration-150 group-hover:opacity-100">
            <span className="inline-flex items-center gap-1 whitespace-nowrap rounded-md bg-[var(--jh-overlay-bg)] px-1.5 py-0.5 text-[10px] font-medium text-[color:var(--jh-overlay-fg)]">
              {tr("打开内置浏览器")}
              <ExternalLink size={10} strokeWidth={2} />
            </span>
          </span>
        </button>

        <div className="flex min-w-0 flex-col justify-between gap-2 px-3 py-2.5">
          <div className="flex min-w-0 flex-wrap items-center gap-1.5">
            {activeBrowsers.length > 1 ? (
              <div className="flex max-w-full flex-wrap items-center gap-1">
                {activeBrowsers.map((item) => {
                  const itemEng = normalizeBrowserEngine(item.engine);
                  const itemLabel = itemEng ? `${browserEngineLabel(itemEng)} · ${item.browserId}` : item.browserId;
                  return (
                    <button
                      key={item.browserId}
                      type="button"
                      onClick={() => setSelectedBid(item.browserId)}
                      title={itemLabel}
                      className={cn(
                        "inline-flex max-w-full items-center gap-1 whitespace-nowrap rounded px-1.5 py-0.5 font-mono text-[10px] font-medium transition-colors",
                        item.browserId === browserId
                          ? "bg-accent/18 text-accent"
                          : "bg-panel2 text-tx3 hover:text-tx2"
                      )}
                    >
                      <MonitorPlay size={10} strokeWidth={1.8} className="shrink-0" />
                      <span className="truncate">{itemLabel}</span>
                    </button>
                  );
                })}
              </div>
            ) : (
              <span
                title={`${engineLabel} · ${browserId}`}
                className="inline-flex max-w-full items-center gap-1 whitespace-nowrap rounded bg-accent/12 px-1.5 py-0.5 font-mono text-[10px] font-medium text-accent"
              >
                <Globe size={10.5} strokeWidth={1.9} className="shrink-0" />
                <span className="truncate">
                  {engineLabel} · {browserId}
                </span>
              </span>
            )}
            {displayUrl && (
              <span className="min-w-0 flex-1 truncate font-mono text-[10.5px] text-tx2" title={displayUrl}>
                {displayUrl.replace(/^https?:\/\//i, "")}
              </span>
            )}
          </div>

          <div className="min-w-0 space-y-0.5">
            <p className="line-clamp-2 text-[11.5px] font-medium leading-snug text-tx">
              {displayAction}
            </p>
            {subtitle && (
              <p className="truncate text-[10.5px] text-tx3" title={subtitle}>
                {subtitle}
              </p>
            )}
          </div>

          <div className="flex flex-wrap items-center justify-between gap-2">
            <span className="text-[10px] text-tx3">
              {activePreview.ts > 0
                ? tr("更新于 {0}", fmtRelative(activePreview.ts))
                : tr("独立隔离浏览器实例")}
            </span>
            <div className="flex flex-wrap items-center gap-1.5">
              <button
                type="button"
                disabled={refreshing}
                onClick={() => void refreshFrame({ silent: false })}
                aria-label={tr("刷新缩略帧")}
                title={tr("刷新缩略帧")}
                className="grid size-[26px] place-items-center rounded-md border border-line-strong bg-panel2 text-tx2 transition-colors hover:border-accent/35 hover:text-tx disabled:opacity-50"
              >
                <RefreshCw size={11} strokeWidth={1.8} className={refreshing ? "animate-spin" : undefined} />
              </button>
              {isAgentControlling && (
                <button
                  type="button"
                  disabled={takeoverBusy}
                  onClick={() => {
                    openStage(browserId, runId);
                    void useEvents.getState().requestTakeover(runId, browserId);
                  }}
                  className="inline-flex h-[26px] items-center gap-1 rounded-md border border-accent/45 bg-accent/14 px-2 text-[10.5px] font-semibold text-accent transition-colors hover:bg-accent/24 disabled:opacity-55"
                >
                  <Hand size={11} strokeWidth={2} />
                  {takeoverBusy ? tr("暂停中…") : tr("接管")}
                </button>
              )}
              <button
                type="button"
                onClick={() => openStage(browserId, runId)}
                className="inline-flex h-[26px] items-center gap-1 rounded-md bg-[image:var(--btn-primary-bg)] px-2.5 text-[10.5px] font-semibold text-[color:var(--btn-primary-fg)] transition-[filter] hover:brightness-105"
              >
                {tr("打开内置浏览器")}
                <ExternalLink size={11} strokeWidth={1.9} />
              </button>
            </div>
          </div>
        </div>
      </div>
    </div>
  );
});
