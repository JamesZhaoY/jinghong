import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";
import {
  cancelSourceBatchJob,
  createSourceBatchJob,
  exportSourceBatchJobCsv,
  getSourceBatchJob,
  getSourceCron,
  listSourceBatchJobs,
  parseCsvParamsText,
  previewSourceCron,
  retryFailedSourceBatchJob,
  updateSourceCron,
} from "@/sources/sourceJobsApi";

function mockJsonResponse(body: unknown, status = 200, headers: Record<string, string> = {}) {
  return new Response(JSON.stringify(body), {
    status,
    headers: { "Content-Type": "application/json", ...headers },
  });
}

describe("parseCsvParamsText", () => {
  it("parses standard CSV rows with headers and trims whitespace", () => {
    const csv = "email, username , note\nalice@example.com, alice , first\nbob@example.com, bob , second";
    expect(parseCsvParamsText(csv)).toEqual([
      { email: "alice@example.com", username: "alice", note: "first" },
      { email: "bob@example.com", username: "bob", note: "second" },
    ]);
  });

  it("handles UTF-8 BOM, CRLF line endings, and blank lines", () => {
    const csv = "\uFEFFemail,role\r\n\r\nalice@example.com,admin\r\n   \r\nbob@example.com,user\r\n";
    expect(parseCsvParamsText(csv)).toEqual([
      { email: "alice@example.com", role: "admin" },
      { email: "bob@example.com", role: "user" },
    ]);
  });

  it("parses quoted commas, escaped double quotes, and embedded newlines", () => {
    const csv = [
      'email,note,tag',
      '"a@example.com","hello, ""world""",vip',
      '"b@example.com","line1\nline2","tier,1"',
    ].join("\n");
    expect(parseCsvParamsText(csv)).toEqual([
      { email: "a@example.com", note: 'hello, "world"', tag: "vip" },
      { email: "b@example.com", note: "line1\nline2", tag: "tier,1" },
    ]);
  });

  it("returns empty array for empty input or header-only CSV", () => {
    expect(parseCsvParamsText("")).toEqual([]);
    expect(parseCsvParamsText("   \n  ")).toEqual([]);
    expect(parseCsvParamsText("email,username\n")).toEqual([]);
  });

  it("fills missing trailing columns with empty strings and skips blank data rows", () => {
    const csv = "email,username,note\nalice@example.com,alice\n,,\nbob@example.com";
    expect(parseCsvParamsText(csv)).toEqual([
      { email: "alice@example.com", username: "alice", note: "" },
      { email: "bob@example.com", username: "", note: "" },
    ]);
  });
});

describe("sourceJobsApi HTTP helpers", () => {
  const originalFetch = globalThis.fetch;

  beforeEach(() => {
    vi.stubGlobal("window", {});
  });

  afterEach(() => {
    globalThis.fetch = originalFetch;
    vi.unstubAllGlobals();
    vi.restoreAllMocks();
  });

  it("calls Cron preview, get, and update endpoints with expected payloads", async () => {
    const fetchMock = vi
      .fn()
      .mockResolvedValueOnce(
        mockJsonResponse({
          valid: true,
          normalized: "0 8 * * *",
          description: "Daily at 08:00",
          next_runs: [1767254400],
        }),
      )
      .mockResolvedValueOnce(
        mockJsonResponse({
          cron: {
            source_id: "src_1",
            enabled: true,
            cron_expr: "0 8 * * *",
            tz_name: "Asia/Shanghai",
            interval_min: 0,
            next_run_at: 1767254400,
            last_scheduled_at: 0,
          },
        }),
      )
      .mockResolvedValueOnce(
        mockJsonResponse({
          source: { id: "src_1", schedule_enabled: true, schedule_cron: "0 8 * * *" },
        }),
      );
    globalThis.fetch = fetchMock as unknown as typeof fetch;

    const preview = await previewSourceCron("0 8 * * *", "Asia/Shanghai", 5);
    expect(preview.valid).toBe(true);
    expect(fetchMock).toHaveBeenNthCalledWith(
      1,
      "/api/sources/cron/preview",
      expect.objectContaining({
        method: "POST",
        body: JSON.stringify({ cron_expr: "0 8 * * *", tz_name: "Asia/Shanghai", count: 5 }),
      }),
    );

    const got = await getSourceCron("src_1");
    expect(got.cron.cron_expr).toBe("0 8 * * *");
    expect(fetchMock).toHaveBeenNthCalledWith(
      2,
      "/api/sources/src_1/cron",
      expect.objectContaining({ method: "GET" }),
    );

    const updated = await updateSourceCron("src_1", {
      enabled: true,
      cron_expr: "0 8 * * *",
      tz_name: "Asia/Shanghai",
    });
    expect(updated.source.schedule_cron).toBe("0 8 * * *");
    expect(fetchMock).toHaveBeenNthCalledWith(
      3,
      "/api/sources/src_1/cron",
      expect.objectContaining({ method: "PUT" }),
    );
  });

  it("calls batch job CRUD, cancel, retry-failed, and CSV export endpoints", async () => {
    const sampleJob = {
      id: "bjob_1",
      source_id: "src_1",
      status: "running",
      concurrency: 4,
      total_items: 2,
    };
    const fetchMock = vi
      .fn()
      .mockResolvedValueOnce(mockJsonResponse({ jobs: [sampleJob] }))
      .mockResolvedValueOnce(mockJsonResponse({ job: sampleJob }))
      .mockResolvedValueOnce(mockJsonResponse({ job: sampleJob, items: [] }))
      .mockResolvedValueOnce(mockJsonResponse({ job: { ...sampleJob, status: "cancelled" } }))
      .mockResolvedValueOnce(mockJsonResponse({ job: { ...sampleJob, id: "bjob_2" } }))
      .mockResolvedValueOnce(
        new Response("idx,label\n0,ok\n", {
          status: 200,
          headers: {
            "Content-Type": "text/csv; charset=utf-8",
            "Content-Disposition": 'attachment; filename="batch_bjob_1.csv"',
          },
        }),
      );
    globalThis.fetch = fetchMock as unknown as typeof fetch;

    const listRes = await listSourceBatchJobs("src_1", 10);
    expect(listRes.jobs).toHaveLength(1);
    expect(fetchMock).toHaveBeenNthCalledWith(
      1,
      "/api/sources/batch-jobs?source_id=src_1&limit=10",
      expect.objectContaining({ method: "GET" }),
    );

    const created = await createSourceBatchJob("src_1", {
      concurrency: 4,
      mail_auto_select: { count: 2, provider: "microsoft", exclude_site: "example.com" },
    });
    expect(created.job.id).toBe("bjob_1");
    expect(fetchMock).toHaveBeenNthCalledWith(
      2,
      "/api/sources/src_1/batch-jobs",
      expect.objectContaining({ method: "POST" }),
    );

    const detail = await getSourceBatchJob("bjob_1");
    expect(detail.items).toEqual([]);
    expect(fetchMock).toHaveBeenNthCalledWith(
      3,
      "/api/sources/batch-jobs/bjob_1",
      expect.objectContaining({ method: "GET" }),
    );

    const cancelled = await cancelSourceBatchJob("bjob_1");
    expect(cancelled.job.status).toBe("cancelled");
    expect(fetchMock).toHaveBeenNthCalledWith(
      4,
      "/api/sources/batch-jobs/bjob_1/cancel",
      expect.objectContaining({ method: "POST" }),
    );

    const retried = await retryFailedSourceBatchJob("bjob_1");
    expect(retried.job.id).toBe("bjob_2");
    expect(fetchMock).toHaveBeenNthCalledWith(
      5,
      "/api/sources/batch-jobs/bjob_1/retry-failed",
      expect.objectContaining({ method: "POST" }),
    );

    const exported = await exportSourceBatchJobCsv("bjob_1");
    expect(exported.filename).toBe("batch_bjob_1.csv");
    expect(await exported.blob.text()).toContain("idx,label");
    expect(fetchMock).toHaveBeenNthCalledWith(
      6,
      "/api/sources/batch-jobs/bjob_1/export",
      expect.objectContaining({ method: "GET" }),
    );
  });
});
