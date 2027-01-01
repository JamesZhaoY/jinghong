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
import { extractEngineFromToolCall, inferBrowsersFromTools } from "@/chat/MiniBrowserCard";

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

    // In v2.0 desktop mode (> 1180px), toggleInspectorAdaptive upgrades an open Stage into
    // dual dock without dropping the live browser session, binding Inspector to the same run.
    useUi.getState().toggleInspectorAdaptive();
    expect(useUi.getState().stageOpen).toBe(true);
    expect(useUi.getState().stageDockMode).toBe("dual");
    expect(useUi.getState().inspectorRunId).toBe("run_dismiss_test");

    // Explicit Stage close clears stageRunId/stageBrowserId cleanly
    useUi.getState().setStageOpen(false, { dismiss: false });
    expect(useUi.getState().stageOpen).toBe(false);
    expect(useUi.getState().stageRunId).toBe("");
    expect(useUi.getState().stageBrowserId).toBe("");
  });

  it("tracks browser engine across browser_frame events and setBrowserPreview updates", () => {
    const s1 = applyLiveEvent(
      emptySlice(),
      {
        kind: "browser_frame",
        browser_id: "b1",
        url: "https://pixelscan.net/fingerprint-check",
        title: "Pixelscan",
        action: "启动浏览器",
        engine: "chrome",
        seq: 1,
        has_image: true,
        active: true,
        ts: 100,
      },
      { now: 100 },
    ).next;
    expect(s1.browserPreviews?.b1?.engine).toBe("chrome");

    // Subsequent frame without explicit engine preserves active engine
    const s2 = applyLiveEvent(
      s1,
      {
        kind: "browser_frame",
        browser_id: "b1",
        url: "https://pixelscan.net/fingerprint-check",
        action: "刷新",
        seq: 2,
        has_image: true,
        active: true,
        ts: 101,
      },
      { now: 101 },
    ).next;
    expect(s2.browserPreviews?.b1?.engine).toBe("chrome");

    // Whitespace-only or unknown engine must NOT clobber tracked active engine
    const s2b = applyLiveEvent(
      s2,
      {
        kind: "browser_frame",
        browser_id: "b1",
        url: "https://pixelscan.net/fingerprint-check",
        action: "刷新",
        engine: "   ",
        seq: 3,
        has_image: true,
        active: true,
        ts: 102,
      },
      { now: 102 },
    ).next;
    expect(s2b.browserPreviews?.b1?.engine).toBe("chrome");

    // Inactive frame drops engine
    const sClosed = applyLiveEvent(
      s2b,
      {
        kind: "browser_frame",
        browser_id: "b1",
        seq: 4,
        has_image: false,
        active: false,
        ts: 103,
      },
      { now: 103 },
    ).next;
    expect(sClosed.browserPreviews?.b1?.engine).toBeUndefined();

    // setBrowserPreview must not drop engine-only transitions
    useEvents.setState({ byRun: { r_eng: s2 } });
    useEvents.getState().setBrowserPreview("r_eng", {
      browserId: "b1",
      url: "https://pixelscan.net/fingerprint-check",
      title: "Pixelscan",
      action: "刷新",
      engine: "firefox",
      ts: 101,
      seq: 2,
      hasImage: true,
      active: true,
    });
    expect(useEvents.getState().byRun.r_eng?.browserPreviews?.b1?.engine).toBe("firefox");
  });

  it("extractEngineFromToolCall and inferBrowsersFromTools isolate open sessions and reset on close/reset", () => {
    // Non-open tool with nested `"engine": "chrome"` in truncated output must be ignored
    expect(
      extractEngineFromToolCall(
        {
          callId: "c_snap",
          name: "browser_snapshot",
          status: "ok",
          args: { browser_id: "b1" },
          result: '{"text_preview":"page mentions \\"engine\\": \\"chrome\\" truncated',
        },
        { browser_id: "b1" },
      ),
    ).toBe("");

    // Top-level `"engine"` in truncated browser_open_session JSON is recognized
    expect(
      extractEngineFromToolCall(
        {
          callId: "c_open",
          name: "browser_open_session",
          status: "ok",
          args: { browser_id: "b1" },
          result: '{"engine": "chrome", "session_id": "r1::b1", "truncated...',
        },
        { browser_id: "b1" },
      ),
    ).toBe("chrome");

    // Close -> reopen without explicit engine must NOT resurrect stale engine from closed session
    const inferredAfterReopen = inferBrowsersFromTools([
      {
        callId: "c1",
        name: "browser_open_session",
        status: "ok",
        args: { browser_id: "b1", browser_engine: "chrome" },
        result: '{"engine":"chrome"}',
        startedAt: 10,
      },
      {
        callId: "c2",
        name: "browser_close_session",
        status: "ok",
        args: { browser_id: "b1" },
        startedAt: 20,
      },
      {
        callId: "c3",
        name: "browser_open_session",
        status: "running",
        args: { browser_id: "b1" },
        startedAt: 30,
      },
    ]);
    expect(inferredAfterReopen.get("b1")?.active).toBe(true);
    expect(inferredAfterReopen.get("b1")?.engine).toBe("");

    // reset: true without explicit engine must NOT inherit prior engine
    const inferredAfterReset = inferBrowsersFromTools([
      {
        callId: "c1",
        name: "browser_open_session",
        status: "ok",
        args: { browser_id: "b1", browser_engine: "chrome" },
        result: '{"engine":"chrome"}',
        startedAt: 10,
      },
      {
        callId: "c2",
        name: "browser_open_session",
        status: "running",
        args: { browser_id: "b1", reset: true },
        startedAt: 20,
      },
    ]);
    expect(inferredAfterReset.get("b1")?.engine).toBe("");
  });
});
