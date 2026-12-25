import { readFileSync } from "node:fs";
import { resolve } from "node:path";
import { afterEach, describe, expect, it, vi } from "vitest";
import * as api from "@/lib/api";
import { describeTool, toolMeta } from "@/chat/toolMeta";
import { useRuns } from "@/stores/runs";

describe("audit fixes: runs cache, sidebar cleanup and drag tool meta", () => {
  afterEach(() => {
    vi.restoreAllMocks();
    useRuns.setState({ runs: [], loadedAt: 0 });
  });

  it("load({ force: true }) bypasses the 15s freshness cache while plain load() skips it", async () => {
    const getSpy = vi.spyOn(api, "get").mockResolvedValue({ runs: [{ id: "run_a" }], folders: [] });
    useRuns.setState({ runs: [], loadedAt: Date.now() });

    await useRuns.getState().load();
    expect(getSpy).not.toHaveBeenCalled();

    await useRuns.getState().load({ force: true });
    expect(getSpy).toHaveBeenCalledWith("/api/agent/runs");
  });

  it("event-driven run reload paths pass { force: true }", () => {
    const root = process.cwd();
    const mainSrc = readFileSync(resolve(root, "src/main.tsx"), "utf8");
    const eventsSrc = readFileSync(resolve(root, "src/stores/events.ts"), "utf8");
    const queueSrc = readFileSync(resolve(root, "src/stores/messageQueue.ts"), "utf8");
    expect(mainSrc).toContain("useRuns.getState().load({ force: true })");
    expect(eventsSrc).toContain("useRuns.getState().load({ force: true })");
    expect(queueSrc).toContain("useRuns.getState().load({ force: true })");
  });

  it("SessionSidebar registers cleanup on unmount and layout change and removes all listeners", () => {
    const src = readFileSync(resolve(process.cwd(), "src/shell/SessionSidebar.tsx"), "utf8");
    expect(src).toContain("cleanupDragRef.current?.()");
    expect(src).toContain('document.removeEventListener("pointermove", onMove)');
    expect(src).toContain('document.removeEventListener("pointerup", onEnd)');
    expect(src).toContain('document.removeEventListener("pointercancel", onEnd)');
    expect(src).toContain('target.removeEventListener("lostpointercapture", onLostCapture)');
    expect(src).toContain('window.removeEventListener("blur", cleanup)');
    expect(src).toContain('document.body.style.cursor = prevCursor');
  });

  it("browser_drag has localized label and readable summary", () => {
    expect(toolMeta("browser_drag").label).toBe("拖拽滑块");
    expect(describeTool("browser_drag", { target: "e5", delta_x: 180 })).toBe("e5 → Δ180, 0");
  });
});
