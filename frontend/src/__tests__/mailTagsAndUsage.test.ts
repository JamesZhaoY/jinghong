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

describe("Mailbox tags and site usage frontend integration", () => {
  const frontendSrc = path.resolve(__dirname, "..");

  it("provides English translations for every MailTagsAndUsage and MailView label", () => {
    const dict = english as Record<string, string | readonly [string, string]>;
    for (const rel of ["mail/MailTagsAndUsage.tsx", "mail/MailView.tsx"]) {
      const content = fs.readFileSync(path.join(frontendSrc, rel), "utf8");
      for (const k of extractTrLiterals(content)) {
        expect(dict[k], `Missing EN translation for "${k}" in ${rel}`).toBeTruthy();
      }
    }
  });

  it("separates user-managed tags from system-maintained site usage status without exposing credentials", () => {
    const view = fs.readFileSync(path.join(frontendSrc, "mail/MailView.tsx"), "utf8");
    const comp = fs.readFileSync(path.join(frontendSrc, "mail/MailTagsAndUsage.tsx"), "utf8");

    expect(view).toContain("TagFilterBar");
    expect(view).toContain("BatchTagsDialog");
    expect(view).toContain("UsageSummaryCell");
    expect(view).toContain("SiteUsageDialog");
    expect(view).toContain("overflow-auto");
    // Ensure distinct columns exist.
    expect(view).toContain('tr("标签")');
    expect(view).toContain('tr("站点占用")');
    // Unknown status warning never implies auto-release.
    expect(comp).toContain("系统不会自动释放此类占用");
    // Ensure no raw credential keys rendered in new component.
    expect(comp).not.toMatch(/refresh_token|app_password|jwt_enc|site_password/);
  });
});
