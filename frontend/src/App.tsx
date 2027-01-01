import { tr } from "@/i18n";
import { useLocale } from "@/i18n/locale";
import { Component, type ReactNode, Suspense, useEffect } from "react";
import { MotionConfig } from "motion/react";
import { lazyRetry } from "@/lib/lazyRetry";
import { useGlobalHotkeys, useMediaQuery } from "@/shell/useHotkeys";
import { usePendingProposals, useSystemStatus } from "@/shell/useSystemStatus";
import { Rail } from "@/shell/Rail";
import { SessionSidebar } from "@/shell/SessionSidebar";
import { Topbar } from "@/shell/Topbar";
import { Toast } from "@/components/Toast";
import { Button } from "@/components/ui/primitives";
import { TooltipProvider } from "@/components/ui/Tooltip";
import { toast } from "@/stores/toast";
import { useUi } from "@/stores/ui";
import { useUpdate } from "@/stores/update";
import { ChatView } from "@/chat/ChatView";

const HomeView = lazyRetry(() => import("@/home/HomeView").then((m) => ({ default: m.HomeView })));
const SpaceView = lazyRetry(() => import("@/space/SpaceView").then((m) => ({ default: m.SpaceView })));
const VaultView = lazyRetry(() => import("@/vault/VaultView").then((m) => ({ default: m.VaultView })));
const DocsView = lazyRetry(() => import("@/docs/DocsView").then((m) => ({ default: m.DocsView })));
const SourcesView = lazyRetry(() => import("@/sources/SourcesView").then((m) => ({ default: m.SourcesView })));
const ReviewView = lazyRetry(() => import("@/review/ReviewView").then((m) => ({ default: m.ReviewView })));
const MailView = lazyRetry(() => import("@/mail/MailView").then((m) => ({ default: m.MailView })));
const SettingsView = lazyRetry(() => import("@/settings/SettingsView").then((m) => ({ default: m.SettingsView })));
const StageDrawer = lazyRetry(() => import("@/stage/StageDrawer").then((m) => ({ default: m.StageDrawer })));
const ChatInspector = lazyRetry(() => import("@/chat/ChatInspector").then((m) => ({ default: m.ChatInspector })));
const CommandPalette = lazyRetry(() => import("@/shell/CommandPalette").then((m) => ({ default: m.CommandPalette })));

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
  // Keep global shortcuts, system status polling, proposal count polling, and update checks active
  // even when <Rail /> is hidden (railOpen = false) or in ?standalone=1 mode.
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
  const railExpanded = useUi((s) => s.railExpanded);
  const mobileSidebarOpen = useUi((s) => s.mobileSidebarOpen);
  const setMobileSidebarOpen = useUi((s) => s.setMobileSidebarOpen);
  const mobileInspectorOpen = useUi((s) => s.mobileInspectorOpen);
  const setMobileInspectorOpen = useUi((s) => s.setMobileInspectorOpen);
  const sidebarWidth = useUi((s) => s.sidebarWidth);
  const inspectorOpen = useUi((s) => s.inspectorOpen);
  const stageOpen = useUi((s) => s.stageOpen);
  const setStageOpen = useUi((s) => s.setStageOpen);
  const stageWidthRatio = useUi((s) => s.stageWidthRatio);
  const paletteOpen = useUi((s) => s.paletteOpen);
  const setPaletteOpen = useUi((s) => s.setPaletteOpen);

  const narrow = useMediaQuery("(max-width: 980px)");
  const compact = useMediaQuery("(max-width: 1180px)");
  useEffect(() => {
    if (!narrow) setMobileSidebarOpen(false);
    if (!compact && useUi.getState().mobileInspectorOpen) setMobileInspectorOpen(false);
    if (narrow && useUi.getState().findPane !== "main") useUi.getState().setFindPane("");
  }, [narrow, compact, setMobileSidebarOpen, setMobileInspectorOpen]);

  const showRail = !narrow && !standalone && railOpen;
  const showSidebar = view === "chat" && sidebarOpen && !stageOpen && !narrow;
  const showInspector = view === "chat" && inspectorOpen && !stageOpen && !compact;
  const railOffset = showRail ? (railExpanded ? 184 : 54) : 0;
  const stageColumnWidth = `clamp(340px, ${(stageWidthRatio * 100).toFixed(1)}vw, max(340px, calc(100vw - ${railOffset}px - 440px)))`;

  return (
    <MotionConfig reducedMotion={motion === "reduced" ? "always" : "user"}>
      <TooltipProvider delayDuration={180} skipDelayDuration={120}>
        <div
          data-app-shell
          className="grid h-dvh overflow-hidden"
          style={{
            ["--sidebar-w" as string]: `${sidebarWidth}px`,
            ["--stage-w" as string]: stageColumnWidth,
            gridTemplateColumns: narrow
              ? "minmax(0,1fr)"
              : [showRail ? `${railOffset}px` : null, showSidebar ? "var(--sidebar-w)" : null, "minmax(0,1fr)", showInspector ? "316px" : null, stageOpen ? "var(--stage-w)" : null]
                  .filter(Boolean)
                  .join(" "),
            gridTemplateRows: narrow ? "minmax(0,1fr) calc(58px + env(safe-area-inset-bottom))" : "minmax(0,1fr)",
          }}
        >
      {showRail && <Rail />}
      {showSidebar && <SessionSidebar />}
      {narrow && view === "chat" && mobileSidebarOpen && (
        <>
          <button
            type="button"
            aria-label={tr("关闭会话列表")}
            className="fixed inset-0 z-40 bg-[var(--backdrop)]"
            onClick={() => setMobileSidebarOpen(false)}
          />
          <div className="fixed inset-y-0 left-0 z-50 h-[100dvh] w-[min(86vw,360px)] shadow-[var(--shadow-overlay)]">
            <SessionSidebar />
          </div>
        </>
      )}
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
            {view === "settings" && <SettingsView />}
          </Suspense>
        </LazyErrorBoundary>
      </main>
      {showInspector && (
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
      {stageOpen && (
        <LazyErrorBoundary resetKey="stage" silent onErrorReset={() => setStageOpen(false)}>
          <Suspense fallback={null}>
            <StageDrawer mobile={narrow} />
          </Suspense>
        </LazyErrorBoundary>
      )}
          {narrow && <Rail />}
        </div>
      </TooltipProvider>
    </MotionConfig>
  );
}
