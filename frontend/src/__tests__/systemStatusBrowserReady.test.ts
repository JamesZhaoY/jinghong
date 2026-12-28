import { afterEach, describe, expect, it, vi } from "vitest";
import * as api from "@/lib/api";
import { loadSystemStatus } from "@/home/homeApi";
import { evaluateDefaultEngineSwitch, needsRuntimeAutoCheck } from "@/settings/RuntimesTab";
import { useSystemStatusStore } from "@/stores/systemStatus";

afterEach(() => {
  vi.restoreAllMocks();
});

describe("systemStatus & homeApi browser readiness and runtime auto-check", () => {
  it("reports browserOk=false when default engine is firefox and only chrome is installed", async () => {
    vi.spyOn(api, "get").mockResolvedValueOnce({
      docker: { gateway: "ok", sandbox: { online: true } },
      app: { current_version: "1.8.15", update_available: false },
      runtimes: {
        default_browser_engine: "firefox",
        camoucat_installed: false,
        chrome_installed: true,
        rea_installed: true,
        ready_count: 2,
        total_count: 3,
      },
    });
    await useSystemStatusStore.getState().refreshStatus();
    expect(useSystemStatusStore.getState().status.browserOk).toBe(false);

    const homeRes = await loadSystemStatus(false);
    expect(homeRes.lights.defaultBrowserEngine).toBe("firefox");
    expect(homeRes.lights.browserOk).toBe(false);
    expect(homeRes.lights.camoucat.ok).toBe(false);
    expect(homeRes.lights.chrome.ok).toBe(true);
  });

  it("reports browserOk=true when default engine is firefox and camoucat is installed", async () => {
    vi.spyOn(api, "get").mockResolvedValueOnce({
      docker: { gateway: "ok", sandbox: { online: true } },
      app: { current_version: "1.8.15", update_available: false },
      runtimes: {
        default_browser_engine: "firefox",
        camoucat_installed: true,
        chrome_installed: false,
      },
    });
    await useSystemStatusStore.getState().refreshStatus();
    expect(useSystemStatusStore.getState().status.browserOk).toBe(true);
  });

  it("reports browserOk strictly from chrome_installed when default engine is chrome", async () => {
    vi.spyOn(api, "get").mockResolvedValueOnce({
      docker: { gateway: "ok", sandbox: { online: true } },
      app: { current_version: "1.8.15", update_available: false },
      runtimes: {
        default_browser_engine: "chrome",
        camoucat_installed: true,
        chrome_installed: false,
      },
    });
    await useSystemStatusStore.getState().refreshStatus();
    expect(useSystemStatusStore.getState().status.browserOk).toBe(false);

    vi.spyOn(api, "get").mockResolvedValueOnce({
      docker: { gateway: "ok", sandbox: { online: true } },
      app: { current_version: "1.8.15", update_available: false },
      runtimes: {
        default_browser_engine: "chrome",
        camoucat_installed: false,
        chrome_installed: true,
        chrome_update_available: true,
      },
    });
    const homeRes = await loadSystemStatus(true);
    expect(useSystemStatusStore.getState().status.browserOk).toBe(true);
    expect(homeRes.lights.defaultBrowserEngine).toBe("chrome");
    expect(homeRes.lights.browserOk).toBe(true);
    expect(homeRes.lights.chrome.ok).toBe(true);
    expect(homeRes.lights.camoucat.ok).toBe(false);
  });

  it("triggers runtime auto-check when only Chrome has never been checked", () => {
    expect(
      needsRuntimeAutoCheck({
        a: { last_checked_at: 100 },
        c: { last_checked_at: 100 },
        ch: { last_checked_at: 0 },
        r: { last_checked_at: 100 },
      })
    ).toBe(true);
    expect(
      needsRuntimeAutoCheck({
        a: { last_checked_at: 100 },
        c: { last_checked_at: 100 },
        ch: { last_checked_at: 100 },
        r: { last_checked_at: 100 },
      })
    ).toBe(false);
  });

  it("guards default browser engine switch against uninstalled or first-time installing runtimes", () => {
    expect(
      evaluateDefaultEngineSwitch("firefox", "firefox", {
        cf: { installed: false, running: false },
        chromeRt: { installed: false, running: false },
      })
    ).toBe("noop");

    expect(
      evaluateDefaultEngineSwitch("chrome", "firefox", {
        cf: { installed: true, running: false },
        chromeRt: { installed: false, running: false },
      })
    ).toBe("need_install");

    expect(
      evaluateDefaultEngineSwitch("chrome", "firefox", {
        cf: { installed: true, running: false },
        chromeRt: { installed: false, running: true, mode: "install" },
      })
    ).toBe("installing");

    // During verifying phase of first-time install (installed=true, running=true, mode="install"), still wait
    expect(
      evaluateDefaultEngineSwitch("chrome", "firefox", {
        cf: { installed: true, running: false },
        chromeRt: { installed: true, running: true, mode: "install" },
      })
    ).toBe("installing");

    // Updating an already-installed Chrome or switching to an installed idle Chrome is allowed
    expect(
      evaluateDefaultEngineSwitch("chrome", "firefox", {
        cf: { installed: true, running: false },
        chromeRt: { installed: true, running: true, mode: "update" },
      })
    ).toBe("switch");

    expect(
      evaluateDefaultEngineSwitch("chrome", "firefox", {
        cf: { installed: true, running: false },
        chromeRt: { installed: true, running: false },
      })
    ).toBe("switch");

    expect(
      evaluateDefaultEngineSwitch("firefox", "chrome", {
        cf: { installed: false, running: false },
        chromeRt: { installed: true, running: false },
      })
    ).toBe("need_install");

    expect(
      evaluateDefaultEngineSwitch("chrome", "firefox", {
        cf: { installed: true, running: false },
        chromeRt: null,
      })
    ).toBe("unavailable");
  });
});
