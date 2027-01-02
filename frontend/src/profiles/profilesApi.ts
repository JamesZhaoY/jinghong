import { del, get, listOf, patch, post } from "@/lib/api";
import type { MailAccount, ProxyEntry, VaultEntry } from "@/lib/types";

export type BrowserProfileEngine = "chrome" | "camoucat";
export type BrowserProfileOs = "windows" | "macos" | "linux";
export type CookieImportFormat = "auto" | "json" | "netscape";
export type CookieExportFormat = "json" | "cookies_json" | "netscape";

export interface BrowserProfileFingerprint {
  os?: BrowserProfileOs;
  window?: [number, number];
  webgl_config?: [string, string];
  cpu?: { arch?: "x86" | "arm"; manufacturer?: string };
  fonts?: string[];
  fingerprint_preset?: boolean;
  canvas_noise?: boolean;
  block_webrtc?: boolean;
  block_webgl?: boolean;
  disable_coop?: boolean;
  humanize?: boolean;
  enable_cache?: boolean;
}

export interface LinkedProxyMeta {
  id: string;
  label: string;
  protocol: string;
  region_default: string;
  status: string;
  exit_ip: string;
  country: string;
  latency_ms?: number | null;
}

export interface LinkedVaultMeta {
  id: string;
  site: string;
  kind: string;
  label: string;
  account: string;
  status: string;
}

export interface LinkedMailMeta {
  email: string;
  source: string;
  kind: string;
  label: string;
  status: string;
}

export interface BrowserProfile {
  id: string;
  name: string;
  site: string;
  engine: BrowserProfileEngine;
  proxy_region: string;
  proxy_id: string;
  vault_entry_id: string;
  mail_email: string;
  locale: string;
  timezone: string;
  notes: string;
  tags: string[];
  fingerprint: BrowserProfileFingerprint;
  cookie_count: number;
  origin_count: number;
  state_unreadable?: boolean;
  last_used_at: number;
  created_at: number;
  updated_at: number;
  linked_proxy?: LinkedProxyMeta | null;
  linked_vault?: LinkedVaultMeta | null;
  linked_mail?: LinkedMailMeta | null;
}

export interface EnrichedProfilesResponse {
  profiles: BrowserProfile[];
  tags: string[];
  sites: string[];
}

export interface ProfileListFilters {
  site?: string;
  tag?: string;
  q?: string;
}

export interface CreateProfileInput {
  name: string;
  site?: string;
  engine?: BrowserProfileEngine;
  proxy_region?: string;
  proxy_id?: string;
  vault_entry_id?: string;
  mail_email?: string;
  locale?: string;
  timezone?: string;
  notes?: string;
  tags?: string[];
  fingerprint?: BrowserProfileFingerprint | null;
  capture_from_session?: boolean;
  session_id?: string;
  run_id?: string;
  browser_id?: string;
}

export interface UpdateProfileInput {
  name?: string;
  site?: string;
  engine?: BrowserProfileEngine;
  proxy_region?: string;
  proxy_id?: string;
  vault_entry_id?: string;
  mail_email?: string;
  locale?: string;
  timezone?: string;
  notes?: string;
  tags?: string[];
  fingerprint?: BrowserProfileFingerprint | null;
}

export interface CloneProfileInput {
  name?: string;
  include_cookies?: boolean;
}

export interface CookieImportInput {
  content: string;
  format?: CookieImportFormat;
  merge?: boolean;
}

export interface CookieImportResponse {
  profile: BrowserProfile;
  imported_count: number;
}

export interface CookieExportResponse {
  format: CookieExportFormat;
  filename: string;
  content: string;
  cookie_count: number;
}

export interface CaptureProfileInput {
  session_id?: string;
  run_id?: string;
  browser_id?: string;
}

export interface CaptureProfileResponse {
  profile: BrowserProfile;
  session_id: string;
  cookie_count: number;
}

export interface LaunchProfileInput {
  session_id?: string;
  run_id?: string;
  browser_id?: string;
  use_proxy?: boolean;
  reset?: boolean;
}

export interface LaunchProfileResponse {
  launched: boolean;
  session_id: string;
  profile_id: string;
  engine: BrowserProfileEngine;
  result: Record<string, unknown>;
}

export interface ProfileLinkOptions {
  proxies: ProxyEntry[];
  vaultEntries: VaultEntry[];
  mailAccounts: MailAccount[];
}

export const MAX_PROFILE_TAGS = 12;

export function normalizeProfileTags(input: string | string[]): string[] {
  const rawList = Array.isArray(input) ? input : input.split(/[,，\n]/g);
  const out: string[] = [];
  const seen = new Set<string>();
  for (const item of rawList) {
    const clean = String(item ?? "").trim().slice(0, 48);
    if (!clean) continue;
    const key = clean.toLowerCase();
    if (seen.has(key)) continue;
    seen.add(key);
    out.push(clean);
    if (out.length >= MAX_PROFILE_TAGS) break;
  }
  return out;
}

export function detectCookieFormat(raw: string): "json" | "netscape" | "empty" {
  const cleaned = (raw || "").replace(/^\uFEFF/, "").trim();
  if (!cleaned) return "empty";
  if (cleaned.startsWith("[") || cleaned.startsWith("{")) return "json";
  return "netscape";
}

export function buildEnrichedProfilesUrl(filters: ProfileListFilters = {}): string {
  const params = new URLSearchParams();
  const site = (filters.site || "").trim();
  const tag = (filters.tag || "").trim();
  const q = (filters.q || "").trim();
  if (site) params.set("site", site);
  if (tag) params.set("tag", tag);
  if (q) params.set("q", q);
  const qs = params.toString();
  return qs ? `/api/browser-profiles/enriched?${qs}` : "/api/browser-profiles/enriched";
}

export function buildProfileCreatePayload(input: CreateProfileInput): Record<string, unknown> {
  const body: Record<string, unknown> = {
    name: input.name.trim(),
    site: (input.site || "").trim(),
    proxy_region: (input.proxy_region || "any").trim().toLowerCase() || "any",
    locale: (input.locale || "en-US").trim() || "en-US",
    timezone: (input.timezone || "UTC").trim() || "UTC",
    notes: (input.notes || "").trim(),
    capture_from_session: Boolean(input.capture_from_session),
  };
  if (input.fingerprint && Object.keys(input.fingerprint).length > 0) {
    body.fingerprint = input.fingerprint;
  }
  if (input.session_id) body.session_id = input.session_id.trim();
  if (input.run_id) body.run_id = input.run_id.trim();
  if (input.browser_id) body.browser_id = input.browser_id.trim();
  return body;
}

export function buildProfilePatchPayload(input: UpdateProfileInput): Record<string, unknown> {
  const body: Record<string, unknown> = {};
  if (input.name !== undefined) body.name = input.name.trim();
  if (input.site !== undefined) body.site = input.site.trim();
  if (input.engine !== undefined) body.engine = input.engine;
  if (input.proxy_region !== undefined) body.proxy_region = input.proxy_region.trim().toLowerCase() || "any";
  if (input.proxy_id !== undefined) body.proxy_id = input.proxy_id.trim();
  if (input.vault_entry_id !== undefined) body.vault_entry_id = input.vault_entry_id.trim();
  if (input.mail_email !== undefined) body.mail_email = input.mail_email.trim().toLowerCase();
  if (input.locale !== undefined) body.locale = input.locale.trim() || "en-US";
  if (input.timezone !== undefined) body.timezone = input.timezone.trim() || "UTC";
  if (input.notes !== undefined) body.notes = input.notes.trim();
  if (input.tags !== undefined) body.tags = normalizeProfileTags(input.tags);
  if (input.fingerprint !== undefined && input.fingerprint !== null) body.fingerprint = input.fingerprint;
  return body;
}

export function listEnrichedProfiles(
  filters: ProfileListFilters = {},
  signal?: AbortSignal
): Promise<EnrichedProfilesResponse> {
  return get<EnrichedProfilesResponse>(buildEnrichedProfilesUrl(filters), signal);
}

export function getProfile(profileId: string, signal?: AbortSignal): Promise<{ profile: BrowserProfile }> {
  return get<{ profile: BrowserProfile }>(`/api/browser-profiles/${encodeURIComponent(profileId)}`, signal);
}

export async function createProfile(input: CreateProfileInput): Promise<BrowserProfile> {
  const basePayload = buildProfileCreatePayload(input);
  const created = await post<{ profile: BrowserProfile }>("/api/browser-profiles", basePayload);
  const baseProfile = created.profile;

  const extraPatch: UpdateProfileInput = {};
  if (input.engine && input.engine !== "chrome") extraPatch.engine = input.engine;
  if (input.proxy_id?.trim()) extraPatch.proxy_id = input.proxy_id.trim();
  if (input.vault_entry_id?.trim()) extraPatch.vault_entry_id = input.vault_entry_id.trim();
  if (input.mail_email?.trim()) extraPatch.mail_email = input.mail_email.trim().toLowerCase();
  const normalizedTags = input.tags ? normalizeProfileTags(input.tags) : [];
  if (normalizedTags.length > 0) extraPatch.tags = normalizedTags;

  if (Object.keys(extraPatch).length > 0) {
    const patched = await updateProfile(baseProfile.id, extraPatch);
    return patched;
  }
  const enriched = await getProfile(baseProfile.id).catch(() => null);
  return enriched?.profile ?? {
    ...baseProfile,
    engine: input.engine ?? "chrome",
    proxy_id: "",
    vault_entry_id: "",
    mail_email: "",
    tags: [],
    last_used_at: 0,
  };
}

export async function updateProfile(profileId: string, input: UpdateProfileInput): Promise<BrowserProfile> {
  const res = await patch<{ profile: BrowserProfile }>(
    `/api/browser-profiles/${encodeURIComponent(profileId)}`,
    buildProfilePatchPayload(input)
  );
  return res.profile;
}

export function deleteProfile(profileId: string): Promise<{ deleted: boolean; id: string }> {
  return del<{ deleted: boolean; id: string }>(`/api/browser-profiles/${encodeURIComponent(profileId)}`);
}

export async function cloneProfile(profileId: string, input: CloneProfileInput = {}): Promise<BrowserProfile> {
  const res = await post<{ profile: BrowserProfile }>(
    `/api/browser-profiles/${encodeURIComponent(profileId)}/clone`,
    {
      name: (input.name || "").trim(),
      include_cookies: input.include_cookies ?? true,
    }
  );
  return res.profile;
}

export function importProfileCookies(
  profileId: string,
  input: CookieImportInput
): Promise<CookieImportResponse> {
  return post<CookieImportResponse>(
    `/api/browser-profiles/${encodeURIComponent(profileId)}/cookies/import`,
    {
      content: input.content,
      format: input.format ?? "auto",
      merge: input.merge ?? true,
    }
  );
}

export function exportProfileCookies(
  profileId: string,
  format: CookieExportFormat = "json"
): Promise<CookieExportResponse> {
  return post<CookieExportResponse>(
    `/api/browser-profiles/${encodeURIComponent(profileId)}/cookies/export`,
    { format }
  );
}

export function captureProfileSession(
  profileId: string,
  input: CaptureProfileInput = {}
): Promise<CaptureProfileResponse> {
  return post<CaptureProfileResponse>(
    `/api/browser-profiles/${encodeURIComponent(profileId)}/capture`,
    {
      session_id: (input.session_id || "").trim(),
      run_id: (input.run_id || "").trim(),
      browser_id: (input.browser_id || "").trim(),
    }
  );
}

export function launchProfile(
  profileId: string,
  input: LaunchProfileInput = {}
): Promise<LaunchProfileResponse> {
  const body: Record<string, unknown> = {
    session_id: (input.session_id || "").trim(),
    run_id: (input.run_id || "").trim(),
    browser_id: (input.browser_id || "").trim(),
    reset: input.reset ?? true,
  };
  if (input.use_proxy !== undefined) body.use_proxy = input.use_proxy;
  return post<LaunchProfileResponse>(
    `/api/browser-profiles/${encodeURIComponent(profileId)}/launch`,
    body
  );
}

export async function loadProfileLinkOptions(signal?: AbortSignal): Promise<ProfileLinkOptions> {
  const [proxiesRes, vaultRes, mailRes] = await Promise.allSettled([
    get<unknown>("/api/proxies", signal),
    get<unknown>("/api/vault/entries", signal),
    get<unknown>("/api/mail/accounts?limit=200", signal),
  ]);
  return {
    proxies: proxiesRes.status === "fulfilled" ? listOf<ProxyEntry>(proxiesRes.value, ["proxies"]) : [],
    vaultEntries: vaultRes.status === "fulfilled" ? listOf<VaultEntry>(vaultRes.value, ["entries"]) : [],
    mailAccounts:
      mailRes.status === "fulfilled" ? listOf<MailAccount>(mailRes.value, ["accounts", "items"]) : [],
  };
}
