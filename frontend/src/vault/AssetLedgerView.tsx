import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import {
  Check,
  Clock,
  Copy,
  CreditCard,
  Download,
  Globe,
  KeyRound,
  Layers,
  Mail,
  Monitor,
  Play,
  RefreshCw,
  Search,
  ShieldCheck,
  Tag,
  Upload,
} from "lucide-react";
import { bilingual, useLocaleKey } from "@/i18n/locale";
import { ApiError } from "@/lib/api";
import { copyAsyncText, copyText, fmtDay, fmtRelative } from "@/lib/format";
import { toast } from "@/stores/toast";
import { useUi } from "@/stores/ui";
import {
  Button,
  Checkbox,
  EmptyState,
  IconButton,
  Pill,
  Select,
} from "@/components/ui/primitives";
import { PaginationBar } from "@/components/ui/PaginationBar";
import { siteInitial } from "./vaultMeta";
import {
  ALLOWED_EXPORT_FIELDS,
  DEFAULT_EXPORT_TEMPLATES,
  DEFAULT_FIELD_SPECS,
  fetchLedgerAssets,
  fetchLedgerSites,
  fetchLiveTotpCode,
  SECRET_EXPORT_FIELDS,
  type LedgerAsset,
  type LedgerExportTemplatePreset,
  type LedgerFieldSpec,
  type LedgerSiteSummary,
} from "./assetLedgerApi";
import { LedgerExportDialog } from "./LedgerExportDialog";
import { LedgerImportDialog } from "./LedgerImportDialog";

export interface AssetLedgerViewProps {
  initialSite?: string;
  onOpenRun?: (runId: string) => void;
}

const STATUS_TONE_MAP: Record<string, "ok" | "warn" | "err" | "idle" | "accent"> = {
  active: "ok",
  registered: "ok",
  ready: "ok",
  review: "warn",
  reserved: "accent",
  unknown: "warn",
  expired: "err",
  failed: "err",
};

function statusLabel(status: string): string {
  switch (status.toLowerCase()) {
    case "active":
      return bilingual("有效", "Active");
    case "review":
      return bilingual("待复核", "Review");
    case "expired":
      return bilingual("已失效", "Expired");
    case "registered":
      return bilingual("已注册", "Registered");
    case "reserved":
      return bilingual("预占中", "Reserved");
    case "unknown":
      return bilingual("待确认", "Unknown");
    case "failed":
      return bilingual("失败", "Failed");
    case "ready":
      return bilingual("就绪", "Ready");
    default:
      return status || "—";
  }
}

export function AssetLedgerView({ initialSite = "", onOpenRun }: AssetLedgerViewProps) {
  useLocaleKey();

  const [sites, setSites] = useState<LedgerSiteSummary[]>([]);
  const [assets, setAssets] = useState<LedgerAsset[]>([]);
  const [total, setTotal] = useState(0);
  const [templates, setTemplates] = useState<LedgerExportTemplatePreset[]>(DEFAULT_EXPORT_TEMPLATES);
  const [allowedFields, setAllowedFields] = useState<string[]>([...ALLOWED_EXPORT_FIELDS]);
  const [secretFields, setSecretFields] = useState<string[]>([...SECRET_EXPORT_FIELDS]);
  const [fieldSpecs, setFieldSpecs] = useState<LedgerFieldSpec[]>(DEFAULT_FIELD_SPECS);
  const [requiresPasswordForSecrets, setRequiresPasswordForSecrets] = useState(true);

  const [loading, setLoading] = useState(true);
  const [error, setError] = useState("");

  const [siteFilter, setSiteFilter] = useState(initialSite);
  const [statusFilter, setStatusFilter] = useState("all");
  const [query, setQuery] = useState("");
  const [onlyWithProfile, setOnlyWithProfile] = useState(false);
  const [onlyWithTotp, setOnlyWithTotp] = useState(false);

  const [page, setPage] = useState(1);
  const [pageSize, setPageSize] = useState(20);
  const [selectedKeys, setSelectedKeys] = useState<string[]>([]);

  const [exportDialogOpen, setExportDialogOpen] = useState(false);
  const [exportTargetKeys, setExportTargetKeys] = useState<string[] | null>(null);
  const [importDialogOpen, setImportDialogOpen] = useState(false);

  // Live one-click TOTP copy state per asset_key
  const [totpBusyKey, setTotpBusyKey] = useState("");
  const [totpCopiedInfo, setTotpCopiedInfo] = useState<{
    assetKey: string;
    remaining: number;
  } | null>(null);
  const totpCopiedTimerRef = useRef<number | null>(null);

  const loadAbortRef = useRef<AbortController | null>(null);
  const loadSeqRef = useRef(0);
  const mountedRef = useRef(true);

  useEffect(() => {
    mountedRef.current = true;
    const onHideSecrets = () => {
      setTotpCopiedInfo(null);
    };
    window.addEventListener("jh:hide-secrets", onHideSecrets);
    return () => {
      mountedRef.current = false;
      window.removeEventListener("jh:hide-secrets", onHideSecrets);
      loadAbortRef.current?.abort();
      if (totpCopiedTimerRef.current !== null) {
        window.clearTimeout(totpCopiedTimerRef.current);
      }
    };
  }, []);

  useEffect(() => {
    if (initialSite) setSiteFilter(initialSite);
  }, [initialSite]);

  // Reset pagination when filters change
  useEffect(() => {
    setPage(1);
  }, [siteFilter, statusFilter, query, onlyWithProfile, onlyWithTotp]);

  const load = useCallback(
    async (refreshSites = true) => {
      loadAbortRef.current?.abort();
      const controller = new AbortController();
      loadAbortRef.current = controller;
      const seq = ++loadSeqRef.current;
      setLoading(true);
      setError("");

      try {
        const offset = (page - 1) * pageSize;
        const [assetsRes, sitesRes] = await Promise.all([
          fetchLedgerAssets(
            {
              site: siteFilter || undefined,
              status: statusFilter !== "all" ? statusFilter : undefined,
              q: query.trim() || undefined,
              has_profile: onlyWithProfile ? true : undefined,
              has_totp: onlyWithTotp ? true : undefined,
              limit: pageSize,
              offset,
            },
            controller.signal
          ),
          refreshSites ? fetchLedgerSites(controller.signal) : Promise.resolve(null),
        ]);
        if (!mountedRef.current || seq !== loadSeqRef.current || controller.signal.aborted) return;

        setAssets(assetsRes.assets);
        setTotal(assetsRes.total);
        setTemplates(assetsRes.templates);
        setAllowedFields(assetsRes.allowed_fields);
        if (assetsRes.secret_fields) setSecretFields(assetsRes.secret_fields);
        if (assetsRes.field_specs) setFieldSpecs(assetsRes.field_specs);
        if (typeof assetsRes.requires_password_for_secrets === "boolean") {
          setRequiresPasswordForSecrets(assetsRes.requires_password_for_secrets);
        }
        if (sitesRes !== null) {
          setSites(sitesRes);
        }
      } catch (err) {
        if (!mountedRef.current || seq !== loadSeqRef.current || controller.signal.aborted) return;
        if (err instanceof DOMException && err.name === "AbortError") return;
        setError(
          err instanceof ApiError
            ? err.detail
            : err instanceof Error
              ? err.message
              : bilingual("账号资产台账加载失败", "Failed to load account asset ledger")
        );
      } finally {
        if (mountedRef.current && seq === loadSeqRef.current) {
          setLoading(false);
        }
      }
    },
    [siteFilter, statusFilter, query, onlyWithProfile, onlyWithTotp, page, pageSize]
  );

  useEffect(() => {
    const timer = window.setTimeout(() => {
      void load(true);
    }, query.trim() ? 180 : 0);
    return () => window.clearTimeout(timer);
  }, [load, query]);

  const totalAccountsAcrossSites = useMemo(
    () => sites.reduce((acc, row) => acc + Number(row.accounts_count || 0), 0),
    [sites]
  );

  const selectedKeySet = useMemo(() => new Set(selectedKeys), [selectedKeys]);
  const allPageSelected =
    assets.length > 0 && assets.every((item) => selectedKeySet.has(item.asset_key));

  const toggleSelectRow = (assetKey: string, checked: boolean) => {
    setSelectedKeys((prev) => {
      if (checked) return prev.includes(assetKey) ? prev : [...prev, assetKey];
      return prev.filter((k) => k !== assetKey);
    });
  };

  const toggleSelectPage = (checked: boolean) => {
    const pageKeys = assets.map((a) => a.asset_key);
    setSelectedKeys((prev) => {
      if (checked) {
        const next = new Set(prev);
        for (const k of pageKeys) next.add(k);
        return Array.from(next);
      }
      const drop = new Set(pageKeys);
      return prev.filter((k) => !drop.has(k));
    });
  };

  const openExportDialog = (overrideKeys?: string[]) => {
    setExportTargetKeys(overrideKeys ?? null);
    setExportDialogOpen(true);
  };

  const handleCopyAccount = async (text: string) => {
    if (!text) return;
    const ok = await copyText(text);
    if (ok) {
      toast(bilingual("已复制账号", "Account copied"));
    } else {
      toast(bilingual("复制失败", "Copy failed"), true);
    }
  };

  const handleCopyLiveTotp = async (asset: LedgerAsset) => {
    const entryId = asset.totp_entry_id;
    if (!entryId || totpBusyKey) return;
    setTotpBusyKey(asset.asset_key);
    let capturedRemaining = 30;
    try {
      const ok = await copyAsyncText(async () => {
        const res = await fetchLiveTotpCode(entryId, "copy");
        const cleanCode = String(res?.code ?? "").replace(/\s+/g, "");
        if (!cleanCode) {
          throw new Error(bilingual("动态验证码获取失败", "Failed to generate TOTP code"));
        }
        capturedRemaining = Math.max(1, Math.round(Number(res.remaining_seconds || 30)));
        return cleanCode;
      });
      if (!mountedRef.current) return;
      if (!ok) {
        toast(
          bilingual("复制失败，请检查剪贴板权限", "Copy failed. Check clipboard permissions."),
          true
        );
        return;
      }
      setTotpCopiedInfo({ assetKey: asset.asset_key, remaining: capturedRemaining });
      if (totpCopiedTimerRef.current !== null) window.clearTimeout(totpCopiedTimerRef.current);
      totpCopiedTimerRef.current = window.setTimeout(() => {
        totpCopiedTimerRef.current = null;
        setTotpCopiedInfo(null);
      }, 2600);
      toast(
        bilingual(
          `已复制实时 2FA 验证码（剩余 ${capturedRemaining}s）`,
          `Copied live 2FA code (${capturedRemaining}s remaining)`
        )
      );
    } catch (err) {
      if (!mountedRef.current) return;
      toast(
        err instanceof ApiError
          ? err.detail
          : err instanceof Error
            ? err.message
            : bilingual("动态验证码获取失败", "Failed to fetch live TOTP code"),
        true
      );
    } finally {
      if (mountedRef.current) setTotpBusyKey("");
    }
  };

  const handleNavigateRun = (runId: string) => {
    if (!runId) return;
    if (onOpenRun) {
      onOpenRun(runId);
      return;
    }
    useUi.getState().openRun(runId);
  };

  const activeExportKeys = exportTargetKeys ?? selectedKeys;

  return (
    <div className="flex min-h-0 min-w-0 flex-1 flex-col gap-3 bg-[var(--jh-canvas)] p-4 max-[720px]:p-3">
      {/* Top Site Summary Chips */}
      <div className="flex flex-none items-center gap-1.5 overflow-x-auto pb-0.5" aria-label={bilingual("站点台账汇总", "Ledger Site Summary")}>
        <button
          type="button"
          onClick={() => setSiteFilter("")}
          className={`inline-flex shrink-0 items-center gap-1.5 rounded-[8px] border px-2.5 py-1.5 text-[11.5px] transition-colors ${
            !siteFilter
              ? "border-[var(--jh-brand-line)] bg-[var(--jh-brand-soft)] font-medium text-[var(--jh-brand)]"
              : "border-[var(--jh-line)] bg-[var(--jh-elevated)] text-tx2 hover:border-[var(--jh-line-strong)] hover:text-tx"
          }`}
        >
          <Layers size={12.5} strokeWidth={1.8} />
          <span>{bilingual("全部站点", "All Sites")}</span>
          <span className="font-mono text-[10px] tabular-nums opacity-80">
            {totalAccountsAcrossSites || total}
          </span>
        </button>

        {sites.map((s) => {
          const active = siteFilter === s.site;
          return (
            <button
              key={s.site}
              type="button"
              onClick={() => setSiteFilter(active ? "" : s.site)}
              title={bilingual(
                `${s.site} · 账号 ${s.accounts_count} / 凭据 ${s.vault_count} / 邮箱 ${s.mail_count} / 环境 ${s.profile_count}`,
                `${s.site} · ${s.accounts_count} accounts / ${s.vault_count} vault / ${s.mail_count} mail / ${s.profile_count} profiles`
              )}
              className={`inline-flex shrink-0 items-center gap-1.5 rounded-[8px] border px-2 py-1 text-[11px] transition-colors ${
                active
                  ? "border-[var(--jh-brand-line)] bg-[var(--jh-brand-soft)] font-medium text-tx"
                  : "border-[var(--jh-line)] bg-[var(--jh-elevated)] text-tx2 hover:border-[var(--jh-line-strong)] hover:text-tx"
              }`}
            >
              <span className="grid h-[18px] w-[18px] place-items-center rounded-[4px] border border-[var(--jh-line)] bg-[var(--jh-canvas)] font-mono text-[9px] font-semibold uppercase text-tx2">
                {siteInitial(s.site)}
              </span>
              <span className="max-w-[140px] truncate font-mono">{s.site}</span>
              <span className="rounded bg-[var(--jh-sidebar)] px-1 font-mono text-[10px] tabular-nums text-tx3">
                {s.accounts_count}
              </span>
            </button>
          );
        })}
      </div>

      {/* Filter & Actions Toolbar */}
      <div className="flex flex-none flex-wrap items-center gap-2">
        <label className="flex min-h-[28px] max-sm:h-9 w-full sm:w-[230px] items-center gap-1.5 rounded-md border border-line bg-panel2 px-2 text-tx3 transition-[border-color,box-shadow] focus-within:border-accent/65 focus-within:shadow-[0_0_0_3px_var(--accent-soft)]">
          <Search size={13} strokeWidth={1.7} className="shrink-0" />
          <input
            className="min-w-0 flex-1 bg-transparent text-[11.5px] text-tx outline-none placeholder:text-tx3"
            placeholder={bilingual("搜索站点 / 邮箱 / 环境 / 备注", "Search site / email / profile / notes")}
            value={query}
            onChange={(e) => setQuery(e.target.value)}
            aria-label={bilingual("搜索账号资产", "Search account assets")}
          />
        </label>

        <Select
          value={statusFilter}
          onChange={setStatusFilter}
          ariaLabel={bilingual("状态筛选", "Status filter")}
          size="sm"
          className="w-[122px]"
          options={[
            { value: "all", label: bilingual("全部状态", "All Statuses") },
            { value: "active", label: bilingual("有效", "Active") },
            { value: "review", label: bilingual("待复核", "Review") },
            { value: "expired", label: bilingual("已失效", "Expired") },
            { value: "registered", label: bilingual("已注册", "Registered") },
            { value: "reserved", label: bilingual("预占中", "Reserved") },
            { value: "unknown", label: bilingual("待确认", "Unknown") },
            { value: "failed", label: bilingual("失败", "Failed") },
          ]}
        />

        <button
          type="button"
          aria-pressed={onlyWithProfile}
          onClick={() => setOnlyWithProfile((v) => !v)}
          className={`inline-flex h-7 items-center gap-1.5 rounded-md border px-2.5 text-[11px] font-medium transition-colors ${
            onlyWithProfile
              ? "border-[var(--jh-brand-line)] bg-[var(--jh-brand-soft)] text-[var(--jh-brand)]"
              : "border-[var(--jh-line)] bg-[var(--jh-elevated)] text-tx2 hover:border-[var(--jh-line-strong)] hover:text-tx"
          }`}
        >
          <Monitor size={12} strokeWidth={1.8} />
          <span>{bilingual("仅含环境", "Has Profile")}</span>
        </button>

        <button
          type="button"
          aria-pressed={onlyWithTotp}
          onClick={() => setOnlyWithTotp((v) => !v)}
          className={`inline-flex h-7 items-center gap-1.5 rounded-md border px-2.5 text-[11px] font-medium transition-colors ${
            onlyWithTotp
              ? "border-teal/40 bg-teal/12 text-teal"
              : "border-[var(--jh-line)] bg-[var(--jh-elevated)] text-tx2 hover:border-[var(--jh-line-strong)] hover:text-tx"
          }`}
        >
          <Clock size={12} strokeWidth={1.8} />
          <span>{bilingual("仅含 TOTP", "Has TOTP")}</span>
        </button>

        <span className="flex-1" />

        <IconButton
          label={bilingual("刷新台账", "Refresh ledger")}
          onClick={() => void load(true)}
          disabled={loading}
        >
          <RefreshCw size={14} strokeWidth={1.7} className={loading ? "animate-spin" : ""} />
        </IconButton>

        <Button
          size="sm"
          onClick={() => setImportDialogOpen(true)}
        >
          <Upload size={13} strokeWidth={1.8} />
          {bilingual("一键导入", "Import")}
        </Button>

        <Button
          size="sm"
          variant="primary"
          disabled={total === 0 && selectedKeys.length === 0}
          onClick={() => openExportDialog()}
        >
          <Download size={13} strokeWidth={1.8} />
          {selectedKeys.length > 0
            ? bilingual(`导出所选 (${selectedKeys.length})`, `Export (${selectedKeys.length})`)
            : bilingual("一键导出", "Export")}
        </Button>
      </div>

      {/* Multi-select contextual action bar */}
      {selectedKeys.length > 0 && (
        <div className="flex flex-none flex-wrap items-center gap-2 rounded-lg border border-accent/35 bg-accent/8 px-3 py-1.5 text-[11.5px]">
          <span className="font-medium text-tx">
            {bilingual(`已选 ${selectedKeys.length} 个账号资产`, `${selectedKeys.length} account asset(s) selected`)}
          </span>
          <Button size="sm" variant="primary" onClick={() => openExportDialog(selectedKeys)}>
            <Download size={12} strokeWidth={1.8} />
            {bilingual("按模板导出所选", "Export Selected")}
          </Button>
          <button
            type="button"
            onClick={() => setSelectedKeys([])}
            className="ml-auto text-[11px] text-tx3 hover:text-tx"
          >
            {bilingual("取消选择", "Clear selection")}
          </button>
        </div>
      )}

      {/* Error banner */}
      {error && (
        <div className="rounded-md border border-danger/30 bg-danger/10 px-3 py-2 text-[11.5px] text-danger">
          {error}
          <button type="button" className="ml-2 underline" onClick={() => void load(true)}>
            {bilingual("重试", "Retry")}
          </button>
        </div>
      )}

      {/* Unified Asset Ledger Table */}
      <div className="jh-surface flex min-h-0 min-w-0 flex-1 flex-col overflow-hidden rounded-[11px]">
        <div className="min-h-0 flex-1 overflow-auto [contain:paint]">
          {!loading && assets.length === 0 ? (
            <EmptyState
              icon={ShieldCheck}
              title={bilingual("暂无关联的账号资产", "No correlated account assets")}
              desc={bilingual(
                "保存站点凭据、绑定邮箱或创建浏览器环境后，系统会自动按站点与账号聚合展示统一台账，也可直接一键导入。",
                "Save site credentials, track mailbox usages, or create browser profiles to populate the ledger, or import accounts in one click."
              )}
              className="py-12"
            >
              <Button size="sm" variant="primary" onClick={() => setImportDialogOpen(true)}>
                <Upload size={13} strokeWidth={1.8} />
                {bilingual("一键导入账号资产", "Import Account Assets")}
              </Button>
            </EmptyState>
          ) : (
            <table className="w-full table-fixed border-collapse text-left" style={{ minWidth: 960 }}>
              <colgroup>
                <col style={{ width: 34 }} />
                <col style={{ width: "24%" }} />
                <col style={{ width: "17%" }} />
                <col style={{ width: "15%" }} />
                <col style={{ width: "15%" }} />
                <col style={{ width: "11%" }} />
                <col style={{ width: "9%" }} />
                <col style={{ width: 122 }} />
              </colgroup>
              <thead>
                <tr className="h-9 whitespace-nowrap border-b border-[var(--jh-line)] bg-[var(--jh-sidebar)] text-[10px] font-semibold tracking-[.04em] text-tx3">
                  <th className="px-2">
                    <Checkbox
                      checked={allPageSelected}
                      onChange={toggleSelectPage}
                      label={bilingual("全选当前页", "Select current page")}
                    />
                  </th>
                  <th className="px-2.5">{bilingual("站点 / 账号", "Site / Account")}</th>
                  <th className="px-2.5">{bilingual("凭据能力", "Credentials")}</th>
                  <th className="px-2.5">{bilingual("关联邮箱", "Mailbox")}</th>
                  <th className="px-2.5">{bilingual("浏览器环境", "Browser Profile")}</th>
                  <th className="px-2.5">{bilingual("来源任务", "Source Run")}</th>
                  <th className="px-2.5">{bilingual("状态", "Status")}</th>
                  <th className="px-2.5 text-right">{bilingual("快捷操作", "Actions")}</th>
                </tr>
              </thead>
              <tbody className="divide-y divide-[var(--jh-line)] text-[12px]">
                {assets.map((asset) => {
                  const checked = selectedKeySet.has(asset.asset_key);
                  const isCopyingTotp = totpBusyKey === asset.asset_key;
                  const copiedTotp =
                    totpCopiedInfo?.assetKey === asset.asset_key ? totpCopiedInfo : null;
                  const tone = STATUS_TONE_MAP[asset.status.toLowerCase()] ?? "idle";
                  const usageTone =
                    STATUS_TONE_MAP[(asset.mail_info?.usage_status || "").toLowerCase()] ?? "idle";

                  return (
                    <tr
                      key={asset.asset_key}
                      className={`transition-colors hover:bg-[var(--jh-hover)]/65 ${
                        checked ? "bg-[var(--jh-brand-soft)]/35" : ""
                      }`}
                    >
                      <td className="px-2 py-2.5 align-top">
                        <Checkbox
                          checked={checked}
                          onChange={(next) => toggleSelectRow(asset.asset_key, next)}
                          label={asset.account || asset.site}
                        />
                      </td>

                      {/* Site & Account */}
                      <td className="px-2.5 py-2.5 align-top">
                        <div className="flex min-w-0 flex-col gap-1">
                          <div className="flex min-w-0 items-center gap-1.5">
                            <span className="grid h-[18px] w-[18px] shrink-0 place-items-center rounded-[4px] border border-[var(--jh-line)] bg-[var(--jh-elevated)] font-mono text-[8.5px] font-semibold uppercase text-tx2">
                              {siteInitial(asset.site)}
                            </span>
                            <span className="truncate font-mono text-[11px] font-medium text-tx" title={asset.site}>
                              {asset.site || bilingual("未标站点", "Untagged")}
                            </span>
                            {asset.vault_entry_ids.length > 1 && (
                              <span
                                className="shrink-0 rounded bg-[var(--jh-sidebar)] px-1 font-mono text-[9.5px] text-tx3"
                                title={bilingual(
                                  `已聚合 ${asset.vault_entry_ids.length} 条保险库凭据`,
                                  `${asset.vault_entry_ids.length} grouped vault entries`
                                )}
                              >
                                ×{asset.vault_entry_ids.length}
                              </span>
                            )}
                          </div>

                          <div className="flex min-w-0 items-center gap-1">
                            <button
                              type="button"
                              onClick={() => void handleCopyAccount(asset.email || asset.account)}
                              className="group inline-flex min-w-0 items-center gap-1 text-left font-mono text-[11.5px] text-tx2 hover:text-tx"
                              title={bilingual("点击复制账号", "Click to copy account")}
                            >
                              <span className="truncate">{asset.email || asset.account || "—"}</span>
                              {(asset.email || asset.account) && (
                                <Copy size={10.5} strokeWidth={1.7} className="shrink-0 opacity-0 transition-opacity group-hover:opacity-75" />
                              )}
                            </button>
                          </div>

                          {asset.tags.length > 0 && (
                            <div className="flex flex-wrap items-center gap-1 pt-0.5">
                              {asset.tags.slice(0, 3).map((tag) => (
                                <span
                                  key={tag}
                                  className="inline-flex items-center gap-0.5 rounded bg-[var(--jh-sidebar)] px-1.5 py-0.5 text-[9.5px] text-tx3"
                                >
                                  <Tag size={8.5} strokeWidth={1.8} />
                                  {tag}
                                </span>
                              ))}
                              {asset.tags.length > 3 && (
                                <span className="text-[9.5px] text-tx3">+{asset.tags.length - 3}</span>
                              )}
                            </div>
                          )}
                        </div>
                      </td>

                      {/* Capability Badges */}
                      <td className="px-2.5 py-2.5 align-top">
                        <div className="flex flex-wrap gap-1">
                          {asset.has_password && (
                            <Pill tone="accent" className="h-[20px] px-1.5 text-[10px]">
                              <KeyRound size={10} strokeWidth={1.8} />
                              {bilingual("密码", "Password")}
                            </Pill>
                          )}
                          {asset.has_token && (
                            <Pill tone="ok" className="h-[20px] px-1.5 text-[10px]">
                              Token
                            </Pill>
                          )}
                          {asset.has_api_key && (
                            <Pill tone="warn" className="h-[20px] px-1.5 text-[10px]">
                              API Key
                            </Pill>
                          )}
                          {asset.has_totp && (
                            <Pill tone="ok" className="h-[20px] px-1.5 text-[10px]">
                              <Clock size={10} strokeWidth={1.8} />
                              TOTP
                            </Pill>
                          )}
                          {asset.has_bank_card && (
                            <Pill tone="idle" className="h-[20px] px-1.5 text-[10px]">
                              <CreditCard size={10} strokeWidth={1.8} />
                              {bilingual("银行卡", "Card")}
                            </Pill>
                          )}
                          {!asset.has_password &&
                            !asset.has_token &&
                            !asset.has_api_key &&
                            !asset.has_totp &&
                            !asset.has_bank_card && (
                              <span className="text-[11px] text-tx3">—</span>
                            )}
                        </div>
                      </td>

                      {/* Linked Mailbox */}
                      <td className="px-2.5 py-2.5 align-top">
                        {asset.mail_info ? (
                          <div className="flex min-w-0 flex-col gap-1">
                            <div className="flex flex-wrap items-center gap-1">
                              {asset.mail_info.kind && (
                                <Pill tone="idle" className="h-[20px] px-1.5 text-[10px]">
                                  <Mail size={10} strokeWidth={1.8} />
                                  {asset.mail_info.kind}
                                </Pill>
                              )}
                              {asset.mail_info.usage_status && (
                                <Pill tone={usageTone} className="h-[20px] px-1.5 text-[10px]">
                                  {statusLabel(asset.mail_info.usage_status)}
                                </Pill>
                              )}
                            </div>
                            {asset.mail_info.mail_status && (
                              <span className="truncate text-[10px] text-tx3">
                                {bilingual("邮箱状态", "Mail")}: {statusLabel(asset.mail_info.mail_status)}
                              </span>
                            )}
                          </div>
                        ) : (
                          <span className="text-[11px] text-tx3">—</span>
                        )}
                      </td>

                      {/* Linked Browser Profile */}
                      <td className="px-2.5 py-2.5 align-top">
                        {asset.profile_info ? (
                          <div className="flex min-w-0 flex-col gap-1">
                            <Pill
                              tone="accent"
                              className="h-[20px] max-w-full px-1.5 text-[10px]"
                            >
                              <Monitor size={10} strokeWidth={1.8} className="shrink-0" />
                              <span className="truncate" title={asset.profile_info.name}>
                                {asset.profile_info.name}
                              </span>
                            </Pill>
                            <span className="flex items-center gap-1 truncate font-mono text-[10px] text-tx3">
                              <Globe size={9.5} strokeWidth={1.7} className="shrink-0" />
                              <span>{asset.profile_info.proxy_region || "any"}</span>
                              <span>·</span>
                              <span>
                                {asset.profile_info.cookie_count} {bilingual("Cookies", "cookies")}
                              </span>
                            </span>
                          </div>
                        ) : (
                          <span className="text-[11px] text-tx3">—</span>
                        )}
                      </td>

                      {/* Source Run */}
                      <td className="px-2.5 py-2.5 align-top">
                        {asset.run_id ? (
                          <button
                            type="button"
                            onClick={() => handleNavigateRun(asset.run_id)}
                            title={asset.run_title || asset.run_id}
                            className="inline-flex max-w-full items-center gap-1 rounded-md border border-[var(--jh-line)] bg-[var(--jh-elevated)] px-1.5 py-0.5 text-[10.5px] text-tx2 transition-colors hover:border-[var(--jh-brand-line)] hover:text-[var(--jh-brand)]"
                          >
                            <Play size={9.5} strokeWidth={2} className="shrink-0" />
                            <span className="truncate">
                              {asset.run_title || asset.run_id.slice(0, 12)}
                            </span>
                          </button>
                        ) : (
                          <span className="text-[11px] text-tx3">—</span>
                        )}
                      </td>

                      {/* Unified Status + Updated At */}
                      <td className="px-2.5 py-2.5 align-top">
                        <div className="flex flex-col items-start gap-1">
                          <Pill tone={tone} className="h-[20px] px-1.5 text-[10px]">
                            {statusLabel(asset.status)}
                          </Pill>
                          <span
                            className="font-mono text-[10px] text-tx3"
                            title={fmtDay(asset.updated_at)}
                          >
                            {fmtRelative(asset.updated_at)}
                          </span>
                        </div>
                      </td>

                      {/* Quick Actions: Live TOTP + Single Row Export */}
                      <td className="px-2.5 py-2.5 align-top text-right">
                        <div className="inline-flex items-center justify-end gap-1">
                          {asset.has_totp && asset.totp_entry_id && (
                            <Button
                              size="sm"
                              variant={copiedTotp ? "primary" : "outline"}
                              disabled={isCopyingTotp}
                              onClick={() => void handleCopyLiveTotp(asset)}
                              title={bilingual(
                                "一键复制实时 2FA 动态验证码（不显示种子明文）",
                                "Copy live 2FA TOTP code without revealing seed"
                              )}
                              className="h-[25px] px-2 text-[10.5px]"
                            >
                              {copiedTotp ? (
                                <>
                                  <Check size={11} strokeWidth={2} />
                                  <span className="font-mono">{copiedTotp.remaining}s</span>
                                </>
                              ) : (
                                <>
                                  <Clock size={11} strokeWidth={1.8} />
                                  <span>{bilingual("实时 TOTP", "Live TOTP")}</span>
                                </>
                              )}
                            </Button>
                          )}
                          <IconButton
                            size="sm"
                            label={bilingual("导出此账号", "Export this account")}
                            onClick={() => openExportDialog([asset.asset_key])}
                          >
                            <Download size={13} strokeWidth={1.7} />
                          </IconButton>
                        </div>
                      </td>
                    </tr>
                  );
                })}
              </tbody>
            </table>
          )}
        </div>

        <PaginationBar
          page={page}
          pageSize={pageSize}
          total={total}
          pageSizeOptions={[10, 20, 50]}
          disabled={loading}
          onPageChange={setPage}
          onPageSizeChange={setPageSize}
        />
      </div>

      {/* Import Dialog */}
      <LedgerImportDialog
        open={importDialogOpen}
        onClose={() => setImportDialogOpen(false)}
        defaultSite={siteFilter}
        onImported={() => void load(true)}
      />

      {/* Export Dialog */}
      <LedgerExportDialog
        open={exportDialogOpen}
        onClose={() => {
          setExportDialogOpen(false);
          setExportTargetKeys(null);
        }}
        selectedAssetKeys={activeExportKeys}
        totalFilteredCount={total}
        filters={{
          site: siteFilter || undefined,
          status: statusFilter !== "all" ? statusFilter : undefined,
          q: query.trim() || undefined,
          has_profile: onlyWithProfile ? true : undefined,
          has_totp: onlyWithTotp ? true : undefined,
        }}
        templates={templates}
        allowedFields={allowedFields}
        secretFields={secretFields}
        fieldSpecs={fieldSpecs}
        requiresPasswordForSecrets={requiresPasswordForSecrets}
      />
    </div>
  );
}
