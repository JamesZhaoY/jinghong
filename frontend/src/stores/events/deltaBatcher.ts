export type QueuedDelta = { runId: string; ev: any };
type ApplyFn = (runId: string, ev: any) => void;
type ApplyBatchFn = (batch: QueuedDelta[]) => void;

let applyHandler: ApplyFn | null = null;
let applyBatchHandler: ApplyBatchFn | null = null;
let pendingDeltas: QueuedDelta[] = [];
let flushRafId: number | null = null;
let flushTimerId: number | null = null;
let flushingDeltas = false;
let lastFlushAt = 0;

const MIN_STREAM_FRAME_MS = 32;

export function registerDeltaApplyHandler(fn: ApplyFn) {
  applyHandler = fn;
}

export function registerDeltaBatchHandler(fn: ApplyBatchFn) {
  applyBatchHandler = fn;
}

export function isFlushingDeltas() {
  return flushingDeltas;
}

function cancelScheduledDeltaFlush() {
  if (flushRafId !== null && typeof window !== "undefined") {
    window.cancelAnimationFrame(flushRafId);
    flushRafId = null;
  }
  if (flushTimerId !== null && typeof window !== "undefined") {
    window.clearTimeout(flushTimerId);
    flushTimerId = null;
  }
}

export function dropPendingDeltas(runId?: string) {
  if (!pendingDeltas.length) return;
  if (!runId) {
    pendingDeltas = [];
    cancelScheduledDeltaFlush();
    return;
  }
  pendingDeltas = pendingDeltas.filter((item) => item.runId !== runId);
  if (!pendingDeltas.length) cancelScheduledDeltaFlush();
}

export function flushPendingDeltas(runId?: string) {
  if (flushingDeltas || !pendingDeltas.length || (!applyBatchHandler && !applyHandler)) return;
  let batch: QueuedDelta[];
  if (runId) {
    batch = [];
    const rest: QueuedDelta[] = [];
    for (const item of pendingDeltas) {
      if (item.runId === runId) batch.push(item);
      else rest.push(item);
    }
    pendingDeltas = rest;
    if (!pendingDeltas.length) cancelScheduledDeltaFlush();
    if (!batch.length) return;
  } else {
    cancelScheduledDeltaFlush();
    batch = pendingDeltas;
    pendingDeltas = [];
  }
  flushingDeltas = true;
  lastFlushAt = typeof performance !== "undefined" ? performance.now() : Date.now();
  try {
    if (applyBatchHandler) {
      applyBatchHandler(batch);
    } else if (applyHandler) {
      for (const item of batch) {
        applyHandler(item.runId, item.ev);
      }
    }
  } finally {
    flushingDeltas = false;
  }
}

function scheduleDeltaFlush() {
  if (flushRafId !== null || flushTimerId !== null) return;
  if (typeof window === "undefined") {
    flushPendingDeltas();
    return;
  }
  const now = typeof performance !== "undefined" ? performance.now() : Date.now();
  const elapsed = now - lastFlushAt;
  if (typeof document !== "undefined" && (document.hidden || typeof window.requestAnimationFrame !== "function")) {
    flushTimerId = window.setTimeout(() => {
      flushTimerId = null;
      flushPendingDeltas();
    }, 50);
  } else if (elapsed < MIN_STREAM_FRAME_MS) {
    flushTimerId = window.setTimeout(() => {
      flushTimerId = null;
      flushRafId = window.requestAnimationFrame(() => {
        flushRafId = null;
        flushPendingDeltas();
      });
    }, Math.max(8, Math.round(MIN_STREAM_FRAME_MS - elapsed)));
  } else {
    flushRafId = window.requestAnimationFrame(() => {
      flushRafId = null;
      flushPendingDeltas();
    });
  }
}

export function enqueueStreamDelta(runId: string, ev: any) {
  const kind = String(ev?.kind ?? "");
  const delta = String(ev?.delta ?? "");
  if (!runId || !delta || (kind !== "assistant_delta" && kind !== "reasoning_delta")) return;
  // Merge into the latest entry for this run if it has the same kind/msg_id/step
  // (preserves strict reasoning <-> assistant ordering within each run while coalescing multi-run streams).
  for (let i = pendingDeltas.length - 1; i >= 0; i -= 1) {
    const item = pendingDeltas[i];
    if (item.runId !== runId) continue;
    if (
      item.ev.kind === kind &&
      (item.ev.msg_id ?? "") === (ev?.msg_id ?? "") &&
      (item.ev.step ?? "") === (ev?.step ?? "")
    ) {
      item.ev = {
        ...item.ev,
        delta: `${String(item.ev.delta ?? "")}${delta}`,
        ts: ev?.ts ?? item.ev.ts,
      };
      scheduleDeltaFlush();
      return;
    }
    break;
  }
  pendingDeltas.push({ runId, ev: { ...ev, delta } });
  scheduleDeltaFlush();
}

if (typeof document !== "undefined") {
  document.addEventListener("visibilitychange", () => {
    if (!document.hidden && pendingDeltas.length) {
      flushPendingDeltas();
    }
  });
}
