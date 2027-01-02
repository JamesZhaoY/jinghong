import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  clampAnalyticsDays,
  computeCacheHitRate,
  formatCostUsd,
  formatPercent,
  formatTokenCount,
  loadLlmPricing,
  loadLlmRouting,
  loadLlmUsageSummary,
  loadLlmUsageTimeseries,
  saveLlmPricing,
  saveLlmRouting,
  type LlmRoutingConfig,
} from "@/settings/llmAnalyticsApi";

describe("llmAnalytics formatting & math helpers", () => {
  it("formats USD cost across zero, tiny, small, and large values", () => {
    expect(formatCostUsd(0)).toBe("$0.0000");
    expect(formatCostUsd(-5)).toBe("$0.0000");
    expect(formatCostUsd(Number.NaN)).toBe("$0.0000");
    expect(formatCostUsd(0.00002)).toBe("<$0.0001");
    expect(formatCostUsd(0.0125)).toBe("$0.0125");
    expect(formatCostUsd(3.45)).toBe("$3.4500");
    expect(formatCostUsd(125.678)).toBe("$125.68");
  });

  it("formats token counts cleanly across raw, K, M, and B magnitudes", () => {
    expect(formatTokenCount(0)).toBe("0");
    expect(formatTokenCount(-100)).toBe("0");
    expect(formatTokenCount(842)).toBe("842");
    expect(formatTokenCount(1_500)).toBe("1.5K");
    expect(formatTokenCount(42_600)).toBe("42.6K");
    expect(formatTokenCount(1_250_000)).toBe("1.25M");
    expect(formatTokenCount(2_500_000_000)).toBe("2.50B");
  });

  it("computes cache hit rate and formats percentages safely", () => {
    expect(computeCacheHitRate(0, 1000)).toBe(0);
    expect(computeCacheHitRate(500, 0)).toBe(0);
    expect(computeCacheHitRate(-10, 1000)).toBe(0);
    expect(computeCacheHitRate(250, 1000)).toBeCloseTo(0.25);
    expect(computeCacheHitRate(2000, 1000)).toBe(1);

    expect(formatPercent(0)).toBe("0.0%");
    expect(formatPercent(0.4567)).toBe("45.7%");
    expect(formatPercent(0.4567, 0)).toBe("46%");
    expect(formatPercent(1.5)).toBe("100.0%");
    expect(formatPercent(Number.NaN)).toBe("0.0%");
  });

  it("clamps analytics window days to [1, 365]", () => {
    expect(clampAnalyticsDays(7)).toBe(7);
    expect(clampAnalyticsDays(0)).toBe(1);
    expect(clampAnalyticsDays(-12)).toBe(1);
    expect(clampAnalyticsDays(999)).toBe(365);
    expect(clampAnalyticsDays(14.9)).toBe(14);
    expect(clampAnalyticsDays(Number.NaN)).toBe(30);
  });
});

describe("llmAnalytics API client helpers", () => {
  const originalFetch = globalThis.fetch;

  beforeEach(() => {
    vi.stubGlobal("window", {});
  });

  afterEach(() => {
    globalThis.fetch = originalFetch;
    vi.unstubAllGlobals();
    vi.restoreAllMocks();
  });

  function mockJsonFetch(payload: unknown) {
    const fn = vi.fn().mockResolvedValue(
      new Response(JSON.stringify(payload), {
        status: 200,
        headers: { "Content-Type": "application/json" },
      }),
    );
    globalThis.fetch = fn as unknown as typeof fetch;
    return fn;
  }

  it("calls routing GET and PUT endpoints with expected method and body", async () => {
    const routingPayload = {
      routing: {
        fallback_enabled: true,
        max_fallbacks: 2,
        fallback_chain: [{ provider_id: "p2", model: "claude-sonnet-4" }],
        role_routes: { compact: null, subagent: null, summary: null },
      },
      providers: [{ id: "p1", name: "OpenAI", protocol: "openai_chat", model: "gpt-4o", models: ["gpt-4o"] }],
    };
    const fetchGet = mockJsonFetch(routingPayload);
    const loaded = await loadLlmRouting();
    expect(loaded).toEqual(routingPayload);
    expect(fetchGet).toHaveBeenCalledWith(
      "/api/llm/routing",
      expect.objectContaining({ method: "GET" }),
    );

    const nextCfg: LlmRoutingConfig = {
      fallback_enabled: true,
      max_fallbacks: 3,
      fallback_chain: [{ provider_id: "p2", model: "claude-sonnet-4", label: "Backup" }],
      role_routes: { compact: { provider_id: "p1", model: "gpt-4o-mini" }, subagent: null, summary: null },
    };
    const fetchPut = mockJsonFetch({ routing: nextCfg });
    const saved = await saveLlmRouting(nextCfg);
    expect(saved.routing).toEqual(nextCfg);
    expect(fetchPut).toHaveBeenCalledWith(
      "/api/llm/routing",
      expect.objectContaining({
        method: "PUT",
        body: JSON.stringify(nextCfg),
      }),
    );
  });

  it("calls pricing and analytics endpoints with clamped days query params", async () => {
    const fetchPricing = mockJsonFetch({ custom: [], defaults: [] });
    await loadLlmPricing();
    expect(fetchPricing).toHaveBeenCalledWith(
      "/api/llm/pricing",
      expect.objectContaining({ method: "GET" }),
    );

    const pricingBody = {
      entries: [{ model_pattern: "gpt-4o", input_per_1m: 2, output_per_1m: 8, cached_input_per_1m: 0.5 }],
      replace_all: true,
    };
    const fetchPricingPut = mockJsonFetch({ custom: pricingBody.entries });
    const savedPricing = await saveLlmPricing(pricingBody);
    expect(savedPricing.custom).toHaveLength(1);
    expect(fetchPricingPut).toHaveBeenCalledWith(
      "/api/llm/pricing",
      expect.objectContaining({ method: "PUT", body: JSON.stringify(pricingBody) }),
    );

    const fetchSummary = mockJsonFetch({
      days: 7,
      total_calls: 0,
      total_cost_usd: 0,
      total_prompt_tokens: 0,
      total_completion_tokens: 0,
      total_cached_tokens: 0,
      cache_hit_rate: 0,
      fallback_count: 0,
      by_model: [],
      by_site: [],
      by_role: [],
    });
    await loadLlmUsageSummary(7);
    expect(fetchSummary).toHaveBeenCalledWith(
      "/api/llm/analytics/summary?days=7",
      expect.objectContaining({ method: "GET" }),
    );

    const fetchSeries = mockJsonFetch({ days: 365, series: [] });
    await loadLlmUsageTimeseries(999);
    expect(fetchSeries).toHaveBeenCalledWith(
      "/api/llm/analytics/timeseries?days=365",
      expect.objectContaining({ method: "GET" }),
    );
  });
});
