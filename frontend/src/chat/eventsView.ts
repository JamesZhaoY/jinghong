import { useMemo } from "react";
import { useEvents } from "@/stores/events";
import type { BudgetLimits, ChatAttachment, ChatReference, HitlSpec, ReferenceRef, Turn, ToolCall, TurnStep } from "@/lib/types";
import { isToolResultFailure } from "./toolMeta";

export interface ToolView extends ToolCall {
  toolName: string;
  targetText: string;
  glyph: string;
  durationMs: number;
  preview: string;
  skipped: boolean;
  repeatFailure: boolean;
}

export interface TurnView {
  id: string;
  role: "user" | "assistant";
  text: string;
  reasoning: string;
  tools: ToolView[];
  steps?: TurnStep[];
  references?: ChatReference[];
  attachments?: ChatAttachment[];
  steered?: boolean;
  steerPending?: boolean;
  steerId?: string;
  hitl?: HitlSpec;
  reference?: ReferenceRef;
  proposals?: Turn["proposals"];
  streaming: boolean;
  ts: number;
}

function str(v: unknown) {
  return typeof v === "string" ? v : v == null ? "" : String(v);
}

/**
 * 后端真实载荷：tool_start{tool_call_id,tool,arguments} / tool_end{tool_call_id,tool,duration_ms,result_preview,skipped,repeat_failure}
 * 这里只在渲染侧做投影，不修改共享 store。
 */
export function useTurnViews(runId: string): { turns: TurnView[]; pendingSteers: TurnView[]; status: string; usage: {
  prompt_tokens: number;
  completion_tokens: number;
  cached_tokens: number;
  calls: number;
  last_turn_prompt_tokens: number;
  context_window: number;
  context_window_estimated: boolean;
  estimated_cost_usd: number | null;
  budget_limits?: BudgetLimits;
} } {
  const slice = useEvents((s) => s.byRun[runId]);
  return useMemo(() => {
    if (!slice) {
      return {
        turns: [],
        pendingSteers: [],
        status: "idle",
        usage: {
          prompt_tokens: 0,
          completion_tokens: 0,
          cached_tokens: 0,
          calls: 0,
          last_turn_prompt_tokens: 0,
          context_window: 0,
          context_window_estimated: true,
          estimated_cost_usd: null,
        },
      };
    }
    return {
      turns: slice.turns as TurnView[],
      pendingSteers: (slice.pendingSteers ?? []) as TurnView[],
      status: slice.status,
      usage: slice.usage,
    };
  }, [slice]);
}

export interface ToolEvent {
  callId: string;
  name: string;
  args: unknown;
  resultPreview: string;
  durationMs: number;
  status: "running" | "ok" | "fail" | "skipped";
  skipped: boolean;
  repeatFailure: boolean;
  step: number;
  ts: number;
}

/** 从 store 的 turns 还原出可用于检查器的时间线（工具调用是唯一含完整信息的部分）。 */
export function flattenTools(turns: TurnView[]): ToolEvent[] {
  const out: ToolEvent[] = [];
  for (const t of turns) {
    const calls: ToolCall[] = t.steps?.length ? t.steps.flatMap((step) => step.tools) : t.tools;
    for (const c of calls) {
      out.push({
        callId: c.callId,
        name: c.name,
        args: c.args,
        resultPreview: typeof c.result === "string" ? c.result : "",
        durationMs: c.durationMs ?? (c.startedAt && c.endedAt ? Math.max(0, (c.endedAt - c.startedAt) * 1000) : 0),
        status: c.status,
        skipped: c.status === "skipped",
        repeatFailure: Boolean(c.repeatFailure),
        step: c.step ?? 0,
        ts: c.startedAt ?? t.ts,
      });
    }
  }
  return out;
}

export function eventsToToolEvents(events: any[]): ToolEvent[] {
  const records = new Map<string, ToolEvent>();
  for (const ev of Array.isArray(events) ? events : []) {
    if (!ev || typeof ev !== "object") continue;
    const kind = String(ev.kind ?? "");
    if (kind !== "tool_start" && kind !== "tool_end") continue;
    const callId = String(ev.tool_call_id ?? ev.call_id ?? ev.id ?? "");
    if (!callId) continue;
    const previous = records.get(callId);
    if (kind === "tool_start") {
      records.set(callId, {
        callId,
        name: String(ev.tool ?? ev.name ?? "tool"),
        args: ev.arguments ?? ev.args,
        resultPreview: "",
        durationMs: 0,
        status: "running",
        skipped: false,
        repeatFailure: false,
        step: Number(ev.step ?? 0),
        ts: Number(ev.ts ?? 0),
      });
    } else {
      records.set(callId, {
        callId,
        name: String(ev.tool ?? previous?.name ?? "tool"),
        args: previous?.args,
        resultPreview: String(ev.result_preview ?? ev.result ?? ev.error ?? ""),
        durationMs: Number(ev.duration_ms ?? 0),
        status: ev.skipped ? "skipped" : ev.repeat_failure || isToolResultFailure(String(ev.result_preview ?? ev.result ?? ""), ev.error) ? "fail" : "ok",
        skipped: Boolean(ev.skipped),
        repeatFailure: Boolean(ev.repeat_failure),
        step: Number(ev.step ?? previous?.step ?? 0),
        ts: Number(previous?.ts ?? ev.ts ?? 0),
      });
    }
  }
  return Array.from(records.values()).sort((a, b) => a.ts - b.ts);
}

export { str };
