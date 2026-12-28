import { memo, useRef, useState } from "react";
import { ChevronRight, Sparkles } from "lucide-react";
import { tr } from "@/i18n";
import { useLocale } from "@/i18n/locale";
import { cn } from "@/components/ui/cn";
import type { TurnStep } from "@/lib/types";
import { fmtTime } from "@/lib/format";
import { describeTool, fmtMs, toolMeta } from "./toolMeta";
import { Markdown } from "./markdown";
import { ReasoningChain } from "./ReasoningChain";
import { InlineToolList } from "./ToolCapsule";

const LIVE_TAIL_COUNT = 4;
const EXPANDED_HEAD_COUNT = 2;
const EXPANDED_TAIL_COUNT = 8;
const EXPANDED_FOLD_THRESHOLD = EXPANDED_HEAD_COUNT + EXPANDED_TAIL_COUNT + 2;

export interface PartitionedSteps {
  processSteps: TurnStep[];
  finalText: string;
}

const EMPTY_PROCESS_STEPS: TurnStep[] = [];

function sameProcessStep(a: TurnStep, b: TurnStep): boolean {
  if (a === b) return true;
  if (
    a.id !== b.id ||
    a.step !== b.step ||
    a.reasoning !== b.reasoning ||
    Boolean(a.reasoningStreaming) !== Boolean(b.reasoningStreaming) ||
    a.reasoningDurationMs !== b.reasoningDurationMs ||
    a.reasoningStartedAt !== b.reasoningStartedAt ||
    a.text !== b.text ||
    Boolean(a.textStreaming) !== Boolean(b.textStreaming) ||
    a.tools.length !== b.tools.length
  ) {
    return false;
  }
  for (let i = 0; i < a.tools.length; i += 1) {
    if (a.tools[i] !== b.tools[i]) return false;
  }
  return true;
}

function stabilizeProcessSteps(prev: TurnStep[] | undefined, next: TurnStep[]): TurnStep[] {
  if (!next.length) return EMPTY_PROCESS_STEPS;
  if (prev && prev.length === next.length) {
    let allEqual = true;
    for (let i = 0; i < next.length; i += 1) {
      if (!sameProcessStep(prev[i], next[i])) {
        allEqual = false;
        break;
      }
    }
    if (allEqual) return prev;
  }
  return next;
}

export function partitionTurnSteps(
  steps: TurnStep[],
  isActive: boolean,
  prevProcessSteps?: TurnStep[],
): PartitionedSteps {
  if (!steps.length) return { processSteps: EMPTY_PROCESS_STEPS, finalText: "" };
  const last = steps[steps.length - 1];
  const lastHasFinalText = last.tools.length === 0 && !last.hasToolCalls && last.text.trim().length > 0;
  if (!lastHasFinalText) {
    return { processSteps: stabilizeProcessSteps(prevProcessSteps, steps), finalText: "" };
  }
  const earlier = steps.slice(0, -1);
  if (last.reasoning.trim() || (isActive && last.reasoningStreaming)) {
    const thoughtId = `${last.id}_thought`;
    const prevLast = prevProcessSteps?.[earlier.length];
    const thoughtStep: TurnStep =
      prevLast &&
      prevLast.id === thoughtId &&
      prevLast.reasoning === last.reasoning &&
      Boolean(prevLast.reasoningStreaming) === Boolean(last.reasoningStreaming) &&
      prevLast.reasoningDurationMs === last.reasoningDurationMs &&
      prevLast.reasoningStartedAt === last.reasoningStartedAt &&
      prevLast.text === "" &&
      prevLast.tools.length === 0
        ? prevLast
        : {
            ...last,
            id: thoughtId,
            text: "",
            textStreaming: false,
            tools: [],
          };
    return {
      processSteps: stabilizeProcessSteps(prevProcessSteps, [...earlier, thoughtStep]),
      finalText: last.text,
    };
  }
  return { processSteps: stabilizeProcessSteps(prevProcessSteps, earlier), finalText: last.text };
}

export function usePartitionedSteps(steps: TurnStep[], isActive: boolean): PartitionedSteps {
  const prevRef = useRef<TurnStep[] | undefined>(undefined);
  const res = partitionTurnSteps(steps, isActive, prevRef.current);
  prevRef.current = res.processSteps;
  return res;
}

function isMeaningfulStep(step: TurnStep): boolean {
  return Boolean(
    step.reasoning.trim() ||
    step.reasoningStreaming ||
    step.text.trim() ||
    step.tools.length > 0
  );
}

const StepItem = memo(function StepItem({
  step,
  index,
  runId,
  showIndex,
  defaultOpenReasoning,
  isLast,
}: {
  step: TurnStep;
  index: number;
  runId: string;
  showIndex: boolean;
  defaultOpenReasoning: boolean;
  isLast: boolean;
}) {
  useLocale();
  const hasReasoning = Boolean(step.reasoning.trim() || step.reasoningStreaming);
  const hasText = Boolean(step.text.trim());
  const hasTools = step.tools.length > 0;
  const running = Boolean(step.reasoningStreaming || step.tools.some((tool) => tool.status === "running"));
  const hasFail = step.tools.some((tool) => tool.status === "fail");

  return (
    <div className="relative flex gap-2.5">
      <div className="flex w-3 shrink-0 flex-col items-center pt-1.5">
        <span
          className={cn(
            "h-1.5 w-1.5 shrink-0 rounded-full",
            running
              ? "animate-[breath_2s_ease-in-out_infinite] bg-accent"
              : hasFail
                ? "bg-danger"
                : hasTools
                  ? "bg-teal"
                  : "bg-accent/60"
          )}
        />
        {!isLast && <span className="mt-1 w-px flex-1 bg-line" />}
      </div>
      <div className={cn("min-w-0 flex-1", isLast ? "pb-1" : "pb-2.5")}>
        {showIndex && (
          <div className="mb-0.5 flex items-center gap-1.5 text-[10px] text-tx3">
            <span className="font-mono">{tr("步骤 {0}", index + 1)}</span>
            {step.ts > 0 && <span className="font-mono">{fmtTime(step.ts)}</span>}
          </div>
        )}
        {hasReasoning && (
          <ReasoningChain
            text={step.reasoning}
            streaming={Boolean(step.reasoningStreaming)}
            startedAt={step.reasoningStartedAt}
            durationMs={step.reasoningDurationMs}
            defaultOpen={defaultOpenReasoning}
            compact
          />
        )}
        {hasText && (
          <div data-message className="my-1 text-[12.5px] text-tx/90">
            <Markdown text={step.text} />
          </div>
        )}
        {hasTools && <InlineToolList tools={step.tools} runId={runId} />}
      </div>
    </div>
  );
});

export const ProcessTimeline = memo(function ProcessTimeline({
  runId,
  processSteps,
  isActive,
  activity,
  hasFinalText,
}: {
  runId: string;
  processSteps: TurnStep[];
  isActive: boolean;
  activity?: "thinking" | "tools";
  hasFinalText: boolean;
}) {
  const [accordionOpen, setAccordionOpen] = useState(false);
  const [liveExpanded, setLiveExpanded] = useState(true);
  const [showEarlierLive, setShowEarlierLive] = useState(false);
  const [showMiddleDone, setShowMiddleDone] = useState(false);

  const meaningful = processSteps.filter(isMeaningfulStep);
  const stepCount = meaningful.length;
  const toolCount = meaningful.reduce((sum, step) => sum + step.tools.length, 0);
  const failCount = meaningful.reduce(
    (sum, step) => sum + step.tools.filter((tool) => tool.status === "fail").length,
    0
  );
  const runningToolCount = meaningful.reduce(
    (sum, step) => sum + step.tools.filter((tool) => tool.status === "running").length,
    0
  );
  const totalReasoningMs = meaningful.reduce((sum, step) => sum + (step.reasoningDurationMs ?? 0), 0);
  const hasNarration = meaningful.some((step) => step.text.trim().length > 0);
  const isSingleReasoningOnly = stepCount === 1 && toolCount === 0 && !hasNarration;

  if (stepCount === 0) {
    if (!isActive || hasFinalText) return null;
    return (
      <div
        role="status"
        className="my-1.5 inline-flex items-center gap-1.5 rounded-md px-1 py-0.5 text-[12px] text-tx2"
      >
        <Sparkles
          size={13}
          strokeWidth={1.8}
          aria-hidden="true"
          className="animate-[breath_2.2s_ease-in-out_infinite] text-accent"
        />
        <span className="animate-[breath_2.2s_ease-in-out_infinite]">
          {activity === "tools" ? tr("正在执行工具…") : tr("思考中…")}
        </span>
      </div>
    );
  }

  if (isSingleReasoningOnly) {
    const only = meaningful[0];
    return (
      <ReasoningChain
        text={only.reasoning}
        streaming={Boolean(only.reasoningStreaming)}
        startedAt={only.reasoningStartedAt}
        durationMs={only.reasoningDurationMs}
      />
    );
  }

  if (isActive) {
    const foldCount = !showEarlierLive && stepCount > LIVE_TAIL_COUNT ? stepCount - LIVE_TAIL_COUNT : 0;
    const foldedSteps = foldCount > 0 ? meaningful.slice(0, foldCount) : [];
    const visibleSteps = foldCount > 0 ? meaningful.slice(foldCount) : meaningful;
    const foldedTools = foldedSteps.reduce((sum, step) => sum + step.tools.length, 0);
    const lastStep = meaningful[meaningful.length - 1];
    const lastTool = lastStep?.tools?.[lastStep.tools.length - 1];
    const runningTool = [...meaningful].reverse().flatMap((s) => [...s.tools].reverse()).find((t) => t.status === "running");
    const headlineTool = runningTool ?? lastTool;
    const liveHeadline = headlineTool
      ? (() => {
          const meta = toolMeta(headlineTool.name);
          const desc = describeTool(headlineTool.name, headlineTool.args);
          return desc ? `${meta.label} · ${desc}` : meta.label;
        })()
      : lastStep?.reasoningStreaming
        ? tr("正在深度思考…")
        : activity === "tools"
          ? tr("正在执行工具…")
          : tr("思考下一步…");
    const waitingNextStep =
      activity === "thinking" &&
      runningToolCount === 0 &&
      !lastStep?.reasoningStreaming &&
      !lastStep?.textStreaming &&
      !hasFinalText;

    return (
      <div className="my-2 overflow-hidden rounded-[12px] border border-[var(--jh-brand-line)] bg-[linear-gradient(180deg,var(--jh-brand-soft),transparent)]">
        {/* Muse Layer-1 live status bar: shows human-readable current action and folds on demand */}
        <button
          type="button"
          aria-expanded={liveExpanded}
          onClick={() => setLiveExpanded((open) => !open)}
          className="flex w-full items-center gap-2 px-3 py-2 text-left text-[11.5px] transition-colors hover:bg-accent/6"
        >
          <span className="relative flex h-2 w-2 shrink-0">
            <span className="h-2 w-2 rounded-full bg-accent" />
            <span
              className="absolute -inset-1 rounded-full border border-accent"
              style={{ animation: "ring 2s ease-out infinite" }}
            />
          </span>
          <span className="min-w-0 flex-1 truncate font-medium text-tx">{liveHeadline}</span>
          <span className="shrink-0 font-mono text-[10.5px] text-tx3">
            {tr("第 {0} 步", stepCount)}
            {toolCount > 0 ? ` · ${tr("{0} 次调用", toolCount)}` : ""}
          </span>
          <span className="shrink-0 rounded-full border border-line bg-panel px-2 py-0.5 text-[10px] text-tx3">
            {liveExpanded ? tr("收起") : tr("展开")}
          </span>
        </button>

        {liveExpanded && (
          <div className="border-t border-line/80 bg-panel2/40 px-2.5 pt-2 pb-1">
            {foldCount > 0 && (
              <button
                type="button"
                onClick={() => setShowEarlierLive(true)}
                className="mb-2 flex w-full items-center gap-1.5 rounded-md border border-line/80 bg-panel/60 px-2 py-1 text-[11px] text-tx2 transition-colors hover:border-accent/35 hover:text-tx"
              >
                <ChevronRight size={12} strokeWidth={1.8} className="text-tx3" aria-hidden="true" />
                <span>
                  {foldedTools > 0
                    ? tr("展开更早的 {0} 步（{1} 次调用）", foldCount, foldedTools)
                    : tr("展开更早的 {0} 步", foldCount)}
                </span>
              </button>
            )}
            {visibleSteps.map((step, i) => (
              <StepItem
                key={step.id}
                step={step}
                index={foldCount + i}
                runId={runId}
                showIndex={stepCount > 1}
                defaultOpenReasoning={Boolean(step.reasoningStreaming)}
                isLast={i === visibleSteps.length - 1 && !waitingNextStep}
              />
            ))}
            {waitingNextStep && (
              <div
                role="status"
                className="flex items-center gap-2 pb-1.5 pl-0.5 text-[11.5px] text-tx2"
              >
                <Sparkles
                  size={12}
                  strokeWidth={1.8}
                  aria-hidden="true"
                  className="animate-[breath_2.2s_ease-in-out_infinite] text-accent"
                />
                <span className="animate-[breath_2.2s_ease-in-out_infinite]">{tr("思考下一步…")}</span>
              </div>
            )}
          </div>
        )}
      </div>
    );
  }

  const summaryParts: string[] = [];
  if (stepCount > 1) summaryParts.push(tr("{0} 步", stepCount));
  if (toolCount > 0) summaryParts.push(tr("{0} 次工具调用", toolCount));
  if (totalReasoningMs > 0) summaryParts.push(tr("思考 {0}", fmtMs(totalReasoningMs)));

  const shouldFoldMiddle = !showMiddleDone && stepCount > EXPANDED_FOLD_THRESHOLD;
  const headSteps = shouldFoldMiddle ? meaningful.slice(0, EXPANDED_HEAD_COUNT) : meaningful;
  const middleCount = shouldFoldMiddle ? stepCount - EXPANDED_HEAD_COUNT - EXPANDED_TAIL_COUNT : 0;
  const tailSteps = shouldFoldMiddle ? meaningful.slice(stepCount - EXPANDED_TAIL_COUNT) : [];
  const expandShortThoughts = stepCount <= 3;

  return (
    <div className="jh-surface my-2 overflow-hidden rounded-[11px]">
      <button
        type="button"
        aria-expanded={accordionOpen}
        onClick={() => setAccordionOpen(!accordionOpen)}
        className="flex w-full items-center gap-2 px-3 py-2 text-left text-[11.5px] text-tx2 transition-colors hover:bg-accent/5 hover:text-tx"
      >
        <span className={cn("h-2 w-2 shrink-0 rounded-full", failCount > 0 ? "bg-amber" : "bg-teal")} />
        <span className="whitespace-nowrap font-medium text-tx/90">{tr("思考与执行过程")}</span>
        {summaryParts.length > 0 && (
          <span className="min-w-0 truncate font-mono text-[10.5px] text-tx3">
            · {summaryParts.join(" · ")}
          </span>
        )}
        {failCount > 0 && (
          <span className="shrink-0 whitespace-nowrap rounded bg-danger/10 px-1.5 py-0.5 font-mono text-[9.5px] text-danger">
            {tr("{0} 异常", failCount)}
          </span>
        )}
        <span className="ml-auto inline-flex shrink-0 items-center gap-1 whitespace-nowrap rounded-full border border-line bg-panel px-2 py-0.5 text-[10px] text-tx3">
          {accordionOpen ? tr("收起") : tr("展开")}
          <ChevronRight
            size={11}
            strokeWidth={1.8}
            aria-hidden="true"
            className={cn("transition-transform duration-150", accordionOpen && "rotate-90")}
          />
        </span>
      </button>

      {accordionOpen && (
        <div className="border-t border-line/80 px-2.5 pt-2.5 pb-1">
          {headSteps.map((step, i) => (
            <StepItem
              key={step.id}
              step={step}
              index={i}
              runId={runId}
              showIndex={stepCount > 1}
              defaultOpenReasoning={expandShortThoughts}
              isLast={!middleCount && tailSteps.length === 0 && i === headSteps.length - 1}
            />
          ))}
          {middleCount > 0 && (
            <div className="mb-2.5 pl-5">
              <button
                type="button"
                onClick={() => setShowMiddleDone(true)}
                className="inline-flex items-center gap-1 rounded-md border border-line bg-panel px-2 py-1 text-[10.5px] text-tx2 transition-colors hover:border-accent/35 hover:text-tx"
              >
                <ChevronRight size={11} strokeWidth={1.8} aria-hidden="true" />
                {tr("展开中间省略的 {0} 步", middleCount)}
              </button>
            </div>
          )}
          {tailSteps.map((step, i) => (
            <StepItem
              key={step.id}
              step={step}
              index={stepCount - EXPANDED_TAIL_COUNT + i}
              runId={runId}
              showIndex={stepCount > 1}
              defaultOpenReasoning={false}
              isLast={i === tailSteps.length - 1}
            />
          ))}
        </div>
      )}
    </div>
  );
});
