import { tr } from "@/i18n";
import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { AlertTriangle, FileArchive, FileCode2, Loader2, Trash2, Upload } from "lucide-react";
import { ApiError, post } from "@/lib/api";
import type { SourceScript } from "@/lib/types";
import { toast } from "@/stores/toast";
import { Button, Input, Pill, Segment, Select, Switch, Textarea } from "@/components/ui/primitives";
import { Dialog } from "@/components/ui/Dialog";

interface DraftImportItem {
  localId: string;
  title: string;
  filename: string;
  language: string;
  site: string;
  description: string;
  code: string;
  tags: string[];
}

interface ImportPreviewRow {
  title: string;
  filename: string;
  original_filename?: string;
  language: string;
  site: string;
  code_lines: number;
  code_bytes: number;
  params_count: number;
  conflict: boolean;
  existing_id?: string;
  action: "create" | "rename" | "overwrite" | "skip" | "error";
  error?: string;
}

interface SourceImportResponse {
  ok: boolean;
  dry_run: boolean;
  created_count: number;
  updated_count: number;
  skipped_count: number;
  error_count: number;
  created: SourceScript[];
  updated: SourceScript[];
  skipped: Array<{ filename: string; site?: string; existing_id?: string; reason?: string }>;
  errors: Array<{ filename: string; error: string }>;
  preview: ImportPreviewRow[];
}

const ACCEPTED_EXTS = ".py,.sh,.bash,.zsh,.js,.mjs,.cjs,.ts,.tsx,.jsx,.json,.yaml,.yml,.txt,.md,.zip";
const MAX_ZIP_BYTES = 8 * 1024 * 1024;
const MAX_TEXT_FILE_BYTES = 512 * 1024;

function inferLang(filename: string): string {
  const ext = filename.split(".").pop()?.toLowerCase() ?? "";
  if (ext === "py") return "python";
  if (ext === "sh" || ext === "bash" || ext === "zsh") return "bash";
  if (ext === "js" || ext === "mjs" || ext === "cjs" || ext === "jsx") return "javascript";
  if (ext === "ts" || ext === "tsx") return "typescript";
  return "other";
}

function stemName(filename: string): string {
  const base = filename.split(/[\\/]/).pop() ?? filename;
  const idx = base.lastIndexOf(".");
  return idx > 0 ? base.slice(0, idx) : base || "imported_script";
}

function arrayBufferToBase64(buf: ArrayBuffer): string {
  const bytes = new Uint8Array(buf);
  const chunkSize = 0x8000;
  const chunks: string[] = [];
  for (let i = 0; i < bytes.length; i += chunkSize) {
    chunks.push(String.fromCharCode(...bytes.subarray(i, i + chunkSize)));
  }
  return btoa(chunks.join(""));
}

function parseMaybeJsonBundle(filename: string, rawText: string): DraftImportItem[] | null {
  if (!filename.toLowerCase().endsWith(".json") && !rawText.trim().startsWith("{") && !rawText.trim().startsWith("[")) {
    return null;
  }
  try {
    const parsed = JSON.parse(rawText);
    let arr: unknown[] | null = null;
    if (Array.isArray(parsed)) {
      arr = parsed;
    } else if (parsed && typeof parsed === "object") {
      const obj = parsed as Record<string, unknown>;
      if (Array.isArray(obj.sources)) arr = obj.sources;
      else if (Array.isArray(obj.items)) arr = obj.items;
      else if (typeof obj.code === "string") arr = [obj];
    }
    if (!arr || !arr.length) return null;
    const out: DraftImportItem[] = [];
    for (const raw of arr) {
      if (!raw || typeof raw !== "object") continue;
      const rec = raw as Record<string, unknown>;
      if (typeof rec.code !== "string" || !rec.code.trim()) continue;
      const fname = String(rec.filename ?? "").trim() || `${String(rec.title ?? "script").trim() || "script"}.py`;
      out.push({
        localId: `imp_${Date.now()}_${Math.random().toString(36).slice(2, 7)}`,
        title: String(rec.title ?? "").trim() || stemName(fname),
        filename: fname,
        language: String(rec.language ?? "").trim().toLowerCase() || inferLang(fname),
        site: String(rec.site ?? "").trim(),
        description: String(rec.description ?? "").trim(),
        code: rec.code,
        tags: Array.isArray(rec.tags) ? rec.tags.map((t) => String(t).trim()).filter(Boolean) : [],
      });
    }
    return out.length > 0 ? out : null;
  } catch {
    return null;
  }
}

function actionBadge(action: ImportPreviewRow["action"]): { tone: "ok" | "accent" | "warn" | "idle" | "err"; label: string } {
  switch (action) {
    case "create":
      return { tone: "ok", label: tr("新建") };
    case "rename":
      return { tone: "accent", label: tr("重命名") };
    case "overwrite":
      return { tone: "warn", label: tr("覆盖") };
    case "skip":
      return { tone: "idle", label: tr("跳过") };
    default:
      return { tone: "err", label: tr("错误") };
  }
}

export function SourceImportDialog({
  open,
  defaultSite = "",
  onClose,
  onImported,
}: {
  open: boolean;
  defaultSite?: string;
  onClose: () => void;
  onImported: (firstId?: string) => void;
}) {
  const fileInputRef = useRef<HTMLInputElement>(null);
  const [mode, setMode] = useState<"file" | "paste">("file");
  const [dragActive, setDragActive] = useState(false);
  const [draftItems, setDraftItems] = useState<DraftImportItem[]>([]);
  const [zipPayload, setZipPayload] = useState<{ name: string; size: number; b64: string } | null>(null);
  const [pasteFilename, setPasteFilename] = useState("imported_script.py");
  const [pasteTitle, setPasteTitle] = useState("");
  const [pasteCode, setPasteCode] = useState("");

  const [site, setSite] = useState(defaultSite);
  const [tagsText, setTagsText] = useState("");
  const [conflictMode, setConflictMode] = useState<"rename" | "overwrite" | "skip">("rename");
  const [useProxy, setUseProxy] = useState(true);
  const [useMail, setUseMail] = useState(true);

  const [previewRows, setPreviewRows] = useState<ImportPreviewRow[]>([]);
  const [previewErrors, setPreviewErrors] = useState<Array<{ filename: string; error: string }>>([]);
  const [previewLoading, setPreviewLoading] = useState(false);
  const [importing, setImporting] = useState(false);
  const previewSeqRef = useRef(0);

  useEffect(() => {
    if (!open) return;
    setSite(defaultSite === "通用" ? "" : defaultSite);
  }, [open, defaultSite]);

  const resetAll = useCallback(() => {
    setMode("file");
    setDragActive(false);
    setDraftItems([]);
    setZipPayload(null);
    setPasteFilename("imported_script.py");
    setPasteTitle("");
    setPasteCode("");
    setTagsText("");
    setConflictMode("rename");
    setUseProxy(true);
    setUseMail(true);
    setPreviewRows([]);
    setPreviewErrors([]);
    setPreviewLoading(false);
    previewSeqRef.current += 1;
  }, []);

  const handleClose = () => {
    if (importing) return;
    resetAll();
    onClose();
  };

  const parsedTags = useMemo(
    () =>
      tagsText
        .split(/[,，、;；]+/)
        .map((t) => t.trim())
        .filter(Boolean),
    [tagsText]
  );

  // Build effective items list including pasted content if user submits directly from paste tab.
  const effectiveDraftItems = useMemo(() => {
    if (mode !== "paste" || !pasteCode.trim()) return draftItems;
    const bundle = parseMaybeJsonBundle(pasteFilename, pasteCode);
    if (bundle) return [...draftItems, ...bundle];
    const fname = pasteFilename.trim() || "imported_script.py";
    return [
      ...draftItems,
      {
        localId: "__paste__",
        title: pasteTitle.trim() || stemName(fname),
        filename: fname,
        language: inferLang(fname),
        site: "",
        description: "",
        code: pasteCode,
        tags: [],
      },
    ];
  }, [mode, pasteCode, pasteFilename, pasteTitle, draftItems]);

  // Live server dry-run preview whenever inputs or conflict strategy change.
  useEffect(() => {
    if (!open) return;
    if (!zipPayload && effectiveDraftItems.length === 0) {
      setPreviewRows([]);
      setPreviewErrors([]);
      setPreviewLoading(false);
      return;
    }
    const seq = ++previewSeqRef.current;
    const timer = window.setTimeout(async () => {
      setPreviewLoading(true);
      try {
        const res = await post<SourceImportResponse>("/api/sources/import", {
          items: effectiveDraftItems.map((it) => ({
            title: it.title,
            filename: it.filename,
            language: it.language,
            site: it.site,
            description: it.description,
            code: it.code,
            tags: it.tags,
          })),
          zip_b64: zipPayload?.b64 ?? "",
          default_site: site.trim(),
          default_tags: parsedTags,
          default_use_proxy: useProxy,
          default_use_mail: useMail,
          conflict_mode: conflictMode,
          dry_run: true,
        });
        if (seq !== previewSeqRef.current) return;
        setPreviewRows(res.preview ?? []);
        setPreviewErrors(res.errors ?? []);
      } catch (err) {
        if (seq !== previewSeqRef.current) return;
        setPreviewRows([]);
        setPreviewErrors([
          {
            filename: zipPayload?.name || "import",
            error: err instanceof ApiError ? err.detail : tr("预览解析失败"),
          },
        ]);
      } finally {
        if (seq === previewSeqRef.current) setPreviewLoading(false);
      }
    }, 220);
    return () => {
      window.clearTimeout(timer);
    };
  }, [open, effectiveDraftItems, zipPayload, site, parsedTags, useProxy, useMail, conflictMode]);

  const handleFiles = async (fileList: FileList | File[] | null | undefined) => {
    if (!fileList) return;
    const files = Array.from(fileList).filter(Boolean);
    if (!files.length) return;

    const added: DraftImportItem[] = [];
    let zipCandidate: File | null = null;
    const skippedMsgs: string[] = [];

    for (const file of files) {
      const lower = file.name.toLowerCase();
      if (lower.endsWith(".zip")) {
        if (file.size > MAX_ZIP_BYTES) {
          skippedMsgs.push(tr("{0} 超过 8MB 限制", file.name));
          continue;
        }
        zipCandidate = file;
        continue;
      }
      if (file.size > MAX_TEXT_FILE_BYTES) {
        skippedMsgs.push(tr("{0} 超过 512KB 单文件限制", file.name));
        continue;
      }
      try {
        const text = await file.text();
        if (text.includes("\u0000")) {
          skippedMsgs.push(tr("{0} 为二进制文件，已忽略", file.name));
          continue;
        }
        const bundle = parseMaybeJsonBundle(file.name, text);
        if (bundle) {
          added.push(...bundle);
        } else {
          added.push({
            localId: `imp_${Date.now()}_${Math.random().toString(36).slice(2, 7)}`,
            title: stemName(file.name),
            filename: file.name,
            language: inferLang(file.name),
            site: "",
            description: "",
            code: text,
            tags: [],
          });
        }
      } catch {
        skippedMsgs.push(tr("{0} 读取失败", file.name));
      }
    }

    if (zipCandidate) {
      const buf = await zipCandidate.arrayBuffer();
      setZipPayload({
        name: zipCandidate.name,
        size: zipCandidate.size,
        b64: arrayBufferToBase64(buf),
      });
    }
    if (added.length > 0) {
      setDraftItems((prev) => [...prev, ...added]);
    }
    if (skippedMsgs.length > 0) {
      toast(skippedMsgs.slice(0, 2).join("；"), true);
    }
  };

  const commitPasteToList = () => {
    if (!pasteCode.trim()) {
      toast(tr("请先粘贴源代码或 JSON 导出包"), true);
      return;
    }
    const bundle = parseMaybeJsonBundle(pasteFilename, pasteCode);
    if (bundle) {
      setDraftItems((prev) => [...prev, ...bundle]);
      toast(tr("已解析 {0} 份源码加入导入列表", bundle.length));
    } else {
      const fname = pasteFilename.trim() || "imported_script.py";
      setDraftItems((prev) => [
        ...prev,
        {
          localId: `imp_${Date.now()}_${Math.random().toString(36).slice(2, 7)}`,
          title: pasteTitle.trim() || stemName(fname),
          filename: fname,
          language: inferLang(fname),
          site: "",
          description: "",
          code: pasteCode,
          tags: [],
        },
      ]);
      toast(tr("已加入待导入列表"));
    }
    setPasteCode("");
    setPasteTitle("");
    setMode("file");
  };

  const runImport = async () => {
    if (!zipPayload && effectiveDraftItems.length === 0) {
      toast(tr("请先选择文件或粘贴源码"), true);
      return;
    }
    setImporting(true);
    try {
      const res = await post<SourceImportResponse>("/api/sources/import", {
        items: effectiveDraftItems.map((it) => ({
          title: it.title,
          filename: it.filename,
          language: it.language,
          site: it.site,
          description: it.description,
          code: it.code,
          tags: it.tags,
        })),
        zip_b64: zipPayload?.b64 ?? "",
        default_site: site.trim(),
        default_tags: parsedTags,
        default_use_proxy: useProxy,
        default_use_mail: useMail,
        conflict_mode: conflictMode,
        dry_run: false,
      });
      const firstId = res.created?.[0]?.id || res.updated?.[0]?.id || "";
      const summaryParts = [
        res.created_count > 0 ? tr("新增 {0} 份", res.created_count) : "",
        res.updated_count > 0 ? tr("覆盖 {0} 份", res.updated_count) : "",
        res.skipped_count > 0 ? tr("跳过 {0} 份", res.skipped_count) : "",
        res.error_count > 0 ? tr("失败 {0} 份", res.error_count) : "",
      ].filter(Boolean);
      toast(
        summaryParts.length > 0 ? tr("导入完成：{0}", summaryParts.join("，")) : tr("未导入任何源码"),
        res.created_count + res.updated_count === 0 && res.error_count > 0
      );
      resetAll();
      onClose();
      onImported(firstId || undefined);
    } catch (err) {
      toast(err instanceof ApiError ? err.detail : tr("导入失败"), true);
    } finally {
      setImporting(false);
    }
  };

  const actionableCount = previewRows.filter((r) => r.action === "create" || r.action === "rename" || r.action === "overwrite").length;
  const totalCandidates = previewRows.length;

  return (
    <Dialog
      open={open}
      onClose={handleClose}
      title={tr("导入源码到代码库")}
      description={tr("支持多文件批量上传、ZIP 压缩包自动拆解及 JSON 导出包导入，导入后自动静态识别运行参数。")}
      width={720}
      footer={
        <>
          <span className="text-[10.5px] text-tx3">
            {previewLoading
              ? tr("正在校验并解析参数…")
              : totalCandidates > 0
                ? tr("共 {0} 项 · 将写入 {1} 项", totalCandidates, actionableCount)
                : tr("请选择文件、ZIP 包或粘贴源码")}
          </span>
          <span className="flex-1" />
          <Button size="sm" onClick={handleClose} disabled={importing}>
            {tr("取消")}
          </Button>
          <Button
            size="sm"
            variant="primary"
            disabled={importing || previewLoading || (!zipPayload && effectiveDraftItems.length === 0)}
            onClick={() => void runImport()}
          >
            {importing ? <Loader2 size={12} className="animate-spin" /> : <Upload size={12} />}
            {importing ? tr("导入中…") : tr("开始导入")}
          </Button>
        </>
      }
    >
      <div className="mt-2.5 flex flex-col gap-3">
        <div className="flex flex-wrap items-center justify-between gap-2">
          <Segment
            value={mode}
            onChange={(v) => setMode(v as "file" | "paste")}
            options={[
              { value: "file", label: tr("文件 / ZIP 上传") },
              { value: "paste", label: tr("粘贴代码 / JSON") },
            ]}
          />
          {(draftItems.length > 0 || zipPayload) && (
            <Button
              size="sm"
              onClick={() => {
                setDraftItems([]);
                setZipPayload(null);
                setPreviewRows([]);
                setPreviewErrors([]);
              }}
            >
              <Trash2 size={11} />
              {tr("清空列表")}
            </Button>
          )}
        </div>

        {mode === "file" ? (
          <div
            onDragOver={(e) => {
              e.preventDefault();
              setDragActive(true);
            }}
            onDragLeave={(e) => {
              if (!e.currentTarget.contains(e.relatedTarget as Node | null)) setDragActive(false);
            }}
            onDrop={(e) => {
              e.preventDefault();
              setDragActive(false);
              void handleFiles(e.dataTransfer.files);
            }}
            className={`flex flex-col items-center justify-center gap-1.5 rounded-lg border border-dashed px-4 py-5 text-center transition-colors ${
              dragActive
                ? "border-accent bg-accent/10"
                : "border-line-strong bg-bg/45 hover:border-accent/45"
            }`}
          >
            <input
              ref={fileInputRef}
              type="file"
              multiple
              accept={ACCEPTED_EXTS}
              className="hidden"
              onChange={(e) => {
                void handleFiles(e.target.files);
                e.target.value = "";
              }}
            />
            <Upload size={18} strokeWidth={1.7} className="text-accent" />
            <div className="text-[11.5px] font-medium text-tx">
              {tr("拖拽脚本文件、JSON 导出包或 .zip 压缩包到此处")}
            </div>
            <div className="text-[10px] text-tx3">
              {tr("支持 .py / .sh / .js / .ts / .json / .zip（单文件 ≤ 512KB，ZIP ≤ 8MB 且自动过滤二进制与隐藏目录）")}
            </div>
            <Button size="sm" className="mt-1" onClick={() => fileInputRef.current?.click()}>
              <FileCode2 size={12} />
              {tr("选择文件")}
            </Button>
          </div>
        ) : (
          <div className="flex flex-col gap-2 rounded-lg border border-line bg-bg/40 p-2.5">
            <div className="grid gap-2 sm:grid-cols-2">
              <label className="flex flex-col gap-1 text-[10px] text-tx3">
                {tr("文件名")}
                <Input
                  value={pasteFilename}
                  onChange={(e) => setPasteFilename(e.target.value)}
                  placeholder="register_bot.py"
                  className="font-mono"
                />
              </label>
              <label className="flex flex-col gap-1 text-[10px] text-tx3">
                {tr("标题（可选）")}
                <Input
                  value={pasteTitle}
                  onChange={(e) => setPasteTitle(e.target.value)}
                  placeholder={tr("留空默认取文件名")}
                />
              </label>
            </div>
            <Textarea
              rows={7}
              value={pasteCode}
              onChange={(e) => setPasteCode(e.target.value)}
              placeholder={tr("粘贴完整脚本代码，或粘贴 JSON 源码包（[{title, filename, code}, ...]）…")}
              className="font-mono text-[11px]"
            />
            <div className="flex justify-end">
              <Button size="sm" onClick={commitPasteToList} disabled={!pasteCode.trim()}>
                {tr("加入待导入列表")}
              </Button>
            </div>
          </div>
        )}

        {zipPayload && (
          <div className="flex items-center gap-2 rounded-md border border-accent/35 bg-accent/8 px-2.5 py-1.5 text-[11px]">
            <FileArchive size={14} className="shrink-0 text-accent" />
            <span className="min-w-0 flex-1 truncate font-mono text-tx">{zipPayload.name}</span>
            <span className="font-mono text-[10px] text-tx3">{(zipPayload.size / 1024).toFixed(1)} KB</span>
            <button
              type="button"
              onClick={() => setZipPayload(null)}
              className="text-[10px] text-tx3 hover:text-danger"
            >
              {tr("移除")}
            </button>
          </div>
        )}

        {draftItems.length > 0 && (
          <div className="flex flex-col gap-1">
            <div className="text-[10px] font-medium text-tx2">
              {tr("已选择文件（{0}）— 可微调标题与关联站点", draftItems.length)}
            </div>
            <div className="max-h-[160px] overflow-auto rounded-md border border-line bg-bg/40">
              {draftItems.map((item) => (
                <div
                  key={item.localId}
                  className="grid grid-cols-[minmax(0,1fr)_minmax(0,120px)_auto] items-center gap-1.5 border-b border-line px-2 py-1.5 last:border-b-0"
                >
                  <div className="min-w-0">
                    <Input
                      value={item.title}
                      onChange={(e) =>
                        setDraftItems((prev) =>
                          prev.map((d) => (d.localId === item.localId ? { ...d, title: e.target.value } : d))
                        )
                      }
                      aria-label={tr("源码标题")}
                      className="h-6 text-[11px]"
                    />
                    <div className="mt-0.5 truncate font-mono text-[9.5px] text-tx3">
                      {item.filename} · {item.language}
                    </div>
                  </div>
                  <Input
                    value={item.site}
                    onChange={(e) =>
                      setDraftItems((prev) =>
                        prev.map((d) => (d.localId === item.localId ? { ...d, site: e.target.value } : d))
                      )
                    }
                    placeholder={site.trim() || tr("默认站点")}
                    aria-label={tr("关联站点")}
                    className="h-6 text-[10.5px]"
                  />
                  <button
                    type="button"
                    onClick={() => setDraftItems((prev) => prev.filter((d) => d.localId !== item.localId))}
                    aria-label={tr("移除")}
                    className="rounded p-1 text-tx3 hover:bg-danger/12 hover:text-danger"
                  >
                    <Trash2 size={12} />
                  </button>
                </div>
              ))}
            </div>
          </div>
        )}

        <div className="grid gap-2 sm:grid-cols-3">
          <label className="flex flex-col gap-1 text-[10px] text-tx3">
            {tr("默认关联站点（可选）")}
            <Input
              value={site}
              onChange={(e) => setSite(e.target.value)}
              placeholder="example.com"
            />
          </label>
          <label className="flex flex-col gap-1 text-[10px] text-tx3">
            {tr("批量附加标签（逗号分隔）")}
            <Input
              value={tagsText}
              onChange={(e) => setTagsText(e.target.value)}
              placeholder={tr("例如：导入, 协议")}
            />
          </label>
          <div className="flex flex-col gap-1 text-[10px] text-tx3">
            {tr("同名冲突策略")}
            <Select
              value={conflictMode}
              onChange={(v) => setConflictMode(v as "rename" | "overwrite" | "skip")}
              ariaLabel={tr("同名冲突策略")}
              options={[
                { value: "rename", label: tr("重命名保留（自动加序号）") },
                { value: "overwrite", label: tr("覆盖并保留历史版本") },
                { value: "skip", label: tr("跳过同名文件") },
              ]}
            />
          </div>
        </div>

        <div className="flex flex-wrap items-center gap-4 rounded-md border border-line bg-bg/50 px-3 py-2 text-[10.5px]">
          <div className="flex items-center gap-2">
            <Switch on={useProxy} onToggle={() => setUseProxy((v) => !v)} label={tr("默认启用系统代理池")} />
            <span className="text-tx2">{tr("默认启用系统代理池")}</span>
          </div>
          <div className="flex items-center gap-2">
            <Switch on={useMail} onToggle={() => setUseMail((v) => !v)} label={tr("默认启用系统邮箱池")} />
            <span className="text-tx2">{tr("默认启用系统邮箱池")}</span>
          </div>
        </div>

        {previewErrors.length > 0 && (
          <div className="rounded-md border border-amber/35 bg-amber/10 px-2.5 py-2 text-[10px] text-amber">
            <div className="flex items-center gap-1.5 font-medium">
              <AlertTriangle size={12} />
              {tr("部分条目被跳过或存在校验错误（{0}）", previewErrors.length)}
            </div>
            <ul className="mt-1 list-disc pl-4 text-[9.5px] leading-relaxed">
              {previewErrors.slice(0, 5).map((e, idx) => (
                <li key={`${e.filename}_${idx}`}>
                  <span className="font-mono">{e.filename}</span>: {e.error}
                </li>
              ))}
              {previewErrors.length > 5 && <li>{tr("其余 {0} 条未展开…", previewErrors.length - 5)}</li>}
            </ul>
          </div>
        )}

        {previewRows.length > 0 && (
          <div className="flex flex-col gap-1">
            <div className="flex items-center justify-between text-[10px] text-tx3">
              <span className="font-medium text-tx2">{tr("导入预检结果")}</span>
              <span>{tr("自动识别 CLI 参数与同名冲突")}</span>
            </div>
            <div className="max-h-[180px] overflow-auto rounded-md border border-line bg-bg/35">
              <table className="w-full border-collapse text-left text-[10.5px]">
                <thead>
                  <tr className="border-b border-line bg-panel2/60 text-[9.5px] text-tx3">
                    <th className="px-2 py-1 font-medium">{tr("文件")}</th>
                    <th className="px-2 py-1 font-medium">{tr("站点")}</th>
                    <th className="px-2 py-1 font-medium">{tr("参数")}</th>
                    <th className="px-2 py-1 font-medium">{tr("状态")}</th>
                  </tr>
                </thead>
                <tbody>
                  {previewRows.map((row, idx) => {
                    const badge = actionBadge(row.action);
                    return (
                      <tr key={`${row.filename}_${idx}`} className="border-b border-line last:border-b-0">
                        <td className="px-2 py-1.5">
                          <div className="truncate font-mono text-tx" title={row.filename}>
                            {row.filename}
                          </div>
                          <div className="text-[9px] text-tx3">
                            {row.title} · {row.code_lines} {tr("行")}
                          </div>
                        </td>
                        <td className="px-2 py-1.5 text-[10px] text-tx2">{row.site || tr("通用")}</td>
                        <td className="px-2 py-1.5 font-mono text-[10px] text-tx2">
                          {row.params_count > 0 ? tr("{0} 参数", row.params_count) : "—"}
                        </td>
                        <td className="px-2 py-1.5">
                          <Pill tone={badge.tone}>{badge.label}</Pill>
                        </td>
                      </tr>
                    );
                  })}
                </tbody>
              </table>
            </div>
          </div>
        )}
      </div>
    </Dialog>
  );
}
