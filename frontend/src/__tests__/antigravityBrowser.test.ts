import { describe, expect, it } from "vitest";
import { viewerUrl } from "@/lib/novnc";
import { inferHitlKind } from "@/lib/hitl";
import { describeTool, summarizeResult, toolMeta } from "@/chat/toolMeta";
import { applyLiveEvent } from "@/stores/events/reducer";
import { buildReplaySlice } from "@/stores/events/replay";
import { eventKeyOf } from "@/stores/events/parsers";
import { emptySlice, type RunSlice } from "@/stores/events/types";
import { useEvents } from "@/stores/events";
import { useUi } from "@/stores/ui";
import { resolveStagePendingGate, selectPendingGateTurn } from "@/stage/StageDrawer";

describe("Antigravity built-in browser frontend contracts & review regressions", () => {
  it("encodes embedded and view_only query flags in viewerUrl()", () => {
    const basic = viewerUrl("run_1::default", { quality: "balanced", scale: "fit" });
    expect(basic).toBe("/novnc/viewer.html?session_id=run_1%3A%3Adefault&quality=balanced&scale=fit");

    const embedded = viewerUrl("run_1::default", {
      quality: "hd",
      scale: "fit",
      embedded: true,
      viewOnly: true,
    });
    const params = new URLSearchParams(embedded.split("?")[1]);
    expect(params.get("session_id")).toBe("run_1::default");
    expect(params.get("quality")).toBe("hd");
    expect(params.get("scale")).toBe("fit");
    expect(params.get("embedded")).toBe("1");
    expect(params.get("view_only")).toBe("1");
  });

  it("keeps selectPendingGateTurn referentially stable under Zustand v5 Object.is checks (P0-1)", () => {
    let slice: RunSlice = { ...emptySlice(), status: "running" };
    slice = applyLiveEvent(slice, {
      kind: "waiting_for_human",
      hitl_kind: "browser",
      manual_takeover: true,
      reason: "操作员已接管内置浏览器",
      ts: 100,
    }).next;
    const byRun = { run_p0: slice };

    const first = selectPendingGateTurn(byRun, "run_p0");
    const second = selectPendingGateTurn(byRun, "run_p0");
    expect(first).toBeDefined();
    expect(Object.is(first, second)).toBe(true);

    const gate = resolveStagePendingGate(first, true);
    expect(gate).toEqual({ kind: "takeover", reason: "操作员已接管内置浏览器" });
  });

  it("classifies confirm/choice/otp/input HITL gates as structured_hitl and only browser/takeover as takeover (P1-3)", () => {
    expect(inferHitlKind({ reason: "请确认是否继续扣款？", note: "", at: 1 }, true)).toBe("confirm");

    let confirmSlice: RunSlice = { ...emptySlice(), status: "running" };
    confirmSlice = applyLiveEvent(confirmSlice, {
      kind: "waiting_for_human",
      hitl_kind: "confirm",
      reason: "请确认是否提交订单",
      ts: 200,
    }).next;
    const confirmTurn = selectPendingGateTurn({ r1: confirmSlice }, "r1");
    expect(resolveStagePendingGate(confirmTurn, true)?.kind).toBe("structured_hitl");

    let refSlice: RunSlice = { ...emptySlice(), status: "running" };
    refSlice = applyLiveEvent(refSlice, {
      kind: "reference_requested",
      request_id: "req_1",
      label: "高风险动作审批",
      detail: { risk_note: "即将提交支付" },
      ts: 201,
    }).next;
    const refTurn = selectPendingGateTurn({ r2: refSlice }, "r2");
    expect(resolveStagePendingGate(refTurn, true)).toEqual({
      kind: "reference",
      reason: "即将提交支付",
    });
  });

  it("tracks browser_action live HUD, takeoverPending, tool_end safety net, and browser_closed cleanup", () => {
    let slice: RunSlice = { ...emptySlice(), status: "running" };
    slice = applyLiveEvent(slice, {
      kind: "browser_action",
      browser_id: "default",
      action: "click",
      label: "正在点击提交按钮",
      active: true,
      url: "https://example.com/login",
      ts: 100,
    }).next;
    expect(slice.browserActions?.default).toMatchObject({
      browserId: "default",
      action: "click",
      label: "正在点击提交按钮",
      active: true,
      url: "https://example.com/login",
    });

    // tool_end clears active action if an active=false pulse was dropped under backpressure
    const afterToolEnd = applyLiveEvent(slice, {
      kind: "tool_end",
      tool_call_id: "tc_1",
      tool: "browser_click",
      browser_id: "default",
      result_preview: '{"ok":true}',
      ts: 100.5,
    }).next;
    expect(afterToolEnd.browserActions?.default?.active).toBe(false);

    // takeover_requested sets takeoverPending=true until status leaves running
    const pendingSlice = applyLiveEvent(slice, {
      kind: "browser_action",
      browser_id: "default",
      action: "takeover_requested",
      label: "正在移交浏览器控制权…",
      active: true,
      ts: 100.8,
    }).next;
    expect(pendingSlice.takeoverPending).toBe(true);

    const paused = applyLiveEvent(pendingSlice, {
      kind: "waiting_for_human",
      hitl_kind: "browser",
      manual_takeover: true,
      reason: "请完成验证",
      ts: 101,
    }).next;
    expect(paused.status).toBe("waiting_for_human");
    expect(paused.takeoverPending).toBe(false);
    expect(paused.browserActions?.default?.active).toBe(false);

    const closed = applyLiveEvent(slice, {
      kind: "browser_closed",
      browser_id: "default",
      ts: 102,
    }).next;
    expect(closed.browserActions?.default).toBeUndefined();
  });

  it("keeps replay() parity: skips synthetic [人工接管完成] bubbles and sanitizes stale browserActions (P1-5 / P1-6)", () => {
    const prev: RunSlice = {
      ...emptySlice(),
      status: "running",
      takingOver: true,
      takeoverPending: true,
      browserActions: {
        default: {
          browserId: "default",
          action: "click",
          label: "正在点击旧元素",
          active: true,
          ts: 50,
        },
      },
    };
    const replayed = buildReplaySlice({
      runId: "run_rep",
      status: "completed",
      prevSlice: prev,
      events: [
        { kind: "user_message", content: "登录站点", ts: 10 },
        { kind: "browser_action", browser_id: "default", action: "click", label: "正在点击", active: true, ts: 20 },
      ],
      messages: [
        { role: "user", content: "登录站点", ts: 10 },
        { role: "user", content: "[人工接管完成] 请先获取最新快照再继续。", ts: 30 },
        { role: "assistant", content: "已完成登录。", ts: 40 },
      ],
    });
    expect(replayed.turns.filter((t) => t.role === "user").map((t) => t.text)).toEqual(["登录站点"]);
    expect(replayed.takingOver).toBe(false);
    expect(replayed.takeoverPending).toBe(false);
    expect(replayed.browserActions?.default?.active).toBe(false);
  });

  it("distinguishes non-seq browser_action start/end keys and prunes actions when setBrowserPreview marks inactive", () => {
    const startKey = eventKeyOf("r1", {
      kind: "browser_action",
      browser_id: "default",
      action: "click",
      active: true,
      ts: 100,
    });
    const endKey = eventKeyOf("r1", {
      kind: "browser_action",
      browser_id: "default",
      action: "click",
      active: false,
      ts: 100,
    });
    expect(startKey).not.toBe(endKey);

    useEvents.setState({
      byRun: {
        r_prune: {
          ...emptySlice(),
          browserActions: {
            default: { browserId: "default", action: "click", label: "点击", active: true, ts: 10 },
          },
        },
      },
    });
    useEvents.getState().setBrowserPreview("r_prune", {
      browserId: "default",
      url: "",
      title: "",
      action: "",
      ts: 11,
      seq: 2,
      hasImage: false,
      active: false,
    });
    expect(useEvents.getState().byRun.r_prune?.browserActions?.default).toBeUndefined();
  });

  it("formats browser_act_batch metadata, description, and singular/plural execution summary", () => {
    const meta = toolMeta("browser_act_batch");
    expect(meta.glyph).toBe("⚡");
    expect(meta.label.length).toBeGreaterThan(0);

    const desc = describeTool("browser_act_batch", {
      browser_id: "case2",
      steps: [
        { action: "type", target: "#email", text: "a@b.com" },
        { action: "click", target: "button[type=submit]" },
      ],
    });
    expect(desc).toContain("[case2]");
    expect(desc).toContain("2");

    const oneStep = summarizeResult(
      "browser_act_batch",
      JSON.stringify({ ok: true, executed_steps: 1, total_steps: 1 }),
      "call_batch_one",
    );
    expect(oneStep.ok).toBe(true);
    expect(oneStep.text).toContain("1/1");

    const twoSteps = summarizeResult(
      "browser_act_batch",
      JSON.stringify({ ok: true, executed_steps: 2, total_steps: 2 }),
      "call_batch_two",
    );
    expect(twoSteps.ok).toBe(true);
    expect(twoSteps.text).toContain("2/2");
  });

  it("handles setStageOpen dismiss flag, view preservation, and toggleInspectorAdaptive cleanup (P2-3)", () => {
    useUi.setState({
      view: "docs",
      activeRunId: "run_dismiss_test",
      stageOpen: false,
      stageRunId: "",
      stageBrowserId: "",
      dismissedStageByRun: {},
    });

    // Closing an already-closed stage should not hijack view or mark dismissed
    useUi.getState().setStageOpen(false);
    expect(useUi.getState().view).toBe("docs");
    expect(useUi.getState().dismissedStageByRun["run_dismiss_test"]).toBeUndefined();

    // Explicit open -> close with dismiss:false keeps run un-dismissed
    useUi.getState().openStage("default", "run_dismiss_test");
    expect(useUi.getState().stageOpen).toBe(true);
    useUi.getState().setStageOpen(false, { dismiss: false });
    expect(useUi.getState().stageOpen).toBe(false);
    expect(useUi.getState().dismissedStageByRun["run_dismiss_test"]).toBeUndefined();

    // Explicit user close marks dismissed, explicit openStage clears it
    useUi.getState().openStage("default", "run_dismiss_test");
    useUi.getState().setStageOpen(false);
    expect(useUi.getState().dismissedStageByRun["run_dismiss_test"]).toBe(true);

    useUi.getState().openStage("case2", "run_dismiss_test");
    expect(useUi.getState().dismissedStageByRun["run_dismiss_test"]).toBeUndefined();
    useUi.getState().setStageBrowserId("case3");
    expect(useUi.getState().stageBrowserId).toBe("case3");

    // toggleInspectorAdaptive clears stale stageRunId/stageBrowserId
    useUi.getState().toggleInspectorAdaptive();
    expect(useUi.getState().stageOpen).toBe(false);
    expect(useUi.getState().stageRunId).toBe("");
    expect(useUi.getState().stageBrowserId).toBe("");
  });
});
