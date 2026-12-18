type QueuedDelta = { runId: string; ev: any };
type ApplyFn = (runId: string, ev: any) => void;

let applyHandler: ApplyFn | null = null;
let pendingDeltas: QueuedDelta[] = [];
let flushRafId: number | null = null;
let flushTimerId: number | null = null;
let flushingDeltas = false;

export function registerDeltaApplyHandler(fn: ApplyFn) {
  applyHandler = fn;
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
  if (flushingDeltas || !pendingDeltas.length || !applyHandler) return;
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
  try {
    for (const item of batch) {
      applyHandler(item.runId, item.ev);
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
  if (typeof document !== "undefined" && (document.hidden || typeof window.requestAnimationFrame !== "function")) {
    flushTimerId = window.setTimeout(() => {
      flushTimerId = null;
      flushPendingDeltas();
    }, 50);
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
  const last = pendingDeltas[pendingDeltas.length - 1];
  if (
    last &&
    last.runId === runId &&
    last.ev.kind === kind &&
    (last.ev.msg_id ?? "") === (ev?.msg_id ?? "") &&
    (last.ev.step ?? "") === (ev?.step ?? "")
  ) {
    last.ev = {
      ...last.ev,
      delta: `${String(last.ev.delta ?? "")}${delta}`,
      ts: ev?.ts ?? last.ev.ts,
    };
  } else {
    pendingDeltas.push({ runId, ev: { ...ev, delta } });
  }
  scheduleDeltaFlush();
}

if (typeof document !== "undefined") {
  document.addEventListener("visibilitychange", () => {
    if (!document.hidden && pendingDeltas.length) {
      flushPendingDeltas();
    }
  });
}
