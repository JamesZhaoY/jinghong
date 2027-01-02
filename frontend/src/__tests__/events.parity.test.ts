import { describe, expect, it } from "vitest";
import { emptySlice } from "@/stores/events/types";
import { applyLiveEvent } from "@/stores/events/reducer";
import { buildPrependedHistory, buildReplaySlice } from "@/stores/events/replay";
import {
  eventKeyOf,
  isFresherWorkflowPlan,
  resolveToolEndStatus,
  shouldClearStallOnToolOk,
} from "@/stores/events/parsers";
import type { WorkflowPlan } from "@/lib/types";

function samplePlan(revision: number, steps: WorkflowPlan["steps"], updatedAt = 100): WorkflowPlan {
  return {
    goal: "测试目标",
    revision,
    source: "explicit",
    steps,
    updatedAt,
  };
}

describe("events live vs replay parity", () => {
  it("reduces the same event stream identically in applyLiveEvent and buildReplaySlice", () => {
    const rawEvents = [
      { kind: "user_message", content: "分析 example.com API", ts: 1000, event_seq: 1 },
      {
        kind: "workflow_plan",
        ts: 1001,
        event_seq: 2,
        plan: {
          goal: "分析 API",
          revision: 1,
          source: "explicit",
          updated_at: 1001,
          steps: [
            { id: "s1", title: "抓包登录", status: "in_progress", depends_on: [] },
            { id: "s2", title: "编写脚本", status: "pending", depends_on: ["s1"] },
          ],
        },
      },
      {
        kind: "tool_plan",
        ts: 1002,
        event_seq: 3,
        step: 1,
        edges: [{ id: "tc_1", tool: "http_probe", wave: 0, depends_on: [], ordered_after: [], resources: ["net"] }],
      },
      { kind: "tool_start", ts: 1002, event_seq: 4, step: 1, call_id: "tc_1", tool: "http_probe", args: { url: "https://example.com" } },
      { kind: "tool_end", ts: 1003, event_seq: 5, step: 1, call_id: "tc_1", tool: "http_probe", ok: false, result_preview: "HTTP 403 Forbidden" },
      {
        kind: "workflow_stall",
        ts: 1004,
        event_seq: 6,
        scope: "tool",
        tool: "http_probe",
        tool_streak: 2,
        global_streak: 2,
        recent_kinds: ["http_403"],
        suggested_pivot: "切换浏览器抓包",
      },
      // Bookkeeping tool success must NOT clear stall
      { kind: "tool_start", ts: 1005, event_seq: 7, step: 2, call_id: "tc_plan", tool: "task_plan", args: {} },
      { kind: "tool_end", ts: 1005.1, event_seq: 8, step: 2, call_id: "tc_plan", tool: "task_plan", ok: true, result_preview: '{"ok":true}' },
      // Real execution tool success MUST clear stall
      { kind: "tool_start", ts: 1006, event_seq: 9, step: 3, call_id: "tc_2", tool: "browser_open", args: { url: "https://example.com" } },
      { kind: "tool_end", ts: 1007, event_seq: 10, step: 3, call_id: "tc_2", tool: "browser_open", ok: true, result_preview: '{"ok":true}' },
      {
        kind: "workflow_plan",
        ts: 1008,
        event_seq: 11,
        plan: {
          goal: "分析 API",
          revision: 2,
          source: "explicit",
          updated_at: 1008,
          steps: [
            { id: "s1", title: "抓包登录", status: "completed", depends_on: [] },
            { id: "s2", title: "编写脚本", status: "skipped", depends_on: ["s1"], note: "无需脚本" },
          ],
        },
      },
      {
        kind: "task_validation",
        ts: 1009,
        event_seq: 12,
        report: {
          ok: true,
          goal: "分析 API",
          passed: 1,
          total: 1,
          required_total: 1,
          required_failed: 0,
          checks: [{ name: "已抓包", passed: true, required: true, evidence: "browser_open ok", evidence_tool_call_id: "tc_2" }],
        },
      },
      { kind: "assistant_message", ts: 1010, event_seq: 13, content: "分析完成。" },
      { kind: "status_change", ts: 1011, event_seq: 14, status: "completed" },
    ];

    let live = emptySlice();
    for (const ev of rawEvents) {
      live = applyLiveEvent(live, ev).next;
    }

    const persistedMessages = [
      { role: "user", content: "分析 example.com API", ts: 1000 },
      {
        role: "assistant",
        content: "",
        step: 1,
        ts: 1002,
        tool_calls: [{ id: "tc_1", name: "http_probe", arguments: { url: "https://example.com" } }],
      },
      { role: "tool", tool_call_id: "tc_1", name: "http_probe", content: "HTTP 403 Forbidden" },
      {
        role: "assistant",
        content: "",
        step: 2,
        ts: 1005,
        tool_calls: [{ id: "tc_plan", name: "task_plan", arguments: {} }],
      },
      { role: "tool", tool_call_id: "tc_plan", name: "task_plan", content: '{"ok":true}' },
      {
        role: "assistant",
        content: "",
        step: 3,
        ts: 1006,
        tool_calls: [{ id: "tc_2", name: "browser_open", arguments: { url: "https://example.com" } }],
      },
      { role: "tool", tool_call_id: "tc_2", name: "browser_open", content: '{"ok":true}' },
      { role: "assistant", content: "分析完成。", step: 4, ts: 1010 },
    ];

    const replayed = buildReplaySlice({
      runId: "run_parity_1",
      events: rawEvents,
      messages: persistedMessages,
      status: "completed",
    });

    expect(live.status).toBe("completed");
    expect(replayed.status).toBe("completed");
    expect(live.lastEventSeq).toBe(14);
    expect(replayed.lastEventSeq).toBe(14);
    expect(live.workflowPlan).toEqual(replayed.workflowPlan);
    expect(live.workflowStall).toBeNull();
    expect(replayed.workflowStall).toBeNull();
    expect(live.validationReport).toEqual(replayed.validationReport);
    expect(live.toolPlans).toEqual(replayed.toolPlans);

    const liveTools = live.turns.flatMap((t) => t.tools);
    const replayTools = replayed.turns.flatMap((t) => t.tools);
    expect(liveTools.map((t) => [t.callId, t.status])).toEqual([
      ["tc_1", "fail"],
      ["tc_plan", "ok"],
      ["tc_2", "ok"],
    ]);
    expect(replayTools.map((t) => [t.callId, t.status])).toEqual(
      liveTools.map((t) => [t.callId, t.status]),
    );
  });

  it("keeps workflowStall active when only bookkeeping tools succeed", () => {
    const events = [
      {
        kind: "workflow_stall",
        ts: 2000,
        event_seq: 1,
        scope: "tool",
        tool: "http_probe",
        tool_streak: 3,
        global_streak: 3,
        suggested_pivot: "换路",
      },
      { kind: "tool_start", ts: 2001, event_seq: 2, call_id: "tp1", tool: "task_plan" },
      { kind: "tool_end", ts: 2001.5, event_seq: 3, call_id: "tp1", tool: "task_plan", ok: true },
      { kind: "tool_start", ts: 2002, event_seq: 4, call_id: "cp1", tool: "task_checkpoint" },
      { kind: "tool_end", ts: 2002.5, event_seq: 5, call_id: "cp1", tool: "task_checkpoint", ok: true },
    ];
    let live = emptySlice();
    for (const ev of events) live = applyLiveEvent(live, ev).next;
    const replayed = buildReplaySlice({ runId: "run_stall", events, status: "running" });

    expect(live.workflowStall?.tool).toBe("http_probe");
    expect(replayed.workflowStall?.tool).toBe("http_probe");
    const sampleStall = live.workflowStall;
    expect(shouldClearStallOnToolOk("task_plan", sampleStall)).toBe(false);
    expect(shouldClearStallOnToolOk("task_checkpoint", sampleStall)).toBe(false);
    expect(shouldClearStallOnToolOk("browser_open", sampleStall)).toBe(true);
  });

  it("resets stale validation/stall/toolPlans on new user_message identically", () => {
    const events = [
      { kind: "user_message", ts: 100, event_seq: 1, content: "第一轮" },
      {
        kind: "task_validation",
        ts: 101,
        event_seq: 2,
        report: {
          ok: false,
          goal: "旧验收",
          passed: 0,
          total: 1,
          checks: [{ name: "c1", passed: false, required: true }],
        },
      },
      { kind: "workflow_stall", ts: 102, event_seq: 3, scope: "global", global_streak: 3, suggested_pivot: "换路" },
      { kind: "status_change", ts: 103, event_seq: 4, status: "validation_failed" },
      { kind: "user_message", ts: 200, event_seq: 5, content: "第二轮继续" },
    ];

    let live = emptySlice();
    for (const ev of events) live = applyLiveEvent(live, ev).next;
    const replayed = buildReplaySlice({ runId: "run_reset", events, status: "running" });

    expect(live.validationReport).toBeNull();
    expect(replayed.validationReport).toBeNull();
    expect(live.workflowStall).toBeNull();
    expect(replayed.workflowStall).toBeNull();
    expect(live.stopReason).toBeNull();
    expect(replayed.stopReason).toBeNull();
  });

  it("handles user_steer queuing and user_steer_applied promotion cleanly", () => {
    let slice = emptySlice();
    slice = applyLiveEvent(slice, { kind: "user_message", ts: 10, event_seq: 1, content: "初始任务" }).next;
    slice = applyLiveEvent(slice, {
      kind: "user_steer",
      ts: 11,
      event_seq: 2,
      steer_id: "st_1",
      content: "先看登录接口",
      queued: true,
    }).next;
    expect(slice.pendingSteers).toHaveLength(1);
    expect(slice.pendingSteers[0].steerId).toBe("st_1");

    // Duplicate steer_id should be ignored
    slice = applyLiveEvent(slice, {
      kind: "user_steer",
      ts: 11.1,
      event_seq: 3,
      steer_id: "st_1",
      content: "先看登录接口",
      queued: true,
    }).next;
    expect(slice.pendingSteers).toHaveLength(1);

    slice = applyLiveEvent(slice, {
      kind: "steer_applied",
      ts: 12,
      event_seq: 4,
      steer_ids: ["st_1"],
      content: "先看登录接口",
    }).next;
    expect(slice.pendingSteers).toHaveLength(0);
    expect(slice.turns.some((t) => t.steered && t.steerId === "st_1")).toBe(true);
  });

  it("uses monotonic event_seq for deduplication keys and resolves truncated tool failures", () => {
    const k1 = eventKeyOf("r1", { kind: "tool_start", ts: 1000, event_seq: 5, call_id: "c1" });
    const k2 = eventKeyOf("r1", { kind: "tool_start", ts: 1000, event_seq: 6, call_id: "c1" });
    const k1Dup = eventKeyOf("r1", { kind: "tool_start", ts: 1000, event_seq: 5, call_id: "c1" });
    expect(k1).not.toBe(k2);
    expect(k1).toBe(k1Dup);

    expect(resolveToolEndStatus({ ok: false }, "truncated output...")).toBe("fail");
    expect(resolveToolEndStatus({ skipped: true }, "")).toBe("skipped");
    expect(resolveToolEndStatus({ ok: true }, '{"ok": true}')).toBe("ok");
  });

  it("enforces workflowPlan freshness and merges toolPlans when prepending older history", () => {
    const v1 = samplePlan(1, [{ id: "s1", title: "A", status: "in_progress", dependsOn: [], note: "", updatedAt: 100 }], 100);
    const v2 = samplePlan(2, [{ id: "s1", title: "A", status: "completed", dependsOn: [], note: "", updatedAt: 105 }], 105);
    expect(isFresherWorkflowPlan(v2, v1)).toBe(true);
    expect(isFresherWorkflowPlan(v1, v2)).toBe(false);

    const latest = buildReplaySlice({
      runId: "run_hist",
      status: "completed",
      rawHistoryWindow: {
        mode: "tail",
        msg_start: 2,
        msg_end: 4,
        total_messages: 4,
        round_start: 1,
        round_end: 2,
        total_rounds: 2,
        has_more: true,
        remaining_rounds: 1,
      },
      messages: [
        { role: "user", content: "第二轮", ts: 200 },
        { role: "assistant", content: "完成2", ts: 201 },
      ],
      events: [
        {
          kind: "tool_plan",
          ts: 200,
          event_seq: 10,
          step: 2,
          edges: [{ id: "new_c", tool: "http_probe", wave: 0, depends_on: [], ordered_after: [], resources: [] }],
        },
        { kind: "user_message", ts: 200, event_seq: 11, content: "第二轮" },
      ],
    });
    const merged = buildPrependedHistory({
      latest,
      rawHistoryWindow: {
        mode: "before",
        msg_start: 0,
        msg_end: 2,
        total_messages: 4,
        round_start: 0,
        round_end: 1,
        total_rounds: 2,
        has_more: false,
        remaining_rounds: 0,
      },
      messages: [
        { role: "user", content: "第一轮", ts: 100 },
        { role: "assistant", content: "完成1", ts: 101 },
      ],
      events: [
        {
          kind: "tool_plan",
          ts: 100,
          event_seq: 1,
          step: 1,
          edges: [{ id: "old_c", tool: "browser_open", wave: 0, depends_on: [], ordered_after: [], resources: [] }],
        },
        // Duplicate of newer batch must not appear twice
        {
          kind: "tool_plan",
          ts: 200,
          event_seq: 10,
          step: 2,
          edges: [{ id: "new_c", tool: "http_probe", wave: 0, depends_on: [], ordered_after: [], resources: [] }],
        },
        { kind: "user_message", ts: 100, event_seq: 2, content: "第一轮" },
      ],
    });
    expect(merged.toolPlans.map((b) => b.edges[0].id)).toEqual(["old_c", "new_c"]);
  });

  it("matches live and replay parity for failure_breaker, budget_exceeded endedAt, and empty steer_ids", () => {
    const events = [
      { kind: "user_message", ts: 100, event_seq: 1, content: "测试熔断与插话" },
      { kind: "user_steer", ts: 101, event_seq: 2, steer_id: "s1", content: "插话 1", queued: true },
      { kind: "steer_applied", ts: 102, event_seq: 3, content: "插话 1" },
      { kind: "failure_breaker", ts: 110, event_seq: 4 },
    ];
    let live = emptySlice();
    for (const ev of events) live = applyLiveEvent(live, ev).next;
    const replayed = buildReplaySlice({
      runId: "run_fb",
      events,
      messages: [{ role: "user", content: "测试熔断与插话", ts: 100 }],
      status: "error",
    });

    expect(live.pendingSteers).toHaveLength(0);
    expect(replayed.pendingSteers).toHaveLength(0);
    expect(live.status).toBe("error");
    expect(replayed.status).toBe("error");
    expect(live.stopReason?.code).toBe("runtime_error");
    expect(replayed.stopReason?.code).toBe("runtime_error");
    expect(live.endedAt).toBe(110);
    expect(replayed.endedAt).toBe(110);

    // Mid-run recovery after failure_breaker must reset endedAt and use final completion timestamp
    const recoveredEvents = [
      { kind: "user_message", ts: 100, event_seq: 1, content: "恢复执行" },
      { kind: "failure_breaker", ts: 110, event_seq: 2 },
      { kind: "thinking", ts: 115, event_seq: 3 },
      { kind: "assistant_message", ts: 149, event_seq: 4, content: "最终成功" },
      { kind: "status_change", ts: 150, event_seq: 5, status: "completed" },
    ];
    let liveRec = emptySlice();
    for (const ev of recoveredEvents) liveRec = applyLiveEvent(liveRec, ev).next;
    const replayRec = buildReplaySlice({
      runId: "run_fb_recover",
      events: recoveredEvents,
      messages: [
        { role: "user", content: "恢复执行", ts: 100 },
        { role: "assistant", content: "最终成功", ts: 149 },
      ],
      status: "completed",
    });
    expect(liveRec.endedAt).toBe(150);
    expect(replayRec.endedAt).toBe(150);
    expect(liveRec.planRounds[0]?.endedAt).toBe(150);
    expect(replayRec.planRounds[0]?.endedAt).toBe(150);
  });

  it("maintains live vs replay parity for context_compacted and savedCompaction", () => {
    const events = [
      { kind: "user_message", ts: 100, event_seq: 1, content: "长对话任务" },
      {
        kind: "context_compacted",
        ts: 120,
        event_seq: 2,
        summary: "【目标与约束】完成自动压缩验证。",
        covered_message_count: 14,
        compacted_turns: 4,
        pre_tokens: 96000,
        post_tokens: 18500,
        trigger: "auto",
        compaction_count: 1,
        used_llm: true,
        compacted_at: 120,
      },
      { kind: "assistant_message", ts: 130, event_seq: 3, content: "继续完成。" },
      { kind: "status_change", ts: 131, event_seq: 4, status: "completed" },
    ];

    let live = emptySlice();
    let sawAutoNotify = false;
    for (const ev of events) {
      const res = applyLiveEvent(live, ev);
      live = res.next;
      if (ev.kind === "context_compacted" && res.notify?.message) sawAutoNotify = true;
    }
    const replayed = buildReplaySlice({
      runId: "run_cmp_parity",
      events,
      messages: [
        { role: "user", content: "长对话任务", ts: 100 },
        { role: "assistant", content: "继续完成。", ts: 130 },
      ],
      status: "completed",
    });

    expect(sawAutoNotify).toBe(true);
    expect(live.compaction).toEqual(replayed.compaction);
    expect(live.compaction?.coveredMessages).toBe(14);
    expect(live.compaction?.preTokens).toBe(96000);
    expect(live.compaction?.postTokens).toBe(18500);
    expect(live.compaction?.trigger).toBe("auto");

    // Replaying with savedCompaction only (when old events were trimmed) still hydrates compaction
    const replayedSavedOnly = buildReplaySlice({
      runId: "run_cmp_saved",
      events: [{ kind: "status_change", ts: 200, event_seq: 50, status: "completed" }],
      savedCompaction: {
        summary: "【持久化摘要】保留关键结论",
        covered_message_count: 28,
        compacted_turns: 8,
        pre_tokens: 102000,
        post_tokens: 16000,
        trigger: "manual",
        compaction_count: 2,
        used_llm: true,
        compacted_at: 190,
      },
      status: "completed",
    });
    expect(replayedSavedOnly.compaction?.compactionCount).toBe(2);
    expect(replayedSavedOnly.compaction?.coveredMessages).toBe(28);
    expect(replayedSavedOnly.compaction?.trigger).toBe("manual");

    // Stale context_compacted event with lower compactionCount must NOT regress state or emit toast
    const staleRes = applyLiveEvent(replayedSavedOnly, {
      kind: "context_compacted",
      ts: 150,
      event_seq: 51,
      summary: "stale summary",
      covered_message_count: 28,
      compacted_turns: 8,
      pre_tokens: 90000,
      post_tokens: 18000,
      trigger: "auto",
      compaction_count: 1,
      used_llm: true,
      compacted_at: 150,
    });
    expect(staleRes.next.compaction?.compactionCount).toBe(2);
    expect(staleRes.next.compaction?.summary).toBe("【持久化摘要】保留关键结论");
    expect(staleRes.notify).toBeUndefined();
  });

  it("hydrates and deduplicates site_memory documents across live, replay, and prependHistory", () => {
    const events = [
      { kind: "user_message", content: "分析 chat.together.ai 注册流程", ts: 100, event_seq: 1 },
      {
        kind: "site_memory",
        ts: 101,
        event_seq: 2,
        sites: ["chat.together.ai"],
        documents: [
          { id: "doc_1", site: "chat.together.ai", title: "Clerk 表单与 Turnstile 经验", confidence: "high" },
          { id: "doc_2", site: "chat.together.ai", title: "邮箱验证码规律", confidence: "medium" },
        ],
      },
      {
        kind: "site_memory",
        ts: 105,
        event_seq: 3,
        sites: ["chat.together.ai"],
        documents: [
          { id: "doc_1", site: "chat.together.ai", title: "Clerk 表单与 Turnstile 经验", confidence: "high" },
          { id: "doc_3", site: "api.together.ai", title: "API Key 推理验证", confidence: "high" },
        ],
      },
      { kind: "assistant_message", ts: 110, event_seq: 4, content: "已结合历史经验完成。" },
      { kind: "status_change", ts: 111, event_seq: 5, status: "completed" },
    ];

    let live = emptySlice();
    for (const ev of events) {
      live = applyLiveEvent(live, ev).next;
    }
    const replayed = buildReplaySlice({
      runId: "run_site_mem",
      events,
      messages: [
        { role: "user", content: "分析 chat.together.ai 注册流程", ts: 100 },
        { role: "assistant", content: "已结合历史经验完成。", ts: 110 },
      ],
      rawHistoryWindow: {
        mode: "tail",
        msg_start: 2,
        msg_end: 4,
        total_messages: 4,
        round_start: 1,
        round_end: 2,
        total_rounds: 2,
        has_more: true,
        remaining_rounds: 1,
      },
      status: "completed",
    });

    expect(live.siteMemories.map((d) => d.id)).toEqual(["doc_1", "doc_2", "doc_3"]);
    expect(replayed.siteMemories).toEqual(live.siteMemories);

    const prepended = buildPrependedHistory({
      latest: replayed,
      events: [
        { kind: "user_message", content: "早先一轮", ts: 50, event_seq: 1 },
        {
          kind: "site_memory",
          ts: 51,
          event_seq: 2,
          documents: [
            { id: "doc_0", site: "stripe.com", title: "早期归档文档" },
            { id: "doc_1", site: "chat.together.ai", title: "Clerk 表单与 Turnstile 经验" },
          ],
        },
      ],
      messages: [
        { role: "user", content: "早先一轮", ts: 50 },
        { role: "assistant", content: "完成。", ts: 60 },
      ],
      rawHistoryWindow: {
        mode: "before",
        msg_start: 0,
        msg_end: 2,
        total_messages: 4,
        round_start: 0,
        round_end: 1,
        total_rounds: 2,
        has_more: false,
        remaining_rounds: 0,
      },
    });
    expect(prepended.siteMemories.map((d) => d.id)).toEqual(["doc_0", "doc_1", "doc_2", "doc_3"]);
  });

  it("displays referenced skill chips identically in live stream and history replay", () => {
    const events = [
      {
        kind: "user_message",
        content: "用技能检查配置",
        skill_id: "sk_demo_1",
        skill_name: "audit-skill",
        skill_version: 2,
        references: [
          { id: "sk_demo_1", kind: "skill", label: "audit-skill", site: "v2" },
          { id: "doc_1", kind: "document", label: "配置说明", site: "example.com" },
        ],
        ts: 100,
        event_seq: 1,
      },
      { kind: "assistant_message", content: "已完成检查。", ts: 110, event_seq: 2 },
    ];
    const messages = [
      {
        role: "user",
        content: "用技能检查配置",
        references: [
          { id: "sk_demo_1", kind: "skill", label: "audit-skill", site: "v2" },
          { id: "doc_1", kind: "document", label: "配置说明", site: "example.com" },
        ],
        ts: 100,
      },
      { role: "assistant", content: "已完成检查。", ts: 110 },
    ];

    let live = emptySlice();
    for (const ev of events) {
      live = applyLiveEvent(live, ev).next;
    }
    const replayed = buildReplaySlice({
      runId: "run_skill_ref",
      status: "completed",
      messages,
      events,
    });

    expect(live.turns[0].references).toEqual([
      { id: "sk_demo_1", kind: "skill", label: "audit-skill", site: "v2" },
      { id: "doc_1", kind: "document", label: "配置说明", site: "example.com" },
    ]);
    expect(replayed.turns[0].references).toEqual(live.turns[0].references);

    // Legacy events carrying only skill_id/skill_version (without references array) still surface a skill chip
    const legacy = buildReplaySlice({
      runId: "run_skill_legacy",
      status: "completed",
      messages: [{ role: "user", content: "旧版技能任务", ts: 200 }],
      events: [
        { kind: "user_message", content: "旧版技能任务", skill_id: "sk_legacy", skill_version: 1, ts: 200, event_seq: 1 },
      ],
    });
    expect(legacy.turns[0].references).toEqual([
      { id: "sk_legacy", kind: "skill", label: "sk_legacy", site: "v1" },
    ]);
  });

  it("propagates context_breakdown identically in live usage events and history replay", () => {
    const bd = {
      system_tokens: 1800,
      skills_tokens: 950,
      history_tokens: 1400,
      tools_tokens: 2300,
      total_tokens: 6450,
    };
    const live = applyLiveEvent(emptySlice(), {
      kind: "usage",
      ts: 100,
      event_seq: 1,
      last_turn_prompt_tokens: 6450,
      context_window: 128000,
      context_window_estimated: false,
      totals: {
        prompt_tokens: 6450,
        completion_tokens: 320,
        cached_tokens: 1200,
        calls: 1,
        last_turn_prompt_tokens: 6450,
        context_window: 128000,
        context_window_estimated: false,
        context_breakdown: bd,
      },
    }).next;
    expect(live.usage.context_breakdown).toEqual(bd);

    const replayed = buildReplaySlice({
      runId: "run_ctx_bd",
      status: "completed",
      usage: {
        prompt_tokens: 6450,
        completion_tokens: 320,
        cached_tokens: 1200,
        calls: 1,
        last_turn_prompt_tokens: 6450,
        context_window: 128000,
        context_window_estimated: false,
        context_breakdown: bd,
      },
      messages: [],
      events: [],
    });
    expect(replayed.usage.context_breakdown).toEqual(bd);
  });
});
