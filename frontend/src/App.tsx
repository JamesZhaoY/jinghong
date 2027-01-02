import { tr } from "@/i18n";
import { bilingual, useLocale } from "@/i18n/locale";
import { Component, type ReactNode, Suspense, useCallback, useEffect, useRef } from "react";
import { AnimatePresence, MotionConfig, motion as Motion } from "motion/react";
import { lazyRetry } from "@/lib/lazyRetry";
import { useGlobalHotkeys, useMediaQuery } from "@/shell/useHotkeys";
import { usePendingProposals, useSystemStatus } from "@/shell/useSystemStatus";
import { Rail } from "@/shell/Rail";
import { Topbar } from "@/shell/Topbar";
import { Toast } from "@/components/Toast";
import { Button } from "@/components/ui/primitives";
import { TooltipProvider } from "@/components/ui/Tooltip";
import { toast } from "@/stores/toast";
import { useReviewUndoQueue } from "@/stores/reviewUndoQueue";
import { DEFAULT_DUAL_SPLIT_RATIO, type StageDockMode, type ViewName, useUi } from "@/stores/ui";
import { useUpdate } from "@/stores/update";

const ChatView = lazyRetry(() => import("@/chat/ChatView").then((m) => ({ default: m.ChatView })));
const SessionSidebar = lazyRetry(() => import("@/shell/SessionSidebar").then((m) => ({ default: m.SessionSidebar })));
const ReviewUndoTray = lazyRetry(() => import("@/review/ReviewUndoTray").then((m) => ({ default: m.ReviewUndoTray })));

function LazyReviewUndoTray() {
  const hasItems = useReviewUndoQueue(
    (s) => Object.keys(s.pending).length > 0 || Object.keys(s.inflight).length > 0
  );
  if (!hasItems) return null;
  return (
    <LazyErrorBoundary resetKey="review-undo" silent>
      <Suspense fallback={null}>
        <ReviewUndoTray />
      </Suspense>
    </LazyErrorBoundary>
  );
}

const HomeView = lazyRetry(() => import("@/home/HomeView").then((m) => ({ default: m.HomeView })));
const SpaceView = lazyRetry(() => import("@/space/SpaceView").then((m) => ({ default: m.SpaceView })));
const VaultView = lazyRetry(() => import("@/vault/VaultView").then((m) => ({ default: m.VaultView })));
const DocsView = lazyRetry(() => import("@/docs/DocsView").then((m) => ({ default: m.DocsView })));
const SourcesView = lazyRetry(() => import("@/sources/SourcesView").then((m) => ({ default: m.SourcesView })));
const ReviewView = lazyRetry(() => import("@/review/ReviewView").then((m) => ({ default: m.ReviewView })));
const MailView = lazyRetry(() => import("@/mail/MailView").then((m) => ({ default: m.MailView })));
const ProfilesView = lazyRetry(() => import("@/profiles/ProfilesView").then((m) => ({ default: m.ProfilesView })));
const SettingsView = lazyRetry(() => import("@/settings/SettingsView").then((m) => ({ default: m.SettingsView })));
const StageDrawer = lazyRetry(() => import("@/stage/StageDrawer").then((m) => ({ default: m.StageDrawer })));
const ChatInspector = lazyRetry(() => import("@/chat/ChatInspector").then((m) => ({ default: m.ChatInspector })));
const CommandPalette = lazyRetry(() => import("@/shell/CommandPalette").then((m) => ({ default: m.CommandPalette })));

export interface AppLayoutInput {
  width: number;
  view: ViewName;
  standalone: boolean;
  railOpen: boolean;
  sidebarOpen: boolean;
  sidebarWidth: number;
  inspectorOpen: boolean;
  stageOpen: boolean;
  stageDockMode: StageDockMode;
  stageWidthRatio: number;
}

export interface AppLayoutResult {
  narrow: boolean;
  compact: boolean;
  wide: boolean;
  showRail: boolean;
  railPx: number;
  showSidebar: boolean;
  sidebarPx: number;
  showDualDock: boolean;
  showStandaloneInspector: boolean;
  stageColumnWidth: string;
  maxStagePx: number;
}

export function computeAppLayout(input: AppLayoutInput): AppLayoutResult {
  const narrow = input.width <= 980;
  const compact = input.width <= 1180;
  const wide = input.width >= 1440;

  const showRail = !narrow && !input.standalone && input.railOpen;
  const railPx = showRail ? 54 : 0;
  // On wide desktops (>= 1440px) SessionSidebar can stay open alongside StageDrawer / DualDock.
  // On medium desktops (981–1439px) StageDrawer collapses SessionSidebar to preserve >= 400px chat width.
  const showSidebar = input.view === "chat" && input.sidebarOpen && !narrow && (!input.stageOpen || wide);
  const sidebarPx = showSidebar ? input.sidebarWidth : 0;
  const showDualDock = input.view === "chat" && input.stageOpen && input.stageDockMode === "dual" && !compact;
  const showStandaloneInspector = input.view === "chat" && input.inspectorOpen && !input.stageOpen && !compact;

  const minChatPx = 400;
  const reservedPx = railPx + sidebarPx + minChatPx;
  const maxStagePx = Math.max(340, Math.floor(input.width - reservedPx));
  const stageColumnWidth = `clamp(340px, ${(input.stageWidthRatio * 100).toFixed(1)}vw, max(340px, calc(100vw - ${reservedPx}px)))`;

  return {
    narrow,
    compact,
    wide,
    showRail,
    railPx,
    showSidebar,
    sidebarPx,
    showDualDock,
    showStandaloneInspector,
    stageColumnWidth,
    maxStagePx,
  };
}

class LazyErrorBoundary extends Component<
  { resetKey?: string; silent?: boolean; onErrorReset?: () => void; children: ReactNode },
  { failed: boolean }
> {
  state = { failed: false };

  static getDerivedStateFromError() {
    return { failed: true };
  }

  componentDidUpdate(prevProps: { resetKey?: string }) {
    if (this.state.failed && prevProps.resetKey !== this.props.resetKey) {
      this.setState({ failed: false });
    }
  }

  componentDidCatch() {
    if (this.props.silent) {
      toast(tr("组件加载失败，请刷新页面重试"), true);
      this.props.onErrorReset?.();
    }
  }

  render() {
    if (!this.state.failed) return this.props.children;
    if (this.props.silent) return null;
    return (
      <div className="flex flex-1 flex-col items-center justify-center gap-2.5 p-6 text-center">
        <p className="text-[11.5px] text-tx2">{tr("视图模块加载失败（可能刚完成版本更新）")}</p>
        <div className="flex items-center gap-2">
          <Button size="sm" onClick={() => this.setState({ failed: false })}>
            {tr("重试")}
          </Button>
          <Button size="sm" variant="primary" onClick={() => window.location.reload()}>
            {tr("刷新页面")}
          </Button>
        </div>
      </div>
    );
  }
}

export function App() {
  useLocale();
  useGlobalHotkeys();
  usePendingProposals();
  useSystemStatus();
  useEffect(() => {
    void useUpdate.getState().checkIfStale();
  }, []);

  const view = useUi((s) => s.view);
  const standalone = useUi((s) => s.standalone);
  const motion = useUi((s) => s.motion);
  const sidebarOpen = useUi((s) => s.sidebarOpen);
  const railOpen = useUi((s) => s.railOpen);
  const mobileSidebarOpen = useUi((s) => s.mobileSidebarOpen);
  const setMobileSidebarOpen = useUi((s) => s.setMobileSidebarOpen);
  const mobileInspectorOpen = useUi((s) => s.mobileInspectorOpen);
  const setMobileInspectorOpen = useUi((s) => s.setMobileInspectorOpen);
  const sidebarWidth = useUi((s) => s.sidebarWidth);
  const inspectorOpen = useUi((s) => s.inspectorOpen);
  const stageOpen = useUi((s) => s.stageOpen);
  const stageDockMode = useUi((s) => s.stageDockMode);
  const stageDualSplitRatio = useUi((s) => s.stageDualSplitRatio);
  const setStageDualSplitRatio = useUi((s) => s.setStageDualSplitRatio);
  const setStageOpen = useUi((s) => s.setStageOpen);
  const stageWidthRatio = useUi((s) => s.stageWidthRatio);
  const paletteOpen = useUi((s) => s.paletteOpen);
  const setPaletteOpen = useUi((s) => s.setPaletteOpen);

  const narrow = useMediaQuery("(max-width: 980px)");
  const compact = useMediaQuery("(max-width: 1180px)");
  const wide = useMediaQuery("(min-width: 1440px)");

  useEffect(() => {
    if (!narrow) setMobileSidebarOpen(false);
    if (!compact && useUi.getState().mobileInspectorOpen) setMobileInspectorOpen(false);
    if (narrow && useUi.getState().findPane !== "main") useUi.getState().setFindPane("");
  }, [narrow, compact, setMobileSidebarOpen, setMobileInspectorOpen]);

  const dockRef = useRef<HTMLDivElement>(null);
  const onDualResizeStart = useCallback(
    (e: React.PointerEvent<HTMLDivElement>) => {
      e.preventDefault();
      const container = dockRef.current;
      if (!container) return;
      const onMove = (ev: PointerEvent) => {
        const rect = container.getBoundingClientRect();
        if (rect.height <= 0) return;
        const pct = ((ev.clientY - rect.top) / rect.height) * 100;
        setStageDualSplitRatio(pct, false);
      };
      const onUp = (ev: PointerEvent) => {
        window.removeEventListener("pointermove", onMove);
        window.removeEventListener("pointerup", onUp);
        const rect = container.getBoundingClientRect();
        if (rect.height > 0) {
          setStageDualSplitRatio(((ev.clientY - rect.top) / rect.height) * 100, true);
        }
      };
      window.addEventListener("pointermove", onMove);
      window.addEventListener("pointerup", onUp);
    },
    [setStageDualSplitRatio],
  );

  const viewportWidth = narrow ? 900 : compact ? 1100 : wide ? 1440 : 1280;
  const layout = computeAppLayout({
    width: viewportWidth,
    view,
    standalone,
    railOpen,
    sidebarOpen,
    sidebarWidth,
    inspectorOpen,
    stageOpen,
    stageDockMode,
    stageWidthRatio,
  });

  useEffect(() => {
    if (layout.showSidebar && mobileSidebarOpen) {
      setMobileSidebarOpen(false);
    }
  }, [layout.showSidebar, mobileSidebarOpen, setMobileSidebarOpen]);

  const showOverlaySidebar = (narrow || (!wide && stageOpen)) && view === "chat" && mobileSidebarOpen;

  return (
    <MotionConfig reducedMotion={motion === "reduced" ? "always" : "user"}>
      <TooltipProvider delayDuration={180} skipDelayDuration={120}>
        <div
          data-app-shell
          data-dock-mode={layout.showDualDock ? "dual" : stageOpen ? "browser" : "none"}
          className="grid h-dvh overflow-hidden"
          style={{
            ["--sidebar-w" as string]: `${sidebarWidth}px`,
            ["--stage-w" as string]: layout.stageColumnWidth,
            gridTemplateColumns: narrow
              ? "minmax(0,1fr)"
              : [
                  layout.showRail ? `${layout.railPx}px` : null,
                  layout.showSidebar ? "var(--sidebar-w)" : null,
                  "minmax(0,1fr)",
                  layout.showStandaloneInspector ? "316px" : null,
                  stageOpen ? "var(--stage-w)" : null,
                ]
                  .filter(Boolean)
                  .join(" "),
            gridTemplateRows: narrow ? "minmax(0,1fr) calc(58px + env(safe-area-inset-bottom))" : "minmax(0,1fr)",
          }}
        >
          {layout.showRail && <Rail />}
          {layout.showSidebar && (
            <LazyErrorBoundary resetKey="sidebar" silent>
              <Suspense fallback={<div className="border-r border-line bg-[var(--jh-sidebar)]" />}>
                <SessionSidebar />
              </Suspense>
            </LazyErrorBoundary>
          )}
          <AnimatePresence>
            {showOverlaySidebar && (
              <>
                <Motion.button
                  key="overlay-sidebar-backdrop"
                  type="button"
                  aria-label={tr("关闭会话列表")}
                  initial={{ opacity: 0 }}
                  animate={{ opacity: 1 }}
                  exit={{ opacity: 0 }}
                  transition={{ duration: 0.14 }}
                  className="fixed inset-0 z-40 bg-[var(--backdrop)]"
                  style={{ left: narrow ? 0 : `${layout.railPx}px` }}
                  onClick={() => setMobileSidebarOpen(false)}
                />
                <Motion.div
                  key="overlay-sidebar-panel"
                  data-overlay-sidebar
                  initial={{ opacity: 0, x: -18 }}
                  animate={{ opacity: 1, x: 0 }}
                  exit={{ opacity: 0, x: -18 }}
                  transition={{ duration: 0.18, ease: [0.22, 1, 0.36, 1] }}
                  className={`fixed inset-y-0 z-50 h-[100dvh] shadow-[var(--shadow-overlay)] ${narrow ? "left-0 w-[min(86vw,360px)]" : "w-[280px]"}`}
                  style={narrow ? undefined : { left: `${layout.railPx}px` }}
                >
                  <LazyErrorBoundary resetKey="overlay-sidebar" silent>
                    <Suspense fallback={<div className="h-full bg-[var(--jh-sidebar)]" />}>
                      <SessionSidebar />
                    </Suspense>
                  </LazyErrorBoundary>
                </Motion.div>
              </>
            )}
          </AnimatePresence>
          <main className="flex min-h-0 min-w-0 flex-col bg-[var(--jh-canvas)]">
            <Topbar />
            <LazyErrorBoundary resetKey={view}>
              <Suspense fallback={<div className="grid flex-1 place-items-center text-[11px] text-tx3">{tr("正在加载视图…")}</div>}>
                {view === "home" && <HomeView />}
                {view === "chat" && <ChatView />}
                {view === "space" && <SpaceView />}
                {view === "vault" && <VaultView />}
                {view === "docs" && <DocsView />}
                {view === "sources" && <SourcesView />}
                {view === "review" && <ReviewView />}
                {view === "mail" && <MailView />}
                {view === "profiles" && <ProfilesView />}
                {view === "settings" && <SettingsView />}
              </Suspense>
            </LazyErrorBoundary>
          </main>
          {layout.showStandaloneInspector && (
            <LazyErrorBoundary resetKey="inspector" silent>
              <Suspense fallback={<div className="grid w-[316px] place-items-center border-l border-line bg-panel text-[11px] text-tx3">{tr("正在加载视图…")}</div>}>
                <ChatInspector />
              </Suspense>
            </LazyErrorBoundary>
          )}
          {compact && view === "chat" && mobileInspectorOpen && (
            <>
              <button
                type="button"
                aria-label={tr("关闭执行记录")}
                className="fixed inset-0 z-40 bg-[var(--backdrop)]"
                onClick={() => setMobileInspectorOpen(false)}
              />
              <div className={`fixed z-50 overflow-hidden border border-line-strong bg-panel shadow-[var(--shadow-overlay)] ${narrow ? "inset-x-0 bottom-[calc(58px+env(safe-area-inset-bottom))] h-[min(62dvh,520px)] rounded-t-xl" : "inset-y-0 right-0 w-[340px]"}`}>
                <LazyErrorBoundary resetKey="inspector-sheet" silent>
                  <Suspense fallback={<div className="grid h-full place-items-center text-[11px] text-tx3">{tr("正在加载视图…")}</div>}>
                    <ChatInspector sheet />
                  </Suspense>
                </LazyErrorBoundary>
              </div>
            </>
          )}
          {paletteOpen && (
            <LazyErrorBoundary resetKey="palette" silent onErrorReset={() => setPaletteOpen(false)}>
              <Suspense fallback={null}>
                <CommandPalette />
              </Suspense>
            </LazyErrorBoundary>
          )}
          <Toast />
          <LazyReviewUndoTray />
          {stageOpen && (
            <div
              ref={dockRef}
              data-right-dock
              className={narrow ? "contents" : "flex h-full min-h-0 min-w-0 flex-col overflow-hidden"}
            >
              {/* Keep StageDrawer at stable slot 0 so toggling browser <-> dual NEVER unmounts LiveDesktop/noVNC */}
              <div
                className={narrow ? "contents" : "flex min-h-0 min-w-0 flex-col overflow-hidden"}
                style={
                  narrow
                    ? undefined
                    : layout.showDualDock
                      ? { flexBasis: `${stageDualSplitRatio}%`, flexShrink: 0, flexGrow: 0 }
                      : { flex: "1 1 0%" }
                }
              >
                <LazyErrorBoundary resetKey="stage" silent onErrorReset={() => setStageOpen(false)}>
                  <Suspense fallback={null}>
                    <StageDrawer mobile={narrow} />
                  </Suspense>
                </LazyErrorBoundary>
              </div>
              {layout.showDualDock && (
                <>
                  <div
                    role="separator"
                    aria-orientation="horizontal"
                    aria-label={bilingual("调整浏览器与检查器高度比例", "Resize browser and inspector split")}
                    title={bilingual("拖拽调整上下比例 · 双击重置", "Drag to resize split · Double-click to reset")}
                    onPointerDown={onDualResizeStart}
                    onDoubleClick={() => setStageDualSplitRatio(DEFAULT_DUAL_SPLIT_RATIO, true)}
                    className="group relative z-20 flex h-[6px] shrink-0 cursor-row-resize items-center justify-center border-l border-line-strong bg-[var(--jh-sidebar)] transition-colors hover:bg-[var(--jh-brand-soft)]"
                  >
                    <span className="h-[2px] w-10 rounded-full bg-[var(--jh-line-strong)] transition-colors group-hover:bg-[var(--jh-brand)]" />
                  </div>
                  <div className="flex min-h-0 min-w-0 flex-1 flex-col overflow-hidden">
                    <LazyErrorBoundary resetKey="docked-inspector" silent>
                      <Suspense fallback={<div className="grid flex-1 place-items-center border-l border-line bg-panel text-[11px] text-tx3">{tr("正在加载视图…")}</div>}>
                        <ChatInspector docked />
                      </Suspense>
                    </LazyErrorBoundary>
                  </div>
                </>
              )}
            </div>
          )}
          {narrow && <Rail />}
        </div>
      </TooltipProvider>
    </MotionConfig>
  );
}
