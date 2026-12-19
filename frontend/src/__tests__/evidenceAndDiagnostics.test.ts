import { describe, expect, it } from "vitest";
import {
  MAX_EVIDENCE_SELECTION,
  appendEvidenceMarker,
  buildEvidenceQuery,
  canApplyEvidenceMode,
  evidencePageInfo,
  extractEvidenceMarkers,
  mergeEvidenceDocuments,
  modeRequiresSelection,
  normalizeEvidenceItems,
  normalizeEvidenceMemory,
  normalizeEvidenceMode,
  readEvidenceContent,
  readSelectedEvidenceIds,
  toggleEvidenceSelection,
} from "@/chat/evidenceModel";
import {
  buildRunStatusMatrix,
  categorizeDiagnosticPhase,
  formatCostUsd,
  summarizeDiagnostics,
} from "@/chat/diagnosticsModel";
import { useUi } from "@/stores/ui";
import type { DiagnosticItem } from "@/lib/types";

function diag(patch: Partial<DiagnosticItem>): DiagnosticItem {
  return { id: "d1", phase: "model", status: "ok", ...patch };
}

describe("evidence model", () => {
  it("normalizes modes and enforces selection for manual/deep", () => {
    expect(normalizeEvidenceMode("index_first")).toBe("index_first");
    expect(normalizeEvidenceMode("manual")).toBe("manual");
    expect(normalizeEvidenceMode("unknown")).toBe("auto");
    expect(modeRequiresSelection("manual")).toBe(true);
    expect(modeRequiresSelection("deep")).toBe(true);
    expect(modeRequiresSelection("auto")).toBe(false);
    expect(canApplyEvidenceMode("manual", 0)).toBe(false);
    expect(canApplyEvidenceMode("manual", 1)).toBe(true);
    expect(canApplyEvidenceMode("auto", 0)).toBe(true);
  });

  it("caps evidence selection at six and toggles cleanly", () => {
    let selected: string[] = [];
    for (let i = 0; i < MAX_EVIDENCE_SELECTION; i += 1) {
      const result = toggleEvidenceSelection(selected, `ev_${String(i).padStart(8, "0")}`);
      expect(result.changed).toBe(true);
      selected = result.ids;
    }
    expect(selected).toHaveLength(6);
    const over = toggleEvidenceSelection(selected, "ev_99999999");
    expect(over.changed).toBe(false);
    expect(over.reason).toBe("limit");
    const removed = toggleEvidenceSelection(selected, selected[0]);
    expect(removed.changed).toBe(true);
    expect(removed.ids).not.toContain(selected[0]);
    expect(readSelectedEvidenceIds({ selected_ids: [" ev_12345678 ", "ev_12345678"], evidence_ids: ["ev_other001"] }))
      .toEqual(["ev_12345678"]);
    expect(readSelectedEvidenceIds({ evidence_ids: ["ev_alias0001"] })).toEqual(["ev_alias0001"]);
  });

  it("appends citation marker only, dedupes, and extracts evidence ids", () => {
    expect(appendEvidenceMarker("", "ev_12345678")).toBe("[证据:ev_12345678] ");
    expect(appendEvidenceMarker("检查一下", "ev_12345678")).toBe("检查一下 [证据:ev_12345678] ");
    expect(appendEvidenceMarker("检查一下 [证据:ev_12345678] ", "ev_12345678")).toBe(
      "检查一下 [证据:ev_12345678] ",
    );
    expect(extractEvidenceMarkers("看 [证据:ev_12345678] 和 [证据:ev_12345678] [证据:bad]")).toEqual([
      "ev_12345678",
    ]);
  });

  it("builds search queries and pagination bounds", () => {
    expect(buildEvidenceQuery({ query: " token ", kind: "har", limit: 50, offset: 50 })).toBe(
      "query=token&kind=har&limit=50&offset=50",
    );
    expect(evidencePageInfo(0, 0)).toMatchObject({ from: 0, to: 0, page: 1, pageCount: 1, hasPrev: false, hasNext: false });
    expect(evidencePageInfo(120, 50)).toMatchObject({ from: 51, to: 100, page: 2, pageCount: 3, hasPrev: true, hasNext: true });
  });

  it("normalizes items, memory, content paging and document links", () => {
    const items = normalizeEvidenceItems([
      { evidence_id: "ev_12345678", documents: [{ id: "doc1", title: "Doc 1" }, { id: "doc1", title: "dup" }] },
      { evidence_id: "ev_12345678", documents: [] },
      { evidence_id: "" },
    ]);
    expect(items).toHaveLength(1);
    expect(items[0].documents).toEqual([{ id: "doc1", title: "Doc 1" }]);
    expect(normalizeEvidenceMemory({ read_ids: ["ev_1", "ev_1"], recent_refs: ["ev_2"] })).toEqual({
      read_ids: ["ev_1"],
      recent_refs: ["ev_2"],
    });
    expect(readEvidenceContent({ content: "abc", total_chars: 10, offset: 0, next_offset: 3 })).toEqual({
      content: "abc",
      totalChars: 10,
      offset: 0,
      nextOffset: 3,
    });
    expect(mergeEvidenceDocuments([], { id: "doc1", title: "Doc 1" }, true)).toEqual([{ id: "doc1", title: "Doc 1" }]);
    expect(mergeEvidenceDocuments([{ id: "doc1", title: "Doc 1" }], { id: "doc1", title: "Doc 1" }, false)).toEqual([]);
  });
});

describe("diagnostics model", () => {
  it("does not attribute recovery or system cancellation to the operator", () => {
    for (const kind of ["restart_recovery", "cancelled", "system_cancel"]) {
      const matrix = buildRunStatusMatrix([diag({ phase: "model", status: "cancelled", error_kind: kind })]);
      expect(matrix.human.state).toBe("none");
      expect(matrix.model.state).toBe("cancelled");
    }
  });

  it("uses the latest model outcome rather than historical failures", () => {
    const matrix = buildRunStatusMatrix([
      diag({ started_at: 20, phase: "model", status: "ok" }),
      diag({ started_at: 10, phase: "compact", status: "error" }),
    ]);
    expect(matrix.model.state).toBe("ok");
  });
  it("categorizes model/title/compact/vision, tools, validation, persistence and human phases", () => {
    expect(categorizeDiagnosticPhase("model")).toBe("model");
    expect(categorizeDiagnosticPhase("title")).toBe("model");
    expect(categorizeDiagnosticPhase("compact")).toBe("model");
    expect(categorizeDiagnosticPhase("vision")).toBe("model");
    expect(categorizeDiagnosticPhase("tool_call")).toBe("tool");
    expect(categorizeDiagnosticPhase("validation")).toBe("validation");
    expect(categorizeDiagnosticPhase("persist_checkpoint")).toBe("persist");
    expect(categorizeDiagnosticPhase("hitl_wait")).toBe("human");
    expect(categorizeDiagnosticPhase("phase_model", "user_stopped")).toBe("model");
  });

  it("summarizes durations, TTFT, retries, tokens, costs and error kinds", () => {
    const summary = summarizeDiagnostics([
      diag({
        id: "1",
        duration_ms: 1200,
        first_token_ms: 300,
        retries: 2,
        prompt_tokens: 100,
        completion_tokens: 20,
        cached_tokens: 10,
        cost_usd: 0.001,
      }),
      diag({
        id: "2",
        status: "error",
        error_kind: "timeout",
        duration_ms: 800,
        first_token_ms: 500,
        retries: 1,
        prompt_tokens: 50,
        completion_tokens: 5,
        estimated_tokens: 12,
        cost_usd: 0.002,
      }),
      diag({ id: "3", status: "error", error_kind: "timeout" }),
      diag({ id: "4", status: "cancelled", phase: "tool" }),
      diag({ id: "5", status: "running", estimated_tokens: true }),
    ]);
    expect(summary.count).toBe(5);
    expect(summary.ok).toBe(1);
    expect(summary.error).toBe(2);
    expect(summary.cancelled).toBe(1);
    expect(summary.running).toBe(1);
    expect(summary.durationMs).toBe(2000);
    expect(summary.firstTokenAvgMs).toBe(400);
    expect(summary.retries).toBe(3);
    expect(summary.promptTokens).toBe(150);
    expect(summary.completionTokens).toBe(25);
    expect(summary.cachedTokens).toBe(10);
    expect(summary.estimatedTokens).toBe(12);
    expect(summary.usageEstimated).toBe(true);
    expect(summary.totalTokens).toBe(175);
    expect(summary.costUsd).toBeCloseTo(0.003);
    expect(summary.errorKinds).toEqual([{ kind: "timeout", count: 2 }]);
  });

  it("consumes outcome status for persistence, validation and human interruption", () => {
    const items = [
      diag({ id: "m1", phase: "model", status: "ok", provider: "openai", model: "gpt" }),
      diag({ id: "t1", phase: "tool", status: "error" }),
      diag({ id: "h1", phase: "tool", status: "cancelled" }),
    ];
    const matrix = buildRunStatusMatrix(items, {
      status: "error",
      toolCounts: { ok: 3, fail: 4, running: 0, skipped: 0 },
      outcome: {
        status: "stopped",
        error_kind: "runtime",
        persisted: false,
        stop_code: "user_stopped",
        validation: "failed",
      },
    });
    expect(matrix.model.state).toBe("ok");
    expect(matrix.model.latest?.provider).toBe("openai");
    expect(matrix.tool.state).toBe("error");
    expect(matrix.tool.failed).toBe(4);
    expect(matrix.validation.state).toBe("error");
    expect(matrix.persist.state).toBe("error");
    expect(matrix.persist.failed).toBe(1);
    expect(matrix.human.state).toBe("cancelled");
    expect(matrix.human.cancelled).toBeGreaterThanOrEqual(1);

    const passed = buildRunStatusMatrix([], {
      outcome: { status: "completed", persisted: true, validation: "passed" },
    });
    expect(passed.persist.state).toBe("ok");
    expect(passed.validation.state).toBe("ok");

    const notRun = buildRunStatusMatrix([diag({ phase: "validation", status: "error" })], {
      outcome: { validation: "not_run", persisted: null },
    });
    expect(notRun.validation.state).toBe("none");
    expect(notRun.persist.state).toBe("none");
  });

  it("falls back to local validation report and tool counts when diagnostics are absent", () => {
    const matrix = buildRunStatusMatrix([], {
      status: "validation_failed",
      validationOk: false,
      validationPassed: 1,
      validationTotal: 2,
      toolCounts: { ok: 2, fail: 1, running: 0, skipped: 1 },
    });
    expect(matrix.tool.state).toBe("error");
    expect(matrix.tool.total).toBe(4);
    expect(matrix.validation.state).toBe("error");
    expect(matrix.validation.total).toBe(2);
  });

  it("formats costs and consumes outcome stop_code as non-human when not user_stopped", () => {
    expect(formatCostUsd(null)).toBe("—");
    expect(formatCostUsd(0)).toBe("$0.0000");
    expect(formatCostUsd(0.01234)).toBe("$0.0123");
    expect(formatCostUsd(0.00001)).toBe("$0.000010");
    const matrix = buildRunStatusMatrix([], {
      outcome: { status: "stopped", stop_code: "server_restarted", persisted: true },
    });
    expect(matrix.persist.state).toBe("ok");
    expect(matrix.human.state).toBe("none");
  });
});

describe("ui evidence request sequencing", () => {
  it("keeps quote seq strictly increasing after consume so consecutive quotes work", () => {
    const store = useUi.getState();
    store.quoteEvidence("run-a", "ev_11111111");
    const first = useUi.getState().evidenceQuoteRequest;
    expect(first).toMatchObject({ runId: "run-a", evidenceId: "ev_11111111" });
    expect(first!.seq).toBeGreaterThan(0);

    useUi.getState().consumeEvidenceQuote(first!.seq + 1);
    expect(useUi.getState().evidenceQuoteRequest?.seq).toBe(first!.seq);
    useUi.getState().consumeEvidenceQuote(first!.seq);
    expect(useUi.getState().evidenceQuoteRequest).toBeNull();

    useUi.getState().quoteEvidence("run-a", "ev_22222222");
    const second = useUi.getState().evidenceQuoteRequest;
    expect(second).toMatchObject({ runId: "run-a", evidenceId: "ev_22222222" });
    expect(second!.seq).toBeGreaterThan(first!.seq);
    expect(second!.seq).not.toBe(first!.seq);

    useUi.getState().consumeEvidenceQuote(second!.seq);
    useUi.getState().quoteEvidence("run-b", "ev_33333333");
    const third = useUi.getState().evidenceQuoteRequest;
    expect(third!.seq).toBeGreaterThan(second!.seq);
    useUi.getState().consumeEvidenceQuote(third!.seq);
  });

  it("keeps focusedEvidence seq monotonic across open/clear cycles", () => {
    useUi.getState().openEvidence("run-a", "ev_11111111");
    const first = useUi.getState().focusedEvidence;
    expect(first).toMatchObject({ runId: "run-a", evidenceId: "ev_11111111" });
    expect(useUi.getState().inspectorTabRequest?.tab).toBe("evidence");
    expect(useUi.getState().inspectorRunId).toBe("run-a");
    useUi.getState().clearFocusedEvidence();
    expect(useUi.getState().focusedEvidence).toBeNull();

    useUi.getState().openEvidence("run-b", "ev_22222222");
    const second = useUi.getState().focusedEvidence;
    expect(second).toMatchObject({ runId: "run-b", evidenceId: "ev_22222222" });
    expect(second!.seq).toBeGreaterThan(first!.seq);
    expect(useUi.getState().inspectorTabRequest!.seq).toBeGreaterThan(first!.seq);
    useUi.getState().clearFocusedEvidence();
  });
});
