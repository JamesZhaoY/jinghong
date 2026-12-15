import { tr } from "@/i18n";
import { useCallback, useEffect, useLayoutEffect, useMemo, useRef, useState, useSyncExternalStore } from "react";
import { ChevronDown, ChevronRight, GitBranch, ListTree, Gauge, Copy, Check, ArrowRight, ArrowDown, Radio } from "lucide-react";
import { cn } from "@/components/ui/cn";
import { useUi } from "@/stores/ui";
import { fmtMs, describeTool, toolMeta, summarizeResult } from "./toolMeta";
import { getJournal, subscribeJournal } from "./toolJournal";
import { flattenTools } from "./eventsView";
import { toast } from "@/stores/toast";
import { useRunSlice, type PlanRound, type TaskCheckpoint } from "@/stores/events";
import { useTurnViews } from "./eventsView";
import { loadOlderHistory } from "./runHistory";
import { copyText, fmtTime } from "@/lib/format";
import { RunElapsed } from "./RunElapsed";

type Tab = "exec" | "plan" | "usage";

const TABS: Array<{ id: Tab; label: string; icon: typeof ListTree }> = [
  { id: "exec", get label() { return tr("执行"); }, icon: ListTree },
  { id: "plan", get label() { return tr("计划"); }, icon: GitBranch },
  { id: "usage", get label() { return tr("用量"); }, icon: Gauge },
];

function fmtTokens(n: number) {
  if (!n) return "0";
  if (n < 1000) return String(n);
  return `${(n / 1000).toFixed(1)}k`;
}

export function ChatInspector({ sheet = false }: { sheet?: boolean }) {
  const runId = useUi((s) => s.inspectorRunId || s.activeRunId);
  const toggleInspector = useUi((s) => s.toggleInspector);
  const setMobileInspectorOpen = useUi((s) => s.setMobileInspectorOpen);
  const focusedTool = useUi((s) => s.focusedTool);
  const clearFocusedTool = useUi((s) => s.clearFocusedTool);
  const inspectorTabRequest = useUi((s) => s.inspectorTabRequest);
  const clearInspectorTabRequest = useUi((s) => s.clearInspectorTabRequest);
  const [tab, setTab] = useState<Tab>(() =>
    inspectorTabRequest && (!inspectorTabRequest.runId || inspectorTabRequest.runId === runId)
      ? inspectorTabRequest.tab
      : "exec"
  );
  const subscribe = useCallback((notify: () => void) => subscribeJournal((id) => {
    if (id === runId) notify();
  }), [runId]);
  const events = useSyncExternalStore(subscribe, () => getJournal(runId));
  const [focusId, setFocusId] = useState("");
  const [openId, setOpenId] = useState("");
  const [following, setFollowing] = useState(true);
  const listRef = useRef<HTMLDivElement>(null);
  const slice = useRunSlice(runId);
  const { turns, usage } = useTurnViews(runId);
  const hasMoreHistory = Boolean(slice?.historyWindow?.hasMore);
  const remainingRounds = slice?.historyWindow?.remainingRounds ?? 0;
  const loadingOlder = Boolean(slice?.loadingOlder);

  useLayoutEffect(() => {
    setOpenId("");
    setFocusId("");
    setFollowing(true);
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
    setFollowing(false);
    setFocusId(focusedTool.callId);
    setOpenId(focusedTool.callId);
    clearFocusedTool();
  }, [focusedTool, runId, clearFocusedTool]);

  const timeline = useMemo(() => {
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
  }, [events, turns]);
  const counts = useMemo(() => {
    const totals = { running: 0, ok: 0, fail: 0, skipped: 0 };
    for (const entry of timeline) totals[entry.status] += 1;
    return totals;
  }, [timeline]);

  useLayoutEffect(() => {
    const list = listRef.current;
    if (tab === "exec" && following && list) list.scrollTop = list.scrollHeight;
  }, [tab, following, timeline, runId]);

  useLayoutEffect(() => {
    if (tab !== "exec" || !focusId) return;
    document.getElementById(`ev-${focusId}`)?.scrollIntoView({ block: "nearest" });
  }, [tab, focusId]);

  return (
    <aside aria-label={tr("会话执行记录")} className="flex h-full min-h-0 min-w-0 flex-col border-l border-line bg-panel">
      <div className="flex h-12 flex-none items-center gap-1 border-b border-line px-2.5">
        <div role="tablist" aria-label={tr("执行检查器视图")} className="flex flex-1 gap-px">
          {TABS.map((t) => {
            const Icon = t.icon;
            return (
              <button
                key={t.id}
                type="button"
                role="tab"
                aria-selected={tab === t.id}
                onClick={() => setTab(t.id)}
                className={cn(
                  "inline-flex h-[25px] items-center gap-1 rounded-md px-2 text-[10.5px] transition-colors",
                  tab === t.id ? "bg-accent/12 text-tx" : "text-tx3 hover:text-tx2"
                )}
              >
                <Icon size={12} strokeWidth={1.7} />
                {t.label}
              </button>
            );
          })}
        </div>
        <button
          type="button"
          aria-label={tr("收起检查器")}
          title={tr("收起检查器")}
          onClick={() => sheet ? setMobileInspectorOpen(false) : toggleInspector()}
          className="grid h-[26px] w-[26px] place-items-center rounded-md text-tx3 hover:bg-accent/10 hover:text-tx"
        >
          <ChevronRight size={14} strokeWidth={1.8} />
        </button>
      </div>

      {tab === "exec" && (
        <>
          <section aria-label={tr("执行记录概览")} className="shrink-0 border-b border-line bg-panel px-3 py-2">
            <div className="flex flex-wrap items-center justify-between gap-x-2 gap-y-1 text-[10.5px] text-tx2">
              <h3 className="font-medium">{tr("执行记录概览")} · {tr("{0} 次调用", timeline.length)}</h3>
              {runId && <RunElapsed runId={runId} />}
            </div>
            <div className="mt-1 flex flex-wrap items-center gap-x-2 gap-y-1 text-[10px]">
              <span className="text-accent">{tr("运行")} {counts.running}</span>
              <span className="text-teal">{tr("完成")} {counts.ok}</span>
              <span className="text-danger">{tr("异常")} {counts.fail}</span>
              {counts.skipped > 0 && <span className="text-amber">{tr("跳过")} {counts.skipped}</span>}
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
                  className="shrink-0 rounded border border-line-strong bg-panel px-1.5 py-0.5 text-[10px] text-tx2 hover:border-accent/40 hover:text-tx disabled:opacity-50"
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
            {timeline.map((ev, i) => {
              const meta = toolMeta(ev.name);
              const target = describeTool(ev.name, ev.args);
              const sum = summarizeResult(ev.name, ev.resultPreview);
              const open = openId === ev.callId;
              const statusText = ev.status === "skipped"
                ? tr("已跳过")
                : ev.status === "running"
                  ? tr("执行中")
                  : ev.status === "fail" && sum.ok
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
                          ev.status === "ok" && "bg-teal",
                          ev.status === "fail" && "bg-danger",
                          ev.status === "skipped" && "bg-amber"
                        )}
                      />
                      <span className="mt-0.5 w-px flex-1 bg-line" style={{ minHeight: 10 }} />
                    </span>
                    <span className="min-w-0 flex-1">
                      <span className="flex items-center gap-1.5">
                        <span className="truncate text-[11px] font-medium text-tx/90">{meta.label || ev.name}</span>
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
                      {ev.repeatFailure && <p className="px-2 py-1 text-[10px] text-danger">{tr("重复失败熔断")}</p>}
                      <ToolDetail label={tr("参数")} value={ev.args} />
                      {ev.resultPreview && <ToolDetail label={tr("结果")} value={ev.resultPreview} />}
                    </div>
                  )}
                </div>
              );
            })}
          </div>
        </>
      )}

      {tab !== "exec" && <div className="min-h-0 flex-1 overflow-auto p-2 pb-3.5">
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

function TaskProgress({ runId }: { runId: string }) {
  const slice = useRunSlice(runId);
  const status = slice?.status ?? "idle";
  const rounds = useMemo<PlanRound[]>(() => {
    if (slice?.planRounds?.length) return slice.planRounds;
    const users = (slice?.turns ?? []).filter((turn) => turn.role === "user");
    return users.map((turn, idx) => ({
      index: idx + 1,
      goal: turn.text,
      startedAt: turn.ts,
      endedAt: 0,
      status: idx === users.length - 1 ? status : "completed",
      toolCount: 0,
      checkpoints: idx === users.length - 1 && slice?.checkpoint ? [slice.checkpoint] : [],
    }));
  }, [slice?.planRounds, slice?.turns, slice?.checkpoint, status]);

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

  const totalRounds = Math.max(rounds.length, slice?.historyWindow?.totalRounds ?? 0);
  const hasMoreHistory = Boolean(slice?.historyWindow?.hasMore);
  const remainingRounds = slice?.historyWindow?.remainingRounds ?? 0;
  const loadingOlder = Boolean(slice?.loadingOlder);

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

      {rounds.length === 0 ? (
        <p className="px-1 text-[11px] leading-relaxed text-tx3">
          {runId ? tr("本轮暂无已记录的任务检查点。") : tr("发起任务后，这里会按轮次记录任务目标、工具调用与阶段检查点。")}
        </p>
      ) : (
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
      )}
    </div>
  );
}

function ToolDetail({ label, value }: { label: string; value: unknown }) {
  const text = formatJson(value);
  const copy = async () => {
    const copied = await copyText(text).catch(() => false);
    toast(copied ? tr("已复制{0}", label) : tr("复制失败"), !copied);
  };
  return (
    <>
      <div className="flex items-center justify-between border-y border-line px-2 py-1 text-[10px] text-tx3">
        <span>{label}</span>
        <button type="button" onClick={copy} className="inline-flex items-center gap-1 hover:text-tx">
          <Copy size={10} />{tr("复制{0}", label)}
        </button>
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
