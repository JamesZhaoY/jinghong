import { events } from "@/lib/ws";
import { onRunRemoved } from "@/stores/runs";
import { useUi } from "@/stores/ui";
import { eventsToToolEvents, type ToolEvent } from "./eventsView";

export type RawToolEvent = ToolEvent & { runId: string };
type Listener = (runId: string) => void;

const MAX_PER_RUN = 600;
const MAX_CACHED_RUNS = 10;
const EMPTY_JOURNAL: RawToolEvent[] = [];
const journal = new Map<string, RawToolEvent[]>();
const recentJournalAccess = new Map<string, number>();
const listeners = new Set<Listener>();
let journalAccessSeq = 0;

function touchJournal(runId: string) {
  if (!runId) return;
  recentJournalAccess.delete(runId);
  recentJournalAccess.set(runId, ++journalAccessSeq);
}

function getProtectedJournalRuns(): Set<string> {
  const ui = useUi.getState();
  const protectedIds = new Set<string>();
  if (ui.activeRunId) protectedIds.add(ui.activeRunId);
  if (ui.inspectorRunId) protectedIds.add(ui.inspectorRunId);
  if (ui.stageRunId) protectedIds.add(ui.stageRunId);
  for (const pane of ui.panes) {
    if (pane.runId) protectedIds.add(pane.runId);
  }
  return protectedIds;
}

function evictJournalOverflow(keepId?: string) {
  if (journal.size <= MAX_CACHED_RUNS) return;
  const protectedIds = getProtectedJournalRuns();
  const candidates: Array<{ id: string; at: number }> = [];
  for (const [rid, items] of journal.entries()) {
    if (protectedIds.has(rid)) continue;
    if (items.some((ev) => ev.status === "running")) continue;
    candidates.push({ id: rid, at: rid === keepId ? Number.MAX_SAFE_INTEGER : (recentJournalAccess.get(rid) ?? 0) });
  }
  if (candidates.length <= MAX_CACHED_RUNS) return;
  candidates.sort((a, b) => a.at - b.at);
  const excess = candidates.length - MAX_CACHED_RUNS;
  for (let i = 0; i < excess; i += 1) {
    const rid = candidates[i].id;
    if (rid === keepId) continue;
    journal.delete(rid);
    recentJournalAccess.delete(rid);
  }
}

export function removeJournal(runId: string): void {
  if (!runId) return;
  const existed = journal.delete(runId);
  recentJournalAccess.delete(runId);
  if (existed) listeners.forEach((notify) => notify(runId));
}

export function getJournal(runId: string): RawToolEvent[] {
  return journal.get(runId) ?? EMPTY_JOURNAL;
}

export function hydrateJournal(runId: string, raw: unknown[]): void {
  const records = eventsToToolEvents(raw).slice(-MAX_PER_RUN);
  journal.set(runId, records.map((record) => ({ ...record, runId })));
  touchJournal(runId);
  evictJournalOverflow(runId);
  listeners.forEach((notify) => notify(runId));
}

export function mergeJournal(runId: string, raw: unknown[]): void {
  const incoming = eventsToToolEvents(raw);
  if (!incoming.length) return;
  const existing = getJournal(runId);
  const byId = new Map<string, RawToolEvent>();
  for (const item of incoming) {
    byId.set(item.callId, { ...item, runId });
  }
  for (const item of existing) {
    const prev = byId.get(item.callId);
    byId.set(item.callId, prev ? { ...prev, ...item, args: item.args ?? prev.args, resultPreview: item.resultPreview || prev.resultPreview, durationMs: item.durationMs || prev.durationMs } : item);
  }
  const merged = Array.from(byId.values()).sort((a, b) => a.ts - b.ts).slice(-MAX_PER_RUN);
  journal.set(runId, merged);
  touchJournal(runId);
  evictJournalOverflow(runId);
  listeners.forEach((notify) => notify(runId));
}

export function subscribeJournal(listener: Listener): () => void {
  listeners.add(listener);
  return () => { listeners.delete(listener); };
}

events.subscribe(({ event, data }) => {
  if (event !== "agent_event" || !data?.run_id) return;
  if (data.kind !== "tool_start" && data.kind !== "tool_end") return;
  const [record] = eventsToToolEvents([data]);
  if (!record) return;
  const runId = String(data.run_id);
  const list = getJournal(runId).slice();
  const index = list.findIndex((item) => item.callId === record.callId);
  if (index < 0) {
    list.push({ ...record, runId });
  } else {
    const previous = list[index];
    list[index] = {
      ...record, runId,
      args: record.args ?? previous.args,
      ts: previous.ts || record.ts,
      step: data.step ?? previous.step,
      name: data.tool ?? data.name ?? previous.name,
    };
  }
  journal.set(runId, list.slice(-MAX_PER_RUN));
  touchJournal(runId);
  evictJournalOverflow(runId);
  listeners.forEach((notify) => notify(runId));
});

onRunRemoved((runId) => {
  removeJournal(runId);
});
