import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import {
  AlertTriangle,
  Camera,
  Chrome,
  Clock,
  Cookie,
  Copy,
  Flame,
  Globe,
  KeyRound,
  Layers,
  Mail,
  Monitor,
  Pencil,
  Play,
  Plus,
  RefreshCw,
  Search,
  ShieldCheck,
  Tag,
  Trash2,
} from "lucide-react";
import { useConfirm } from "@/components/ui/Dialog";
import { Button, EmptyState, IconButton, Pill, Segment, Select } from "@/components/ui/primitives";
import { bilingual, useLocaleKey } from "@/i18n/locale";
import { ApiError } from "@/lib/api";
import { fmtRelative } from "@/lib/format";
import { useTopbarSlot } from "@/shell/topbarSlot";
import { toast } from "@/stores/toast";
import { useUi } from "@/stores/ui";
import { ProfileCloneDialog, ProfileCookiesDialog, ProfileDialog } from "./ProfileDialog";
import {
  captureProfileSession,
  deleteProfile,
  launchProfile,
  listEnrichedProfiles,
  loadProfileLinkOptions,
  type BrowserProfile,
  type BrowserProfileEngine,
  type ProfileLinkOptions,
} from "./profilesApi";

function siteInitial(site: string): string {
  const s = (site || "").replace(/^https?:\/\//i, "").replace(/^www\./i, "").trim();
  return (s[0] || "?").toUpperCase();
}

function osLabel(os: string | undefined): string {
  if (os === "macos") return "macOS";
  if (os === "linux") return "Linux";
  if (os === "windows") return "Windows";
  return bilingual("默认 OS", "Default OS");
}

export function ProfilesView() {
  const localeKey = useLocaleKey();
  const [profiles, setProfiles] = useState<BrowserProfile[]>([]);
  const [allTags, setAllTags] = useState<string[]>([]);
  const [allSites, setAllSites] = useState<string[]>([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState("");
  const [siteFilter, setSiteFilter] = useState("");
  const [tagFilter, setTagFilter] = useState("");
  const [engineFilter, setEngineFilter] = useState<"all" | BrowserProfileEngine>("all");
  const [query, setQuery] = useState("");
  const [siteQuery, setSiteQuery] = useState("");

  const [linkOptions, setLinkOptions] = useState<ProfileLinkOptions>({
    proxies: [],
    vaultEntries: [],
    mailAccounts: [],
  });

  const [dialogOpen, setDialogOpen] = useState(false);
  const [editingProfile, setEditingProfile] = useState<BrowserProfile | null>(null);
  const [cookiesProfile, setCookiesProfile] = useState<BrowserProfile | null>(null);
  const [cloneTarget, setCloneTarget] = useState<BrowserProfile | null>(null);

  const [busyMap, setBusyMap] = useState<Record<string, "launch" | "capture" | "delete">>({});
  const loadAbortRef = useRef<AbortController | null>(null);
  const { confirm, confirmNode } = useConfirm();

  const load = useCallback(
    async (silent = false) => {
      loadAbortRef.current?.abort();
      const ctrl = new AbortController();
      loadAbortRef.current = ctrl;
      if (!silent) setLoading(true);
      setError("");
      try {
        const data = await listEnrichedProfiles(
          { site: siteFilter, tag: tagFilter, q: query },
          ctrl.signal
        );
        if (ctrl.signal.aborted) return;
        setProfiles(Array.isArray(data.profiles) ? data.profiles : []);
        setAllTags(Array.isArray(data.tags) ? data.tags : []);
        setAllSites(Array.isArray(data.sites) ? data.sites : []);
      } catch (err) {
        if (ctrl.signal.aborted) return;
        setError(err instanceof ApiError ? err.detail : bilingual("加载浏览器环境失败", "Failed to load browser profiles"));
      } finally {
        if (!ctrl.signal.aborted) setLoading(false);
      }
    },
    [siteFilter, tagFilter, query]
  );

  const loadLinks = useCallback(async () => {
    try {
      const opts = await loadProfileLinkOptions();
      setLinkOptions(opts);
    } catch {
      /* optional linked resources */
    }
  }, []);

  useEffect(() => {
    void load();
    return () => loadAbortRef.current?.abort();
  }, [load]);

  useEffect(() => {
    void loadLinks();
  }, [loadLinks]);

  const openCreate = useCallback(() => {
    setEditingProfile(null);
    setDialogOpen(true);
    void loadLinks();
  }, [loadLinks]);

  const openEdit = useCallback(
    (prof: BrowserProfile) => {
      setEditingProfile(prof);
      setDialogOpen(true);
      void loadLinks();
    },
    [loadLinks]
  );

  const visibleProfiles = useMemo(() => {
    if (engineFilter === "all") return profiles;
    return profiles.filter((p) => p.engine === engineFilter);
  }, [profiles, engineFilter]);

  const summary = useMemo(() => {
    let chromeCount = 0;
    let camoucatCount = 0;
    let totalCookies = 0;
    let boundResources = 0;
    for (const p of profiles) {
      if (p.engine === "camoucat") camoucatCount += 1;
      else chromeCount += 1;
      totalCookies += Number(p.cookie_count || 0);
      if (p.proxy_id || p.mail_email || p.vault_entry_id) boundResources += 1;
    }
    return {
      total: profiles.length,
      chromeCount,
      camoucatCount,
      totalCookies,
      boundResources,
    };
  }, [profiles]);

  const filteredSites = useMemo(() => {
    const q = siteQuery.trim().toLowerCase();
    if (!q) return allSites;
    return allSites.filter((s) => s.toLowerCase().includes(q));
  }, [allSites, siteQuery]);

  const setProfileBusy = (id: string, op?: "launch" | "capture" | "delete") => {
    setBusyMap((prev) => {
      const next = { ...prev };
      if (op) next[id] = op;
      else delete next[id];
      return next;
    });
  };

  const handleLaunch = async (prof: BrowserProfile) => {
    if (busyMap[prof.id]) return;
    setProfileBusy(prof.id, "launch");
    try {
      const res = await launchProfile(prof.id, { reset: true });
      toast(
        bilingual(
          `已启动「${prof.name}」(${res.engine === "camoucat" ? "Camoucat" : "Chrome"})`,
          `Launched "${prof.name}" (${res.engine === "camoucat" ? "Camoucat" : "Chrome"})`
        )
      );
      useUi.getState().openStage("default");
      void load(true);
    } catch (err) {
      toast(
        err instanceof ApiError ? err.detail : bilingual("启动浏览器环境失败", "Failed to launch profile"),
        true
      );
    } finally {
      setProfileBusy(prof.id);
    }
  };

  const handleCapture = async (prof: BrowserProfile) => {
    if (busyMap[prof.id]) return;
    setProfileBusy(prof.id, "capture");
    try {
      const res = await captureProfileSession(prof.id);
      toast(
        bilingual(
          `已将当前会话保存到「${prof.name}」（${res.cookie_count} 条 Cookie）`,
          `Captured live session into "${prof.name}" (${res.cookie_count} cookies)`
        )
      );
      void load(true);
    } catch (err) {
      toast(
        err instanceof ApiError ? err.detail : bilingual("保存当前会话失败", "Failed to capture live session"),
        true
      );
    } finally {
      setProfileBusy(prof.id);
    }
  };

  const handleDelete = async (prof: BrowserProfile) => {
    const ok = await confirm({
      title: bilingual("删除这个浏览器环境？", "Delete this browser profile?"),
      text: bilingual(
        `环境「${prof.name}」及其加密保存的 ${prof.cookie_count} 条 Cookie 将被永久删除。`,
        `Profile "${prof.name}" and its ${prof.cookie_count} encrypted cookies will be permanently removed.`
      ),
      okText: bilingual("删除", "Delete"),
      tone: "danger",
    });
    if (!ok) return;
    setProfileBusy(prof.id, "delete");
    try {
      await deleteProfile(prof.id);
      toast(bilingual("已删除环境档案", "Profile deleted"));
      await load(true);
    } catch (err) {
      toast(err instanceof ApiError ? err.detail : bilingual("删除失败", "Failed to delete"), true);
    } finally {
      setProfileBusy(prof.id);
    }
  };

  const topbarActions = useMemo(
    () => (
      <>
        <Button size="sm" onClick={() => void load()}>
          <RefreshCw size={13} strokeWidth={1.7} />
          {bilingual("刷新", "Refresh")}
        </Button>
        <Button size="sm" variant="primary" onClick={openCreate}>
          <Plus size={13} strokeWidth={1.8} />
          {bilingual("新建环境", "New Profile")}
        </Button>
      </>
    ),
    [load, openCreate, localeKey]
  );
  const topbarSlot = useMemo(() => ({ actions: topbarActions }), [topbarActions]);
  useTopbarSlot(topbarSlot);

  const hasFilters = Boolean(siteFilter || tagFilter || engineFilter !== "all" || query.trim());

  return (
    <div className="grid min-h-0 flex-1 grid-cols-[228px_minmax(0,1fr)] grid-rows-[minmax(0,1fr)] bg-[var(--jh-canvas)] max-[980px]:grid-cols-1 max-[980px]:grid-rows-[auto_minmax(min-content,1fr)] max-[980px]:overflow-y-auto">
      <aside
        className="flex min-h-0 flex-col gap-2 border-r border-line bg-[var(--jh-sidebar)] p-2.5 max-[980px]:overflow-visible max-[980px]:border-r-0 max-[980px]:border-b"
        aria-label={bilingual("站点筛选", "Filter by site")}
      >
        <label className="flex min-h-[28px] max-sm:h-9 w-full flex-none items-center gap-1.5 rounded-md border border-line bg-panel2 px-2 text-tx3 transition-[border-color,box-shadow] focus-within:border-accent/65 focus-within:shadow-[0_0_0_3px_var(--accent-soft)]">
          <Search size={13} strokeWidth={1.7} className="shrink-0" />
          <input
            className="min-w-0 flex-1 bg-transparent text-[11.5px] text-tx outline-none placeholder:text-tx3"
            placeholder={bilingual("筛选站点", "Filter sites")}
            value={siteQuery}
            onChange={(e) => setSiteQuery(e.target.value)}
            aria-label={bilingual("筛选站点", "Filter sites")}
          />
        </label>

        <div className="flex min-h-0 flex-1 flex-col gap-1 overflow-y-auto max-[980px]:flex-none max-[980px]:flex-row max-[980px]:items-center max-[980px]:overflow-x-auto max-[980px]:overflow-y-visible max-[980px]:pb-0.5">
          <button
            type="button"
            onClick={() => setSiteFilter("")}
            className={`flex w-full flex-none items-center justify-between gap-2 rounded-[8px] border px-2.5 py-2 text-left transition-colors max-[980px]:w-auto ${
              siteFilter
                ? "border-transparent text-tx2 hover:bg-[var(--jh-hover)] hover:text-tx"
                : "border-[var(--jh-line-strong)] bg-[var(--jh-elevated)] text-tx shadow-[var(--jh-sheen)]"
            }`}
          >
            <span className="truncate text-[11.5px] font-medium">{bilingual("全部站点", "All Sites")}</span>
            <span className="shrink-0 font-mono text-[10px] tabular-nums text-tx3">{allSites.length}</span>
          </button>

          {filteredSites.map((s) => (
            <button
              key={s}
              type="button"
              onClick={() => setSiteFilter(s === siteFilter ? "" : s)}
              className={`flex w-full flex-none items-center gap-2 rounded-[8px] border px-2 py-1.5 text-left transition-colors max-[980px]:w-auto ${
                siteFilter === s
                  ? "border-[var(--jh-brand-line)] bg-[var(--jh-brand-soft)] text-tx"
                  : "border-transparent text-tx2 hover:bg-[var(--jh-hover)] hover:text-tx"
              }`}
              title={s}
            >
              <span className="grid h-[20px] w-[20px] flex-none place-items-center rounded-[5px] border border-[var(--jh-line)] bg-[var(--jh-elevated)] font-mono text-[9px] font-semibold uppercase text-tx2">
                {siteInitial(s)}
              </span>
              <span className="min-w-0 flex-1 truncate font-mono text-[11px]">{s}</span>
            </button>
          ))}

          {!filteredSites.length && !loading && (
            <p className="px-2 py-1 text-[10px] text-tx3">
              {allSites.length ? bilingual("没有匹配的站点", "No matching sites") : bilingual("尚无站点归类", "No sites yet")}
            </p>
          )}
        </div>

        <div className="mt-auto flex flex-none items-center border-t border-[var(--jh-line)] px-1 pt-2.5 max-[980px]:hidden">
          <span
            title={bilingual("0600 加密存储 · 审计留痕", "0600 encrypted storage · Audited")}
            className="inline-flex max-w-full items-center gap-1 overflow-hidden whitespace-nowrap rounded-md border border-teal/30 bg-teal/10 px-2 py-1 text-[10px] font-medium text-teal"
          >
            <ShieldCheck size={11} strokeWidth={1.8} className="shrink-0" />
            <span className="truncate">{bilingual("加密存储态 · 审计留痕", "Encrypted State · Audited")}</span>
          </span>
        </div>
      </aside>

      <div className="flex min-h-0 min-w-0 flex-col gap-3 overflow-y-auto p-4 max-[720px]:p-3">
        {/* Top summary strip */}
        <div className="grid flex-none grid-cols-1 gap-2.5 sm:grid-cols-3">
          <div className="jh-surface flex items-center justify-between rounded-[11px] px-3.5 py-2.5">
            <div>
              <div className="text-[10.5px] text-tx3">{bilingual("浏览器环境总数", "Total Profiles")}</div>
              <div className="mt-0.5 font-mono text-[18px] font-semibold tabular-nums text-tx">
                {summary.total}
              </div>
            </div>
            <span className="grid h-8 w-8 place-items-center rounded-lg border border-line bg-panel2 text-accent">
              <Layers size={15} strokeWidth={1.8} />
            </span>
          </div>

          <div className="jh-surface flex items-center justify-between rounded-[11px] px-3.5 py-2.5">
            <div>
              <div className="text-[10.5px] text-tx3">{bilingual("引擎分布", "Engine Breakdown")}</div>
              <div className="mt-1 flex items-center gap-2 text-[11.5px] font-medium">
                <span className="inline-flex items-center gap-1 text-[var(--jh-brand)]">
                  <Chrome size={12} strokeWidth={1.8} />
                  Chrome {summary.chromeCount}
                </span>
                <span className="text-tx3">·</span>
                <span className="inline-flex items-center gap-1 text-amber">
                  <Flame size={12} strokeWidth={1.8} />
                  Camoucat {summary.camoucatCount}
                </span>
              </div>
            </div>
            <span className="grid h-8 w-8 place-items-center rounded-lg border border-line bg-panel2 text-tx2">
              <Monitor size={15} strokeWidth={1.8} />
            </span>
          </div>

          <div className="jh-surface flex items-center justify-between rounded-[11px] px-3.5 py-2.5">
            <div>
              <div className="text-[10.5px] text-tx3">{bilingual("累计 Cookies / 绑定资源", "Total Cookies / Bound")}</div>
              <div className="mt-0.5 flex items-baseline gap-2">
                <span className="font-mono text-[18px] font-semibold tabular-nums text-tx">
                  {summary.totalCookies}
                </span>
                <span className="text-[10.5px] text-tx3">
                  {bilingual(`${summary.boundResources} 个已绑定`, `${summary.boundResources} linked`)}
                </span>
              </div>
            </div>
            <span className="grid h-8 w-8 place-items-center rounded-lg border border-line bg-panel2 text-teal">
              <Cookie size={15} strokeWidth={1.8} />
            </span>
          </div>
        </div>

        {/* Filter toolbar */}
        <div className="flex flex-none flex-wrap items-center gap-2">
          <Segment
            value={engineFilter}
            onChange={(v) => setEngineFilter(v)}
            options={[
              { value: "all" as const, label: bilingual("全部引擎", "All") },
              { value: "chrome" as const, label: "Chrome" },
              { value: "camoucat" as const, label: "Camoucat" },
            ]}
          />

          <span className="flex-1" />

          <label className="flex min-h-[28px] max-sm:h-9 w-full sm:w-[230px] items-center gap-1.5 rounded-md border border-line bg-panel2 px-2 text-tx3 transition-[border-color,box-shadow] focus-within:border-accent/65 focus-within:shadow-[0_0_0_3px_var(--accent-soft)]">
            <Search size={13} strokeWidth={1.7} className="shrink-0" />
            <input
              className="min-w-0 flex-1 bg-transparent text-[11.5px] text-tx outline-none placeholder:text-tx3"
              placeholder={bilingual("搜索名称 / 站点 / 标签 / 邮箱", "Search name, site, tag, mail…")}
              value={query}
              onChange={(e) => setQuery(e.target.value)}
              aria-label={bilingual("搜索环境档案", "Search browser profiles")}
            />
          </label>

          <IconButton label={bilingual("刷新", "Refresh")} onClick={() => void load()}>
            <RefreshCw size={14} strokeWidth={1.7} />
          </IconButton>

          <Button size="sm" variant="primary" className="sm:hidden" onClick={openCreate}>
            <Plus size={13} strokeWidth={1.8} />
            {bilingual("新建环境", "New Profile")}
          </Button>
        </div>

        {/* Tag filter pills */}
        {allTags.length > 0 && (
          <div className="flex flex-none flex-wrap items-center gap-1.5">
            <span className="inline-flex items-center gap-1 text-[10.5px] text-tx3">
              <Tag size={11} strokeWidth={1.8} />
              {bilingual("标签", "Tags")}:
            </span>
            {allTags.map((tag) => {
              const active = tagFilter.toLowerCase() === tag.toLowerCase();
              return (
                <button
                  key={tag}
                  type="button"
                  onClick={() => setTagFilter(active ? "" : tag)}
                  className={`inline-flex h-[22px] items-center rounded-md border px-2 text-[10.5px] font-medium transition-colors ${
                    active
                      ? "border-[var(--jh-brand-line)] bg-[var(--jh-brand-soft)] text-[var(--jh-brand)]"
                      : "border-line bg-panel text-tx2 hover:border-accent/35 hover:text-tx"
                  }`}
                >
                  #{tag}
                </button>
              );
            })}
            {hasFilters && (
              <button
                type="button"
                onClick={() => {
                  setSiteFilter("");
                  setTagFilter("");
                  setEngineFilter("all");
                  setQuery("");
                }}
                className="ml-1 text-[10.5px] text-tx3 underline hover:text-tx"
              >
                {bilingual("清除筛选", "Clear filters")}
              </button>
            )}
          </div>
        )}

        {error && (
          <div className="rounded-md border border-danger/30 bg-danger/10 px-3 py-2 text-[11px] text-danger">
            {error}
            <button type="button" className="ml-2 underline" onClick={() => void load()}>
              {bilingual("重试", "Retry")}
            </button>
          </div>
        )}

        {/* Profiles grid */}
        {loading ? (
          <div className="jh-surface flex h-40 items-center justify-center rounded-[11px] text-[12px] text-tx3">
            {bilingual("正在加载浏览器环境…", "Loading browser profiles…")}
          </div>
        ) : visibleProfiles.length === 0 ? (
          <div className="jh-surface rounded-[11px] py-6">
            <EmptyState
              icon={Layers}
              title={
                hasFilters
                  ? bilingual("没有匹配筛选条件的浏览器环境", "No matching browser profiles")
                  : bilingual("还没有浏览器环境档案", "No browser profiles yet")
              }
              desc={
                hasFilters
                  ? bilingual("尝试切换站点、标签或清空搜索词。", "Try clearing site, tag, or search filters.")
                  : bilingual(
                      "创建隔离的 Chrome / Camoucat 指纹环境，绑定代理、邮箱与凭据，一键启动或持久化登录态。",
                      "Create isolated Chrome or Camoucat profiles with linked proxy, mail, and vault credentials."
                    )
              }
            >
              {!hasFilters && (
                <Button variant="primary" size="sm" onClick={openCreate}>
                  <Plus size={13} strokeWidth={1.8} />
                  {bilingual("新建第一个环境", "Create First Profile")}
                </Button>
              )}
            </EmptyState>
          </div>
        ) : (
          <div className="grid grid-cols-1 gap-3 xl:grid-cols-2">
            {visibleProfiles.map((prof) => {
              const busyOp = busyMap[prof.id];
              const isBusy = Boolean(busyOp);
              const isCamoucat = prof.engine === "camoucat";
              return (
                <article
                  key={prof.id}
                  className="jh-surface flex flex-col gap-2.5 rounded-[12px] p-3.5 transition-[border-color,box-shadow] hover:border-[var(--jh-line-strong)]"
                >
                  {/* Card header */}
                  <div className="flex items-start justify-between gap-2">
                    <div className="min-w-0 flex-1">
                      <div className="flex flex-wrap items-center gap-1.5">
                        <h3 className="truncate text-[13px] font-semibold text-tx" title={prof.name}>
                          {prof.name}
                        </h3>
                        {prof.site && (
                          <span className="inline-flex h-[20px] items-center rounded-md border border-line bg-panel2 px-1.5 font-mono text-[10px] text-tx2">
                            {prof.site}
                          </span>
                        )}
                        <Pill tone={isCamoucat ? "warn" : "accent"}>
                          {isCamoucat ? <Flame size={10} strokeWidth={1.9} /> : <Chrome size={10} strokeWidth={1.9} />}
                          {isCamoucat ? "Camoucat" : "Chrome"}
                        </Pill>
                        {prof.state_unreadable && (
                          <Pill tone="err">
                            <AlertTriangle size={10} strokeWidth={1.9} />
                            {bilingual("存储态不可解密", "State unreadable")}
                          </Pill>
                        )}
                      </div>

                      {/* Fingerprint / locale / cookies / last used */}
                      <div className="mt-1.5 flex flex-wrap items-center gap-x-3 gap-y-1 text-[11px] text-tx3">
                        <span className="inline-flex items-center gap-1">
                          <Monitor size={11} strokeWidth={1.7} />
                          {osLabel(prof.fingerprint?.os)}
                        </span>
                        <span className="inline-flex items-center gap-1 font-mono text-[10.5px]">
                          <Globe size={11} strokeWidth={1.7} />
                          {prof.locale} · {prof.timezone}
                        </span>
                        <span className="inline-flex items-center gap-1 font-mono text-[10.5px] text-tx2">
                          <Cookie size={11} strokeWidth={1.7} className="text-teal" />
                          {prof.cookie_count} {bilingual("条 Cookie", "cookies")}
                        </span>
                        <span className="inline-flex items-center gap-1 text-[10.5px]">
                          <Clock size={11} strokeWidth={1.7} />
                          {prof.last_used_at
                            ? bilingual(`最近使用 ${fmtRelative(prof.last_used_at)}`, `Used ${fmtRelative(prof.last_used_at)}`)
                            : bilingual("尚未启动", "Never launched")}
                        </span>
                      </div>
                    </div>
                  </div>

                  {/* Bound resources chips */}
                  {(prof.linked_proxy || prof.proxy_id || (prof.proxy_region && prof.proxy_region !== "any") || prof.mail_email || prof.linked_vault || prof.vault_entry_id) && (
                    <div className="flex flex-wrap items-center gap-1.5">
                      {prof.linked_proxy ? (
                        <Pill tone={prof.linked_proxy.status === "active" ? "ok" : "idle"}>
                          <Globe size={10} strokeWidth={1.8} />
                          <span>
                            {prof.linked_proxy.label || prof.linked_proxy.id}
                            {prof.linked_proxy.country ? ` · ${prof.linked_proxy.country}` : ""}
                            {prof.linked_proxy.exit_ip ? ` (${prof.linked_proxy.exit_ip})` : ""}
                          </span>
                        </Pill>
                      ) : prof.proxy_id ? (
                        <Pill tone="idle">
                          <Globe size={10} strokeWidth={1.8} />
                          {prof.proxy_id}
                        </Pill>
                      ) : prof.proxy_region && prof.proxy_region !== "any" ? (
                        <Pill tone="idle">
                          <Globe size={10} strokeWidth={1.8} />
                          {bilingual(`区域: ${prof.proxy_region.toUpperCase()}`, `Region: ${prof.proxy_region.toUpperCase()}`)}
                        </Pill>
                      ) : null}

                      {prof.mail_email && (
                        <Pill tone={prof.linked_mail?.status === "ready" ? "ok" : "idle"}>
                          <Mail size={10} strokeWidth={1.8} />
                          <span className="max-w-[180px] truncate font-mono">{prof.mail_email}</span>
                        </Pill>
                      )}

                      {prof.linked_vault ? (
                        <Pill tone="accent">
                          <KeyRound size={10} strokeWidth={1.8} />
                          <span className="max-w-[180px] truncate">
                            {prof.linked_vault.label || prof.linked_vault.account || prof.linked_vault.id}
                          </span>
                        </Pill>
                      ) : prof.vault_entry_id ? (
                        <Pill tone="idle">
                          <KeyRound size={10} strokeWidth={1.8} />
                          {prof.vault_entry_id}
                        </Pill>
                      ) : null}
                    </div>
                  )}

                  {/* Tags & notes */}
                  {(prof.tags.length > 0 || prof.notes) && (
                    <div className="space-y-1">
                      {prof.tags.length > 0 && (
                        <div className="flex flex-wrap gap-1">
                          {prof.tags.map((tag) => (
                            <button
                              key={tag}
                              type="button"
                              onClick={() => setTagFilter(tagFilter.toLowerCase() === tag.toLowerCase() ? "" : tag)}
                              className="inline-flex h-[19px] items-center rounded border border-line bg-bg px-1.5 text-[10px] text-tx3 hover:border-accent/40 hover:text-accent"
                            >
                              #{tag}
                            </button>
                          ))}
                        </div>
                      )}
                      {prof.notes && (
                        <p className="line-clamp-2 text-[11px] leading-relaxed text-tx3" title={prof.notes}>
                          {prof.notes}
                        </p>
                      )}
                    </div>
                  )}

                  {/* Action bar */}
                  <div className="mt-auto flex flex-wrap items-center gap-1.5 border-t border-line pt-2.5">
                    <Button
                      size="sm"
                      variant="primary"
                      disabled={isBusy}
                      onClick={() => void handleLaunch(prof)}
                    >
                      <Play size={11} strokeWidth={2} />
                      {busyOp === "launch" ? bilingual("启动中…", "Launching…") : bilingual("一键打开", "Launch")}
                    </Button>

                    <Button
                      size="sm"
                      variant="outline"
                      disabled={isBusy}
                      onClick={() => void handleCapture(prof)}
                      title={bilingual("将当前实时浏览器的登录态和指纹保存到此环境", "Capture live browser state into this profile")}
                    >
                      <Camera size={11} strokeWidth={1.8} />
                      {busyOp === "capture" ? bilingual("保存中…", "Capturing…") : bilingual("保存当前会话", "Capture")}
                    </Button>

                    <Button
                      size="sm"
                      variant="outline"
                      disabled={isBusy}
                      onClick={() => setCookiesProfile(prof)}
                    >
                      <Cookie size={11} strokeWidth={1.8} />
                      Cookies
                    </Button>

                    <span className="flex-1" />

                    <IconButton
                      size="sm"
                      disabled={isBusy}
                      label={bilingual("克隆环境", "Clone profile")}
                      onClick={() => setCloneTarget(prof)}
                    >
                      <Copy size={13} strokeWidth={1.7} />
                    </IconButton>
                    <IconButton
                      size="sm"
                      disabled={isBusy}
                      label={bilingual("编辑环境", "Edit profile")}
                      onClick={() => openEdit(prof)}
                    >
                      <Pencil size={13} strokeWidth={1.7} />
                    </IconButton>
                    <IconButton
                      size="sm"
                      disabled={isBusy}
                      label={bilingual("删除环境", "Delete profile")}
                      className="hover:text-danger"
                      onClick={() => void handleDelete(prof)}
                    >
                      <Trash2 size={13} strokeWidth={1.7} />
                    </IconButton>
                  </div>
                </article>
              );
            })}
          </div>
        )}
      </div>

      <ProfileDialog
        open={dialogOpen}
        profile={editingProfile}
        defaultSite={siteFilter}
        linkOptions={linkOptions}
        onClose={() => setDialogOpen(false)}
        onSaved={() => void load(true)}
      />

      <ProfileCookiesDialog
        open={Boolean(cookiesProfile)}
        profile={cookiesProfile}
        onClose={() => setCookiesProfile(null)}
        onUpdated={(updated) => {
          setCookiesProfile(updated);
          void load(true);
        }}
      />

      <ProfileCloneDialog
        open={Boolean(cloneTarget)}
        profile={cloneTarget}
        onClose={() => setCloneTarget(null)}
        onCloned={() => void load(true)}
      />

      {confirmNode}
    </div>
  );
}

export interface ProfileSelectorProps {
  value: string;
  onChange: (profileId: string, profile?: BrowserProfile | null) => void;
  disabled?: boolean;
  className?: string;
  placeholder?: string;
  size?: "xs" | "sm" | "md";
}

/**
 * Compact drop-in selector for choosing a saved browser profile (e.g. inside TaskControls).
 */
export function ProfileSelector({
  value,
  onChange,
  disabled = false,
  className,
  placeholder,
  size = "sm",
}: ProfileSelectorProps) {
  useLocaleKey();
  const [profiles, setProfiles] = useState<BrowserProfile[]>([]);

  useEffect(() => {
    const ctrl = new AbortController();
    void listEnrichedProfiles({}, ctrl.signal)
      .then((res) => {
        if (!ctrl.signal.aborted) setProfiles(Array.isArray(res.profiles) ? res.profiles : []);
      })
      .catch(() => {
        /* non-fatal in selector */
      });
    return () => ctrl.abort();
  }, []);

  const options = useMemo(() => {
    const base = [
      {
        value: "",
        label: placeholder || bilingual("不使用环境档案（临时会话）", "No profile (ephemeral session)"),
      },
    ];
    const items = profiles.map((p) => {
      const engine = p.engine === "camoucat" ? "Camoucat" : "Chrome";
      const sitePart = p.site ? ` · ${p.site}` : "";
      return {
        value: p.id,
        label: `${p.name}${sitePart} [${engine} · ${p.cookie_count}]`,
      };
    });
    if (value && !items.some((i) => i.value === value)) {
      items.unshift({ value, label: value });
    }
    return [...base, ...items];
  }, [profiles, value, placeholder]);

  return (
    <Select
      size={size}
      searchable={profiles.length >= 6}
      disabled={disabled}
      className={className}
      ariaLabel={bilingual("浏览器环境档案", "Browser profile")}
      value={value}
      options={options}
      onChange={(nextId) => {
        const picked = profiles.find((p) => p.id === nextId) ?? null;
        onChange(nextId, picked);
      }}
    />
  );
}
