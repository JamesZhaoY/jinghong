import { create } from "zustand";
import { onRunRemoved } from "./runs";

export type AttachmentRefKind = "document" | "source" | "vault" | "mail" | "mail_tag" | "run_file";

export interface AttachmentRef {
  id: string;
  kind: AttachmentRefKind;
  label: string;
  detail: string;
}

interface AttachmentState {
  byComposer: Record<string, AttachmentRef[]>;
  add: (composer: string, ref: AttachmentRef) => void;
  remove: (composer: string, id: string) => void;
  clear: (composer: string) => void;
  clearPrefix: (prefix: string) => void;
}

const MAX_PICKS = 8;

export const useAttachments = create<AttachmentState>((set) => ({
  byComposer: {},
  add: (composer, ref) =>
    set((state) => {
      const current = state.byComposer[composer] ?? [];
      if (current.some((item) => item.id === ref.id) || current.length >= MAX_PICKS) return state;
      return { byComposer: { ...state.byComposer, [composer]: [...current, ref] } };
    }),
  remove: (composer, id) =>
    set((state) => ({
      byComposer: {
        ...state.byComposer,
        [composer]: (state.byComposer[composer] ?? []).filter((item) => item.id !== id),
      },
    })),
  clear: (composer) =>
    set((state) => {
      if (!state.byComposer[composer]) return state;
      const next = { ...state.byComposer };
      delete next[composer];
      return { byComposer: next };
    }),
  clearPrefix: (prefix) =>
    set((state) => {
      const keys = Object.keys(state.byComposer).filter((key) => key.startsWith(prefix));
      if (!keys.length) return state;
      const next = { ...state.byComposer };
      for (const key of keys) delete next[key];
      return { byComposer: next };
    }),
}));

onRunRemoved((runId) => {
  if (!runId) return;
  useAttachments.setState((s) => {
    const keys = Object.keys(s.byComposer).filter((key) => key === runId || key.startsWith(`${runId}:`));
    if (!keys.length) return s;
    const next = { ...s.byComposer };
    for (const key of keys) delete next[key];
    return { byComposer: next };
  });
});
