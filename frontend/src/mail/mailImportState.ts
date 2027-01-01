export const MAX_MAIL_IMPORT_FILE_BYTES = 25 * 1024 * 1024;
export const LARGE_TEXTAREA_THRESHOLD = 200_000;

export interface ImportFileState {
  names: string[];
  bytes: number;
  lines: number;
  largePayload: string | null;
  preview: string;
  /** Exact text written into the textarea when a small file was loaded. */
  loadedText: string;
  /** Whether the user edited the textarea after loading a small file. */
  manuallyEdited: boolean;
}

export interface ImportClearResult {
  nextFileState: ImportFileState | null;
  nextText: string;
  keptManualEdits: boolean;
}

/**
 * Resolve next state when clearing selected import file(s):
 * - Unmodified loaded file (small or large): clears file metadata, preview, AND textarea text.
 * - Manually edited small file: detaches file metadata while explicitly preserving user edits.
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
  if (fileState.largePayload !== null) {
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
 * Whether the import submit action can be triggered.
 */
export function canSubmitMailImport(state: {
  importing: boolean;
  importReading: boolean;
  importText: string;
  importFileState: ImportFileState | null;
}): boolean {
  if (state.importing || state.importReading) return false;
  return Boolean(state.importText.trim() || state.importFileState?.largePayload);
}
