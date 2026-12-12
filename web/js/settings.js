import { $, api, copyText, esc, fmtBytes, fmtRelativeCheck, state, toast } from "./core.js";
import { refreshSystemStatus, switchView } from "./shell.js";
import { autoResizeComposer, renderMarkdown, resumeHuman } from "./chat.js";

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
  $("provMaxTokens").value = "";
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
  $("provMaxTokens").value = Number(p.max_tokens) > 0 ? String(p.max_tokens) : "";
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
        max_tokens: Math.max(0, parseInt($("provMaxTokens").value, 10) || 0),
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

export {
  _runtimePollTimer,
  formatLogLineHtml,
  renderRuntimeCard,
  updateRuntimeFootIndicator,
  _appReloadWaitActive,
  waitForAppReloadComplete,
  renderAppVersionCard,
  renderRuntimeSummary,
  _changelogState,
  renderChangelogEntry,
  loadChangelog,
  toggleChangelog,
  refreshReaStatus,
  triggerCheckAppUpdate,
  triggerApplyAppUpdate,
  triggerRollbackApp,
  triggerCheckRuntimeUpdates,
  refreshProxies,
  stripUntrustedTags,
  describeMailboxKind,
  refreshMailAccounts,
  renderSavedICloudMasters,
  fetchMailboxMessages,
  renderProvidersTable,
  refreshProviders,
  fmtSessionAge,
  fmtUserAgent,
  refreshAuthSessions,
  scorePassword,
  syncPasswordStrength,
  syncSecurityPosture,
  doLogout,
};
