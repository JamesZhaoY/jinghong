import { create } from "zustand";

export interface ProposalDraftSession {
  /** Field snapshot when editing began (three-way merge base). */
  base: Record<string, string>;
  /** Only fields explicitly edited by this window. */
  edits: Record<string, string>;
  /** Explicit operator choice for same-field conflicts (`"server"` or `"local"`). */
  resolutions: Record<string, "server" | "local">;
}

/**
 * In-memory-only app-level store for review drafts, edit flags, and per-proposal notes.
 *
 * Intentionally NOT persisted to localStorage/sessionStorage so sensitive credential edits
 * never touch browser storage while still surviving view switches during the 5s Undo window.
 */
interface ReviewDraftsState {
  selectedProposalId: string;
  draftsById: Record<string, ProposalDraftSession>;
  editingById: Record<string, boolean>;
  notesById: Record<string, string>;
  showDiffById: Record<string, boolean>;
  conflictById: Record<string, string>;
  setSelectedProposalId: (id: string | ((cur: string) => string)) => void;
  updateDraft: (
    proposalId: string,
    updater: (existing: ProposalDraftSession | undefined) => ProposalDraftSession | undefined,
  ) => void;
  setEditing: (proposalId: string, editing: boolean) => void;
  setNote: (proposalId: string, note: string) => void;
  setShowDiff: (proposalId: string, show: boolean | ((cur: boolean) => boolean)) => void;
  setConflict: (proposalId: string, message: string) => void;
  clearDraft: (proposalId: string) => void;
  clearAllForProposal: (proposalId: string) => void;
  restoreAfterUndo: (proposalId: string, note?: string) => void;
  prune: (validIds: Set<string>, keepIds?: Set<string>) => void;
  reset: () => void;
}

function omitKey<T>(map: Record<string, T>, key: string): Record<string, T> {
  if (!(key in map)) return map;
  const next = { ...map };
  delete next[key];
  return next;
}

function filterMap<T>(
  map: Record<string, T>,
  validIds: Set<string>,
  keepIds?: Set<string>,
): Record<string, T> {
  let changed = false;
  const next: Record<string, T> = {};
  for (const [id, val] of Object.entries(map)) {
    if (validIds.has(id) || keepIds?.has(id)) {
      next[id] = val;
    } else {
      changed = true;
    }
  }
  return changed ? next : map;
}

export const useReviewDrafts = create<ReviewDraftsState>((set) => ({
  selectedProposalId: "",
  draftsById: {},
  editingById: {},
  notesById: {},
  showDiffById: {},
  conflictById: {},

  setSelectedProposalId: (next) =>
    set((s) => {
      const value = typeof next === "function" ? next(s.selectedProposalId) : next;
      return value === s.selectedProposalId ? s : { selectedProposalId: value };
    }),

  updateDraft: (proposalId, updater) =>
    set((s) => {
      const nextVal = updater(s.draftsById[proposalId]);
      if (nextVal === undefined) {
        return { draftsById: omitKey(s.draftsById, proposalId) };
      }
      return { draftsById: { ...s.draftsById, [proposalId]: nextVal } };
    }),

  setEditing: (proposalId, editing) =>
    set((s) => ({
      editingById: editing ? { ...s.editingById, [proposalId]: true } : omitKey(s.editingById, proposalId),
    })),

  setNote: (proposalId, note) =>
    set((s) => ({
      notesById: note ? { ...s.notesById, [proposalId]: note } : omitKey(s.notesById, proposalId),
    })),

  setShowDiff: (proposalId, show) =>
    set((s) => {
      const cur = Boolean(s.showDiffById[proposalId]);
      const nextVal = typeof show === "function" ? show(cur) : show;
      return {
        showDiffById: nextVal ? { ...s.showDiffById, [proposalId]: true } : omitKey(s.showDiffById, proposalId),
      };
    }),

  setConflict: (proposalId, message) =>
    set((s) => ({
      conflictById: message ? { ...s.conflictById, [proposalId]: message } : omitKey(s.conflictById, proposalId),
    })),

  clearDraft: (proposalId) =>
    set((s) => ({
      draftsById: omitKey(s.draftsById, proposalId),
      editingById: omitKey(s.editingById, proposalId),
      conflictById: omitKey(s.conflictById, proposalId),
      showDiffById: omitKey(s.showDiffById, proposalId),
    })),

  clearAllForProposal: (proposalId) =>
    set((s) => ({
      draftsById: omitKey(s.draftsById, proposalId),
      editingById: omitKey(s.editingById, proposalId),
      notesById: omitKey(s.notesById, proposalId),
      conflictById: omitKey(s.conflictById, proposalId),
      showDiffById: omitKey(s.showDiffById, proposalId),
    })),

  restoreAfterUndo: (proposalId, note) =>
    set((s) => ({
      selectedProposalId: proposalId,
      notesById: note ? { ...s.notesById, [proposalId]: note } : s.notesById,
    })),

  prune: (validIds, keepIds) =>
    set((s) => ({
      draftsById: filterMap(s.draftsById, validIds, keepIds),
      editingById: filterMap(s.editingById, validIds, keepIds),
      notesById: filterMap(s.notesById, validIds, keepIds),
      conflictById: filterMap(s.conflictById, validIds, keepIds),
      showDiffById: filterMap(s.showDiffById, validIds, keepIds),
    })),

  reset: () =>
    set({
      selectedProposalId: "",
      draftsById: {},
      editingById: {},
      notesById: {},
      showDiffById: {},
      conflictById: {},
    }),
}));
