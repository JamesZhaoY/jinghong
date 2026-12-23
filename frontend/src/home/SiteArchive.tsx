import { useEffect, useState } from "react";
import { ChevronRight, Globe2, X } from "lucide-react";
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

export function SiteArchive({ refreshed }: { refreshed: number }) {
  const { sites, failed } = useArchive(refreshed, !!refreshed);
  const [selected, setSelected] = useState<Archive>();
  const [filter, setFilter] = useState("");
  const rows = sites?.filter((item) => item.site.includes(filter.trim().toLowerCase()));
  return <section className="min-w-0 rounded-xl border border-line bg-panel p-4">
    <div className="mb-2 flex items-center justify-between gap-3">
      <h3 className="shrink-0 text-[13px] font-medium">{t("站点资产", "Site archive")}</h3>
      {!!sites?.length && <Input aria-label={t("搜索站点", "Search sites")} className="max-w-[180px]" value={filter} onChange={(event) => setFilter(event.target.value)} placeholder={t("搜索站点", "Search sites")} />}
    </div>
    <div className="max-h-80 overflow-y-auto text-xs text-tx3">
      {failed ? t("站点读取失败，请刷新重试。", "Could not load sites. Refresh to retry.") : !rows ? t("读取中…", "Loading…") : !rows.length ?
        <p className="py-3">{filter ? t("没有匹配站点", "No matching sites") : t("文档、源码和凭据归档后会按站点显示。", "Saved documents, sources and credentials appear here by site.")}</p> :
        rows.map((item) => <button key={item.site} onClick={() => setSelected(item)} className="flex w-full items-center gap-3 border-b border-line py-3 text-left last:border-0 hover:text-accent">
          <Globe2 size={15} strokeWidth={1.7} />
          <span className="min-w-0 flex-1"><strong className="block truncate font-medium text-tx">{item.site}</strong>
            <span className="mt-1 block text-[11px]">{counts(item)}</span></span>
          <span className="shrink-0 text-[10px]">{fmtRelative(item.updated_at)}</span><ChevronRight size={13} />
        </button>)}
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
