import { useEffect, useState } from "react";
import { ChevronRight, Globe2, ShieldCheck, X } from "lucide-react";
import { Dialog } from "@/components/ui/Dialog";
import { Button, IconButton, Input } from "@/components/ui/primitives";
import { bilingual as t } from "@/i18n/locale";
import { get } from "@/lib/api";
import { fmtRelative } from "@/lib/format";
import { useUi } from "@/stores/ui";
import { mentionedSites } from "./siteMatch";

interface Archive {
  site: string;
  docs: number;
  sources: number;
  vault: number;
  vault_exact: boolean;
  runs: number;
  updated_at: number;
}
interface History { id: string; title: string; updated_at: number }
const endpoint = "/api/site-archive";

function useArchive(refresh: number, enabled: boolean) {
  const [sites, setSites] = useState<Archive[]>();
  const [failed, setFailed] = useState(false);
  useEffect(() => {
    if (!enabled) return;
    const controller = new AbortController();
    const timer = window.setTimeout(() => {
      get<{ sites: Archive[] }>(endpoint, controller.signal).then((data) => {
        if (!controller.signal.aborted) {
          setFailed(false);
          setSites(data.sites);
        }
      }).catch(() => { if (!controller.signal.aborted) setFailed(true); });
    }, 250);
    return () => { clearTimeout(timer); controller.abort(); };
  }, [refresh, enabled]);
  return { sites, failed };
}

function counts(item: Archive) {
  return [
    [item.runs, t("任务", "runs")], [item.docs, t("文档", "docs")],
    [item.sources, t("源码", "sources")], [item.vault, t("凭据", "credentials")],
  ].filter(([count]) => count).map(([count, label]) => count + " " + label).join(" · ");
}

function SiteDialog({ item, close, onReference }: { item: Archive; close: () => void; onReference?: () => void }) {
  const [runs, setRuns] = useState<History[]>();
  const [failed, setFailed] = useState(false);
  const openSite = useUi((state) => state.openSiteIn);
  const openRun = useUi((state) => state.openRun);
  useEffect(() => {
    const controller = new AbortController();
    get<{ runs: History[] }>(endpoint + "?site=" + encodeURIComponent(item.site), controller.signal)
      .then((result) => { if (!controller.signal.aborted) setRuns(result.runs); })
      .catch(() => { if (!controller.signal.aborted) setFailed(true); });
    return () => controller.abort();
  }, [item.site]);
  return <Dialog open title={item.site} width={500} onClose={close} footer={<>
    <Button onClick={close}>{t("关闭", "Close")}</Button>
    {onReference && (item.docs > 0 || item.vault > 0) &&
      <Button variant="primary" onClick={onReference}>{t("选择引用", "Choose reference")}</Button>}
  </>}>
    <div className="flex flex-wrap gap-2">
      {item.docs > 0 && <Button size="sm" onClick={() => openSite("docs", item.site)}>{t("文档", "Docs")} · {item.docs}</Button>}
      {item.sources > 0 && <Button size="sm" onClick={() => openSite("sources", item.site)}>{t("源码", "Sources")} · {item.sources}</Button>}
      {item.vault > 0 && (item.vault_exact ? <Button size="sm" onClick={() => openSite("vault", item.site)}>{t("保险库", "Vault")} · {item.vault}</Button>
        : <span className="self-center text-xs text-tx3">{t("凭据", "Credentials")} · {item.vault}</span>)}
    </div>
    <h3 className="mb-1 mt-5 text-xs font-medium text-tx2">{t("相关任务", "Related tasks")}</h3>
    <div className="max-h-64 overflow-y-auto text-xs text-tx3">
      {failed ? t("记录读取失败", "Unable to load history") : !runs ? t("读取中…", "Loading…") : !runs.length ? t("暂无关联任务", "No related tasks") : runs.map((run) =>
        <button key={run.id} className="flex w-full items-center gap-2 border-b border-line py-2 text-left hover:text-accent" onClick={() => openRun(run.id)}>
          <span className="min-w-0 flex-1 truncate text-tx2">{run.title || run.id}</span>{fmtRelative(run.updated_at)}<ChevronRight size={13} />
        </button>)}
    </div>
  </Dialog>;
}

function SiteCard({ item, onOpen }: { item: Archive; onOpen: () => void }) {
  return (
    <button
      type="button"
      onClick={onOpen}
      className="group flex min-w-0 flex-col gap-1.5 rounded-lg border border-[var(--jh-line)] bg-[var(--jh-canvas)] p-3 text-left transition-[border-color,background] duration-150 hover:border-[var(--jh-brand-line)] hover:bg-[var(--jh-hover)]"
    >
      <span className="flex min-w-0 items-center gap-1.5">
        <Globe2 size={13} strokeWidth={1.7} className="flex-none text-tx3 transition-colors group-hover:text-accent" />
        <span className="min-w-0 flex-1 truncate font-mono text-[11.5px] font-medium text-tx" title={item.site}>
          {item.site}
        </span>
        <ChevronRight size={12} strokeWidth={1.7} className="flex-none text-tx3 transition-colors group-hover:text-accent" />
      </span>
      <span className="flex flex-wrap items-center gap-x-2 gap-y-0.5 text-[10px] text-tx3">
        <span className="whitespace-nowrap tabular-nums">
          {t("凭据", "credentials")} <b className="font-mono font-medium text-tx2">{item.vault}</b>
        </span>
        <span className="whitespace-nowrap tabular-nums">
          {t("文档", "docs")} <b className="font-mono font-medium text-tx2">{item.docs}</b>
        </span>
        <span className="whitespace-nowrap tabular-nums">
          {t("源码", "sources")} <b className="font-mono font-medium text-tx2">{item.sources}</b>
        </span>
        {item.updated_at > 0 && (
          <span className="ml-auto whitespace-nowrap font-mono text-[9.5px] text-tx3">
            {fmtRelative(item.updated_at)}
          </span>
        )}
      </span>
    </button>
  );
}

export function SiteArchive({ refreshed, sandboxOk }: { refreshed: number; sandboxOk?: boolean }) {
  const { sites, failed } = useArchive(refreshed, true);
  const [selected, setSelected] = useState<Archive>();
  const [filter, setFilter] = useState("");
  const rows = sites?.filter((item) => item.site.includes(filter.trim().toLowerCase()));
  return <section className="jh-surface min-w-0 rounded-[11px] p-3.5">
    <div className="mb-2.5 flex flex-wrap items-center justify-between gap-2">
      <h3 className="inline-flex shrink-0 items-center gap-1.5 text-[12.5px] font-medium text-tx">
        <Globe2 size={14} strokeWidth={1.7} className="text-tx3" />
        {t("站点资产", "Site archive")}
        {!!sites?.length && (
          <span className="rounded-full bg-[var(--jh-subtle)] px-1.5 py-0.5 font-mono text-[10px] tabular-nums text-tx2">
            {sites.length}
          </span>
        )}
      </h3>
      <div className="flex min-w-0 flex-wrap items-center gap-2">
        {sandboxOk === true && (
          <span className="inline-flex items-center gap-1 whitespace-nowrap text-[10.5px] text-teal">
            <ShieldCheck size={12} strokeWidth={1.7} />
            {t("空气隔离正常", "Air-gap healthy")}
          </span>
        )}
        {!!sites?.length && (
          <Input
            aria-label={t("搜索站点", "Search sites")}
            className="h-[26px] max-w-[160px] text-[11px]"
            value={filter}
            onChange={(event) => setFilter(event.target.value)}
            placeholder={t("搜索站点", "Search sites")}
          />
        )}
      </div>
    </div>
    <div className="max-h-[280px] overflow-y-auto pr-0.5 text-xs text-tx3">
      {failed ? (
        <p className="py-2 text-[11px] text-danger">{t("站点读取失败，请刷新重试。", "Could not load sites. Refresh to retry.")}</p>
      ) : !rows ? (
        <div aria-busy="true" aria-label={t("正在读取站点资产", "Loading site archive")} className="grid gap-2 sm:grid-cols-2 lg:grid-cols-4">
          {[0, 1, 2, 3].map((idx) => (
            <div
              key={idx}
              className="flex flex-col gap-2 rounded-lg border border-[var(--jh-line)] bg-[var(--jh-canvas)]/70 p-3"
            >
              <div className="h-3 w-2/3 animate-pulse rounded bg-[var(--jh-subtle)]" />
              <div className="h-2.5 w-1/2 animate-pulse rounded bg-[var(--jh-subtle)]/75" />
            </div>
          ))}
        </div>
      ) : !rows.length ? (
        <p className="py-3">{filter ? t("没有匹配站点", "No matching sites") : t("文档、源码和凭据归档后会按站点显示。", "Saved documents, sources and credentials appear here by site.")}</p>
      ) : (
        <div className="grid gap-2 sm:grid-cols-2 lg:grid-cols-4">
          {rows.map((item) => (
            <SiteCard key={item.site} item={item} onOpen={() => setSelected(item)} />
          ))}
        </div>
      )}
    </div>
    {selected && <SiteDialog item={selected} close={() => setSelected(undefined)} />}
  </section>;
}

export function SiteHint({ text, reference }: { text: string; reference: (site: string, vault: boolean) => void }) {
  const hosts = mentionedSites(text);
  const { sites, failed } = useArchive(0, hosts.length > 0);
  const [dismissed, setDismissed] = useState("");
  const [open, setOpen] = useState(false);
  const item = hosts.map((host) => sites?.find((row) => row.site === host)).find(Boolean);
  if (!item || failed || item.site === dismissed) return null;
  return <div className="mx-2 mt-1 flex min-w-0 items-center gap-1 rounded-md bg-accent/5 px-1.5 text-[11px] text-tx2">
    <button type="button" className="flex min-w-0 flex-1 items-center gap-2 py-1 text-left hover:text-accent" onClick={() => setOpen(true)}>
      <Globe2 className="shrink-0" size={13} /><span className="truncate">{item.site} · {counts(item)}</span>
      <span className="ml-auto shrink-0 text-accent">{t("查看历史", "View history")}</span>
    </button>
    <IconButton size="sm" label={t("忽略", "Dismiss")} onClick={() => setDismissed(item.site)}><X size={12} /></IconButton>
    {open && <SiteDialog item={item} close={() => setOpen(false)} onReference={() => { setOpen(false); reference(item.site, !item.docs); }} />}
  </div>;
}
