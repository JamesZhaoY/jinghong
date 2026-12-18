import { tr } from "@/i18n";
import { useLocale } from "@/i18n/locale";
import { Suspense, useEffect } from "react";
import { useMediaQuery } from "@/shell/useHotkeys";
import { Rail } from "@/shell/Rail";
import { SessionSidebar } from "@/shell/SessionSidebar";
import { Topbar } from "@/shell/Topbar";
import { CommandPalette } from "@/shell/CommandPalette";
import { Toast } from "@/components/Toast";
import { useUi } from "@/stores/ui";
import { ChatInspector } from "@/chat/ChatInspector";
import { StageDrawer } from "@/stage/StageDrawer";
import { HomeView } from "@/home/HomeView";
import { ChatView } from "@/chat/ChatView";
import { SpaceView } from "@/space/SpaceView";
import { VaultView } from "@/vault/VaultView";
import { DocsView } from "@/docs/DocsView";
import { SourcesView } from "@/sources/SourcesView";
import { ReviewView } from "@/review/ReviewView";
import { MailView } from "@/mail/MailView";
import { SettingsView } from "@/settings/SettingsView";

export function App() {
  useLocale();
  const view = useUi((s) => s.view);
  const sidebarOpen = useUi((s) => s.sidebarOpen);
  const mobileSidebarOpen = useUi((s) => s.mobileSidebarOpen);
  const setMobileSidebarOpen = useUi((s) => s.setMobileSidebarOpen);
  const mobileInspectorOpen = useUi((s) => s.mobileInspectorOpen);
  const setMobileInspectorOpen = useUi((s) => s.setMobileInspectorOpen);
  const sidebarWidth = useUi((s) => s.sidebarWidth);
  const inspectorOpen = useUi((s) => s.inspectorOpen);
  const stageOpen = useUi((s) => s.stageOpen);
  const stageWidthRatio = useUi((s) => s.stageWidthRatio);

  const narrow = useMediaQuery("(max-width: 980px)");
  const compact = useMediaQuery("(max-width: 1180px)");
  useEffect(() => {
    if (!narrow) setMobileSidebarOpen(false);
    if (!compact && useUi.getState().mobileInspectorOpen) setMobileInspectorOpen(false);
    if (narrow && useUi.getState().findPane !== "main") useUi.getState().setFindPane("");
  }, [narrow, compact, setMobileSidebarOpen, setMobileInspectorOpen]);

  const showSidebar = view === "chat" && sidebarOpen && !stageOpen && !narrow;
  const showInspector = view === "chat" && inspectorOpen && !stageOpen && !compact;
  const stageColumnWidth = `clamp(340px, ${(stageWidthRatio * 100).toFixed(1)}vw, max(340px, calc(100vw - 56px - 440px)))`;

  return (
    <div
      className="grid h-dvh overflow-hidden"
      style={{
        gridTemplateColumns: narrow
          ? "minmax(0,1fr)"
          : ["56px", showSidebar ? `${sidebarWidth}px` : null, "minmax(0,1fr)", showInspector ? "316px" : null, stageOpen ? stageColumnWidth : null]
              .filter(Boolean)
              .join(" "),
        gridTemplateRows: narrow ? "minmax(0,1fr) calc(58px + env(safe-area-inset-bottom))" : "minmax(0,1fr)",
      }}
    >
      {!narrow && <Rail />}
      {showSidebar && <SessionSidebar />}
      {narrow && view === "chat" && mobileSidebarOpen && (
        <>
          <button
            type="button"
            aria-label={tr("关闭会话列表")}
            className="fixed inset-0 z-40 bg-black/50"
            onClick={() => setMobileSidebarOpen(false)}
          />
          <div className="fixed inset-y-0 left-0 z-50 h-[100dvh] w-[min(86vw,360px)] shadow-2xl">
            <SessionSidebar />
          </div>
        </>
      )}
      <main className="@container flex min-h-0 min-w-0 flex-col bg-bg">
        <Topbar />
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
      </main>
      {showInspector && <ChatInspector />}
      {compact && view === "chat" && mobileInspectorOpen && (
        <>
          <button
            type="button"
            aria-label={tr("关闭执行记录")}
            className="fixed inset-0 z-40 bg-black/50"
            onClick={() => setMobileInspectorOpen(false)}
          />
          <div className={`fixed z-50 overflow-hidden border border-line-strong bg-panel shadow-2xl ${narrow ? "inset-x-0 bottom-[calc(58px+env(safe-area-inset-bottom))] h-[min(62dvh,520px)] rounded-t-xl" : "inset-y-0 right-0 w-[340px]"}`}>
            <ChatInspector sheet />
          </div>
        </>
      )}
      <CommandPalette />
      <Toast />
      {stageOpen && <StageDrawer mobile={narrow} />}
      {narrow && <Rail />}
    </div>
  );
}
