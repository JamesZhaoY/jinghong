import type { EvidenceDocumentRef, EvidenceItem, EvidenceListResponse, EvidenceMode } from "@/lib/types";

export const EVIDENCE_PAGE_LIMIT = 50;
export const EVIDENCE_CONTENT_LIMIT = 8000;
export const MAX_EVIDENCE_SELECTION = 6;
export const EVIDENCE_MODES: EvidenceMode[] = ["auto", "index_first", "deep", "manual"];

const EVIDENCE_ID_RE = /^ev_[A-Za-z0-9]{8,40}$/;

export function isValidEvidenceId(id: unknown): id is string {
  return typeof id === "string" && EVIDENCE_ID_RE.test(id.trim());
}

export function normalizeEvidenceMode(value: unknown): EvidenceMode {
  return value === "index_first" || value === "deep" || value === "manual" || value === "auto"
    ? value
    : "auto";
}

export function modeRequiresSelection(mode: EvidenceMode): boolean {
  return mode === "manual" || mode === "deep";
}

export function canApplyEvidenceMode(mode: EvidenceMode, selectedCount: number): boolean {
  return !modeRequiresSelection(mode) || selectedCount > 0;
}

export function sanitizeEvidenceIds(value: unknown, limit = MAX_EVIDENCE_SELECTION): string[] {
  if (!Array.isArray(value)) return [];
  const out: string[] = [];
  for (const raw of value) {
    const id = typeof raw === "string" ? raw.trim() : "";
    if (!id || out.includes(id)) continue;
    out.push(id);
    if (out.length >= limit) break;
  }
  return out;
}

export function toggleEvidenceSelection(
  current: string[],
  id: string,
  limit = MAX_EVIDENCE_SELECTION,
): { ids: string[]; changed: boolean; reason?: "invalid" | "limit" } {
  const clean = (id || "").trim();
  if (!clean) return { ids: current, changed: false, reason: "invalid" };
  if (current.includes(clean)) {
    return { ids: current.filter((item) => item !== clean), changed: true };
  }
  if (current.length >= limit) {
    return { ids: current, changed: false, reason: "limit" };
  }
  return { ids: [...current, clean], changed: true };
}

export function readSelectedEvidenceIds(data: Pick<EvidenceListResponse, "selected_ids" | "evidence_ids">): string[] {
  const source = Array.isArray(data?.selected_ids) ? data.selected_ids : data?.evidence_ids;
  return sanitizeEvidenceIds(source);
}

export function evidenceMarker(id: string): string {
  return `[证据:${id}]`;
}

/** Append a citation marker without touching or sending the evidence body. */
export function appendEvidenceMarker(text: string, id: string): string {
  const clean = (id || "").trim();
  if (!clean) return text;
  const marker = evidenceMarker(clean);
  if (text.includes(marker)) return text;
  const trimmed = text.replace(/\s+$/, "");
  return trimmed ? `${trimmed} ${marker} ` : `${marker} `;
}

export function extractEvidenceMarkers(text: string): string[] {
  const regex = /\[证据:(ev_[A-Za-z0-9]{8,40})\]/g;
  const ids: string[] = [];
  let match: RegExpExecArray | null = null;
  while ((match = regex.exec(text)) !== null) {
    if (!ids.includes(match[1])) ids.push(match[1]);
  }
  return ids;
}

export function buildEvidenceQuery(params: {
  query?: string;
  kind?: string;
  limit?: number;
  offset?: number;
}): string {
  const search = new URLSearchParams();
  const query = (params.query ?? "").trim();
  if (query) search.set("query", query);
  const kind = (params.kind ?? "").trim();
  if (kind) search.set("kind", kind);
  const rawLimit = Number(params.limit);
  const rawOffset = Number(params.offset);
  const limit = Number.isFinite(rawLimit) ? Math.max(1, Math.floor(rawLimit)) : EVIDENCE_PAGE_LIMIT;
  const offset = Number.isFinite(rawOffset) ? Math.max(0, Math.floor(rawOffset)) : 0;
  search.set("limit", String(limit));
  search.set("offset", String(offset));
  return search.toString();
}

export function evidencePageInfo(total: number, offset: number, limit = EVIDENCE_PAGE_LIMIT) {
  const safeTotal = Number.isFinite(total) ? Math.max(0, Math.floor(total)) : 0;
  const safeLimit = Number.isFinite(limit) ? Math.max(1, Math.floor(limit)) : EVIDENCE_PAGE_LIMIT;
  const safeOffset = Number.isFinite(offset) ? Math.max(0, Math.floor(offset)) : 0;
  const from = safeTotal === 0 ? 0 : Math.min(safeTotal, safeOffset + 1);
  const to = Math.min(safeTotal, safeOffset + safeLimit);
  const page = Math.floor(safeOffset / safeLimit) + 1;
  const pageCount = Math.max(1, Math.ceil(safeTotal / safeLimit));
  return {
    from,
    to,
    page,
    pageCount,
    hasPrev: safeOffset > 0,
    hasNext: safeOffset + safeLimit < safeTotal,
  };
}

export function evidenceSummaryText(summary: unknown): string {
  if (summary == null) return "";
  if (typeof summary === "string") return summary;
  try {
    const text = JSON.stringify(summary);
    return text === "{}" ? "" : text;
  } catch {
    return String(summary);
  }
}

export function normalizeEvidenceDocuments(value: unknown): EvidenceDocumentRef[] {
  if (!Array.isArray(value)) return [];
  const out: EvidenceDocumentRef[] = [];
  for (const raw of value) {
    if (!raw || typeof raw !== "object") continue;
    const item = raw as Record<string, unknown>;
    const id = String(item.id ?? "").trim();
    if (!id || out.some((doc) => doc.id === id)) continue;
    out.push({ id, title: String(item.title ?? id) });
  }
  return out;
}

export function normalizeEvidenceItem(raw: unknown): EvidenceItem | null {
  if (!raw || typeof raw !== "object") return null;
  const item = raw as Record<string, unknown>;
  const evidenceId = String(item.evidence_id ?? item.id ?? "").trim();
  if (!evidenceId) return null;
  return {
    ...(item as unknown as EvidenceItem),
    evidence_id: evidenceId,
    documents: normalizeEvidenceDocuments(item.documents),
  };
}

export function normalizeEvidenceItems(value: unknown): EvidenceItem[] {
  if (!Array.isArray(value)) return [];
  const out: EvidenceItem[] = [];
  for (const raw of value) {
    const item = normalizeEvidenceItem(raw);
    if (item && !out.some((existing) => existing.evidence_id === item.evidence_id)) out.push(item);
  }
  return out;
}

export function normalizeEvidenceMemory(memory: unknown): { read_ids: string[]; recent_refs: string[] } {
  const obj = (memory && typeof memory === "object" ? memory : {}) as Record<string, unknown>;
  const read = Array.isArray(obj.read_ids)
    ? obj.read_ids.map((id) => String(id ?? "").trim()).filter(Boolean)
    : [];
  const recent = Array.isArray(obj.recent_refs)
    ? obj.recent_refs.map((id) => String(id ?? "").trim()).filter(Boolean)
    : [];
  return {
    read_ids: Array.from(new Set(read)),
    recent_refs: Array.from(new Set(recent)),
  };
}

export function readEvidenceContent(data: unknown): {
  content: string;
  totalChars: number;
  offset: number;
  nextOffset: number | null;
} {
  const obj = (data && typeof data === "object" ? data : {}) as Record<string, unknown>;
  const content = typeof obj.content === "string" ? obj.content : "";
  const rawTotal = Number(obj.total_chars);
  const totalChars = Number.isFinite(rawTotal) && rawTotal >= 0 ? rawTotal : content.length;
  const rawOffset = Number(obj.offset);
  const offset = Number.isFinite(rawOffset) && rawOffset >= 0 ? Math.floor(rawOffset) : 0;
  const rawNext = obj.next_offset;
  const nextNumber = Number(rawNext);
  const nextOffset =
    rawNext == null || rawNext === "" || !Number.isFinite(nextNumber) || nextNumber <= offset
      ? null
      : Math.floor(nextNumber);
  return { content, totalChars, offset, nextOffset };
}

export function mergeEvidenceDocuments(
  documents: EvidenceDocumentRef[] | undefined,
  doc: EvidenceDocumentRef,
  linked: boolean,
): EvidenceDocumentRef[] {
  const current = normalizeEvidenceDocuments(documents);
  if (linked) {
    return current.some((item) => item.id === doc.id) ? current : [...current, doc];
  }
  return current.filter((item) => item.id !== doc.id);
}
