import { memo, useMemo, useState } from "react";
import {
  AlertTriangle,
  CheckCircle2,
  ChevronDown,
  ChevronRight,
  Circle,
  CircleDot,
  ExternalLink,
  ListChecks,
  MinusCircle,
  Play,
  RotateCcw,
  SkipForward,
  Target,
} from "lucide-react";
import { tr } from "@/i18n";
import { useLocale } from "@/i18n/locale";
import { cn } from "@/components/ui/cn";
import { useEvents } from "@/stores/events";
import { useUi } from "@/stores/ui";
import type { WorkflowPlan, WorkflowPlanStep, WorkflowPlanStepStatus } from "@/lib/types";

export type WorkflowPlanOutcome =
  | "empty"
  | "completed"
  | "partial"
  | "all_skipped"
  | "blocked"
  | "in_progress";

export function summarizeWorkflowPlan(plan: WorkflowPlan) {
  let completed = 0;
  let skipped = 0;
  let inProgress = 0;
  let blocked = 0;
  let pending = 0;
  let activeStep: WorkflowPlanStep | null = null;
  let firstBlocked: WorkflowPlanStep | null = null;
  let firstPending: WorkflowPlanStep | null = null;

  for (const step of plan.steps) {
    if (step.status === "completed") completed += 1;
    else if (step.status === "skipped") skipped += 1;
    else if (step.status === "in_progress") {
      inProgress += 1;
      if (!activeStep) activeStep = step;
    } else if (step.status === "blocked") {
      blocked += 1;
      if (!firstBlocked) firstBlocked = step;
    } else {
      pending += 1;
      if (!firstPending) firstPending = step;
    }
  }
  const total = plan.steps.length;
  const doneCount = completed + skipped;
  const completedPercent = total > 0 ? Math.round((completed / total) * 100) : 0;
  const progressPercent = total > 0 ? Math.round((doneCount / total) * 100) : 0;
  const skippedPercent = Math.max(0, progressPercent - completedPercent);
  const percent = completedPercent;
  const allSettled = total > 0 && doneCount === total;
  const fullyCompleted = total > 0 && completed === total;
  const allSkipped = total > 0 && skipped === total;
  const partiallyCompleted = allSettled && skipped > 0 && completed > 0;
  const allDone = fullyCompleted;
  const outcome: WorkflowPlanOutcome =
    total === 0
      ? "empty"
      : fullyCompleted
        ? "completed"
        : allSkipped
          ? "all_skipped"
          : partiallyCompleted
            ? "partial"
            : blocked > 0
              ? "blocked"
              : "in_progress";
  const focusStep = activeStep ?? firstBlocked ?? firstPending ?? plan.steps[plan.steps.length - 1] ?? null;
  return {
    total,
    completed,
    skipped,
    inProgress,
    blocked,
    pending,
    doneCount,
    completedPercent,
    progressPercent,
    skippedPercent,
    percent,
    allSettled,
    fullyCompleted,
    allSkipped,
    partiallyCompleted,
    allDone,
    outcome,
    focusStep,
  };
}

export function stepStatusLabel(status: WorkflowPlanStepStatus): string {
  switch (status) {
    case "completed":
      return tr("已完成");
    case "in_progress":
      return tr("进行中");
    case "blocked":
      return tr("已阻塞");
    case "skipped":
      return tr("已跳过");
    default:
      return tr("待执行");
  }
}

export function StepStatusIcon({ status }: { status: WorkflowPlanStepStatus }) {
  if (status === "completed") {
    return <CheckCircle2 size={13} className="mt-[2px] shrink-0 text-teal" aria-hidden="true" />;
  }
  if (status === "in_progress") {
    return (
      <CircleDot
        size={13}
        className="mt-[2px] shrink-0 animate-[breath_2.2s_ease-in-out_infinite] text-accent"
        aria-hidden="true"
      />
    );
  }
  if (status === "blocked") {
    return <AlertTriangle size={13} className="mt-[2px] shrink-0 text-amber" aria-hidden="true" />;
  }
  if (status === "skipped") {
    return <MinusCircle size={13} className="mt-[2px] shrink-0 text-tx3" aria-hidden="true" />;
  }
  return <Circle size={13} className="mt-[2px] shrink-0 text-tx3/70" aria-hidden="true" />;
}

export const WorkflowPlanCard = memo(function WorkflowPlanCard({
  runId,
  isLive = false,
}: {
  runId: string;
  isLive?: boolean;
}) {
  useLocale();
  const plan = useEvents((s) => s.byRun[runId]?.workflowPlan ?? null);
  const stall = useEvents((s) => s.byRun[runId]?.workflowStall ?? null);
  const runStatus = useEvents((s) => s.byRun[runId]?.status ?? "idle");
  const planActionBusy = useEvents((s) => s.byRun[runId]?.planActionBusy ?? null);
  const [open, setOpen] = useState(false);

  const summary = useMemo(() => (plan ? summarizeWorkflowPlan(plan) : null), [plan]);

  if (!plan || !summary || summary.total === 0) return null;

  const isRunning = isLive || runStatus === "running";
  const canAct = runStatus !== "waiting_for_human";
  const headline = summary.fullyCompleted
    ? tr("工作流计划已完成")
    : summary.allSkipped
      ? tr("工作流步骤已全部跳过")
      : summary.partiallyCompleted
        ? tr("工作流部分完成（跳过 {0} 步）", summary.skipped)
        : summary.focusStep
          ? summary.focusStep.title
          : plan.goal || tr("工作流计划");

  const runAction = (
    stepId: string,
    action: "focus" | "skip" | "retry",
    continueRun: boolean,
  ) => {
    void useEvents.getState().planAction(runId, stepId, action, { continueRun });
  };

  return (
    <div
      data-workflow-plan-card
      data-plan-outcome={summary.outcome}
      className={cn(
        "my-2 overflow-hidden rounded-[10px] border transition-colors [overflow-wrap:anywhere]",
        stall || summary.blocked > 0
          ? "border-amber/35 bg-amber/[0.04]"
          : summary.fullyCompleted
            ? "border-teal/30 bg-teal/[0.04]"
            : summary.partiallyCompleted || summary.allSkipped
              ? "border-amber/28 bg-amber/[0.03]"
              : "border-line bg-panel2/60",
      )}
    >
      <button
        type="button"
        aria-expanded={open}
        onClick={() => setOpen((v) => !v)}
        className="flex w-full items-center gap-2 px-2.5 py-1.5 text-left transition-colors hover:bg-accent/5"
      >
        {stall || summary.blocked > 0 ? (
          <AlertTriangle size={13} className="shrink-0 text-amber" aria-hidden="true" />
        ) : summary.fullyCompleted ? (
          <CheckCircle2 size={13} className="shrink-0 text-teal" aria-hidden="true" />
        ) : summary.partiallyCompleted || summary.allSkipped ? (
          <MinusCircle size={13} className="shrink-0 text-amber" aria-hidden="true" />
        ) : (
          <ListChecks size={13} className="shrink-0 text-accent" aria-hidden="true" />
        )}
        <span className="min-w-0 flex-1 truncate text-[11.5px] font-medium text-tx/92">
          {headline}
        </span>
        {stall && (
          <span className="shrink-0 rounded-full border border-amber/35 bg-amber/12 px-1.5 py-px text-[9.5px] font-medium text-amber">
            {tr("建议换路")}
          </span>
        )}
        <span className="flex shrink-0 items-center gap-1.5">
          <span
            aria-hidden="true"
            className="hidden h-1 w-12 overflow-hidden rounded-full bg-line sm:inline-flex"
          >
            {summary.completedPercent > 0 && (
              <span
                className={cn(
                  "block h-full transition-all duration-300",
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
              <span
                className="block h-full bg-amber/45 transition-all duration-300"
                style={{ width: `${summary.skippedPercent}%` }}
              />
            )}
          </span>
          <span className="font-mono text-[10px] text-tx3">
            {summary.skipped > 0
              ? tr("完成 {0}/{1} · 跳过 {2}", summary.completed, summary.total, summary.skipped)
              : `${summary.completed}/${summary.total}`}
          </span>
          <span className="inline-flex items-center gap-0.5 text-[10px] text-tx3">
            {open ? tr("收起") : tr("展开")}
            {open ? (
              <ChevronDown size={12} aria-hidden="true" />
            ) : (
              <ChevronRight size={12} aria-hidden="true" />
            )}
          </span>
        </span>
      </button>

      {open && (
        <div className="space-y-2 border-t border-line/80 px-2.5 py-2">
          <div className="flex flex-wrap items-center justify-between gap-1.5 text-[10.5px]">
            <div className="flex min-w-0 flex-1 items-center gap-1.5">
              {plan.goal && (
                <span className="truncate text-tx2" title={plan.goal}>
                  {plan.goal}
                </span>
              )}
              <span className="shrink-0 rounded border border-line bg-bg/70 px-1 py-px font-mono text-[9.5px] text-tx3">
                v{plan.revision}
              </span>
              {plan.source === "auto" && (
                <span className="shrink-0 rounded border border-line bg-bg/70 px-1.5 py-px text-[9.5px] text-tx3">
                  {tr("自动归纳")}
                </span>
              )}
            </div>
            <button
              type="button"
              onClick={() => useUi.getState().openInspectorTab("plan", runId)}
              className="inline-flex shrink-0 items-center gap-1 rounded px-1.5 py-0.5 text-[10px] text-tx3 hover:bg-accent/8 hover:text-tx"
            >
              <span>{tr("计划详情")}</span>
              <ExternalLink size={10} aria-hidden="true" />
            </button>
          </div>

          {stall && (
            <div
              role="status"
              data-workflow-stall-banner
              className="flex items-start gap-2 rounded-md border border-amber/35 bg-amber/10 px-2 py-1.5 text-[10.5px] leading-relaxed text-tx"
            >
              <AlertTriangle size={13} className="mt-0.5 shrink-0 text-amber" aria-hidden="true" />
              <div className="min-w-0 flex-1">
                <div className="font-medium text-amber">
                  {stall.scope === "tool" && stall.tool
                    ? tr("策略停滞提示 · 同一工具连续失败 {0} 次", stall.toolStreak)
                    : tr("策略停滞提示 · 连续失败 {0} 次", stall.globalStreak)}
                </div>
                {stall.suggestedPivot && (
                  <p className="mt-0.5 text-tx2">{stall.suggestedPivot}</p>
                )}
              </div>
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
                  data-plan-step={step.id}
                  data-plan-step-status={step.status}
                  className={cn(
                    "group flex flex-wrap items-start gap-x-2 gap-y-1.5 rounded-md border px-2 py-1.5 text-[11px] transition-colors",
                    step.status === "in_progress"
                      ? "border-accent/35 bg-accent/[0.06]"
                      : step.status === "blocked"
                        ? "border-amber/35 bg-amber/[0.06]"
                        : "border-transparent bg-bg/45 hover:border-line",
                  )}
                >
                  <StepStatusIcon status={step.status} />
                  <div className="min-w-[140px] flex-1">
                    <div className="flex flex-wrap items-center gap-1.5">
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
                      {step.dependsOn.length > 0 && (
                        <span className="rounded bg-panel2 px-1 py-px font-mono text-[9px] text-tx3">
                          {tr("依赖 {0}", step.dependsOn.join(", "))}
                        </span>
                      )}
                    </div>
                    {step.note && (
                      <p className="mt-0.5 text-[10px] leading-relaxed text-tx3">{step.note}</p>
                    )}
                  </div>

                  {(showFocus || showRetry || showSkip) && (
                    <div className="ml-auto flex shrink-0 flex-wrap items-center gap-1 opacity-85 transition-opacity group-hover:opacity-100 focus-within:opacity-100">
                      {showFocus && (
                        <button
                          type="button"
                          disabled={disabled}
                          title={isRunning ? tr("优先聚焦此步骤") : tr("从此步骤继续执行")}
                          aria-label={`${isRunning ? tr("优先聚焦此步骤") : tr("从此步骤继续执行")}: ${step.title}`}
                          onClick={() => runAction(step.id, "focus", !isRunning)}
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
                          onClick={() => runAction(step.id, "retry", !isRunning)}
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
                          onClick={() => runAction(step.id, "skip", false)}
                          className="inline-flex h-5 items-center gap-0.5 rounded border border-line-strong bg-panel px-1.5 text-[9.5px] text-tx3 hover:text-tx disabled:opacity-45"
                        >
                          <SkipForward size={10} aria-hidden="true" />
                          <span>{isSkipBusy ? tr("处理中…") : tr("跳过")}</span>
                        </button>
                      )}
                    </div>
                  )}
                </li>
              );
            })}
          </ol>
        </div>
      )}
    </div>
  );
});
