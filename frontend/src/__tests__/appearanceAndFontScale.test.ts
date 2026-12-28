import { afterEach, describe, expect, it, vi } from "vitest";
import {
  DEFAULT_DARK_PRESET,
  DEFAULT_FONT_SCALE,
  DEFAULT_LIGHT_PRESET,
  FONT_SCALE_PRESETS,
  FONT_SCALE_STEP,
  MAX_FONT_SCALE,
  MIN_FONT_SCALE,
  THEME_PRESETS,
  clampFontScale,
  getMatchingFontScalePreset,
  getThemePreset,
  isValidThemePreset,
} from "@/styles/themes";
import { rewriteScalableFontSizes } from "@/styles/scalableFontCss";
import { useUi } from "@/stores/ui";

afterEach(() => {
  vi.unstubAllGlobals();
  useUi.getState().resetFontScale();
});

describe("appearance themes & font scale", () => {
  it("clamps and sanitizes font scale values safely across all edge inputs", () => {
    expect(clampFontScale(undefined)).toBe(DEFAULT_FONT_SCALE);
    expect(clampFontScale(null)).toBe(DEFAULT_FONT_SCALE);
    expect(clampFontScale("")).toBe(DEFAULT_FONT_SCALE);
    expect(clampFontScale("   ")).toBe(DEFAULT_FONT_SCALE);
    expect(clampFontScale("\t\n")).toBe(DEFAULT_FONT_SCALE);
    expect(clampFontScale(false)).toBe(DEFAULT_FONT_SCALE);
    expect(clampFontScale(true)).toBe(DEFAULT_FONT_SCALE);
    expect(clampFontScale([])).toBe(DEFAULT_FONT_SCALE);
    expect(clampFontScale({})).toBe(DEFAULT_FONT_SCALE);
    expect(clampFontScale(Symbol("scale"))).toBe(DEFAULT_FONT_SCALE);
    expect(clampFontScale(Object.create(null))).toBe(DEFAULT_FONT_SCALE);
    expect(clampFontScale("not-a-number")).toBe(DEFAULT_FONT_SCALE);
    expect(clampFontScale("1.1px")).toBe(DEFAULT_FONT_SCALE);
    expect(clampFontScale(Number.NaN)).toBe(DEFAULT_FONT_SCALE);
    expect(clampFontScale(Number.POSITIVE_INFINITY)).toBe(DEFAULT_FONT_SCALE);
    expect(clampFontScale(0.2)).toBe(MIN_FONT_SCALE);
    expect(clampFontScale(2.5)).toBe(MAX_FONT_SCALE);
    expect(clampFontScale(" 1.1 ")).toBe(1.1);
    expect(clampFontScale(1.1499999)).toBe(1.15);

    // Repeated 0.05 stepping must never accumulate binary float drift
    let cur = MIN_FONT_SCALE;
    for (let i = 0; i < 8; i++) cur = clampFontScale(cur + FONT_SCALE_STEP);
    expect(cur).toBe(MAX_FONT_SCALE);
    for (let i = 0; i < 8; i++) cur = clampFontScale(cur - FONT_SCALE_STEP);
    expect(cur).toBe(MIN_FONT_SCALE);
  });

  it("matches curated font scale presets and leaves custom steps unmatched", () => {
    expect(FONT_SCALE_PRESETS.map((p) => p.percent)).toEqual([90, 100, 110, 120]);
    expect(getMatchingFontScalePreset(0.9)?.id).toBe("compact");
    expect(getMatchingFontScalePreset(1)?.id).toBe("default");
    expect(getMatchingFontScalePreset(1.1)?.id).toBe("comfortable");
    expect(getMatchingFontScalePreset(1.2)?.id).toBe("large");
    expect(getMatchingFontScalePreset(1.05)).toBeUndefined();
    expect(getMatchingFontScalePreset(0.85)).toBeUndefined();
  });

  it("persists fontScale to localStorage and CSS variable and tolerates storage errors", () => {
    const store = new Map<string, string>();
    const cssProps = new Map<string, string>();
    vi.stubGlobal("window", {
      localStorage: {
        getItem: (k: string) => store.get(k) ?? null,
        setItem: (k: string, v: string) => {
          store.set(k, v);
        },
      },
    });
    vi.stubGlobal("document", {
      documentElement: {
        style: {
          setProperty: (k: string, v: string) => {
            cssProps.set(k, v);
          },
        },
      },
    });

    useUi.getState().setFontScale(1.15);
    expect(useUi.getState().fontScale).toBe(1.15);
    expect(store.get("jh.font_scale")).toBe("1.15");
    expect(cssProps.get("--jh-font-scale")).toBe("1.15");

    useUi.getState().setFontScale(99);
    expect(useUi.getState().fontScale).toBe(MAX_FONT_SCALE);
    expect(cssProps.get("--jh-font-scale")).toBe(String(MAX_FONT_SCALE));

    useUi.getState().resetFontScale();
    expect(useUi.getState().fontScale).toBe(DEFAULT_FONT_SCALE);
    expect(store.get("jh.font_scale")).toBe("1");
    expect(cssProps.get("--jh-font-scale")).toBe("1");

    // Storage throwing must not break state update or CSS variable
    vi.stubGlobal("window", {
      localStorage: {
        getItem: () => {
          throw new Error("denied");
        },
        setItem: () => {
          throw new Error("quota");
        },
      },
    });
    useUi.getState().setFontScale(0.9);
    expect(useUi.getState().fontScale).toBe(0.9);
    expect(cssProps.get("--jh-font-scale")).toBe("0.9");
  });

  it("rewrites static px/rem font-size and --text-* tokens idempotently", () => {
    const sample = [
      ".a{font-size:10px;font-size:10.5px;font-size:.75rem}",
      ".b{--text-xs:.75rem;--text-4xl:2.25rem;font-size:12px !important}",
      ".zero{font-size:0px;font-size:0rem}",
      ".skip{font-size:1.2em;font-size:90%;font-size:calc(13px * var(--jh-font-scale, 1));font-size:max(16px, calc(14px * var(--jh-font-scale, 1))) !important}",
    ].join("\n");

    const once = rewriteScalableFontSizes(sample);
    expect(once).toContain("font-size:calc(10px * var(--jh-font-scale, 1));");
    expect(once).toContain("font-size:calc(10.5px * var(--jh-font-scale, 1));");
    expect(once).toContain("font-size:calc(.75rem * var(--jh-font-scale, 1))}");
    expect(once).toContain("--text-xs:calc(.75rem * var(--jh-font-scale, 1));");
    expect(once).toContain("--text-4xl:calc(2.25rem * var(--jh-font-scale, 1));");
    expect(once).toContain("font-size:calc(12px * var(--jh-font-scale, 1)) !important}");
    expect(once).toContain(".zero{font-size:0px;font-size:0rem}");
    expect(once).toContain("font-size:1.2em;font-size:90%;");
    // Must be strictly idempotent
    expect(rewriteScalableFontSizes(once)).toBe(once);
  });

  it("exposes valid dark and light theme presets", () => {
    expect(THEME_PRESETS.length).toBeGreaterThanOrEqual(6);
    expect(isValidThemePreset(DEFAULT_DARK_PRESET)).toBe(true);
    expect(isValidThemePreset(DEFAULT_LIGHT_PRESET)).toBe(true);
    expect(getThemePreset(DEFAULT_DARK_PRESET).polarity).toBe("dark");
    expect(getThemePreset(DEFAULT_LIGHT_PRESET).polarity).toBe("light");
  });
});
