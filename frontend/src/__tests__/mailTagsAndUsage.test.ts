import { describe, expect, it } from "vitest";
import fs from "node:fs";
import path from "node:path";
import { english } from "@/i18n/en";
import { parseOperatorReferences, normalizeOneChatReference } from "@/stores/events/parsers";
import { sanitizeQueuedMessage } from "@/stores/messageQueue";
import { describeTool, toolMeta } from "@/chat/toolMeta";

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

  it("provides English translations for MailTagsAndUsage, MailView, ReferencePicker, and mail toolMeta labels", () => {
    const dict = english as Record<string, string | readonly [string, string]>;
    for (const rel of [
      "mail/MailTagsAndUsage.tsx",
      "mail/MailView.tsx",
      "chat/ReferencePicker.tsx",
    ]) {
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

  it("supports mail and mail_tag quick references in event parsers, message queue, and toolMeta", () => {
    const refMail = normalizeOneChatReference({
      id: "alice@outlook.com",
      kind: "mail",
      label: "alice@outlook.com",
      site: "outlook",
      tags: ["VIP", "GitHub"],
    });
    expect(refMail).toEqual({
      id: "alice@outlook.com",
      kind: "mail",
      label: "alice@outlook.com",
      site: "outlook",
      tags: ["VIP", "GitHub"],
    });

    const refTag = normalizeOneChatReference({
      id: "mtag_abc123",
      kind: "mail_tag",
      label: "VIP",
      site: "3 个邮箱",
    });
    expect(refTag).toEqual({
      id: "mtag_abc123",
      kind: "mail_tag",
      label: "VIP",
      site: "3 个邮箱",
    });

    const parsed = parseOperatorReferences(
      "帮我查一下邮件\n\n[操作员手动引用] 以下目标已由操作员选定并授权本次读取，可直接用对应工具引用：\n- mail: alice@outlook.com (类型: outlook；标签: VIP；可直接用于 mail_read_messages)\n- mail_tag: mtag_abc123 (标签名: VIP；邮箱数: 3)"
    );
    expect(parsed).toHaveLength(2);
    expect(parsed[0]).toMatchObject({ kind: "mail", id: "alice@outlook.com" });
    expect(parsed[1]).toMatchObject({ kind: "mail_tag", id: "mtag_abc123" });

    const queued = sanitizeQueuedMessage({
      id: "q_mail_1",
      prompt: "读取这两个引用",
      providerId: "p1",
      folderId: "",
      referenceTargets: [
        { id: "alice@outlook.com", kind: "mail" },
        { id: "mtag_abc123", kind: "mail_tag" },
      ],
      attachmentIds: [],
      references: [
        { id: "alice@outlook.com", kind: "mail", label: "alice@outlook.com", detail: "outlook · VIP" },
        { id: "mtag_abc123", kind: "mail_tag", label: "#VIP", detail: "3 个邮箱" },
      ],
    });
    expect(queued?.referenceTargets).toEqual([
      { id: "alice@outlook.com", kind: "mail" },
      { id: "mtag_abc123", kind: "mail_tag" },
    ]);
    expect(queued?.references).toHaveLength(2);

    expect(toolMeta("mail_list_accounts").label).toBeTruthy();
    expect(toolMeta("mail_list_site_usages").label).toBeTruthy();
    expect(toolMeta("mail_read_messages").label).toBeTruthy();
    expect(describeTool("mail_list_accounts", { search: "outlook" })).toContain("outlook");
    expect(describeTool("mail_list_accounts", { unused_for_site: "github.com" })).toContain("github.com");
    expect(describeTool("mail_list_site_usages", { site_key: "github.com", status: "active" })).toContain("github.com");
    expect(describeTool("mail_read_messages", { email: "[EMAIL_A]", subject_keyword: "Verify" })).toContain("Verify");

    const picker = fs.readFileSync(path.join(frontendSrc, "chat/ReferencePicker.tsx"), "utf8");
    expect(picker).toContain("recent_sites");
    expect(picker).toContain('tr("未占用")');
  });
});
