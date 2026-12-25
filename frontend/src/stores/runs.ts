import { tr } from "@/i18n";
import { create } from "zustand";
import { get, listOf, patch, post, del } from "@/lib/api";
import type { Folder, RunMeta } from "@/lib/types";

const runRemovedListeners = new Set<(runId: string) => void>();

export function onRunRemoved(listener: (runId: string) => void): () => void {
  runRemovedListeners.add(listener);
  return () => {
    runRemovedListeners.delete(listener);
  };
}

interface RunsState {
  runs: RunMeta[];
  folders: Folder[];
  archived: boolean;
  query: string;
  loading: boolean;
  loadedAt: number;
  error: string;
  load: (opts?: { force?: boolean }) => Promise<void>;
  searchRemote: (q: string, opts?: { archived?: boolean; signal?: AbortSignal }) => Promise<RunMeta[]>;
  setArchived: (v: boolean) => void;
  setQuery: (q: string) => void;
  patchRun: (runId: string, body: Record<string, unknown>) => Promise<void>;
  removeRun: (runId: string) => Promise<void>;
  autoTitle: (runId: string) => Promise<void>;
  moveFolder: (runId: string, folderId: string) => Promise<void>;
  createFolder: (name: string) => Promise<void>;
  renameFolder: (folderId: string, name: string) => Promise<void>;
  deleteFolder: (folderId: string) => Promise<void>;
  upsertFromEvent: (data: any) => void;
}

let loadInflight: Promise<void> | null = null;
let loadSeq = 0;
const RUNS_FRESH_MS = 15_000;

export const useRuns = create<RunsState>((set, get_) => ({
  runs: [],
  folders: [],
  archived: false,
  query: "",
  loading: false,
  loadedAt: 0,
  error: "",
  load: async (opts) => {
    if (!opts?.force) {
      if (loadInflight) return loadInflight;
      const cur = get_();
      if (cur.loadedAt > 0 && Date.now() - cur.loadedAt < RUNS_FRESH_MS) return;
    }
    const seq = ++loadSeq;
    set({ loading: true, error: "" });
    const job = (async () => {
      try {
        const runsData = await get<Record<string, unknown>>("/api/agent/runs");
        if (seq !== loadSeq) return;
        let folders = listOf<Folder>(runsData, ["folders"]);
        if (!Array.isArray(runsData?.folders)) {
          const foldersData = await get<unknown>("/api/agent/folders").catch(() => ({ folders: [] }));
          if (seq !== loadSeq) return;
          folders = listOf<Folder>(foldersData, ["folders", "items"]);
        }
        set({
          runs: listOf<RunMeta>(runsData, ["runs", "items"]),
          folders,
          loading: false,
          loadedAt: Date.now(),
        });
      } catch (err: any) {
        if (seq === loadSeq) {
          set({ loading: false, error: err?.message ?? tr("会话列表加载失败") });
        }
      } finally {
        if (seq === loadSeq) loadInflight = null;
      }
    })();
    loadInflight = job;
    return job;
  },
  searchRemote: async (q, opts) => {
    const clean = q.trim();
    const qs = new URLSearchParams();
    if (clean) qs.set("search", clean);
    if (opts?.archived) qs.set("archived", "true");
    qs.set("limit", "60");
    const data = await get<Record<string, unknown>>(`/api/agent/runs?${qs.toString()}`, opts?.signal);
    return listOf<RunMeta>(data, ["runs", "items"]);
  },
  setArchived: (archived) => set({ archived }),
  setQuery: (query) => set({ query }),
  patchRun: async (runId, body) => {
    const data = await patch<{ run?: RunMeta }>(`/api/agent/runs/${encodeURIComponent(runId)}`, body);
    const next = data?.run;
    if (next) set((s) => ({ runs: s.runs.map((r) => (r.id === runId ? { ...r, ...next } : r)) }));
  },
  removeRun: async (runId) => {
    await del(`/api/agent/runs/${encodeURIComponent(runId)}`);
    for (const listener of runRemovedListeners) {
      try {
        listener(runId);
      } catch {
        /* ignore */
      }
    }
    set((s) => ({ runs: s.runs.filter((r) => r.id !== runId) }));
  },
  autoTitle: async (runId) => {
    const data = await post<{ run?: RunMeta }>(`/api/agent/runs/${encodeURIComponent(runId)}/auto-title`);
    const next = data?.run;
    if (next) set((s) => ({ runs: s.runs.map((r) => (r.id === runId ? { ...r, ...next } : r)) }));
  },
  moveFolder: async (runId, folderId) => {
    await get_().patchRun(runId, { folder_id: folderId });
  },
  createFolder: async (name) => {
    const data = await post<{ folder?: Folder }>("/api/agent/folders", { name });
    if (data?.folder) set((s) => ({ folders: [...s.folders, data.folder as Folder] }));
  },
  renameFolder: async (folderId, name) => {
    await patch(`/api/agent/folders/${encodeURIComponent(folderId)}`, { name });
    set((s) => ({ folders: s.folders.map((f) => (f.id === folderId ? { ...f, name } : f)) }));
  },
  deleteFolder: async (folderId) => {
    await del(`/api/agent/folders/${encodeURIComponent(folderId)}`);
    set((s) => ({ folders: s.folders.filter((f) => f.id !== folderId) }));
  },
  upsertFromEvent: (data) => {
    const runId = String(data?.run_id ?? "");
    if (!runId) return;
    set((s) => ({
      runs: s.runs.map((r) =>
        r.id === runId
          ? { ...r, title: String(data.title ?? r.title), updated_at: Date.now() / 1000 }
          : r
      ),
    }));
  },
}));
