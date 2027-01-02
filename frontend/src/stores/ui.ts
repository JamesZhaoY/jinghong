import { create } from "zustand";
import { useAttachments } from "./attachments";
import { onRunRemoved } from "./runs";
import {
  DEFAULT_DARK_PRESET,
  DEFAULT_FONT_SCALE,
  DEFAULT_LIGHT_PRESET,
  clampFontScale,
  getThemePreset,
  isValidThemePreset,
  type ThemePresetId,
} from "@/styles/themes";

export type ViewName =
  | "home" | "chat" | "space" | "vault" | "docs" | "sources" | "review" | "mail" | "profiles" | "settings";

export type InspectorTab = "exec" | "plan" | "usage" | "evidence" | "diagnostics" | "network";

const THEME_KEY = "awb.theme";
const THEME_PRESET_KEY = "jh.theme_preset";
const THEME_PRESET_DARK_KEY = "jh.theme_preset.dark";
const THEME_PRESET_LIGHT_KEY = "jh.theme_preset.light";
const FONT_SCALE_KEY = "jh.font_scale";
const MOTION_KEY = "jh.motion";
const STAGE_RATIO_KEY = "jh.stage_ratio";
const STAGE_DOCK_MODE_KEY = "jh.stage_dock_mode";
const STAGE_DUAL_RATIO_KEY = "jh.stage_dual_ratio";
const RAIL_KEY = "jh.rail";

export type StageDockMode = "browser" | "dual";
export const DEFAULT_DUAL_SPLIT_RATIO = 56;
export const MIN_DUAL_SPLIT_RATIO = 30;
export const MAX_DUAL_SPLIT_RATIO = 76;

function readStageDockMode(): StageDockMode {
  try {
    if (typeof window === "undefined" || typeof window.localStorage === "undefined") return "browser";
    return window.localStorage.getItem(STAGE_DOCK_MODE_KEY) === "dual" ? "dual" : "browser";
  } catch {
    return "browser";
  }
}

function saveStageDockMode(mode: StageDockMode) {
  try {
    if (typeof window !== "undefined" && typeof window.localStorage !== "undefined") {
      window.localStorage.setItem(STAGE_DOCK_MODE_KEY, mode);
    }
  } catch {
    /* ignore */
  }
}

function readStageDualSplitRatio(): number {
  try {
    if (typeof window === "undefined" || typeof window.localStorage === "undefined") return DEFAULT_DUAL_SPLIT_RATIO;
    const raw = Number(window.localStorage.getItem(STAGE_DUAL_RATIO_KEY));
    if (Number.isFinite(raw) && raw >= MIN_DUAL_SPLIT_RATIO && raw <= MAX_DUAL_SPLIT_RATIO) return raw;
  } catch {
    /* ignore */
  }
  return DEFAULT_DUAL_SPLIT_RATIO;
}

function saveStageDualSplitRatio(ratio: number) {
  try {
    if (typeof window !== "undefined" && typeof window.localStorage !== "undefined") {
      window.localStorage.setItem(STAGE_DUAL_RATIO_KEY, ratio.toFixed(2));
    }
  } catch {
    /* ignore */
  }
}

function readRailOpen(): boolean {
  try {
    if (typeof window === "undefined" || typeof window.localStorage === "undefined") return true;
    return window.localStorage.getItem(RAIL_KEY) !== "0";
  } catch {
    return true;
  }
}

const VALID_VIEWS = new Set<ViewName>([
  "home",
  "chat",
  "space",
  "vault",
  "docs",
  "sources",
  "review",
  "mail",
  "profiles",
  "settings",
]);

export interface UrlUiState {
  view: ViewName;
  activeRunId: string;
  standalone: boolean;
}

export function readInitialUrlState(search?: string): UrlUiState {
  try {
    const rawSearch =
      search !== undefined
        ? search
        : typeof window !== "undefined" && typeof window.location !== "undefined"
          ? window.location.search
          : "";
    const params = new URLSearchParams(rawSearch);
    const rawView = (params.get("view") ?? "").trim().toLowerCase() as ViewName;
    const activeRunId = (params.get("run") ?? "").trim();
    const rawStandalone = (params.get("standalone") ?? "").trim().toLowerCase();
    const standalone = rawStandalone === "1" || rawStandalone === "true";
    const view: ViewName = VALID_VIEWS.has(rawView) ? rawView : "chat";
    return { view, activeRunId, standalone };
  } catch {
    return { view: "chat", activeRunId: "", standalone: false };
  }
}

export function buildSyncedUrl(currentHref: string, state: UrlUiState): string | null {
  try {
    const url = new URL(currentHref);
    if (url.protocol !== "http:" && url.protocol !== "https:") return null;
    if (state.view && state.view !== "chat") url.searchParams.set("view", state.view);
    else url.searchParams.delete("view");
    if (state.activeRunId) url.searchParams.set("run", state.activeRunId);
    else url.searchParams.delete("run");
    if (state.standalone) url.searchParams.set("standalone", "1");
    else url.searchParams.delete("standalone");
    return `${url.pathname}${url.search}${url.hash}`;
  } catch {
    return null;
  }
}

export const DEFAULT_STAGE_RATIO = 0.56;
export const MIN_STAGE_RATIO = 0.34;
export const MAX_STAGE_RATIO = 0.72;

export type MotionMode = "auto" | "reduced";

interface UiState {
  view: ViewName;
  standalone: boolean;
  setStandalone: (standalone: boolean) => void;
  theme: "dark" | "light";
  themePreset: ThemePresetId;
  fontScale: number;
  motion: MotionMode;
  sidebarOpen: boolean;
  railOpen: boolean;
  mobileSidebarOpen: boolean;
  mobileInspectorOpen: boolean;
  sidebarWidth: number;
  inspectorOpen: boolean;
  inspectorRunId: string;
  inspectorTabRequest: { tab: InspectorTab; runId?: string; seq: number } | null;
  focusedEvidence: { runId: string; evidenceId: string; seq: number } | null;
  evidenceQuoteRequest: { runId: string; evidenceId: string; seq: number } | null;
  stageOpen: boolean;
  stageDockMode: StageDockMode;
  stageDualSplitRatio: number;
  stageWidthRatio: number;
  stageRunId: string;
  stageBrowserId: string;
  stageRequestSeq: number;
  dismissedStageByRun: Record<string, true>;
  paletteOpen: boolean;
  banner: string | null;
  activeRunId: string;
  draftFolderId: string;
  draftRevision: number;
  pendingDraftText: string;
  panes: { id: string; runId: string; draftRevision?: number }[];
  findPane: string;
  setFindPane: (id: string) => void;
  focusedTool: { runId: string; callId: string; seq: number } | null;
  focusToolCall: (runId: string, callId: string) => void;
  clearFocusedTool: () => void;
  clearInspectorTabRequest: () => void;
  focusedDocId: string;
  archiveDraft: { site: string; title: string; body_md: string; source_run_id: string } | null;
  focusedSourceId: string;
  focusedProposalId: string;
  focusedSiteFilter: { view: "docs" | "vault" | "sources"; site: string; seq: number } | null;
  openSiteIn: (view: "docs" | "vault" | "sources", site: string) => void;
  clearFocusedSiteFilter: () => void;
  openReview: (proposalId: string) => void;
  clearFocusedProposal: () => void;
  focusedVault: { id: string; site?: string; query?: string } | null;
  openDocument: (docId: string) => void;
  openSource: (sourceId: string) => void;
  openVaultEntry: (entry: { id: string; site?: string; label?: string }) => void;
  clearFocusedDoc: () => void;
  clearFocusedSource: () => void;
  clearFocusedVault: () => void;
  settingsTab: "providers" | "llm_routing" | "proxies" | "runtimes" | "resources" | "notifications" | "watchdog" | "audit" | "account" | "skills" | "tokens";
  resourceAutoPreviewSeq: number;
  setView: (v: ViewName) => void;
  toggleTheme: () => void;
  setThemePreset: (preset: ThemePresetId) => void;
  resetThemePreset: () => void;
  setFontScale: (scale: number) => void;
  resetFontScale: () => void;
  setMotion: (m: MotionMode) => void;
  toggleSidebar: () => void;
  toggleSidebarAdaptive: () => void;
  toggleRail: () => void;
  setMobileSidebarOpen: (open: boolean) => void;
  setMobileInspectorOpen: (open: boolean) => void;
  setSidebarWidth: (px: number) => void;
  toggleInspector: () => void;
  toggleInspectorAdaptive: () => void;
  openInspectorTab: (tab: InspectorTab, runId?: string) => void;
  openEvidence: (runId: string, evidenceId: string) => void;
  clearFocusedEvidence: () => void;
  quoteEvidence: (runId: string, evidenceId: string) => void;
  consumeEvidenceQuote: (seq: number) => void;
  setStageOpen: (open: boolean, opts?: { dismiss?: boolean }) => void;
  setStageDockMode: (mode: StageDockMode) => void;
  toggleStageDualMode: () => void;
  setStageDualSplitRatio: (ratio: number, persist?: boolean) => void;
  setStageBrowserId: (browserId: string) => void;
  setStageWidthRatio: (ratio: number, persist?: boolean) => void;
  resetStageWidthRatio: () => void;
  openStage: (browserId?: string, runId?: string) => void;
  setPaletteOpen: (open: boolean) => void;
  setBanner: (text: string | null) => void;
  openRun: (runId: string, folderId?: string) => void;
  startNewRunWithDraft: (prompt: string) => void;
  consumePendingDraftText: () => string;
  addPane: (runId?: string) => void;
  closePane: (id: string) => void;
  setPaneRun: (id: string, runId: string) => void;
  setSettingsTab: (tab: UiState["settingsTab"]) => void;
  openResourcesCenter: (opts?: { autoPreview?: boolean }) => void;
  consumeResourceAutoPreview: (seq: number) => void;
}

function readTheme(): "dark" | "light" {
  try {
    if (typeof window === "undefined" || typeof window.localStorage === "undefined") return "dark";
    const t = window.localStorage.getItem(THEME_KEY);
    if (t === "light" || t === "dark") return t;
  } catch {
    /* ignore */
  }
  return "dark";
}

function readPresetForPolarity(polarity: "dark" | "light"): ThemePresetId {
  const fallback = polarity === "light" ? DEFAULT_LIGHT_PRESET : DEFAULT_DARK_PRESET;
  try {
    if (typeof window === "undefined" || typeof window.localStorage === "undefined") return fallback;
    const raw = window.localStorage.getItem(polarity === "light" ? THEME_PRESET_LIGHT_KEY : THEME_PRESET_DARK_KEY);
    if (isValidThemePreset(raw) && getThemePreset(raw).polarity === polarity) return raw;
  } catch {
    /* ignore */
  }
  return fallback;
}

function readThemePreset(theme: "dark" | "light"): ThemePresetId {
  try {
    if (typeof window !== "undefined" && typeof window.localStorage !== "undefined") {
      const raw = window.localStorage.getItem(THEME_PRESET_KEY);
      if (isValidThemePreset(raw) && getThemePreset(raw).polarity === theme) return raw;
    }
  } catch {
    /* ignore */
  }
  return readPresetForPolarity(theme);
}

function readFontScale(): number {
  try {
    if (typeof window === "undefined" || typeof window.localStorage === "undefined") return DEFAULT_FONT_SCALE;
    return clampFontScale(window.localStorage.getItem(FONT_SCALE_KEY));
  } catch {
    return DEFAULT_FONT_SCALE;
  }
}

function applyFontScale(scale: number): number {
  const clamped = clampFontScale(scale);
  if (typeof document !== "undefined") {
    document.documentElement.style.setProperty("--jh-font-scale", String(clamped));
  }
  try {
    if (typeof window !== "undefined" && typeof window.localStorage !== "undefined") {
      window.localStorage.setItem(FONT_SCALE_KEY, String(clamped));
    }
  } catch {
    /* ignore */
  }
  return clamped;
}

function readMotion(): MotionMode {
  try {
    if (typeof window === "undefined" || typeof window.localStorage === "undefined") return "auto";
    return window.localStorage.getItem(MOTION_KEY) === "reduced" ? "reduced" : "auto";
  } catch {
    return "auto";
  }
}

function applyTheme(theme: "dark" | "light", preset?: ThemePresetId): ThemePresetId {
  const resolvedPreset = preset ?? readPresetForPolarity(theme);
  if (typeof document !== "undefined") {
    document.documentElement.dataset.theme = theme;
    document.documentElement.dataset.preset = resolvedPreset;
  }
  try {
    if (typeof window !== "undefined" && typeof window.localStorage !== "undefined") {
      window.localStorage.setItem(THEME_KEY, theme);
      window.localStorage.setItem(THEME_PRESET_KEY, resolvedPreset);
      window.localStorage.setItem(
        theme === "light" ? THEME_PRESET_LIGHT_KEY : THEME_PRESET_DARK_KEY,
        resolvedPreset,
      );
    }
  } catch {
    /* ignore */
  }
  return resolvedPreset;
}

function applyMotion(mode: MotionMode) {
  if (typeof document !== "undefined") {
    document.documentElement.dataset.motion = mode === "reduced" ? "reduced" : "";
  }
  try {
    if (typeof window !== "undefined" && typeof window.localStorage !== "undefined") {
      window.localStorage.setItem(MOTION_KEY, mode);
    }
  } catch {
    /* ignore */
  }
}

function readStageRatio(): number {
  try {
    if (typeof window === "undefined" || typeof window.localStorage === "undefined") return DEFAULT_STAGE_RATIO;
    const raw = Number(window.localStorage.getItem(STAGE_RATIO_KEY));
    if (Number.isFinite(raw) && raw >= MIN_STAGE_RATIO && raw <= MAX_STAGE_RATIO) return raw;
  } catch {
    /* ignore */
  }
  return DEFAULT_STAGE_RATIO;
}

function saveStageRatio(ratio: number) {
  try {
    if (typeof window !== "undefined" && typeof window.localStorage !== "undefined") {
      window.localStorage.setItem(STAGE_RATIO_KEY, ratio.toFixed(4));
    }
  } catch {
    /* ignore */
  }
}

const initialTheme = readTheme();
const initialThemePreset = applyTheme(initialTheme, readThemePreset(initialTheme));
const initialFontScale = applyFontScale(readFontScale());
applyMotion(readMotion());

const initialUrlState = readInitialUrlState();

export const MAX_PANES = 6;
let nextPaneId = 0;
let nextRequestSeq = 0;
const requestSeq = () => ++nextRequestSeq;

export const useUi = create<UiState>((set, get) => ({
  view: initialUrlState.view,
  standalone: initialUrlState.standalone,
  setStandalone: (standalone) => set({ standalone }),
  theme: initialTheme,
  themePreset: initialThemePreset,
  fontScale: initialFontScale,
  motion: readMotion(),
  sidebarOpen: !initialUrlState.standalone,
  railOpen: readRailOpen(),
  mobileSidebarOpen: false,
  mobileInspectorOpen: false,
  sidebarWidth: 256,
  // Muse-style wide conversation canvas: right inspector stays collapsed by default and
  // slides open on demand when clicking any tool call, usage card, or topbar button.
  inspectorOpen: false,
  inspectorRunId: "",
  inspectorTabRequest: null,
  focusedEvidence: null,
  evidenceQuoteRequest: null,
  stageOpen: false,
  stageDockMode: readStageDockMode(),
  stageDualSplitRatio: readStageDualSplitRatio(),
  stageWidthRatio: readStageRatio(),
  stageRunId: "",
  stageBrowserId: "",
  stageRequestSeq: 0,
  dismissedStageByRun: {},
  paletteOpen: false,
  banner: null,
  activeRunId: initialUrlState.activeRunId,
  draftFolderId: "",
  draftRevision: 0,
  pendingDraftText: "",
  panes: [],
  findPane: "",
  setFindPane: (findPane) => set({ findPane }),
  focusedTool: null,
  focusToolCall: (runId, callId) => {
    if (!callId) return;
    const isCompact = typeof window !== "undefined" && window.matchMedia("(max-width: 1180px)").matches;
    set((state) => {
      const targetRunId = runId || state.activeRunId;
      const keepStageDual = !isCompact && state.stageOpen;
      if (keepStageDual) saveStageDockMode("dual");
      return {
        inspectorRunId: targetRunId,
        inspectorTabRequest: null,
        view: "chat",
        stageOpen: keepStageDual ? true : false,
        stageDockMode: keepStageDual ? "dual" : state.stageDockMode,
        stageRunId: keepStageDual ? targetRunId : "",
        stageBrowserId: keepStageDual ? state.stageBrowserId : "",
        inspectorOpen: isCompact ? state.inspectorOpen : true,
        mobileInspectorOpen: isCompact ? true : state.mobileInspectorOpen,
        focusedTool: { runId: targetRunId, callId, seq: requestSeq() },
      };
    });
  },
  clearFocusedTool: () => set({ focusedTool: null }),
  clearInspectorTabRequest: () => set({ inspectorTabRequest: null }),
  openEvidence: (runId, evidenceId) => {
    const rid = (runId || "").trim();
    const eid = (evidenceId || "").trim();
    if (!rid || !eid) return;
    const isCompact = typeof window !== "undefined" && window.matchMedia("(max-width: 1180px)").matches;
    set((state) => {
      const keepStageDual = !isCompact && state.stageOpen;
      if (keepStageDual) saveStageDockMode("dual");
      return {
        view: "chat",
        activeRunId: rid,
        inspectorRunId: rid,
        inspectorTabRequest: { tab: "evidence", runId: rid, seq: requestSeq() },
        focusedEvidence: { runId: rid, evidenceId: eid, seq: requestSeq() },
        focusedTool: null,
        mobileSidebarOpen: false,
        mobileInspectorOpen: isCompact ? true : state.mobileInspectorOpen,
        inspectorOpen: isCompact ? state.inspectorOpen : true,
        stageOpen: keepStageDual ? true : false,
        stageDockMode: keepStageDual ? "dual" : state.stageDockMode,
        stageRunId: keepStageDual ? rid : "",
        stageBrowserId: keepStageDual ? state.stageBrowserId : "",
        findPane: "",
      };
    });
  },
  clearFocusedEvidence: () => set({ focusedEvidence: null }),
  quoteEvidence: (runId, evidenceId) => {
    const rid = (runId || "").trim();
    const eid = (evidenceId || "").trim();
    if (!eid) return;
    set({
      evidenceQuoteRequest: {
        runId: rid,
        evidenceId: eid,
        seq: requestSeq(),
      },
    });
  },
  consumeEvidenceQuote: (seq) => {
    if (get().evidenceQuoteRequest?.seq !== seq) return;
    set({ evidenceQuoteRequest: null });
  },
  focusedDocId: "",
  archiveDraft: null,
  focusedSourceId: "",
  focusedProposalId: "",
  focusedSiteFilter: null,
  openSiteIn: (view, site) => {
    const clean = (site || "").trim();
    set((state) => ({
      view,
      focusedSiteFilter: clean ? { view, site: clean, seq: requestSeq() } : null,
      mobileSidebarOpen: false,
      mobileInspectorOpen: false,
      ...(state.mobileInspectorOpen && !state.inspectorOpen
        ? { inspectorRunId: "", inspectorTabRequest: null, focusedTool: null }
        : {}),
      stageOpen: false,
      stageRunId: "",
      stageBrowserId: "",
      findPane: "",
    }));
  },
  clearFocusedSiteFilter: () => set({ focusedSiteFilter: null }),
  openReview: (proposalId) =>
    set((state) => ({
      view: "review",
      focusedProposalId: (proposalId || "").trim(),
      mobileSidebarOpen: false,
      mobileInspectorOpen: false,
      stageOpen: false,
      stageRunId: "",
      stageBrowserId: "",
      findPane: "",
      ...(state.mobileInspectorOpen && !state.inspectorOpen
        ? { inspectorRunId: "", inspectorTabRequest: null, focusedTool: null }
        : {}),
    })),
  clearFocusedProposal: () => set({ focusedProposalId: "" }),
  focusedVault: null,
  openDocument: (docId) => {
    const id = (docId || "").trim();
    set((state) => ({
      view: "docs",
      focusedDocId: id,
      mobileSidebarOpen: false,
      mobileInspectorOpen: false,
      ...(state.mobileInspectorOpen && !state.inspectorOpen
        ? { inspectorRunId: "", inspectorTabRequest: null, focusedTool: null }
        : {}),
      stageOpen: false,
      stageRunId: "",
      stageBrowserId: "",
      findPane: "",
    }));
  },
  openSource: (sourceId) => {
    const id = (sourceId || "").trim();
    set((state) => ({
      view: "sources",
      focusedSourceId: id,
      mobileSidebarOpen: false,
      mobileInspectorOpen: false,
      ...(state.mobileInspectorOpen && !state.inspectorOpen
        ? { inspectorRunId: "", inspectorTabRequest: null, focusedTool: null }
        : {}),
      stageOpen: false,
      stageRunId: "",
      stageBrowserId: "",
      findPane: "",
    }));
  },
  openVaultEntry: (entry) => {
    const id = (entry?.id || "").trim();
    set((state) => ({
      view: "vault",
      focusedVault: id
        ? { id, site: (entry.site || "").trim() || undefined, query: (entry.label || "").trim() || undefined }
        : null,
      mobileSidebarOpen: false,
      mobileInspectorOpen: false,
      ...(state.mobileInspectorOpen && !state.inspectorOpen
        ? { inspectorRunId: "", inspectorTabRequest: null, focusedTool: null }
        : {}),
      stageOpen: false,
      stageRunId: "",
      stageBrowserId: "",
      findPane: "",
    }));
  },
  clearFocusedDoc: () => set({ focusedDocId: "" }),
  clearFocusedSource: () => set({ focusedSourceId: "" }),
  clearFocusedVault: () => set({ focusedVault: null }),
  settingsTab: "providers",
  resourceAutoPreviewSeq: 0,
  setView: (view) =>
    set((state) => ({
      view,
      mobileSidebarOpen: false,
      mobileInspectorOpen: false,
      ...(state.mobileInspectorOpen && !state.inspectorOpen
        ? { inspectorRunId: "", inspectorTabRequest: null, focusedTool: null }
        : {}),
      stageOpen: false,
      stageRunId: "",
      stageBrowserId: "",
      findPane: "",
    })),
  toggleTheme: () => {
    const theme = get().theme === "dark" ? "light" : "dark";
    const themePreset = applyTheme(theme);
    set({ theme, themePreset });
  },
  setThemePreset: (presetId) => {
    const preset = getThemePreset(presetId);
    const applied = applyTheme(preset.polarity, preset.id);
    set({ theme: preset.polarity, themePreset: applied });
  },
  resetThemePreset: () => {
    const theme = get().theme;
    const defId = theme === "light" ? DEFAULT_LIGHT_PRESET : DEFAULT_DARK_PRESET;
    const applied = applyTheme(theme, defId);
    set({ theme, themePreset: applied });
  },
  setFontScale: (scale) => {
    const applied = applyFontScale(scale);
    set({ fontScale: applied });
  },
  resetFontScale: () => {
    const applied = applyFontScale(DEFAULT_FONT_SCALE);
    set({ fontScale: applied });
  },
  setMotion: (motion) => {
    applyMotion(motion);
    set({ motion });
  },
  toggleSidebar: () => set((s) => ({ sidebarOpen: !s.sidebarOpen, mobileSidebarOpen: false })),
  toggleSidebarAdaptive: () => {
    const isNarrow = typeof window !== "undefined" && window.matchMedia("(max-width: 980px)").matches;
    const isWide = typeof window !== "undefined" && window.matchMedia("(min-width: 1440px)").matches;
    set((s) => {
      if (s.view !== "chat") return s;
      const useOverlay = isNarrow || (!isWide && s.stageOpen);
      if (useOverlay) {
        return { mobileSidebarOpen: !s.mobileSidebarOpen };
      }
      return { sidebarOpen: !s.sidebarOpen, mobileSidebarOpen: false };
    });
  },
  toggleRail: () =>
    set((s) => {
      const railOpen = !s.railOpen;
      try {
        window.localStorage.setItem(RAIL_KEY, railOpen ? "1" : "0");
      } catch {
        /* ignore */
      }
      return { railOpen };
    }),
  setMobileSidebarOpen: (mobileSidebarOpen) => set({ mobileSidebarOpen }),
  setMobileInspectorOpen: (mobileInspectorOpen) =>
    set((state) => ({
      mobileInspectorOpen,
      ...(!mobileInspectorOpen && state.mobileInspectorOpen && !state.inspectorOpen
        ? { inspectorRunId: "", inspectorTabRequest: null, focusedTool: null }
        : {}),
    })),
  setSidebarWidth: (px) => set({ sidebarWidth: Math.min(420, Math.max(208, px)) }),
  toggleInspector: () =>
    set((s) => ({
      inspectorOpen: !s.inspectorOpen,
      ...(s.inspectorOpen
        ? { inspectorRunId: "", inspectorTabRequest: null, focusedTool: null, focusedEvidence: null }
        : {}),
    })),
  toggleInspectorAdaptive: () => {
    const isCompact = typeof window !== "undefined" && window.matchMedia("(max-width: 1180px)").matches;
    set((s) => {
      if (s.view !== "chat") {
        return {
          view: "chat",
          mobileSidebarOpen: false,
          findPane: "",
          ...(isCompact
            ? { mobileInspectorOpen: true, stageOpen: false, stageRunId: "", stageBrowserId: "" }
            : { inspectorOpen: true }),
        };
      }
      if (isCompact) {
        const nextOpen = !s.mobileInspectorOpen;
        return {
          mobileInspectorOpen: nextOpen,
          ...(nextOpen
            ? { stageOpen: false, stageRunId: "", stageBrowserId: "" }
            : { inspectorRunId: "", inspectorTabRequest: null, focusedTool: null, focusedEvidence: null }),
        };
      }
      // When StageDrawer is open on desktop (> 1180px), toggle docked Inspector in dual mode
      // WITHOUT closing StageDrawer or dropping the active VNC connection!
      if (s.stageOpen) {
        const nextDock: StageDockMode = s.stageDockMode === "dual" ? "browser" : "dual";
        saveStageDockMode(nextDock);
        const boundRun = s.stageRunId || s.activeRunId;
        return {
          stageDockMode: nextDock,
          inspectorOpen: nextDock === "dual",
          inspectorRunId: nextDock === "dual" ? boundRun : "",
          ...(nextDock === "browser"
            ? { inspectorTabRequest: null, focusedTool: null, focusedEvidence: null }
            : {}),
        };
      }
      const nextOpen = !s.inspectorOpen;
      return {
        inspectorOpen: nextOpen,
        ...(!nextOpen
          ? { inspectorRunId: "", inspectorTabRequest: null, focusedTool: null, focusedEvidence: null }
          : {}),
      };
    });
  },
  openInspectorTab: (tab, runId) => {
    const isCompact = typeof window !== "undefined" && window.matchMedia("(max-width: 1180px)").matches;
    set((state) => {
      const targetRunId = runId || state.activeRunId;
      const keepStageDual = !isCompact && state.stageOpen;
      if (keepStageDual) saveStageDockMode("dual");
      return {
        inspectorRunId: targetRunId,
        inspectorTabRequest: { tab, runId: targetRunId, seq: requestSeq() },
        focusedTool: null,
        view: "chat",
        stageOpen: keepStageDual ? true : false,
        stageDockMode: keepStageDual ? "dual" : state.stageDockMode,
        stageRunId: keepStageDual ? targetRunId : "",
        stageBrowserId: keepStageDual ? state.stageBrowserId : "",
        inspectorOpen: isCompact ? state.inspectorOpen : true,
        mobileInspectorOpen: isCompact ? true : state.mobileInspectorOpen,
      };
    });
  },
  setStageOpen: (stageOpen, opts) =>
    set((state) => {
      const targetRunId = (state.stageRunId || state.activeRunId || "").trim();
      let dismissedStageByRun = state.dismissedStageByRun;
      if (!stageOpen && state.stageOpen && opts?.dismiss !== false && targetRunId) {
        dismissedStageByRun = { ...dismissedStageByRun, [targetRunId]: true };
      } else if (stageOpen && targetRunId && dismissedStageByRun[targetRunId]) {
        const next = { ...dismissedStageByRun };
        delete next[targetRunId];
        dismissedStageByRun = next;
      }
      return {
        stageOpen,
        stageBrowserId: "",
        stageRunId: "",
        dismissedStageByRun,
        ...(stageOpen ? { view: "chat" as const } : {}),
        ...(stageOpen && state.stageDockMode === "dual" ? { inspectorRunId: targetRunId } : {}),
        mobileInspectorOpen: false,
        ...(state.mobileInspectorOpen && !state.inspectorOpen
          ? { inspectorRunId: "", inspectorTabRequest: null, focusedTool: null }
          : {}),
        mobileSidebarOpen: false,
        findPane: "",
      };
    }),
  setStageDockMode: (mode) => {
    saveStageDockMode(mode);
    const isCompact = typeof window !== "undefined" && window.matchMedia("(max-width: 1180px)").matches;
    set((state) => {
      const boundRun = (state.stageRunId || state.activeRunId || "").trim();
      return {
        stageDockMode: mode,
        ...(mode === "dual" && !isCompact
          ? {
              view: "chat" as const,
              stageOpen: true,
              inspectorOpen: true,
              inspectorRunId: boundRun,
              mobileInspectorOpen: false,
            }
          : {}),
      };
    });
  },
  toggleStageDualMode: () => {
    const isCompact = typeof window !== "undefined" && window.matchMedia("(max-width: 1180px)").matches;
    if (isCompact) return;
    set((state) => {
      const isDualActive = state.view === "chat" && state.stageOpen && state.stageDockMode === "dual";
      const nextMode: StageDockMode = isDualActive ? "browser" : "dual";
      saveStageDockMode(nextMode);
      const boundRun = (state.stageRunId || state.activeRunId || "").trim();
      return {
        view: "chat",
        stageOpen: true,
        stageDockMode: nextMode,
        inspectorOpen: nextMode === "dual",
        inspectorRunId: nextMode === "dual" ? boundRun : "",
        ...(nextMode === "browser"
          ? { inspectorTabRequest: null, focusedTool: null, focusedEvidence: null }
          : {}),
        mobileInspectorOpen: false,
        mobileSidebarOpen: false,
        findPane: "",
      };
    });
  },
  setStageDualSplitRatio: (ratio, persist = true) => {
    if (!Number.isFinite(ratio)) return;
    const clamped = Math.min(MAX_DUAL_SPLIT_RATIO, Math.max(MIN_DUAL_SPLIT_RATIO, ratio));
    if (persist) saveStageDualSplitRatio(clamped);
    set({ stageDualSplitRatio: clamped });
  },
  setStageBrowserId: (browserId) => set({ stageBrowserId: (browserId || "").trim() }),
  setStageWidthRatio: (ratio, persist = true) => {
    if (!Number.isFinite(ratio)) return;
    const clamped = Math.min(MAX_STAGE_RATIO, Math.max(MIN_STAGE_RATIO, ratio));
    if (persist) saveStageRatio(clamped);
    set({ stageWidthRatio: clamped });
  },
  resetStageWidthRatio: () => {
    saveStageRatio(DEFAULT_STAGE_RATIO);
    set({ stageWidthRatio: DEFAULT_STAGE_RATIO });
  },
  openStage: (browserId = "", runId = "") => set((state) => {
    const cleanRun = (runId || "").trim();
    const effectiveRun = cleanRun || state.activeRunId;
    let dismissedStageByRun = state.dismissedStageByRun;
    if (effectiveRun && dismissedStageByRun[effectiveRun]) {
      const next = { ...dismissedStageByRun };
      delete next[effectiveRun];
      dismissedStageByRun = next;
    }
    return {
      stageOpen: true,
      stageRunId: cleanRun,
      stageBrowserId: (browserId || "").trim(),
      stageRequestSeq: state.stageRequestSeq + 1,
      dismissedStageByRun,
      view: "chat",
      ...(state.stageDockMode === "dual" ? { inspectorRunId: effectiveRun } : {}),
      mobileInspectorOpen: false,
      ...(state.mobileInspectorOpen && !state.inspectorOpen
        ? { inspectorRunId: "", inspectorTabRequest: null, focusedTool: null }
        : {}),
      mobileSidebarOpen: false,
      findPane: "",
    };
  }),
  setPaletteOpen: (paletteOpen) => set({ paletteOpen }),
  setBanner: (banner) => set({ banner }),
  openRun: (activeRunId, folderId = "") => {
    if (!activeRunId) useAttachments.getState().clearPrefix("draft:main:");
    set((state) => ({
      activeRunId,
      inspectorRunId: "",
      inspectorTabRequest: null,
      focusedEvidence: null,
      evidenceQuoteRequest: null,
      focusedTool: null,
      stageRunId: "",
      stageBrowserId: "",
      draftFolderId: activeRunId ? "" : folderId,
      draftRevision: state.draftRevision + 1,
      pendingDraftText: "",
      view: "chat",
      findPane: "",
      mobileSidebarOpen: false,
      mobileInspectorOpen: false,
    }));
  },
  startNewRunWithDraft: (prompt) => {
    useAttachments.getState().clearPrefix("draft:main:");
    set((state) => ({
      activeRunId: "",
      inspectorRunId: "",
      inspectorTabRequest: null,
      focusedEvidence: null,
      evidenceQuoteRequest: null,
      focusedTool: null,
      stageOpen: false,
      stageRunId: "",
      stageBrowserId: "",
      draftFolderId: "",
      draftRevision: state.draftRevision + 1,
      pendingDraftText: (prompt || "").trim(),
      view: "chat",
      findPane: "",
      mobileSidebarOpen: false,
      mobileInspectorOpen: false,
    }));
  },
  consumePendingDraftText: () => {
    const text = get().pendingDraftText;
    if (text) set({ pendingDraftText: "" });
    return text;
  },
  addPane: (runId = "") =>
    set((state) => state.panes.length + 1 >= MAX_PANES ? state : {
      panes: [...state.panes, { id: `pane-${++nextPaneId}`, runId, draftRevision: 1 }],
    }),
  closePane: (id) => {
    useAttachments.getState().clearPrefix(`draft:${id}:`);
    set((state) => {
      const closing = state.panes.find((pane) => pane.id === id);
      const nextPanes = state.panes.filter((pane) => pane.id !== id);
      const removedRunId = closing?.runId ?? "";
      const stillVisible =
        !removedRunId ||
        state.activeRunId === removedRunId ||
        nextPanes.some((pane) => pane.runId === removedRunId);
      const clearInspector =
        !stillVisible &&
        (state.inspectorRunId === removedRunId ||
          state.inspectorTabRequest?.runId === removedRunId ||
          state.focusedTool?.runId === removedRunId);
      const clearStage = !stillVisible && state.stageRunId === removedRunId;
      return {
        panes: nextPanes,
        findPane: state.findPane === id ? "" : state.findPane,
        ...(clearInspector
          ? {
              inspectorRunId: "",
              inspectorTabRequest: null,
              focusedTool: null,
              focusedEvidence: null,
              evidenceQuoteRequest: null,
            }
          : {}),
        ...(clearStage
          ? {
              stageRunId: "",
              stageBrowserId: "",
              stageRequestSeq: state.stageOpen ? state.stageRequestSeq + 1 : state.stageRequestSeq,
            }
          : {}),
      };
    });
  },
  setPaneRun: (id, runId) => {
    useAttachments.getState().clearPrefix(`draft:${id}:`);
    set((state) => {
      const prevPane = state.panes.find((pane) => pane.id === id);
      const nextPanes = state.panes.map((pane) =>
        pane.id === id ? { id, runId, draftRevision: (pane.draftRevision ?? 1) + 1 } : pane
      );
      const removedRunId = prevPane?.runId && prevPane.runId !== runId ? prevPane.runId : "";
      const stillVisible =
        !removedRunId ||
        state.activeRunId === removedRunId ||
        nextPanes.some((pane) => pane.runId === removedRunId);
      const clearInspector =
        !stillVisible &&
        (state.inspectorRunId === removedRunId ||
          state.inspectorTabRequest?.runId === removedRunId ||
          state.focusedTool?.runId === removedRunId);
      const clearStage = !stillVisible && state.stageRunId === removedRunId;
      return {
        panes: nextPanes,
        ...(clearInspector
          ? {
              inspectorRunId: "",
              inspectorTabRequest: null,
              focusedTool: null,
              focusedEvidence: null,
              evidenceQuoteRequest: null,
            }
          : {}),
        ...(clearStage
          ? {
              stageRunId: "",
              stageBrowserId: "",
              stageRequestSeq: state.stageOpen ? state.stageRequestSeq + 1 : state.stageRequestSeq,
            }
          : {}),
      };
    });
  },
  setSettingsTab: (settingsTab) => set({ settingsTab }),
  openResourcesCenter: (opts) =>
    set((state) => ({
      view: "settings",
      settingsTab: "resources",
      mobileSidebarOpen: false,
      mobileInspectorOpen: false,
      stageOpen: false,
      stageRunId: "",
      stageBrowserId: "",
      findPane: "",
      ...(state.mobileInspectorOpen && !state.inspectorOpen
        ? { inspectorRunId: "", inspectorTabRequest: null, focusedTool: null }
        : {}),
      resourceAutoPreviewSeq: opts?.autoPreview ? requestSeq() : state.resourceAutoPreviewSeq,
    })),
  consumeResourceAutoPreview: (seq) => {
    if (get().resourceAutoPreviewSeq !== seq) return;
    set({ resourceAutoPreviewSeq: 0 });
  },
}));

if (typeof document !== "undefined") {
  document.documentElement.dataset.view = useUi.getState().view;
  useUi.subscribe((state, previous) => {
    if (state.view !== previous.view) document.documentElement.dataset.view = state.view;
  });
}

let applyingPopstate = false;

function syncUrlFromState(state: UrlUiState) {
  if (applyingPopstate) return;
  if (typeof window === "undefined" || typeof window.location === "undefined" || typeof window.history === "undefined") {
    return;
  }
  if (typeof window.history.replaceState !== "function") return;
  try {
    const nextRelative = buildSyncedUrl(window.location.href, state);
    if (!nextRelative) return;
    const currentRelative = `${window.location.pathname}${window.location.search}${window.location.hash}`;
    if (nextRelative !== currentRelative) {
      window.history.replaceState(window.history.state, "", nextRelative);
    }
  } catch {
    /* ignore restricted history environments */
  }
}

if (typeof window !== "undefined") {
  useUi.subscribe((state, previous) => {
    if (
      state.view !== previous.view ||
      state.activeRunId !== previous.activeRunId ||
      state.standalone !== previous.standalone
    ) {
      syncUrlFromState(state);
    }
  });
  window.addEventListener("popstate", () => {
    const next = readInitialUrlState(window.location.search);
    applyingPopstate = true;
    try {
      useUi.setState((cur) => ({
        view: next.view,
        activeRunId: next.activeRunId,
        standalone: next.standalone,
        sidebarOpen: next.standalone ? false : cur.sidebarOpen,
      }));
    } finally {
      applyingPopstate = false;
    }
  });
}

onRunRemoved((removedRunId) => {
  if (!removedRunId) return;
  useUi.setState((state) => {
    const nextPanes = state.panes.filter((p) => p.runId !== removedRunId);
    const activeRemoved = state.activeRunId === removedRunId;
    const inspectorRemoved = state.inspectorRunId === removedRunId;
    const stageRemoved = state.stageRunId === removedRunId;
    const hasDismissed = Boolean(state.dismissedStageByRun[removedRunId]);
    if (!activeRemoved && !inspectorRemoved && !stageRemoved && !hasDismissed && nextPanes.length === state.panes.length) {
      return state;
    }
    const nextDismissed = hasDismissed ? { ...state.dismissedStageByRun } : state.dismissedStageByRun;
    if (hasDismissed) delete nextDismissed[removedRunId];
    return {
      activeRunId: activeRemoved ? "" : state.activeRunId,
      panes: nextPanes,
      ...(hasDismissed ? { dismissedStageByRun: nextDismissed } : {}),
      ...(inspectorRemoved
        ? { inspectorRunId: "", inspectorTabRequest: null, focusedTool: null, focusedEvidence: null, evidenceQuoteRequest: null }
        : {}),
      ...(stageRemoved ? { stageRunId: "", stageBrowserId: "", stageOpen: false } : {}),
    };
  });
});
