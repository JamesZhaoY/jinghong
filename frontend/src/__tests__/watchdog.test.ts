import { describe, expect, it } from "vitest";
import fs from "node:fs";
import path from "node:path";
import { english } from "@/i18n/en";

function extractTrLiterals(source: string): string[] {
  const keys: string[] = [];
  const re = /\btr\(\s*"([^"]+)"/g;
  let m: RegExpExecArray | null;
  while ((m = re.exec(source)) !== null) {
    keys.push(m[1]);
  }
  return keys;
}

describe("System Watchdog frontend integration", () => {
  const frontendSrc = path.resolve(__dirname, "..");

  it("ships English translations for all watchdog UI labels", () => {
    const files = [
      path.join(frontendSrc, "settings/WatchdogTab.tsx"),
      path.join(frontendSrc, "settings/SettingsView.tsx"),
      path.join(frontendSrc, "chat/ReferenceCard.tsx"),
    ];
    const dict = english as Record<string, string | readonly [string, string]>;
    for (const file of files) {
      const content = fs.readFileSync(file, "utf8");
      const keys = extractTrLiterals(content);
      for (const k of keys) {
        expect(dict[k], `Missing EN translation for "${k}" in ${path.basename(file)}`).toBeTruthy();
      }
    }
  });

  it("wires watchdog tab inside SettingsView without adding primary rail items", () => {
    const settingsView = fs.readFileSync(path.join(frontendSrc, "settings/SettingsView.tsx"), "utf8");
    expect(settingsView).toContain('value: "watchdog"');
    expect(settingsView).toContain("<WatchdogTab />");

    const uiStore = fs.readFileSync(path.join(frontendSrc, "stores/ui.ts"), "utf8");
    expect(uiStore).toContain('"watchdog"');

    const refCard = fs.readFileSync(path.join(frontendSrc, "chat/ReferenceCard.tsx"), "utf8");
    expect(refCard).toContain("isWatchdog");
    expect(refCard).toContain("isHighRisk ? \"once\" : scope");
  });

  it("never mentions zero-leak claims and requires confirmation before switching to audit mode", () => {
    const tab = fs.readFileSync(path.join(frontendSrc, "settings/WatchdogTab.tsx"), "utf8");
    expect(tab).toContain("不承诺绝对零泄露");
    expect(tab).toContain('nextMode === "audit"');
    expect(tab).toContain("confirm(");
    expect(tab).toContain("overflow-x-auto");
  });
});
