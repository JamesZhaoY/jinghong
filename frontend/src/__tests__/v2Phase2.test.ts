import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import { computeAppLayout } from "@/App";
import { useUi } from "@/stores/ui";
import { useToast } from "@/stores/toast";
import { useReviewUndoQueue } from "@/stores/reviewUndoQueue";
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
    useToast.getState().clear();
    useUi.setState({
      view: "chat",
      activeRunId: "run_a",
      railOpen: true,
      railExpanded: false,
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
    (globalThis as Record<string, unknown>).window = origWindow;
  });

  it("handles 1180, 1181, 1439, and 1440px breakpoints with dynamic maxStagePx", () => {
    const base = {
      view: "chat" as const,
      standalone: false,
      railOpen: true,
      railExpanded: false,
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

    const at1440ExpandedRail = computeAppLayout({ ...base, width: 1440, railExpanded: true });
    expect(at1440ExpandedRail.railPx).toBe(184);
    expect(at1440ExpandedRail.maxStagePx).toBe(1440 - 184 - 256 - 400);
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
    expect(useToast.getState().action?.label).toBeTruthy();

    useUi.getState().setView("chat");
    vi.advanceTimersByTime(2000);
    expect(useReviewUndoQueue.getState().pending["p_1"]).toBeTruthy();
    expect(postSpy).not.toHaveBeenCalled();

    useReviewUndoQueue.getState().cancel("p_1");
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

    // 409 conflict removes from pending and notifies reconcile instead of resurrecting stale state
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
    expect(useToast.getState().error).toBe(true);
  });
});
