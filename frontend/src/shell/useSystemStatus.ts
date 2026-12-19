import { useEffect, useState } from "react";
import { get } from "@/lib/api";
import { readDockerHealth } from "@/lib/health";

export interface SystemStatus {
  appOk: boolean;
  gatewayOk: boolean;
  browserOk: boolean;
  version: string;
  updateAvailable: boolean;
}

const initial: SystemStatus = {
  appOk: false,
  gatewayOk: false,
  browserOk: false,
  version: "",
  updateAvailable: false,
};

export function useSystemStatus(pollMs = 20000) {
  const [status, setStatus] = useState<SystemStatus>(initial);

  useEffect(() => {
    let alive = true;
    const tick = async () => {
      try {
        const data = await get<Record<string, unknown>>("/api/system/status");
        if (!alive) return;
        const docker = (data.docker ?? {}) as Record<string, unknown>;
        const runtimes = (data.runtimes ?? {}) as Record<string, unknown>;
        const app = (data.app ?? {}) as Record<string, unknown>;
        setStatus({
          appOk: true,
          gatewayOk: readDockerHealth(docker).gateway,
          browserOk: Boolean(runtimes.camoucat_installed),
          version: String(app.current_version ?? ""),
          updateAvailable: Boolean(app.update_available),
        });
      } catch {
        if (!alive) return;
        setStatus((s) => ({ ...s, appOk: false }));
      }
    };
    tick();
    const id = window.setInterval(tick, pollMs);
    return () => {
      alive = false;
      window.clearInterval(id);
    };
  }, [pollMs]);

  return status;
}

export function usePendingProposals(pollMs = 30000) {
  const [count, setCount] = useState(0);
  useEffect(() => {
    let alive = true;
    const tick = async () => {
      try {
        const data = await get<{ pending?: number; count?: number }>("/api/proposals/count");
        if (!alive) return;
        setCount(Number(data.pending ?? data.count ?? 0));
      } catch {
        /* 静默：徽标不阻塞 */
      }
    };
    tick();
    const id = window.setInterval(tick, pollMs);
    const refresh = () => { void tick(); };
    window.addEventListener("jh:proposals-changed", refresh);
    return () => {
      alive = false;
      window.clearInterval(id);
      window.removeEventListener("jh:proposals-changed", refresh);
    };
  }, [pollMs]);
  return count;
}

export function useSessionUser() {
  const [user, setUser] = useState("");
  useEffect(() => {
    let alive = true;
    get<{ username?: string; auth_disabled?: boolean }>("/api/auth/session")
      .then((d) => {
        if (alive) setUser(String(d.username ?? ""));
      })
      .catch(() => {});
    return () => {
      alive = false;
    };
  }, []);
  return user;
}

export function useAppVersion() {
  const injected = (window as unknown as { __JINGHONG_VERSION__?: string }).__JINGHONG_VERSION__ ?? "";
  return injected && injected !== "__APP_VERSION__" ? injected : "";
}
