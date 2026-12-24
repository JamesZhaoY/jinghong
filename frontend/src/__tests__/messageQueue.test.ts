import { afterEach, describe, expect, it, vi } from "vitest";
import * as api from "@/lib/api";
import { useEvents } from "@/stores/events";
import { clearDeletedRunIdsForTest, sanitizeQueuedMessage, useMessageQueue } from "@/stores/messageQueue";
import { useRuns } from "@/stores/runs";

describe("messageQueue & optimistic steer hardening", () => {
  afterEach(() => {
    vi.restoreAllMocks();
    vi.useRealTimers();
    useMessageQueue.setState({ byRun: {}, dispatching: {} });
    clearDeletedRunIdsForTest();
    useEvents.setState({ byRun: {} });
    useRuns.setState({ runs: [], loadedAt: 0, archived: false });
  });

  it("sanitizes corrupted persisted queue items safely without crashing", () => {
    expect(sanitizeQueuedMessage(null)).toBeNull();
    expect(sanitizeQueuedMessage({ id: "", prompt: "hi" })).toBeNull();
    expect(sanitizeQueuedMessage({ id: "q_1", prompt: "   " })).toBeNull();

    const sanitized = sanitizeQueuedMessage({
      id: "q_2",
      prompt: "continue task",
      providerId: 123,
      referenceTargets: [{ id: "doc_1", kind: "document" }, { id: "bad", kind: "other" }],
      attachmentIds: ["att_1", 99, ""],
    });
    expect(sanitized).toMatchObject({
      id: "q_2",
      prompt: "continue task",
      providerId: "",
      folderId: "",
      referenceTargets: [{ id: "doc_1", kind: "document" }],
      attachmentIds: ["att_1"],
    });
  });

  it("prevents zombie optimistic steers and merges canonical WS references/attachments", () => {
    const runId = "run_steer_race";
    useEvents.getState().apply(runId, { kind: "status_change", status: "running", ts: 1 });

    // Case 1: Optimistic steer first, then canonical WS user_steer enriches attachments/references
    useEvents.getState().recordOptimisticSteer(runId, {
      steerId: "steer_enrich",
      content: "please use doc",
    });
    expect(useEvents.getState().byRun[runId]?.pendingSteers).toHaveLength(1);

    useEvents.getState().apply(runId, {
      kind: "user_steer",
      seq: 10,
      steer_id: "steer_enrich",
      content: "please use doc",
      references: [{ id: "doc_42", kind: "document", label: "Spec Doc", site: "example.com" }],
      attachments: [{ id: "att_9", kind: "file", name: "spec.txt", mime_type: "text/plain", size: 12, url: "/api/agent/uploads/att_9" }],
      ts: 2,
    });
    const pending = useEvents.getState().byRun[runId]?.pendingSteers ?? [];
    expect(pending).toHaveLength(1);
    expect(pending[0].references?.[0]?.id).toBe("doc_42");
    expect(pending[0].attachments?.[0]?.id).toBe("att_9");

    // Case 2: WS user_steer + steer_applied arrived BEFORE HTTP response -> optimistic call is ignored
    useEvents.getState().apply(runId, {
      kind: "user_steer",
      seq: 11,
      steer_id: "steer_fast",
      content: "fast steer",
      ts: 3,
    });
    useEvents.getState().apply(runId, {
      kind: "steer_applied",
      seq: 12,
      steer_ids: ["steer_fast"],
      count: 1,
      content: "fast steer",
      ts: 4,
    });
    useEvents.getState().recordOptimisticSteer(runId, {
      steerId: "steer_fast",
      content: "fast steer",
    });
    expect(useEvents.getState().byRun[runId]?.pendingSteers.some((s) => s.steerId === "steer_fast")).toBe(false);
  });

  it("pauses auto-dispatch on max_steps stop reason and dispatches on clean completion", async () => {
    vi.useFakeTimers();
    const postSpy = vi.spyOn(api, "post").mockResolvedValue({ ok: true });
    vi.spyOn(useRuns.getState(), "load").mockResolvedValue();

    const runMaxSteps = "run_max_steps";
    useEvents.getState().apply(runMaxSteps, { kind: "status_change", status: "running", ts: 1 });
    useMessageQueue.getState().enqueue(runMaxSteps, {
      prompt: "follow-up after max steps",
      providerId: "p1",
      folderId: "",
      referenceTargets: [],
      attachmentIds: [],
    });
    useEvents.getState().apply(runMaxSteps, {
      kind: "status_change",
      status: "completed",
      stop_code: "max_steps",
      reason: "reached step limit",
      ts: 2,
    });
    await vi.advanceTimersByTimeAsync(500);
    expect(postSpy).not.toHaveBeenCalled();

    const runClean = "run_clean";
    useEvents.getState().apply(runClean, { kind: "status_change", status: "running", ts: 1 });
    useMessageQueue.getState().enqueue(runClean, {
      prompt: "next queued step",
      providerId: "p1",
      folderId: "",
      referenceTargets: [],
      attachmentIds: [],
    });
    useEvents.getState().apply(runClean, {
      kind: "status_change",
      status: "completed",
      ts: 2,
    });
    await vi.advanceTimersByTimeAsync(400);
    expect(postSpy).toHaveBeenCalledTimes(1);
    expect(postSpy).toHaveBeenCalledWith(
      "/api/agent/start",
      expect.objectContaining({ run_id: runClean, prompt: "next queued step" }),
    );
  });

  it("restores promoted queue item to its original index on steer failure and purges deleted runs", async () => {
    vi.spyOn(api, "post").mockRejectedValue(new Error("steer rejected"));
    const delSpy = vi.spyOn(api, "del").mockResolvedValue({ deleted: true });

    const runId = "run_order";
    const first = useMessageQueue.getState().enqueue(runId, {
      prompt: "first",
      providerId: "p1",
      folderId: "",
      referenceTargets: [],
      attachmentIds: [],
    })!;
    const second = useMessageQueue.getState().enqueue(runId, {
      prompt: "second",
      providerId: "p1",
      folderId: "",
      referenceTargets: [],
      attachmentIds: ["att_orphan"],
    })!;
    const third = useMessageQueue.getState().enqueue(runId, {
      prompt: "third",
      providerId: "p1",
      folderId: "",
      referenceTargets: [],
      attachmentIds: [],
    })!;

    const ok = await useMessageQueue.getState().promoteToSteer(runId, second.id);
    expect(ok).toBe(false);
    expect(useMessageQueue.getState().byRun[runId]?.map((x) => x.id)).toEqual([first.id, second.id, third.id]);

    // Purging a deleted run clears queue and discards unbound uploads
    useMessageQueue.getState().purgeRun(runId);
    expect(useMessageQueue.getState().byRun[runId]).toBeUndefined();
    expect(delSpy).toHaveBeenCalledWith("/api/agent/uploads/att_orphan");
  });

  it("still dispatches queued messages for archived or unloaded runs not in the 60-item sidebar page", async () => {
    const postSpy = vi.spyOn(api, "post").mockResolvedValue({ ok: true });
    vi.spyOn(useRuns.getState(), "load").mockResolvedValue();
    // Simulate sidebar having loaded 60 other runs (so `run_archived_old` is absent from useRuns.runs)
    useRuns.setState({ runs: [{ id: "run_other", title: "other", status: "completed", updated_at: 1 } as any], loadedAt: Date.now() });

    const runId = "run_archived_old";
    useEvents.getState().apply(runId, { kind: "status_change", status: "completed", ts: 1 });
    useMessageQueue.getState().enqueue(runId, {
      prompt: "resume archived run",
      providerId: "p1",
      folderId: "",
      referenceTargets: [],
      attachmentIds: [],
    });

    const sent = await useMessageQueue.getState().dispatchNext(runId);
    expect(sent).toBe(true);
    expect(postSpy).toHaveBeenCalledWith(
      "/api/agent/start",
      expect.objectContaining({ run_id: runId, prompt: "resume archived run" }),
    );
  });

  it("forwards per-message reasoningEffort on queued dispatch", async () => {
    const postSpy = vi.spyOn(api, "post").mockResolvedValue({ ok: true });
    vi.spyOn(useRuns.getState(), "load").mockResolvedValue();

    const runId = "run_effort_queue";
    useEvents.getState().apply(runId, { kind: "status_change", status: "completed", ts: 1 });
    useMessageQueue.getState().enqueue(runId, {
      prompt: "deep reasoning task",
      providerId: "p1",
      reasoningEffort: "xhigh",
      folderId: "",
      referenceTargets: [],
      attachmentIds: [],
    });

    const sent = await useMessageQueue.getState().dispatchNext(runId);
    expect(sent).toBe(true);
    expect(postSpy).toHaveBeenCalledWith(
      "/api/agent/start",
      expect.objectContaining({ run_id: runId, prompt: "deep reasoning task", reasoning_effort: "xhigh" }),
    );
  });
});
