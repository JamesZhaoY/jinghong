import { tr } from "@/i18n";
import { bilingual, getLocale, useLocaleKey } from "@/i18n/locale";
import { DocumentLifecycle, lifecycleOptions, StatusPill, type Lifecycle } from "@/knowledge/Lifecycle";
import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { AlertTriangle, Code2, Download, ExternalLink, FilePlus2, FileText, KeyRound, MessageSquarePlus, Pencil, RefreshCw, Search, Trash2, Upload } from "lucide-react";
import { ApiError, del, get, listOf, patch, post } from "@/lib/api";
import { DocMarkdown } from "./DocMarkdown";
import { DocEvidencePanel } from "./DocEvidencePanel";
import type { DocEntry } from "@/lib/types";
import { fmtDay } from "@/lib/format";
import { toast } from "@/stores/toast";
import { useUi } from "@/stores/ui";
import { Button, EmptyState, IconButton, Input, Pill, Select, Textarea } from "@/components/ui/primitives";
import { Dialog, useConfirm } from "@/components/ui/Dialog";
import { useTopbarSlot } from "@/shell/topbarSlot";

interface DocSite {
  site: string;
  count: number;
}

interface EditorState {
  source_run_id?: string;
  id: string;
  site: string;
  title: string;
  summary: string;
  body_md: string;
  tags: string;
  confidence: "low" | "medium" | "high";
}

const CONFIDENCE_LABEL: Record<string, string> = { get low() { return tr("低"); }, get medium() { return tr("中"); }, get high() { return tr("高"); } };
const CONFIDENCE_TONE: Record<string, "idle" | "ok" | "warn"> = { low: "idle", medium: "warn", high: "ok" };
const UNTAGGED_SITE = "__untagged__";

function isAbortError(err: unknown): boolean {
  return (
    (err instanceof DOMException && err.name === "AbortError") ||
    (err instanceof Error && err.name === "AbortError")
  );
}

const emptyEditor = (): EditorState => ({
  id: "",
  site: "",
  title: "",
  summary: "",
  body_md: "",
  tags: "",
  confidence: "medium",
});

export function DocsView() {
  const [docs, setDocs] = useState<DocEntry[]>([]);
  const [sites, setSites] = useState<DocSite[]>([]);
  const [selectedId, setSelectedId] = useState("");
  const [detail, setDetail] = useState<DocEntry | null>(null);
  const [loading, setLoading] = useState(true);
  const [detailLoading, setDetailLoading] = useState(false);
  const [detailRevision, setDetailRevision] = useState(0);
  const [error, setError] = useState("");
  const [query, setQuery] = useState("");
  const [lifecycles, setLifecycles] = useState<Record<string, Lifecycle>>({});
  const [statusFilter, setStatusFilter] = useState("");
  const [lifecycleError, setLifecycleError] = useState(false);
  const loadSeq = useRef(0);
  const [siteFilter, setSiteFilter] = useState("");
  const [editor, setEditor] = useState<EditorState | null>(() => {
    const draft = useUi.getState().archiveDraft;
    return draft ? { ...emptyEditor(), ...draft } : null;
  });
  useEffect(() => { useUi.setState({ archiveDraft: null }); }, []);
  const [saving, setSaving] = useState(false);
  const [uploadOpen, setUploadOpen] = useState(false);
  const [uploading, setUploading] = useState(false);
  const [uploadError, setUploadError] = useState("");
  const [dragOver, setDragOver] = useState(false);
  const fileInputRef = useRef<HTMLInputElement | null>(null);
  const pendingSelectRef = useRef("");
  const reqSeq = useRef(0);
  const focusSeqRef = useRef(0);
  const aliveRef = useRef(true);
  const loadAbortRef = useRef<AbortController | null>(null);
  const focusAbortRef = useRef<AbortController | null>(null);
  const siteFilterRef = useRef(siteFilter);
  siteFilterRef.current = siteFilter;
  const localeKey = useLocaleKey();
  const { confirm, confirmNode } = useConfirm();
  const focusedDocId = useUi((s) => s.focusedDocId);
  const focusedSiteFilter = useUi((s) => s.focusedSiteFilter);

  useEffect(() => {
    aliveRef.current = true;
    return () => {
      aliveRef.current = false;
      loadAbortRef.current?.abort();
      focusAbortRef.current?.abort();
      loadSeq.current += 1;
      reqSeq.current += 1;
      focusSeqRef.current += 1;
    };
  }, []);

  useEffect(() => {
    if (!focusedSiteFilter || focusedSiteFilter.view !== "docs") return;
    const targetSite = focusedSiteFilter.site;
    useUi.getState().clearFocusedSiteFilter();
    setStatusFilter("");
    setSiteFilter(targetSite);
    setQuery("");
  }, [focusedSiteFilter]);

  useEffect(() => {
    if (!focusedDocId) return;
    const targetId = focusedDocId;
    useUi.getState().clearFocusedDoc();
    setStatusFilter("");
    focusAbortRef.current?.abort();
    const ac = new AbortController();
    focusAbortRef.current = ac;
    const seq = ++focusSeqRef.current;
    pendingSelectRef.current = targetId;
    setSiteFilter("");
    setQuery("");
    get<{ document?: DocEntry }>(`/api/documents/${encodeURIComponent(targetId)}`, ac.signal)
      .then((data) => {
        if (seq !== focusSeqRef.current || ac.signal.aborted || !aliveRef.current) return;
        const doc = data?.document;
        if (!doc) {
          pendingSelectRef.current = "";
          toast(tr("该文档不存在或已被删除"), true);
          return;
        }
        pendingSelectRef.current = doc.id;
        setSelectedId(doc.id);
        setDetail(doc);
      })
      .catch((err) => {
        if (seq !== focusSeqRef.current || ac.signal.aborted || isAbortError(err) || !aliveRef.current) return;
        pendingSelectRef.current = "";
        if (err instanceof ApiError && err.status === 404) {
          toast(tr("该文档不存在或已被删除"), true);
        } else {
          toast(err instanceof ApiError ? err.detail : tr("文档读取失败"), true);
        }
      });
  }, [focusedDocId]);

  const load = useCallback(async () => {
    loadAbortRef.current?.abort();
    const ac = new AbortController();
    loadAbortRef.current = ac;
    const signal = ac.signal;
    const sequence = ++loadSeq.current;
    setLoading(true);
    setError("");
    try {
      const params = new URLSearchParams();
      if (siteFilter && siteFilter !== UNTAGGED_SITE) params.set("site", siteFilter);
      if (query.trim()) params.set("q", query.trim());
      const qs = params.toString();
      const [data, lifecycleData] = await Promise.all([
        get<{ documents?: DocEntry[]; sites?: DocSite[] }>(`/api/documents${qs ? `?${qs}` : ""}`, signal),
        get<{ documents?: Lifecycle[] }>("/api/knowledge/documents", signal).catch((err) => {
          if (isAbortError(err)) throw err;
          return null;
        }),
      ]);
      if (sequence !== loadSeq.current || signal.aborted || !aliveRef.current) return;
      setLifecycleError(!lifecycleData);
      setLifecycles(Object.fromEntries((lifecycleData?.documents ?? []).map((item) => [item.id, item])));
      const list = listOf<DocEntry>(data, ["documents", "items"]);
      setDocs(list);
      setSites(listOf<DocSite>(data, ["sites"]) || []);
      const effectiveList = siteFilter === UNTAGGED_SITE ? list.filter((d) => !d.site) : list;
      const wanted = pendingSelectRef.current;
      if (wanted && effectiveList.some((d) => d.id === wanted)) {
        pendingSelectRef.current = "";
        setSelectedId(wanted);
      } else {
        setSelectedId((cur) => (cur && effectiveList.some((d) => d.id === cur) ? cur : effectiveList[0]?.id ?? ""));
      }
    } catch (err) {
      if (sequence !== loadSeq.current || signal.aborted || isAbortError(err) || !aliveRef.current) return;
      setError(err instanceof ApiError ? err.detail : tr("文档列表读取失败"));
    } finally {
      if (sequence === loadSeq.current && !signal.aborted && aliveRef.current) setLoading(false);
    }
  }, [query, siteFilter]);

  useEffect(() => {
    const t = window.setTimeout(() => void load(), query ? 220 : 0);
    return () => {
      window.clearTimeout(t);
      loadAbortRef.current?.abort();
      loadSeq.current += 1;
    };
  }, [load, query]);

  useEffect(() => {
    const seq = ++reqSeq.current;
    if (!selectedId) {
      setDetail(null);
      setDetailLoading(false);
      return;
    }
    const ac = new AbortController();
    setDetailLoading(true);
    get<{ document?: DocEntry }>(`/api/documents/${encodeURIComponent(selectedId)}`, ac.signal)
      .then((data) => {
        if (seq === reqSeq.current && !ac.signal.aborted && aliveRef.current) setDetail(data?.document ?? null);
      })
      .catch((err) => {
        if (seq !== reqSeq.current || ac.signal.aborted || isAbortError(err) || !aliveRef.current) return;
        setDetail(null);
        if (err instanceof ApiError && err.status === 404) {
          toast(tr("该文档不存在或已被删除"), true);
        } else {
          toast(err instanceof ApiError ? err.detail : tr("文档读取失败"), true);
        }
      })
      .finally(() => {
        if (seq === reqSeq.current && !ac.signal.aborted && aliveRef.current) setDetailLoading(false);
      });
    return () => {
      ac.abort();
      reqSeq.current += 1;
    };
  }, [selectedId, detailRevision]);

  const visibleDocs = useMemo(() => docs.filter((doc) => {
    if (siteFilter === UNTAGGED_SITE && doc.site) return false;
    const item = lifecycles[doc.id];
    return !statusFilter || (item?.tracked ? item.status : "unmanaged") === statusFilter;
  }), [docs, lifecycles, statusFilter, siteFilter]);

  useEffect(() => {
    if (!loading && (statusFilter || siteFilter === UNTAGGED_SITE)) {
      setSelectedId((current) => visibleDocs.some((doc) => doc.id === current) ? current : visibleDocs[0]?.id ?? "");
    }
  }, [visibleDocs, loading, statusFilter, siteFilter]);

  const docGroups = useMemo(() => {
    const map = new Map<string, DocEntry[]>();
    for (const doc of visibleDocs) {
      const key = doc.site || "";
      const list = map.get(key);
      if (list) list.push(doc);
      else map.set(key, [doc]);
    }
    return Array.from(map, ([site, items]) => ({ site, docs: items }));
  }, [visibleDocs]);

  const createFromTemplate = useCallback(async () => {
    const curSite = siteFilterRef.current;
    const defaultSite = curSite === UNTAGGED_SITE ? "" : curSite;
    try {
      const data = await get<{ template?: string }>(`/api/documents/template?lang=${encodeURIComponent(getLocale())}`);
      if (!aliveRef.current) return;
      setEditor({ ...emptyEditor(), site: defaultSite, body_md: String(data?.template ?? "") });
    } catch {
      if (!aliveRef.current) return;
      setEditor({ ...emptyEditor(), site: defaultSite });
    }
  }, []);

  const openEdit = () => {
    if (!detail) return;
    setEditor({
      id: detail.id,
      site: detail.site || "",
      title: detail.title || "",
      summary: detail.summary || "",
      body_md: detail.body_md || "",
      tags: (detail.tags ?? []).join(", "),
      confidence: (["low", "medium", "high"].includes(detail.confidence) ? detail.confidence : "medium") as
        | "low"
        | "medium"
        | "high",
    });
  };

  const save = async () => {
    if (!editor) return;
    const cleanSite = editor.site.trim();
    const cleanTitle = editor.title.trim();
    const cleanSummary = editor.summary.trim();
    if (!cleanSite) return toast(tr("请填写文档站点域名"), true);
    if (!cleanTitle) return toast(tr("请填写文档标题"), true);
    if (cleanTitle.length > 200) return toast(tr("文档标题超出长度限制（最多 200 个字符）"), true);
    if (cleanSummary.length > 1000) return toast(tr("文档摘要超出长度限制（最多 1000 个字符）"), true);
    if (!editor.body_md.trim()) return toast(tr("请填写文档正文"), true);
    const parsedTags = editor.tags
      .split(/[,，、;；]+/)
      .map((t) => t.trim())
      .filter(Boolean);
    if (parsedTags.length > 20) return toast(tr("文档标签数量超出限制（最多 20 个）"), true);
    if (parsedTags.some((t) => t.length > 40)) return toast(tr("单个标签超出长度限制（最多 40 个字符）"), true);
    setSaving(true);
    try {
      const tags = parsedTags;
      const body = {
        site: cleanSite,
        title: cleanTitle,
        summary: cleanSummary,
        body_md: editor.body_md,
        source_run_id: editor.source_run_id,
        tags,
        confidence: editor.confidence,
      };
      if (editor.id) {
        const result = await patch<{ document?: DocEntry }>(`/api/documents/${encodeURIComponent(editor.id)}`, body);
        if (result.document) setDetail(result.document);
        toast(tr("文档已更新"));
        setEditor(null);
        await load();
        setSelectedId(editor.id);
      } else {
        const data = await post<{ document?: DocEntry }>("/api/documents", body);
        toast(tr("文档已创建"));
        setStatusFilter("");
        setEditor(null);
        await load();
        if (data?.document?.id) setSelectedId(data.document.id);
      }
    } catch (err) {
      toast(err instanceof ApiError ? err.detail : tr("保存失败"), true);
    } finally {
      setSaving(false);
    }
  };

  const remove = async () => {
    if (!detail) return;
    const ok = await confirm({
      title: tr("删除这篇文档？"),
      text: tr("{0}（v{1}）将被永久删除，无法恢复。", detail.title, detail.version),
      okText: tr("删除"),
    });
    if (!ok) return;
    try {
      await del(`/api/documents/${encodeURIComponent(detail.id)}`);
      toast(tr("已删除"));
      setSelectedId("");
      setDetail(null);
      await load();
    } catch (err) {
      toast(err instanceof ApiError ? err.detail : tr("删除失败"), true);
    }
  };

  const downloadTemplate = async () => {
    try {
      const data = await get<{ template?: string }>(`/api/documents/template?lang=${encodeURIComponent(getLocale())}`);
      const content = String(data?.template ?? "");
      if (!content) return toast(tr("模板读取失败"), true);
      const blob = new Blob([content], { type: "text/markdown;charset=utf-8" });
      const url = URL.createObjectURL(blob);
      const a = document.createElement("a");
      a.href = url;
      a.download = "jinghong-document-template.md";
      a.click();
      URL.revokeObjectURL(url);
    } catch {
      toast(tr("模板读取失败"), true);
    }
  };

  const handleUploadFile = async (file: File | null | undefined) => {
    if (!file || uploading) return;
    setUploadError("");
    const lower = file.name.toLowerCase();
    if (!lower.endsWith(".md") && !lower.endsWith(".markdown")) {
      setUploadError(tr("仅支持上传 Markdown 文档（.md / .markdown）"));
      return;
    }
    if (file.size > 512 * 1024) {
      setUploadError(tr("文档体积超出限制（最大 512 KB）"));
      return;
    }
    setUploading(true);
    try {
      const content = await file.text();
      const res = await post<{ document?: DocEntry; site?: string; site_created?: boolean }>("/api/documents/upload", {
        filename: file.name,
        content,
      });
      const targetSite = String(res?.site || res?.document?.site || "");
      const docId = String(res?.document?.id || "");
      setStatusFilter("");
      setUploadOpen(false);
      setUploadError("");
      if (docId) pendingSelectRef.current = docId;
      if (targetSite && siteFilter !== targetSite) {
        setSiteFilter(targetSite);
      } else {
        await load();
        if (docId) setSelectedId(docId);
      }
      toast(
        res?.site_created
          ? tr("已导入文档并新建站点「{0}」", targetSite)
          : tr("已导入文档并归入站点「{0}」", targetSite)
      );
    } catch (err) {
      setUploadError(err instanceof ApiError ? err.detail : tr("文档上传解析失败"));
    } finally {
      setUploading(false);
      if (fileInputRef.current) fileInputRef.current.value = "";
    }
  };

  const download = () => {
    if (!detail) return;
    const yamlStr = (v: string) => JSON.stringify(String(v ?? "").replace(/\r?\n+/g, " ").trim());
    // Strip only leading/trailing blank lines so meaningful Markdown indentation (e.g. 4-space code blocks) stays intact.
    const stripEdgeNewlines = (s: string) => s.replace(/^\n+|\n+$/g, "");
    const rawBody = (detail.body_md || "").replace(/^\ufeff/, "").replace(/\r\n/g, "\n").replace(/\r/g, "\n");
    // Only strip a leading frontmatter block when it explicitly declares `format: jinghong-doc/v1`,
    // never when the body begins with regular Markdown `---` horizontal rules.
    const fmMatch = rawBody.match(/^---[ \t]*\n([\s\S]*?)\n---[ \t]*(?:\n+|$)/);
    const strippedBody =
      fmMatch && /^\s*format\s*:\s*["']?jinghong-doc\/v1["']?\s*$/im.test(fmMatch[1])
        ? stripEdgeNewlines(rawBody.slice(fmMatch[0].length))
        : stripEdgeNewlines(rawBody);
    const tags = Array.isArray(detail.tags) ? detail.tags.filter(Boolean) : [];
    const exported = [
      "---",
      "format: jinghong-doc/v1",
      `site: ${yamlStr(detail.site || "")}`,
      `title: ${yamlStr(detail.title || "")}`,
      `summary: ${yamlStr(detail.summary || "")}`,
      `confidence: ${yamlStr(detail.confidence || "medium")}`,
      `tags: ${JSON.stringify(tags)}`,
      "---",
      "",
      strippedBody,
      "",
    ].join("\n");
    const blob = new Blob([exported], { type: "text/markdown;charset=utf-8" });
    const url = URL.createObjectURL(blob);
    const a = document.createElement("a");
    a.href = url;
    a.download = `${(detail.title || "document").replace(/[\\/:*?"<>|]/g, "_")}.md`;
    a.click();
    URL.revokeObjectURL(url);
  };

  const refreshDocs = useCallback(() => {
    void load();
    setDetailRevision((value) => value + 1);
  }, [load]);

  const openUpload = useCallback(() => {
    setUploadError("");
    setUploadOpen(true);
  }, []);

  const topbarActions = useMemo(
    () => (
      <>
        <IconButton label={tr("刷新文档列表")} size="sm" onClick={refreshDocs}>
          <RefreshCw size={13} strokeWidth={1.7} />
        </IconButton>
        <Button size="sm" aria-label={tr("导入")} title={tr("导入")} onClick={openUpload}>
          <Upload size={13} strokeWidth={1.7} />
          <span className="max-sm:hidden">{tr("导入")}</span>
        </Button>
        <Button size="sm" variant="primary" onClick={() => void createFromTemplate()}>
          <FilePlus2 size={13} strokeWidth={1.7} />
          {tr("新建")}
        </Button>
      </>
    ),
    [refreshDocs, openUpload, createFromTemplate, localeKey]
  );

  useTopbarSlot({
    actions: topbarActions,
  });

  const hasActiveFilter = Boolean(query.trim() || siteFilter || statusFilter);

  return (
    <div className="grid min-h-0 flex-1 grid-cols-[280px_minmax(0,1fr)] grid-rows-[minmax(0,1fr)] bg-[var(--jh-canvas)] max-[980px]:grid-cols-1 max-[980px]:grid-rows-[minmax(0,36dvh)_minmax(0,1fr)]">
      <aside
        className="flex min-h-0 min-w-0 flex-col border-r border-[var(--jh-line)] bg-[var(--jh-sidebar)] max-[980px]:border-r-0 max-[980px]:border-b"
        aria-label={tr("文档站点")}
      >
        <div className="flex flex-none flex-col gap-1.5 border-b border-[var(--jh-line)] p-2.5">
          <label className="flex h-[30px] w-full items-center gap-1.5 rounded-md border border-line bg-panel2 px-2 text-tx3 transition-[border-color,box-shadow] focus-within:border-accent/65 focus-within:shadow-[0_0_0_3px_var(--accent-soft)] max-sm:h-9">
            <Search size={13} strokeWidth={1.7} className="shrink-0" />
            <input
              className="min-w-0 flex-1 bg-transparent text-[11.5px] text-tx outline-none placeholder:text-tx3"
              placeholder={tr("搜索标题 / 摘要")}
              value={query}
              onChange={(e) => setQuery(e.target.value)}
              aria-label={tr("搜索文档")}
            />
          </label>
          <div className="flex min-w-0 items-center gap-1.5">
            <Select
              className="min-w-0 flex-1"
              size="xs"
              value={statusFilter}
              onChange={setStatusFilter}
              options={[{ value: "", label: bilingual("全部状态", "All statuses") }, ...lifecycleOptions()]}
              ariaLabel={bilingual("筛选文档状态", "Filter document status")}
            />
            <Select
              className="min-w-0 flex-1"
              size="xs"
              value={siteFilter}
              onChange={setSiteFilter}
              options={[
                { value: "", label: tr("全部站点") },
                ...sites.map((s) => ({
                  value: s.site || UNTAGGED_SITE,
                  label: `${s.site || tr("未标站点")} · ${s.count}`,
                })),
              ]}
              ariaLabel={tr("筛选文档站点")}
            />
          </div>
          {lifecycleError && <p className="text-[10px] text-amber">{bilingual("生命周期暂不可用", "Lifecycle unavailable")}</p>}
        </div>
        <div className="min-h-0 flex-1 overflow-auto p-2">
          {loading && <p className="p-2 text-[11px] text-tx3">{tr("正在读取文档…")}</p>}
          {!loading && !visibleDocs.length && hasActiveFilter && (
            <p className="p-2 text-[11px] text-tx3">{bilingual("无匹配文档", "No matching documents")}</p>
          )}
          {!loading && !visibleDocs.length && !hasActiveFilter && (
            <EmptyState compact icon={FileText} title={tr("还没有文档")} desc={tr("点击「新建」开始记录站点研究结论。")} />
          )}
          {docGroups.map((group) => (
            <div key={group.site || "__none__"} className="mb-2 last:mb-0">
              <div className="flex items-center justify-between gap-2 px-1 pb-1 pt-1 text-[9.5px] font-semibold uppercase tracking-[.08em] text-tx3">
                <span className="min-w-0 truncate" title={group.site || tr("未标站点")}>
                  {group.site || tr("未标站点")}
                </span>
                <span className="shrink-0 font-normal normal-case tabular-nums">({tr("{0} 篇", group.docs.length)})</span>
              </div>
              <div className="flex flex-col gap-1">
                {group.docs.map((doc) => (
                  <button
                    key={doc.id}
                    type="button"
                    onClick={() => setSelectedId(doc.id)}
                    className={`flex w-full min-w-0 flex-col gap-1 rounded-[9px] border px-2.5 py-2 text-left transition-colors ${
                      selectedId === doc.id
                        ? "border-[var(--jh-brand-line)] bg-[var(--jh-brand-soft)]"
                        : "border-[var(--jh-line)] bg-[var(--jh-elevated)] hover:border-[var(--jh-line-strong)] hover:bg-[var(--jh-hover)]"
                    }`}
                  >
                    <span className="flex min-w-0 items-center gap-1.5">
                      <span className="min-w-0 flex-1 truncate text-[11.5px] font-medium text-tx" title={doc.title}>
                        {doc.title}
                      </span>
                      <span className="shrink-0 rounded border border-line bg-panel2 px-1.5 py-px font-mono text-[9.5px] tabular-nums text-tx2">
                        v{doc.version}
                      </span>
                    </span>
                    <span className="flex min-w-0 items-center gap-1.5 text-[9.5px] text-tx3">
                      <span className="min-w-0 flex-1 truncate">{doc.site || tr("未标站点")}</span>
                      {lifecycles[doc.id]?.tracked && <StatusPill item={lifecycles[doc.id]} />}
                      <span className="shrink-0 font-mono tabular-nums">{fmtDay(doc.updated_at)}</span>
                    </span>
                  </button>
                ))}
              </div>
            </div>
          ))}
        </div>
      </aside>

      <section className="min-h-0 min-w-0 overflow-y-auto">
        <div className="mx-auto flex w-full max-w-[860px] flex-col gap-3 px-4 py-4 max-sm:px-3">
          {error && (
            <div className="rounded-md border border-danger/30 bg-danger/10 px-3 py-2 text-[11px] text-danger">
              {error}
              <button type="button" className="ml-2 underline" onClick={() => void load()}>
                {tr("重试")}
              </button>
            </div>
          )}
          {!detail && !detailLoading && (
            <div className="jh-surface rounded-[11px]">
              <EmptyState icon={FileText} title={tr("选择左侧文档查看正文")} desc={tr("正文以本地安全渲染方式呈现，仅支持有限 Markdown 语法。")} />
            </div>
          )}
          {detailLoading && <p className="p-2 text-[11px] text-tx3">{tr("正在加载正文…")}</p>}
          {detail && !detailLoading && (
            <>
              <div className="flex flex-wrap items-start gap-x-3 gap-y-2">
                <div className="flex min-w-0 flex-1 flex-wrap items-center gap-x-1.5 gap-y-1.5">
                  <h2 className="min-w-0 max-w-full truncate text-[15px] font-semibold tracking-[-.01em] text-tx" title={detail.title}>
                    {detail.title}
                  </h2>
                  <Pill tone="idle">v{detail.version}</Pill>
                  <Pill tone={CONFIDENCE_TONE[detail.confidence] ?? "idle"}>
                    {tr("置信度")} {CONFIDENCE_LABEL[detail.confidence] ?? detail.confidence}
                  </Pill>
                  <IconButton label={tr("编辑文档")} size="sm" onClick={openEdit}>
                    <Pencil size={13} strokeWidth={1.7} />
                  </IconButton>
                  <IconButton label={tr("下载 Markdown")} size="sm" onClick={download}>
                    <Download size={13} strokeWidth={1.7} />
                  </IconButton>
                  <IconButton label={tr("删除文档")} size="sm" onClick={remove} className="hover:bg-danger/12 hover:text-danger">
                    <Trash2 size={13} strokeWidth={1.7} />
                  </IconButton>
                </div>
                <div className="flex flex-wrap items-center gap-1.5">
                  {detail.site ? (
                    <>
                      <Button size="sm" onClick={() => useUi.getState().openSiteIn("vault", detail.site)}>
                        <KeyRound size={12} strokeWidth={1.7} />
                        {tr("同站凭据")}
                      </Button>
                      <Button size="sm" onClick={() => useUi.getState().openSiteIn("sources", detail.site)}>
                        <Code2 size={12} strokeWidth={1.7} />
                        {tr("同站源码")}
                      </Button>
                    </>
                  ) : null}
                  <Button
                    size="sm"
                    onClick={() => {
                      useUi.getState().startNewRunWithDraft(
                        tr("请参考文档「{0}」（站点：{1}，文档 ID：{2}）继续处理：", detail.title, detail.site || tr("未标站点"), detail.id)
                      );
                    }}
                  >
                    <MessageSquarePlus size={12} strokeWidth={1.7} />
                    {tr("引用到新对话")}
                  </Button>
                </div>
              </div>
              <div className="flex flex-wrap items-center gap-x-3 gap-y-1 text-[10.5px] text-tx3">
                <span>
                  {tr("站点")} <b className="font-medium text-tx2">{detail.site || tr("未标站点")}</b>
                </span>
                {detail.source_run_id ? (
                  <button
                    type="button"
                    onClick={() => useUi.getState().openRun(detail.source_run_id!)}
                    title={tr("跳转到来源会话")}
                    className="inline-flex items-center gap-1 font-mono text-[10px] text-accent transition-colors hover:underline"
                  >
                    <span>{tr("来源")} {detail.source_run_id}</span>
                    <ExternalLink size={10} strokeWidth={1.8} />
                  </button>
                ) : null}
              </div>
              {lifecycles[detail.id] && (
                <DocumentLifecycle item={lifecycles[detail.id]} document={detail}
                  onSaved={(item) => setLifecycles((current) => ({ ...current, [item.id]: item }))} />
              )}
              <DocEvidencePanel key={detail.id} docId={detail.id} />
              <article className="jh-surface min-w-0 rounded-[11px] px-4 py-4 text-[12.5px] leading-[1.75] text-tx sm:px-6 sm:py-5">
                <DocMarkdown text={detail.body_md || tr("_（正文为空）_")} />
              </article>
            </>
          )}
        </div>
      </section>
        <Dialog
          open={Boolean(editor)}
          onClose={() => (saving ? undefined : setEditor(null))}
          title={editor?.id ? tr("编辑文档") : tr("新建文档")}
          description={tr("正文使用 Markdown；凭据请写引用名称，不要粘贴明文。")}
          width={720}
          footer={
            <>
              <Button size="sm" onClick={() => setEditor(null)} disabled={saving}>
                {tr("取消")}
              </Button>
              <Button size="sm" variant="primary" onClick={save} disabled={saving}>
                {saving ? tr("保存中…") : tr("保存")}
              </Button>
            </>
          }
        >
          {editor && (
            <div className="mt-2 grid grid-cols-1 gap-2 sm:grid-cols-2">
              <label className="flex flex-col gap-1">
                <span className="text-[10px] text-tx3">{tr("站点")}</span>
                <Input value={editor.site} onChange={(e) => setEditor({ ...editor, site: e.target.value })} placeholder="example.com" />
              </label>
              <div className="flex flex-col gap-1">
                <span className="text-[10px] text-tx3">{tr("置信度")}</span>
                <Select
                  value={editor.confidence}
                  onChange={(v) => setEditor({ ...editor, confidence: v as "low" | "medium" | "high" })}
                  ariaLabel={tr("置信度")}
                  options={[
                    { value: "low", label: tr("低") },
                    { value: "medium", label: tr("中") },
                    { value: "high", label: tr("高") },
                  ]}
                />
              </div>
              <label className="flex flex-col gap-1 sm:col-span-2">
                <span className="text-[10px] text-tx3">{tr("标题")}</span>
                <Input value={editor.title} onChange={(e) => setEditor({ ...editor, title: e.target.value })} placeholder={tr("例如：登录接口分析与验证流程")} />
              </label>
              <label className="flex flex-col gap-1 sm:col-span-2">
                <span className="text-[10px] text-tx3">{tr("摘要")}</span>
                <Input value={editor.summary} onChange={(e) => setEditor({ ...editor, summary: e.target.value })} placeholder={tr("用一两句话概括关键发现")} />
              </label>
              <label className="flex flex-col gap-1 sm:col-span-2">
                <span className="text-[10px] text-tx3">{tr("标签（逗号分隔）")}</span>
                <Input value={editor.tags} onChange={(e) => setEditor({ ...editor, tags: e.target.value })} placeholder="sign, har, register" />
              </label>
              <label className="flex flex-col gap-1 sm:col-span-2">
                <span className="text-[10px] text-tx3">{tr("正文（Markdown）")}</span>
                <Textarea
                  rows={14}
                  className="font-mono text-[11px]"
                  value={editor.body_md}
                  onChange={(e) => setEditor({ ...editor, body_md: e.target.value })}
                />
              </label>
            </div>
          )}
        </Dialog>

        <Dialog
          open={uploadOpen}
          onClose={() => (uploading ? undefined : setUploadOpen(false))}
          title={tr("上传文档")}
          description={tr("按内置 Markdown 模板格式严格解析；解析通过后自动归入对应站点，不存在则自动新建站点，不符合格式将拒绝入库。")}
          width={560}
          footer={
            <>
              <Button size="sm" onClick={() => void downloadTemplate()} disabled={uploading}>
                <Download size={12} strokeWidth={1.7} />
                {tr("下载内置模板")}
              </Button>
              <span className="flex-1" />
              <Button size="sm" onClick={() => setUploadOpen(false)} disabled={uploading}>
                {getLocale() === "en" ? "Close" : "关闭"}
              </Button>
            </>
          }
        >
          <div className="mt-2 flex flex-col gap-3">
            <input
              ref={fileInputRef}
              type="file"
              accept=".md,.markdown,text/markdown"
              className="hidden"
              onChange={(e) => void handleUploadFile(e.target.files?.[0])}
            />
            <button
              type="button"
              disabled={uploading}
              onClick={() => fileInputRef.current?.click()}
              onDragOver={(e) => {
                e.preventDefault();
                setDragOver(true);
              }}
              onDragLeave={() => setDragOver(false)}
              onDrop={(e) => {
                e.preventDefault();
                setDragOver(false);
                void handleUploadFile(e.dataTransfer.files?.[0]);
              }}
              className={`flex flex-col items-center justify-center gap-1.5 rounded-[9px] border border-dashed px-4 py-6 text-center transition-colors ${
                dragOver
                  ? "border-accent bg-accent/10 text-accent"
                  : "border-line-strong bg-bg/60 text-tx2 hover:border-accent/60 hover:bg-accent/5"
              }`}
            >
              <Upload size={20} strokeWidth={1.6} className="text-accent" />
              <span className="text-[12px] font-medium text-tx">
                {uploading ? tr("正在解析并校验文档…") : tr("点击选择或拖拽 Markdown 文件到此处")}
              </span>
              <span className="text-[10.5px] text-tx3">
                {tr("支持 .md / .markdown（最大 512 KB）")}
              </span>
            </button>

            {uploadError && (
              <div className="flex items-start gap-2 rounded-md border border-danger/35 bg-danger/10 px-3 py-2 text-[11px] leading-relaxed text-danger">
                <AlertTriangle size={14} strokeWidth={1.8} className="mt-0.5 shrink-0" />
                <span className="min-w-0 flex-1 break-words">{uploadError}</span>
              </div>
            )}

            <div className="rounded-md border border-line bg-panel2/60 px-3 py-2.5 text-[10.5px] leading-relaxed text-tx2">
              <div className="mb-1 font-medium text-tx">{tr("内置格式要求")}</div>
              <ul className="ml-4 list-disc space-y-0.5 text-tx3">
                <li>{tr("支持直接导入从 jinghong 导出的文档（含 format: jinghong-doc/v1 元数据头）")}</li>
                <li>{tr("或按内置模板编写：一级标题（# 文档标题）+「## 站点」有效域名 +「## 摘要」")}</li>
                <li>{tr("模板方式需至少包含一个非空内置正文章节（## 关键信息 / ## 核心代码实现 / ## 操作步骤 / ## 风险与备注）")}</li>
                <li>{tr("可选「## 标签」「## 置信度」（low / medium / high）；正文禁止包含明文凭据")}</li>
              </ul>
            </div>
          </div>
        </Dialog>

        {confirmNode}
    </div>
  );
}
