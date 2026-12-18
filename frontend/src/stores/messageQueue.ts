import { tr } from "@/i18n";
import { create } from "zustand";
import { post } from "@/lib/api";
import { useEvents } from "@/stores/events";
import { useRuns } from "@/stores/runs";
import { toast } from "@/stores/toast";

export type BusySendMode = "steer" | "queue";

export interface QueuedMessage {
  id: string;
  prompt: string;
  providerId: string;
  folderId: string;
  referenceTargets: Array<{ id: string; kind: "vault" | "document" }>;
  attachmentIds: string[];
  createdAt: number;
}

const MODE_KEY = "jh.busy_send_mode";
const QUEUE_KEY = "jh.message_queue";
const MAX_QUEUE_PER_RUN = 20;

function readBusyMode(): BusySendMode {
  try {
    return localStorage.getItem(MODE_KEY) === "queue" ? "queue" : "steer";
  } catch {
    return "steer";
  }
}

function saveBusyMode(mode: BusySendMode) {
  try {
    localStorage.setItem(MODE_KEY, mode);
  } catch {
    /* ignore */
  }
}

function readPersistedQueues(): Record<string, QueuedMessage[]> {
  try {
    const raw = sessionStorage.getItem(QUEUE_KEY);
    if (!raw) return {};
    const parsed = JSON.parse(raw);
    if (!parsed || typeof parsed !== "object") return {};
    const out: Record<string, QueuedMessage[]> = {};
    for (const [runId, list] of Object.entries(parsed as Record<string, unknown>)) {
      if (!runId || !Array.isArray(list)) continue;
      const valid = list.filter(
        (item): item is QueuedMessage =>
          Boolean(item) &&
          typeof item === "object" &&
          typeof (item as QueuedMessage).id === "string" &&
          typeof (item as QueuedMessage).prompt === "string"
      );
      if (valid.length) out[runId] = valid.slice(0, MAX_QUEUE_PER_RUN);
    }
    return out;
  } catch {
    return {};
  }
}

function persistQueues(byRun: Record<string, QueuedMessage[]>) {
  try {
    sessionStorage.setItem(QUEUE_KEY, JSON.stringify(byRun));
  } catch {
    /* ignore */
  }
}

function nextQueueId(): string {
  const bytes = new Uint8Array(4);
  crypto.getRandomValues(bytes);
  return "q_" + Array.from(bytes, (b) => b.toString(16).padStart(2, "0")).join("");
}

interface MessageQueueState {
  busyMode: BusySendMode;
  byRun: Record<string, QueuedMessage[]>;
  dispatching: Record<string, boolean>;
  setBusyMode: (mode: BusySendMode) => void;
  enqueue: (
    runId: string,
    payload: Omit<QueuedMessage, "id" | "createdAt">
  ) => QueuedMessage | null;
  remove: (runId: string, id: string) => QueuedMessage | null;
  clear: (runId: string) => void;
  dispatchNext: (runId: string) => Promise<boolean>;
  promoteToSteer: (runId: string, id: string) => Promise<boolean>;
}

export const useMessageQueue = create<MessageQueueState>((set, get) => ({
  busyMode: readBusyMode(),
  byRun: readPersistedQueues(),
  dispatching: {},

  setBusyMode: (busyMode) => {
    saveBusyMode(busyMode);
    set({ busyMode });
  },

  enqueue: (runId, payload) => {
    if (!runId) return null;
    const current = get().byRun[runId] ?? [];
    if (current.length >= MAX_QUEUE_PER_RUN) {
      toast(tr("待发送队列最多保留 {0} 条指令", MAX_QUEUE_PER_RUN), true);
      return null;
    }
    const item: QueuedMessage = {
      ...payload,
      id: nextQueueId(),
      createdAt: Date.now(),
    };
    const nextByRun = { ...get().byRun, [runId]: [...current, item] };
    persistQueues(nextByRun);
    set({ byRun: nextByRun });
    return item;
  },

  remove: (runId, id) => {
    const current = get().byRun[runId] ?? [];
    const target = current.find((item) => item.id === id) ?? null;
    if (!target) return null;
    const remaining = current.filter((item) => item.id !== id);
    const nextByRun = { ...get().byRun };
    if (remaining.length) nextByRun[runId] = remaining;
    else delete nextByRun[runId];
    persistQueues(nextByRun);
    set({ byRun: nextByRun });
    return target;
  },

  clear: (runId) => {
    if (!get().byRun[runId]?.length) return;
    const nextByRun = { ...get().byRun };
    delete nextByRun[runId];
    persistQueues(nextByRun);
    set({ byRun: nextByRun });
  },

  dispatchNext: async (runId) => {
    const state = get();
    if (!runId || state.dispatching[runId]) return false;
    const list = state.byRun[runId] ?? [];
    if (!list.length) return false;
    const [head, ...rest] = list;
    const nextByRun = { ...state.byRun };
    if (rest.length) nextByRun[runId] = rest;
    else delete nextByRun[runId];
    persistQueues(nextByRun);
    set({
      byRun: nextByRun,
      dispatching: { ...state.dispatching, [runId]: true },
    });
    try {
      await post("/api/agent/start", {
        prompt: head.prompt,
        run_id: runId,
        folder_id: head.folderId,
        provider_id: head.providerId,
        reference_targets: head.referenceTargets,
        attachment_ids: head.attachmentIds,
      });
      void useRuns.getState().load();
      return true;
    } catch (err: any) {
      // Restore head item on error so user prompts are never lost.
      const latest = get().byRun[runId] ?? [];
      const restored = { ...get().byRun, [runId]: [head, ...latest] };
      persistQueues(restored);
      set({ byRun: restored });
      toast(err?.message ?? tr("队列指令发送失败"), true);
      return false;
    } finally {
      set((s) => {
        const next = { ...s.dispatching };
        delete next[runId];
        return { dispatching: next };
      });
    }
  },

  promoteToSteer: async (runId, id) => {
    const item = get().remove(runId, id);
    if (!item) return false;
    try {
      const res = await post<{ ok?: boolean; steer_id?: string }>(
        `/api/agent/runs/${encodeURIComponent(runId)}/steer`,
        {
          content: item.prompt,
          reference_targets: item.referenceTargets,
          attachment_ids: item.attachmentIds,
        }
      );
      if (res?.steer_id) {
        useEvents.getState().apply(runId, {
          kind: "user_steer",
          steer_id: String(res.steer_id),
          content: item.prompt || tr("请查看我补充上传的附件。"),
          queued: true,
          ts: Date.now() / 1000,
        });
      }
      toast(tr("已转为运行中插话，将在下一步生效"));
      return true;
    } catch (err: any) {
      const latest = get().byRun[runId] ?? [];
      const restored = { ...get().byRun, [runId]: [item, ...latest] };
      persistQueues(restored);
      set({ byRun: restored });
      toast(err?.message ?? tr("插话发送失败"), true);
      return false;
    }
  },
}));

// Auto-dispatch the next queued follow-up message only when a run transitions cleanly
// from `running` to `completed` (never on manual `stopped`, `error`, or `waiting_for_human`).
const prevStatusByRun = new Map<string, string>();
const pendingTimers = new Map<string, number>();

useEvents.subscribe((state) => {
  for (const [runId, slice] of Object.entries(state.byRun)) {
    const prev = prevStatusByRun.get(runId);
    const cur = slice.status;
    prevStatusByRun.set(runId, cur);

    if (prev !== "running" || cur !== "completed") continue;
    const hasPendingRef = slice.turns.some((t, idx) => idx === slice.turns.length - 1 && t.role === "assistant" && Boolean(t.reference));
    if (hasPendingRef) continue;

    const qState = useMessageQueue.getState();
    if (!(qState.byRun[runId]?.length) || qState.dispatching[runId]) continue;
    if (pendingTimers.has(runId)) continue;

    const timerId = window.setTimeout(() => {
      pendingTimers.delete(runId);
      const liveSlice = useEvents.getState().byRun[runId];
      if (!liveSlice || liveSlice.status !== "completed") return;
      void useMessageQueue.getState().dispatchNext(runId);
    }, 350);
    pendingTimers.set(runId, timerId);
  }
});
