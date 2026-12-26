import { tr } from "@/i18n";
import { memo, useCallback, useEffect, useMemo, useRef, useState } from "react";
import { ExternalLink, Globe, MonitorPlay, Pause, Play, RefreshCw } from "lucide-react";
import { get } from "@/lib/api";
import { fmtRelative } from "@/lib/format";
import { useEvents, type BrowserPreviewState } from "@/stores/events";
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
  "browser_wait_for_human",
  "vision_solve_captcha",
  "captcha_driver",
  "captcha_solve_external",
]);

interface PreviewResp {
  preview?: {
    browser_id?: string;
    url?: string;
    title?: string;
    action?: string;
    ts?: number;
    seq?: number;
    has_image?: boolean;
    active?: boolean;
  } | null;
}

type InferredBrowser = { browserId: string; url: string; action: string; ts: number; active: boolean };

function inferBrowsersFromTools(tools: ToolCall[]): Map<string, InferredBrowser> {
  const byId = new Map<string, InferredBrowser>();
  for (const call of tools) {
    const args = (call.args && typeof call.args === "object" ? call.args : {}) as Record<string, unknown>;
    const bid = typeof args.browser_id === "string" && args.browser_id.trim() ? args.browser_id.trim() : "default";
    if (call.name === "browser_close_session") {
      const prev = byId.get(bid);
      if (prev) byId.set(bid, { ...prev, active: false });
      continue;
    }
    if (!BROWSER_OPEN_TOOLS.has(call.name)) continue;
    if (call.name === "browser_open_session" && (call.status === "fail" || call.status === "skipped")) continue;
    const prev = byId.get(bid);
    const meta = toolMeta(call.name);
    const desc = describeTool(call.name, call.args);
    const argUrl = typeof args.url === "string" ? args.url : "";
    byId.set(bid, {
      browserId: bid,
      url: argUrl || prev?.url || "",
      action: desc ? `${meta.label} · ${desc}` : meta.label,
      ts: call.endedAt || call.startedAt || prev?.ts || 0,
      active: true,
    });
  }
  return byId;
}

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
  const usedBrowserEarlier = useEvents((s) => Boolean(s.byRun[runId]?.historyWindow?.toolSummary?.usedBrowser));
  const setBrowserPreview = useEvents((s) => s.setBrowserPreview);
  const openStage = useUi((s) => s.openStage);
  const stageOpen = useUi((s) => s.stageOpen);
  const [selectedBid, setSelectedBid] = useState("");
  const [refreshing, setRefreshing] = useState(false);
  const [autoRefresh, setAutoRefresh] = useState(true);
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
  const prevStageOpenRef = useRef(stageOpen);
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
        list.push(server);
      } else if (inf && inf.active) {
        list.push({
          browserId: inf.browserId,
          url: inf.url,
          title: "",
          action: inf.action,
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
          setBrowserPreview(runId, {
            browserId: resolvedBid,
            url: String(p.url || ""),
            title: String(p.title || ""),
            action: String(p.action || ""),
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

  const activePreview = useMemo(
    () => activeBrowsers.find((b) => b.browserId === selectedBid) ?? activeBrowsers[0] ?? null,
    [activeBrowsers, selectedBid]
  );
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
  // the next frame so periodic/WS updates never flash white or jump.
  useEffect(() => {
    const matchesCurrent =
      Boolean(loadedFrame) && loadedFrame!.runId === runId && loadedFrame!.browserId === browserId;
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
  }, [activePreview?.hasImage, imgUrl, runId, browserId, frameKey, loadedFrame]);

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
        setBrowserPreview(runId, {
          browserId: resolvedBid,
          url: String(p.url || (sameBrowser ? cur.url : existing?.url || "")),
          title: String(p.title || (sameBrowser ? cur.title : existing?.title || "")),
          action: String(p.action || (sameBrowser ? cur.action : existing?.action || "")),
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

  // Immediately sync thumbnail when closing the full noVNC stage so manual interactions show up right away.
  useEffect(() => {
    const wasOpen = prevStageOpenRef.current;
    prevStageOpenRef.current = stageOpen;
    if (wasOpen && !stageOpen && hasActiveBrowsers) {
      void refreshFrame({ silent: true });
    }
  }, [stageOpen, hasActiveBrowsers, refreshFrame]);

  // Adaptive non-overlapping real-time auto-refresh (paused while noVNC stage is open, tab hidden, or off-screen).
  // Skips `?refresh=1` polling whenever WS `browser_frame` already pushed a frame within `intervalMs`,
  // and backs off idle runs to 45s metadata-only (`refresh=0`) checks.
  useEffect(() => {
    if (!hasActiveBrowsers || !autoRefresh || !inView || stageOpen) return;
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
  }, [hasActiveBrowsers, autoRefresh, inView, stageOpen, isLive, browserId, refreshFrame]);

  // Keep relative update timestamp fresh without polling the server.
  useEffect(() => {
    if (!hasActiveBrowsers || !inView) return;
    const t = window.setInterval(() => {
      if (!document.hidden) setClockTick((n) => (n + 1) & 0xffff);
    }, 10000);
    return () => window.clearInterval(t);
  }, [hasActiveBrowsers, inView]);

  if (!activePreview) return null;

  const hasCurrentLoaded =
    Boolean(loadedFrame) && loadedFrame!.runId === runId && loadedFrame!.browserId === browserId;
  const displayedSrc = hasCurrentLoaded ? loadedFrame!.src : imgUrl;
  const showImg = activePreview.hasImage && (hasCurrentLoaded || imgFailedKey !== frameKey);
  const subtitle =
    activePreview.title && activePreview.action && activePreview.title !== activePreview.action
      ? activePreview.title
      : "";

  return (
    <div ref={cardRef} className="@container my-2.5">
      <div
        data-mini-browser
        className="grid overflow-hidden rounded-[12px] border border-line-strong bg-panel transition-colors hover:border-accent/40 @[460px]:grid-cols-[236px_minmax(0,1fr)]"
      >
        <button
          type="button"
          onClick={() => openStage(browserId, runId)}
          title={tr("点击打开实时浏览器接管 (noVNC)")}
          className="group relative flex aspect-[16/10] w-full items-center justify-center overflow-hidden border-b border-line bg-[#0b0e16] text-left @[460px]:h-full @[460px]:min-h-[136px] @[460px]:border-b-0 @[460px]:border-r"
        >
          {showImg ? (
            <img
              src={displayedSrc}
              alt={tr("受控浏览器实时缩略图")}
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
              className="h-full w-full bg-[#0b0e16] object-contain object-center transition-transform duration-200 group-hover:scale-[1.02]"
            />
          ) : (
            <div className="flex flex-col items-center gap-1.5 px-3 text-center text-tx3">
              <Globe size={20} strokeWidth={1.6} className="text-accent/70" />
              <span className="line-clamp-2 font-mono text-[10px]">
                {activePreview.url || tr("受控浏览器已就绪")}
              </span>
            </div>
          )}
          <span className="absolute left-2 top-2 inline-flex items-center gap-1 rounded-full border border-teal/40 bg-[#08090d]/92 px-1.5 py-0.5 text-[9.5px] font-semibold text-teal">
            <span
              className={cn(
                "h-1.5 w-1.5 rounded-full bg-teal",
                (isLive || autoRefresh) && !stageOpen && "animate-[breath_1.8s_ease-in-out_infinite]"
              )}
            />
            LIVE
          </span>
          <span className="pointer-events-none absolute inset-x-0 bottom-0 flex items-center justify-end bg-gradient-to-t from-black/80 via-black/35 to-transparent px-2 py-1.5 opacity-0 transition-opacity duration-150 group-hover:opacity-100">
            <span className="inline-flex items-center gap-1 rounded-md bg-black/85 px-1.5 py-0.5 text-[10px] font-medium text-white">
              {tr("点击实时接管")}
              <ExternalLink size={10} strokeWidth={2} />
            </span>
          </span>
        </button>

        <div className="flex min-w-0 flex-col justify-between gap-2 px-3 py-2.5">
          <div className="flex min-w-0 flex-wrap items-center gap-1.5">
            {activeBrowsers.length > 1 ? (
              <div className="flex flex-wrap items-center gap-1">
                {activeBrowsers.map((item) => (
                  <button
                    key={item.browserId}
                    type="button"
                    onClick={() => setSelectedBid(item.browserId)}
                    className={cn(
                      "inline-flex items-center gap-1 rounded px-1.5 py-0.5 font-mono text-[10px] font-medium transition-colors",
                      item.browserId === browserId
                        ? "bg-accent/18 text-accent"
                        : "bg-panel2 text-tx3 hover:text-tx2"
                    )}
                  >
                    <MonitorPlay size={10} strokeWidth={1.8} />
                    {item.browserId}
                  </button>
                ))}
              </div>
            ) : (
              <span className="inline-flex items-center gap-1 rounded bg-accent/12 px-1.5 py-0.5 font-mono text-[10px] font-medium text-accent">
                <MonitorPlay size={11} strokeWidth={1.8} />
                Camoucat · {browserId}
              </span>
            )}
            {activePreview.url && (
              <span className="min-w-0 flex-1 truncate font-mono text-[10.5px] text-tx2" title={activePreview.url}>
                {activePreview.url}
              </span>
            )}
          </div>

          <div className="min-w-0 space-y-0.5">
            <p className="line-clamp-2 text-[11.5px] font-medium leading-snug text-tx">
              {activePreview.action || activePreview.title || tr("受控浏览器运行中")}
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
                ? tr("画面更新于 {0}", fmtRelative(activePreview.ts))
                : tr("独立隔离浏览器实例")}
            </span>
            <div className="flex flex-wrap items-center gap-1.5">
              <button
                type="button"
                onClick={() => setAutoRefresh((v) => !v)}
                aria-pressed={autoRefresh}
                title={autoRefresh ? tr("暂停小屏实时刷新") : tr("开启小屏实时刷新")}
                className={cn(
                  "inline-flex h-[26px] items-center gap-1 rounded-md border px-2 text-[10.5px] transition-colors",
                  autoRefresh
                    ? "border-teal/35 bg-teal/10 text-teal hover:bg-teal/15"
                    : "border-line-strong bg-panel2 text-tx3 hover:border-accent/35 hover:text-tx"
                )}
              >
                {autoRefresh ? <Pause size={10} strokeWidth={2} /> : <Play size={10} strokeWidth={2} />}
                {autoRefresh ? tr("实时同步") : tr("已暂停")}
              </button>
              <button
                type="button"
                disabled={refreshing}
                onClick={() => void refreshFrame({ silent: false })}
                title={tr("刷新实时缩略帧")}
                className="inline-flex h-[26px] items-center gap-1 rounded-md border border-line-strong bg-panel2 px-2 text-[10.5px] text-tx2 transition-colors hover:border-accent/35 hover:text-tx disabled:opacity-50"
              >
                <RefreshCw size={11} strokeWidth={1.8} className={refreshing ? "animate-spin" : undefined} />
                {tr("刷新画面")}
              </button>
              <button
                type="button"
                onClick={() => openStage(browserId, runId)}
                className="inline-flex h-[26px] items-center gap-1 rounded-md bg-[image:var(--btn-primary-bg)] px-2.5 text-[10.5px] font-semibold text-[color:var(--btn-primary-fg)] transition-[filter] hover:brightness-105"
              >
                {tr("打开实时接管 noVNC")}
                <ExternalLink size={11} strokeWidth={1.9} />
              </button>
            </div>
          </div>
        </div>
      </div>
    </div>
  );
});
