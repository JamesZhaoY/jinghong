import { $, maxExtraPanes, paneFrame, state } from "./core.js";
import { SIDEBAR_COLLAPSED_KEY, SIDEBAR_WIDTH_KEY, THEME_KEY, addChatPane, applySidebarWidth, applyTheme, closeCmd, connectEventSocket, openCmd, paintCmd, receiveChatEvent, refreshSystemStatus, renderCmd, runCmd, setSidebarCollapsed, switchView, syncSidebarVisibility, updatePaneSelector } from "./shell.js";
import { doLogout, refreshProviders, refreshProxies, toggleChangelog } from "./settings.js";
import { closeFolderContextMenu, closeNewFolderInput, closeRunContextMenu, refreshRecentRuns } from "./sessions.js";
import { closeDeleteSpaceConfirm } from "./workspace.js";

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
$("mailStatusRow").addEventListener("click", () => switchView("mail"));

// --- On-Demand Runtimes (Camoufox + REA): Live Version, Disk Size, Repair & Upstream Updates ---
$("btnToggleChangelog")?.addEventListener("click", toggleChangelog);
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

// --- Theme: explicit local choice wins, otherwise follow prefers-color-scheme ---
const systemThemeMq = window.matchMedia("(prefers-color-scheme: dark)");
function storedTheme() {
  try {
    const raw = localStorage.getItem(THEME_KEY);
    return raw === "light" || raw === "dark" ? raw : "";
  } catch (_) {
    return "";
  }
}
(() => {
  const saved = storedTheme();
  applyTheme(saved || (systemThemeMq.matches ? "dark" : "light"), Boolean(saved));
})();
systemThemeMq.addEventListener("change", (event) => {
  if (storedTheme()) return;
  applyTheme(event.matches ? "dark" : "light", false);
});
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

// --- 弹窗无障碍层：role/aria-modal 补全 + 焦点进入/陷阱/归还 + Esc 兜底 ---
// 独立于各业务模块的开关逻辑：只观察 .modal-backdrop 的 class 属性变化，不改任何打开/关闭代码。
(() => {
  const FOCUSABLE = [
    "a[href]",
    "button:not([disabled])",
    'input:not([disabled]):not([type="hidden"])',
    "select:not([disabled])",
    "textarea:not([disabled])",
    "summary",
    '[contenteditable="true"]',
    '[tabindex]:not([tabindex="-1"])',
  ].join(",");

  // 这些弹窗的 Esc 已由上方全局 keydown 统一处理（init.js 第 173 行起），
  // 本层不得再关一次，否则会出现重复关闭 / 双次 toast / 焦点归还错位。
  const ESC_OWNED_ELSEWHERE = new Set([
    "proxyModal",
    "providerModal",
    "mailImportModal",
    "icloudConfigModal",
    "confirmDeleteModal",
  ]);

  const isModal = (el) => el instanceof Element && el.classList.contains("modal-backdrop");
  const isOpen = (el) => isModal(el) && !el.classList.contains("hidden");

  const visible = (el) => {
    if (!el || !el.isConnected) return false;
    if (el.closest(".hidden, [hidden]")) return false;
    if (el.getClientRects().length === 0) return false;
    const cs = getComputedStyle(el);
    return cs.visibility !== "hidden" && cs.display !== "none";
  };

  const focusables = (modal) => [...modal.querySelectorAll(FOCUSABLE)].filter(visible);

  const stack = [];
  const top = () => stack[stack.length - 1] || null;

  function label(modal) {
    if (modal.getAttribute("aria-label") || modal.getAttribute("aria-labelledby")) return;
    const heading = [...modal.querySelectorAll("h1, h2, h3")].find((h) => visible(h) && h.textContent.trim());
    if (heading) {
      if (!heading.id) heading.id = `${modal.id || "modal"}-title`;
      modal.setAttribute("aria-labelledby", heading.id);
    } else if (modal.id) {
      modal.setAttribute("aria-label", modal.id);
    }
  }

  function open(modal) {
    modal.setAttribute("role", "dialog");
    modal.setAttribute("aria-modal", "true");
    if (!modal.hasAttribute("tabindex")) modal.tabIndex = -1;
    label(modal);
    const entry = { el: modal, prev: document.activeElement };
    stack.push(entry);
    // 等业务代码本次同步调用栈结束（部分模块先填字段再显示），再落焦点。
    queueMicrotask(() => {
      if (!isOpen(modal)) return;
      const list = focusables(modal);
      if (list.length) list[0].focus({ preventScroll: true });
      else modal.focus({ preventScroll: true });
    });
  }

  function close(modal) {
    const idx = stack.findIndex((e) => e.el === modal);
    if (idx < 0) return;
    const [entry] = stack.splice(idx, 1);
    modal.removeAttribute("aria-modal");
    modal.removeAttribute("role");
    const active = document.activeElement;
    const escaped = !active || active === document.body || modal.contains(active);
    if (!escaped) return;
    const back = entry.prev;
    const fallback = stack.length ? focusables(top().el)[0] : null;
    const target = [back, fallback].find((el) => el && el.isConnected && visible(el));
    target?.focus({ preventScroll: true });
  }

  const sync = (el) => {
    const openNow = isOpen(el);
    const known = stack.some((e) => e.el === el);
    if (openNow && !known) open(el);
    else if (!openNow && known) close(el);
  };

  new MutationObserver((records) => {
    for (const r of records) {
      if (r.type === "attributes" && isModal(r.target)) sync(r.target);
    }
  }).observe(document.body, {
    subtree: true,
    attributes: true,
    attributeFilter: ["class"],
  });

  document.querySelectorAll(".modal-backdrop").forEach(sync);

  document.addEventListener("keydown", (e) => {
    const entry = top();
    if (!entry || !isOpen(entry.el)) return;
    if (e.key === "Escape") {
      if (ESC_OWNED_ELSEWHERE.has(entry.el.id)) return;
      const cancel = entry.el.querySelector('[id^="btnCancel"]');
      if (cancel) cancel.click();
      else entry.el.classList.add("hidden");
      return;
    }
    if (e.key !== "Tab") return;
    const list = focusables(entry.el);
    if (!list.length) {
      e.preventDefault();
      entry.el.focus({ preventScroll: true });
      return;
    }
    const first = list[0];
    const last = list[list.length - 1];
    const active = document.activeElement;
    // 焦点不在列表内（落在容器兜底点、弹窗外、或未被选择器覆盖的元素上）时一并收口。
    const outside = !entry.el.contains(active) || !list.includes(active);
    if (e.shiftKey && (outside || active === first)) {
      e.preventDefault();
      last.focus({ preventScroll: true });
    } else if (!e.shiftKey && (outside || active === last)) {
      e.preventDefault();
      first.focus({ preventScroll: true });
    }
  }, true);
})();
