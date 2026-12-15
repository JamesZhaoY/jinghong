import { tr } from "@/i18n";
import { get } from "@/lib/api";
import { useEvents, type RawHistoryWindow } from "@/stores/events";
import { toast } from "@/stores/toast";
import { mergeJournal } from "./toolJournal";

interface HistoryPageResp {
  events?: Record<string, unknown>[];
  messages?: unknown[];
  history_window?: RawHistoryWindow;
  run?: {
    events?: Record<string, unknown>[];
    messages?: unknown[];
    history_window?: RawHistoryWindow;
  };
}

const inflightByRun = new Map<string, Promise<boolean>>();

/**
 * Load earlier conversation rounds for `runId` on pull-up / scroll-up (or full load for find/inspector).
 * Strictly deduplicated per run so rapid wheel/scroll triggers never fire parallel duplicate fetches.
 */
export function loadOlderHistory(
  runId: string,
  opts: { limitRounds?: number; loadAll?: boolean } = {}
): Promise<boolean> {
  if (!runId) return Promise.resolve(false);
  const existing = inflightByRun.get(runId);
  if (existing) {
    if (!opts.loadAll) return existing;
    return existing.then(() => loadOlderHistory(runId, opts));
  }

  const job = (async () => {
    const store = useEvents.getState();
    const initialSlice = store.byRun[runId];
    const initialWin = initialSlice?.historyWindow;
    if (!initialWin?.hasMore || initialWin.msgStart <= 0) return false;

    store.setLoadingOlder(runId, true);
    let loadedAny = false;
    try {
      const maxPages = opts.loadAll ? 30 : 1;
      const limitRounds = opts.loadAll ? 20 : Math.max(1, Math.min(opts.limitRounds ?? 2, 20));
      for (let page = 0; page < maxPages; page += 1) {
        const curWin = useEvents.getState().byRun[runId]?.historyWindow;
        if (!curWin?.hasMore || curWin.msgStart <= 0) break;
        const expectedBefore = curWin.msgStart;
        const data = await get<HistoryPageResp>(
          `/api/agent/runs/${encodeURIComponent(runId)}?include_messages=true&before_msg_index=${expectedBefore}&limit_rounds=${limitRounds}`
        );
        const run = data.run ?? data;
        const latestWin = useEvents.getState().byRun[runId]?.historyWindow;
        if (!latestWin || latestWin.msgStart !== expectedBefore) break;
        const rawEvents = run.events ?? [];
        const rawMessages = run.messages ?? [];
        useEvents.getState().prependHistory(runId, rawEvents, rawMessages, run.history_window, {
          keepLoading: true,
        });
        if (rawEvents.length) mergeJournal(runId, rawEvents);
        loadedAny = true;
        const afterWin = useEvents.getState().byRun[runId]?.historyWindow;
        if (!afterWin?.hasMore || afterWin.msgStart >= expectedBefore) break;
      }
      return loadedAny;
    } catch (error) {
      toast(error instanceof Error ? error.message : tr("更早历史加载失败"), true);
      return loadedAny;
    } finally {
      useEvents.getState().setLoadingOlder(runId, false);
    }
  })().finally(() => {
    inflightByRun.delete(runId);
  });

  inflightByRun.set(runId, job);
  return job;
}
