const state = {
  currentRunId: "",
  activeModalGrantId: "",
  vncConnected: false,
  liveStageOpen: false,
  sandboxOnline: false,
  providers: [],
  pendingStepCards: {},
  streamingBubbles: {},
  streamingReasonings: {},
};

const $ = (id) => document.getElementById(id);

function toast(msg, isErr = false) {
  const el = $("toast");
  el.textContent = msg;
  el.style.borderColor = isErr ? "#ef4444" : "#3a3a46";
  el.classList.remove("hidden");
  clearTimeout(toast._t);
  toast._t = setTimeout(() => el.classList.add("hidden"), 3600);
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

function esc(s) {
  const d = document.createElement("div");
  d.textContent = String(s ?? "");
  return d.innerHTML;
}

// --- Left Sidebar View Navigation ---
document.querySelectorAll(".sb-item").forEach((btn) => {
  btn.addEventListener("click", () => {
    document.querySelectorAll(".sb-item").forEach((b) => b.classList.remove("active"));
    document.querySelectorAll(".view-pane").forEach((p) => p.classList.remove("active"));
    btn.classList.add("active");
    const v = btn.dataset.view;
    $(`view-${v}`).classList.add("active");
    if (v === "rea") refreshReaTab();
    if (v === "resources") {
      refreshProxies();
      refreshMailLeases();
    }
    if (v === "settings") {
      refreshProviders();
      refreshMounts();
      browseSandbox($("sandboxPathInput").value);
      refreshAuditLogs();
    }
  });
});

// --- Stage Segmented Toggle (Live VNC vs REA Evidence) ---
document.querySelectorAll("[data-stage]").forEach((btn) => {
  btn.addEventListener("click", () => {
    document.querySelectorAll("[data-stage]").forEach((b) => b.classList.remove("active"));
    btn.classList.add("active");
    const mode = btn.dataset.stage;
    $("stageVncPane").classList.toggle("hidden", mode !== "vnc");
    $("stageEvidencePane").classList.toggle("hidden", mode !== "evidence");
    if (mode === "evidence") loadStageEvidence();
  });
});

async function loadStageEvidence() {
  try {
    const r = await api("/api/rea/ledger");
    $("stageEvidencePre").textContent = (r.ledger || []).length
      ? JSON.stringify(r.ledger, null, 2)
      : "当前尚未产生 REA 证据记录。";
  } catch (e) {
    $("stageEvidencePre").textContent = e.message;
  }
}
$("btnStageRefreshLedger").addEventListener("click", loadStageEvidence);

// --- Resources Sub-Segmented Switch ---
document.querySelectorAll("[data-res]").forEach((btn) => {
  btn.addEventListener("click", () => {
    document.querySelectorAll("[data-res]").forEach((b) => b.classList.remove("active"));
    btn.classList.add("active");
    const isPx = btn.dataset.res === "proxies";
    $("resPaneProxies").classList.toggle("hidden", !isPx);
    $("proxyTopActions").classList.toggle("hidden", !isPx);
    $("resPaneMaildesk").classList.toggle("hidden", isPx);
    $("mailTopActions").classList.toggle("hidden", isPx);
  });
});

// --- Settings Sub-Segmented Switch ---
document.querySelectorAll("[data-set]").forEach((btn) => {
  btn.addEventListener("click", () => {
    document.querySelectorAll("[data-set]").forEach((b) => b.classList.remove("active"));
    btn.classList.add("active");
    const target = btn.dataset.set;
    $("setPaneProviders").classList.toggle("hidden", target !== "providers");
    $("setPaneMounts").classList.toggle("hidden", target !== "mounts");
    $("setPaneVfs").classList.toggle("hidden", target !== "vfs");
    $("setPaneAudit").classList.toggle("hidden", target !== "audit");
  });
});

// --- Live Stage On-Demand Toggle (Hidden by default; shown only when opened) ---
function connectNoVnc() {
  $("novncFrame").src = "/novnc/viewer.html";
  $("vncOverlay").classList.add("hidden");
  state.vncConnected = true;
}

function disconnectNoVnc() {
  $("novncFrame").src = "about:blank";
  $("vncOverlay").classList.remove("hidden");
  state.vncConnected = false;
}

function setLiveStageOpen(open) {
  state.liveStageOpen = Boolean(open);
  $("workspaceLayout").classList.toggle("stage-open", state.liveStageOpen);
  $("liveStageOuter").classList.toggle("hidden", !state.liveStageOpen);
  $("liveStageBtnLabel").textContent = state.liveStageOpen ? "收起画面" : "实时画面";
  if (state.liveStageOpen) {
    if (state.sandboxOnline && !state.vncConnected) {
      connectNoVnc();
    }
  } else if (state.vncConnected) {
    disconnectNoVnc();
  }
}

$("btnToggleLiveStage").addEventListener("click", () => setLiveStageOpen(!state.liveStageOpen));
$("btnCloseLiveStage").addEventListener("click", () => setLiveStageOpen(false));
$("btnOpenStageFromHitl").addEventListener("click", () => setLiveStageOpen(true));
$("btnConnectVncNow").addEventListener("click", connectNoVnc);

// --- Global System Status ---
async function refreshSystemStatus() {
  try {
    const st = await api("/api/system/status");
    const online = Boolean(st.docker?.online && st.docker?.sandbox_reachable);
    state.sandboxOnline = online;
    $("dockerDot").className = `dot ${online ? "ok" : "warn"}`;
    $("dockerVal").textContent = online ? "内网隔离" : "未启动";

    const b = st.docker?.sandbox?.browser;
    $("liveStageDot").className = `dot ${b?.running ? "ok" : online ? "" : ""}`;

    if (online) {
      if (state.liveStageOpen && !state.vncConnected) {
        connectNoVnc();
      }
      if (b?.running) {
        $("browserCaptureMeta").textContent = `Camoufox (:99) · ${b.capture_id} · HAR ${b.har_entries} 请求 · JS/WASM ${b.bundle_assets}`;
      }
    }

    const mailCnt = Number(st.maildesk_cached_accounts || 0);
    $("mailDot").className = `dot ${mailCnt > 0 ? "ok" : ""}`;
    $("mailVal").textContent = `${mailCnt.toLocaleString()} 就绪`;
    $("statMailPoolCount").textContent = `${mailCnt.toLocaleString()} 账号`;
    $("statProxyCount").textContent = `${st.proxies_count || 0} 可用`;

    $("maildeskUrlInput").value = st.settings?.maildesk_base_url || "http://127.0.0.1:7777";
    $("chkDirectFallback").checked = Boolean(st.settings?.allow_direct_egress_fallback);
    $("chkBlockMedia").checked = Boolean(st.settings?.block_heavy_media_default);

    updatePendingMounts(st.pending_mounts || []);
  } catch (_) {
    $("dockerDot").className = "dot danger";
    $("dockerVal").textContent = "离线";
  }
}
$("dockerStatusRow").addEventListener("click", refreshSystemStatus);

// --- Host Directory Security Prompt Modal ---
function updatePendingMounts(list) {
  const badge = $("mountBadge");
  if (list.length > 0) {
    badge.textContent = String(list.length);
    badge.classList.remove("hidden");
    const g = list[0];
    state.activeModalGrantId = g.id;
    $("mountModalDetails").innerHTML = `
      <div class="kv-row"><span>请求来源</span><span>${esc(g.requested_by)}</span></div>
      <div class="kv-row"><span>宿主机路径</span><span>${esc(g.host_path)}</span></div>
      <div class="kv-row"><span>授权模式</span><span>${g.mode === "rw" ? "读写副本 (rw)" : "只读镜像 (0444 · 剥离软链)"}</span></div>
      <div class="kv-row"><span>沙盒映射</span><span>${esc(g.sandbox_path)}</span></div>
      <div class="kv-row"><span>申请原因</span><span>${esc(g.reason)}</span></div>
    `;
    $("mountModal").classList.remove("hidden");
  } else {
    badge.classList.add("hidden");
    $("mountModal").classList.add("hidden");
    state.activeModalGrantId = "";
  }
}

$("btnApproveMount").addEventListener("click", async () => {
  if (!state.activeModalGrantId) return;
  try {
    await api(`/api/mounts/${state.activeModalGrantId}/approve`, { method: "POST" });
    toast("已批准单次访问并安全投递至沙盒");
    $("mountModal").classList.add("hidden");
    refreshSystemStatus();
    refreshMounts();
  } catch (e) {
    toast(e.message, true);
  }
});

$("btnDenyMount").addEventListener("click", async () => {
  if (!state.activeModalGrantId) return;
  try {
    await api(`/api/mounts/${state.activeModalGrantId}/deny`, { method: "POST" });
    toast("已拒绝宿主机目录访问");
    $("mountModal").classList.add("hidden");
    refreshSystemStatus();
    refreshMounts();
  } catch (e) {
    toast(e.message, true);
  }
});

// --- WebSocket Live Events ---
function connectEventSocket() {
  const proto = location.protocol === "https:" ? "wss:" : "ws:";
  const ws = new WebSocket(`${proto}//${location.host}/ws/events`);
  ws.onmessage = (ev) => {
    try {
      const msg = JSON.parse(ev.data);
      if (msg.event === "mount_request_pending" || msg.event === "mount_grant_updated") {
        refreshSystemStatus();
        refreshMounts();
      } else if (msg.event === "agent_event") {
        renderAgentEvent(msg.data);
      }
    } catch (_) {}
  };
  ws.onclose = () => setTimeout(connectEventSocket, 2500);
}

// --- Minimalist AI Conversation & Collapsed Single-Line Step Timeline ---
function ensureCleanStream() {
  const s = $("chatStream");
  const empty = s.querySelector(".empty-state");
  if (empty) empty.remove();
  return s;
}

function renderAgentEvent(ev) {
  if (state.currentRunId && ev.run_id !== state.currentRunId) return;
  state.currentRunId = ev.run_id;
  const stream = ensureCleanStream();

  if (ev.kind === "user_message") {
    const div = document.createElement("div");
    div.className = "bubble-user";
    div.textContent = ev.content;
    stream.appendChild(div);
  } else if (ev.kind === "thinking") {
    $("runStatusText").textContent = `步骤 #${ev.step} · ${ev.model} 流式响应中...`;
    $("btnStopRun").classList.remove("hidden");
  } else if (ev.kind === "reasoning_delta") {
    const mid = ev.msg_id || `step_${ev.step || 0}`;
    let det = state.streamingReasonings[mid];
    if (!det) {
      det = document.createElement("details");
      det.className = "step-item";
      det.innerHTML = `
        <summary>
          <span class="step-left"><span class="step-check">✦</span><span>模型思考过程</span></span>
          <span class="step-dur">推理中...</span>
        </summary>
        <div class="step-detail"></div>
      `;
      stream.appendChild(det);
      state.streamingReasonings[mid] = det;
    }
    const bodyEl = det.querySelector(".step-detail");
    bodyEl.textContent += ev.delta || "";
  } else if (ev.kind === "reasoning") {
    const mid = ev.msg_id || `step_${ev.step || 0}`;
    const existing = state.streamingReasonings[mid];
    if (existing) {
      existing.querySelector(".step-dur").textContent = "已完成";
      delete state.streamingReasonings[mid];
    } else if (ev.text) {
      const det = document.createElement("details");
      det.className = "step-item";
      det.innerHTML = `
        <summary>
          <span class="step-left"><span class="step-check">✦</span><span>模型思考过程</span></span>
          <span class="step-dur">展开</span>
        </summary>
        <div class="step-detail">${esc(ev.text)}</div>
      `;
      stream.appendChild(det);
    }
  } else if (ev.kind === "assistant_delta") {
    const mid = ev.msg_id || `step_${ev.step || 0}`;
    let bubble = state.streamingBubbles[mid];
    if (!bubble) {
      bubble = document.createElement("div");
      bubble.className = "prose-assistant streaming";
      bubble.dataset.raw = "";
      stream.appendChild(bubble);
      state.streamingBubbles[mid] = bubble;
    }
    bubble.dataset.raw = (bubble.dataset.raw || "") + (ev.delta || "");
    bubble.textContent = bubble.dataset.raw;
  } else if (ev.kind === "assistant_message") {
    const mid = ev.msg_id || "";
    const streamedEl = mid ? state.streamingBubbles[mid] : null;
    if (streamedEl) {
      streamedEl.classList.remove("streaming");
      streamedEl.textContent = ev.content;
      delete state.streamingBubbles[mid];
    } else if (ev.content) {
      const div = document.createElement("div");
      div.className = "prose-assistant";
      div.textContent = ev.content;
      stream.appendChild(div);
    }
  } else if (ev.kind === "tool_start") {
    $("runStatusText").textContent = `执行 ${ev.tool}...`;
    const det = document.createElement("details");
    det.className = "step-item";
    det.innerHTML = `
      <summary>
        <span class="step-left"><span class="step-check">…</span><span>${esc(ev.tool)}</span></span>
        <span class="step-dur">运行中</span>
      </summary>
      <div class="step-detail">${esc(JSON.stringify(ev.arguments, null, 2))}</div>
    `;
    stream.appendChild(det);
    state.pendingStepCards[ev.tool_call_id] = det;
  } else if (ev.kind === "tool_end") {
    const existing = state.pendingStepCards[ev.tool_call_id];
    const durText = ev.duration_ms >= 1000 ? `${(ev.duration_ms / 1000).toFixed(1)} s` : `${ev.duration_ms} ms`;
    if (existing) {
      existing.querySelector(".step-check").textContent = "✓";
      existing.querySelector(".step-dur").textContent = durText;
      existing.querySelector(".step-detail").textContent += `\n\n→ Result:\n${ev.result_preview}`;
      delete state.pendingStepCards[ev.tool_call_id];
    } else {
      const det = document.createElement("details");
      det.className = "step-item";
      det.innerHTML = `
        <summary>
          <span class="step-left"><span class="step-check">✓</span><span>${esc(ev.tool)}</span></span>
          <span class="step-dur">${esc(durText)}</span>
        </summary>
        <div class="step-detail">${esc(ev.result_preview)}</div>
      `;
      stream.appendChild(det);
    }
    refreshSystemStatus();
  } else if (ev.kind === "waiting_for_human") {
    $("hitlReason").textContent = ev.reason;
    $("hitlBanner").classList.remove("hidden");
    $("liveStageDot").className = "dot warn";
    $("runStatusText").textContent = "已暂停 · 点击「点开实时画面」完成人工交互";
  } else if (ev.kind === "human_resumed") {
    $("hitlBanner").classList.add("hidden");
    $("runStatusText").textContent = "人工已完成 · 恢复执行";
  } else if (ev.kind === "status_change") {
    $("runStatusText").textContent = ev.status === "completed" ? "任务已完成" : `状态：${ev.status}`;
    if (ev.status === "completed" || ev.status === "stopped") {
      $("btnStopRun").classList.add("hidden");
      $("hitlBanner").classList.add("hidden");
      refreshRecentRuns();
    }
  } else if (ev.kind === "error") {
    const div = document.createElement("div");
    div.className = "prose-assistant";
    div.style.color = "#f87171";
    div.textContent = `执行中止：${ev.error}`;
    stream.appendChild(div);
    $("btnStopRun").classList.add("hidden");
  }
  stream.scrollTop = stream.scrollHeight;
}

async function sendPrompt() {
  const prompt = $("agentPromptInput").value.trim();
  if (!prompt) return;
  $("agentPromptInput").value = "";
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
    $("activeRunTitle").textContent = res.title;
    refreshRecentRuns();
  } catch (e) {
    toast(e.message, true);
  }
}

$("btnSendPrompt").addEventListener("click", sendPrompt);
$("agentPromptInput").addEventListener("keydown", (e) => {
  if ((e.metaKey || e.ctrlKey) && e.key === "Enter") sendPrompt();
});

document.querySelectorAll(".suggestion-card").forEach((card) => {
  card.addEventListener("click", () => {
    $("agentPromptInput").value = card.dataset.prompt;
    $("agentPromptInput").focus();
  });
});

$("btnNewRun").addEventListener("click", () => {
  state.currentRunId = "";
  state.pendingStepCards = {};
  state.streamingBubbles = {};
  state.streamingReasonings = {};
  $("activeRunTitle").textContent = "新研究任务";
  $("chatStream").innerHTML = `<div class="empty-state"><h3>新会话已就绪</h3><p>在下方输入框描述您的自动化或逆向分析目标。</p></div>`;
  $("hitlBanner").classList.add("hidden");
  $("runStatusText").textContent = "探索与逆向模式 · 空闲";
  document.querySelector('[data-view="workspace"]').click();
});

$("btnStopRun").addEventListener("click", () => {
  if (state.currentRunId) api(`/api/agent/runs/${state.currentRunId}/stop`, { method: "POST" });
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

async function refreshRecentRuns() {
  try {
    const data = await api("/api/agent/runs");
    $("recentRunsList").innerHTML = (data.runs || [])
      .slice(0, 10)
      .map(
        (r) =>
          `<button class="recent-item ${r.id === state.currentRunId ? "active" : ""}" onclick="window.loadRun('${esc(r.id)}')">${esc(r.title)}</button>`
      )
      .join("");
  } catch (_) {}
}

window.loadRun = async (rid) => {
  state.currentRunId = rid;
  state.pendingStepCards = {};
  state.streamingBubbles = {};
  state.streamingReasonings = {};
  document.querySelector('[data-view="workspace"]').click();
  const data = await api(`/api/agent/runs/${rid}`);
  $("activeRunTitle").textContent = data.title;
  $("chatStream").innerHTML = "";
  (data.events || []).forEach((ev) => renderAgentEvent(ev));
  refreshRecentRuns();
};

// --- Direct Stage Controls ---
$("btnStartCamoufox").addEventListener("click", async () => {
  try {
    toast("正在对齐出口指纹并启动 Camoufox...");
    const r = await api("/api/browser/start", {
      method: "POST",
      body: { use_slot_id: 1, use_proxy: true, block_heavy_media: $("chkBlockMedia").checked },
    });
    setLiveStageOpen(true);
    connectNoVnc();
    toast(`Camoufox 已就绪 (${r.capture_id})`);
    refreshSystemStatus();
  } catch (e) {
    toast(e.message, true);
  }
});

$("directUrlForm").addEventListener("submit", async (e) => {
  e.preventDefault();
  const url = $("directUrlInput").value.trim();
  if (!url) return;
  try {
    toast(`正在访问 ${url}...`);
    await api("/api/browser/goto", { method: "POST", body: { url } });
    refreshSystemStatus();
  } catch (err) {
    toast(err.message, true);
  }
});

$("btnFlushArtifacts").addEventListener("click", async () => {
  try {
    const r = await api("/api/browser/export-artifacts", { method: "POST" });
    toast(`产物已落盘：HAR ${r.entry_count} 请求 · ${r.asset_count} 模块`);
  } catch (e) {
    toast(e.message, true);
  }
});

$("btnCrystallize").addEventListener("click", async () => {
  if (!state.currentRunId) return toast("请先运行一个会话任务", true);
  try {
    const r = await api(`/api/agent/runs/${state.currentRunId}/crystallize`, { method: "POST" });
    toast(`脚本已导出至 ${r.script_path}`);
  } catch (e) {
    toast(e.message, true);
  }
});

// --- View 2: REA Lab ---
async function refreshReaTab() {
  try {
    const fs = await api("/api/sandbox/fs/list?path=artifacts");
    const dirs = (fs.entries || []).filter((e) => e.is_dir);
    $("statArtifactsCount").textContent = String(dirs.length);
    $("reaArtifactSelect").innerHTML = dirs.length
      ? dirs.map((d) => `<option value="${esc(d.path)}">${esc(d.name)}</option>`).join("")
      : `<option value="">暂无已录制产物</option>`;
  } catch (_) {}
  await loadReaTools("");
  await refreshReaLedger();
}

async function loadReaTools(kw) {
  try {
    const r = await api(`/api/rea/tools?keyword=${encodeURIComponent(kw)}`);
    $("statReaToolsCount").textContent = `${r.count} 工具`;
    $("reaToolSelect").innerHTML = (r.tools || [])
      .map((t) => `<option value="${esc(t.name)}">${esc(t.name)}</option>`)
      .join("");
  } catch (_) {}
}

async function refreshReaLedger() {
  try {
    const r = await api("/api/rea/ledger");
    const list = r.ledger || [];
    $("statLedgerCount").textContent = `${list.length} 份`;
    $("reaLedgerBody").innerHTML = list
      .map(
        (item) => `
      <tr>
        <td class="primary-cell mono">${esc(item.tool)}</td>
        <td class="mono">${esc((item.parent_evidence_id || item.evidence_id || "-").slice(0, 18))}</td>
        <td>${
          item.parent_evidence_id
            ? `<button class="btn btn-sm" onclick="window.pageReaView('${esc(item.parent_evidence_id)}')">分页查看</button>`
            : "-"
        }</td>
      </tr>`
      )
      .join("");
  } catch (_) {}
}

window.pageReaView = async (evId) => {
  $("reaOutputPre").textContent = `正在调阅 ${evId} 模块分页...`;
  try {
    const res = await api("/api/rea/call", {
      method: "POST",
      body: {
        tool_name: "inspect_analysis_view",
        arguments: {
          source: { kind: "retained-evidence", evidence_id: evId },
          view: { kind: "page", collection: "modules", offset: 0, limit: 20 },
        },
      },
    });
    $("reaOutputPre").textContent = JSON.stringify(res, null, 2);
  } catch (e) {
    $("reaOutputPre").textContent = e.message;
  }
};

$("btnRefreshRea").addEventListener("click", refreshReaTab);
$("reaToolSearch").addEventListener("input", (e) => loadReaTools(e.target.value));

$("btnReaAnalyzeJs").addEventListener("click", async () => {
  const base = $("reaArtifactSelect").value;
  if (!base) return toast("暂无可分析的产物目录", true);
  $("reaOutputPre").textContent = "REA 正在执行 analyze_javascript_application (Summary-First)...";
  try {
    const res = await api("/api/rea/call", {
      method: "POST",
      body: {
        tool_name: "analyze_javascript_application",
        arguments: { input_path: `${base}/web_bundle`, format: "directory", detail: "summary" },
      },
    });
    $("reaOutputPre").textContent = JSON.stringify(res, null, 2);
    refreshReaLedger();
  } catch (e) {
    $("reaOutputPre").textContent = e.message;
  }
});

$("btnReaInspectHar").addEventListener("click", async () => {
  const base = $("reaArtifactSelect").value;
  if (!base) return toast("暂无可分析的产物目录", true);
  $("reaOutputPre").textContent = "REA 正在离线解析 network.har...";
  try {
    const res = await api("/api/rea/call", {
      method: "POST",
      body: {
        tool_name: "inspect_web_network_capture",
        arguments: { capture_path: `${base}/network.har`, format: "har" },
      },
    });
    $("reaOutputPre").textContent = JSON.stringify(res, null, 2);
    refreshReaLedger();
  } catch (e) {
    $("reaOutputPre").textContent = e.message;
  }
});

$("btnReaBuildEnv").addEventListener("click", async () => {
  const base = $("reaArtifactSelect").value;
  if (!base) return toast("暂无可导出的产物目录", true);
  const outDir = `/sandbox/workspace/agentenv_${Date.now()}`;
  $("reaOutputPre").textContent = `正在导出 AgentEnv -> ${outDir}...`;
  try {
    const res = await api("/api/rea/environment-build", {
      method: "POST",
      body: { har_path: `${base}/network.har`, output_dir: outDir },
    });
    $("reaOutputPre").textContent = JSON.stringify(res, null, 2);
  } catch (e) {
    $("reaOutputPre").textContent = e.message;
  }
});

$("btnCallReaCustom").addEventListener("click", async () => {
  try {
    const args = JSON.parse($("reaArgsInput").value || "{}");
    const res = await api("/api/rea/call", {
      method: "POST",
      body: { tool_name: $("reaToolSelect").value, arguments: args },
    });
    $("reaOutputPre").textContent = JSON.stringify(res, null, 2);
    refreshReaLedger();
  } catch (e) {
    toast(e.message, true);
  }
});

// --- View 3: Proxies & Maildesk ---
$("btnOpenProxyModal").addEventListener("click", () => $("proxyModal").classList.remove("hidden"));

async function refreshProxies() {
  try {
    const data = await api("/api/proxies");
    const slots = data.slots || [];
    const s1 = slots.find((s) => s.slot_id === 1);
    if (s1 && s1.mode !== "disabled") {
      const g = s1.geo_profile || {};
      $("proxyDot").className = "dot ok";
      $("proxyVal").textContent = g.country_code ? `${g.country_code} · ${g.ip}` : s1.mode;
      $("statActiveExitIp").textContent = g.ip || s1.mode;
      $("statActiveExitGeo").textContent = g.timezone
        ? `${g.timezone} · ↑ ${fmtBytes(s1.bytes_up)} / ↓ ${fmtBytes(s1.bytes_down)}`
        : "隧道已激活";
    }

    const pxs = data.proxies || [];
    $("statProxyCount").textContent = `${pxs.length} 可用`;
    $("proxiesTableBody").innerHTML = pxs.length
      ? pxs
          .map(
            (p) => `
        <tr>
          <td class="primary-cell"><div>${esc(p.label)}</div><span class="mono" style="font-size:11px;color:var(--text-muted);">${esc(p.masked_value)}</span></td>
          <td class="mono">${p.kind === "ghostproxies_key" ? "socks5h :1080" : "custom"}</td>
          <td class="mono">${esc(p.last_exit_ip || "-")}${p.last_country ? ` (${esc(p.last_country)})` : ""}</td>
          <td>${esc(p.status)}${p.quota_remaining_gb !== null ? ` · ${p.quota_remaining_gb} GB` : ""}</td>
          <td>
            <div class="row-actions">
              <button class="btn btn-sm" onclick="window.checkPx('${p.id}')">测活</button>
              <button class="btn btn-primary btn-sm" onclick="window.activatePx('${p.id}')">启用</button>
              <button class="btn btn-danger-ghost" onclick="window.removePx('${p.id}')">删除</button>
            </div>
          </td>
        </tr>`
          )
          .join("")
      : `<tr><td colspan="5" style="color:var(--text-muted);">暂未导入代理密钥，点击右上角「+ 导入代理密钥」添加。</td></tr>`;
  } catch (_) {}
}

window.checkPx = async (id) => {
  toast("正在经沙盒网关探测出口 GeoIP 与配额...");
  try {
    const r = await api(`/api/proxies/${id}/check`, { method: "POST" });
    toast(r.ok ? `出口可用: ${r.geo_profile?.ip} (${r.geo_profile?.country_code})` : `失败: ${r.error}`, !r.ok);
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
};

$("btnRefreshProxies").addEventListener("click", refreshProxies);
$("btnImportProxies").addEventListener("click", async () => {
  const txt = $("proxyImportText").value.trim();
  if (!txt) return;
  const r = await api("/api/proxies/import", {
    method: "POST",
    body: { raw_text: txt, region_default: $("proxyDefaultRegion").value },
  });
  $("proxyImportText").value = "";
  $("proxyModal").classList.add("hidden");
  toast(`导入完成：新增 ${r.added} 条`);
  refreshProxies();
});

$("btnRotateSlot1").addEventListener("click", async () => {
  try {
    const r = await api("/api/proxies/allocate", { method: "POST", body: { slot_id: 1 } });
    toast(`已轮换新出口: ${r.slot?.geo_profile?.ip || r.slot?.mode}`);
    refreshProxies();
  } catch (e) {
    toast(e.message, true);
  }
});

$("chkDirectFallback").addEventListener("change", () =>
  api("/api/system/settings", { method: "PUT", body: { allow_direct_egress_fallback: $("chkDirectFallback").checked } })
);
$("chkBlockMedia").addEventListener("change", () =>
  api("/api/system/settings", { method: "PUT", body: { block_heavy_media_default: $("chkBlockMedia").checked } })
);

// Maildesk
$("btnSaveMaildeskUrl").addEventListener("click", async () => {
  await api("/api/system/settings", { method: "PUT", body: { maildesk_base_url: $("maildeskUrlInput").value.trim() } });
  toast("邮桌地址已更新");
});

$("btnSyncMaildesk").addEventListener("click", async () => {
  try {
    const r = await api("/api/maildesk/sync", { method: "POST" });
    toast(r.online ? `同步成功：共 ${r.cached_accounts} 个可用邮箱` : `邮桌未连接: ${r.error}`, !r.online);
    refreshSystemStatus();
  } catch (e) {
    toast(e.message, true);
  }
});

async function refreshMailLeases() {
  try {
    const r = await api("/api/maildesk/leases");
    $("mailLeasesBody").innerHTML = (r.leases || [])
      .map(
        (l) => `
      <tr>
        <td class="primary-cell mono">${esc(l.email)}</td>
        <td class="mono">${esc(l.last_code || "-")}</td>
        <td><button class="btn btn-sm" onclick="window.queryMail('${esc(l.email)}')">取件</button></td>
      </tr>`
      )
      .join("");
  } catch (_) {}
}

window.queryMail = (email) => {
  $("mailQueryAddress").value = email;
  $("btnFetchMailNow").click();
};

$("btnLeaseMail").addEventListener("click", async () => {
  try {
    const r = await api("/api/maildesk/lease", { method: "POST", body: { target_scope: "manual", strategy: "cursor" } });
    $("mailQueryAddress").value = r.email;
    toast(`已分配邮箱: ${r.email}`);
    refreshMailLeases();
  } catch (e) {
    toast(e.message, true);
  }
});

$("btnFetchMailNow").addEventListener("click", async () => {
  const email = $("mailQueryAddress").value.trim();
  if (!email) return toast("请输入邮箱地址", true);
  $("mailMessagesList").innerHTML = `<div style="color:var(--text-muted);">正在检索收件箱与垃圾箱...</div>`;
  try {
    const r = await api("/api/maildesk/messages", { method: "POST", body: { email, include_sanitized_body: true } });
    const msgs = r.messages || [];
    $("mailMessagesList").innerHTML = msgs.length
      ? msgs
          .map(
            (m) => `
        <div class="kv-list">
          <div style="font-weight:600;color:var(--text-primary);">[${esc(m.folder)}] ${esc(m.subject)}</div>
          <div style="font-size:11.5px;color:var(--text-muted);">${esc(m.from)} · ${esc(m.received_at)}</div>
          <div class="mono" style="font-size:12px;">验证码: <strong>${esc(m.primary_code || "无")}</strong></div>
          <pre class="code-viewer" style="max-height:140px;">${esc(m.sanitized_body || m.sanitized_preview)}</pre>
        </div>`
          )
          .join("")
      : `<div style="color:var(--text-muted);">未查询到新邮件。</div>`;
  } catch (e) {
    toast(e.message, true);
  }
});

// --- View 4: AI Providers, Host Mounts, VFS & Audit ---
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

$("btnOpenMountModal").addEventListener("click", () => $("newMountModal").classList.remove("hidden"));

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

// Mounts
async function refreshMounts() {
  try {
    const r = await api("/api/mounts");
    $("mountsTableBody").innerHTML = (r.grants || [])
      .map((g) => {
        let btns = "";
        if (g.status === "pending") {
          btns = `<button class="btn btn-primary btn-sm" onclick="window.actGrant('${g.id}','approve')">批准</button>
                  <button class="btn btn-danger-ghost" onclick="window.actGrant('${g.id}','deny')">拒绝</button>`;
        } else if (g.status === "approved") {
          btns = `${g.mode === "rw" ? `<button class="btn btn-sm" onclick="window.actGrant('${g.id}','sync-back')">同步回宿主机</button>` : ""}
                  <button class="btn btn-danger-ghost" onclick="window.actGrant('${g.id}','revoke')">吊销</button>`;
        }
        return `<tr>
          <td class="mono">${esc(g.status)}</td>
          <td class="mono">${esc(g.mode)}</td>
          <td><div class="primary-cell mono">${esc(g.host_path)}</div><div class="mono" style="font-size:11px;color:var(--text-muted);">→ ${esc(g.sandbox_path)}</div></td>
          <td>${g.file_count} 文件 · ${fmtBytes(g.total_bytes)}</td>
          <td><div class="row-actions">${btns}</div></td>
        </tr>`;
      })
      .join("");
  } catch (_) {}
}

window.actGrant = async (id, act) => {
  try {
    await api(`/api/mounts/${id}/${act}`, { method: "POST" });
    toast(`已执行: ${act}`);
    refreshMounts();
    refreshSystemStatus();
  } catch (e) {
    toast(e.message, true);
  }
};

$("btnRefreshMounts").addEventListener("click", refreshMounts);
$("btnCreateMount").addEventListener("click", async () => {
  const hostPath = $("mountHostPath").value.trim();
  if (!hostPath) return;
  try {
    await api("/api/mounts/request", {
      method: "POST",
      body: {
        host_path: hostPath,
        mode: $("mountMode").value,
        ttl_seconds: Number($("mountTtl").value),
        reason: $("mountReason").value,
        auto_approve: true,
      },
    });
    $("mountHostPath").value = "";
    $("newMountModal").classList.add("hidden");
    toast("目录已安全投递至沙盒");
    refreshMounts();
  } catch (e) {
    toast(e.message, true);
  }
});

// Sandbox VFS
async function browseSandbox(subpath = "") {
  try {
    const r = await api(`/api/sandbox/fs/list?path=${encodeURIComponent(subpath)}`);
    $("sandboxPathInput").value = r.rel_path === "." ? "" : r.rel_path || "";
    $("sandboxFilesBody").innerHTML = (r.entries || [])
      .map(
        (e) => `
      <tr>
        <td class="primary-cell mono">${e.is_dir ? "📁" : "📄"} ${esc(e.name)}</td>
        <td>${e.is_dir ? "-" : fmtBytes(e.size)}</td>
        <td><button class="btn btn-sm" onclick="window.openVfs('${esc(e.rel_path)}', ${e.is_dir})">${e.is_dir ? "打开" : "编辑"}</button></td>
      </tr>`
      )
      .join("");
  } catch (_) {}
}

window.openVfs = async (rel, isDir) => {
  if (isDir) return browseSandbox(rel);
  const f = await api(`/api/sandbox/fs/read?path=${encodeURIComponent(rel)}`);
  $("sandboxEditPath").value = rel;
  $("sandboxEditor").value = f.content;
};

$("btnBrowseSandbox").addEventListener("click", () => browseSandbox($("sandboxPathInput").value));
$("btnSaveSandboxFile").addEventListener("click", async () => {
  await api("/api/sandbox/fs/write", {
    method: "POST",
    body: { path: $("sandboxEditPath").value, content: $("sandboxEditor").value },
  });
  toast("已写入沙盒");
  browseSandbox($("sandboxPathInput").value);
});

$("btnRunSandboxPy").addEventListener("click", async () => {
  $("sandboxExecOut").textContent = "沙盒执行中...";
  try {
    const r = await api("/api/sandbox/exec", { method: "POST", body: { code: $("sandboxEditor").value } });
    $("sandboxExecOut").textContent = `[exit ${r.exit_code} · ${r.duration_ms} ms]\n${r.stdout}${r.stderr ? "\n" + r.stderr : ""}`;
  } catch (e) {
    $("sandboxExecOut").textContent = e.message;
  }
});

// Audit & Docker Ops
async function refreshAuditLogs() {
  try {
    const r = await api("/api/system/audit-logs");
    $("auditTableBody").innerHTML = (r.logs || [])
      .map(
        (l) => `
      <tr>
        <td class="mono">${new Date(l.ts * 1000).toLocaleTimeString()}</td>
        <td class="mono">${esc(l.category)}</td>
        <td class="primary-cell mono">${esc(l.action)}</td>
        <td class="mono" style="font-size:11.5px;">${esc(JSON.stringify(l.detail))}</td>
      </tr>`
      )
      .join("");
  } catch (_) {}
}

$("btnRefreshAudit").addEventListener("click", refreshAuditLogs);
$("btnDockerUp").addEventListener("click", async () => {
  toast("正在拉起双容器沙盒集群...");
  const r = await api("/api/system/docker/up", { method: "POST" });
  toast(r.exit_code === 0 ? "容器已启动" : r.stderr, r.exit_code !== 0);
  refreshSystemStatus();
});
$("btnDockerDown").addEventListener("click", async () => {
  await api("/api/system/docker/down", { method: "POST" });
  toast("容器已停止");
  state.vncConnected = false;
  $("vncOverlay").classList.remove("hidden");
  refreshSystemStatus();
});

// Init
connectEventSocket();
refreshSystemStatus();
refreshProviders();
refreshRecentRuns();
refreshProxies();
setInterval(refreshSystemStatus, 12000);
