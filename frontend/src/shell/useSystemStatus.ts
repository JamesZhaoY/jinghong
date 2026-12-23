import { useEffect, useState } from "react";
import { get } from "@/lib/api";
import { retainSystemStatusPolling, useSystemStatusStore, type SystemStatusSnapshot } from "@/stores/systemStatus";

export type SystemStatus = Pick<
  SystemStatusSnapshot,
  "appOk" | "gatewayOk" | "browserOk" | "version" | "updateAvailable"
>;

export function useSystemStatus(pollMs = 20000) {
  const status = useSystemStatusStore((s) => s.status);
  const fast = pollMs <= 6000;

  useEffect(() => retainSystemStatusPolling({ fast }), [fast]);

  return status;
}

export function usePendingProposals(pollMs = 60000) {
  const count = useSystemStatusStore((s) => s.pendingProposals);

  useEffect(() => {
    void useSystemStatusStore.getState().refreshProposals();
    const id = window.setInterval(() => {
      if (typeof document !== "undefined" && document.hidden) return;
      void useSystemStatusStore.getState().refreshProposals();
    }, Math.max(30000, pollMs));
    return () => window.clearInterval(id);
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
