import { tr } from "@/i18n";
import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import {
  AlertTriangle,
  ArrowLeft,
  ArrowRight,
  BookmarkPlus,
  Check,
  ChevronsDown,
  ChevronsUp,
  Clipboard,
  Globe,
  Hand,
  Lock,
  Maximize,
  Minimize,
  MoreHorizontal,
  Plus,
  Power,
  PowerOff,
  RefreshCw,
  RotateCw,
  Sparkles,
  Trash2,
  X,
} from "lucide-react";
import { del, get, post } from "@/lib/api";
import { inferHitlKind } from "@/lib/hitl";
import type { Turn } from "@/lib/types";
import { LiveDesktop, type VncConnState } from "./LiveDesktop";
import type { VncQuality, VncScaleMode } from "@/lib/novnc";
import { useEvents, type RunSlice } from "@/stores/events";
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

interface BrowserTabItem {
  tab_id: string;
  index: number;
  url: string;
  title: string;
  active: boolean;
}

interface BrowserTabsResp {
  session_id?: string;
  running?: boolean;
  active_tab_id?: string;
  tab_count?: number;
  tabs?: BrowserTabItem[];
  current_url?: string;
  current_title?: string;
  url?: string;
  title?: string;
}

interface BrowserInfo {
  session_id?: string;
  run_id?: string;
  browser_id?: string;
  running?: boolean;
  display?: string;
  capture_id?: string;
  current_url?: string;
  current_title?: string;
  active_tab_id?: string;
  tab_count?: number;
  tabs?: BrowserTabItem[];
  [k: string]: unknown;
}

interface StatusResp {
  docker?: {
    online?: boolean;
    sandbox_reachable?: boolean;
    sandbox?: { browser_sessions?: Record<string, BrowserInfo>; browser?: BrowserInfo };
  };
}

export interface StagePendingGate {
  kind: "reference" | "structured_hitl" | "takeover";
  reason: string;
}

/**
 * Stable Zustand selector returning the store's own Turn reference (never a fresh object literal)
 * so React 19's `useSyncExternalStore` never enters an infinite re-render loop.
 */
export function selectPendingGateTurn(byRun: Record<string, RunSlice>, runId: string): Turn | undefined {
  if (!runId) return undefined;
  const turns = byRun[runId]?.turns;
  if (!turns?.length) return undefined;
  for (let i = turns.length - 1; i >= 0; i -= 1) {
    const turn = turns[i];
    if (turn.reference || turn.hitl) return turn;
  }
  return undefined;
}

/** Classify a pending turn gate using the same inference rules as `HitlCard`. */
export function resolveStagePendingGate(
  turn: Turn | undefined,
  hasActiveBrowser: boolean,
): StagePendingGate | null {
  if (!turn) return null;
  if (turn.reference) {
    return {
      kind: "reference",
      reason: turn.reference.detail?.risk_note || turn.reference.label || "",
    };
  }
  if (turn.hitl) {
    if (turn.hitl.manualTakeover) {
      return { kind: "takeover", reason: turn.hitl.reason || "" };
    }
    const inferred = inferHitlKind(turn.hitl, hasActiveBrowser);
    return {
      kind: inferred === "browser" ? "takeover" : "structured_hitl",
      reason: turn.hitl.reason || "",
    };
  }
  return null;
}

const QUALITY_STORAGE_KEY = "jh_vnc_quality";
const SCALE_STORAGE_KEY = "jh_vnc_scale_mode";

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

function formatTabTitle(tab: { title?: string; url?: string }): string {
  const title = (tab.title || "").trim();
  if (title && title !== "about:blank") return title;
  const rawUrl = (tab.url || "").trim();
  if (!rawUrl || rawUrl === "about:blank") return tr("新标签页");
  try {
    const u = new URL(rawUrl);
    return u.hostname.replace(/^www\./i, "") || rawUrl;
  } catch {
    return rawUrl.replace(/^https?:\/\//i, "").slice(0, 32) || tr("新标签页");
  }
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
  const addressInputRef = useRef<HTMLInputElement>(null);
  const focusSelectRafRef = useRef<number | null>(null);
  const menuRef = useRef<HTMLDivElement>(null);
  const menuTriggerRef = useRef<HTMLButtonElement>(null);
  const menuPanelRef = useRef<HTMLDivElement>(null);

  const [scaleMode, setScaleMode] = useState<VncScaleMode>(loadSavedScaleMode);
  const [quality, setQuality] = useState<VncQuality>(loadSavedQuality);
  const [fullscreen, setFullscreen] = useState(false);
  const [controlsOpen, setControlsOpen] = useState(true);
  const [usingControls, setUsingControls] = useState(false);
  const [resizing, setResizing] = useState(false);
  const [vncState, setVncState] = useState<VncConnState>("connecting");
  const [reconnectSeq, setReconnectSeq] = useState(0);
  const [clipboardToggleSeq, setClipboardToggleSeq] = useState(0);
  const [focusSeq, setFocusSeq] = useState(0);
  const [clipboardOpen, setClipboardOpen] = useState(false);
  const [menuOpen, setMenuOpen] = useState(false);
  const [statusProbeSeq, setStatusProbeSeq] = useState(0);

  // Browser tabs & navigation bar state (all arrival timestamps use local Date.now() to avoid clock skew)
  const [tabs, setTabs] = useState<BrowserTabItem[]>([]);
  const [tabsFetchedAt, setTabsFetchedAt] = useState(0);
  const [navBusySessionId, setNavBusySessionId] = useState("");
  const [navOverrideUrl, setNavOverrideUrl] = useState<{ sessionId: string; url: string; at: number } | null>(null);
  const [addressFocused, setAddressFocused] = useState(false);
  const [addressDraft, setAddressDraft] = useState("");
  const tabsReqSeqRef = useRef(0);
  const lastMutatedTabsAtRef = useRef<{ sid: string; at: number }>({ sid: "", at: 0 });
  const activeKeyRef = useRef("");
  const isAgentControllingRef = useRef(false);

  const cleanupDragRef = useRef<(() => void) | null>(null);
  const previewsMap = useEvents((s) => (runId ? s.byRun[runId]?.browserPreviews : undefined));
  const actionsMap = useEvents((s) => (runId ? s.byRun[runId]?.browserActions : undefined));
  const runStatus = useEvents((s) => (runId ? s.byRun[runId]?.status : undefined));
  const resuming = useEvents((s) => (runId ? Boolean(s.byRun[runId]?.resuming) : false));
  const takingOver = useEvents((s) => (runId ? Boolean(s.byRun[runId]?.takingOver) : false));
  const takeoverPending = useEvents((s) => (runId ? Boolean(s.byRun[runId]?.takeoverPending) : false));
  const pendingGateTurn = useEvents((s) => selectPendingGateTurn(s.byRun, runId));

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
    if (focusSelectRafRef.current !== null) {
      window.cancelAnimationFrame(focusSelectRafRef.current);
      focusSelectRafRef.current = null;
    }
  }, []);

  // Close overflow menu on outside pointerdown or Escape (preventing useGlobalHotkeys from closing drawer).
  useEffect(() => {
    if (!menuOpen) return;
    window.requestAnimationFrame(() => {
      const first = menuPanelRef.current?.querySelector<HTMLButtonElement>("button:not(:disabled)");
      first?.focus();
    });
    const onPointerDown = (ev: PointerEvent) => {
      if (menuRef.current && !menuRef.current.contains(ev.target as Node)) {
        setMenuOpen(false);
      }
    };
    const onKeyDown = (ev: KeyboardEvent) => {
      if (ev.key === "Escape") {
        ev.preventDefault();
        ev.stopPropagation();
        setMenuOpen(false);
        menuTriggerRef.current?.focus();
      } else if (ev.key === "ArrowDown" || ev.key === "ArrowUp") {
        const items = Array.from(
          menuPanelRef.current?.querySelectorAll<HTMLButtonElement>("button:not(:disabled)") ?? [],
        );
        if (!items.length) return;
        ev.preventDefault();
        const idx = items.indexOf(document.activeElement as HTMLButtonElement);
        const nextIdx =
          ev.key === "ArrowDown"
            ? (idx + 1) % items.length
            : (idx <= 0 ? items.length - 1 : idx - 1);
        items[nextIdx]?.focus();
      }
    };
    document.addEventListener("pointerdown", onPointerDown);
    document.addEventListener("keydown", onKeyDown, true);
    return () => {
      document.removeEventListener("pointerdown", onPointerDown);
      document.removeEventListener("keydown", onKeyDown, true);
    };
  }, [menuOpen]);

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
        `clamp(340px, ${(latestRatio * 100).toFixed(1)}vw, max(340px, calc(100vw - 56px - 440px)))`,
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

  const selectQuality = (next: VncQuality) => {
    setQuality(next);
    try {
      window.localStorage.setItem(QUALITY_STORAGE_KEY, next);
    } catch {
      /* ignore storage errors */
    }
  };

  const selectScaleMode = (next: VncScaleMode) => {
    setScaleMode(next);
    try {
      window.localStorage.setItem(SCALE_STORAGE_KEY, next);
    } catch {
      /* ignore storage errors */
    }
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
  activeKeyRef.current = activeKey;

  const activeSession = runningList.find((r) => r.key === activeKey);
  const activeBrowserId = activeSession?.label || "default";
  const activePreviewMeta = activeSession ? previewsMap?.[activeBrowserId] : undefined;
  const liveAction = activeSession ? actionsMap?.[activeBrowserId] : undefined;

  const ready = Boolean(status?.docker?.online && status?.docker?.sandbox_reachable && activeKey);
  const pendingGate = useMemo(
    () => resolveStagePendingGate(pendingGateTurn, Boolean(ready || activePreviewMeta?.active)),
    [pendingGateTurn, ready, activePreviewMeta?.active],
  );

  // Track local arrival times (Date.now()) for server-pushed URLs so comparisons are immune to clock skew.
  const previewArrivalRef = useRef<{ sig: string; at: number }>({ sig: "", at: 0 });
  const previewSig = activePreviewMeta?.active
    ? `${activeKey}|${activePreviewMeta.seq}|${activePreviewMeta.url || ""}`
    : "";
  if (previewSig !== previewArrivalRef.current.sig) {
    previewArrivalRef.current = { sig: previewSig, at: previewSig ? Date.now() : 0 };
  }
  const actionArrivalRef = useRef<{ sig: string; at: number }>({ sig: "", at: 0 });
  const actionSig = liveAction?.url ? `${activeKey}|${liveAction.ts}|${liveAction.url}` : "";
  if (actionSig !== actionArrivalRef.current.sig) {
    actionArrivalRef.current = { sig: actionSig, at: actionSig ? Date.now() : 0 };
  }

  const activeTabFromList = useMemo(
    () => tabs.find((t) => t.active) ?? tabs[0] ?? null,
    [tabs],
  );

  const sessionUrl = String(activeSession?.info.current_url || "");
  const sessionTabsSig = useMemo(() => {
    const info = activeSession?.info;
    if (!info) return "";
    const list = Array.isArray(info.tabs)
      ? info.tabs.map((t) => `${t.tab_id}:${t.active ? "1" : "0"}:${t.url || ""}`).join("|")
      : "";
    return `${String(info.active_tab_id || "")}#${String(info.tab_count ?? "")}#${list}`;
  }, [activeSession?.info]);
  const previewUrl = activePreviewMeta?.active ? String(activePreviewMeta.url || "") : "";
  const actionUrl = liveAction?.url ? String(liveAction.url) : "";

  const liveUrl = useMemo(() => {
    const candidates: Array<{ url: string; at: number; explicitBlank?: boolean }> = [];
    if (navOverrideUrl && navOverrideUrl.sessionId === activeKey) {
      candidates.push({ url: navOverrideUrl.url, at: navOverrideUrl.at, explicitBlank: true });
    }
    if (activeTabFromList && tabsFetchedAt > 0) {
      candidates.push({
        url: activeTabFromList.url || "about:blank",
        at: tabsFetchedAt,
        explicitBlank: true,
      });
    }
    if (actionUrl && actionArrivalRef.current.at > 0) {
      candidates.push({ url: actionUrl, at: actionArrivalRef.current.at });
    }
    if (previewUrl && previewArrivalRef.current.at > 0) {
      candidates.push({ url: previewUrl, at: previewArrivalRef.current.at });
    }
    if (sessionUrl) {
      candidates.push({ url: sessionUrl, at: sharedFetchedAt || 1 });
    }
    candidates.sort((a, b) => b.at - a.at);
    for (const c of candidates) {
      if (c.explicitBlank || (c.url && c.url !== "about:blank")) {
        return c.url;
      }
    }
    return activeTabFromList?.url || sessionUrl || previewUrl || "";
  }, [
    navOverrideUrl,
    activeKey,
    activeTabFromList,
    tabsFetchedAt,
    actionUrl,
    previewUrl,
    sessionUrl,
    sharedFetchedAt,
  ]);

  const isAgentControlling = Boolean(ready && runId && runStatus === "running");
  isAgentControllingRef.current = isAgentControlling;
  const isManualTakeover = Boolean(
    ready && runId && runStatus === "waiting_for_human" && pendingGate?.kind === "takeover",
  );
  const takeoverBusy =
    takingOver ||
    takeoverPending ||
    Boolean(liveAction?.active && liveAction.action === "takeover_requested");
  const navBusy = Boolean(activeKey) && navBusySessionId === activeKey;
  const needsFastStatus = !ready || vncState !== "connected";

  const applyTabsResponse = useCallback(
    (sid: string, res: BrowserTabsResp | null | undefined) => {
      if (!res || sid !== activeKeyRef.current) return;
      tabsReqSeqRef.current += 1;
      const now = Date.now();
      if (Array.isArray(res.tabs)) {
        setTabs(res.tabs);
        setTabsFetchedAt(now);
        lastMutatedTabsAtRef.current = { sid, at: now };
      }
      const rawUrl = res.url !== undefined ? res.url : res.current_url;
      if (typeof rawUrl === "string") {
        const nextUrl = rawUrl.trim();
        if (nextUrl) {
          setNavOverrideUrl({ sessionId: sid, url: nextUrl, at: now });
        } else {
          setNavOverrideUrl((prev) => (prev?.sessionId === sid ? null : prev));
        }
      }
    },
    [],
  );

  const fetchTabs = useCallback(async (sid: string) => {
    if (!sid) return;
    const reqId = ++tabsReqSeqRef.current;
    try {
      const res = await get<BrowserTabsResp>(`/api/browser/tabs?session_id=${encodeURIComponent(sid)}`);
      if (tabsReqSeqRef.current !== reqId || activeKeyRef.current !== sid) return;
      if (Array.isArray(res?.tabs)) {
        setTabs(res.tabs);
        setTabsFetchedAt(Date.now());
      }
    } catch {
      /* keep current tab list on transient poll failure */
    }
  }, []);

  // Sync tab list whenever session switches or browser navigates/acts.
  useEffect(() => {
    if (!open || !ready || !activeKey) {
      tabsReqSeqRef.current += 1;
      setTabs([]);
      setTabsFetchedAt(0);
      return;
    }
    const lastMut = lastMutatedTabsAtRef.current;
    if (lastMut.sid === activeKey && Date.now() - lastMut.at < 900) {
      return;
    }
    const timer = window.setTimeout(() => {
      void fetchTabs(activeKey);
    }, 180);
    return () => window.clearTimeout(timer);
  }, [
    open,
    ready,
    activeKey,
    sessionUrl,
    sessionTabsSig,
    previewUrl,
    liveAction?.ts,
    activePreviewMeta?.seq,
    fetchTabs,
  ]);

  // Reset address bar draft, override URL & popover state when switching sessions.
  useEffect(() => {
    setAddressFocused(false);
    setAddressDraft("");
    setNavOverrideUrl(null);
    setClipboardOpen(false);
    setMenuOpen(false);
  }, [activeKey]);

  // Immediately exit address-bar edit mode and close menu when Agent resumes control.
  useEffect(() => {
    if (!isAgentControlling) return;
    setAddressFocused(false);
    addressInputRef.current?.blur();
    setMenuOpen(false);
  }, [isAgentControlling]);

  useEffect(() => {
    if (!open) return;
    return retainSystemStatusPolling({ fast: needsFastStatus });
  }, [open, needsFastStatus]);

  const handleVncStateChange = useCallback((nextState: VncConnState) => {
    setVncState(nextState);
    if (nextState === "disconnected") {
      setStatusProbeSeq((n) => (n + 1) & 0xffff);
    }
  }, []);

  useEffect(() => {
    const onChange = () => setFullscreen(document.fullscreenElement === stageRef.current);
    document.addEventListener("fullscreenchange", onChange);
    return () => document.removeEventListener("fullscreenchange", onChange);
  }, []);

  useEffect(() => {
    if (!fullscreen || !ready || !controlsOpen || usingControls || menuOpen || addressFocused) return;
    const timer = window.setTimeout(() => setControlsOpen(false), 2600);
    return () => window.clearTimeout(timer);
  }, [fullscreen, ready, controlsOpen, usingControls, menuOpen, addressFocused, activeKey, scaleMode, quality]);

  const toggleFullscreen = async () => {
    try {
      if (fullscreen) await document.exitFullscreen();
      else await stageRef.current?.requestFullscreen();
    } catch {
      toast(tr("无法进入全屏"), true);
    }
  };

  const runBrowserNav = async (
    endpoint: string,
    payload: Record<string, unknown>,
    fallbackError: string,
    opts?: { optimisticTabId?: string; focusCanvas?: boolean; refreshStatus?: boolean },
  ): Promise<boolean> => {
    const targetSid = activeKey;
    if (!targetSid || navBusy || isAgentControlling) return false;
    setNavBusySessionId(targetSid);

    let rollbackTabs: BrowserTabItem[] | null = null;
    let rollbackOverride: { sessionId: string; url: string; at: number } | null | undefined;
    if (opts?.optimisticTabId && tabs.some((t) => t.tab_id === opts.optimisticTabId)) {
      rollbackTabs = tabs;
      rollbackOverride = navOverrideUrl;
      const now = Date.now();
      const targetTab = tabs.find((t) => t.tab_id === opts.optimisticTabId);
      setTabs(tabs.map((t) => ({ ...t, active: t.tab_id === opts.optimisticTabId })));
      setTabsFetchedAt(now);
      if (targetTab) {
        setNavOverrideUrl({ sessionId: targetSid, url: targetTab.url || "about:blank", at: now });
      }
    }

    try {
      const res = await post<BrowserTabsResp>(endpoint, { session_id: targetSid, ...payload });
      if (activeKeyRef.current === targetSid) {
        applyTabsResponse(targetSid, res);
        if (!Array.isArray(res?.tabs)) {
          void fetchTabs(targetSid);
        }
        if (opts?.focusCanvas && !isAgentControllingRef.current) {
          setFocusSeq((n) => (n + 1) & 0xffff);
        }
      }
      if (opts?.refreshStatus || !Array.isArray(res?.tabs)) {
        void useSystemStatusStore.getState().refreshStatus();
      }
      return true;
    } catch (err: any) {
      if (rollbackTabs && activeKeyRef.current === targetSid) {
        setTabs(rollbackTabs);
        setNavOverrideUrl(rollbackOverride ?? null);
      }
      toast(err?.message ?? fallbackError, true);
      return false;
    } finally {
      setNavBusySessionId((cur) => (cur === targetSid ? "" : cur));
    }
  };

  const handleNavigateSubmit = async (ev: React.FormEvent) => {
    ev.preventDefault();
    if (!activeKey || navBusy || isAgentControlling) return;
    const raw = addressDraft.trim();
    if (!raw) return;
    const ok = await runBrowserNav(
      "/api/browser/navigate",
      { url: raw },
      tr("打开页面失败"),
      { focusCanvas: true },
    );
    if (ok) {
      setAddressFocused(false);
      addressInputRef.current?.blur();
    }
  };

  const handleRequestTakeover = () => {
    if (!runId || takeoverBusy) return;
    void useEvents.getState().requestTakeover(runId, activeBrowserId);
  };

  const handleHandBack = () => {
    if (!runId || resuming) return;
    void useEvents.getState().resume(runId, {
      action: "submit",
      note: tr("已在浏览器完成操作，请继续"),
    });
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
      toast(r?.display ? tr("内置浏览器已启动（{0}）", r.display) : tr("内置浏览器已启动"));
      const next = await get<StatusResp>("/api/system/status");
      setStatus(next);
      setSelected(typeof r?.session_id === "string" && r.session_id ? r.session_id : target);
    } catch (err: any) {
      toast(err?.message ?? tr("启动浏览器失败"), true);
    } finally {
      setStarting(false);
    }
  };

  const closeBrowserSession = async () => {
    if (!activeKey || closingBrowser) return;
    setMenuOpen(false);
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
          : tr("已关闭浏览器并回收进程与临时资源"),
      );
      const next = await get<StatusResp>("/api/system/status").catch(() => null);
      if (next) setStatus(next);
      tabsReqSeqRef.current += 1;
      setSelected("");
      setTabs([]);
      setTabsFetchedAt(0);
      setNavOverrideUrl(null);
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

  const displayedTabs: BrowserTabItem[] =
    tabs.length > 0
      ? tabs
      : ready
        ? [
            {
              tab_id: "tab_0",
              index: 0,
              url: liveUrl || "about:blank",
              title: String(activePreviewMeta?.title || activeSession?.info.current_title || ""),
              active: true,
            },
          ]
        : [];

  const screenLabel = fullscreen ? tr("退出全屏") : tr("进入全屏");
  const controlsLabel = controlsOpen ? tr("收起浏览器工具栏") : tr("展开浏览器工具栏");
  const iconBtnClass =
    "grid size-7 max-sm:size-8 shrink-0 place-items-center rounded-md text-tx2 transition-colors hover:bg-accent/10 hover:text-tx disabled:pointer-events-none disabled:opacity-35";
  const vncStateTitle =
    vncState === "connected"
      ? tr("内置浏览器已连接")
      : vncState === "connecting"
        ? tr("内置浏览器连接中")
        : tr("内置浏览器已断开");
  const modeLabel = isAgentControlling
    ? tr("Agent 控制中")
    : isManualTakeover
      ? tr("你正在控制")
      : vncState === "connected"
        ? tr("已就绪")
        : vncState === "connecting"
          ? tr("连接中")
          : tr("已断开");
  const online = status?.docker?.sandbox_reachable;
  const showDockedHeader = !ready || !fullscreen || controlsOpen;
  const isHttps = /^https:\/\//i.test(liveUrl);
  const displayAddress = liveUrl === "about:blank" ? "" : liveUrl;
  const hudActionLabel =
    liveAction?.active && liveAction.label
      ? liveAction.label
      : takeoverBusy
        ? tr("正在移交浏览器控制权…")
        : tr("Agent 正在操作浏览器…");

  const handleTabKeyDown = (ev: React.KeyboardEvent<HTMLButtonElement>, idx: number) => {
    if (displayedTabs.length <= 1 || navBusy || isAgentControlling) return;
    let nextIdx = -1;
    if (ev.key === "ArrowRight") nextIdx = (idx + 1) % displayedTabs.length;
    else if (ev.key === "ArrowLeft") nextIdx = (idx - 1 + displayedTabs.length) % displayedTabs.length;
    else if (ev.key === "Home") nextIdx = 0;
    else if (ev.key === "End") nextIdx = displayedTabs.length - 1;
    if (nextIdx < 0 || nextIdx === idx) return;
    ev.preventDefault();
    const targetTab = displayedTabs[nextIdx];
    if (targetTab) {
      void runBrowserNav(
        "/api/browser/tabs/switch",
        { tab_id: targetTab.tab_id },
        tr("切换标签页失败"),
        { optimisticTabId: targetTab.tab_id, focusCanvas: true },
      );
    }
  };

  return (
    <div
      ref={stageRef}
      tabIndex={-1}
      role={mobile || fullscreen ? "dialog" : "region"}
      aria-modal={mobile || fullscreen ? true : undefined}
      aria-label={tr("Camoucat 内置浏览器")}
      data-antigravity-browser
      className={cn(
        "isolate flex min-h-0 min-w-0 flex-col overflow-hidden bg-[var(--jh-canvas)] outline-none",
        mobile ? "fixed inset-0 z-50" : "relative h-full",
        !mobile && !fullscreen && "border-l border-line-strong",
      )}
    >
      {showDockedHeader ? (
        <div
          className={cn(
            "relative z-20 flex shrink-0 flex-col border-b border-line bg-panel",
            mobile &&
              "pt-[env(safe-area-inset-top)] pl-[env(safe-area-inset-left)] pr-[env(safe-area-inset-right)]",
          )}
          onPointerEnter={(event) => {
            if (event.pointerType === "mouse") setUsingControls(true);
          }}
          onPointerLeave={() => setUsingControls(false)}
          onFocus={(event) => {
            if (event.target.matches(":focus-visible")) setUsingControls(true);
          }}
          onBlur={(event) => {
            if (!event.currentTarget.contains(event.relatedTarget)) setUsingControls(false);
          }}
        >
          {/* Row 1: Integrated Native Browser Tab Strip */}
          <div className="flex h-[34px] items-center gap-1 border-b border-line/70 bg-panel2/90 px-2">
            {runningList.length > 1 && (
              <div className="flex shrink-0 items-center gap-0.5 rounded-md border border-line/80 bg-bg/60 p-0.5">
                {runningList.map((session) => (
                  <button
                    key={session.key}
                    type="button"
                    onClick={() => {
                      setSelected(session.key);
                      useUi.getState().setStageBrowserId(session.label);
                    }}
                    title={String(session.info.current_url || previewsMap?.[session.label]?.url || tr("空闲"))}
                    aria-pressed={session.key === activeKey}
                    className={cn(
                      "h-[22px] max-w-24 truncate rounded px-1.5 font-mono text-[10px] transition-colors",
                      session.key === activeKey
                        ? "bg-accent/18 font-medium text-tx"
                        : "text-tx3 hover:text-tx2",
                    )}
                  >
                    {session.label}
                  </button>
                ))}
              </div>
            )}

            {/* Real Browser Tabs */}
            {ready ? (
              <div
                role="tablist"
                aria-label={tr("浏览器标签页")}
                className="flex min-w-0 flex-1 items-center gap-1 overflow-x-auto [scrollbar-width:none] [&::-webkit-scrollbar]:hidden"
              >
                {displayedTabs.map((tab, idx) => {
                  const titleText = formatTabTitle(tab);
                  const canClose = displayedTabs.length > 1 && !isAgentControlling;
                  return (
                    <div
                      key={tab.tab_id}
                      className={cn(
                        "group flex h-[26px] max-w-[196px] min-w-[84px] shrink-0 items-center gap-1 rounded-md border px-2 text-[11px] transition-colors",
                        tab.active
                          ? "border-line-strong bg-panel text-tx shadow-[var(--jh-sheen)]"
                          : "border-transparent bg-transparent text-tx3 hover:bg-panel/60 hover:text-tx2",
                      )}
                    >
                      <button
                        type="button"
                        role="tab"
                        aria-selected={tab.active}
                        tabIndex={tab.active ? 0 : -1}
                        disabled={navBusy || (isAgentControlling && !tab.active)}
                        onKeyDown={(ev) => handleTabKeyDown(ev, idx)}
                        onClick={() => {
                          if (!tab.active || displayedTabs.length > 1) {
                            void runBrowserNav(
                              "/api/browser/tabs/switch",
                              { tab_id: tab.tab_id },
                              tr("切换标签页失败"),
                              { optimisticTabId: tab.tab_id, focusCanvas: true },
                            );
                          }
                        }}
                        title={tab.url && tab.url !== "about:blank" ? `${titleText}\n${tab.url}` : titleText}
                        className="flex min-w-0 flex-1 items-center gap-1.5 text-left disabled:cursor-default"
                      >
                        <Globe
                          size={12}
                          strokeWidth={1.8}
                          className={cn(
                            "shrink-0",
                            tab.active
                              ? isAgentControlling
                                ? "text-accent"
                                : isManualTakeover
                                  ? "text-amber"
                                  : "text-teal"
                              : "text-tx3",
                          )}
                        />
                        <span className="truncate font-medium">{titleText}</span>
                      </button>
                      {canClose && (
                        <button
                          type="button"
                          aria-label={tr("关闭标签页")}
                          title={tr("关闭标签页")}
                          disabled={navBusy}
                          onClick={(ev) => {
                            ev.stopPropagation();
                            void runBrowserNav(
                              "/api/browser/tabs/close",
                              { tab_id: tab.tab_id },
                              tr("关闭标签页失败"),
                              { focusCanvas: true },
                            );
                          }}
                          className={cn(
                            "grid size-5 shrink-0 place-items-center rounded text-tx3 transition-opacity hover:bg-danger/15 hover:text-danger pointer-coarse:opacity-80",
                            tab.active ? "opacity-75 hover:opacity-100" : "opacity-0 group-hover:opacity-100",
                          )}
                        >
                          <X size={10} strokeWidth={2.2} />
                        </button>
                      )}
                    </div>
                  );
                })}
                <button
                  type="button"
                  aria-label={tr("新建标签页")}
                  title={
                    isAgentControlling
                      ? tr("Agent 控制中，点击「接管」后可新建标签页")
                      : tr("新建标签页")
                  }
                  disabled={navBusy || isAgentControlling}
                  onClick={() => {
                    const targetSid = activeKey;
                    void runBrowserNav("/api/browser/tabs/new", {}, tr("新建标签页失败")).then((ok) => {
                      if (ok && activeKeyRef.current === targetSid && !isAgentControllingRef.current) {
                        window.requestAnimationFrame(() => addressInputRef.current?.focus());
                      }
                    });
                  }}
                  className="grid size-6 max-sm:size-7 shrink-0 place-items-center rounded-md text-tx3 transition-colors hover:bg-accent/10 hover:text-tx disabled:pointer-events-none disabled:opacity-35"
                >
                  <Plus size={13} strokeWidth={2} />
                </button>
              </div>
            ) : (
              <div className="flex min-w-0 flex-1 items-center gap-1.5 px-1 text-tx2">
                <Globe size={13} strokeWidth={1.8} className={online ? "text-teal" : "text-tx3"} />
                <span className="truncate text-[11.5px] font-medium">{tr("内置浏览器")}</span>
              </div>
            )}

            {/* Right status badge & window controls */}
            <div className="flex shrink-0 items-center gap-1">
              {ready && (
                <span
                  data-browser-mode-badge
                  aria-label={modeLabel}
                  title={`${online ? tr("沙盒在线") : tr("沙盒未就绪")} · ${vncStateTitle} · ${modeLabel}`}
                  className={cn(
                    "inline-flex h-[22px] items-center gap-1.5 rounded-full border px-2 text-[10px] font-medium whitespace-nowrap",
                    isAgentControlling
                      ? "border-accent/40 bg-accent/14 text-accent"
                      : isManualTakeover
                        ? "border-amber/45 bg-amber/15 text-amber"
                        : "border-line bg-panel text-tx2",
                  )}
                >
                  <span
                    className={cn(
                      "h-1.5 w-1.5 shrink-0 rounded-full",
                      isAgentControlling
                        ? "animate-[breath_1.3s_ease-in-out_infinite] bg-accent"
                        : isManualTakeover
                          ? "bg-amber"
                          : vncState === "connected"
                            ? "bg-teal"
                            : vncState === "connecting"
                              ? "animate-[breath_1.4s_ease-in-out_infinite] bg-amber"
                              : "bg-danger",
                    )}
                  />
                  <span className="max-[440px]:hidden">{modeLabel}</span>
                </span>
              )}
              {document.fullscreenEnabled && (
                <button
                  type="button"
                  className={iconBtnClass}
                  aria-label={screenLabel}
                  title={screenLabel}
                  onClick={toggleFullscreen}
                >
                  {fullscreen ? <Minimize size={13} strokeWidth={1.8} /> : <Maximize size={13} strokeWidth={1.8} />}
                </button>
              )}
              <button
                type="button"
                aria-label={tr("关闭内置浏览器")}
                title={tr("关闭（Esc）")}
                onClick={() => setOpen(false)}
                className={iconBtnClass}
              >
                <X size={14} strokeWidth={1.9} />
              </button>
            </div>
          </div>

          {/* Row 2: Unified Browser Navigation, Address Bar & Primary Controls */}
          {ready && (
            <div className="flex min-h-[38px] items-center gap-1.5 px-2 py-1">
              {/* Back / Forward / Reload */}
              <div className="flex shrink-0 items-center gap-0.5">
                <button
                  type="button"
                  className={iconBtnClass}
                  aria-label={tr("后退")}
                  title={isAgentControlling ? tr("Agent 控制中，点击「接管」后可操作") : tr("后退")}
                  disabled={navBusy || isAgentControlling}
                  onClick={() =>
                    void runBrowserNav("/api/browser/back", {}, tr("后退失败"), { focusCanvas: true })
                  }
                >
                  <ArrowLeft size={14} strokeWidth={1.8} />
                </button>
                <button
                  type="button"
                  className={iconBtnClass}
                  aria-label={tr("前进")}
                  title={isAgentControlling ? tr("Agent 控制中，点击「接管」后可操作") : tr("前进")}
                  disabled={navBusy || isAgentControlling}
                  onClick={() =>
                    void runBrowserNav("/api/browser/forward", {}, tr("前进失败"), { focusCanvas: true })
                  }
                >
                  <ArrowRight size={14} strokeWidth={1.8} />
                </button>
                <button
                  type="button"
                  className={iconBtnClass}
                  aria-label={tr("刷新页面")}
                  title={isAgentControlling ? tr("Agent 控制中，点击「接管」后可操作") : tr("刷新页面")}
                  disabled={navBusy || isAgentControlling}
                  onClick={() =>
                    void runBrowserNav("/api/browser/reload", {}, tr("刷新页面失败"), { focusCanvas: true })
                  }
                >
                  <RotateCw size={13} strokeWidth={1.8} className={navBusy ? "animate-spin" : undefined} />
                </button>
              </div>

              {/* Editable URL Address Bar */}
              <form
                onSubmit={handleNavigateSubmit}
                className={cn(
                  "flex h-[28px] max-sm:h-[32px] min-w-[120px] flex-1 items-center gap-1.5 rounded-lg border px-2.5 transition-colors",
                  isAgentControlling
                    ? "border-accent/30 bg-bg/65"
                    : "border-line-strong bg-bg/90 focus-within:border-accent/65 focus-within:ring-2 focus-within:ring-accent/15",
                )}
              >
                {isHttps ? (
                  <Lock size={11} strokeWidth={2} className="shrink-0 text-teal/85" aria-hidden="true" />
                ) : (
                  <Globe size={11} strokeWidth={1.8} className="shrink-0 text-tx3" aria-hidden="true" />
                )}
                <input
                  ref={addressInputRef}
                  type="text"
                  value={addressFocused ? addressDraft : displayAddress}
                  readOnly={isAgentControlling}
                  aria-label={tr("浏览器地址栏")}
                  placeholder={tr("输入网址并按回车访问…")}
                  title={
                    isAgentControlling
                      ? tr("Agent 控制中，点击「接管」后可输入网址")
                      : displayAddress || tr("输入网址并按回车访问…")
                  }
                  onFocus={(ev) => {
                    if (isAgentControlling) return;
                    setAddressFocused(true);
                    setAddressDraft(displayAddress);
                    const input = ev.currentTarget;
                    if (focusSelectRafRef.current !== null) {
                      window.cancelAnimationFrame(focusSelectRafRef.current);
                    }
                    focusSelectRafRef.current = window.requestAnimationFrame(() => {
                      focusSelectRafRef.current = null;
                      if (document.activeElement === input) input.select();
                    });
                  }}
                  onBlur={() => {
                    if (focusSelectRafRef.current !== null) {
                      window.cancelAnimationFrame(focusSelectRafRef.current);
                      focusSelectRafRef.current = null;
                    }
                    setAddressFocused(false);
                  }}
                  onChange={(ev) => setAddressDraft(ev.target.value)}
                  onKeyDown={(ev) => {
                    if (ev.key === "Escape") {
                      if (ev.nativeEvent.isComposing || ev.keyCode === 229) return;
                      ev.preventDefault();
                      ev.stopPropagation();
                      if (focusSelectRafRef.current !== null) {
                        window.cancelAnimationFrame(focusSelectRafRef.current);
                        focusSelectRafRef.current = null;
                      }
                      const input = ev.currentTarget;
                      setAddressDraft(displayAddress);
                      setAddressFocused(false);
                      input.blur();
                      stageRef.current?.focus({ preventScroll: true });
                      window.setTimeout(() => {
                        if (document.activeElement === input) {
                          input.blur();
                          stageRef.current?.focus({ preventScroll: true });
                        }
                      }, 0);
                    }
                  }}
                  className="min-w-0 flex-1 bg-transparent font-mono text-[11px] text-tx outline-none placeholder:font-sans placeholder:text-tx3 read-only:cursor-default"
                />
              </form>

              {/* Right Controls: Takeover / Hand-Back (hidden <=480px where HUD/banner renders it), Clipboard, Overflow Menu */}
              <div className="flex shrink-0 items-center gap-1">
                {isAgentControlling && (
                  <button
                    type="button"
                    data-takeover-btn
                    disabled={takeoverBusy}
                    onClick={handleRequestTakeover}
                    title={tr("暂停 Agent 并接管鼠标键盘控制权")}
                    className="hidden h-[28px] shrink-0 items-center gap-1 rounded-lg border border-accent/45 bg-accent/16 px-2.5 text-[11px] font-semibold text-accent transition-colors hover:bg-accent/25 disabled:opacity-55 min-[481px]:inline-flex"
                  >
                    <Hand size={12} strokeWidth={2} aria-hidden="true" />
                    <span>{takeoverBusy ? tr("暂停中…") : tr("接管")}</span>
                  </button>
                )}
                {isManualTakeover && (
                  <button
                    type="button"
                    data-handback-btn
                    disabled={resuming}
                    onClick={handleHandBack}
                    title={tr("交回控制权给 Agent 继续执行")}
                    className="hidden h-[28px] shrink-0 items-center gap-1 rounded-lg bg-amber px-2.5 text-[11px] font-semibold text-[color:var(--amber-fg)] transition-[filter] hover:brightness-105 disabled:opacity-55 min-[481px]:inline-flex"
                  >
                    <Check size={12} strokeWidth={2.2} aria-hidden="true" />
                    <span>{resuming ? tr("正在恢复…") : tr("交回给 Agent")}</span>
                  </button>
                )}

                {/* Toolbar-integrated Clipboard toggle */}
                <button
                  type="button"
                  aria-label={tr("剪贴板同步")}
                  aria-pressed={clipboardOpen}
                  disabled={vncState !== "connected"}
                  title={vncState !== "connected" ? tr("内置浏览器连接中") : tr("剪贴板同步")}
                  onClick={() => {
                    if (menuOpen) setMenuOpen(false);
                    setClipboardToggleSeq((n) => n + 1);
                  }}
                  className={cn(
                    iconBtnClass,
                    clipboardOpen && "bg-accent/15 text-accent ring-1 ring-inset ring-accent/35",
                  )}
                >
                  <Clipboard size={13.5} strokeWidth={1.8} />
                </button>

                {/* Overflow menu for secondary settings */}
                <div ref={menuRef} className="relative">
                  <button
                    ref={menuTriggerRef}
                    type="button"
                    aria-label={tr("更多浏览器设置")}
                    aria-expanded={menuOpen}
                    aria-haspopup="menu"
                    title={tr("更多浏览器设置")}
                    onClick={() => {
                      setMenuOpen((prev) => {
                        const next = !prev;
                        if (next && clipboardOpen) {
                          setClipboardToggleSeq((n) => n + 1);
                        }
                        return next;
                      });
                    }}
                    className={cn(iconBtnClass, menuOpen && "bg-accent/12 text-tx")}
                  >
                    <MoreHorizontal size={15} strokeWidth={1.9} />
                  </button>

                  {menuOpen && (
                    <div
                      ref={menuPanelRef}
                      role="menu"
                      data-browser-overflow-menu
                      className="absolute right-0 top-[calc(100%+6px)] z-40 max-h-[min(70dvh,calc(100dvh-110px))] w-[236px] overflow-y-auto rounded-xl border border-line-strong bg-[var(--jh-popover)] p-2 shadow-[var(--shadow-overlay)]"
                    >
                      <div className="px-1.5 py-1" role="group" aria-label={tr("画面清晰度")}>
                        <div className="mb-1.5 text-[10px] font-medium text-tx3">{tr("画面清晰度")}</div>
                        <div className="grid grid-cols-3 gap-1 rounded-lg bg-panel2 p-0.5">
                          {(
                            [
                              ["smooth", tr("流畅")],
                              ["balanced", tr("均衡")],
                              ["hd", tr("高清")],
                            ] as const
                          ).map(([val, label]) => (
                            <button
                              key={val}
                              type="button"
                              role="menuitemradio"
                              aria-checked={quality === val}
                              data-vnc-quality-option={val}
                              onClick={() => selectQuality(val)}
                              className={cn(
                                "h-6 rounded-md text-[10.5px] font-medium transition-colors",
                                quality === val
                                  ? "bg-accent/20 text-accent shadow-xs"
                                  : "text-tx2 hover:text-tx",
                              )}
                            >
                              {label}
                            </button>
                          ))}
                        </div>
                      </div>

                      <div className="px-1.5 py-1" role="group" aria-label={tr("画面缩放")}>
                        <div className="mb-1.5 text-[10px] font-medium text-tx3">{tr("画面缩放")}</div>
                        <div className="grid grid-cols-3 gap-1 rounded-lg bg-panel2 p-0.5">
                          {(
                            [
                              ["fit", tr("适应")],
                              ["native", "1:1"],
                              ["fill", tr("铺满")],
                            ] as const
                          ).map(([val, label]) => (
                            <button
                              key={val}
                              type="button"
                              role="menuitemradio"
                              aria-checked={scaleMode === val}
                              data-vnc-scale-option={val}
                              onClick={() => selectScaleMode(val)}
                              className={cn(
                                "h-6 rounded-md text-[10.5px] font-medium transition-colors",
                                scaleMode === val
                                  ? "bg-accent/20 text-accent shadow-xs"
                                  : "text-tx2 hover:text-tx",
                              )}
                            >
                              {label}
                            </button>
                          ))}
                        </div>
                      </div>

                      <div className="my-1.5 border-t border-line" />

                      <button
                        type="button"
                        role="menuitem"
                        onClick={() => {
                          setMenuOpen(false);
                          setSaveProfileOpen(true);
                        }}
                        className="flex w-full items-center gap-2 rounded-lg px-2 py-1.5 text-left text-[11.5px] text-tx2 transition-colors hover:bg-accent/10 hover:text-tx"
                      >
                        <BookmarkPlus size={13.5} strokeWidth={1.8} className="shrink-0" />
                        <span>{tr("保存当前登录态为环境档案")}</span>
                      </button>

                      <button
                        type="button"
                        role="menuitem"
                        onClick={() => {
                          setMenuOpen(false);
                          setReconnectSeq((n) => n + 1);
                        }}
                        className="flex w-full items-center gap-2 rounded-lg px-2 py-1.5 text-left text-[11.5px] text-tx2 transition-colors hover:bg-accent/10 hover:text-tx"
                      >
                        <RefreshCw
                          size={13.5}
                          strokeWidth={1.8}
                          className={cn("shrink-0", vncState === "connecting" && "animate-spin")}
                        />
                        <span>{tr("重新连接画面")}</span>
                      </button>

                      {fullscreen && (
                        <button
                          type="button"
                          role="menuitem"
                          onClick={() => {
                            setMenuOpen(false);
                            setControlsOpen(false);
                          }}
                          className="flex w-full items-center gap-2 rounded-lg px-2 py-1.5 text-left text-[11.5px] text-tx2 transition-colors hover:bg-accent/10 hover:text-tx"
                        >
                          <ChevronsUp size={13.5} strokeWidth={1.8} className="shrink-0" />
                          <span>{controlsLabel}</span>
                        </button>
                      )}

                      <div className="my-1.5 border-t border-line" />

                      <button
                        type="button"
                        role="menuitem"
                        disabled={closingBrowser}
                        onClick={() => void closeBrowserSession()}
                        className="flex w-full items-center gap-2 rounded-lg px-2 py-1.5 text-left text-[11.5px] text-danger transition-colors hover:bg-danger/12 disabled:opacity-45"
                      >
                        <PowerOff size={13.5} strokeWidth={1.8} className="shrink-0" />
                        <span>{tr("关闭浏览器并回收资源")}</span>
                      </button>
                    </div>
                  )}
                </div>
              </div>
            </div>
          )}
        </div>
      ) : (
        <button
          type="button"
          aria-label={controlsLabel}
          title={controlsLabel}
          aria-expanded={false}
          className="absolute left-1/2 top-[env(safe-area-inset-top)] z-30 grid h-5 w-11 -translate-x-1/2 place-items-center rounded-b-lg border border-t-0 border-line-strong bg-panel/90 text-tx2 shadow-sm hover:text-tx pointer-coarse:h-7"
          onClick={() => setControlsOpen(true)}
        >
          <ChevronsDown size={14} />
        </button>
      )}

      {/* Contextual HITL / Reference Banner */}
      {runId && runStatus === "waiting_for_human" && (
        <div
          role="status"
          data-stage-hitl-banner
          className={cn(
            "relative z-10 flex flex-wrap items-center justify-between gap-2 border-b border-amber/35 bg-amber/12 px-2.5 py-1.5 text-[11px]",
            mobile &&
              "pl-[calc(0.625rem+env(safe-area-inset-left))] pr-[calc(0.625rem+env(safe-area-inset-right))]",
          )}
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
              onClick={handleHandBack}
              className={cn(
                "inline-flex h-[26px] shrink-0 items-center gap-1 rounded-md bg-amber px-2.5 text-[11px] font-semibold text-[color:var(--amber-fg)] transition-[filter] hover:brightness-105 disabled:opacity-50",
                ready && "min-[481px]:hidden",
              )}
            >
              <Check size={12} strokeWidth={2.2} aria-hidden="true" />
              <span>{resuming ? tr("正在恢复…") : tr("交回给 Agent")}</span>
            </button>
          ) : (
            <button
              type="button"
              onClick={() => setOpen(false, { dismiss: false })}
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
          aria-label={tr("拖拽调整内置浏览器宽度（双击重置）")}
          title={tr("拖拽调整内置浏览器宽度（双击重置）")}
          onPointerDown={startResize}
          onKeyDown={handleResizeKeyDown}
          onDoubleClick={resetStageWidthRatio}
          className={cn(
            "group absolute inset-y-0 left-0 z-30 w-2 touch-none cursor-col-resize select-none",
            resizing && "bg-accent/25",
          )}
        >
          <span
            className={cn(
              "pointer-events-none absolute inset-y-0 left-0 w-[2px] transition-colors",
              resizing ? "bg-accent" : "bg-transparent group-hover:bg-accent/60 group-focus-visible:bg-accent",
            )}
          />
        </div>
      )}

      {/* Main Browser Viewport Canvas */}
      <div
        className={cn(
          "relative min-h-0 flex-1 overflow-hidden bg-[var(--jh-canvas)]",
          mobile &&
            "pb-[env(safe-area-inset-bottom)] pl-[env(safe-area-inset-left)] pr-[env(safe-area-inset-right)]",
          mobile && !showDockedHeader && "pt-[env(safe-area-inset-top)]",
        )}
      >
        <div className={cn("relative h-full w-full overflow-clip", resizing && "pointer-events-none select-none")}>
          {ready ? (
            <>
              <LiveDesktop
                key={activeKey}
                sessionId={activeKey}
                scaleMode={scaleMode}
                quality={quality}
                embedded={true}
                viewOnly={isAgentControlling}
                reconnectSeq={reconnectSeq}
                clipboardToggleSeq={clipboardToggleSeq}
                focusSeq={focusSeq}
                onStateChange={handleVncStateChange}
                onClipboardChange={setClipboardOpen}
              />

              {/* Antigravity Control Frame Highlight */}
              {(isAgentControlling || isManualTakeover) && (
                <div
                  aria-hidden="true"
                  data-browser-control-frame={isAgentControlling ? "agent" : "manual"}
                  className={cn(
                    "pointer-events-none absolute inset-0 z-10 transition-shadow duration-300",
                    isAgentControlling
                      ? "ring-2 ring-inset ring-accent/65 shadow-[inset_0_0_0_1px_var(--jh-brand-line)]"
                      : "ring-2 ring-inset ring-amber/65 shadow-[inset_0_0_0_1px_var(--jh-amber-line)]",
                  )}
                />
              )}

              {/* Antigravity Agent Control HUD Capsule */}
              {isAgentControlling && (
                <div
                  data-agent-browser-hud
                  className="pointer-events-auto absolute bottom-3 left-1/2 z-20 flex max-w-[calc(100%-24px)] -translate-x-1/2 items-center gap-2 rounded-full border border-accent/45 bg-[var(--jh-elevated)]/92 px-3 py-1.5 text-[11px] text-tx shadow-[var(--shadow-overlay)] backdrop-blur-md"
                >
                  <Sparkles size={12} strokeWidth={2} className="shrink-0 animate-pulse text-accent" aria-hidden="true" />
                  <span role="status" className="truncate font-medium" title={hudActionLabel}>
                    {hudActionLabel}
                  </span>
                  <span className="h-3 w-px shrink-0 bg-[var(--jh-line-strong)]" aria-hidden="true" />
                  <button
                    type="button"
                    disabled={takeoverBusy}
                    onClick={handleRequestTakeover}
                    className="inline-flex shrink-0 items-center gap-1 whitespace-nowrap rounded-full border border-transparent bg-[var(--jh-brand-soft)] px-2 py-0.5 text-[10.5px] font-semibold text-[var(--jh-brand)] transition-colors hover:border-[var(--jh-brand-line)] hover:bg-[var(--jh-brand-glow)] disabled:opacity-55"
                  >
                    <Hand size={11} strokeWidth={2} aria-hidden="true" />
                    <span>{takeoverBusy ? tr("暂停中…") : tr("接管")}</span>
                  </button>
                </div>
              )}
            </>
          ) : (
            <div className="absolute inset-0 flex overflow-auto bg-[repeating-linear-gradient(45deg,var(--jh-canvas)_0_10px,var(--jh-subtle)_10px_20px)] px-3 py-12">
              <div className="m-auto flex w-full max-w-[310px] flex-col items-center gap-2 rounded-xl border border-line-strong bg-[var(--jh-popover)] p-4 text-center">
                <div className="grid size-9 place-items-center rounded-xl border border-accent/30 bg-accent/12 text-accent">
                  <Globe size={18} strokeWidth={1.7} />
                </div>
                <b className="text-[13px]">{tr("内置浏览器未启动")}</b>
                <p className="text-[10.5px] leading-relaxed text-tx3">
                  {tr("启动后即可在此直接浏览页面、输入网址、切换标签页，或随时接管 Agent 操作。")}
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
                  className="mt-1 inline-flex h-[32px] items-center gap-1.5 rounded-lg bg-[image:var(--btn-primary-bg)] px-3.5 text-[11.5px] font-semibold text-[color:var(--btn-primary-fg)] hover:brightness-105 disabled:opacity-60"
                >
                  <Power size={13} strokeWidth={1.9} />
                  {starting ? tr("正在启动…") : tr("启动内置浏览器")}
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
