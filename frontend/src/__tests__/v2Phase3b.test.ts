import { describe, expect, it } from "vitest";
import { getResourceRailBadgeState } from "@/stores/systemStatus";
import { computePreviewRemainingSec } from "@/settings/ResourcesTab";
import { useUi } from "@/stores/ui";

describe("v2.0 Phase 3B — Resource Monitor center, 3-state badge, and countdown", () => {
  it("computes the exact 3-state Rail badge (healthy / amber leaks / red probe error)", () => {
    expect(
      getResourceRailBadgeState({
        resourceStatus: "healthy",
        resourceLeaks: 0,
        resourceUnavailableProbes: [],
      }),
    ).toEqual({ state: "healthy", count: 0 });

    expect(
      getResourceRailBadgeState({
        resourceStatus: "warning",
        resourceLeaks: 4,
        resourceUnavailableProbes: [],
      }),
    ).toEqual({ state: "leaks", count: 4 });

    // Probe unavailability or degraded status takes priority as red error marker
    expect(
      getResourceRailBadgeState({
        resourceStatus: "degraded",
        resourceLeaks: 2,
        resourceUnavailableProbes: ["sandbox"],
      }),
    ).toEqual({ state: "error", count: 2 });

    expect(
      getResourceRailBadgeState({
        resourceStatus: "healthy",
        resourceLeaks: 0,
        resourceUnavailableProbes: ["gateway"],
      }),
    ).toEqual({ state: "error", count: 0 });
  });

  it("computes skew-free preview countdown from expires_at + server_now and expires cleanly at 0", () => {
    // Client clock is skewed +300 seconds ahead of server, yet server_now anchor keeps remaining accurate.
    const serverNow = 1_700_000_000;
    const expiresAt = serverNow + 120;
    const receivedAtMs = (serverNow + 300) * 1000;

    expect(computePreviewRemainingSec(expiresAt, serverNow, receivedAtMs, receivedAtMs)).toBe(120);
    expect(computePreviewRemainingSec(expiresAt, serverNow, receivedAtMs + 45_000, receivedAtMs)).toBe(75);
    expect(computePreviewRemainingSec(expiresAt, serverNow, receivedAtMs + 120_000, receivedAtMs)).toBe(0);
    expect(computePreviewRemainingSec(expiresAt, serverNow, receivedAtMs + 180_000, receivedAtMs)).toBe(0);
  });

  it("P2-05: closes Stage when navigating to Resources and consumes autoPreview one-shot", () => {
    useUi.setState({
      view: "chat",
      stageOpen: true,
      stageRunId: "run_live",
      stageBrowserId: "default",
      resourceAutoPreviewSeq: 0,
    });

    useUi.getState().openResourcesCenter({ autoPreview: true });
    const next = useUi.getState();
    expect(next.view).toBe("settings");
    expect(next.settingsTab).toBe("resources");
    expect(next.stageOpen).toBe(false);
    expect(next.stageRunId).toBe("");
    expect(next.stageBrowserId).toBe("");
    expect(next.resourceAutoPreviewSeq).toBeGreaterThan(0);

    const seq = next.resourceAutoPreviewSeq;
    useUi.getState().consumeResourceAutoPreview(seq);
    expect(useUi.getState().resourceAutoPreviewSeq).toBe(0);
  });
});
