import { describe, expect, it } from "vitest";
import fs from "node:fs";
import path from "node:path";
import {
  canSubmitMailImport,
  resolveClearImportFile,
  resolveImportTextChange,
  type ImportFileState,
} from "@/mail/mailImportState";

function makeSmallFileState(text: string, overrides?: Partial<ImportFileState>): ImportFileState {
  return {
    names: ["accounts.txt"],
    bytes: text.length,
    lines: 1,
    largePayload: null,
    preview: "",
    loadedText: text,
    manuallyEdited: false,
    ...overrides,
  };
}

describe("Mail import file clear & async read guards (R3 P2-01, P2-02)", () => {
  it("clears textarea content and disables submit when clearing an unmodified regular file", () => {
    const text = "a@outlook.com----pass----cid----rtok";
    const fileState = makeSmallFileState(text);

    expect(
      canSubmitMailImport({
        importing: false,
        importReading: false,
        importText: text,
        importFileState: fileState,
      }),
    ).toBe(true);

    const cleared = resolveClearImportFile(fileState, text);
    expect(cleared).toEqual({
      nextFileState: null,
      nextText: "",
      keptManualEdits: false,
    });
    expect(
      canSubmitMailImport({
        importing: false,
        importReading: false,
        importText: cleared.nextText,
        importFileState: cleared.nextFileState,
      }),
    ).toBe(false);
  });

  it("clears large-file payload and preview completely when clearing a large file", () => {
    const fileState: ImportFileState = {
      names: ["bulk.txt"],
      bytes: 500_000,
      lines: 5000,
      largePayload: "a@outlook.com----pass----cid----rtok\n".repeat(100),
      preview: "a@outlook.com----pass----cid----rtok",
      loadedText: "",
      manuallyEdited: false,
    };

    const cleared = resolveClearImportFile(fileState, "");
    expect(cleared).toEqual({
      nextFileState: null,
      nextText: "",
      keptManualEdits: false,
    });
  });

  it("preserves manually edited content with explicit flag when clearing file selection, unless forceClearText is set", () => {
    const original = "a@outlook.com----pass----cid----rtok";
    const edited = `${original}\nb@outlook.com----pass2----cid2----rtok2`;
    const initial = makeSmallFileState(original);

    const afterEdit = resolveImportTextChange(initial, edited);
    expect(afterEdit?.manuallyEdited).toBe(true);

    const clearedKeepEdits = resolveClearImportFile(afterEdit, edited);
    expect(clearedKeepEdits).toEqual({
      nextFileState: null,
      nextText: edited,
      keptManualEdits: true,
    });

    const forced = resolveClearImportFile(afterEdit, edited, { forceClearText: true });
    expect(forced).toEqual({
      nextFileState: null,
      nextText: "",
      keptManualEdits: false,
    });

    // Reverting text back to loadedText marks file unmodified again so clear wipes text.
    const reverted = resolveImportTextChange(afterEdit, original);
    expect(reverted?.manuallyEdited).toBe(false);
    expect(resolveClearImportFile(reverted, original)).toEqual({
      nextFileState: null,
      nextText: "",
      keptManualEdits: false,
    });
  });

  it("disables submit during file reading and while importing", () => {
    const text = "a@outlook.com----pass----cid----rtok";
    expect(
      canSubmitMailImport({
        importing: false,
        importReading: true,
        importText: text,
        importFileState: makeSmallFileState(text),
      }),
    ).toBe(false);
    expect(
      canSubmitMailImport({
        importing: true,
        importReading: false,
        importText: text,
        importFileState: makeSmallFileState(text),
      }),
    ).toBe(false);
  });

  it("guards MailView async reads with importReadSeqRef and disables drop/clear/input while importing", () => {
    const viewPath = path.resolve(__dirname, "..", "mail/MailView.tsx");
    const src = fs.readFileSync(viewPath, "utf8");

    expect(src).toContain("importReadSeqRef");
    expect(src).toContain("const seq = ++importReadSeqRef.current");
    expect(src).toContain("if (seq !== importReadSeqRef.current) return;");
    expect(src).toContain("disabled={importing}");
    expect(src).toContain("if (importing) return;");
    expect(src).toContain("canSubmitMailImport");
  });
});
