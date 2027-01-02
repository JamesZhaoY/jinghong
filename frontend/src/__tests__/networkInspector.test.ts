import { describe, expect, it, vi, afterEach } from "vitest";
import {
  buildNetworkQuery,
  buildReversePrompt,
  clampNetworkLimit,
  exportNetworkSnippet,
  fetchLiveNetwork,
  filterNetworkEntries,
  matchesStatusBucket,
  normalizeNetworkEntryDetail,
  normalizeNetworkEntrySummary,
  normalizeNetworkListResponse,
  type NetworkEntrySummary,
} from "@/chat/networkInspectorApi";

function sampleEntry(overrides: Partial<NetworkEntrySummary> = {}): NetworkEntrySummary {
  return {
    entry_index: 1,
    method: "GET",
    url: "https://api.example.com/v1/items?page=1",
    host: "api.example.com",
    path: "/v1/items?page=1",
    status: 200,
    mime_type: "application/json",
    resource_type: "fetch",
    time_ms: 42,
    size: 512,
    request_body_size: 0,
    has_request_body: false,
    has_auth: false,
    redacted: true,
    ...overrides,
  };
}

afterEach(() => {
  vi.restoreAllMocks();
});

describe("networkInspectorApi query builder", () => {
  it("constructs query string with runId + browserId and omits ALL/empty filters", () => {
    const qs = buildNetworkQuery({
      runId: "run_123",
      browserId: "b1",
      q: "checkout",
      method: "ALL",
      skipStatic: true,
      limit: 80,
    });
    const sp = new URLSearchParams(qs);
    expect(sp.get("run_id")).toBe("run_123");
    expect(sp.get("browser_id")).toBe("b1");
    expect(sp.get("session_id")).toBeNull();
    expect(sp.get("q")).toBe("checkout");
    expect(sp.get("method")).toBeNull();
    expect(sp.get("skip_static")).toBe("true");
    expect(sp.get("limit")).toBe("80");
  });

  it("prefers sessionId over runId, normalizes method, clamps limit, and supports entryIndex=0", () => {
    const qs = buildNetworkQuery({
      sessionId: "run_1::default",
      runId: "ignored_run",
      method: "post",
      statusCode: 201,
      bodyQ: "order_id",
      skipStatic: false,
      resourceType: "XHR",
      limit: 999,
      entryIndex: 0,
    });
    const sp = new URLSearchParams(qs);
    expect(sp.get("session_id")).toBe("run_1::default");
    expect(sp.get("run_id")).toBeNull();
    expect(sp.get("method")).toBe("POST");
    expect(sp.get("status_code")).toBe("201");
    expect(sp.get("body_q")).toBe("order_id");
    expect(sp.get("skip_static")).toBe("false");
    expect(sp.get("resource_type")).toBe("xhr");
    expect(sp.get("limit")).toBe("200");
    expect(sp.get("entry_index")).toBe("0");
  });

  it("clamps invalid and out-of-range limits cleanly", () => {
    expect(clampNetworkLimit(undefined)).toBe(60);
    expect(clampNetworkLimit(0)).toBe(1);
    expect(clampNetworkLimit(-10)).toBe(1);
    expect(clampNetworkLimit(250)).toBe(200);
    expect(clampNetworkLimit(45.9)).toBe(45);
  });
});

describe("networkInspectorApi status bucket & entry filtering", () => {
  it("matches HTTP status buckets accurately at boundaries", () => {
    expect(matchesStatusBucket(200, "ALL")).toBe(true);
    expect(matchesStatusBucket(0, "ALL")).toBe(true);

    expect(matchesStatusBucket(199, "2xx")).toBe(false);
    expect(matchesStatusBucket(200, "2xx")).toBe(true);
    expect(matchesStatusBucket(299, "2xx")).toBe(true);
    expect(matchesStatusBucket(300, "2xx")).toBe(false);

    expect(matchesStatusBucket(302, "3xx")).toBe(true);
    expect(matchesStatusBucket(400, "3xx")).toBe(false);

    expect(matchesStatusBucket(404, "4xx")).toBe(true);
    expect(matchesStatusBucket(499, "4xx")).toBe(true);
    expect(matchesStatusBucket(500, "4xx")).toBe(false);

    expect(matchesStatusBucket(500, "5xx")).toBe(true);
    expect(matchesStatusBucket(503, "5xx")).toBe(true);
    expect(matchesStatusBucket(600, "5xx")).toBe(false);
    expect(matchesStatusBucket(0, "5xx")).toBe(false);
  });

  it("filters entries by status bucket, method, and query together", () => {
    const entries: NetworkEntrySummary[] = [
      sampleEntry({ entry_index: 1, method: "GET", status: 200, path: "/api/profile" }),
      sampleEntry({ entry_index: 2, method: "POST", status: 201, path: "/api/orders" }),
      sampleEntry({ entry_index: 3, method: "POST", status: 403, path: "/api/orders/sign" }),
      sampleEntry({ entry_index: 4, method: "DELETE", status: 500, path: "/api/orders/9" }),
    ];

    expect(filterNetworkEntries(entries, { statusBucket: "4xx" }).map((e) => e.entry_index)).toEqual([3]);
    expect(filterNetworkEntries(entries, { statusBucket: "2xx", method: "POST" }).map((e) => e.entry_index)).toEqual([2]);
    expect(filterNetworkEntries(entries, { query: "sign" }).map((e) => e.entry_index)).toEqual([3]);
    expect(filterNetworkEntries(entries, { statusBucket: "5xx", method: "DELETE" }).map((e) => e.entry_index)).toEqual([4]);
  });
});

describe("networkInspectorApi response normalization", () => {
  it("normalizes summary entries and derives host/path when missing", () => {
    const entry = normalizeNetworkEntrySummary({
      entry_index: 9,
      method: "post",
      url: "https://shop.example.com/api/v1/pay?token=<REDACTED>",
      status: 200,
      mime_type: "application/json",
      resource_type: "fetch",
      time_ms: 118.4,
      size: 2048,
      request_body_size: 64,
      has_auth: true,
    });
    expect(entry.entry_index).toBe(9);
    expect(entry.method).toBe("POST");
    expect(entry.host).toBe("shop.example.com");
    expect(entry.path).toBe("/api/v1/pay?token=<REDACTED>");
    expect(entry.has_request_body).toBe(true);
    expect(entry.has_auth).toBe(true);
    expect(entry.redacted).toBe(true);
  });

  it("normalizes detail payloads including headers and token origins", () => {
    const detail = normalizeNetworkEntryDetail({
      entry_index: 4,
      method: "POST",
      url: "https://api.example.com/v1/submit",
      status: 200,
      request_headers: { Authorization: "<REDACTED>", "Content-Type": "application/json" },
      response_headers: { "Set-Cookie": "<REDACTED>" },
      cookies: { sid: "<REDACTED>" },
      request_body: '{"ok":true}',
      response_body: '{"id":1}',
      token_origins: [
        {
          target: "header:Authorization",
          origin_entry_index: 1,
          origin_url: "https://api.example.com/v1/login",
          origin_method: "post",
          found_in: "response.body",
        },
      ],
    });
    expect(detail).not.toBeNull();
    expect(detail?.request_headers.Authorization).toBe("<REDACTED>");
    expect(detail?.response_headers["Set-Cookie"]).toBe("<REDACTED>");
    expect(detail?.token_origins).toHaveLength(1);
    expect(detail?.token_origins[0].origin_method).toBe("POST");
  });

  it("maps inactive browser responses cleanly without throwing", () => {
    const res = normalizeNetworkListResponse({
      active: false,
      session_id: "r1::default",
      total: 0,
      entries: [],
      detail: null,
      message: "No active browser",
    });
    expect(res.active).toBe(false);
    expect(res.session_id).toBe("r1::default");
    expect(res.entries).toEqual([]);
    expect(res.detail).toBeNull();
    expect(res.message).toBe("No active browser");
  });

  it("calls expected REST endpoints for list, snippet export, and reverse prompt", async () => {
    const fetchMock = vi.fn<typeof fetch>()
      .mockResolvedValueOnce(
        new Response(
          JSON.stringify({
            active: true,
            session_id: "r9::default",
            total: 1,
            total_captured: 3,
            entries: [sampleEntry({ entry_index: 2, method: "POST", status: 201 })],
            detail: null,
          }),
          { status: 200, headers: { "Content-Type": "application/json" } },
        ),
      )
      .mockResolvedValueOnce(
        new Response(
          JSON.stringify({
            format: "curl",
            snippet: "curl -X POST 'https://api.example.com/v1/items'",
            summary: { entry_index: 2, method: "POST", url: "https://api.example.com/v1/items", status: 201 },
          }),
          { status: 200, headers: { "Content-Type": "application/json" } },
        ),
      )
      .mockResolvedValueOnce(
        new Response(
          JSON.stringify({
            prompt: "Reverse prompt body",
            summary: "POST https://api.example.com/v1/items (201)",
            url: "https://api.example.com/v1/items",
            method: "POST",
            status: 201,
            entry_index: 2,
          }),
          { status: 200, headers: { "Content-Type": "application/json" } },
        ),
      );

    vi.stubGlobal("window", {});
    vi.stubGlobal("fetch", fetchMock);

    const listRes = await fetchLiveNetwork({ runId: "r9", method: "POST", skipStatic: true });
    expect(listRes.active).toBe(true);
    expect(listRes.total_captured).toBe(3);
    expect(listRes.entries[0].entry_index).toBe(2);
    expect(String(fetchMock.mock.calls[0][0])).toContain("/api/browser/network?");

    const snippetRes = await exportNetworkSnippet({ runId: "r9", entryIndex: 2, format: "curl" });
    expect(snippetRes.format).toBe("curl");
    expect(snippetRes.snippet).toContain("curl -X POST");
    expect(String(fetchMock.mock.calls[1][0])).toBe("/api/browser/network/export-snippet");

    const promptRes = await buildReversePrompt({ runId: "r9", entryIndex: 2, goal: "trace sign" });
    expect(promptRes.prompt).toBe("Reverse prompt body");
    expect(promptRes.status).toBe(201);
    expect(String(fetchMock.mock.calls[2][0])).toBe("/api/browser/network/reverse-prompt");
  });
});
