import { tr } from "@/i18n";
import { isToolResultFailure } from "@/chat/toolMeta";
import type {
  ChatReference,
  Prompt,
  RunStatus,
  ToolCall,
  ToolPlanBatch,
  Turn,
  TurnStep,
} from "@/lib/types";
import {
  appendCheckpoint,
  appendToolPlanBatch,
  currentAssistant,
  defaultStopReasonForStatus,
  extractSkillReference,
  extractToolReference,
  lastAssistant,
  mergeBatchProgressEvent,
  mergeChatReferences,
  mergeSiteMemories,
  normalizeChatAttachments,
  normalizeChatReferences,
  normalizeHistoryWindow,
  normalizeHitlSpec,
  normalizeOneChatReference,
  parseOperatorReferences,
  readCheckpoint,
  readContextCompaction,
  readReferenceRequest,
  readSiteMemories,
  readToolPlanBatch,
  readWorkflowPlan,
  resolveToolEndStatus,
  stripOperatorNote,
  stripSteerPrefix,
  syncTurnDerived,
} from "./parsers";
import { normalizeEventKind, reduceControlEvent, type ControlEventState } from "./reducer";
import {
  emptySlice,
  terminalStatuses,
  type BatchProgressState,
  type BrowserActionState,
  type HistoryWindow,
  type PlanRound,
  type RawHistoryWindow,
  type RunSlice,
  type RunUsageState,
  type SiteMemoryDoc,
  type TaskCheckpoint,
} from "./types";

export interface ReplayInput {
  runId: string;
  events: any[];
  status?: RunStatus;
  usage?: Partial<RunUsageState>;
  messages?: any[];
  pendingProposals?: Prompt[];
  savedCheckpoint?: unknown;
  rawHistoryWindow?: RawHistoryWindow;
  updatedAt?: number;
  savedWorkflowPlan?: unknown;
  savedCompaction?: unknown;
  prevSlice?: RunSlice;
  onSeenEvent?: (ev: any) => void;
}

/** Pure replay builder using the exact same `reduceControlEvent` rules as live `applyLiveEvent`. */
export function buildReplaySlice(input: ReplayInput): RunSlice {
  const {
    runId,
    events: raw,
    status,
    usage,
    messages,
    pendingProposals,
    savedCheckpoint,
    rawHistoryWindow,
    updatedAt,
    savedWorkflowPlan,
    savedCompaction,
    prevSlice,
    onSeenEvent,
  } = input;

  const list = Array.isArray(raw) ? raw : [];
  const msgOffset = Math.max(0, Number(rawHistoryWindow?.msg_start ?? 0) || 0);
  const roundOffset = Math.max(0, Number(rawHistoryWindow?.round_start ?? 0) || 0);

  let toolCallsCount = 0;
  let handoff: Turn["hitl"];
  let reference: Turn["reference"];
  let checkpoint = readCheckpoint(savedCheckpoint);
  let latestRequestAt = 0;
  let endedAt = 0;

  const control: ControlEventState = {
    status: "idle",
    stopReason: null,
    lastBudgetMessage: "",
    workflowPlan: readWorkflowPlan(savedWorkflowPlan),
    compaction: readContextCompaction(savedCompaction),
    siteMemories: [],
    toolPlans: [],
    validationReport: null,
    workflowStall: null,
    activity: "thinking",
    lastEventSeq: 0,
  };

  const eventRounds: PlanRound[] = [];
  const orphan: { toolCount: number; checkpoints: TaskCheckpoint[] } = { toolCount: 0, checkpoints: [] };
  const toolEventsById = new Map<
    string,
    {
      callId: string;
      name: string;
      args?: unknown;
      result: string;
      durationMs: number;
      status: ToolCall["status"];
      repeatFailure: boolean;
      step?: number;
      ts: number;
    }
  >();
  const reasoningMetaByMsgId = new Map<string, { durationMs: number; ts: number; text: string; step?: number }>();
  const userEventTs: number[] = [];
  const userEventRefs: ChatReference[][] = [];
  const roundUsedRefs: ChatReference[][] = [];
  let orphanUsedRefs: ChatReference[] = [];
  let pendingPickedRefs: ChatReference[] = [];
  let batchProgress: Record<string, BatchProgressState> | undefined = prevSlice?.batchProgress;
  const browserActions: Record<string, BrowserActionState> = {};
  let takeoverPending = false;

  for (const ev of list) {
    const kind = normalizeEventKind(ev);
    if (!kind) continue;
    onSeenEvent?.(ev);

    if (kind === "batch_progress") {
      batchProgress = mergeBatchProgressEvent(batchProgress, ev, Number(ev.ts ?? 0) || 0);
    }
    if (kind === "browser_action") {
      const bid = String(ev.browser_id || "default").trim() || "default";
      const prev = browserActions[bid];
      const actionName = String(ev.action || "");
      const isActive = ev.active !== false;
      const nextUrl = typeof ev.url === "string" && ev.url.trim() ? ev.url.trim() : prev?.url;
      const nextTitle = typeof ev.title === "string" && ev.title.trim() ? ev.title.trim() : prev?.title;
      if (actionName === "takeover_requested") {
        takeoverPending = isActive;
      }
      browserActions[bid] = {
        browserId: bid,
        action: actionName,
        label: String(ev.label || ""),
        active: isActive,
        ts: Number(ev.ts ?? 0) || 0,
        ...(nextUrl ? { url: nextUrl } : {}),
        ...(nextTitle ? { title: nextTitle } : {}),
      };
    }
    if (kind === "browser_closed") {
      const closedId = String(ev.browser_id || "default").trim() || "default";
      delete browserActions[closedId];
    }

    if (kind === "reference_picked") {
      pendingPickedRefs = mergeChatReferences(pendingPickedRefs, normalizeChatReferences(ev.targets));
    }
    if (kind === "user_steer") {
      // Consume any `reference_picked` emitted by `steer_run` so it cannot leak onto the next `user_message`.
      pendingPickedRefs = [];
    }
    if (kind === "reference_used") {
      const usedRef = normalizeOneChatReference(ev);
      if (usedRef) {
        if (roundUsedRefs.length > 0) {
          const rIdx = roundUsedRefs.length - 1;
          roundUsedRefs[rIdx] = mergeChatReferences(roundUsedRefs[rIdx], [usedRef]);
        } else {
          orphanUsedRefs = mergeChatReferences(orphanUsedRefs, [usedRef]);
        }
      }
    }
    if (kind === "user_message") {
      const ts = Number(ev.ts) || 0;
      const rawUserText = String(ev.content ?? ev.text ?? "");
      const evRefs = mergeChatReferences(
        mergeChatReferences(
          mergeChatReferences(extractSkillReference(ev), pendingPickedRefs),
          normalizeChatReferences(ev.references),
        ),
        parseOperatorReferences(rawUserText),
      );
      pendingPickedRefs = [];
      userEventTs.push(ts);
      userEventRefs.push(evRefs);
      roundUsedRefs.push([]);
      const prev = eventRounds[eventRounds.length - 1];
      if (prev && !terminalStatuses.has(prev.status)) {
        prev.status = "completed";
        prev.endedAt ||= ts;
      }
      eventRounds.push({
        index: eventRounds.length + 1,
        goal: stripOperatorNote(rawUserText),
        startedAt: ts,
        endedAt: 0,
        status: "running",
        toolCount: 0,
        checkpoints: [],
      });
      latestRequestAt = ts || latestRequestAt;
      endedAt = 0;
    }
    if (kind === "reasoning" && ev.msg_id) {
      reasoningMetaByMsgId.set(String(ev.msg_id), {
        durationMs: Number(ev.duration_ms ?? 0) || 0,
        ts: Number(ev.ts ?? 0) || 0,
        text: String(ev.text ?? ev.content ?? ""),
        step: ev.step != null ? Number(ev.step) : undefined,
      });
    }
    if (kind === "task_checkpoint") {
      const recorded = readCheckpoint(ev.checkpoint);
      if (recorded) {
        if (recorded.savedAt >= (checkpoint?.savedAt ?? 0)) checkpoint = recorded;
        const active = eventRounds[eventRounds.length - 1];
        if (active) active.checkpoints = appendCheckpoint(active.checkpoints, recorded);
        else orphan.checkpoints = appendCheckpoint(orphan.checkpoints, recorded);
      }
    }
    if (kind === "tool_start") {
      toolCallsCount += 1;
      const active = eventRounds[eventRounds.length - 1];
      if (active) active.toolCount += 1;
      else orphan.toolCount += 1;
      const callId = String(ev.tool_call_id ?? ev.call_id ?? ev.id ?? "");
      if (callId) {
        toolEventsById.set(callId, {
          callId,
          name: String(ev.tool ?? ev.name ?? "tool"),
          args: ev.arguments ?? ev.args,
          result: "",
          durationMs: 0,
          status: "running",
          repeatFailure: false,
          step: ev.step != null ? Number(ev.step) : undefined,
          ts: Number(ev.ts ?? 0) || 0,
        });
      }
    }

    let endedToolNameForControl: string | undefined;
    let toolEndStatusForControl: ToolCall["status"] | undefined;
    if (kind === "tool_end") {
      const callId = String(ev.tool_call_id ?? ev.call_id ?? ev.id ?? "");
      const prev = callId ? toolEventsById.get(callId) : undefined;
      const endedTool = String(ev.tool ?? ev.name ?? prev?.name ?? "").trim();
      const rawRes = String(ev.result_preview ?? ev.result ?? ev.error ?? "");
      const toolStatus = resolveToolEndStatus(ev, rawRes);
      endedToolNameForControl = endedTool;
      toolEndStatusForControl = toolStatus;
      if (callId) {
        toolEventsById.set(callId, {
          callId,
          name: endedTool || "tool",
          args: prev?.args,
          result: rawRes,
          durationMs: Number(ev.duration_ms ?? prev?.durationMs ?? 0) || 0,
          status: toolStatus,
          repeatFailure: Boolean(ev.repeat_failure),
          step: ev.step != null ? Number(ev.step) : prev?.step,
          ts: prev?.ts || Number(ev.ts ?? 0) || 0,
        });
      }
    }

    if (kind === "waiting_for_human") {
      reference = undefined;
      handoff = normalizeHitlSpec(ev);
    }
    if (kind === "reference_requested") {
      handoff = undefined;
      reference = readReferenceRequest(ev);
    }
    if (kind === "reference_decision" || kind === "reference_timeout") {
      const reqId = String(ev.request_id || "");
      if (!reqId || !reference?.requestId || reference.requestId === reqId) {
        reference = undefined;
        control.status = "running";
        control.stopReason = null;
      }
    }

    reduceControlEvent(control, kind, ev, {
      endedToolName: endedToolNameForControl,
      toolEndStatus: toolEndStatusForControl,
    });

    const activeRound = eventRounds[eventRounds.length - 1];
    if (activeRound) {
      activeRound.status = control.status;
      if (terminalStatuses.has(control.status)) {
        activeRound.endedAt ||= Number(ev.ts) || 0;
      } else {
        activeRound.endedAt = 0;
      }
    }
    if (terminalStatuses.has(control.status)) {
      endedAt ||= Number(ev.ts) || 0;
    } else {
      endedAt = 0;
    }
    if (control.status !== "waiting_for_human") {
      handoff = undefined;
      reference = undefined;
    }
  }

  const runStatus =
    status === "error" && control.status === "validation_failed" ? "validation_failed" : (status ?? control.status);
  let stopReason = control.stopReason;
  if (runStatus === "running" || runStatus === "waiting_for_human") {
    stopReason = null;
  } else if (runStatus === "completed" && stopReason?.code !== "max_steps") {
    stopReason = null;
  } else if ((runStatus === "stopped" || runStatus === "error" || runStatus === "validation_failed") && !stopReason) {
    stopReason = defaultStopReasonForStatus(runStatus);
  }

  const turns: Turn[] = [];
  const history = Array.isArray(messages) ? messages : [];
  const toolResultById = new Map<string, { content: string; name: string }>();
  for (const message of history) {
    if (message?.role === "tool" && message.tool_call_id) {
      toolResultById.set(String(message.tool_call_id), {
        content: String(message.content ?? ""),
        name: String(message.name ?? ""),
      });
    }
  }
  const seenCallIds = new Set<string>();
  const seenMsgIds = new Set<string>();
  for (let mIdx = 0; mIdx < history.length; mIdx += 1) {
    const message = history[mIdx];
    const absIdx = msgOffset + mIdx;
    const role = message?.role;
    if (role === "user") {
      const rawContent = String(message?.content ?? "");
      const strippedNote = stripOperatorNote(rawContent);
      const { text, steered: prefixSteered } = stripSteerPrefix(strippedNote);
      const steered = Boolean(message?.steered) || prefixSteered;
      const userAtts = normalizeChatAttachments(message?.attachments);
      if ((!text.trim() && userAtts.length === 0) || (!steered && /^\[(?:熔断|恢复信息|系统|内部|提示|人工接管)/.test(text))) {
        continue;
      }
      const userRefs = mergeChatReferences(
        normalizeChatReferences(message?.references),
        parseOperatorReferences(rawContent),
      );
      turns.push({
        id: `u_m${absIdx}`,
        role: "user",
        text,
        reasoning: "",
        tools: [],
        steps: [],
        ...(steered ? { steered: true } : {}),
        ...(userRefs.length ? { references: userRefs } : {}),
        ...(userAtts.length ? { attachments: userAtts } : {}),
        ts: Number(message?.ts ?? 0),
      });
    } else if (role === "assistant") {
      const text = String(message?.content ?? "");
      const reasoning = String(message?.reasoning ?? message?.reasoning_content ?? "");
      const rawTcs = Array.isArray(message?.tool_calls) ? message.tool_calls : [];
      if (!text.trim() && !reasoning.trim() && rawTcs.length === 0) continue;
      const msgId = message?.msg_id ? String(message.msg_id) : "";
      if (msgId) seenMsgIds.add(msgId);
      const rMeta = msgId ? reasoningMetaByMsgId.get(msgId) : undefined;
      const stepTs = Number(message?.ts ?? rMeta?.ts ?? 0);
      const assistant = currentAssistant(turns, stepTs, `m${absIdx}`);
      const steps = assistant.steps ?? (assistant.steps = []);
      const tools: ToolCall[] = rawTcs.map((tc: any, idx: number) => {
        const callId = String(tc?.id ?? `tc_m${absIdx}_${steps.length}_${idx}`);
        seenCallIds.add(callId);
        const name = String(tc?.name ?? tc?.function?.name ?? "tool");
        let args = tc?.arguments ?? tc?.function?.arguments;
        if (typeof args === "string") {
          try {
            args = JSON.parse(args);
          } catch {
            /* keep raw string */
          }
        }
        const evMeta = toolEventsById.get(callId);
        const msgRes = toolResultById.get(callId);
        const evRes = evMeta?.result || "";
        const msgContent = msgRes?.content || "";
        const rawResult = msgContent.length > evRes.length ? msgContent : (evRes || msgContent);
        const resultCap = name === "workflow_run_batch" ? 8000 : 1200;
        const usedRef = extractToolReference(name, msgContent || rawResult);
        if (usedRef) {
          assistant.references = mergeChatReferences(assistant.references, [usedRef]);
        }
        const callStatus: ToolCall["status"] = evMeta
          ? evMeta.status
          : msgRes
            ? isToolResultFailure(rawResult)
              ? "fail"
              : "ok"
            : runStatus === "running"
              ? "running"
              : "ok";
        return {
          callId,
          name,
          args: args ?? evMeta?.args,
          result: rawResult ? rawResult.slice(0, resultCap) : "",
          status: callStatus,
          startedAt: evMeta?.ts || stepTs || undefined,
          durationMs: evMeta?.durationMs || undefined,
          repeatFailure: evMeta?.repeatFailure,
          step: evMeta?.step ?? (typeof message?.step === "number" ? message.step : undefined),
        };
      });
      const stepObj: TurnStep = {
        id: msgId || `s_m${absIdx}_${steps.length}`,
        step: typeof message?.step === "number" ? message.step : rMeta?.step,
        msgId: msgId || undefined,
        reasoning,
        reasoningDurationMs: Number(message?.reasoning_ms ?? rMeta?.durationMs ?? 0) || undefined,
        text,
        tools,
        ts: stepTs || tools[0]?.startedAt || 0,
      };
      steps.push(stepObj);
      syncTurnDerived(assistant);
    }
  }

  const pending = (pendingProposals ?? []).filter(
    (item) => item.run_id === runId && item.id && (!item.status || item.status === "pending"),
  );
  if (pending.length) {
    currentAssistant(turns, 0).proposals = pending.map((item) => ({
      kind:
        item.kind === "credential" ? "credential" : item.kind === "source_code" ? "source_code" : "document",
      proposalId: item.id,
      title: item.title || item.site,
      site: item.site,
      ...(item.content_hash ? { contentHash: item.content_hash } : {}),
    }));
  }

  let pendingSteers: Turn[] = [];
  if (runStatus === "running" || runStatus === "waiting_for_human") {
    let tailStart = 0;
    for (let i = list.length - 1; i >= 0; i -= 1) {
      if (list[i]?.kind === "user_message") {
        tailStart = i + 1;
        break;
      }
    }
    const trailingEvents = list.slice(tailStart);
    for (const ev of trailingEvents) {
      if (!ev || typeof ev !== "object") continue;
      if (ev.kind === "user_steer") {
        const sid = String(ev.steer_id ?? "");
        const exists = Boolean(sid && pendingSteers.some((item) => item.steerId === sid));
        if (!exists) {
          const steerRefs = normalizeChatReferences(ev.references);
          const steerAtts = normalizeChatAttachments(ev.attachments);
          pendingSteers.push({
            id: `u_steer_${sid || `r${pendingSteers.length}`}`,
            role: "user",
            text: stripOperatorNote(String(ev.content ?? ev.text ?? "")),
            reasoning: "",
            tools: [],
            steps: [],
            steered: true,
            steerPending: true,
            ...(sid ? { steerId: sid } : {}),
            ...(steerRefs.length ? { references: steerRefs } : {}),
            ...(steerAtts.length ? { attachments: steerAtts } : {}),
            ts: Number(ev.ts ?? 0),
          });
        }
      } else if (ev.kind === "steer_applied" || ev.kind === "steer_dropped") {
        const resolved = new Set(Array.isArray(ev.steer_ids) ? ev.steer_ids.map(String) : []);
        if (!resolved.size) {
          pendingSteers = [];
        } else {
          pendingSteers = pendingSteers.filter((item) => Boolean(item.steerId && !resolved.has(item.steerId)));
        }
      }
    }
    if (turns.length) {
      const assistant = currentAssistant(turns, 0);
      const steps = assistant.steps ?? (assistant.steps = []);
      for (const ev of trailingEvents) {
        if (!ev || typeof ev !== "object") continue;
        if (ev.kind === "reference_used") {
          const usedRef = normalizeOneChatReference(ev);
          if (usedRef) assistant.references = mergeChatReferences(assistant.references, [usedRef]);
        }
        if (ev.kind === "tool_start") {
          const callId = String(ev.tool_call_id ?? ev.call_id ?? ev.id ?? "");
          if (!callId || seenCallIds.has(callId)) continue;
          seenCallIds.add(callId);
          const evMeta = toolEventsById.get(callId);
          const stepNum = ev.step != null ? Number(ev.step) : undefined;
          let targetStep = steps.find((s) => stepNum !== undefined && s.step === stepNum);
          if (!targetStep) {
            targetStep = {
              id: `s_live_${steps.length}`,
              step: stepNum,
              reasoning: "",
              text: "",
              tools: [],
              ts: Number(ev.ts ?? 0),
            };
            steps.push(targetStep);
          }
          targetStep.tools.push({
            callId,
            name: evMeta?.name ?? String(ev.tool ?? ev.name ?? "tool"),
            args: evMeta?.args ?? ev.arguments ?? ev.args,
            result: evMeta?.result ?? "",
            status: evMeta?.status ?? "running",
            startedAt: evMeta?.ts || Number(ev.ts ?? 0) || undefined,
            durationMs: evMeta?.durationMs || undefined,
            repeatFailure: evMeta?.repeatFailure,
            step: stepNum,
          });
          syncTurnDerived(assistant);
        }
      }
      if (runStatus === "running") {
        const lastEv = trailingEvents[trailingEvents.length - 1];
        if (lastEv?.kind === "thinking") {
          const mid = lastEv.msg_id ? String(lastEv.msg_id) : "";
          if (!mid || !seenMsgIds.has(mid)) {
            steps.push({
              id: mid || `s_live_${steps.length}`,
              msgId: mid || undefined,
              step: lastEv.step != null ? Number(lastEv.step) : undefined,
              reasoning: "",
              text: "",
              tools: [],
              ts: Number(lastEv.ts ?? 0),
            });
          }
        }
        assistant.streaming = true;
      }
    }
  }

  if (runStatus === "waiting_for_human" && reference) {
    currentAssistant(turns, 0).reference = reference;
  } else if (runStatus === "waiting_for_human") {
    currentAssistant(turns, handoff?.at ?? 0).hitl = handoff ?? { reason: tr("需要人工确认"), note: "", at: 0 };
  }

  const userTurns = turns.filter((turn) => turn.role === "user" && !turn.steered);
  const roundAssistants: (Turn | null)[] = [];
  let assistCursor = -1;
  for (const turn of turns) {
    if (turn.role === "user" && !turn.steered) {
      assistCursor += 1;
      roundAssistants[assistCursor] = null;
    } else if (turn.role === "assistant" && assistCursor >= 0) {
      roundAssistants[assistCursor] = turn;
    }
  }
  const tsOffset = userTurns.length - userEventTs.length;
  for (let j = 0; j < userEventTs.length; j += 1) {
    const targetIdx = tsOffset + j;
    if (targetIdx >= 0 && targetIdx < userTurns.length) {
      if (!userTurns[targetIdx].ts && userEventTs[j] > 0) {
        userTurns[targetIdx].ts = userEventTs[j];
      }
      if (userEventRefs[j]?.length) {
        userTurns[targetIdx].references = mergeChatReferences(userTurns[targetIdx].references, userEventRefs[j]);
      }
      if (roundUsedRefs[j]?.length) {
        const targetAssistant = roundAssistants[targetIdx];
        if (targetAssistant) {
          targetAssistant.references = mergeChatReferences(targetAssistant.references, roundUsedRefs[j]);
        } else if (targetIdx === userTurns.length - 1) {
          const created = currentAssistant(turns, 0);
          created.references = mergeChatReferences(created.references, roundUsedRefs[j]);
          roundAssistants[targetIdx] = created;
        }
      }
    }
  }
  if (orphanUsedRefs.length > 0) {
    if (roundAssistants.length > 0) {
      const orphanIdx = roundUsedRefs.length > 0 ? Math.max(0, tsOffset - 1) : roundAssistants.length - 1;
      const dstAssistant = roundAssistants[orphanIdx];
      if (dstAssistant) {
        dstAssistant.references = mergeChatReferences(dstAssistant.references, orphanUsedRefs);
      }
    } else {
      const dstAssistant = lastAssistant(turns);
      if (dstAssistant) {
        dstAssistant.references = mergeChatReferences(dstAssistant.references, orphanUsedRefs);
      }
    }
  } else if (userTurns.length === 0 && roundUsedRefs.length > 0) {
    const dstAssistant = lastAssistant(turns);
    if (dstAssistant) {
      const allUsed = roundUsedRefs.reduce<ChatReference[]>((acc, refs) => mergeChatReferences(acc, refs), []);
      if (allUsed.length) dstAssistant.references = mergeChatReferences(dstAssistant.references, allUsed);
    }
  }

  const totalHistoryTools = turns.reduce((sum, turn) => sum + turn.tools.length, 0);
  if (totalHistoryTools > toolCallsCount) toolCallsCount = totalHistoryTools;
  const windowTotalTools = Number(rawHistoryWindow?.total_tool_calls ?? 0) || 0;
  if (windowTotalTools > toolCallsCount) toolCallsCount = windowTotalTools;

  let planRounds: PlanRound[] = [];
  if (userTurns.length > 0) {
    const assistantToolCounts: number[] = [];
    let roundCursor = -1;
    for (const turn of turns) {
      if (turn.role === "user" && !turn.steered) {
        roundCursor += 1;
        assistantToolCounts[roundCursor] = 0;
      } else if (turn.role === "assistant" && roundCursor >= 0) {
        assistantToolCounts[roundCursor] += turn.tools.length;
      }
    }
    planRounds = userTurns.map((turn, idx) => ({
      index: roundOffset + idx + 1,
      goal: turn.text,
      startedAt: turn.ts,
      endedAt: 0,
      status: idx === userTurns.length - 1 ? runStatus : "completed",
      toolCount: assistantToolCounts[idx] ?? 0,
      checkpoints: [],
    }));
    const offset = planRounds.length - eventRounds.length;
    for (let j = 0; j < eventRounds.length; j += 1) {
      const targetIdx = offset + j;
      if (targetIdx < 0 || targetIdx >= planRounds.length) continue;
      const src = eventRounds[j];
      const dst = planRounds[targetIdx];
      dst.startedAt = src.startedAt || dst.startedAt;
      dst.endedAt = src.endedAt;
      dst.toolCount = Math.max(dst.toolCount, src.toolCount);
      dst.checkpoints = src.checkpoints.slice();
      dst.status =
        targetIdx === planRounds.length - 1
          ? runStatus
          : terminalStatuses.has(src.status)
            ? src.status
            : "completed";
    }
    if (orphan.toolCount > 0 || orphan.checkpoints.length > 0) {
      const orphanIdx = eventRounds.length > 0 ? Math.max(0, offset - 1) : planRounds.length - 1;
      const dst = planRounds[orphanIdx];
      if (dst) {
        dst.toolCount = Math.max(dst.toolCount, orphan.toolCount);
        for (const cp of orphan.checkpoints) dst.checkpoints = appendCheckpoint(dst.checkpoints, cp);
      }
    }
  } else if (eventRounds.length > 0) {
    planRounds = eventRounds.map((round, idx) => ({
      ...round,
      index: roundOffset + idx + 1,
      status:
        idx === eventRounds.length - 1
          ? runStatus
          : terminalStatuses.has(round.status)
            ? round.status
            : "completed",
    }));
  }

  const persistedCp = readCheckpoint(savedCheckpoint);
  if (persistedCp && planRounds.length > 0) {
    const firstLoadedStart = planRounds[0].startedAt;
    const belongsToUnloadedEarlierRound =
      Boolean(rawHistoryWindow?.has_more) &&
      persistedCp.savedAt > 0 &&
      firstLoadedStart > 0 &&
      persistedCp.savedAt < firstLoadedStart;
    if (!belongsToUnloadedEarlierRound) {
      let targetIdx = planRounds.length - 1;
      if (persistedCp.savedAt > 0) {
        for (let i = planRounds.length - 1; i >= 0; i -= 1) {
          if (planRounds[i].startedAt > 0 && planRounds[i].startedAt <= persistedCp.savedAt) {
            targetIdx = i;
            break;
          }
        }
      }
      planRounds[targetIdx].checkpoints = appendCheckpoint(planRounds[targetIdx].checkpoints, persistedCp);
    }
  }

  const historyWindow = normalizeHistoryWindow(rawHistoryWindow, history.length, planRounds.length, toolCallsCount);
  const base = prevSlice ?? emptySlice();

  if (runStatus !== "running") {
    takeoverPending = false;
    for (const [bid, item] of Object.entries(browserActions)) {
      if (item.active) browserActions[bid] = { ...item, active: false };
    }
  }

  const rawForkedFrom = usage?.forked_from;
  const forkedFrom =
    rawForkedFrom && typeof rawForkedFrom === "object" && String(rawForkedFrom.run_id ?? "").trim()
      ? {
          run_id: String(rawForkedFrom.run_id).trim(),
          title: String(rawForkedFrom.title ?? "").trim(),
          round_index: Number(rawForkedFrom.round_index ?? 0) || 1,
          ...(rawForkedFrom.total_rounds != null ? { total_rounds: Number(rawForkedFrom.total_rounds) || 0 } : {}),
          ...(rawForkedFrom.forked_at != null ? { forked_at: Number(rawForkedFrom.forked_at) || 0 } : {}),
          ...(rawForkedFrom.source_exists !== undefined ? { source_exists: Boolean(rawForkedFrom.source_exists) } : {}),
        }
      : base.forkedFrom ?? null;

  return {
    ...base,
    turns,
    pendingSteers,
    browserActions,
    takingOver: false,
    takeoverPending,
    batchProgress: batchProgress ?? base.batchProgress ?? {},
    lastBudgetMessage: control.lastBudgetMessage,
    stopReason,
    toolCallsCount,
    toolsRevision: (base.toolsRevision ?? 0) + 1,
    status: runStatus,
    startedAt: latestRequestAt,
    endedAt: terminalStatuses.has(runStatus) ? endedAt : 0,
    activity: control.activity,
    checkpoint: checkpoint && checkpoint.savedAt >= latestRequestAt ? checkpoint : null,
    workflowPlan: control.workflowPlan,
    compaction: control.compaction,
    forkedFrom,
    siteMemories: mergeSiteMemories(base.siteMemories ?? [], control.siteMemories),
    toolPlans: control.toolPlans,
    validationReport: control.validationReport,
    workflowStall: terminalStatuses.has(runStatus) ? null : control.workflowStall,
    planRounds,
    pendingProposals: pending.length,
    resolvedProposalIds: {},
    lastEventSeq: control.lastEventSeq,
    hydrated: true,
    hydratedUpdatedAt: Number(updatedAt ?? 0) || 0,
    loadingInitial: false,
    loadingOlder: false,
    historyWindow,
    usage: {
      prompt_tokens: Number(usage?.prompt_tokens ?? 0),
      completion_tokens: Number(usage?.completion_tokens ?? 0),
      cached_tokens: Number(usage?.cached_tokens ?? 0),
      calls: Number(usage?.calls ?? 0),
      last_turn_prompt_tokens: Number(usage?.last_turn_prompt_tokens ?? 0),
      context_window: Number(usage?.context_window ?? 0),
      context_window_estimated: usage?.context_window_estimated !== false,
      estimated_cost_usd:
        typeof usage?.estimated_cost_usd === "number" && Number.isFinite(usage.estimated_cost_usd)
          ? usage.estimated_cost_usd
          : null,
      budget_limits: usage?.budget_limits,
      ...(usage?.context_breakdown && typeof usage.context_breakdown === "object"
        ? {
            context_breakdown: {
              system_tokens: Math.max(0, Number(usage.context_breakdown.system_tokens ?? 0) || 0),
              skills_tokens: Math.max(0, Number(usage.context_breakdown.skills_tokens ?? 0) || 0),
              history_tokens: Math.max(0, Number(usage.context_breakdown.history_tokens ?? 0) || 0),
              tools_tokens: Math.max(0, Number(usage.context_breakdown.tools_tokens ?? 0) || 0),
              total_tokens: Math.max(0, Number(usage.context_breakdown.total_tokens ?? 0) || 0),
            },
          }
        : {}),
      ...(forkedFrom ? { forked_from: forkedFrom } : {}),
    },
  };
}

export interface PrependHistoryInput {
  latest: RunSlice;
  events: any[];
  messages?: any[];
  rawHistoryWindow?: RawHistoryWindow;
  keepLoading?: boolean;
}

/** Pure builder for prepending older paginated rounds onto an existing RunSlice. */
export function buildPrependedHistory(input: PrependHistoryInput): RunSlice {
  const { latest, events: raw, messages, rawHistoryWindow, keepLoading } = input;
  const history = Array.isArray(messages) ? messages : [];
  const list = Array.isArray(raw) ? raw : [];
  const curWin = latest.historyWindow;
  const nextWin = normalizeHistoryWindow(rawHistoryWindow, history.length, 0, latest.toolCallsCount);

  if (curWin && nextWin.msgStart >= curWin.msgStart) {
    return {
      ...latest,
      loadingOlder: keepLoading ? latest.loadingOlder : false,
      historyWindow: latest.historyWindow
        ? { ...latest.historyWindow, hasMore: false, remainingRounds: 0 }
        : undefined,
    };
  }

  const msgOffset = nextWin.msgStart;
  const roundOffset = nextWin.roundStart;
  const toolEventsById = new Map<
    string,
    {
      callId: string;
      name: string;
      args?: unknown;
      result: string;
      durationMs: number;
      status: ToolCall["status"];
      hasEnd: boolean;
      repeatFailure: boolean;
      step?: number;
      ts: number;
    }
  >();
  const reasoningMetaByMsgId = new Map<string, { durationMs: number; ts: number; text: string; step?: number }>();
  const userEventTs: number[] = [];
  const userEventRefs: ChatReference[][] = [];
  const roundUsedRefs: ChatReference[][] = [];
  const eventRounds: PlanRound[] = [];
  let olderToolPlans: ToolPlanBatch[] = [];
  let olderSiteMemories: SiteMemoryDoc[] = [];
  let pendingPickedRefs: ChatReference[] = [];
  let roundStatus: RunStatus = "completed";

  for (const ev of list) {
    const kind = normalizeEventKind(ev);
    if (!kind) continue;
    if (kind === "reference_picked") {
      pendingPickedRefs = mergeChatReferences(pendingPickedRefs, normalizeChatReferences(ev.targets));
    }
    if (kind === "user_steer") {
      pendingPickedRefs = [];
    }
    if (kind === "reference_used") {
      const usedRef = normalizeOneChatReference(ev);
      if (usedRef && roundUsedRefs.length > 0) {
        const rIdx = roundUsedRefs.length - 1;
        roundUsedRefs[rIdx] = mergeChatReferences(roundUsedRefs[rIdx], [usedRef]);
      }
    }
    if (kind === "user_message") {
      const ts = Number(ev.ts) || 0;
      const rawUserText = String(ev.content ?? ev.text ?? "");
      const evRefs = mergeChatReferences(
        mergeChatReferences(
          mergeChatReferences(extractSkillReference(ev), pendingPickedRefs),
          normalizeChatReferences(ev.references),
        ),
        parseOperatorReferences(rawUserText),
      );
      pendingPickedRefs = [];
      userEventTs.push(ts);
      userEventRefs.push(evRefs);
      roundUsedRefs.push([]);
      const prevRound = eventRounds[eventRounds.length - 1];
      if (prevRound && !terminalStatuses.has(prevRound.status)) {
        prevRound.status = "completed";
        prevRound.endedAt ||= ts;
      }
      roundStatus = "running";
      eventRounds.push({
        index: roundOffset + eventRounds.length + 1,
        goal: stripOperatorNote(rawUserText),
        startedAt: ts,
        endedAt: 0,
        status: "running",
        toolCount: 0,
        checkpoints: [],
      });
    }
    if (kind === "reasoning" && ev.msg_id) {
      reasoningMetaByMsgId.set(String(ev.msg_id), {
        durationMs: Number(ev.duration_ms ?? 0) || 0,
        ts: Number(ev.ts ?? 0) || 0,
        text: String(ev.text ?? ev.content ?? ""),
        step: ev.step != null ? Number(ev.step) : undefined,
      });
    }
    if (kind === "task_checkpoint") {
      const recorded = readCheckpoint(ev.checkpoint);
      const activeRound = eventRounds[eventRounds.length - 1];
      if (recorded && activeRound) {
        activeRound.checkpoints = appendCheckpoint(activeRound.checkpoints, recorded);
      }
    }
    if (kind === "tool_plan") {
      const batch = readToolPlanBatch(ev);
      if (batch) olderToolPlans = appendToolPlanBatch(olderToolPlans, batch);
    }
    if (kind === "site_memory") {
      const docs = readSiteMemories(ev);
      if (docs.length) olderSiteMemories = mergeSiteMemories(olderSiteMemories, docs);
    }
    if (kind === "tool_start") {
      const activeRound = eventRounds[eventRounds.length - 1];
      if (activeRound) activeRound.toolCount += 1;
      const callId = String(ev.tool_call_id ?? ev.call_id ?? ev.id ?? "");
      if (callId) {
        toolEventsById.set(callId, {
          callId,
          name: String(ev.tool ?? ev.name ?? "tool"),
          args: ev.arguments ?? ev.args,
          result: "",
          durationMs: 0,
          status: "ok",
          hasEnd: false,
          repeatFailure: false,
          step: ev.step != null ? Number(ev.step) : undefined,
          ts: Number(ev.ts ?? 0) || 0,
        });
      }
    }
    if (kind === "tool_end") {
      const callId = String(ev.tool_call_id ?? ev.call_id ?? ev.id ?? "");
      if (callId) {
        const prev = toolEventsById.get(callId);
        const rawRes = String(ev.result_preview ?? ev.result ?? ev.error ?? "");
        toolEventsById.set(callId, {
          callId,
          name: String(ev.tool ?? prev?.name ?? "tool"),
          args: prev?.args,
          result: rawRes,
          durationMs: Number(ev.duration_ms ?? prev?.durationMs ?? 0) || 0,
          status: resolveToolEndStatus(ev, rawRes),
          hasEnd: true,
          repeatFailure: Boolean(ev.repeat_failure),
          step: ev.step != null ? Number(ev.step) : prev?.step,
          ts: prev?.ts || Number(ev.ts ?? 0) || 0,
        });
      }
    }
    if (kind === "status_change" && ev.status) {
      roundStatus = ev.status === "error" && String(roundStatus) === "validation_failed" ? "validation_failed" : ev.status;
    }
    if (kind === "budget_exceeded") {
      roundStatus = "stopped";
    }
    if (kind === "task_completion") {
      roundStatus = ev.validation === "failed" ? "validation_failed" : (ev.status || "completed");
    }
    if (kind === "error" || kind === "failure_breaker") {
      roundStatus = "error";
    }
    const curRound = eventRounds[eventRounds.length - 1];
    if (curRound) {
      curRound.status = roundStatus;
      if (
        terminalStatuses.has(roundStatus) &&
        (kind === "status_change" ||
          kind === "task_completion" ||
          kind === "error" ||
          kind === "failure_breaker" ||
          kind === "budget_exceeded")
      ) {
        curRound.endedAt ||= Number(ev.ts) || 0;
      }
    }
  }

  const toolResultById = new Map<string, { content: string; name: string }>();
  for (const message of history) {
    if (message?.role === "tool" && message.tool_call_id) {
      toolResultById.set(String(message.tool_call_id), {
        content: String(message.content ?? ""),
        name: String(message.name ?? ""),
      });
    }
  }

  const olderTurns: Turn[] = [];
  for (let mIdx = 0; mIdx < history.length; mIdx += 1) {
    const message = history[mIdx];
    const absIdx = msgOffset + mIdx;
    const role = message?.role;
    if (role === "user") {
      const rawContent = String(message?.content ?? "");
      const strippedNote = stripOperatorNote(rawContent);
      const { text, steered: prefixSteered } = stripSteerPrefix(strippedNote);
      const steered = Boolean(message?.steered) || prefixSteered;
      const userAtts = normalizeChatAttachments(message?.attachments);
      if ((!text.trim() && userAtts.length === 0) || (!steered && /^\[(?:熔断|恢复信息|系统|内部|提示|人工接管)/.test(text))) {
        continue;
      }
      const userRefs = mergeChatReferences(
        normalizeChatReferences(message?.references),
        parseOperatorReferences(rawContent),
      );
      olderTurns.push({
        id: `u_m${absIdx}`,
        role: "user",
        text,
        reasoning: "",
        tools: [],
        steps: [],
        ...(steered ? { steered: true } : {}),
        ...(userRefs.length ? { references: userRefs } : {}),
        ...(userAtts.length ? { attachments: userAtts } : {}),
        ts: Number(message?.ts ?? 0),
      });
    } else if (role === "assistant") {
      const text = String(message?.content ?? "");
      const reasoning = String(message?.reasoning ?? message?.reasoning_content ?? "");
      const rawTcs = Array.isArray(message?.tool_calls) ? message.tool_calls : [];
      if (!text.trim() && !reasoning.trim() && rawTcs.length === 0) continue;
      const msgId = message?.msg_id ? String(message.msg_id) : "";
      const rMeta = msgId ? reasoningMetaByMsgId.get(msgId) : undefined;
      const stepTs = Number(message?.ts ?? rMeta?.ts ?? 0);
      const assistant = currentAssistant(olderTurns, stepTs, `m${absIdx}`);
      const steps = assistant.steps ?? (assistant.steps = []);
      const tools: ToolCall[] = rawTcs.map((tc: any, idx: number) => {
        const callId = String(tc?.id ?? `tc_m${absIdx}_${steps.length}_${idx}`);
        const name = String(tc?.name ?? tc?.function?.name ?? "tool");
        let args = tc?.arguments ?? tc?.function?.arguments;
        if (typeof args === "string") {
          try {
            args = JSON.parse(args);
          } catch {
            /* keep raw string */
          }
        }
        const evMeta = toolEventsById.get(callId);
        const msgRes = toolResultById.get(callId);
        const evRes = evMeta?.result || "";
        const msgContent = msgRes?.content || "";
        const rawResult = msgContent.length > evRes.length ? msgContent : (evRes || msgContent);
        const resultCap = name === "workflow_run_batch" ? 8000 : 1200;
        const usedRef = extractToolReference(name, msgContent || rawResult);
        if (usedRef) {
          assistant.references = mergeChatReferences(assistant.references, [usedRef]);
        }
        const callStatus: ToolCall["status"] = evMeta?.hasEnd
          ? evMeta.status
          : msgRes
            ? isToolResultFailure(rawResult)
              ? "fail"
              : "ok"
            : "ok";
        return {
          callId,
          name,
          args: args ?? evMeta?.args,
          result: rawResult ? rawResult.slice(0, resultCap) : "",
          status: callStatus,
          startedAt: evMeta?.ts || stepTs || undefined,
          durationMs: evMeta?.durationMs || undefined,
          repeatFailure: evMeta?.repeatFailure,
          step: evMeta?.step ?? (typeof message?.step === "number" ? message.step : undefined),
        };
      });
      const stepObj: TurnStep = {
        id: msgId || `s_m${absIdx}_${steps.length}`,
        step: typeof message?.step === "number" ? message.step : rMeta?.step,
        msgId: msgId || undefined,
        reasoning,
        reasoningDurationMs: Number(message?.reasoning_ms ?? rMeta?.durationMs ?? 0) || undefined,
        text,
        tools,
        ts: stepTs || tools[0]?.startedAt || 0,
      };
      steps.push(stepObj);
      syncTurnDerived(assistant);
    }
  }

  const olderUserTurns = olderTurns.filter((turn) => turn.role === "user" && !turn.steered);
  const roundAssistants: (Turn | null)[] = [];
  let assistCursor = -1;
  for (const turn of olderTurns) {
    if (turn.role === "user" && !turn.steered) {
      assistCursor += 1;
      roundAssistants[assistCursor] = null;
    } else if (turn.role === "assistant" && assistCursor >= 0) {
      roundAssistants[assistCursor] = turn;
    }
  }
  const tsOffset = olderUserTurns.length - userEventTs.length;
  for (let j = 0; j < userEventTs.length; j += 1) {
    const targetIdx = tsOffset + j;
    if (targetIdx >= 0 && targetIdx < olderUserTurns.length) {
      if (!olderUserTurns[targetIdx].ts && userEventTs[j] > 0) {
        olderUserTurns[targetIdx].ts = userEventTs[j];
      }
      if (userEventRefs[j]?.length) {
        olderUserTurns[targetIdx].references = mergeChatReferences(
          olderUserTurns[targetIdx].references,
          userEventRefs[j],
        );
      }
      if (roundUsedRefs[j]?.length) {
        const dst = roundAssistants[targetIdx];
        if (dst) dst.references = mergeChatReferences(dst.references, roundUsedRefs[j]);
      }
    }
  }

  const assistantToolCounts: number[] = [];
  let roundCursor = -1;
  for (const turn of olderTurns) {
    if (turn.role === "user" && !turn.steered) {
      roundCursor += 1;
      assistantToolCounts[roundCursor] = 0;
    } else if (turn.role === "assistant" && roundCursor >= 0) {
      assistantToolCounts[roundCursor] += turn.tools.length;
    }
  }
  const olderPlanRounds: PlanRound[] = olderUserTurns.map((turn, idx) => ({
    index: roundOffset + idx + 1,
    goal: turn.text,
    startedAt: turn.ts,
    endedAt: 0,
    status: "completed",
    toolCount: assistantToolCounts[idx] ?? 0,
    checkpoints: [],
  }));
  const prOffset = olderPlanRounds.length - eventRounds.length;
  for (let j = 0; j < eventRounds.length; j += 1) {
    const targetIdx = prOffset + j;
    if (targetIdx < 0 || targetIdx >= olderPlanRounds.length) continue;
    const src = eventRounds[j];
    const dst = olderPlanRounds[targetIdx];
    dst.startedAt = src.startedAt || dst.startedAt;
    dst.endedAt = src.endedAt;
    dst.toolCount = Math.max(dst.toolCount, src.toolCount);
    dst.checkpoints = src.checkpoints.slice();
    dst.status = terminalStatuses.has(src.status) ? src.status : "completed";
  }

  const latestWin = latest.historyWindow;
  if (latestWin && nextWin.msgStart >= latestWin.msgStart) {
    return {
      ...latest,
      loadingOlder: keepLoading ? latest.loadingOlder : false,
    };
  }
  const existingTurnIds = new Set(latest.turns.map((t) => t.id));
  const uniqueOlderTurns = olderTurns.filter((t) => !existingTurnIds.has(t.id));
  const existingRoundIdxs = new Set(latest.planRounds.map((r) => r.index));
  const uniqueOlderRounds = olderPlanRounds.filter((r) => !existingRoundIdxs.has(r.index));
  let mergedToolPlans = olderToolPlans.slice();
  for (const batch of latest.toolPlans) {
    mergedToolPlans = appendToolPlanBatch(mergedToolPlans, batch);
  }
  const mergedToolSummary = nextWin.toolSummary ?? latestWin?.toolSummary;
  const mergedWin: HistoryWindow = {
    msgStart: nextWin.msgStart,
    msgEnd: Math.max(latestWin?.msgEnd ?? 0, nextWin.msgEnd),
    totalMessages: Math.max(latestWin?.totalMessages ?? 0, nextWin.totalMessages),
    roundStart: nextWin.roundStart,
    roundEnd: Math.max(latestWin?.roundEnd ?? 0, nextWin.roundEnd),
    totalRounds: Math.max(latestWin?.totalRounds ?? 0, nextWin.totalRounds),
    hasMore: nextWin.hasMore,
    remainingRounds: nextWin.remainingRounds,
    totalToolCalls: Math.max(latestWin?.totalToolCalls ?? 0, nextWin.totalToolCalls, latest.toolCallsCount),
    ...(mergedToolSummary ? { toolSummary: mergedToolSummary } : {}),
  };
  return {
    ...latest,
    turns: [...uniqueOlderTurns, ...latest.turns],
    planRounds: [...uniqueOlderRounds, ...latest.planRounds],
    toolPlans: mergedToolPlans,
    siteMemories: mergeSiteMemories(olderSiteMemories, latest.siteMemories ?? []),
    toolCallsCount: Math.max(latest.toolCallsCount, mergedWin.totalToolCalls),
    toolsRevision: (latest.toolsRevision ?? 0) + 1,
    loadingOlder: keepLoading ? latest.loadingOlder : false,
    historyWindow: mergedWin,
  };
}
