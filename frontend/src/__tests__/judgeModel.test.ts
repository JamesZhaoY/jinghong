import { describe, expect, it } from "vitest";
import { filterChatProviders, isJudgeOnlyProtocol, type ProviderRow } from "@/stores/providersApi";
import { summarizeResult } from "@/chat/toolMeta";

const sampleProviders: ProviderRow[] = [
  {
    id: "prov_jev",
    name: "TypeSafe Jev",
    protocol: "typesafe_systemone",
    base_url: "https://api.typesafe.dev",
    model: "jev-latest",
    has_api_key: true,
    is_default: false,
    is_judge: true,
  },
  {
    id: "prov_chat",
    name: "Anthropic",
    protocol: "anthropic_messages",
    base_url: "https://api.anthropic.com",
    model: "claude-sonnet-4-5",
    has_api_key: true,
    is_default: true,
    is_judge: false,
  },
];

describe("judge model protocol isolation and tool metadata", () => {
  it("identifies judge-only protocols and excludes them from chat providers", () => {
    expect(isJudgeOnlyProtocol("typesafe_systemone")).toBe(true);
    expect(isJudgeOnlyProtocol("TYPESAFE_SYSTEMONE")).toBe(true);
    expect(isJudgeOnlyProtocol("openai_chat")).toBe(false);
    expect(isJudgeOnlyProtocol("")).toBe(false);

    const chatOnly = filterChatProviders(sampleProviders);
    expect(chatOnly.map((p) => p.id)).toEqual(["prov_chat"]);
  });

  it("summarizes judge_captcha results for tiles, choice, and yes_no modes", () => {
    const tilesHit = summarizeResult(
      "judge_captcha",
      JSON.stringify({ ok: true, kind: "tiles", tiles: [0, 3, 5] }),
      "call_tiles_1",
    );
    expect(tilesHit.ok).toBe(true);
    expect(tilesHit.text).toContain("3");

    const tilesEmpty = summarizeResult(
      "judge_captcha",
      JSON.stringify({ ok: true, kind: "tiles", tiles: [] }),
      "call_tiles_2",
    );
    expect(tilesEmpty.ok).toBe(true);
    expect(tilesEmpty.text).toBe("未命中图块");

    const choice = summarizeResult(
      "judge_captcha",
      JSON.stringify({ ok: true, kind: "choice", answer: { type: "choice", choice: "direct", confidence: 0.9 } }),
      "call_choice_1",
    );
    expect(choice.ok).toBe(true);
    expect(choice.text).toContain("direct");

    const yesNo = summarizeResult(
      "judge_captcha",
      JSON.stringify({ ok: true, kind: "yes_no", answer: { type: "noul", value: true, probability: 0.87 } }),
      "call_yesno_1",
    );
    expect(yesNo.ok).toBe(true);
    expect(yesNo.text).toContain("87%");
  });
});
