import { tr } from "@/i18n";
import { bilingual } from "@/i18n/locale";
import { views } from "./navigation";
import { useEffect, useMemo } from "react";
import { MonitorPlay, PanelLeft, PanelRight, Columns2, Command, PanelLeftOpen, Folder, Rows2 } from "lucide-react";
import { useUi, MAX_PANES } from "@/stores/ui";
import { useRuns } from "@/stores/runs";
import { useEvents } from "@/stores/events";
import { RunElapsed } from "@/chat/RunElapsed";
import { toast } from "@/stores/toast";
import { useMediaQuery } from "./useHotkeysBridge";
import { useChatProviders } from "@/stores/chatProviders";
import { useTopbarSlotStore } from "./topbarSlot";

const BROWSER_TOOLS = new Set([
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

const PULSE: Record<string, { cls: string; label: string; animate: boolean }> = {
  running: { cls: "bg-accent/12 text-accent border-accent/24", get label() { return tr("执行中"); }, animate: true },
  browser: { cls: "bg-teal/12 text-teal border-teal/24", get label() { return tr("浏览器接管"); }, animate: true },
  waiting_for_human: { cls: "bg-amber/13 text-amber border-amber/30", get label() { return tr("等待人工"); }, animate: true },
  completed: { cls: "bg-teal/12 text-teal border-teal/20", get label() { return tr("已完成"); }, animate: false },
  validation_failed: { cls: "bg-amber/13 text-amber border-amber/30", get label() { return tr("待核验"); }, animate: false },
  stopped: { cls: "bg-accent/6 text-tx3 border-line", get label() { return tr("已停止"); }, animate: false },
  error: { cls: "bg-danger/12 text-danger border-danger/26", get label() { return tr("执行中断"); }, animate: false },
  idle: { cls: "bg-accent/5 text-tx3 border-line", get label() { return tr("待命"); }, animate: false },
};

export function Topbar() {
  const view = useUi((s) => s.view);
  const viewLabel = views[view].label();
  const activeRunId = useUi((s) => s.activeRunId);
  const draftFolderId = useUi((s) => s.draftFolderId);
  const panes = useUi((s) => s.panes);
  const addPane = useUi((s) => s.addPane);
  const setStageOpen = useUi((s) => s.setStageOpen);
  const stageOpen = useUi((s) => s.stageOpen);
  const stageDockMode = useUi((s) => s.stageDockMode);
  const toggleStageDualMode = useUi((s) => s.toggleStageDualMode);
  const toggleInspectorAdaptive = useUi((s) => s.toggleInspectorAdaptive);
  const compact = useMediaQuery("(max-width: 1180px)");
  const dualActive = !compact && stageOpen && stageDockMode === "dual";
  const inspectorOpen = useUi((state) =>
    compact ? state.mobileInspectorOpen : dualActive || (state.inspectorOpen && !state.stageOpen),
  );
  const sidebarOpen = useUi((s) => s.sidebarOpen);
  const toggleSidebar = useUi((s) => s.toggleSidebar);
  const standalone = useUi((s) => s.standalone);
  const railOpen = useUi((s) => s.railOpen);
  const toggleRail = useUi((s) => s.toggleRail);
  const setMobileSidebarOpen = useUi((s) => s.setMobileSidebarOpen);
  const setPaletteOpen = useUi((s) => s.setPaletteOpen);
  const runs = useRuns((s) => s.runs);
  const runStatus = useEvents((s) => s.byRun[activeRunId]?.status);
  const tools = useEvents((s) => {
    const sl = s.byRun[activeRunId];
    if (!sl) return 0;
    return sl.toolCallsCount || sl.turns.reduce((n, t) => n + t.tools.length, 0);
  });
  const phase = useEvents((s) => {
    const sl = s.byRun[activeRunId];
    const status = String(sl?.status ?? (activeRunId ? "running" : "idle"));
    if (status !== "running") return status;
    const last = sl?.turns[sl.turns.length - 1];
    const active = last?.tools?.find((c) => c.status === "running");
    return active && BROWSER_TOOLS.has(active.name) ? "browser" : "running";
  });

  const isChat = view === "chat";
  const ViewIcon = views[view].icon;
  const slotStatus = useTopbarSlotStore((s) => s.status);
  const slotActions = useTopbarSlotStore((s) => s.actions);
  const narrow = useMediaQuery("(max-width: 980px)");
  const running = runStatus === "running" || runStatus === "waiting_for_human";

  const run = useMemo(() => runs.find((r) => r.id === activeRunId), [runs, activeRunId]);
  const folderId = activeRunId ? run?.folder_id : draftFolderId;
  const folderName = useRuns((state) => state.folders.find((folder) => folder.id === folderId)?.name);

  useEffect(() => {
    if (isChat) void useChatProviders.getState().load();
  }, [isChat]);

  useEffect(() => {
    if (!isChat) {
      document.title = `${viewLabel} · jinghong`;
      return;
    }
    const title = run?.title?.trim();
    document.title = title && title !== "新任务" ? `${title} · jinghong` : "jinghong";
  }, [isChat, viewLabel, run?.title]);

  const pulse = PULSE[phase] ?? PULSE.idle;

  const newPane = () => {
    if (panes.length + 1 >= MAX_PANES) {
      toast(tr("最多 {0} 个分窗", MAX_PANES), true);
      return;
    }
    addPane();
  };

  return (
    <>
      <header className="@container flex h-12 flex-none items-center gap-1.5 border-b border-[var(--jh-line)] bg-[var(--jh-canvas)] px-2.5 @[520px]:gap-2 @[520px]:px-5">
        {!narrow && !standalone && !railOpen && (
          <button
            type="button"
            aria-label={tr("显示导航栏")}
            title={tr("显示导航栏")}
            onClick={toggleRail}
            className="grid h-[26px] w-[26px] flex-none place-items-center rounded-md text-tx3 hover:bg-accent/10 hover:text-tx"
          >
            <PanelLeft size={14} strokeWidth={1.7} />
          </button>
        )}
        {isChat && narrow && (
          <button
            type="button"
            aria-label={tr("打开会话列表")}
            title={tr("打开会话列表")}
            onClick={() => setMobileSidebarOpen(true)}
            className="grid h-[30px] w-[30px] flex-none place-items-center rounded-md text-tx3 hover:bg-accent/10 hover:text-tx"
          >
            <PanelLeftOpen size={16} strokeWidth={1.7} />
          </button>
        )}
        {isChat && !narrow && !sidebarOpen && !stageOpen && (
          <button
            type="button"
            aria-label={tr("展开会话列表 ⌘B")}
            title={tr("展开会话列表 ⌘B")}
            onClick={toggleSidebar}
            className="grid h-[26px] w-[26px] place-items-center rounded-md text-tx3 hover:bg-accent/10 hover:text-tx"
          >
            <PanelLeftOpen size={14} strokeWidth={1.7} />
          </button>
        )}

        {isChat ? (
          <>
            {activeRunId ? (
              <>
                <span
                  role="status"
                  aria-live="polite"
                  className={`inline-flex h-[23px] flex-none items-center gap-1.5 rounded-md border px-2 text-[10.5px] font-medium ${pulse.cls}`}
                >
                  <span className="relative flex h-1.5 w-1.5">
                    <span className="h-1.5 w-1.5 rounded-full bg-current" />
                    {pulse.animate && (
                      <span
                        className="absolute -inset-1 rounded-full border border-current"
                        style={{
                          animation: phase === "waiting_for_human" ? "breath 1.5s ease-in-out infinite" : "ring 2.2s ease-out infinite",
                        }}
                      />
                    )}
                  </span>
                  {phase === "error" && tools > 0 ? tr("已执行 {0} 次 · 中断", tools) : pulse.label}
                </span>

                <span className="flex min-w-0 flex-1 items-center gap-1.5 @[640px]:max-w-[480px] @[640px]:flex-initial">
                  {folderName && (
                    <span title={tr("所属目录：{0}", folderName)} className="hidden min-w-0 max-w-[40%] shrink-0 items-center gap-1 text-[10.5px] text-accent @[440px]:inline-flex">
                      <Folder size={12} aria-hidden="true" className="shrink-0" />
                      <span className="truncate">{folderName}</span>
                    </span>
                  )}
                  {folderName && <span aria-hidden="true" className="hidden text-tx3 @[440px]:inline">/</span>}
                  <span className="min-w-0 truncate text-[12.5px] font-medium">
                    {run?.title || tr("未命名任务")}
                  </span>
                </span>
                <span className="hidden items-center gap-1.5 whitespace-nowrap text-[10px] text-tx3 @[760px]:flex">
                  <span className="font-mono">{activeRunId}</span>
                  <span>·</span>
                  <span>{tr("{0} 次调用", tools)}</span>
                  {running && (
                    <>
                      <span>·</span>
                      <RunElapsed runId={activeRunId} />
                    </>
                  )}
                </span>
                <span className="hidden flex-1 @[640px]:block" />
              </>
            ) : (
              <>
                {folderName && (
                  <span title={tr("所属目录：{0}", folderName)} className="inline-flex min-w-0 max-w-[220px] items-center gap-1 rounded-md border border-[var(--jh-line)] bg-[var(--jh-elevated)] px-2 py-0.5 text-[10.5px] text-accent">
                    <Folder size={12} aria-hidden="true" className="shrink-0" />
                    <span className="truncate">{folderName}</span>
                  </span>
                )}
                <span className="flex-1" />
              </>
            )}
            <button
              type="button"
              aria-label={tr("内置浏览器")}
              title={tr("内置浏览器")}
              onClick={() => setStageOpen(!stageOpen)}
              data-active={stageOpen || undefined}
              className={`grid h-[26px] w-[26px] shrink-0 place-items-center rounded-md hover:bg-accent/10 ${
                stageOpen ? "bg-accent/12 text-accent" : "text-tx3 hover:text-tx"
              }`}
            >
              <MonitorPlay size={14} strokeWidth={1.7} />
            </button>
            {!compact && (
              <button
                type="button"
                aria-label={bilingual("双屏联动（浏览器 + 检查器）", "Dual dock (Browser + Inspector)")}
                title={bilingual("双屏联动（浏览器 + 检查器）", "Dual dock (Browser + Inspector)")}
                onClick={toggleStageDualMode}
                data-dual-dock-btn
                data-active={dualActive || undefined}
                className={`grid h-[26px] w-[26px] shrink-0 place-items-center rounded-md hover:bg-accent/10 ${
                  dualActive ? "bg-accent/12 text-accent" : "text-tx3 hover:text-tx"
                }`}
              >
                <Rows2 size={14} strokeWidth={1.7} />
              </button>
            )}
            {!narrow && <button
              type="button"
              aria-label={tr("新分窗")}
              title={tr("新分窗")}
              onClick={newPane}
              className="grid h-[26px] w-[26px] shrink-0 place-items-center rounded-md text-tx3 hover:bg-accent/10 hover:text-tx"
            >
              <Columns2 size={14} strokeWidth={1.7} />
            </button>}
            <button
              type="button"
              aria-label={narrow ? tr("执行记录") : tr("执行记录面板")}
              title={narrow ? tr("执行记录") : tr("执行记录面板")}
              onClick={() => toggleInspectorAdaptive()}
              data-active={inspectorOpen || undefined}
              className={`grid h-[26px] w-[26px] shrink-0 place-items-center rounded-md hover:bg-accent/10 ${
                inspectorOpen ? "text-accent" : "text-tx3 hover:text-tx"
              }`}
            >
              <PanelRight size={14} strokeWidth={1.7} />
            </button>
          </>
        ) : (
          <>
            <h1 className="sr-only">{viewLabel}</h1>
            <ViewIcon size={15} strokeWidth={1.7} className="flex-none text-[var(--jh-tx-3)]" />
            <span className="min-w-0 shrink truncate text-[12.5px] font-medium">{viewLabel}</span>
            {slotStatus}
            <span className="min-w-1 flex-1" />
            {slotActions && (
              <div className="flex min-w-0 items-center justify-end gap-1.5 overflow-x-auto [scrollbar-width:none] [&::-webkit-scrollbar]:hidden">
                {slotActions}
              </div>
            )}
          </>
        )}

        {(isChat || narrow || !railOpen || standalone) && (
          <button
            type="button"
            aria-label={tr("命令面板 ⌘K")}
            title={tr("命令面板 ⌘K")}
            onClick={() => setPaletteOpen(true)}
            className={`inline-flex h-[26px] flex-none items-center justify-center gap-1.5 rounded-[7px] text-[var(--jh-tx-3)] hover:bg-[var(--jh-hover)] hover:text-[var(--jh-tx-1)] ${isChat ? "w-[26px]" : "border border-[var(--jh-line-strong)] bg-[var(--jh-elevated)] px-2"}`}
          >
            <Command size={14} strokeWidth={1.7} />
            {!isChat && <kbd className="hidden text-[10px] sm:inline">⌘K</kbd>}
          </button>
        )}
      </header>
    </>
  );
}
