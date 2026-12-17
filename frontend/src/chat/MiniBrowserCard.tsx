import { tr } from "@/i18n";
import { useEffect, useMemo, useRef, useState } from "react";
import { ExternalLink, Globe, MonitorPlay, RefreshCw } from "lucide-react";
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

export function MiniBrowserCard({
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
  const [selectedBid, setSelectedBid] = useState("");
  const [refreshing, setRefreshing] = useState(false);
  const [imgFailedKey, setImgFailedKey] = useState("");
  const hydratedKeysRef = useRef<Set<string>>(new Set());
  const mountedRef = useRef(true);

  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
    };
  }, []);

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

  if (!activeBrowsers.length) return null;

  const activePreview =
    activeBrowsers.find((b) => b.browserId === selectedBid) ?? activeBrowsers[0];
  const browserId = activePreview.browserId || "default";
  const frameKey = `${runId}:${browserId}:${activePreview.seq}`;
  const showImg = activePreview.hasImage && imgFailedKey !== frameKey;
  const imgUrl = `/api/agent/runs/${encodeURIComponent(runId)}/browser-frame?browser_id=${encodeURIComponent(browserId)}&v=${activePreview.seq}`;

  const refreshFrame = async () => {
    if (refreshing) return;
    const reqBid = browserId;
    const reqSeq = activePreview.seq;
    const beforePreviews = useEvents.getState().byRun[runId]?.browserPreviews;
    setRefreshing(true);
    try {
      const res = await get<PreviewResp>(
        `/api/agent/runs/${encodeURIComponent(runId)}/browser-preview?browser_id=${encodeURIComponent(reqBid)}&refresh=1`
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
      const nextSeq = Number(p.seq || (sameBrowser ? reqSeq + 1 : 1));
      if (existing && !existing.active && existing.seq > prevSeqForResolved) return;
      if (existing && existing.active && existing.seq > nextSeq) return;
      setImgFailedKey("");
      setBrowserPreview(runId, {
        browserId: resolvedBid,
        url: String(p.url || (sameBrowser ? activePreview.url : existing?.url || "")),
        title: String(p.title || (sameBrowser ? activePreview.title : existing?.title || "")),
        action: String(p.action || (sameBrowser ? activePreview.action : existing?.action || "")),
        ts: Number(p.ts || Date.now() / 1000),
        seq: nextSeq,
        hasImage: Boolean(p.has_image),
        active: true,
      });
    } catch {
      /* ignore transient refresh error */
    } finally {
      if (mountedRef.current) setRefreshing(false);
    }
  };

  return (
    <div className="@container my-2.5">
      <div
        data-mini-browser
        className="grid overflow-hidden rounded-[12px] border border-line-strong bg-panel transition-colors hover:border-accent/40 @[440px]:grid-cols-[188px_minmax(0,1fr)]"
      >
        <button
          type="button"
          onClick={() => openStage(browserId, runId)}
          title={tr("点击打开实时浏览器接管 (noVNC)")}
          className="group relative flex h-[118px] w-full items-center justify-center overflow-hidden border-b border-line bg-[#0b0e16] text-left @[440px]:h-auto @[440px]:min-h-[118px] @[440px]:border-b-0 @[440px]:border-r"
        >
          {showImg ? (
            <img
              src={imgUrl}
              alt={tr("受控浏览器实时缩略图")}
              onError={() => setImgFailedKey(frameKey)}
              className="h-full w-full object-cover object-top transition-transform duration-200 group-hover:scale-[1.02]"
            />
          ) : (
            <div className="flex flex-col items-center gap-1.5 px-3 text-center text-tx3">
              <Globe size={20} strokeWidth={1.6} className="text-accent/70" />
              <span className="line-clamp-2 font-mono text-[10px]">
                {activePreview.url || tr("受控浏览器已就绪")}
              </span>
            </div>
          )}
          <span className="absolute left-2 top-2 inline-flex items-center gap-1 rounded-full border border-teal/40 bg-[#08090d]/80 px-1.5 py-0.5 text-[9.5px] font-semibold text-teal backdrop-blur-xs">
            <span className={cn("h-1.5 w-1.5 rounded-full bg-teal", isLive && "animate-[breath_1.8s_ease-in-out_infinite]")} />
            LIVE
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
                Camoufox · {browserId}
              </span>
            )}
            {activePreview.url && (
              <span className="min-w-0 flex-1 truncate font-mono text-[10.5px] text-tx2" title={activePreview.url}>
                {activePreview.url}
              </span>
            )}
          </div>

          <p className="line-clamp-2 text-[11.5px] leading-snug text-tx">
            {activePreview.action || activePreview.title || tr("受控浏览器运行中")}
          </p>

          <div className="flex flex-wrap items-center justify-between gap-2">
            <span className="text-[10px] text-tx3">
              {activePreview.ts > 0
                ? tr("画面更新于 {0}", fmtRelative(activePreview.ts))
                : tr("独立隔离浏览器实例")}
            </span>
            <div className="flex flex-wrap items-center gap-1.5">
              <button
                type="button"
                disabled={refreshing}
                onClick={() => void refreshFrame()}
                title={tr("刷新实时缩略帧")}
                className="inline-flex h-[26px] items-center gap-1 rounded-md border border-line-strong bg-panel2 px-2 text-[10.5px] text-tx2 transition-colors hover:border-accent/35 hover:text-tx disabled:opacity-50"
              >
                <RefreshCw size={11} strokeWidth={1.8} className={refreshing ? "animate-spin" : undefined} />
                {tr("刷新画面")}
              </button>
              <button
                type="button"
                onClick={() => openStage(browserId, runId)}
                className="inline-flex h-[26px] items-center gap-1 rounded-md bg-accent px-2.5 text-[10.5px] font-semibold text-white transition-all hover:brightness-108"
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
}
