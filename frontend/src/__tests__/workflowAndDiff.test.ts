import { describe, expect, it } from "vitest";
import { summarizeWorkflowPlan } from "@/chat/WorkflowPlanCard";
import { buildDeliverySummary, formatDeliveryMarkdown } from "@/chat/DeliverySummaryCard";
import { computeLineDiff } from "@/lib/lineDiff";
import { emptySlice } from "@/stores/events/types";
import type { WorkflowPlan } from "@/lib/types";

function makePlan(statuses: WorkflowPlan["steps"][number]["status"][]): WorkflowPlan {
  return {
    goal: "测试计划",
    revision: 1,
    source: "explicit",
    updatedAt: 100,
    steps: statuses.map((status, idx) => ({
      id: `s${idx + 1}`,
      title: `步骤 ${idx + 1}`,
      status,
      dependsOn: [],
      note: "",
      updatedAt: 100,
    })),
  };
}

describe("summarizeWorkflowPlan completion vs skipped semantics", () => {
  it("distinguishes fully completed from partially skipped plans", () => {
    const full = summarizeWorkflowPlan(makePlan(["completed", "completed", "completed"]));
    expect(full.outcome).toBe("completed");
    expect(full.fullyCompleted).toBe(true);
    expect(full.partiallyCompleted).toBe(false);
    expect(full.completedPercent).toBe(100);
    expect(full.skippedPercent).toBe(0);

    const partial = summarizeWorkflowPlan(makePlan(["completed", "skipped", "skipped", "skipped"]));
    expect(partial.outcome).toBe("partial");
    expect(partial.fullyCompleted).toBe(false);
    expect(partial.allDone).toBe(false);
    expect(partial.allSettled).toBe(true);
    expect(partial.partiallyCompleted).toBe(true);
    expect(partial.percent).toBe(25);
    expect(partial.completedPercent).toBe(25);
    expect(partial.progressPercent).toBe(100);
    expect(partial.skippedPercent).toBe(75);

    const allSkipped = summarizeWorkflowPlan(makePlan(["skipped", "skipped"]));
    expect(allSkipped.outcome).toBe("all_skipped");
    expect(allSkipped.allSkipped).toBe(true);
    expect(allSkipped.completedPercent).toBe(0);
    expect(allSkipped.progressPercent).toBe(100);
  });

  it("prioritizes blocked steps over pending steps in focusStep", () => {
    const blocked = summarizeWorkflowPlan(makePlan(["completed", "pending", "blocked"]));
    expect(blocked.outcome).toBe("blocked");
    expect(blocked.focusStep?.id).toBe("s3");
  });
});

describe("buildDeliverySummary and formatDeliveryMarkdown", () => {
  it("returns null for non-terminal or trivial chitchat runs", () => {
    const running = { ...emptySlice(), status: "running" as const, toolCallsCount: 4 };
    expect(buildDeliverySummary(running)).toBeNull();

    const chitchat = { ...emptySlice(), status: "completed" as const, toolCallsCount: 0 };
    expect(buildDeliverySummary(chitchat)).toBeNull();
  });

  it("marks skipped-heavy completed runs as partial rather than completed", () => {
    const slice = {
      ...emptySlice(),
      status: "completed" as const,
      workflowPlan: makePlan(["completed", "skipped", "skipped"]),
      toolCallsCount: 5,
      startedAt: 1000,
      endedAt: 1042,
      usage: { ...emptySlice().usage, prompt_tokens: 1200, completion_tokens: 300, estimated_cost_usd: 0.0125 },
    };
    const summary = buildDeliverySummary(slice);
    expect(summary).not.toBeNull();
    expect(summary!.outcome).toBe("partial");
    expect(summary!.plan?.completed).toBe(1);
    expect(summary!.plan?.skipped).toBe(2);
    expect(summary!.elapsedSec).toBe(42);
    expect(summary!.totalTokens).toBe(1500);

    const md = formatDeliveryMarkdown(summary!, "协议分析");
    expect(md).toContain("协议分析");
    expect(md).toContain("1/3 (33%)");
    expect(md).toContain("42s");
    expect(md).toContain("$0.0125");
  });

  it("surfaces failed validation checks and dedupes proposals across turns", () => {
    const slice = {
      ...emptySlice(),
      status: "validation_failed" as const,
      toolCallsCount: 3,
      validationReport: {
        goal: "验证接口",
        ok: false,
        passed: 1,
        total: 2,
        requiredTotal: 2,
        requiredFailed: 1,
        checks: [
          { name: "登录成功", passed: true, required: true, evidence: "200 OK", evidenceToolCallId: "t1" },
          { name: "返回有效 token", passed: false, required: true, evidence: "", evidenceToolCallId: "", issue: "缺少 token 字段" },
        ],
      },
      turns: [
        {
          id: "a1",
          role: "assistant" as const,
          text: "",
          reasoning: "",
          tools: [],
          ts: 100,
          proposals: [
            { kind: "document" as const, proposalId: "prop_1", title: "API 文档", site: "example.com" },
            { kind: "document" as const, proposalId: "prop_1", title: "API 文档", site: "example.com" },
          ],
        },
      ],
      pendingProposals: 1,
    };

    const summary = buildDeliverySummary(slice);
    expect(summary?.outcome).toBe("validation_failed");
    expect(summary?.proposals).toHaveLength(1);
    expect(summary?.validation?.failedChecks).toHaveLength(1);
    const md = formatDeliveryMarkdown(summary!);
    expect(md).toContain("缺少 token 字段");
    expect(md).toContain("API 文档");
  });

  it("classifies max_steps paused runs as partial rather than completed", () => {
    const slice = {
      ...emptySlice(),
      status: "completed" as const,
      toolCallsCount: 10,
      stopReason: {
        code: "max_steps" as const,
        message: "达到最大步数上限",
        ts: 200,
      },
    };
    const summary = buildDeliverySummary(slice);
    expect(summary?.outcome).toBe("partial");
  });
});

describe("computeLineDiff", () => {
  it("treats CRLF and LF identical texts as unchanged", () => {
    const diff = computeLineDiff("a\r\nb\r\nc", "a\nb\nc");
    expect(diff.identical).toBe(true);
    expect(diff.added).toBe(0);
    expect(diff.removed).toBe(0);
    expect(diff.hunks).toHaveLength(0);
  });

  it("computes accurate additions, removals, line numbers, and collapsed hunks", () => {
    const oldLines = Array.from({ length: 20 }, (_, i) => `line ${i + 1}`);
    const newLines = [...oldLines];
    newLines[2] = "line 3 modified";
    newLines.splice(17, 1);
    newLines.push("line 21 added");

    const diff = computeLineDiff(oldLines.join("\n"), newLines.join("\n"), { contextLines: 2 });
    expect(diff.identical).toBe(false);
    expect(diff.truncated).toBe(false);
    expect(diff.added).toBe(2);
    expect(diff.removed).toBe(2);
    expect(diff.hunks.length).toBe(2);
    expect(diff.hunks[1].skippedBefore).toBeGreaterThan(0);
    expect(diff.hasCollapsed).toBe(true);

    // Edit at line 1 of a 20-line file must expose trailingSkipped
    const topEdit = computeLineDiff(oldLines.join("\n"), ["line 1 changed", ...oldLines.slice(1)].join("\n"), {
      contextLines: 2,
    });
    expect(topEdit.trailingSkipped).toBe(17);
    expect(topEdit.hasCollapsed).toBe(true);

    // Short 3-line file with all lines within context has hasCollapsed === false
    const shortDiff = computeLineDiff("a\nb\nc", "a\nB\nc", { contextLines: 3 });
    expect(shortDiff.hasCollapsed).toBe(false);
    expect(shortDiff.trailingSkipped).toBe(0);
  });

  it("falls back cleanly without throwing when diff exceeds maxMatrixCells", () => {
    const oldText = Array.from({ length: 120 }, (_, i) => `old_${i}`).join("\n");
    const newText = Array.from({ length: 120 }, (_, i) => `new_${i}`).join("\n");
    const diff = computeLineDiff(oldText, newText, { maxMatrixCells: 10_000 });
    expect(diff.truncated).toBe(true);
    expect(diff.removed).toBe(120);
    expect(diff.added).toBe(120);
  });
});
