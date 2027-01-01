import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { computeAppLayout } from "@/App";
import { useUi } from "@/stores/ui";
import { useToast } from "@/stores/toast";
import { useReviewDrafts } from "@/stores/reviewDrafts";
import { useReviewUndoQueue } from "@/stores/reviewUndoQueue";
import { shouldIgnoreReviewHotkey } from "@/review/ReviewView";
import * as api from "@/lib/api";

describe("v2.0 Phase 2: Dual Dock layout breakpoints, state machine, and Review Undo Queue", () => {
  const store = new Map<string, string>();
  const origWindow = globalThis.window;

  function mockViewport(width: number) {
    (globalThis as Record<string, unknown>).window = {
      innerWidth: width,
      localStorage: {
        getItem: (k: string) => store.get(k) ?? null,
        setItem: (k: string, v: string) => void store.set(k, String(v)),
        removeItem: (k: string) => void store.delete(k),
        clear: () => store.clear(),
      },
      matchMedia: (query: string) => ({
        matches:
          (query.includes("max-width: 1180px") && width <= 1180) ||
          (query.includes("max-width: 980px") && width <= 980) ||
          (query.includes("min-width: 1440px") && width >= 1440),
        addEventListener: () => {},
        removeEventListener: () => {},
      }),
      addEventListener: () => {},
      removeEventListener: () => {},
      dispatchEvent: () => true,
    };
  }

  beforeEach(() => {
    vi.useFakeTimers();
    store.clear();
    mockViewport(1440);
    useReviewUndoQueue.getState().resetForTest();
    useReviewDrafts.getState().reset();
    useToast.getState().clear();
    useUi.setState({
      view: "chat",
      activeRunId: "run_a",
      railOpen: true,
      sidebarOpen: true,
      sidebarWidth: 256,
      inspectorOpen: false,
      inspectorRunId: "",
      stageOpen: false,
      stageDockMode: "browser",
      stageRunId: "",
      stageBrowserId: "",
      stageWidthRatio: 0.56,
    });
  });

  afterEach(() => {
    vi.restoreAllMocks();
    vi.useRealTimers();
    useReviewUndoQueue.getState().resetForTest();
    useReviewDrafts.getState().reset();
    (globalThis as Record<string, unknown>).window = origWindow;
  });

  it("handles 1180, 1181, 1439, and 1440px breakpoints with dynamic maxStagePx", () => {
    const base = {
      view: "chat" as const,
      standalone: false,
      railOpen: true,
      sidebarOpen: true,
      sidebarWidth: 256,
      inspectorOpen: true,
      stageOpen: true,
      stageDockMode: "dual" as const,
      stageWidthRatio: 0.56,
    };

    const at1180 = computeAppLayout({ ...base, width: 1180 });
    expect(at1180.compact).toBe(true);
    expect(at1180.showDualDock).toBe(false);
    expect(at1180.showSidebar).toBe(false);

    const at1181 = computeAppLayout({ ...base, width: 1181 });
    expect(at1181.compact).toBe(false);
    expect(at1181.showDualDock).toBe(true);
    expect(at1181.showSidebar).toBe(false);
    expect(at1181.maxStagePx).toBe(1181 - 54 - 400);

    const at1439 = computeAppLayout({ ...base, width: 1439 });
    expect(at1439.wide).toBe(false);
    expect(at1439.showDualDock).toBe(true);
    expect(at1439.showSidebar).toBe(false);

    const at1440 = computeAppLayout({ ...base, width: 1440 });
    expect(at1440.wide).toBe(true);
    expect(at1440.showDualDock).toBe(true);
    expect(at1440.showSidebar).toBe(true);
    expect(at1440.maxStagePx).toBe(1440 - 54 - 256 - 400);

    const at1440HiddenRail = computeAppLayout({ ...base, width: 1440, railOpen: false });
    expect(at1440HiddenRail.railPx).toBe(0);
    expect(at1440HiddenRail.maxStagePx).toBe(1440 - 256 - 400);
  });

  it("keeps StageDrawer open and binds both panes to the same run on inspector/evidence/tool jumps", () => {
    useUi.getState().openStage("default", "run_a");
    expect(useUi.getState().stageOpen).toBe(true);

    // Clicking inspector while Stage is open upgrades to dual mode instead of closing Stage
    useUi.getState().toggleInspectorAdaptive();
    expect(useUi.getState().stageOpen).toBe(true);
    expect(useUi.getState().stageDockMode).toBe("dual");
    expect(useUi.getState().inspectorRunId).toBe("run_a");

    // Jumping to evidence or tool keeps stageOpen=true and syncs runId on both
    useUi.getState().openEvidence("run_b", "ev_02");
    expect(useUi.getState().stageOpen).toBe(true);
    expect(useUi.getState().stageDockMode).toBe("dual");
    expect(useUi.getState().stageRunId).toBe("run_b");
    expect(useUi.getState().inspectorRunId).toBe("run_b");

    useUi.getState().focusToolCall("run_c", "call_99");
    expect(useUi.getState().stageOpen).toBe(true);
    expect(useUi.getState().stageRunId).toBe("run_c");
    expect(useUi.getState().inspectorRunId).toBe("run_c");

    // Toggling inspector again collapses only inspector back to browser mode (Stage stays open!)
    useUi.getState().toggleInspectorAdaptive();
    expect(useUi.getState().stageOpen).toBe(true);
    expect(useUi.getState().stageDockMode).toBe("browser");
  });

  it("supports 5s app-level undo that survives view switching, freezes payload, requires reject note, and reconciles on 409", async () => {
    const postSpy = vi.spyOn(api, "post").mockResolvedValue({ ok: true });

    // Reject without reason must be blocked before entering undo queue
    expect(
      useReviewUndoQueue.getState().enqueue({
        proposalId: "p_bad",
        action: "reject",
        expectedHash: "h1",
        note: "   ",
        kind: "document",
        title: "doc",
      }),
    ).toBe(false);

    // Enqueue approve, switch view to chat, and cancel within 5s -> NEVER hits API
    expect(
      useReviewUndoQueue.getState().enqueue({
        proposalId: "p_1",
        action: "approve",
        expectedHash: "hash_frozen_1",
        note: "ok",
        kind: "source_code",
        runId: "run_a",
        title: "signer.py",
      }),
    ).toBe(true);
    expect(useReviewUndoQueue.getState().pending["p_1"]).toBeTruthy();

    useUi.getState().setView("chat");
    vi.advanceTimersByTime(2000);
    expect(useReviewUndoQueue.getState().pending["p_1"]).toBeTruthy();
    expect(postSpy).not.toHaveBeenCalled();

    expect(useReviewUndoQueue.getState().cancel("p_1")).toBe(true);
    vi.advanceTimersByTime(5000);
    expect(postSpy).not.toHaveBeenCalled();

    // Enqueue approve and let 5s elapse -> commits exact frozen hash & note
    useReviewUndoQueue.getState().enqueue({
      proposalId: "p_2",
      action: "approve",
      expectedHash: "hash_frozen_2",
      note: "verified",
      kind: "credential",
      runId: "run_a",
      title: "target-app.io",
    });
    await vi.advanceTimersByTimeAsync(5000);
    expect(postSpy).toHaveBeenCalledWith("/api/proposals/p_2/approve", {
      expected_hash: "hash_frozen_2",
      note: "verified",
    });
    expect(useReviewUndoQueue.getState().pending["p_2"]).toBeUndefined();
    expect(useReviewUndoQueue.getState().inflight["p_2"]).toBeUndefined();

    // 409 conflict removes from inflight and notifies reconcile instead of resurrecting stale state
    postSpy.mockRejectedValueOnce(new api.ApiError(409, "已被其他窗口处理"));
    useReviewUndoQueue.getState().enqueue({
      proposalId: "p_3",
      action: "reject",
      expectedHash: "hash_3",
      note: "duplicate",
      kind: "document",
      title: "old doc",
    });
    await vi.advanceTimersByTimeAsync(5000);
    expect(useReviewUndoQueue.getState().pending["p_3"]).toBeUndefined();
    expect(useReviewUndoQueue.getState().inflight["p_3"]).toBeUndefined();
    expect(useToast.getState().error).toBe(true);
  });

  it("P1-01/P1-02/P2-06: moves pending->inflight atomically on slow network, keeps concurrent undo entries independent, and guards repeat hotkeys", async () => {
    let resolveSlow!: (val: unknown) => void;
    const slowPromise = new Promise((res) => {
      resolveSlow = res;
    });
    const postSpy = vi.spyOn(api, "post").mockImplementationOnce(() => slowPromise as Promise<never>);

    const reconcileEvents: Array<Record<string, unknown>> = [];
    const origDispatch = (globalThis.window as unknown as { dispatchEvent?: (e: Event) => boolean }).dispatchEvent;
    (globalThis.window as unknown as { dispatchEvent: (e: Event) => boolean }).dispatchEvent = (ev: Event) => {
      if (ev.type === "jh:proposals-reconcile") {
        reconcileEvents.push(((ev as CustomEvent).detail ?? {}) as Record<string, unknown>);
      }
      return origDispatch ? origDispatch.call(globalThis.window, ev) : true;
    };

    // P1-01: Slow network commit race — once timer fires, item leaves pending -> inflight and cancel() MUST return false.
    useReviewUndoQueue.getState().enqueue({
      proposalId: "p_slow",
      action: "approve",
      expectedHash: "h_slow",
      note: "",
      kind: "credential",
      title: "slow.site",
    });
    vi.advanceTimersByTime(5000);
    expect(postSpy).toHaveBeenCalledTimes(1);
    expect(useReviewUndoQueue.getState().pending["p_slow"]).toBeUndefined();
    expect(useReviewUndoQueue.getState().inflight["p_slow"]).toBeTruthy();
    expect(useReviewUndoQueue.getState().cancel("p_slow")).toBe(false);

    resolveSlow({ ok: true });
    await Promise.resolve();
    await Promise.resolve();
    expect(useReviewUndoQueue.getState().inflight["p_slow"]).toBeUndefined();
    expect(reconcileEvents.some((e) => e.proposalId === "p_slow" && e.committed === true)).toBe(true);

    // P1-02: Concurrent approvals A then B — cancelling B preserves A's independent undo entry.
    postSpy.mockResolvedValue({ ok: true });
    useReviewUndoQueue.getState().enqueue({
      proposalId: "p_a",
      action: "approve",
      expectedHash: "h_a",
      note: "",
      kind: "document",
      title: "Doc A",
    });
    vi.advanceTimersByTime(1000);
    useReviewUndoQueue.getState().enqueue({
      proposalId: "p_b",
      action: "reject",
      expectedHash: "h_b",
      note: "bad draft",
      kind: "document",
      title: "Doc B",
    });
    expect(Object.keys(useReviewUndoQueue.getState().pending).sort()).toEqual(["p_a", "p_b"]);
    expect(useReviewUndoQueue.getState().cancel("p_b")).toBe(true);
    // P2-06: Undone reject emits undone=true (not committed=true) so unsaved edit drafts stay intact.
    expect(
      reconcileEvents.some((e) => e.proposalId === "p_b" && e.undone === true && e.note === "bad draft"),
    ).toBe(true);
    expect(useReviewUndoQueue.getState().pending["p_a"]).toBeTruthy();
    expect(useReviewUndoQueue.getState().cancel("p_a")).toBe(true);
    await vi.advanceTimersByTimeAsync(6000);
    expect(postSpy).toHaveBeenCalledTimes(1);

    // P1-02: Keyboard guard rejects repeat A/R, defaultPrevented, paletteOpen, askingSecret, and open modal dialogs.
    const baseFlags = {
      paletteOpen: false,
      askingSecret: false,
      batchApproveOpen: false,
      batchRejectOpen: false,
      previewModalOpen: false,
      busy: false,
      batchBusy: false,
      editing: false,
      hasOpenModalDialog: false,
    };
    const baseEv = {
      key: "a",
      repeat: false,
      defaultPrevented: false,
      isComposing: false,
      metaKey: false,
      ctrlKey: false,
      altKey: false,
    };
    expect(shouldIgnoreReviewHotkey(baseEv, baseFlags, null)).toBe(false);
    expect(shouldIgnoreReviewHotkey({ ...baseEv, repeat: true }, baseFlags, null)).toBe(true);
    expect(shouldIgnoreReviewHotkey({ ...baseEv, key: "r", repeat: true }, baseFlags, null)).toBe(true);
    expect(shouldIgnoreReviewHotkey({ ...baseEv, defaultPrevented: true }, baseFlags, null)).toBe(true);
    expect(shouldIgnoreReviewHotkey(baseEv, { ...baseFlags, paletteOpen: true }, null)).toBe(true);
    expect(shouldIgnoreReviewHotkey(baseEv, { ...baseFlags, askingSecret: true }, null)).toBe(true);
    expect(shouldIgnoreReviewHotkey(baseEv, { ...baseFlags, hasOpenModalDialog: true }, null)).toBe(true);
  });

  it("P2-04 & F2: toggleStageDualMode toggles dual <-> browser preserving run binding, and medium-screen ⌘B toggles overlay sidebar", () => {
    // P2-04: Starting in dual mode bound to run_a + browser b2, toggling exits dual without losing binding
    useUi.getState().openStage("b2", "run_a");
    useUi.getState().setStageDockMode("dual");
    expect(useUi.getState().stageOpen).toBe(true);
    expect(useUi.getState().stageDockMode).toBe("dual");
    expect(useUi.getState().stageRunId).toBe("run_a");
    expect(useUi.getState().stageBrowserId).toBe("b2");

    useUi.getState().toggleStageDualMode();
    expect(useUi.getState().stageOpen).toBe(true);
    expect(useUi.getState().stageDockMode).toBe("browser");
    expect(useUi.getState().inspectorOpen).toBe(false);
    expect(useUi.getState().stageRunId).toBe("run_a");
    expect(useUi.getState().stageBrowserId).toBe("b2");

    // Calling again re-enters dual mode and binds inspector to run_a
    useUi.getState().toggleStageDualMode();
    expect(useUi.getState().stageOpen).toBe(true);
    expect(useUi.getState().stageDockMode).toBe("dual");
    expect(useUi.getState().inspectorOpen).toBe(true);
    expect(useUi.getState().inspectorRunId).toBe("run_a");

    // Calling toggleInspectorAdaptive from another view enters chat with inspector open
    useUi.getState().setView("settings");
    useUi.getState().toggleInspectorAdaptive();
    expect(useUi.getState().view).toBe("chat");
    expect(useUi.getState().inspectorOpen).toBe(true);

    // F2: Medium desktop (1280px) with Stage open uses temporary overlay sidebar (mobileSidebarOpen)
    mockViewport(1280);
    useUi.setState({
      view: "chat",
      sidebarOpen: true,
      mobileSidebarOpen: false,
      stageOpen: true,
      stageDockMode: "browser",
    });
    useUi.getState().toggleSidebarAdaptive();
    expect(useUi.getState().mobileSidebarOpen).toBe(true);
    expect(useUi.getState().sidebarOpen).toBe(true);
    expect(useUi.getState().stageOpen).toBe(true);
    useUi.getState().toggleSidebarAdaptive();
    expect(useUi.getState().mobileSidebarOpen).toBe(false);

    // Medium desktop (1280px) with Stage closed toggles inline sidebarOpen
    useUi.setState({ stageOpen: false, sidebarOpen: true, mobileSidebarOpen: false });
    useUi.getState().toggleSidebarAdaptive();
    expect(useUi.getState().sidebarOpen).toBe(false);
    expect(useUi.getState().mobileSidebarOpen).toBe(false);

    // Wide desktop (1440px) with Stage open still toggles inline sidebarOpen
    mockViewport(1440);
    useUi.setState({ stageOpen: true, sidebarOpen: true, mobileSidebarOpen: false });
    useUi.getState().toggleSidebarAdaptive();
    expect(useUi.getState().sidebarOpen).toBe(false);
    expect(useUi.getState().mobileSidebarOpen).toBe(false);
  });

  it("P2-03: preserves per-proposal edit drafts and reject notes in memory across view switches and Undo, clearing on commit", async () => {
    const postSpy = vi.spyOn(api, "post").mockResolvedValue({ ok: true });
    store.clear();

    // User edits proposal p_edit and types a reject note; nothing is written to localStorage.
    useReviewDrafts.getState().setSelectedProposalId("p_edit");
    useReviewDrafts.getState().setEditing("p_edit", true);
    useReviewDrafts.getState().updateDraft("p_edit", () => ({
      base: { label: "Old", account: "a@b.com" },
      edits: { label: "Edited Secret Label" },
      resolutions: {},
    }));
    useReviewDrafts.getState().setNote("p_edit", "needs manual verification");
    expect(store.size).toBe(0);

    // Enqueue reject, switch to home (simulating ReviewView unmount), then undo before 5s
    expect(
      useReviewUndoQueue.getState().enqueue({
        proposalId: "p_edit",
        action: "reject",
        expectedHash: "h_edit",
        note: "needs manual verification",
        kind: "credential",
        title: "Cred",
      }),
    ).toBe(true);
    useUi.getState().setView("home");
    vi.advanceTimersByTime(1500);

    // Undo restores selection, keeps both edit draft and reject note intact
    expect(useReviewUndoQueue.getState().cancel("p_edit")).toBe(true);
    expect(useReviewDrafts.getState().selectedProposalId).toBe("p_edit");
    expect(useReviewDrafts.getState().notesById["p_edit"]).toBe("needs manual verification");
    expect(useReviewDrafts.getState().draftsById["p_edit"]?.edits.label).toBe("Edited Secret Label");
    expect(useReviewDrafts.getState().editingById["p_edit"]).toBe(true);
    expect(store.size).toBe(0);

    // Re-enqueue and allow server commit -> clears draft, editing flag, and note even while off-view
    expect(
      useReviewUndoQueue.getState().enqueue({
        proposalId: "p_edit",
        action: "reject",
        expectedHash: "h_edit",
        note: "needs manual verification",
        kind: "credential",
        title: "Cred",
      }),
    ).toBe(true);
    await vi.advanceTimersByTimeAsync(5000);
    expect(postSpy).toHaveBeenCalledWith("/api/proposals/p_edit/reject", {
      expected_hash: "h_edit",
      note: "needs manual verification",
    });
    expect(useReviewDrafts.getState().draftsById["p_edit"]).toBeUndefined();
    expect(useReviewDrafts.getState().editingById["p_edit"]).toBeUndefined();
    expect(useReviewDrafts.getState().notesById["p_edit"]).toBeUndefined();
  });
});
