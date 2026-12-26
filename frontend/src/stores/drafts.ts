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

const COMPOSER_STORAGE_KEY = "jh.drafts.composer.v1";
const MAX_PERSISTED_ENTRIES = 40;
const MAX_PERSISTED_CHARS = 50_000;
const PERSIST_DEBOUNCE_MS = 350;

let persistTimer: number | undefined;

function loadPersistedComposerText(): Record<string, string> {
  try {
    if (typeof window === "undefined" || typeof window.sessionStorage === "undefined") return {};
    const raw = window.sessionStorage.getItem(COMPOSER_STORAGE_KEY);
    if (!raw) return {};
    const parsed = JSON.parse(raw);
    if (!parsed || typeof parsed !== "object" || Array.isArray(parsed)) return {};
    const out: Record<string, string> = {};
    let totalChars = 0;
    let count = 0;
    for (const [k, v] of Object.entries(parsed as Record<string, unknown>)) {
      if (typeof k !== "string" || !k || typeof v !== "string" || !v) continue;
      if (count >= MAX_PERSISTED_ENTRIES || totalChars + v.length > MAX_PERSISTED_CHARS) break;
      out[k] = v;
      totalChars += v.length;
      count += 1;
    }
    return out;
  } catch {
    return {};
  }
}

function schedulePersistComposerText(map: Record<string, string>) {
  if (typeof window === "undefined") return;
  try {
    if (typeof window.sessionStorage === "undefined") return;
  } catch {
    return;
  }
  if (persistTimer !== undefined) window.clearTimeout(persistTimer);
  persistTimer = window.setTimeout(() => {
    persistTimer = undefined;
    try {
      const entries = Object.entries(map).filter(([k, v]) => Boolean(k && v));
      if (!entries.length) {
        window.sessionStorage.removeItem(COMPOSER_STORAGE_KEY);
        return;
      }
      const trimmed: Record<string, string> = {};
      let totalChars = 0;
      for (const [k, v] of entries.slice(-MAX_PERSISTED_ENTRIES)) {
        if (totalChars + v.length > MAX_PERSISTED_CHARS) continue;
        trimmed[k] = v;
        totalChars += v.length;
      }
      window.sessionStorage.setItem(COMPOSER_STORAGE_KEY, JSON.stringify(trimmed));
    } catch {
      /* ignore quota / privacy errors */
    }
  }, PERSIST_DEBOUNCE_MS);
}

export function clearAllPersistedDrafts() {
  if (persistTimer !== undefined && typeof window !== "undefined") {
    window.clearTimeout(persistTimer);
    persistTimer = undefined;
  }
  try {
    if (typeof window !== "undefined" && typeof window.sessionStorage !== "undefined") {
      window.sessionStorage.removeItem(COMPOSER_STORAGE_KEY);
    }
  } catch {
    /* ignore storage errors */
  }
  useDrafts.setState({ composerText: {} });
}

const EMPTY_EVIDENCE_DRAFT: EvidenceDraftState = {
  query: "",
  kind: "",
  compareA: "",
  compareB: "",
};

export const useDrafts = create<DraftsState>((set) => ({
  composerText: loadPersistedComposerText(),
  inspectorTab: "exec",
  evidenceByRun: {},
  setComposerText: (key, value) =>
    set((s) => {
      if (!key) return s;
      if (!value) {
        if (!(key in s.composerText)) return s;
        const next = { ...s.composerText };
        delete next[key];
        schedulePersistComposerText(next);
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
      schedulePersistComposerText(next);
      return { composerText: next };
    }),
  clearComposerText: (key) =>
    set((s) => {
      if (!key || !(key in s.composerText)) return s;
      const next = { ...s.composerText };
      delete next[key];
      schedulePersistComposerText(next);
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
    if (hasComposer) {
      delete composerText[runId];
      schedulePersistComposerText(composerText);
    }
    if (hasEvidence) delete evidenceByRun[runId];
    return { composerText, evidenceByRun };
  });
});
