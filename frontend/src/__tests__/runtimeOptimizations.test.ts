import { describe, expect, it, vi } from "vitest";
import { events } from "@/lib/ws";
import { useDrafts, getEmptyEvidenceDraft } from "@/stores/drafts";
import { ensureEnglishLoaded, tr } from "@/i18n";
import { applyLiveEvent } from "@/stores/events/reducer";
import { emptySlice } from "@/stores/events/types";

describe("runtime optimizations (drafts, lazy i18n, toolsRevision)", () => {
  it("resumes from delivered events, not the server's heartbeat cursor", () => {
    const sockets: FakeSocket[] = [];
    class FakeSocket {
      onopen?: () => void;
      onmessage?: (message: { data: string }) => void;
      constructor(readonly url: string) {
        sockets.push(this);
      }
      close() {}
    }
    vi.stubGlobal("document", { addEventListener: vi.fn() });
    vi.stubGlobal("window", { setInterval: vi.fn(), clearInterval: vi.fn() });
    vi.stubGlobal("location", { protocol: "https:", host: "unit.test" });
    vi.stubGlobal("WebSocket", FakeSocket);
    try {
      events.connect();
      sockets[0].onopen?.();
      sockets[0].onmessage?.({ data: JSON.stringify({ event: "run_meta_updated", hub_seq: 1 }) });
      sockets[0].onmessage?.({ data: JSON.stringify({ event: "pong", data: { hub_seq: 2 } }) });
      events.connect();
      expect(sockets[1].url).toContain("?since_seq=1");
      sockets[1].onmessage?.({ data: JSON.stringify({ event: "resync_required", data: { current_seq: 8 } }) });
      events.connect();
      expect(sockets[2].url).toContain("?since_seq=8");
    } finally {
      events.disconnect();
      vi.unstubAllGlobals();
    }
  });

  it("persists composer drafts, inspector tab, and evidence state per run", () => {
    const store = useDrafts.getState();
    store.setComposerText("run:abc", "draft message");
    expect(useDrafts.getState().composerText["run:abc"]).toBe("draft message");
    store.setComposerText("run:abc", "");
    expect("run:abc" in useDrafts.getState().composerText).toBe(false);

    store.setInspectorTab("diagnostics");
    expect(useDrafts.getState().inspectorTab).toBe("diagnostics");

    store.patchEvidenceDraft("run-1", { query: "token", compareA: "ev1", compareB: "ev2" });
    expect(useDrafts.getState().evidenceByRun["run-1"]).toEqual({
      ...getEmptyEvidenceDraft(),
      query: "token",
      compareA: "ev1",
      compareB: "ev2",
    });
  });

  it("loads lazy English dictionary on demand without breaking Chinese default", async () => {
    await ensureEnglishLoaded();
    expect(tr("批量删除 {0} 条凭据？", 3)).toBe("批量删除 3 条凭据？");
  });

  it("keeps toolsRevision stable during streaming deltas and increments on tool events", () => {
    const slice = emptySlice();
    const afterStart = applyLiveEvent(slice, {
      run_id: "r1",
      kind: "user_message",
      text: "hello",
      ts: 1,
    }).next;
    const rev0 = afterStart.toolsRevision ?? 0;
    expect(rev0).toBe(1);

    const afterDelta1 = applyLiveEvent(afterStart, {
      run_id: "r1",
      kind: "assistant_delta",
      delta: "Hi ",
      ts: 2,
    }).next;
    const afterDelta2 = applyLiveEvent(afterDelta1, {
      run_id: "r1",
      kind: "reasoning_delta",
      delta: "thinking...",
      ts: 3,
    }).next;
    expect(afterDelta2.toolsRevision).toBe(rev0);

    const afterToolStart = applyLiveEvent(afterDelta2, {
      run_id: "r1",
      kind: "tool_start",
      call_id: "c1",
      tool: "browser_goto",
      args: { url: "https://example.com" },
      ts: 4,
    }).next;
    expect(afterToolStart.toolsRevision).toBe(rev0 + 1);

    const afterToolEnd = applyLiveEvent(afterToolStart, {
      run_id: "r1",
      kind: "tool_end",
      call_id: "c1",
      tool: "browser_goto",
      result: { ok: true },
      ok: true,
      ts: 5,
    }).next;
    expect(afterToolEnd.toolsRevision).toBe(rev0 + 2);
  });
});
