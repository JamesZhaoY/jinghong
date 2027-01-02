import { create } from "zustand";
import { tr } from "@/i18n";
import { ApiError, patch, post } from "@/lib/api";
import type { BudgetLimits, HitlResumePayload, RunStatus } from "@/lib/types";
import { toast } from "./toast";
import { onRunRemoved, useRuns } from "./runs";
import { useUi } from "./ui";
import {
  dropPendingDeltas,
  flushPendingDeltas,
  isFlushingDeltas,
  registerDeltaApplyHandler,
  registerDeltaBatchHandler,
} from "./events/deltaBatcher";
import {
  eventKeyOf,
  isFresherCompaction,
  isFresherWorkflowPlan,
  lastAssistant,
  nowTs,
  readContextCompaction,
  readEventSeq,
  readWorkflowPlan,
} from "./events/parsers";
import { applyLiveEvent, normalizeEventKind } from "./events/reducer";
import { buildPrependedHistory, buildReplaySlice } from "./events/replay";
import { emptySlice, terminalStatuses, type EventsState } from "./events/types";

export type {
  BatchCaseProgress,
  BatchProgressState,
  BrowserActionState,
  BrowserPreviewState,
  ContextCompactionInfo,
  EventsState,
  HistoryWindow,
  PlanRound,
  RawHistoryWindow,
  RawRunToolSummary,
  RunSlice,
  RunToolSummary,
  RunUsageState,
  SiteMemoryDoc,
  TaskCheckpoint,
} from "./events/types";
export { dropPendingDeltas, enqueueStreamDelta, flushPendingDeltas } from "./events/deltaBatcher";

const seen = new Map<string, number>();
const MAX_SEEN_KEYS = 4000;
const MAX_TERMINAL_RUNS = 10;
const seenSteerIdsByRun = new Map<string, Set<string>>();
const recentRunAccess = new Map<string, number>();
let runAccessSeq = 0;

function touchRun(runId: string) {
  if (!runId) return;
  recentRunAccess.delete(runId);
  recentRunAccess.set(runId, ++runAccessSeq);
}

function getProtectedRunIds(): Set<string> {
  const ui = useUi.getState();
  const protectedIds = new Set<string>();
  if (ui.activeRunId) protectedIds.add(ui.activeRunId);
  if (ui.inspectorRunId) protectedIds.add(ui.inspectorRunId);
  if (ui.stageRunId) protectedIds.add(ui.stageRunId);
  for (const pane of ui.panes) {
    if (pane.runId) protectedIds.add(pane.runId);
  }
  return protectedIds;
}

function evictOverflowRuns(byRun: Record<string, EventsState["byRun"][string]>, keepId?: string) {
  const keys = Object.keys(byRun);
  if (keys.length <= MAX_TERMINAL_RUNS) return byRun;
  const protectedIds = getProtectedRunIds();
  const candidates: Array<{ id: string; at: number }> = [];
  for (const id of keys) {
    if (protectedIds.has(id)) continue;
    const slice = byRun[id];
    if (!slice || !terminalStatuses.has(slice.status)) continue;
    candidates.push({ id, at: id === keepId ? Number.MAX_SAFE_INTEGER : (recentRunAccess.get(id) ?? 0) });
  }
  if (candidates.length <= MAX_TERMINAL_RUNS) return byRun;
  candidates.sort((a, b) => a.at - b.at);
  const excess = candidates.length - MAX_TERMINAL_RUNS;
  const next = { ...byRun };
  for (let i = 0; i < excess; i += 1) {
    const rid = candidates[i].id;
    if (rid === keepId) continue;
    delete next[rid];
    recentRunAccess.delete(rid);
    dropPendingDeltas(rid);
    clearSeenForRun(rid);
  }
  return next;
}

function rememberSeenKey(key: string) {
  seen.set(key, Date.now());
  if (seen.size > MAX_SEEN_KEYS) {
    const excess = seen.size - MAX_SEEN_KEYS;
    let removed = 0;
    for (const oldKey of seen.keys()) {
      seen.delete(oldKey);
      removed += 1;
      if (removed >= excess) break;
    }
  }
}

function markSteerSeen(runId: string, ev: any) {
  const kind = ev?.kind;
  const ids: string[] = [];
  if (kind === "user_steer") {
    const sid = String(ev?.steer_id ?? "").trim();
    if (sid) ids.push(sid);
  } else if ((kind === "steer_applied" || kind === "steer_dropped") && Array.isArray(ev?.steer_ids)) {
    for (const raw of ev.steer_ids) {
      const sid = String(raw ?? "").trim();
      if (sid) ids.push(sid);
    }
  }
  if (!ids.length) return;
  let set = seenSteerIdsByRun.get(runId);
  if (!set) {
    set = new Set();
    seenSteerIdsByRun.set(runId, set);
  }
  for (const sid of ids) set.add(sid);
}

function clearSeenForRun(runId: string) {
  for (const key of seen.keys()) {
    if (key.startsWith(`${runId}|`)) seen.delete(key);
  }
  seenSteerIdsByRun.delete(runId);
}

export const useEvents = create<EventsState>((set, get) => ({
  byRun: {},
  ensure: (runId) => get().byRun[runId] ?? emptySlice(),
  setLoadingInitial: (runId, loading) => {
    if (!runId) return;
    set((s) => {
      const cur = s.byRun[runId] ?? emptySlice();
      if (Boolean(cur.loadingInitial) === loading) return s;
      return {
        byRun: {
          ...s.byRun,
          [runId]: { ...cur, loadingInitial: loading },
        },
      };
    });
  },
  setLoadingOlder: (runId, loading) => {
    if (!runId) return;
    set((s) => {
      const cur = s.byRun[runId];
      if (!cur || Boolean(cur.loadingOlder) === loading) return s;
      return {
        byRun: {
          ...s.byRun,
          [runId]: { ...cur, loadingOlder: loading },
        },
      };
    });
  },
  setBrowserPreview: (runId, preview) => {
    if (!runId || !preview) return;
    const bid = (preview.browserId || "default").trim() || "default";
    set((s) => {
      const cur = s.byRun[runId] ?? emptySlice();
      const prev = cur.browserPreviews?.[bid];
      if (
        prev &&
        prev.browserId === bid &&
        prev.active === preview.active &&
        prev.seq === preview.seq &&
        prev.url === preview.url &&
        prev.title === preview.title &&
        prev.action === preview.action &&
        prev.engine === preview.engine &&
        prev.hasImage === preview.hasImage &&
        prev.ts === preview.ts
      ) {
        return s;
      }
      const nextActions =
        !preview.active && cur.browserActions?.[bid]
          ? (() => {
              const copy = { ...cur.browserActions };
              delete copy[bid];
              return copy;
            })()
          : cur.browserActions;
      return {
        byRun: {
          ...s.byRun,
          [runId]: {
            ...cur,
            browserPreviews: { ...(cur.browserPreviews ?? {}), [bid]: { ...preview, browserId: bid } },
            ...(nextActions !== cur.browserActions ? { browserActions: nextActions } : {}),
          },
        },
      };
    });
  },
  markProposalResolved: (proposalId, runId) => {
    const pid = (proposalId || "").trim();
    if (!pid) return;
    set((s) => {
      let changed = false;
      const nextByRun = { ...s.byRun };
      const targetIds = runId ? [runId] : Object.keys(s.byRun);
      for (const rid of targetIds) {
        const cur = s.byRun[rid];
        if (!cur) continue;
        const alreadyResolved = Boolean(cur.resolvedProposalIds?.[pid]);
        let removedFromTurns = false;
        const nextTurns = cur.turns.map((turn) => {
          if (!turn.proposals?.some((p) => p.proposalId === pid)) return turn;
          removedFromTurns = true;
          const remaining = turn.proposals.filter((p) => p.proposalId !== pid);
          return {
            ...turn,
            proposals: remaining.length ? remaining : undefined,
          };
        });
        const ownsProposal = Boolean(runId && rid === runId) || removedFromTurns;
        if (!ownsProposal || (alreadyResolved && !removedFromTurns)) continue;
        changed = true;
        nextByRun[rid] = {
          ...cur,
          turns: removedFromTurns ? nextTurns : cur.turns,
          resolvedProposalIds: { ...(cur.resolvedProposalIds ?? {}), [pid]: true },
          pendingProposals:
            alreadyResolved || !removedFromTurns
              ? cur.pendingProposals
              : Math.max(0, cur.pendingProposals - 1),
        };
      }
      return changed ? { byRun: nextByRun } : s;
    });
  },
  hydrate: (runId, turns, status) => {
    touchRun(runId);
    set((s) => ({
      byRun: evictOverflowRuns(
        {
          ...s.byRun,
          [runId]: { ...(s.byRun[runId] ?? emptySlice()), turns, status: status ?? s.byRun[runId]?.status ?? "idle" },
        },
        runId,
      ),
    }));
  },
  reset: (runId) => {
    dropPendingDeltas(runId);
    clearSeenForRun(runId);
    touchRun(runId);
    set((s) => ({ byRun: evictOverflowRuns({ ...s.byRun, [runId]: emptySlice() }, runId) }));
  },
  planAction: async (runId, stepId, action, opts) => {
    if (!runId || !stepId) return false;
    if (get().byRun[runId]?.planActionBusy) return false;
    set((state) => {
      const cur = state.byRun[runId] ?? emptySlice();
      return {
        byRun: {
          ...state.byRun,
          [runId]: { ...cur, planActionBusy: { stepId, action } },
        },
      };
    });
    try {
      const res = await post<{
        workflow_plan?: unknown;
        steered?: boolean;
        steer_id?: string;
        steer_content?: string;
        continued?: boolean;
      }>(`/api/agent/runs/${encodeURIComponent(runId)}/plan/action`, {
        step_id: stepId,
        action,
        note: opts?.note ?? "",
        continue_run: Boolean(opts?.continueRun),
        provider_id: opts?.providerId ?? "",
      });
      const nextPlan = readWorkflowPlan(res?.workflow_plan);
      if (nextPlan) {
        set((state) => {
          const cur = state.byRun[runId] ?? emptySlice();
          if (!isFresherWorkflowPlan(nextPlan, cur.workflowPlan)) return state;
          return {
            byRun: {
              ...state.byRun,
              [runId]: { ...cur, workflowPlan: nextPlan },
            },
          };
        });
      }
      if (res?.steered && res.steer_id && res.steer_content) {
        get().recordOptimisticSteer(runId, {
          steerId: String(res.steer_id),
          content: res.steer_content,
        });
      }
      if (res?.continued) {
        void useRuns.getState().load({ force: true });
        toast(tr("已按选定步骤继续执行"));
      } else if (res?.steered) {
        toast(action === "skip" ? tr("已标记跳过并通知当前任务") : tr("已向当前任务发送步骤调整指令"));
      } else {
        toast(action === "skip" ? tr("已标记跳过该步骤") : tr("已更新计划步骤状态"));
      }
      return true;
    } catch (error) {
      toast(error instanceof Error ? error.message : tr("更新计划步骤失败"), true);
      return false;
    } finally {
      set((state) => {
        const cur = state.byRun[runId];
        if (!cur || !cur.planActionBusy) return state;
        return {
          byRun: {
            ...state.byRun,
            [runId]: { ...cur, planActionBusy: null },
          },
        };
      });
    }
  },
  resume: async (runId, noteOrPayload) => {
    const current = get().byRun[runId];
    if (current?.status !== "waiting_for_human" || current.resuming) return false;
    const handoff = lastAssistant(current.turns)?.hitl;
    const setBusy = (resuming: boolean) =>
      set((state) => ({
        byRun: { ...state.byRun, [runId]: { ...state.byRun[runId], resuming } },
      }));
    const body: HitlResumePayload =
      typeof noteOrPayload === "string" ? { note: noteOrPayload } : { ...noteOrPayload };
    setBusy(true);
    try {
      await post(`/api/agent/runs/${encodeURIComponent(runId)}/resume`, body);
      const latest = get().byRun[runId];
      if (latest.status === "waiting_for_human" && lastAssistant(latest.turns)?.hitl === handoff) {
        get().apply(runId, { kind: "human_resumed", ts: nowTs() });
      }
      toast(tr("已提交人工确认"));
      return true;
    } catch (error) {
      if (error instanceof ApiError && error.status === 404) {
        set((state) => {
          const slice = state.byRun[runId];
          if (!slice) return state;
          const clearedTurns = slice.turns.map((turn) => (turn.hitl ? { ...turn, hitl: undefined } : turn));
          return {
            byRun: {
              ...state.byRun,
              [runId]: {
                ...slice,
                turns: clearedTurns,
                status: slice.status === "waiting_for_human" ? "stopped" : slice.status,
                ...(slice.status === "waiting_for_human"
                  ? {
                      stopReason: {
                        code: "server_restarted" as const,
                        message: tr("当前会话已停止或因服务重启中断，无法恢复上一次人工等待。"),
                        hint: tr("可直接输入「继续」基于最新进度重新执行。"),
                        ts: nowTs(),
                      },
                    }
                  : {}),
              },
            },
          };
        });
      }
      toast(error instanceof Error ? error.message : tr("恢复执行失败"), true);
      return false;
    } finally {
      setBusy(false);
    }
  },
  requestTakeover: async (runId, browserId = "", reason = "") => {
    if (!runId) return false;
    const current = get().byRun[runId];
    if (current?.takingOver || current?.takeoverPending) return false;
    const setTakingOver = (takingOver: boolean) =>
      set((state) => {
        const slice = state.byRun[runId];
        if (!slice) return state;
        return { byRun: { ...state.byRun, [runId]: { ...slice, takingOver } } };
      });
    setTakingOver(true);
    try {
      const res = await post<{
        ok?: boolean;
        status?: string;
        taken_over?: boolean;
        pending?: boolean;
        already_waiting?: boolean;
        gate_kind?: string;
      }>(`/api/agent/runs/${encodeURIComponent(runId)}/takeover`, {
        browser_id: browserId || "",
        reason: reason || "",
      });
      if (res?.taken_over === false) {
        const nextStatus = res.status as RunStatus | undefined;
        set((state) => {
          const slice = state.byRun[runId];
          if (!slice) return state;
          const nextActions = slice.browserActions
            ? Object.fromEntries(
                Object.entries(slice.browserActions).map(([k, v]) => [k, v.active ? { ...v, active: false } : v]),
              )
            : slice.browserActions;
          return {
            byRun: {
              ...state.byRun,
              [runId]: {
                ...slice,
                takeoverPending: false,
                browserActions: nextActions,
                ...(nextStatus && nextStatus !== slice.status ? { status: nextStatus } : {}),
              },
            },
          };
        });
        if (nextStatus === "waiting_for_human") {
          toast(tr("当前有待处理的对话确认，请返回对话处理"));
        } else {
          toast(tr("任务当前未在运行，无需接管"));
        }
        void useRuns.getState().load({ force: true });
        return false;
      }
      if (res?.already_waiting) {
        if (get().byRun[runId]?.status === "running") {
          void useRuns.getState().load({ force: true });
        }
        toast(tr("当前已处于手动接管模式"));
      } else if (res?.pending) {
        set((state) => {
          const slice = state.byRun[runId];
          if (!slice || slice.status !== "running") return state;
          return {
            byRun: {
              ...state.byRun,
              [runId]: { ...slice, takeoverPending: true },
            },
          };
        });
        toast(tr("已请求接管，当前操作完成后自动暂停"));
      } else {
        toast(tr("已接管内置浏览器"));
      }
      return true;
    } catch (error) {
      if (error instanceof ApiError && (error.status === 404 || error.status === 409)) {
        set((state) => {
          const slice = state.byRun[runId];
          if (!slice) return state;
          const nextActions = slice.browserActions
            ? Object.fromEntries(
                Object.entries(slice.browserActions).map(([k, v]) => [k, v.active ? { ...v, active: false } : v]),
              )
            : slice.browserActions;
          return {
            byRun: {
              ...state.byRun,
              [runId]: {
                ...slice,
                takeoverPending: false,
                browserActions: nextActions,
                ...(error.status === 404 && slice.status === "running"
                  ? {
                      status: "stopped" as const,
                      stopReason: {
                        code: "server_restarted" as const,
                        message: tr("当前会话已停止或因服务重启中断，已自动解除浏览器锁定。"),
                        hint: tr("可直接操作内置浏览器，或输入「继续」重新执行。"),
                        ts: nowTs(),
                      },
                    }
                  : {}),
              },
            },
          };
        });
        void useRuns.getState().load({ force: true });
      }
      toast(error instanceof Error ? error.message : tr("请求接管浏览器失败"), true);
      return false;
    } finally {
      setTakingOver(false);
    }
  },
  resolveReference: async (runId, decision, scope, requestId) => {
    const current = get().byRun[runId];
    if (current?.status !== "waiting_for_human" || current.resuming) return false;
    const pending = lastAssistant(current.turns)?.reference;
    const reqId = (requestId ?? pending?.requestId ?? "").trim();
    const setBusy = (resuming: boolean) =>
      set((state) => ({
        byRun: { ...state.byRun, [runId]: { ...state.byRun[runId], resuming } },
      }));
    setBusy(true);
    try {
      await post(`/api/agent/runs/${encodeURIComponent(runId)}/reference-approval`, {
        decision,
        scope,
        request_id: reqId,
      });
      const latest = get().byRun[runId];
      const latestPending = lastAssistant(latest?.turns ?? [])?.reference;
      if (latest?.status === "waiting_for_human" && latestPending && (!reqId || latestPending.requestId === reqId)) {
        get().apply(runId, { kind: "reference_decision", request_id: reqId, decision, scope, ts: nowTs() });
      }
      return true;
    } catch (error) {
      if (error instanceof ApiError && (error.status === 404 || error.status === 409)) {
        set((state) => {
          const slice = state.byRun[runId];
          if (!slice) return state;
          const clearedTurns = slice.turns.map((turn) => {
            if (!turn.reference) return turn;
            if (reqId && turn.reference.requestId && turn.reference.requestId !== reqId) return turn;
            return { ...turn, reference: undefined };
          });
          const stillWaiting = clearedTurns.some((turn) => Boolean(turn.reference || turn.hitl));
          return {
            byRun: {
              ...state.byRun,
              [runId]: {
                ...slice,
                turns: clearedTurns,
                status:
                  slice.status === "waiting_for_human" && !stillWaiting
                    ? error.status === 404
                      ? "stopped"
                      : "running"
                    : slice.status,
                ...(slice.status === "waiting_for_human" && !stillWaiting && error.status === 404
                  ? {
                      stopReason: {
                        code: "server_restarted" as const,
                        message: tr("当前会话已停止或因服务重启中断，无法提交上一次授权请求。"),
                        hint: tr("可直接输入「继续」基于最新进度重新执行。"),
                        ts: nowTs(),
                      },
                    }
                  : {}),
              },
            },
          };
        });
      }
      toast(error instanceof Error ? error.message : tr("授权提交失败"), true);
      return false;
    } finally {
      setBusy(false);
    }
  },
  replay: (
    runId,
    raw,
    status,
    usage,
    messages,
    pendingProposals,
    savedCheckpoint,
    rawHistoryWindow,
    updatedAt,
    savedWorkflowPlan,
    savedCompaction,
  ) => {
    dropPendingDeltas(runId);
    clearSeenForRun(runId);
    const nextSlice = buildReplaySlice({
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
      prevSlice: get().byRun[runId],
      onSeenEvent: (ev) => {
        rememberSeenKey(eventKeyOf(runId, ev));
        markSteerSeen(runId, ev);
      },
    });
    touchRun(runId);
    set((s) => ({
      byRun: evictOverflowRuns(
        {
          ...s.byRun,
          [runId]: nextSlice,
        },
        runId,
      ),
    }));
  },
  compactContext: async (runId) => {
    if (!runId) return false;
    const current = get().byRun[runId];
    if (current?.compacting) return false;
    if (current?.status === "running" || current?.status === "waiting_for_human") {
      toast(tr("会话正在执行中，请等待本轮结束后再手动压缩"), true);
      return false;
    }
    set((s) => {
      const cur = s.byRun[runId] ?? emptySlice();
      return { byRun: { ...s.byRun, [runId]: { ...cur, compacting: true } } };
    });
    try {
      const res = await post<{
        ok?: boolean;
        compacted?: boolean;
        reason?: string;
        compaction?: unknown;
        usage?: Record<string, unknown>;
      }>(`/api/agent/runs/${encodeURIComponent(runId)}/compact`, {});
      const parsed = readContextCompaction(res?.compaction);
      if (res?.compacted && parsed) {
        set((s) => {
          const cur = s.byRun[runId] ?? emptySlice();
          const u = res.usage;
          const nextCompaction = isFresherCompaction(parsed, cur.compaction) ? parsed : cur.compaction;
          const nextUsage = (() => {
            if (!u) return cur.usage;
            const finiteNonNeg = (val: unknown, fallback: number) => {
              const n = Number(val);
              return Number.isFinite(n) && n >= 0 ? n : fallback;
            };
            const finitePos = (val: unknown, fallback: number) => {
              const n = Number(val);
              return Number.isFinite(n) && n > 0 ? n : fallback;
            };
            return {
              ...cur.usage,
              prompt_tokens: finiteNonNeg(u.prompt_tokens, cur.usage.prompt_tokens),
              completion_tokens: finiteNonNeg(u.completion_tokens, cur.usage.completion_tokens),
              cached_tokens: finiteNonNeg(u.cached_tokens, cur.usage.cached_tokens),
              calls: finiteNonNeg(u.calls, cur.usage.calls),
              last_turn_prompt_tokens: finitePos(u.last_turn_prompt_tokens, cur.usage.last_turn_prompt_tokens),
              context_window: finitePos(u.context_window, cur.usage.context_window),
              context_window_estimated:
                typeof u.context_window_estimated === "boolean"
                  ? u.context_window_estimated
                  : cur.usage.context_window_estimated,
              estimated_cost_usd:
                typeof u.estimated_cost_usd === "number" && Number.isFinite(u.estimated_cost_usd)
                  ? u.estimated_cost_usd
                  : cur.usage.estimated_cost_usd,
              ...(u.budget_limits && typeof u.budget_limits === "object"
                ? { budget_limits: u.budget_limits as typeof cur.usage.budget_limits }
                : {}),
              ...(u.context_breakdown && typeof u.context_breakdown === "object"
                ? { context_breakdown: u.context_breakdown as typeof cur.usage.context_breakdown }
                : {}),
            };
          })();
          return {
            byRun: {
              ...s.byRun,
              [runId]: {
                ...cur,
                compaction: nextCompaction,
                usage: nextUsage,
              },
            },
          };
        });
        toast(tr("已完成上下文压缩（折叠 {0} 条历史）", parsed.coveredMessages));
        return true;
      }
      const noopReason =
        res?.reason === "当前上下文较短或已完成压缩，暂无需再次压缩。"
          ? tr("当前上下文较短或已完成压缩，暂无需再次压缩。")
          : tr("当前上下文较短，暂无需压缩。");
      toast(noopReason);
      return false;
    } catch (error) {
      toast(error instanceof Error ? error.message : tr("上下文压缩失败"), true);
      return false;
    } finally {
      set((s) => {
        const cur = s.byRun[runId];
        if (!cur || !cur.compacting) return s;
        return { byRun: { ...s.byRun, [runId]: { ...cur, compacting: false } } };
      });
    }
  },
  updateRunBudget: async (runId, limits) => {
    if (!runId) return false;
    try {
      const res = await patch<{
        budget_limits?: BudgetLimits;
        usage?: Record<string, unknown>;
      }>(`/api/agent/runs/${encodeURIComponent(runId)}/budget`, limits);
      set((s) => {
        const cur = s.byRun[runId] ?? emptySlice();
        const nextLimits =
          res?.budget_limits && typeof res.budget_limits === "object"
            ? res.budget_limits
            : (res?.usage?.budget_limits as BudgetLimits | undefined) ?? limits;
        return {
          byRun: {
            ...s.byRun,
            [runId]: {
              ...cur,
              usage: {
                ...cur.usage,
                budget_limits: nextLimits,
              },
            },
          },
        };
      });
      toast(tr("已更新当前会话预算上限"));
      return true;
    } catch (error) {
      toast(error instanceof Error ? error.message : tr("预算上限更新失败"), true);
      return false;
    }
  },
  prependHistory: (runId, raw, messages, rawHistoryWindow, opts) => {
    const cur = get().byRun[runId];
    if (!cur) return;
    set((s) => {
      const latest = s.byRun[runId];
      if (!latest) return s;
      return {
        byRun: {
          ...s.byRun,
          [runId]: buildPrependedHistory({
            latest,
            events: raw,
            messages,
            rawHistoryWindow,
            keepLoading: opts?.keepLoading,
          }),
        },
      };
    });
  },
  recordOptimisticSteer: (runId, payload) => {
    const sid = String(payload?.steerId ?? "").trim();
    if (!runId || !sid) return;
    const latest = get().byRun[runId];
    const wsSeen = Boolean(seenSteerIdsByRun.get(runId)?.has(sid));
    const alreadyPresent = Boolean(
      latest &&
        (latest.pendingSteers.some((item) => item.steerId === sid) ||
          latest.turns.some((item) => item.steerId === sid)),
    );
    if (!latest || terminalStatuses.has(latest.status) || wsSeen || alreadyPresent) return;
    get().apply(runId, {
      kind: "user_steer",
      steer_id: sid,
      content: payload.content,
      queued: true,
      ...(payload.references?.length ? { references: payload.references } : {}),
      ...(payload.attachments?.length ? { attachments: payload.attachments } : {}),
      ts: nowTs(),
    });
  },
  apply: (runId, ev) => {
    const kind = normalizeEventKind(ev);
    if (!kind) return;
    const isEphemeralDelta = kind === "assistant_delta" || kind === "reasoning_delta";
    if (!isEphemeralDelta) {
      if (!isFlushingDeltas()) flushPendingDeltas(runId);
      const seq = readEventSeq(ev);
      const k = eventKeyOf(runId, ev);
      if ((seq > 0 || ev.ts) && seen.has(k)) return;
      if (seq > 0 || ev.ts) rememberSeenKey(k);
      markSteerSeen(runId, ev);
    }

    let pendingNotify: { message: string; error?: boolean } | undefined;
    touchRun(runId);
    set((s) => {
      const cur = s.byRun[runId] ?? emptySlice();
      const { next, notify } = applyLiveEvent(cur, ev);
      pendingNotify = notify;
      if (next === cur) return s;
      const nextByRun = {
        ...s.byRun,
        [runId]: next,
      };
      return {
        byRun: !(runId in s.byRun) || terminalStatuses.has(next.status)
          ? evictOverflowRuns(nextByRun, runId)
          : nextByRun,
      };
    });
    if (pendingNotify) toast(pendingNotify.message, pendingNotify.error);
  },
}));

registerDeltaApplyHandler((runId, ev) => {
  useEvents.getState().apply(runId, ev);
});

registerDeltaBatchHandler((batch) => {
  if (!batch.length) return;
  useEvents.setState((s) => {
    let changed = false;
    let nextByRun = s.byRun;
    for (const item of batch) {
      const kind = normalizeEventKind(item.ev);
      if (kind !== "assistant_delta" && kind !== "reasoning_delta") continue;
      const cur = nextByRun[item.runId] ?? emptySlice();
      const { next } = applyLiveEvent(cur, item.ev);
      if (next !== cur) {
        if (!changed) {
          nextByRun = { ...s.byRun };
          changed = true;
        }
        nextByRun[item.runId] = next;
      }
    }
    return changed ? { byRun: nextByRun } : s;
  });
});

export const useRunSlice = (runId: string) => useEvents((s) => s.byRun[runId]);

onRunRemoved((runId) => {
  if (!runId) return;
  dropPendingDeltas(runId);
  clearSeenForRun(runId);
  recentRunAccess.delete(runId);
  useEvents.setState((s) => {
    if (!(runId in s.byRun)) return s;
    const next = { ...s.byRun };
    delete next[runId];
    return { byRun: next };
  });
});
