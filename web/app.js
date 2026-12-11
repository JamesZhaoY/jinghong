const state = {
  currentRunId: "",
  vncConnected: false,
  liveStageOpen: false,
  browserRunning: false,
  sandboxOnline: false,
  activeSettingsTab: "providers",
  currentSpaceDir: "",
  selectedSpaceFile: "",
  viewerRawContent: "",
  viewerExt: "",
  viewerMdRendered: false,
  mailSourceFilter: "",
  selectedMailAddress: "",
  icloudMasters: [],
  stickToBottom: true,
  providers: [],
  showingArchivedRuns: false,
  runSearchQuery: "",
  runsList: [],
  runCounts: { active: 0, archived: 0, pinned: 0 },
  currentRunMeta: { is_pinned: false, is_archived: false },
  contextMenuRunId: "",
  renamingRunId: "",
  activeAssistantTurn: null,
  pendingStepCards: {},
  streamingBubbles: {},
  streamingReasonings: {},
};

const $ = (id) => document.getElementById(id);
const INITIAL_EMPTY_HTML = $("chatStream") ? $("chatStream").innerHTML : "";

function toast(msg, isErr = false) {
  const el = $("toast");
  el.textContent = msg;
  el.style.borderColor = isErr ? "#ef4444" : "#3a3a46";
  el.classList.remove("hidden");
  clearTimeout(toast._t);
  toast._t = setTimeout(() => el.classList.add("hidden"), 3600);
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
    headers: { "Content-Type": "application/json", ...(options.headers || {}) },
  };
  if (options.body !== undefined) opts.body = JSON.stringify(options.body);
  const resp = await fetch(path, opts);
  const data = await resp.json().catch(() => ({}));
  if (!resp.ok) throw new Error(data.detail || data.error || `HTTP ${resp.status}`);
  return data;
}

function fmtBytes(bytes) {
  const n = Number(bytes || 0);
  if (n < 1024) return `${n} B`;
  if (n < 1024 * 1024) return `${(n / 1024).toFixed(1)} KB`;
  return `${(n / (1024 * 1024)).toFixed(2)} MB`;
}

function fmtTime(tsSec) {
  const d = tsSec ? new Date(tsSec * 1000) : new Date();
  return d.toLocaleTimeString([], { hour: "2-digit", minute: "2-digit" });
}

function esc(s) {
  return String(s ?? "")
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;");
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

    // 1. Fenced code block (gracefully renders unclosed fence during live streaming)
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

    // 2. ATX Heading
    const hMatch = line.match(/^ {0,3}(#{1,4})\s+(.+?)\s*#*$/);
    if (hMatch) {
      const lvl = hMatch[1].length;
      out.push(`<h${lvl} class="md-h${lvl}">${renderInlineMarkdown(hMatch[2])}</h${lvl}>`);
      i += 1;
      continue;
    }

    // 3. Horizontal rule
    if (/^ {0,3}(?:---+|\*\*\*+|___+)\s*$/.test(line)) {
      out.push('<hr class="md-hr" />');
      i += 1;
      continue;
    }

    // 4. GFM Table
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
        .map(
          (row) =>
            `<tr>${headers.map((_, idx) => `<td>${renderInlineMarkdown(row[idx] || "")}</td>`).join("")}</tr>`
        )
        .join("");
      out.push(
        `<div class="md-table-wrap"><table class="md-table"><thead><tr>${thHtml}</tr></thead><tbody>${tbHtml}</tbody></table></div>`
      );
      continue;
    }

    // 5. Blockquote
    if (/^ {0,3}>\s?/.test(line)) {
      const qLines = [];
      while (i < lines.length && /^ {0,3}>\s?/.test(lines[i])) {
        qLines.push(lines[i].replace(/^ {0,3}>\s?/, ""));
        i += 1;
      }
      out.push(`<blockquote class="md-quote">${qLines.map(renderInlineMarkdown).join("<br />")}</blockquote>`);
      continue;
    }

    // 6. Unordered or Ordered List
    const listMatch = line.match(/^(\s*)([-*+]|\d+\.)\s+(.*)$/);
    if (listMatch) {
      const isOrdered = /\d+\./.test(listMatch[2]);
      const tag = isOrdered ? "ol" : "ul";
      const items = [];
      while (i < lines.length) {
        const m = lines[i].match(/^(\s*)([-*+]|\d+\.)\s+(.*)$/);
        if (!m) break;
        items.push(`<li>${renderInlineMarkdown(m[3])}</li>`);
        i += 1;
      }
      out.push(`<${tag} class="md-list">${items.join("")}</${tag}>`);
      continue;
    }

    // 7. Standard Paragraph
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

// --- Semantic Workbench Tool Presentation ---
const TOOL_LABELS = {
  proxy_allocate_slot: "切换代理池出口节点",
  browser_open_session: "启动 Camoufox 隐身浏览器",
  browser_goto: "访问目标网页",
  browser_snapshot: "提取页面结构快照",
  browser_click: "点击页面元素",
  browser_type: "输入表单文本",
  browser_press_key: "发送键盘按键",
  browser_scroll: "滚动页面视口",
  browser_export_artifacts: "落盘 HAR 流量与前端构建包",
  browser_wait_for_human: "暂停并请求人工介入",
  mail_lease_address: "从内置邮箱库分配邮箱",
  mail_wait_verification: "内置双引擎轮询收取验证码",
  rea_analyze_js_bundle: "REA 静态逆向前端 Bundle",
  rea_inspect_har_capture: "REA 离线协议分析 HAR",
  rea_inspect_evidence_view: "REA 分页调阅留存证据",
  rea_call_any_tool: "调用 REA 逆向工具",
  rea_build_agent_env: "构建 AgentEnv 仿真环境",
  sandbox_fs: "沙盒文件系统操作",
  sandbox_run_python: "沙盒执行 Python 脚本",
};

function describeToolCall(toolName, rawArgs) {
  const a = rawArgs || {};
  let title = TOOL_LABELS[toolName] || toolName;
  let target = "";

  if (toolName === "proxy_allocate_slot") {
    target = a.region && a.region !== "any" ? `区域 ${String(a.region).toUpperCase()}` : "自动优选";
  } else if (toolName === "browser_open_session") {
    target = a.capture_id ? String(a.capture_id) : "1440×900 指纹对齐";
  } else if (toolName === "browser_goto") {
    target = a.url || "";
  } else if (toolName === "browser_click") {
    target = a.target || "";
  } else if (toolName === "browser_type") {
    const preview = String(a.text || "").slice(0, 22);
    target = a.target ? `${a.target} ← "${preview}"` : preview;
  } else if (toolName === "browser_press_key") {
    target = a.key || "";
  } else if (toolName === "browser_scroll") {
    const dy = Number(a.delta_y ?? 500);
    target = `${dy >= 0 ? "向下" : "向上"} ${Math.abs(dy)}px`;
  } else if (toolName === "browser_wait_for_human") {
    target = String(a.reason || "").slice(0, 32);
  } else if (toolName === "mail_lease_address") {
    target = a.target_scope || "SQLite 独占锁";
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
    const actMap = { list: "列目录", read: "读取", write: "写入" };
    title = `沙盒文件 · ${actMap[a.action] || a.action || "访问"}`;
    target = a.path || "/sandbox";
  } else if (toolName === "sandbox_run_python") {
    target = a.script_path || "内联脚本";
  }

  return { title, target };
}

function parseToolResultSummary(toolName, rawPreview) {
  const txt = String(rawPreview ?? "");
  let parsed = null;
  try {
    parsed = JSON.parse(txt);
  } catch (_) {}

  if (!parsed || typeof parsed !== "object") {
    return { isError: false, badge: "", pretty: txt };
  }
  if (parsed.error) {
    return { isError: true, badge: "执行异常", pretty: JSON.stringify(parsed, null, 2) };
  }

  let badge = "";
  if (toolName === "proxy_allocate_slot") {
    const g = parsed.slot?.geo_profile || {};
    badge = g.ip ? `${g.country_code ? g.country_code + " · " : ""}${g.ip}` : parsed.slot?.mode || "";
  } else if (toolName === "browser_open_session") {
    badge = parsed.capture_id || "";
  } else if (toolName === "browser_goto") {
    badge = parsed.http_status ? `HTTP ${parsed.http_status}` : parsed.title || "";
  } else if (toolName === "browser_snapshot") {
    if (Array.isArray(parsed.interactive_elements)) {
      badge = `${parsed.interactive_elements.length} 个交互节点`;
    }
  } else if (toolName === "browser_export_artifacts") {
    if (parsed.entry_count !== undefined) {
      badge = `HAR ${parsed.entry_count} · 模块 ${parsed.asset_count ?? 0}`;
    }
  } else if (toolName === "mail_lease_address") {
    badge = parsed.email || "";
  } else if (toolName === "mail_wait_verification") {
    badge = parsed.primary_code ? `验证码 ${parsed.primary_code}` : "";
  } else if (toolName.startsWith("rea_")) {
    const evId = parsed.parent_evidence_id || parsed.evidence_id || "";
    if (evId) badge = String(evId).slice(0, 16);
  } else if (toolName === "sandbox_fs" && Array.isArray(parsed.entries)) {
    badge = `${parsed.entries.length} 项`;
  } else if (toolName === "sandbox_run_python" && parsed.exit_code !== undefined) {
    badge = `exit ${parsed.exit_code}`;
  }

  return {
    isError: false,
    badge,
    pretty: JSON.stringify(parsed, null, 2),
    parsed,
  };
}

// --- Left Sidebar View Navigation & Unified System Settings Tabs ---
function switchView(viewName) {
  document.querySelectorAll(".sb-item").forEach((b) => b.classList.toggle("active", b.dataset.view === viewName));
  document.querySelectorAll(".view-pane").forEach((p) => p.classList.toggle("active", p.id === `view-${viewName}`));
  if (viewName === "space") {
    browseSpaceDir(state.currentSpaceDir);
  } else if (viewName === "mail") {
    refreshMailAccounts();
  } else if (viewName === "settings") {
    switchSettingsTab(state.activeSettingsTab || "providers");
  }
}

document.querySelectorAll(".sb-item").forEach((btn) => {
  btn.addEventListener("click", () => switchView(btn.dataset.view));
});

function switchSettingsTab(target) {
  const valid = ["providers", "proxies"].includes(target) ? target : "providers";
  state.activeSettingsTab = valid;
  document.querySelectorAll("[data-set]").forEach((b) => b.classList.toggle("active", b.dataset.set === valid));

  $("setPaneProviders").classList.toggle("hidden", valid !== "providers");
  $("setPaneProxies").classList.toggle("hidden", valid !== "proxies");

  $("setActionsProviders").classList.toggle("hidden", valid !== "providers");
  $("setActionsProxies").classList.toggle("hidden", valid !== "proxies");

  if (valid === "providers") refreshProviders();
  if (valid === "proxies") refreshProxies();
}

document.querySelectorAll("[data-set]").forEach((btn) => {
  btn.addEventListener("click", () => switchSettingsTab(btn.dataset.set));
});

$("dockerStatusRow").addEventListener("click", () => {
  switchView("space");
});
$("proxyStatusRow").addEventListener("click", () => {
  switchView("settings");
  switchSettingsTab("proxies");
});
$("mailStatusRow").addEventListener("click", () => {
  switchView("mail");
});

// --- Pure Power-On Live Browser Stage (Centered power button when off, full adaptive screen when on) ---
function connectNoVnc() {
  $("novncFrame").src = "/novnc/viewer.html";
  state.vncConnected = true;
}

function disconnectNoVnc() {
  $("novncFrame").src = "about:blank";
  state.vncConnected = false;
}

function syncStagePowerState() {
  const isReady = Boolean(state.sandboxOnline && state.browserRunning);
  $("stagePowerGate").classList.toggle("hidden", isReady);
  $("liveStageDot").className = `dot ${isReady ? "ok" : ""}`;

  if (state.liveStageOpen) {
    if (isReady && !state.vncConnected) {
      connectNoVnc();
    } else if (!isReady && state.vncConnected) {
      disconnectNoVnc();
    }
  } else if (state.vncConnected) {
    disconnectNoVnc();
  }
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
      toast("正在唤醒沙盒容器...");
      const up = await api("/api/system/docker/up", { method: "POST" });
      if (up.exit_code !== 0) throw new Error(up.stderr || "沙盒容器启动失败");
      state.sandboxOnline = true;
    }
    const r = await api("/api/browser/start", {
      method: "POST",
      body: { use_slot_id: 1, use_proxy: true, block_heavy_media: $("chkBlockMedia").checked },
    });
    state.browserRunning = true;
    setLiveStageOpen(true);
    syncStagePowerState();
    toast(`实时浏览器已开机 (${r.capture_id})`);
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
      const maxW = Math.max(380, Math.min(760, Math.floor(rect.width - 370)));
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
    layout.style.setProperty("--thread-width", "440px");
  });
})();

function applyBrowserSnapshotToStage(b) {
  const running = Boolean(b && (b.running ?? b.url));
  state.browserRunning = running;
  syncStagePowerState();
}

// --- Global System Status ---
async function refreshSystemStatus() {
  try {
    const st = await api("/api/system/status");
    const online = Boolean(st.docker?.online && st.docker?.sandbox_reachable);
    state.sandboxOnline = online;
    $("dockerDot").className = `dot ${online ? "ok" : "warn"}`;
    $("dockerVal").textContent = online ? "内网隔离" : "未启动";

    const b = st.docker?.sandbox?.browser;
    if (online) {
      applyBrowserSnapshotToStage(b || { running: false });
    } else {
      state.browserRunning = false;
      syncStagePowerState();
    }

    const mailCnt = Number(st.maildesk_cached_accounts || 0);
    $("mailDot").className = `dot ${mailCnt > 0 ? "ok" : ""}`;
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
    $("dockerDot").className = "dot danger";
    $("dockerVal").textContent = "离线";
  }
}

// --- WebSocket Live Events ---
function connectEventSocket() {
  const proto = location.protocol === "https:" ? "wss:" : "ws:";
  const ws = new WebSocket(`${proto}//${location.host}/ws/events`);
  ws.onmessage = (ev) => {
    try {
      const msg = JSON.parse(ev.data);
      if (msg.event === "agent_event") {
        renderAgentEvent(msg.data);
      }
    } catch (_) {}
  };
  ws.onclose = () => setTimeout(connectEventSocket, 2500);
}

// --- Smart Stick-to-Bottom Chat Scrolling & Delegated Actions ---
$("chatStream").addEventListener("scroll", () => {
  const s = $("chatStream");
  const dist = s.scrollHeight - s.scrollTop - s.clientHeight;
  state.stickToBottom = dist <= 85;
  $("btnScrollBottom").classList.toggle("hidden", state.stickToBottom);
});

function maybeScrollChat(force = false) {
  const s = $("chatStream");
  if (force || state.stickToBottom) {
    s.scrollTop = s.scrollHeight;
    state.stickToBottom = true;
    $("btnScrollBottom").classList.add("hidden");
  } else {
    $("btnScrollBottom").classList.remove("hidden");
  }
}

$("btnScrollBottom").addEventListener("click", () => maybeScrollChat(true));

// Delegated clicks inside #chatStream (Prompt suggestions + Code copy + Message copy)
$("chatStream").addEventListener("click", async (e) => {
  const sug = e.target.closest(".suggestion-card");
  if (sug) {
    $("agentPromptInput").value = sug.dataset.prompt || "";
    autoResizeComposer();
    $("agentPromptInput").focus();
    return;
  }

  const codeBtn = e.target.closest(".md-copy-btn");
  if (codeBtn) {
    const codeEl = codeBtn.closest(".md-code-block")?.querySelector("code");
    if (codeEl) {
      await copyText(codeEl.textContent || "");
      const orig = codeBtn.textContent;
      codeBtn.textContent = "已复制 ✓";
      setTimeout(() => {
        codeBtn.textContent = orig;
      }, 1500);
    }
    return;
  }

  const userCopyBtn = e.target.closest(".copy-user-btn");
  if (userCopyBtn) {
    const bubble = userCopyBtn.closest(".turn-user")?.querySelector(".bubble-user");
    if (bubble) {
      await copyText(bubble.textContent || "");
      userCopyBtn.textContent = "已复制 ✓";
      setTimeout(() => {
        userCopyBtn.textContent = "复制";
      }, 1500);
    }
    return;
  }

  const assistantCopyBtn = e.target.closest(".copy-turn-btn");
  if (assistantCopyBtn) {
    const turnEl = assistantCopyBtn.closest(".turn-assistant");
    if (turnEl) {
      const blocks = Array.from(turnEl.querySelectorAll(".prose-assistant"))
        .map((el) => el.dataset.raw || el.textContent || "")
        .filter(Boolean);
      await copyText(blocks.join("\n\n"));
      assistantCopyBtn.textContent = "已复制 ✓";
      setTimeout(() => {
        assistantCopyBtn.textContent = "复制回复";
      }, 1500);
    }
  }
});

// --- Structured Turn Cards, Markdown Prose & Semantic Tool Timeline ---
function ensureCleanStream() {
  const s = $("chatStream");
  const empty = s.querySelector(".empty-state");
  if (empty) empty.remove();
  return s;
}

function getSelectedModelLabel() {
  const sel = $("studioProviderSelect");
  const opt = sel?.options?.[sel.selectedIndex];
  if (!opt || !opt.value) return "";
  const parts = opt.textContent.split("·");
  return (parts[1] || parts[0] || "").trim();
}

function ensureAssistantTurn(ev) {
  const stream = ensureCleanStream();
  if (state.activeAssistantTurn && state.activeAssistantTurn.el.isConnected) {
    if (ev.model) {
      const badge = state.activeAssistantTurn.modelEl;
      badge.textContent = ev.model;
      badge.classList.remove("hidden");
    }
    return state.activeAssistantTurn;
  }

  const article = document.createElement("article");
  article.className = "turn-assistant";
  const modelText = ev.model || getSelectedModelLabel();
  article.innerHTML = `
    <div class="turn-head">
      <div class="turn-head-left">
        <span class="turn-avatar"></span>
        <span class="turn-author">Auto-workbench</span>
        <span class="turn-model-badge ${modelText ? "" : "hidden"}">${esc(modelText)}</span>
        <span class="turn-time">${esc(fmtTime(ev.ts))}</span>
      </div>
      <button type="button" class="turn-mini-btn copy-turn-btn hidden">复制回复</button>
    </div>
    <div class="turn-body"></div>
  `;
  const bodyEl = article.querySelector(".turn-body");
  const thinkingEl = document.createElement("div");
  thinkingEl.className = "thinking-row hidden";
  thinkingEl.innerHTML = `<span class="thinking-dots"><i></i><i></i><i></i></span><span class="thinking-label">正在思考与规划步骤...</span>`;
  bodyEl.appendChild(thinkingEl);

  stream.appendChild(article);
  state.activeAssistantTurn = {
    el: article,
    bodyEl,
    thinkingEl,
    modelEl: article.querySelector(".turn-model-badge"),
    copyBtn: article.querySelector(".copy-turn-btn"),
  };
  return state.activeAssistantTurn;
}

function showTurnThinking(turn, label) {
  if (!turn) return;
  turn.thinkingEl.querySelector(".thinking-label").textContent = label || "正在思考与规划步骤...";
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
  const children = Array.from(turn.bodyEl.children).filter((c) => c !== turn.thinkingEl);
  const last = children[children.length - 1];
  if (last && last.classList.contains("tool-group")) {
    return last;
  }
  const grp = document.createElement("div");
  grp.className = "tool-group";
  appendNodeToTurn(turn, grp);
  return grp;
}

function renderAgentEvent(ev) {
  if (state.currentRunId && ev.run_id !== state.currentRunId) return;
  state.currentRunId = ev.run_id;
  const stream = ensureCleanStream();

  if (ev.kind === "user_message") {
    if (state.activeAssistantTurn) {
      hideTurnThinking(state.activeAssistantTurn);
      state.activeAssistantTurn = null;
    }
    const row = document.createElement("div");
    row.className = "turn-user";
    row.innerHTML = `
      <div class="bubble-user"></div>
      <div class="turn-user-meta">
        <span>${esc(fmtTime(ev.ts))}</span>
        <button type="button" class="turn-mini-btn copy-user-btn">复制</button>
      </div>
    `;
    row.querySelector(".bubble-user").textContent = ev.content || "";
    stream.appendChild(row);
    maybeScrollChat(true);
    return;
  }

  if (ev.kind === "thinking") {
    const turn = ensureAssistantTurn(ev);
    showTurnThinking(turn, `步骤 #${ev.step} · 正在思考与规划...`);
    $("runStatusText").textContent = `步骤 #${ev.step} · ${ev.model} 响应中...`;
    $("btnStopRun").classList.remove("hidden");
    maybeScrollChat(false);
    return;
  }

  if (ev.kind === "reasoning_delta") {
    const turn = ensureAssistantTurn(ev);
    hideTurnThinking(turn);
    const mid = ev.msg_id || `step_${ev.step || 0}`;
    let det = state.streamingReasonings[mid];
    if (!det) {
      det = document.createElement("details");
      det.className = "step-item reasoning-item";
      det.innerHTML = `
        <summary>
          <span class="step-left">
            <span class="step-status-icon think">✦</span>
            <span class="step-title">深度推理过程</span>
          </span>
          <span class="step-right"><span class="step-dur">思考中...</span></span>
        </summary>
        <div class="step-detail"></div>
      `;
      appendNodeToTurn(turn, det);
      state.streamingReasonings[mid] = det;
    }
    const bodyEl = det.querySelector(".step-detail");
    bodyEl.textContent += ev.delta || "";
    maybeScrollChat(false);
    return;
  }

  if (ev.kind === "reasoning") {
    const turn = ensureAssistantTurn(ev);
    hideTurnThinking(turn);
    const mid = ev.msg_id || `step_${ev.step || 0}`;
    const existing = state.streamingReasonings[mid];
    if (existing) {
      existing.querySelector(".step-dur").textContent = "展开思考";
      delete state.streamingReasonings[mid];
    } else if (ev.text) {
      const det = document.createElement("details");
      det.className = "step-item reasoning-item";
      det.innerHTML = `
        <summary>
          <span class="step-left">
            <span class="step-status-icon think">✦</span>
            <span class="step-title">深度推理过程</span>
          </span>
          <span class="step-right"><span class="step-dur">展开思考</span></span>
        </summary>
        <div class="step-detail">${esc(ev.text)}</div>
      `;
      appendNodeToTurn(turn, det);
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
      bubble.className = "prose-assistant streaming";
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
      div.className = "prose-assistant";
      div.dataset.raw = ev.content;
      div.innerHTML = renderMarkdown(ev.content);
      appendNodeToTurn(turn, div);
      turn.copyBtn.classList.remove("hidden");
    }
    maybeScrollChat(false);
    return;
  }

  if (ev.kind === "tool_start") {
    const turn = ensureAssistantTurn(ev);
    hideTurnThinking(turn);
    const meta = describeToolCall(ev.tool, ev.arguments);
    $("runStatusText").textContent = `执行：${meta.title}...`;
    const grp = ensureToolGroup(turn);
    const det = document.createElement("details");
    det.className = "step-item";
    det.dataset.tool = ev.tool;
    det.dataset.argsJson = JSON.stringify(ev.arguments || {}, null, 2);
    det.innerHTML = `
      <summary>
        <span class="step-left">
          <span class="step-status-icon"><span class="step-spinner"></span></span>
          <span class="step-title">${esc(meta.title)}</span>
          ${meta.target ? `<span class="step-target-pill" title="${esc(meta.target)}">${esc(meta.target)}</span>` : ""}
        </span>
        <span class="step-right">
          <span class="step-res-badge"></span>
          <span class="step-dur">执行中</span>
        </span>
      </summary>
      <div class="step-detail">输入参数:\n${esc(det.dataset.argsJson)}</div>
    `;
    grp.appendChild(det);
    state.pendingStepCards[ev.tool_call_id] = det;
    maybeScrollChat(false);
    return;
  }

  if (ev.kind === "tool_end") {
    const turn = ensureAssistantTurn(ev);
    hideTurnThinking(turn);
    const existing = state.pendingStepCards[ev.tool_call_id];
    const durText =
      ev.duration_ms >= 1000 ? `${(ev.duration_ms / 1000).toFixed(1)} s` : `${Math.round(ev.duration_ms || 0)} ms`;
    const summary = parseToolResultSummary(ev.tool, ev.result_preview);

    if (existing) {
      const iconEl = existing.querySelector(".step-status-icon");
      iconEl.className = `step-status-icon ${summary.isError ? "err" : "ok"}`;
      iconEl.textContent = summary.isError ? "!" : "✓";
      if (summary.badge) {
        existing.querySelector(".step-res-badge").textContent = summary.badge;
      }
      existing.querySelector(".step-dur").textContent = durText;
      existing.querySelector(".step-detail").textContent =
        `输入参数:\n${existing.dataset.argsJson || "{}"}\n\n返回摘要:\n${summary.pretty}`;
      delete state.pendingStepCards[ev.tool_call_id];
    } else {
      const meta = describeToolCall(ev.tool, {});
      const grp = ensureToolGroup(turn);
      const det = document.createElement("details");
      det.className = "step-item";
      det.innerHTML = `
        <summary>
          <span class="step-left">
            <span class="step-status-icon ${summary.isError ? "err" : "ok"}">${summary.isError ? "!" : "✓"}</span>
            <span class="step-title">${esc(meta.title)}</span>
          </span>
          <span class="step-right">
            <span class="step-res-badge">${esc(summary.badge)}</span>
            <span class="step-dur">${esc(durText)}</span>
          </span>
        </summary>
        <div class="step-detail">${esc(summary.pretty)}</div>
      `;
      grp.appendChild(det);
    }

    if (ev.tool && ev.tool.startsWith("browser_") && summary.parsed && !summary.isError) {
      applyBrowserSnapshotToStage({
        running: true,
        url: summary.parsed.url || summary.parsed.current_url,
        capture_id: summary.parsed.capture_id,
        har_entries: summary.parsed.har_entries,
        bundle_assets: summary.parsed.bundle_assets,
      });
    }
    refreshSystemStatus();
    maybeScrollChat(false);
    return;
  }

  if (ev.kind === "waiting_for_human") {
    if (state.activeAssistantTurn) hideTurnThinking(state.activeAssistantTurn);
    $("hitlReason").textContent = ev.reason;
    $("hitlBanner").classList.remove("hidden");
    $("liveStageDot").className = "dot warn";
    $("runStatusText").textContent = "已暂停 · 点击「点开实时画面」完成人工交互";
    maybeScrollChat(false);
    return;
  }

  if (ev.kind === "human_resumed") {
    $("hitlBanner").classList.add("hidden");
    $("runStatusText").textContent = "人工已完成 · 恢复执行";
    return;
  }

  if (ev.kind === "status_change") {
    if (state.activeAssistantTurn) hideTurnThinking(state.activeAssistantTurn);
    const labelMap = {
      completed: "探索与逆向模式 · 任务已完成",
      stopped: "已手动停止当前任务",
      running: "任务执行中...",
    };
    $("runStatusText").textContent = labelMap[ev.status] || `状态：${ev.status}`;
    if (ev.status === "completed" || ev.status === "stopped") {
      $("btnStopRun").classList.add("hidden");
      $("hitlBanner").classList.add("hidden");
      refreshRecentRuns();
    }
    return;
  }

  if (ev.kind === "error") {
    const turn = ensureAssistantTurn(ev);
    hideTurnThinking(turn);
    const div = document.createElement("div");
    div.className = "turn-error-card";
    div.textContent = `执行中止：${ev.error}`;
    appendNodeToTurn(turn, div);
    $("btnStopRun").classList.add("hidden");
    $("runStatusText").textContent = "执行异常中止";
    maybeScrollChat(false);
  }
}

// --- Auto-Expanding Composer & IME-Safe Enter Shortcut ---
function autoResizeComposer() {
  const ta = $("agentPromptInput");
  if (!ta) return;
  ta.style.height = "auto";
  ta.style.height = `${Math.min(Math.max(ta.scrollHeight, 24), 180)}px`;
}

$("agentPromptInput").addEventListener("input", autoResizeComposer);

async function sendPrompt() {
  const prompt = $("agentPromptInput").value.trim();
  if (!prompt) return;
  const isNewRun = !state.currentRunId;
  $("agentPromptInput").value = "";
  autoResizeComposer();
  state.stickToBottom = true;
  try {
    const res = await api("/api/agent/start", {
      method: "POST",
      body: {
        prompt,
        provider_id: $("studioProviderSelect").value,
        run_id: state.currentRunId,
      },
    });
    state.currentRunId = res.run_id;
    if (isNewRun) {
      state.showingArchivedRuns = false;
      updateActiveRunHeaderMeta({ title: res.title, is_pinned: false, is_archived: false });
    } else {
      updateActiveRunHeaderMeta({ title: res.title });
    }
    refreshRecentRuns();
  } catch (e) {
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

// Global Cmd/Ctrl + K -> New Research Task
document.addEventListener("keydown", (e) => {
  if ((e.metaKey || e.ctrlKey) && e.key.toLowerCase() === "k") {
    e.preventDefault();
    $("btnNewRun").click();
    $("agentPromptInput").focus();
  }
});

function resetChatState() {
  state.activeAssistantTurn = null;
  state.pendingStepCards = {};
  state.streamingBubbles = {};
  state.streamingReasonings = {};
  state.stickToBottom = true;
  $("btnScrollBottom").classList.add("hidden");
}

function updateActiveRunHeaderMeta(meta = {}) {
  if (!state.currentRunId) {
    state.currentRunMeta = { is_pinned: false, is_archived: false };
    $("activeRunTitle").textContent = "新研究任务";
    $("activeRunTitle").classList.remove("editable", "hidden");
    $("activeRunTitleInput").classList.add("hidden");
    $("btnRenameActiveRun").classList.add("hidden");
    $("activeRunPinnedBadge").classList.add("hidden");
    $("activeRunArchivedBadge").classList.add("hidden");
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
  $("activeRunTitle").classList.add("editable");
  if ($("activeRunTitleInput").classList.contains("hidden")) {
    $("btnRenameActiveRun").classList.remove("hidden");
  }
  $("activeRunPinnedBadge").classList.toggle("hidden", !state.currentRunMeta.is_pinned);
  $("activeRunArchivedBadge").classList.toggle("hidden", !state.currentRunMeta.is_archived);
}

function resetToEmptyWorkspace() {
  state.currentRunId = "";
  resetChatState();
  updateActiveRunHeaderMeta();
  $("chatStream").innerHTML = INITIAL_EMPTY_HTML;
  $("hitlBanner").classList.add("hidden");
  $("btnStopRun").classList.add("hidden");
  $("runStatusText").textContent = "就绪 · 空闲";
}

$("btnNewRun").addEventListener("click", () => {
  resetToEmptyWorkspace();
  switchView("workspace");
  refreshRecentRuns();
});

$("btnStopRun").addEventListener("click", async () => {
  if (!state.currentRunId) return;
  const btn = $("btnStopRun");
  btn.disabled = true;
  try {
    await api(`/api/agent/runs/${encodeURIComponent(state.currentRunId)}/stop`, { method: "POST" });
  } catch (e) {
    toast(e.message, true);
  } finally {
    btn.disabled = false;
    btn.classList.add("hidden");
    if (state.activeAssistantTurn) hideTurnThinking(state.activeAssistantTurn);
    $("hitlBanner").classList.add("hidden");
    $("runStatusText").textContent = "已手动停止当前任务";
    refreshRecentRuns();
  }
});

$("btnResumeHuman").addEventListener("click", async () => {
  if (!state.currentRunId) return;
  await api(`/api/agent/runs/${state.currentRunId}/resume`, {
    method: "POST",
    body: { note: $("hitlNote").value },
  });
  $("hitlNote").value = "";
  $("hitlBanner").classList.add("hidden");
});

// --- Conversation History Management (Rename · Pin · Archive · Delete · Search) ---
function closeRunContextMenu() {
  state.contextMenuRunId = "";
  $("runContextMenu").classList.add("hidden");
  document.querySelectorAll("#recentRunsList .recent-row.menu-open").forEach((el) => {
    el.classList.remove("menu-open");
  });
}

function openRunContextMenu(runId, clientX, clientY) {
  const targetRun = state.runsList.find((r) => r.id === runId);
  if (!targetRun) return;
  state.contextMenuRunId = runId;

  document.querySelectorAll("#recentRunsList .recent-row").forEach((el) => {
    el.classList.toggle("menu-open", el.dataset.runId === runId);
  });

  $("ctxRunPinLabel").textContent = targetRun.is_pinned ? "取消置顶" : "置顶会话";
  $("ctxRunArchiveLabel").textContent = targetRun.is_archived ? "取消归档" : "归档会话";

  const menu = $("runContextMenu");
  menu.classList.remove("hidden");
  const mw = menu.offsetWidth || 152;
  const mh = menu.offsetHeight || 148;
  const left = Math.max(8, Math.min(clientX, window.innerWidth - mw - 8));
  const top = Math.max(8, Math.min(clientY, window.innerHeight - mh - 8));
  menu.style.left = `${left}px`;
  menu.style.top = `${top}px`;
}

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

function renderRecentRunsList() {
  const runs = state.runsList || [];
  $("btnShowActiveRuns").classList.toggle("active", !state.showingArchivedRuns);
  $("btnShowArchivedRuns").classList.toggle("active", state.showingArchivedRuns);
  $("btnShowArchivedRuns").textContent =
    state.runCounts.archived > 0 ? `归档 (${state.runCounts.archived})` : "归档";

  if (!runs.length) {
    const emptyLabel = state.runSearchQuery.trim()
      ? "未找到匹配的会话"
      : state.showingArchivedRuns
        ? "暂无已归档会话"
        : "暂无历史会话";
    $("recentRunsList").innerHTML = `<div style="padding:6px 4px;font-size:11.5px;color:var(--text-muted);">${emptyLabel}</div>`;
    return;
  }

  const pinSvg = `<span class="recent-pin-icon" title="已置顶"><svg width="11" height="11" viewBox="0 0 24 24" fill="currentColor"><path d="M16 3a1 1 0 0 1 .7 1.7l-1.8 1.8 1.6 4.8 2.2 2.2a1 1 0 0 1-.7 1.7H13v6a1 1 0 1 1-2 0v-6H6a1 1 0 0 1-.7-1.7l2.2-2.2 1.6-4.8-1.8-1.8A1 1 0 0 1 8 3h8Z"/></svg></span>`;

  $("recentRunsList").innerHTML = runs
    .map((r) => {
      if (state.renamingRunId === r.id) {
        return `
          <div class="recent-row active" data-run-id="${esc(r.id)}">
            <input type="text" class="recent-rename-input" data-rename-input="${esc(r.id)}" value="${esc(r.title)}" maxlength="120" />
          </div>`;
      }
      const rowClasses = [
        "recent-row",
        r.id === state.currentRunId ? "active" : "",
        r.is_pinned ? "is-pinned" : "",
        state.contextMenuRunId === r.id ? "menu-open" : "",
      ]
        .filter(Boolean)
        .join(" ");
      return `
        <div class="${rowClasses}" data-run-id="${esc(r.id)}">
          ${r.is_pinned ? pinSvg : ""}
          <button type="button" class="recent-item" data-load-run="${esc(r.id)}" title="${esc(r.title)}（双击重命名，右键更多操作）">${esc(r.title)}</button>
          <button type="button" class="recent-more-btn" data-menu-run="${esc(r.id)}" title="会话操作" aria-label="会话操作">⋯</button>
        </div>`;
    })
    .join("");

  if (state.renamingRunId) {
    const inp = $("recentRunsList").querySelector(`[data-rename-input]`);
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
    state.runCounts = data.counts || { active: 0, archived: 0, pinned: 0 };
    if (state.currentRunId) {
      const currentInList = state.runsList.find((r) => r.id === state.currentRunId);
      if (currentInList) {
        updateActiveRunHeaderMeta(currentInList);
      }
    }
    renderRecentRunsList();
  } catch (_) {}
}

$("btnShowActiveRuns").addEventListener("click", () => {
  if (!state.showingArchivedRuns) return;
  closeRunContextMenu();
  state.renamingRunId = "";
  state.showingArchivedRuns = false;
  refreshRecentRuns();
});

$("btnShowArchivedRuns").addEventListener("click", () => {
  if (state.showingArchivedRuns) return;
  closeRunContextMenu();
  state.renamingRunId = "";
  state.showingArchivedRuns = true;
  refreshRecentRuns();
});

$("btnToggleRunSearch").addEventListener("click", () => {
  const wrap = $("recentSearchWrap");
  const willOpen = wrap.classList.contains("hidden");
  wrap.classList.toggle("hidden", !willOpen);
  $("btnToggleRunSearch").classList.toggle("active", willOpen);
  if (willOpen) {
    $("recentSearchInput").focus();
  } else if (state.runSearchQuery) {
    state.runSearchQuery = "";
    $("recentSearchInput").value = "";
    refreshRecentRuns();
  }
});

let _runSearchTimer = null;
$("recentSearchInput").addEventListener("input", () => {
  state.runSearchQuery = $("recentSearchInput").value;
  clearTimeout(_runSearchTimer);
  _runSearchTimer = setTimeout(() => refreshRecentRuns(), 160);
});

$("recentRunsList").addEventListener("click", (e) => {
  if (e.target.closest("[data-rename-input]")) return;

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
    openRunContextMenu(rid, rect.right + 6, rect.top - 2);
    return;
  }

  const loadBtn = e.target.closest("[data-load-run]");
  if (loadBtn && loadBtn.dataset.loadRun) {
    closeRunContextMenu();
    window.loadRun(loadBtn.dataset.loadRun);
  }
});

$("recentRunsList").addEventListener("dblclick", (e) => {
  const loadBtn = e.target.closest("[data-load-run]");
  if (loadBtn && loadBtn.dataset.loadRun) {
    e.preventDefault();
    e.stopPropagation();
    startSidebarRunRename(loadBtn.dataset.loadRun);
  }
});

$("recentRunsList").addEventListener("contextmenu", (e) => {
  if (e.target.closest("[data-rename-input]")) return;
  const row = e.target.closest("[data-run-id]");
  if (!row || !row.dataset.runId) return;
  e.preventDefault();
  openRunContextMenu(row.dataset.runId, e.clientX, e.clientY);
});

$("recentRunsList").addEventListener("scroll", () => {
  if (state.contextMenuRunId) closeRunContextMenu();
});

$("ctxRunRename").addEventListener("click", () => {
  const rid = state.contextMenuRunId;
  if (!rid) return;
  startSidebarRunRename(rid);
});

$("ctxRunPin").addEventListener("click", async () => {
  const rid = state.contextMenuRunId;
  const target = state.runsList.find((r) => r.id === rid);
  closeRunContextMenu();
  if (!target) return;
  const nextPinned = !target.is_pinned;
  const msg = nextPinned
    ? target.is_archived
      ? "已取消归档并置顶"
      : "会话已置顶"
    : "已取消置顶";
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

$("ctxRunDelete").addEventListener("click", async () => {
  const rid = state.contextMenuRunId;
  closeRunContextMenu();
  if (!rid) return;
  await deleteConversationRun(rid);
});

document.addEventListener("click", (e) => {
  if (!state.contextMenuRunId) return;
  if (e.target.closest("#runContextMenu") || e.target.closest("[data-menu-run]")) return;
  closeRunContextMenu();
});

document.addEventListener("keydown", (e) => {
  if (e.key === "Escape" && state.contextMenuRunId) {
    closeRunContextMenu();
  }
});

window.addEventListener("resize", () => {
  if (state.contextMenuRunId) closeRunContextMenu();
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
  const preserveRenamingId = state.renamingRunId === rid ? rid : "";
  state.currentRunId = rid;
  resetChatState();
  switchView("workspace");
  const data = await api(`/api/agent/runs/${encodeURIComponent(rid)}`);
  updateActiveRunHeaderMeta({
    title: data.title,
    is_pinned: Boolean(data.is_pinned),
    is_archived: Boolean(data.is_archived),
  });
  $("chatStream").innerHTML = "";
  (data.events || []).forEach((ev) => renderAgentEvent(ev));
  if (data.status !== "running") {
    if (state.activeAssistantTurn) hideTurnThinking(state.activeAssistantTurn);
    $("btnStopRun").classList.add("hidden");
    if (data.status !== "waiting_for_human") {
      $("hitlBanner").classList.add("hidden");
    }
    const stLabels = {
      completed: "就绪 · 任务已完成",
      stopped: "已停止",
      error: "执行异常中止",
      waiting_for_human: "等待人工完成页面交互",
    };
    $("runStatusText").textContent = stLabels[data.status] || `状态：${data.status}`;
  }
  maybeScrollChat(true);
  if (preserveRenamingId) state.renamingRunId = preserveRenamingId;
  refreshRecentRuns();
};

$("btnCrystallize").addEventListener("click", async () => {
  if (!state.currentRunId) return toast("请先运行一个会话任务", true);
  try {
    const r = await api(`/api/agent/runs/${state.currentRunId}/crystallize`, { method: "POST" });
    toast(`脚本已导出至 ${r.script_path}`);
  } catch (e) {
    toast(e.message, true);
  }
});

// --- Vendor-Neutral Multi-Protocol Proxy Pool (System Settings -> Proxy Config) ---
$("btnOpenProxyModal").addEventListener("click", () => $("proxyModal").classList.remove("hidden"));

$("proxyFileInput").addEventListener("change", async (e) => {
  const file = e.target.files?.[0];
  if (!file) return;
  const text = await file.text();
  $("proxyImportText").value = text;
  e.target.value = "";
});

async function refreshProxies() {
  try {
    const data = await api("/api/proxies");
    const slots = data.slots || [];
    const s1 = slots.find((s) => s.slot_id === 1);
    if (s1 && s1.mode !== "disabled") {
      const g = s1.geo_profile || {};
      $("proxyDot").className = "dot ok";
      $("proxyVal").textContent = g.country_code ? `${g.country_code} · ${g.ip}` : s1.mode === "direct_egress" ? "直连出站" : s1.mode;
      $("statActiveExitIp").textContent = g.ip || (s1.mode === "direct_egress" ? "本机直连" : s1.mode);
      $("statActiveExitGeo").textContent = g.timezone
        ? `${g.country_code || ""} ${g.timezone} · ↑ ${fmtBytes(s1.bytes_up)} / ↓ ${fmtBytes(s1.bytes_down)}`
        : "代理通道已激活";
    } else {
      $("proxyDot").className = "dot";
      $("proxyVal").textContent = "未分配";
    }

    if (data.settings?.proxy_rotation_strategy) {
      $("selProxyStrategy").value = data.settings.proxy_rotation_strategy;
    }

    const pxs = data.proxies || [];
    $("statProxyCount").textContent = `${pxs.length} 节点`;
    $("proxiesTableBody").innerHTML = pxs.length
      ? pxs
          .map((p) => {
            const proto = (p.protocol || "socks5h").toUpperCase();
            const statusColor = p.status === "active" ? "color:var(--ok);" : p.status === "error" ? "color:#f87171;" : "";
            const metaParts = [p.status];
            if (p.last_latency_ms) metaParts.push(`${Math.round(p.last_latency_ms)} ms`);
            if (p.quota_remaining_gb !== null && p.quota_remaining_gb !== undefined) {
              metaParts.push(`${p.quota_remaining_gb} GB`);
            }
            return `
        <tr>
          <td class="primary-cell">
            <div>${esc(p.label)}</div>
            <span class="mono" style="font-size:11px;color:var(--text-muted);">${esc(p.masked_value)}</span>
          </td>
          <td><span class="proto-badge">${esc(proto)}</span></td>
          <td class="mono">${esc(p.last_exit_ip || "-")}${p.last_country ? ` (${esc(p.last_country)})` : ""}</td>
          <td class="mono" style="${statusColor}" title="${esc(p.last_error || "")}">${esc(metaParts.join(" · "))}</td>
          <td>
            <div class="row-actions">
              <button class="btn btn-sm" onclick="window.checkPx('${p.id}')">测活</button>
              <button class="btn btn-primary btn-sm" onclick="window.activatePx('${p.id}')">启用</button>
              <button class="btn btn-danger-ghost" onclick="window.removePx('${p.id}')">删除</button>
            </div>
          </td>
        </tr>`;
          })
          .join("")
      : `<tr><td colspan="5" style="color:var(--text-muted);">代理池为空。点击右上角「+ 导入自定义代理池」可粘贴 HTTP / HTTPS / SOCKS5 / SOCKS5h / SOCKS4 代理节点，或开启上方无代理直连模式。</td></tr>`;
  } catch (_) {}
}

window.checkPx = async (id) => {
  toast("正在探测代理连通性与出口 GeoIP...");
  try {
    const r = await api(`/api/proxies/${id}/check`, { method: "POST" });
    toast(r.ok ? `节点可用: ${r.geo_profile?.ip} (${r.geo_profile?.country_code})` : `不可用: ${r.error}`, !r.ok);
    refreshProxies();
  } catch (e) {
    toast(e.message, true);
  }
};

window.activatePx = async (id) => {
  try {
    const r = await api("/api/proxies/allocate", { method: "POST", body: { slot_id: 1, proxy_id: id } });
    toast(`已切换至节点 ${r.slot?.geo_profile?.ip || r.slot?.mode}`);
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
    const extra = r.invalid_lines?.length ? `（跳过格式不符行: ${r.invalid_lines.join(",")}）` : "";
    toast(`代理池已更新：新增 ${r.added} 条${extra}`);
    refreshProxies();
    refreshSystemStatus();
  } catch (e) {
    toast(e.message, true);
  }
});

$("btnBatchCheckProxies").addEventListener("click", async () => {
  const btn = $("btnBatchCheckProxies");
  btn.disabled = true;
  btn.textContent = "测活中...";
  try {
    const r = await api("/api/proxies/check-batch?limit=20", { method: "POST" });
    toast(`批量测活完成：可用 ${r.ok_count} · 失败 ${r.fail_count}`);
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
    toast(`已按策略切换出口: ${r.slot?.geo_profile?.ip || r.slot?.mode}`);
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

// --- View 3: Built-in Dual-Mailbox Manager (Microsoft Graph OAuth2 + iCloud IMAP / Pickup / Prime) ---
function stripUntrustedTags(s) {
  return String(s ?? "")
    .replace(/^<UNTRUSTED_EMAIL_DATA>\s*/i, "")
    .replace(/\s*<\/UNTRUSTED_EMAIL_DATA>$/i, "")
    .trim();
}

function describeMailboxKind(acc) {
  const k = acc.kind || "";
  if (k === "microsoft") return { tag: "MS", cls: "ms", desc: "Microsoft Graph OAuth2 直读" };
  if (k === "icloud_imap") {
    const sub = acc.master_email && acc.master_email !== acc.email ? `IMAP · 主号 ${acc.master_email}` : "iCloud 原生 IMAP";
    return { tag: "iCloud", cls: "ic", desc: sub };
  }
  if (k === "icloud_pickup") return { tag: "iCloud", cls: "ic", desc: "固定取件链接直取" };
  if (k === "icloud_prime") return { tag: "iCloud", cls: "ic", desc: `Prime · ${acc.master_email || "隐藏邮箱"}` };
  return { tag: "Mail", cls: "", desc: acc.label || acc.source || "托管邮箱" };
}

async function refreshMailAccounts() {
  try {
    const q = $("mailSearchInput").value.trim();
    const src = state.mailSourceFilter;
    const r = await api(`/api/mail/accounts?search=${encodeURIComponent(q)}&source=${encodeURIComponent(src)}&limit=150`);
    const counts = r.counts || { total: 0, microsoft: 0, icloud: 0 };
    state.icloudMasters = r.icloud_masters || [];

    $("mailTabAll").textContent = `全部 (${counts.total})`;
    $("mailTabMs").textContent = `Hotmail / Outlook (${counts.microsoft})`;
    $("mailTabIcloud").textContent = `iCloud / 隐藏邮箱 (${counts.icloud})`;
    $("mailDot").className = `dot ${counts.total > 0 ? "ok" : ""}`;
    $("mailVal").textContent = `${counts.total.toLocaleString()} 就绪`;

    renderSavedICloudMasters();

    const list = r.accounts || [];
    $("mailAccountsList").innerHTML = list.length
      ? list
          .map((acc) => {
            const info = describeMailboxKind(acc);
            const isSel = acc.email === state.selectedMailAddress;
            const errNote = acc.last_error ? ` · ${acc.last_error}` : "";
            const dotCls = acc.status === "invalid" || acc.status === "error" ? "danger" : acc.status === "active" ? "ok" : "";
            return `
          <div class="mail-acc-row ${isSel ? "active" : ""}" data-select-mail="${esc(acc.email)}">
            <div class="mail-acc-main">
              <div class="mail-acc-top">
                <span class="dot ${dotCls}"></span>
                <span class="mail-kind-tag ${info.cls}">${esc(info.tag)}</span>
                <span class="mail-acc-addr" title="${esc(acc.email)}">${esc(acc.email)}</span>
              </div>
              <div class="mail-acc-sub" title="${esc(info.desc + errNote)}">${esc(info.desc)}${esc(errNote)}</div>
            </div>
            <div class="mail-acc-actions">
              <button type="button" class="turn-mini-btn" data-copy-mail="${esc(acc.email)}" title="复制邮箱地址">复制</button>
              <button type="button" class="btn btn-sm" data-pickup-mail="${esc(acc.email)}">取件</button>
              <button type="button" class="recent-del-btn" style="opacity:1;" data-del-mail="${esc(acc.email)}" title="移除此邮箱">×</button>
            </div>
          </div>`;
          })
          .join("")
      : `<div class="space-empty-dir">暂无邮箱记录。点击右上角「+ 导入邮箱」可导入 Hotmail/Outlook 四段式令牌或 iCloud 隐藏邮箱（无需启动外部邮桌服务）。</div>`;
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
      <div class="row-actions" style="justify-content:space-between;background:var(--bg-card);border:1px solid var(--border-subtle);padding:6px 10px;border-radius:7px;">
        <span class="mono" style="font-size:12px;">${esc(m.email)} · ${esc(m.imap_host)}:${esc(m.imap_port)} (${esc(m.masked_password)})</span>
        <button type="button" class="btn btn-danger-ghost" data-del-ic-master="${esc(m.email)}">移除</button>
      </div>`
        )
        .join("")
    : `<div style="font-size:11.5px;color:var(--text-muted);">暂未保存 iCloud IMAP 主账号。</div>`;
}

$("mailSourceFilterBar").addEventListener("click", (e) => {
  const btn = e.target.closest("[data-mail-src]");
  if (!btn) return;
  document.querySelectorAll("#mailSourceFilterBar [data-mail-src]").forEach((b) => b.classList.remove("active"));
  btn.classList.add("active");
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

  const pickupBtn = e.target.closest("[data-pickup-mail]");
  const row = e.target.closest("[data-select-mail]");
  const addr = pickupBtn?.dataset.pickupMail || row?.dataset.selectMail;
  if (addr) {
    state.selectedMailAddress = addr;
    $("mailQueryAddress").value = addr;
    document.querySelectorAll("#mailAccountsList .mail-acc-row").forEach((el) => {
      el.classList.toggle("active", el.dataset.selectMail === addr);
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
  btn.textContent = "取件中...";
  $("mailMessagesList").innerHTML = `<div class="viewer-empty"><p>正在直连读取收件箱与垃圾箱 (${esc(email)})...</p></div>`;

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
            const folderLabel = m.folder === "junkemail" ? "垃圾邮件" : "收件箱";
            const cleanBody = stripUntrustedTags(m.sanitized_body || m.sanitized_preview);
            const otpHtml = m.primary_code
              ? `<div class="mail-otp-bar">
                   <span style="font-size:12px;color:var(--text-secondary);">提取验证码</span>
                   <span class="mail-otp-code">${esc(m.primary_code)}</span>
                   <button type="button" class="btn btn-sm" data-copy-otp="${esc(m.primary_code)}">复制验证码</button>
                 </div>`
              : "";
            const linkHtml = m.primary_link
              ? `<div class="row-actions" style="justify-content:space-between;background:var(--bg-card);border:1px solid var(--border-subtle);padding:6px 10px;border-radius:7px;">
                   <span class="mono" style="font-size:11.5px;color:var(--text-secondary);overflow:hidden;text-overflow:ellipsis;white-space:nowrap;">验证链接: ${esc(m.primary_link)}</span>
                   <button type="button" class="btn btn-sm" data-copy-link="${esc(m.primary_link)}">复制链接</button>
                 </div>`
              : "";
            return `
          <div class="mail-msg-card">
            <div class="mail-msg-head">
              <div class="mail-msg-subj">${esc(m.subject || "(无主题)")}</div>
              <span class="mail-folder-pill">${esc(folderLabel)}</span>
            </div>
            <div class="mono" style="font-size:11.5px;color:var(--text-muted);">${esc(m.from || "-")} · ${esc(m.received_at || "")}</div>
            ${otpHtml}
            ${linkHtml}
            <pre class="code-viewer" style="max-height:180px;padding:10px 12px;">${esc(cleanBody || "(空正文)")}</pre>
          </div>`;
          })
          .join("")
      : `<div class="viewer-empty"><p>收件箱与垃圾箱中暂未查询到匹配邮件。</p></div>`;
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
  const otpBtn = e.target.closest("[data-copy-otp]");
  if (otpBtn) {
    await copyText(otpBtn.dataset.copyOtp || "");
    toast(`已复制验证码: ${otpBtn.dataset.copyOtp}`);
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
    const extra = r.invalid_lines?.length ? `（跳过未识别行: ${r.invalid_lines.join(",")}，如导入纯 iCloud 别名请先保存 IMAP 主账号）` : "";
    toast(`成功导入/更新 ${r.imported} 个邮箱${extra}`);
    refreshMailAccounts();
  } catch (e) {
    toast(e.message, true);
  }
});

// iCloud Master & Optional iCloud Prime Modal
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
      body: { account_id: accId, label: "Auto-workbench" },
    });
    if (r.email) {
      await copyText(r.email);
      state.selectedMailAddress = r.email;
      $("mailQueryAddress").value = r.email;
      toast(`已生成并复制新隐藏邮箱: ${r.email}`);
    }
    refreshMailAccounts();
  } catch (e) {
    toast(e.message, true);
  }
});

// --- View 4: System Settings (AI Providers & Multi-Protocol Proxy Pool) ---
$("btnOpenProviderModal").addEventListener("click", () => {
  $("provId").value = "";
  $("provName").value = "";
  $("provBaseUrl").value = "";
  $("provModel").value = "";
  $("provApiKey").value = "";
  $("provProxy").value = "";
  $("fetchedModelsRow").classList.add("hidden");
  $("providerModal").classList.remove("hidden");
});

async function refreshProviders() {
  try {
    const r = await api("/api/providers");
    state.providers = r.providers || [];
    $("studioProviderSelect").innerHTML = state.providers.length
      ? state.providers
          .map((p) => `<option value="${esc(p.id)}" ${p.is_default ? "selected" : ""}>${esc(p.name)} · ${esc(p.model)}</option>`)
          .join("")
      : `<option value="">未配置模型</option>`;

    $("providersTableBody").innerHTML = state.providers.length
      ? state.providers
          .map(
            (p) => `
        <tr>
          <td class="primary-cell">${esc(p.name)} ${p.is_default ? `<span style="color:var(--ok);font-size:11px;">● 默认</span>` : ""}</td>
          <td class="mono">${esc(p.protocol)}</td>
          <td><div class="mono" style="color:var(--text-primary);">${esc(p.model)}</div><div style="font-size:11.5px;color:var(--text-muted);">${esc(p.base_url)}</div></td>
          <td class="mono">${esc(p.masked_api_key || "无")}</td>
          <td>
            <div class="row-actions">
              <button class="btn btn-sm" onclick="window.testProv('${p.id}')">测活</button>
              <button class="btn btn-sm" onclick="window.editProv('${p.id}')">编辑</button>
              <button class="btn btn-danger-ghost" onclick="window.delProv('${p.id}')">删除</button>
            </div>
          </td>
        </tr>`
          )
          .join("")
      : `<tr><td colspan="5" style="color:var(--text-muted);">暂未添加 AI 供应商，点击右上角「+ 添加 AI 供应商」配置。</td></tr>`;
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
  $("fetchedModelsRow").classList.add("hidden");
  $("providerModal").classList.remove("hidden");
};

$("btnFetchModels").addEventListener("click", async () => {
  const baseUrl = $("provBaseUrl").value.trim();
  if (!baseUrl) return toast("请先填写目标 Base URL", true);
  const btn = $("btnFetchModels");
  const origLabel = btn.textContent;
  btn.textContent = "获取中...";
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
  $("providerTestBanner").textContent = "正在验证模型连通性与 Tool Calling...";
  try {
    const r = await api(`/api/providers/${id}/test`, { method: "POST" });
    $("providerTestBanner").textContent = `✓ 测活通过 (${r.latency_ms} ms · Tool Call: ${r.tool_call_verified ? "正常" : "文本正常"})`;
  } catch (e) {
    $("providerTestBanner").textContent = `✕ 测活失败: ${e.message}`;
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
      },
    });
    $("providerModal").classList.add("hidden");
    toast("供应商已保存");
    refreshProviders();
  } catch (e) {
    toast(e.message, true);
  }
});

// --- View 2: Workspace Explorer (/sandbox Internal Directories & Right-Hand File Content Viewer) ---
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
    btn.classList.toggle("active", btn.dataset.root === topRoot);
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
        <button type="button" class="file-entry-btn is-dir" data-open-dir="${esc(r.parent_rel_path)}">
          <span class="file-entry-left">
            <span class="file-entry-icon">↩</span>
            <span class="file-entry-name">..</span>
          </span>
          <span class="file-entry-size">上级目录</span>
        </button>
      `);
    }

    const entries = r.entries || [];
    entries.forEach((e) => {
      if (e.is_dir) {
        rows.push(`
          <button type="button" class="file-entry-btn is-dir" data-open-dir="${esc(e.rel_path)}" title="${esc(e.path)}">
            <span class="file-entry-left">
              <span class="file-entry-icon">▸</span>
              <span class="file-entry-name">${esc(e.name)}</span>
            </span>
            <span class="file-entry-size">目录</span>
          </button>
        `);
      } else {
        const isActive = e.rel_path === state.selectedSpaceFile;
        rows.push(`
          <button type="button" class="file-entry-btn ${isActive ? "active" : ""}" data-open-file="${esc(e.rel_path)}" title="${esc(e.path)}">
            <span class="file-entry-left">
              <span class="file-entry-icon">·</span>
              <span class="file-entry-name">${esc(e.name)}</span>
            </span>
            <span class="file-entry-size">${esc(fmtBytes(e.size))}</span>
          </button>
        `);
      }
    });

    $("sandboxFilesList").innerHTML = rows.length
      ? rows.join("")
      : `<div class="space-empty-dir">当前工作目录暂无文件</div>`;
  } catch (e) {
    toast(e.message, true);
  }
}

function renderTextFileInViewer() {
  const body = $("spaceViewerBody");
  if (state.viewerMdRendered && (state.viewerExt === ".md" || state.viewerExt === ".markdown")) {
    body.innerHTML = `<div class="prose-assistant viewer-md-prose">${renderMarkdown(state.viewerRawContent)}</div>`;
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
  document.querySelectorAll("#sandboxFilesList [data-open-file]").forEach((btn) => {
    btn.classList.toggle("active", btn.dataset.openFile === relPath);
  });

  try {
    const f = await api(`/api/sandbox/fs/read?path=${encodeURIComponent(relPath)}`);
    $("viewerFilePath").textContent = f.path || `/sandbox/${relPath}`;
    const metaParts = [fmtBytes(f.size)];
    if (f.kind === "binary") metaParts.push("二进制 Hex 预览");
    else if (f.truncated) metaParts.push("大文件截断预览");
    $("viewerFileMeta").textContent = metaParts.join(" · ");

    const isJson = f.kind === "text" && (f.ext === ".json" || f.ext === ".har");
    const isMd = f.kind === "text" && (f.ext === ".md" || f.ext === ".markdown");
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

$("spaceBreadcrumbs").addEventListener("click", (e) => {
  const btn = e.target.closest("[data-crumb]");
  if (btn) browseSpaceDir(btn.dataset.crumb || "");
});

$("spaceQuickRoots").addEventListener("click", (e) => {
  const btn = e.target.closest("[data-root]");
  if (btn) browseSpaceDir(btn.dataset.root || "");
});

$("sandboxFilesList").addEventListener("click", (e) => {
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
  if (state.selectedSpaceFile) {
    openSpaceFile(state.selectedSpaceFile);
  }
});

$("btnFormatJson").addEventListener("click", () => {
  try {
    const parsed = JSON.parse(state.viewerRawContent);
    state.viewerRawContent = JSON.stringify(parsed, null, 2);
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
  setTimeout(() => {
    btn.textContent = orig;
  }, 1500);
});

// Init
connectEventSocket();
refreshSystemStatus();
refreshProviders();
refreshRecentRuns();
refreshProxies();
setInterval(refreshSystemStatus, 12000);
