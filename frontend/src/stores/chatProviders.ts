import { create } from "zustand";
import {
  filterChatProviders,
  loadProviders,
  resolveProviderOption,
  type ProviderRow,
} from "./providersApi";

const PROVIDER_KEY = "jh.chat.provider";
const EFFORT_KEY = "jh.chat.reasoning_effort";
const EFFORT_TOKEN_RE = /^[a-z0-9][a-z0-9_-]{0,23}$/;

function savedProvider() {
  try {
    return localStorage.getItem(PROVIDER_KEY) ?? "";
  } catch {
    return "";
  }
}

function savedEfforts(): Record<string, string> {
  try {
    const raw = localStorage.getItem(EFFORT_KEY);
    if (!raw) return {};
    const parsed = JSON.parse(raw);
    if (!parsed || typeof parsed !== "object" || Array.isArray(parsed)) return {};
    const out: Record<string, string> = {};
    for (const [k, v] of Object.entries(parsed as Record<string, unknown>)) {
      if (typeof k === "string" && k && typeof v === "string") {
        const clean = v.trim().toLowerCase();
        if (!clean || EFFORT_TOKEN_RE.test(clean)) out[k] = clean;
      }
    }
    return out;
  } catch {
    return {};
  }
}

function persistEfforts(map: Record<string, string>) {
  try {
    localStorage.setItem(EFFORT_KEY, JSON.stringify(map));
  } catch {
    return;
  }
}

export function resolveEffectiveEffort(
  provider: ProviderRow | undefined,
  effortByProvider: Record<string, string>,
): string {
  if (!provider?.id) return "";
  const selKey = String(provider.selection_id || provider.id);
  const raw = String(effortByProvider[selKey] ?? effortByProvider[provider.id] ?? "").trim().toLowerCase();
  const options = Array.isArray(provider.reasoning_efforts) ? provider.reasoning_efforts : [];
  if (options.length > 0) {
    return options.includes(raw) ? raw : "";
  }
  return EFFORT_TOKEN_RE.test(raw) ? raw : "";
}

interface ChatProviders {
  providers: ProviderRow[];
  preferred: string;
  effortByProvider: Record<string, string>;
  loadedAt: number;
  load: (opts?: { force?: boolean }) => Promise<void>;
  select: (id: string) => void;
  setEffort: (providerId: string, effort: string) => void;
}

const PROVIDERS_FRESH_MS = 30_000;
let providersInflight: Promise<void> | null = null;
let providersSeq = 0;

export const useChatProviders = create<ChatProviders>((set, get) => ({
  providers: [],
  preferred: savedProvider(),
  effortByProvider: savedEfforts(),
  loadedAt: 0,
  load: async (opts) => {
    if (!opts?.force) {
      if (providersInflight) return providersInflight;
      const cur = get();
      if (cur.loadedAt > 0 && Date.now() - cur.loadedAt < PROVIDERS_FRESH_MS) return;
    }
    const seq = ++providersSeq;
    const job = (async () => {
      try {
        const providers = await loadProviders();
        if (seq === providersSeq) {
          set({ providers, loadedAt: Date.now() });
        }
      } catch {
        /* keep previous providers on transient error */
      } finally {
        if (seq === providersSeq) providersInflight = null;
      }
    })();
    providersInflight = job;
    return job;
  },
  select: (preferred) => {
    set({ preferred });
    try {
      localStorage.setItem(PROVIDER_KEY, preferred);
    } catch {
      return;
    }
  },
  setEffort: (providerId, effort) => {
    const pid = providerId.trim();
    if (!pid) return;
    const clean = effort.trim().toLowerCase();
    if (clean && !EFFORT_TOKEN_RE.test(clean)) return;
    const next = { ...get().effortByProvider };
    if (clean) next[pid] = clean;
    else delete next[pid];
    persistEfforts(next);
    set({ effortByProvider: next });
  },
}));

export function useSelectedProvider(id?: string) {
  const providers = useChatProviders((s) => s.providers);
  const preferred = useChatProviders((s) => s.preferred);
  const chatProviders = filterChatProviders(providers);
  return resolveProviderOption(chatProviders, id || preferred);
}
