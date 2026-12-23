import { create } from "zustand";
import { onRunRemoved } from "./runs";
import type { InspectorTab } from "./ui";

export interface EvidenceDraftState {
  query: string;
  kind: string;
  compareA: string;
  compareB: string;
}

interface DraftsState {
  composerText: Record<string, string>;
  inspectorTab: InspectorTab;
  evidenceByRun: Record<string, EvidenceDraftState>;
  setComposerText: (key: string, value: string) => void;
  clearComposerText: (key: string) => void;
  setInspectorTab: (tab: InspectorTab) => void;
  patchEvidenceDraft: (runId: string, patch: Partial<EvidenceDraftState>) => void;
}

const EMPTY_EVIDENCE_DRAFT: EvidenceDraftState = {
  query: "",
  kind: "",
  compareA: "",
  compareB: "",
};

export const useDrafts = create<DraftsState>((set) => ({
  composerText: {},
  inspectorTab: "exec",
  evidenceByRun: {},
  setComposerText: (key, value) =>
    set((s) => {
      if (!key) return s;
      if (!value) {
        if (!(key in s.composerText)) return s;
        const next = { ...s.composerText };
        delete next[key];
        return { composerText: next };
      }
      if (s.composerText[key] === value) return s;
      const next = { ...s.composerText, [key]: value };
      const keys = Object.keys(next);
      if (keys.length > 80) {
        for (const oldKey of keys.slice(0, keys.length - 80)) {
          if (oldKey !== key) delete next[oldKey];
        }
      }
      return { composerText: next };
    }),
  clearComposerText: (key) =>
    set((s) => {
      if (!key || !(key in s.composerText)) return s;
      const next = { ...s.composerText };
      delete next[key];
      return { composerText: next };
    }),
  setInspectorTab: (tab) => set({ inspectorTab: tab }),
  patchEvidenceDraft: (runId, patch) =>
    set((s) => {
      if (!runId) return s;
      const prev = s.evidenceByRun[runId] ?? EMPTY_EVIDENCE_DRAFT;
      return {
        evidenceByRun: {
          ...s.evidenceByRun,
          [runId]: { ...prev, ...patch },
        },
      };
    }),
}));

export function getEmptyEvidenceDraft(): EvidenceDraftState {
  return EMPTY_EVIDENCE_DRAFT;
}

onRunRemoved((runId) => {
  if (!runId) return;
  useDrafts.setState((s) => {
    const hasComposer = runId in s.composerText;
    const hasEvidence = runId in s.evidenceByRun;
    if (!hasComposer && !hasEvidence) return s;
    const composerText = hasComposer ? { ...s.composerText } : s.composerText;
    const evidenceByRun = hasEvidence ? { ...s.evidenceByRun } : s.evidenceByRun;
    if (hasComposer) delete composerText[runId];
    if (hasEvidence) delete evidenceByRun[runId];
    return { composerText, evidenceByRun };
  });
});
