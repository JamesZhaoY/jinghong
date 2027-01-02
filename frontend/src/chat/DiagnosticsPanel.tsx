import { tr } from "@/i18n";
import { useLocale } from "@/i18n/locale";
import { useEffect, useMemo, useRef, useState } from "react";
import {
  Activity,
  AlertTriangle,
  Bot,
  ChevronDown,
  ChevronRight,
  Clock,
  Database,
  History,
  Loader2,
  RefreshCw,
  ShieldCheck,
  Wrench,
} from "lucide-react";
import { ApiError, get } from "@/lib/api";
import type { DiagnosticItem, DiagnosticsOutcome, DiagnosticsResponse } from "@/lib/types";
import { cn } from "@/components/ui/cn";
import { useEvents } from "@/stores/events";
import { events, type ServerMessage } from "@/lib/ws";
import { fmtDay, fmtTime } from "@/lib/format";
import { fmtMs } from "./toolMeta";
import {
  buildRunStatusMatrix,
  formatCostUsd,
  formatDiagnosticTokens,
  normalizeDiagnosticStatus,
  summarizeDiagnostics,
  type CategoryStatus,
  type PhaseState,
} from "./diagnosticsModel";

const DIAG_LIMIT = 100;
export const DIAGNOSTICS_REFRESH_DEBOUNCE_MS = 1300;
export const DIAGNOSTICS_FALLBACK_POLL_MS = 30_000;

const DIAGNOSTICS_WS_AGENT_KINDS = new Set([
  "tool_end",
  "tool_result",
  "step_end",
  "status_change",
  "run_completed",
  "diagnostics_updated",
  "task_validation",
  "task_completion",
  "usage",
  "context_compacted",
]);

export function shouldRefreshDiagnosticsForWsMessage(
  msg: ServerMessage,
  runId: string,
  active: boolean,
): boolean {
  if (!runId) return false;
  if (msg.event === "diagnostics_updated") {
    const evRunId = String(msg.data?.run_id ?? "");
    return !evRunId || evRunId === runId;
  }
  if (msg.event === "ws:reconnected") {
    return active;
  }
  if (msg.event === "agent_event") {
    const evRunId = String(msg.data?.run_id ?? "");
    if (evRunId !== runId) return false;
    const kind = String(msg.data?.kind ?? "");
    if (!DIAGNOSTICS_WS_AGENT_KINDS.has(kind)) return false;
    return active || kind === "status_change" || kind === "run_completed" || kind === "diagnostics_updated";
  }
  return false;
}

export function createDiagnosticsDebouncedRefresh(
  onRefresh: () => void,
  delayMs = DIAGNOSTICS_REFRESH_DEBOUNCE_MS,
  isHidden: () => boolean = () => typeof document !== "undefined" && document.hidden,
) {
  let timer: ReturnType<typeof setTimeout> | undefined;
  let pendingWhileHidden = false;
  const cancel = () => {
    if (timer !== undefined) {
      clearTimeout(timer);
      timer = undefined;
    }
    pendingWhileHidden = false;
  };
  const schedule = () => {
    if (isHidden()) {
      pendingWhileHidden = true;
      return;
    }
    if (timer !== undefined) {
      clearTimeout(timer);
    }
    timer = setTimeout(() => {
      timer = undefined;
      if (isHidden()) {
        pendingWhileHidden = true;
        return;
      }
      pendingWhileHidden = false;
      onRefresh();
    }, delayMs);
  };
  const flushIfVisible = () => {
    if (!pendingWhileHidden || isHidden()) return;
    pendingWhileHidden = false;
    schedule();
  };
  return { schedule, cancel, flushIfVisible };
}

function tsLabel(ts: unknown): string {
  const n = Number(ts);
  if (!Number.isFinite(n) || n <= 0) return "—";
  return `${fmtDay(n)} ${fmtTime(n)}`;
}

function msLabel(value: unknown): string {
  if (value == null || value === "") return "—";
  const n = Number(value);
  if (!Number.isFinite(n) || n < 0) return "—";
  return fmtMs(n) || "0ms";
}

function numLabel(value: unknown): string {
  if (value == null || value === "") return "—";
  const n = Number(value);
  return Number.isFinite(n) ? String(n) : "—";
}

function statusLabel(value: unknown): string {
  switch (normalizeDiagnosticStatus(value)) {
    case "ok":
      return tr("正常");
    case "error":
      return tr("异常");
    case "cancelled":
      return tr("已取消");
    case "running":
      return tr("运行中");
    default:
      return String(value ?? "").trim() || tr("未知");
  }
}

function outcomeStatusLabel(value: unknown): string {
  const raw = String(value ?? "").trim();
  switch (raw) {
    case "running":
      return tr("执行中");
    case "waiting_for_human":
      return tr("等待人工");
    case "completed":
      return tr("已完成");
    case "validation_failed":
      return tr("待核验");
    case "stopped":
      return tr("已停止");
    case "error":
      return tr("执行中断");
    default:
      return statusLabel(raw);
  }
}

function outcomeStatusClass(value: unknown): string {
  const raw = String(value ?? "").trim();
  if (raw === "completed") return "text-teal";
  if (raw === "running") return "text-accent";
  if (raw === "waiting_for_human" || raw === "validation_failed") return "text-amber";
  if (raw === "error") return "text-danger";
  if (raw === "stopped") return "text-tx3";
  return statusTextClass(raw);
}

function phaseLabel(phase: unknown): string {
  const raw = String(phase ?? "").trim();
  if (!raw) return tr("未标注阶段");
  const lower = raw.toLowerCase();
  if (/(human|hitl|wait|approval|confirm)/.test(lower)) return tr("人工中断");
  if (/(persist|storage|save|checkpoint|sqlite|database|\bdb\b)/.test(lower)) return tr("持久化");
  if (/(valid|verify|accept|check)/.test(lower)) return tr("验收");
  if (/(tool|function|action|browser|sandbox|script)/.test(lower)) return tr("工具");
  if (/^title$/.test(lower)) return tr("标题生成");
  if (lower === "compact") return tr("上下文压缩");
  if (lower === "vision") return tr("视觉识别");
  if (/(model|llm|chat|generate|completion|stream|plan|summary|utility|probe|execute|observe|act)/.test(lower)) {
    return tr("模型");
  }
  return raw;
}

function phaseIcon(phase: unknown) {
  const label = phaseLabel(phase);
  if (label === tr("模型")) return Bot;
  if (label === tr("工具")) return Wrench;
  if (label === tr("验收")) return ShieldCheck;
  if (label === tr("持久化")) return Database;
  if (label === tr("人工中断")) return History;
  return Activity;
}

function statusDotClass(status: unknown): string {
  switch (normalizeDiagnosticStatus(status)) {
    case "ok":
      return "bg-teal";
    case "error":
      return "bg-danger";
    case "cancelled":
      return "bg-amber";
    case "running":
      return "bg-accent";
    default:
      return "bg-tx3";
  }
}

function statusTextClass(status: unknown): string {
  switch (normalizeDiagnosticStatus(status)) {
    case "ok":
      return "text-teal";
    case "error":
      return "text-danger";
    case "cancelled":
      return "text-amber";
    case "running":
      return "text-accent";
    default:
      return "text-tx3";
  }
}

const STATE_TONE: Record<PhaseState, string> = {
  ok: "border-teal/25 bg-teal/10 text-teal",
  error: "border-danger/30 bg-danger/10 text-danger",
  cancelled: "border-amber/30 bg-amber/10 text-amber",
  running: "border-accent/25 bg-accent/10 text-accent",
  waiting: "border-amber/30 bg-amber/10 text-amber",
  none: "border-line bg-panel2 text-tx3",
};

function stateLabel(state: PhaseState, human = false): string {
  if (human) {
    if (state === "waiting") return tr("等待人工");
    if (state === "cancelled") return tr("人为中断");
    if (state === "none") return tr("无人工中断");
    if (state === "running") return tr("人工处理中");
    return statusLabel(state);
  }
  switch (state) {
    case "ok":
      return tr("正常");
    case "error":
      return tr("异常");
    case "cancelled":
      return tr("已取消");
    case "running":
      return tr("运行中");
    case "waiting":
      return tr("等待人工");
    default:
      return tr("未记录");
  }
}

function StatTile({ label, value }: { label: string; value: string }) {
  return (
    <div className="min-w-0 rounded-md border border-line/80 bg-bg/60 px-2 py-1.5">
      <div className="truncate text-[9px] text-tx3">{label}</div>
      <div className="mt-0.5 truncate font-mono text-[11px] text-tx" title={value}>{value}</div>
    </div>
  );
}

function StatusMatrixRow({
  icon: Icon,
  label,
  status,
  detail,
  human = false,
}: {
  icon: typeof Bot;
  label: string;
  status: CategoryStatus;
  detail: string;
  human?: boolean;
}) {
  return (
    <div
      className="flex items-start gap-2 rounded-md border border-line/70 bg-bg/55 px-2 py-1.5"
      data-status-category={status.category}
      data-status-state={status.state}
    >
      <Icon size={12} strokeWidth={1.8} className="mt-0.5 shrink-0 text-tx3" aria-hidden="true" />
      <div className="min-w-0 flex-1">
        <div className="flex items-center gap-1.5">
          <span className="text-[10px] font-medium text-tx">{label}</span>
          <span className={cn("ml-auto shrink-0 rounded border px-1.5 py-px text-[9px] font-medium", STATE_TONE[status.state])}>
            {stateLabel(status.state, human)}
          </span>
        </div>
        <p className="mt-0.5 truncate text-[9px] text-tx3" title={detail}>{detail}</p>
      </div>
    </div>
  );
}

function DiagnosticDetailGrid({ item }: { item: DiagnosticItem }) {
  const rows: Array<[string, string]> = [
    [tr("记录 ID"), item.id || "—"],
    [tr("阶段"), item.phase ? `${phaseLabel(item.phase)} (${item.phase})` : "—"],
    [tr("步骤"), item.step == null || item.step === "" ? "—" : String(item.step)],
    [tr("供应商"), item.provider || "—"],
    [tr("模型"), item.model || "—"],
    [tr("协议"), item.protocol || "—"],
    [tr("状态"), statusLabel(item.status)],
    [tr("开始时间"), tsLabel(item.started_at)],
    [tr("耗时"), msLabel(item.duration_ms)],
    [tr("首字延迟"), item.first_token_ms == null ? "—" : msLabel(item.first_token_ms)],
    [tr("重试"), numLabel(item.retries)],
    [tr("HTTP 状态"), item.http_status == null ? "—" : String(item.http_status)],
    [tr("错误分类"), item.error_kind || "—"],
    [tr("输入 tokens"), formatDiagnosticTokens(item.prompt_tokens)],
    [tr("输出 tokens"), formatDiagnosticTokens(item.completion_tokens)],
    [tr("缓存 tokens"), formatDiagnosticTokens(item.cached_tokens)],
    [
      tr("估算 tokens"),
      typeof item.estimated_tokens === "number"
        ? formatDiagnosticTokens(item.estimated_tokens)
        : item.estimated_tokens === true
          ? tr("是")
          : "—",
    ],
    [tr("费用"), formatCostUsd(item.cost_usd)],
  ];
  return (
    <dl className="grid grid-cols-[76px_minmax(0,1fr)] gap-x-2 gap-y-1 border-t border-line/70 bg-bg/50 px-2 py-1.5 text-[9.5px]">
      {rows.map(([key, value]) => (
        <div key={key} className="contents">
          <dt className="text-tx3">{key}</dt>
          <dd className="min-w-0 break-all font-mono text-tx2">{value}</dd>
        </div>
      ))}
    </dl>
  );
}

export function DiagnosticsPanel({ runId }: { runId: string }) {
  useLocale();
  const status = useEvents((s) => s.byRun[runId]?.status ?? "idle");
  const stopReasonCode = useEvents((s) => s.byRun[runId]?.stopReason?.code);
  const validationReport = useEvents((s) => s.byRun[runId]?.validationReport ?? null);
  const toolsRevision = useEvents((s) => s.byRun[runId]?.toolsRevision ?? 0);
  const turnsLen = useEvents((s) => s.byRun[runId]?.turns.length ?? 0);
  const [items, setItems] = useState<DiagnosticItem[]>([]);
  const [latest, setLatest] = useState<DiagnosticItem[]>([]);
  const [pending, setPending] = useState(false);
  const [total, setTotal] = useState(0);
  const [outcome, setOutcome] = useState<DiagnosticsOutcome | null>(null);
  const [offset, setOffset] = useState(0);
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState("");
  const [refreshTick, setRefreshTick] = useState(0);
  const [expandedId, setExpandedId] = useState("");
  const seqRef = useRef(0);

  const running = status === "running" || status === "waiting_for_human";
  const wasRunningRef = useRef(running);
  const previousRunIdRef = useRef(runId);

  useEffect(() => {
    seqRef.current += 1;
    setItems([]);
    setLatest([]);
    setPending(false);
    setTotal(0);
    setOutcome(null);
    setOffset(0);
    setLoading(false);
    setError("");
    setExpandedId("");
  }, [runId]);

  useEffect(() => {
    if (!runId) {
      setItems([]);
      setTotal(0);
      setOutcome(null);
      return;
    }
    const controller = new AbortController();
    const seq = ++seqRef.current;
    setLoading(true);
    setError("");
    get<DiagnosticsResponse>(
      `/api/agent/runs/${encodeURIComponent(runId)}/diagnostics?limit=${DIAG_LIMIT}&offset=${offset}`,
      controller.signal,
    )
      .then((data) => {
        if (seq !== seqRef.current) return;
        const list = Array.isArray(data?.items) ? data.items : [];
        setItems(list);
        setLatest(data?.latest_by_phase ?? list);
        setPending(data?.persist_pending === true);
        const rawTotal = Number(data?.total);
        setTotal(Number.isFinite(rawTotal) && rawTotal >= 0 ? rawTotal : list.length);
        setOutcome(data?.outcome ?? null);
      })
      .catch((err) => {
        if (controller.signal.aborted || seq !== seqRef.current) return;
        setError(err instanceof ApiError ? err.detail : tr("诊断记录读取失败"));
      })
      .finally(() => {
        if (seq === seqRef.current) setLoading(false);
      });
    return () => controller.abort();
  }, [runId, offset, refreshTick]);

  const shouldWatchDiagnostics = running || pending || outcome?.persisted === null;

  useEffect(() => {
    if (!runId) return;
    const debouncer = createDiagnosticsDebouncedRefresh(
      () => setRefreshTick((tick) => tick + 1),
      DIAGNOSTICS_REFRESH_DEBOUNCE_MS,
    );
    const onDiag = (e: Event) => {
      const detail = (e as CustomEvent<{ run_id?: string }>).detail;
      if (detail?.run_id && detail.run_id !== runId) return;
      debouncer.schedule();
    };
    const onVisibility = () => debouncer.flushIfVisible();
    const unsubWs = events.subscribe((msg) => {
      if (shouldRefreshDiagnosticsForWsMessage(msg, runId, shouldWatchDiagnostics)) {
        debouncer.schedule();
      }
    });
    window.addEventListener("jh:diagnostics-updated", onDiag);
    document.addEventListener("visibilitychange", onVisibility);
    return () => {
      unsubWs();
      window.removeEventListener("jh:diagnostics-updated", onDiag);
      document.removeEventListener("visibilitychange", onVisibility);
      debouncer.cancel();
    };
  }, [runId, shouldWatchDiagnostics]);

  useEffect(() => {
    if (!shouldWatchDiagnostics) return;
    const timer = window.setInterval(() => {
      if (typeof document !== "undefined" && document.hidden) return;
      setRefreshTick((tick) => tick + 1);
    }, DIAGNOSTICS_FALLBACK_POLL_MS);
    return () => window.clearInterval(timer);
  }, [runId, shouldWatchDiagnostics]);

  useEffect(() => {
    const wasRunning = wasRunningRef.current;
    const previousRunId = previousRunIdRef.current;
    wasRunningRef.current = running;
    previousRunIdRef.current = runId;
    if (previousRunId === runId && wasRunning && !running) {
      setRefreshTick((tick) => tick + 1);
    }
  }, [running, runId]);

  const summary = useMemo(() => summarizeDiagnostics(items), [items]);

  const toolCounts = useMemo(() => {
    let ok = 0;
    let fail = 0;
    let active = 0;
    let skipped = 0;
    const turns = useEvents.getState().byRun[runId]?.turns ?? [];
    for (const turn of turns) {
      for (const tool of turn.tools ?? []) {
        if (tool.status === "ok") ok += 1;
        else if (tool.status === "fail") fail += 1;
        else if (tool.status === "running") active += 1;
        else if (tool.status === "skipped") skipped += 1;
      }
    }
    return { ok, fail, running: active, skipped };
  }, [runId, toolsRevision, turnsLen]);

  const matrix = useMemo(
    () =>
      buildRunStatusMatrix(latest, {
        status,
        stopReasonCode,
        validationOk: validationReport ? validationReport.ok : null,
        validationPassed: validationReport?.passed,
        validationTotal: validationReport?.total,
        toolCounts,
        outcome,
      }),
    [latest, status, stopReasonCode, validationReport, toolCounts, outcome],
  );

  const page = Math.floor(offset / DIAG_LIMIT) + 1;
  const pageCount = Math.max(1, Math.ceil(total / DIAG_LIMIT));
  const from = total > 0 ? Math.min(total, offset + 1) : 0;
  const to = Math.min(total, offset + DIAG_LIMIT);
  const hasPrev = offset > 0;
  const hasNext = offset + DIAG_LIMIT < total;

  const modelDetail = (() => {
    const latest = matrix.model.latest;
    if (!latest) return tr("暂无模型调用记录");
    const parts = [latest.provider, latest.model, latest.protocol].filter(Boolean);
    return parts.length ? parts.join(" / ") : tr("{0} 条模型调用记录", matrix.model.total);
  })();

  const toolDetail = (() => {
    if (matrix.tool.total === 0) return tr("暂无工具调用记录");
    const parts = [
      matrix.tool.ok > 0 ? tr("成功 {0}", matrix.tool.ok) : "",
      matrix.tool.failed > 0 ? tr("异常 {0}", matrix.tool.failed) : "",
      matrix.tool.running > 0 ? tr("运行中 {0}", matrix.tool.running) : "",
    ].filter(Boolean);
    return parts.length ? parts.join(" · ") : tr("{0} 条工具记录", matrix.tool.total);
  })();

  const validationDetail = (() => {
    if (outcome?.validation === "passed") return tr("验收通过");
    if (outcome?.validation === "failed") return tr("验收未通过");
    if (outcome?.validation === "not_run") return tr("验收未运行");
    if (validationReport) return tr("通过 {0}/{1} 项检查", validationReport.passed, validationReport.total);
    if (matrix.validation.total > 0) return tr("{0} 条验收记录", matrix.validation.total);
    return tr("暂无验收记录");
  })();

  const persistDetail = (() => {
    if (outcome?.persisted === true) return tr("本轮已持久化");
    if (outcome?.persisted === false) return tr("持久化失败");
    if (outcome && outcome.persisted === null) return tr("持久化待确认");
    if (matrix.persist.total === 0) return tr("暂无持久化记录");
    return tr("{0} 条持久化记录", matrix.persist.total);
  })();

  const humanDetail = (() => {
    if (status === "waiting_for_human" || outcome?.status === "waiting_for_human") {
      return tr("等待人工输入或确认");
    }
    const stopCode = stopReasonCode || String(outcome?.stop_code ?? "").trim();
    if (stopCode === "user_stopped") return tr("用户手动停止");
    if (stopCode) return tr("非人为中断：{0}", stopCode);
    if (matrix.human.cancelled > 0) return tr("已取消 {0} 次", matrix.human.cancelled);
    return tr("无人工中断");
  })();

  if (!runId) {
    return (
      <div className="flex min-h-0 flex-1 items-center justify-center p-6 text-center text-[10.5px] leading-relaxed text-tx3">
        {tr("发起任务后，这里会显示各阶段诊断、耗时与用量。")}
      </div>
    );
  }

  return (
    <div className="flex min-h-0 min-w-0 flex-1 flex-col" data-diagnostics-panel data-diagnostics-run={runId}>
      <div className="min-h-0 flex-1 space-y-2 overflow-auto overscroll-contain p-2 pb-3.5">
        <section aria-label={tr("诊断统计")} className="rounded-lg border border-line bg-panel2/50 p-2.5">
          <div className="flex items-center gap-1.5">
            <Activity size={13} strokeWidth={1.8} className="shrink-0 text-accent" aria-hidden="true" />
            <h4 className="min-w-0 flex-1 truncate text-[10.5px] font-medium text-tx">{total > items.length ? tr("本页诊断统计") : tr("诊断统计")}</h4>
            <span className="shrink-0 font-mono text-[9px] text-tx3">{items.length}/{total}</span>
            <button
              type="button"
              aria-label={tr("刷新诊断")}
              title={tr("刷新诊断")}
              onClick={() => setRefreshTick((tick) => tick + 1)}
              className="grid h-6 w-6 shrink-0 place-items-center rounded text-tx3 hover:bg-accent/10 hover:text-tx"
            >
              <RefreshCw size={12} className={loading ? "animate-spin" : ""} strokeWidth={1.8} />
            </button>
          </div>
          <div className="mt-2 grid grid-cols-2 gap-1.5">
            <StatTile label={tr("总耗时")} value={summary.durationMs > 0 ? msLabel(summary.durationMs) : "—"} />
            <StatTile
              label={tr("首字均值")}
              value={summary.firstTokenAvgMs == null ? "—" : msLabel(summary.firstTokenAvgMs)}
            />
            <StatTile label={tr("重试次数")} value={String(summary.retries)} />
            <StatTile label={tr("估算费用")} value={formatCostUsd(summary.costUsd)} />
            <StatTile label={tr("Token 用量")} value={formatDiagnosticTokens(summary.totalTokens)} />
            <StatTile
              label={tr("成功 / 异常 / 取消 / 运行")}
              value={`${summary.ok}/${summary.error}/${summary.cancelled}/${summary.running}`}
            />
          </div>
          {(summary.promptTokens > 0 ||
            summary.completionTokens > 0 ||
            summary.cachedTokens > 0 ||
            summary.estimatedTokens > 0 ||
            summary.usageEstimated) && (
            <p className="mt-1.5 break-words font-mono text-[9px] text-tx3">
              {(summary.promptTokens > 0 || summary.completionTokens > 0 || summary.cachedTokens > 0) &&
                tr(
                  "输入 {0} · 输出 {1} · 缓存 {2}",
                  formatDiagnosticTokens(summary.promptTokens),
                  formatDiagnosticTokens(summary.completionTokens),
                  formatDiagnosticTokens(summary.cachedTokens),
                )}
              {summary.estimatedTokens > 0 && ` · ${tr("估算 {0}", formatDiagnosticTokens(summary.estimatedTokens))}`}
              {summary.usageEstimated && ` · ${tr("含估算用量")}`}
            </p>
          )}
          {summary.errorKinds.length > 0 && (
            <div className="mt-1.5 flex flex-wrap items-center gap-1">
              <span className="text-[9px] text-tx3">{tr("错误分类")}</span>
              {summary.errorKinds.map((entry) => (
                <span
                  key={entry.kind}
                  className="rounded border border-danger/30 bg-danger/10 px-1 py-px font-mono text-[8.5px] text-danger"
                >
                  {entry.kind} ×{entry.count}
                </span>
              ))}
            </div>
          )}
          {pending && <div role="status" className="mt-1.5 text-[10px] text-amber">{tr("诊断记录待写入，正在重试")}</div>}
          {outcome && (outcome.status || outcome.error_kind) && (
            <div className="mt-1.5 flex flex-wrap items-center gap-1 text-[9.5px]">
              <span className="text-tx3">{tr("诊断结论")}</span>
              {outcome.status && (
                <span className={cn("rounded border border-line bg-bg/70 px-1 py-px font-mono", outcomeStatusClass(outcome.status))}>
                  {outcomeStatusLabel(outcome.status)}
                </span>
              )}
              {outcome.error_kind && (
                <span className="rounded border border-danger/30 bg-danger/10 px-1 py-px font-mono text-danger">
                  {outcome.error_kind}
                </span>
              )}
            </div>
          )}
        </section>

        <section aria-label={tr("阶段状态")} className="rounded-lg border border-line bg-panel2/50 p-2.5">
          <div className="flex items-center justify-between gap-1.5">
            <h4 className="text-[10.5px] font-medium text-tx">{tr("阶段状态")}</h4>
            <span className="text-[9px] text-tx3">{tr("区分模型 / 工具 / 验收 / 持久化 / 人工中断")}</span>
          </div>
          <div className="mt-1.5 space-y-1">
            <StatusMatrixRow icon={Bot} label={tr("模型")} status={matrix.model} detail={modelDetail} />
            <StatusMatrixRow icon={Wrench} label={tr("工具")} status={matrix.tool} detail={toolDetail} />
            <StatusMatrixRow
              icon={ShieldCheck}
              label={tr("验收")}
              status={matrix.validation}
              detail={validationDetail}
            />
            <StatusMatrixRow icon={Database} label={tr("持久化")} status={matrix.persist} detail={persistDetail} />
            <StatusMatrixRow icon={History} label={tr("人工中断")} status={matrix.human} detail={humanDetail} human />
          </div>
        </section>

        {error && (
          <div className="flex items-start gap-1.5 rounded-md border border-danger/35 bg-danger/10 px-2 py-1.5 text-[10px] leading-relaxed text-danger">
            <AlertTriangle size={12} className="mt-0.5 shrink-0" aria-hidden="true" />
            <span className="min-w-0 flex-1 break-words">{error}</span>
            <button type="button" onClick={() => setRefreshTick((tick) => tick + 1)} className="shrink-0 underline">
              {tr("重试")}
            </button>
          </div>
        )}

        <div className="flex items-center justify-between gap-1.5 px-1 text-[9.5px] text-tx3">
          <span>{tr("诊断记录")}</span>
          <span className="font-mono">{tr("第 {0}-{1} 条，共 {2} 条", from, to, total)}</span>
        </div>

        {loading && items.length === 0 && (
          <div className="flex items-center justify-center gap-1.5 py-6 text-[10px] text-tx3">
            <Loader2 size={12} className="animate-spin text-accent" />
            {tr("加载中…")}
          </div>
        )}

        {!loading && !error && items.length === 0 && (
          <p className="px-1.5 py-6 text-center text-[10.5px] leading-relaxed text-tx3">
            {tr("还没有诊断记录。模型请求、工具调用与验收阶段都会记录在这里。")}
          </p>
        )}

        <div className="space-y-1.5">
          {items.map((item, index) => {
            const key = item.id || `${item.phase || "phase"}-${index}`;
            const open = expandedId === key;
            const prompt = Number(item.prompt_tokens) || 0;
            const completion = Number(item.completion_tokens) || 0;
            const cached = Number(item.cached_tokens) || 0;
            const estimated = typeof item.estimated_tokens === "number" ? item.estimated_tokens : 0;
            const hasTokens = prompt > 0 || completion > 0 || cached > 0 || estimated > 0 || item.estimated_tokens === true;
            const hasUsage = hasTokens || item.cost_usd != null;
            const PhaseIcon = phaseIcon(item.phase);
            return (
              <article
                key={key}
                data-diagnostic-id={item.id}
                className={cn(
                  "overflow-hidden rounded-lg border bg-panel2/40 transition-colors",
                  open ? "border-accent/40 bg-accent/5" : "border-line hover:border-accent/25",
                )}
              >
                <button
                  type="button"
                  aria-expanded={open}
                  onClick={() => setExpandedId(open ? "" : key)}
                  className="block w-full px-2 py-1.5 text-left"
                >
                  <div className="flex items-start gap-1.5">
                    <span className="mt-1 flex w-3 shrink-0 justify-center">
                      <span className={cn("h-1.5 w-1.5 rounded-full", statusDotClass(item.status))} />
                    </span>
                    <div className="min-w-0 flex-1">
                      <div className="flex flex-wrap items-center gap-1">
                        <PhaseIcon size={11} strokeWidth={1.8} className="shrink-0 text-tx3" aria-hidden="true" />
                        <span className="text-[10.5px] font-medium text-tx">{phaseLabel(item.phase)}</span>
                        {item.step != null && item.step !== "" && Number(item.step) > 0 && (
                          <span className="rounded bg-panel2 px-1 py-px font-mono text-[8.5px] text-tx3">
                            {tr("步骤 {0}", item.step)}
                          </span>
                        )}
                        <span className={cn("ml-auto shrink-0 font-mono text-[9px]", statusTextClass(item.status))}>
                          {statusLabel(item.status)}
                        </span>
                        <span className="shrink-0 font-mono text-[9px] text-tx3">{msLabel(item.duration_ms)}</span>
                      </div>
                      <div className="mt-0.5 flex flex-wrap items-center gap-x-1.5 gap-y-0.5 text-[9px] text-tx3">
                        {(item.provider || item.model) && (
                          <span className="max-w-full truncate" title={[item.provider, item.model].filter(Boolean).join(" / ")}>
                            {[item.provider, item.model].filter(Boolean).join(" / ")}
                          </span>
                        )}
                        {item.phase && item.phase !== phaseLabel(item.phase) && (
                          <span className="font-mono text-[8.5px]">{item.phase}</span>
                        )}
                        {item.started_at ? <span className="font-mono">{fmtTime(item.started_at)}</span> : null}
                        {item.protocol && <span className="font-mono">{item.protocol}</span>}
                      </div>
                      <div className="mt-0.5 flex flex-wrap items-center gap-x-1.5 gap-y-0.5 text-[9px] text-tx3">
                        {item.first_token_ms != null && (
                          <span className="inline-flex items-center gap-0.5">
                            <Clock size={9} strokeWidth={1.8} />
                            {tr("首字 {0}", msLabel(item.first_token_ms))}
                          </span>
                        )}
                        {Number(item.retries ?? 0) > 0 && (
                          <span className="text-amber">{tr("重试 ×{0}", item.retries)}</span>
                        )}
                        {item.http_status != null && (
                          <span className={cn("font-mono", Number(item.http_status) >= 400 && "text-danger")}>
                            HTTP {item.http_status}
                          </span>
                        )}
                        {item.error_kind && (
                          <span className="rounded border border-danger/30 bg-danger/10 px-1 py-px font-mono text-[8.5px] text-danger">
                            {item.error_kind}
                          </span>
                        )}
                      </div>
                      {hasUsage && (
                        <div className="mt-0.5 flex flex-wrap items-center gap-x-1.5 gap-y-0.5 font-mono text-[8.5px] text-tx3">
                          {(prompt > 0 || completion > 0 || cached > 0) && (
                            <span>
                              {tr(
                                "输入 {0} · 输出 {1} · 缓存 {2}",
                                formatDiagnosticTokens(prompt),
                                formatDiagnosticTokens(completion),
                                formatDiagnosticTokens(cached),
                              )}
                            </span>
                          )}
                          {estimated > 0 && <span>{tr("估算 {0}", formatDiagnosticTokens(estimated))}</span>}
                          {item.estimated_tokens === true && <span className="text-amber">{tr("用量为估算值")}</span>}
                          {item.cost_usd != null && <span className="text-tx2">{formatCostUsd(item.cost_usd)}</span>}
                        </div>
                      )}
                    </div>
                    <span className="mt-0.5 shrink-0 text-tx3">
                      {open ? <ChevronDown size={11} /> : <ChevronRight size={11} />}
                    </span>
                  </div>
                </button>
                {open && <DiagnosticDetailGrid item={item} />}
              </article>
            );
          })}
        </div>

        <div className="flex items-center gap-1.5 pt-1 text-[9.5px] text-tx3">
          <span className="min-w-0 flex-1">{tr("第 {0}/{1} 页", page, pageCount)}</span>
          <button
            type="button"
            aria-label={tr("上一页")}
            title={tr("上一页")}
            disabled={!hasPrev || loading}
            onClick={() => setOffset((value) => Math.max(0, value - DIAG_LIMIT))}
            className="grid h-6 w-6 place-items-center rounded border border-line bg-panel2 text-tx2 hover:border-accent/35 hover:text-tx disabled:opacity-40"
          >
            <ChevronRight size={12} className="rotate-180" />
          </button>
          <button
            type="button"
            aria-label={tr("下一页")}
            title={tr("下一页")}
            disabled={!hasNext || loading}
            onClick={() => setOffset((value) => value + DIAG_LIMIT)}
            className="grid h-6 w-6 place-items-center rounded border border-line bg-panel2 text-tx2 hover:border-accent/35 hover:text-tx disabled:opacity-40"
          >
            <ChevronRight size={12} />
          </button>
        </div>
      </div>
    </div>
  );
}
