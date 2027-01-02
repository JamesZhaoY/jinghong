import { tr } from "@/i18n";
import { VAULT_KINDS } from "@/vault/vaultMeta";
import type {
  ChatAttachment,
  ChatReference,
  RunStatus,
  StopReasonCode,
  StopReasonInfo,
  TaskValidationReport,
  ToolCall,
  ToolPlanBatch,
  Turn,
  WorkflowPlan,
  WorkflowStallInfo,
} from "@/lib/types";
import {
  appendCheckpoint,
  appendToolPlanBatch,
  cloneLastAssistant,
  currentAssistant,
  defaultStopReasonForStatus,
  ensureStepForEvent,
  extractSkillReference,
  extractToolReference,
  isFresherCompaction,
  isFresherWorkflowPlan,
  mergeBatchProgressEvent,
  mergeChatAttachments,
  mergeChatReferences,
  mergeSiteMemories,
  mergeStopReason,
  normalizeChatAttachments,
  normalizeChatReferences,
  normalizeHitlSpec,
  normalizeOneChatReference,
  nowTs,
  parseOperatorReferences,
  readCheckpoint,
  readContextCompaction,
  readEventSeq,
  readReferenceRequest,
  readSiteMemories,
  readToolPlanBatch,
  readValidationReport,
  readWorkflowPlan,
  readWorkflowStall,
  resolveToolEndStatus,
  shouldClearStallOnToolOk,
  stopStepsStreaming,
  stripOperatorNote,
  syncTurnDerived,
} from "./parsers";
import { terminalStatuses, type ContextCompactionInfo, type RunSlice, type SiteMemoryDoc } from "./types";

export interface ControlEventState {
  status: RunStatus;
  stopReason: StopReasonInfo | null;
  lastBudgetMessage: string;
  workflowPlan: WorkflowPlan | null;
  compaction: ContextCompactionInfo | null;
  siteMemories: SiteMemoryDoc[];
  toolPlans: ToolPlanBatch[];
  validationReport: TaskValidationReport | null;
  workflowStall: WorkflowStallInfo | null;
  activity: RunSlice["activity"];
  lastEventSeq: number;
}

export function normalizeEventKind(ev: any): string {
  if (!ev || typeof ev !== "object") return "";
  if (ev.proposal_id && VAULT_KINDS.includes(ev.kind)) return "vault_proposal_created";
  return String(ev.kind ?? "");
}

/**
 * Shared control-state reducer invoked identically by live `applyLiveEvent()` and historical
 * `buildReplaySlice()` so status, stopReason, workflowPlan, toolPlans, validationReport,
 * workflowStall, and event_seq stay 100% consistent between streaming and replay.
 */
export function reduceControlEvent(
  state: ControlEventState,
  kind: string,
  ev: Record<string, unknown>,
  opts?: { endedToolName?: string; toolEndStatus?: ToolCall["status"]; fallbackTs?: number },
): void {
  const seq = readEventSeq(ev);
  if (seq > state.lastEventSeq) {
    state.lastEventSeq = seq;
  }

  switch (kind) {
    case "user_message": {
      state.status = "running";
      state.activity = "thinking";
      state.lastBudgetMessage = "";
      state.stopReason = null;
      state.workflowStall = null;
      state.validationReport = null;
      break;
    }
    case "thinking": {
      state.status = "running";
      state.activity = "thinking";
      state.stopReason = null;
      break;
    }
    case "reasoning_delta": {
      state.status = "running";
      state.activity = "thinking";
      break;
    }
    case "assistant_delta": {
      state.activity = "thinking";
      break;
    }
    case "tool_start": {
      state.activity = "tools";
      break;
    }
    case "tool_end": {
      state.activity = "tools";
      const rawRes = String(ev.result_preview ?? ev.result ?? ev.error ?? "");
      const status = opts?.toolEndStatus ?? resolveToolEndStatus(ev, rawRes);
      if (status === "ok") {
        const endedTool = String(opts?.endedToolName ?? ev.tool ?? ev.name ?? "").trim();
        if (shouldClearStallOnToolOk(endedTool, state.workflowStall)) {
          state.workflowStall = null;
        }
      }
      break;
    }
    case "workflow_plan": {
      const parsedPlan = readWorkflowPlan(ev.plan ?? ev.workflow_plan);
      if (parsedPlan && isFresherWorkflowPlan(parsedPlan, state.workflowPlan)) {
        state.workflowPlan = parsedPlan;
      }
      break;
    }
    case "tool_plan": {
      const batch = readToolPlanBatch(ev);
      if (batch) {
        state.toolPlans = appendToolPlanBatch(state.toolPlans, batch);
      }
      break;
    }
    case "task_validation": {
      const parsedReport = readValidationReport(ev.report, Number(ev.ts ?? opts?.fallbackTs ?? 0) || 0);
      if (parsedReport) {
        state.validationReport = parsedReport;
      }
      break;
    }
    case "workflow_stall": {
      const parsedStall = readWorkflowStall(ev);
      if (parsedStall) {
        state.workflowStall = parsedStall;
      }
      break;
    }
    case "context_compacted": {
      const parsed = readContextCompaction(ev);
      if (parsed && isFresherCompaction(parsed, state.compaction)) {
        state.compaction = parsed;
      }
      break;
    }
    case "site_memory": {
      const docs = readSiteMemories(ev);
      if (docs.length) {
        state.siteMemories = mergeSiteMemories(state.siteMemories, docs);
      }
      break;
    }
    case "waiting_for_human":
    case "reference_requested": {
      state.status = "waiting_for_human";
      break;
    }
    case "human_resumed": {
      state.status = "running";
      state.stopReason = null;
      break;
    }
    case "recovery_interrupted": {
      state.status = "stopped";
      state.stopReason = mergeStopReason(
        state.stopReason,
        ev,
        "server_restarted",
        tr("服务重启导致任务中断；未自动重放操作。"),
        tr("继续前请先核对外部实时状态，确认无误后再输入「继续」。"),
      );
      break;
    }
    case "budget_exceeded": {
      state.status = "stopped";
      state.lastBudgetMessage = String(ev.message || "");
      state.stopReason = mergeStopReason(
        state.stopReason,
        ev,
        "budget_exceeded",
        tr("已达到本轮执行预算上限，任务暂停。"),
        tr("可输入「继续」再开启一轮预算，或在会话右上角调高预算上限。"),
      );
      break;
    }
    case "status_change": {
      const rawNext = String(ev.status ?? "") as RunStatus;
      if (rawNext) {
        state.status = rawNext === "error" && state.status === "validation_failed" ? "validation_failed" : rawNext;
      }
      if (state.status === "running" || state.status === "waiting_for_human") {
        state.stopReason = null;
      } else if (state.status === "completed") {
        state.stopReason =
          ev.stop_code === "max_steps"
            ? mergeStopReason(state.stopReason, ev, "max_steps", tr("已达到本轮最大执行步数上限，任务暂停。"))
            : null;
      } else if (state.status === "stopped" || state.status === "error" || state.status === "validation_failed") {
        const hasExplicit = Boolean(String(ev.reason ?? ev.note ?? "").trim() || ev.stop_code);
        if (hasExplicit) {
          const fallbackCode: StopReasonCode =
            state.status === "error"
              ? "runtime_error"
              : state.status === "validation_failed"
                ? "validation_failed"
                : "user_stopped";
          state.stopReason = mergeStopReason(
            state.stopReason,
            ev,
            fallbackCode,
            defaultStopReasonForStatus(state.status)?.message ?? tr("任务已停止。"),
          );
        } else if (!state.stopReason) {
          state.stopReason = defaultStopReasonForStatus(state.status);
        }
      }
      break;
    }
    case "task_completion": {
      state.status = (ev.validation === "failed" ? "validation_failed" : String(ev.status ?? "completed")) as RunStatus;
      if (state.status === "validation_failed") {
        state.stopReason = mergeStopReason(
          state.stopReason,
          ev,
          "validation_failed",
          tr("验收未通过，请核对结果（或输入「继续」补全校验）。"),
        );
      } else if (state.status === "completed" && state.stopReason?.code !== "max_steps") {
        state.stopReason = null;
      }
      break;
    }
    case "error": {
      state.status = "error";
      state.stopReason = mergeStopReason(
        state.stopReason,
        ev,
        "runtime_error",
        tr("任务在执行过程中发生异常并中断。"),
      );
      break;
    }
    case "failure_breaker": {
      state.status = "error";
      state.stopReason = mergeStopReason(
        state.stopReason,
        ev,
        "runtime_error",
        tr("连续失败触发保护熔断，任务已停止。"),
      );
      break;
    }
    default:
      break;
  }

  if (terminalStatuses.has(state.status)) {
    state.workflowStall = null;
  }
}

export interface LiveEventResult {
  next: RunSlice;
  notify?: { message: string; error?: boolean };
}

/** Pure state transition for a single live `agent_event`. */
export function applyLiveEvent(
  cur: RunSlice,
  ev: any,
  opts?: { now?: number },
): LiveEventResult {
  const kind = normalizeEventKind(ev);
  if (!kind) return { next: cur };

  const currentNow = opts?.now ?? nowTs();
  let notify: LiveEventResult["notify"];

  let turns = cur.turns;
  let turnsCloned = false;
  const ensureTurns = () => {
    if (!turnsCloned) {
      turns = cur.turns.slice();
      if (turns.length > 0) turns[turns.length - 1] = { ...turns[turns.length - 1] };
      turnsCloned = true;
    }
    return turns;
  };
  let pendingSteers = cur.pendingSteers ?? [];
  let browserPreviews = cur.browserPreviews;
  let browserActions = cur.browserActions;
  let takeoverPending = Boolean(cur.takeoverPending);
  let batchProgress = cur.batchProgress;
  let startedAt = cur.startedAt;
  let pending = cur.pendingProposals;
  let resolvedProposalIds = cur.resolvedProposalIds ?? {};
  let toolCallsCount = cur.toolCallsCount;
  let checkpoint = cur.checkpoint;
  let historyWindow = cur.historyWindow;
  let planRounds = cur.planRounds;
  let planRoundsCloned = false;
  const ensurePlanRounds = () => {
    if (!planRoundsCloned) {
      planRounds = cur.planRounds.map((round) => ({ ...round }));
      planRoundsCloned = true;
    }
    return planRounds;
  };
  let usage = cur.usage;

  const control: ControlEventState = {
    status: cur.status,
    stopReason: cur.stopReason ?? null,
    lastBudgetMessage: cur.lastBudgetMessage ?? "",
    workflowPlan: cur.workflowPlan,
    compaction: cur.compaction ?? null,
    siteMemories: cur.siteMemories ?? [],
    toolPlans: cur.toolPlans ?? [],
    validationReport: cur.validationReport ?? null,
    workflowStall: cur.workflowStall ?? null,
    activity: cur.activity,
    lastEventSeq: cur.lastEventSeq ?? 0,
  };

  const pushAssistant = () => {
    const turn = currentAssistant(ensureTurns(), Number(ev.ts) || currentNow, ev.msg_id);
    turn.streaming = true;
    return turn;
  };

  let endedToolNameForControl: string | undefined;
  let toolEndStatusForControl: ToolCall["status"] | undefined;

  switch (kind) {
    case "thinking": {
      const t = pushAssistant();
      const { steps } = ensureStepForEvent(t, ev, { createNew: true });
      t.steps = steps;
      syncTurnDerived(t);
      break;
    }
    case "user_message": {
      startedAt = Number(ev.ts) || currentNow;
      checkpoint = null;
      pendingSteers = [];
      const rawUserText = String(ev.content ?? ev.text ?? "");
      const cleanText = stripOperatorNote(rawUserText);
      const userRefs = mergeChatReferences(
        mergeChatReferences(extractSkillReference(ev), normalizeChatReferences(ev.references)),
        parseOperatorReferences(rawUserText),
      );
      const userAtts = normalizeChatAttachments(ev.attachments);
      const rounds = ensurePlanRounds();
      const prevRound = rounds[rounds.length - 1];
      if (prevRound && !terminalStatuses.has(prevRound.status)) {
        prevRound.status = "completed";
        prevRound.endedAt ||= startedAt;
      }
      rounds.push({
        index: (rounds[rounds.length - 1]?.index ?? 0) + 1,
        goal: cleanText,
        startedAt,
        endedAt: 0,
        status: "running",
        toolCount: 0,
        checkpoints: [],
      });
      if (historyWindow) {
        historyWindow = {
          ...historyWindow,
          roundEnd: historyWindow.roundEnd + 1,
          totalRounds: historyWindow.totalRounds + 1,
        };
      }
      ensureTurns().push({
        id: `u_${ev.msg_id || Math.random().toString(36).slice(2, 8)}`,
        role: "user",
        text: cleanText,
        reasoning: "",
        tools: [],
        steps: [],
        ...(userRefs.length ? { references: userRefs } : {}),
        ...(userAtts.length ? { attachments: userAtts } : {}),
        ts: startedAt,
      });
      break;
    }
    case "assistant_delta": {
      const t = pushAssistant();
      const { steps, index } = ensureStepForEvent(t, ev);
      const stepObj = steps[index];
      const ts = Number(ev.ts) || currentNow;
      if (stepObj.reasoningStreaming) {
        stepObj.reasoningStreaming = false;
        if (!stepObj.reasoningDurationMs && stepObj.reasoningStartedAt) {
          stepObj.reasoningDurationMs = Math.max(1, Math.round((ts - stepObj.reasoningStartedAt) * 1000));
        }
      }
      stepObj.textStreaming = true;
      stepObj.text += String(ev.delta ?? "");
      t.steps = steps;
      syncTurnDerived(t);
      break;
    }
    case "assistant_message": {
      const t = pushAssistant();
      const content = String(ev.content ?? ev.text ?? "");
      const { steps, index } = ensureStepForEvent(t, ev);
      const stepObj = steps[index];
      const ts = Number(ev.ts) || currentNow;
      if (stepObj.reasoningStreaming) {
        stepObj.reasoningStreaming = false;
        if (!stepObj.reasoningDurationMs && stepObj.reasoningStartedAt) {
          stepObj.reasoningDurationMs = Math.max(1, Math.round((ts - stepObj.reasoningStartedAt) * 1000));
        }
      }
      stepObj.text = content;
      stepObj.textStreaming = false;
      stepObj.hasToolCalls = Boolean(ev.has_tool_calls) || stepObj.tools.length > 0;
      t.steps = steps;
      t.streaming = Boolean(ev.has_tool_calls);
      syncTurnDerived(t);
      break;
    }
    case "reasoning_delta": {
      const t = pushAssistant();
      const { steps, index } = ensureStepForEvent(t, ev);
      const stepObj = steps[index];
      const ts = Number(ev.ts) || currentNow;
      if (!stepObj.reasoningStartedAt) stepObj.reasoningStartedAt = ts;
      stepObj.reasoningStreaming = true;
      stepObj.reasoning += String(ev.delta ?? "");
      t.steps = steps;
      syncTurnDerived(t);
      break;
    }
    case "reasoning": {
      const t = pushAssistant();
      const { steps, index } = ensureStepForEvent(t, ev);
      const stepObj = steps[index];
      const ts = Number(ev.ts) || currentNow;
      const incoming = String(ev.content ?? ev.text ?? "");
      if (!stepObj.reasoning || incoming.length > stepObj.reasoning.length) {
        stepObj.reasoning = incoming;
      }
      stepObj.reasoningStreaming = false;
      const explicitMs = Number(ev.duration_ms ?? 0);
      if (explicitMs > 0) {
        stepObj.reasoningDurationMs = explicitMs;
      } else if (!stepObj.reasoningDurationMs && stepObj.reasoningStartedAt) {
        stepObj.reasoningDurationMs = Math.max(1, Math.round((ts - stepObj.reasoningStartedAt) * 1000));
      }
      t.steps = steps;
      syncTurnDerived(t);
      break;
    }
    case "tool_start": {
      const t = pushAssistant();
      const ts = Number(ev.ts) || currentNow;
      const { steps, index } = ensureStepForEvent(t, ev);
      const stepObj = steps[index];
      if (stepObj.reasoningStreaming) {
        stepObj.reasoningStreaming = false;
        if (!stepObj.reasoningDurationMs && stepObj.reasoningStartedAt) {
          stepObj.reasoningDurationMs = Math.max(1, Math.round((ts - stepObj.reasoningStartedAt) * 1000));
        }
      }
      stepObj.textStreaming = false;
      const callId = String(ev.tool_call_id ?? ev.call_id ?? ev.id ?? `c${t.tools.length}`);
      const alreadyExists = stepObj.tools.some((item) => item.callId === callId);
      if (!alreadyExists) {
        toolCallsCount += 1;
        if (planRounds.length > 0) {
          const rounds = ensurePlanRounds();
          rounds[rounds.length - 1].toolCount += 1;
        }
        const call: ToolCall = {
          callId,
          name: String(ev.tool ?? ev.name ?? "tool"),
          args: ev.arguments ?? ev.args,
          status: "running",
          startedAt: ts,
          step: ev.step != null ? Number(ev.step) : stepObj.step,
        };
        stepObj.tools = [...stepObj.tools, call];
      }
      t.steps = steps;
      syncTurnDerived(t);
      break;
    }
    case "tool_end": {
      const t = pushAssistant();
      const ts = Number(ev.ts) || currentNow;
      const id = String(ev.tool_call_id ?? ev.call_id ?? ev.id ?? "");
      const { steps, index } = ensureStepForEvent(t, ev, { callId: id || undefined });
      const stepObj = steps[index];
      const rawResult = String(ev.result_preview ?? ev.result ?? ev.error ?? "");
      const nextStatus = resolveToolEndStatus(ev, rawResult);
      toolEndStatusForControl = nextStatus;
      let matched = false;
      let matchedToolName = "";
      stepObj.tools = stepObj.tools.map((c) => {
        if (c.callId === id || (!id && !matched && c.status === "running")) {
          matched = true;
          matchedToolName = c.name;
          const durationMs =
            Number(ev.duration_ms ?? 0) || (c.startedAt ? Math.max(1, Math.round((ts - c.startedAt) * 1000)) : 0);
          return {
            ...c,
            status: nextStatus,
            result: rawResult,
            endedAt: ts,
            durationMs: durationMs || c.durationMs,
            repeatFailure: Boolean(ev.repeat_failure),
          };
        }
        return c;
      });
      if (!matched && id) {
        stepObj.tools = [
          ...stepObj.tools,
          {
            callId: id,
            name: String(ev.tool ?? ev.name ?? "tool"),
            status: nextStatus,
            result: rawResult,
            startedAt: ts,
            endedAt: ts,
            durationMs: Number(ev.duration_ms ?? 0) || undefined,
            repeatFailure: Boolean(ev.repeat_failure),
            step: ev.step != null ? Number(ev.step) : stepObj.step,
          },
        ];
      }
      t.steps = steps;
      const endedTool = String(ev.tool ?? ev.name ?? matchedToolName ?? "").trim();
      endedToolNameForControl = endedTool;
      if (
        browserActions &&
        (endedTool.startsWith("browser_") ||
          endedTool.startsWith("captcha_") ||
          endedTool === "vision_solve_captcha")
      ) {
        const endedBid = String(ev.browser_id ?? "default").trim() || "default";
        const curAct = browserActions[endedBid];
        if (curAct?.active && curAct.action !== "takeover_requested") {
          browserActions = {
            ...browserActions,
            [endedBid]: { ...curAct, active: false },
          };
        }
      }
      if (nextStatus === "ok") {
        const usedRef = extractToolReference(endedTool, rawResult);
        if (usedRef) t.references = mergeChatReferences(t.references, [usedRef]);
      }
      syncTurnDerived(t);
      break;
    }
    case "reference_used": {
      const usedRef = normalizeOneChatReference(ev);
      if (usedRef) {
        const t = pushAssistant();
        t.references = mergeChatReferences(t.references, [usedRef]);
      }
      break;
    }
    case "waiting_for_human": {
      const t = pushAssistant();
      t.steps = stopStepsStreaming(t, Number(ev.ts) || currentNow);
      t.streaming = false;
      t.reference = undefined;
      t.hitl = normalizeHitlSpec(ev, currentNow);
      break;
    }
    case "reference_requested": {
      const t = pushAssistant();
      t.steps = stopStepsStreaming(t, Number(ev.ts) || currentNow);
      t.streaming = false;
      t.hitl = undefined;
      t.reference = readReferenceRequest(ev);
      break;
    }
    case "reference_decision":
    case "reference_timeout": {
      const reqId = String(ev.request_id || "");
      let matched = false;
      let hasAnyRef = false;
      for (let i = 0; i < turns.length; i += 1) {
        const ref = turns[i].reference;
        if (!ref) continue;
        hasAnyRef = true;
        if (!reqId || !ref.requestId || ref.requestId === reqId) {
          ensureTurns()[i] = { ...turns[i], reference: undefined };
          matched = true;
        }
      }
      if (matched || !hasAnyRef) {
        control.status = "running";
        control.stopReason = null;
        if (kind === "reference_timeout") {
          notify = { message: tr("引用授权已超时，任务继续执行") };
        }
      }
      break;
    }
    case "human_resumed": {
      for (let i = 0; i < turns.length; i += 1) {
        if (turns[i].hitl) ensureTurns()[i] = { ...turns[i], hitl: undefined };
      }
      break;
    }
    case "user_steer": {
      const ts = Number(ev.ts) || currentNow;
      const steerText = stripOperatorNote(String(ev.content ?? ev.text ?? ""));
      const steerRefs = normalizeChatReferences(ev.references);
      const steerAtts = normalizeChatAttachments(ev.attachments);
      const steerId = String(ev.steer_id ?? "");
      const existingIdx = steerId ? pendingSteers.findIndex((item) => item.steerId === steerId) : -1;
      if (existingIdx < 0) {
        pendingSteers = [
          ...pendingSteers,
          {
            id: `u_steer_${steerId || Math.random().toString(36).slice(2, 8)}`,
            role: "user",
            text: steerText,
            reasoning: "",
            tools: [],
            steps: [],
            steered: true,
            steerPending: true,
            ...(steerId ? { steerId } : {}),
            ...(steerRefs.length ? { references: steerRefs } : {}),
            ...(steerAtts.length ? { attachments: steerAtts } : {}),
            ts,
          },
        ];
      } else if (steerRefs.length || steerAtts.length || (steerText && !pendingSteers[existingIdx].text)) {
        const cur = pendingSteers[existingIdx];
        const mergedRefs = mergeChatReferences(cur.references ?? [], steerRefs);
        const mergedAtts = mergeChatAttachments(cur.attachments ?? [], steerAtts);
        pendingSteers = pendingSteers.map((item, idx) =>
          idx === existingIdx
            ? {
                ...item,
                text: item.text || steerText,
                ...(mergedRefs.length ? { references: mergedRefs } : {}),
                ...(mergedAtts.length ? { attachments: mergedAtts } : {}),
              }
            : item,
        );
      }
      break;
    }
    case "steer_applied": {
      const ts = Number(ev.ts) || currentNow;
      const applied = new Set(Array.isArray(ev.steer_ids) ? ev.steer_ids.map(String) : []);
      const prev = cloneLastAssistant(ensureTurns());
      if (prev) {
        prev.streaming = false;
        prev.steps = stopStepsStreaming(prev, ts);
      }
      const matched: Turn[] = [];
      const remaining: Turn[] = [];
      for (const item of pendingSteers) {
        if (!applied.size || !item.steerId || applied.has(item.steerId)) {
          matched.push({ ...item, steerPending: false });
        } else {
          remaining.push(item);
        }
      }
      pendingSteers = remaining;
      if (matched.length === 1) {
        ensureTurns().push(matched[0]);
      } else if (matched.length > 1) {
        const mergedRefs = matched.reduce<ChatReference[]>(
          (acc, item) => mergeChatReferences(acc, item.references ?? []),
          [],
        );
        const mergedAtts = matched.reduce<ChatAttachment[]>(
          (acc, item) => mergeChatAttachments(acc, item.attachments ?? []),
          [],
        );
        ensureTurns().push({
          ...matched[matched.length - 1],
          text: matched.map((item) => item.text).filter(Boolean).join("\n\n"),
          steerPending: false,
          ...(mergedRefs.length ? { references: mergedRefs } : {}),
          ...(mergedAtts.length ? { attachments: mergedAtts } : {}),
        });
      } else if (ev.content) {
        const steerRefs = normalizeChatReferences(ev.references);
        const steerAtts = normalizeChatAttachments(ev.attachments);
        const firstId = Array.isArray(ev.steer_ids) && ev.steer_ids[0] ? String(ev.steer_ids[0]) : "";
        ensureTurns().push({
          id: `u_steer_${firstId || Math.random().toString(36).slice(2, 8)}`,
          role: "user",
          text: stripOperatorNote(String(ev.content)),
          reasoning: "",
          tools: [],
          steps: [],
          steered: true,
          steerPending: false,
          ...(firstId ? { steerId: firstId } : {}),
          ...(steerRefs.length ? { references: steerRefs } : {}),
          ...(steerAtts.length ? { attachments: steerAtts } : {}),
          ts,
        });
      }
      break;
    }
    case "steer_dropped": {
      const dropped = new Set(Array.isArray(ev.steer_ids) ? ev.steer_ids.map(String) : []);
      pendingSteers = dropped.size
        ? pendingSteers.filter((item) => !item.steerId || !dropped.has(item.steerId))
        : [];
      break;
    }
    case "browser_frame": {
      const bid = String(ev.browser_id || "default").trim() || "default";
      const prev = browserPreviews?.[bid];
      const activePrev = prev?.active ? prev : undefined;
      const isActive = ev.active !== false;
      const normEng = (raw: unknown): string => {
        const s = typeof raw === "string" ? raw.trim().toLowerCase() : "";
        if (s === "chrome" || s === "chromium" || s === "patchright") return "chrome";
        if (s === "firefox" || s === "camoucat" || s === "camoufox") return "firefox";
        return "";
      };
      const engine = isActive ? normEng(ev.engine) || normEng(activePrev?.engine) || undefined : undefined;
      browserPreviews = {
        ...(browserPreviews ?? {}),
        [bid]: {
          browserId: bid,
          url: String(ev.url || activePrev?.url || ""),
          title: String(ev.title || activePrev?.title || ""),
          action: String(ev.action || activePrev?.action || ""),
          ...(engine ? { engine } : {}),
          ts: Number(ev.ts) || currentNow,
          seq: Number(ev.seq ?? (prev?.seq ?? 0) + 1),
          hasImage: Boolean(ev.has_image),
          active: isActive,
        },
      };
      break;
    }
    case "browser_action": {
      const bid = String(ev.browser_id || "default").trim() || "default";
      const prev = browserActions?.[bid];
      const actionName = String(ev.action || "");
      const isActive = ev.active !== false;
      const nextUrl = typeof ev.url === "string" && ev.url.trim() ? ev.url.trim() : prev?.url;
      const nextTitle = typeof ev.title === "string" && ev.title.trim() ? ev.title.trim() : prev?.title;
      if (actionName === "takeover_requested") {
        takeoverPending = isActive;
      }
      browserActions = {
        ...(browserActions ?? {}),
        [bid]: {
          browserId: bid,
          action: actionName,
          label: String(ev.label || ""),
          active: isActive,
          ts: Number(ev.ts) || currentNow,
          ...(nextUrl ? { url: nextUrl } : {}),
          ...(nextTitle ? { title: nextTitle } : {}),
        },
      };
      break;
    }
    case "browser_closed": {
      const closedId = String(ev.browser_id || "default").trim() || "default";
      const prev = browserPreviews?.[closedId];
      browserPreviews = {
        ...(browserPreviews ?? {}),
        [closedId]: {
          browserId: closedId,
          url: "",
          title: "",
          action: "",
          ts: Number(ev.ts) || currentNow,
          seq: (prev?.seq ?? 0) + 1,
          hasImage: false,
          active: false,
        },
      };
      if (browserActions?.[closedId]) {
        const nextActions = { ...browserActions };
        delete nextActions[closedId];
        browserActions = nextActions;
      }
      break;
    }
    case "batch_progress": {
      batchProgress = mergeBatchProgressEvent(batchProgress, ev, currentNow);
      break;
    }
    case "budget_exceeded": {
      pendingSteers = [];
      const t = cloneLastAssistant(ensureTurns());
      if (t) t.streaming = false;
      if (ev.message) notify = { message: String(ev.message), error: true };
      break;
    }
    case "recovery_interrupted": {
      pendingSteers = [];
      for (let i = 0; i < turns.length; i += 1) {
        if (turns[i].reference || turns[i].hitl) {
          ensureTurns()[i] = { ...turns[i], reference: undefined, hitl: undefined };
        }
      }
      const t = cloneLastAssistant(ensureTurns());
      if (t) t.streaming = false;
      break;
    }
    case "usage": {
      usage = { ...usage };
      usage.prompt_tokens = Number(ev.prompt_tokens ?? ev.totals?.prompt_tokens ?? usage.prompt_tokens);
      usage.completion_tokens = Number(ev.completion_tokens ?? ev.totals?.completion_tokens ?? usage.completion_tokens);
      usage.cached_tokens = Number(ev.cached_tokens ?? ev.totals?.cached_tokens ?? usage.cached_tokens);
      usage.calls = Number(ev.totals?.calls ?? usage.calls + 1);
      const lastPrompt = ev.last_turn_prompt_tokens ?? ev.totals?.last_turn_prompt_tokens ?? ev.turn?.prompt_tokens;
      if (typeof lastPrompt === "number" && Number.isFinite(lastPrompt) && lastPrompt > 0) {
        usage.last_turn_prompt_tokens = lastPrompt;
      }
      const ctxWin = ev.context_window ?? ev.totals?.context_window;
      if (typeof ctxWin === "number" && Number.isFinite(ctxWin) && ctxWin > 0) {
        usage.context_window = ctxWin;
      }
      const ctxEst = ev.context_window_estimated ?? ev.totals?.context_window_estimated;
      if (typeof ctxEst === "boolean") {
        usage.context_window_estimated = ctxEst;
      }
      const hasEstCost = "estimated_cost_usd" in ev || (ev.totals && "estimated_cost_usd" in ev.totals);
      const estCost = ev.estimated_cost_usd !== undefined ? ev.estimated_cost_usd : ev.totals?.estimated_cost_usd;
      if (typeof estCost === "number" && Number.isFinite(estCost)) {
        usage.estimated_cost_usd = estCost;
      } else if (hasEstCost && estCost === null) {
        usage.estimated_cost_usd = null;
      }
      const limits = ev.totals?.budget_limits;
      if (limits && typeof limits === "object") {
        usage.budget_limits = limits;
      }
      const bd = ev.context_breakdown ?? ev.totals?.context_breakdown;
      if (bd && typeof bd === "object") {
        const sys = Math.max(0, Number(bd.system_tokens ?? 0) || 0);
        const sk = Math.max(0, Number(bd.skills_tokens ?? 0) || 0);
        const hist = Math.max(0, Number(bd.history_tokens ?? 0) || 0);
        const tools = Math.max(0, Number(bd.tools_tokens ?? 0) || 0);
        const tot = Math.max(sys + sk + hist + tools, Number(bd.total_tokens ?? 0) || 0);
        if (tot > 0) {
          usage.context_breakdown = {
            system_tokens: sys,
            skills_tokens: sk,
            history_tokens: hist,
            tools_tokens: tools,
            total_tokens: tot,
          };
        }
      }
      break;
    }
    case "task_checkpoint": {
      const recorded = readCheckpoint(ev.checkpoint);
      if (recorded) {
        checkpoint = recorded;
        if (planRounds.length > 0) {
          const rounds = ensurePlanRounds();
          const activeRound = rounds[rounds.length - 1];
          activeRound.checkpoints = appendCheckpoint(activeRound.checkpoints, recorded);
        }
      }
      break;
    }
    case "vault_proposal_created":
    case "document_proposal_created":
    case "source_proposal_created": {
      const proposalId = String(ev.proposal_id ?? "");
      if (!proposalId || resolvedProposalIds[proposalId]) break;
      const nextTitle = String(ev.title ?? ev.filename ?? ev.site ?? "");
      const nextSite = String(ev.site ?? "");
      let updatedExisting = false;
      for (let tIdx = 0; tIdx < turns.length; tIdx += 1) {
        const turn = turns[tIdx];
        if (!turn.proposals?.length) continue;
        const idx = turn.proposals.findIndex((item) => item.proposalId === proposalId);
        if (idx >= 0) {
          ensureTurns()[tIdx] = {
            ...turn,
            proposals: turn.proposals.map((item, i) =>
              i === idx
                ? {
                    ...item,
                    title: nextTitle || item.title,
                    site: nextSite || item.site,
                    revision: (item.revision ?? 1) + 1,
                  }
                : item,
            ),
          };
          updatedExisting = true;
          break;
        }
      }
      if (!updatedExisting) {
        pending += 1;
        const turn = currentAssistant(ensureTurns(), Number(ev.ts) || currentNow);
        turn.proposals = [
          ...(turn.proposals ?? []),
          {
            kind:
              kind === "vault_proposal_created"
                ? "credential"
                : kind === "source_proposal_created"
                  ? "source_code"
                  : "document",
            proposalId,
            title: nextTitle,
            site: nextSite,
            revision: 1,
          },
        ];
      }
      break;
    }
    case "proposal_resolved": {
      const proposalId = String(ev.proposal_id ?? "").trim();
      if (!proposalId) break;
      const alreadyResolved = Boolean(resolvedProposalIds[proposalId]);
      let removed = false;
      for (let tIdx = 0; tIdx < turns.length; tIdx += 1) {
        const turn = turns[tIdx];
        if (!turn.proposals?.some((item) => item.proposalId === proposalId)) continue;
        removed = true;
        const remaining = turn.proposals.filter((item) => item.proposalId !== proposalId);
        ensureTurns()[tIdx] = {
          ...turn,
          proposals: remaining.length ? remaining : undefined,
        };
      }
      if (!alreadyResolved) {
        resolvedProposalIds = { ...resolvedProposalIds, [proposalId]: true };
        if (removed) {
          pending = Math.max(0, pending - 1);
        }
      }
      break;
    }
    case "failure_breaker":
    case "error":
    case "task_completion": {
      const t = cloneLastAssistant(ensureTurns());
      if (t) t.streaming = false;
      break;
    }
    case "context_compacted": {
      const parsed = readContextCompaction(ev);
      if (parsed && isFresherCompaction(parsed, cur.compaction)) {
        if (parsed.trigger === "overflow_recovery") {
          notify = {
            message: tr("上下文超限，已自动压缩较早历史并重试（折叠 {0} 条）", parsed.coveredMessages),
          };
        } else if (parsed.trigger === "auto") {
          notify = {
            message: tr("已自动压缩较早上下文（折叠 {0} 条历史）", parsed.coveredMessages),
          };
        }
      }
      break;
    }
    default:
      break;
  }

  // Run the unified control reducer shared with replay().
  reduceControlEvent(control, kind, ev, {
    endedToolName: endedToolNameForControl,
    toolEndStatus: toolEndStatusForControl,
    fallbackTs: currentNow,
  });

  if (control.status !== "waiting_for_human") {
    for (let i = 0; i < turns.length; i += 1) {
      if (turns[i].hitl || turns[i].reference) {
        ensureTurns()[i] = { ...turns[i], hitl: undefined, reference: undefined };
      }
    }
  }
  if (control.status !== "running") {
    takeoverPending = false;
    if (browserActions) {
      let anyActive = false;
      for (const item of Object.values(browserActions)) {
        if (item.active) {
          anyActive = true;
          break;
        }
      }
      if (anyActive) {
        const cleared: NonNullable<RunSlice["browserActions"]> = {};
        for (const [bid, item] of Object.entries(browserActions)) {
          cleared[bid] = item.active ? { ...item, active: false } : item;
        }
        browserActions = cleared;
      }
    }
  }
  const terminal = terminalStatuses.has(control.status);
  if (terminal && pendingSteers.length) pendingSteers = [];
  if (terminal) {
    const assistant = cloneLastAssistant(ensureTurns());
    if (assistant) {
      assistant.streaming = false;
      assistant.steps = stopStepsStreaming(assistant, Number(ev.ts) || currentNow);
    }
  }
  const endedAt = terminal ? cur.endedAt || Number(ev.ts) || currentNow : 0;
  const prevLatestRound = planRounds[planRounds.length - 1];
  if (
    prevLatestRound &&
    (prevLatestRound.status !== control.status ||
      (terminal && !prevLatestRound.endedAt && endedAt) ||
      (!terminal && prevLatestRound.endedAt > 0))
  ) {
    const rounds = ensurePlanRounds();
    const latestRound = rounds[rounds.length - 1];
    latestRound.status = control.status;
    if (terminal) latestRound.endedAt ||= endedAt;
    else latestRound.endedAt = 0;
  }

  const toolsChanged =
    kind === "tool_start" ||
    kind === "tool_end" ||
    kind === "tool_plan" ||
    kind === "user_message" ||
    kind === "assistant_message" ||
    kind === "status_change" ||
    kind === "failure_breaker" ||
    kind === "error" ||
    kind === "task_completion" ||
    kind === "recovery_interrupted";
  const toolsRevision = (cur.toolsRevision ?? 0) + (toolsChanged ? 1 : 0);

  return {
    next: {
      ...cur,
      turns,
      pendingSteers,
      browserPreviews,
      browserActions,
      takeoverPending,
      batchProgress,
      resolvedProposalIds,
      lastBudgetMessage: control.lastBudgetMessage,
      stopReason: control.stopReason,
      status: control.status,
      startedAt,
      endedAt,
      usage,
      pendingProposals: pending,
      toolCallsCount,
      toolsRevision,
      checkpoint,
      workflowPlan: control.workflowPlan,
      compaction: control.compaction,
      siteMemories: control.siteMemories,
      toolPlans: control.toolPlans,
      validationReport: control.validationReport,
      workflowStall: control.workflowStall,
      planRounds,
      activity: control.activity,
      lastEventSeq: control.lastEventSeq,
      historyWindow,
    },
    ...(notify ? { notify } : {}),
  };
}
