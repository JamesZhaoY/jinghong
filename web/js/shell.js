import { $, api, chatPanes, esc, fmtDuration, maxExtraPanes, paneFrame, state, toast } from "./core.js";
import { refreshAuthSessions, refreshMailAccounts, refreshProviders, refreshProxies, refreshReaStatus, renderAppVersionCard, syncSecurityPosture, updateRuntimeFootIndicator } from "./settings.js";
import { renderAgentEvent, resetToEmptyWorkspace, updateActiveRunHeaderMeta } from "./chat.js";
import { closeFolderContextMenu, closeRunContextMenu, openNewFolderInput, refreshRecentRuns, renderRecentRunsList } from "./sessions.js";
import { browseSpaceDir } from "./workspace.js";

const SIDEBAR_COLLAPSED_KEY = "jh.sidebarCollapsed";
const SIDEBAR_WIDTH_KEY = "jh.sidebarWidth";
function updateDocumentTitle() {
  const v = state.currentView;
  if (v === "space") {
    document.title = "工作空间 · jinghong";
  } else if (v === "mail") {
    document.title = "邮箱管理 · jinghong";
  } else if (v === "settings") {
    document.title = "系统设置 · jinghong";
  } else if (state.currentRunId) {
    const t = ($("activeRunTitle")?.textContent || "").trim();
    document.title = t && t !== "新任务" ? `${t} · jinghong` : "jinghong";
  } else {
    document.title = "jinghong";
  }
}
function syncSidebarVisibility() {
  if (window.matchMedia("(max-width: 820px)").matches) {
    const open = document.body.classList.contains("mobile-sidebar-open");
    $("sessionSidebar").classList.toggle("hidden", !open);
    $("sidebarSplitter").classList.add("hidden");
    syncMobileNav();
    return;
  }
  if (state.currentView !== "workspace") {
    $("sessionSidebar").classList.add("hidden");
    $("sidebarSplitter").classList.add("hidden");
    $("btnToggleSidebar").classList.add("hidden");
    syncMobileNav();
    return;
  }
  $("btnToggleSidebar").classList.remove("hidden");
  $("btnToggleSidebar").classList.toggle("is-collapsed", state.sidebarCollapsed);
  $("btnToggleSidebar").title = state.sidebarCollapsed ? "展开会话菜单栏 (⌘B)" : "隐藏会话菜单栏 (⌘B)";
  const show = !state.sidebarCollapsed;
  $("sessionSidebar").classList.toggle("hidden", !show);
  $("sidebarSplitter").classList.toggle("hidden", !show);
  syncMobileNav();
}
function syncSidebarGroups() {
  const view = state.currentView;
  const workspaceGroup = $("sideWorkspace");
  if (workspaceGroup) workspaceGroup.hidden = view !== "workspace";
  const listHead = $("btnShowActiveRuns")?.closest(".side-tabs");
  if (listHead) listHead.hidden = view !== "workspace";
  const runList = $("recentRunsList");
  if (runList) runList.hidden = view !== "workspace";
  $("sideActiveCount").textContent = String(state.runCounts?.active || 0);
  $("sideArchivedCount").textContent = String(state.runCounts?.archived || 0);
  $("btnShowActiveRuns").setAttribute("aria-selected", String(!state.showingArchivedRuns));
  $("btnShowArchivedRuns").setAttribute("aria-selected", String(state.showingArchivedRuns));
}
function syncSidebarStrip() {
  const runs = state.runsList || [];
  const running = runs.filter((r) => r.status === "running").length;
  const pending = runs.filter((r) => r.status === "waiting_for_human" || r.status === "error").length;
  const setText = (id, value) => {
    const el = $(id);
    if (el) el.textContent = String(value);
  };
  setText("ctxRunCount", runs.length);
  setText("ctxRunningCount", running);
  setText("ctxPendingCount", pending);
}
function setSidebarCollapsed(collapsed) {
  state.sidebarCollapsed = Boolean(collapsed);
  try {
    localStorage.setItem(SIDEBAR_COLLAPSED_KEY, state.sidebarCollapsed ? "1" : "0");
  } catch (_) {}
  syncSidebarVisibility();
}
function applySidebarWidth(px) {
  const clamped = Math.max(200, Math.min(440, Math.round(px)));
  document.documentElement.style.setProperty("--side-w", `${clamped}px`);
  return clamped;
}
function chatWindowUrl(runId) {
  const url = new URL(location.href);
  url.searchParams.delete("pane");
  if (runId) url.searchParams.set("run", runId);
  else url.searchParams.delete("run");
  return url;
}
function openChatWindow(runId = "") {
  const child = window.open(chatWindowUrl(runId).href, "_blank", "popup,width=1100,height=800");
  if (!child) {
    toast("浏览器已拦截新窗口，请允许本站弹出窗口后重试。", true);
    return;
  }
  child.opener = null;
  child.focus();
}
function syncChatWindowUrl() {
  if (paneFrame) {
    paneFrame.dataset.runId = state.currentRunId;
    paneFrame.syncLayout();
    updatePaneSelector();
    return;
  }
  const url = chatWindowUrl(state.currentRunId);
  for (const frame of chatPanes) url.searchParams.append("pane", frame.dataset.runId);
  if (url.href !== location.href) history.replaceState(history.state, "", url);
}
function updatePaneSelector() {
  const select = $("paneRunSelect");
  const options = state.runsList.map(run => new Option(run.title || run.id, run.id));
  if (state.currentRunId && !options.some(option => option.value === state.currentRunId)) {
    options.unshift(new Option($("activeRunTitle").textContent || state.currentRunId, state.currentRunId));
  }
  select.replaceChildren(new Option("＋ 新对话", ""), ...options);
  select.value = state.currentRunId;
}
function syncPaneLayout() {
  const workspace = $("view-workspace");
  workspace.classList.toggle("split-chat", chatPanes.size > 0);
  workspace.classList.toggle("three-chats", chatPanes.size === 2);
  const splitter = $("paneSplit");
  if (splitter) splitter.classList.toggle("hidden", chatPanes.size === 0);
  syncChatWindowUrl();
}
function addChatPane(runId = "", focus = true) {
  if (paneFrame) return paneFrame.addPane(runId);
  if (chatPanes.size >= maxExtraPanes) {
    toast("本页最多同时显示 6 个会话，请关闭一个分窗或选择独立打开。", true);
    return;
  }
  if (state.currentView !== "workspace") switchView("workspace");
  const frame = document.createElement("iframe");
  frame.className = "chat-pane";
  frame.title = "对话分窗";
  frame.dataset.runId = runId;
  frame.addPane = addChatPane;
  frame.syncLayout = syncPaneLayout;
  frame.refreshList = refreshRecentRuns;
  frame.closePane = () => {
    chatPanes.delete(frame);
    frame.remove();
    syncPaneLayout();
  };
  frame.src = chatWindowUrl(runId).href;
  if (focus) {
    frame.addEventListener("load", () => {
      frame.scrollIntoView({ block: "nearest" });
      frame.contentDocument?.getElementById("agentPromptInput")?.focus({ preventScroll: true });
    }, { once: true });
  }
  chatPanes.add(frame);
  $("view-workspace").append(frame);
  syncPaneLayout();
}
$("btnNewWindow").onclick = () => addChatPane();
$("btnDetachWindow").onclick = () => openChatWindow(state.currentRunId);
$("btnClosePane").onclick = () => {
  if ($("agentPromptInput").value.trim() && !confirm("分窗中有未发送的内容，确定关闭吗？")) return;
  paneFrame?.closePane();
};
$("paneRunSelect").onchange = event => {
  const id = event.target.value;
  if (id) window.loadRun(id);
  else resetToEmptyWorkspace();
};
$("ctxRunSplit").onclick = () => {
  addChatPane(state.contextMenuRunId);
  closeRunContextMenu();
};
$("ctxRunDetach").onclick = () => {
  openChatWindow(state.contextMenuRunId);
  closeRunContextMenu();
};
function switchView(viewName) {
  if (paneFrame && viewName !== "workspace") return;
  state.currentView = viewName;
  if (window.matchMedia("(max-width: 820px)").matches) closeMobileSidebar();
  document.body.dataset.view = viewName;
  syncSidebarVisibility();
  syncSidebarGroups();
  updateDocumentTitle();
  closeRunContextMenu();
  closeFolderContextMenu();
  document.querySelectorAll(".sb-item[data-view]").forEach((b) => {
    b.classList.toggle("active", b.dataset.view === viewName);
  });
  document.querySelectorAll(".view-pane").forEach((p) => {
    p.classList.toggle("active", p.id === `view-${viewName}`);
  });
  if (viewName === "space") {
    browseSpaceDir(state.currentSpaceDir);
  } else if (viewName === "mail") {
    refreshMailAccounts();
  } else if (viewName === "settings") {
    switchSettingsTab(state.activeSettingsTab || "providers");
  }
}
document.querySelectorAll(".sb-item[data-view]").forEach((btn) => {
  btn.addEventListener("click", () => switchView(btn.dataset.view));
});

// --- Mobile: sidebar as an off-canvas drawer + bottom nav wiring ---
const mobileMq = window.matchMedia("(max-width: 820px)");
function isMobileLayout() {
  return mobileMq.matches;
}
function openMobileSidebar() {
  document.body.classList.add("mobile-sidebar-open");
  $("mobileScrim").classList.add("show");
  $("sessionSidebar").classList.remove("hidden");
  $("sidebarSplitter").classList.add("hidden");
}
function closeMobileSidebar() {
  document.body.classList.remove("mobile-sidebar-open");
  $("mobileScrim").classList.remove("show");
  if (isMobileLayout()) {
    $("sessionSidebar").classList.add("hidden");
    $("sidebarSplitter").classList.add("hidden");
  }
}
$("mnavSessions")?.addEventListener("click", () => {
  if (!isMobileLayout()) {
    setSidebarCollapsed(!state.sidebarCollapsed);
    return;
  }
  if (document.body.classList.contains("mobile-sidebar-open")) closeMobileSidebar();
  else {
    if (state.currentView !== "workspace") switchView("workspace");
    openMobileSidebar();
  }
});
$("mobileScrim")?.addEventListener("click", closeMobileSidebar);

// On a phone, picking a conversation closes the drawer.
$("recentRunsList")?.addEventListener("click", (e) => {
  if (isMobileLayout() && e.target.closest(".run-item, [data-run-id]")) closeMobileSidebar();
});

// Swipe-left anywhere on the drawer closes it.
(() => {
  let startX = 0;
  let tracking = false;
  $("sessionSidebar")?.addEventListener("touchstart", (e) => {
    tracking = isMobileLayout() && e.touches.length === 1;
    startX = tracking ? e.touches[0].clientX : 0;
  }, { passive: true });
  $("sessionSidebar")?.addEventListener("touchend", (e) => {
    if (!tracking) return;
    tracking = false;
    const dx = (e.changedTouches[0]?.clientX || 0) - startX;
    if (dx < -55) closeMobileSidebar();
  }, { passive: true });
})();
mobileMq.addEventListener("change", () => {
  if (!isMobileLayout()) {
    closeMobileSidebar();
    syncSidebarVisibility();
  } else {
    $("sessionSidebar").classList.add("hidden");
    $("sidebarSplitter").classList.add("hidden");
  }
  syncMobileNav();
});
function syncMobileNav() {
  document.querySelectorAll("#mobileNav [data-view]").forEach((b) => {
    b.classList.toggle("active", b.dataset.view === state.currentView);
  });
}
function switchSettingsTab(target) {
  const valid = ["providers", "proxies", "rea", "security"].includes(target) ? target : "providers";
  state.activeSettingsTab = valid;
  document.querySelectorAll("#setSegBar [data-set]").forEach((b) => {
    b.classList.toggle("on", b.dataset.set === valid);
  });

  $("setPaneProviders").classList.toggle("hidden", valid !== "providers");
  $("setPaneProxies").classList.toggle("hidden", valid !== "proxies");
  $("setPaneRea").classList.toggle("hidden", valid !== "rea");
  $("setPaneSecurity").classList.toggle("hidden", valid !== "security");

  $("setActionsProviders").classList.toggle("hidden", valid !== "providers");
  $("setActionsProxies").classList.toggle("hidden", valid !== "proxies");
  $("setActionsSecurity").classList.toggle("hidden", valid !== "security");
  if (valid === "security") {
    refreshAuthSessions();
    syncSecurityPosture();
  }
  $("setActionsRea").classList.toggle("hidden", valid !== "rea");

  if (valid === "providers") refreshProviders();
  if (valid === "proxies") refreshProxies();
  if (valid === "rea") refreshReaStatus();
}
document.querySelectorAll("#setSegBar [data-set]").forEach((btn) => {
  btn.addEventListener("click", () => switchSettingsTab(btn.dataset.set));
});
document.querySelectorAll("[data-brand-ver]").forEach((badge) => {
  badge.addEventListener("click", () => {
    switchView("settings");
    switchSettingsTab("rea");
  });
});
$("dockerStatusRow").addEventListener("click", () => switchView("space"));
$("rtFootStatus").addEventListener("click", () => {
  switchView("settings");
  switchSettingsTab("rea");
});
$("proxyStatusRow").addEventListener("click", () => {
  switchView("settings");
  switchSettingsTab("proxies");
});
function activeRunBaseSessionId() {
  return state.currentRunId || "default";
}
function getRunningBrowsersForActiveRun() {
  const base = activeRunBaseSessionId();
  const sessions = state.browserSessions || {};
  const list = [];
  Object.entries(sessions).forEach(([key, info]) => {
    if (!info || !info.running) return;
    if (key === base || key.startsWith(`${base}__`)) {
      const label = key === base ? "default" : key.slice(base.length + 2);
      list.push({ key, label, info });
    }
  });
  list.sort((a, b) => {
    if (a.key === base) return -1;
    if (b.key === base) return 1;
    return a.label.localeCompare(b.label);
  });
  return list;
}
function activeBrowserSessionId() {
  const base = activeRunBaseSessionId();
  const running = getRunningBrowsersForActiveRun();
  if (running.length > 0) {
    const matched = running.find((item) => item.key === state.selectedBrowserKey);
    return matched ? matched.key : running[0].key;
  }
  return base;
}
function renderStageInstanceBar(runningList, selectedKey) {
  const bar = $("stageInstanceBar");
  if (!bar) return;
  if (!state.liveStageOpen || runningList.length <= 1) {
    bar.classList.add("hidden");
    return;
  }
  bar.innerHTML = runningList
    .map(
      (item) =>
        `<button type="button" class="stage-inst-btn ${item.key === selectedKey ? "on" : ""}" data-browser-key="${esc(item.key)}" title="${esc(item.info.display || "")} · ${esc(item.info.current_url || "空闲")}">` +
        `<i class="dot ok"></i><span>${esc(item.label)}</span></button>`
    )
    .join("");
  bar.classList.remove("hidden");
}
$("stageInstanceBar").addEventListener("click", (e) => {
  const btn = e.target.closest("[data-browser-key]");
  if (!btn) return;
  const key = btn.dataset.browserKey || "";
  if (!key) return;
  state.selectedBrowserKey = key;
  syncActiveSessionBrowserState();
});
function connectNoVnc(sid = activeBrowserSessionId()) {
  const qs = sid ? `?session_id=${encodeURIComponent(sid)}` : "";
  $("novncFrame").src = `/novnc/viewer.html${qs}`;
  state.vncConnected = true;
  state.vncSessionId = sid;
}
function disconnectNoVnc() {
  $("novncFrame").src = "about:blank";
  state.vncConnected = false;
  state.vncSessionId = "";
}
function syncStagePowerState() {
  const runningList = getRunningBrowsersForActiveRun();
  const sid = activeBrowserSessionId();
  const isReady = Boolean(state.sandboxOnline && state.browserRunning);
  $("stagePowerGate").classList.toggle("hidden", isReady);
  $("liveStageDot").className = `dot ${state.hitlWaiting ? "warn" : isReady ? "ok" : ""}`;
  renderStageInstanceBar(runningList, sid);

  if (state.liveStageOpen) {
    if (isReady) {
      if (!state.vncConnected || state.vncSessionId !== sid) {
        connectNoVnc(sid);
      }
    } else if (state.vncConnected) {
      disconnectNoVnc();
    }
  } else if (state.vncConnected) {
    disconnectNoVnc();
  }
}
function syncActiveSessionBrowserState() {
  const runningList = getRunningBrowsersForActiveRun();
  if (runningList.length > 0) {
    if (!runningList.some((item) => item.key === state.selectedBrowserKey)) {
      state.selectedBrowserKey = runningList[0].key;
    }
    state.browserRunning = Boolean(state.sandboxOnline);
  } else {
    state.selectedBrowserKey = "";
    state.browserRunning = false;
  }
  syncStagePowerState();
}
function setLiveStageOpen(open) {
  state.liveStageOpen = Boolean(open);
  $("workspaceLayout").classList.remove("stage-open");
  $("liveStageOuter").classList.toggle("hidden", !state.liveStageOpen);
  $("inspectorScreen").hidden = !state.liveStageOpen;
  $("inspectorTools").hidden = state.liveStageOpen;
  $("btnInspectorTools").classList.toggle("active", !state.liveStageOpen);
  $("btnInspectorScreen").classList.toggle("active", state.liveStageOpen);
  $("btnInspectorTools").setAttribute("aria-selected", String(!state.liveStageOpen));
  $("btnInspectorScreen").setAttribute("aria-selected", String(state.liveStageOpen));
  $("stageSplitter").classList.add("hidden");
  $("liveStageBtnLabel").textContent = "实时画面";
  syncStagePowerState();
}
$("btnToggleLiveStage").addEventListener("click", () => setLiveStageOpen(!state.liveStageOpen));
$("btnInspectorTools").addEventListener("click", () => setLiveStageOpen(false));
$("btnInspectorScreen").addEventListener("click", () => setLiveStageOpen(true));
$("btnOpenStageFromHitl").addEventListener("click", () => setLiveStageOpen(true));
$("btnPowerOnBrowser").addEventListener("click", async () => {
  const btn = $("btnPowerOnBrowser");
  if (btn.classList.contains("booting")) return;
  btn.classList.add("booting");
  try {
    if (!state.sandboxOnline) {
      toast("正在唤醒沙盒容器…");
      const up = await api("/api/system/docker/up", { method: "POST" });
      if (up.exit_code !== 0) throw new Error(up.stderr || "沙盒容器启动失败");
      state.sandboxOnline = true;
    }
    const sid = activeBrowserSessionId();
    const r = await api("/api/browser/start", {
      method: "POST",
      body: { session_id: sid, use_slot_id: 0, use_proxy: true, block_heavy_media: $("chkBlockMedia").checked },
    });
    state.browserSessions[sid] = r;
    state.browserRunning = true;
    setLiveStageOpen(true);
    syncActiveSessionBrowserState();
    toast(`实时浏览器已开机 (${r.display || ":99"} · ${r.capture_id})`);
    refreshSystemStatus();
  } catch (e) {
    toast(e.message, true);
  } finally {
    btn.classList.remove("booting");
  }
});

// Draggable Split Handle
(() => {
  const splitter = $("stageSplitter");
  const layout = $("workspaceLayout");
  if (!splitter || !layout) return;

  splitter.addEventListener("mousedown", (e) => {
    e.preventDefault();
    layout.classList.add("is-resizing");

    const onMove = (ev) => {
      const rect = layout.getBoundingClientRect();
      const rawW = ev.clientX - rect.left;
      const maxW = Math.max(380, Math.min(760, Math.floor(rect.width - 360)));
      const clamped = Math.max(340, Math.min(maxW, rawW));
      layout.style.setProperty("--thread-width", `${clamped}px`);
    };

    const onUp = () => {
      layout.classList.remove("is-resizing");
      window.removeEventListener("mousemove", onMove);
      window.removeEventListener("mouseup", onUp);
    };

    window.addEventListener("mousemove", onMove);
    window.addEventListener("mouseup", onUp);
  });

  splitter.addEventListener("dblclick", () => {
    layout.style.setProperty("--thread-width", "470px");
  });
})();
function applyBrowserSnapshotToStage(b) {
  const sid = (b && b.session_id) ? String(b.session_id) : activeBrowserSessionId();
  const isRunning = Boolean(b && (b.running ?? b.url));
  state.browserSessions[sid] = { ...(state.browserSessions[sid] || {}), ...(b || {}), running: isRunning };
  syncActiveSessionBrowserState();
}

// --- Global System Status ---
async function refreshSystemStatus() {
  try {
    const st = await api("/api/system/status");
    const online = Boolean(st.docker?.online && st.docker?.sandbox_reachable);
    state.sandboxOnline = online;
    $("dockerDot").className = `rail-dot ${online ? "ok" : "warn"}`;
    $("dockerVal").textContent = online ? "运行中" : "未启动";

    const sessionsMap = st.docker?.sandbox?.browser_sessions;
    if (online) {
      if (sessionsMap && typeof sessionsMap === "object") {
        state.browserSessions = sessionsMap;
      } else if (st.docker?.sandbox?.browser) {
        state.browserSessions = { default: st.docker.sandbox.browser };
      } else {
        state.browserSessions = {};
      }
      syncActiveSessionBrowserState();
    } else {
      state.browserSessions = {};
      state.browserRunning = false;
      syncStagePowerState();
    }

    if (st.app) {
      state.runtimeData.app = st.app;
      renderAppVersionCard(st.app);
    }
    if (st.runtimes) {
      updateRuntimeFootIndicator(
        Number(st.runtimes.ready_count || 0),
        Number(st.runtimes.total_count || 2),
        Number(st.runtimes.updates_count || 0)
      );
    }

    const mailCnt = Number(st.maildesk_cached_accounts || 0);
    $("mailDot").className = `rail-dot ${mailCnt > 0 ? "ok" : ""}`;
    $("mailVal").textContent = `${mailCnt.toLocaleString()} 就绪`;
    $("statProxyCount").textContent = `${st.proxies_count || 0} 节点`;

    $("icPrimeUrlInput").value = st.settings?.icloud_prime_url || "http://127.0.0.1:8081";
    $("selProxyStrategy").value = st.settings?.proxy_rotation_strategy || "round_robin";
    $("chkDirectFallback").checked = Boolean(st.settings?.allow_direct_egress_fallback);
    $("chkBlockMedia").checked = Boolean(st.settings?.block_heavy_media_default);
  } catch (_) {
    state.sandboxOnline = false;
    state.browserRunning = false;
    syncStagePowerState();
    $("dockerDot").className = "rail-dot err";
    $("dockerVal").textContent = "离线";
  }
}
function applyRunMetaUpdate(data) {
  if (!data || !data.run_id) return;
  const rid = String(data.run_id);
  const nextTitle = typeof data.title === "string" ? data.title.trim() : "";
  if (!nextTitle) return;
  const existing = state.runsList.find((r) => r.id === rid);
  if (existing) {
    existing.title = nextTitle;
    if (state.renamingRunId !== rid) renderRecentRunsList();
  } else {
    refreshRecentRuns();
  }
  if (state.currentRunId === rid) {
    const inp = $("activeRunTitleInput");
    if (!inp || inp.classList.contains("hidden")) {
      updateActiveRunHeaderMeta({ title: nextTitle });
    }
  }
}
function receiveChatEvent(msg) {
  if (msg.event === "agent_event") renderAgentEvent(msg.data);
  else if (msg.event === "run_meta_updated") applyRunMetaUpdate(msg.data);
}

// --- WebSocket Live Events ---
// 服务端 /ws/events 只做 receive_text() 丢弃，不回应 ping/pong（见 host/app.py），
// 因此无法用应用层心跳探测，改为前端僵死检测：超过 60s 收不到任何消息即主动重连。
const WS_BASE_DELAY_MS = 1000;
const WS_MAX_DELAY_MS = 30000;
const WS_JITTER_RATIO = 0.2;
const WS_STALL_TIMEOUT_MS = 60000;
const WS_STALL_CHECK_MS = 5000;
const WS_BANNER_SLOW_AFTER = 3;
const WS_BANNER_FADE_MS = 300;

let eventSocket = null;
let eventRetryTimer = null;
let eventStallTimer = null;
let eventAttempts = 0;
let eventLastMessageAt = 0;
let eventAllowReconnect = true;
let eventLifecycleBound = false;
let connBannerHideTimer = null;

function eventRetryDelay(attempt) {
  const exp = Math.min(WS_MAX_DELAY_MS, WS_BASE_DELAY_MS * 2 ** Math.max(0, attempt - 1));
  const jitter = exp * WS_JITTER_RATIO * (Math.random() * 2 - 1);
  return Math.max(0, Math.round(exp + jitter));
}

function setConnBannerText(text) {
  const el = $("connBannerText");
  if (el) el.textContent = text;
}

function showConnBanner(attempt) {
  const el = $("connBanner");
  if (!el) return;
  clearTimeout(connBannerHideTimer);
  connBannerHideTimer = null;
  setConnBannerText(
    attempt >= WS_BANNER_SLOW_AFTER
      ? "实时连接中断，消息可能延迟，可刷新页面恢复"
      : `连接已断开，正在重连（第 ${attempt} 次）…`
  );
  el.classList.remove("hidden");
  void el.offsetWidth;
  el.classList.add("show");
}

function hideConnBanner() {
  const el = $("connBanner");
  if (!el || el.classList.contains("hidden")) return;
  clearTimeout(connBannerHideTimer);
  el.classList.remove("show");
  connBannerHideTimer = setTimeout(() => {
    connBannerHideTimer = null;
    el.classList.add("hidden");
    el.classList.remove("show");
  }, WS_BANNER_FADE_MS);
}

function clearEventRetryTimer() {
  if (eventRetryTimer !== null) {
    clearTimeout(eventRetryTimer);
    eventRetryTimer = null;
  }
}

function stopEventStallWatch() {
  if (eventStallTimer !== null) {
    clearInterval(eventStallTimer);
    eventStallTimer = null;
  }
}

function detachEventSocket() {
  clearEventRetryTimer();
  stopEventStallWatch();
  const ws = eventSocket;
  eventSocket = null;
  if (!ws) return;
  ws.onopen = null;
  ws.onmessage = null;
  ws.onclose = null;
  ws.onerror = null;
  try {
    ws.close(1000, "reconnect");
  } catch (_) {}
}

function scheduleEventReconnect() {
  clearEventRetryTimer();
  if (!eventAllowReconnect) return;
  eventAttempts += 1;
  const delay = eventRetryDelay(eventAttempts);
  eventRetryTimer = setTimeout(() => {
    eventRetryTimer = null;
    connectEventSocket();
  }, delay);
}

function reconnectEventSocketNow() {
  if (!eventAllowReconnect) return;
  if (eventSocket && eventSocket.readyState === WebSocket.OPEN) return;
  detachEventSocket();
  connectEventSocket();
}

function bindEventLifecycle() {
  if (eventLifecycleBound) return;
  eventLifecycleBound = true;
  document.addEventListener("visibilitychange", () => {
    if (document.visibilityState === "visible") reconnectEventSocketNow();
  });
  window.addEventListener("online", reconnectEventSocketNow);
}

function connectEventSocket() {
  if (!eventAllowReconnect) return;
  bindEventLifecycle();
  detachEventSocket();
  const proto = location.protocol === "https:" ? "wss:" : "ws:";
  const ws = new WebSocket(`${proto}//${location.host}/ws/events`);
  eventSocket = ws;
  ws.onopen = () => {
    if (ws !== eventSocket) return;
    eventAttempts = 0;
    eventLastMessageAt = Date.now();
    stopEventStallWatch();
    eventStallTimer = setInterval(() => {
      if (ws !== eventSocket) return;
      if (Date.now() - eventLastMessageAt < WS_STALL_TIMEOUT_MS) return;
      ws.onopen = null;
      ws.onmessage = null;
      ws.onerror = null;
      ws.onclose = null;
      try {
        ws.close(4000, "stalled");
      } catch (_) {}
      eventSocket = null;
      scheduleEventReconnect();
    }, WS_STALL_CHECK_MS);
    hideConnBanner();
  };
  ws.onmessage = (ev) => {
    if (ws !== eventSocket) return;
    eventLastMessageAt = Date.now();
    try {
      const msg = JSON.parse(ev.data);
      receiveChatEvent(msg);
      for (const frame of chatPanes) frame.receiveChatEvent?.(msg);
    } catch (_) {}
  };
  ws.onerror = () => {};
  ws.onclose = (ev) => {
    if (ws !== eventSocket) return;
    eventSocket = null;
    stopEventStallWatch();
    if (ev && ev.code === 4401) {
      eventAllowReconnect = false;
      clearEventRetryTimer();
      const nxt = location.pathname + location.search;
      location.replace("/login" + (nxt && nxt !== "/" ? "?next=" + encodeURIComponent(nxt) : ""));
      return;
    }
    scheduleEventReconnect();
    showConnBanner(eventAttempts);
  };
}

// --- Live Thread Subbar (Real Step Progress, Tool Counter & Elapsed Duration) ---
function updateThreadSubbar() {
  if (state.runRequest) return;
  const bar = $("threadSubbar");
  const s = state.runStats;
  if (!state.currentRunId || (s.steps === 0 && s.tools === 0 && !s.running)) {
    bar.classList.add("hidden");
    return;
  }
  bar.classList.remove("hidden");
  const totalBars = 5;
  const filled = Math.min(totalBars, Math.max(s.steps, s.tools > 0 ? 1 : 0));
  $("threadSteps").innerHTML =
    "<em>流程</em>" +
    Array.from({ length: totalBars }, (_, idx) => `<i${idx < filled ? ' class="done"' : ""}></i>`).join("");
  const endTs = s.running ? Date.now() / 1000 : s.endedAt || s.startedAt;
  const dur = s.startedAt ? fmtDuration(Math.max(0, endTs - s.startedAt)) : "";
  const parts = [`${s.tools} 次工具调用`];
  if (dur) parts.push(dur);
  const usageText = fmtUsageTotals(s.usage);
  if (usageText) parts.push(usageText);
  $("threadMetaCounter").textContent = parts.join(" · ");
}
function fmtTokens(n) {
  const v = Math.max(0, Math.round(Number(n) || 0));
  if (v >= 1_000_000) return `${(v / 1_000_000).toFixed(2)}M`;
  if (v >= 1000) return `${(v / 1000).toFixed(1)}k`;
  return String(v);
}
function fmtUsageTotals(usage) {
  if (!usage || !usage.calls) return "";
  const p = Number(usage.prompt_tokens || 0);
  const c = Number(usage.completion_tokens || 0);
  if (!p && !c) return `${usage.calls} 次调用 · 用量未上报`;
  return `↑${fmtTokens(p)} ↓${fmtTokens(c)}`;
}
function buildCmdItems() {
  const items = [];
  (state.runsList || []).slice(0, 8).forEach((r) => {
    items.push({
      g: "会话",
      name: r.title,
      k: r.id.slice(0, 8),
      run: () => window.loadRun(r.id),
    });
  });
  items.push(
    { g: "跳转", name: "工作台", k: "G", run: () => switchView("workspace") },
    { g: "跳转", name: "工作空间", k: "F", run: () => switchView("space") },
    { g: "跳转", name: "邮箱管理", k: "M", run: () => switchView("mail") },
    { g: "跳转", name: "系统设置", k: ",", run: () => switchView("settings") },
    { g: "操作", name: "新建任务", k: "", run: () => $("btnNewRun").click() },
    { g: "操作", name: "新建窗口", k: "", run: () => addChatPane() },
    { g: "操作", name: "独立打开当前会话", k: "", run: () => openChatWindow(state.currentRunId) },
    {
      g: "操作",
      name: "新建会话目录",
      k: "",
      run: () => {
        switchView("workspace");
        openNewFolderInput("");
      },
    },
    {
      g: "操作",
      name: state.sidebarCollapsed ? "展开会话菜单栏" : "隐藏会话菜单栏",
      k: "⌘B",
      run: () => {
        switchView("workspace");
        setSidebarCollapsed(!state.sidebarCollapsed);
      },
    },
    { g: "操作", name: state.liveStageOpen ? "收起实时画面" : "展开实时画面", k: "", run: () => setLiveStageOpen(!state.liveStageOpen) },
    { g: "操作", name: "切换深浅主题", k: "⌘J", run: () => $("btnThemeToggle").click() },
    {
      g: "操作",
      name: "版本与环境（jinghong / Camoufox / REA 更新）",
      k: "",
      run: () => {
        switchView("settings");
        switchSettingsTab("rea");
      },
    }
  );
  return items;
}
function renderCmd(q = "") {
  const query = q.trim().toLowerCase();
  const all = buildCmdItems();
  state.cmdFiltered = all.filter((i) => !query || `${i.g} ${i.name}`.toLowerCase().includes(query));
  state.cmdSel = 0;

  const groups = new Map();
  state.cmdFiltered.forEach((it) => {
    if (!groups.has(it.g)) groups.set(it.g, []);
    groups.get(it.g).push(it);
  });

  if (!state.cmdFiltered.length) {
    $("cmdList").innerHTML = `<div class="side-empty">没有匹配的命令或会话</div>`;
    return;
  }

  const chev = `<svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round"><path d="m9 18 6-6-6-6"/></svg>`;
  const html = [];
  groups.forEach((list, g) => {
    html.push(`<div class="cmd-group">${esc(g)}</div>`);
    list.forEach((it) => {
      const idx = state.cmdFiltered.indexOf(it);
      html.push(
        `<div class="cmd-item ${idx === state.cmdSel ? "on" : ""}" data-cmd-idx="${idx}">` +
          `${chev}<span>${esc(it.name)}</span>${it.k ? `<kbd>${esc(it.k)}</kbd>` : ""}` +
        `</div>`
      );
    });
  });
  $("cmdList").innerHTML = html.join("");
}
function paintCmd() {
  document.querySelectorAll("#cmdList .cmd-item").forEach((el) => {
    el.classList.toggle("on", Number(el.dataset.cmdIdx) === state.cmdSel);
  });
  const on = $("cmdList").querySelector(".cmd-item.on");
  if (on) on.scrollIntoView({ block: "nearest" });
}
function openCmd() {
  state.cmdOpen = true;
  $("cmdBack").classList.remove("hidden");
  $("cmdIn").value = "";
  renderCmd("");
  setTimeout(() => $("cmdIn").focus(), 16);
}
function closeCmd() {
  state.cmdOpen = false;
  $("cmdBack").classList.add("hidden");
}
function runCmd() {
  const it = state.cmdFiltered[state.cmdSel];
  closeCmd();
  if (it) it.run();
}
const THEME_KEY = "awb.theme";
function applyTheme(name, persist = true) {
  const theme = name === "light" ? "light" : "dark";
  document.documentElement.setAttribute("data-theme", theme);
  if (!persist) return;
  try {
    localStorage.setItem(THEME_KEY, theme);
  } catch (_) {}
}

export {
  SIDEBAR_COLLAPSED_KEY,
  SIDEBAR_WIDTH_KEY,
  updateDocumentTitle,
  syncSidebarVisibility,
  syncSidebarGroups,
  syncSidebarStrip,
  setSidebarCollapsed,
  applySidebarWidth,
  chatWindowUrl,
  openChatWindow,
  syncChatWindowUrl,
  updatePaneSelector,
  syncPaneLayout,
  addChatPane,
  switchView,
  mobileMq,
  isMobileLayout,
  openMobileSidebar,
  closeMobileSidebar,
  syncMobileNav,
  switchSettingsTab,
  activeRunBaseSessionId,
  getRunningBrowsersForActiveRun,
  activeBrowserSessionId,
  renderStageInstanceBar,
  connectNoVnc,
  disconnectNoVnc,
  syncStagePowerState,
  syncActiveSessionBrowserState,
  setLiveStageOpen,
  applyBrowserSnapshotToStage,
  refreshSystemStatus,
  applyRunMetaUpdate,
  receiveChatEvent,
  connectEventSocket,
  updateThreadSubbar,
  fmtTokens,
  fmtUsageTotals,
  buildCmdItems,
  renderCmd,
  paintCmd,
  openCmd,
  closeCmd,
  runCmd,
  THEME_KEY,
  applyTheme,
};
