import { get, listOf } from "@/lib/api";

export const PROVIDER_MODEL_SEP = "::";

export interface ProviderModelConfig {
  label?: string;
  context_window?: number;
  max_output_tokens?: number;
  reasoning_efforts?: string[];
  input_price_per_1m?: number;
  output_price_per_1m?: number;
  free?: boolean;
}

export interface ProviderKeyItem {
  id: string;
  index?: number;
  masked: string;
  note: string;
  enabled: boolean;
  is_primary: boolean;
  allowed_models: string[];
  max_concurrency: number;
  balance_note: string;
  spend_limit: number;
  cooling_sec: number;
  is_hard_failed: boolean;
  last_error: string;
  success_count: number;
  fail_count: number;
  in_flight: number;
}

export interface ProviderRow {
  id: string;
  selection_id?: string;
  name: string;
  protocol: string;
  base_url: string;
  model: string;
  default_model?: string;
  models?: string[];
  model_configs?: Record<string, ProviderModelConfig>;
  max_tokens?: number;
  context_window?: number;
  resolved_context_window?: number;
  context_window_estimated?: boolean;
  input_price_per_1m?: number;
  output_price_per_1m?: number;
  is_default?: boolean;
  is_vision?: boolean | number;
  vision_model?: string;
  is_utility?: boolean | number;
  utility_model?: string;
  is_judge?: boolean | number;
  judge_model?: string;
  reasoning_effort?: string;
  reasoning_efforts?: string[];
  has_api_key?: boolean;
  key_count?: number;
  enabled_key_count?: number;
  key_pool_health?: { total: number; healthy: number; cooling: number };
  key_meta?: Record<string, Partial<ProviderKeyItem>>;
  key_items?: ProviderKeyItem[];
  masked_api_key?: string;
  masked_api_keys?: string[];
  proxy_url?: string;
  extra_headers?: Record<string, string>;
  created_at?: number;
}

export interface ProviderModelOption {
  selectionId: string;
  providerId: string;
  providerName: string;
  protocol: string;
  model: string;
  label: string;
  isDefaultProvider: boolean;
  isPrimaryModel: boolean;
  hasApiKey: boolean;
  contextWindow?: number;
  reasoningEfforts: string[];
  provider: ProviderRow;
}

export const JUDGE_ONLY_PROTOCOLS = new Set(["typesafe_systemone"]);

export function isJudgeOnlyProtocol(protocol?: string | null): boolean {
  return JUDGE_ONLY_PROTOCOLS.has(String(protocol ?? "").trim().toLowerCase());
}

export function filterChatProviders(providers: ProviderRow[]): ProviderRow[] {
  return providers.filter((provider) => !isJudgeOnlyProtocol(provider.protocol));
}

export function splitProviderSelection(ref?: string | null): { providerId: string; model: string } {
  const raw = String(ref ?? "").trim();
  if (!raw) return { providerId: "", model: "" };
  const idx = raw.indexOf(PROVIDER_MODEL_SEP);
  if (idx < 0) return { providerId: raw, model: "" };
  return {
    providerId: raw.slice(0, idx).trim(),
    model: raw.slice(idx + PROVIDER_MODEL_SEP.length).trim(),
  };
}

export function makeProviderSelectionId(providerId: string, model?: string, defaultModel?: string): string {
  const pid = providerId.trim();
  const m = String(model ?? "").trim();
  const dm = String(defaultModel ?? "").trim();
  if (!pid) return "";
  if (!m || m === dm) return pid;
  return `${pid}${PROVIDER_MODEL_SEP}${m}`;
}

export function providerEnabledModels(provider: ProviderRow): string[] {
  const out: string[] = [];
  const seen = new Set<string>();
  const primary = String(provider.default_model || provider.model || "").trim();
  if (primary) {
    seen.add(primary);
    out.push(primary);
  }
  for (const item of provider.models ?? []) {
    const clean = String(item ?? "").trim();
    if (clean && !seen.has(clean)) {
      seen.add(clean);
      out.push(clean);
    }
  }
  return out;
}

export function expandProviderModelOptions(providers: ProviderRow[]): ProviderModelOption[] {
  const options: ProviderModelOption[] = [];
  for (const provider of providers) {
    const primary = String(provider.default_model || provider.model || "").trim();
    const models = providerEnabledModels(provider);
    const configs = provider.model_configs ?? {};
    for (const mid of models) {
      const cfg = configs[mid];
      const isPrimary = mid === primary;
      const selectionId = isPrimary ? provider.id : `${provider.id}${PROVIDER_MODEL_SEP}${mid}`;
      const efforts =
        cfg?.reasoning_efforts && cfg.reasoning_efforts.length > 0
          ? cfg.reasoning_efforts
          : isPrimary
            ? (provider.reasoning_efforts ?? [])
            : [];
      const ctxWin = cfg?.context_window || (isPrimary ? (provider.context_window || provider.resolved_context_window) : undefined);
      options.push({
        selectionId,
        providerId: provider.id,
        providerName: provider.name,
        protocol: provider.protocol,
        model: mid,
        label: cfg?.label || mid,
        isDefaultProvider: Boolean(provider.is_default),
        isPrimaryModel: isPrimary,
        hasApiKey: Boolean(provider.has_api_key),
        contextWindow: ctxWin,
        reasoningEfforts: efforts,
        provider,
      });
    }
  }
  return options;
}

export function resolveProviderOption(
  providers: ProviderRow[],
  selectionRef?: string | null,
): ProviderRow | undefined {
  if (!providers.length) return undefined;
  const { providerId, model } = splitProviderSelection(selectionRef);
  const found =
    providers.find((p) => p.id === providerId)
    ?? providers.find((p) => p.is_default)
    ?? providers[0];
  if (!found) return undefined;
  const primary = String(found.default_model || found.model || "").trim();
  const enabled = providerEnabledModels(found);
  const effModel = model && enabled.includes(model) ? model : primary;
  const cfg = found.model_configs?.[effModel];
  const selectionId = effModel && effModel !== primary ? `${found.id}${PROVIDER_MODEL_SEP}${effModel}` : found.id;
  return {
    ...found,
    selection_id: selectionId,
    model: effModel,
    reasoning_efforts:
      cfg?.reasoning_efforts && cfg.reasoning_efforts.length > 0
        ? cfg.reasoning_efforts
        : effModel === primary
          ? (found.reasoning_efforts ?? [])
          : [],
    context_window: cfg?.context_window ?? (effModel === primary ? found.context_window : 0),
  };
}

export async function loadProviders(): Promise<ProviderRow[]> {
  const data = await get<unknown>("/api/providers");
  return listOf<ProviderRow>(data, ["providers"]);
}
