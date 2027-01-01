import type { MailImportFileItem, MailImportResponse } from "./mailApi";

export const MAX_MAIL_IMPORT_FILE_BYTES = 25 * 1024 * 1024;
export const LARGE_TEXTAREA_THRESHOLD = 200_000;

export type MailImportFormat = "json" | "csv" | "tsv" | "text";

export interface PreparedImportFile {
  filename: string;
  content: string;
  bytes: number;
  format: MailImportFormat;
  entries: number;
  warning?: string;
}

export interface ImportFileState {
  names: string[];
  bytes: number;
  lines: number;
  files: PreparedImportFile[];
  /** True when multi-file mode or large payload bypasses the editable textarea. */
  directFilesMode: boolean;
  /** Retained for backwards-compatible large-file preview display. */
  largePayload: string | null;
  preview: string;
  /** Exact text written into the textarea when a single small file was loaded. */
  loadedText: string;
  /** Whether the user edited the textarea after loading a single small file. */
  manuallyEdited: boolean;
}

export interface ImportClearResult {
  nextFileState: ImportFileState | null;
  nextText: string;
  keptManualEdits: boolean;
}

const KNOWN_HEADER_TOKENS = new Set([
  "email",
  "mail",
  "emailaddress",
  "mailaddress",
  "address",
  "account",
  "username",
  "user",
  "alias",
  "password",
  "pwd",
  "pass",
  "passwd",
  "clientid",
  "client",
  "appid",
  "applicationid",
  "refreshtoken",
  "refresh",
  "token",
  "rtoken",
  "scope",
  "oauthscope",
  "pickupurl",
  "pickup",
  "baseurl",
  "workerurl",
  "worker",
  "apiurl",
  "endpoint",
  "url",
  "jwt",
  "cfjwt",
  "sitepassword",
  "sitepwd",
  "masteremail",
  "master",
  "icloudmaster",
  "apppassword",
  "apppwd",
  "label",
  "remark",
  "note",
  "kind",
  "type",
  "provider",
  "source",
]);

function normalizeHeaderCell(cell: string): string {
  return cell.replace(/^\uFEFF/, "").trim().replace(/^["']|["']$/g, "").toLowerCase().replace(/[\s_-]+/g, "");
}

function looksLikeTableHeader(firstLine: string, delimiter: "," | "\t"): boolean {
  if (!firstLine || firstLine.includes("----")) return false;
  const cells = firstLine.split(delimiter).map(normalizeHeaderCell).filter(Boolean);
  if (cells.length === 0) return false;
  if (cells.some((c) => c.includes("@") || c.startsWith("http://") || c.startsWith("https://"))) {
    return false;
  }
  const hasEmail = cells.some((c) =>
    ["email", "mail", "emailaddress", "mailaddress", "address", "account", "username", "user", "alias"].includes(c),
  );
  if (!hasEmail) return false;
  if (cells.length === 1) return true;
  const recognized = cells.filter((c) => KNOWN_HEADER_TOKENS.has(c)).length;
  return recognized >= 2;
}

/**
 * Inspect a single uploaded file (stripping UTF-8 BOM) without concatenating across files.
 */
export function inspectImportFile(
  filename: string,
  rawContent: string,
  explicitBytes?: number,
): PreparedImportFile {
  const cleaned = rawContent.replace(/^\uFEFF/, "");
  const trimmed = cleaned.trim();
  const bytes = explicitBytes ?? new TextEncoder().encode(cleaned).length;
  const ext = filename.includes(".") ? filename.slice(filename.lastIndexOf(".") + 1).toLowerCase() : "";

  if (!trimmed) {
    const emptyFmt: MailImportFormat = ext === "json" || ext === "csv" || ext === "tsv" ? ext : "text";
    return {
      filename,
      content: cleaned,
      bytes,
      format: emptyFmt,
      entries: 0,
      warning: "文件内容为空",
    };
  }

  // 1. JSON
  if (ext === "json" || trimmed.startsWith("[") || trimmed.startsWith("{")) {
    try {
      const parsed: unknown = JSON.parse(trimmed);
      if (Array.isArray(parsed)) {
        return {
          filename,
          content: cleaned,
          bytes,
          format: "json",
          entries: parsed.length,
          warning: parsed.length === 0 ? "JSON 数组中没有账号记录" : undefined,
        };
      }
      if (parsed && typeof parsed === "object") {
        const obj = parsed as Record<string, unknown>;
        if (Array.isArray(obj.accounts)) {
          return {
            filename,
            content: cleaned,
            bytes,
            format: "json",
            entries: obj.accounts.length,
            warning: obj.accounts.length === 0 ? "accounts 数组中没有账号记录" : undefined,
          };
        }
        if (Array.isArray(obj.items)) {
          return {
            filename,
            content: cleaned,
            bytes,
            format: "json",
            entries: obj.items.length,
            warning: obj.items.length === 0 ? "items 数组中没有账号记录" : undefined,
          };
        }
        if (typeof obj.email === "string") {
          return {
            filename,
            content: cleaned,
            bytes,
            format: "json",
            entries: 1,
          };
        }
      }
      return {
        filename,
        content: cleaned,
        bytes,
        format: "json",
        entries: 0,
        warning: "JSON 根节点需为账号数组或包含 accounts/items 数组的对象",
      };
    } catch {
      return {
        filename,
        content: cleaned,
        bytes,
        format: "json",
        entries: 0,
        warning: "JSON 语法错误，提交时将报告该文件解析失败",
      };
    }
  }

  // 2. CSV / TSV / Text
  const dataLines = cleaned
    .split(/\r?\n/)
    .map((l) => l.trim())
    .filter((l) => l && !l.startsWith("#"));
  const firstLine = dataLines[0] ?? "";

  let format: MailImportFormat = "text";
  let delimiter: "," | "\t" | null = null;
  if (ext === "tsv" && (!firstLine.includes("----") || firstLine.includes("\t"))) {
    format = "tsv";
    delimiter = "\t";
  } else if (ext === "csv" && (!firstLine.includes("----") || firstLine.includes(","))) {
    format = "csv";
    delimiter = ",";
  } else if (firstLine.includes("\t") && looksLikeTableHeader(firstLine, "\t")) {
    format = "tsv";
    delimiter = "\t";
  } else if (firstLine.includes(",") && looksLikeTableHeader(firstLine, ",")) {
    format = "csv";
    delimiter = ",";
  }

  let entries = dataLines.length;
  if (delimiter && looksLikeTableHeader(firstLine, delimiter)) {
    entries = Math.max(0, dataLines.length - 1);
  }

  return {
    filename,
    content: cleaned,
    bytes,
    format,
    entries,
  };
}

/**
 * Build unified ImportFileState from one or more prepared files without corrupting mixed formats.
 */
export function buildImportFileState(preparedFiles: PreparedImportFile[]): {
  fileState: ImportFileState;
  textareaText: string;
} {
  const names = preparedFiles.map((f) => f.filename);
  const totalBytes = preparedFiles.reduce((acc, f) => acc + f.bytes, 0);
  const totalLines = preparedFiles.reduce((acc, f) => acc + f.entries, 0);
  const single = preparedFiles.length === 1 ? preparedFiles[0] : null;
  const isLargeSingle = Boolean(single && single.content.length > LARGE_TEXTAREA_THRESHOLD);
  const isMultiFile = preparedFiles.length > 1;
  const directFilesMode = isMultiFile || isLargeSingle;

  if (directFilesMode) {
    const firstNonEmpty = preparedFiles.find((f) => f.content.trim()) ?? preparedFiles[0];
    const previewLines = (firstNonEmpty?.content ?? "").split(/\r?\n/).slice(0, 10).join("\n");
    return {
      fileState: {
        names,
        bytes: totalBytes,
        lines: totalLines,
        files: preparedFiles,
        directFilesMode: true,
        largePayload: isLargeSingle ? (single?.content ?? "") : null,
        preview: previewLines.slice(0, 1400),
        loadedText: "",
        manuallyEdited: false,
      },
      textareaText: "",
    };
  }

  const singleContent = single?.content ?? "";
  return {
    fileState: {
      names,
      bytes: totalBytes,
      lines: totalLines,
      files: preparedFiles,
      directFilesMode: false,
      largePayload: null,
      preview: "",
      loadedText: singleContent,
      manuallyEdited: false,
    },
    textareaText: singleContent,
  };
}

/**
 * Resolve next state when clearing selected import file(s):
 * - Unmodified loaded file (single, multi-file, or large): clears file metadata, preview, AND textarea text.
 * - Manually edited single file: detaches file metadata while explicitly preserving user edits.
 * - `forceClearText`: clears both metadata and text unconditionally (e.g. after successful import).
 */
export function resolveClearImportFile(
  fileState: ImportFileState | null,
  currentText: string,
  options?: { forceClearText?: boolean },
): ImportClearResult {
  if (options?.forceClearText) {
    return { nextFileState: null, nextText: "", keptManualEdits: false };
  }
  if (!fileState) {
    return { nextFileState: null, nextText: currentText, keptManualEdits: false };
  }
  if (fileState.directFilesMode || fileState.largePayload !== null) {
    return { nextFileState: null, nextText: "", keptManualEdits: false };
  }
  const hasManualEdits = fileState.manuallyEdited && currentText !== fileState.loadedText;
  if (hasManualEdits && currentText.trim().length > 0) {
    return { nextFileState: null, nextText: currentText, keptManualEdits: true };
  }
  return { nextFileState: null, nextText: "", keptManualEdits: false };
}

/**
 * Resolve next file state when the user edits the import textarea.
 */
export function resolveImportTextChange(
  fileState: ImportFileState | null,
  nextText: string,
): ImportFileState | null {
  if (!fileState) return null;
  if (!nextText.trim()) return null;
  const manuallyEdited = nextText !== fileState.loadedText;
  if (manuallyEdited === fileState.manuallyEdited) return fileState;
  return { ...fileState, manuallyEdited };
}

/**
 * Build the API request payload: unmodified selected file(s) are sent per-file via `files[]`;
 * manually edited or pasted content is sent via `rawText`.
 */
export function buildImportRequestPayload(
  importText: string,
  importFileState: ImportFileState | null,
): { rawText: string; files?: MailImportFileItem[] } {
  if (importFileState && importFileState.files.length > 0 && !importFileState.manuallyEdited) {
    return {
      rawText: "",
      files: importFileState.files.map((f) => ({
        filename: f.filename,
        content: f.content,
      })),
    };
  }
  return {
    rawText: importText.trim(),
    files: undefined,
  };
}

/**
 * Whether the import submit action can be triggered.
 */
export function canSubmitMailImport(state: {
  importing: boolean;
  importReading: boolean;
  importText: string;
  importFileState: ImportFileState | null;
}): boolean {
  if (state.importing || state.importReading) return false;
  return Boolean(
    state.importText.trim() ||
      (state.importFileState && (state.importFileState.files.length > 0 || state.importFileState.largePayload)),
  );
}

/**
 * Determine whether an import response contains any failure, invalid row, kind conflict,
 * or zero-imported outcome that should keep the import dialog open with detailed feedback (R4 P2-03).
 */
export function hasPartialImportFailure(res: MailImportResponse): boolean {
  const imported = res.imported ?? 0;
  const invalidCount = res.invalid_count ?? (res.invalid_lines?.length ?? 0);
  const failedFilesCount = res.failed_files?.length ?? 0;
  const conflictCount = res.conflict_count ?? (res.conflicts?.length ?? 0);
  const hasTopError = Boolean(res.error && res.error.trim());
  const hasFileInvalid = Boolean(
    res.file_results?.some(
      (fr) => Boolean(fr.error) || fr.invalid_count > 0 || (fr.invalid_lines?.length ?? 0) > 0 || (fr.conflict_count ?? 0) > 0,
    ),
  );
  return failedFilesCount > 0 || invalidCount > 0 || conflictCount > 0 || hasTopError || hasFileInvalid || imported === 0;
}

/**
 * Format a compact list of 1-based invalid line numbers / tokens for inline diagnostic display.
 */
export function formatInvalidLineList(lines: readonly (string | number)[] | undefined, maxShow = 8): string {
  if (!lines || lines.length === 0) return "";
  const shown = lines.slice(0, maxShow).map((item) => String(item));
  const suffix = lines.length > maxShow ? ` … (+${lines.length - maxShow})` : "";
  return `${shown.join(", ")}${suffix}`;
}
