import fs from "node:fs";
import path from "node:path";
import { afterEach, describe, expect, it, vi } from "vitest";
import {
  MAX_PROFILE_TAGS,
  buildEnrichedProfilesUrl,
  buildProfileCreatePayload,
  buildProfilePatchPayload,
  captureProfileSession,
  cloneProfile,
  createProfile,
  deleteProfile,
  detectCookieFormat,
  exportProfileCookies,
  importProfileCookies,
  launchProfile,
  listEnrichedProfiles,
  loadProfileLinkOptions,
  normalizeProfileTags,
  updateProfile,
} from "@/profiles/profilesApi";

function mockJsonResponse(body: unknown, status = 200): Response {
  return new Response(JSON.stringify(body), {
    status,
    headers: { "Content-Type": "application/json" },
  });
}

describe("Browser Profiles Manager helpers & API wrappers", () => {
  afterEach(() => {
    vi.restoreAllMocks();
    vi.unstubAllGlobals();
  });

  it("builds enriched profiles URL with optional filters", () => {
    expect(buildEnrichedProfilesUrl()).toBe("/api/browser-profiles/enriched");
    expect(buildEnrichedProfilesUrl({ site: "  ", tag: "", q: "" })).toBe("/api/browser-profiles/enriched");
    expect(buildEnrichedProfilesUrl({ site: "github.com", tag: "VIP", q: "us chrome" })).toBe(
      "/api/browser-profiles/enriched?site=github.com&tag=VIP&q=us+chrome"
    );
  });

  it("normalizes, deduplicates, and caps profile tags at 12", () => {
    expect(normalizeProfileTags(" Work, vip，work\nSocial , ")).toEqual(["Work", "vip", "Social"]);
    const many = Array.from({ length: 18 }, (_, i) => `  tag-${i} `);
    const result = normalizeProfileTags(many);
    expect(result).toHaveLength(MAX_PROFILE_TAGS);
    expect(result[0]).toBe("tag-0");
    expect(result[11]).toBe("tag-11");
  });

  it("detects JSON, Netscape, and empty cookie formats", () => {
    expect(detectCookieFormat("")).toBe("empty");
    expect(detectCookieFormat("   \n  ")).toBe("empty");
    expect(detectCookieFormat('\uFEFF[{"name":"sid","value":"1","domain":".x.com"}]')).toBe("json");
    expect(detectCookieFormat('{"cookies":[]}')).toBe("json");
    expect(detectCookieFormat("#HttpOnly_.x.com\tTRUE\t/\tTRUE\t0\tsid\t1")).toBe("netscape");
  });

  it("builds clean create and patch payloads", () => {
    expect(
      buildProfileCreatePayload({
        name: "  Main Chrome ",
        site: " github.com ",
        proxy_region: " US ",
        locale: " en-GB ",
        timezone: " Europe/London ",
        notes: " primary ",
        fingerprint: { os: "macos" },
        capture_from_session: true,
      })
    ).toEqual({
      name: "Main Chrome",
      site: "github.com",
      proxy_region: "us",
      locale: "en-GB",
      timezone: "Europe/London",
      notes: "primary",
      fingerprint: { os: "macos" },
      capture_from_session: true,
    });

    expect(
      buildProfilePatchPayload({
        engine: "camoucat",
        mail_email: "  USER@Example.COM ",
        tags: ["A", "a", "B"],
      })
    ).toEqual({
      engine: "camoucat",
      mail_email: "user@example.com",
      tags: ["A", "B"],
    });
  });

  it("calls expected endpoints and payloads for CRUD, clone, cookies, capture, and launch", async () => {
    const calls: Array<{ path: string; method: string; body: unknown }> = [];
    const fetchMock = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      const method = (init?.method ?? "GET").toUpperCase();
      const body = init?.body ? JSON.parse(String(init.body)) : undefined;
      calls.push({ path: url, method, body });

      if (url.startsWith("/api/browser-profiles/enriched")) {
        return mockJsonResponse({ profiles: [], tags: ["VIP"], sites: ["github.com"] });
      }
      if (url === "/api/browser-profiles" && method === "POST") {
        return mockJsonResponse({ profile: { id: "bprof_123", name: "Test", engine: "chrome" } });
      }
      if (url === "/api/browser-profiles/bprof_123" && method === "PATCH") {
        return mockJsonResponse({ profile: { id: "bprof_123", name: "Test", engine: "camoucat", tags: ["VIP"] } });
      }
      if (url === "/api/browser-profiles/bprof_123" && method === "DELETE") {
        return mockJsonResponse({ deleted: true, id: "bprof_123" });
      }
      if (url === "/api/browser-profiles/bprof_123/clone") {
        return mockJsonResponse({ profile: { id: "bprof_456", name: "Clone" } });
      }
      if (url === "/api/browser-profiles/bprof_123/cookies/import") {
        return mockJsonResponse({ profile: { id: "bprof_123", cookie_count: 3 }, imported_count: 2 });
      }
      if (url === "/api/browser-profiles/bprof_123/cookies/export") {
        return mockJsonResponse({ format: "netscape", filename: "p.txt", content: "# Netscape\n", cookie_count: 3 });
      }
      if (url === "/api/browser-profiles/bprof_123/capture") {
        return mockJsonResponse({ profile: { id: "bprof_123", cookie_count: 4 }, session_id: "default", cookie_count: 4 });
      }
      if (url === "/api/browser-profiles/bprof_123/launch") {
        return mockJsonResponse({ launched: true, session_id: "default", profile_id: "bprof_123", engine: "camoucat", result: {} });
      }
      return mockJsonResponse({});
    });
    vi.stubGlobal("window", {});
    vi.stubGlobal("fetch", fetchMock);

    const list = await listEnrichedProfiles({ site: "github.com", tag: "VIP" });
    expect(list.tags).toEqual(["VIP"]);

    const created = await createProfile({
      name: "Test",
      site: "github.com",
      engine: "camoucat",
      tags: ["VIP"],
    });
    expect(created.id).toBe("bprof_123");
    expect(created.engine).toBe("camoucat");

    await updateProfile("bprof_123", { notes: "updated" });
    await cloneProfile("bprof_123", { name: "Clone", include_cookies: false });
    await importProfileCookies("bprof_123", { content: "[]", format: "json", merge: false });
    await exportProfileCookies("bprof_123", "netscape");
    await captureProfileSession("bprof_123", { session_id: "run1::b1" });
    await launchProfile("bprof_123", { use_proxy: true, reset: true });
    await deleteProfile("bprof_123");

    expect(calls.map((c) => `${c.method} ${c.path}`)).toEqual([
      "GET /api/browser-profiles/enriched?site=github.com&tag=VIP",
      "POST /api/browser-profiles",
      "PATCH /api/browser-profiles/bprof_123",
      "PATCH /api/browser-profiles/bprof_123",
      "POST /api/browser-profiles/bprof_123/clone",
      "POST /api/browser-profiles/bprof_123/cookies/import",
      "POST /api/browser-profiles/bprof_123/cookies/export",
      "POST /api/browser-profiles/bprof_123/capture",
      "POST /api/browser-profiles/bprof_123/launch",
      "DELETE /api/browser-profiles/bprof_123",
    ]);
  });

  it("loadProfileLinkOptions tolerates partial subsystem failures", async () => {
    const fetchMock = vi.fn(async (input: RequestInfo | URL) => {
      const url = String(input);
      if (url === "/api/proxies") return mockJsonResponse({ proxies: [{ id: "px_1", label: "US-1" }] });
      if (url === "/api/vault/entries") return mockJsonResponse({ detail: "boom" }, 500);
      if (url.startsWith("/api/mail/accounts")) return mockJsonResponse({ accounts: [{ email: "a@b.com" }] });
      return mockJsonResponse({});
    });
    vi.stubGlobal("window", {});
    vi.stubGlobal("fetch", fetchMock);

    const opts = await loadProfileLinkOptions();
    expect(opts.proxies).toHaveLength(1);
    expect(opts.vaultEntries).toEqual([]);
    expect(opts.mailAccounts).toHaveLength(1);
  });

  it("exports ProfilesView, ProfileSelector, and dialogs using bilingual() without leaking secret keys", () => {
    const profilesDir = path.resolve(__dirname, "../profiles");
    const viewSrc = fs.readFileSync(path.join(profilesDir, "ProfilesView.tsx"), "utf8");
    const dialogSrc = fs.readFileSync(path.join(profilesDir, "ProfileDialog.tsx"), "utf8");

    expect(viewSrc).toContain("export function ProfilesView");
    expect(viewSrc).toContain("export function ProfileSelector");
    expect(viewSrc).toContain('useUi.getState().openStage("default")');
    expect(dialogSrc).toContain("export function ProfileDialog");
    expect(dialogSrc).toContain("export function ProfileCookiesDialog");
    expect(viewSrc).toContain("bilingual(");
    expect(dialogSrc).toContain("bilingual(");
    expect(viewSrc).not.toMatch(/storage_state_enc|secret_enc/);
    expect(dialogSrc).not.toMatch(/storage_state_enc|secret_enc/);
  });
});
