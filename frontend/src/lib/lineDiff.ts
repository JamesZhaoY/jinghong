export type DiffLineKind = "equal" | "add" | "remove";

export interface DiffLine {
  kind: DiffLineKind;
  text: string;
  oldLine: number | null;
  newLine: number | null;
}

export interface DiffHunk {
  oldStart: number;
  newStart: number;
  skippedBefore: number;
  lines: DiffLine[];
}

export interface LineDiffResult {
  lines: DiffLine[];
  hunks: DiffHunk[];
  trailingSkipped: number;
  hasCollapsed: boolean;
  added: number;
  removed: number;
  unchanged: number;
  identical: boolean;
  truncated: boolean;
}

export interface LineDiffOptions {
  contextLines?: number;
  maxMatrixCells?: number;
}

function splitLines(text: string): string[] {
  if (!text) return [];
  const normalized = text.replace(/\r\n/g, "\n").replace(/\r/g, "\n");
  return normalized.split("\n");
}

function buildHunks(
  lines: DiffLine[],
  contextLines: number,
): { hunks: DiffHunk[]; trailingSkipped: number; hasCollapsed: boolean } {
  if (!lines.length) return { hunks: [], trailingSkipped: 0, hasCollapsed: false };
  const changeIndices: number[] = [];
  for (let i = 0; i < lines.length; i += 1) {
    if (lines[i].kind !== "equal") changeIndices.push(i);
  }
  if (!changeIndices.length) return { hunks: [], trailingSkipped: 0, hasCollapsed: false };

  const ranges: Array<[number, number]> = [];
  for (const idx of changeIndices) {
    const start = Math.max(0, idx - contextLines);
    const end = Math.min(lines.length - 1, idx + contextLines);
    const prev = ranges[ranges.length - 1];
    if (prev && start <= prev[1] + 1) {
      prev[1] = Math.max(prev[1], end);
    } else {
      ranges.push([start, end]);
    }
  }

  const hunks: DiffHunk[] = [];
  let prevEnd = -1;
  let shownLines = 0;
  for (const [start, end] of ranges) {
    const slice = lines.slice(start, end + 1);
    shownLines += slice.length;
    const firstOld = slice.find((l) => l.oldLine !== null)?.oldLine ?? 1;
    const firstNew = slice.find((l) => l.newLine !== null)?.newLine ?? 1;
    hunks.push({
      oldStart: firstOld,
      newStart: firstNew,
      skippedBefore: prevEnd < 0 ? start : Math.max(0, start - prevEnd - 1),
      lines: slice,
    });
    prevEnd = end;
  }
  const trailingSkipped = Math.max(0, lines.length - 1 - prevEnd);
  return {
    hunks,
    trailingSkipped,
    hasCollapsed: shownLines < lines.length,
  };
}

/**
 * Pure zero-dependency line diff (prefix/suffix trimming + exact LCS DP with bounded fallback).
 */
export function computeLineDiff(
  oldText: string,
  newText: string,
  options?: LineDiffOptions,
): LineDiffResult {
  const contextLines = Math.max(0, options?.contextLines ?? 3);
  const maxMatrixCells = Math.max(10_000, options?.maxMatrixCells ?? 400_000);

  const oldLines = splitLines(oldText);
  const newLines = splitLines(newText);

  let prefix = 0;
  const minLen = Math.min(oldLines.length, newLines.length);
  while (prefix < minLen && oldLines[prefix] === newLines[prefix]) {
    prefix += 1;
  }

  let suffix = 0;
  while (
    suffix < oldLines.length - prefix &&
    suffix < newLines.length - prefix &&
    oldLines[oldLines.length - 1 - suffix] === newLines[newLines.length - 1 - suffix]
  ) {
    suffix += 1;
  }

  const midOld = oldLines.slice(prefix, oldLines.length - suffix);
  const midNew = newLines.slice(prefix, newLines.length - suffix);

  const ops: DiffLine[] = [];
  for (let i = 0; i < prefix; i += 1) {
    ops.push({ kind: "equal", text: oldLines[i], oldLine: i + 1, newLine: i + 1 });
  }

  let truncated = false;
  const m = midOld.length;
  const n = midNew.length;

  if (m === 0 && n > 0) {
    for (let j = 0; j < n; j += 1) {
      ops.push({ kind: "add", text: midNew[j], oldLine: null, newLine: prefix + j + 1 });
    }
  } else if (n === 0 && m > 0) {
    for (let i = 0; i < m; i += 1) {
      ops.push({ kind: "remove", text: midOld[i], oldLine: prefix + i + 1, newLine: null });
    }
  } else if (m > 0 && n > 0) {
    if (m * n <= maxMatrixCells) {
      const cols = n + 1;
      const dp = new Uint32Array((m + 1) * cols);
      for (let i = m - 1; i >= 0; i -= 1) {
        const rowOff = i * cols;
        const nextRowOff = (i + 1) * cols;
        const a = midOld[i];
        for (let j = n - 1; j >= 0; j -= 1) {
          if (a === midNew[j]) {
            dp[rowOff + j] = dp[nextRowOff + j + 1] + 1;
          } else {
            const down = dp[nextRowOff + j];
            const right = dp[rowOff + j + 1];
            dp[rowOff + j] = down >= right ? down : right;
          }
        }
      }
      let i = 0;
      let j = 0;
      while (i < m && j < n) {
        if (midOld[i] === midNew[j]) {
          ops.push({
            kind: "equal",
            text: midOld[i],
            oldLine: prefix + i + 1,
            newLine: prefix + j + 1,
          });
          i += 1;
          j += 1;
        } else if (dp[(i + 1) * cols + j] >= dp[i * cols + j + 1]) {
          ops.push({
            kind: "remove",
            text: midOld[i],
            oldLine: prefix + i + 1,
            newLine: null,
          });
          i += 1;
        } else {
          ops.push({
            kind: "add",
            text: midNew[j],
            oldLine: null,
            newLine: prefix + j + 1,
          });
          j += 1;
        }
      }
      while (i < m) {
        ops.push({ kind: "remove", text: midOld[i], oldLine: prefix + i + 1, newLine: null });
        i += 1;
      }
      while (j < n) {
        ops.push({ kind: "add", text: midNew[j], oldLine: null, newLine: prefix + j + 1 });
        j += 1;
      }
    } else {
      truncated = true;
      for (let i = 0; i < m; i += 1) {
        ops.push({ kind: "remove", text: midOld[i], oldLine: prefix + i + 1, newLine: null });
      }
      for (let j = 0; j < n; j += 1) {
        ops.push({ kind: "add", text: midNew[j], oldLine: null, newLine: prefix + j + 1 });
      }
    }
  }

  const oldSuffixStart = oldLines.length - suffix;
  const newSuffixStart = newLines.length - suffix;
  for (let k = 0; k < suffix; k += 1) {
    ops.push({
      kind: "equal",
      text: oldLines[oldSuffixStart + k],
      oldLine: oldSuffixStart + k + 1,
      newLine: newSuffixStart + k + 1,
    });
  }

  let added = 0;
  let removed = 0;
  let unchanged = 0;
  for (const line of ops) {
    if (line.kind === "add") added += 1;
    else if (line.kind === "remove") removed += 1;
    else unchanged += 1;
  }

  const { hunks, trailingSkipped, hasCollapsed } = buildHunks(ops, contextLines);
  return {
    lines: ops,
    hunks,
    trailingSkipped,
    hasCollapsed,
    added,
    removed,
    unchanged,
    identical: added === 0 && removed === 0,
    truncated,
  };
}
