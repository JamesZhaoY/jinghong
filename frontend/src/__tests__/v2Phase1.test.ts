import { afterEach, beforeEach, describe, expect, it } from "vitest";
import { useUi } from "@/stores/ui";
import { prepareTask, useTaskOptions } from "@/stores/taskOptions";
import { THEME_PRESETS } from "@/styles/themes";
import { DIR_SIZE_TRUNCATED_MSG, formatEntrySize, isEntrySizeTruncated } from "@/space/SpaceView";

describe("v2.0 Phase 1: Rail, Theme Presets, Quick Launcher, and SpaceView truncation", () => {
  const store = new Map<string, string>();
  const origWindow = globalThis.window;

  beforeEach(() => {
    store.clear();
    (globalThis as Record<string, unknown>).window = {
      localStorage: {
        getItem: (k: string) => store.get(k) ?? null,
        setItem: (k: string, v: string) => void store.set(k, String(v)),
        removeItem: (k: string) => void store.delete(k),
        clear: () => store.clear(),
      },
    };
    useUi.setState({ railExpanded: false, view: "home", motion: "auto" });
  });

  afterEach(() => {
    (globalThis as Record<string, unknown>).window = origWindow;
  });

  it("toggles and persists railExpanded independently of railOpen", () => {
    expect(useUi.getState().railExpanded).toBe(false);
    useUi.getState().toggleRailExpanded();
    expect(useUi.getState().railExpanded).toBe(true);
    expect(store.get("jh.rail_expanded")).toBe("1");

    useUi.getState().setRailExpanded(false);
    expect(useUi.getState().railExpanded).toBe(false);
    expect(store.get("jh.rail_expanded")).toBe("0");
  });

  it("applies every curated theme preset and preserves reduced motion mode", () => {
    useUi.getState().setMotion("reduced");
    expect(useUi.getState().motion).toBe("reduced");

    for (const preset of THEME_PRESETS) {
      useUi.getState().setThemePreset(preset.id);
      expect(useUi.getState().themePreset).toBe(preset.id);
      expect(useUi.getState().theme).toBe(preset.polarity);
    }
    expect(useUi.getState().motion).toBe("reduced");
  });

  it("quick-launches a task into Workbench draft with browser_engine override", () => {
    prepareTask({ prompt: "分析目标站签名", browser_engine: "chrome" });
    const ui = useUi.getState();
    expect(ui.view).toBe("chat");
    expect(ui.activeRunId).toBe("");
    expect(ui.consumePendingDraftText()).toBe("分析目标站签名");
    const key = "draft:main:" + ui.draftRevision;
    expect(useTaskOptions.getState().byKey[key]?.browser_engine).toBe("chrome");
  });

  it("formats directory sizes accurately and flags truncated entries via size_truncated or size_complete=false", () => {
    expect(DIR_SIZE_TRUNCATED_MSG).toContain("目录大小统计不完整");

    const fileEntry = { is_dir: false, size: 2048 };
    expect(isEntrySizeTruncated(fileEntry)).toBe(false);
    expect(formatEntrySize(fileEntry)).toBe("2.0 KB");

    const emptyDir = { is_dir: true, size: 0, size_complete: true, size_truncated: false };
    expect(isEntrySizeTruncated(emptyDir)).toBe(false);
    expect(formatEntrySize(emptyDir)).toBe("—");

    const completeDir = { is_dir: true, size: 4096, size_complete: true, size_truncated: false };
    expect(isEntrySizeTruncated(completeDir)).toBe(false);
    expect(formatEntrySize(completeDir)).toBe("4.0 KB");

    const truncDirA = { is_dir: true, size: 1024, size_truncated: true };
    expect(isEntrySizeTruncated(truncDirA)).toBe(true);
    expect(formatEntrySize(truncDirA)).toBe("≥ 1.0 KB");

    const truncDirB = { is_dir: true, size: 0, size_complete: false };
    expect(isEntrySizeTruncated(truncDirB)).toBe(true);
    expect(formatEntrySize(truncDirB)).toBe("≥ 0 B");
  });
});
