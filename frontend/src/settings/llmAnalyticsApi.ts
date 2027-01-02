import { get, put } from "@/lib/api";

export type LlmRoleKey = "primary" | "compact" | "subagent" | "summary";
export type AuxLlmRoleKey = "compact" | "subagent" | "summary";

export interface RouteTarget {
  provider_id: string;
  model: string;
  label?: string;
}

export interface LlmRoutingConfig {
  fallback_enabled: boolean;
  max_fallbacks: number;
  fallback_chain: RouteTarget[];
  role_routes: Record<string, RouteTarget | null>;
}

export interface LlmProviderSummary {
  id: string;
  name: string;
  protocol: string;
  model: string;
  models: string[];
  is_default?: boolean;
  has_api_key?: boolean;
}

export interface LlmRoutingPayload {
  routing: LlmRoutingConfig;
  providers: LlmProviderSummary[];
}

export interface ModelPricingEntry {
  model_pattern: string;
  input_per_1m: number;
  output_per_1m: number;
  cached_input_per_1m: number;
  updated_at?: number;
}

export interface LlmPricingPayload {
  custom: ModelPricingEntry[];
  defaults: ModelPricingEntry[];
}

export interface ModelPricingUpdateInput {
  entries?: Array<ModelPricingEntry & { delete?: boolean }>;
  delete_patterns?: string[];
  replace_all?: boolean;
}

export interface UsageModelRow {
  model: string;
  calls: number;
  prompt_tokens: number;
  completion_tokens: number;
  cached_tokens: number;
  cost_usd: number;
  cache_hit_rate: number;
  avg_latency_ms?: number;
  fallback_count?: number;
}

export interface UsageSiteRow {
  site: string;
  calls: number;
  prompt_tokens: number;
  completion_tokens: number;
  cached_tokens: number;
  cost_usd: number;
  cache_hit_rate: number;
  fallback_count?: number;
}

export interface UsageRoleRow {
  role: string;
  calls: number;
  prompt_tokens: number;
  completion_tokens: number;
  cached_tokens: number;
  cost_usd: number;
  cache_hit_rate: number;
}

export interface LlmUsageSummary {
  days: number;
  total_calls: number;
  total_cost_usd: number;
  total_prompt_tokens: number;
  total_completion_tokens: number;
  total_cached_tokens: number;
  cache_hit_rate: number;
  fallback_count: number;
  by_model: UsageModelRow[];
  by_site: UsageSiteRow[];
  by_role: UsageRoleRow[];
}

export interface LlmUsageTimeseriesPoint {
  date: string;
  calls: number;
  prompt_tokens: number;
  completion_tokens: number;
  cached_tokens: number;
  cost_usd: number;
  cache_hit_rate: number;
}

export interface LlmUsageTimeseriesPayload {
  days: number;
  series: LlmUsageTimeseriesPoint[];
}

export function clampAnalyticsDays(days: number): number {
  if (!Number.isFinite(days)) return 30;
  return Math.max(1, Math.min(365, Math.floor(days)));
}

export function formatCostUsd(usd: number): string {
  if (!Number.isFinite(usd) || usd <= 0) return "$0.0000";
  if (usd < 0.0001) return "<$0.0001";
  if (usd < 100) return `$${usd.toFixed(4)}`;
  return `$${usd.toFixed(2)}`;
}

export function formatTokenCount(tokens: number): string {
  if (!Number.isFinite(tokens) || tokens <= 0) return "0";
  const abs = Math.round(tokens);
  if (abs < 1_000) return String(abs);
  if (abs < 1_000_000) return `${(abs / 1_000).toFixed(1)}K`;
  if (abs < 1_000_000_000) return `${(abs / 1_000_000).toFixed(2)}M`;
  return `${(abs / 1_000_000_000).toFixed(2)}B`;
}

export function computeCacheHitRate(cachedTokens: number, promptTokens: number): number {
  if (!Number.isFinite(promptTokens) || promptTokens <= 0) return 0;
  if (!Number.isFinite(cachedTokens) || cachedTokens <= 0) return 0;
  return Math.min(1, cachedTokens / promptTokens);
}

export function formatPercent(ratio: number, digits = 1): string {
  if (!Number.isFinite(ratio) || ratio <= 0) return `${(0).toFixed(digits)}%`;
  const clamped = Math.min(1, ratio);
  return `${(clamped * 100).toFixed(digits)}%`;
}

export function loadLlmRouting(signal?: AbortSignal): Promise<LlmRoutingPayload> {
  return get<LlmRoutingPayload>("/api/llm/routing", signal);
}

export function saveLlmRouting(config: LlmRoutingConfig): Promise<{ routing: LlmRoutingConfig }> {
  return put<{ routing: LlmRoutingConfig }>("/api/llm/routing", config);
}

export function loadLlmPricing(signal?: AbortSignal): Promise<LlmPricingPayload> {
  return get<LlmPricingPayload>("/api/llm/pricing", signal);
}

export function saveLlmPricing(payload: ModelPricingUpdateInput): Promise<{ custom: ModelPricingEntry[] }> {
  return put<{ custom: ModelPricingEntry[] }>("/api/llm/pricing", payload);
}

export function loadLlmUsageSummary(days = 30, signal?: AbortSignal): Promise<LlmUsageSummary> {
  return get<LlmUsageSummary>(`/api/llm/analytics/summary?days=${clampAnalyticsDays(days)}`, signal);
}

export function loadLlmUsageTimeseries(days = 30, signal?: AbortSignal): Promise<LlmUsageTimeseriesPayload> {
  return get<LlmUsageTimeseriesPayload>(`/api/llm/analytics/timeseries?days=${clampAnalyticsDays(days)}`, signal);
}
