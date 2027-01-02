import { get, post } from "@/lib/api";

export type NetworkMethodFilter = "ALL" | "GET" | "POST" | "PUT" | "DELETE" | "PATCH";
export type NetworkStatusBucket = "ALL" | "2xx" | "3xx" | "4xx" | "5xx";
export type NetworkSnippetFormat = "curl" | "httpx";

export interface NetworkTokenOrigin {
  target: string;
  origin_entry_index: number;
  origin_url: string;
  origin_method: string;
  found_in: string;
}

export interface NetworkEntrySummary {
  entry_index: number;
  method: string;
  url: string;
  host: string;
  path: string;
  status: number;
  mime_type: string;
  resource_type: string;
  time_ms: number;
  size: number;
  request_body_size: number;
  has_request_body: boolean;
  has_auth: boolean;
  redacted: boolean;
}

export interface NetworkEntryDetail extends NetworkEntrySummary {
  request_headers: Record<string, string>;
  response_headers: Record<string, string>;
  cookies: Record<string, string>;
  request_body: string;
  response_body: string;
  token_origins: NetworkTokenOrigin[];
  started_at?: string;
}

export interface NetworkListResponse {
  active: boolean;
  session_id: string;
  total: number;
  total_captured: number;
  entries: NetworkEntrySummary[];
  detail: NetworkEntryDetail | null;
  message: string;
}

export interface NetworkSnippetResponse {
  format: NetworkSnippetFormat;
  snippet: string;
  summary: {
    entry_index: number;
    method: string;
    url: string;
    status: number;
    mime_type: string;
    resource_type: string;
  };
}

export interface NetworkReversePromptResponse {
  prompt: string;
  summary: string;
  url: string;
  method: string;
  status: number;
  entry_index: number;
}

export interface FetchLiveNetworkParams {
  sessionId?: string;
  runId?: string;
  browserId?: string;
  q?: string;
  method?: string;
  statusCode?: number;
  bodyQ?: string;
  skipStatic?: boolean;
  resourceType?: string;
  limit?: number;
  entryIndex?: number;
}

export interface NetworkSessionTarget {
  sessionId?: string;
  runId?: string;
  browserId?: string;
}

function asRecord(value: unknown): Record<string, unknown> {
  return value && typeof value === "object" && !Array.isArray(value)
    ? (value as Record<string, unknown>)
    : {};
}

function asStringMap(value: unknown): Record<string, string> {
  const obj = asRecord(value);
  const out: Record<string, string> = {};
  for (const [k, v] of Object.entries(obj)) {
    const key = String(k ?? "").trim();
    if (!key) continue;
    out[key] = v == null ? "" : String(v);
  }
  return out;
}

function safeParseUrlParts(url: string): { host: string; path: string } {
  if (!url) return { host: "", path: "/" };
  try {
    const parsed = new URL(url);
    const rawSearch = (parsed.search || "").replace(/%3CREDACTED%3E/gi, "<REDACTED>");
    return {
      host: parsed.hostname || "",
      path: `${parsed.pathname || "/"}${rawSearch}`,
    };
  } catch {
    return { host: "", path: url };
  }
}

export function clampNetworkLimit(limit?: number): number {
  if (typeof limit !== "number" || !Number.isFinite(limit)) return 60;
  return Math.max(1, Math.min(Math.floor(limit), 200));
}

export function buildNetworkQuery(params: FetchLiveNetworkParams): string {
  const sp = new URLSearchParams();
  const sid = (params.sessionId ?? "").trim();
  const rid = (params.runId ?? "").trim();
  const bid = (params.browserId ?? "").trim();

  if (sid) sp.set("session_id", sid);
  else if (rid) sp.set("run_id", rid);
  if (bid) sp.set("browser_id", bid);

  const q = (params.q ?? "").trim();
  if (q) sp.set("q", q);

  const method = (params.method ?? "").trim().toUpperCase();
  if (method && method !== "ALL") sp.set("method", method);

  if (typeof params.statusCode === "number" && Number.isFinite(params.statusCode) && params.statusCode > 0) {
    sp.set("status_code", String(Math.floor(params.statusCode)));
  }

  const bodyQ = (params.bodyQ ?? "").trim();
  if (bodyQ) sp.set("body_q", bodyQ);

  if (typeof params.skipStatic === "boolean") {
    sp.set("skip_static", params.skipStatic ? "true" : "false");
  }

  const rt = (params.resourceType ?? "").trim().toLowerCase();
  if (rt && rt !== "all") sp.set("resource_type", rt);

  if (typeof params.limit === "number" && Number.isFinite(params.limit)) {
    sp.set("limit", String(clampNetworkLimit(params.limit)));
  }

  if (typeof params.entryIndex === "number" && Number.isFinite(params.entryIndex) && params.entryIndex >= 0) {
    sp.set("entry_index", String(Math.floor(params.entryIndex)));
  }

  return sp.toString();
}

export function matchesStatusBucket(status: number, bucket: NetworkStatusBucket): boolean {
  if (bucket === "ALL") return true;
  if (!Number.isFinite(status) || status <= 0) return false;
  switch (bucket) {
    case "2xx":
      return status >= 200 && status < 300;
    case "3xx":
      return status >= 300 && status < 400;
    case "4xx":
      return status >= 400 && status < 500;
    case "5xx":
      return status >= 500 && status < 600;
    default:
      return true;
  }
}

export function filterNetworkEntries(
  entries: NetworkEntrySummary[],
  opts: {
    statusBucket?: NetworkStatusBucket;
    method?: NetworkMethodFilter | string;
    query?: string;
  } = {},
): NetworkEntrySummary[] {
  const bucket = opts.statusBucket ?? "ALL";
  const method = (opts.method ?? "ALL").trim().toUpperCase();
  const query = (opts.query ?? "").trim().toLowerCase();

  return entries.filter((entry) => {
    if (!matchesStatusBucket(entry.status, bucket)) return false;
    if (method && method !== "ALL" && entry.method.toUpperCase() !== method) return false;
    if (query) {
      const haystack = `${entry.method} ${entry.url} ${entry.host} ${entry.path} ${entry.mime_type} ${entry.resource_type} ${entry.status}`.toLowerCase();
      if (!haystack.includes(query)) return false;
    }
    return true;
  });
}

export function normalizeNetworkEntrySummary(raw: unknown): NetworkEntrySummary {
  const obj = asRecord(raw);
  const url = String(obj.url ?? "");
  const fallbackParts = safeParseUrlParts(url);
  const host = String(obj.host ?? "") || fallbackParts.host;
  const path = String(obj.path ?? "") || fallbackParts.path;
  const entryIndex = Number(obj.entry_index ?? 0);
  const status = Number(obj.status ?? 0);
  const timeMs = Number(obj.time_ms ?? 0);
  const size = Number(obj.size ?? 0);
  const reqBodySize = Number(obj.request_body_size ?? 0);

  return {
    entry_index: Number.isFinite(entryIndex) ? Math.max(0, Math.floor(entryIndex)) : 0,
    method: String(obj.method ?? "GET").trim().toUpperCase() || "GET",
    url,
    host,
    path,
    status: Number.isFinite(status) ? Math.max(0, Math.floor(status)) : 0,
    mime_type: String(obj.mime_type ?? ""),
    resource_type: String(obj.resource_type ?? "other") || "other",
    time_ms: Number.isFinite(timeMs) ? Math.max(0, timeMs) : 0,
    size: Number.isFinite(size) ? Math.max(0, Math.floor(size)) : 0,
    request_body_size: Number.isFinite(reqBodySize) ? Math.max(0, Math.floor(reqBodySize)) : 0,
    has_request_body: Boolean(obj.has_request_body ?? reqBodySize > 0),
    has_auth: Boolean(obj.has_auth),
    redacted: obj.redacted !== false,
  };
}

export function normalizeNetworkEntryDetail(raw: unknown): NetworkEntryDetail | null {
  if (!raw || typeof raw !== "object" || Array.isArray(raw)) return null;
  const obj = raw as Record<string, unknown>;
  const summary = normalizeNetworkEntrySummary(obj);
  const rawOrigins = Array.isArray(obj.token_origins) ? obj.token_origins : [];
  const tokenOrigins: NetworkTokenOrigin[] = rawOrigins
    .filter((item): item is Record<string, unknown> => Boolean(item && typeof item === "object" && !Array.isArray(item)))
    .map((item) => ({
      target: String(item.target ?? ""),
      origin_entry_index: Number.isFinite(Number(item.origin_entry_index))
        ? Math.max(0, Math.floor(Number(item.origin_entry_index)))
        : 0,
      origin_url: String(item.origin_url ?? ""),
      origin_method: String(item.origin_method ?? "GET").toUpperCase(),
      found_in: String(item.found_in ?? ""),
    }));

  return {
    ...summary,
    request_headers: asStringMap(obj.request_headers),
    response_headers: asStringMap(obj.response_headers),
    cookies: asStringMap(obj.cookies),
    request_body: String(obj.request_body ?? ""),
    response_body: String(obj.response_body ?? ""),
    token_origins: tokenOrigins,
    started_at: obj.started_at ? String(obj.started_at) : undefined,
  };
}

export function normalizeNetworkListResponse(raw: unknown): NetworkListResponse {
  const obj = asRecord(raw);
  const rawEntries = Array.isArray(obj.entries) ? obj.entries : [];
  const entries = rawEntries.map((item) => normalizeNetworkEntrySummary(item));
  const total = Number.isFinite(Number(obj.total)) ? Math.max(0, Math.floor(Number(obj.total))) : entries.length;
  const totalCaptured = Number.isFinite(Number(obj.total_captured))
    ? Math.max(0, Math.floor(Number(obj.total_captured)))
    : total;

  return {
    active: Boolean(obj.active),
    session_id: String(obj.session_id ?? ""),
    total,
    total_captured: totalCaptured,
    entries,
    detail: normalizeNetworkEntryDetail(obj.detail),
    message: String(obj.message ?? ""),
  };
}

export async function fetchLiveNetwork(
  params: FetchLiveNetworkParams,
  signal?: AbortSignal,
): Promise<NetworkListResponse> {
  const qs = buildNetworkQuery(params);
  const data = await get<unknown>(`/api/browser/network${qs ? `?${qs}` : ""}`, signal);
  return normalizeNetworkListResponse(data);
}

export async function fetchNetworkDetail(
  params: NetworkSessionTarget & { entryIndex: number },
  signal?: AbortSignal,
): Promise<NetworkEntryDetail | null> {
  const res = await fetchLiveNetwork(
    {
      sessionId: params.sessionId,
      runId: params.runId,
      browserId: params.browserId,
      entryIndex: params.entryIndex,
      skipStatic: false,
      limit: 1,
    },
    signal,
  );
  return res.detail;
}

export async function exportNetworkSnippet(
  params: NetworkSessionTarget & { entryIndex: number; format: NetworkSnippetFormat },
): Promise<NetworkSnippetResponse> {
  const body: Record<string, unknown> = {
    entry_index: params.entryIndex,
    format: params.format,
  };
  if (params.sessionId) body.session_id = params.sessionId;
  else if (params.runId) body.run_id = params.runId;
  if (params.browserId) body.browser_id = params.browserId;

  const data = await post<Record<string, unknown>>("/api/browser/network/export-snippet", body);
  const summary = asRecord(data?.summary);
  return {
    format: data?.format === "httpx" ? "httpx" : "curl",
    snippet: String(data?.snippet ?? ""),
    summary: {
      entry_index: Number(summary.entry_index ?? params.entryIndex),
      method: String(summary.method ?? "GET").toUpperCase(),
      url: String(summary.url ?? ""),
      status: Number(summary.status ?? 0),
      mime_type: String(summary.mime_type ?? ""),
      resource_type: String(summary.resource_type ?? "other"),
    },
  };
}

export async function buildReversePrompt(
  params: NetworkSessionTarget & { entryIndex: number; goal?: string },
): Promise<NetworkReversePromptResponse> {
  const body: Record<string, unknown> = {
    entry_index: params.entryIndex,
  };
  if (params.sessionId) body.session_id = params.sessionId;
  else if (params.runId) body.run_id = params.runId;
  if (params.browserId) body.browser_id = params.browserId;
  if (params.goal?.trim()) body.goal = params.goal.trim();

  const data = await post<Record<string, unknown>>("/api/browser/network/reverse-prompt", body);
  return {
    prompt: String(data?.prompt ?? ""),
    summary: String(data?.summary ?? ""),
    url: String(data?.url ?? ""),
    method: String(data?.method ?? "GET").toUpperCase(),
    status: Number(data?.status ?? 0),
    entry_index: Number(data?.entry_index ?? params.entryIndex),
  };
}
