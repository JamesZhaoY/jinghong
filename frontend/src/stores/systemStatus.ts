import { create } from "zustand";
import { get } from "@/lib/api";
import { readDockerHealth } from "@/lib/health";

export type ResourceHealthStatus = "healthy" | "warning" | "degraded" | "unknown";

export interface SystemStatusSnapshot {
  appOk: boolean;
  gatewayOk: boolean;
  browserOk: boolean;
  version: string;
  updateAvailable: boolean;
  resourceStatus: ResourceHealthStatus;
  resourceLeaks: number;
  resourceUnavailableProbes: string[];
  raw: Record<string, unknown> | null;
  fetchedAt: number;
}

export type ResourceRailBadge =
  | { state: "healthy"; count: 0 }
  | { state: "leaks"; count: number }
  | { state: "error"; count: number };

export function getResourceRailBadgeState(
  snap: Pick<SystemStatusSnapshot, "resourceStatus" | "resourceLeaks" | "resourceUnavailableProbes">,
): ResourceRailBadge {
  if (snap.resourceUnavailableProbes.length > 0 || snap.resourceStatus === "degraded") {
    return { state: "error", count: Math.max(0, snap.resourceLeaks) };
  }
  if (snap.resourceLeaks > 0) {
    return { state: "leaks", count: snap.resourceLeaks };
  }
  return { state: "healthy", count: 0 };
}

interface SystemStatusStore {
  status: SystemStatusSnapshot;
  pendingProposals: number;
  pendingProposalsFetchedAt: number;
  refreshStatus: () => Promise<void>;
  refreshProposals: () => Promise<void>;
  setPendingProposals: (count: number) => void;
}

const initialStatus: SystemStatusSnapshot = {
  appOk: false,
  gatewayOk: false,
  browserOk: false,
  version: "",
  updateAvailable: false,
  resourceStatus: "unknown",
  resourceLeaks: 0,
  resourceUnavailableProbes: [],
  raw: null,
  fetchedAt: 0,
};

let statusInflight: Promise<void> | null = null;
let proposalsInflight: Promise<void> | null = null;

export const useSystemStatusStore = create<SystemStatusStore>((set) => ({
  status: initialStatus,
  pendingProposals: 0,
  pendingProposalsFetchedAt: 0,
  refreshStatus: async () => {
    if (statusInflight) return statusInflight;
    statusInflight = get<Record<string, unknown>>("/api/system/status")
      .then((data) => {
        const docker = (data.docker ?? {}) as Record<string, unknown>;
        const runtimes = (data.runtimes ?? {}) as Record<string, unknown>;
        const app = (data.app ?? {}) as Record<string, unknown>;
        const resources = (data.resources ?? null) as Record<string, unknown> | null;
        const rawResStatus = String(resources?.status ?? "unknown");
        const resourceStatus: ResourceHealthStatus =
          rawResStatus === "healthy" || rawResStatus === "warning" || rawResStatus === "degraded"
            ? rawResStatus
            : "unknown";
        const resourceLeaks = Math.max(0, Number(resources?.total_leaks ?? 0) || 0);
        const resourceUnavailableProbes = Array.isArray(resources?.unavailable_probes)
          ? resources.unavailable_probes.map((x) => String(x)).filter(Boolean)
          : [];
        set({
          status: {
            appOk: true,
            gatewayOk: readDockerHealth(docker).gateway,
            browserOk: Boolean(
              runtimes.default_browser_engine === "chrome"
                ? runtimes.chrome_installed
                : runtimes.camoucat_installed
            ),
            version: String(app.current_version ?? ""),
            updateAvailable: Boolean(app.update_available),
            resourceStatus,
            resourceLeaks,
            resourceUnavailableProbes,
            raw: data,
            fetchedAt: Date.now(),
          },
        });
      })
      .catch(() => {
        set((s) => ({ status: { ...s.status, appOk: false } }));
      })
      .finally(() => {
        statusInflight = null;
      });
    return statusInflight;
  },
  refreshProposals: async () => {
    if (proposalsInflight) return proposalsInflight;
    proposalsInflight = get<{ pending?: number; count?: number }>("/api/proposals/count")
      .then((data) => {
        set({
          pendingProposals: Number(data.pending ?? data.count ?? 0),
          pendingProposalsFetchedAt: Date.now(),
        });
      })
      .catch(() => {
        /* 徽标静默不阻塞 */
      })
      .finally(() => {
        proposalsInflight = null;
      });
    return proposalsInflight;
  },
  setPendingProposals: (count) => {
    const clean = Math.max(0, Number(count) || 0);
    set({ pendingProposals: clean, pendingProposalsFetchedAt: Date.now() });
  },
}));

let statusSubscribers = 0;
let statusTimer: number | undefined;
let fastModeCount = 0;
let listenersBound = false;

function scheduleStatusTimer() {
  if (statusTimer !== undefined) {
    window.clearInterval(statusTimer);
    statusTimer = undefined;
  }
  if (statusSubscribers <= 0) return;
  const intervalMs = fastModeCount > 0 ? 4000 : 25000;
  statusTimer = window.setInterval(() => {
    if (typeof document !== "undefined" && document.hidden) return;
    void useSystemStatusStore.getState().refreshStatus();
  }, intervalMs);
}

function bindGlobalListeners() {
  if (listenersBound || typeof window === "undefined") return;
  listenersBound = true;
  document.addEventListener("visibilitychange", () => {
    if (document.hidden) return;
    if (statusSubscribers > 0) void useSystemStatusStore.getState().refreshStatus();
    void useSystemStatusStore.getState().refreshProposals();
  });
  window.addEventListener("jh:proposals-changed", (ev: Event) => {
    const detail = (ev as CustomEvent<{ count?: number }> | undefined)?.detail;
    if (typeof detail?.count === "number") return;
    void useSystemStatusStore.getState().refreshProposals();
  });
}

export function retainSystemStatusPolling(options?: { fast?: boolean }): () => void {
  const fast = Boolean(options?.fast);
  statusSubscribers += 1;
  if (fast) fastModeCount += 1;
  bindGlobalListeners();
  const snap = useSystemStatusStore.getState().status;
  if (Date.now() - snap.fetchedAt > (fast ? 2500 : 12000)) {
    void useSystemStatusStore.getState().refreshStatus();
  }
  scheduleStatusTimer();
  return () => {
    statusSubscribers = Math.max(0, statusSubscribers - 1);
    if (fast) fastModeCount = Math.max(0, fastModeCount - 1);
    scheduleStatusTimer();
  };
}
