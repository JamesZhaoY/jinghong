import { get, listOf } from "@/lib/api";

export interface ProviderRow {
  id: string;
  name: string;
  protocol: string;
  base_url: string;
  model: string;
  max_tokens?: number;
  context_window?: number;
  resolved_context_window?: number;
  context_window_estimated?: boolean;
  input_price_per_1m?: number;
  output_price_per_1m?: number;
  is_default?: boolean;
  is_vision?: boolean | number;
  is_utility?: boolean | number;
  is_judge?: boolean | number;
  reasoning_effort?: string;
  reasoning_efforts?: string[];
  has_api_key?: boolean;
  key_count?: number;
  key_pool_health?: { total: number; healthy: number; cooling: number };
  masked_api_key?: string;
  masked_api_keys?: string[];
  proxy_url?: string;
  extra_headers?: Record<string, string>;
  created_at?: number;
}

export const JUDGE_ONLY_PROTOCOLS = new Set(["typesafe_systemone"]);

export function isJudgeOnlyProtocol(protocol?: string | null): boolean {
  return JUDGE_ONLY_PROTOCOLS.has(String(protocol ?? "").trim().toLowerCase());
}

export function filterChatProviders(providers: ProviderRow[]): ProviderRow[] {
  return providers.filter((provider) => !isJudgeOnlyProtocol(provider.protocol));
}

export async function loadProviders(): Promise<ProviderRow[]> {
  const data = await get<unknown>("/api/providers");
  return listOf<ProviderRow>(data, ["providers"]);
}
