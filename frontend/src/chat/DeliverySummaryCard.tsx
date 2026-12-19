import { memo, useEffect, useMemo, useRef, useState } from "react";
import {
  AlertTriangle,
  Check,
  CheckCircle2,
  ChevronDown,
  ChevronRight,
  Code2,
  Copy,
  FileText,
  GitBranch,
  KeyRound,
  ListTree,
  MinusCircle,
  PackageCheck,
  ShieldAlert,
  ShieldCheck,
  XCircle,
} from "lucide-react";
import { tr } from "@/i18n";
import { useLocale } from "@/i18n/locale";
import { cn } from "@/components/ui/cn";
import { copyText } from "@/lib/format";
import { useRunSlice, type RunSlice } from "@/stores/events";
import { terminalStatuses } from "@/stores/events/types";
import { useUi } from "@/stores/ui";
import { useRuns } from "@/stores/runs";
import { toast } from "@/stores/toast";
import { summarizeWorkflowPlan, type WorkflowPlanOutcome } from "./WorkflowPlanCard";
import type { TaskValidationCheck } from "@/lib/types";

export type DeliveryOutcome =
  | "completed"
  | "partial"
  | "validation_failed"
  | "stopped"
  | "error";

export interface DeliveredProposalItem {
  proposalId: string;
  kind: "credential" | "document" | "source_code";
  title: string;
  site: string;
}

export interface DeliverySummary {
  outcome: DeliveryOutcome;
  plan: {
    total: number;
    completed: number;
    skipped: number;
    blocked: number;
    completedPercent: number;
    outcome: WorkflowPlanOutcome;
  } | null;
  validation: {
    ok: boolean;
    passed: number;
    total: number;
    failedChecks: TaskValidationCheck[];
  } | null;
  proposals: DeliveredProposalItem[];
  pendingProposals: number;
  toolCalls: number;
  totalTokens: number;
  estimatedCostUsd: number | null;
  elapsedSec: number;
  stopHint: string;
}

export function buildDeliverySummary(slice: RunSlice | undefined | null): DeliverySummary | null {
  if (!slice || !terminalStatuses.has(slice.status)) return null;

  const planSum =
    slice.workflowPlan && slice.workflowPlan.steps.length > 0
      ? summarizeWorkflowPlan(slice.workflowPlan)
      : null;

  const validation = slice.validationReport
    ? {
        ok: slice.validationReport.ok,
        passed: slice.validationReport.passed,
        total: slice.validationReport.total,
        failedChecks: slice.validationReport.checks.filter((c) => !c.passed),
      }
    : null;

  const proposalMap = new Map<string, DeliveredProposalItem>();
  for (const turn of slice.turns) {
    for (const p of turn.proposals ?? []) {
      if (!p.proposalId) continue;
      if (!proposalMap.has(p.proposalId)) {
        proposalMap.set(p.proposalId, {
          proposalId: p.proposalId,
          kind: p.kind,
          title: p.title || p.proposalId,
          site: p.site || "",
        });
      }
    }
  }
  const proposals = Array.from(proposalMap.values());
  const pendingProposals = Math.max(slice.pendingProposals || 0, proposals.length);
  const toolCalls = Math.max(slice.toolCallsCount || 0, slice.historyWindow?.totalToolCalls ?? 0);
  const totalTokens = (slice.usage?.prompt_tokens || 0) + (slice.usage?.completion_tokens || 0);
  const estimatedCostUsd =
    typeof slice.usage?.estimated_cost_usd === "number" && Number.isFinite(slice.usage.estimated_cost_usd)
      ? slice.usage.estimated_cost_usd
      : null;
  const elapsedSec =
    slice.startedAt > 0 && slice.endedAt >= slice.startedAt
      ? Math.max(0, Math.round(slice.endedAt - slice.startedAt))
      : 0;

  const hasToolArtifacts = Boolean(
    slice.historyWindow?.toolSummary?.hasDocArchived ||
      slice.historyWindow?.toolSummary?.hasSourceProposed ||
      slice.historyWindow?.toolSummary?.hasCredProposed,
  );
  if (!planSum && !validation && proposals.length === 0 && pendingProposals === 0 && toolCalls === 0 && !hasToolArtifacts) {
    return null;
  }

  let outcome: DeliveryOutcome = "completed";
  if (slice.status === "error") {
    outcome = "error";
  } else if (slice.status === "stopped") {
    outcome = "stopped";
  } else if (slice.status === "validation_failed" || (validation && !validation.ok)) {
    outcome = "validation_failed";
  } else if (
    slice.stopReason?.code === "max_steps" ||
    (planSum &&
      (planSum.partiallyCompleted ||
        planSum.allSkipped ||
        planSum.blocked > 0 ||
        !planSum.fullyCompleted))
  ) {
    outcome = "partial";
  }

  return {
    outcome,
    plan: planSum
      ? {
          total: planSum.total,
          completed: planSum.completed,
          skipped: planSum.skipped,
          blocked: planSum.blocked,
          completedPercent: planSum.completedPercent,
          outcome: planSum.outcome,
        }
      : null,
    validation,
    proposals,
    pendingProposals,
    toolCalls,
    totalTokens,
    estimatedCostUsd,
    elapsedSec,
    stopHint: slice.stopReason?.hint || slice.stopReason?.message || "",
  };
}

function fmtElapsed(sec: number): string {
  if (sec < 60) return `${sec}s`;
  const m = Math.floor(sec / 60);
  const s = sec % 60;
  return s > 0 ? `${m}m ${s}s` : `${m}m`;
}

function fmtCompactTokens(n: number): string {
  if (!n) return "0";
  if (n < 1000) return String(n);
  if (n < 1_000_000) return `${(n / 1000).toFixed(1)}k`;
  return `${(n / 1_000_000).toFixed(2)}M`;
}

export function formatDeliveryMarkdown(summary: DeliverySummary, runTitle = ""): string {
  const outcomeTitle: Record<DeliveryOutcome, string> = {
    completed: tr("交付汇总 · 任务已完成"),
    partial: tr("交付汇总 · 部分完成"),
    validation_failed: tr("交付汇总 · 验收未通过"),
    stopped: tr("交付汇总 · 任务已停止"),
    error: tr("交付汇总 · 执行中断"),
  };
  const lines: string[] = [];
  lines.push(`### ${outcomeTitle[summary.outcome]}${runTitle ? ` — ${runTitle}` : ""}`);
  if (summary.plan) {
    const skippedPart =
      summary.plan.skipped > 0 ? ` (${tr("跳过 {0}", summary.plan.skipped)})` : "";
    lines.push(
      `- ${tr("工作流计划")}: ${summary.plan.completed}/${summary.plan.total} (${summary.plan.completedPercent}%)${skippedPart}`,
    );
  }
  if (summary.validation) {
    lines.push(
      `- ${tr("交付验收")}: ${summary.validation.ok ? tr("通过") : tr("未通过")} (${summary.validation.passed}/${summary.validation.total})`,
    );
    for (const check of summary.validation.failedChecks) {
      const msg = [check.name, check.issue || check.evidence].filter(Boolean).join(": ");
      lines.push(`  - [!] ${msg || tr("校验未通过")}`);
    }
  }
  if (summary.proposals.length > 0) {
    lines.push(`- ${tr("待审核交付物")} (${summary.proposals.length}):`);
    for (const p of summary.proposals) {
      const siteTag = p.site ? ` [${p.site}]` : "";
      lines.push(`  - (${p.kind}) ${p.title}${siteTag}`);
    }
  }
  const metrics: string[] = [];
  if (summary.toolCalls > 0) metrics.push(tr("{0} 次调用", summary.toolCalls));
  if (summary.elapsedSec > 0) metrics.push(fmtElapsed(summary.elapsedSec));
  if (summary.totalTokens > 0) metrics.push(`${fmtCompactTokens(summary.totalTokens)} tokens`);
  if (summary.estimatedCostUsd != null) metrics.push(`$${summary.estimatedCostUsd.toFixed(4)}`);
  if (metrics.length > 0) {
    lines.push(`- ${tr("执行统计")}: ${metrics.join(" · ")}`);
  }
  if (summary.stopHint) {
    lines.push(`- ${tr("状态说明")}: ${summary.stopHint}`);
  }
  return lines.join("\n");
}

function ProposalKindIcon({ kind }: { kind: DeliveredProposalItem["kind"] }) {
  if (kind === "source_code") return <Code2 size={11} className="shrink-0 text-accent" aria-hidden="true" />;
  if (kind === "credential") return <KeyRound size={11} className="shrink-0 text-amber" aria-hidden="true" />;
  return <FileText size={11} className="shrink-0 text-teal" aria-hidden="true" />;
}

export const DeliverySummaryCard = memo(function DeliverySummaryCard({
  runId,
}: {
  runId: string;
}) {
  useLocale();
  const slice = useRunSlice(runId);
  const [open, setOpen] = useState(false);
  const [copied, setCopied] = useState(false);
  const copyTimerRef = useRef<number | null>(null);
  const mountedRef = useRef(true);

  useEffect(() => {
    mountedRef.current = true;
    return () => {
      mountedRef.current = false;
      if (copyTimerRef.current !== null) {
        window.clearTimeout(copyTimerRef.current);
        copyTimerRef.current = null;
      }
    };
  }, []);

  const summary = useMemo(() => buildDeliverySummary(slice), [slice]);
  if (!summary) return null;

  const headingByOutcome: Record<DeliveryOutcome, string> = {
    completed: tr("任务交付汇总"),
    partial: summary.plan?.skipped
      ? tr("部分交付（跳过 {0} 步）", summary.plan.skipped)
      : tr("部分交付"),
    validation_failed: tr("交付验收未通过"),
    stopped: tr("已停止 · 阶段交付汇总"),
    error: tr("执行中断 · 阶段交付汇总"),
  };

  const hasExpandableDetails =
    summary.proposals.length > 0 ||
    (summary.validation?.failedChecks.length ?? 0) > 0 ||
    Boolean(summary.stopHint);

  const handleCopy = async () => {
    const runTitle = useRuns.getState().runs.find((r) => r.id === runId)?.title ?? "";
    const ok = await copyText(formatDeliveryMarkdown(summary, runTitle));
    if (!mountedRef.current) return;
    if (ok) {
      setCopied(true);
      toast(tr("已复制交付摘要"));
      if (copyTimerRef.current !== null) window.clearTimeout(copyTimerRef.current);
      copyTimerRef.current = window.setTimeout(() => {
        copyTimerRef.current = null;
        if (mountedRef.current) setCopied(false);
      }, 1800);
    } else {
      toast(tr("复制失败"), true);
    }
  };

  return (
    <section
      data-delivery-summary-card
      data-delivery-outcome={summary.outcome}
      aria-label={tr("任务交付汇总")}
      className={cn(
        "mt-2.5 overflow-hidden rounded-[10px] border transition-colors [overflow-wrap:anywhere]",
        summary.outcome === "completed"
          ? "border-teal/28 bg-teal/[0.035]"
          : summary.outcome === "error"
            ? "border-danger/28 bg-danger/[0.035]"
            : summary.outcome === "partial" || summary.outcome === "validation_failed"
              ? "border-amber/32 bg-amber/[0.04]"
              : "border-line bg-panel2/55",
      )}
    >
      <div className="flex flex-wrap items-center gap-x-2 gap-y-1.5 px-2.5 py-1.5 text-[11px]">
        <button
          type="button"
          aria-expanded={open}
          disabled={!hasExpandableDetails}
          onClick={() => hasExpandableDetails && setOpen((v) => !v)}
          className={cn(
            "flex min-w-0 flex-1 items-center gap-1.5 text-left",
            hasExpandableDetails ? "cursor-pointer" : "cursor-default",
          )}
        >
          {summary.outcome === "completed" ? (
            <CheckCircle2 size={13} className="shrink-0 text-teal" aria-hidden="true" />
          ) : summary.outcome === "error" ? (
            <XCircle size={13} className="shrink-0 text-danger" aria-hidden="true" />
          ) : summary.outcome === "validation_failed" ? (
            <ShieldAlert size={13} className="shrink-0 text-amber" aria-hidden="true" />
          ) : summary.outcome === "partial" ? (
            <MinusCircle size={13} className="shrink-0 text-amber" aria-hidden="true" />
          ) : (
            <PackageCheck size={13} className="shrink-0 text-tx3" aria-hidden="true" />
          )}
          <span className="truncate font-medium text-tx/92">
            {headingByOutcome[summary.outcome]}
          </span>
          {hasExpandableDetails && (
            <span className="inline-flex shrink-0 items-center text-tx3">
              {open ? <ChevronDown size={12} aria-hidden="true" /> : <ChevronRight size={12} aria-hidden="true" />}
            </span>
          )}
        </button>

        <div className="flex flex-wrap items-center gap-1.5 font-mono text-[10px] text-tx3">
          {summary.plan && (
            <span
              className={cn(
                "rounded border px-1.5 py-px",
                summary.plan.outcome === "completed"
                  ? "border-teal/30 bg-teal/10 text-teal"
                  : summary.plan.skipped > 0 || summary.plan.blocked > 0
                    ? "border-amber/30 bg-amber/10 text-amber"
                    : "border-line bg-bg/70 text-tx2",
              )}
            >
              {summary.plan.skipped > 0
                ? tr("计划 {0}/{1} · 跳过 {2}", summary.plan.completed, summary.plan.total, summary.plan.skipped)
                : tr("计划 {0}/{1}", summary.plan.completed, summary.plan.total)}
            </span>
          )}
          {summary.validation && (
            <span
              className={cn(
                "inline-flex items-center gap-1 rounded border px-1.5 py-px",
                summary.validation.ok
                  ? "border-teal/30 bg-teal/10 text-teal"
                  : "border-amber/35 bg-amber/10 text-amber",
              )}
            >
              {summary.validation.ok ? (
                <ShieldCheck size={10} aria-hidden="true" />
              ) : (
                <AlertTriangle size={10} aria-hidden="true" />
              )}
              {tr("验收 {0}/{1}", summary.validation.passed, summary.validation.total)}
            </span>
          )}
          {summary.pendingProposals > 0 && (
            <button
              type="button"
              onClick={() => useUi.getState().openReview("")}
              className="rounded border border-accent/35 bg-accent/10 px-1.5 py-px text-accent hover:bg-accent/18"
            >
              {tr("{0} 项待审", summary.pendingProposals)}
            </button>
          )}
          {summary.toolCalls > 0 && (
            <span>{tr("{0} 次调用", summary.toolCalls)}</span>
          )}
          {summary.elapsedSec > 0 && <span>{fmtElapsed(summary.elapsedSec)}</span>}
          {summary.totalTokens > 0 && <span>{fmtCompactTokens(summary.totalTokens)} tok</span>}
          {summary.estimatedCostUsd != null && (
            <span>${summary.estimatedCostUsd.toFixed(4)}</span>
          )}
        </div>

        <div className="flex shrink-0 items-center gap-1">
          {summary.toolCalls > 0 && (
            <button
              type="button"
              onClick={() => useUi.getState().openInspectorTab("exec", runId)}
              title={tr("查看执行记录")}
              className="inline-flex h-5 items-center gap-1 rounded border border-line bg-bg/70 px-1.5 text-[10px] text-tx3 hover:border-line-strong hover:text-tx"
            >
              <ListTree size={10} aria-hidden="true" />
              <span className="hidden sm:inline">{tr("执行记录")}</span>
            </button>
          )}
          {summary.plan && (
            <button
              type="button"
              onClick={() => useUi.getState().openInspectorTab("plan", runId)}
              title={tr("查看计划详情")}
              className="inline-flex h-5 items-center gap-1 rounded border border-line bg-bg/70 px-1.5 text-[10px] text-tx3 hover:border-line-strong hover:text-tx"
            >
              <GitBranch size={10} aria-hidden="true" />
              <span className="hidden sm:inline">{tr("计划")}</span>
            </button>
          )}
          <button
            type="button"
            onClick={() => void handleCopy()}
            title={tr("复制交付摘要")}
            className="inline-flex h-5 items-center gap-1 rounded border border-line bg-bg/70 px-1.5 text-[10px] text-tx3 hover:border-line-strong hover:text-tx"
          >
            {copied ? <Check size={10} className="text-teal" aria-hidden="true" /> : <Copy size={10} aria-hidden="true" />}
            <span>{copied ? tr("已复制") : tr("复制摘要")}</span>
          </button>
        </div>
      </div>

      {open && hasExpandableDetails && (
        <div className="space-y-2 border-t border-line/80 px-2.5 py-2 text-[10.5px]">
          {summary.validation && summary.validation.failedChecks.length > 0 && (
            <div className="space-y-1">
              <div className="text-[10px] font-medium text-amber">{tr("未通过的验收项")}</div>
              <ul className="space-y-1">
                {summary.validation.failedChecks.map((check, idx) => (
                  <li key={`${check.name}-${idx}`} className="flex items-start gap-1.5 text-tx2">
                    <AlertTriangle size={11} className="mt-0.5 shrink-0 text-amber" aria-hidden="true" />
                    <span>{[check.name, check.issue || check.evidence].filter(Boolean).join(" · ") || tr("校验未通过")}</span>
                  </li>
                ))}
              </ul>
            </div>
          )}

          {summary.proposals.length > 0 && (
            <div className="space-y-1">
              <div className="flex items-center justify-between text-[10px] text-tx3">
                <span className="font-medium">{tr("待审核交付物")}</span>
                <button
                  type="button"
                  onClick={() => useUi.getState().setView("review")}
                  className="text-accent hover:underline"
                >
                  {tr("前往审批中心")}
                </button>
              </div>
              <div className="flex flex-wrap gap-1.5">
                {summary.proposals.map((p) => (
                  <button
                    key={p.proposalId}
                    type="button"
                    onClick={() => useUi.getState().openReview(p.proposalId)}
                    className="inline-flex max-w-[260px] items-center gap-1.5 rounded-md border border-line bg-bg/75 px-2 py-0.5 text-[10.5px] text-tx hover:border-accent/45 hover:bg-accent/8"
                  >
                    <ProposalKindIcon kind={p.kind} />
                    <span className="truncate font-medium">{p.title}</span>
                    {p.site && <span className="truncate font-mono text-[9.5px] text-tx3">{p.site}</span>}
                  </button>
                ))}
              </div>
            </div>
          )}

          {summary.stopHint && (
            <div className="text-[10.5px] leading-relaxed text-tx2">{summary.stopHint}</div>
          )}
        </div>
      )}
    </section>
  );
});
