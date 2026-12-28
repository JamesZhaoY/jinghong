import { tr } from "@/i18n";
import { get, listOf } from "@/lib/api";
import { readDockerHealth } from "@/lib/health";
import { useSystemStatusStore } from "@/stores/systemStatus";
import type { OverviewCounts, Prompt } from "@/lib/types";

export interface RuntimeLights {
  app: { ok: boolean; label: string };
  sandbox: { ok: boolean; label: string };
  gateway: { ok: boolean; label: string };
  camoucat: { ok: boolean; label: string };
  chrome: { ok: boolean; label: string };
  browserOk: boolean;
  defaultBrowserEngine: "chrome" | "firefox";
}

interface SystemStatus {
  docker?: {
    online?: boolean;
    sandbox_reachable?: boolean;
    // 后端实际返回 sandbox 为对象、gateway 为 "ok"/"error" 字符串，
    // 但不同版本也出现过布尔与嵌套 online 字段，这里统一按宽松类型收。
    sandbox?: { online?: boolean; status?: string; detail?: string } | string | boolean;
    gateway?: { online?: boolean; status?: string } | string | boolean;
  };
  runtimes?: {
    camoucat_installed?: boolean;
    camoucat_update_available?: boolean;
    chrome_installed?: boolean;
    chrome_version?: string;
    chrome_update_available?: boolean;
    default_browser_engine?: string;
    rea_installed?: boolean;
    rea_update_available?: boolean;
    ready_count?: number;
    total_count?: number;
    updates_count?: number;
  };
  app?: { current_version?: string; runtime_mode?: string; update_available?: boolean };
  providers_count?: number;
  proxies_count?: number;
  maildesk_cached_accounts?: number;
}

export async function loadOverview(): Promise<OverviewCounts> {
  return get<OverviewCounts>("/api/overview");
}


export async function loadPending(limit = 5): Promise<Prompt[]> {
  const data = await get<unknown>("/api/proposals?status=pending");
  return listOf<Prompt>(data, ["proposals", "items"]).slice(0, limit);
}

export async function loadSystemStatus(force = false): Promise<{
  status: SystemStatus;
  lights: RuntimeLights;
}> {
  const store = useSystemStatusStore.getState();
  const cached = store.status;
  let status: SystemStatus | null = null;
  if (!force && cached.appOk && cached.raw && Date.now() - cached.fetchedAt < 5000) {
    status = cached.raw as SystemStatus;
  } else {
    await store.refreshStatus();
    const latest = useSystemStatusStore.getState().status;
    if (latest.appOk && latest.raw) {
      status = latest.raw as SystemStatus;
    }
  }
  if (!status) {
    status = await get<SystemStatus>("/api/system/status");
  }
  const health = readDockerHealth(status.docker);
  const gatewayOk = health.gateway;
  const sandboxOk = health.sandbox;
  const sandboxDetail =
    typeof status.docker?.sandbox === "object" && status.docker.sandbox
      ? status.docker.sandbox.detail || status.docker.sandbox.status
      : "";
  const sandboxLabel = () => sandboxDetail && sandboxDetail.toLowerCase() !== "ok"
    ? sandboxDetail
    : sandboxOk ? tr("运行正常") : tr("未连接");
  const cfInstalled = Boolean(status.runtimes?.camoucat_installed);
  const chromeInstalled = Boolean(status.runtimes?.chrome_installed);
  const defaultBrowserEngine = status.runtimes?.default_browser_engine === "chrome" ? "chrome" : "firefox";
  const browserOk = defaultBrowserEngine === "chrome" ? chromeInstalled : cfInstalled;
  return {
    status,
    lights: {
      app: { ok: true, get label() { return tr("工作台在线"); } },
      sandbox: { ok: sandboxOk, get label() { return sandboxLabel(); } },
      gateway: { ok: gatewayOk, get label() { return gatewayOk ? tr("心跳正常") : tr("未连接"); } },
      camoucat: {
        ok: cfInstalled,
        get label() {
          if (!cfInstalled) return tr("未安装");
          return status.runtimes?.camoucat_update_available ? tr("有可用更新") : tr("已就绪");
        },
      },
      chrome: {
        ok: chromeInstalled,
        get label() {
          if (!chromeInstalled) return tr("未安装");
          return status.runtimes?.chrome_update_available ? tr("有可用更新") : tr("已就绪");
        },
      },
      browserOk,
      defaultBrowserEngine,
    },
  };
}

