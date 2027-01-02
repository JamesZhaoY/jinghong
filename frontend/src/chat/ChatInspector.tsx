import { tr } from "@/i18n";
import { bilingual, useLocale } from "@/i18n/locale";
import { Suspense, useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState, useSyncExternalStore } from "react";
import { motion } from "motion/react";
import { useVirtualizer } from "@tanstack/react-virtual";
import { apiBlob } from "@/lib/api";
import { lazyRetry } from "@/lib/lazyRetry";
import {
  Activity,
  AlertTriangle,
  ArrowDown,
  ArrowRight,
  Check,
  CheckCircle2,
  ChevronDown,
  ChevronRight,
  Copy,
  Download,
  FileSearch,
  Gauge,
  GitBranch,
  Globe,
  Layers,
  ListChecks,
  ListTree,
  Loader2,
  Minimize2,
  Play,
  Radio,
  RotateCcw,
  Search,
  ShieldCheck,
  SkipForward,
  Target,
  X,
  XCircle,
} from "lucide-react";
import { cn } from "@/components/ui/cn";
import { useDrafts } from "@/stores/drafts";
import { useUi } from "@/stores/ui";
import { fmtMs, describeTool, toolMeta, summarizeResult } from "./toolMeta";
import { getJournal, subscribeJournal } from "./toolJournal";
import { flattenTools, type TurnView } from "./eventsView";
import { toast } from "@/stores/toast";
import { useEvents, type PlanRound, type TaskCheckpoint } from "@/stores/events";
import { emptyUsage } from "@/stores/events/types";
import { loadOlderHistory } from "./runHistory";
import { copyText, fmtTime } from "@/lib/format";
import { RunElapsed } from "./RunElapsed";
import { StepStatusIcon, stepStatusLabel, summarizeWorkflowPlan } from "./WorkflowPlanCard";
import { BatchResultCard } from "./BatchResultCard";
import type { TaskValidationReport, ToolPlanBatch, WorkflowPlan, WorkflowStallInfo } from "@/lib/types";

const EMPTY_USAGE = emptyUsage();

const EvidencePanel = lazyRetry(() => import("./EvidencePanel").then((m) => ({ default: m.EvidencePanel })));
const DiagnosticsPanel = lazyRetry(() => import("./DiagnosticsPanel").then((m) => ({ default: m.DiagnosticsPanel })));
const NetworkInspectorPanel = lazyRetry(() => import("./NetworkInspectorPanel").then((m) => ({ default: m.NetworkInspectorPanel })));

type Tab = "exec" | "plan" | "usage" | "evidence" | "diagnostics" | "network";

const TABS: Array<{ id: Tab; label: string; icon: typeof ListTree }> = [
  { id: "exec", get label() { return tr("执行"); }, icon: ListTree },
  { id: "plan", get label() { return tr("计划"); }, icon: GitBranch },
  { id: "network", get label() { return bilingual("网络", "Network"); }, icon: Globe },
  { id: "evidence", get label() { return tr("证据"); }, icon: Search },
  { id: "diagnostics", get label() { return tr("诊断"); }, icon: Activity },
  { id: "usage", get label() { return tr("用量"); }, icon: Gauge },
];

function fmtTokens(n: number) {
  if (!n) return "0";
  if (n < 1000) return String(n);
  return `${(n / 1000).toFixed(1)}k`;
}

export function ChatInspector({ sheet = false, docked = false }: { sheet?: boolean; docked?: boolean }) {
  useLocale();
  const stageRunId = useUi((s) => s.stageRunId);
  const runId = useUi((s) => (docked ? stageRunId || s.inspectorRunId || s.activeRunId : s.inspectorRunId || s.activeRunId));
  const toggleInspector = useUi((s) => s.toggleInspector);
  const setStageDockMode = useUi((s) => s.setStageDockMode);
  const setMobileInspectorOpen = useUi((s) => s.setMobileInspectorOpen);
  const focusedTool = useUi((s) => s.focusedTool);
  const clearFocusedTool = useUi((s) => s.clearFocusedTool);
  const inspectorTabRequest = useUi((s) => s.inspectorTabRequest);
  const clearInspectorTabRequest = useUi((s) => s.clearInspectorTabRequest);
  const tab = useDrafts((s) => s.inspectorTab);
  const setTab = useDrafts((s) => s.setInspectorTab);
  const subscribe = useCallback((notify: () => void) => subscribeJournal((id) => {
    if (id === runId) notify();
  }), [runId]);
  const events = useSyncExternalStore(subscribe, () => getJournal(runId), () => getJournal(runId));
  const [focusId, setFocusId] = useState("");
  const [openId, setOpenId] = useState("");
  const [following, setFollowing] = useState(true);
  const [statusFilter, setStatusFilter] = useState<"" | "running" | "ok" | "fail" | "skipped">("");
  const [execQuery, setExecQuery] = useState("");
  const listRef = useRef<HTMLDivElement>(null);
  const focusLoadAttemptedRef = useRef("");
  const focusMissingToastRef = useRef("");
  // Subscribe only to non-text-delta slices so 60fps token streaming never re-renders the Inspector.
  const toolsRevision = useEvents((s) => s.byRun[runId]?.toolsRevision ?? 0);
  const turnsLen = useEvents((s) => s.byRun[runId]?.turns.length ?? 0);
  const usage = useEvents((s) => s.byRun[runId]?.usage ?? EMPTY_USAGE);
  const toolPlans = useEvents((s) => s.byRun[runId]?.toolPlans);
  const compaction = useEvents((s) => s.byRun[runId]?.compaction ?? null);
  const compacting = useEvents((s) => Boolean(s.byRun[runId]?.compacting));
  const runStatus = useEvents((s) => s.byRun[runId]?.status ?? "idle");
  const hasMoreHistory = useEvents((s) => Boolean(s.byRun[runId]?.historyWindow?.hasMore));
  const remainingRounds = useEvents((s) => s.byRun[runId]?.historyWindow?.remainingRounds ?? 0);
  const loadingOlder = useEvents((s) => Boolean(s.byRun[runId]?.loadingOlder));

  useLayoutEffect(() => {
    setOpenId("");
    setFocusId("");
    setFollowing(true);
    setStatusFilter("");
    setExecQuery("");
    focusLoadAttemptedRef.current = "";
    focusMissingToastRef.current = "";
  }, [runId]);

  useEffect(() => {
    if (!inspectorTabRequest) return;
    if (inspectorTabRequest.runId && inspectorTabRequest.runId !== runId) return;
    setTab(inspectorTabRequest.tab);
    clearInspectorTabRequest();
  }, [inspectorTabRequest, runId, clearInspectorTabRequest]);

  useEffect(() => {
    const applyFocus = (callId: string) => {
      if (!callId) return;
      setTab("exec");
      setStatusFilter("");
      setExecQuery("");
      setFollowing(false);
      setFocusId(callId);
      setOpenId(callId);
    };
    const onFocus = (e: Event) => {
      const detail = (e as CustomEvent<{ callId: string }>).detail;
      if (detail?.callId) applyFocus(detail.callId);
    };
    window.addEventListener("jh:focus-tool", onFocus);
    return () => {
      window.removeEventListener("jh:focus-tool", onFocus);
    };
  }, []);

  useEffect(() => {
    if (!focusedTool?.callId) return;
    if (focusedTool.runId && focusedTool.runId !== runId) return;
    setTab("exec");
    setStatusFilter("");
    setExecQuery("");
    setFollowing(false);
    setFocusId(focusedTool.callId);
    setOpenId(focusedTool.callId);
    clearFocusedTool();
  }, [focusedTool, runId, clearFocusedTool]);

  const timeline = useMemo(() => {
    const turns = (useEvents.getState().byRun[runId]?.turns ?? []) as TurnView[];
    const fromTurns = flattenTools(turns);
    if (!fromTurns.length) return events;
    if (!events.length) return fromTurns;
    const byId = new Map(events.map((item) => [item.callId, item]));
    const seenIds = new Set<string>();
    const merged = fromTurns.map((item) => {
      seenIds.add(item.callId);
      const live = byId.get(item.callId);
      if (!live) return item;
      return {
        ...item,
        ...live,
        args: live.args ?? item.args,
        resultPreview: live.resultPreview || item.resultPreview,
        durationMs: live.durationMs || item.durationMs,
      };
    });
    for (const item of events) {
      if (!seenIds.has(item.callId)) merged.push(item);
    }
    return merged;
  }, [events, runId, toolsRevision, turnsLen]);
  const counts = useMemo(() => {
    const totals = { running: 0, ok: 0, fail: 0, skipped: 0 };
    for (const entry of timeline) totals[entry.status] += 1;
    return totals;
  }, [timeline]);

  const filteredTimeline = useMemo(() => {
    const q = execQuery.trim().toLowerCase();
    if (!statusFilter && !q) return timeline;
    return timeline.filter((entry) => {
      if (statusFilter && entry.status !== statusFilter) return false;
      if (!q) return true;
      const meta = toolMeta(entry.name);
      const target = describeTool(entry.name, entry.args);
      const hay = `${meta.label} ${entry.name} ${target} ${entry.callId} ${entry.resultPreview.slice(0, 240)}`.toLowerCase();
      return hay.includes(q);
    });
  }, [timeline, statusFilter, execQuery]);

  const dagInfoByCallId = useMemo(() => {
    const map = new Map<
      string,
      { wave: number; parallelCount: number; depCount: number; orderedCount: number; resources: string[] }
    >();
    const batches = toolPlans ?? [];
    for (const batch of batches) {
      const waveCounts = new Map<number, number>();
      for (const edge of batch.edges) {
        waveCounts.set(edge.wave, (waveCounts.get(edge.wave) ?? 0) + 1);
      }
      for (const edge of batch.edges) {
        map.set(edge.id, {
          wave: edge.wave,
          parallelCount: waveCounts.get(edge.wave) ?? 1,
          depCount: edge.dependsOn.length,
          orderedCount: edge.orderedAfter.length,
          resources: edge.resources,
        });
      }
    }
    return map;
  }, [toolPlans]);

  const virtualizeTimeline = tab === "exec" && filteredTimeline.length > 35;
  const rowVirtualizer = useVirtualizer({
    count: virtualizeTimeline ? filteredTimeline.length : 0,
    getScrollElement: () => listRef.current,
    estimateSize: (index) => (filteredTimeline[index]?.callId === openId ? 240 : 42),
    overscan: 10,
  });

  const focusedInAnyTimeline = useMemo(
    () => Boolean(focusId && timeline.some((entry) => entry.callId === focusId)),
    [focusId, timeline],
  );

  const focusedInTimeline = useMemo(
    () => Boolean(focusId && filteredTimeline.some((entry) => entry.callId === focusId)),
    [focusId, filteredTimeline],
  );

  const [downloadingBundle, setDownloadingBundle] = useState(false);

  const downloadBundle = useCallback(async () => {
    if (!runId || downloadingBundle) return;
    setDownloadingBundle(true);
    try {
      const { blob, headers } = await apiBlob(`/api/agent/runs/${encodeURIComponent(runId)}/bundle`);
      const skippedCount = Number.parseInt(headers.get("X-Archive-Skipped-Count") || "0", 10) || 0;
      const truncated = headers.get("X-Archive-Truncated") === "1" || skippedCount > 0;
      const url = URL.createObjectURL(blob);
      const a = document.createElement("a");
      a.href = url;
      a.download = `${runId}-bundle.zip`;
      document.body.appendChild(a);
      a.click();
      a.remove();
      window.setTimeout(() => URL.revokeObjectURL(url), 2000);
      if (truncated) {
        toast(
          tr(
            "已下载 {0}.zip（因体积或数量限制跳过 {1} 个文件，详情见压缩包内 ARCHIVE_MANIFEST_WARNINGS.txt）",
            `${runId}-bundle`,
            skippedCount,
          ),
          true,
        );
      }
    } catch (err) {
      toast(err instanceof Error ? err.message : tr("打包下载失败"), true);
    } finally {
      setDownloadingBundle(false);
    }
  }, [runId, downloadingBundle]);

  useLayoutEffect(() => {
    if (tab !== "exec" || !following || !filteredTimeline.length) return;
    if (virtualizeTimeline) {
      rowVirtualizer.scrollToIndex(filteredTimeline.length - 1, { align: "end" });
      return;
    }
    const list = listRef.current;
    if (list) list.scrollTop = list.scrollHeight;
  }, [tab, following, filteredTimeline, runId, virtualizeTimeline, rowVirtualizer]);

  useLayoutEffect(() => {
    if (tab !== "exec" || !focusId || !focusedInTimeline) return;
    if (virtualizeTimeline) {
      const idx = filteredTimeline.findIndex((entry) => entry.callId === focusId);
      if (idx >= 0) rowVirtualizer.scrollToIndex(idx, { align: "center" });
      return;
    }
    document.getElementById(`ev-${focusId}`)?.scrollIntoView({ block: "nearest" });
  }, [tab, focusId, focusedInTimeline, virtualizeTimeline, filteredTimeline, rowVirtualizer]);

  useEffect(() => {
    if (tab !== "exec" || !focusId || focusedInAnyTimeline || !runId) return;
    const focusKey = `${runId}:${focusId}`;
    if (hasMoreHistory && !loadingOlder) {
      if (focusLoadAttemptedRef.current !== focusKey) {
        focusLoadAttemptedRef.current = focusKey;
        void loadOlderHistory(runId, { loadAll: true });
      }
      return;
    }
    if (!hasMoreHistory && !loadingOlder && focusMissingToastRef.current !== focusKey) {
      focusMissingToastRef.current = focusKey;
      toast(tr("未找到对应工具调用记录（可能尚未开始执行或已被裁剪）"));
    }
  }, [tab, focusId, focusedInAnyTimeline, hasMoreHistory, loadingOlder, runId]);

  return (
    <aside
      aria-label={tr("会话执行记录")}
      data-inspector-docked={docked ? "1" : undefined}
      className={cn(
        "flex h-full min-h-0 min-w-0 flex-col bg-[var(--jh-sidebar)]",
        docked ? "border-l border-t border-line-strong" : "border-l border-[var(--jh-line)]",
      )}
    >
      <div className={cn("flex flex-none items-center gap-1 border-b border-[var(--jh-line)] px-2.5", docked ? "h-10" : "h-12")}>
        <div
          role="tablist"
          aria-label={tr("执行检查器视图")}
          className="flex min-w-0 flex-1 gap-px overflow-x-auto [scrollbar-width:none] [&::-webkit-scrollbar]:hidden"
        >
          {TABS.map((t) => {
            const Icon = t.icon;
            const active = tab === t.id;
            return (
              <button
                key={t.id}
                type="button"
                role="tab"
                aria-selected={active}
                onClick={() => setTab(t.id)}
                className={cn(
                  "relative inline-flex h-7 shrink-0 items-center gap-1 whitespace-nowrap rounded-[6px] px-1.5 text-[10px] font-medium transition-colors",
                  active
                    ? "text-[var(--jh-tx-1)]"
                    : "text-[var(--jh-tx-2)] hover:bg-[var(--jh-hover)] hover:text-[var(--jh-tx-1)]"
                )}
              >
                {active && (
                  <motion.span
                    layoutId={docked ? "jh-inspector-dock-tab" : "jh-inspector-tab"}
                    transition={{ duration: 0.2, ease: [0.22, 1, 0.36, 1] }}
                    className="pointer-events-none absolute inset-0 rounded-[6px] bg-[var(--jh-elevated)] shadow-[inset_0_0_0_1px_var(--jh-line-strong),var(--jh-sheen)]"
                  />
                )}
                <Icon size={12} strokeWidth={1.7} className="relative z-10" />
                <span className="relative z-10">{t.label}</span>
              </button>
            );
          })}
        </div>
        {runId && (
          <button
            type="button"
            disabled={downloadingBundle}
            onClick={() => void downloadBundle()}
            aria-label={tr("打包下载任务产物")}
            title={tr("打包下载任务产物 (.zip)")}
            className="grid h-[26px] w-[26px] shrink-0 place-items-center rounded-md text-tx3 hover:bg-accent/10 hover:text-tx disabled:opacity-45"
          >
            <Download size={13} strokeWidth={1.8} />
          </button>
        )}
        <button
          type="button"
          aria-label={tr("收起检查器")}
          title={tr("收起检查器")}
          onClick={() =>
            docked ? setStageDockMode("browser") : sheet ? setMobileInspectorOpen(false) : toggleInspector()
          }
          className="grid h-[26px] w-[26px] place-items-center rounded-md text-tx3 hover:bg-accent/10 hover:text-tx"
        >
          <ChevronRight size={14} strokeWidth={1.8} />
        </button>
      </div>

      {tab === "exec" && (
        <>
          <section aria-label={tr("执行记录概览")} className="shrink-0 border-b border-[var(--jh-line)] bg-[var(--jh-sidebar)] px-3 py-2">
            <div className="flex flex-wrap items-center justify-between gap-x-2 gap-y-1 text-[10.5px] text-tx2">
              <h3 className="font-medium">{tr("执行记录概览")} · {tr("{0} 次调用", timeline.length)}</h3>
              {runId && <RunElapsed runId={runId} />}
            </div>
            <div className="mt-1 flex flex-wrap items-center gap-1 text-[10px]">
              {(
                [
                  { key: "running" as const, label: tr("运行"), count: counts.running, tone: "text-accent border-accent/35 bg-accent/10" },
                  { key: "ok" as const, label: tr("完成"), count: counts.ok, tone: "text-teal border-teal/35 bg-teal/10" },
                  { key: "fail" as const, label: tr("异常"), count: counts.fail, tone: "text-danger border-danger/35 bg-danger/10" },
                  ...(counts.skipped > 0
                    ? [{ key: "skipped" as const, label: tr("已跳过"), count: counts.skipped, tone: "text-amber border-amber/35 bg-amber/10" }]
                    : []),
                ]
              ).map((item) => {
                const active = statusFilter === item.key;
                return (
                  <button
                    key={item.key}
                    type="button"
                    aria-pressed={active}
                    onClick={() => setStatusFilter((cur) => (cur === item.key ? "" : item.key))}
                    className={cn(
                      "inline-flex h-5 items-center gap-1 rounded border px-1.5 font-mono transition-colors",
                      active
                        ? item.tone
                        : "border-transparent text-tx2 hover:border-line hover:bg-panel2",
                    )}
                  >
                    <span className={active ? undefined : item.tone.split(" ")[0]}>{item.label}</span>
                    <span>{item.count}</span>
                  </button>
                );
              })}
              {timeline.length > 0 && (
                <button
                  type="button"
                  aria-pressed={following}
                  title={following ? tr("暂停跟踪") : tr("回到最新")}
                  onClick={() => {
                    setFocusId("");
                    setFollowing(!following);
                  }}
                  className={cn("ml-auto inline-flex min-h-6 items-center gap-1 rounded px-1.5", following ? "bg-accent/10 text-accent" : "text-tx2 hover:bg-accent/8")}
                >
                  {following ? <Radio size={12} aria-hidden="true" /> : <ArrowDown size={12} aria-hidden="true" />}
                  {following ? tr("跟踪最新") : tr("回到最新")}
                </button>
              )}
            </div>
            {timeline.length > 0 && (
              <div className="mt-1.5 flex items-center gap-1 rounded-md border border-line bg-bg/70 px-1.5 py-0.5 text-[10px] focus-within:border-accent/55">
                <Search size={11} className="shrink-0 text-tx3" aria-hidden="true" />
                <input
                  type="text"
                  value={execQuery}
                  onChange={(e) => setExecQuery(e.target.value)}
                  placeholder={tr("筛选工具调用…")}
                  aria-label={tr("筛选工具调用")}
                  className="h-5 min-w-0 flex-1 bg-transparent text-[10.5px] text-tx outline-none placeholder:text-tx3"
                />
                {(execQuery || statusFilter) && (
                  <button
                    type="button"
                    aria-label={tr("清除筛选")}
                    title={tr("清除筛选")}
                    onClick={() => {
                      setExecQuery("");
                      setStatusFilter("");
                    }}
                    className="grid h-4 w-4 place-items-center rounded text-tx3 hover:bg-panel2 hover:text-tx"
                  >
                    <X size={10} />
                  </button>
                )}
              </div>
            )}
          </section>
          <div
            ref={listRef}
            aria-label={tr("工具调用列表")}
            tabIndex={0}
            onScroll={(event) => {
              const list = event.currentTarget;
              if (list.scrollHeight - list.scrollTop - list.clientHeight > 24) setFollowing(false);
            }}
            className="min-h-0 flex-1 overflow-auto overscroll-contain p-2 pb-3.5 [overflow-anchor:none]"
          >
            {hasMoreHistory && (
              <div className="mb-2 flex items-center justify-between gap-2 rounded-md border border-line bg-panel2/70 px-2 py-1.5 text-[10px] text-tx3">
                <span className="truncate">{tr("还有 {0} 轮更早历史未加载", remainingRounds)}</span>
                <button
                  type="button"
                  disabled={loadingOlder}
                  onClick={() => void loadOlderHistory(runId, { loadAll: true })}
                  className="shrink-0 whitespace-nowrap rounded border border-line-strong bg-panel px-1.5 py-0.5 text-[10px] text-tx2 hover:border-accent/40 hover:text-tx disabled:opacity-50"
                >
                  {loadingOlder ? tr("加载中…") : tr("加载全部")}
                </button>
              </div>
            )}
            {timeline.length === 0 && (
              <p className="px-1.5 py-6 text-center text-[10.5px] leading-relaxed text-tx3">
                {tr("还没有工具调用记录。发起任务后，这里会按时间列出每次调用的参数与结果。")}
              </p>
            )}
            {timeline.length > 0 && filteredTimeline.length === 0 && (
              <div className="flex flex-col items-center gap-1.5 px-2 py-6 text-center text-[10.5px] text-tx3">
                <p>{tr("没有匹配的工具调用")}</p>
                <button
                  type="button"
                  onClick={() => {
                    setStatusFilter("");
                    setExecQuery("");
                  }}
                  className="whitespace-nowrap rounded border border-line bg-panel2 px-2 py-0.5 text-[10px] text-tx2 hover:border-accent/40 hover:text-tx"
                >
                  {tr("清除筛选")}
                </button>
              </div>
            )}
            {virtualizeTimeline ? (
              <div style={{ height: `${rowVirtualizer.getTotalSize()}px`, position: "relative", width: "100%" }}>
                {rowVirtualizer.getVirtualItems().map((vRow) => {
                  const i = vRow.index;
                  const ev = filteredTimeline[i];
                  const meta = toolMeta(ev.name);
                  const target = describeTool(ev.name, ev.args);
                  const sum = summarizeResult(ev.name, ev.resultPreview, ev.callId);
                  const open = openId === ev.callId;
                  const dagInfo = ev.callId ? dagInfoByCallId.get(ev.callId) : undefined;
                  const statusText = ev.status === "skipped"
                    ? tr("已跳过")
                    : ev.status === "running"
                      ? tr("执行中")
                      : ev.status === "fail" && sum.ok && !sum.partial
                        ? tr("执行失败")
                        : ev.resultPreview
                          ? sum.text
                          : "";
                  const subline = [target, statusText].filter(Boolean).join(" · ");
                  return (
                    <div
                      key={ev.callId || `${ev.name}-${i}`}
                      data-index={i}
                      ref={rowVirtualizer.measureElement}
                      id={ev.callId ? `ev-${ev.callId}` : undefined}
                      style={{ position: "absolute", top: 0, left: 0, width: "100%", transform: `translateY(${vRow.start}px)` }}
                    >
                      <button
                        type="button"
                        aria-expanded={open}
                        title={ev.name ? `${meta.label} (${ev.name})` : meta.label}
                        onClick={() => setOpenId(open ? "" : ev.callId)}
                        className={cn(
                          "flex w-full items-start gap-2 rounded-md px-1 py-1.5 text-left transition-colors hover:bg-accent/6",
                          focusId === ev.callId && "bg-accent/10"
                        )}
                      >
                        <span className="mt-1.5 flex w-3 flex-none flex-col items-center">
                          <span
                            className={cn(
                              "h-1.5 w-1.5 rounded-full",
                              ev.status === "running" && "bg-accent",
                              ev.status === "ok" && !sum.partial && "bg-teal",
                              (sum.partial || ev.status === "skipped") && "bg-amber",
                              ev.status === "fail" && !sum.partial && "bg-danger"
                            )}
                          />
                          <span className="mt-0.5 w-px flex-1 bg-line" style={{ minHeight: 10 }} />
                        </span>
                        <span className="min-w-0 flex-1">
                          <span className="flex items-center gap-1.5">
                            <span className="truncate text-[11px] font-medium text-tx/90">{meta.label || ev.name}</span>
                            {dagInfo && dagInfo.parallelCount > 1 && (
                              <span className="shrink-0 rounded bg-accent/10 px-1 py-px font-mono text-[8.5px] text-accent">
                                W{dagInfo.wave + 1} · {tr("并行")}
                              </span>
                            )}
                            <span className="ml-auto flex-none font-mono text-[9px] text-tx3">{fmtMs(ev.durationMs)}</span>
                          </span>
                          {subline && (
                            <span className="mt-0.5 block truncate text-[9.5px] text-tx3">{subline}</span>
                          )}
                        </span>
                      </button>
                      {open && (
                        <div className="mx-1 mb-2 rounded-md border border-line bg-bg">
                          {ev.name && ev.name !== meta.label && (
                            <p className="px-2 py-1 font-mono text-[9.5px] text-tx3">{ev.name}</p>
                          )}
                          {ev.repeatFailure && <p className="px-2 py-1 text-[10px] text-danger">{tr("重复失败熔断")}</p>}
                          {ev.name === "workflow_run_batch" && (
                            <div className="px-2 pb-1.5">
                              <BatchResultCard runId={runId} callId={ev.callId} status={ev.status} result={ev.resultPreview} compact />
                            </div>
                          )}
                          <ToolDetail runId={runId} label={tr("参数")} value={ev.args} />
                          {ev.resultPreview && <ToolDetail runId={runId} label={tr("结果")} value={ev.resultPreview} />}
                        </div>
                      )}
                    </div>
                  );
                })}
              </div>
            ) : filteredTimeline.map((ev, i) => {
              const meta = toolMeta(ev.name);
              const target = describeTool(ev.name, ev.args);
              const sum = summarizeResult(ev.name, ev.resultPreview, ev.callId);
              const open = openId === ev.callId;
              const dagInfo = ev.callId ? dagInfoByCallId.get(ev.callId) : undefined;
              const statusText = ev.status === "skipped"
                ? tr("已跳过")
                : ev.status === "running"
                  ? tr("执行中")
                  : ev.status === "fail" && sum.ok && !sum.partial
                    ? tr("执行失败")
                    : ev.resultPreview
                      ? sum.text
                      : "";
              const subline = [target, statusText].filter(Boolean).join(" · ");
              return (
                <div key={ev.callId || `${ev.name}-${i}`} id={ev.callId ? `ev-${ev.callId}` : undefined}>
                  <button
                    type="button"
                    aria-expanded={open}
                    title={ev.name ? `${meta.label} (${ev.name})` : meta.label}
                    onClick={() => setOpenId(open ? "" : ev.callId)}
                    className={cn(
                      "flex w-full items-start gap-2 rounded-md px-1 py-1.5 text-left transition-colors hover:bg-accent/6",
                      focusId === ev.callId && "bg-accent/10"
                    )}
                  >
                    <span className="mt-1.5 flex w-3 flex-none flex-col items-center">
                      <span
                        className={cn(
                          "h-1.5 w-1.5 rounded-full",
                          ev.status === "running" && "bg-accent",
                          ev.status === "ok" && !sum.partial && "bg-teal",
                          (sum.partial || ev.status === "skipped") && "bg-amber",
                          ev.status === "fail" && !sum.partial && "bg-danger"
                        )}
                      />
                      <span className="mt-0.5 w-px flex-1 bg-line" style={{ minHeight: 10 }} />
                    </span>
                    <span className="min-w-0 flex-1">
                      <span className="flex items-center gap-1.5">
                        <span className="truncate text-[11px] font-medium text-tx/90">{meta.label || ev.name}</span>
                        {dagInfo && dagInfo.parallelCount > 1 && (
                          <span className="shrink-0 rounded bg-accent/10 px-1 py-px font-mono text-[8.5px] text-accent">
                            W{dagInfo.wave + 1} · {tr("并行")}
                          </span>
                        )}
                        {dagInfo && dagInfo.parallelCount <= 1 && (dagInfo.depCount > 0 || dagInfo.orderedCount > 0) && (
                          <span className="shrink-0 rounded bg-panel2 px-1 py-px font-mono text-[8.5px] text-tx3">
                            W{dagInfo.wave + 1}
                          </span>
                        )}
                        <span className="ml-auto flex-none font-mono text-[9px] text-tx3">{fmtMs(ev.durationMs)}</span>
                      </span>
                      {subline && (
                        <span className="mt-0.5 block truncate text-[9.5px] text-tx3">
                          {subline}
                        </span>
                      )}
                    </span>
                  </button>
                  {open && (
                    <div className="mx-1 mb-2 rounded-md border border-line bg-bg">
                      {ev.name && ev.name !== meta.label && (
                        <p className="px-2 py-1 font-mono text-[9.5px] text-tx3">{ev.name}</p>
                      )}
                      {dagInfo && (
                        <div className="flex flex-wrap items-center gap-1.5 border-t border-line/70 px-2 py-1 text-[9.5px] text-tx3">
                          <span className="font-mono">{tr("第 {0} 波", dagInfo.wave + 1)}</span>
                          {dagInfo.parallelCount > 1 && (
                            <span className="text-accent">{tr("同波并行 ×{0}", dagInfo.parallelCount)}</span>
                          )}
                          {dagInfo.depCount > 0 && <span>{tr("硬依赖 ×{0}", dagInfo.depCount)}</span>}
                          {dagInfo.orderedCount > 0 && <span>{tr("互斥排队 ×{0}", dagInfo.orderedCount)}</span>}
                          {dagInfo.resources.map((resKey) => (
                            <span key={resKey} className="rounded bg-panel2 px-1 py-px font-mono text-[9px] text-tx2">
                              {resKey}
                            </span>
                          ))}
                        </div>
                      )}
                      {ev.repeatFailure && <p className="px-2 py-1 text-[10px] text-danger">{tr("重复失败熔断")}</p>}
                      {ev.name === "workflow_run_batch" && (
                        <div className="px-2 pb-1.5">
                          <BatchResultCard runId={runId} callId={ev.callId} status={ev.status} result={ev.resultPreview} compact />
                        </div>
                      )}
                      <ToolDetail runId={runId} label={tr("参数")} value={ev.args} />
                      {ev.resultPreview && <ToolDetail runId={runId} label={tr("结果")} value={ev.resultPreview} />}
                    </div>
                  )}
                </div>
              );
            })}
          </div>
        </>
      )}

      {tab === "network" && (
        <Suspense fallback={<div className="grid flex-1 place-items-center text-[11px] text-tx3">{tr("正在加载视图…")}</div>}>
          <NetworkInspectorPanel
            key={`network-${runId}`}
            runId={runId}
            onSendToComposer={(prompt) => {
              useDrafts.getState().setComposerText(runId || "new", prompt);
              toast(bilingual("已将接口逆向提示词填入对话框", "Reverse prompt inserted into composer"));
            }}
          />
        </Suspense>
      )}
      {tab === "evidence" && (
        <Suspense fallback={<div className="grid flex-1 place-items-center text-[11px] text-tx3">{tr("正在加载视图…")}</div>}>
          <EvidencePanel key={`evidence-${runId}`} runId={runId} />
        </Suspense>
      )}
      {tab === "diagnostics" && (
        <Suspense fallback={<div className="grid flex-1 place-items-center text-[11px] text-tx3">{tr("正在加载视图…")}</div>}>
          <DiagnosticsPanel key={`diagnostics-${runId}`} runId={runId} />
        </Suspense>
      )}

      {(tab === "plan" || tab === "usage") && <div className="min-h-0 flex-1 overflow-auto p-2 pb-3.5">
        {tab === "plan" && <TaskProgress runId={runId} />}

        {tab === "usage" && (() => {
          const ctxWindow = Number(usage.context_window ?? 0);
          const lastPrompt = Number(usage.last_turn_prompt_tokens ?? 0);
          const ctxPct = ctxWindow > 0 ? Math.round((lastPrompt / ctxWindow) * 1000) / 10 : 0;
          const barWidth = Math.min(100, Math.max(0, ctxPct));
          const ctxTone = ctxPct >= 90 ? "bg-danger" : ctxPct >= 75 ? "bg-amber" : "bg-accent";
          const ctxTextTone = ctxPct >= 90 ? "text-danger" : ctxPct >= 75 ? "text-amber" : "text-tx2";
          const limits = usage.budget_limits;
          const hasBudget = Boolean(
            limits && ((limits.max_steps ?? 0) > 0 || (limits.max_tokens ?? 0) > 0 || (limits.max_cost_usd ?? 0) > 0)
          );
          const runBusy = runStatus === "running" || runStatus === "waiting_for_human";
          return (
            <>
              <div className="flex items-center justify-between px-1 py-1.5 text-[9.5px] uppercase tracking-wide text-tx3">
                <span>{tr("本次运行")}</span>
                <span>{tr("{0} 次请求", usage.calls)}</span>
              </div>
              {ctxWindow > 0 && (
                <div className="mb-2 rounded-md border border-line bg-accent/4 px-2 py-2">
                  <div className="flex items-center justify-between gap-1 text-[10px]">
                    <span className="text-tx3">
                      {tr("上下文占用")}
                      {usage.context_window_estimated ? ` (${tr("估算")})` : ""}
                    </span>
                    <b className={cn("font-mono text-[10px]", ctxTextTone)}>
                      {ctxPct.toFixed(1)}%
                    </b>
                  </div>
                  <div className="mt-1.5 h-1.5 w-full overflow-hidden rounded-full bg-line">
                    <div
                      className={cn("h-full rounded-full transition-all duration-300", ctxTone)}
                      style={{ width: `${barWidth}%` }}
                    />
                  </div>
                  <div className="mt-1 flex justify-between font-mono text-[9.5px] text-tx3">
                    <span>{tr("最近一轮")} {fmtTokens(lastPrompt)}</span>
                    <span>{tr("窗口")} {fmtTokens(ctxWindow)}</span>
                  </div>
                </div>
              )}
              <div className="rounded-md border border-line bg-accent/4 px-2 py-2">
                {[
                  ["prompt tokens", fmtTokens(Number(usage.prompt_tokens))],
                  ["completion tokens", fmtTokens(Number(usage.completion_tokens))],
                  ["cached tokens", fmtTokens(Number(usage.cached_tokens))],
                  ...(usage.estimated_cost_usd != null
                    ? [[tr("估算费用"), `$${usage.estimated_cost_usd.toFixed(4)}`]]
                    : []),
                ].map(([label, value]) => (
                  <div key={String(label)} className="flex justify-between py-0.5 text-[10px] text-tx3">
                    <span>{label}</span>
                    <b className="font-mono text-[10px] text-tx2">{value}</b>
                  </div>
                ))}
              </div>
              {hasBudget && limits && (
                <div className="mt-2 rounded-md border border-line bg-bg/60 px-2 py-2">
                  <div className="mb-1 text-[9.5px] font-medium text-tx3">{tr("本轮预算上限")}</div>
                  {(limits.max_steps ?? 0) > 0 && (
                    <div className="flex justify-between py-0.5 text-[10px] text-tx3">
                      <span>{tr("最大执行步数")}</span>
                      <b className="font-mono text-tx2">{limits.max_steps}</b>
                    </div>
                  )}
                  {(limits.max_tokens ?? 0) > 0 && (
                    <div className="flex justify-between py-0.5 text-[10px] text-tx3">
                      <span>{tr("最大累计 Token")}</span>
                      <b className="font-mono text-tx2">{fmtTokens(limits.max_tokens ?? 0)}</b>
                    </div>
                  )}
                  {(limits.max_cost_usd ?? 0) > 0 && (
                    <div className="flex justify-between py-0.5 text-[10px] text-tx3">
                      <span>{tr("最大估算费用（USD）")}</span>
                      <b className="font-mono text-tx2">${Number(limits.max_cost_usd).toFixed(2)}</b>
                    </div>
                  )}
                </div>
              )}
              {runId && (
                <div className="mt-2 rounded-md border border-line bg-bg/60 px-2 py-2">
                  <div className="flex items-center justify-between gap-1 text-[10px]">
                    <span className="font-medium text-tx2">{tr("上下文压缩")}</span>
                    {compaction && (
                      <span className="font-mono text-[9.5px] text-accent">
                        {tr("已折叠 {0} 条 · ×{1}", compaction.coveredMessages, compaction.compactionCount)}
                      </span>
                    )}
                  </div>
                  <p className="mt-1 text-[9.5px] leading-relaxed text-tx3">
                    {tr("自动触发阈值约 80%，也可在此手动压缩较早历史以释放上下文窗口。")}
                  </p>
                  <button
                    type="button"
                    disabled={runBusy || compacting}
                    title={runBusy ? tr("任务执行中，请等待本轮结束后再手动压缩") : tr("将较早对话压缩为摘要，释放上下文窗口")}
                    onClick={() => void useEvents.getState().compactContext(runId)}
                    className="mt-1.5 inline-flex h-[25px] w-full items-center justify-center gap-1 rounded-md border border-accent/35 bg-accent/10 px-2 text-[10px] font-medium text-accent transition-colors hover:bg-accent/18 disabled:opacity-45"
                  >
                    {compacting ? (
                      <Loader2 size={11} className="animate-spin" />
                    ) : (
                      <Minimize2 size={11} strokeWidth={1.7} />
                    )}
                    <span>{compacting ? tr("压缩中…") : tr("压缩上下文")}</span>
                  </button>
                </div>
              )}
              <p className="px-1 pt-2.5 text-[9.5px] leading-relaxed text-tx3">
                {tr("以上为运行累计值；可在「系统设置 → 模型配置」自定义上下文窗口、单价与预算上限。")}
              </p>
            </>
          );
        })()}
      </div>}
    </aside>
  );
}

function statusLabel(status: PlanRound["status"]) {
  return {
    idle: tr("待命"),
    running: tr("执行中"),
    waiting_for_human: tr("等待人工"),
    completed: tr("已完成"),
    validation_failed: tr("待核验"),
    stopped: tr("已停止"),
    error: tr("执行中断"),
  }[status];
}

function statusPillCls(status: PlanRound["status"]) {
  return cn("shrink-0 rounded-md border border-line px-1.5 py-0.5 text-[10px]", {
    "bg-accent/10 text-accent": status === "running",
    "bg-teal/10 text-teal": status === "completed",
    "text-amber": status === "waiting_for_human" || status === "validation_failed",
    "text-danger": status === "error",
    "text-tx3": status === "idle" || status === "stopped",
  });
}

function CheckpointDetail({ checkpoint, showNext }: { checkpoint: TaskCheckpoint; showNext: boolean }) {
  return (
    <div className="space-y-2 rounded-md border border-line bg-bg/70 px-2.5 py-2 text-[10.5px] leading-relaxed text-tx2">
      {(checkpoint.label || checkpoint.savedAt > 0) && (
        <div className="flex items-center justify-between gap-2">
          {checkpoint.label && <h5 className="font-medium text-tx">{checkpoint.label}</h5>}
          {checkpoint.savedAt > 0 && (
            <span className="shrink-0 font-mono text-[9.5px] text-tx3">{fmtTime(checkpoint.savedAt)}</span>
          )}
        </div>
      )}
      {!!checkpoint.completed.length && (
        <section>
          <h6 className="mb-1 text-[9.5px] font-medium text-tx3">{tr("已完成事项")}</h6>
          <ul className="space-y-1">
            {checkpoint.completed.map((item, index) => (
              <li key={index} className="flex items-start gap-1.5">
                <Check size={12} aria-hidden="true" className="mt-0.5 shrink-0 text-teal" />
                <span>{item}</span>
              </li>
            ))}
          </ul>
        </section>
      )}
      {checkpoint.nextAction && showNext && (
        <section>
          <h6 className="mb-1 text-[9.5px] font-medium text-tx3">{tr("下一步")}</h6>
          <p className="flex items-start gap-1.5">
            <ArrowRight size={12} aria-hidden="true" className="mt-0.5 shrink-0 text-accent" />
            <span>{checkpoint.nextAction}</span>
          </p>
        </section>
      )}
      {!!checkpoint.acceptanceCriteria.length && (
        <section>
          <h6 className="mb-1 text-[9.5px] font-medium text-tx3">{tr("验收标准")}</h6>
          <ul className="list-disc space-y-1 pl-4">
            {checkpoint.acceptanceCriteria.map((item, index) => <li key={index}>{item}</li>)}
          </ul>
        </section>
      )}
    </div>
  );
}

function WorkflowPlanSection({
  runId,
  plan,
  status,
}: {
  runId: string;
  plan: WorkflowPlan;
  status: PlanRound["status"];
}) {
  const planActionBusy = useEvents((s) => s.byRun[runId]?.planActionBusy ?? null);
  const summary = useMemo(() => summarizeWorkflowPlan(plan), [plan]);
  const isRunning = status === "running";
  const canAct = status !== "waiting_for_human";

  const handleAction = (
    stepId: string,
    action: "focus" | "skip" | "retry",
    continueRun: boolean,
  ) => {
    void useEvents.getState().planAction(runId, stepId, action, { continueRun });
  };

  return (
    <section
      aria-label={tr("工作流计划")}
      data-plan-outcome={summary.outcome}
      className="space-y-2 rounded-lg border border-line bg-panel2/50 p-2.5"
    >
      <div className="flex items-center justify-between gap-2">
        <div className="flex min-w-0 items-center gap-1.5 text-[10.5px]">
          <ListChecks size={13} className="shrink-0 text-accent" aria-hidden="true" />
          <h4 className="truncate font-medium text-tx">{tr("工作流计划")}</h4>
          <span className="shrink-0 rounded border border-line bg-bg/70 px-1 py-px font-mono text-[9px] text-tx3">
            v{plan.revision}
          </span>
          {plan.source === "auto" && (
            <span className="shrink-0 rounded border border-line bg-bg/70 px-1 py-px text-[9px] text-tx3">
              {tr("自动归纳")}
            </span>
          )}
        </div>
        <span className="shrink-0 font-mono text-[10px] text-tx2">
          {summary.completed}/{summary.total} ({summary.completedPercent}%)
        </span>
      </div>

      {plan.goal && (
        <p className="text-[11px] leading-snug text-tx2">{plan.goal}</p>
      )}

      <div
        role="progressbar"
        aria-label={tr("工作流计划进度")}
        aria-valuenow={summary.completedPercent}
        aria-valuemin={0}
        aria-valuemax={100}
        className="flex h-1.5 w-full overflow-hidden rounded-full bg-line"
      >
        {summary.completedPercent > 0 && (
          <div
            className={cn(
              "h-full transition-all duration-300",
              summary.fullyCompleted || summary.skipped > 0
                ? "bg-teal"
                : summary.blocked > 0
                  ? "bg-amber"
                  : "bg-accent",
            )}
            style={{ width: `${summary.completedPercent}%` }}
          />
        )}
        {summary.skippedPercent > 0 && (
          <div
            className="h-full bg-amber/45 transition-all duration-300"
            style={{ width: `${summary.skippedPercent}%` }}
          />
        )}
      </div>

      {(summary.skipped > 0 || summary.blocked > 0 || summary.fullyCompleted) && (
        <div className="flex flex-wrap items-center gap-1.5 text-[9.5px]">
          {summary.fullyCompleted && (
            <span className="rounded border border-teal/30 bg-teal/10 px-1.5 py-px font-medium text-teal">
              {tr("全部完成")}
            </span>
          )}
          {summary.partiallyCompleted && (
            <span className="rounded border border-amber/30 bg-amber/10 px-1.5 py-px font-medium text-amber">
              {tr("部分完成")}
            </span>
          )}
          {summary.allSkipped && (
            <span className="rounded border border-amber/30 bg-amber/10 px-1.5 py-px font-medium text-amber">
              {tr("全部跳过")}
            </span>
          )}
          {summary.skipped > 0 && (
            <span className="rounded border border-line bg-bg/70 px-1.5 py-px font-mono text-tx3">
              {tr("已跳过 {0}", summary.skipped)}
            </span>
          )}
          {summary.blocked > 0 && (
            <span className="rounded border border-amber/30 bg-amber/10 px-1.5 py-px font-mono text-amber">
              {tr("已阻塞 {0}", summary.blocked)}
            </span>
          )}
        </div>
      )}

      <ol className="space-y-1.5">
        {plan.steps.map((step) => {
          const disabled = Boolean(planActionBusy) || !canAct;
          const isFocusBusy = planActionBusy?.stepId === step.id && planActionBusy.action === "focus";
          const isRetryBusy = planActionBusy?.stepId === step.id && planActionBusy.action === "retry";
          const isSkipBusy = planActionBusy?.stepId === step.id && planActionBusy.action === "skip";
          const showFocus =
            canAct &&
            (step.status === "pending" || (step.status === "in_progress" && !isRunning));
          const showRetry = canAct && (step.status === "blocked" || step.status === "skipped");
          const showSkip =
            canAct &&
            (step.status === "pending" ||
              step.status === "in_progress" ||
              step.status === "blocked");

          return (
            <li
              key={step.id}
              className={cn(
                "rounded-md border px-2 py-1.5 text-[10.5px]",
                step.status === "in_progress"
                  ? "border-accent/35 bg-accent/[0.06]"
                  : step.status === "blocked"
                    ? "border-amber/35 bg-amber/[0.06]"
                    : "border-line/70 bg-bg/60",
              )}
            >
              <div className="flex items-start gap-1.5">
                <StepStatusIcon status={step.status} />
                <div className="min-w-0 flex-1">
                  <div className="flex flex-wrap items-center gap-1">
                    <span className="font-mono text-[9.5px] text-tx3">{step.id}</span>
                    <span
                      className={cn(
                        "leading-snug",
                        step.status === "skipped"
                          ? "text-tx3 line-through"
                          : step.status === "completed"
                            ? "text-tx2"
                            : "font-medium text-tx",
                      )}
                    >
                      {step.title}
                    </span>
                    <span className="ml-auto shrink-0 font-mono text-[9px] text-tx3">
                      {stepStatusLabel(step.status)}
                    </span>
                  </div>
                  {step.dependsOn.length > 0 && (
                    <div className="mt-0.5 text-[9.5px] text-tx3">
                      {tr("依赖 {0}", step.dependsOn.join(", "))}
                    </div>
                  )}
                  {step.note && (
                    <p className="mt-0.5 text-[10px] leading-relaxed text-tx3">{step.note}</p>
                  )}
                  {(showFocus || showRetry || showSkip) && (
                    <div className="mt-1.5 flex flex-wrap items-center gap-1">
                      {showFocus && (
                        <button
                          type="button"
                          disabled={disabled}
                          title={isRunning ? tr("优先聚焦此步骤") : tr("从此步骤继续执行")}
                          aria-label={`${isRunning ? tr("优先聚焦此步骤") : tr("从此步骤继续执行")}: ${step.title}`}
                          onClick={() => handleAction(step.id, "focus", !isRunning)}
                          className="inline-flex h-5 items-center gap-0.5 rounded border border-accent/30 bg-accent/10 px-1.5 text-[9.5px] text-accent hover:bg-accent/18 disabled:opacity-45"
                        >
                          {isRunning ? <Target size={10} aria-hidden="true" /> : <Play size={10} aria-hidden="true" />}
                          <span>{isFocusBusy ? tr("处理中…") : isRunning ? tr("聚焦") : tr("继续此步")}</span>
                        </button>
                      )}
                      {showRetry && (
                        <button
                          type="button"
                          disabled={disabled}
                          title={tr("重新尝试此步骤")}
                          aria-label={`${tr("重新尝试此步骤")}: ${step.title}`}
                          onClick={() => handleAction(step.id, "retry", !isRunning)}
                          className="inline-flex h-5 items-center gap-0.5 rounded border border-amber/35 bg-amber/10 px-1.5 text-[9.5px] text-amber hover:bg-amber/18 disabled:opacity-45"
                        >
                          <RotateCcw size={10} aria-hidden="true" />
                          <span>{isRetryBusy ? tr("处理中…") : tr("重试")}</span>
                        </button>
                      )}
                      {showSkip && (
                        <button
                          type="button"
                          disabled={disabled}
                          title={tr("跳过此步骤")}
                          aria-label={`${tr("跳过此步骤")}: ${step.title}`}
                          onClick={() => handleAction(step.id, "skip", false)}
                          className="inline-flex h-5 items-center gap-0.5 rounded border border-line-strong bg-panel px-1.5 text-[9.5px] text-tx3 hover:text-tx disabled:opacity-45"
                        >
                          <SkipForward size={10} aria-hidden="true" />
                          <span>{isSkipBusy ? tr("处理中…") : tr("跳过")}</span>
                        </button>
                      )}
                    </div>
                  )}
                </div>
              </div>
            </li>
          );
        })}
      </ol>
    </section>
  );
}

function WorkflowStallCard({ stall }: { stall: WorkflowStallInfo }) {
  return (
    <section
      role="status"
      aria-label={tr("策略停滞提示")}
      className="flex items-start gap-2 rounded-lg border border-amber/40 bg-amber/10 p-2.5 text-[10.5px] leading-relaxed"
    >
      <AlertTriangle size={14} className="mt-0.5 shrink-0 text-amber" aria-hidden="true" />
      <div className="min-w-0 flex-1 space-y-1">
        <div className="font-medium text-amber">
          {stall.scope === "tool" && stall.tool
            ? tr("策略停滞提示 · 同一工具连续失败 {0} 次", stall.toolStreak)
            : tr("策略停滞提示 · 连续失败 {0} 次", stall.globalStreak)}
        </div>
        {stall.tool && (
          <div className="font-mono text-[9.5px] text-tx3">
            {toolMeta(stall.tool).label} ({stall.tool})
          </div>
        )}
        {stall.suggestedPivot && <p className="text-tx2">{stall.suggestedPivot}</p>}
      </div>
    </section>
  );
}

function ValidationReportCard({ runId, report }: { runId: string; report: TaskValidationReport }) {
  return (
    <section
      aria-label={tr("证据核验报告")}
      className={cn(
        "space-y-2 rounded-lg border p-2.5 text-[10.5px]",
        report.ok
          ? "border-teal/35 bg-teal/[0.04]"
          : "border-amber/40 bg-amber/[0.05]",
      )}
    >
      <div className="flex items-center justify-between gap-2">
        <div className="flex items-center gap-1.5">
          <ShieldCheck
            size={13}
            className={report.ok ? "shrink-0 text-teal" : "shrink-0 text-amber"}
            aria-hidden="true"
          />
          <h4 className="font-medium text-tx">{tr("证据核验报告")}</h4>
        </div>
        <span
          className={cn(
            "shrink-0 rounded-md border px-1.5 py-0.5 font-mono text-[9.5px]",
            report.ok
              ? "border-teal/30 bg-teal/10 text-teal"
              : "border-amber/35 bg-amber/10 text-amber",
          )}
        >
          {report.ok ? tr("校验通过") : tr("校验未通过")} · {report.passed}/{report.total}
        </span>
      </div>
      {report.issue && <p className="text-[10px] text-amber">{report.issue}</p>}
      {report.checks.length > 0 && (
        <ul className="space-y-1.5">
          {report.checks.map((chk, idx) => (
            <li
              key={`${chk.name}-${idx}`}
              className="rounded-md border border-line/70 bg-bg/65 px-2 py-1.5"
            >
              <div className="flex items-start gap-1.5">
                {chk.passed ? (
                  <CheckCircle2 size={12} className="mt-0.5 shrink-0 text-teal" aria-hidden="true" />
                ) : (
                  <XCircle size={12} className="mt-0.5 shrink-0 text-danger" aria-hidden="true" />
                )}
                <div className="min-w-0 flex-1">
                  <div className="flex flex-wrap items-center gap-1">
                    <span className="font-medium text-tx">{chk.name || tr("检查项 {0}", idx + 1)}</span>
                    {!chk.required && (
                      <span className="rounded bg-panel2 px-1 py-px text-[9px] text-tx3">
                        {tr("非必选")}
                      </span>
                    )}
                    {chk.evidenceToolCallId && (
                      <button
                        type="button"
                        onClick={() => useUi.getState().focusToolCall(runId, chk.evidenceToolCallId)}
                        className="ml-auto shrink-0 rounded border border-accent/30 bg-accent/8 px-1.5 py-px font-mono text-[9px] text-accent hover:bg-accent/16"
                      >
                        {tr("查看调用")}
                      </button>
                    )}
                  </div>
                  {chk.evidence && (
                    <p className="mt-0.5 text-[10px] leading-relaxed text-tx2">{chk.evidence}</p>
                  )}
                  {chk.issue && (
                    <p className="mt-0.5 text-[10px] leading-relaxed text-danger">{chk.issue}</p>
                  )}
                </div>
              </div>
            </li>
          ))}
        </ul>
      )}
    </section>
  );
}

function ToolDagScheduleCard({ runId, batches }: { runId: string; batches: ToolPlanBatch[] }) {
  const latest = batches[batches.length - 1];
  const waves = useMemo(() => {
    if (!latest) return [];
    const grouped = new Map<number, ToolPlanBatch["edges"]>();
    for (const edge of latest.edges) {
      const list = grouped.get(edge.wave) ?? [];
      list.push(edge);
      grouped.set(edge.wave, list);
    }
    return Array.from(grouped.entries()).sort((a, b) => a[0] - b[0]);
  }, [latest]);

  if (!latest || waves.length === 0) return null;

  return (
    <section
      aria-label={tr("最近工具 DAG 调度")}
      className="space-y-1.5 rounded-lg border border-line bg-panel2/40 p-2.5 text-[10.5px]"
    >
      <div className="flex items-center justify-between gap-2">
        <div className="flex items-center gap-1.5">
          <Layers size={12} className="shrink-0 text-accent" aria-hidden="true" />
          <h4 className="font-medium text-tx">{tr("最近工具 DAG 调度")}</h4>
        </div>
        <span className="font-mono text-[9.5px] text-tx3">
          {tr("{0} 波 · {1} 个调用", waves.length, latest.edges.length)}
        </span>
      </div>
      <div className="space-y-1">
        {waves.map(([waveIdx, edges]) => (
          <div key={waveIdx} className="flex items-start gap-1.5 rounded-md bg-bg/55 px-2 py-1">
            <span className="mt-0.5 shrink-0 font-mono text-[9px] text-tx3">
              W{waveIdx + 1}
              {edges.length > 1 ? ` ×${edges.length}` : ""}
            </span>
            <div className="flex min-w-0 flex-1 flex-wrap gap-1">
              {edges.map((edge) => (
                <button
                  key={edge.id}
                  type="button"
                  onClick={() => useUi.getState().focusToolCall(runId, edge.id)}
                  title={
                    edge.resources.length > 0
                      ? `${edge.tool} · ${edge.resources.join(", ")}`
                      : edge.tool
                  }
                  className="inline-flex items-center gap-1 rounded border border-line bg-panel px-1.5 py-0.5 text-[9.5px] text-tx2 hover:border-accent/40 hover:text-tx"
                >
                  <span>{toolMeta(edge.tool).label}</span>
                  {edge.dependsOn.length > 0 && (
                    <span className="font-mono text-[8.5px] text-amber">
                      ←{edge.dependsOn.length}
                    </span>
                  )}
                </button>
              ))}
            </div>
          </div>
        ))}
      </div>
    </section>
  );
}

export function TaskProgress({ runId }: { runId: string }) {
  const status = useEvents((s) => s.byRun[runId]?.status ?? "idle");
  const workflowPlan = useEvents((s) => s.byRun[runId]?.workflowPlan ?? null);
  const workflowStall = useEvents((s) => s.byRun[runId]?.workflowStall ?? null);
  const validationReport = useEvents((s) => s.byRun[runId]?.validationReport ?? null);
  const toolPlans = useEvents((s) => s.byRun[runId]?.toolPlans);
  const planRounds = useEvents((s) => s.byRun[runId]?.planRounds);
  const checkpoint = useEvents((s) => s.byRun[runId]?.checkpoint ?? null);
  const turnsLen = useEvents((s) => s.byRun[runId]?.turns.length ?? 0);
  const historyTotalRounds = useEvents((s) => s.byRun[runId]?.historyWindow?.totalRounds ?? 0);
  const hasMoreHistory = useEvents((s) => Boolean(s.byRun[runId]?.historyWindow?.hasMore));
  const remainingRounds = useEvents((s) => s.byRun[runId]?.historyWindow?.remainingRounds ?? 0);
  const loadingOlder = useEvents((s) => Boolean(s.byRun[runId]?.loadingOlder));
  const safeToolPlans = toolPlans ?? [];
  const rounds = useMemo<PlanRound[]>(() => {
    if (planRounds?.length) return planRounds;
    const turns = useEvents.getState().byRun[runId]?.turns ?? [];
    const users = turns.filter((turn) => turn.role === "user");
    return users.map((turn, idx) => ({
      index: idx + 1,
      goal: turn.text,
      startedAt: turn.ts,
      endedAt: 0,
      status: idx === users.length - 1 ? status : "completed",
      toolCount: 0,
      checkpoints: idx === users.length - 1 && checkpoint ? [checkpoint] : [],
    }));
  }, [runId, planRounds, turnsLen, checkpoint, status]);

  const [expanded, setExpanded] = useState<Record<number, boolean>>({});
  const latestIndex = rounds[rounds.length - 1]?.index ?? 0;

  useEffect(() => {
    setExpanded({});
  }, [runId]);

  useEffect(() => {
    if (latestIndex > 0) {
      setExpanded((prev) => ({ ...prev, [latestIndex]: true }));
    }
  }, [latestIndex]);

  const toggleRound = (index: number) => {
    setExpanded((prev) => ({ ...prev, [index]: !(prev[index] ?? index === latestIndex) }));
  };

  const totalRounds = Math.max(rounds.length, historyTotalRounds);
  const hasAnyStructuredPlan = Boolean(workflowPlan?.steps?.length || workflowStall || validationReport || safeToolPlans.length);

  return (
    <div className="flex flex-col gap-2.5 [overflow-wrap:anywhere]">
      <div className="flex items-center justify-between gap-2 px-1 py-1 text-[11px]">
        <div className="flex items-center gap-1.5">
          <h3 className="font-medium text-tx2">{tr("任务计划与进度")}</h3>
          {totalRounds > 0 && (
            <span className="font-mono text-[10px] text-tx3">· {tr("共 {0} 轮", totalRounds)}</span>
          )}
        </div>
        <span className={statusPillCls(status)}>{statusLabel(status)}</span>
      </div>

      {workflowStall && <WorkflowStallCard stall={workflowStall} />}
      {workflowPlan && workflowPlan.steps.length > 0 && (
        <WorkflowPlanSection runId={runId} plan={workflowPlan} status={status} />
      )}
      {validationReport && <ValidationReportCard runId={runId} report={validationReport} />}
      {safeToolPlans.length > 0 && <ToolDagScheduleCard runId={runId} batches={safeToolPlans} />}

      {hasMoreHistory && (
        <div className="flex items-center justify-between gap-2 rounded-md border border-line bg-panel2/70 px-2 py-1.5 text-[10px] text-tx3">
          <span className="truncate">{tr("还有 {0} 轮更早历史未加载", remainingRounds)}</span>
          <button
            type="button"
            disabled={loadingOlder}
            onClick={() => void loadOlderHistory(runId, { loadAll: true })}
            className="shrink-0 rounded border border-line-strong bg-panel px-1.5 py-0.5 text-[10px] text-tx2 hover:border-accent/40 hover:text-tx disabled:opacity-50"
          >
            {loadingOlder ? tr("加载中…") : tr("加载全部")}
          </button>
        </div>
      )}

      {rounds.length === 0 && !hasAnyStructuredPlan ? (
        <p className="px-1 text-[11px] leading-relaxed text-tx3">
          {runId ? tr("本轮暂无已记录的任务检查点。") : tr("发起任务后，这里会按轮次记录任务目标、工具调用与阶段检查点。")}
        </p>
      ) : rounds.length > 0 ? (
        <div className="flex flex-col gap-2">
          {rounds.map((round) => {
            const isLatest = round.index === latestIndex;
            const isOpen = expanded[round.index] ?? isLatest;
            const latestCp = round.checkpoints[round.checkpoints.length - 1];
            const activeRound = isLatest && (round.status === "running" || round.status === "waiting_for_human");
            return (
              <section
                key={round.index}
                className={cn(
                  "overflow-hidden rounded-lg border bg-panel2/50 transition-colors",
                  activeRound ? "border-accent/35 bg-accent/5" : "border-line"
                )}
              >
                <button
                  type="button"
                  aria-expanded={isOpen}
                  onClick={() => toggleRound(round.index)}
                  className="flex w-full flex-col gap-1.5 px-2.5 py-2 text-left hover:bg-accent/6"
                >
                  <div className="flex w-full items-center gap-1.5 text-[10px]">
                    {isOpen
                      ? <ChevronDown size={12} className="shrink-0 text-tx3" aria-hidden="true" />
                      : <ChevronRight size={12} className="shrink-0 text-tx3" aria-hidden="true" />}
                    <span className="font-medium text-tx">{tr("第 {0} 轮", round.index)}</span>
                    <span className={statusPillCls(round.status)}>{statusLabel(round.status)}</span>
                    <span className="ml-auto flex items-center gap-1.5 font-mono text-[9.5px] text-tx3">
                      {round.toolCount > 0 && <span>{tr("{0} 次调用", round.toolCount)}</span>}
                      {round.checkpoints.length > 0 && <span>{tr("{0} 个检查点", round.checkpoints.length)}</span>}
                      {round.startedAt > 0 && <span>{fmtTime(round.startedAt)}</span>}
                    </span>
                  </div>
                  {!isOpen && (
                    <div className="pl-[18px]">
                      <p className="line-clamp-2 text-[11px] leading-snug text-tx2">{round.goal}</p>
                      {latestCp?.label && (
                        <p className="mt-1 truncate text-[10px] text-teal">{latestCp.label}</p>
                      )}
                    </div>
                  )}
                </button>
                {isOpen && (
                  <div className="space-y-2.5 border-t border-line px-2.5 py-2">
                    <section>
                      <h4 className="mb-1 text-[9.5px] font-medium text-tx3">
                        {isLatest ? tr("当前任务目标") : tr("任务目标")}
                      </h4>
                      <p className="whitespace-pre-wrap text-[11.5px] leading-relaxed text-tx">{round.goal}</p>
                    </section>
                    {round.checkpoints.length > 0 ? (
                      <div className="space-y-2">
                        {round.checkpoints.map((cp, idx) => (
                          <CheckpointDetail
                            key={`${cp.savedAt}-${idx}`}
                            checkpoint={cp}
                            showNext={idx === round.checkpoints.length - 1 && round.status !== "completed"}
                          />
                        ))}
                      </div>
                    ) : (
                      <p className="text-[10.5px] leading-relaxed text-tx3">
                        {activeRound
                          ? tr("本轮暂无已记录的任务检查点。")
                          : round.toolCount > 0
                            ? tr("本轮共执行 {0} 次工具调用，未记录阶段检查点。", round.toolCount)
                            : tr("本轮未记录阶段检查点。")}
                      </p>
                    )}
                  </div>
                )}
              </section>
            );
          })}
        </div>
      ) : null}
    </div>
  );
}

export function extractEvidenceIds(value: unknown): string[] {
  const found = new Set<string>();
  const addId = (raw: unknown) => {
    if (typeof raw !== "string") return;
    const clean = raw.trim();
    if (clean && clean.length <= 120) found.add(clean);
  };
  const visit = (node: unknown, depth: number) => {
    if (!node || depth > 3 || found.size >= 4) return;
    if (Array.isArray(node)) {
      for (const item of node.slice(0, 20)) visit(item, depth + 1);
      return;
    }
    if (typeof node === "object") {
      for (const [k, v] of Object.entries(node as Record<string, unknown>)) {
        if (k === "evidence_id" || k === "detail_evidence_id") addId(v);
        else if (typeof v === "object" && v !== null) visit(v, depth + 1);
      }
    }
  };
  if (typeof value === "string") {
    try {
      visit(JSON.parse(value), 0);
    } catch {
      const re = /"(?:detail_)?evidence_id"\s*:\s*"([^"\\]+)"/g;
      let match: RegExpExecArray | null;
      while ((match = re.exec(value)) !== null && found.size < 4) {
        addId(match[1]);
      }
    }
  } else {
    visit(value, 0);
  }
  return Array.from(found);
}

function ToolDetail({ runId, label, value }: { runId: string; label: string; value: unknown }) {
  const text = formatJson(value);
  const evidenceIds = useMemo(() => extractEvidenceIds(value), [value]);
  const copy = async () => {
    const copied = await copyText(text).catch(() => false);
    toast(copied ? tr("已复制{0}", label) : tr("复制失败"), !copied);
  };
  return (
    <>
      <div className="flex flex-wrap items-center justify-between gap-1.5 border-y border-line px-2 py-1 text-[10px] text-tx3">
        <span>{label}</span>
        <div className="flex items-center gap-2">
          {runId &&
            evidenceIds.map((eid) => (
              <button
                key={eid}
                type="button"
                title={eid}
                onClick={() => useUi.getState().openEvidence(runId, eid)}
                className="inline-flex items-center gap-1 rounded border border-accent/30 bg-accent/8 px-1.5 py-px text-[9.5px] font-medium text-accent hover:bg-accent/16"
              >
                <FileSearch size={10} aria-hidden="true" />
                {tr("打开证据")}
              </button>
            ))}
          <button type="button" onClick={copy} className="inline-flex items-center gap-1 hover:text-tx">
            <Copy size={10} />{tr("复制{0}", label)}
          </button>
        </div>
      </div>
      <pre className="max-h-[220px] overflow-auto whitespace-pre-wrap break-all p-2 font-mono text-[10px] leading-relaxed text-tx2">{text}</pre>
    </>
  );
}

function formatJson(value: unknown): string {
  if (typeof value !== "string") return JSON.stringify(value ?? {}, null, 2);
  try {
    return JSON.stringify(JSON.parse(value), null, 2);
  } catch {
    return value;
  }
}
