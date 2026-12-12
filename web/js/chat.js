import { $, INITIAL_EMPTY_HTML, api, copyText, esc, fmtTime, paneFrame, state, toast } from "./core.js";
import { applyBrowserSnapshotToStage, refreshSystemStatus, setLiveStageOpen, switchView, syncActiveSessionBrowserState, syncChatWindowUrl, syncStagePowerState, updateDocumentTitle, updatePaneSelector, updateThreadSubbar } from "./shell.js";
import { refreshRecentRuns, saveExpandedFolders } from "./sessions.js";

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
  if (parsed.error || parsed.ok === false) {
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
const stepPlanCards = new Map();

function planKey(runId, step) {
  return `${runId}:${step}`;
}

function setPlanNodeState(runId, step, callId, status, detail = "") {
  const card = stepPlanCards.get(planKey(runId, step));
  if (!card) return;
  const row = Array.from(card.querySelectorAll("[data-call-id]")).find((item) => item.dataset.callId === String(callId));
  if (!row) return;
  row.dataset.state = status;
  const stateEl = row.querySelector(".plan-node-state");
  if (stateEl) stateEl.textContent = detail || ({ queued: "等待", running: "执行中", success: "完成", error: "失败", skipped: "跳过" }[status] || status);
}

function renderToolPlan(ev) {
  const turn = ensureAssistantTurn(ev);
  hideTurnThinking(turn);
  const key = planKey(ev.run_id, ev.step);
  let card = stepPlanCards.get(key);
  if (card?.isConnected) return;

  const edges = Array.isArray(ev.edges) ? ev.edges : [];
  card = document.createElement("section");
  card.className = "execution-plan";
  card.setAttribute("aria-label", `步骤 ${ev.step ?? "—"} 执行计划`);
  const rows = edges.map((node) => {
    const parents = Array.isArray(node.depends_on) ? node.depends_on : [];
    const resources = Array.isArray(node.resources) ? node.resources : [];
    const policy = node.policy === "all_settled" ? "失败后仍运行" : "依赖成功后运行";
    const dependencyLabel = parents.length ? `依赖 ${esc(parents.join(", "))} · ${policy}` : "无前置依赖 · 可立即运行";
    return `<div class="plan-node" data-call-id="${esc(node.id || "")}" data-state="queued">
      <span class="plan-node-dot"></span>
      <span class="plan-node-main"><b>${esc(describeToolCall(String(node.tool || ""), {}).name)}</b>
        <small>${dependencyLabel}</small>
        ${resources.length ? `<small>资源：${esc(resources.join(" · "))}</small>` : ""}
      </span>
      <span class="plan-node-state">等待</span>
    </div>`;
  }).join("");
  card.innerHTML = `<div class="plan-head"><span>执行计划</span><span>步骤 #${esc(ev.step ?? "—")} · ${edges.length} 个调用</span></div><div class="plan-nodes">${rows || '<small class="plan-empty">没有可展示的依赖关系</small>'}</div>`;
  appendExecutionNode(ev, turn, card);
  stepPlanCards.set(key, card);
  if (stepPlanCards.size > 120) {
    for (const [oldKey, oldCard] of stepPlanCards) {
      if (!oldCard.isConnected) stepPlanCards.delete(oldKey);
      if (stepPlanCards.size <= 100) break;
    }
  }
}

function renderRunDiagnostic(ev, title, summary, detail, tone = "") {
  const turn = ensureAssistantTurn(ev);
  hideTurnThinking(turn);
  const card = document.createElement("section");
  card.className = `run-diagnostic${tone ? ` ${tone}` : ""}`;
  const heading = document.createElement("div");
  heading.className = "run-diagnostic-head";
  const label = document.createElement("b");
  label.textContent = title;
  const meta = document.createElement("span");
  meta.textContent = summary;
  heading.append(label, meta);
  card.appendChild(heading);
  if (detail) {
    const body = document.createElement("pre");
    body.textContent = detail;
    card.appendChild(body);
  }
  appendExecutionNode(ev, turn, card);
}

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
const chatFind = { query: "", results: [], index: -1 };
function clearChatFindMarks() {
  document.querySelectorAll(".chat-find-target").forEach((node) => node.classList.remove("chat-find-target"));
  document.querySelectorAll(".chat-find-hit").forEach((node) => {
    node.replaceWith(document.createTextNode(node.textContent || ""));
  });
}
function highlightChatFindText(root, query) {
  if (!root || !query) return;
  const walker = document.createTreeWalker(root, NodeFilter.SHOW_TEXT, {
    acceptNode(node) {
      if (!node.nodeValue?.toLowerCase().includes(query.toLowerCase())) return NodeFilter.FILTER_REJECT;
      if (node.parentElement?.closest("button,script,style,textarea,input,.chat-find-hit")) return NodeFilter.FILTER_REJECT;
      return NodeFilter.FILTER_ACCEPT;
    },
  });
  const nodes = [];
  while (walker.nextNode()) nodes.push(walker.currentNode);
  const lowerQuery = query.toLowerCase();
  for (const node of nodes) {
    const text = node.nodeValue || "";
    const lower = text.toLowerCase();
    const fragment = document.createDocumentFragment();
    let cursor = 0;
    let at = lower.indexOf(lowerQuery);
    while (at >= 0) {
      if (at > cursor) fragment.appendChild(document.createTextNode(text.slice(cursor, at)));
      const mark = document.createElement("mark");
      mark.className = "chat-find-hit";
      mark.textContent = text.slice(at, at + query.length);
      fragment.appendChild(mark);
      cursor = at + query.length;
      at = lower.indexOf(lowerQuery, cursor);
    }
    if (cursor < text.length) fragment.appendChild(document.createTextNode(text.slice(cursor)));
    node.replaceWith(fragment);
  }
}
function activateChatFindResult(nextIndex) {
  if (!chatFind.results.length) return;
  chatFind.index = (nextIndex + chatFind.results.length) % chatFind.results.length;
  const target = chatFind.results[chatFind.index];
  document.querySelectorAll(".chat-find-hit.current").forEach((node) => node.classList.remove("current"));
  target.root.classList.add("chat-find-target");
  const mark = target.root.querySelector(".chat-find-hit");
  if (mark) mark.classList.add("current");
  target.root.scrollIntoView({ behavior: "smooth", block: "center" });
  const group = target.root.matches(".execution-group") ? target.root : target.root.querySelector(".execution-group");
  if (group) group.open = true;
  const tool = target.root.querySelector(".tool-group.folded");
  if (tool && tool.textContent.toLowerCase().includes(chatFind.query.toLowerCase())) {
    tool.classList.add("wide");
    updateToolGroupFold(tool);
  }
  $("chatFindCount").textContent = `${chatFind.index + 1} / ${chatFind.results.length}`;
}
function searchChatTurns() {
  const query = $("chatFindInput").value.trim();
  clearChatFindMarks();
  chatFind.query = query;
  chatFind.results = [];
  chatFind.index = -1;
  const turns = [...$("chatStream").querySelectorAll(".col > .turn")];
  if (query) {
    for (const turn of turns) {
      if (!turn.textContent.toLowerCase().includes(query.toLowerCase())) continue;
      highlightChatFindText(turn, query);
      chatFind.results.push({ root: turn });
    }
    for (const group of [...($("inspectorLog")?.querySelectorAll(":scope > .execution-group") || [])]) {
      if (!group.textContent.toLowerCase().includes(query.toLowerCase())) continue;
      highlightChatFindText(group, query);
      chatFind.results.push({ root: group });
    }
  }
  const count = $("chatFindCount");
  count.textContent = query ? (chatFind.results.length ? `共 ${chatFind.results.length} 处` : "无结果") : "";
  $("btnChatFindPrev").disabled = chatFind.results.length < 2;
  $("btnChatFindNext").disabled = chatFind.results.length < 2;
  if (chatFind.results.length) activateChatFindResult(0);
}
function openChatFind() {
  $("chatFindbar").classList.remove("hidden");
  $("chatFindInput").focus();
  $("chatFindInput").select();
}
function closeChatFind() {
  $("chatFindbar").classList.add("hidden");
  clearChatFindMarks();
  chatFind.results = [];
  chatFind.index = -1;
  $("chatFindCount").textContent = "";
  $("chatFindInput").value = "";
  $("btnToggleChatFind").focus();
}
$("btnToggleChatFind").addEventListener("click", openChatFind);
$("btnCloseChatFind").addEventListener("click", closeChatFind);
$("btnChatFindPrev").addEventListener("click", () => activateChatFindResult(chatFind.index - 1));
$("btnChatFindNext").addEventListener("click", () => activateChatFindResult(chatFind.index + 1));
$("chatFindInput").addEventListener("input", searchChatTurns);
$("chatFindInput").addEventListener("keydown", (event) => {
  if (event.key === "Enter") {
    event.preventDefault();
    activateChatFindResult(chatFind.index + (event.shiftKey ? -1 : 1));
  } else if (event.key === "Escape") {
    event.preventDefault();
    closeChatFind();
  }
});
document.addEventListener("keydown", (event) => {
  if ((event.metaKey || event.ctrlKey) && event.key.toLowerCase() === "f" && !event.altKey) {
    event.preventDefault();
    if ($("chatFindbar").classList.contains("hidden")) openChatFind(); else $("chatFindInput").focus();
  }
});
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
  const foldBar = e.target.closest(".tool-fold");
  if (foldBar) {
    const grp = foldBar.parentElement;
    grp.classList.toggle("wide");
    updateToolGroupFold(grp);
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
$("inspectorLog").addEventListener("click", (e) => {
  const toolHead = e.target.closest(".tool-h");
  if (toolHead) {
    const card = toolHead.parentElement;
    if (card.classList.toggle("open")) renderToolDetails(card);
    return;
  }
  const foldBar = e.target.closest(".tool-fold");
  if (foldBar) {
    const group = foldBar.parentElement;
    group.classList.toggle("wide");
    updateToolGroupFold(group);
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
function createExecutionGroup(ev, userTurn) {
  const runId = String(ev.run_id || state.currentRunId || "");
  const group = document.createElement("details");
  group.className = "execution-group";
  group.open = true;
  group.dataset.runId = runId;
  const promptText = userTurn?.el?.querySelector(".msg-user")?.textContent?.trim() || "Сообщение";
  group.innerHTML = `
    <summary class="execution-summary">
      <span class="execution-mark">↗</span>
      <span class="execution-copy"><b></b><small class="execution-current">正在规划</small></span>
      <span class="execution-count">0 步</span>
      <span class="execution-status running"><i></i><span>运行中</span></span>
      <span class="execution-chevron">⌄</span>
    </summary>
    <div class="execution-body"><div class="execution-meta">由本次提问触发 <span>·</span> <span class="execution-progress">等待工具调用</span> <span>·</span> <span class="execution-duration">运行中</span></div><div class="execution-content"></div></div>`;
  group.querySelector(".execution-copy b").textContent = promptText.length > 52 ? `${promptText.slice(0, 52)}…` : promptText;
  const body = group.querySelector(".execution-content");
  const entry = { runId, el: group, body, turn: userTurn, startedAt: Date.parse(ev.ts || "") || Date.now(), count: 0, complete: 0 };
  $("inspectorEmpty")?.classList.add("hidden");
  $("inspectorLog")?.appendChild(group);
  updateInspectorMeta();
  state.activeExecutionGroup = entry;
  state.executionGroups.set(runId, entry);
  return entry;
}
function updateInspectorMeta() {
  const groups = [...($("inspectorLog")?.querySelectorAll(":scope > .execution-group") || [])];
  const calls = groups.reduce((sum, group) => sum + Number(group.querySelector(".execution-count")?.textContent.match(/\d+/)?.[0] || 0), 0);
  if ($("inspectorRunMeta")) $("inspectorRunMeta").textContent = `工具调用 · ${calls}`;
  $("inspectorEmpty")?.classList.toggle("hidden", groups.length > 0);
}
function getExecutionGroup(ev, turn) {
  const runId = String(ev?.run_id || state.currentRunId || "");
  const active = state.activeExecutionGroup;
  if (active && active.el.isConnected && (!runId || active.runId === runId)) return active;
  const existing = state.executionGroups.get(runId);
  if (existing?.el.isConnected) {
    state.activeExecutionGroup = existing;
    return existing;
  }
  const userTurn = turn?.el?.previousElementSibling;
  if (userTurn?.querySelector(".msg-user")) return createExecutionGroup(ev, { el: userTurn, bodyEl: userTurn.querySelector(".t-body") });
  return null;
}
function appendExecutionNode(ev, turn, node) {
  const group = getExecutionGroup(ev, turn);
  if (!group) return appendNodeToTurn(turn, node);
  group.body.appendChild(node);
  if (node.matches?.(".tool[data-tool]")) {
    group.count += 1;
    group.el.querySelector(".execution-count").textContent = `${group.count} 步`;
    updateInspectorMeta();
    group.el.querySelector(".execution-current").textContent = node.querySelector(".tool-name")?.textContent || "正在执行";
  }
  return group;
}
function updateExecutionGroup(ev, status = "running") {
  const group = getExecutionGroup(ev, null);
  if (!group) return;
  const statusEl = group.el.querySelector(".execution-status");
  statusEl.className = `execution-status ${status}`;
  const labels = { running: "运行中", completed: "已完成", error: "有失败", stopped: "已停止" };
  statusEl.querySelector("span").textContent = labels[status] || status;
  group.el.querySelector(".execution-progress").textContent = `${group.complete} / ${group.count} 步已返回`;
  if (status !== "running") {
    group.el.querySelector(".execution-current").textContent = status === "completed" ? "执行完成" : status === "error" ? "执行异常" : "执行已停止";
    group.el.querySelector(".execution-duration").textContent = `耗时 ${Math.max(0, Math.round((Date.now() - group.startedAt) / 1000))} 秒`;
    if (group.runId === String(ev?.run_id || state.currentRunId || "")) state.activeExecutionGroup = null;
    group.el.open = false;
  }
}
function appendNodeToTurn(turn, node) {
  if (turn.thinkingEl.parentElement === turn.bodyEl) {
    turn.bodyEl.insertBefore(node, turn.thinkingEl);
  } else {
    turn.bodyEl.appendChild(node);
  }
}
function ensureToolGroup(turn) {
  const parent = getExecutionGroup({}, turn)?.body || turn.bodyEl;
  const last = parent.lastElementChild;
  if (last && last.classList.contains("tool-group")) {
    return last;
  }
  const grp = document.createElement("div");
  grp.className = "tool-group";
  parent.appendChild(grp);
  return grp;
}

// A long run can stack a hundred tool cards into one column. Keep the newest few visible
// and fold the rest behind a single summary row; expanding is remembered per group, so a
// group the operator opened never re-collapses underneath them.
const TOOL_FOLD_LIMIT = 8;
const TOOL_FOLD_KEEP = 3;

function updateToolGroupFold(grp) {
  if (!grp) return;
  const cards = grp.querySelectorAll(":scope > .tool");
  const hidden = cards.length - TOOL_FOLD_KEEP;
  const wide = grp.classList.contains("wide");
  let bar = grp.querySelector(":scope > .tool-fold");

  if (hidden <= TOOL_FOLD_LIMIT - TOOL_FOLD_KEEP) {
    if (bar) bar.remove();
    grp.classList.remove("folded", "wide");
    return;
  }
  grp.classList.add("folded");
  if (!bar) {
    bar = document.createElement("button");
    bar.type = "button";
    bar.className = "tool-fold";
    grp.insertBefore(bar, grp.firstChild);
  }
  bar.textContent = wide
    ? `收起较早的 ${hidden} 次调用`
    : `已折叠较早的 ${hidden} 次调用 · 点击展开`;
  bar.setAttribute("aria-expanded", wide ? "true" : "false");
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

  if (ev.kind === "tool_plan") {
    renderToolPlan(ev);
    maybeScrollChat(false);
    return;
  }

  if (ev.kind === "failure_breaker" || (ev.tripped && ev.attempts && ev.tool)) {
    renderRunDiagnostic(
      ev,
      "重复失败熔断",
      `${ev.tool || "工具"} · ${ev.failure_kind || ev.error_kind || (ev.kind === "failure_breaker" ? "failure" : ev.kind)} · ${ev.attempts || "多"} 次`,
      "相同输入已被停止，避免继续执行无效重试。请查看失败调用详情并调整方案。",
      "warn"
    );
    maybeScrollChat(false);
    return;
  }

  if (ev.kind === "task_checkpoint") {
    const checkpoint = ev.checkpoint || {};
    const detail = [
      ...(Array.isArray(checkpoint.completed) ? checkpoint.completed.map((item) => `已完成：${item}`) : []),
      checkpoint.next_action ? `下一步：${checkpoint.next_action}` : "",
      ...(Array.isArray(checkpoint.acceptance_criteria) ? checkpoint.acceptance_criteria.map((item) => `验收：${item}`) : []),
    ].filter(Boolean).join("\n");
    renderRunDiagnostic(ev, "恢复检查点", checkpoint.label || "阶段进度已保存", detail, "checkpoint");
    maybeScrollChat(false);
    return;
  }

  if (ev.kind === "task_validation") {
    const report = ev.report || {};
    const checks = Array.isArray(report.checks) ? report.checks : [];
    const detail = checks.map((check) => `${check.passed ? "✓" : "✕"} ${check.name || "验收项"}${check.evidence ? ` — ${check.evidence}` : " — 缺少证据"}`).join("\n");
    renderRunDiagnostic(ev, "结果验收", report.ok ? "通过" : "未通过", `${report.goal || ""}${report.goal && detail ? "\n" : ""}${detail}`, report.ok ? "success" : "error");
    maybeScrollChat(false);
    return;
  }

  if (ev.kind === "user_message") {
    if (state.activeExecutionGroup?.el?.isConnected) {
      updateExecutionGroup({ run_id: state.activeExecutionGroup.runId }, "completed");
    }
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
    const group = createExecutionGroup(ev, { el: row, bodyEl: row.querySelector(".t-body") });
    state.runUserTurns.set(String(ev.run_id || state.currentRunId || ""), { el: row, bodyEl: row.querySelector(".t-body"), group });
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
    setPlanNodeState(ev.run_id, ev.step, ev.tool_call_id, "running");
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
    const execution = getExecutionGroup(ev, turn);
    if (execution) {
      execution.count += 1;
      execution.el.querySelector(".execution-count").textContent = `${execution.count} 步`;
      execution.el.querySelector(".execution-current").textContent = meta.name;
      execution.el.querySelector(".execution-progress").textContent = `${execution.complete} / ${execution.count} 步已返回`;
    }
    updateExecutionGroup(ev, "running");
    updateToolGroupFold(grp);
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
    let planState = ev.skipped ? "skipped" : summary.isError ? "error" : summary.isAborted ? "skipped" : "success";
    let planDetail = planState === "skipped" ? "跳过" : planState === "error" ? "失败" : "完成";
    if (ev.repeat_failure) planDetail = "熔断跳过";
    else if (ev.skipped && summary.parsed?.error_kind === "upstream_cancelled") planDetail = "依赖失败";
    setPlanNodeState(ev.run_id, ev.step, ev.tool_call_id, planState, planDetail);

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
      const execution = getExecutionGroup(ev, turn);
      if (execution) {
        execution.complete = Math.min(execution.count, execution.complete + 1);
        execution.el.querySelector(".execution-progress").textContent = `${execution.complete} / ${execution.count} 步已返回`;
        execution.el.querySelector(".execution-current").textContent = `${describeToolCall(ev.tool, {}).name} · ${summary.isError ? "失败" : "完成"}`;
      }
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
      const execution = getExecutionGroup(ev, turn);
      if (execution) {
        execution.count += 1;
        execution.complete += 1;
        execution.el.querySelector(".execution-count").textContent = `${execution.count} 步`;
        execution.el.querySelector(".execution-progress").textContent = `${execution.complete} / ${execution.count} 步已返回`;
        execution.el.querySelector(".execution-current").textContent = `${meta.name} · ${summary.isError ? "失败" : "完成"}`;
        if (summary.isError) {
          execution.el.querySelector(".execution-status").className = "execution-status error";
          execution.el.querySelector(".execution-status span").textContent = "有失败";
        }
      }
      updateToolGroupFold(grp);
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
    if (["completed", "stopped", "error"].includes(ev.status)) updateExecutionGroup(ev, ev.status === "completed" ? "completed" : ev.status);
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

  if (ev.kind === "task_completion") {
    const report = ev.validation === "passed" ? "验收通过" : ev.validation === "failed" ? "验收未通过" : "未执行验收";
    renderRunDiagnostic(
      ev,
      ev.status === "completed" ? "任务执行结束" : "任务未通过验收",
      report,
      ev.note || "",
      ev.status === "completed" && ev.validation === "passed" ? "success" : ev.status === "error" ? "error" : "warn"
    );
    updateExecutionGroup(ev, ev.status === "completed" ? "completed" : "error");
    maybeScrollChat(false);
    return;
  }

  if (ev.kind === "recovery_interrupted") {
    renderRunDiagnostic(ev, "服务重启恢复提示", "外部操作状态未知", ev.note || "继续前请检查当前状态。", "warn");
    maybeScrollChat(false);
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
    if (ev.hint) {
      const hint = document.createElement("div");
      hint.className = "turn-error-hint";
      hint.textContent = ev.hint;
      div.appendChild(hint);
    }
    appendExecutionNode(ev, turn, div);
    updateExecutionGroup(ev, "error");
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
  state.activeExecutionGroup = null;
  state.executionGroups.clear();
  state.runUserTurns.clear();
  stepPlanCards.clear();
  $("inspectorLog").innerHTML = "";
  updateInspectorMeta();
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

export {
  highlightJson,
  renderInlineMarkdown,
  isTableSeparator,
  splitTableRow,
  buildMarkdownList,
  renderMarkdown,
  scheduleBubbleMarkdown,
  TOOL_GLYPHS,
  describeToolCall,
  parseToolResultSummary,
  toolDetails,
  renderToolDetails,
  maybeScrollChat,
  ensureStreamCol,
  getSelectedModelLabel,
  ensureAssistantTurn,
  showTurnThinking,
  hideTurnThinking,
  appendNodeToTurn,
  ensureToolGroup,
  updateToolGroupFold,
  setComposerStatus,
  setRunStatePill,
  isOtpReason,
  buildInlineAskCard,
  finalizeAskCards,
  enterHitlWaiting,
  exitHitlWaiting,
  hitlSubmitting,
  resumeHuman,
  CHEV_SVG,
  generateClientRunId,
  renderAgentEvent,
  applyAgentEvent,
  autoResizeComposer,
  sendPrompt,
  resetChatState,
  getFolderNameById,
  updateActiveRunHeaderMeta,
  resetToEmptyWorkspace,
  finalizeAbortedFrontendState,
};
