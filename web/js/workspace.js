import { $, api, copyText, esc, fmtBytes, state, toast } from "./core.js";
import { renderMarkdown } from "./chat.js";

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

// The cleanup scope select is a styled (`.select`) dropdown, so init.js wraps it in a
// `.dd` element and hides the native control. The wrapper is built at load time, which is
// why the select itself must not start out `hidden` (the enhancer skips hidden selects);
// a plain parent row is what gets toggled instead.
function toggleCleanupScope(show) {
  $("cleanupScopeRow").classList.toggle("hidden", !show);
}

$("btnCleanupSpace").onclick = () => {
  state.pendingDeleteSpace = { cleanup: true };
  $("confirmDeleteTitle").textContent = "清理工作空间";
  $("cleanupScope").value = "tmp";
  toggleCleanupScope(true);
  updateCleanupScope();
  $("confirmDeleteModal").classList.remove("hidden");
};
$("cleanupScope").onchange = updateCleanupScope;
function openDeleteSpaceConfirm(relPath, absPath, isDir) {
  toggleCleanupScope(false);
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

export {
  FOLDER_SVG,
  FILE_SVG,
  UP_SVG,
  COPY_PATH_SVG,
  DOWNLOAD_SVG,
  TRASH_SVG,
  PROTECTED_SANDBOX_ROOTS,
  triggerSpaceFileDownload,
  resetSpaceViewer,
  renderSpaceBreadcrumbs,
  browseSpaceDir,
  renderTextFileInViewer,
  openSpaceFile,
  updateCleanupScope,
  openDeleteSpaceConfirm,
  closeDeleteSpaceConfirm,
  copySelectedSpacePath,
};
