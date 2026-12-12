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

function highlightJson(raw) {
  const escaped = esc(raw);
  return escaped.replace(
    /(&quot;(?:\\.|[^&])*?&quot;)(\s*:)?|\b(true|false|null)\b|(-?\d+(?:\.\d+)?)/g,
    (m, str, colon, bool, num) => {
      if (str) {
        return colon ? `<span class="k">${str}</span>${colon}` : `<span class="s">${str}</span>`;
      }
      if (bool || num) {
        return `<span class="n">${m}</span>`;
      }
      return m;
    }
  );
}

// --- Safe Zero-Dependency Streaming Markdown Renderer ---
function renderInlineMarkdown(rawLine) {
  const codeTokens = [];
  const withPlaceholders = String(rawLine ?? "").replace(/`([^`\n]+)`/g, (_, code) => {
    const idx = codeTokens.length;
    codeTokens.push(`<code class="md-inline-code">${esc(code)}</code>`);
    return `\u0000IC${idx}\u0000`;
  });

  let html = esc(withPlaceholders);
  html = html.replace(
    /\[([^\]]+)\]\((https?:\/\/[^\s)]+)\)/g,
    '<a class="md-link" href="$2" target="_blank" rel="noopener noreferrer">$1</a>'
  );
  html = html.replace(/\*\*([^*]+)\*\*/g, "<strong>$1</strong>");
  html = html.replace(/(^|[^*])\*([^*\n]+)\*(?!\*)/g, "$1<em>$2</em>");
  html = html.replace(/~~([^~]+)~~/g, "<del>$1</del>");

  return html.replace(/\u0000IC(\d+)\u0000/g, (_, idx) => codeTokens[Number(idx)] || "");
}

function isTableSeparator(line) {
  return /^\s*\|?\s*:?-{2,}:?\s*(\|\s*:?-{2,}:?\s*)+\|?\s*$/.test(line || "");
}

function splitTableRow(line) {
  let trimmed = String(line || "").trim();
  if (trimmed.startsWith("|")) trimmed = trimmed.slice(1);
  if (trimmed.endsWith("|")) trimmed = trimmed.slice(0, -1);
  return trimmed.split("|").map((c) => c.trim());
}

function buildMarkdownList(items, start, baseIndent) {
  // Walk the flat item list, grouping children by indentation. Returns rendered HTML plus
  // the index where this level's items end, so callers can resume from the parent level.
  const tag = items[start].ordered ? "ol" : "ul";
  const chunks = [];
  let i = start;
  while (i < items.length && items[i].indent >= baseIndent) {
    if (items[i].indent > baseIndent) {
      const child = buildMarkdownList(items, i, items[i].indent);
      chunks.push(child.html);
      i = child.next;
      continue;
    }
    const it = items[i];
    let inner = renderInlineMarkdown(it.text);
    if (it.cont.length) inner += `<br />${it.cont.map(renderInlineMarkdown).join("<br />")}`;
    i += 1;
    // Children that immediately follow become a nested list inside this <li>.
    if (i < items.length && items[i].indent > baseIndent) {
      const child = buildMarkdownList(items, i, items[i].indent);
      inner += child.html;
      i = child.next;
    }
    chunks.push(`<li>${inner}</li>`);
  }
  return { html: `<${tag} class="md-list">${chunks.join("")}</${tag}>`, next: i };
}

function renderMarkdown(rawText) {
  const src = String(rawText ?? "").replace(/\r\n/g, "\n");
  if (!src.trim()) return "";

  const lines = src.split("\n");
  const out = [];
  let i = 0;

  while (i < lines.length) {
    const line = lines[i];
    if (!line.trim()) {
      i += 1;
      continue;
    }

    const fenceMatch = line.match(/^ {0,3}(```|~~~)([\w#+.-]*)\s*$/);
    if (fenceMatch) {
      const fence = fenceMatch[1];
      const lang = fenceMatch[2] || "text";
      const closeRe = new RegExp(`^ {0,3}${fence}\\s*$`);
      const codeLines = [];
      i += 1;
      while (i < lines.length && !closeRe.test(lines[i])) {
        codeLines.push(lines[i]);
        i += 1;
      }
      if (i < lines.length) i += 1;
      out.push(
        `<div class="md-code-block">` +
          `<div class="md-code-head"><span class="md-code-lang">${esc(lang)}</span>` +
          `<button type="button" class="md-copy-btn">复制代码</button></div>` +
          `<pre><code>${esc(codeLines.join("\n"))}</code></pre>` +
        `</div>`
      );
      continue;
    }

    const hMatch = line.match(/^ {0,3}(#{1,4})\s+(.+?)\s*#*$/);
    if (hMatch) {
      const lvl = hMatch[1].length;
      out.push(`<h${lvl} class="md-h${lvl}">${renderInlineMarkdown(hMatch[2])}</h${lvl}>`);
      i += 1;
      continue;
    }

    if (/^ {0,3}(?:---+|\*\*\*+|___+)\s*$/.test(line)) {
      out.push('<hr class="md-hr" />');
      i += 1;
      continue;
    }

    if (line.includes("|") && i + 1 < lines.length && isTableSeparator(lines[i + 1])) {
      const headers = splitTableRow(line);
      i += 2;
      const bodyRows = [];
      while (i < lines.length && lines[i].trim() && lines[i].includes("|")) {
        bodyRows.push(splitTableRow(lines[i]));
        i += 1;
      }
      const thHtml = headers.map((h) => `<th>${renderInlineMarkdown(h)}</th>`).join("");
      const tbHtml = bodyRows
        .map((row) => `<tr>${headers.map((_, idx) => `<td>${renderInlineMarkdown(row[idx] || "")}</td>`).join("")}</tr>`)
        .join("");
      out.push(
        `<div class="md-table-wrap"><table class="md-table"><thead><tr>${thHtml}</tr></thead><tbody>${tbHtml}</tbody></table></div>`
      );
      continue;
    }

    if (/^ {0,3}>\s?/.test(line)) {
      const qLines = [];
      while (i < lines.length && /^ {0,3}>\s?/.test(lines[i])) {
        qLines.push(lines[i].replace(/^ {0,3}>\s?/, ""));
        i += 1;
      }
      out.push(`<blockquote class="md-quote">${qLines.map(renderInlineMarkdown).join("<br />")}</blockquote>`);
      continue;
    }

    const listMatch = line.match(/^(\s*)([-*+]|\d+\.)\s+(.*)$/);
    if (listMatch) {
      // Collect the whole list block first so nesting and continuation lines survive.
      const items = [];
      while (i < lines.length) {
        const cur = lines[i];
        const m = cur.match(/^(\s*)([-*+]|\d+\.)\s+(.*)$/);
        if (m) {
          items.push({
            indent: m[1].replace(/\t/g, "  ").length,
            ordered: /\d+\./.test(m[2]),
            text: m[3],
            cont: [],
          });
          i += 1;
          continue;
        }
        // A deeper-indented plain line continues the item above it (markdown lazy continuation).
        const prev = items[items.length - 1];
        if (prev && cur.trim() && /^ {2,}\S/.test(cur) && !/^ {0,3}(?:```|~~~|#{1,4}\s)/.test(cur)) {
          prev.cont.push(cur.trim());
          i += 1;
          continue;
        }
        break;
      }
      const baseIndent = Math.min(...items.map((it) => it.indent));
      out.push(buildMarkdownList(items, 0, baseIndent).html);
      continue;
    }

    const pLines = [];
    while (
      i < lines.length &&
      lines[i].trim() &&
      !/^ {0,3}(```|~~~)/.test(lines[i]) &&
      !/^ {0,3}#{1,4}\s+/.test(lines[i]) &&
      !/^ {0,3}(?:---+|\*\*\*+|___+)\s*$/.test(lines[i]) &&
      !/^ {0,3}>\s?/.test(lines[i]) &&
      !/^(\s*)([-*+]|\d+\.)\s+/.test(lines[i]) &&
      !(lines[i].includes("|") && i + 1 < lines.length && isTableSeparator(lines[i + 1]))
    ) {
      pLines.push(lines[i]);
      i += 1;
    }
    if (pLines.length) {
      out.push(`<p class="md-p">${pLines.map(renderInlineMarkdown).join("<br />")}</p>`);
    } else {
      i += 1;
    }
  }
  return out.join("");
}

function scheduleBubbleMarkdown(bubble, immediate = false) {
  if (immediate) {
    if (bubble._raf) {
      cancelAnimationFrame(bubble._raf);
      bubble._raf = 0;
    }
    bubble.innerHTML = renderMarkdown(bubble.dataset.raw || "");
    maybeScrollChat(false);
    return;
  }
  if (bubble._raf) return;
  bubble._raf = requestAnimationFrame(() => {
    bubble._raf = 0;
    bubble.innerHTML = renderMarkdown(bubble.dataset.raw || "");
    maybeScrollChat(false);
  });
}

// --- Semantic Tool Presentation (Prototype .tool aesthetic) ---
const TOOL_GLYPHS = {
  proxy_allocate_slot: "⇄",
  protocol_http_request: "⚡",
  browser_open_session: "◉",
  browser_close_session: "✕",
  browser_goto: "↗",
  browser_snapshot: "◎",
  browser_click: "⊹",
  browser_type: "⌨",
  browser_press_key: "↵",
  browser_scroll: "↕",
  browser_export_artifacts: "⤓",
  browser_wait_for_human: "✋",
  mail_lease_address: "✉",
  mail_wait_verification: "🔑",
  sandbox_fs: "▤",
  sandbox_run_python: "λ",
};

function describeToolCall(toolName, rawArgs) {
  const a = rawArgs || {};
  let target = "";
  if (toolName === "proxy_allocate_slot") {
    target = a.region && a.region !== "any" ? `region=${String(a.region).toUpperCase()}` : "auto";
  } else if (toolName === "protocol_http_request") {
    const m = String(a.method || "GET").toUpperCase();
    target = `${m} ${a.url || ""}`.trim();
  } else if (toolName === "browser_open_session") {
    target = a.capture_id ? String(a.capture_id) : "1440×900";
  } else if (toolName === "browser_close_session") {
    target = a.browser_id ? String(a.browser_id) : "default";
  } else if (toolName === "browser_goto") {
    target = a.url || "";
  } else if (toolName === "browser_click") {
    target = a.target || "";
  } else if (toolName === "browser_type") {
    const raw = String(a.text || "");
    const preview = /pass|pwd|secret|token/i.test(String(a.target || "")) ? "••••••••" : raw.slice(0, 28);
    target = a.target ? `${a.target} · ${preview}` : preview;
  } else if (toolName === "browser_press_key") {
    target = a.key || "";
  } else if (toolName === "browser_scroll") {
    const dy = Number(a.delta_y ?? 500);
    target = `${dy >= 0 ? "down" : "up"} ${Math.abs(dy)}px`;
  } else if (toolName === "browser_wait_for_human") {
    target = String(a.reason || "").slice(0, 36);
  } else if (toolName === "mail_lease_address") {
    target = a.target_scope || "managed vault";
  } else if (toolName === "mail_wait_verification") {
    target = a.email || "";
  } else if (toolName === "rea_analyze_js_bundle") {
    target = a.input_path || "";
  } else if (toolName === "rea_inspect_har_capture") {
    target = a.capture_path || "";
  } else if (toolName === "rea_inspect_evidence_view") {
    target = a.evidence_id || "";
  } else if (toolName === "rea_call_any_tool") {
    target = a.tool_name || "";
  } else if (toolName === "rea_build_agent_env") {
    target = a.output_dir || "";
  } else if (toolName === "sandbox_fs") {
    target = `${a.action || "fs"} · ${a.path || "/sandbox"}`;
  } else if (toolName === "sandbox_run_python") {
    target = a.script_path || "inline.py";
  }

  if (a.browser_id && String(a.browser_id).trim() && String(a.browser_id).trim() !== "default" && toolName !== "browser_close_session") {
    const bidTag = `[${String(a.browser_id).trim()}]`;
    target = target ? `${bidTag} ${target}` : bidTag;
  }

  const glyph = TOOL_GLYPHS[toolName] || (toolName.startsWith("rea_") ? "⟨⟩" : "⚙");
  return { name: toolName, target, glyph };
}

function parseToolResultSummary(toolName, rawPreview) {
  const txt = String(rawPreview ?? "");
  let parsed = null;
  try {
    parsed = JSON.parse(txt);
  } catch (_) {}

  if (!parsed || typeof parsed !== "object") {
    return { isError: false, badge: "", text: txt };
  }
  if (parsed.aborted) {
    return { isError: false, isAborted: true, badge: "已中止", parsed };
  }
  if (parsed.error) {
    return { isError: true, isAborted: false, badge: "err", parsed };
  }

  let badge = "ok";
  if (toolName === "proxy_allocate_slot") {
    const g = parsed.slot?.geo_profile || {};
    badge = g.ip ? `${g.country_code ? g.country_code + " " : ""}${g.ip}` : parsed.slot?.mode || "ok";
  } else if (toolName === "protocol_http_request") {
    if (parsed.fallback_recommended === "browser") {
      badge = `${parsed.status_code || ""} · 建议降级浏览器`.trim();
    } else if (parsed.status_code !== undefined) {
      badge = `HTTP ${parsed.status_code}`;
    }
  } else if (toolName === "browser_open_session") {
    badge = parsed.capture_id || "ready";
  } else if (toolName === "browser_goto") {
    badge = parsed.http_status ? String(parsed.http_status) : "200";
  } else if (toolName === "browser_snapshot") {
    if (Array.isArray(parsed.interactive_elements)) {
      badge = `${parsed.interactive_elements.length} 节点`;
    }
  } else if (toolName === "browser_export_artifacts") {
    if (parsed.entry_count !== undefined) {
      badge = `HAR ${parsed.entry_count}`;
    }
  } else if (toolName === "mail_lease_address") {
    badge = parsed.email || "ok";
  } else if (toolName === "mail_wait_verification") {
    badge = parsed.primary_code ? `OTP ${parsed.primary_code}` : "ok";
  } else if (toolName.startsWith("rea_")) {
    const evId = parsed.parent_evidence_id || parsed.evidence_id || "";
    if (evId) badge = String(evId).slice(0, 14);
  } else if (toolName === "sandbox_fs" && Array.isArray(parsed.entries)) {
    badge = `${parsed.entries.length} 项`;
  } else if (toolName === "sandbox_run_python" && parsed.exit_code !== undefined) {
    badge = `exit ${parsed.exit_code}`;
  }

  return { isError: false, badge, parsed };
}

const toolDetails = new WeakMap();

function renderToolDetails(card) {
  const details = toolDetails.get(card);
  if (!details) return;
  const { args, result } = details;
  const argsHtml = args ? highlightJson(JSON.stringify(args, null, 2)) : "";
  const code = card.querySelector(".code");
  if (!result) {
    code.innerHTML = argsHtml;
    return;
  }
  const resultHtml = result.parsed ? highlightJson(JSON.stringify(result.parsed, null, 2)) : esc(result.text);
  code.innerHTML = args
    ? `<span class="p">// arguments</span>\n${argsHtml}\n\n<span class="p">// result</span>\n${resultHtml}`
    : resultHtml;
  toolDetails.delete(card);
}

// --- Left Rail View Navigation, Collapsible/Resizable Sidebar & Dynamic Title ---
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

(() => {
  try {
    state.sidebarCollapsed = localStorage.getItem(SIDEBAR_COLLAPSED_KEY) === "1";
    const savedW = Number(localStorage.getItem(SIDEBAR_WIDTH_KEY) || 0);
    if (savedW >= 200 && savedW <= 440) applySidebarWidth(savedW);
  } catch (_) {}
  syncSidebarVisibility();
})();

$("btnToggleSidebar").addEventListener("click", () => setSidebarCollapsed(!state.sidebarCollapsed));
// doLogout is defined with the other auth handlers further down; the arrow defers the lookup.
$("btnLogoutRail")?.addEventListener("click", () => doLogout());

(() => {
  const splitter = $("sidebarSplitter");
  if (!splitter) return;
  splitter.addEventListener("mousedown", (e) => {
    e.preventDefault();
    document.body.classList.add("is-resizing-sidebar");
    let latestW = 268;
    const onMove = (ev) => {
      const railW = 56;
      const maxW = Math.min(440, Math.max(240, window.innerWidth - railW - 380));
      const clamped = Math.max(200, Math.min(maxW, ev.clientX - railW));
      latestW = applySidebarWidth(clamped);
    };
    const onUp = () => {
      document.body.classList.remove("is-resizing-sidebar");
      try {
        localStorage.setItem(SIDEBAR_WIDTH_KEY, String(latestW));
      } catch (_) {}
      window.removeEventListener("mousemove", onMove);
      window.removeEventListener("mouseup", onUp);
    };
    window.addEventListener("mousemove", onMove);
    window.addEventListener("mouseup", onUp);
  });
  splitter.addEventListener("dblclick", () => {
    const defW = applySidebarWidth(268);
    try {
      localStorage.setItem(SIDEBAR_WIDTH_KEY, String(defW));
    } catch (_) {}
  });
})();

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
$("mailStatusRow").addEventListener("click", () => switchView("mail"));

// --- On-Demand Runtimes (Camoufox + REA): Live Version, Disk Size, Repair & Upstream Updates ---
let _runtimePollTimer = null;

function formatLogLineHtml(line) {
  const s = String(line || "");
  const m = s.match(/^(\[\d{2}:\d{2}:\d{2}\])\s*(.*)$/);
  const prefix = m ? `<span class="dim">${esc(m[1])}</span> ` : "";
  let rest = m ? m[2] : s;

  let tagHtml = "";
  const tm = rest.match(/^\[(jinghong|camoufox|rea|node)\]\s*(.*)$/i);
  if (tm) {
    const tag = tm[1].toLowerCase();
    const cls = tag === "camoufox" ? "tag-cam" : tag === "rea" ? "tag-rea" : tag === "jinghong" ? "tag-app" : "tag-node";
    tagHtml = `<span class="${cls}">[${esc(tag)}]</span> `;
    rest = tm[2];
  }
  const bodyCls =
    /失败|error|异常/i.test(rest)
      ? "err"
      : /完成|通过|就绪|已更新|已是最新/.test(rest)
        ? "ok"
        : "";
  const bodyHtml = bodyCls ? `<span class="${bodyCls}">${esc(rest)}</span>` : esc(rest);
  return prefix + tagHtml + bodyHtml;
}

function renderRuntimeCard(prefix, data) {
  const isCam = prefix === "cam";
  const rowEl = $(isCam ? "rtCam" : "rtRea");
  const tagEl = $(isCam ? "camStateTag" : "reaStateTag");
  const verEl = $(isCam ? "camoufoxStateValue" : "reaStateValue");
  const sizeEl = $(isCam ? "camSizeLabel" : "reaSizeLabel");
  const updBadge = $(isCam ? "camUpdBadge" : "reaUpdBadge");
  const latestEl = $(isCam ? "camLatestVer" : "reaLatestVer");
  const subEl = $(isCam ? "camoufoxStateSub" : "reaStateSub");
  const barEl = $(isCam ? "camProgressBar" : "reaProgressBar");
  const fillEl = $(isCam ? "camProgressFill" : "reaProgressFill");
  const repairBtn = $(isCam ? "btnRepairCamoufox" : "btnRepairRea");
  const updBtn = $(isCam ? "btnUpdateCamoufox" : "btnUpdateRea");
  const instBtn = $(isCam ? "btnInstallCamoufox" : "btnInstallRea");

  const running = Boolean(data.running);
  const installed = Boolean(data.installed);
  const isErr = data.phase === "error" && !running;
  const hasUpd = Boolean(installed && !running && data.update_available);
  const pct = Number(data.progress || 0);

  rowEl.classList.toggle("ready", installed && !running);
  rowEl.classList.toggle("err", isErr);
  rowEl.classList.toggle("busy", running);
  rowEl.classList.toggle("has-upd", hasUpd);

  tagEl.className = `tag${installed && !running ? " ok" : isErr ? " err" : ""}`;
  if (running) {
    const verb = data.mode === "update" ? "更新中" : "安装中";
    tagEl.textContent = pct > 0 ? `${verb} ${pct}%` : `${verb}…`;
  } else if (installed) {
    tagEl.textContent = "就绪";
  } else if (isErr) {
    tagEl.textContent = "失败";
  } else {
    tagEl.textContent = "未安装";
  }

  if (running) {
    const targetV = data.installing_version || data.latest_version || data.target_version || "pinned";
    verEl.textContent = data.version && data.version !== targetV ? `${data.version} → ${targetV}` : targetV;
  } else {
    verEl.textContent = installed ? data.version : `目标 ${data.target_version || "pinned"}`;
  }
  sizeEl.textContent = data.size_bytes > 0 ? fmtBytes(data.size_bytes) : "";

  updBadge.classList.toggle("hidden", !hasUpd);
  latestEl.textContent = data.latest_version || "";

  if (!isCam && data.node_version) {
    subEl.textContent = `· Node ${data.node_version}`;
  } else if (isErr && data.message) {
    subEl.textContent = `· ${data.message}`;
  } else {
    subEl.textContent = "";
  }

  barEl.classList.toggle("hidden", !running);
  barEl.classList.toggle("pulse", running);
  fillEl.style.width = `${running ? Math.max(8, pct) : 0}%`;

  repairBtn.disabled = !installed || running;
  updBtn.classList.toggle("hidden", !hasUpd);
  updBtn.disabled = running;
  instBtn.disabled = running;
  instBtn.textContent = running ? "处理中…" : installed ? "重新安装" : isErr ? "重试" : "初始化";
}

function updateRuntimeFootIndicator(readyCount, totalCount, updatesCount) {
  const warn = readyCount < totalCount || updatesCount > 0;
  $("rtFootDot").className = `rail-dot ${warn ? "warn" : "ok"}`;
  $("rtFootVal").textContent = `${readyCount}/${totalCount}${updatesCount > 0 ? " ↑" : ""}`;
}

let _appReloadWaitActive = false;

function waitForAppReloadComplete(prevVersion = "", prevReleaseId = "") {
  if (_appReloadWaitActive) return;
  _appReloadWaitActive = true;
  let sawRestartOrChange = false;
  let attempts = 0;

  const pollReload = async () => {
    attempts += 1;
    if (attempts > 45) {
      _appReloadWaitActive = false;
      toast("等待服务重载超时，请手动刷新页面确认版本", true);
      refreshReaStatus();
      return;
    }
    try {
      const resp = await fetch("/api/system/app/version", { cache: "no-store" });
      if (!resp.ok) {
        sawRestartOrChange = true;
        setTimeout(pollReload, 1000);
        return;
      }
      const info = await resp.json();
      const changed =
        (prevReleaseId && info.active_release_id !== prevReleaseId) ||
        (prevVersion && info.current_version !== prevVersion) ||
        (!prevReleaseId && info.runtime_mode === "overlay");
      if (info.phase === "reloading" || info.running) {
        renderAppVersionCard(info);
        setTimeout(pollReload, 900);
        return;
      }
      if (changed || sawRestartOrChange) {
        _appReloadWaitActive = false;
        const verLabel = info.current_version ? `v${String(info.current_version).replace(/^v/i, "")}` : "";
        toast(`jinghong 已切换至 ${verLabel || "目标版本"}，正在刷新页面…`);
        setTimeout(() => window.location.reload(), 650);
        return;
      }
      setTimeout(pollReload, 1000);
    } catch (_) {
      // Expected brief disconnect while workbench uvicorn reloads
      sawRestartOrChange = true;
      setTimeout(pollReload, 1000);
    }
  };

  setTimeout(pollReload, 900);
}

function renderAppVersionCard(appInfo) {
  if (!appInfo) return;
  // Server-side stamping already put the real version in the shell; never invent one here.
  const cur = appInfo.current_version ? `v${String(appInfo.current_version).replace(/^v/i, "")}` : "";
  const hasUpd = Boolean(appInfo.update_available && appInfo.latest_version);
  const relUrl = appInfo.release_url || appInfo.releases_url || "https://github.com/JamesZhaoY/jinghong/releases";
  const repoLabel = `${appInfo.repo || "JamesZhaoY/jinghong"}/releases`;
  const isBusy = Boolean(appInfo.running || appInfo.phase === "reloading");
  const needDockerRebuild = Boolean(appInfo.docker_rebuild_required);
  const supReady = Boolean(appInfo.reload_supervisor_ready);
  const canHot = Boolean(appInfo.can_hot_update);
  const isOverlay = appInfo.runtime_mode === "overlay";

  document.querySelectorAll("[data-brand-ver]").forEach((brandBtn) => {
    if (cur) brandBtn.textContent = hasUpd ? `${cur} ↑` : cur;
    brandBtn.classList.toggle("has-upd", hasUpd);
    brandBtn.title = hasUpd
      ? `发现新版本 v${appInfo.latest_version}，点击前往版本与环境`
      : `jinghong ${cur} · 点击检查仓库 Release 更新`;
  });

  $("rtApp").classList.toggle("has-upd", hasUpd);
  $("rtApp").classList.toggle("err", appInfo.phase === "error");
  if (cur) $("appCurVer").textContent = cur;
  $("appRepoLink").href = appInfo.releases_url || relUrl;
  $("appRepoLink").textContent = `github.com/${repoLabel}`;
  $("appUpdHeaderBadge").classList.toggle("hidden", !hasUpd);
  $("appUpdBadge").classList.toggle("hidden", !hasUpd);
  $("appLatestVer").textContent = appInfo.latest_version ? `v${String(appInfo.latest_version).replace(/^v/i, "")}` : "";

  const modeTag = $("appRuntimeModeTag");
  modeTag.textContent = isOverlay ? "热更新运行" : "镜像内置";
  modeTag.className = isOverlay ? "tag a" : "tag";

  const hotBadge = $("appHotBadge");
  if (hasUpd && needDockerRebuild) {
    hotBadge.className = "tag warn";
    hotBadge.textContent = "需重建镜像";
    hotBadge.classList.remove("hidden");
  } else if (hasUpd && supReady) {
    hotBadge.className = "tag ok";
    hotBadge.textContent = "支持在线热更新";
    hotBadge.classList.remove("hidden");
  } else if (hasUpd && !supReady) {
    hotBadge.className = "tag warn";
    hotBadge.textContent = "需先升级底座";
    hotBadge.classList.remove("hidden");
  } else {
    hotBadge.classList.add("hidden");
  }

  const tagEl = $("appVerStateTag");
  if (appInfo.phase === "reloading") {
    tagEl.className = "tag warn";
    tagEl.textContent = "正在重载";
  } else if (appInfo.phase === "rolling_back") {
    tagEl.className = "tag warn";
    tagEl.textContent = "回滚中";
  } else if (appInfo.running || appInfo.phase === "updating") {
    tagEl.className = "tag warn";
    tagEl.textContent = "更新中";
  } else if (appInfo.phase === "error") {
    tagEl.className = "tag err";
    tagEl.textContent = "更新受阻";
  } else if (hasUpd) {
    tagEl.className = "tag upd";
    tagEl.textContent = "有新版本";
  } else if (appInfo.last_checked_at && !appInfo.check_error) {
    tagEl.className = "tag ok";
    tagEl.textContent = "已是最新";
  } else {
    tagEl.className = "tag ok";
    tagEl.textContent = "已安装";
  }

  if (isBusy && appInfo.message) {
    $("appVerSub").textContent = `· ${appInfo.message}`;
  } else if (appInfo.phase === "error" && appInfo.message) {
    $("appVerSub").textContent = `· ${appInfo.message}`;
  } else if (appInfo.check_error) {
    $("appVerSub").textContent = `· ${appInfo.check_error}`;
  } else if (appInfo.latest_tag && hasUpd) {
    $("appVerSub").textContent = `· 最新发布 ${appInfo.release_name || appInfo.latest_tag}`;
  } else if (appInfo.last_checked_at) {
    $("appVerSub").textContent = `· ${fmtRelativeCheck(appInfo.last_checked_at)}`;
  } else {
    $("appVerSub").textContent = isOverlay && appInfo.image_version ? `· 镜像基线 v${appInfo.image_version}` : "";
  }

  const warnEl = $("appDockerWarn");
  const rebuildCmd = appInfo.docker_rebuild_command || "git pull && docker compose up -d --build";
  if (needDockerRebuild) {
    const filesTxt = (appInfo.changed_docker_files || []).join("、");
    warnEl.innerHTML =
      `检测到 Docker / 依赖配置变更` +
      (filesTxt ? `（<code>${esc(filesTxt)}</code>）` : "") +
      `，无法跳过镜像打包；请在宿主机执行 <code>${esc(rebuildCmd)}</code> 完成更新。`;
    warnEl.classList.remove("hidden");
  } else if (hasUpd && !supReady) {
    warnEl.innerHTML =
      `当前容器尚未启用热重载引导，请先在宿主机执行一次 <code>${esc(rebuildCmd)}</code> 升级底座；升级后所有非 Docker 变更均可在软件内一键热更新。`;
    warnEl.classList.remove("hidden");
  } else {
    warnEl.classList.add("hidden");
  }

  const notesEl = $("appReleaseNotes");
  if (hasUpd && appInfo.release_notes) {
    notesEl.textContent = appInfo.release_notes;
    notesEl.classList.remove("hidden");
  } else {
    notesEl.classList.add("hidden");
  }

  const progBar = $("appProgressBar");
  const progFill = $("appProgressFill");
  if (isBusy) {
    progBar.classList.remove("hidden");
    progFill.style.width = `${Math.max(5, Math.min(100, Number(appInfo.progress || 0)))}%`;
  } else {
    progBar.classList.add("hidden");
    progFill.style.width = "0%";
  }

  const applyBtn = $("btnApplyAppUpdate");
  const showApply = hasUpd && canHot;
  applyBtn.classList.toggle("hidden", !showApply && !isBusy);
  applyBtn.disabled = isBusy || !canHot;
  applyBtn.textContent =
    appInfo.phase === "reloading"
      ? "重载中…"
      : isBusy
        ? `${Number(appInfo.progress || 0)}%`
        : "立即更新";

  const rbBtn = $("btnRollbackApp");
  const showRb = Boolean(appInfo.can_rollback && supReady);
  rbBtn.classList.toggle("hidden", !showRb);
  rbBtn.disabled = isBusy;
  rbBtn.title = appInfo.rollback_target_version ? `回滚至 v${appInfo.rollback_target_version}` : "回滚上一版本";

  $("btnCheckAppUpdate").disabled = isBusy;

  const relBtn = $("appReleaseBtn");
  relBtn.href = relUrl;
  relBtn.textContent = hasUpd && !canHot ? "前往 Release ↗" : "Release ↗";
  relBtn.classList.toggle("upd-btn", hasUpd && !canHot);

  if (appInfo.phase === "reloading") {
    waitForAppReloadComplete(appInfo.current_version || "", appInfo.active_release_id || "");
  }
}

function renderRuntimeSummary(cf, rea, appInfo = null) {
  const ready = Number(Boolean(cf.installed)) + Number(Boolean(rea.installed));
  const appBusy = Boolean(appInfo && (appInfo.running || appInfo.phase === "reloading"));
  const busy = Boolean(appBusy || cf.running || rea.running);
  const updCount =
    Number(Boolean(cf.installed && !cf.running && cf.update_available)) +
    Number(Boolean(rea.installed && !rea.running && rea.update_available));

  $("rtCount").textContent = `${ready} / 2`;
  $("rtCountLabel").textContent = busy
    ? "正在处理"
    : ready < 2
      ? `${2 - ready} 项待初始化`
      : updCount > 0
        ? `${updCount} 项有新版本`
        : "环境就绪";
  $("rtDot").className = `dot ${busy || ready < 2 || updCount > 0 ? "warn" : "ok"}`;

  const lastChecked = Math.max(
    Number(appInfo?.last_checked_at || 0),
    Number(cf.last_checked_at || 0),
    Number(rea.last_checked_at || 0)
  );
  $("rtLastCheck").textContent = fmtRelativeCheck(lastChecked);

  const batch = $("rtUpdBatch");
  batch.classList.toggle("hidden", updCount === 0);
  batch.textContent = `${updCount} 项可更新`;

  updateRuntimeFootIndicator(ready, 2, updCount);

  const cta = $("btnRuntimePrimaryAction");
  cta.disabled = busy;
  if (busy) {
    cta.textContent = "处理中…";
  } else if (ready < 2) {
    cta.textContent = "初始化全部环境";
  } else if (updCount > 0) {
    cta.textContent = `更新到最新版本（${updCount}）`;
  } else {
    cta.textContent = "检查更新";
  }

  // Render unified log unless explicitly cleared while idle
  const combined = [...(appInfo?.log || []), ...(cf.log || []), ...(rea.log || [])];
  if (combined.length > 0 && (!state.runtimeLogCleared || busy)) {
    state.runtimeLogCleared = false;
    $("reaLogView").innerHTML = combined.map(formatLogLineHtml).join("\n");
    $("reaLogView").scrollTop = $("reaLogView").scrollHeight;
    $("reaLogHint").textContent = busy
      ? "实时日志"
      : appInfo?.phase === "error" || cf.phase === "error" || rea.phase === "error"
        ? "存在异常"
        : "最新记录";
  } else if (!state.runtimeLogCleared) {
    const defaultLines = [];
    if (appInfo) {
      const modeDesc = appInfo.runtime_mode === "overlay" ? "热更新覆盖卷" : "镜像基线";
      defaultLines.push(
        `[jinghong] 当前版本 v${appInfo.current_version}（${modeDesc}）· Release 源 github.com/${appInfo.repo}/releases`
      );
    }
    if (cf.installed) {
      defaultLines.push(`[camoufox] 已命中持久化缓存 ${cf.version}（${fmtBytes(cf.size_bytes)}），重建镜像自动加载`);
    } else {
      defaultLines.push("[camoufox] 尚未初始化，点击「初始化」按需拉取至 data/camoufox_cache");
    }
    if (rea.installed) {
      defaultLines.push(`[rea] 已命中持久化缓存 ${rea.version}（${fmtBytes(rea.size_bytes)} · Node ${rea.node_version || ""}），沙盒无重启可用`);
    } else {
      defaultLines.push("[rea] 尚未初始化，点击「初始化」按需拉取至 data/rea_env");
    }
    if (cf.installed && rea.installed) {
      defaultLines.push(`自检就绪：Camoufox ${cf.version} · REA ${rea.version}`);
    }
    $("reaLogView").innerHTML = defaultLines.map(formatLogLineHtml).join("\n");
    $("reaLogHint").textContent = ready === 2 ? "全部就绪" : "待初始化";
  }
}

const _changelogState = { loaded: false, loading: false, collapsed: false };

function renderChangelogEntry(entry, isLatest, isCurrent) {
  const ver = esc(entry.version || "");
  const badges = [];
  if (isLatest) badges.push('<span class="cl-badge">最新</span>');
  if (isCurrent) badges.push('<span class="cl-badge">当前版本</span>');
  const dateHtml = entry.date ? `<span class="cl-date">${esc(entry.date)}</span>` : "";
  const headHtml = entry.headline ? `<div class="cl-headline">${esc(entry.headline)}</div>` : "";
  return (
    `<div class="cl-entry">` +
      `<div class="cl-entry-head">` +
        `<span class="cl-ver${isLatest ? " cl-latest" : ""}">${ver}</span>` +
        badges.join("") +
        dateHtml +
      `</div>` +
      headHtml +
      `<div class="cl-md">${renderMarkdown(entry.body || "")}</div>` +
    `</div>`
  );
}

async function loadChangelog(force = false) {
  const body = $("changelogBody");
  if (!body) return;
  if (_changelogState.loading) return;
  if (_changelogState.loaded && !force) return;
  _changelogState.loading = true;
  if (!_changelogState.loaded) body.innerHTML = '<div class="changelog-empty">加载中…</div>';
  try {
    const data = await api("/api/system/changelog");
    const entries = Array.isArray(data.entries) ? data.entries : [];
    if (!entries.length) {
      body.innerHTML = '<div class="changelog-empty">暂无更新记录</div>';
      _changelogState.loaded = true;
      return;
    }
    const currentVer = String(data.current || "").replace(/^v/, "");
    body.innerHTML = entries
      .map((entry, idx) =>
        renderChangelogEntry(
          entry,
          idx === 0,
          String(entry.version || "").replace(/^v/, "") === currentVer
        )
      )
      .join("");
    _changelogState.loaded = true;
  } catch (e) {
    body.innerHTML = `<div class="changelog-empty">更新记录加载失败：${esc(e.message || "未知错误")}</div>`;
  } finally {
    _changelogState.loading = false;
  }
}

function toggleChangelog() {
  const body = $("changelogBody");
  const btn = $("btnToggleChangelog");
  if (!body) return;
  _changelogState.collapsed = !_changelogState.collapsed;
  body.classList.toggle("collapsed", _changelogState.collapsed);
  if (btn) btn.textContent = _changelogState.collapsed ? "展开" : "收起";
}

$("btnToggleChangelog")?.addEventListener("click", toggleChangelog);

async function refreshReaStatus() {
  loadChangelog();
  try {
    const [appInfo, cf, rea] = await Promise.all([
      api("/api/system/app/version"),
      api("/api/system/camoufox/status"),
      api("/api/system/rea/status"),
    ]);
    state.runtimeData = { app: appInfo, camoufox: cf, rea };
    renderAppVersionCard(appInfo);
    renderRuntimeCard("cam", cf);
    renderRuntimeCard("rea", rea);
    renderRuntimeSummary(cf, rea, appInfo);

    if (appInfo?.running || appInfo?.phase === "reloading" || cf.running || rea.running) {
      clearTimeout(_runtimePollTimer);
      _runtimePollTimer = setTimeout(refreshReaStatus, 1000);
    }
  } catch (e) {
    if (_appReloadWaitActive) return;
    $("rtCountLabel").textContent = "不可用";
    $("reaLogHint").textContent = e.message;
  }
}

async function triggerCheckAppUpdate() {
  const btn = $("btnCheckAppUpdate");
  if (btn.disabled) return;
  btn.disabled = true;
  btn.textContent = "检查中…";
  state.runtimeLogCleared = false;
  try {
    const appInfo = await api("/api/system/app/check-update", { method: "POST" });
    state.runtimeData.app = appInfo;
    renderAppVersionCard(appInfo);
    if (state.runtimeData.camoufox && state.runtimeData.rea) {
      renderRuntimeSummary(state.runtimeData.camoufox, state.runtimeData.rea, appInfo);
    }
    if (appInfo.update_available && appInfo.docker_rebuild_required) {
      toast(`发现新版本 v${appInfo.latest_version}（含 Docker 配置变更，需重建镜像）`);
    } else if (appInfo.update_available && appInfo.can_hot_update) {
      toast(`发现新版本 v${appInfo.latest_version}，可点击「立即更新」在线热更新`);
    } else if (appInfo.update_available) {
      toast(`发现 jinghong 新版本 v${appInfo.latest_version}`);
    } else if (appInfo.check_error) {
      toast(appInfo.check_error);
    } else {
      toast(`jinghong 已是最新版本 v${appInfo.current_version}`);
    }
  } catch (e) {
    toast(e.message, true);
  } finally {
    btn.disabled = false;
    btn.textContent = "检查版本";
  }
}

async function triggerApplyAppUpdate() {
  const appInfo = state.runtimeData.app || {};
  const tag = appInfo.latest_tag || "";
  state.runtimeLogCleared = false;
  try {
    const res = await api("/api/system/app/update", {
      method: "POST",
      body: { tag, force: false },
    });
    state.runtimeData.app = res;
    renderAppVersionCard(res);
    toast(`开始在线热更新 jinghong ${tag || ""}（无需重打镜像）`);
    refreshReaStatus();
  } catch (e) {
    toast(e.message, true);
    refreshReaStatus();
  }
}

async function triggerRollbackApp() {
  const appInfo = state.runtimeData.app || {};
  const targetVer = appInfo.rollback_target_version ? `v${appInfo.rollback_target_version}` : "上一版本";
  if (!window.confirm(`确认回滚 jinghong 至 ${targetVer} 并热重载沙盒、网关与控制台服务吗？`)) return;
  state.runtimeLogCleared = false;
  try {
    const res = await api("/api/system/app/rollback", {
      method: "POST",
      body: { force: false },
    });
    state.runtimeData.app = res;
    renderAppVersionCard(res);
    toast(`正在回滚至 ${targetVer}…`);
    refreshReaStatus();
  } catch (e) {
    toast(e.message, true);
    refreshReaStatus();
  }
}

$("btnCheckAppUpdate").addEventListener("click", triggerCheckAppUpdate);
$("btnApplyAppUpdate").addEventListener("click", triggerApplyAppUpdate);
$("btnRollbackApp").addEventListener("click", triggerRollbackApp);

async function triggerCheckRuntimeUpdates() {
  const btn = $("btnRefreshRea");
  if (btn.disabled) return;
  btn.disabled = true;
  btn.textContent = "检查中…";
  state.runtimeLogCleared = false;
  try {
    const res = await api("/api/system/runtimes/check-updates", { method: "POST" });
    const appInfo = res.app || state.runtimeData.app;
    const cf = res.camoufox;
    const rea = res.rea;
    state.runtimeData = { app: appInfo, camoufox: cf, rea };
    renderAppVersionCard(appInfo);
    renderRuntimeCard("cam", cf);
    renderRuntimeCard("rea", rea);
    renderRuntimeSummary(cf, rea, appInfo);
    const updCount =
      Number(Boolean(appInfo?.update_available)) +
      Number(Boolean(cf.installed && cf.update_available)) +
      Number(Boolean(rea.installed && rea.update_available));
    toast(updCount ? `检查完成 · ${updCount} 项有新版本` : "检查完成 · 全部为最新版本");
  } catch (e) {
    toast(e.message, true);
  } finally {
    btn.disabled = false;
    btn.textContent = "检查更新";
  }
}

$("btnRefreshRea").addEventListener("click", triggerCheckRuntimeUpdates);

$("btnClearRtLog").addEventListener("click", () => {
  state.runtimeLogCleared = true;
  $("reaLogView").textContent = "";
  $("reaLogHint").textContent = "已清空";
});

$("btnInstallCamoufox").addEventListener("click", async () => {
  state.runtimeLogCleared = false;
  try {
    await api("/api/system/camoufox/install", { method: "POST", body: { mode: "install" } });
    toast("开始下载 Camoufox 浏览器运行时");
    refreshReaStatus();
  } catch (e) {
    toast(e.message, true);
    refreshReaStatus();
  }
});

$("btnUpdateCamoufox").addEventListener("click", async () => {
  state.runtimeLogCleared = false;
  const ver = state.runtimeData.camoufox?.latest_version || "";
  try {
    await api("/api/system/camoufox/install", { method: "POST", body: { version: ver, mode: "update" } });
    toast(`开始更新 Camoufox → ${ver}`);
    refreshReaStatus();
  } catch (e) {
    toast(e.message, true);
    refreshReaStatus();
  }
});

$("btnRepairCamoufox").addEventListener("click", async () => {
  state.runtimeLogCleared = false;
  const btn = $("btnRepairCamoufox");
  btn.disabled = true;
  try {
    const res = await api("/api/system/camoufox/repair", { method: "POST" });
    toast(res.repair_message || "Camoufox 校验完成", !res.ok);
    refreshReaStatus();
  } catch (e) {
    toast(e.message, true);
  } finally {
    btn.disabled = false;
  }
});

$("btnInstallRea").addEventListener("click", async () => {
  state.runtimeLogCleared = false;
  try {
    await api("/api/system/rea/install", { method: "POST", body: { mode: "install" } });
    toast("开始安装 REA 逆向运行时");
    refreshReaStatus();
  } catch (e) {
    toast(e.message, true);
    refreshReaStatus();
  }
});

$("btnUpdateRea").addEventListener("click", async () => {
  state.runtimeLogCleared = false;
  const ver = state.runtimeData.rea?.latest_version || "";
  try {
    await api("/api/system/rea/install", { method: "POST", body: { version: ver, mode: "update" } });
    toast(`开始更新 REA → ${ver}`);
    refreshReaStatus();
  } catch (e) {
    toast(e.message, true);
    refreshReaStatus();
  }
});

$("btnRepairRea").addEventListener("click", async () => {
  state.runtimeLogCleared = false;
  const btn = $("btnRepairRea");
  btn.disabled = true;
  try {
    const res = await api("/api/system/rea/repair", { method: "POST" });
    toast(res.repair_message || "REA 校验完成", !res.ok);
    refreshReaStatus();
  } catch (e) {
    toast(e.message, true);
  } finally {
    btn.disabled = false;
  }
});

$("btnRuntimePrimaryAction").addEventListener("click", async () => {
  const cf = state.runtimeData.camoufox;
  const rea = state.runtimeData.rea;
  if (!cf || !rea) {
    await refreshReaStatus();
    return;
  }
  state.runtimeLogCleared = false;
  if (!cf.installed || !rea.installed) {
    const tasks = [];
    if (!cf.installed && !cf.running) tasks.push(api("/api/system/camoufox/install", { method: "POST", body: { mode: "install" } }));
    if (!rea.installed && !rea.running) tasks.push(api("/api/system/rea/install", { method: "POST", body: { mode: "install" } }));
    await Promise.allSettled(tasks);
    toast("已开始初始化未就绪的运行环境");
    refreshReaStatus();
  } else if (cf.update_available || rea.update_available) {
    const tasks = [];
    if (cf.update_available) tasks.push(api("/api/system/camoufox/install", { method: "POST", body: { version: cf.latest_version, mode: "update" } }));
    if (rea.update_available) tasks.push(api("/api/system/rea/install", { method: "POST", body: { version: rea.latest_version, mode: "update" } }));
    await Promise.allSettled(tasks);
    toast("已开始更新至最新版本");
    refreshReaStatus();
  } else {
    await triggerCheckRuntimeUpdates();
  }
});

// --- Pure Power-On Live Browser Stage (Per-Session & Multi-Instance Camoufox Display) ---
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
  $("workspaceLayout").classList.toggle("stage-open", state.liveStageOpen);
  $("liveStageOuter").classList.toggle("hidden", !state.liveStageOpen);
  $("stageSplitter").classList.toggle("hidden", !state.liveStageOpen);
  $("liveStageBtnLabel").textContent = state.liveStageOpen ? "收起画面" : "实时画面";
  syncStagePowerState();
}

$("btnToggleLiveStage").addEventListener("click", () => setLiveStageOpen(!state.liveStageOpen));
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
function connectEventSocket() {
  const proto = location.protocol === "https:" ? "wss:" : "ws:";
  const ws = new WebSocket(`${proto}//${location.host}/ws/events`);
  ws.onmessage = (ev) => {
    try {
      const msg = JSON.parse(ev.data);
      receiveChatEvent(msg);
      for (const frame of chatPanes) frame.receiveChatEvent?.(msg);
    } catch (_) {}
  };
  ws.onclose = (ev) => {
    if (ev && ev.code === 4401) {
      const nxt = location.pathname + location.search;
      location.replace("/login" + (nxt && nxt !== "/" ? "?next=" + encodeURIComponent(nxt) : ""));
      return;
    }
    setTimeout(connectEventSocket, 2500);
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

setInterval(() => {
  if (state.runStats.running && state.currentRunId) updateThreadSubbar();
}, 1000);

// --- Smart Stick-to-Bottom Chat Scrolling & Delegated Actions ---
$("chatStream").addEventListener("scroll", () => {
  const s = $("chatStream");
  const dist = s.scrollHeight - s.scrollTop - s.clientHeight;
  state.stickToBottom = dist <= 85;
  $("btnScrollBottom").classList.toggle("hidden", state.stickToBottom);
});

function maybeScrollChat(force = false, behavior = "auto") {
  if (state.runRequest) return;
  const s = $("chatStream");
  if (force || state.stickToBottom) {
    s.scrollTo({ top: s.scrollHeight, behavior });
    state.stickToBottom = true;
    $("btnScrollBottom").classList.add("hidden");
  } else {
    $("btnScrollBottom").classList.remove("hidden");
  }
}

$("btnScrollBottom").addEventListener("click", () => maybeScrollChat(true));

$("chatStream").addEventListener("click", async (e) => {
  const sug = e.target.closest(".suggestion-card");
  if (sug) {
    $("agentPromptInput").value = sug.dataset.prompt || "";
    autoResizeComposer();
    $("agentPromptInput").focus();
    return;
  }

  const toolHead = e.target.closest(".tool-h");
  if (toolHead) {
    const card = toolHead.parentElement;
    if (card.classList.toggle("open")) renderToolDetails(card);
    return;
  }

  const codeBtn = e.target.closest(".md-copy-btn");
  if (codeBtn) {
    const codeEl = codeBtn.closest(".md-code-block")?.querySelector("code");
    if (codeEl) {
      await copyText(codeEl.textContent || "");
      const orig = codeBtn.textContent;
      codeBtn.textContent = "已复制 ✓";
      setTimeout(() => (codeBtn.textContent = orig), 1500);
    }
    return;
  }

  const userCopyBtn = e.target.closest(".copy-user-btn");
  if (userCopyBtn) {
    const bubble = userCopyBtn.closest(".turn")?.querySelector(".msg-user");
    if (bubble) {
      await copyText(bubble.textContent || "");
      userCopyBtn.textContent = "已复制 ✓";
      setTimeout(() => (userCopyBtn.textContent = "复制"), 1500);
    }
    return;
  }

  const assistantCopyBtn = e.target.closest(".copy-turn-btn");
  if (assistantCopyBtn) {
    const turnEl = assistantCopyBtn.closest(".turn");
    if (turnEl) {
      const blocks = Array.from(turnEl.querySelectorAll(".prose"))
        .map((el) => el.dataset.raw || el.textContent || "")
        .filter(Boolean);
      await copyText(blocks.join("\n\n"));
      assistantCopyBtn.textContent = "已复制 ✓";
      setTimeout(() => (assistantCopyBtn.textContent = "复制回复"), 1500);
    }
  }
});

// --- Structured Turn Cards (Prototype .col / .turn / .avatar / .tool / .ask) ---
function ensureStreamCol() {
  const s = $("chatStream");
  if (s.firstElementChild?.classList.contains("col")) return s.firstElementChild;
  const empty = s.querySelector(".empty");
  if (empty) empty.remove();
  let col = s.querySelector(".col");
  if (!col) {
    col = document.createElement("div");
    col.className = "col";
    s.appendChild(col);
  }
  return col;
}

function getSelectedModelLabel() {
  const sel = $("studioProviderSelect");
  const opt = sel?.options?.[sel.selectedIndex];
  if (!opt || !opt.value) return "";
  const parts = opt.textContent.split("·");
  return (parts[1] || parts[0] || "").trim();
}

function ensureAssistantTurn(ev) {
  const col = ensureStreamCol();
  if (state.activeAssistantTurn && state.activeAssistantTurn.el.isConnected) {
    if (ev.model) {
      state.activeAssistantTurn.metaEl.textContent = `${ev.model} · ${fmtTime(ev.ts)}`;
    }
    return state.activeAssistantTurn;
  }

  const wrap = document.createElement("article");
  wrap.className = "turn";
  const modelText = ev.model || getSelectedModelLabel();
  const metaLine = modelText ? `${modelText} · ${fmtTime(ev.ts)}` : fmtTime(ev.ts);
  wrap.innerHTML = `
    <div class="avatar a"><img class="logo-img" src="/static/assets/logo.svg" alt="jinghong" /></div>
    <div class="t-body">
      <div class="t-headline">
        <span class="t-who">jinghong</span>
        <span class="t-meta">${esc(metaLine)}</span>
        <button type="button" class="turn-mini-btn copy-turn-btn hidden">复制回复</button>
      </div>
    </div>
  `;
  const bodyEl = wrap.querySelector(".t-body");
  const thinkingEl = document.createElement("div");
  thinkingEl.className = "thinking-row hidden";
  thinkingEl.innerHTML = `<span class="thinking-dots"><i></i><i></i><i></i></span><span class="thinking-label">正在思考与规划步骤…</span>`;
  bodyEl.appendChild(thinkingEl);

  col.appendChild(wrap);
  state.activeAssistantTurn = {
    el: wrap,
    bodyEl,
    thinkingEl,
    metaEl: wrap.querySelector(".t-meta"),
    copyBtn: wrap.querySelector(".copy-turn-btn"),
  };
  return state.activeAssistantTurn;
}

function showTurnThinking(turn, label) {
  if (!turn) return;
  turn.thinkingEl.querySelector(".thinking-label").textContent = label || "正在思考与规划步骤…";
  turn.bodyEl.appendChild(turn.thinkingEl);
  turn.thinkingEl.classList.remove("hidden");
}

function hideTurnThinking(turn) {
  if (!turn) return;
  turn.thinkingEl.classList.add("hidden");
}

function appendNodeToTurn(turn, node) {
  if (turn.thinkingEl.parentElement === turn.bodyEl) {
    turn.bodyEl.insertBefore(node, turn.thinkingEl);
  } else {
    turn.bodyEl.appendChild(node);
  }
}

function ensureToolGroup(turn) {
  const last = turn.thinkingEl.previousElementSibling;
  if (last && last.classList.contains("tool-group")) {
    return last;
  }
  const grp = document.createElement("div");
  grp.className = "tool-group";
  appendNodeToTurn(turn, grp);
  return grp;
}

function setComposerStatus(dotCls, text) {
  $("runStatusDot").className = dotCls ? `dot ${dotCls}` : "dot";
  $("runStatusText").textContent = text;
}

function setRunStatePill(status) {
  const map = {
    idle: { dot: "", label: "空闲" },
    running: { dot: "ok", label: "执行中" },
    waiting_for_human: { dot: "warn", label: "等待人工" },
    completed: { dot: "ok", label: "已完成" },
    stopped: { dot: "", label: "已停止" },
    error: { dot: "err", label: "异常" },
  };
  const cfg = map[status] || map.idle;
  $("runStateDot").className = cfg.dot ? `dot ${cfg.dot}` : "dot";
  $("runStateLabel").textContent = cfg.label;
}

// --- Inline Human-in-the-Loop & 6-Digit OTP Card (Prototype .ask) ---
function isOtpReason(reason) {
  return /验证码|otp|code|2fa|two[- ]?factor|pin|校验码|短信|邮箱验证/i.test(String(reason || ""));
}

function buildInlineAskCard(reason) {
  const showOtp = isOtpReason(reason);
  const card = document.createElement("div");
  card.className = "ask";
  card.dataset.activeAsk = "1";
  card.innerHTML = `
    <div class="ask-h"><i class="dot warn"></i>${showOtp ? "等待人工输入 · 验证码" : "等待人工完成页面交互"}</div>
    <div class="ask-b">
      <p class="ask-reason"></p>
      ${
        showOtp
          ? `<div class="otp">
               <input class="otp-in" maxlength="1" inputmode="numeric" aria-label="第 1 位" />
               <input class="otp-in" maxlength="1" inputmode="numeric" aria-label="第 2 位" />
               <input class="otp-in" maxlength="1" inputmode="numeric" aria-label="第 3 位" />
               <i class="otp-sep"></i>
               <input class="otp-in" maxlength="1" inputmode="numeric" aria-label="第 4 位" />
               <input class="otp-in" maxlength="1" inputmode="numeric" aria-label="第 5 位" />
               <input class="otp-in" maxlength="1" inputmode="numeric" aria-label="第 6 位" />
             </div>`
          : ""
      }
      <div class="ask-f">
        ${showOtp ? `<button type="button" class="btn primary sm ask-otp-submit" disabled>提交验证码并继续</button>` : `<button type="button" class="btn primary sm ask-done-btn">已完成，继续</button>`}
        <button type="button" class="btn ghost sm ask-open-stage">点开实时画面</button>
        ${showOtp ? `<button type="button" class="btn ghost sm ask-open-mail">去邮箱取件</button>` : ""}
        <span class="ask-hint">Enter 提交 · 也可在下方输入框回复</span>
      </div>
    </div>
  `;
  card.querySelector(".ask-reason").textContent = reason;
  card.querySelector(".ask-open-stage").addEventListener("click", () => setLiveStageOpen(true));

  if (showOtp) {
    const inputs = Array.from(card.querySelectorAll(".otp-in"));
    const submitBtn = card.querySelector(".ask-otp-submit");
    const getCode = () => inputs.map((i) => i.value).join("");
    const sync = () => {
      const v = getCode();
      submitBtn.disabled = v.length < 6;
      inputs.forEach((i) => i.classList.toggle("filled", Boolean(i.value)));
    };
    const submitCode = () => {
      const v = getCode();
      if (v.length < 6) return;
      resumeHuman(v);
    };
    inputs.forEach((inp, idx) => {
      inp.addEventListener("input", () => {
        inp.value = inp.value.replace(/[^0-9a-zA-Z]/g, "").slice(0, 1);
        if (inp.value && idx < inputs.length - 1) inputs[idx + 1].focus();
        sync();
      });
      inp.addEventListener("keydown", (e) => {
        if (e.key === "Backspace" && !inp.value && idx > 0) inputs[idx - 1].focus();
        if (e.key === "Enter") {
          e.preventDefault();
          submitCode();
        }
        if (e.key === "ArrowLeft" && idx > 0) inputs[idx - 1].focus();
        if (e.key === "ArrowRight" && idx < inputs.length - 1) inputs[idx + 1].focus();
      });
      inp.addEventListener("paste", (e) => {
        e.preventDefault();
        const txt = (e.clipboardData.getData("text") || "").replace(/[^0-9a-zA-Z]/g, "").slice(0, 6);
        txt.split("").forEach((ch, i) => {
          if (inputs[i]) inputs[i].value = ch;
        });
        sync();
        inputs[Math.min(txt.length, 5)].focus();
      });
    });
    submitBtn.addEventListener("click", submitCode);
    card.querySelector(".ask-open-mail").addEventListener("click", () => switchView("mail"));
  } else {
    card.querySelector(".ask-done-btn").addEventListener("click", () => resumeHuman(""));
  }
  return card;
}

function finalizeAskCards(submittedNote = "") {
  document.querySelectorAll('.ask[data-active-ask="1"]').forEach((card) => {
    card.removeAttribute("data-active-ask");
    card.classList.add("done");
    const clean = String(submittedNote || "").trim();
    const isCode = /^[0-9a-zA-Z]{4,8}$/.test(clean);
    card.innerHTML = isCode
      ? `<div class="ask-h"><i class="dot ok"></i>验证码已提交 · <span class="mono">${esc(clean)}</span></div>
         <div class="ask-b">
           <p>已回灌给智能体，继续执行后续步骤。</p>
           <div class="otp-static">${[...clean].map((c) => `<span>${esc(c)}</span>`).join("")}</div>
         </div>`
      : `<div class="ask-h"><i class="dot ok"></i>人工确认已完成</div>
         <div class="ask-b"><p>${esc(clean || "已通知智能体继续执行。")}</p></div>`;
  });
}

function enterHitlWaiting(reason) {
  state.hitlWaiting = true;
  state.hitlReason = reason;
  setRunStatePill("waiting_for_human");
  $("hitlReason").textContent = reason;
  $("hitlBanner").classList.remove("hidden");
  $("btnToggleLiveStage").classList.add("primary");
  syncStagePowerState();
  setComposerStatus("warn", isOtpReason(reason) ? "等待人工 · 验证码" : "等待人工 · 页面交互");

  const ta = $("agentPromptInput");
  ta.placeholder = "输入验证码、页面上的确认信息，或说明你做了什么（Enter 提交并继续）…";
  $("composerModeHint").classList.remove("hidden");
  $("composerBox").classList.add("hitl");

  const turn = ensureAssistantTurn({});
  const existing = turn.bodyEl.querySelector('.ask[data-active-ask="1"]');
  if (!existing) {
    const card = buildInlineAskCard(reason);
    appendNodeToTurn(turn, card);
  } else {
    const p = existing.querySelector(".ask-reason");
    if (p) p.textContent = reason;
  }

  maybeScrollChat(false);
}

function exitHitlWaiting(submittedNote = "") {
  const wasWaiting = state.hitlWaiting;
  state.hitlWaiting = false;
  state.hitlReason = "";
  $("hitlBanner").classList.add("hidden");
  $("btnToggleLiveStage").classList.remove("primary");
  $("agentPromptInput").placeholder = "输入下一步网页自动化或沙盒指令…";
  $("composerModeHint").classList.add("hidden");
  $("composerBox").classList.remove("hitl");
  syncStagePowerState();
  if (wasWaiting) {
    finalizeAskCards(submittedNote);
  }
}

let hitlSubmitting = false;

async function resumeHuman(note) {
  if (!state.currentRunId || hitlSubmitting) return;
  hitlSubmitting = true;
  try {
    await api(`/api/agent/runs/${encodeURIComponent(state.currentRunId)}/resume`, {
      method: "POST",
      body: { note: note || "" },
    });
    $("hitlNote").value = "";
    exitHitlWaiting(note);
    setRunStatePill("running");
    setComposerStatus("ok", "运行中 · 已恢复");
    toast(note ? "回复已提交，智能体继续执行" : "已通知智能体继续执行");
  } catch (e) {
    toast(e.message, true);
    exitHitlWaiting();
  } finally {
    hitlSubmitting = false;
  }
}

const CHEV_SVG = `<svg class="tool-chev" width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="m9 6 6 6-6 6"/></svg>`;

function generateClientRunId() {
  if (window.crypto && typeof window.crypto.getRandomValues === "function") {
    const bytes = new Uint8Array(5);
    window.crypto.getRandomValues(bytes);
    return "run_" + Array.from(bytes, (b) => b.toString(16).padStart(2, "0")).join("");
  }
  return "run_" + Math.random().toString(16).slice(2, 12).padEnd(10, "0");
}

function renderAgentEvent(ev, isReplay = false) {
  if (!ev || !ev.run_id) return;
  // Strictly isolate events per session: never let a background run hijack an empty new-task canvas or another run
  if (!state.currentRunId || ev.run_id !== state.currentRunId) {
    if (!paneFrame && !isReplay && (ev.kind === "user_message" || ev.kind === "status_change" || ev.kind === "error" || ev.kind === "waiting_for_human")) {
      refreshRecentRuns();
    }
    return;
  }
  // If we are mid-fetch for this run, buffer live WebSocket events until history replay finishes
  if (!isReplay && state.runRequest) {
    state.bufferedRunEvents.push(ev);
    return;
  }
  applyAgentEvent(ev, isReplay);
}

function applyAgentEvent(ev, isReplay) {
  if (ev.ts && !state.runStats.startedAt) state.runStats.startedAt = ev.ts;
  if (ev.ts) state.runStats.endedAt = ev.ts;
  const col = ensureStreamCol();

  if (ev.kind === "user_message") {
    if (state.activeAssistantTurn) {
      hideTurnThinking(state.activeAssistantTurn);
      state.activeAssistantTurn = null;
    }
    const row = document.createElement("div");
    row.className = "turn";
    row.innerHTML = `
      <div class="avatar u">你</div>
      <div class="t-body">
        <div class="t-headline">
          <span class="t-who">你</span>
          <span class="t-meta">${esc(fmtTime(ev.ts))}</span>
          <button type="button" class="turn-mini-btn copy-user-btn">复制</button>
        </div>
        <div class="msg-user"></div>
      </div>
    `;
    row.querySelector(".msg-user").textContent = ev.content || "";
    col.appendChild(row);
    maybeScrollChat(true);
    return;
  }

  if (ev.kind === "usage") {
    if (ev.totals) state.runStats.usage = ev.totals;
    updateThreadSubbar();
    return;
  }

  if (ev.kind === "thinking") {
    state.runStats.steps = Math.max(state.runStats.steps, Number(ev.step || 1));
    state.runStats.running = true;
    updateThreadSubbar();
    const turn = ensureAssistantTurn(ev);
    showTurnThinking(turn, `步骤 #${ev.step} · 正在思考与规划…`);
    setRunStatePill("running");
    setComposerStatus("ok", `步骤 #${ev.step} · ${ev.model || "模型"} 响应中…`);
    $("btnStopRun").classList.remove("hidden");
    maybeScrollChat(false);
    return;
  }

  if (ev.kind === "reasoning_delta") {
    const turn = ensureAssistantTurn(ev);
    hideTurnThinking(turn);
    const mid = ev.msg_id || `step_${ev.step || 0}`;
    let card = state.streamingReasonings[mid];
    if (!card) {
      card = document.createElement("div");
      card.className = "tool reasoning-tool";
      card.innerHTML = `
        <div class="tool-h">
          <span class="tool-ico">✦</span>
          <span class="tool-name">深度推理过程</span>
          <span class="tool-arg">思考中…</span>
          ${CHEV_SVG}
        </div>
        <div class="tool-b"><pre class="code"></pre></div>
      `;
      appendNodeToTurn(turn, card);
      state.streamingReasonings[mid] = card;
    }
    card.querySelector(".code").textContent += ev.delta || "";
    maybeScrollChat(false);
    return;
  }

  if (ev.kind === "reasoning") {
    const turn = ensureAssistantTurn(ev);
    hideTurnThinking(turn);
    const mid = ev.msg_id || `step_${ev.step || 0}`;
    const existing = state.streamingReasonings[mid];
    if (existing) {
      existing.querySelector(".tool-arg").textContent = "点击展开思考细节";
      delete state.streamingReasonings[mid];
    } else if (ev.text) {
      const card = document.createElement("div");
      card.className = "tool reasoning-tool";
      card.innerHTML = `
        <div class="tool-h">
          <span class="tool-ico">✦</span>
          <span class="tool-name">深度推理过程</span>
          <span class="tool-arg">点击展开思考细节</span>
          ${CHEV_SVG}
        </div>
        <div class="tool-b"><pre class="code">${esc(ev.text)}</pre></div>
      `;
      appendNodeToTurn(turn, card);
    }
    maybeScrollChat(false);
    return;
  }

  if (ev.kind === "assistant_delta") {
    const turn = ensureAssistantTurn(ev);
    hideTurnThinking(turn);
    const mid = ev.msg_id || `step_${ev.step || 0}`;
    let bubble = state.streamingBubbles[mid];
    if (!bubble) {
      bubble = document.createElement("div");
      bubble.className = "prose streaming";
      bubble.dataset.raw = "";
      appendNodeToTurn(turn, bubble);
      state.streamingBubbles[mid] = bubble;
      turn.copyBtn.classList.remove("hidden");
    }
    bubble.dataset.raw = (bubble.dataset.raw || "") + (ev.delta || "");
    scheduleBubbleMarkdown(bubble, false);
    return;
  }

  if (ev.kind === "assistant_message") {
    const turn = ensureAssistantTurn(ev);
    hideTurnThinking(turn);
    const mid = ev.msg_id || "";
    const streamedEl = mid ? state.streamingBubbles[mid] : null;
    if (streamedEl) {
      streamedEl.classList.remove("streaming");
      streamedEl.dataset.raw = ev.content || "";
      scheduleBubbleMarkdown(streamedEl, true);
      turn.copyBtn.classList.remove("hidden");
      delete state.streamingBubbles[mid];
    } else if (ev.content) {
      const div = document.createElement("div");
      div.className = "prose";
      div.dataset.raw = ev.content;
      div.innerHTML = renderMarkdown(ev.content);
      appendNodeToTurn(turn, div);
      turn.copyBtn.classList.remove("hidden");
    }
    maybeScrollChat(false);
    return;
  }

  if (ev.kind === "tool_start") {
    state.runStats.tools += 1;
    state.runStats.running = true;
    updateThreadSubbar();
    const turn = ensureAssistantTurn(ev);
    hideTurnThinking(turn);
    const meta = describeToolCall(ev.tool, ev.arguments);
    setComposerStatus("ok", `执行：${meta.name}…`);
    const grp = ensureToolGroup(turn);
    const card = document.createElement("div");
    card.className = "tool";
    card.dataset.tool = ev.tool;
    card.dataset.glyph = meta.glyph;
    toolDetails.set(card, { args: ev.arguments || {} });
    card.innerHTML = `
      <div class="tool-h">
        <span class="tool-ico"><span class="tool-spinner"></span></span>
        <span class="tool-name">${esc(meta.name)}</span>
        <span class="tool-arg" title="${esc(meta.target)}">${esc(meta.target)}</span>
        <span class="tool-badge"></span>
        <span class="tool-dur">执行中</span>
        ${CHEV_SVG}
      </div>
      <div class="tool-b"><pre class="code"></pre></div>
    `;
    grp.appendChild(card);
    state.pendingStepCards[ev.tool_call_id] = card;
    maybeScrollChat(false);
    return;
  }

  if (ev.kind === "tool_end") {
    const turn = ensureAssistantTurn(ev);
    hideTurnThinking(turn);
    const existing = state.pendingStepCards[ev.tool_call_id];
    const durText =
      ev.duration_ms >= 1000 ? `${(ev.duration_ms / 1000).toFixed(1)}s` : `${Math.round(ev.duration_ms || 0)}ms`;
    const summary = parseToolResultSummary(ev.tool, ev.result_preview);

    if (existing) {
      const ico = existing.querySelector(".tool-ico");
      ico.className = `tool-ico ${summary.isError ? "err" : summary.isAborted ? "" : "ok"}`;
      ico.textContent = summary.isError ? "!" : summary.isAborted ? "■" : existing.dataset.glyph || "✓";
      const badgeEl = existing.querySelector(".tool-badge");
      badgeEl.className = `tool-badge${summary.isError ? " err" : ""}`;
      badgeEl.textContent = summary.badge;
      existing.querySelector(".tool-dur").textContent = durText;
      toolDetails.get(existing).result = summary;
      if (existing.classList.contains("open")) renderToolDetails(existing);
      delete state.pendingStepCards[ev.tool_call_id];
    } else {
      state.runStats.tools += 1;
      updateThreadSubbar();
      const meta = describeToolCall(ev.tool, {});
      const grp = ensureToolGroup(turn);
      const card = document.createElement("div");
      card.className = "tool";
      card.innerHTML = `
        <div class="tool-h">
          <span class="tool-ico ${summary.isError ? "err" : summary.isAborted ? "" : "ok"}">${summary.isError ? "!" : summary.isAborted ? "■" : esc(meta.glyph)}</span>
          <span class="tool-name">${esc(meta.name)}</span>
          <span class="tool-arg"></span>
          <span class="tool-badge${summary.isError ? " err" : ""}">${esc(summary.badge)}</span>
          <span class="tool-dur">${esc(durText)}</span>
          ${CHEV_SVG}
        </div>
        <div class="tool-b"><pre class="code"></pre></div>
      `;
      toolDetails.set(card, { result: summary });
      grp.appendChild(card);
    }

    if (!isReplay && ev.tool && ev.tool.startsWith("browser_") && summary.parsed && !summary.isError && !summary.isAborted) {
      if (ev.tool === "browser_close_session") {
        if (summary.parsed.session_id) delete state.browserSessions[summary.parsed.session_id];
        syncActiveSessionBrowserState();
      } else {
        applyBrowserSnapshotToStage({
          session_id: summary.parsed.session_id || "",
          running: true,
          url: summary.parsed.url || summary.parsed.current_url,
          display: summary.parsed.display,
        });
      }
    }
    if (!isReplay) refreshSystemStatus();
    maybeScrollChat(false);
    return;
  }

  if (ev.kind === "waiting_for_human") {
    if (state.activeAssistantTurn) hideTurnThinking(state.activeAssistantTurn);
    enterHitlWaiting(ev.reason || "检测到需要人工完成的页面步骤");
    maybeScrollChat(false);
    return;
  }

  if (ev.kind === "human_resumed") {
    exitHitlWaiting(ev.note || "");
    setRunStatePill("running");
    setComposerStatus("ok", "运行中 · 已恢复");
    return;
  }

  if (ev.kind === "status_change") {
    if (state.activeAssistantTurn) hideTurnThinking(state.activeAssistantTurn);
    const labelMap = {
      completed: "就绪 · 任务已完成",
      stopped: "已手动停止当前任务",
      running: "任务执行中…",
    };
    const rawNote = typeof ev.note === "string" ? ev.note.trim() : "";
    const isStepCap = /max_steps|最大执行步数|步数上限/i.test(rawNote);
    setRunStatePill(ev.status);
    setComposerStatus(
      isStepCap ? "warn" : ev.status === "completed" || ev.status === "running" ? "ok" : "",
      rawNote || labelMap[ev.status] || `状态：${ev.status}`
    );
    if (rawNote) {
      const turn = ensureAssistantTurn(ev);
      const notice = document.createElement("div");
      // A completed run is not an error: only a step-cap or a hard stop deserves the
      // error styling; a normal completion reads better as a quiet note.
      const isError = isStepCap || ev.status === "stopped" || ev.status === "error";
      notice.className = isError ? "turn-error-card" : "turn-note-card";
      notice.textContent = isStepCap
        ? `提示：${rawNote}`
        : isError
          ? `状态说明：${rawNote}`
          : rawNote;
      appendNodeToTurn(turn, notice);
      maybeScrollChat(false);
    }
    if (ev.status === "completed" || ev.status === "stopped") {
      state.runStats.running = false;
      updateThreadSubbar();
      $("btnStopRun").classList.add("hidden");
      if (ev.status === "stopped") finalizeAbortedFrontendState();
      exitHitlWaiting();
      if (!isReplay) refreshRecentRuns();
    }
    return;
  }

  if (ev.kind === "error") {
    state.runStats.running = false;
    updateThreadSubbar();
    const turn = ensureAssistantTurn(ev);
    hideTurnThinking(turn);
    const div = document.createElement("div");
    div.className = "turn-error-card";
    div.textContent = `执行中止：${ev.error}`;
    appendNodeToTurn(turn, div);
    $("btnStopRun").classList.add("hidden");
    setRunStatePill("error");
    setComposerStatus("err", "执行异常中止");
    maybeScrollChat(false);
  }
}

// --- Auto-Expanding Composer & IME-Safe Enter Shortcut ---
function autoResizeComposer() {
  const ta = $("agentPromptInput");
  if (!ta) return;
  ta.style.height = "auto";
  ta.style.height = `${Math.min(Math.max(ta.scrollHeight, 44), 220)}px`;
}

$("agentPromptInput").addEventListener("input", autoResizeComposer);

async function sendPrompt() {
  const prompt = $("agentPromptInput").value.trim();
  if (!prompt) return;
  if (state.hitlWaiting) {
    $("agentPromptInput").value = "";
    autoResizeComposer();
    await resumeHuman(prompt);
    return;
  }
  const isNewRun = !state.currentRunId;
  const savedPendingFolder = state.pendingFolderId || "";
  const targetRunId = isNewRun ? generateClientRunId() : state.currentRunId;
  $("agentPromptInput").value = "";
  autoResizeComposer();
  state.stickToBottom = true;
  if (isNewRun) {
    // Bind targetRunId BEFORE the request so only this new session's live events can render on the canvas
    state.currentRunId = targetRunId;
    resetChatState();
    syncActiveSessionBrowserState();
    state.runStats = { steps: 0, tools: 0, startedAt: Date.now() / 1000, endedAt: 0, running: true, usage: null };
  }
  try {
    const res = await api("/api/agent/start", {
      method: "POST",
      body: {
        prompt,
        provider_id: $("studioProviderSelect").value,
        run_id: targetRunId,
        folder_id: isNewRun ? savedPendingFolder : "",
      },
    });
    if (state.currentRunId === targetRunId) {
      state.currentRunId = res.run_id;
      syncChatWindowUrl();
    }
    if (isNewRun) {
      const assignedFolder = res.folder_id || savedPendingFolder || "";
      state.pendingFolderId = "";
      if (assignedFolder) {
        state.expandedFolders.add(assignedFolder);
        saveExpandedFolders();
      }
      state.showingArchivedRuns = false;
      if (state.currentRunId === res.run_id) {
        updateActiveRunHeaderMeta({
          title: res.title,
          is_pinned: false,
          is_archived: false,
          folder_id: assignedFolder,
        });
      }
    } else if (state.currentRunId === res.run_id) {
      updateActiveRunHeaderMeta({ title: res.title });
    }
    refreshRecentRuns();
  } catch (e) {
    if (isNewRun && state.currentRunId === targetRunId) {
      resetToEmptyWorkspace(savedPendingFolder);
      $("agentPromptInput").value = prompt;
      autoResizeComposer();
    }
    toast(e.message, true);
  }
}

$("btnSendPrompt").addEventListener("click", sendPrompt);
$("agentPromptInput").addEventListener("keydown", (e) => {
  if (e.isComposing || e.keyCode === 229) return;
  if (e.key === "Enter" && !e.shiftKey) {
    e.preventDefault();
    sendPrompt();
  }
});

function resetChatState() {
  state.runRequest?.abort();
  state.runRequest = null;
  state.bufferedRunEvents = [];
  Object.values(state.streamingBubbles || {}).forEach((bubble) => {
    if (bubble && bubble._raf) {
      cancelAnimationFrame(bubble._raf);
      bubble._raf = 0;
    }
  });
  state.activeAssistantTurn = null;
  state.pendingStepCards = {};
  state.streamingBubbles = {};
  state.streamingReasonings = {};
  state.runStats = { steps: 0, tools: 0, startedAt: 0, endedAt: 0, running: false, usage: null };
  state.stickToBottom = true;
  $("btnScrollBottom").classList.add("hidden");
  updateThreadSubbar();
  exitHitlWaiting();
}

function getFolderNameById(fid) {
  if (!fid) return "";
  const f = (state.foldersList || []).find((x) => x.id === fid);
  return f ? f.name : "";
}

function updateActiveRunHeaderMeta(meta = {}) {
  const folderBadge = $("activeRunFolderBadge");
  if (!state.currentRunId) {
    state.currentRunMeta = { is_pinned: false, is_archived: false, folder_id: state.pendingFolderId || "" };
    $("activeRunTitle").textContent = "新任务";
    $("activeRunTitle").classList.remove("editable", "hidden");
    $("activeRunTitleInput").classList.add("hidden");
    $("btnRenameActiveRun").classList.add("hidden");
    $("activeRunPinnedBadge").classList.add("hidden");
    $("activeRunArchivedBadge").classList.add("hidden");
    const pendingName = getFolderNameById(state.pendingFolderId);
    folderBadge.textContent = pendingName ? `目录 · ${pendingName}` : "";
    folderBadge.classList.toggle("hidden", !pendingName);
    updateDocumentTitle();
    return;
  }
  if (meta.title !== undefined) {
    $("activeRunTitle").textContent = meta.title;
  }
  if (meta.is_pinned !== undefined) {
    state.currentRunMeta.is_pinned = Boolean(meta.is_pinned);
  }
  if (meta.is_archived !== undefined) {
    state.currentRunMeta.is_archived = Boolean(meta.is_archived);
  }
  if (meta.folder_id !== undefined) {
    state.currentRunMeta.folder_id = String(meta.folder_id || "");
  }
  $("activeRunTitle").classList.add("editable");
  if ($("activeRunTitleInput").classList.contains("hidden")) {
    $("btnRenameActiveRun").classList.remove("hidden");
  }
  $("activeRunPinnedBadge").classList.toggle("hidden", !state.currentRunMeta.is_pinned);
  $("activeRunArchivedBadge").classList.toggle("hidden", !state.currentRunMeta.is_archived);
  const fname = getFolderNameById(state.currentRunMeta.folder_id);
  folderBadge.textContent = fname;
  folderBadge.classList.toggle("hidden", !fname);
  if (paneFrame) updatePaneSelector();
  updateDocumentTitle();
}

function resetToEmptyWorkspace(targetFolderId = "") {
  state.currentRunId = "";
  syncChatWindowUrl();
  state.pendingFolderId = String(targetFolderId || "");
  resetChatState();
  syncActiveSessionBrowserState();
  updateActiveRunHeaderMeta();
  $("chatStream").innerHTML = INITIAL_EMPTY_HTML;
  setRunStatePill("idle");
  $("btnStopRun").classList.add("hidden");
  setComposerStatus("", state.pendingFolderId ? `就绪 · 将创建于「${getFolderNameById(state.pendingFolderId)}」` : "就绪 · 空闲");
}

$("btnNewRun").addEventListener("click", () => {
  resetToEmptyWorkspace("");
  switchView("workspace");
  refreshRecentRuns();
  $("agentPromptInput").focus();
});

function finalizeAbortedFrontendState() {
  Object.entries(state.pendingStepCards || {}).forEach(([tcId, card]) => {
    const ico = card.querySelector(".tool-ico");
    if (ico) {
      ico.className = "tool-ico";
      ico.textContent = "■";
    }
    const badgeEl = card.querySelector(".tool-badge");
    if (badgeEl && !badgeEl.textContent) {
      badgeEl.className = "tool-badge";
      badgeEl.textContent = "已中止";
    }
    const durEl = card.querySelector(".tool-dur");
    if (durEl && durEl.textContent === "执行中") {
      durEl.textContent = "已中止";
    }
    delete state.pendingStepCards[tcId];
  });
  Object.entries(state.streamingBubbles || {}).forEach(([mid, bubble]) => {
    bubble.classList.remove("streaming");
    scheduleBubbleMarkdown(bubble, true);
    delete state.streamingBubbles[mid];
  });
}

$("btnStopRun").addEventListener("click", async () => {
  if (!state.currentRunId) return;
  const btn = $("btnStopRun");
  btn.disabled = true;
  setComposerStatus("warn", "正在中止当前会话及沙盒动作…");
  try {
    await api(`/api/agent/runs/${encodeURIComponent(state.currentRunId)}/stop`, { method: "POST" });
  } catch (e) {
    toast(e.message, true);
  } finally {
    btn.disabled = false;
    btn.classList.add("hidden");
    state.runStats.running = false;
    updateThreadSubbar();
    if (state.activeAssistantTurn) hideTurnThinking(state.activeAssistantTurn);
    finalizeAbortedFrontendState();
    exitHitlWaiting();
    setRunStatePill("stopped");
    setComposerStatus("", "已停止当前会话及进行中的动作");
    refreshRecentRuns();
  }
});

$("btnResumeHuman").addEventListener("click", async () => {
  await resumeHuman($("hitlNote").value);
});

// --- Conversation Folders & History Management (Folders · Drag&Drop · Date Groups · Rename · Pin · Archive · Delete) ---
const EXPANDED_FOLDERS_KEY = "jh.openFolders";

function loadExpandedFolders() {
  try {
    const raw = JSON.parse(localStorage.getItem(EXPANDED_FOLDERS_KEY) || "[]");
    if (Array.isArray(raw)) state.expandedFolders = new Set(raw.map(String));
  } catch (_) {}
}

function saveExpandedFolders() {
  try {
    localStorage.setItem(EXPANDED_FOLDERS_KEY, JSON.stringify([...state.expandedFolders]));
  } catch (_) {}
}

loadExpandedFolders();

function openNewFolderInput(autoMoveRunId = "") {
  state.pendingMoveRunId = autoMoveRunId || "";
  $("newFolderRow").classList.remove("hidden");
  $("newFolderInput").value = "";
  $("newFolderInput").focus();
}

function closeNewFolderInput() {
  state.pendingMoveRunId = "";
  $("newFolderRow").classList.add("hidden");
  $("newFolderInput").value = "";
}

async function submitNewFolder() {
  const name = $("newFolderInput").value.trim();
  if (!name) return toast("请输入目录名称", true);
  const moveRid = state.pendingMoveRunId || "";
  try {
    const res = await api("/api/agent/folders", { method: "POST", body: { name } });
    const folder = res.folder;
    closeNewFolderInput();
    if (folder?.id) {
      state.expandedFolders.add(folder.id);
      saveExpandedFolders();
      if (moveRid) {
        await patchRunMeta(moveRid, { folder_id: folder.id }, `已创建目录「${folder.name}」并移入会话`);
        return;
      }
    }
    toast(`已创建目录：${folder?.name || name}`);
    await refreshRecentRuns();
  } catch (e) {
    toast(e.message, true);
  }
}

$("btnNewFolder").addEventListener("click", () => {
  if (!$("newFolderRow").classList.contains("hidden")) {
    closeNewFolderInput();
  } else {
    state.showingArchivedRuns = false;
    openNewFolderInput("");
  }
});
$("btnConfirmNewFolder").addEventListener("click", submitNewFolder);
$("btnCancelNewFolder").addEventListener("click", closeNewFolderInput);
$("newFolderInput").addEventListener("keydown", (e) => {
  if (e.isComposing || e.keyCode === 229) return;
  if (e.key === "Enter") {
    e.preventDefault();
    submitNewFolder();
  } else if (e.key === "Escape") {
    e.preventDefault();
    closeNewFolderInput();
  }
});

function closeFolderContextMenu() {
  state.contextMenuFolderId = "";
  $("folderContextMenu").classList.add("hidden");
  document.querySelectorAll("#recentRunsList .folder-h.menu-open").forEach((el) => {
    el.classList.remove("menu-open");
  });
}

function openFolderContextMenu(folderId, clientX, clientY) {
  closeRunContextMenu();
  const folder = state.foldersList.find((f) => f.id === folderId);
  if (!folder) return;
  state.contextMenuFolderId = folderId;
  document.querySelectorAll("#recentRunsList .folder-h").forEach((el) => {
    el.classList.toggle("menu-open", el.dataset.folderHeader === folderId);
  });
  $("ctxFolderTitle").textContent = folder.name || "目录";
  const menu = $("folderContextMenu");
  menu.classList.remove("hidden");
  const mw = menu.offsetWidth || 180;
  const mh = menu.offsetHeight || 130;
  menu.style.left = `${Math.max(8, Math.min(clientX, window.innerWidth - mw - 8))}px`;
  menu.style.top = `${Math.max(8, Math.min(clientY, window.innerHeight - mh - 8))}px`;
}

function closeRunContextMenu() {
  state.contextMenuRunId = "";
  $("runContextMenu").classList.add("hidden");
  document.querySelectorAll("#recentRunsList .sess.menu-open").forEach((el) => {
    el.classList.remove("menu-open");
  });
}

function openRunContextMenu(runId, clientX, clientY) {
  closeFolderContextMenu();
  const targetRun = state.runsList.find((r) => r.id === runId);
  if (!targetRun) return;
  state.contextMenuRunId = runId;

  document.querySelectorAll("#recentRunsList .sess").forEach((el) => {
    el.classList.toggle("menu-open", el.dataset.runId === runId);
  });

  $("ctxRunPinLabel").textContent = targetRun.is_pinned ? "取消置顶" : "置顶会话";
  $("ctxRunArchiveLabel").textContent = targetRun.is_archived ? "取消归档" : "归档会话";
  $("ctxRunTitle").textContent = targetRun.title || "会话";
  const ctxFolderName = (state.foldersList || []).find((f) => f.id === targetRun.folder_id)?.name;
  const ctxStateLabel =
    targetRun.status === "running"
      ? "运行中"
      : targetRun.status === "error"
        ? "失败"
        : targetRun.status === "waiting_for_human"
          ? "待接管"
          : "空闲";
  $("ctxRunPath").textContent = `${ctxFolderName || "workspace"} / ${ctxStateLabel}`;

  const curFid = targetRun.folder_id || "";
  const moveItems = (state.foldersList || []).map(
    (f) =>
      `<button type="button" data-move-to-folder="${esc(f.id)}"><span>${esc(f.name)}</span>${curFid === f.id ? '<span class="menu-check">✓</span>' : ""}</button>`
  );
  if (curFid) {
    moveItems.push(`<button type="button" data-move-to-folder=""><span>移出当前目录</span></button>`);
  }
  moveItems.push(`<button type="button" data-move-new-folder="1"><span>＋ 新建目录并移入…</span></button>`);
  $("ctxMoveFolderList").innerHTML = moveItems.join("");

  const menu = $("runContextMenu");
  menu.classList.remove("hidden");
  const mw = menu.offsetWidth || 176;
  const mh = menu.offsetHeight || 240;
  const left = Math.max(8, Math.min(clientX, window.innerWidth - mw - 8));
  const top = Math.max(8, Math.min(clientY, window.innerHeight - mh - 8));
  menu.style.left = `${left}px`;
  menu.style.top = `${top}px`;
}

$("ctxMoveFolderList").addEventListener("click", async (e) => {
  const rid = state.contextMenuRunId;
  const newBtn = e.target.closest("[data-move-new-folder]");
  if (newBtn) {
    closeRunContextMenu();
    if (rid) openNewFolderInput(rid);
    return;
  }
  const btn = e.target.closest("[data-move-to-folder]");
  if (!btn || !rid) return;
  const targetFid = btn.dataset.moveToFolder || "";
  closeRunContextMenu();
  if (targetFid) {
    state.expandedFolders.add(targetFid);
    saveExpandedFolders();
  }
  const fname = getFolderNameById(targetFid);
  await patchRunMeta(rid, { folder_id: targetFid }, targetFid ? `已移入目录「${fname}」` : "已移出目录");
});

$("ctxFolderNewRun").addEventListener("click", () => {
  const fid = state.contextMenuFolderId;
  closeFolderContextMenu();
  if (!fid) return;
  state.expandedFolders.add(fid);
  saveExpandedFolders();
  resetToEmptyWorkspace(fid);
  switchView("workspace");
  $("agentPromptInput").focus();
});

$("ctxFolderRename").addEventListener("click", () => {
  const fid = state.contextMenuFolderId;
  closeFolderContextMenu();
  if (!fid) return;
  state.renamingFolderId = fid;
  renderRecentRunsList();
});

$("ctxFolderDelete").addEventListener("click", async () => {
  const fid = state.contextMenuFolderId;
  closeFolderContextMenu();
  if (!fid) return;
  try {
    await api(`/api/agent/folders/${encodeURIComponent(fid)}`, { method: "DELETE" });
    state.expandedFolders.delete(fid);
    saveExpandedFolders();
    if (state.pendingFolderId === fid) {
      state.pendingFolderId = "";
      updateActiveRunHeaderMeta();
      if (!state.currentRunId) setComposerStatus("", "就绪 · 空闲");
    }
    if (state.currentRunMeta.folder_id === fid) {
      updateActiveRunHeaderMeta({ folder_id: "" });
    }
    toast("目录已删除，会话已保留");
    await refreshRecentRuns();
  } catch (e) {
    toast(e.message, true);
  }
});

async function patchRunMeta(runId, patchBody, successMsg = "") {
  if (!runId) return null;
  try {
    const res = await api(`/api/agent/runs/${encodeURIComponent(runId)}`, {
      method: "PATCH",
      body: patchBody,
    });
    const updated = res.run;
    if (updated && state.currentRunId === runId) {
      updateActiveRunHeaderMeta(updated);
    }
    if (successMsg) toast(successMsg);
    await refreshRecentRuns();
    return updated;
  } catch (e) {
    toast(e.message, true);
    return null;
  }
}

async function deleteConversationRun(runId) {
  if (!runId) return;
  try {
    await api(`/api/agent/runs/${encodeURIComponent(runId)}`, { method: "DELETE" });
    if (state.currentRunId === runId) {
      resetToEmptyWorkspace();
    }
    toast("会话已删除");
    await refreshRecentRuns();
  } catch (err) {
    toast(err.message, true);
  }
}

function classifyRunGroup(run) {
  if (run.is_pinned && !state.showingArchivedRuns) return "置顶";
  const ts = Number(run.updated_at || run.created_at || 0) * 1000;
  if (!ts) return "更早";
  const now = new Date();
  const startToday = new Date(now.getFullYear(), now.getMonth(), now.getDate()).getTime();
  const startYesterday = startToday - 86400000;
  const start7d = startToday - 6 * 86400000;
  if (ts >= startToday) return "今天";
  if (ts >= startYesterday) return "昨天";
  if (ts >= start7d) return "7 天内";
  return "更早";
}

// Time stamps only read correctly inside their own group: "12:49" under 今天 is fine, but the
// same string under 更早 is ambiguous, so each group carries just enough date context.
function fmtRunWhen(run, group) {
  const ts = Number(run.updated_at || run.created_at || 0);
  if (!ts) return "";
  const d = new Date(ts * 1000);
  const hhmm = d.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" });
  const md = `${String(d.getMonth() + 1).padStart(2, "0")}-${String(d.getDate()).padStart(2, "0")}`;
  const ymd = `${d.getFullYear()}-${md}`;
  if (group === "昨天") return `昨天 ${hhmm}`;
  if (group === "7 天内") return `${md} ${hhmm}`;
  if (group === "更早") return ymd;
  // 今天 / 置顶 / 未知分组：按实际日期补齐，避免跨天时只剩一个时间点。
  const now = new Date();
  const startToday = new Date(now.getFullYear(), now.getMonth(), now.getDate()).getTime();
  if (ts >= startToday) return hhmm;
  if (ts >= startToday - 86400000) return `昨天 ${hhmm}`;
  if (ts >= startToday - 6 * 86400000) return `${md} ${hhmm}`;
  if (d.getFullYear() === now.getFullYear()) return `${md} ${hhmm}`;
  return ymd;
}

const RUN_STATE_LABELS = {
  running: "执行中",
  waiting_for_human: "等待人工",
  completed: "已完成",
  stopped: "已停止",
  error: "异常",
};

function describeRunSub(run, group) {
  const t = fmtRunWhen(run, group);
  const status = run.status || "";
  // Repeating "已完成" on every finished row buries the rows that actually need attention.
  if (status === "completed" || status === "stopped" || !status) return t || RUN_STATE_LABELS[status] || "就绪";
  const label = RUN_STATE_LABELS[status] || status;
  return t ? `${label} · ${t}` : label;
}

function sessStatusClass(status) {
  if (status === "running") return "running";
  if (status === "waiting_for_human") return "waiting";
  if (status === "completed") return "done";
  if (status === "error") return "error";
  return "";
}

const PIN_SVG = `<span class="sess-pin" title="已置顶"><svg width="11" height="11" viewBox="0 0 24 24" fill="currentColor"><path d="M16 3a1 1 0 0 1 .7 1.7l-1.8 1.8 1.6 4.8 2.2 2.2a1 1 0 0 1-.7 1.7H13v6a1 1 0 1 1-2 0v-6H6a1 1 0 0 1-.7-1.7l2.2-2.2 1.6-4.8-1.8-1.8A1 1 0 0 1 8 3h8Z"/></svg></span>`;
const FOLDER_CHEV_SVG = `<svg class="folder-chev" width="11" height="11" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2"><path d="m9 6 6 6-6 6"/></svg>`;
const SIDE_FOLDER_SVG = `<svg class="folder-ico" width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8"><path d="M3 7a2 2 0 0 1 2-2h4l2 2h8a2 2 0 0 1 2 2v8a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2Z"/></svg>`;

function renderSessItemHtml(r, group = "") {
  if (state.renamingRunId === r.id) {
    return `
      <div class="sess active" data-run-id="${esc(r.id)}">
        <input type="text" class="sess-rename-input" data-rename-input="${esc(r.id)}" value="${esc(r.title)}" maxlength="120" />
      </div>`;
  }
  const cls = [
    "sess",
    sessStatusClass(r.status),
    r.id === state.currentRunId ? "active" : "",
    state.contextMenuRunId === r.id ? "menu-open" : "",
  ]
    .filter(Boolean)
    .join(" ");
  return `
    <div class="${cls}" draggable="true" data-run-id="${esc(r.id)}" data-load-run="${esc(r.id)}" title="${esc(r.title)}（双击重命名，拖拽或右键移入目录）">
      <i class="sess-dot"></i>
      <div class="sess-main">
        <div class="sess-title">${r.is_pinned ? PIN_SVG : ""}<span class="sess-title-text">${esc(r.title)}</span></div>
        <div class="sess-sub">${esc(describeRunSub(r, group || classifyRunGroup(r)))}</div>
      </div>
      <button type="button" class="sess-more" data-menu-run="${esc(r.id)}" aria-label="更多操作">⋯</button>
    </div>`;
}

function renderRecentRunsList() {
  const runs = state.runsList || [];
  const folders = state.foldersList || [];
  const showFolders = !state.showingArchivedRuns && folders.length > 0;
  const searching = Boolean(state.runSearchQuery.trim());

  $("btnShowActiveRuns").classList.toggle("active", !state.showingArchivedRuns);
  $("btnShowArchivedRuns").classList.toggle("active", state.showingArchivedRuns);
  const archivedCount = $("sideArchivedCount");
  if (archivedCount) archivedCount.textContent = String(state.runCounts.archived || 0);
  const activeCount = $("sideActiveCount");
  if (activeCount) activeCount.textContent = String(state.runCounts.active || 0);
  $("btnNewFolder").classList.toggle("hidden", state.showingArchivedRuns);
  syncSidebarStrip();

  if (!runs.length && !showFolders) {
    const emptyLabel = searching
      ? "未找到匹配的会话"
      : state.showingArchivedRuns
        ? "暂无已归档会话"
        : "暂无历史会话";
    $("recentRunsList").innerHTML = `<div class="side-empty">${emptyLabel}</div>`;
    return;
  }

  const html = [];
  const validFolderIds = new Set(folders.map((f) => f.id));
  const folderRunsMap = new Map();
  const ungroupedRuns = [];

  if (showFolders) {
    runs.forEach((r) => {
      if (r.folder_id && validFolderIds.has(r.folder_id)) {
        if (!folderRunsMap.has(r.folder_id)) folderRunsMap.set(r.folder_id, []);
        folderRunsMap.get(r.folder_id).push(r);
      } else {
        ungroupedRuns.push(r);
      }
    });

    const visibleFolders = searching
      ? folders.filter((f) => (folderRunsMap.get(f.id) || []).length > 0 || f.name.toLowerCase().includes(state.runSearchQuery.trim().toLowerCase()))
      : folders;

    if (visibleFolders.length) {
      html.push(`<div class="group-label">目录 <span>${visibleFolders.length}</span></div>`);
      visibleFolders.forEach((f) => {
        const fRuns = folderRunsMap.get(f.id) || [];
        const isOpen = searching ? fRuns.length > 0 : state.expandedFolders.has(f.id);
        const isMenuOpen = state.contextMenuFolderId === f.id;
        if (state.renamingFolderId === f.id) {
          html.push(`
            <div class="folder-block ${isOpen ? "open" : ""}" data-folder-id="${esc(f.id)}">
              <div class="folder-h" data-folder-header="${esc(f.id)}">
                ${FOLDER_CHEV_SVG}${SIDE_FOLDER_SVG}
                <input type="text" class="sess-rename-input" data-rename-folder-input="${esc(f.id)}" value="${esc(f.name)}" maxlength="60" />
              </div>
            </div>`);
          return;
        }
        html.push(`
          <div class="folder-block ${isOpen ? "open" : ""}" data-folder-id="${esc(f.id)}">
            <div class="folder-h ${isMenuOpen ? "menu-open" : ""}" data-folder-header="${esc(f.id)}" title="${esc(f.name)}（点击展开/收起，双击重命名，拖拽会话至此）">
              ${FOLDER_CHEV_SVG}
              ${SIDE_FOLDER_SVG}
              <span class="folder-name">${esc(f.name)}</span>
              <span class="folder-cnt">${fRuns.length}</span>
              <span class="folder-ops">
                <button type="button" class="folder-op-btn" data-new-in-folder="${esc(f.id)}" title="在此目录新建任务">＋</button>
                <button type="button" class="folder-op-btn" data-menu-folder="${esc(f.id)}" title="目录操作">⋯</button>
              </span>
            </div>
            <div class="folder-body">
              ${fRuns.length ? fRuns.map((r) => renderSessItemHtml(r, classifyRunGroup(r))).join("") : `<div class="folder-empty">拖拽或右键会话移入此目录</div>`}
            </div>
          </div>`);
      });
    }
  } else {
    runs.forEach((r) => ungroupedRuns.push(r));
  }

  const groupOrder = ["置顶", "今天", "昨天", "7 天内", "更早"];
  const grouped = new Map();
  ungroupedRuns.forEach((r) => {
    const g = classifyRunGroup(r);
    if (!grouped.has(g)) grouped.set(g, []);
    grouped.get(g).push(r);
  });

  const ungroupedHtml = [];
  groupOrder.forEach((g) => {
    const items = grouped.get(g);
    if (!items || !items.length) return;
    ungroupedHtml.push(`<div class="group-label">${g} <span>${items.length}</span></div>`);
    items.forEach((r) => ungroupedHtml.push(renderSessItemHtml(r, g)));
  });

  if (ungroupedHtml.length) {
    html.push(`<div class="ungrouped-drop" data-ungrouped-drop="1">${ungroupedHtml.join("")}</div>`);
  } else if (showFolders) {
    html.push(`<div class="ungrouped-drop" data-ungrouped-drop="1"><div class="side-empty">拖拽会话到此处移出目录</div></div>`);
  } else {
    html.push(`<div class="side-empty">未找到匹配的会话</div>`);
  }

  $("recentRunsList").innerHTML = html.join("");

  if (state.renamingFolderId) {
    const finp = $("recentRunsList").querySelector("[data-rename-folder-input]");
    if (finp) {
      const targetFid = finp.dataset.renameFolderInput;
      const origFolder = folders.find((item) => item.id === targetFid);
      const origName = origFolder ? origFolder.name : "";
      let finished = false;
      const finish = async (save) => {
        if (finished) return;
        finished = true;
        const nextName = finp.value.trim();
        state.renamingFolderId = "";
        if (save && nextName && nextName !== origName) {
          try {
            await api(`/api/agent/folders/${encodeURIComponent(targetFid)}`, {
              method: "PATCH",
              body: { name: nextName },
            });
            toast("目录已重命名");
            await refreshRecentRuns();
          } catch (err) {
            toast(err.message, true);
            renderRecentRunsList();
          }
        } else {
          renderRecentRunsList();
        }
      };
      finp.focus();
      finp.select();
      finp.addEventListener("keydown", (ev) => {
        if (ev.isComposing || ev.keyCode === 229) return;
        if (ev.key === "Enter") {
          ev.preventDefault();
          finish(true);
        } else if (ev.key === "Escape") {
          ev.preventDefault();
          finish(false);
        }
      });
      finp.addEventListener("blur", () => finish(true));
    }
  }

  if (state.renamingRunId) {
    const inp = $("recentRunsList").querySelector("[data-rename-input]");
    if (inp) {
      const targetId = inp.dataset.renameInput;
      const origRun = runs.find((item) => item.id === targetId);
      const origTitle = origRun ? origRun.title : "";
      let finished = false;
      const finish = async (save) => {
        if (finished) return;
        finished = true;
        const nextTitle = inp.value.trim();
        state.renamingRunId = "";
        if (save && nextTitle && nextTitle !== origTitle) {
          await patchRunMeta(targetId, { title: nextTitle }, "会话已重命名");
        } else {
          renderRecentRunsList();
        }
      };
      inp.focus();
      inp.select();
      inp.addEventListener("keydown", (ev) => {
        if (ev.isComposing || ev.keyCode === 229) return;
        if (ev.key === "Enter") {
          ev.preventDefault();
          finish(true);
        } else if (ev.key === "Escape") {
          ev.preventDefault();
          finish(false);
        }
      });
      inp.addEventListener("blur", () => finish(true));
    }
  }
}

function startSidebarRunRename(runId) {
  closeRunContextMenu();
  state.renamingRunId = runId;
  renderRecentRunsList();
}

async function refreshRecentRuns() {
  if (paneFrame) return paneFrame.refreshList();
  try {
    const qs = new URLSearchParams({
      archived: state.showingArchivedRuns ? "true" : "false",
      limit: "60",
    });
    if (state.runSearchQuery.trim()) {
      qs.set("search", state.runSearchQuery.trim());
    }
    const data = await api(`/api/agent/runs?${qs.toString()}`);
    state.runsList = data.runs || [];
    state.foldersList = data.folders || [];
    state.runCounts = data.counts || { active: 0, archived: 0, pinned: 0 };
    for (const frame of chatPanes) frame.updateChatList?.(state.runsList);
    if (state.currentRunId) {
      const currentInList = state.runsList.find((r) => r.id === state.currentRunId);
      if (currentInList) updateActiveRunHeaderMeta(currentInList);
    } else if (state.pendingFolderId) {
      updateActiveRunHeaderMeta();
    }
    renderRecentRunsList();
  } catch (_) {}
}

$("btnShowActiveRuns").addEventListener("click", () => {
  if (!state.showingArchivedRuns) return;
  closeRunContextMenu();
  closeFolderContextMenu();
  state.renamingRunId = "";
  state.renamingFolderId = "";
  state.showingArchivedRuns = false;
  refreshRecentRuns();
});

$("btnShowArchivedRuns").addEventListener("click", () => {
  if (state.showingArchivedRuns) return;
  closeRunContextMenu();
  closeFolderContextMenu();
  closeNewFolderInput();
  state.renamingRunId = "";
  state.renamingFolderId = "";
  state.showingArchivedRuns = true;
  refreshRecentRuns();
});

let _runSearchTimer = null;
// Chrome's password manager and extension password managers fill plain text inputs
// regardless of `autocomplete="off"`, and they do it asynchronously — often well after
// `load`, so a one-shot cleanup misses it. Two defenses, both needed:
//   1. `readonly` until the field is focused. Autofill skips readonly inputs entirely,
//      which is the only reliable way to stop it rather than to clean up after it.
//   2. A drain interval for the first few seconds that undoes anything that still lands,
//      and drops the value from the filter state so it cannot silently filter the list.
(function hardenFilterInputs() {
  const fields = ["recentSearchInput", "mailSearchInput", "mailKeywordInput", "mailQueryAddress", "cmdIn"];

  fields.forEach((id) => {
    const el = $(id);
    if (!el) return;
    el.setAttribute("readonly", "readonly");
    const unlock = () => {
      el.removeAttribute("readonly");
      el.dataset.userTyped = "1";
    };
    el.addEventListener("focus", unlock, { once: true });
    el.addEventListener("pointerdown", unlock, { once: true });
    el.addEventListener("keydown", unlock, { once: true });
  });

  const syncSearchState = () => {
    const el = $("recentSearchInput");
    if (el && !el.dataset.userTyped) state.runSearchQuery = "";
  };

  const drain = () => {
    fields.forEach((id) => {
      const el = $(id);
      if (el && el.value && !el.dataset.userTyped) el.value = "";
    });
    syncSearchState();
  };

  drain();
  setTimeout(drain, 120);
  window.addEventListener("load", () => setTimeout(drain, 300));

  let ticks = 0;
  const timer = setInterval(() => {
    ticks += 1;
    drain();
    if (ticks >= 15) clearInterval(timer);
  }, 400);
})();

$("recentSearchInput").addEventListener("input", () => {
  state.runSearchQuery = $("recentSearchInput").value;
  clearTimeout(_runSearchTimer);
  _runSearchTimer = setTimeout(() => refreshRecentRuns(), 160);
});

$("recentRunsList").addEventListener("click", (e) => {
  if (e.target.closest("[data-rename-input]") || e.target.closest("[data-rename-folder-input]")) return;

  const newInFolderBtn = e.target.closest("[data-new-in-folder]");
  if (newInFolderBtn) {
    e.stopPropagation();
    const fid = newInFolderBtn.dataset.newInFolder;
    if (!fid) return;
    state.expandedFolders.add(fid);
    saveExpandedFolders();
    resetToEmptyWorkspace(fid);
    switchView("workspace");
    renderRecentRunsList();
    $("agentPromptInput").focus();
    return;
  }

  const folderMenuBtn = e.target.closest("[data-menu-folder]");
  if (folderMenuBtn) {
    e.stopPropagation();
    const fid = folderMenuBtn.dataset.menuFolder;
    if (!fid) return;
    if (state.contextMenuFolderId === fid && !$("folderContextMenu").classList.contains("hidden")) {
      closeFolderContextMenu();
      return;
    }
    const rect = folderMenuBtn.getBoundingClientRect();
    openFolderContextMenu(fid, rect.right - 8, rect.bottom + 4);
    return;
  }

  const folderHeader = e.target.closest("[data-folder-header]");
  if (folderHeader) {
    const fid = folderHeader.dataset.folderHeader;
    if (!fid) return;
    closeFolderContextMenu();
    if (state.expandedFolders.has(fid)) state.expandedFolders.delete(fid);
    else state.expandedFolders.add(fid);
    saveExpandedFolders();
    renderRecentRunsList();
    return;
  }

  const menuBtn = e.target.closest("[data-menu-run]");
  if (menuBtn) {
    e.stopPropagation();
    const rid = menuBtn.dataset.menuRun;
    if (!rid) return;
    if (state.contextMenuRunId === rid && !$("runContextMenu").classList.contains("hidden")) {
      closeRunContextMenu();
      return;
    }
    const rect = menuBtn.getBoundingClientRect();
    openRunContextMenu(rid, rect.right - 8, rect.bottom + 4);
    return;
  }

  const row = e.target.closest("[data-load-run]");
  if (row && row.dataset.loadRun) {
    closeRunContextMenu();
    closeFolderContextMenu();
    window.loadRun(row.dataset.loadRun);
  }
});

$("recentRunsList").addEventListener("dblclick", (e) => {
  if (e.target.closest("[data-menu-run]") || e.target.closest("[data-rename-input]") || e.target.closest("[data-rename-folder-input]") || e.target.closest(".folder-op-btn")) return;
  const folderHeader = e.target.closest("[data-folder-header]");
  if (folderHeader && folderHeader.dataset.folderHeader) {
    e.preventDefault();
    e.stopPropagation();
    state.renamingFolderId = folderHeader.dataset.folderHeader;
    renderRecentRunsList();
    return;
  }
  const row = e.target.closest("[data-load-run]");
  if (row && row.dataset.loadRun) {
    e.preventDefault();
    e.stopPropagation();
    startSidebarRunRename(row.dataset.loadRun);
  }
});

$("recentRunsList").addEventListener("contextmenu", (e) => {
  if (e.target.closest("[data-rename-input]") || e.target.closest("[data-rename-folder-input]")) return;
  const folderHeader = e.target.closest("[data-folder-header]");
  if (folderHeader && folderHeader.dataset.folderHeader) {
    e.preventDefault();
    openFolderContextMenu(folderHeader.dataset.folderHeader, e.clientX, e.clientY);
    return;
  }
  const row = e.target.closest("[data-run-id]");
  if (!row || !row.dataset.runId) return;
  e.preventDefault();
  openRunContextMenu(row.dataset.runId, e.clientX, e.clientY);
});

// Drag & Drop conversations into/out of folders
$("recentRunsList").addEventListener("dragstart", (e) => {
  const row = e.target.closest(".sess[data-run-id]");
  if (!row) return;
  state.draggingRunId = row.dataset.runId || "";
  row.classList.add("dragging");
  if (e.dataTransfer) {
    e.dataTransfer.effectAllowed = "move";
    e.dataTransfer.setData("text/plain", state.draggingRunId);
  }
});

$("recentRunsList").addEventListener("dragend", () => {
  state.draggingRunId = "";
  document.querySelectorAll("#recentRunsList .dragging, #recentRunsList .drag-over").forEach((el) => {
    el.classList.remove("dragging", "drag-over");
  });
});

$("recentRunsList").addEventListener("dragover", (e) => {
  if (!state.draggingRunId) return;
  const folderEl = e.target.closest(".folder-block[data-folder-id]");
  const ungroupedEl = e.target.closest("[data-ungrouped-drop]");
  if (!folderEl && !ungroupedEl) return;
  e.preventDefault();
  if (e.dataTransfer) e.dataTransfer.dropEffect = "move";
  document.querySelectorAll("#recentRunsList .drag-over").forEach((el) => {
    if (el !== folderEl && el !== ungroupedEl) el.classList.remove("drag-over");
  });
  (folderEl || ungroupedEl).classList.add("drag-over");
});

$("recentRunsList").addEventListener("drop", async (e) => {
  const rid = state.draggingRunId || e.dataTransfer?.getData("text/plain") || "";
  document.querySelectorAll("#recentRunsList .dragging, #recentRunsList .drag-over").forEach((el) => {
    el.classList.remove("dragging", "drag-over");
  });
  state.draggingRunId = "";
  if (!rid) return;

  const folderEl = e.target.closest(".folder-block[data-folder-id]");
  const ungroupedEl = e.target.closest("[data-ungrouped-drop]");
  if (!folderEl && !ungroupedEl) return;
  e.preventDefault();

  const targetFid = folderEl ? folderEl.dataset.folderId || "" : "";
  const curRun = state.runsList.find((r) => r.id === rid);
  if (curRun && (curRun.folder_id || "") === targetFid) return;

  if (targetFid) {
    state.expandedFolders.add(targetFid);
    saveExpandedFolders();
  }
  const fname = getFolderNameById(targetFid);
  await patchRunMeta(rid, { folder_id: targetFid }, targetFid ? `已移入目录「${fname}」` : "已移出目录");
});

$("recentRunsList").addEventListener("scroll", () => {
  if (state.contextMenuRunId) closeRunContextMenu();
  if (state.contextMenuFolderId) closeFolderContextMenu();
});

$("ctxRunRename").addEventListener("click", () => {
  const rid = state.contextMenuRunId;
  if (rid) startSidebarRunRename(rid);
});

$("ctxRunAutoTitle").addEventListener("click", async () => {
  const rid = state.contextMenuRunId;
  closeRunContextMenu();
  if (!rid) return;
  toast("正在为会话生成名称…");
  try {
    const res = await api(`/api/agent/runs/${encodeURIComponent(rid)}/auto-title`, {
      method: "POST",
      body: { provider_id: $("studioProviderSelect").value || "" },
    });
    const updated = res.run;
    if (updated && updated.title) {
      applyRunMetaUpdate({ run_id: rid, title: updated.title });
      toast(`已自动命名：${updated.title}`);
      await refreshRecentRuns();
    }
  } catch (e) {
    toast(e.message, true);
  }
});

$("ctxRunPin").addEventListener("click", async () => {
  const rid = state.contextMenuRunId;
  const target = state.runsList.find((r) => r.id === rid);
  closeRunContextMenu();
  if (!target) return;
  const nextPinned = !target.is_pinned;
  const msg = nextPinned ? (target.is_archived ? "已取消归档并置顶" : "会话已置顶") : "已取消置顶";
  await patchRunMeta(rid, { is_pinned: nextPinned }, msg);
});

$("ctxRunArchive").addEventListener("click", async () => {
  const rid = state.contextMenuRunId;
  const target = state.runsList.find((r) => r.id === rid);
  closeRunContextMenu();
  if (!target) return;
  const nextArchived = !target.is_archived;
  await patchRunMeta(rid, { is_archived: nextArchived }, nextArchived ? "会话已归档" : "已恢复至最近会话");
});

$("ctxRunCopyId").addEventListener("click", async () => {
  const rid = state.contextMenuRunId;
  closeRunContextMenu();
  if (!rid) return;
  await copyText(rid);
  toast(`已复制会话 ID：${rid}`);
});

$("ctxRunDelete").addEventListener("click", async () => {
  const rid = state.contextMenuRunId;
  closeRunContextMenu();
  if (rid) await deleteConversationRun(rid);
});

document.addEventListener("click", (e) => {
  if (state.contextMenuRunId && !e.target.closest("#runContextMenu") && !e.target.closest("[data-menu-run]")) {
    closeRunContextMenu();
  }
  if (state.contextMenuFolderId && !e.target.closest("#folderContextMenu") && !e.target.closest("[data-menu-folder]")) {
    closeFolderContextMenu();
  }
});

window.addEventListener("resize", () => {
  if (state.contextMenuRunId) closeRunContextMenu();
  if (state.contextMenuFolderId) closeFolderContextMenu();
});

// Active Thread Header Inline Rename & Quick Unarchive
function startActiveHeaderRename() {
  if (!state.currentRunId) return;
  const titleEl = $("activeRunTitle");
  const inputEl = $("activeRunTitleInput");
  const origTitle = titleEl.textContent || "";
  titleEl.classList.add("hidden");
  $("btnRenameActiveRun").classList.add("hidden");
  inputEl.value = origTitle;
  inputEl.classList.remove("hidden");
  inputEl.focus();
  inputEl.select();

  let done = false;
  const finish = async (save) => {
    if (done) return;
    done = true;
    inputEl.removeEventListener("keydown", onKey);
    inputEl.removeEventListener("blur", onBlur);
    const nextTitle = inputEl.value.trim();
    inputEl.classList.add("hidden");
    titleEl.classList.remove("hidden");
    if (state.currentRunId) $("btnRenameActiveRun").classList.remove("hidden");
    if (save && nextTitle && nextTitle !== origTitle && state.currentRunId) {
      titleEl.textContent = nextTitle;
      await patchRunMeta(state.currentRunId, { title: nextTitle }, "会话已重命名");
    }
  };
  function onKey(ev) {
    if (ev.isComposing || ev.keyCode === 229) return;
    if (ev.key === "Enter") {
      ev.preventDefault();
      finish(true);
    } else if (ev.key === "Escape") {
      ev.preventDefault();
      finish(false);
    }
  }
  function onBlur() {
    finish(true);
  }
  inputEl.addEventListener("keydown", onKey);
  inputEl.addEventListener("blur", onBlur);
}

$("btnRenameActiveRun").addEventListener("click", startActiveHeaderRename);
$("activeRunTitle").addEventListener("dblclick", startActiveHeaderRename);
$("activeRunArchivedBadge").addEventListener("click", async () => {
  if (!state.currentRunId) return;
  await patchRunMeta(state.currentRunId, { is_archived: false }, "已恢复至最近会话");
});

window.loadRun = async (rid) => {
  if (state.runRequest && state.currentRunId === rid) return;
  state.currentRunId = rid;
  syncChatWindowUrl();
  resetChatState();
  syncActiveSessionBrowserState();
  switchView("workspace");
  const selected = state.runsList.find((run) => run.id === rid);
  updateActiveRunHeaderMeta(selected || { title: "加载中…", is_pinned: false, is_archived: false, folder_id: "" });
  $("recentRunsList").querySelectorAll("[data-run-id]").forEach((row) => {
    row.classList.toggle("active", row.dataset.runId === rid);
  });
  $("chatStream").replaceChildren();
  $("btnStopRun").classList.add("hidden");
  setRunStatePill(selected?.status || "idle");
  setComposerStatus("", "正在加载会话…");

  const request = new AbortController();
  state.runRequest = request;
  let data;
  try {
    data = await api(`/api/agent/runs/${encodeURIComponent(rid)}`, { signal: request.signal });
    if (request.signal.aborted || state.currentRunId !== rid) return;
    replayRun(rid, data);
  } catch (e) {
    if (request.signal.aborted) return;
    setComposerStatus("err", "会话加载失败，请重新点击会话");
    toast(e.message, true);
    return;
  } finally {
    if (state.runRequest === request) {
      state.runRequest = null;
      state.bufferedRunEvents = [];
    }
  }
  updateThreadSubbar();
  maybeScrollChat(true, "instant");
  if (!selected || selected.status !== data.status || selected.title !== data.title) refreshRecentRuns();
};

function replayRun(rid, data) {
  updateActiveRunHeaderMeta({
    title: data.title,
    is_pinned: Boolean(data.is_pinned),
    is_archived: Boolean(data.is_archived),
    folder_id: String(data.folder_id || ""),
  });
  const replayed = data.events || [];
  let lastReplayedTs = 0;
  replayed.forEach((ev) => {
    if (ev && ev.ts) lastReplayedTs = Math.max(lastReplayedTs, Number(ev.ts) || 0);
    renderAgentEvent(ev, true);
  });
  state.runStats.running = data.status === "running";
  // Usage is persisted with the run, so a reopened session shows its cumulative cost even
  // when the `usage` events have already scrolled out of the retained event window.
  if (data.usage && typeof data.usage === "object") state.runStats.usage = data.usage;
  if (data.status !== "running") {
    if (state.activeAssistantTurn) hideTurnThinking(state.activeAssistantTurn);
    $("btnStopRun").classList.add("hidden");
    if (data.status !== "waiting_for_human") {
      exitHitlWaiting();
    }
    setRunStatePill(data.status || "idle");
    const stLabels = {
      completed: "就绪 · 任务已完成",
      stopped: "已停止",
      error: "执行异常中止",
      waiting_for_human: "等待人工 · 页面交互",
    };
    const dotCls = data.status === "completed" ? "ok" : data.status === "waiting_for_human" ? "warn" : data.status === "error" ? "err" : "";
    setComposerStatus(dotCls, stLabels[data.status] || `状态：${data.status}`);
  } else {
    $("btnStopRun").classList.remove("hidden");
    setRunStatePill("running");
    setComposerStatus("ok", "任务执行中…");
  }

  // Flush any live WebSocket events for THIS run that arrived while history was fetching
  const coalesced = [];
  state.bufferedRunEvents.forEach((ev) => {
    if (!ev || ev.run_id !== rid) return;
    const isDelta = ev.kind === "assistant_delta" || ev.kind === "reasoning_delta";
    if (!isDelta && (Number(ev.ts) || 0) <= lastReplayedTs) return;
    const prev = coalesced[coalesced.length - 1];
    if (
      isDelta && prev && prev.kind === ev.kind && prev.msg_id === ev.msg_id
    ) {
      prev.delta = (prev.delta || "") + (ev.delta || "");
      prev.ts = ev.ts;
      return;
    }
    coalesced.push({ ...ev });
  });
  coalesced.forEach((ev) => applyAgentEvent(ev, false));
}

// --- View 4 Tab 2: Multi-Protocol Custom Proxy Pool ---
$("btnOpenProxyModal").addEventListener("click", () => $("proxyModal").classList.remove("hidden"));

$("proxyFileInput").addEventListener("change", async (e) => {
  const file = e.target.files?.[0];
  if (!file) return;
  $("proxyImportText").value = await file.text();
  e.target.value = "";
});

async function refreshProxies() {
  try {
    const data = await api("/api/proxies");
    const slots = data.slots || [];
    const s1 = slots.find((s) => s.slot_id === 1);
    const pxs = data.proxies || [];
    const activeCnt = pxs.filter((p) => p.status === "active").length;

    if (s1 && s1.mode !== "disabled") {
      const g = s1.geo_profile || {};
      $("proxyDot").className = "rail-dot ok";
      $("proxyVal").textContent = g.country_code
        ? `${g.country_code} · ${g.ip}`
        : s1.mode === "direct_egress"
          ? "直连出站"
          : `${activeCnt || pxs.length} 可用`;
      $("statActiveExitIp").textContent = g.ip || (s1.mode === "direct_egress" ? "本机直连" : s1.mode);
      $("statActiveExitGeo").textContent = g.timezone
        ? `${g.country_code || ""} · ${g.timezone} · ↑ ${fmtBytes(s1.bytes_up)} / ↓ ${fmtBytes(s1.bytes_down)}`
        : "代理通道已激活";
    } else {
      $("proxyDot").className = activeCnt > 0 ? "rail-dot ok" : "rail-dot";
      $("proxyVal").textContent = activeCnt > 0 ? `${activeCnt} 可用` : "未分配";
      $("statActiveExitIp").textContent = "未分配";
    }

    if (data.settings?.proxy_rotation_strategy) {
      $("selProxyStrategy").value = data.settings.proxy_rotation_strategy;
    }

    $("statProxyCount").textContent = pxs.length ? `${activeCnt} / ${pxs.length}` : "0 节点";
    $("proxiesTableBody").innerHTML = pxs.length
      ? pxs
          .map((p) => {
            const proto = String(p.protocol || "socks5h").toLowerCase();
            const isOk = p.status === "active";
            const isErr = p.status === "error";
            const statusTag = isOk
              ? `<span class="tag ok">在线</span>`
              : isErr
                ? `<span class="tag err" title="${esc(p.last_error || "")}">异常</span>`
                : `<span class="tag">${esc(p.status || "待测")}</span>`;
            const latency = p.last_latency_ms ? `${Math.round(p.last_latency_ms)}ms` : "—";
            return `
              <tr data-proxy-row>
                <td>
                  <div class="name mono">${esc(p.label)}</div>
                  <div class="mono" style="font-size:10.5px;color:var(--tx-3);">${esc(p.masked_value)}</div>
                </td>
                <td><span class="tag">${esc(proto)}</span></td>
                <td class="mono">${esc(p.last_exit_ip || "—")}${p.last_country ? ` · ${esc(p.last_country)}` : ""}</td>
                <td class="mono">${esc(latency)}</td>
                <td>${statusTag}</td>
                <td style="text-align:right">
                  <button type="button" class="btn ghost sm" onclick="window.checkPx('${p.id}')">测活</button>
                  <button type="button" class="btn ghost sm" onclick="window.activatePx('${p.id}')">切换</button>
                  <button type="button" class="btn ghost sm" style="color:var(--err);" onclick="window.removePx('${p.id}')">删除</button>
                </td>
              </tr>`;
          })
          .join("")
      : `<tr><td colspan="6" style="color:var(--tx-3);text-align:center;padding:24px;">代理池为空，点击右上角「＋ 导入代理池」添加节点。</td></tr>`;
  } catch (_) {}
}

window.checkPx = async (id) => {
  toast("正在探测代理连通性与出口 GeoIP…");
  try {
    const r = await api(`/api/proxies/${id}/check`, { method: "POST" });
    toast(r.ok ? `节点可用：${r.geo_profile?.ip} (${r.geo_profile?.country_code})` : `不可用：${r.error}`, !r.ok);
    refreshProxies();
  } catch (e) {
    toast(e.message, true);
  }
};

window.activatePx = async (id) => {
  try {
    const r = await api("/api/proxies/allocate", { method: "POST", body: { slot_id: 1, proxy_id: id } });
    toast(`已切换至出口 ${r.slot?.geo_profile?.ip || r.slot?.mode}`);
    refreshProxies();
  } catch (e) {
    toast(e.message, true);
  }
};

window.removePx = async (id) => {
  await api(`/api/proxies/${id}`, { method: "DELETE" });
  refreshProxies();
  refreshSystemStatus();
};

$("btnRefreshProxies").addEventListener("click", refreshProxies);
$("btnImportProxies").addEventListener("click", async () => {
  const txt = $("proxyImportText").value.trim();
  if (!txt) return toast("请粘贴或选择代理列表", true);
  try {
    const r = await api("/api/proxies/import", {
      method: "POST",
      body: {
        raw_text: txt,
        default_protocol: $("proxyDefaultProtocol").value,
      },
    });
    $("proxyImportText").value = "";
    $("proxyModal").classList.add("hidden");
    const extra = r.invalid_lines?.length ? `（跳过格式不符行：${r.invalid_lines.join(",")}）` : "";
    toast(`代理池已更新：新增 ${r.added} 条${extra}`);
    refreshProxies();
    refreshSystemStatus();
  } catch (e) {
    toast(e.message, true);
  }
});

$("btnBatchCheckProxies").addEventListener("click", async () => {
  const btn = $("btnBatchCheckProxies");
  const poolTotal = $("proxiesTableBody")?.querySelectorAll("tr[data-proxy-row]").length || 0;
  btn.disabled = true;
  btn.textContent = "测活中 0/?";
  try {
    await api("/api/proxies/check-batch?limit=0&concurrency=6", { method: "POST" });
    let status = null;
    for (let i = 0; i < 1200; i += 1) {
      await new Promise((r) => setTimeout(r, 1500));
      status = await api("/api/proxies/check-batch/status");
      const done = Number(status.checked || 0);
      const total = Number(status.total || 0) || poolTotal;
      btn.textContent = `测活中 ${done}/${total || "?"}`;
      if (!status.running) break;
    }
    if (status?.error) throw new Error(status.error);
    const done = Number(status?.checked || 0);
    const total = Number(status?.total || done) || poolTotal;
    toast(
      done < poolTotal || done < total
        ? `批量测活完成：已测 ${done}/${Math.max(total, poolTotal)} · 可用 ${status?.ok_count || 0} · 失败 ${status?.fail_count || 0}`
        : `批量测活完成：共 ${done} 个 · 可用 ${status?.ok_count || 0} · 失败 ${status?.fail_count || 0}`,
    );
    refreshProxies();
  } catch (e) {
    toast(e.message, true);
  } finally {
    btn.disabled = false;
    btn.textContent = "批量测活";
  }
});

$("btnClearFailedProxies").addEventListener("click", async () => {
  const r = await api("/api/proxies/clear", { method: "POST", body: { only_failed: true } });
  toast(`已清理 ${r.removed} 条失效代理`);
  refreshProxies();
  refreshSystemStatus();
});

$("btnRotateSlot1").addEventListener("click", async () => {
  try {
    const r = await api("/api/proxies/allocate", { method: "POST", body: { slot_id: 1 } });
    toast(`已按策略切换出口：${r.slot?.geo_profile?.ip || r.slot?.mode}`);
    refreshProxies();
  } catch (e) {
    toast(e.message, true);
  }
});

$("selProxyStrategy").addEventListener("change", () =>
  api("/api/system/settings", { method: "PUT", body: { proxy_rotation_strategy: $("selProxyStrategy").value } })
);
$("chkDirectFallback").addEventListener("change", () =>
  api("/api/system/settings", { method: "PUT", body: { allow_direct_egress_fallback: $("chkDirectFallback").checked } })
);
$("chkBlockMedia").addEventListener("change", () =>
  api("/api/system/settings", { method: "PUT", body: { block_heavy_media_default: $("chkBlockMedia").checked } })
);

// --- View 3: Built-in Dual-Mailbox Manager ---
function stripUntrustedTags(s) {
  return String(s ?? "")
    .replace(/^<UNTRUSTED_EMAIL_DATA>\s*/i, "")
    .replace(/\s*<\/UNTRUSTED_EMAIL_DATA>$/i, "")
    .trim();
}

function describeMailboxKind(acc) {
  const k = acc.kind || "";
  if (k === "microsoft") return { tag: "MS", desc: "Outlook · OAuth2 · 就绪" };
  if (k === "icloud_imap") {
    const sub = acc.master_email && acc.master_email !== acc.email ? `iCloud 隐藏邮箱 · 主账号 ${acc.master_email}` : "iCloud IMAP · 应用专用密码";
    return { tag: "iCloud", desc: sub };
  }
  if (k === "icloud_pickup") return { tag: "iCloud", desc: "iCloud · 固定取件链接" };
  if (k === "icloud_prime") return { tag: "iCloud", desc: `iCloud Prime · ${acc.master_email || "隐藏邮箱"}` };
  return { tag: "Mail", desc: acc.label || acc.source || "托管邮箱" };
}

async function refreshMailAccounts() {
  try {
    const q = $("mailSearchInput").value.trim();
    const src = state.mailSourceFilter;
    const r = await api(`/api/mail/accounts?search=${encodeURIComponent(q)}&source=${encodeURIComponent(src)}&limit=150`);
    const counts = r.counts || { total: 0, microsoft: 0, icloud: 0 };
    state.icloudMasters = r.icloud_masters || [];

    $("mailTabAll").textContent = `全部 ${counts.total.toLocaleString()}`;
    $("mailTabMs").textContent = `Hotmail ${counts.microsoft.toLocaleString()}`;
    $("mailTabIcloud").textContent = `iCloud ${counts.icloud.toLocaleString()}`;
    $("mailDot").className = `rail-dot ${counts.total > 0 ? "ok" : ""}`;
    $("mailVal").textContent = `${counts.total.toLocaleString()} 就绪`;

    renderSavedICloudMasters();

    const list = r.accounts || [];
    $("mailAccountsList").innerHTML = list.length
      ? list
          .map((acc) => {
            const info = describeMailboxKind(acc);
            const isSel = acc.email === state.selectedMailAddress;
            const errNote = acc.last_error ? ` · ${acc.last_error}` : "";
            const dotCls = acc.status === "invalid" || acc.status === "error" ? "err" : acc.status === "active" ? "ok" : "warn";
            return `
              <div class="acc ${isSel ? "on" : ""}" data-select-mail="${esc(acc.email)}">
                <div class="acc-main">
                  <div class="acc-top">
                    <i class="dot ${dotCls}"></i>
                    <span class="acc-addr" title="${esc(acc.email)}">${esc(acc.email)}</span>
                  </div>
                  <div class="acc-sub" title="${esc(info.desc + errNote)}">${esc(info.desc)}${esc(errNote)}</div>
                </div>
                <div class="acc-ops">
                  <button type="button" class="acc-icon-btn" data-copy-mail="${esc(acc.email)}" title="复制邮箱">复制</button>
                  <button type="button" class="acc-icon-btn del" data-del-mail="${esc(acc.email)}" title="移除邮箱">×</button>
                </div>
              </div>`;
          })
          .join("")
      : `<div class="viewer-empty">暂无邮箱记录。点击右上角「＋ 导入邮箱」可导入 Hotmail/Outlook 令牌或 iCloud 隐藏邮箱。</div>`;
  } catch (e) {
    toast(e.message, true);
  }
}

function renderSavedICloudMasters() {
  const masters = state.icloudMasters || [];
  $("mailImportMasterSelect").innerHTML =
    `<option value="">自动匹配已保存的 iCloud 主账号</option>` +
    masters.map((m) => `<option value="${esc(m.email)}">${esc(m.email)} (${esc(m.imap_host)})</option>`).join("");

  $("icMastersSavedList").innerHTML = masters.length
    ? masters
        .map(
          (m) => `
      <div class="ic-master-row">
        <span class="mono">${esc(m.email)} · ${esc(m.imap_host)}:${esc(m.imap_port)} (${esc(m.masked_password)})</span>
        <button type="button" class="btn danger sm" data-del-ic-master="${esc(m.email)}">移除</button>
      </div>`
        )
        .join("")
    : `<div style="font-size:11.5px;color:var(--tx-3);">暂未保存 iCloud IMAP 主账号。</div>`;
}

$("mailSourceFilterBar").addEventListener("click", (e) => {
  const btn = e.target.closest("[data-mail-src]");
  if (!btn) return;
  document.querySelectorAll("#mailSourceFilterBar [data-mail-src]").forEach((b) => b.classList.remove("on"));
  btn.classList.add("on");
  state.mailSourceFilter = btn.dataset.mailSrc || "";
  refreshMailAccounts();
});

$("mailSearchInput").addEventListener("input", () => {
  clearTimeout(refreshMailAccounts._t);
  refreshMailAccounts._t = setTimeout(refreshMailAccounts, 180);
});
$("btnRefreshMailList").addEventListener("click", refreshMailAccounts);

$("mailAccountsList").addEventListener("click", async (e) => {
  const copyBtn = e.target.closest("[data-copy-mail]");
  if (copyBtn) {
    e.stopPropagation();
    await copyText(copyBtn.dataset.copyMail || "");
    toast("已复制邮箱地址");
    return;
  }

  const delBtn = e.target.closest("[data-del-mail]");
  if (delBtn) {
    e.stopPropagation();
    const addr = delBtn.dataset.delMail;
    if (!addr) return;
    await api(`/api/mail/accounts/${encodeURIComponent(addr)}`, { method: "DELETE" });
    if (state.selectedMailAddress === addr) state.selectedMailAddress = "";
    toast("已移除邮箱");
    refreshMailAccounts();
    return;
  }

  const row = e.target.closest("[data-select-mail]");
  if (row && row.dataset.selectMail) {
    const addr = row.dataset.selectMail;
    state.selectedMailAddress = addr;
    $("mailQueryAddress").value = addr;
    document.querySelectorAll("#mailAccountsList .acc").forEach((el) => {
      el.classList.toggle("on", el.dataset.selectMail === addr);
    });
    fetchMailboxMessages();
  }
});

async function fetchMailboxMessages() {
  const email = $("mailQueryAddress").value.trim();
  if (!email) return toast("请选择或输入邮箱地址", true);
  const keyword = $("mailKeywordInput").value.trim();
  const top = Number($("mailTopSelect").value || 10);
  const btn = $("btnFetchMailNow");
  btn.disabled = true;
  btn.textContent = "取件中…";
  $("mailMessagesList").innerHTML = `<div class="viewer-empty">正在直连读取收件箱与垃圾箱 (${esc(email)})…</div>`;

  try {
    const r = await api("/api/mail/messages", {
      method: "POST",
      body: {
        email,
        top,
        subject_keyword: keyword,
        include_sanitized_body: true,
      },
    });
    const msgs = r.messages || [];
    $("mailMessagesList").innerHTML = msgs.length
      ? msgs
          .map((m) => {
            const isJunk = m.folder === "junkemail";
            const folderTag = isJunk ? `<span class="tag">垃圾箱</span>` : `<span class="tag a">收件箱</span>`;
            const cleanBody = stripUntrustedTags(m.sanitized_body || m.sanitized_preview);
            const otpHtml = m.primary_code
              ? `<div class="otpbar">
                   <span class="otp-code">${esc(m.primary_code)}</span>
                   <span>已自动提取验证码</span>
                   <span class="spacer"></span>
                   <button type="button" class="btn ghost sm" data-copy-otp="${esc(m.primary_code)}">复制</button>
                   ${state.hitlWaiting ? `<button type="button" class="btn primary sm" data-fill-otp="${esc(m.primary_code)}">填入会话</button>` : ""}
                 </div>`
              : "";
            const linkHtml = m.primary_link
              ? `<div class="mail-link-bar">
                   <span class="mono">验证链接：${esc(m.primary_link)}</span>
                   <button type="button" class="btn ghost sm" data-copy-link="${esc(m.primary_link)}">复制链接</button>
                 </div>`
              : "";
            return `
              <div class="msg">
                <div class="msg-h">
                  ${folderTag}
                  <span>${esc(m.from || "未知发件人")}</span>
                  <span class="spacer"></span>
                  <span class="mono">${esc(m.received_at || "")}</span>
                </div>
                <div class="msg-s">${esc(m.subject || "(无主题)")}</div>
                ${otpHtml}
                ${linkHtml}
                <pre class="msg-b">${esc(cleanBody || "(空正文)")}</pre>
              </div>`;
          })
          .join("")
      : `<div class="viewer-empty">收件箱与垃圾箱中暂未查询到匹配邮件。</div>`;
    refreshMailAccounts();
  } catch (e) {
    $("mailMessagesList").innerHTML = `<div class="turn-error-card">${esc(e.message)}</div>`;
    refreshMailAccounts();
  } finally {
    btn.disabled = false;
    btn.textContent = "立即取件";
  }
}

$("btnFetchMailNow").addEventListener("click", fetchMailboxMessages);

$("mailMessagesList").addEventListener("click", async (e) => {
  const fillBtn = e.target.closest("[data-fill-otp]");
  if (fillBtn) {
    const code = fillBtn.dataset.fillOtp || "";
    switchView("workspace");
    if (state.hitlWaiting && code) {
      await resumeHuman(code);
    } else if (code) {
      $("agentPromptInput").value = code;
      autoResizeComposer();
      $("agentPromptInput").focus();
      toast(`已填入验证码 ${code}`);
    }
    return;
  }
  const otpBtn = e.target.closest("[data-copy-otp]");
  if (otpBtn) {
    await copyText(otpBtn.dataset.copyOtp || "");
    toast(`已复制验证码：${otpBtn.dataset.copyOtp}`);
    return;
  }
  const linkBtn = e.target.closest("[data-copy-link]");
  if (linkBtn) {
    await copyText(linkBtn.dataset.copyLink || "");
    toast("已复制验证链接");
  }
});

// Mail Import Modal
$("btnOpenMailImportModal").addEventListener("click", () => {
  renderSavedICloudMasters();
  $("mailImportModal").classList.remove("hidden");
});

$("mailFileInput").addEventListener("change", async (e) => {
  const file = e.target.files?.[0];
  if (!file) return;
  $("mailImportText").value = await file.text();
  e.target.value = "";
});

$("btnConfirmMailImport").addEventListener("click", async () => {
  const txt = $("mailImportText").value.trim();
  if (!txt) return toast("请粘贴或选择邮箱记录", true);
  try {
    const r = await api("/api/mail/import", {
      method: "POST",
      body: {
        raw_text: txt,
        icloud_master_email: $("mailImportMasterSelect").value,
      },
    });
    $("mailImportText").value = "";
    $("mailImportModal").classList.add("hidden");
    const extra = r.invalid_lines?.length ? `（跳过未识别行：${r.invalid_lines.join(",")}）` : "";
    toast(`成功导入/更新 ${r.imported} 个邮箱${extra}`);
    refreshMailAccounts();
  } catch (e) {
    toast(e.message, true);
  }
});

// iCloud Master & Optional Prime Modal
$("btnOpenICloudConfigModal").addEventListener("click", () => {
  renderSavedICloudMasters();
  $("icloudConfigModal").classList.remove("hidden");
});

$("btnSaveICloudMaster").addEventListener("click", async () => {
  const email = $("icMasterEmail").value.trim();
  const appPwd = $("icMasterPwd").value.trim();
  const host = $("icMasterHost").value.trim() || "imap.mail.me.com";
  if (!email) return toast("请填写 iCloud 主邮箱地址", true);
  try {
    await api("/api/mail/icloud/masters", {
      method: "POST",
      body: { email, app_password: appPwd, imap_host: host, imap_port: 993 },
    });
    $("icMasterEmail").value = "";
    $("icMasterPwd").value = "";
    toast("iCloud IMAP 主账号已保存");
    refreshMailAccounts();
  } catch (e) {
    toast(e.message, true);
  }
});

$("icMastersSavedList").addEventListener("click", async (e) => {
  const btn = e.target.closest("[data-del-ic-master]");
  if (!btn) return;
  await api(`/api/mail/icloud/masters/${encodeURIComponent(btn.dataset.delIcMaster)}`, { method: "DELETE" });
  toast("已移除 iCloud 主账号");
  refreshMailAccounts();
});

$("btnSaveICloudPrimeCfg").addEventListener("click", async () => {
  const url = $("icPrimeUrlInput").value.trim() || "http://127.0.0.1:8081";
  const tok = $("icPrimeTokenInput").value.trim();
  try {
    const patch = { icloud_prime_url: url };
    if (tok) patch.icloud_prime_token = tok;
    await api("/api/system/settings", { method: "PUT", body: patch });
    $("icPrimeTokenInput").value = "";
    const r = await api("/api/mail/icloud/prime/accounts");
    const accs = r.accounts || [];
    $("icPrimeAccountSelect").innerHTML = accs.length
      ? accs.map((a) => `<option value="${esc(a.id)}">${esc(a.name)} (${esc(a.email || a.id)})</option>`).join("")
      : `<option value="">未发现已配置的 Apple 账号</option>`;
    toast(`已连接 iCloud Prime（${accs.length} 个账号）`);
  } catch (e) {
    toast(e.message, true);
  }
});

$("btnSyncPrimeAliases").addEventListener("click", async () => {
  const accId = $("icPrimeAccountSelect").value;
  if (!accId) return toast("请先连接并选择 iCloud Prime 账号", true);
  try {
    const r = await api("/api/mail/icloud/prime/sync", { method: "POST", body: { account_id: accId } });
    toast(`已同步 ${r.synced} 个 iCloud 隐藏邮箱别名`);
    refreshMailAccounts();
  } catch (e) {
    toast(e.message, true);
  }
});

$("btnCreatePrimeAlias").addEventListener("click", async () => {
  const accId = $("icPrimeAccountSelect").value;
  if (!accId) return toast("请先连接并选择 iCloud Prime 账号", true);
  try {
    const r = await api("/api/mail/icloud/prime/create", {
      method: "POST",
      body: { account_id: accId, label: "jinghong" },
    });
    if (r.email) {
      await copyText(r.email);
      state.selectedMailAddress = r.email;
      $("mailQueryAddress").value = r.email;
      toast(`已生成并复制新隐藏邮箱：${r.email}`);
    }
    refreshMailAccounts();
  } catch (e) {
    toast(e.message, true);
  }
});

// --- View 4 Tab 1: AI Providers ---
$("btnOpenProviderModal").addEventListener("click", () => {
  $("provId").value = "";
  $("provName").value = "";
  $("provBaseUrl").value = "";
  $("provModel").value = "";
  $("provApiKey").value = "";
  $("provProxy").value = "";
  $("provVision").checked = false;
  $("fetchedModelsRow").classList.add("hidden");
  $("providerModal").classList.remove("hidden");
});

function renderProvidersTable() {
  $("providersTableBody").innerHTML = state.providers.length
    ? state.providers
        .map((p) => {
          const t = state.providerTestResults[p.id];
          const statusHtml = t
            ? t.ok
              ? `<span class="tag ok">延迟 ${Math.round(t.latency_ms)}ms</span>`
              : `<span class="tag err" title="${esc(t.error || "")}">连接失败</span>`
            : `<span class="tag">未测试</span>`;
          return `
            <tr>
              <td class="name">${esc(p.name)} ${p.is_default ? `<span class="tag a">默认</span>` : ""} ${p.is_vision ? `<span class="tag ok">视觉</span>` : ""}</td>
              <td><span class="tag">${esc(p.protocol)}</span></td>
              <td>
                <div class="mono" style="color:var(--tx);">${esc(p.model)}</div>
                <div class="tag" style="margin-top:3px;">${esc(p.base_url)}</div>
              </td>
              <td class="mono">${esc(p.masked_api_key || "无")}</td>
              <td>${statusHtml}</td>
              <td style="text-align:right">
                <button type="button" class="btn ghost sm" onclick="window.testProv('${p.id}')">测试</button>
                <button type="button" class="btn ghost sm" onclick="window.editProv('${p.id}')">编辑</button>
                <button type="button" class="btn ghost sm" style="color:var(--err);" onclick="window.delProv('${p.id}')">删除</button>
              </td>
            </tr>`;
        })
        .join("")
    : `<tr><td colspan="6" style="color:var(--tx-3);text-align:center;padding:24px;">暂未添加 AI 供应商，点击右上角「＋ 添加 AI 供应商」配置。</td></tr>`;
}

async function refreshProviders() {
  try {
    const r = await api("/api/providers");
    state.providers = r.providers || [];
    $("studioProviderSelect").innerHTML = state.providers.length
      ? state.providers
          .map((p) => `<option value="${esc(p.id)}" ${p.is_default ? "selected" : ""}>${esc(p.name)} · ${esc(p.model)}</option>`)
          .join("")
      : `<option value="">未配置模型</option>`;
    renderProvidersTable();
  } catch (_) {}
}

window.editProv = (id) => {
  const p = state.providers.find((x) => x.id === id);
  if (!p) return;
  $("provId").value = p.id;
  $("provName").value = p.name;
  $("provProtocol").value = p.protocol;
  $("provBaseUrl").value = p.base_url;
  $("provModel").value = p.model;
  $("provApiKey").value = "";
  $("provProxy").value = p.proxy_url || "";
  $("provDefault").checked = p.is_default;
  $("provVision").checked = !!p.is_vision;
  $("fetchedModelsRow").classList.add("hidden");
  $("providerModal").classList.remove("hidden");
};

$("btnFetchModels").addEventListener("click", async () => {
  const baseUrl = $("provBaseUrl").value.trim();
  if (!baseUrl) return toast("请先填写目标 Base URL", true);
  const btn = $("btnFetchModels");
  const origLabel = btn.textContent;
  btn.textContent = "获取中…";
  btn.disabled = true;
  try {
    const res = await api("/api/providers/fetch-models", {
      method: "POST",
      body: {
        id: $("provId").value,
        protocol: $("provProtocol").value,
        base_url: baseUrl,
        api_key: $("provApiKey").value,
        proxy_url: $("provProxy").value.trim(),
      },
    });
    const list = res.models || [];
    const sel = $("provFetchedSelect");
    sel.innerHTML =
      `<option value="">— 已从目标获取 ${list.length} 个模型，点击选择 —</option>` +
      list.map((m) => `<option value="${esc(m.id)}">${esc(m.label || m.id)}</option>`).join("");
    $("fetchedModelsRow").classList.remove("hidden");
    if (!$("provModel").value.trim() && list.length > 0) {
      $("provModel").value = list[0].id;
      sel.value = list[0].id;
    }
    toast(`成功获取 ${list.length} 个可用模型`);
  } catch (e) {
    toast(e.message, true);
  } finally {
    btn.textContent = origLabel;
    btn.disabled = false;
  }
});

$("provFetchedSelect").addEventListener("change", () => {
  const chosen = $("provFetchedSelect").value;
  if (chosen) $("provModel").value = chosen;
});

window.testProv = async (id) => {
  $("providerTestBanner").textContent = "正在验证模型连通性与 Tool Calling…";
  try {
    const r = await api(`/api/providers/${id}/test`, { method: "POST" });
    state.providerTestResults[id] = { ok: true, latency_ms: r.latency_ms };
    $("providerTestBanner").textContent = `✓ 通过 (${r.latency_ms}ms · Tool Call: ${r.tool_call_verified ? "正常" : "文本正常"})`;
    renderProvidersTable();
  } catch (e) {
    state.providerTestResults[id] = { ok: false, error: e.message };
    $("providerTestBanner").textContent = `✕ 失败：${e.message}`;
    renderProvidersTable();
  }
};

window.delProv = async (id) => {
  await api(`/api/providers/${id}`, { method: "DELETE" });
  refreshProviders();
};

$("btnSaveProvider").addEventListener("click", async () => {
  const name = $("provName").value.trim();
  const baseUrl = $("provBaseUrl").value.trim();
  const model = $("provModel").value.trim();
  if (!name || !baseUrl || !model) return toast("请填写完整供应商名称、Base URL 与模型 ID", true);
  try {
    await api("/api/providers", {
      method: "POST",
      body: {
        id: $("provId").value,
        name,
        protocol: $("provProtocol").value,
        base_url: baseUrl,
        model,
        api_key: $("provApiKey").value,
        proxy_url: $("provProxy").value.trim(),
        is_default: $("provDefault").checked,
        is_vision: $("provVision").checked,
      },
    });
    $("providerModal").classList.add("hidden");
    toast("供应商已保存");
    refreshProviders();
  } catch (e) {
    toast(e.message, true);
  }
});

// --- View 2: Workspace Explorer (Browse · Copy Sandbox Path · Safe Delete) ---
const FOLDER_SVG = `<svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8"><path d="M3 7a2 2 0 0 1 2-2h4l2 2h8a2 2 0 0 1 2 2v8a2 2 0 0 1-2 2H5a2 2 0 0 1-2-2Z"/></svg>`;
const FILE_SVG = `<svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8"><path d="M14 3H7a2 2 0 0 0-2 2v14a2 2 0 0 0 2 2h10a2 2 0 0 0 2-2V8Z"/><path d="M14 3v5h5"/></svg>`;
const UP_SVG = `<svg width="13" height="13" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8"><path d="m14 7-5 5 5 5"/></svg>`;
const COPY_PATH_SVG = `<svg width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round"><rect x="9" y="9" width="13" height="13" rx="2"/><path d="M5 15H4a2 2 0 0 1-2-2V4a2 2 0 0 1 2-2h9a2 2 0 0 1 2 2v1"/></svg>`;
const DOWNLOAD_SVG = `<svg width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round"><path d="M12 3v12"/><path d="m7 10 5 5 5-5"/><path d="M5 20h14"/></svg>`;
const TRASH_SVG = `<svg width="12" height="12" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round"><path d="M3 6h18"/><path d="M8 6V4a1 1 0 0 1 1-1h6a1 1 0 0 1 1 1v2"/><path d="M19 6l-1 14a2 2 0 0 1-2 2H8a2 2 0 0 1-2-2L5 6"/></svg>`;
const PROTECTED_SANDBOX_ROOTS = new Set(["", ".", "workspace", "tmp", "artifacts"]);

function triggerSpaceFileDownload(relPath) {
  if (!relPath) return;
  const a = document.createElement("a");
  a.href = `/api/sandbox/fs/download?path=${encodeURIComponent(relPath)}`;
  a.download = "";
  a.style.display = "none";
  document.body.appendChild(a);
  a.click();
  a.remove();
}

function resetSpaceViewer() {
  state.selectedSpaceFile = "";
  state.selectedSpaceAbsPath = "";
  state.viewerRawContent = "";
  state.viewerExt = "";
  state.viewerMdRendered = false;
  $("viewerFilePath").textContent = "未选择文件";
  $("viewerFilePath").classList.remove("clickable");
  $("viewerFileMeta").textContent = "";
  $("btnCopyFilePath").classList.add("hidden");
  $("btnDownloadSpaceFile").classList.add("hidden");
  $("btnFormatJson").classList.add("hidden");
  $("btnToggleMdPreview").classList.add("hidden");
  $("btnCopyFileContent").classList.add("hidden");
  $("btnDeleteSpaceFile").classList.add("hidden");
  $("spaceViewerBody").innerHTML = `<div class="viewer-empty">在左侧点击沙盒工作目录中的文件即可查看内容</div>`;
}

function renderSpaceBreadcrumbs(relPath) {
  const parts = String(relPath || "")
    .split("/")
    .filter(Boolean);
  const crumbs = [
    `<button type="button" class="crumb-btn ${parts.length === 0 ? "current" : ""}" data-crumb="">/sandbox</button>`,
  ];
  let acc = "";
  parts.forEach((seg, idx) => {
    acc = acc ? `${acc}/${seg}` : seg;
    const isLast = idx === parts.length - 1;
    crumbs.push(`<span class="crumb-sep">/</span>`);
    crumbs.push(
      `<button type="button" class="crumb-btn ${isLast ? "current" : ""}" data-crumb="${esc(acc)}">${esc(seg)}</button>`
    );
  });
  $("spaceBreadcrumbs").innerHTML = crumbs.join("");

  const topRoot = parts[0] || "";
  document.querySelectorAll("#spaceQuickRoots [data-root]").forEach((btn) => {
    btn.classList.toggle("on", btn.dataset.root === topRoot);
  });
}

async function browseSpaceDir(subpath = "") {
  try {
    const r = await api(`/api/sandbox/fs/list?path=${encodeURIComponent(subpath)}`);
    const rel = r.rel_path === "." ? "" : r.rel_path || "";
    state.currentSpaceDir = rel;
    renderSpaceBreadcrumbs(rel);

    const rows = [];
    if (r.parent_rel_path !== null && r.parent_rel_path !== undefined) {
      rows.push(`
        <div class="file-row">
          <button type="button" class="file" data-open-dir="${esc(r.parent_rel_path)}">
            ${UP_SVG}<span>..</span><em>上级</em>
          </button>
        </div>`);
    }

    (r.entries || []).forEach((e) => {
      const canDelete = !PROTECTED_SANDBOX_ROOTS.has(e.rel_path);
      const opsHtml = `
        <span class="file-ops">
          ${!e.is_dir ? `<button type="button" class="file-op-btn" data-download-space-path="${esc(e.rel_path)}" title="下载文件" aria-label="下载文件">${DOWNLOAD_SVG}</button>` : ""}
          <button type="button" class="file-op-btn" data-copy-space-path="${esc(e.path)}" title="复制工作区内路径" aria-label="复制工作区内路径">${COPY_PATH_SVG}</button>
          ${canDelete ? `<button type="button" class="file-op-btn del" data-delete-space-path="${esc(e.rel_path)}" data-delete-abs="${esc(e.path)}" data-delete-dir="${e.is_dir ? "1" : "0"}" title="删除" aria-label="删除">${TRASH_SVG}</button>` : ""}
        </span>`;
      if (e.is_dir) {
        rows.push(`
          <div class="file-row">
            <button type="button" class="file" data-open-dir="${esc(e.rel_path)}" title="${esc(e.path)}">
              ${FOLDER_SVG}<span>${esc(e.name)}</span><em>目录</em>
            </button>
            ${opsHtml}
          </div>`);
      } else {
        const isActive = e.rel_path === state.selectedSpaceFile;
        rows.push(`
          <div class="file-row ${isActive ? "on" : ""}" data-file-row="${esc(e.rel_path)}">
            <button type="button" class="file" data-open-file="${esc(e.rel_path)}" title="${esc(e.path)}">
              ${FILE_SVG}<span>${esc(e.name)}</span><em>${esc(fmtBytes(e.size))}</em>
            </button>
            ${opsHtml}
          </div>`);
      }
    });

    $("sandboxFilesList").innerHTML = rows.length
      ? rows.join("")
      : `<div class="side-empty">当前工作目录暂无文件</div>`;
  } catch (e) {
    toast(e.message, true);
  }
}

function renderTextFileInViewer() {
  const body = $("spaceViewerBody");
  if (state.viewerMdRendered && (state.viewerExt === ".md" || state.viewerExt === ".markdown")) {
    body.innerHTML = `<div class="prose viewer-md-prose">${renderMarkdown(state.viewerRawContent)}</div>`;
    $("btnToggleMdPreview").textContent = "查看源码";
  } else {
    const pre = document.createElement("pre");
    pre.className = "viewer-code";
    pre.textContent = state.viewerRawContent;
    body.innerHTML = "";
    body.appendChild(pre);
    $("btnToggleMdPreview").textContent = "预览排版";
  }
}

async function openSpaceFile(relPath) {
  state.selectedSpaceFile = relPath;
  document.querySelectorAll("#sandboxFilesList [data-file-row]").forEach((row) => {
    row.classList.toggle("on", row.dataset.fileRow === relPath);
  });

  try {
    const f = await api(`/api/sandbox/fs/read?path=${encodeURIComponent(relPath)}`);
    const absPath = f.path || `/sandbox/${relPath}`;
    state.selectedSpaceAbsPath = absPath;
    $("viewerFilePath").textContent = absPath;
    $("viewerFilePath").classList.add("clickable");
    const lineCount = f.kind === "text" && f.content ? f.content.split("\n").length : 0;
    const metaParts = [fmtBytes(f.size)];
    if (lineCount) metaParts.push(`${lineCount} 行`);
    if (f.kind === "binary") metaParts.push("二进制 Hex 预览");
    else if (f.truncated) metaParts.push("截断预览");
    $("viewerFileMeta").textContent = metaParts.join(" · ");

    const isJson = f.kind === "text" && (f.ext === ".json" || f.ext === ".har");
    const isMd = f.kind === "text" && (f.ext === ".md" || f.ext === ".markdown");
    $("btnCopyFilePath").classList.remove("hidden");
    $("btnDownloadSpaceFile").classList.remove("hidden");
    $("btnDeleteSpaceFile").classList.remove("hidden");
    $("btnFormatJson").classList.toggle("hidden", !isJson);
    $("btnToggleMdPreview").classList.toggle("hidden", !isMd);
    $("btnCopyFileContent").classList.toggle("hidden", f.kind === "image");

    const body = $("spaceViewerBody");
    if (f.kind === "image") {
      state.viewerRawContent = "";
      body.innerHTML = `<div class="viewer-image-wrap"><img src="${esc(f.data_url)}" alt="${esc(f.name)}" /></div>`;
      return;
    }

    state.viewerRawContent = f.content || "";
    state.viewerExt = f.ext || "";
    state.viewerMdRendered = false;
    renderTextFileInViewer();
  } catch (e) {
    toast(e.message, true);
  }
}

function updateCleanupScope() {
  const scope = $("cleanupScope").value;
  $("confirmDeletePath").textContent = scope === "both" ? "/sandbox/tmp · /sandbox/workspace" : `/sandbox/${scope}`;
  $("confirmDeleteDesc").textContent = scope === "tmp"
    ? "删除所有会话的临时脚本和过程文件，不影响工作成果、归档产物和会话历史。此操作无法撤销。"
    : "所选目录下所有文件（包括已保存的工作成果）将永久删除。保留 artifacts 和会话历史。请先下载需要的文件。";
}

$("btnCleanupSpace").onclick = () => {
  state.pendingDeleteSpace = { cleanup: true };
  $("confirmDeleteTitle").textContent = "清理工作空间";
  $("cleanupScope").value = "tmp";
  $("cleanupScope").classList.remove("hidden");
  updateCleanupScope();
  $("confirmDeleteModal").classList.remove("hidden");
};
$("cleanupScope").onchange = updateCleanupScope;

function openDeleteSpaceConfirm(relPath, absPath, isDir) {
  $("cleanupScope").classList.add("hidden");
  state.pendingDeleteSpace = { relPath, absPath: absPath || `/sandbox/${relPath}`, isDir: Boolean(isDir) };
  $("confirmDeleteTitle").textContent = isDir ? "确认删除目录" : "确认删除文件";
  $("confirmDeleteDesc").textContent = isDir
    ? "确定要递归删除沙盒工作区内的整个目录及其所有内容吗？此操作无法撤销。"
    : "确定要删除沙盒工作区内的以下文件吗？此操作无法撤销。";
  $("confirmDeletePath").textContent = state.pendingDeleteSpace.absPath;
  $("confirmDeleteModal").classList.remove("hidden");
}

function closeDeleteSpaceConfirm() {
  if ($("btnConfirmDeleteSpace").disabled) return;
  state.pendingDeleteSpace = null;
  $("confirmDeleteModal").classList.add("hidden");
}

$("btnCancelDeleteSpace").addEventListener("click", closeDeleteSpaceConfirm);
$("confirmDeleteModal").addEventListener("mousedown", (e) => {
  if (e.target === $("confirmDeleteModal")) closeDeleteSpaceConfirm();
});

$("btnConfirmDeleteSpace").addEventListener("click", async () => {
  const target = state.pendingDeleteSpace;
  if (!target) return;
  const btn = $("btnConfirmDeleteSpace");
  btn.disabled = true;
  $("cleanupScope").disabled = true;
  try {
    if (target.cleanup) {
      const scope = $("cleanupScope").value;
      const result = await api("/api/sandbox/fs/cleanup", { method: "POST", body: { scope, confirm: true } });
      btn.disabled = false;
      closeDeleteSpaceConfirm();
      toast(`已清理 ${result.removed} 个顶层文件或目录`);
      resetSpaceViewer();
      await browseSpaceDir("");
      return;
    }
    const res = await api(`/api/sandbox/fs/delete?path=${encodeURIComponent(target.relPath)}`, {
      method: "DELETE",
    });
    btn.disabled = false;
    closeDeleteSpaceConfirm();
    toast(`已删除：${res.path}`);
    if (
      state.selectedSpaceFile &&
      (state.selectedSpaceFile === target.relPath || state.selectedSpaceFile.startsWith(`${target.relPath}/`))
    ) {
      resetSpaceViewer();
    }
    await browseSpaceDir(state.currentSpaceDir);
  } catch (e) {
    toast(e.message, true);
  } finally {
    btn.disabled = false;
    $("cleanupScope").disabled = false;
  }
});

$("spaceBreadcrumbs").addEventListener("click", (e) => {
  const btn = e.target.closest("[data-crumb]");
  if (btn) browseSpaceDir(btn.dataset.crumb || "");
});

$("spaceQuickRoots").addEventListener("click", (e) => {
  const btn = e.target.closest("[data-root]");
  if (btn) browseSpaceDir(btn.dataset.root || "");
});

$("sandboxFilesList").addEventListener("click", async (e) => {
  const dlBtn = e.target.closest("[data-download-space-path]");
  if (dlBtn) {
    e.stopPropagation();
    const p = dlBtn.dataset.downloadSpacePath || "";
    if (p) triggerSpaceFileDownload(p);
    return;
  }

  const copyPathBtn = e.target.closest("[data-copy-space-path]");
  if (copyPathBtn) {
    e.stopPropagation();
    const p = copyPathBtn.dataset.copySpacePath || "";
    if (p) {
      await copyText(p);
      toast(`已复制工作区内路径：${p}`);
    }
    return;
  }

  const delBtn = e.target.closest("[data-delete-space-path]");
  if (delBtn) {
    e.stopPropagation();
    openDeleteSpaceConfirm(
      delBtn.dataset.deleteSpacePath || "",
      delBtn.dataset.deleteAbs || "",
      delBtn.dataset.deleteDir === "1"
    );
    return;
  }

  const dirBtn = e.target.closest("[data-open-dir]");
  if (dirBtn) {
    browseSpaceDir(dirBtn.dataset.openDir || "");
    return;
  }
  const fileBtn = e.target.closest("[data-open-file]");
  if (fileBtn && fileBtn.dataset.openFile) {
    openSpaceFile(fileBtn.dataset.openFile);
  }
});

$("btnSpaceRefresh").addEventListener("click", () => {
  browseSpaceDir(state.currentSpaceDir);
  if (state.selectedSpaceFile) openSpaceFile(state.selectedSpaceFile);
});

async function copySelectedSpacePath() {
  if (!state.selectedSpaceAbsPath) return;
  await copyText(state.selectedSpaceAbsPath);
  const btn = $("btnCopyFilePath");
  const orig = btn.textContent;
  btn.textContent = "已复制路径 ✓";
  toast(`已复制工作区内路径：${state.selectedSpaceAbsPath}`);
  setTimeout(() => (btn.textContent = orig), 1500);
}

$("btnCopyFilePath").addEventListener("click", copySelectedSpacePath);
$("viewerFilePath").addEventListener("click", copySelectedSpacePath);
$("btnDownloadSpaceFile").addEventListener("click", () => {
  if (state.selectedSpaceFile) triggerSpaceFileDownload(state.selectedSpaceFile);
});

$("btnDeleteSpaceFile").addEventListener("click", () => {
  if (!state.selectedSpaceFile) return;
  openDeleteSpaceConfirm(state.selectedSpaceFile, state.selectedSpaceAbsPath, false);
});

$("btnFormatJson").addEventListener("click", () => {
  try {
    state.viewerRawContent = JSON.stringify(JSON.parse(state.viewerRawContent), null, 2);
    renderTextFileInViewer();
  } catch (_) {
    toast("当前文件非完整 JSON（可能已截断）", true);
  }
});

$("btnToggleMdPreview").addEventListener("click", () => {
  state.viewerMdRendered = !state.viewerMdRendered;
  renderTextFileInViewer();
});

$("btnCopyFileContent").addEventListener("click", async () => {
  await copyText(state.viewerRawContent || "");
  const btn = $("btnCopyFileContent");
  const orig = btn.textContent;
  btn.textContent = "已复制 ✓";
  setTimeout(() => (btn.textContent = orig), 1500);
});

// --- Command Palette (⌘K) ---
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

$("cmdIn").addEventListener("input", (e) => renderCmd(e.target.value));
$("cmdIn").addEventListener("keydown", (e) => {
  if (e.key === "Escape") closeCmd();
  if (e.key === "ArrowDown") {
    e.preventDefault();
    state.cmdSel = Math.min(state.cmdSel + 1, Math.max(0, state.cmdFiltered.length - 1));
    paintCmd();
  }
  if (e.key === "ArrowUp") {
    e.preventDefault();
    state.cmdSel = Math.max(state.cmdSel - 1, 0);
    paintCmd();
  }
  if (e.key === "Enter") {
    e.preventDefault();
    runCmd();
  }
});
$("cmdList").addEventListener("mousemove", (e) => {
  const el = e.target.closest(".cmd-item");
  if (!el) return;
  const idx = Number(el.dataset.cmdIdx);
  if (idx !== state.cmdSel) {
    state.cmdSel = idx;
    paintCmd();
  }
});
$("cmdList").addEventListener("click", (e) => {
  const el = e.target.closest(".cmd-item");
  if (!el) return;
  state.cmdSel = Number(el.dataset.cmdIdx);
  runCmd();
});
$("cmdBack").addEventListener("mousedown", (e) => {
  if (e.target === $("cmdBack")) closeCmd();
});

// Close modals on backdrop click
["proxyModal", "providerModal", "mailImportModal", "icloudConfigModal"].forEach((id) => {
  const el = $(id);
  if (el) {
    el.addEventListener("mousedown", (e) => {
      if (e.target === el) el.classList.add("hidden");
    });
  }
});

// --- Theme (dark first, persisted locally) ---
const THEME_KEY = "awb.theme";

function applyTheme(name) {
  const theme = name === "light" ? "light" : "dark";
  document.documentElement.setAttribute("data-theme", theme);
  try {
    localStorage.setItem(THEME_KEY, theme);
  } catch (_) {}
}

(() => {
  let saved = "dark";
  try {
    saved = localStorage.getItem(THEME_KEY) || "dark";
  } catch (_) {}
  applyTheme(saved);
})();

$("btnThemeToggle").addEventListener("click", () => {
  const next = document.documentElement.getAttribute("data-theme") === "light" ? "dark" : "light";
  applyTheme(next);
});

// --- Global Keyboard Shortcuts (Prototype Aligned) ---
document.addEventListener("keydown", (e) => {
  const mod = e.metaKey || e.ctrlKey;
  if (mod && e.key.toLowerCase() === "k") {
    e.preventDefault();
    if (state.cmdOpen) closeCmd();
    else openCmd();
    return;
  }
  if (mod && e.key.toLowerCase() === "b") {
    e.preventDefault();
    if (state.currentView !== "workspace") {
      switchView("workspace");
      setSidebarCollapsed(false);
    } else {
      setSidebarCollapsed(!state.sidebarCollapsed);
    }
    return;
  }
  if (mod && e.key.toLowerCase() === "j") {
    e.preventDefault();
    $("btnThemeToggle").click();
    return;
  }
  if (e.key === "Escape") {
    if (state.cmdOpen) closeCmd();
    if (state.contextMenuRunId) closeRunContextMenu();
    if (state.contextMenuFolderId) closeFolderContextMenu();
    if (!$("newFolderRow").classList.contains("hidden")) closeNewFolderInput();
    closeDeleteSpaceConfirm();
    ["proxyModal", "providerModal", "mailImportModal", "icloudConfigModal"].forEach((id) => {
      $(id)?.classList.add("hidden");
    });
    return;
  }
  if (e.target.closest("input, textarea, select")) return;
  if (mod || e.altKey) return;
  const viewMap = { g: "workspace", f: "space", m: "mail", ",": "settings" };
  if (viewMap[e.key]) {
    e.preventDefault();
    switchView(viewMap[e.key]);
  }
});

// --- Account security (sessions, password, logout) ---
function fmtSessionAge(tsSec) {
  if (!tsSec) return "—";
  const diff = Math.max(0, Math.floor(Date.now() / 1000 - tsSec));
  if (diff < 60) return "刚刚";
  if (diff < 3600) return `${Math.floor(diff / 60)} 分钟前`;
  if (diff < 86400) return `${Math.floor(diff / 3600)} 小时前`;
  return `${Math.floor(diff / 86400)} 天前`;
}

function fmtUserAgent(ua) {
  const raw = String(ua || "").trim();
  if (!raw) return "未知客户端";
  const isMobile = /Android|iPhone|iPad|Mobile|HarmonyOS/i.test(raw);
  const os = /iPhone|iPad/.test(raw) ? "iOS"
    : /Android/.test(raw) ? "Android"
    : /Windows/.test(raw) ? "Windows"
    : /Mac OS X/.test(raw) ? "macOS"
    : /Linux/.test(raw) ? "Linux"
    : "未知系统";
  const browser = /Edg\//.test(raw) ? "Edge"
    : /Firefox\//.test(raw) ? "Firefox"
    : /Chrome\//.test(raw) ? "Chrome"
    : /Safari\//.test(raw) ? "Safari"
    : "浏览器";
  return `${browser} · ${os}${isMobile ? " · 移动端" : ""}`;
}

async function refreshAuthSessions() {
  const tbody = $("sessionRows");
  if (!tbody) return;
  try {
    const data = await api("/api/auth/sessions", { cache: "no-store" });
    const rows = data.sessions || [];
    const current = data.current_id || "";
    const countEl = $("secSessionCount");
    if (countEl) countEl.textContent = String(rows.length);
    const meta = $("secSessionMeta");
    if (meta) meta.textContent = `服务端会话表 · ${rows.length} 个有效 · 注销即刻失效`;
    if (!rows.length) {
      tbody.innerHTML = '<tr><td colspan="5" class="sec-empty">暂无有效会话</td></tr>';
      return;
    }
    tbody.innerHTML = rows
      .map((s) => {
        const isMe = s.id === current;
        const ua = fmtUserAgent(s.ua);
        const [browser, os, mobile] = ua.split(" · ");
        return `<tr>
          <td><span class="sec-sid">${esc(s.id)}</span>${isMe ? ' <span class="tag ok">当前</span>' : ""}</td>
          <td class="sec-ip">${esc(s.ip || "—")}</td>
          <td>
            <span class="sec-client">${esc(browser || "未知")}
              <span class="sec-client-tag">${esc(os || "—")}</span>
              ${mobile ? `<span class="sec-client-tag">移动端</span>` : ""}
            </span>
          </td>
          <td>${esc(fmtSessionAge(s.last_seen_at))}</td>
          <td>${isMe ? "" : `<button type="button" class="btn ghost sm sec-revoke" data-revoke="${esc(s.id)}">踢下线</button>`}</td>
        </tr>`;
      })
      .join("");
    tbody.querySelectorAll("[data-revoke]").forEach((btn) => {
      btn.addEventListener("click", async () => {
        btn.disabled = true;
        try {
          await api("/api/auth/sessions/revoke", { method: "POST", body: { session_id: btn.dataset.revoke } });
          toast("会话已注销");
          refreshAuthSessions();
        } catch (err) {
          toast(err.message, true);
          btn.disabled = false;
        }
      });
    });
  } catch (err) {
    tbody.innerHTML = `<tr><td colspan="5" class="sec-empty" style="color:var(--err);">${esc(err.message)}</td></tr>`;
  }
}

// --- Security tab: posture strip, password strength, reveal toggles ---
function scorePassword(pw) {
  if (!pw) return 0;
  let score = 0;
  if (pw.length >= 8) score++;
  if (pw.length >= 12) score++;
  if (/[a-z]/.test(pw) && /[A-Z]/.test(pw)) score++;
  if (/\d/.test(pw) && /[^A-Za-z0-9]/.test(pw)) score++;
  // A long passphrase shouldn't be penalised for lacking symbols.
  if (pw.length >= 16) score = Math.max(score, 3);
  return Math.min(4, score);
}

function syncPasswordStrength() {
  const el = $("pwdStrength");
  if (!el) return;
  const pw = $("pwdNew").value;
  const score = scorePassword(pw);
  el.dataset.level = String(score);
  const labels = ["至少 8 位字符", "强度偏弱", "一般", "较强", "很强"];
  $("pwdStrengthLabel").textContent = pw ? labels[score] : labels[0];

  const confirmEl = $("pwdMatchHint");
  const confirm = $("pwdNew2").value;
  if (!confirm) {
    confirmEl.classList.add("hidden");
  } else if (confirm === pw) {
    confirmEl.textContent = "两次输入一致";
    confirmEl.classList.remove("hidden");
    confirmEl.classList.add("ok");
  } else {
    confirmEl.textContent = "两次输入不一致";
    confirmEl.classList.remove("hidden", "ok");
  }
}

function syncSecurityPosture() {
  const https = location.protocol === "https:";
  const dot = $("secHttpsDot");
  const text = $("secHttpsText");
  if (!dot || !text) return;
  // LAN deployments run over plain HTTP by default, so a warning here would be noise.
  dot.className = "dot " + (https ? "ok" : "");
  text.innerHTML = https
    ? "传输已加密 <b class=\"mono\">HTTPS</b>"
    : "局域网 <b class=\"mono\">HTTP</b> · 仅限可信网络";
  const shield = $("secShieldIcon");
  if (shield) shield.classList.remove("warn");
}

$("pwdNew")?.addEventListener("input", syncPasswordStrength);
$("pwdNew2")?.addEventListener("input", syncPasswordStrength);

document.querySelectorAll(".sec-peek").forEach((btn) => {
  btn.addEventListener("click", () => {
    const input = $(btn.dataset.peek);
    if (!input) return;
    input.type = input.type === "password" ? "text" : "password";
    input.focus();
  });
});

fetch("/api/auth/session", { credentials: "same-origin", cache: "no-store" })
  .then((r) => r.json())
  .then((d) => {
    if (d && d.username) $("secAccountName").textContent = d.username;
  })
  .catch(() => {});

syncSecurityPosture();

async function doLogout() {
  try {
    await fetch("/api/auth/logout", {
      method: "POST",
      credentials: "same-origin",
      headers: { "X-Requested-With": "jinghong" },
    });
  } catch (e) {
    /* navigate anyway — the server-side session may already be gone */
  }
  location.replace("/login");
}

$("pwdForm")?.addEventListener("submit", async (e) => {
  e.preventDefault();
  const oldPwd = $("pwdOld").value;
  const newPwd = $("pwdNew").value;
  const again = $("pwdNew2").value;
  const hint = $("pwdHint");
  hint.classList.add("hidden");
  if (newPwd.length < 8) return toast("新密码至少需要 8 位", true);
  if (newPwd !== again) return toast("两次输入的新密码不一致", true);
  try {
    await api("/api/auth/password", { method: "POST", body: { old_password: oldPwd, new_password: newPwd } });
    $("pwdOld").value = $("pwdNew").value = $("pwdNew2").value = "";
    syncPasswordStrength();
    hint.classList.remove("hidden");
    setTimeout(() => hint.classList.add("hidden"), 4000);
    toast("密码已更新");
  } catch (err) {
    toast(err.message, true);
  }
});

$("btnRefreshSessions")?.addEventListener("click", refreshAuthSessions);

$("btnRevokeOtherSessions")?.addEventListener("click", async () => {
  try {
    const data = await api("/api/auth/sessions/revoke-others", { method: "POST" });
    toast(`已注销 ${data.revoked || 0} 个其他会话`);
    refreshAuthSessions();
  } catch (err) {
    toast(err.message, true);
  }
});

$("btnLogoutAll")?.addEventListener("click", doLogout);

// --- Init ---
const initialParams = new URL(location.href).searchParams;
const initialRun = initialParams.get("run");
if (paneFrame) {
  paneFrame.receiveChatEvent = msg => {
    if (state.currentRunId && msg.data?.run_id === state.currentRunId) receiveChatEvent(msg);
  };
  paneFrame.updateChatList = runs => {
    state.runsList = runs.map(({ id, title, status }) => ({ id, title, status }));
    updatePaneSelector();
  };
} else {
  connectEventSocket();
  refreshProxies();
  setInterval(refreshSystemStatus, 12000);
}
refreshSystemStatus();
refreshProviders();
refreshRecentRuns();
if (initialRun && /^[\w-]+$/.test(initialRun)) window.loadRun(initialRun);
if (!paneFrame) {
  for (const id of initialParams.getAll("pane").slice(0, maxExtraPanes)) {
    if (/^[\w-]*$/.test(id)) addChatPane(id, false);
  }
}

// --- 2:1 主从窗格：拖拽分隔条 + 键盘微调 + 双击复位 ---
(() => {
  const splitter = $("paneSplit");
  const workspace = $("view-workspace");
  if (!splitter || !workspace) return;

  const clamp = (value) => Math.min(82, Math.max(38, value));
  const applySplit = (pct) => {
    const width = workspace.getBoundingClientRect().width - 7;
    const main = Math.round((clamp(pct) / 100) * width);
    workspace.style.gridTemplateColumns = `${main}px 7px minmax(280px, 1fr)`;
  };
  const resetSplit = () => {
    workspace.style.gridTemplateColumns = "";
  };
  const currentPct = () => {
    const [first] = getComputedStyle(workspace).gridTemplateColumns.split(" ");
    return (parseFloat(first) / workspace.getBoundingClientRect().width) * 100;
  };

  let dragging = false;
  splitter.addEventListener("pointerdown", (event) => {
    if (!workspace.classList.contains("split-chat")) return;
    event.preventDefault();
    dragging = true;
    workspace.classList.add("resizing");
    splitter.classList.add("drag");
    splitter.setPointerCapture?.(event.pointerId);
  });
  splitter.addEventListener("pointermove", (event) => {
    if (!dragging) return;
    const rect = workspace.getBoundingClientRect();
    applySplit(((event.clientX - rect.left) / rect.width) * 100);
  });
  const endDrag = (event) => {
    if (!dragging) return;
    dragging = false;
    workspace.classList.remove("resizing");
    splitter.classList.remove("drag");
    if (event?.pointerId !== undefined) splitter.releasePointerCapture?.(event.pointerId);
  };
  splitter.addEventListener("pointerup", endDrag);
  splitter.addEventListener("pointercancel", endDrag);
  splitter.addEventListener("keydown", (event) => {
    if (event.key !== "ArrowLeft" && event.key !== "ArrowRight") return;
    event.preventDefault();
    applySplit(currentPct() + (event.key === "ArrowRight" ? 2 : -2));
  });
  splitter.addEventListener("dblclick", resetSplit);
})();

// --- v4 控件：自绘下拉面板 ---
(() => {
  const CHEVRON = '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="m6 9 6 6 6-6"/></svg>';
  const CHECK = '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.4" stroke-linecap="round" stroke-linejoin="round"><path d="m4.5 12.5 5 5 10-11"/></svg>';
  let openDD = null;

  const optionLabel = (o) => (o.textContent || "").trim() || o.value;

  function position(pop, dd) {
    const r = dd.getBoundingClientRect();
    const vh = window.innerHeight;
    const vw = window.innerWidth;
    pop.style.minWidth = `${Math.round(r.width)}px`;
    pop.style.maxWidth = `${Math.min(vw - 16, Math.max(r.width, 420))}px`;
    const h = pop.offsetHeight;
    const below = vh - r.bottom - 10;
    const above = r.top - 10;
    const openUp = h > below && above > below;
    pop.style.top = openUp ? `${Math.max(8, r.top - h - 6)}px` : `${r.bottom + 6}px`;
    pop.style.left = `${Math.max(8, Math.min(r.left, vw - (pop.offsetWidth || r.width) - 8))}px`;
  }

  function close() {
    if (!openDD) return;
    const { dd, pop, onDoc, onKey } = openDD;
    pop.remove();
    dd.classList.remove("open");
    dd.querySelector(".dd-btn")?.setAttribute("aria-expanded", "false");
    document.removeEventListener("pointerdown", onDoc, true);
    document.removeEventListener("keydown", onKey, true);
    window.removeEventListener("resize", close);
    window.removeEventListener("scroll", close, true);
    openDD = null;
  }

  function applyChoice(select, opt) {
    select.selectedIndex = opt.index;
    select.dispatchEvent(new Event("change", { bubbles: true }));
    sync(select.parentElement, select);
  }

  function render(dd, select) {
    const pop = document.createElement("div");
    pop.className = "dd-pop";
    pop.setAttribute("role", "listbox");
    const btn = dd.querySelector(".dd-btn");
    let current = null;
    const items = [];

    if (!select.options.length) {
      pop.innerHTML = '<div class="dd-empty">暂无可选项</div>';
    }
    for (const node of select.childNodes) {
      if (node.nodeType !== 1) continue;
      if (node.tagName === "OPTGROUP") {
        const head = document.createElement("div");
        head.className = "dd-head";
        head.textContent = node.label || "";
        pop.append(head);
        for (const o of node.children) items.push({ opt: o, group: true });
      } else if (node.tagName === "OPTION") {
        items.push({ opt: node, group: false });
      }
    }
    for (const { opt } of items) {
      const row = document.createElement("div");
      row.className = "dd-opt";
      row.setAttribute("role", "option");
      row.dataset.value = opt.value;
      const label = document.createElement("span");
      label.textContent = optionLabel(opt);
      row.append(label);
      if (opt.dataset.hint) {
        const hint = document.createElement("small");
        hint.textContent = opt.dataset.hint;
        row.append(hint);
      }
      const tick = document.createElement("i");
      tick.innerHTML = CHECK;
      row.append(tick.firstChild);
      if (opt.disabled) row.setAttribute("aria-disabled", "true");
      if (opt.selected) { row.classList.add("on"); current = row; }
      pop.append(row);
    }

    pop.addEventListener("pointerdown", (e) => e.stopPropagation());
    pop.addEventListener("pointerover", (e) => {
      const row = e.target.closest(".dd-opt");
      if (!row) return;
      pop.querySelectorAll(".dd-opt.hot").forEach((n) => n.classList.remove("hot"));
      row.classList.add("hot");
    });
    pop.addEventListener("click", (e) => {
      const row = e.target.closest(".dd-opt");
      if (!row || row.getAttribute("aria-disabled") === "true") return;
      const opt = [...select.options].find((o) => o.value === row.dataset.value);
      if (opt) applyChoice(select, opt);
      close();
    });

    document.body.append(pop);
    dd.classList.add("open");
    btn?.setAttribute("aria-expanded", "true");
    position(pop, dd);

    const visible = items.filter(({ opt }) => !opt.disabled);
    let hotIdx = Math.max(0, items.findIndex(({ opt }) => opt.selected));
    const setHot = (next) => {
      if (!items.length) return;
      hotIdx = (next + items.length) % items.length;
      pop.querySelectorAll(".dd-opt.hot").forEach((n) => n.classList.remove("hot"));
      const { opt } = items[hotIdx];
      const row = pop.querySelector(`.dd-opt[data-value="${CSS.escape(opt.value)}"]`);
      row?.classList.add("hot");
      row?.scrollIntoView({ block: "nearest" });
    };
    if (current) {
      current.scrollIntoView({ block: "nearest" });
      current.classList.add("hot");
    }

    const onKey = (e) => {
      if (e.key === "Escape") { e.preventDefault(); close(); return; }
      if (e.key === "ArrowDown") { e.preventDefault(); setHot(hotIdx + 1); return; }
      if (e.key === "ArrowUp") { e.preventDefault(); setHot(hotIdx - 1); return; }
      if (e.key === "Home") { e.preventDefault(); setHot(0); return; }
      if (e.key === "End") { e.preventDefault(); setHot(items.length - 1); return; }
      if (e.key === "Enter" || e.key === " ") {
        e.preventDefault();
        const { opt } = items[hotIdx] || {};
        if (opt && !opt.disabled) applyChoice(select, opt);
        close();
        return;
      }
      if (e.key.length === 1) {
        const q = e.key.toLowerCase();
        const start = items.findIndex(({ opt }, i) => i > hotIdx && optionLabel(opt).toLowerCase().startsWith(q));
        const fallback = items.findIndex(({ opt }) => optionLabel(opt).toLowerCase().startsWith(q));
        if (start >= 0) setHot(start);
        else if (fallback >= 0) setHot(fallback);
      }
    };
    const onDoc = (e) => { if (!pop.contains(e.target) && !dd.contains(e.target)) close(); };
    document.addEventListener("pointerdown", onDoc, true);
    document.addEventListener("keydown", onKey, true);
    window.addEventListener("resize", close);
    window.addEventListener("scroll", close, true);
    openDD = { dd, pop, onDoc, onKey };
    void visible;
  }

  function sync(dd, select) {
    const btn = dd.querySelector(".dd-btn");
    if (!btn) return;
    const opt = select.selectedOptions[0];
    const label = opt ? optionLabel(opt) : (select.dataset.placeholder || "请选择");
    const val = btn.querySelector(".dd-val");
    if (val) {
      val.textContent = label;
      val.classList.toggle("placeholder", !opt || (!opt.value && !optionLabel(opt)));
    }
    btn.disabled = select.disabled;
    dd.classList.toggle("disabled", select.disabled);
    if (openDD?.dd === dd) {
      position(openDD.pop, dd);
    }
  }

  function enhance(select) {
    if (select.dataset.dd || select.multiple || select.classList.contains("hidden")) return;
    select.dataset.dd = "1";
    const dd = document.createElement("div");
    dd.className = `dd ${select.className.replace(/\bselect-quiet\b|\bselect\b/g, "").trim()}`.trim();
    if (select.id) dd.dataset.for = select.id;
    const btn = document.createElement("button");
    btn.type = "button";
    btn.className = `dd-btn ${select.className}`;
    btn.setAttribute("aria-haspopup", "listbox");
    btn.setAttribute("aria-expanded", "false");
    btn.innerHTML = '<span class="dd-val"></span>' + CHEVRON;
    if (select.getAttribute("aria-label")) btn.setAttribute("aria-label", select.getAttribute("aria-label"));
    select.after(dd);
    dd.append(select, btn);
    for (const prop of ["flex", "width", "minWidth", "maxWidth", "marginLeft"]) {
      if (select.style[prop]) dd.style[prop] = select.style[prop];
    }
    select.setAttribute("aria-hidden", "true");
    select.tabIndex = -1;
    sync(dd, select);

    btn.addEventListener("click", () => {
      if (select.disabled) return;
      if (openDD?.dd === dd) { close(); return; }
      close();
      render(dd, select);
    });
    select.addEventListener("change", () => sync(dd, select));
    const nativeValue = Object.getOwnPropertyDescriptor(HTMLSelectElement.prototype, "value");
    if (nativeValue) {
      Object.defineProperty(select, "value", {
        configurable: true,
        get() { return nativeValue.get.call(this); },
        set(v) {
          nativeValue.set.call(this, v);
          sync(dd, select);
        },
      });
    }
    new MutationObserver(() => sync(dd, select)).observe(select, {
      childList: true,
      subtree: true,
      characterData: true,
      attributes: true,
      attributeFilter: ["selected", "disabled", "value", "label"],
    });
  }

  const scan = (root = document) => root.querySelectorAll("select.select-quiet, select.select").forEach(enhance);
  scan();
  new MutationObserver((records) => {
    for (const r of records) {
      for (const node of r.addedNodes) {
        if (node.nodeType !== 1) continue;
        if (node.matches?.("select.select-quiet, select.select")) enhance(node);
        else scan(node);
      }
    }
  }).observe(document.body, { childList: true, subtree: true });
})();

// --- v4 控件：可编辑输入统一清除按钮 ---
(() => {
  const CLEARABLE = /^(text|search|email|url|tel|password|number)$/;
  const X_SVG = '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-linecap="round"><path d="M6 6l12 12M18 6L6 18"/></svg>';
  const SKIP = new Set(["agentPromptInput", "hitlNote", "proxyImportText", "mailImportText"]);

  function clearable(el) {
    if (!(el instanceof HTMLInputElement)) return false;
    if (!CLEARABLE.test(el.type)) return false;
    if (el.disabled || el.readOnly) return false;
    if (el.dataset.noClear !== undefined || SKIP.has(el.id)) return false;
    if (el.closest(".dd")) return false;
    return true;
  }

  function host(el) {
    const parent = el.parentElement;
    if (!parent) return null;
    if (!parent.classList.contains("ctl-x-wrap")) {
      const wrap = document.createElement("span");
      wrap.className = "ctl-x-wrap";
      parent.insertBefore(wrap, el);
      wrap.append(el);
      if (el.style.flex) wrap.style.flex = el.style.flex;
      if (el.style.width) wrap.style.width = el.style.width;
    }
    return el.parentElement;
  }

  function toggle(el) {
    const parent = el.parentElement;
    if (!parent) return;
    parent.classList.toggle("show-x", el.value.length > 0 && !el.disabled);
    el.classList.toggle("has-x", el.value.length > 0);
  }

  function attach(el) {
    if (el.dataset.ctlX || !clearable(el)) return;
    const parent = host(el);
    if (!parent) return;
    el.dataset.ctlX = "1";
    el.classList.add("has-x");
    if (getComputedStyle(el).width === "100%") el.style.width = "100%";
    const btn = document.createElement("button");
    btn.type = "button";
    btn.className = "ctl-x";
    btn.tabIndex = -1;
    btn.setAttribute("aria-label", "清除");
    btn.innerHTML = X_SVG;
    const measured = parseFloat(getComputedStyle(el).paddingRight) || 0;
    const pad = Math.max(24, Math.min(30, measured + 10));
    el.style.setProperty("--x-pad", `${pad}px`);
    btn.style.right = `${Math.max(3, Math.round((el.offsetHeight || 28) / 2 - 10))}px`;
    parent.append(btn);
    btn.addEventListener("pointerdown", (e) => e.preventDefault());
    btn.addEventListener("click", () => {
      el.value = "";
      el.classList.remove("has-x");
      el.parentElement?.classList.remove("show-x");
      el.dispatchEvent(new Event("input", { bubbles: true }));
      el.focus();
    });
    el.addEventListener("input", () => toggle(el));
    el.addEventListener("change", () => toggle(el));
    toggle(el);
  }

  const scan = (root = document) => root.querySelectorAll("input").forEach(attach);
  scan();
  new MutationObserver((records) => {
    for (const r of records) {
      for (const node of r.addedNodes) {
        if (node.nodeType !== 1) continue;
        if (node.matches?.("input")) attach(node);
        else scan(node);
      }
      if (r.type === "attributes" && r.target instanceof HTMLInputElement) toggle(r.target);
    }
    if (records.some((r) => r.type === "childList")) {
      document.querySelectorAll('input[data-ctl-x]').forEach(toggle);
    }
    if (records.some((r) => r.target instanceof HTMLInputElement && !r.target.dataset.ctlX)) {
      records.forEach((r) => { if (r.target instanceof HTMLInputElement) attach(r.target); });
    }
  }).observe(document.body, { childList: true, subtree: true, attributes: true, attributeFilter: ["disabled", "readonly", "type"] });
})();

