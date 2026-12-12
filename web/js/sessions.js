import { $, api, chatPanes, copyText, esc, paneFrame, state, toast } from "./core.js";
import { applyRunMetaUpdate, switchView, syncActiveSessionBrowserState, syncChatWindowUrl, syncSidebarStrip, updateThreadSubbar } from "./shell.js";
import { applyAgentEvent, exitHitlWaiting, getFolderNameById, hideTurnThinking, maybeScrollChat, renderAgentEvent, resetChatState, resetToEmptyWorkspace, setComposerStatus, setRunStatePill, updateActiveRunHeaderMeta } from "./chat.js";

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

export {
  EXPANDED_FOLDERS_KEY,
  loadExpandedFolders,
  saveExpandedFolders,
  openNewFolderInput,
  closeNewFolderInput,
  submitNewFolder,
  closeFolderContextMenu,
  openFolderContextMenu,
  closeRunContextMenu,
  openRunContextMenu,
  patchRunMeta,
  deleteConversationRun,
  classifyRunGroup,
  fmtRunWhen,
  RUN_STATE_LABELS,
  describeRunSub,
  sessStatusClass,
  PIN_SVG,
  FOLDER_CHEV_SVG,
  SIDE_FOLDER_SVG,
  renderSessItemHtml,
  renderRecentRunsList,
  startSidebarRunRename,
  refreshRecentRuns,
  _runSearchTimer,
  startActiveHeaderRename,
  replayRun,
};
