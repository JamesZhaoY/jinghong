import { describe, expect, it } from "vitest";
import fs from "node:fs";
import path from "node:path";
import {
  buildImportFileState,
  buildImportRequestPayload,
  canSubmitMailImport,
  formatInvalidLineList,
  hasPartialImportFailure,
  inspectImportFile,
  resolveClearImportFile,
  resolveImportTextChange,
  type ImportFileState,
} from "@/mail/mailImportState";

function makeSmallFileState(text: string, overrides?: Partial<ImportFileState>): ImportFileState {
  const prepared = inspectImportFile("accounts.txt", text);
  return {
    names: ["accounts.txt"],
    bytes: prepared.bytes,
    lines: prepared.entries,
    files: [prepared],
    directFilesMode: false,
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

  it("clears large-file and multi-file payload and preview completely when clearing", () => {
    const preparedA = inspectImportFile("a.json", JSON.stringify([{ email: "a@outlook.com", client: "c", refreshToken: "r" }]));
    const preparedB = inspectImportFile("b.csv", "email,password,client_id,refresh_token\nb@outlook.com,p,c,r\n");
    const { fileState } = buildImportFileState([preparedA, preparedB]);

    expect(fileState.directFilesMode).toBe(true);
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

  it("guards MailImportDialog async reads with importReadSeqRef and disables drop/clear/input while importing", () => {
    const dialogPath = path.resolve(__dirname, "..", "mail/MailImportDialog.tsx");
    const viewPath = path.resolve(__dirname, "..", "mail/MailView.tsx");
    const src = fs.readFileSync(dialogPath, "utf8");
    const viewSrc = fs.readFileSync(viewPath, "utf8");

    expect(viewSrc).toContain("<MailImportDialog");
    expect(src).toContain("importReadSeqRef");
    expect(src).toContain("const seq = ++importReadSeqRef.current");
    expect(src).toContain("if (seq !== importReadSeqRef.current) return;");
    expect(src).toContain("disabled={importing}");
    expect(src).toContain("if (importing) return;");
    expect(src).toContain("canSubmitMailImport");
  });
});

describe("Mail import format inspection & multi-file separation (R3 P2-03)", () => {
  it("strips UTF-8 BOM and detects CSV, TSV, JSON array/object, corrupt JSON, and text accurately", () => {
    const csvFile = inspectImportFile(
      "accounts.csv",
      "\uFEFFemail,password,client_id,refresh_token\na@outlook.com,p,cid,rt\nb@outlook.com,p2,cid,rt2\n",
    );
    expect(csvFile.format).toBe("csv");
    expect(csvFile.entries).toBe(2);
    expect(csvFile.content.startsWith("\uFEFF")).toBe(false);
    expect(csvFile.warning).toBeUndefined();

    const tsvFile = inspectImportFile(
      "domain.tsv",
      "\uFEFFemail\tbase_url\tjwt\nu@dom.com\thttps://mail.dom.com\tjwt1\n",
    );
    expect(tsvFile.format).toBe("tsv");
    expect(tsvFile.entries).toBe(1);

    const jsonArr = inspectImportFile(
      "maildesk.json",
      '\uFEFF[{"email":"a@outlook.com","client":"c","refreshToken":"r"}]',
    );
    expect(jsonArr.format).toBe("json");
    expect(jsonArr.entries).toBe(1);
    expect(jsonArr.warning).toBeUndefined();

    const badJson = inspectImportFile("corrupt.json", "[{\"email\":");
    expect(badJson.format).toBe("json");
    expect(badJson.entries).toBe(0);
    expect(badJson.warning).toBeTruthy();
  });

  it("keeps mixed multi-file selections separated and sends per-file payloads instead of concatenating", () => {
    const fJson = inspectImportFile(
      "a.json",
      JSON.stringify([{ email: "a@outlook.com", client: "c1", refreshToken: "r1" }]),
    );
    const fCsv = inspectImportFile(
      "b.csv",
      "email,password,client_id,refresh_token\nb@outlook.com,pw,c2,r2\n",
    );
    const fTxt = inspectImportFile("c.txt", "c@outlook.com----pw----c3----r3\n");

    const { fileState, textareaText } = buildImportFileState([fJson, fCsv, fTxt]);
    expect(fileState.directFilesMode).toBe(true);
    expect(textareaText).toBe("");
    expect(fileState.files).toHaveLength(3);
    expect(fileState.lines).toBe(3);

    const req = buildImportRequestPayload(textareaText, fileState);
    expect(req.rawText).toBe("");
    expect(req.files).toHaveLength(3);
    expect(req.files?.map((f) => f.filename)).toEqual(["a.json", "b.csv", "c.txt"]);
  });

  it("sends single unmodified file via files[] to preserve extension hint, and switches to rawText after manual edit", () => {
    const csvText = "email,password,client_id,refresh_token\na@outlook.com,pw,c1,r1\n";
    const fCsv = inspectImportFile("list.csv", csvText);
    const { fileState, textareaText } = buildImportFileState([fCsv]);

    expect(fileState.directFilesMode).toBe(false);
    expect(textareaText).toBe(csvText);

    const untouchedReq = buildImportRequestPayload(textareaText, fileState);
    expect(untouchedReq.files).toEqual([{ filename: "list.csv", content: csvText }]);
    expect(untouchedReq.rawText).toBe("");

    const editedText = `${csvText}b@outlook.com,pw2,c2,r2\n`;
    const editedState = resolveImportTextChange(fileState, editedText);
    const editedReq = buildImportRequestPayload(editedText, editedState);
    expect(editedReq.files).toBeUndefined();
    expect(editedReq.rawText).toBe(editedText.trim());
  });

  it("aligns MailImportDialog file input accept list with supported formats (.txt/.json/.csv/.tsv)", () => {
    const dialogPath = path.resolve(__dirname, "..", "mail/MailImportDialog.tsx");
    const src = fs.readFileSync(dialogPath, "utf8");

    expect(src).toContain('accept=".txt,.json,.csv,.tsv,text/plain,application/json,text/csv,text/tab-separated-values"');
    expect(src).not.toContain(".log");
  });
});

describe("Mail import partial failure feedback retention (R4 P2-03)", () => {
  it("retains dialog feedback whenever invalid rows, conflicts, file errors, or zero imports occur", () => {
    expect(hasPartialImportFailure({ imported: 2, invalid_count: 0, invalid_lines: [], failed_files: [] })).toBe(false);

    // Partial invalid rows with empty failed_files MUST stay open with row-level feedback!
    expect(
      hasPartialImportFailure({
        imported: 1,
        invalid_count: 1,
        invalid_lines: ["bad.csv:2"],
        failed_files: [],
        file_results: [
          { filename: "good.csv", format: "csv", imported: 1, invalid_count: 0, invalid_lines: [] },
          { filename: "bad.csv", format: "csv", imported: 0, invalid_count: 1, invalid_lines: [2] },
        ],
      }),
    ).toBe(true);

    // Cross-type kind conflict retains feedback
    expect(
      hasPartialImportFailure({
        imported: 1,
        invalid_count: 0,
        conflict_count: 1,
        failed_files: [],
      }),
    ).toBe(true);

    // Zero imported retains feedback
    expect(hasPartialImportFailure({ imported: 0, invalid_count: 0, failed_files: [] })).toBe(true);
  });

  it("formats invalid line numbers compactly and wires per-file invalid_lines display in MailView", () => {
    expect(formatInvalidLineList([])).toBe("");
    expect(formatInvalidLineList([2, 5, 9])).toBe("2, 5, 9");
    expect(formatInvalidLineList([1, 2, 3, 4, 5], 3)).toBe("1, 2, 3 … (+2)");

    const dialogPath = path.resolve(__dirname, "..", "mail/MailImportDialog.tsx");
    const src = fs.readFileSync(dialogPath, "utf8");
    expect(src).toContain("hasPartialImportFailure(res)");
    expect(src).toContain("formatInvalidLineList(fr.invalid_lines)");
  });
});
