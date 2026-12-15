import React from "react";
import { createRoot } from "react-dom/client";
import "@/styles/tokens.css";
import { App } from "@/App";
import { events } from "@/lib/ws";
import { useUi } from "@/stores/ui";
import { useEvents } from "@/stores/events";
import { useRuns } from "@/stores/runs";

events.onBanner((text) => useUi.getState().setBanner(text));
events.subscribe((msg) => {
  if (msg.event === "agent_event") {
    const runId = String(msg.data?.run_id ?? "");
    if (runId) useEvents.getState().apply(runId, msg.data);
    if (msg.data?.kind === "proposal_resolved") {
      window.dispatchEvent(new Event("jh:proposals-changed"));
    }
    return;
  }
  if (msg.event === "run_meta_updated") {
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
