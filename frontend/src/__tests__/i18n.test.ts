import { describe, expect, it } from "vitest";
import { english } from "@/i18n/en";

function extractPlaceholders(text: string): string[] {
  const matches = text.match(/\{\d+\}/g) ?? [];
  return Array.from(new Set(matches)).sort();
}

describe("i18n dictionary integrity", () => {
  it("has non-empty translations and matching placeholders for every key", () => {
    const entries = Object.entries(english) as Array<[string, string | readonly [string, string]]>;
    expect(entries.length).toBeGreaterThan(500);

    for (const [zhKey, val] of entries) {
      const expected = extractPlaceholders(zhKey);
      if (typeof val === "string") {
        expect(val.trim().length, `Empty EN translation for: ${zhKey}`).toBeGreaterThan(0);
        expect(extractPlaceholders(val), `Placeholder mismatch for: ${zhKey}`).toEqual(expected);
      } else {
        expect(Array.isArray(val) && val.length === 2, `Invalid plural tuple for: ${zhKey}`).toBe(true);
        for (const form of val) {
          expect(form.trim().length, `Empty plural form for: ${zhKey}`).toBeGreaterThan(0);
          expect(extractPlaceholders(form), `Plural placeholder mismatch for: ${zhKey}`).toEqual(expected);
        }
      }
    }
  });

  it("preserves critical action vs status translations", () => {
    expect(english["跳过"]).toBe("Skip");
    expect(english["已跳过"]).toBe("Skipped");
    expect(english["版本对比"]).toBe("Version diff");
    expect(english["任务交付汇总"]).toBe("Task delivery summary");
  });
});
