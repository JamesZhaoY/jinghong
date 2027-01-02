import { tr } from "@/i18n";
import { create } from "zustand";
import { del, post } from "@/lib/api";
import type { AttachmentRef, AttachmentRefKind } from "@/stores/attachments";
import { useEvents, type RunSlice } from "@/stores/events";
import { onRunRemoved, useRuns } from "@/stores/runs";
import { toast } from "@/stores/toast";
import type { ChatAttachment, ChatReference } from "@/lib/types";

export type BusySendMode = "steer" | "queue";

export interface QueuedMessage {
  id: string;
  prompt: string;
  providerId: string;
  reasoningEffort?: string;
  folderId: string;
  referenceTargets: Array<{ id: string; kind: AttachmentRefKind }>;
  attachmentIds: string[];
  references?: AttachmentRef[];
  attachments?: ChatAttachment[];
  createdAt: number;
}

const MODE_KEY = "jh.busy_send_mode";
const QUEUE_KEY = "jh.message_queue";
const MAX_QUEUE_PER_RUN = 20;

function readBusyMode(): BusySendMode {
  try {
    if (typeof window === "undefined" || typeof window.localStorage === "undefined") return "steer";
    return window.localStorage.getItem(MODE_KEY) === "queue" ? "queue" : "steer";
  } catch {
    return "steer";
  }
}

function saveBusyMode(mode: BusySendMode) {
  try {
    if (typeof window !== "undefined" && typeof window.localStorage !== "undefined") {
      window.localStorage.setItem(MODE_KEY, mode);
    }
  } catch {
    /* ignore */
  }
}

function isRefKind(val: unknown): val is AttachmentRefKind {
  return val === "vault" || val === "document" || val === "source" || val === "mail" || val === "mail_tag" || val === "run_file";
}

export function sanitizeQueuedMessage(raw: unknown): QueuedMessage | null {
  if (!raw || typeof raw !== "object") return null;
  const r = raw as Record<string, unknown>;
  const id = typeof r.id === "string" ? r.id.trim() : "";
  const prompt = typeof r.prompt === "string" ? r.prompt : "";
  if (!id) return null;
  const referenceTargets: Array<{ id: string; kind: AttachmentRefKind }> = [];
  if (Array.isArray(r.referenceTargets)) {
    for (const item of r.referenceTargets) {
      if (!item || typeof item !== "object") continue;
      const obj = item as Record<string, unknown>;
      const refId = typeof obj.id === "string" ? obj.id.trim() : "";
      const kind = isRefKind(obj.kind) ? obj.kind : null;
      if (refId && kind) referenceTargets.push({ id: refId, kind });
    }
  }
  const attachmentIds: string[] = [];
  if (Array.isArray(r.attachmentIds)) {
    for (const aid of r.attachmentIds) {
      if (typeof aid === "string" && aid.trim()) attachmentIds.push(aid.trim());
    }
  }
  if (!prompt.trim() && attachmentIds.length === 0) return null;
  const references: AttachmentRef[] = [];
  if (Array.isArray(r.references)) {
    for (const item of r.references) {
      if (!item || typeof item !== "object") continue;
      const obj = item as Record<string, unknown>;
      const refId = typeof obj.id === "string" ? obj.id.trim() : "";
      const kind = isRefKind(obj.kind) ? obj.kind : null;
      if (!refId || !kind) continue;
      references.push({
        id: refId,
        kind,
        label: typeof obj.label === "string" && obj.label ? obj.label : refId,
        detail: typeof obj.detail === "string" ? obj.detail : "",
      });
    }
  }
  const attachments: ChatAttachment[] = [];
  if (Array.isArray(r.attachments)) {
    for (const item of r.attachments) {
      if (!item || typeof item !== "object") continue;
      const obj = item as Record<string, unknown>;
      const attId = typeof obj.id === "string" ? obj.id.trim() : "";
      if (!attId) continue;
      const kind = obj.kind === "image" ? "image" : "file";
      attachments.push({
        id: attId,
        kind,
        name: typeof obj.name === "string" && obj.name ? obj.name : "file",
        mimeType: typeof obj.mimeType === "string" ? obj.mimeType : "application/octet-stream",
        size: Number.isFinite(Number(obj.size)) ? Math.max(0, Number(obj.size)) : 0,
        url: typeof obj.url === "string" && obj.url ? obj.url : `/api/agent/uploads/${encodeURIComponent(attId)}`,
        ...(typeof obj.sandboxPath === "string" ? { sandboxPath: obj.sandboxPath } : {}),
        ...(typeof obj.width === "number" ? { width: obj.width } : {}),
        ...(typeof obj.height === "number" ? { height: obj.height } : {}),
        ...(typeof obj.isText === "boolean" ? { isText: obj.isText } : {}),
      });
    }
  }
  return {
    id,
    prompt,
    providerId: typeof r.providerId === "string" ? r.providerId : "",
    ...(typeof r.reasoningEffort === "string" ? { reasoningEffort: r.reasoningEffort } : {}),
    folderId: typeof r.folderId === "string" ? r.folderId : "",
    referenceTargets,
    attachmentIds,
    ...(references.length ? { references } : {}),
    ...(attachments.length ? { attachments } : {}),
    createdAt: Number.isFinite(Number(r.createdAt)) ? Number(r.createdAt) : Date.now(),
  };
}

function readPersistedQueues(): Record<string, QueuedMessage[]> {
  try {
    if (typeof window === "undefined" || typeof window.sessionStorage === "undefined") return {};
    const raw = window.sessionStorage.getItem(QUEUE_KEY);
    if (!raw) return {};
    const parsed = JSON.parse(raw);
    if (!parsed || typeof parsed !== "object") return {};
    const out: Record<string, QueuedMessage[]> = {};
    for (const [runId, list] of Object.entries(parsed as Record<string, unknown>)) {
      if (!runId || !Array.isArray(list)) continue;
      const valid = list
        .map((item) => sanitizeQueuedMessage(item))
        .filter((item): item is QueuedMessage => item !== null);
      if (valid.length) out[runId] = valid.slice(0, MAX_QUEUE_PER_RUN);
    }
    return out;
  } catch {
    return {};
  }
}

function persistQueues(byRun: Record<string, QueuedMessage[]>) {
  try {
    if (typeof window !== "undefined" && typeof window.sessionStorage !== "undefined") {
      window.sessionStorage.setItem(QUEUE_KEY, JSON.stringify(byRun));
    }
  } catch {
    /* ignore */
  }
}

function nextQueueId(): string {
  const bytes = new Uint8Array(4);
  if (typeof crypto !== "undefined" && typeof crypto.getRandomValues === "function") {
    crypto.getRandomValues(bytes);
  } else {
    for (let i = 0; i < bytes.length; i += 1) bytes[i] = Math.floor(Math.random() * 256);
  }
  return "q_" + Array.from(bytes, (b) => b.toString(16).padStart(2, "0")).join("");
}

function bestEffortDiscardUploads(ids: string[]) {
  for (const id of ids) {
    if (!id) continue;
    void del(`/api/agent/uploads/${encodeURIComponent(id)}`).catch(() => {});
  }
}

function hasPendingReference(slice?: RunSlice): boolean {
  if (!slice?.turns?.length) return false;
  for (let i = slice.turns.length - 1; i >= 0; i -= 1) {
    if (slice.turns[i].role === "assistant") return Boolean(slice.turns[i].reference);
  }
  return false;
}

const deletedRunIds = new Set<string>();

function isRunDeleted(runId: string): boolean {
  return deletedRunIds.has(runId);
}

export function clearDeletedRunIdsForTest() {
  deletedRunIds.clear();
}

function toChatReferences(refs?: AttachmentRef[]): ChatReference[] | undefined {
  if (!refs?.length) return undefined;
  return refs.map((ref) => ({
    id: ref.id,
    kind: ref.kind,
    label: ref.label,
    site: ref.detail,
  }));
}

const prevStatusByRun = new Map<string, string>();
const pendingTimers = new Map<string, ReturnType<typeof setTimeout>>();

function clearTimer(runId: string) {
  const timer = pendingTimers.get(runId);
  if (timer !== undefined) {
    clearTimeout(timer);
    pendingTimers.delete(runId);
  }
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
  remove: (
    runId: string,
    id: string,
    opts?: { discardUploads?: boolean }
  ) => QueuedMessage | null;
  clear: (runId: string) => void;
  cancelPendingDispatch: (runId: string) => void;
  purgeRun: (runId: string) => void;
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
    deletedRunIds.delete(runId);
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

  remove: (runId, id, opts) => {
    const current = get().byRun[runId] ?? [];
    const target = current.find((item) => item.id === id) ?? null;
    if (!target) return null;
    const remaining = current.filter((item) => item.id !== id);
    if (!remaining.length) clearTimer(runId);
    const nextByRun = { ...get().byRun };
    if (remaining.length) nextByRun[runId] = remaining;
    else delete nextByRun[runId];
    persistQueues(nextByRun);
    set({ byRun: nextByRun });
    if (opts?.discardUploads && target.attachmentIds.length) {
      bestEffortDiscardUploads(target.attachmentIds);
    }
    return target;
  },

  clear: (runId) => {
    clearTimer(runId);
    const existing = get().byRun[runId];
    if (!existing?.length) return;
    for (const item of existing) {
      if (item.attachmentIds.length) bestEffortDiscardUploads(item.attachmentIds);
    }
    const nextByRun = { ...get().byRun };
    delete nextByRun[runId];
    persistQueues(nextByRun);
    set({ byRun: nextByRun });
  },

  cancelPendingDispatch: (runId) => {
    if (!runId) return;
    clearTimer(runId);
  },

  purgeRun: (runId) => {
    if (!runId) return;
    deletedRunIds.add(runId);
    clearTimer(runId);
    prevStatusByRun.delete(runId);
    const existing = get().byRun[runId];
    if (existing?.length) {
      for (const item of existing) {
        if (item.attachmentIds.length) bestEffortDiscardUploads(item.attachmentIds);
      }
    }
    if (!existing && !get().dispatching[runId]) return;
    const nextByRun = { ...get().byRun };
    delete nextByRun[runId];
    persistQueues(nextByRun);
    set((s) => {
      const nextDispatching = { ...s.dispatching };
      delete nextDispatching[runId];
      return { byRun: nextByRun, dispatching: nextDispatching };
    });
  },

  dispatchNext: async (runId) => {
    if (!runId) return false;
    clearTimer(runId);
    const state = get();
    if (state.dispatching[runId]) return false;
    const liveSlice = useEvents.getState().byRun[runId];
    if (
      liveSlice &&
      (liveSlice.status === "running" ||
        liveSlice.status === "waiting_for_human" ||
        hasPendingReference(liveSlice))
    ) {
      return false;
    }
    if (isRunDeleted(runId)) return false;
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
        ...(head.reasoningEffort !== undefined ? { reasoning_effort: head.reasoningEffort } : {}),
        reference_targets: head.referenceTargets,
        attachment_ids: head.attachmentIds,
      });
      void useRuns.getState().load({ force: true });
      return true;
    } catch (err: any) {
      // Restore head item on error so user prompts are never lost (unless run was purged).
      if (!isRunDeleted(runId)) {
        const latest = get().byRun[runId] ?? [];
        const restored = { ...get().byRun, [runId]: [head, ...latest] };
        persistQueues(restored);
        set({ byRun: restored });
      }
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
    const current = get().byRun[runId] ?? [];
    const originalIndex = current.findIndex((entry) => entry.id === id);
    if (originalIndex < 0) return false;
    const item = get().remove(runId, id, { discardUploads: false });
    if (!item) return false;
    try {
      const res = await post<{
        ok?: boolean;
        steer_id?: string;
        references?: ChatReference[];
        attachments?: ChatAttachment[];
      }>(
        `/api/agent/runs/${encodeURIComponent(runId)}/steer`,
        {
          content: item.prompt,
          reference_targets: item.referenceTargets,
          attachment_ids: item.attachmentIds,
        }
      );
      if (res?.steer_id) {
        useEvents.getState().recordOptimisticSteer(runId, {
          steerId: String(res.steer_id),
          content: item.prompt || tr("请查看我补充上传的附件。"),
          references: res.references?.length ? res.references : toChatReferences(item.references),
          attachments: res.attachments?.length ? res.attachments : item.attachments,
        });
      }
      toast(tr("已转为运行中插话，将在下一步生效"));
      return true;
    } catch (err: any) {
      if (!isRunDeleted(runId)) {
        const latest = get().byRun[runId] ?? [];
        const insertAt = Math.min(originalIndex, latest.length);
        const restoredList = [...latest.slice(0, insertAt), item, ...latest.slice(insertAt)];
        const restored = { ...get().byRun, [runId]: restoredList };
        persistQueues(restored);
        set({ byRun: restored });
      }
      toast(err?.message ?? tr("插话发送失败"), true);
      return false;
    }
  },
}));

onRunRemoved((runId) => {
  useMessageQueue.getState().purgeRun(runId);
});

// Auto-dispatch the next queued follow-up message only when a run transitions cleanly
// from `running` to `completed` (never on manual `stopped`, `error`, `waiting_for_human`,
// `max_steps` budget pause, pending reference approval, or a deleted run).
useEvents.subscribe((state, prevState) => {
  if (state.byRun === prevState.byRun) return;
  for (const runId of prevStatusByRun.keys()) {
    if (!(runId in state.byRun)) {
      prevStatusByRun.delete(runId);
      clearTimer(runId);
    }
  }
  for (const [runId, slice] of Object.entries(state.byRun)) {
    if (slice === prevState.byRun[runId]) continue;
    const prev = prevStatusByRun.get(runId);
    const cur = slice.status;
    prevStatusByRun.set(runId, cur);

    if (cur !== "completed") {
      clearTimer(runId);
      continue;
    }
    if (prev !== "running") continue;
    if (slice.stopReason?.code === "max_steps") continue;
    if (hasPendingReference(slice)) continue;
    if (isRunDeleted(runId)) continue;

    const qState = useMessageQueue.getState();
    if (!(qState.byRun[runId]?.length) || qState.dispatching[runId]) continue;
    if (pendingTimers.has(runId)) continue;

    const timerId = setTimeout(() => {
      pendingTimers.delete(runId);
      const liveSlice = useEvents.getState().byRun[runId];
      if (!liveSlice || liveSlice.status !== "completed") return;
      if (liveSlice.stopReason?.code === "max_steps") return;
      if (hasPendingReference(liveSlice)) return;
      if (isRunDeleted(runId)) return;
      void useMessageQueue.getState().dispatchNext(runId);
    }, 350);
    pendingTimers.set(runId, timerId);
  }
});
