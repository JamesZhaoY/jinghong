import { tr } from "@/i18n";
import { useEffect, useMemo, useRef, useState } from "react";
import { AlertTriangle, BookmarkPlus, Check, ChevronsDown, ChevronsUp, Maximize, Minimize, Monitor, Power, PowerOff, RefreshCw, Trash2, X } from "lucide-react";
import { del, get, post } from "@/lib/api";
import { LiveDesktop, type VncConnState } from "./LiveDesktop";
import type { VncQuality, VncScaleMode } from "@/lib/novnc";
import { useEvents } from "@/stores/events";
import { retainSystemStatusPolling, useSystemStatusStore } from "@/stores/systemStatus";
import { MAX_STAGE_RATIO, MIN_STAGE_RATIO, useUi } from "@/stores/ui";
import { toast } from "@/stores/toast";
import { cn } from "@/components/ui/cn";
import { Dialog, useConfirm } from "@/components/ui/Dialog";
import { Button, Input, Select } from "@/components/ui/primitives";

interface BrowserProfileRow {
  id: string;
  name: string;
  site: string;
  proxy_region: string;
  cookie_count: number;
  origin_count: number;
  updated_at: number;
}

interface BrowserInfo {
  session_id?: string;
  run_id?: string;
  browser_id?: string;
  running?: boolean;
  display?: string;
  capture_id?: string;
  current_url?: string;
  [k: string]: unknown;
}

interface StatusResp {
  docker?: {
    online?: boolean;
    sandbox_reachable?: boolean;
    sandbox?: { browser_sessions?: Record<string, BrowserInfo>; browser?: BrowserInfo };
  };
}

const QUALITY_STORAGE_KEY = "jh_vnc_quality";
const QUALITY_CYCLE: VncQuality[] = ["smooth", "balanced", "hd"];
const SCALE_STORAGE_KEY = "jh_vnc_scale_mode";
const SCALE_CYCLE: VncScaleMode[] = ["fit", "native", "fill"];

function loadSavedQuality(): VncQuality {
  try {
    const raw = window.localStorage.getItem(QUALITY_STORAGE_KEY);
    if (raw === "smooth" || raw === "balanced" || raw === "hd") return raw;
  } catch {
    /* ignore storage errors */
  }
  return "balanced";
}

function loadSavedScaleMode(): VncScaleMode {
  try {
    const raw = window.localStorage.getItem(SCALE_STORAGE_KEY);
    if (raw === "fit" || raw === "native" || raw === "fill") return raw;
  } catch {
    /* ignore storage errors */
  }
  return "fit";
}

function collectSessions(st: StatusResp | null): Record<string, BrowserInfo> {
  const sb = st?.docker?.sandbox;
  if (!sb) return {};
  if (sb.browser_sessions && typeof sb.browser_sessions === "object") return sb.browser_sessions;
  if (sb.browser) return { default: sb.browser };
  return {};
}

export function StageDrawer({ mobile }: { mobile: boolean }) {
  const open = useUi((s) => s.stageOpen);
  const setOpen = useUi((s) => s.setStageOpen);
  const stageWidthRatio = useUi((s) => s.stageWidthRatio);
  const setStageWidthRatio = useUi((s) => s.setStageWidthRatio);
  const resetStageWidthRatio = useUi((s) => s.resetStageWidthRatio);
  const stageRunId = useUi((s) => s.stageRunId);
  const stageBrowserId = useUi((s) => s.stageBrowserId);
  const stageRequestSeq = useUi((s) => s.stageRequestSeq);
  const activeRunId = useUi((s) => s.activeRunId);
  const runId = stageRunId || activeRunId;
  const filterRunAway = Boolean(runId);

  const [status, setStatus] = useState<StatusResp | null>(null);
  const [selected, setSelected] = useState("");
  const [starting, setStarting] = useState(false);
  const [closingBrowser, setClosingBrowser] = useState(false);
  const [profiles, setProfiles] = useState<BrowserProfileRow[]>([]);
  const [selectedProfileId, setSelectedProfileId] = useState("");
  const [saveProfileOpen, setSaveProfileOpen] = useState(false);
  const [profNameDraft, setProfNameDraft] = useState("");
  const [profSiteDraft, setProfSiteDraft] = useState("");
  const [savingProfile, setSavingProfile] = useState(false);
  const stageRef = useRef<HTMLDivElement>(null);
  const [scaleMode, setScaleMode] = useState<VncScaleMode>(loadSavedScaleMode);
  const [quality, setQuality] = useState<VncQuality>(loadSavedQuality);
  const [fullscreen, setFullscreen] = useState(false);
  const [controlsOpen, setControlsOpen] = useState(true);
  const [usingControls, setUsingControls] = useState(false);
  const [resizing, setResizing] = useState(false);
  const [vncState, setVncState] = useState<VncConnState>("connecting");
  const [reconnectSeq, setReconnectSeq] = useState(0);
  const [statusFetchedAt, setStatusFetchedAt] = useState(0);
  const [statusProbeSeq, setStatusProbeSeq] = useState(0);
  const cleanupDragRef = useRef<(() => void) | null>(null);
  const previewsMap = useEvents((s) => (runId ? s.byRun[runId]?.browserPreviews : undefined));
  const runStatus = useEvents((s) => (runId ? s.byRun[runId]?.status : undefined));
  const resuming = useEvents((s) => (runId ? Boolean(s.byRun[runId]?.resuming) : false));
  const pendingGate = useEvents((s) => {
    if (!runId) return null;
    const turns = s.byRun[runId]?.turns ?? [];
    for (let i = turns.length - 1; i >= 0; i -= 1) {
      const turn = turns[i];
      if (turn.reference) {
        return {
          kind: "reference" as const,
          reason: turn.reference.detail?.risk_note || turn.reference.label || "",
        };
      }
      if (turn.hitl) {
        const mode = String(turn.hitl.kind || "").toLowerCase();
        const isStructured =
          mode === "choice" ||
          mode === "multi_choice" ||
          mode === "otp" ||
          mode === "input" ||
          (Array.isArray(turn.hitl.options) && turn.hitl.options.length > 0);
        return {
          kind: isStructured ? ("structured_hitl" as const) : ("takeover" as const),
          reason: turn.hitl.reason || "",
        };
      }
    }
    return null;
  });
  const previewLifecycleSig = useMemo(() => {
    if (!previewsMap) return "";
    return Object.entries(previewsMap)
      .map(([bid, p]) => `${bid}:${p.active ? 1 : 0}`)
      .sort()
      .join("|");
  }, [previewsMap]);

  useEffect(() => {
    if (mobile || fullscreen || !open) {
      cleanupDragRef.current?.();
    }
  }, [mobile, fullscreen, open]);

  useEffect(() => () => {
    cleanupDragRef.current?.();
  }, []);

  const startResize = (event: React.PointerEvent<HTMLDivElement>) => {
    if (event.pointerType === "mouse" && event.button !== 0) return;
    event.preventDefault();
    cleanupDragRef.current?.();
    const target = event.currentTarget;
    const activePointerId = event.pointerId;
    try {
      target.setPointerCapture(activePointerId);
    } catch {
      /* ignore capture failure */
    }
    const prevCursor = document.body.style.cursor;
    document.body.style.cursor = "col-resize";
    setResizing(true);
    const shellEl = document.querySelector<HTMLElement>("[data-app-shell]");
    let latestRatio = useUi.getState().stageWidthRatio;
    let moved = false;
    let rafId: number | null = null;

    const applyCssWidth = () => {
      rafId = null;
      if (!shellEl) return;
      shellEl.style.setProperty(
        "--stage-w",
        `clamp(340px, ${(latestRatio * 100).toFixed(1)}vw, max(340px, calc(100vw - 56px - 440px)))`
      );
    };

    const onMove = (ev: PointerEvent) => {
      if (ev.pointerId !== activePointerId) return;
      const vw = window.innerWidth;
      if (vw <= 0) return;
      const maxWidth = Math.max(340, vw - 56 - 440);
      const desiredWidth = Math.min(maxWidth, Math.max(340, vw - ev.clientX));
      latestRatio = Math.min(MAX_STAGE_RATIO, Math.max(MIN_STAGE_RATIO, desiredWidth / vw));
      moved = true;
      if (shellEl) {
        if (rafId === null) rafId = window.requestAnimationFrame(applyCssWidth);
      } else {
        setStageWidthRatio(latestRatio, false);
      }
    };

    const cleanup = () => {
      if (cleanupDragRef.current !== cleanup) return;
      cleanupDragRef.current = null;
      if (rafId !== null) {
        window.cancelAnimationFrame(rafId);
        rafId = null;
      }
      document.removeEventListener("pointermove", onMove);
      document.removeEventListener("pointerup", onEnd);
      document.removeEventListener("pointercancel", onEnd);
      target.removeEventListener("lostpointercapture", onLostCapture);
      window.removeEventListener("blur", cleanup);
      try {
        if (target.hasPointerCapture(activePointerId)) {
          target.releasePointerCapture(activePointerId);
        }
      } catch {
        /* ignore release failure */
      }
      document.body.style.cursor = prevCursor;
      setResizing(false);
      if (moved) {
        applyCssWidth();
        setStageWidthRatio(latestRatio, true);
      }
    };

    const onEnd = (ev: PointerEvent) => {
      if (ev.pointerId !== activePointerId) return;
      cleanup();
    };
    const onLostCapture = () => cleanup();

    cleanupDragRef.current = cleanup;
    document.addEventListener("pointermove", onMove);
    document.addEventListener("pointerup", onEnd);
    document.addEventListener("pointercancel", onEnd);
    target.addEventListener("lostpointercapture", onLostCapture);
    window.addEventListener("blur", cleanup);
  };

  const handleResizeKeyDown = (event: React.KeyboardEvent<HTMLDivElement>) => {
    const step = 0.03;
    if (event.key === "ArrowLeft") {
      event.preventDefault();
      setStageWidthRatio(useUi.getState().stageWidthRatio + step, true);
    } else if (event.key === "ArrowRight") {
      event.preventDefault();
      setStageWidthRatio(useUi.getState().stageWidthRatio - step, true);
    } else if (event.key === "Home") {
      event.preventDefault();
      resetStageWidthRatio();
    }
  };

  const cycleQuality = () => {
    setQuality((prev) => {
      const next = QUALITY_CYCLE[(QUALITY_CYCLE.indexOf(prev) + 1) % QUALITY_CYCLE.length];
      try {
        window.localStorage.setItem(QUALITY_STORAGE_KEY, next);
      } catch {
        /* ignore storage errors */
      }
      return next;
    });
  };

  const cycleScaleMode = () => {
    setScaleMode((prev) => {
      const next = SCALE_CYCLE[(SCALE_CYCLE.indexOf(prev) + 1) % SCALE_CYCLE.length];
      try {
        window.localStorage.setItem(SCALE_STORAGE_KEY, next);
      } catch {
        /* ignore storage errors */
      }
      return next;
    });
  };

  const base = runId || "default";

  useEffect(() => {
    if (!open) return;
    get<{ profiles?: BrowserProfileRow[] }>("/api/browser-profiles")
      .then((res) => setProfiles(res.profiles ?? []))
      .catch(() => {});
  }, [open]);

  const sharedStatusRaw = useSystemStatusStore((s) => s.status.raw);
  const sharedAppOk = useSystemStatusStore((s) => s.status.appOk);
  const sharedFetchedAt = useSystemStatusStore((s) => s.status.fetchedAt);
  const [deletingProfileId, setDeletingProfileId] = useState("");
  const { confirm: confirmStage, confirmNode: stageConfirmNode } = useConfirm();

  useEffect(() => {
    if (!open) return;
    if (!sharedAppOk && sharedFetchedAt > 0) {
      setStatus(null);
      return;
    }
    if (sharedStatusRaw) {
      setStatus(sharedStatusRaw as StatusResp);
      setStatusFetchedAt(sharedFetchedAt / 1000);
    }
  }, [open, sharedStatusRaw, sharedAppOk, sharedFetchedAt]);

  useEffect(() => {
    if (!open) return;
    void useSystemStatusStore.getState().refreshStatus();
  }, [open, stageRequestSeq, previewLifecycleSig, statusProbeSeq]);

  const sessions = useMemo(() => collectSessions(status), [status]);

  const runningList = useMemo(() => {
    const list: Array<{ key: string; label: string; info: BrowserInfo }> = [];
    Object.entries(sessions).forEach(([key, info]) => {
      if (!info?.running) return;
      const sepIdx = key.indexOf("::");
      const keyRun = sepIdx >= 0 ? key.slice(0, sepIdx) : key;
      const ownerRun = typeof info.run_id === "string" && info.run_id.trim() ? info.run_id.trim() : keyRun;
      const matchesBase = ownerRun === base;
      if (filterRunAway && !matchesBase) return;
      const label =
        typeof info.browser_id === "string" && info.browser_id.trim()
          ? info.browser_id.trim()
          : sepIdx >= 0
            ? key.slice(sepIdx + 2) || "default"
            : key === base
              ? "default"
              : key;
      list.push({ key, label, info });
    });
    list.sort((a, b) => (a.label === "default" ? -1 : b.label === "default" ? 1 : a.label.localeCompare(b.label)));
    return list;
  }, [sessions, base, filterRunAway]);

  const requestedKey = useMemo(() => {
    if (!stageBrowserId) return "";
    const match = runningList.find((r) => r.label === stageBrowserId || r.key === stageBrowserId);
    return match?.key ?? "";
  }, [runningList, stageBrowserId]);

  useEffect(() => {
    if (requestedKey) setSelected(requestedKey);
  }, [requestedKey, stageRequestSeq]);

  const activeKey = selected && runningList.some((r) => r.key === selected)
    ? selected
    : requestedKey || runningList[0]?.key || "";
  const activeSession = runningList.find((r) => r.key === activeKey);
  const activePreviewMeta = activeSession ? previewsMap?.[activeSession.label] : undefined;
  const sessionUrl = String(activeSession?.info.current_url || "");
  const previewUrl = activePreviewMeta?.active ? String(activePreviewMeta.url || "") : "";
  // Prefer sandbox's live `current_url` when status polling is fresher than the paused mini-preview.
  const liveUrl =
    previewUrl && (activePreviewMeta?.ts ?? 0) > statusFetchedAt
      ? previewUrl
      : sessionUrl || previewUrl;
  const ready = Boolean(status?.docker?.online && status?.docker?.sandbox_reachable && activeKey);
  const needsFastStatus = !ready || vncState !== "connected";

  useEffect(() => {
    if (!open) return;
    return retainSystemStatusPolling({ fast: needsFastStatus });
  }, [open, needsFastStatus]);

  const handleVncStateChange = (nextState: VncConnState) => {
    setVncState(nextState);
    if (nextState === "disconnected") {
      setStatusProbeSeq((n) => (n + 1) & 0xffff);
    }
  };

  useEffect(() => {
    const onChange = () => setFullscreen(document.fullscreenElement === stageRef.current);
    document.addEventListener("fullscreenchange", onChange);
    return () => document.removeEventListener("fullscreenchange", onChange);
  }, []);

  useEffect(() => {
    // Only auto-collapse the toolbar in fullscreen mode; in normal docked/mobile view it sits
    // cleanly above the canvas without covering the browser tab bar or address bar.
    if (!fullscreen || !ready || !controlsOpen || usingControls) return;
    const timer = window.setTimeout(() => setControlsOpen(false), 2600);
    return () => window.clearTimeout(timer);
  }, [fullscreen, ready, controlsOpen, usingControls, activeKey, scaleMode, quality]);

  const toggleFullscreen = async () => {
    try {
      if (fullscreen) await document.exitFullscreen();
      else await stageRef.current?.requestFullscreen();
    } catch {
      toast(tr("无法进入全屏"), true);
    }
  };

  if (!open) return null;

  const boot = async () => {
    setStarting(true);
    try {
      if (!status?.docker?.online) {
        const up = await post<{ exit_code?: number; stderr?: string }>("/api/system/docker/up");
        if (up?.exit_code && up.exit_code !== 0) throw new Error(up.stderr || tr("沙盒容器启动失败"));
      }
      const bid = stageBrowserId || "default";
      const target = `${base}::${bid}`;
      const r = await post<BrowserInfo>("/api/browser/start", {
        session_id: target,
        run_id: base,
        browser_id: bid,
        use_slot_id: 0,
        use_proxy: true,
        block_heavy_media: false,
        profile_id: selectedProfileId || "",
        reset: Boolean(selectedProfileId),
      });
      toast(tr("实时浏览器已开机{0}", r?.display ? `（${r.display}）` : ""));
      const next = await get<StatusResp>("/api/system/status");
      setStatus(next);
      setStatusFetchedAt(Date.now() / 1000);
      setSelected(typeof r?.session_id === "string" && r.session_id ? r.session_id : target);
    } catch (err: any) {
      toast(err?.message ?? tr("启动浏览器失败"), true);
    } finally {
      setStarting(false);
    }
  };

  const closeBrowserSession = async () => {
    if (!activeKey || closingBrowser) return;
    setClosingBrowser(true);
    try {
      const sepIdx = activeKey.indexOf("::");
      const targetRun = sepIdx >= 0 ? activeKey.slice(0, sepIdx) : base;
      const targetBid = sepIdx >= 0 ? activeKey.slice(sepIdx + 2) : "default";
      const res = await post<{
        reclaimed?: { released_proxy_slots?: number[]; removed_temp_dirs?: number; cleared_har_entries?: number };
      }>("/api/browser/close", {
        session_id: activeKey,
        run_id: targetRun,
        browser_id: targetBid,
        include_children: false,
      });
      const rec = res?.reclaimed;
      const slots = rec?.released_proxy_slots?.length ?? 0;
      toast(
        slots > 0
          ? tr("已关闭浏览器并回收进程、临时文件与 {0} 个代理槽位", slots)
          : tr("已关闭浏览器并回收进程与临时资源")
      );
      const next = await get<StatusResp>("/api/system/status").catch(() => null);
      if (next) {
        setStatus(next);
        setStatusFetchedAt(Date.now() / 1000);
      }
      setSelected("");
    } catch (err: any) {
      toast(err?.message ?? tr("关闭浏览器失败"), true);
    } finally {
      setClosingBrowser(false);
    }
  };

  const saveCurrentProfile = async () => {
    if (!activeKey || !profNameDraft.trim() || savingProfile) return;
    setSavingProfile(true);
    try {
      const sepIdx = activeKey.indexOf("::");
      const targetRun = sepIdx >= 0 ? activeKey.slice(0, sepIdx) : base;
      const targetBid = sepIdx >= 0 ? activeKey.slice(sepIdx + 2) : "default";
      const res = await post<{ profile: BrowserProfileRow }>("/api/browser-profiles", {
        name: profNameDraft.trim(),
        site: profSiteDraft.trim(),
        capture_from_session: true,
        session_id: activeKey,
        run_id: targetRun,
        browser_id: targetBid,
      });
      toast(tr("已保存环境档案「{0}」（{1} 条 Cookie）", res.profile.name, res.profile.cookie_count));
      setSaveProfileOpen(false);
      setProfNameDraft("");
      setProfSiteDraft("");
      const listRes = await get<{ profiles?: BrowserProfileRow[] }>("/api/browser-profiles").catch(() => null);
      if (listRes) setProfiles(listRes.profiles ?? []);
    } catch (err: any) {
      toast(err?.message ?? tr("保存环境档案失败"), true);
    } finally {
      setSavingProfile(false);
    }
  };

  const scaleText =
    scaleMode === "fit" ? tr("适应") : scaleMode === "native" ? "1:1" : tr("铺满");
  const scaleTitle = tr("画面缩放：{0}（点击切换适应 / 1:1 滚动 / 铺满）", scaleText);
  const qualityText =
    quality === "smooth" ? tr("流畅") : quality === "hd" ? tr("高清") : tr("均衡");
  const qualityTitle = tr("画面清晰度：{0}（点击切换流畅 / 均衡 / 高清）", qualityText);
  const screenLabel = fullscreen ? tr("退出全屏") : tr("进入全屏");
  const controlsLabel = controlsOpen ? tr("收起画面工具栏") : tr("展开画面工具栏");
  const buttonClass = "grid size-7 shrink-0 place-items-center rounded-md text-tx2 hover:bg-accent/10 hover:text-tx";
  const vncStateTitle =
    vncState === "connected"
      ? tr("实时画面已连接")
      : vncState === "connecting"
        ? tr("实时连接中")
        : tr("实时画面已断开");
  const online = status?.docker?.sandbox_reachable;
  const showDockedHeader = !ready || controlsOpen;

  return (
    <div
      ref={stageRef}
      role="dialog"
      aria-modal={mobile || fullscreen}
      aria-label={tr("Camoucat 实时画面")}
      className={cn(
        "isolate flex min-h-0 min-w-0 flex-col overflow-hidden bg-[#0a0b10]",
        mobile ? "fixed inset-0 z-50" : "relative h-full",
        !mobile && !fullscreen && "border-l border-line-strong"
      )}
    >
      {showDockedHeader ? (
        <div
          className={cn(
            "relative z-10 flex shrink-0 items-center justify-between gap-1 border-b border-line bg-panel px-2 py-1",
            mobile && "pt-[calc(0.25rem+env(safe-area-inset-top))] pl-[calc(0.5rem+env(safe-area-inset-left))] pr-[calc(0.5rem+env(safe-area-inset-right))]"
          )}
          onPointerEnter={(event) => { if (event.pointerType === "mouse") setUsingControls(true); }}
          onPointerLeave={() => setUsingControls(false)}
          onFocus={(event) => { if (event.target.matches(":focus-visible")) setUsingControls(true); }}
          onBlur={(event) => { if (!event.currentTarget.contains(event.relatedTarget)) setUsingControls(false); }}
        >
          <div className="flex min-w-0 flex-1 items-center gap-1 overflow-x-auto">
            <span
              className="flex shrink-0 items-center gap-1.5 px-1 text-tx2"
              title={`${online ? tr("沙盒在线") : tr("沙盒未就绪")} · ${ready ? vncStateTitle : tr("会话尚未启动")} · ${runId || tr("无活动会话")} · browser_id: ${activeKey || "default"}`}
            >
              <Monitor size={15} strokeWidth={1.7} className={online ? "text-teal" : "text-tx3"} />
              {ready && (
                <span
                  className={cn(
                    "h-1.5 w-1.5 rounded-full",
                    vncState === "connected"
                      ? "bg-teal"
                      : vncState === "connecting"
                        ? "animate-[breath_1.4s_ease-in-out_infinite] bg-amber"
                        : "bg-danger"
                  )}
                />
              )}
              <b className="text-[11.5px] whitespace-nowrap max-[480px]:hidden">{tr("实时画面")}</b>
            </span>
            <div className="flex min-w-0 gap-0.5 overflow-x-auto">
              {runningList.map((session) => (
                <button
                  key={session.key}
                  type="button"
                  onClick={() => setSelected(session.key)}
                  title={String(session.info.current_url || previewsMap?.[session.label]?.url || tr("空闲"))}
                  aria-pressed={session.key === activeKey}
                  className={cn(
                    "h-7 max-w-36 shrink-0 truncate rounded-md px-2 font-mono text-[10px]",
                    session.key === activeKey ? "bg-accent/13 text-tx" : "text-tx3 hover:text-tx2"
                  )}
                >
                  {session.label}
                </button>
              ))}
            </div>
            {ready && liveUrl && (
              <span
                className="hidden max-w-[180px] truncate rounded-md border border-line/70 bg-panel2/80 px-2 py-0.5 font-mono text-[10px] text-tx2 md:inline-block"
                title={liveUrl}
              >
                {liveUrl.replace(/^https?:\/\//i, "")}
              </span>
            )}
          </div>
          <div className="flex shrink-0 items-center gap-0.5">
            {ready && (
              <button
                type="button"
                className={buttonClass}
                aria-label={tr("重新连接实时画面")}
                title={tr("重新连接实时画面")}
                onClick={() => setReconnectSeq((n) => n + 1)}
              >
                <RefreshCw size={14} strokeWidth={1.7} className={vncState === "connecting" ? "animate-spin" : undefined} />
              </button>
            )}
            {ready && (
              <button
                type="button"
                className={buttonClass}
                aria-label={tr("保存当前登录态为环境档案")}
                title={tr("将当前浏览器 Cookie 与本地存储加密保存为可复用环境档案")}
                onClick={() => setSaveProfileOpen(true)}
              >
                <BookmarkPlus size={14} strokeWidth={1.7} />
              </button>
            )}
            {ready && (
              <button
                type="button"
                className="grid size-7 shrink-0 place-items-center rounded-md text-tx2 hover:bg-danger/15 hover:text-danger disabled:opacity-45"
                aria-label={tr("关闭浏览器并回收资源")}
                title={tr("关闭浏览器进程并回收内存、代理槽位与临时文件")}
                disabled={closingBrowser}
                onClick={() => void closeBrowserSession()}
              >
                <PowerOff size={14} strokeWidth={1.7} />
              </button>
            )}
            {ready && (
              <button
                type="button"
                className="h-7 shrink-0 rounded-md border border-line/70 px-1.5 text-[10.5px] font-medium text-tx2 hover:border-accent/40 hover:bg-accent/10 hover:text-tx"
                aria-label={qualityTitle}
                title={qualityTitle}
                data-vnc-quality={quality}
                onClick={cycleQuality}
              >
                {qualityText}
              </button>
            )}
            {ready && (
              <button
                type="button"
                className="h-7 shrink-0 rounded-md border border-line/70 px-1.5 text-[10.5px] font-medium text-tx2 hover:border-accent/40 hover:bg-accent/10 hover:text-tx"
                aria-label={scaleTitle}
                title={scaleTitle}
                data-vnc-scale={scaleMode}
                onClick={cycleScaleMode}
              >
                {scaleText}
              </button>
            )}
            {document.fullscreenEnabled && (
              <button
                type="button"
                className={buttonClass}
                aria-label={screenLabel}
                title={screenLabel}
                onClick={toggleFullscreen}
              >
                {fullscreen ? <Minimize size={14} strokeWidth={1.7} /> : <Maximize size={14} strokeWidth={1.7} />}
              </button>
            )}
            {ready && (
              <button
                type="button"
                aria-label={controlsLabel}
                title={controlsLabel}
                aria-expanded={true}
                onClick={() => setControlsOpen(false)}
                className={buttonClass}
              >
                <ChevronsUp size={14} strokeWidth={1.8} />
              </button>
            )}
            <button
              type="button"
              aria-label={tr("关闭实时画面")}
              title={tr("关闭（Esc）")}
              onClick={() => setOpen(false)}
              className={buttonClass}
            >
              <X size={14} strokeWidth={1.8} />
            </button>
          </div>
        </div>
      ) : (
        <button
          type="button"
          aria-label={controlsLabel}
          title={controlsLabel}
          aria-expanded={false}
          className="absolute left-1/2 top-[env(safe-area-inset-top)] z-20 grid h-5 w-11 -translate-x-1/2 place-items-center rounded-b-lg border border-t-0 border-line-strong bg-panel/90 text-tx2 shadow-sm hover:text-tx pointer-coarse:h-7"
          onClick={() => setControlsOpen(true)}
        >
          <ChevronsDown size={14} />
        </button>
      )}

      {runId && runStatus === "waiting_for_human" && (
        <div
          role="status"
          data-stage-hitl-banner
          className="relative z-10 flex flex-wrap items-center justify-between gap-2 border-b border-amber/35 bg-amber/12 px-2.5 py-1.5 text-[11px]"
        >
          <div className="flex min-w-0 flex-1 items-center gap-1.5 text-amber">
            <AlertTriangle size={13} strokeWidth={1.9} className="shrink-0" aria-hidden="true" />
            <span
              className="truncate font-medium"
              title={
                pendingGate?.kind === "reference"
                  ? pendingGate.reason || tr("有待确认的授权引用，请返回对话处理")
                  : pendingGate?.kind === "structured_hitl"
                    ? pendingGate.reason || tr("需要选择选项或填写信息，请返回对话处理")
                    : pendingGate?.reason || tr("等待人工操作")
              }
            >
              {pendingGate?.kind === "reference"
                ? pendingGate.reason || tr("有待确认的授权引用，请返回对话处理")
                : pendingGate?.kind === "structured_hitl"
                  ? pendingGate.reason || tr("需要选择选项或填写信息，请返回对话处理")
                  : pendingGate?.reason || tr("等待人工操作")}
            </span>
          </div>
          {pendingGate?.kind === "takeover" ? (
            <button
              type="button"
              disabled={resuming}
              onClick={() => void useEvents.getState().resume(runId, "已在实时浏览器完成操作，请继续")}
              className="inline-flex h-[26px] shrink-0 items-center gap-1 rounded-md bg-amber px-2.5 text-[11px] font-semibold text-[color:var(--amber-fg)] transition-[filter] hover:brightness-105 disabled:opacity-50"
            >
              <Check size={12} strokeWidth={2.2} aria-hidden="true" />
              <span>{resuming ? tr("正在恢复…") : tr("已完成操作，继续任务")}</span>
            </button>
          ) : (
            <button
              type="button"
              onClick={() => setOpen(false)}
              className="inline-flex h-[26px] shrink-0 items-center gap-1 rounded-md border border-amber/40 bg-amber/15 px-2.5 text-[11px] font-semibold text-amber transition-colors hover:bg-amber/25"
            >
              <span>{tr("返回对话处理")}</span>
            </button>
          )}
        </div>
      )}

      {!mobile && !fullscreen && (
        <div
          role="separator"
          tabIndex={0}
          aria-orientation="vertical"
          aria-valuemin={Math.round(MIN_STAGE_RATIO * 100)}
          aria-valuemax={Math.round(MAX_STAGE_RATIO * 100)}
          aria-valuenow={Math.round(stageWidthRatio * 100)}
          aria-label={tr("拖拽调整实时画面宽度（双击重置）")}
          title={tr("拖拽调整实时画面宽度（双击重置）")}
          onPointerDown={startResize}
          onKeyDown={handleResizeKeyDown}
          onDoubleClick={resetStageWidthRatio}
          className={cn(
            "group absolute inset-y-0 left-0 z-20 w-2 touch-none cursor-col-resize select-none",
            resizing && "bg-accent/25"
          )}
        >
          <span
            className={cn(
              "pointer-events-none absolute inset-y-0 left-0 w-[2px] transition-colors",
              resizing ? "bg-accent" : "bg-transparent group-hover:bg-accent/60 group-focus-visible:bg-accent"
            )}
          />
        </div>
      )}

      <div
        className={cn(
          "relative min-h-0 flex-1 overflow-hidden bg-[#0f0f12]",
          mobile && "pb-[env(safe-area-inset-bottom)] pl-[env(safe-area-inset-left)] pr-[env(safe-area-inset-right)]",
          mobile && !showDockedHeader && "pt-[env(safe-area-inset-top)]"
        )}
      >
        <div className={cn("relative h-full w-full overflow-clip", resizing && "pointer-events-none select-none")}>
          {ready ? (
            <LiveDesktop
              key={activeKey}
              sessionId={activeKey}
              scaleMode={scaleMode}
              quality={quality}
              reconnectSeq={reconnectSeq}
              onStateChange={handleVncStateChange}
            />
          ) : (
          <div className="absolute inset-0 flex overflow-auto bg-[repeating-linear-gradient(45deg,#0c0d13_0_10px,#0e1017_10px_20px)] px-3 py-12">
            <div className="m-auto flex w-full max-w-[300px] flex-col items-center gap-2 rounded-xl border border-line-strong bg-elev p-4 text-center">
              <b className="text-[13px]">{tr("会话尚未启动")}</b>
              <p className="text-[10.5px] leading-relaxed text-tx3">
                {tr("点击启动后在此接管浏览器。画面支持鼠标与键盘，验证码可直接在画布上操作。")}
              </p>
              {profiles.length > 0 && (
                <div className="mt-1 flex w-full items-center gap-1 text-left">
                  <div className="min-w-0 flex-1">
                    <Select
                      value={selectedProfileId}
                      onChange={(val) => setSelectedProfileId(val)}
                      options={[
                        { value: "", label: tr("纯净临时环境（不挂载档案）") },
                        ...profiles.map((p) => ({
                          value: p.id,
                          label: `${p.name}${p.site ? ` · ${p.site}` : ""} (${p.cookie_count})`,
                        })),
                      ]}
                      ariaLabel={tr("选择浏览器环境档案")}
                    />
                  </div>
                  {selectedProfileId && (
                    <button
                      type="button"
                      title={tr("删除选中环境档案")}
                      aria-label={tr("删除选中环境档案")}
                      onClick={async () => {
                        try {
                          await del(`/api/browser-profiles/${encodeURIComponent(selectedProfileId)}`);
                          setProfiles((prev) => prev.filter((p) => p.id !== selectedProfileId));
                          setSelectedProfileId("");
                          toast(tr("已删除环境档案"));
                        } catch (err: any) {
                          toast(err?.message ?? tr("删除失败"), true);
                        }
                      }}
                      className="grid h-[30px] w-[30px] max-sm:h-9 max-sm:w-9 shrink-0 place-items-center rounded-[7px] border border-line-strong text-tx3 hover:border-danger/40 hover:text-danger"
                    >
                      <Trash2 size={12} />
                    </button>
                  )}
                </div>
              )}
              <button
                type="button"
                onClick={() => void boot()}
                disabled={starting}
                className="mt-1 inline-flex h-[30px] items-center gap-1.5 rounded-[7px] bg-amber px-3 text-[11.5px] font-semibold text-[color:var(--amber-fg)] hover:brightness-105 disabled:opacity-60"
              >
                <Power size={13} strokeWidth={1.8} />
                {starting ? tr("正在启动…") : tr("启动浏览器")}
              </button>
            </div>
          </div>
          )}
        </div>
      </div>
      <Dialog
        open={saveProfileOpen}
        onClose={() => setSaveProfileOpen(false)}
        title={tr("保存浏览器环境档案")}
        description={tr("当前会话的 Cookie 与 localStorage 将加密归档至本地数据库，后续新任务可直接挂载免重登。")}
        width={400}
        footer={
          <>
            <Button size="sm" onClick={() => setSaveProfileOpen(false)}>
              {tr("取消")}
            </Button>
            <Button
              size="sm"
              variant="primary"
              disabled={!activeKey || !profNameDraft.trim() || savingProfile}
              onClick={() => void saveCurrentProfile()}
            >
              {savingProfile ? tr("保存中…") : tr("加密保存")}
            </Button>
          </>
        }
      >
        <div className="mt-2 flex flex-col gap-2">
          <label className="flex flex-col gap-1 text-[10px] text-tx3">
            {tr("档案名称")}
            <Input
              value={profNameDraft}
              onChange={(e) => setProfNameDraft(e.target.value)}
              placeholder={tr("例如：GitHub 美区已登录主号")}
            />
          </label>
          <label className="flex flex-col gap-1 text-[10px] text-tx3">
            {tr("所属站点（可选，留空自动识别当前域名）")}
            <Input
              value={profSiteDraft}
              onChange={(e) => setProfSiteDraft(e.target.value)}
              placeholder="example.com"
              className="font-mono"
            />
          </label>
          {profiles.length > 0 && (
            <div className="mt-2 border-t border-line pt-2">
              <div className="mb-1 text-[10px] font-medium text-tx3">
                {tr("已有环境档案")} ({profiles.length})
              </div>
              <div className="flex max-h-36 flex-col gap-1 overflow-auto">
                {profiles.map((p) => (
                  <div
                    key={p.id}
                    className="flex items-center justify-between gap-2 rounded-md border border-line/70 bg-panel2/60 px-2 py-1 text-[10.5px]"
                  >
                    <div className="min-w-0 flex-1 truncate">
                      <span className="font-medium text-tx">{p.name}</span>
                      {p.site && <span className="ml-1.5 font-mono text-[9.5px] text-tx3">{p.site}</span>}
                      <span className="ml-1.5 font-mono text-[9.5px] text-tx3">({p.cookie_count})</span>
                    </div>
                    <button
                      type="button"
                      disabled={deletingProfileId === p.id}
                      title={tr("删除环境档案")}
                      aria-label={tr("删除环境档案")}
                      onClick={async () => {
                        if (deletingProfileId) return;
                        const ok = await confirmStage({
                          title: tr("删除环境档案「{0}」？", p.name),
                          text: tr("删除后无法恢复已保存的 Cookie 与站点登录态。"),
                          okText: tr("删除"),
                          tone: "danger",
                        });
                        if (!ok) return;
                        setDeletingProfileId(p.id);
                        try {
                          await del(`/api/browser-profiles/${encodeURIComponent(p.id)}`);
                          setProfiles((prev) => prev.filter((item) => item.id !== p.id));
                          if (selectedProfileId === p.id) setSelectedProfileId("");
                          toast(tr("已删除环境档案"));
                        } catch (err: any) {
                          toast(err?.message ?? tr("删除失败"), true);
                        } finally {
                          setDeletingProfileId("");
                        }
                      }}
                      className="grid h-6 w-6 shrink-0 place-items-center rounded text-tx3 hover:bg-danger/10 hover:text-danger disabled:opacity-45"
                    >
                      <Trash2 size={12} />
                    </button>
                  </div>
                ))}
              </div>
            </div>
          )}
        </div>
      </Dialog>
      {stageConfirmNode}
    </div>
  );
}
