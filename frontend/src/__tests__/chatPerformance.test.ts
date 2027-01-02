import fs from "node:fs";
import path from "node:path";
import React from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { afterEach, describe, expect, it, vi } from "vitest";
import { Composer, detectSkillMention } from "@/chat/Composer";
import {
  Thread,
  THREAD_VIRTUALIZE_THRESHOLD,
  shouldVirtualizeThread,
} from "@/chat/Thread";
import {
  EVIDENCE_FALLBACK_POLL_MS,
  EVIDENCE_REFRESH_DEBOUNCE_MS,
  createEvidenceDebouncedRefresh,
  shouldRefreshEvidenceForWsMessage,
} from "@/chat/EvidencePanel";
import {
  DIAGNOSTICS_FALLBACK_POLL_MS,
  DIAGNOSTICS_REFRESH_DEBOUNCE_MS,
  createDiagnosticsDebouncedRefresh,
  shouldRefreshDiagnosticsForWsMessage,
} from "@/chat/DiagnosticsPanel";
import { useEvents } from "@/stores/events";
import type { Turn } from "@/lib/types";

const FRONTEND_SRC = path.resolve(process.cwd(), "src");

function readSrc(relPath: string): string {
  return fs.readFileSync(path.join(FRONTEND_SRC, relPath), "utf8");
}

function makeTurns(count: number): Turn[] {
  const turns: Turn[] = [];
  for (let i = 0; i < count; i += 1) {
    const isUser = i % 2 === 0;
    turns.push({
      id: `turn_${i + 1}`,
      role: isUser ? "user" : "assistant",
      text: isUser ? `用户提问 #${i + 1}` : `助手回复 #${i + 1}`,
      reasoning: "",
      tools: [],
      steps: [],
      ts: 1000 + i,
    });
  }
  return turns;
}

afterEach(() => {
  vi.useRealTimers();
});

describe("Composer lazy-loaded ReferencePicker & SkillPicker", () => {
  it("uses lazyRetry dynamic imports and type-only static imports for pickers", () => {
    const src = readSrc("chat/Composer.tsx");

    expect(src).toContain('import("./ReferencePicker")');
    expect(src).toContain('import("./SkillPicker")');
    expect(src).toContain("lazyRetry(");
    expect(src).toContain("<Suspense");

    // No static runtime imports of ReferencePicker or SkillPicker
    expect(src).not.toMatch(/^\s*import\s+(?!type\b)[^;\n]*from\s+["'][^"']*ReferencePicker["']/m);
    expect(src).not.toMatch(/^\s*import\s+(?!type\b)[^;\n]*from\s+["'][^"']*SkillPicker["']/m);

    // Type-only import for ReferencePickerTab preserved
    expect(src).toMatch(/^\s*import\s+type\s+\{[^}]*ReferencePickerTab[^}]*\}\s+from\s+["']\.\/ReferencePicker["']/m);
  });

  it("renders Composer initially without mounting lazy pickers or suspending", () => {
    const html = renderToStaticMarkup(
      React.createElement(Composer, {
        runId: "",
        draftKey: "draft:perf-test",
        folderId: "",
        setText: () => {},
        onStart: () => {},
      }),
    );

    expect(html).toContain("data-composer");
    expect(html).not.toContain("data-skill-dropdown");
  });

  it("detects $ skill mentions accurately at boundaries and ignores mid-word $", () => {
    expect(detectSkillMention("$", 1)).toEqual({ start: 0, end: 1, query: "" });
    expect(detectSkillMention("运行 $my-skill", 12)).toEqual({ start: 3, end: 12, query: "my-skill" });
    expect(detectSkillMention("你好，$demo", 8)).toEqual({ start: 3, end: 8, query: "demo" });
    expect(detectSkillMention("price$100", 9)).toBeNull();
    expect(detectSkillMention("普通文本", 4)).toBeNull();
  });
});

describe("Thread virtualization for long conversations", () => {
  it("activates useVirtualizer strictly above threshold and pauses during active DOM find query", () => {
    expect(THREAD_VIRTUALIZE_THRESHOLD).toBe(40);
    expect(shouldVirtualizeThread(0)).toBe(false);
    expect(shouldVirtualizeThread(20)).toBe(false);
    expect(shouldVirtualizeThread(40)).toBe(false);
    expect(shouldVirtualizeThread(41)).toBe(true);
    expect(shouldVirtualizeThread(120)).toBe(true);
    // Active Ctrl+F search query temporarily disables virtualization so DOM range walking finds all matches
    expect(shouldVirtualizeThread(60, true)).toBe(false);
    expect(shouldVirtualizeThread(60, false)).toBe(true);

    const src = readSrc("chat/Thread.tsx");
    expect(src).toContain('from "@tanstack/react-virtual"');
    expect(src).toContain("useVirtualizer(");
    expect(src).toContain("measureElement");
    expect(src).toContain("overscan: 6");
  });

  it("renders normally for <= 40 turns and activates virtualized container for > 40 turns", () => {
    const prevByRun = useEvents.getState().byRun;
    const initByRun = useEvents.getInitialState().byRun;
    const shortRunId = "run_perf_short";
    const longRunId = "run_perf_long";
    try {
      useEvents.getState().hydrate(shortRunId, makeTurns(6), "completed");
      initByRun[shortRunId] = useEvents.getState().byRun[shortRunId];
      const shortHtml = renderToStaticMarkup(
        React.createElement(Thread, { runId: shortRunId, findOpen: false }),
      );
      expect(shortHtml).toContain('role="log"');
      expect(shortHtml).toContain('aria-live="polite"');
      expect(shortHtml).not.toContain('data-thread-virtualized="true"');
      expect(shortHtml).toContain("用户提问 #1");
      expect(shortHtml).toContain("助手回复 #6");
      expect(shortHtml).toContain("data-message");
      expect(shortHtml).toContain("data-copy-message");
      expect(shortHtml).toContain("data-fork-turn");

      useEvents.getState().hydrate(longRunId, makeTurns(52), "completed");
      initByRun[longRunId] = useEvents.getState().byRun[longRunId];
      const longHtml = renderToStaticMarkup(
        React.createElement(Thread, { runId: longRunId, findOpen: false }),
      );
      expect(longHtml).toContain('role="log"');
      expect(longHtml).toContain('aria-live="polite"');
      expect(longHtml).toContain('data-thread-virtualized="true"');
      // Virtualized render must not eagerly mount every turn in a 52-turn thread
      expect(longHtml).not.toContain("用户提问 #1");
      expect(longHtml).not.toContain("助手回复 #52");
    } finally {
      delete initByRun[shortRunId];
      delete initByRun[longRunId];
      useEvents.setState({ byRun: prevByRun });
    }
  });
});

describe("EvidencePanel & DiagnosticsPanel event-driven debounced refresh", () => {
  it("uses trailing debounce (1200-1500ms) + >= 30s safety fallback instead of 6s blind polling", () => {
    expect(EVIDENCE_REFRESH_DEBOUNCE_MS).toBeGreaterThanOrEqual(1200);
    expect(EVIDENCE_REFRESH_DEBOUNCE_MS).toBeLessThanOrEqual(1500);
    expect(EVIDENCE_FALLBACK_POLL_MS).toBeGreaterThanOrEqual(30_000);

    expect(DIAGNOSTICS_REFRESH_DEBOUNCE_MS).toBeGreaterThanOrEqual(1200);
    expect(DIAGNOSTICS_REFRESH_DEBOUNCE_MS).toBeLessThanOrEqual(1500);
    expect(DIAGNOSTICS_FALLBACK_POLL_MS).toBeGreaterThanOrEqual(30_000);

    const evidenceSrc = readSrc("chat/EvidencePanel.tsx");
    const diagnosticsSrc = readSrc("chat/DiagnosticsPanel.tsx");

    expect(evidenceSrc).toContain("events.subscribe(");
    expect(diagnosticsSrc).toContain("events.subscribe(");
    expect(evidenceSrc).toContain("EVIDENCE_FALLBACK_POLL_MS");
    expect(diagnosticsSrc).toContain("DIAGNOSTICS_FALLBACK_POLL_MS");
    expect(evidenceSrc).not.toMatch(/setInterval\([\s\S]*?,\s*6000\s*\)/);
    expect(diagnosticsSrc).not.toMatch(/setInterval\([\s\S]*?,\s*6000\s*\)/);
  });

  it("filters WS messages by runId and ignores noisy streaming deltas", () => {
    const runId = "run_ws_1";

    // Relevant Evidence events
    expect(shouldRefreshEvidenceForWsMessage({ event: "evidence_updated", data: { run_id: runId } }, runId, false)).toBe(true);
    expect(shouldRefreshEvidenceForWsMessage({ event: "agent_event", data: { run_id: runId, kind: "tool_end" } }, runId, true)).toBe(true);
    expect(shouldRefreshEvidenceForWsMessage({ event: "agent_event", data: { run_id: runId, kind: "tool_result" } }, runId, true)).toBe(true);
    expect(shouldRefreshEvidenceForWsMessage({ event: "agent_event", data: { run_id: runId, kind: "step_end" } }, runId, true)).toBe(true);
    expect(shouldRefreshEvidenceForWsMessage({ event: "agent_event", data: { run_id: runId, kind: "run_completed" } }, runId, false)).toBe(true);
    expect(shouldRefreshEvidenceForWsMessage({ event: "ws:reconnected", data: {} }, runId, true)).toBe(true);

    // Ignored Evidence events (other run, streaming deltas, idle reconnect)
    expect(shouldRefreshEvidenceForWsMessage({ event: "agent_event", data: { run_id: "other_run", kind: "tool_end" } }, runId, true)).toBe(false);
    expect(shouldRefreshEvidenceForWsMessage({ event: "agent_event", data: { run_id: runId, kind: "assistant_delta" } }, runId, true)).toBe(false);
    expect(shouldRefreshEvidenceForWsMessage({ event: "agent_event", data: { run_id: runId, kind: "reasoning_delta" } }, runId, true)).toBe(false);
    expect(shouldRefreshEvidenceForWsMessage({ event: "ws:reconnected", data: {} }, runId, false)).toBe(false);

    // Relevant Diagnostics events
    expect(shouldRefreshDiagnosticsForWsMessage({ event: "diagnostics_updated", data: { run_id: runId } }, runId, false)).toBe(true);
    expect(shouldRefreshDiagnosticsForWsMessage({ event: "agent_event", data: { run_id: runId, kind: "tool_result" } }, runId, true)).toBe(true);
    expect(shouldRefreshDiagnosticsForWsMessage({ event: "agent_event", data: { run_id: runId, kind: "step_end" } }, runId, true)).toBe(true);
    expect(shouldRefreshDiagnosticsForWsMessage({ event: "agent_event", data: { run_id: runId, kind: "run_completed" } }, runId, false)).toBe(true);
    expect(shouldRefreshDiagnosticsForWsMessage({ event: "agent_event", data: { run_id: runId, kind: "usage" } }, runId, true)).toBe(true);
    expect(shouldRefreshDiagnosticsForWsMessage({ event: "ws:reconnected", data: {} }, runId, true)).toBe(true);

    // Ignored Diagnostics events
    expect(shouldRefreshDiagnosticsForWsMessage({ event: "diagnostics_updated", data: { run_id: "other_run" } }, runId, true)).toBe(false);
    expect(shouldRefreshDiagnosticsForWsMessage({ event: "agent_event", data: { run_id: runId, kind: "assistant_delta" } }, runId, true)).toBe(false);
    expect(shouldRefreshDiagnosticsForWsMessage({ event: "agent_event", data: { run_id: runId, kind: "browser_frame" } }, runId, true)).toBe(false);
  });

  it("coalesces bursts of WS events into a single trailing refresh, skips while hidden, and cleans up on cancel", () => {
    vi.useFakeTimers();

    for (const factory of [
      {
        name: "evidence",
        create: createEvidenceDebouncedRefresh,
        delay: EVIDENCE_REFRESH_DEBOUNCE_MS,
      },
      {
        name: "diagnostics",
        create: createDiagnosticsDebouncedRefresh,
        delay: DIAGNOSTICS_REFRESH_DEBOUNCE_MS,
      },
    ]) {
      let hidden = false;
      const onRefresh = vi.fn();
      const debouncer = factory.create(onRefresh, factory.delay, () => hidden);

      // Burst of 6 rapid events spaced 200ms apart
      for (let i = 0; i < 6; i += 1) {
        debouncer.schedule();
        vi.advanceTimersByTime(200);
      }
      // Must NOT have fired yet (trailing debounce resets on each event)
      expect(onRefresh, `${factory.name}: should wait for burst to settle`).toHaveBeenCalledTimes(0);

      // Advance past trailing debounce window after last event
      vi.advanceTimersByTime(factory.delay - 200);
      expect(onRefresh, `${factory.name}: burst coalesces into exactly 1 refresh`).toHaveBeenCalledTimes(1);

      // While document is hidden, events must be skipped
      hidden = true;
      debouncer.schedule();
      debouncer.schedule();
      vi.advanceTimersByTime(factory.delay * 2);
      expect(onRefresh, `${factory.name}: skips while hidden`).toHaveBeenCalledTimes(1);

      // Returning to visible flushes a single debounced refresh
      hidden = false;
      debouncer.flushIfVisible();
      vi.advanceTimersByTime(factory.delay);
      expect(onRefresh, `${factory.name}: refreshes once when visible again`).toHaveBeenCalledTimes(2);

      // Cancel prevents pending refresh from firing on unmount / runId switch
      debouncer.schedule();
      vi.advanceTimersByTime(Math.floor(factory.delay / 2));
      debouncer.cancel();
      vi.advanceTimersByTime(factory.delay * 2);
      expect(onRefresh, `${factory.name}: cancel cleans up pending timer`).toHaveBeenCalledTimes(2);
    }
  });
});
