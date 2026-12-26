import React from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { describe, expect, it } from "vitest";
import { ChatInspector, TaskProgress, extractEvidenceIds } from "@/chat/ChatInspector";
import { partitionTurnSteps } from "@/chat/ProcessTimeline";
import { isToolResultFailure, summarizeResult } from "@/chat/toolMeta";
import { BatchResultCard, parseBatchToolResult } from "@/chat/BatchResultCard";
import CodeBlock, { __getHighlighterLoadCountForTest, normLang, shouldHighlightCode, witness } from "@/chat/CodeBlock";
import { applyLiveEvent } from "@/stores/events/reducer";
import { emptySlice } from "@/stores/events/types";
import { useEvents } from "@/stores/events";
import { useDrafts } from "@/stores/drafts";
import { buildSyncedUrl, readInitialUrlState, useUi } from "@/stores/ui";
import type { TurnStep } from "@/lib/types";

describe("ChatInspector empty toolPlans guard & evidence deep-link extraction", () => {
  it("renders Plan tab safely when runId has no slice (toolPlans is undefined)", () => {
    const prevTab = useDrafts.getState().inspectorTab;
    const prevActive = useUi.getState().activeRunId;
    const prevInsp = useUi.getState().inspectorRunId;
    try {
      useDrafts.getState().setInspectorTab("plan");
      useUi.setState({ activeRunId: "run_never_hydrated", inspectorRunId: "run_never_hydrated" });
      expect(useEvents.getState().byRun.run_never_hydrated).toBeUndefined();

      const inspectorHtml = renderToStaticMarkup(React.createElement(ChatInspector));
      expect(inspectorHtml).toContain("执行记录概览");

      const planHtml = renderToStaticMarkup(
        React.createElement(TaskProgress, { runId: "run_never_hydrated" }),
      );
      expect(planHtml).toContain("任务计划与进度");
    } finally {
      useDrafts.getState().setInspectorTab(prevTab);
      useUi.setState({ activeRunId: prevActive, inspectorRunId: prevInsp });
    }
  });

  it("extracts evidence_id and detail_evidence_id from JSON objects and truncated previews", () => {
    expect(
      extractEvidenceIds(JSON.stringify({ ok: true, evidence_id: "ev_001", nested: { detail_evidence_id: "ev_002" } })),
    ).toEqual(["ev_001", "ev_002"]);

    expect(
      extractEvidenceIds('{"ok":true,"detail_evidence_id":"ev_trunc_99","cases":[{"index":1'),
    ).toEqual(["ev_trunc_99"]);
  });
});

describe("partitionTurnSteps stability during streaming deltas", () => {
  it("preserves processSteps array and synthetic thought object identity while final answer text streams", () => {
    const toolStep: TurnStep = {
      id: "s1",
      step: 1,
      reasoning: "Need to inspect page",
      text: "",
      tools: [
        {
          callId: "c1",
          name: "browser_goto",
          args: { url: "https://example.com" },
          status: "ok",
          result: '{"ok":true}',
        },
      ],
      ts: 10,
    };

    const answerStepDelta1: TurnStep = {
      id: "s2",
      step: 2,
      reasoning: "Page loaded cleanly, writing summary.",
      reasoningStreaming: false,
      text: "Hello",
      textStreaming: true,
      tools: [],
      ts: 12,
    };

    const first = partitionTurnSteps([toolStep, answerStepDelta1], true);
    expect(first.finalText).toBe("Hello");
    expect(first.processSteps).toHaveLength(2);
    expect(first.processSteps[1].id).toBe("s2_thought");

    // Simulate 30fps streaming deltas mutating only the final step text.
    const answerStepDelta2: TurnStep = { ...answerStepDelta1, text: "Hello, world!" };
    const second = partitionTurnSteps([toolStep, answerStepDelta2], true, first.processSteps);
    expect(second.finalText).toBe("Hello, world!");
    expect(second.processSteps).toBe(first.processSteps);
    expect(second.processSteps[0]).toBe(first.processSteps[0]);
    expect(second.processSteps[1]).toBe(first.processSteps[1]);

    // When reasoning changes, processSteps MUST update.
    const answerStepNewReasoning: TurnStep = {
      ...answerStepDelta2,
      reasoning: "Updated thought",
    };
    const third = partitionTurnSteps([toolStep, answerStepNewReasoning], true, second.processSteps);
    expect(third.processSteps).not.toBe(second.processSteps);
    expect(third.processSteps[1].reasoning).toBe("Updated thought");
  });
});

describe("workflow_run_batch summaries, partial_ok, batch_progress, and BatchResultCard", () => {
  it("distinguishes full success, partial_ok warning, and total failure", () => {
    const allOkJson = JSON.stringify({ ok: true, partial_ok: false, total: 5, succeeded: 5, failed: 0 });
    const allOk = summarizeResult("workflow_run_batch", allOkJson, "batch_ok");
    expect(allOk).toEqual({ ok: true, text: "5/5 成功" });
    expect(isToolResultFailure(allOkJson)).toBe(false);

    const partialJson = JSON.stringify({ ok: false, partial_ok: true, total: 5, succeeded: 3, failed: 2 });
    const partial = summarizeResult("workflow_run_batch", partialJson, "batch_partial");
    expect(partial).toEqual({ ok: true, partial: true, text: "3/5 成功 · 2 失败" });
    expect(isToolResultFailure(partialJson)).toBe(false);

    const allFailJson = JSON.stringify({ ok: false, partial_ok: false, total: 5, succeeded: 0, failed: 5 });
    const allFail = summarizeResult("workflow_run_batch", allFailJson, "batch_fail");
    expect(allFail).toEqual({ ok: false, text: "0/5 成功 · 5 失败" });
    expect(isToolResultFailure(allFailJson)).toBe(true);

    // Cached repeat call returns identical object reference.
    expect(summarizeResult("workflow_run_batch", partialJson, "batch_partial")).toBe(partial);
  });

  it("accumulates live batch_progress events per tool_call_id and renders BatchResultCard", () => {
    let slice = emptySlice();
    slice = applyLiveEvent(slice, {
      kind: "batch_progress",
      tool_call_id: "call_b1",
      completed: 1,
      succeeded: 1,
      failed: 0,
      total: 4,
      latest_case: { index: 1, ok: true, proxy_ip: "1.2.3.4", proxy_country: "US", mail_status: "verified", exit_code: 0, error: "" },
      ts: 100,
    }).next;

    slice = applyLiveEvent(slice, {
      kind: "batch_progress",
      tool_call_id: "call_b1",
      completed: 2,
      succeeded: 1,
      failed: 1,
      total: 4,
      latest_case: { index: 2, ok: false, proxy_ip: "5.6.7.8", proxy_country: "JP", mail_status: "timeout", exit_code: 1, error: "HTTP 403" },
      ts: 101,
    }).next;

    const prog = slice.batchProgress?.call_b1;
    expect(prog?.completed).toBe(2);
    expect(prog?.succeeded).toBe(1);
    expect(prog?.failed).toBe(1);
    expect(prog?.total).toBe(4);
    expect(prog?.cases).toHaveLength(2);
    expect(prog?.latestCase?.error).toBe("HTTP 403");

    const finalPayload = JSON.stringify({
      ok: false,
      partial_ok: true,
      total: 4,
      succeeded: 2,
      failed: 2,
      detail_evidence_id: "ev_batch_01",
      cases: [
        { index: 1, ok: true, proxy_ip: "1.2.3.4", proxy_country: "US", mail_status: "verified", exit_code: 0, error: "" },
        { index: 2, ok: false, proxy_ip: "5.6.7.8", proxy_country: "JP", mail_status: "timeout", exit_code: 1, error: "HTTP 403" },
      ],
    });
    const parsed = parseBatchToolResult(finalPayload);
    expect(parsed?.partialOk).toBe(true);
    expect(parsed?.detailEvidenceId).toBe("ev_batch_01");

    const html = renderToStaticMarkup(
      React.createElement(BatchResultCard, {
        runId: "run_b",
        callId: "call_b1",
        status: "ok",
        result: finalPayload,
      }),
    );
    expect(html).toContain("批量执行部分成功");
    expect(html).toContain("查看逐样本日志");
    expect(html).toContain("仅重试失败样本 (2)");
  });

  it("parses backend 'case' field accurately and summarizes truncated batch previews", () => {
    const withCaseField = JSON.stringify({
      ok: false,
      partial_ok: true,
      total: 4,
      succeeded: 2,
      failed: 2,
      detail_evidence_id: "ev_case_key",
      cases: [
        { case: 1, ok: true },
        { case: 3, ok: false, error: "timeout" },
      ],
    });
    const parsed = parseBatchToolResult(withCaseField);
    expect(parsed?.cases.map((c) => c.index)).toEqual([1, 3]);
    expect(parsed?.detailEvidenceId).toBe("ev_case_key");

    const truncated =
      '{"ok": false, "partial_ok": true, "total": 10, "succeeded": 7, "failed": 3, "detail_evidence_id": "ev_trunc", "cases": [{"case": 1, "ok": true}, {"case": 2';
    const summary = summarizeResult("workflow_run_batch", truncated, "batch_trunc");
    expect(summary).toEqual({ ok: true, partial: true, text: "7/10 成功 · 3 失败" });
    expect(parseBatchToolResult(truncated)?.detailEvidenceId).toBe("ev_trunc");
  });
});

describe("URL deep-link hydration and standalone mode", () => {
  it("parses standalone, run, and view query parameters safely", () => {
    expect(readInitialUrlState("?standalone=1&run=run_42")).toEqual({
      view: "chat",
      activeRunId: "run_42",
      standalone: true,
    });
    expect(readInitialUrlState("?view=review&run=run_99")).toEqual({
      view: "review",
      activeRunId: "run_99",
      standalone: false,
    });
    expect(readInitialUrlState("?view=bogus_unknown")).toEqual({
      view: "chat",
      activeRunId: "",
      standalone: false,
    });
  });

  it("syncs query params while preserving subpath, hash, and unrelated params, and skips file:// URLs", () => {
    expect(
      buildSyncedUrl("https://demo.example.com/jinghong/", {
        view: "chat",
        activeRunId: "run_sub",
        standalone: true,
      }),
    ).toBe("/jinghong/?run=run_sub&standalone=1");

    expect(
      buildSyncedUrl("http://127.0.0.1:10000/?foo=bar#anchor", {
        view: "docs",
        activeRunId: "run_abc",
        standalone: true,
      }),
    ).toBe("/?foo=bar&view=docs&run=run_abc&standalone=1#anchor");

    expect(
      buildSyncedUrl("http://127.0.0.1:10000/?view=docs&run=run_abc&standalone=1", {
        view: "chat",
        activeRunId: "",
        standalone: false,
      }),
    ).toBe("/");

    expect(
      buildSyncedUrl("file:///Users/demo/index.html", {
        view: "chat",
        activeRunId: "r1",
        standalone: false,
      }),
    ).toBeNull();
  });
});

describe("CodeBlock aliases and plain-text short-circuit", () => {
  it("maps common language aliases and skips Shiki for plain text", () => {
    expect(normLang("jsx")).toBe("javascript");
    expect(normLang("mjs")).toBe("javascript");
    expect(normLang("cjs")).toBe("javascript");
    expect(normLang("tsx")).toBe("typescript");
    expect(normLang("zsh")).toBe("bash");
    expect(normLang("sh")).toBe("bash");
    expect(normLang("jsonc")).toBe("json");
    expect(normLang("htm")).toBe("html");
    expect(normLang("xml")).toBe("html");
    expect(normLang("py3")).toBe("python");

    expect(witness(normLang("text"))).toBe("text");
    expect(witness(normLang(""))).toBe("text");
    expect(witness(normLang("log"))).toBe("text");
    expect(shouldHighlightCode("text")).toBe(false);
    expect(shouldHighlightCode("plaintext")).toBe(false);
    expect(shouldHighlightCode("tsx")).toBe(true);

    const loadsBefore = __getHighlighterLoadCountForTest();
    const html = renderToStaticMarkup(React.createElement(CodeBlock, { code: "plain output", lang: "text" }));
    expect(html).toContain("plain output");
    expect(__getHighlighterLoadCountForTest()).toBe(loadsBefore);
  });
});

describe("useEvents LRU eviction cap for terminal runs", () => {
  it("caps non-active terminal runs at 10 while keeping active and running runs", () => {
    const prevActive = useUi.getState().activeRunId;
    const prevByRun = useEvents.getState().byRun;
    try {
      useEvents.setState({ byRun: {} });
      useUi.setState({ activeRunId: "run_pinned_active" });
      useEvents.getState().hydrate("run_pinned_active", [], "completed");
      useEvents.getState().hydrate("run_still_live", [], "running");

      for (let i = 1; i <= 14; i += 1) {
        useEvents.getState().hydrate(`run_term_${i}`, [], "completed");
      }

      const keys = Object.keys(useEvents.getState().byRun);
      expect(keys).toContain("run_pinned_active");
      expect(keys).toContain("run_still_live");
      const termKeys = keys.filter((k) => k.startsWith("run_term_"));
      expect(termKeys.length).toBeLessThanOrEqual(10);
      expect(termKeys).toContain("run_term_14");
    } finally {
      useUi.setState({ activeRunId: prevActive });
      useEvents.setState({ byRun: prevByRun });
    }
  });
});
