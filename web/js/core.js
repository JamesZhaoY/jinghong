const paneFrame = window.frameElement?.matches("iframe.chat-pane") ? window.frameElement : null;
document.body.classList.toggle("embedded-chat", Boolean(paneFrame));
const chatPanes = new Set();
const maxExtraPanes = 5;
const state = {
  currentView: "workspace",
  currentRunId: "",
  vncConnected: false,
  vncSessionId: "",
  selectedBrowserKey: "",
  liveStageOpen: false,
  browserRunning: false,
  browserSessions: {},
  sandboxOnline: false,
  activeSettingsTab: "providers",
  currentSpaceDir: "",
  selectedSpaceFile: "",
  selectedSpaceAbsPath: "",
  pendingDeleteSpace: null,
  sidebarCollapsed: false,
  viewerRawContent: "",
  viewerExt: "",
  viewerMdRendered: false,
  mailSourceFilter: "",
  selectedMailAddress: "",
  icloudMasters: [],
  stickToBottom: true,
  hitlWaiting: false,
  hitlReason: "",
  providers: [],
  providerTestResults: {},
  showingArchivedRuns: false,
  runSearchQuery: "",
  runsList: [],
  foldersList: [],
  expandedFolders: new Set(),
  pendingFolderId: "",
  runCounts: { active: 0, archived: 0, pinned: 0 },
  currentRunMeta: { is_pinned: false, is_archived: false, folder_id: "" },
  contextMenuRunId: "",
  contextMenuFolderId: "",
  renamingRunId: "",
  renamingFolderId: "",
  draggingRunId: "",
  activeAssistantTurn: null,
  activeExecutionGroup: null,
  executionGroups: new Map(),
  runUserTurns: new Map(),
  pendingStepCards: {},
  streamingBubbles: {},
  streamingReasonings: {},
  runRequest: null,
  bufferedRunEvents: [],
  runStats: { steps: 0, tools: 0, startedAt: 0, endedAt: 0, running: false },
  runtimeData: { app: null, camoufox: null, rea: null },
  runtimeLogCleared: false,
  cmdOpen: false,
  cmdSel: 0,
  cmdFiltered: [],
};
const $ = (id) => document.getElementById(id);
const INITIAL_EMPTY_HTML = $("chatStream") ? $("chatStream").innerHTML : "";
function toast(msg, isErr = false) {
  const el = $("toast");
  const dot = $("toastDot");
  const txt = $("toastMsg");
  if (!el || !txt) return;
  txt.textContent = msg;
  if (dot) dot.className = `dot ${isErr ? "err" : "ok"}`;
  el.classList.remove("hidden");
  clearTimeout(toast._t);
  toast._t = setTimeout(() => el.classList.add("hidden"), 2800);
}
async function copyText(text) {
  const val = String(text ?? "");
  try {
    if (navigator.clipboard && navigator.clipboard.writeText) {
      await navigator.clipboard.writeText(val);
      return true;
    }
  } catch (_) {}
  const ta = document.createElement("textarea");
  ta.value = val;
  ta.style.position = "fixed";
  ta.style.opacity = "0";
  document.body.appendChild(ta);
  ta.select();
  try {
    document.execCommand("copy");
    return true;
  } finally {
    ta.remove();
  }
}
async function api(path, options = {}) {
  const opts = {
    method: options.method || "GET",
    signal: options.signal,
    credentials: "same-origin",
    headers: {
      "Content-Type": "application/json",
      "X-Requested-With": "jinghong",
      ...(options.headers || {}),
    },
  };
  if (options.body !== undefined) opts.body = JSON.stringify(options.body);
  const resp = await fetch(path, opts);
  if (resp.status === 401) {
    const nxt = location.pathname + location.search;
    location.replace("/login" + (nxt && nxt !== "/" ? "?next=" + encodeURIComponent(nxt) : ""));
    throw new Error("会话已过期，正在跳转登录…");
  }
  const data = await resp.json().catch(() => ({}));
  if (!resp.ok) throw new Error(data.detail || data.error || `HTTP ${resp.status}`);
  return data;
}
function fmtBytes(bytes) {
  const n = Number(bytes || 0);
  if (n < 1024) return `${n} B`;
  if (n < 1024 * 1024) return `${(n / 1024).toFixed(1)} KB`;
  if (n < 1024 * 1024 * 1024) return `${(n / (1024 * 1024)).toFixed(1)} MB`;
  return `${(n / (1024 * 1024 * 1024)).toFixed(2)} GB`;
}
function fmtTime(tsSec) {
  const d = tsSec ? new Date(tsSec * 1000) : new Date();
  return d.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" });
}
function fmtDuration(sec) {
  const s = Math.max(0, Math.floor(sec || 0));
  const m = Math.floor(s / 60);
  const rem = s % 60;
  return `${String(m).padStart(2, "0")}:${String(rem).padStart(2, "0")}`;
}
function fmtRelativeCheck(tsSec) {
  if (!tsSec) return "尚未检查";
  const diff = Math.max(0, Math.floor(Date.now() / 1000 - tsSec));
  if (diff < 15) return "刚刚检查";
  if (diff < 60) return `${diff} 秒前检查`;
  if (diff < 3600) return `${Math.floor(diff / 60)} 分钟前检查`;
  return `${Math.floor(diff / 3600)} 小时前检查`;
}
function esc(s) {
  return String(s ?? "")
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;");
}

export {
  paneFrame,
  chatPanes,
  maxExtraPanes,
  state,
  $,
  INITIAL_EMPTY_HTML,
  toast,
  copyText,
  api,
  fmtBytes,
  fmtTime,
  fmtDuration,
  fmtRelativeCheck,
  esc,
};
