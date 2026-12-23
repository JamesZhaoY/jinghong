import { tr } from "@/i18n";
import { Suspense, useCallback, useEffect, useRef, useState } from "react";
import { get, listOf } from "@/lib/api";
import type { Prompt, RunStatus, Usage } from "@/lib/types";
import { events } from "@/lib/ws";
import { useDrafts } from "@/stores/drafts";
import { useTaskOptions, type TaskOptions } from "@/stores/taskOptions";
import { lazyRetry } from "@/lib/lazyRetry";
import { useEvents, type RawHistoryWindow } from "@/stores/events";
import { readEventSeq } from "@/stores/events/parsers";
import { useRuns } from "@/stores/runs";
import { useUi } from "@/stores/ui";
import { toast } from "@/stores/toast";
import { PaneGrid } from "@/panes/PaneGrid";
import { Thread } from "./Thread";
import { Composer } from "./Composer";
import { EmptyState } from "./EmptyState";
import { hydrateJournal } from "./toolJournal";

const ExecutionPanel = lazyRetry(() => import("@/executions/ExecutionPanel").then((mod) => ({ default: mod.ExecutionPanel })));

interface History {
  events?: Record<string, unknown>[];
  status?: RunStatus;
  usage?: Usage;
  messages?: unknown[];
  checkpoint?: unknown;
  workflow_plan?: unknown;
  compaction?: unknown;
  updated_at?: number;
  history_window?: RawHistoryWindow;
}

const TERMINAL_STATUSES = new Set<string>(["completed", "validation_failed", "stopped", "error"]);

function RunHistory({ runId }: { runId: string }) {
  const runsLoadedAt = useRuns((state) => state.loadedAt);
  const [fetchTick, setFetchTick] = useState(0);
  const inFlightRef = useRef(false);
  const forceReasonRef = useRef<"init" | "reconnect" | "meta">("init");

  useEffect(() => {
    const onReconnect = () => {
      const cached = useEvents.getState().byRun[runId];
      const runMeta = useRuns.getState().runs.find((item) => item.id === runId);
      const metaStatus = String(runMeta?.status ?? "");
      if (cached?.hydrated && TERMINAL_STATUSES.has(cached.status) && (!metaStatus || TERMINAL_STATUSES.has(metaStatus))) {
        return;
      }
      forceReasonRef.current = "reconnect";
      setFetchTick((n) => n + 1);
    };
    window.addEventListener("jh:ws-reconnected", onReconnect);
    return () => window.removeEventListener("jh:ws-reconnected", onReconnect);
  }, [runId]);

  useEffect(() => {
    if (!runsLoadedAt || inFlightRef.current) return;
    const cached = useEvents.getState().byRun[runId];
    if (!cached?.hydrated || !TERMINAL_STATUSES.has(cached.status)) return;
    const runMeta = useRuns.getState().runs.find((item) => item.id === runId);
    const metaUpdatedAt = Number(runMeta?.updated_at ?? 0) || 0;
    const metaStatus = String(runMeta?.status ?? "");
    const metaBecameActive = Boolean(metaStatus && !TERMINAL_STATUSES.has(metaStatus));
    const metaChanged = metaUpdatedAt > 0 && cached.hydratedUpdatedAt !== metaUpdatedAt;
    if (metaBecameActive || metaChanged) {
      forceReasonRef.current = "meta";
      setFetchTick((n) => n + 1);
    }
  }, [runId, runsLoadedAt]);

  useEffect(() => {
    const reason = forceReasonRef.current;
    forceReasonRef.current = "init";

    const store = useEvents.getState();
    const cached = store.byRun[runId];
    const runMeta = useRuns.getState().runs.find((item) => item.id === runId);
    const metaUpdatedAt = Number(runMeta?.updated_at ?? 0) || 0;
    const metaStatus = String(runMeta?.status ?? "");

    if (
      reason === "init" &&
      cached?.hydrated &&
      TERMINAL_STATUSES.has(cached.status) &&
      metaUpdatedAt > 0 &&
      cached.hydratedUpdatedAt === metaUpdatedAt &&
      (!metaStatus || TERMINAL_STATUSES.has(metaStatus))
    ) {
      // Instant cache-first switch: keep loaded turns & scroll position without re-fetching.
      return;
    }

    const controller = new AbortController();
    inFlightRef.current = true;
    const buffered: Record<string, unknown>[] = [];
    const unsubscribe = events.subscribe(({ event, data }) => {
      if (event === "agent_event" && data?.run_id === runId) buffered.push(data);
    });
    if (!cached?.hydrated) {
      store.setLoadingInitial(runId, true);
    }
    Promise.all([
      get<History & { run?: History }>(
        `/api/agent/runs/${encodeURIComponent(runId)}?include_messages=true&tail_rounds=1`,
        controller.signal
      ),
      get<unknown>("/api/proposals?status=pending", controller.signal).catch(() => null),
    ]).then(([data, proposals]) => {
      if (controller.signal.aborted) return;
      const run = data.run ?? data;
      const policy = (run.usage as { task_policy?: TaskOptions } | undefined)?.task_policy;
      const { byKey, put } = useTaskOptions.getState();
      if (policy && (!byKey[runId] || byKey[runId].inherited)) put(runId, { ...byKey[runId], ...policy, inherited: true });
      const history = run.events ?? [];
      const currentStore = useEvents.getState();
      const latestUpdatedAt = Number(run.updated_at ?? metaUpdatedAt) || 0;
      currentStore.replay(
        runId,
        history,
        run.status,
        run.usage,
        run.messages,
        listOf<Prompt>(proposals, ["proposals", "items"]),
        run.checkpoint,
        run.history_window,
        latestUpdatedAt,
        run.workflow_plan,
        run.compaction
      );
      const lastTimestamp = Number(history.at(-1)?.ts ?? 0);
      const lastEventSeq = useEvents.getState().byRun[runId]?.lastEventSeq ?? 0;
      const recent = buffered.filter((event) => {
        if (event.kind === "proposal_resolved") return true;
        const evSeq = readEventSeq(event);
        if (evSeq > 0) return evSeq > lastEventSeq;
        return !event.ts || Number(event.ts) > lastTimestamp;
      });
      for (const event of recent) currentStore.apply(runId, event);
      hydrateJournal(runId, [...history, ...recent]);
    }).catch((error) => {
      if (!controller.signal.aborted) {
        useEvents.getState().setLoadingInitial(runId, false);
        toast(error instanceof Error ? error.message : tr("会话历史读取失败"), true);
      }
    }).finally(() => {
      inFlightRef.current = false;
      unsubscribe();
    });
    return () => {
      inFlightRef.current = false;
      controller.abort();
      unsubscribe();
      useEvents.getState().setLoadingInitial(runId, false);
    };
  }, [runId, fetchTick]);
  return null;
}

function ChatPane({ runId, paneId, draftKey }: { runId: string; paneId: string; draftKey: string }) {
  const composerKey = runId || draftKey;
  const text = useDrafts((s) => s.composerText[composerKey] ?? "");
  const setDraftText = useDrafts((s) => s.setComposerText);
  const setText = useCallback(
    (value: string) => setDraftText(composerKey, value),
    [composerKey, setDraftText]
  );
  useEffect(() => {
    if (paneId === "main" && !runId && useUi.getState().pendingDraftText) {
      const pending = useUi.getState().consumePendingDraftText();
      if (pending) setDraftText(composerKey, pending);
    }
  }, [paneId, runId, composerKey, setDraftText]);
  const findOpen = useUi((state) => state.findPane === paneId);
  const folderId = useUi((state) => paneId === "main" && !runId ? state.draftFolderId : "");
  const draftRevision = useUi((state) => paneId === "main" && !runId ? state.draftRevision : 0);
  const onStart = (id: string) => {
    const ui = useUi.getState();
    if (paneId === "main") {
      if (!ui.activeRunId && ui.draftRevision === draftRevision) ui.openRun(id);
    } else {
      ui.setPaneRun(paneId, id);
    }
  };
  return (
    <div data-pane={paneId} className="flex min-h-0 flex-1 flex-col">
      <Thread runId={runId} findOpen={findOpen}>
        {!runId && <EmptyState fill={setText} />}
      </Thread>
      {runId && <Suspense fallback={null}><ExecutionPanel key={runId} runId={runId} /></Suspense>}
      <Composer runId={runId} draftKey={draftKey} folderId={folderId} text={text} setText={setText} onStart={onStart} />
    </div>
  );
}

export function ChatView() {
  const loadRuns = useRuns((state) => state.load);
  const active = useUi((state) => state.activeRunId);
  const draftRevision = useUi((state) => state.draftRevision);
  const panes = useUi((state) => state.panes);
  const ids = new Set([active, ...panes.map((pane) => pane.runId)].filter(Boolean));

  useEffect(() => {
    void loadRuns();
  }, [loadRuns]);

  return (
    <>
      {Array.from(ids, (runId) => <RunHistory key={runId} runId={runId} />)}
      <PaneGrid>{(runId, id) => {
        const pane = panes.find((item) => item.id === id);
        const rev = id === "main" ? draftRevision : (pane?.draftRevision ?? 1);
        const draftKey = `draft:${id}:${rev}`;
        return (
          <ChatPane
            key={!runId ? draftKey : runId}
            runId={runId}
            paneId={id}
            draftKey={draftKey}
          />
        );
      }}</PaneGrid>
    </>
  );
}
