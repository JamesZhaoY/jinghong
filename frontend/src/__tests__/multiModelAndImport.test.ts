import { describe, expect, it } from "vitest";
import {
  expandProviderModelOptions,
  makeProviderSelectionId,
  providerEnabledModels,
  resolveProviderOption,
  splitProviderSelection,
  type ProviderRow,
} from "@/stores/providersApi";
import { resolveEffectiveEffort } from "@/stores/chatProviders";

const multiProvider: ProviderRow = {
  id: "prov_agg",
  name: "Aggregator",
  protocol: "openai_chat",
  base_url: "https://api.agg.test/v1",
  model: "deepseek-v4.1-flash",
  default_model: "deepseek-v4.1-flash",
  models: ["deepseek-v4.1-flash", "kimi-k3.2-flash", "hy4.1-flash"],
  model_configs: {
    "deepseek-v4.1-flash": {
      label: "DeepSeek V4.1 Flash",
      context_window: 1_000_000,
      free: true,
    },
    "kimi-k3.2-flash": {
      label: "Kimi K3.2 Flash",
      context_window: 1_000_000,
      reasoning_efforts: ["low", "high"],
    },
  },
  context_window: 128_000,
  reasoning_efforts: ["medium"],
  has_api_key: true,
  is_default: true,
};

describe("single-provider multi-model helpers", () => {
  it("splits and formats composite provider::model selection IDs cleanly", () => {
    expect(splitProviderSelection("prov_agg")).toEqual({ providerId: "prov_agg", model: "" });
    expect(splitProviderSelection("prov_agg::kimi-k3.2-flash")).toEqual({
      providerId: "prov_agg",
      model: "kimi-k3.2-flash",
    });
    expect(makeProviderSelectionId("prov_agg", "deepseek-v4.1-flash", "deepseek-v4.1-flash")).toBe("prov_agg");
    expect(makeProviderSelectionId("prov_agg", "kimi-k3.2-flash", "deepseek-v4.1-flash")).toBe(
      "prov_agg::kimi-k3.2-flash",
    );
  });

  it("expands all enabled models for a provider and resolves per-model metadata", () => {
    expect(providerEnabledModels(multiProvider)).toEqual([
      "deepseek-v4.1-flash",
      "kimi-k3.2-flash",
      "hy4.1-flash",
    ]);

    const options = expandProviderModelOptions([multiProvider]);
    expect(options.map((o) => o.selectionId)).toEqual([
      "prov_agg",
      "prov_agg::kimi-k3.2-flash",
      "prov_agg::hy4.1-flash",
    ]);
    expect(options[1].label).toBe("Kimi K3.2 Flash");
    expect(options[1].reasoningEfforts).toEqual(["low", "high"]);

    const resolvedKimi = resolveProviderOption([multiProvider], "prov_agg::kimi-k3.2-flash");
    expect(resolvedKimi?.id).toBe("prov_agg");
    expect(resolvedKimi?.selection_id).toBe("prov_agg::kimi-k3.2-flash");
    expect(resolvedKimi?.model).toBe("kimi-k3.2-flash");
    expect(resolvedKimi?.context_window).toBe(1_000_000);
    expect(resolvedKimi?.reasoning_efforts).toEqual(["low", "high"]);

    // Effort resolution keys by selection_id first so models on the same provider keep independent effort settings
    expect(
      resolveEffectiveEffort(resolvedKimi, {
        prov_agg: "low",
        "prov_agg::kimi-k3.2-flash": "high",
      }),
    ).toBe("high");

    // Unknown model falls back cleanly to primary model
    const fallback = resolveProviderOption([multiProvider], "prov_agg::removed-model");
    expect(fallback?.model).toBe("deepseek-v4.1-flash");
    expect(fallback?.selection_id).toBe("prov_agg");
  });
});
