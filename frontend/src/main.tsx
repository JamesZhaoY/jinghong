import React from "react";
import { createRoot } from "react-dom/client";
import "@/styles/tokens.css";
import { App } from "@/App";
import { events } from "@/lib/ws";
import { useUi } from "@/stores/ui";
import { enqueueStreamDelta, flushPendingDeltas, useEvents } from "@/stores/events";
import { useRuns } from "@/stores/runs";

const PRELOAD_RELOAD_KEY = "jh.vite.preloadReloadAt";
window.addEventListener("vite:preloadError", (event) => {
  try {
    const last = Number(sessionStorage.getItem(PRELOAD_RELOAD_KEY) || "0");
    if (Date.now() - last < 15_000) return;
    sessionStorage.setItem(PRELOAD_RELOAD_KEY, String(Date.now()));
    event.preventDefault();
    window.location.reload();
  } catch {
    // Ignore storage access errors in restricted webviews
  }
});

events.onBanner((text) => useUi.getState().setBanner(text));
events.subscribe((msg) => {
  if (msg.event === "agent_event") {
    const runId = String(msg.data?.run_id ?? "");
    const kind = String(msg.data?.kind ?? "");
    if (runId && (kind === "assistant_delta" || kind === "reasoning_delta")) {
      enqueueStreamDelta(runId, msg.data);
      return;
    }
    if (runId) useEvents.getState().apply(runId, msg.data);
    if (kind === "proposal_resolved") {
      window.dispatchEvent(new Event("jh:proposals-changed"));
    }
    return;
  }
  if (msg.event === "run_meta_updated") {
    const runId = String(msg.data?.run_id ?? msg.data?.id ?? "");
    flushPendingDeltas(runId || undefined);
    useRuns.getState().upsertFromEvent(msg.data);
  }
});
events.connect();

const root = document.getElementById("root");
if (!root) throw new Error("#root missing");
createRoot(root).render(
  <React.StrictMode>
    <App />
  </React.StrictMode>
);
