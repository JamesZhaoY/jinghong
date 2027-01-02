import { apiBlob, get, post, put } from "@/lib/api";
import type { SourceScript } from "@/lib/types";

export interface CronPreviewResponse {
  valid: boolean;
  normalized: string;
  description: string;
  next_runs: number[];
  tz_name?: string;
  error?: string;
}

export interface SourceCronState {
  source_id: string;
  enabled: boolean;
  cron_expr: string;
  tz_name: string;
  interval_min: number;
  next_run_at: number;
  last_scheduled_at: number;
}

export interface SourceCronUpdatePayload {
  enabled: boolean;
  cron_expr?: string;
  tz_name?: string;
  interval_min?: number;
  params?: Record<string, unknown>;
}

export type SourceScriptWithCron = SourceScript & {
  schedule_cron?: string;
  schedule_tz?: string;
};

export type SourceBatchJobStatus =
  | "queued"
  | "running"
  | "completed"
  | "partial"
  | "failed"
  | "cancelled"
  | string;

export type SourceBatchItemStatus =
  | "pending"
  | "running"
  | "succeeded"
  | "failed"
  | "cancelled"
  | string;

export interface SourceBatchJob {
  id: string;
  source_id: string;
  source_title: string;
  site: string;
  status: SourceBatchJobStatus;
  concurrency: number;
  total_items: number;
  completed_items: number;
  succeeded_items: number;
  failed_items: number;
  cancelled_items: number;
  use_proxy: boolean;
  proxy_region: string;
  use_mail: boolean;
  mail_provider: string;
  mail_domain: string;
  auto_save_vault: boolean;
  created_at: number;
  started_at: number;
  ended_at: number;
  error_message: string;
}

export interface SourceBatchItem {
  id: string;
  job_id: string;
  idx: number;
  label: string;
  params: Record<string, unknown>;
  mail_email: string;
  status: SourceBatchItemStatus;
  exec_id: string;
  exit_code: number | null;
  error_message: string;
  outputs: Array<Record<string, unknown> | unknown>;
  started_at: number;
  ended_at: number;
  duration_ms: number;
}

export interface SourceBatchItemInput {
  label?: string;
  params?: Record<string, unknown>;
  mail_email?: string;
}

export interface SourceBatchMailAutoSelect {
  count: number;
  tag?: string;
  provider?: string;
  exclude_site?: string | boolean;
  site?: string;
  domain?: string;
}

export interface SourceBatchCreatePayload {
  concurrency?: number;
  items?: SourceBatchItemInput[];
  mail_auto_select?: SourceBatchMailAutoSelect;
  base_params?: Record<string, unknown>;
  use_proxy?: boolean;
  proxy_region?: string;
  use_mail?: boolean;
  mail_provider?: string;
  mail_domain?: string;
  auto_save_vault?: boolean;
  timeout_sec?: number;
}

export function previewSourceCron(
  cronExpr: string,
  tzName = "UTC",
  count = 5,
): Promise<CronPreviewResponse> {
  return post<CronPreviewResponse>("/api/sources/cron/preview", {
    cron_expr: cronExpr,
    tz_name: tzName,
    count,
  });
}

export function getSourceCron(
  sourceId: string,
  signal?: AbortSignal,
): Promise<{ cron: SourceCronState }> {
  return get<{ cron: SourceCronState }>(
    `/api/sources/${encodeURIComponent(sourceId)}/cron`,
    signal,
  );
}

export function updateSourceCron(
  sourceId: string,
  payload: SourceCronUpdatePayload,
): Promise<{ source: SourceScriptWithCron }> {
  return put<{ source: SourceScriptWithCron }>(
    `/api/sources/${encodeURIComponent(sourceId)}/cron`,
    payload,
  );
}

export function listSourceBatchJobs(
  sourceId = "",
  limit = 30,
  signal?: AbortSignal,
): Promise<{ jobs: SourceBatchJob[] }> {
  const qs = new URLSearchParams();
  if (sourceId.trim()) qs.set("source_id", sourceId.trim());
  if (limit > 0) qs.set("limit", String(limit));
  const suffix = qs.toString() ? `?${qs.toString()}` : "";
  return get<{ jobs: SourceBatchJob[] }>(`/api/sources/batch-jobs${suffix}`, signal);
}

export function createSourceBatchJob(
  sourceId: string,
  payload: SourceBatchCreatePayload,
): Promise<{ job: SourceBatchJob }> {
  return post<{ job: SourceBatchJob }>(
    `/api/sources/${encodeURIComponent(sourceId)}/batch-jobs`,
    payload,
  );
}

export function getSourceBatchJob(
  jobId: string,
  signal?: AbortSignal,
): Promise<{ job: SourceBatchJob; items: SourceBatchItem[] }> {
  return get<{ job: SourceBatchJob; items: SourceBatchItem[] }>(
    `/api/sources/batch-jobs/${encodeURIComponent(jobId)}`,
    signal,
  );
}

export function cancelSourceBatchJob(jobId: string): Promise<{ job: SourceBatchJob }> {
  return post<{ job: SourceBatchJob }>(
    `/api/sources/batch-jobs/${encodeURIComponent(jobId)}/cancel`,
  );
}

export function retryFailedSourceBatchJob(jobId: string): Promise<{ job: SourceBatchJob }> {
  return post<{ job: SourceBatchJob }>(
    `/api/sources/batch-jobs/${encodeURIComponent(jobId)}/retry-failed`,
  );
}

export async function exportSourceBatchJobCsv(
  jobId: string,
): Promise<{ blob: Blob; filename: string }> {
  const { blob, headers } = await apiBlob(
    `/api/sources/batch-jobs/${encodeURIComponent(jobId)}/export`,
  );
  const cd = headers.get("content-disposition") || "";
  const match = cd.match(/filename\*?=(?:UTF-8''|")?([^";\r\n]+)"?/i);
  const filename = match?.[1] ? decodeURIComponent(match[1].trim()) : `batch_${jobId}.csv`;
  return { blob, filename };
}

/**
 * Parse RFC-4180 CSV text (supporting UTF-8 BOM, quoted fields with commas/newlines,
 * doubled quotes `""`, CRLF/LF, and blank lines) into an array of header-keyed records.
 */
export function parseCsvParamsText(csvText: string): Array<Record<string, string>> {
  if (!csvText) return [];
  const text = csvText.replace(/^\uFEFF/, "");
  const rows: string[][] = [];
  let row: string[] = [];
  let field = "";
  let inQuotes = false;

  for (let i = 0; i < text.length; i += 1) {
    const ch = text[i];
    if (inQuotes) {
      if (ch === '"') {
        if (text[i + 1] === '"') {
          field += '"';
          i += 1;
        } else {
          inQuotes = false;
        }
      } else {
        field += ch;
      }
      continue;
    }

    if (ch === '"' && field.length === 0) {
      inQuotes = true;
    } else if (ch === ",") {
      row.push(field);
      field = "";
    } else if (ch === "\r" || ch === "\n") {
      if (ch === "\r" && text[i + 1] === "\n") {
        i += 1;
      }
      row.push(field);
      rows.push(row);
      row = [];
      field = "";
    } else {
      field += ch;
    }
  }

  if (field.length > 0 || row.length > 0) {
    row.push(field);
    rows.push(row);
  }

  const nonEmptyRows = rows.filter((r) => r.some((cell) => cell.trim() !== ""));
  if (nonEmptyRows.length < 2) return [];

  const headers = nonEmptyRows[0].map((h) => h.replace(/^\uFEFF/, "").trim());
  const hasAnyHeader = headers.some((h) => h.length > 0);
  if (!hasAnyHeader) return [];

  const out: Array<Record<string, string>> = [];
  for (let rIdx = 1; rIdx < nonEmptyRows.length; rIdx += 1) {
    const cells = nonEmptyRows[rIdx];
    const obj: Record<string, string> = {};
    let hasValue = false;
    for (let cIdx = 0; cIdx < headers.length; cIdx += 1) {
      const key = headers[cIdx];
      if (!key) continue;
      const val = (cells[cIdx] ?? "").trim();
      obj[key] = val;
      if (val !== "") hasValue = true;
    }
    if (hasValue) {
      out.push(obj);
    }
  }
  return out;
}
