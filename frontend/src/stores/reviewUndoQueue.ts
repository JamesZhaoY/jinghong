import { create } from "zustand";
import { ApiError, post } from "@/lib/api";
import { bilingual } from "@/i18n/locale";
import { tr } from "@/i18n";
import { toast } from "@/stores/toast";
import { useEvents } from "@/stores/events";
import { useReviewDrafts } from "@/stores/reviewDrafts";
import { useSystemStatusStore } from "@/stores/systemStatus";

export const REVIEW_UNDO_DELAY_MS = 5000;

export type ProposalDecisionAction = "approve" | "reject";

export interface PendingProposalDecision {
  proposalId: string;
  action: ProposalDecisionAction;
  expectedHash: string;
  note: string;
  kind: string;
  runId?: string;
  title: string;
  queuedAt: number;
  commitAt: number;
}

export interface ProposalReconcileDetail {
  proposalId?: string;
  conflict?: string;
  committed?: boolean;
  undone?: boolean;
  action?: ProposalDecisionAction;
  note?: string;
}

interface ReviewUndoQueueState {
  pending: Record<string, PendingProposalDecision>;
  inflight: Record<string, PendingProposalDecision>;
  enqueue: (
    item: Omit<PendingProposalDecision, "queuedAt" | "commitAt">,
    opts?: { delayMs?: number },
  ) => boolean;
  cancel: (proposalId: string) => boolean;
  commitNow: (proposalId: string) => Promise<void>;
  flushBestEffortOnUnload: () => void;
  resetForTest: () => void;
}

const timers = new Map<string, ReturnType<typeof setTimeout>>();
let unloadListenerBound = false;

function clearTimer(id: string) {
  const handle = timers.get(id);
  if (handle !== undefined) {
    clearTimeout(handle);
    timers.delete(id);
  }
}

function dispatchReconcile(detail?: ProposalReconcileDetail) {
  if (typeof window === "undefined") return;
  window.dispatchEvent(new CustomEvent("jh:proposals-reconcile", { detail }));
}

function dispatchChanged() {
  if (typeof window === "undefined") return;
  window.dispatchEvent(new Event("jh:proposals-changed"));
}

function ensureUnloadListener() {
  if (unloadListenerBound || typeof window === "undefined") return;
  unloadListenerBound = true;
  window.addEventListener("pagehide", () => {
    useReviewUndoQueue.getState().flushBestEffortOnUnload();
  });
}

function successMessage(item: PendingProposalDecision): string {
  if (item.action === "reject") return tr("已驳回， jinghong 会收到原因");
  if (item.kind === "credential") return tr("已批准并写入保险库");
  if (item.kind === "source_code") return tr("已批准并存入源码管理");
  return tr("已批准并归档为文档");
}

export const useReviewUndoQueue = create<ReviewUndoQueueState>((set, get) => ({
  pending: {},
  inflight: {},

  enqueue: (raw, opts) => {
    const id = (raw.proposalId || "").trim();
    if (!id) return false;
    const state = get();
    if (state.pending[id] || state.inflight[id]) return false;
    if (raw.action === "reject" && !raw.note.trim()) return false;

    ensureUnloadListener();
    const delayMs = Math.max(0, opts?.delayMs ?? REVIEW_UNDO_DELAY_MS);
    const now = Date.now();
    const frozen: PendingProposalDecision = {
      proposalId: id,
      action: raw.action,
      expectedHash: raw.expectedHash,
      note: raw.action === "reject" ? raw.note.trim() : raw.note,
      kind: raw.kind,
      runId: raw.runId,
      title: raw.title,
      queuedAt: now,
      commitAt: now + delayMs,
    };

    set((s) => ({ pending: { ...s.pending, [id]: frozen } }));

    // Optimistically decrement global badge; reconciled after server commit or cancel.
    const curCount = useSystemStatusStore.getState().pendingProposals;
    if (curCount > 0) {
      useSystemStatusStore.getState().setPendingProposals(curCount - 1);
    }

    const handle = setTimeout(() => {
      timers.delete(id);
      void get().commitNow(id);
    }, delayMs);
    timers.set(id, handle);

    return true;
  },

  cancel: (proposalId) => {
    const id = (proposalId || "").trim();
    const state = get();
    // Never allow cancelling once commit has started (inflight) or the commit deadline has elapsed.
    if (state.inflight[id]) return false;
    const existing = state.pending[id];
    if (!existing) return false;
    if (Date.now() >= existing.commitAt) return false;

    clearTimer(id);
    set((s) => {
      if (!s.pending[id] || s.inflight[id]) return s;
      const next = { ...s.pending };
      delete next[id];
      return { pending: next };
    });
    const curCount = useSystemStatusStore.getState().pendingProposals;
    useSystemStatusStore.getState().setPendingProposals(curCount + 1);
    useReviewDrafts.getState().restoreAfterUndo(id, existing.note);
    toast(bilingual("已撤销审核操作", "Review action undone"));
    dispatchReconcile({
      proposalId: id,
      undone: true,
      action: existing.action,
      note: existing.note,
    });
    return true;
  },

  commitNow: async (proposalId) => {
    const id = (proposalId || "").trim();
    const state = get();
    const item = state.pending[id];
    if (!item || state.inflight[id]) return;
    clearTimer(id);

    // Atomically move from pending -> inflight BEFORE firing the network request so cancel()
    // immediately returns false and the Undo button disappears synchronously.
    set((s) => {
      const cur = s.pending[id];
      if (!cur || s.inflight[id]) return s;
      const nextPending = { ...s.pending };
      delete nextPending[id];
      return {
        pending: nextPending,
        inflight: { ...s.inflight, [id]: cur },
      };
    });

    try {
      const endpoint =
        item.action === "approve"
          ? `/api/proposals/${encodeURIComponent(id)}/approve`
          : `/api/proposals/${encodeURIComponent(id)}/reject`;
      await post(endpoint, {
        expected_hash: item.expectedHash,
        note: item.note,
      });
      set((s) => {
        const nextInflight = { ...s.inflight };
        delete nextInflight[id];
        return { inflight: nextInflight };
      });
      useEvents.getState().markProposalResolved(id, item.runId || undefined);
      useReviewDrafts.getState().clearAllForProposal(id);
      toast(successMessage(item));
      dispatchChanged();
      dispatchReconcile({ proposalId: id, committed: true, action: item.action });
    } catch (err) {
      set((s) => {
        const nextInflight = { ...s.inflight };
        delete nextInflight[id];
        return { inflight: nextInflight };
      });
      const isConflict = err instanceof ApiError && err.status === 409;
      const detail =
        err instanceof ApiError
          ? err.detail
          : item.action === "approve"
            ? tr("批准失败")
            : tr("驳回失败");
      if (isConflict) {
        useReviewDrafts.getState().setConflict(id, detail);
      }
      toast(detail, true);
      // On 409 conflict or failure, reconcile against server truth instead of resurrecting stale state.
      void useSystemStatusStore.getState().refreshProposals();
      dispatchReconcile({ proposalId: id, conflict: isConflict ? detail : undefined });
    }
  },

  flushBestEffortOnUnload: () => {
    const entries = Object.values(get().pending);
    if (!entries.length) return;
    for (const item of entries) {
      if (get().inflight[item.proposalId]) continue;
      clearTimer(item.proposalId);
      const endpoint =
        item.action === "approve"
          ? `/api/proposals/${encodeURIComponent(item.proposalId)}/approve`
          : `/api/proposals/${encodeURIComponent(item.proposalId)}/reject`;
      try {
        if (typeof fetch === "function") {
          void fetch(endpoint, {
            method: "POST",
            credentials: "same-origin",
            keepalive: true,
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify({
              expected_hash: item.expectedHash,
              note: item.note,
            }),
          });
        }
      } catch {
        /* best-effort on unload; next mount reconciles with server */
      }
    }
    set({ pending: {} });
  },

  resetForTest: () => {
    for (const handle of timers.values()) clearTimeout(handle);
    timers.clear();
    set({ pending: {}, inflight: {} });
  },
}));
