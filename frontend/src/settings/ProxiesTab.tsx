import { tr } from "@/i18n";
import { bilingual as bi, useLocale } from "@/i18n/locale";
import { NetworkPanel, networkMessage } from "./NetworkPanel";
import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { Eraser, Filter, Gauge, Plus, RefreshCw, Search, ShieldAlert, Trash2 } from "lucide-react";
import { Button, EmptyState, IconButton, Input, Panel, Pill, Segment, Select, Textarea } from "@/components/ui/primitives";
import { Dialog, useConfirm } from "@/components/ui/Dialog";
import { toast } from "@/stores/toast";
import { get, listOf } from "@/lib/api";
import { fmtBytes, fmtRelative } from "@/lib/format";
import type { SiteResourceStat } from "@/lib/types";
import {
  batchStatus,
  checkBatch,
  checkOne,
  clearProxies,
  dedupeProxiesByExitIp,
  importProxies,
  loadProxies,
  removeProxy,
  type ProxiesPayload,
  type ProxyBatchStatus,
  type SlotErrorEntry,
} from "./settingsApi";

function formatSlotError(entry: SlotErrorEntry): string {
  if (typeof entry === "string") return entry;
  if (!entry || typeof entry !== "object") return "";
  const msg = String(entry.error || "").trim();
  if (!msg) return "";
  if (typeof entry.at === "number" && Number.isFinite(entry.at) && entry.at > 0) {
    return `[${fmtRelative(entry.at)}] ${msg}`;
  }
  return msg;
}

const PROTOCOLS = [
  { value: "socks5h", label: "socks5h" },
  { value: "socks5", label: "socks5" },
  { value: "http", label: "http" },
  { value: "https", label: "https" },
];

function statusTone(status: string): { tone: "ok" | "warn" | "err" | "idle"; text: string } {
  switch (status) {
    case "active":
      return { tone: "ok", text: tr("激活") };
    case "ok":
    case "ready":
      return { tone: "ok", text: tr("可用") };
    case "pending":
      return { tone: "warn", text: tr("待测") };
    case "error":
    case "failed":
      return { tone: "err", text: tr("失败") };
    default:
      return { tone: "idle", text: status || tr("未知") };
  }
}

const PROXIES_PAGE_SIZE = 100;

export function ProxiesTab() {
  useLocale();
  const [data, setData] = useState<ProxiesPayload>({ proxies: [], slots: [] });
  const [siteStats, setSiteStats] = useState<SiteResourceStat[]>([]);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState("");
  const [importOpen, setImportOpen] = useState(false);
  const [rawText, setRawText] = useState("");
  const [protocol, setProtocol] = useState("socks5h");
  const [region, setRegion] = useState("any");
  const [importing, setImporting] = useState(false);
  const [deduping, setDeduping] = useState(false);
  const [startingBatch, setStartingBatch] = useState(false);
  const [batch, setBatch] = useState<ProxyBatchStatus | null>(null);
  const [checkingId, setCheckingId] = useState("");
  const [proxyQuery, setProxyQuery] = useState("");
  const [statusFilter, setStatusFilter] = useState<"all" | "ok" | "failed" | "untested">("all");
  const [countryFilter, setCountryFilter] = useState("all");
  const [proxyPage, setProxyPage] = useState(1);
  const [expandedSlotId, setExpandedSlotId] = useState("");
  const pollRef = useRef<number | undefined>(undefined);
  const mountedRef = useRef(true);
  const { confirm, confirmNode } = useConfirm();

  const load = useCallback(async () => {
    setLoading(true);
    setError("");
    try {
      const [proxiesRes, healthRes] = await Promise.all([
        loadProxies(),
        get<{ stats?: SiteResourceStat[] }>("/api/site-health?kind=proxy&limit=24").catch(() => ({ stats: [] })),
      ]);
      setData(proxiesRes);
      setSiteStats(listOf<SiteResourceStat>(healthRes, ["stats"]));
    } catch (err) {
      setError(err instanceof Error ? err.message : tr("代理池读取失败"));
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => {
    void load();
  }, [load]);

  const stopPolling = useCallback(() => {
    if (pollRef.current) window.clearTimeout(pollRef.current);
    pollRef.current = undefined;
  }, []);

  const poll = useCallback(async () => {
    stopPolling();
    try {
      const st = await batchStatus();
      if (!mountedRef.current) return;
      setBatch(st);
      if (st.running) {
        stopPolling();
        pollRef.current = window.setTimeout(() => void poll(), 1200);
      } else {
        await load();
      }
    } catch {
      stopPolling();
    }
  }, [load, stopPolling]);

  useEffect(() => {
    mountedRef.current = true;
    batchStatus()
      .then((st) => {
        if (!mountedRef.current) return;
        setBatch(st);
        if (st.running) {
          stopPolling();
          pollRef.current = window.setTimeout(() => void poll(), 1200);
        }
      })
      .catch(() => {
        /* ignore */
      });
    return () => {
      mountedRef.current = false;
      stopPolling();
    };
  }, [poll, stopPolling]);

  const stats = useMemo(() => {
    const total = data.proxies.length;
    const ok = data.proxies.filter((p) => p.status === "ok" || p.status === "ready" || p.status === "active").length;
    const failed = data.proxies.filter((p) => p.status === "error" || p.status === "failed").length;
    const active = data.proxies.find((p) => p.status === "active");
    const seenIps = new Set<string>();
    let duplicateIps = 0;
    for (const p of data.proxies) {
      if (p.kind === "ghostproxies_key") continue;
      const ip = (p.last_exit_ip ?? "").trim().toLowerCase();
      if (!ip) continue;
      if (seenIps.has(ip)) duplicateIps += 1;
      else seenIps.add(ip);
    }
    return { total, ok, failed, pending: total - ok - failed, active, duplicateIps };
  }, [data.proxies]);

  const availableCountries = useMemo(() => {
    const set = new Set<string>();
    for (const p of data.proxies) {
      const c = (p.last_country || p.region_default || "").trim().toUpperCase();
      if (c && c !== "ANY") set.add(c);
    }
    return Array.from(set).sort();
  }, [data.proxies]);

  useEffect(() => {
    if (countryFilter !== "all" && !availableCountries.includes(countryFilter)) {
      setCountryFilter("all");
    }
  }, [availableCountries, countryFilter]);

  const filteredProxies = useMemo(() => {
    const q = proxyQuery.trim().toLowerCase();
    return data.proxies.filter((p) => {
      const isOk = p.status === "ok" || p.status === "ready" || p.status === "active";
      const isFailed = p.status === "error" || p.status === "failed";
      if (statusFilter === "ok" && !isOk) return false;
      if (statusFilter === "failed" && !isFailed) return false;
      if (statusFilter === "untested" && (isOk || isFailed)) return false;
      if (countryFilter !== "all") {
        const c = (p.last_country || p.region_default || "").trim().toUpperCase();
        if (c !== countryFilter) return false;
      }
      if (q) {
        const hay = `${p.label || ""} ${p.masked_value || ""} ${p.last_exit_ip || ""} ${p.last_country || ""} ${p.region_default || ""} ${p.protocol || ""}`.toLowerCase();
        if (!hay.includes(q)) return false;
      }
      return true;
    });
  }, [data.proxies, proxyQuery, statusFilter, countryFilter]);

  useEffect(() => {
    setProxyPage(1);
  }, [proxyQuery, statusFilter, countryFilter]);

  const totalProxyPages = Math.max(1, Math.ceil(filteredProxies.length / PROXIES_PAGE_SIZE));
  const safeProxyPage = Math.min(proxyPage, totalProxyPages);
  useEffect(() => {
    if (proxyPage > totalProxyPages) {
      setProxyPage(totalProxyPages);
    }
  }, [proxyPage, totalProxyPages]);
  const pagedProxies = useMemo(() => {
    if (filteredProxies.length <= PROXIES_PAGE_SIZE) return filteredProxies;
    const start = (safeProxyPage - 1) * PROXIES_PAGE_SIZE;
    return filteredProxies.slice(start, start + PROXIES_PAGE_SIZE);
  }, [filteredProxies, safeProxyPage]);

  async function doImport() {
    if (!rawText.trim()) {
      toast(tr("先粘贴代理列表"), true);
      return;
    }
    setImporting(true);
    try {
      const res = await importProxies(rawText, protocol, region);
      toast(tr("已导入：新增 {0} · 更新 {1}", res.added ?? 0, res.updated ?? 0));
      setImportOpen(false);
      setRawText("");
      await load();
    } catch (err) {
      toast(err instanceof Error ? err.message : tr("导入失败"), true);
    } finally {
      setImporting(false);
    }
  }

  async function doBatch() {
    if (startingBatch || batch?.running) return;
    setStartingBatch(true);
    try {
      await checkBatch({ limit: 0, concurrency: 6 });
      if (!mountedRef.current) return;
      toast(tr("已开始全量测活"));
      await poll();
    } catch (err) {
      if (mountedRef.current) {
        toast(err instanceof Error ? err.message : tr("启动测活失败"), true);
      }
    } finally {
      if (mountedRef.current) setStartingBatch(false);
    }
  }

  async function doCheckOne(id: string) {
    setCheckingId(id);
    try {
      const res = await checkOne(id);
      const message = res.ok ? (res.warning ? networkMessage(res.warning) : tr("可用{0}", "")) : networkMessage(res.error || "");
      const chainTag = res.ok && res.chained ? ` · ${tr("链式")}` : "";
      toast(message + (res.latency_ms != null ? ` · ${Math.round(res.latency_ms)} ms` : "") + chainTag, !res.ok);
      await load();
    } catch (err) {
      toast(err instanceof Error ? err.message : tr("测活失败"), true);
    } finally {
      setCheckingId("");
    }
  }

  async function doClear(onlyFailed: boolean) {
    const ok = await confirm({
      title: onlyFailed ? tr("清理全部失败条目？") : tr("清空整个代理池？"),
      text: onlyFailed ? tr("仅移除状态为失败或错误的条目。") : tr("所有代理配置都会被移除，无法撤销。"),
      okText: onlyFailed ? tr("清理失败项") : tr("全部清空"),
      tone: "danger",
    });
    if (!ok) return;
    try {
      const res = await clearProxies(onlyFailed);
      toast(tr("已移除 {0} 条", res.removed));
      await load();
    } catch (err) {
      toast(err instanceof Error ? err.message : tr("清理失败"), true);
    }
  }

  async function doDedupeExitIp() {
    if (deduping || batch?.running) return;
    setDeduping(true);
    try {
      const preview = await dedupeProxiesByExitIp(true);
      if (preview.removed <= 0) {
        toast(tr("当前已测出口 IP 无重复项"));
        return;
      }
      const ok = await confirm({
        title: tr("按出口 IP 去重（预计移除 {0} 条）？", preview.removed),
        text: tr("每个相同出口 IP 仅保留状态最佳且延迟最低的 1 个节点，未测活节点、轮换密钥与活跃租约不受影响。"),
        okText: tr("确认去重"),
        tone: "danger",
      });
      if (!ok) return;
      const res = await dedupeProxiesByExitIp(false);
      toast(tr("去重完成：移除 {0} 条 · 保留 {1} 个独立出口 IP", res.removed, res.unique_ips));
      await load();
    } catch (err) {
      toast(err instanceof Error ? err.message : tr("去重失败"), true);
    } finally {
      setDeduping(false);
    }
  }

  async function doRemove(id: string, label: string) {
    const ok = await confirm({ title: tr("删除 {0}？", label), text: tr("该代理条目会从池中移除。"), okText: tr("删除"), tone: "danger" });
    if (!ok) return;
    try {
      await removeProxy(id);
      toast(tr("已删除"));
      await load();
    } catch (err) {
      toast(err instanceof Error ? err.message : tr("删除失败"), true);
    }
  }

  const progress = batch && batch.total > 0 ? Math.round((batch.checked / batch.total) * 100) : 0;

  return (
    <div className="flex flex-col gap-2.5">
      <NetworkPanel
        directEgress={data.direct_egress}
        settings={data.settings}
        onSettingsChange={(nextSettings) =>
          setData((prev) => ({
            ...prev,
            settings: nextSettings,
          }))
        }
        prepare={(url) => {
          setRawText(url);
          setProtocol("http");
          setRegion("any");
          setImportOpen(true);
        }}
      />
      <Panel
        title={tr("代理池")}
        extra={
          <span className="flex flex-wrap items-center gap-1.5">
            <Button size="sm" onClick={() => void load()} disabled={loading}>
              <RefreshCw size={12} strokeWidth={1.7} className={loading ? "animate-spin" : undefined} />
              {tr("刷新")}
            </Button>
            <Button size="sm" onClick={() => setImportOpen(true)}>
              <Plus size={12} strokeWidth={1.7} />
              {tr("导入")}
            </Button>
            <Button size="sm" onClick={() => void doBatch()} disabled={startingBatch || Boolean(batch?.running)}>
              <Gauge size={12} strokeWidth={1.7} />
              {startingBatch || batch?.running ? tr("测活中…") : tr("全量测活")}
            </Button>
            <Button
              size="sm"
              onClick={() => void doDedupeExitIp()}
              disabled={deduping || stats.duplicateIps === 0 || Boolean(batch?.running)}
            >
              <Filter size={12} strokeWidth={1.7} />
              {deduping
                ? tr("去重中…")
                : stats.duplicateIps > 0
                  ? tr("出口 IP 去重 ({0})", stats.duplicateIps)
                  : tr("出口 IP 去重")}
            </Button>
            <Button size="sm" onClick={() => void doClear(true)}>
              <Eraser size={12} strokeWidth={1.7} />
              {tr("清理失败")}
            </Button>
          </span>
        }
        bodyClassName="p-2.5"
      >
        {error && (
          <p role="alert" className="mb-2 rounded-md border border-danger/25 bg-danger/10 px-2 py-1.5 text-[11px] text-danger">
            {error}
          </p>
        )}

        <div className="grid grid-cols-2 gap-2 sm:grid-cols-4">
          {[
            [tr("条目"), String(stats.total), ""],
            [tr("可用"), String(stats.ok), "text-teal"],
            [tr("失败"), String(stats.failed), "text-danger"],
            [tr("待测"), String(stats.pending), ""],
          ].map(([label, value, tone]) => (
            <div key={label} className="rounded-md border border-line bg-panel2 px-2.5 py-2">
              <div className="text-[9.5px] text-tx3">{label}</div>
              <div className={`mt-0.5 font-mono text-[15px] font-semibold ${tone}`}>{value}</div>
            </div>
          ))}
        </div>

        {(batch?.running || (batch?.total ?? 0) > 0) && (
          <div className="mt-2.5 rounded-md border border-line bg-panel2 px-2.5 py-2">
            <div className="flex items-center gap-2 text-[10px] text-tx2">
              <span className="flex-1">
                {batch?.running
                  ? tr("测活中 {0}/{1}{2}", batch.checked, batch.total, batch.current ? ` · ${batch.current}` : "")
                  : tr("上次测活：成功 {0} · 失败 {1}", batch?.ok_count ?? 0, batch?.fail_count ?? 0)}
              </span>
              <span className="font-mono text-tx3">{progress}%</span>
            </div>
            <div className="mt-1.5 h-[3px] overflow-hidden rounded-full bg-accent/15">
              <div
                className="h-full rounded-full bg-[image:var(--btn-primary-bg)] transition-[width] duration-300"
                style={{ width: `${progress}%` }}
              />
            </div>
            {batch?.error && <div className="mt-1 text-[9.5px] text-danger">{batch.error}</div>}
          </div>
        )}

        {!!data.slots.length && (
          <div className="mt-2.5 rounded-md border border-line bg-panel2/60 px-2.5 py-2 text-[9.5px] text-tx3">
            <div className="flex flex-wrap items-center gap-1.5">
              <span>{tr("已分配槽位")}</span>
              {data.slots.map((s, i) => {
                const sid = String(s.slot_id ?? `slot${i}`);
                const fails = Number(s.failed_connects ?? 0);
                const avgMs = typeof s.avg_connect_ms === "number" && s.avg_connect_ms > 0 ? Math.round(s.avg_connect_ms) : null;
                const savedDirect = Number(s.bytes_saved_direct ?? 0);
                const formattedErrs = Array.isArray(s.recent_errors)
                  ? s.recent_errors.map(formatSlotError).filter(Boolean)
                  : [];
                const hasErrs = formattedErrs.length > 0;
                const isExpanded = expandedSlotId === sid;
                return (
                  <button
                    key={sid}
                    type="button"
                    onClick={() => hasErrs && setExpandedSlotId(isExpanded ? "" : sid)}
                    title={hasErrs ? formattedErrs.join("\n") : undefined}
                    className={`inline-flex items-center gap-1 rounded border px-1.5 py-0.5 font-mono transition-colors ${
                      fails > 0 ? "border-amber/40 bg-amber/8 text-tx2 hover:border-amber/70" : "border-line text-tx2"
                    } ${hasErrs ? "cursor-pointer" : "cursor-default"}`}
                  >
                    <span>{sid}</span>
                    {s.chained ? (
                      <span className="text-accent" title={s.masked_via_proxy || undefined}>
                        · {tr("链式")}
                      </span>
                    ) : null}
                    {s.exit_ip ? <span className="text-tx3">· {s.exit_ip}</span> : null}
                    {avgMs !== null ? <span className="text-teal">· {avgMs}ms</span> : null}
                    {savedDirect > 0 ? (
                      <span
                        className="text-teal"
                        title={bi("通过本机出口分流节省的代理流量", "Proxy bandwidth saved via host direct egress")}
                      >
                        · {bi(`已省 ${fmtBytes(savedDirect)}`, `saved ${fmtBytes(savedDirect)}`)}
                      </span>
                    ) : null}
                    {fails > 0 ? <span className="text-danger">· ✕{fails}</span> : null}
                  </button>
                );
              })}
            </div>
            {expandedSlotId && (() => {
              const target = data.slots.find((s, i) => String(s.slot_id ?? `slot${i}`) === expandedSlotId);
              const errLines = Array.isArray(target?.recent_errors)
                ? target.recent_errors.map(formatSlotError).filter(Boolean)
                : [];
              if (!errLines.length) return null;
              return (
                <div className="mt-1.5 rounded border border-danger/25 bg-danger/8 px-2 py-1.5 font-mono text-[9.5px] text-danger">
                  <div className="mb-0.5 flex items-center justify-between text-[9px] font-semibold">
                    <span>{tr("槽位 {0} 最近连接错误", expandedSlotId)}</span>
                    <button type="button" className="underline" onClick={() => setExpandedSlotId("")}>
                      {tr("收起")}
                    </button>
                  </div>
                  {errLines.slice(-5).map((e, idx) => (
                    <div key={idx} className="truncate" title={e}>
                      {e}
                    </div>
                  ))}
                </div>
              );
            })()}
          </div>
        )}

        {!!siteStats.length && (
          <div className="mt-2.5 rounded-md border border-line bg-panel2/75 px-2.5 py-2">
            <div className="mb-1.5 flex items-center gap-1.5 text-[10px] font-medium text-tx2">
              <ShieldAlert size={11.5} className="text-accent" />
              <span>{tr("站点级出口风控画像（自动降权冷却异常出口）")}</span>
            </div>
            <div className="flex flex-wrap gap-1.5">
              {siteStats.slice(0, 12).map((item) => (
                <span
                  key={`${item.site}:${item.resource_key}`}
                  title={item.last_reason || item.last_status}
                  className="inline-flex items-center gap-1.5 rounded border border-line bg-bg/70 px-2 py-0.5 font-mono text-[9.5px] text-tx2"
                >
                  <b className="text-tx">{item.site}</b>
                  <span className="text-tx3">{item.resource_key}</span>
                  <span className="text-teal">✓{item.ok_count}</span>
                  {item.fail_count > 0 && <span className="text-danger">✕{item.fail_count}</span>}
                  {item.cooling && <Pill tone="warn">{tr("冷却中")}</Pill>}
                </span>
              ))}
            </div>
          </div>
        )}

        <div className="mt-2.5 flex flex-wrap items-center gap-2">
          <Segment
            value={statusFilter}
            onChange={(v) => setStatusFilter(v)}
            options={[
              { value: "all", label: tr("全部") },
              { value: "ok", label: tr("可用") },
              { value: "failed", label: tr("失败") },
              { value: "untested", label: tr("未测") },
            ]}
          />
          {availableCountries.length > 0 && (
            <Select
              value={countryFilter}
              onChange={(v) => setCountryFilter(v)}
              ariaLabel={tr("国家地区筛选")}
              size="sm"
              className="w-[108px]"
              options={[
                { value: "all", label: tr("全部地区") },
                ...availableCountries.map((c) => ({ value: c, label: c })),
              ]}
            />
          )}
          <label className="ml-auto flex min-h-[28px] max-sm:h-9 w-full sm:w-[210px] items-center gap-1.5 rounded-md border border-line bg-panel2 px-2 text-tx3 transition-[border-color,box-shadow] focus-within:border-accent/65 focus-within:shadow-[0_0_0_3px_var(--accent-soft)]">
            <Search size={12} strokeWidth={1.7} className="shrink-0" />
            <input
              className="min-w-0 flex-1 bg-transparent text-[11px] text-tx outline-none placeholder:text-tx3"
              placeholder={tr("搜索出口 / IP / 协议…")}
              value={proxyQuery}
              onChange={(e) => setProxyQuery(e.target.value)}
              aria-label={tr("搜索代理节点")}
            />
          </label>
          <span className="font-mono text-[9.5px] text-tx3">
            {filteredProxies.length}/{data.proxies.length}
          </span>
        </div>

        <p className="mt-2 text-[10px] text-tx3 min-[720px]:hidden">{tr("左右滑动查看代理详情和操作")}</p>
        <div className="mt-2.5 overflow-x-auto rounded-md border border-line">
          <table className="w-full min-w-[700px] table-fixed border-collapse text-left">
            <thead>
              <tr>
                {[
                  [tr("出口"), "30%"],
                  [tr("协议"), "12%"],
                  [tr("地区"), "10%"],
                  [tr("延迟"), "12%"],
                  [tr("状态"), "12%"],
                  [tr("检查"), "12%"],
                  ["", "12%"],
                ].map(([label, w]) => (
                  <th
                    key={label}
                    style={{ width: w }}
                    className="h-7 border-b border-line bg-accent/5 px-2 text-[9px] font-semibold tracking-wide text-tx3"
                  >
                    {label}
                  </th>
                ))}
              </tr>
            </thead>
            <tbody>
              {pagedProxies.map((row) => {
                const st = statusTone(row.status);
                return (
                  <tr key={row.id} className="border-b border-line last:border-0 hover:bg-accent/6">
                    <td className="px-2 py-1.5">
                      <div className="truncate text-[11px] text-tx" title={row.label || row.masked_value}>
                        {row.label || tr("未命名")}
                      </div>
                      <div className="truncate font-mono text-[9px] text-tx3" title={row.masked_value}>
                        {row.masked_value}
                      </div>
                      {row.last_error && <div className="mt-0.5 break-words text-[10px] text-amber">{networkMessage(row.last_error)}</div>}
                    </td>
                    <td className="px-2 py-1.5">
                      <Pill tone="idle">{row.protocol || row.kind || "—"}</Pill>
                    </td>
                    <td className="truncate px-2 py-1.5 font-mono text-[10px] text-tx3">
                      {row.last_country || row.region_default || "any"}
                    </td>
                    <td className="px-2 py-1.5 font-mono text-[10px] text-tx3">
                      {row.last_latency_ms ? `${Math.round(row.last_latency_ms)} ms` : "—"}
                    </td>
                    <td className="px-2 py-1.5">
                      <Pill tone={st.tone}>{st.text}</Pill>
                    </td>
                    <td className="px-2 py-1.5 font-mono text-[9.5px] text-tx3">
                      {row.checked_at ? fmtRelative(row.checked_at) : tr("未测")}
                    </td>
                    <td className="px-2 py-1.5">
                      <div className="flex justify-end gap-0.5">
                        <IconButton
                          label={tr("测活 {0}", row.label || row.id)}
                          onClick={() => void doCheckOne(row.id)}
                          disabled={!!checkingId || Boolean(batch?.running)}
                        >
                          <Gauge
                            size={13}
                            strokeWidth={1.7}
                            className={checkingId === row.id ? "animate-pulse" : undefined}
                          />
                        </IconButton>
                        <IconButton
                          label={tr("删除 {0}", row.label || row.id)}
                          onClick={() => void doRemove(row.id, row.label || row.id)}
                          className="hover:bg-danger/12 hover:text-danger"
                        >
                          <Trash2 size={13} strokeWidth={1.7} />
                        </IconButton>
                      </div>
                    </td>
                  </tr>
                );
              })}
              {!filteredProxies.length && (
                <tr>
                  <td colSpan={7}>
                    {loading ? (
                      <div className="py-7 text-center text-[11px] text-tx3">{tr("正在读取代理池…")}</div>
                    ) : data.proxies.length > 0 ? (
                      <EmptyState title={tr("没有匹配的代理节点")} desc={tr("可调整搜索词、状态或地区筛选后重试。")} />
                    ) : (
                      <EmptyState title={tr("代理池为空")} desc={tr("导入 socks5h / http(s) 代理后可以全量测活并分配槽位。")}>
                        <Button size="sm" onClick={() => setImportOpen(true)}>
                          {tr("导入代理")}
                        </Button>
                      </EmptyState>
                    )}
                  </td>
                </tr>
              )}
            </tbody>
          </table>
        </div>
        {totalProxyPages > 1 && (
          <div className="mt-2 flex flex-wrap items-center justify-between gap-2 text-[10.5px] text-tx3">
            <span className="font-mono">
              {tr("第 {0} / {1} 页 · 共 {2} 条", safeProxyPage, totalProxyPages, filteredProxies.length)}
            </span>
            <div className="flex items-center gap-1.5">
              <Button
                size="sm"
                disabled={safeProxyPage <= 1}
                onClick={() => setProxyPage(Math.max(1, safeProxyPage - 1))}
              >
                {tr("上一页")}
              </Button>
              <Button
                size="sm"
                disabled={safeProxyPage >= totalProxyPages}
                onClick={() => setProxyPage(Math.min(totalProxyPages, safeProxyPage + 1))}
              >
                {tr("下一页")}
              </Button>
            </div>
          </div>
        )}
      </Panel>

      <Dialog
        open={importOpen}
        onClose={() => setImportOpen(false)}
        title={tr("导入代理")}
        description={tr("每行一条，支持 host:port、user:pass@host:port 或完整 URL；协议与地区按下方默认值补齐。")}
        width={500}
        footer={
          <>
            <Button size="sm" onClick={() => setImportOpen(false)}>
              {tr("取消")}
            </Button>
            <Button size="sm" variant="primary" onClick={() => void doImport()} disabled={importing}>
              {importing ? tr("导入中…") : tr("开始导入")}
            </Button>
          </>
        }
      >
        <div className="mt-3 flex flex-col gap-2">
          <Textarea
            rows={7}
            value={rawText}
            onChange={(e) => setRawText(e.target.value)}
            placeholder={"1.2.3.4:1080\nuser:pass@5.6.7.8:8080\nsocks5h://user:pass@9.9.9.9:1080"}
            className="font-mono text-[10.5px]"
            aria-label={tr("代理列表")}
          />
          <div className="flex flex-wrap items-center gap-2">
            <span className="text-[10px] text-tx3">{tr("协议")}</span>
            <Segment value={protocol} onChange={setProtocol} options={PROTOCOLS} />
            <span className="text-[10px] text-tx3">{tr("地区")}</span>
            <Input
              value={region}
              onChange={(e) => setRegion(e.target.value)}
              className="w-[90px]"
              aria-label={tr("默认地区")}
            />
          </div>
        </div>
      </Dialog>
      {confirmNode}
    </div>
  );
}
