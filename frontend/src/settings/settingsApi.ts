import { del, get, patch, post, put } from "@/lib/api";
import {
  loadProviders,
  type ProviderKeyItem,
  type ProviderModelConfig,
  type ProviderRow,
} from "@/stores/providersApi";

export { loadProviders, type ProviderKeyItem, type ProviderModelConfig, type ProviderRow };

export interface ProviderInput {
  id?: string;
  name: string;
  protocol: string;
  base_url: string;
  model: string;
  models?: string[];
  model_configs?: Record<string, ProviderModelConfig>;
  api_key?: string;
  api_keys?: string[];
  key_meta?: Record<string, Partial<ProviderKeyItem>>;
  max_tokens?: number;
  context_window?: number;
  input_price_per_1m?: number;
  output_price_per_1m?: number;
  is_vision?: boolean;
  vision_model?: string;
  is_utility?: boolean;
  utility_model?: string;
  is_judge?: boolean;
  judge_model?: string;
  reasoning_effort?: string;
  reasoning_efforts?: string[];
  is_default?: boolean;
  proxy_url?: string;
  extra_headers?: Record<string, string>;
}

export interface ProxyRow {
  id: string;
  kind: string;
  label: string;
  masked_value: string;
  region_default: string;
  status: string;
  last_exit_ip?: string;
  last_country?: string;
  last_latency_ms?: number;
  last_error?: string;
  protocol?: string;
  checked_at?: number;
}

export interface ProxyBatchStatus {
  running: boolean;
  total: number;
  checked: number;
  ok_count: number;
  fail_count: number;
  current: string;
  error: string;
  started_at: number;
  finished_at: number;
}

export type SlotErrorEntry = string | { at?: number; error?: string };

export interface DirectEgressStats {
  enabled?: boolean;
  port?: number;
  proxy_url?: string;
  direct_static_cdns?: boolean;
  direct_domains?: string[];
  block_trackers?: boolean;
  blocked_tracker_requests?: number;
  total_requests?: number;
  direct_requests?: number;
  direct_bytes?: number;
  bypass_requests?: number;
  bypass_bytes_saved?: number;
  saved_proxy_bytes?: number;
  bytes_up?: number;
  bytes_down?: number;
  bytes_total?: number;
  active_connections?: number;
  last_error?: string;
  [key: string]: unknown;
}

export interface SlotRow {
  slot_id?: string | number;
  proxy_id?: string;
  region?: string;
  exit_ip?: string;
  chained?: boolean;
  masked_via_proxy?: string;
  failed_connects?: number;
  avg_connect_ms?: number | null;
  recent_errors?: SlotErrorEntry[];
  bytes_up?: number;
  bytes_down?: number;
  bytes_saved_direct?: number;
}

export type ProxySlot = SlotRow;

export interface ProxiesPayload {
  proxies: ProxyRow[];
  slots: SlotRow[];
  direct_egress?: DirectEgressStats;
  settings?: SystemSettings;
}

export interface AuthSession {
  id: string;
  created_at: number;
  last_seen_at: number;
  expires_at: number;
  ua: string;
  ip: string;
}

export interface AppVersionPayload {
  current_version?: string;
  image_version?: string;
  latest_version?: string;
  latest_tag?: string;
  release_name?: string;
  release_url?: string;
  release_notes?: string;
  published_at?: string;
  update_available?: boolean;
  can_hot_update?: boolean;
  can_rollback?: boolean;
  rollback_target_version?: string;
  docker_rebuild_required?: boolean;
  changed_docker_files?: string[];
  docker_rebuild_command?: string;
  runtime_mode?: string;
  active_code_root?: string;
  phase?: string;
  progress?: number;
  running?: boolean;
  message?: string;
  last_checked_at?: number;
  check_error?: string;
  last_update_result?: {
    action?: string;
    version?: string;
    release_id?: string;
    at?: number;
    message?: string;
  } | null;
  log?: string[];
}

export interface ChangelogEntry {
  version: string;
  date: string;
  headline: string;
  body: string;
}

export interface ChangelogPayload {
  available?: boolean;
  entries?: ChangelogEntry[];
  content?: string;
  text?: string;
  current?: string;
  path?: string;
}

export interface RuntimeStatus {
  phase: string;
  mode?: string;
  progress: number;
  installing?: boolean;
  installing_version?: string;
  installed: boolean;
  version: string;
  latest_version: string;
  target_version?: string;
  update_available: boolean;
  last_checked_at?: number;
  check_error?: string;
  running: boolean;
  message: string;
  log?: string[];
}

export interface ReaToolComponent {
  id: string;
  name: string;
  version: string;
  installed: boolean;
  size_bytes?: number;
  error?: string;
}

export interface ReaToolsStatus {
  enabled: boolean;
  phase: string;
  running: boolean;
  progress: number;
  message: string;
  installed: boolean;
  arch: string;
  size_bytes: number;
  installed_at?: number;
  components: ReaToolComponent[];
  log?: string[];
  host_home?: string;
  sandbox_home?: string;
}

export interface AllUpdatesPayload {
  app: AppVersionPayload;
  camoucat: RuntimeStatus;
  chrome?: RuntimeStatus;
  rea: RuntimeStatus;
}

export interface SystemSettings {
  yescaptcha_api_base?: string;
  has_yescaptcha_key?: boolean;
  yescaptcha_key_status?: "missing" | "configured" | "corrupted" | "base_mismatch";
  yescaptcha_key_unreadable?: boolean;
  yescaptcha_key_bound_base?: string;
  masked_yescaptcha_key?: string;
  default_max_steps_per_run?: number;
  default_max_tokens_per_run?: number;
  default_max_cost_usd_per_run?: number;
  proxy_chain_mode?: "auto" | "always" | "off";
  proxy_chain_url?: string;
  block_heavy_media_default?: boolean;
  default_browser_engine?: "chrome" | "firefox";
  default_chrome_os?: "windows" | "linux" | "macos";
  humanize_default?: "off" | "balanced" | "strict" | "";
  proxy_direct_downloads?: boolean;
  proxy_direct_static_cdns?: boolean;
  proxy_direct_domains?: string[];
  proxy_block_trackers?: boolean;
  [key: string]: unknown;
}

export async function loadSystemSettings(): Promise<SystemSettings> {
  const data = await get<{ settings?: SystemSettings }>("/api/system/status");
  return data.settings ?? {};
}

export function saveSystemSettings(
  patch: Omit<Partial<SystemSettings>, "proxy_direct_domains"> & {
    proxy_direct_domains?: string[] | string;
    clear_yescaptcha_client_key?: boolean;
  }
) {
  return put<{ settings: SystemSettings }>("/api/system/settings", patch);
}

export function testYesCaptcha(payload?: { api_base?: string; client_key?: string }) {
  return post<{ ok: boolean; balance?: number | null }>("/api/system/yescaptcha/test", payload ?? {});
}

export function saveProvider(payload: ProviderInput) {
  return post<{ provider: ProviderRow }>("/api/providers", payload);
}

export function removeProvider(id: string) {
  return del<{ deleted: boolean }>(`/api/providers/${encodeURIComponent(id)}`);
}

export function setDefaultProvider(id: string, model?: string) {
  return post<{ ok: boolean }>(
    `/api/providers/${encodeURIComponent(id)}/default`,
    model ? { model } : {}
  );
}

export function testProvider(id: string, model?: string) {
  return post<{ ok?: boolean; latency_ms?: number; model?: string; reply?: string; provider?: ProviderRow }>(
    `/api/providers/${encodeURIComponent(id)}/test`,
    model ? { model } : {}
  );
}

export function listProviderKeys(providerId: string) {
  return get<{
    provider_id: string;
    keys: ProviderKeyItem[];
    health: { total: number; healthy: number; cooling: number };
  }>(`/api/providers/${encodeURIComponent(providerId)}/keys`);
}

export function addProviderKeys(
  providerId: string,
  payload: {
    raw_keys?: string;
    keys?: Array<{
      api_key: string;
      note?: string;
      enabled?: boolean;
      is_primary?: boolean;
      allowed_models?: string[];
      max_concurrency?: number;
      balance_note?: string;
      spend_limit?: number;
    }>;
  }
) {
  return post<{ added: number; skipped: number; provider?: ProviderRow }>(
    `/api/providers/${encodeURIComponent(providerId)}/keys`,
    payload
  );
}

export function updateProviderKey(
  providerId: string,
  keyId: string,
  payload: {
    api_key?: string;
    note?: string;
    enabled?: boolean;
    is_primary?: boolean;
    allowed_models?: string[];
    max_concurrency?: number;
    balance_note?: string;
    spend_limit?: number;
  }
) {
  return patch<{ key_id: string; provider?: ProviderRow }>(
    `/api/providers/${encodeURIComponent(providerId)}/keys/${encodeURIComponent(keyId)}`,
    payload
  );
}

export function deleteProviderKey(providerId: string, keyId: string) {
  return del<{ deleted: boolean; key_id: string; provider?: ProviderRow }>(
    `/api/providers/${encodeURIComponent(providerId)}/keys/${encodeURIComponent(keyId)}`
  );
}

export function resetProviderKeyCooldown(providerId: string, keyId: string) {
  return post<{ ok: boolean; provider?: ProviderRow }>(
    `/api/providers/${encodeURIComponent(providerId)}/keys/${encodeURIComponent(keyId)}/reset-cooldown`,
    {}
  );
}

export function testProviderKey(providerId: string, keyId: string, model?: string) {
  return post<{ ok?: boolean; latency_ms?: number; key_id?: string; provider?: ProviderRow }>(
    `/api/providers/${encodeURIComponent(providerId)}/keys/${encodeURIComponent(keyId)}/test`,
    model ? { model } : {}
  );
}

export interface ProviderModel {
  id: string;
  label: string;
  max_output_tokens?: number;
  context_window?: number;
  reasoning_efforts?: string[];
  reasoning_effort_supported?: boolean;
}

export function fetchModels(payload: { id?: string; protocol: string; base_url: string; api_key?: string; api_keys?: string[] }) {
  return post<{ count: number; models: ProviderModel[] }>("/api/providers/fetch-models", payload);
}

export async function loadProxies(): Promise<ProxiesPayload> {
  const data = await get<Partial<ProxiesPayload>>("/api/proxies");
  return {
    proxies: data.proxies ?? [],
    slots: data.slots ?? [],
    direct_egress: data.direct_egress,
    settings: data.settings,
  };
}

export function importProxies(rawText: string, defaultProtocol: string, regionDefault: string) {
  return post<{ added?: number; updated?: number; skipped?: number }>("/api/proxies/import", {
    raw_text: rawText,
    default_protocol: defaultProtocol,
    region_default: regionDefault,
  });
}

export function checkBatch(params: { limit?: number; concurrency?: number; only_untested?: boolean }) {
  const qs = new URLSearchParams();
  qs.set("limit", String(params.limit ?? 0));
  qs.set("concurrency", String(params.concurrency ?? 6));
  qs.set("only_untested", params.only_untested ? "true" : "false");
  return post<{ started?: boolean; total?: number }>(`/api/proxies/check-batch?${qs.toString()}`);
}

export function batchStatus() {
  return get<ProxyBatchStatus>("/api/proxies/check-batch/status");
}

export function checkOne(id: string) {
  return post<{
    ok?: boolean;
    latency_ms?: number;
    exit_ip?: string;
    country?: string;
    error?: string;
    warning?: string;
    chained?: boolean;
    masked_via_proxy?: string;
  }>(`/api/proxies/${encodeURIComponent(id)}/check`);
}

export function clearProxies(onlyFailed: boolean) {
  return post<{ removed: number }>("/api/proxies/clear", { only_failed: onlyFailed });
}

export function dedupeProxiesByExitIp(dryRun = false) {
  return post<{
    removed: number;
    unique_ips: number;
    kept: number;
    skipped_protected?: number;
    dry_run?: boolean;
  }>(dryRun ? "/api/proxies/dedupe-exit-ip?dry_run=true" : "/api/proxies/dedupe-exit-ip");
}

export function removeProxy(id: string) {
  return del<{ deleted: boolean }>(`/api/proxies/${encodeURIComponent(id)}`);
}

export function appVersion() {
  return get<AppVersionPayload>("/api/system/app/version");
}

export function checkAppUpdate() {
  return post<AppVersionPayload>("/api/system/app/check-update");
}

export function checkAllUpdates() {
  return post<AllUpdatesPayload>("/api/system/runtimes/check-updates");
}

export function applyUpdate(force = false) {
  return post<{ started?: boolean; message?: string }>("/api/system/app/update", { force });
}

export function rollback(force = false) {
  return post<{ started?: boolean; message?: string }>("/api/system/app/rollback", { force });
}

export function changelog() {
  return get<ChangelogPayload>("/api/system/changelog");
}

export function camoucatStatus() {
  return get<RuntimeStatus>("/api/system/camoucat/status");
}

export function camoucatAction(action: "install" | "repair", payload?: { version?: string; mode?: string }) {
  return post<{ started?: boolean; message?: string }>(
    `/api/system/camoucat/${action}`,
    action === "install" && payload ? payload : undefined
  );
}

export function chromeStatus() {
  return get<RuntimeStatus>("/api/system/chrome/status");
}

export function chromeAction(action: "install" | "repair", payload?: { version?: string; mode?: string }) {
  return post<{ started?: boolean; message?: string }>(
    `/api/system/chrome/${action}`,
    action === "install" && payload ? payload : undefined
  );
}

export function reaStatus() {
  return get<RuntimeStatus>("/api/system/rea/status");
}

export function reaAction(action: "install" | "repair", payload?: { version?: string; mode?: string }) {
  return post<{ started?: boolean; message?: string }>(
    `/api/system/rea/${action}`,
    action === "install" && payload ? payload : undefined
  );
}

export function reaLog() {
  return get<{ log?: string[]; phase?: string; message?: string }>("/api/system/rea/log");
}

export function reaToolsStatus() {
  return get<ReaToolsStatus>("/api/system/rea/tools/status");
}

export function reaToolsEnable() {
  return post<ReaToolsStatus>("/api/system/rea/tools/enable");
}

export function reaToolsDisable() {
  return post<ReaToolsStatus>("/api/system/rea/tools/disable");
}

export function reaToolsRepair() {
  return post<ReaToolsStatus>("/api/system/rea/tools/repair");
}

export async function loadSessions(): Promise<{ sessions: AuthSession[]; currentId: string }> {
  const data = await get<{ sessions?: AuthSession[]; current_id?: string }>("/api/auth/sessions");
  return { sessions: data.sessions ?? [], currentId: data.current_id ?? "" };
}

export function revokeSession(sessionId: string) {
  return post<{ revoked: number }>("/api/auth/sessions/revoke", { session_id: sessionId });
}

export function revokeOthers() {
  return post<{ revoked: number }>("/api/auth/sessions/revoke-others");
}

export function changePassword(oldPassword: string, newPassword: string) {
  return post<{ ok: boolean }>("/api/auth/password", {
    old_password: oldPassword,
    new_password: newPassword,
  });
}

export interface BackupCounts {
  providers: number;
  vault_entries: number;
  documents: number;
  sources: number;
  browser_profiles: number;
  proxies: number;
}

export interface BackupConflictItem {
  kind: string;
  reason: string;
  original_id: string;
  existing_id: string;
  restored_id: string;
  site?: string;
  title?: string;
  filename?: string;
}

export interface BackupImportResult {
  ok: boolean;
  mode: string;
  exported_at?: number;
  snapshot_id?: string;
  restored: BackupCounts;
  skipped?: BackupCounts;
  conflicts?: BackupConflictItem[];
  id_map?: Record<string, Record<string, string>>;
  updated_references?: number;
}

export function exportEncryptedBackup(password: string) {
  return post<{ bundle: string; exported_at: number; counts: BackupCounts }>("/api/system/backup/export", {
    password,
  });
}

export function importEncryptedBackup(payload: { bundle: string; password: string; mode: "merge" | "replace" }) {
  return post<BackupImportResult>("/api/system/backup/import", payload);
}

export type WatchdogMode = "protect" | "audit" | "strict";

export interface WatchdogConfigState {
  watchdog_mode: WatchdogMode;
  watchdog_inbound_isolation: boolean;
  watchdog_action_gate: boolean;
  watchdog_redact_pii: boolean;
  watchdog_log_allowed: boolean;
}

export interface WatchdogSummary {
  total_all: number;
  total_24h: number;
  last_event_ts: number;
  by_direction_24h: Record<string, number>;
  by_action_24h: Record<string, number>;
  redacted_24h: number;
  blocked_24h: number;
  approval_required_24h: number;
  flagged_24h: number;
}

export interface WatchdogStatusPayload {
  enabled: boolean;
  mode: WatchdogMode;
  config: WatchdogConfigState;
  model_can_disable: boolean;
  policy_notes: string[];
  summary: WatchdogSummary;
  ledger_health?: {
    degraded: boolean;
    write_failures: number;
    last_error: string;
    last_error_ts: number;
  };
}

export interface WatchdogLedgerEvent {
  id: number;
  ts: number;
  run_id: string;
  direction: string;
  data_type: string;
  rule_id: string;
  action: string;
  target: string;
  digest_sha256: string;
  mode: string;
  outcome: string;
  detail: Record<string, unknown>;
}

export interface WatchdogLedgerPayload {
  events: WatchdogLedgerEvent[];
  total: number;
  limit: number;
  offset: number;
}

export function loadWatchdogStatus() {
  return get<WatchdogStatusPayload>("/api/system/watchdog/status");
}

export function updateWatchdogConfig(patch: Partial<WatchdogConfigState>) {
  return put<WatchdogStatusPayload>("/api/system/watchdog/config", patch);
}

export function loadWatchdogLedger(params: {
  direction?: string;
  action?: string;
  q?: string;
  limit?: number;
  offset?: number;
  signal?: AbortSignal;
}) {
  const qs = new URLSearchParams();
  if (params.direction) qs.set("direction", params.direction);
  if (params.action) qs.set("action", params.action);
  if (params.q) qs.set("q", params.q);
  if (params.limit) qs.set("limit", String(params.limit));
  if (params.offset) qs.set("offset", String(params.offset));
  const suffix = qs.toString();
  return get<WatchdogLedgerPayload>(`/api/system/watchdog/ledger${suffix ? `?${suffix}` : ""}`, params.signal);
}

export type ResourceLeakCategoryKey =
  | "subprocesses"
  | "browser_sessions"
  | "proxy_slots"
  | "http_pools"
  | "remote_approvals"
  | "stalled_runs"
  | "runtime_caches";

export interface ResourceLeakCategoryReport {
  status: string;
  available: boolean;
  error?: string;
  leaked_count: number;
  total_count: number;
  items: Array<Record<string, unknown>>;
}

export interface ResourceLeakReport {
  status: string;
  checked_at: number;
  trigger: string;
  total_leaks: number;
  unavailable_probes: string[];
  thresholds: Record<string, number>;
  last_reclaim_at: number;
  categories: Record<ResourceLeakCategoryKey, ResourceLeakCategoryReport>;
}

export interface ResourceReclaimResult {
  ok: boolean;
  dry_run: boolean;
  preview_id?: string;
  server_now?: number;
  expires_at?: number;
  targets: string[];
  reclaimed: Record<string, unknown>;
  skipped_state_changed?: Record<string, unknown[]>;
  errors: string[];
  report: ResourceLeakReport;
}

export interface ResourceReclaimHistoryItem {
  id: number;
  ts: number;
  targets: string[];
  preview_id: string;
  reclaimed_counts: Record<string, number>;
  reclaimed_total: number;
  skipped_counts: Record<string, number>;
  skipped_total: number;
  remaining_leaks: number;
  error_count: number;
  errors: string[];
  ok: boolean;
}

export interface ResourceReclaimHistoryPayload {
  items: ResourceReclaimHistoryItem[];
  total: number;
}

export function loadResourceLeaks(refresh = false) {
  return get<ResourceLeakReport>(`/api/system/resources/leaks${refresh ? "?refresh=1" : ""}`);
}

export function reclaimResources(targets: string[] = ["all"], dryRun = false, previewId = "") {
  return post<ResourceReclaimResult>("/api/system/resources/reclaim", {
    targets,
    dry_run: dryRun,
    ...(previewId ? { preview_id: previewId } : {}),
  });
}

export function loadResourceHistory(limit = 20) {
  return get<ResourceReclaimHistoryPayload>(`/api/system/resources/history?limit=${Math.max(1, Math.min(100, limit))}`);
}

