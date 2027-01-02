import { describe, expect, it } from "vitest";
import fs from "node:fs";
import path from "node:path";
import {
  ALLOWED_EXPORT_FIELDS,
  DEFAULT_EXPORT_TEMPLATES,
  MAX_LEDGER_TEMPLATE_LEN,
  SECRET_EXPORT_FIELDS,
  buildLedgerAssetsQueryString,
  buildLedgerExportBody,
  extractTemplateFields,
  templateUsesSecrets,
  validateTemplateClient,
} from "@/vault/assetLedgerApi";

describe("Account Asset Ledger template helpers and API serialization", () => {
  it("extracts unique referenced template fields in order of appearance", () => {
    expect(extractTemplateFields("{{email}}----{{password}}")).toEqual(["email", "password"]);
    expect(
      extractTemplateFields("{{site}}\t{{email}}\t{{password}}\t{{email}}\t{{totp_code}}")
    ).toEqual(["site", "email", "password", "totp_code"]);
    expect(extractTemplateFields("{{ site }} : {{ profile_name }}")).toEqual([
      "site",
      "profile_name",
    ]);
    expect(extractTemplateFields("")).toEqual([]);
  });

  it("detects secret vs non-secret templates accurately", () => {
    expect(templateUsesSecrets("{{site}},{{email}},{{status}},{{profile_name}},{{tags}}")).toBe(
      false
    );
    expect(templateUsesSecrets(["site", "account", "email", "notes", "run_id"])).toBe(false);

    for (const secretField of SECRET_EXPORT_FIELDS) {
      expect(templateUsesSecrets(`{{email}}----{{${secretField}}}`)).toBe(true);
      expect(templateUsesSecrets(["email", secretField])).toBe(true);
    }

    const safePreset = DEFAULT_EXPORT_TEMPLATES.find((t) => t.id === "safe_inventory");
    expect(safePreset?.uses_secrets).toBe(false);
    expect(templateUsesSecrets(safePreset?.template || "")).toBe(false);
  });

  it("validates templates strictly against whitelist, brace nesting, and length caps", () => {
    const ok = validateTemplateClient("{{email}}----{{password}}----{{token}}----{{totp_secret}}");
    expect(ok.valid).toBe(true);
    expect(ok.fields).toEqual(["email", "password", "token", "totp_secret"]);
    expect(ok.unknownFields).toEqual([]);

    expect(validateTemplateClient("").valid).toBe(false);
    expect(validateTemplateClient("   ").valid).toBe(false);
    expect(validateTemplateClient("plain text without placeholders").valid).toBe(false);

    const unknown = validateTemplateClient("{{email}}----{{nonexistent_field}}");
    expect(unknown.valid).toBe(false);
    expect(unknown.unknownFields).toEqual(["nonexistent_field"]);

    expect(validateTemplateClient("{{{email}}}").valid).toBe(false);
    expect(validateTemplateClient("{{email}}}").valid).toBe(false);
    expect(validateTemplateClient("{{email}").valid).toBe(false);
    expect(validateTemplateClient("{email}").valid).toBe(false);
    expect(validateTemplateClient("{{email{{site}}}}").valid).toBe(false);
    expect(validateTemplateClient("{{email}}\n{{password}}").valid).toBe(false);
    expect(
      validateTemplateClient("{{email}}" + "-".repeat(MAX_LEDGER_TEMPLATE_LEN)).valid
    ).toBe(false);

    expect(ALLOWED_EXPORT_FIELDS).toContain("totp_code");
    expect(ALLOWED_EXPORT_FIELDS).toContain("profile_name");
  });

  it("serializes GET /api/ledger/assets query strings cleanly", () => {
    expect(buildLedgerAssetsQueryString({})).toBe("");
    expect(
      buildLedgerAssetsQueryString({
        site: "  github.com  ",
        status: "active",
        q: "alice",
        has_profile: true,
        has_totp: false,
        limit: 50,
        offset: 100,
      })
    ).toBe(
      "?site=github.com&status=active&q=alice&has_profile=true&has_totp=false&limit=50&offset=100"
    );
    expect(
      buildLedgerAssetsQueryString({
        site: "",
        has_profile: null,
        has_totp: undefined,
        offset: 0,
      })
    ).toBe("");
  });

  it("serializes POST export bodies without empty fields or leaked empty passwords", () => {
    const nonSecretBody = buildLedgerExportBody({
      asset_keys: [],
      site: "github.com",
      status: "active",
      q: "  ",
      template: "{{site}},{{email}}",
      format: "csv",
      include_header: true,
      password: "",
    });
    expect(nonSecretBody).toEqual({
      template: "{{site}},{{email}}",
      format: "csv",
      include_header: true,
      site: "github.com",
      status: "active",
    });
    expect("asset_keys" in nonSecretBody).toBe(false);
    expect("password" in nonSecretBody).toBe(false);

    const selectedSecretBody = buildLedgerExportBody({
      asset_keys: ["github.com::a@b.com", "github.com::a@b.com", "  "],
      has_profile: true,
      has_totp: true,
      template: "{{email}}----{{password}}",
      format: "text",
      include_header: false,
      password: "AdminPassword123!",
    });
    expect(selectedSecretBody).toEqual({
      template: "{{email}}----{{password}}",
      format: "text",
      include_header: false,
      asset_keys: ["github.com::a@b.com"],
      has_profile: true,
      has_totp: true,
      password: "AdminPassword123!",
    });
  });

  it("enforces security & i18n conventions in AssetLedgerView and LedgerExportDialog", () => {
    const vaultDir = path.resolve(__dirname, "../vault");
    const viewSrc = fs.readFileSync(path.join(vaultDir, "AssetLedgerView.tsx"), "utf8");
    const dialogSrc = fs.readFileSync(path.join(vaultDir, "LedgerExportDialog.tsx"), "utf8");

    // Uses bilingual() instead of modifying shared zh.ts/en.ts via tr()
    expect(viewSrc).toContain('from "@/i18n/locale"');
    expect(dialogSrc).toContain('from "@/i18n/locale"');
    expect(viewSrc).not.toMatch(/\btr\(/);
    expect(dialogSrc).not.toMatch(/\btr\(/);

    // Supports live TOTP via existing endpoint and password confirmation for secret exports
    expect(viewSrc).toContain("fetchLiveTotpCode");
    expect(viewSrc).toContain("LedgerExportDialog");
    expect(dialogSrc).toContain("previewLedgerExport");
    expect(dialogSrc).toContain("runLedgerExport");
    expect(dialogSrc).toContain('type={showPassword ? "text" : "password"}');
  });
});
