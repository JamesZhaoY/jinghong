import { del, get, listOf, post, put } from "@/lib/api";

export type MailTagColor = "slate" | "blue" | "teal" | "emerald" | "amber" | "orange" | "rose" | "violet";

export interface MailTag {
  id: string;
  name: string;
  name_norm: string;
  color: MailTagColor;
  sort_order: number;
  is_system: boolean;
  account_count?: number;
  created_at?: number;
  updated_at?: number;
}

export type MailSiteUsageStatus = "reserved" | "registered" | "unknown" | "failed";

export interface MailSiteUsageRecentItem {
  site_key: string;
  purpose: string;
  status: MailSiteUsageStatus;
}

export interface MailUsageSummary {
  total: number;
  reserved: number;
  registered: number;
  unknown: number;
  failed: number;
  active: number;
  recent_sites: MailSiteUsageRecentItem[];
}

export interface MailSiteUsageRow {
  id: string;
  email: string;
  site_key: string;
  purpose: string;
  status: MailSiteUsageStatus;
  run_id: string;
  browser_id: string;
  lease_id: string;
  note: string;
  evidence: string;
  registered_at: number | null;
  created_at: number;
  updated_at: number;
}

export interface MailAccountRow {
  email: string;
  source: string;
  kind: string;
  label?: string;
  master_email?: string;
  status?: string;
  last_error?: string;
  has_token?: number | boolean;
  synced_at?: number;
  last_checked_at?: number;
  provider_id?: string;
  can_delete_remote?: boolean;
  tags?: MailTag[];
  usage_summary?: MailUsageSummary;
}

export interface ICloudMaster {
  email: string;
  imap_host?: string;
  imap_port?: number;
  has_app_password?: boolean;
  masked_password?: string;
  updated_at?: number;
}

export interface DomainMailProvider {
  id: string;
  name: string;
  base_url: string;
  host: string;
  default_domain: string;
  domains: string[];
  random_subdomain_domains: string[];
  enable_prefix: boolean;
  enable_random_subdomain: boolean;
  name_prefix: string;
  name_length: number;
  auto_create_on_lease: boolean;
  enabled: boolean;
  disable_admin_password_check: boolean;
  server_version: string;
  last_tested_at: number;
  last_error: string;
  created_at: number;
  updated_at: number;
  has_admin_password: boolean;
  admin_password_state: "configured" | "missing" | "undecryptable";
  masked_admin_password: string;
  has_site_password: boolean;
  site_password_state: "configured" | "missing" | "undecryptable";
  masked_site_password: string;
}

export interface DomainProviderSavePayload {
  id?: string;
  name: string;
  base_url: string;
  admin_password: string;
  clear_admin_password: boolean;
  site_password: string;
  clear_site_password: boolean;
  default_domain: string;
  domains?: string[];
  random_subdomain_domains?: string[];
  enable_prefix: boolean;
  enable_random_subdomain: boolean;
  name_prefix: string;
  name_length: number;
  auto_create_on_lease: boolean;
  enabled: boolean;
  disable_admin_password_check?: boolean;
  server_version?: string;
}

export interface DomainProviderTestPayload {
  provider_id?: string;
  base_url: string;
  admin_password?: string;
  clear_admin_password?: boolean;
  site_password?: string;
  clear_site_password?: boolean;
}

export interface DomainProviderTestResult {
  ok: boolean;
  base_url: string;
  version: string;
  title: string;
  domains: string[];
  default_domains: string[];
  random_subdomain_domains: string[];
  prefix: string;
  min_address_len: number;
  max_address_len: number;
  enable_address_expiry: boolean;
  disable_admin_password_check: boolean;
  admin_verified: boolean;
  address_count: number | null;
}

export interface PrimeAccount {
  id: string;
  name: string;
  email: string;
  has_cookies: boolean;
  has_app_password: boolean;
  synced_alias_count?: number;
  pickup_alias_count?: number;
  has_pickup_url?: boolean;
  can_pickup?: boolean;
  can_manage_aliases?: boolean;
  pickup_only?: boolean;
}

export interface PrimeServiceSettings {
  icloud_prime_url: string;
  has_icloud_prime_token: boolean;
  icloud_prime_token_unreadable: boolean;
  icloud_prime_token_mismatch: boolean;
  masked_icloud_prime_token: string;
}

export interface MailMessage {
  id: string;
  folder: string;
  subject: string;
  from: string;
  received_at: string;
  received_epoch: number;
  otp_codes: string[];
  primary_code: string;
  verification_links: string[];
  primary_link: string;
  sanitized_preview: string;
  sanitized_body?: string;
}

export interface AccountsPayload {
  total: number;
  counts: { total: number; microsoft: number; icloud: number; domain?: number };
  icloud_masters: ICloudMaster[];
  domain_providers?: DomainMailProvider[];
  mail_tags?: MailTag[];
  accounts: MailAccountRow[];
}

export function loadAccounts(params: {
  search?: string;
  source?: string;
  status?: string;
  tagIds?: string[];
  excludeTagIds?: string[];
  limit?: number;
  offset?: number;
}) {
  const qs = new URLSearchParams();
  if (params.search) qs.set("search", params.search);
  if (params.source) qs.set("source", params.source);
  if (params.status) qs.set("status", params.status);
  if (params.tagIds && params.tagIds.length > 0) qs.set("tag_ids", params.tagIds.join(","));
  if (params.excludeTagIds && params.excludeTagIds.length > 0) qs.set("exclude_tag_ids", params.excludeTagIds.join(","));
  qs.set("limit", String(params.limit ?? 200));
  qs.set("offset", String(params.offset ?? 0));
  return get<AccountsPayload>(`/api/mail/accounts?${qs.toString()}`);
}

export function batchDeleteAccounts(emails: string[]) {
  return post<{ deleted: number; requested: number }>("/api/mail/accounts/batch-delete", { emails });
}

export async function loadMailTags(): Promise<MailTag[]> {
  const data = await get<unknown>("/api/mail/tags");
  return listOf<MailTag>(data, ["tags"]);
}

export function createMailTag(payload: { name: string; color: MailTagColor; sort_order?: number }) {
  return post<{ tag: MailTag }>("/api/mail/tags", payload);
}

export function updateMailTag(tagId: string, payload: { name?: string; color?: MailTagColor; sort_order?: number }) {
  return put<{ tag: MailTag }>(`/api/mail/tags/${encodeURIComponent(tagId)}`, payload);
}

export function deleteMailTag(tagId: string) {
  return del<{ deleted: boolean; tag_id: string; detached_count: number }>(
    `/api/mail/tags/${encodeURIComponent(tagId)}`
  );
}

export function setAccountTags(email: string, tagIds: string[]) {
  return put<{ email: string; tags: MailTag[] }>(`/api/mail/accounts/${encodeURIComponent(email)}/tags`, {
    tag_ids: tagIds,
  });
}

export function batchUpdateAccountTags(payload: {
  emails: string[];
  add_tag_ids?: string[];
  remove_tag_ids?: string[];
}) {
  return post<{
    updated_emails: number;
    added_links: number;
    removed_links: number;
    add_tag_ids: string[];
    remove_tag_ids: string[];
  }>("/api/mail/accounts/tags/batch", payload);
}

export function loadAccountSiteUsages(email: string, limit = 60, offset = 0) {
  const qs = new URLSearchParams({ limit: String(limit), offset: String(offset) });
  return get<{
    email: string;
    total: number;
    usages: MailSiteUsageRow[];
    counts: { total: number; reserved: number; registered: number; unknown: number; failed: number; active: number };
  }>(`/api/mail/accounts/${encodeURIComponent(email)}/site-usages?${qs.toString()}`);
}

export function reportSiteUsageStatus(
  usageId: string,
  payload: { status: MailSiteUsageStatus; evidence?: string; note?: string }
) {
  return post<{ updated: boolean; reason?: string; prev_status?: string; usage: MailSiteUsageRow }>(
    `/api/mail/site-usages/${encodeURIComponent(usageId)}/report`,
    payload
  );
}

export interface MailImportFileItem {
  filename: string;
  content: string;
}

export interface MailImportConflictItem {
  email: string;
  existing_kind: string;
  incoming_kind: string;
  line: number;
  filename?: string;
}

export interface MailImportFileResult {
  filename: string;
  format: string;
  imported: number;
  invalid_count: number;
  invalid_lines: number[];
  conflicts?: MailImportConflictItem[];
  conflict_count?: number;
  error?: string;
}

export interface MailImportResponse {
  imported?: number;
  invalid_lines?: (string | number)[];
  invalid_count?: number;
  conflicts?: MailImportConflictItem[];
  conflict_count?: number;
  format?: string;
  error?: string;
  file_results?: MailImportFileResult[];
  failed_files?: string[];
}

export function importAccounts(
  rawText: string,
  defaultKind: string,
  icloudMasterEmail: string,
  files?: MailImportFileItem[],
) {
  const payload: Record<string, unknown> = {
    raw_text: files && files.length > 0 ? "" : rawText,
    default_kind: defaultKind,
    icloud_master_email: icloudMasterEmail,
  };
  if (files && files.length > 0) {
    payload.files = files;
  }
  return post<MailImportResponse>("/api/mail/import", payload);
}

export function deleteAccount(email: string, deleteRemote = false) {
  const suffix = deleteRemote ? "?delete_remote=true" : "";
  return del<{
    deleted: boolean;
    remote_deleted?: boolean;
    preserved_usage_count?: number;
    active_usage_count?: number;
  }>(`/api/mail/accounts/${encodeURIComponent(email)}${suffix}`);
}

export async function loadMasters(): Promise<ICloudMaster[]> {
  const data = await get<unknown>("/api/mail/icloud/masters");
  return listOf<ICloudMaster>(data, ["masters"]);
}

export function saveMaster(payload: { email: string; app_password: string; imap_host: string; imap_port: number }) {
  return post<{ master: ICloudMaster }>("/api/mail/icloud/masters", payload);
}

export function deleteMaster(email: string) {
  return del<{ deleted: boolean }>(`/api/mail/icloud/masters/${encodeURIComponent(email)}`);
}

export async function loadDomainProviders(): Promise<DomainMailProvider[]> {
  const data = await get<unknown>("/api/mail/domain/providers");
  return listOf<DomainMailProvider>(data, ["providers"]);
}

export function saveDomainProvider(payload: DomainProviderSavePayload) {
  return post<{ provider: DomainMailProvider }>("/api/mail/domain/providers", payload);
}

export function deleteDomainProvider(providerId: string) {
  return del<{ deleted: boolean }>(`/api/mail/domain/providers/${encodeURIComponent(providerId)}`);
}

export function testDomainProvider(payload: DomainProviderTestPayload) {
  return post<DomainProviderTestResult>("/api/mail/domain/providers/test", payload);
}

export function createDomainAddress(payload: {
  provider_id: string;
  name?: string;
  domain?: string;
  label?: string;
  enable_prefix?: boolean;
  enable_random_subdomain?: boolean;
}) {
  return post<{ email: string; address_id?: number | null; provider_id: string; domain: string; label: string }>(
    "/api/mail/domain/create",
    payload
  );
}

export function syncDomainAddresses(providerId: string, maxCount = 200) {
  return post<{ provider_id: string; synced: number; remote_total: number }>("/api/mail/domain/sync", {
    provider_id: providerId,
    max_count: maxCount,
  });
}

export async function loadPrimeAccounts(): Promise<PrimeAccount[]> {
  const data = await get<unknown>("/api/mail/icloud/prime/accounts");
  return listOf<PrimeAccount>(data, ["accounts"]);
}

export async function loadPrimeSettings(): Promise<PrimeServiceSettings> {
  const data = await get<{ settings?: Record<string, unknown> }>("/api/system/status");
  const st = data.settings ?? {};
  return {
    icloud_prime_url: String(st.icloud_prime_url || "http://127.0.0.1:8081").trim() || "http://127.0.0.1:8081",
    has_icloud_prime_token: Boolean(st.has_icloud_prime_token),
    icloud_prime_token_unreadable: Boolean(st.icloud_prime_token_unreadable),
    icloud_prime_token_mismatch: Boolean(st.icloud_prime_token_mismatch),
    masked_icloud_prime_token: String(st.masked_icloud_prime_token || ""),
  };
}

export async function savePrimeSettings(payload: {
  icloud_prime_url: string;
  icloud_prime_token?: string;
  clear_icloud_prime_token?: boolean;
}): Promise<PrimeServiceSettings> {
  const data = await put<{ settings?: Record<string, unknown> }>("/api/system/settings", payload);
  const st = data.settings ?? {};
  return {
    icloud_prime_url: String(st.icloud_prime_url || payload.icloud_prime_url || "http://127.0.0.1:8081").trim(),
    has_icloud_prime_token: Boolean(st.has_icloud_prime_token),
    icloud_prime_token_unreadable: Boolean(st.icloud_prime_token_unreadable),
    icloud_prime_token_mismatch: Boolean(st.icloud_prime_token_mismatch),
    masked_icloud_prime_token: String(st.masked_icloud_prime_token || ""),
  };
}

export function syncPrime(accountId: string) {
  return post<{ synced?: number; count?: number }>("/api/mail/icloud/prime/sync", { account_id: accountId });
}

export function createPrimeAlias(accountId: string, label: string) {
  return post<{ alias?: string; email?: string }>("/api/mail/icloud/prime/create", {
    account_id: accountId,
    label,
  });
}

export async function fetchMessages(email: string, top = 10): Promise<MailMessage[]> {
  const data = await post<unknown>("/api/mail/messages", {
    email,
    top,
    subject_keyword: "",
    sender_keyword: "",
    include_sanitized_body: true,
  });
  return listOf<MailMessage>(data, ["messages"]);
}
