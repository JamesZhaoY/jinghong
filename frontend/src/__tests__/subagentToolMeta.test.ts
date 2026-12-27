import { describe, expect, it } from "vitest";
import { describeTool, isToolResultFailure, summarizeResult } from "@/chat/toolMeta";

describe("subagent toolMeta helpers", () => {
  it("handles both string and array names in describeTool(subagent_wait)", () => {
    expect(describeTool("subagent_wait", { names: "js-analyst" })).toBe("js-analyst");
    expect(describeTool("subagent_wait", { names: ["a1", "b2"] })).toBe("a1, b2");
    expect(describeTool("subagent_wait", {})).toContain("子代理");
  });

  it("does not misclassify truncated subagent_wait JSON with nested error text as tool failure", () => {
    const truncated =
      '{"ok": true, "timed_out": false, "agents": [{"name": "a1", "status": "completed", "error": "", "result": "found {\\"error\\": \\"invalid_token\\"} in bundle...';
    expect(isToolResultFailure(truncated)).toBe(false);
    const summary = summarizeResult("subagent_wait", truncated, "call_trunc_1");
    expect(summary.ok).toBe(true);
  });

  it("summarizes parsed and running subagent tool payloads accurately", () => {
    const waitRunning = JSON.stringify({
      ok: true,
      timed_out: true,
      running: ["w2"],
      agents: [
        { name: "w1", status: "completed", result: "done" },
        { name: "w2", status: "running" },
      ],
    });
    const res = summarizeResult("subagent_wait", waitRunning, "call_wait_run");
    expect(res.ok).toBe(true);
    expect(res.partial).toBe(true);
    expect(res.text).toContain("1/2");

    const queued = summarizeResult(
      "subagent_send",
      JSON.stringify({ ok: true, name: "w1", status: "running", queued: true }),
      "call_send_q"
    );
    expect(queued.ok).toBe(true);

    const listEmpty = summarizeResult(
      "subagent_list",
      JSON.stringify({ ok: true, agents: [] }),
      "call_list_0"
    );
    expect(listEmpty.ok).toBe(true);
  });
});
