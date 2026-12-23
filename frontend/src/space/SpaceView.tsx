import { tr } from "@/i18n";
import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import {
  Archive,
  ChevronLeft,
  Copy,
  Download,
  Eraser,
  File as FileIcon,
  Folder,
  RefreshCw,
  Trash2,
} from "lucide-react";
import { Button, EmptyState, IconButton, Input, Panel, Segment } from "@/components/ui/primitives";
import { useConfirm } from "@/components/ui/Dialog";
import { toast } from "@/stores/toast";
import { copyText, fmtBytes, fmtDay, fmtTime } from "@/lib/format";
import { Markdown } from "@/chat/markdown";
import {
  cleanup,
  downloadArchive,
  downloadFile,
  listDir,
  readFile,
  removePath,
  type FsContent,
  type FsEntry,
  type FsListing,
} from "./spaceApi";

type CleanScope = "tmp" | "workspace" | "both";

const ROOTS: Array<{ label: string; path: string }> = [
  { label: "workspace", path: "/sandbox/workspace" },
  { label: "artifacts", path: "/sandbox/artifacts" },
  { label: "tmp", path: "/sandbox/tmp" },
];

function parentOf(listing: FsListing | null) {
  if (!listing) return null;
  if (listing.parent_rel_path === null) return null;
  return listing.parent_rel_path ? `/sandbox/${listing.parent_rel_path}` : "/sandbox";
}

function saveBlob(blob: Blob, name: string) {
  const url = URL.createObjectURL(blob);
  const a = document.createElement("a");
  a.href = url;
  a.download = name;
  document.body.appendChild(a);
  a.click();
  a.remove();
  window.setTimeout(() => URL.revokeObjectURL(url), 2000);
}

function PreviewBody({ file }: { file: FsContent }) {
  const [raw, setRaw] = useState(false);
  if (file.kind === "image" && file.data_url) {
    return (
      <div className="grid place-items-center p-3">
        <img src={file.data_url} alt={file.name} className="max-h-[320px] max-w-full rounded-md border border-line" />
      </div>
    );
  }
  const markdown = /\.(md|markdown)$/i.test(file.name || file.ext);
  return (
    <>
      {markdown && (
        <div className="flex justify-end border-b border-line px-2 py-1">
          <Button size="sm" onClick={() => setRaw(!raw)}>{raw ? tr("渲染预览") : tr("查看原文")}</Button>
        </div>
      )}
      {markdown && !raw ? (
        <div className="max-h-[60dvh] overflow-auto p-3"><Markdown text={file.content || tr("（空文件）")} localPreview /></div>
      ) : (
        <pre className="max-h-[60dvh] overflow-auto whitespace-pre-wrap break-all p-2.5 font-mono text-[10.5px] leading-[1.65] text-tx2">
          {file.content || tr("（空文件）")}
        </pre>
      )}
    </>
  );
}

export function SpaceView() {
  const [path, setPath] = useState(ROOTS[0].path);
  const [listing, setListing] = useState<FsListing | null>(null);
  const [selected, setSelected] = useState<FsEntry | null>(null);
  const [file, setFile] = useState<FsContent | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState("");
  const [filter, setFilter] = useState("");
  const [cleanScope, setCleanScope] = useState<CleanScope>("tmp");
  const [archivingPath, setArchivingPath] = useState("");
  const requestId = useRef(0);
  const { confirm, confirmNode } = useConfirm();

  const open = useCallback(async (target: string) => {
    const request = ++requestId.current;
    setSelected(null);
    setFile(null);
    setLoading(true);
    setError("");
    try {
      const data = await listDir(target);
      if (request !== requestId.current) return;
      setListing(data);
      setPath(data.is_dir ? data.path : target);
      if (!data.is_dir) {
        const content = await readFile(target);
        if (request !== requestId.current) return;
        setSelected(data.entries[0] ?? null);
        setFile(content);
      }
    } catch (err) {
      if (request !== requestId.current) return;
      setError(err instanceof Error ? err.message : tr("目录读取失败"));
      setListing(null);
    } finally {
      if (request === requestId.current) setLoading(false);
    }
  }, []);

  useEffect(() => {
    void open(ROOTS[0].path);
  }, [open]);

  const entries = useMemo(() => {
    if (!listing) return [];
    const q = filter.trim().toLowerCase();
    return q ? listing.entries.filter((e) => e.name.toLowerCase().includes(q)) : listing.entries;
  }, [listing, filter]);

  async function activate(entry: FsEntry) {
    if (entry.is_dir) {
      await open(entry.path);
      return;
    }
    const request = ++requestId.current;
    setSelected(entry);
    setFile(null);
    setLoading(false);
    try {
      const content = await readFile(entry.path);
      if (request === requestId.current) setFile(content);
    } catch (err) {
      if (request !== requestId.current) return;
      setSelected(null);
      toast(err instanceof Error ? err.message : tr("文件读取失败"), true);
    }
  }

  async function download(entry: FsEntry) {
    try {
      saveBlob(await downloadFile(entry.path), entry.name);
    } catch (err) {
      toast(err instanceof Error ? err.message : tr("下载失败"), true);
    }
  }

  async function downloadZip(targetPath: string, nameHint: string) {
    if (archivingPath) return;
    setArchivingPath(targetPath);
    try {
      const cleanName = (nameHint || "archive").replace(/[^\w.\-]+/g, "_") || "archive";
      const result = await downloadArchive(targetPath);
      saveBlob(result.blob, `${cleanName}.zip`);
      if (result.truncated) {
        toast(
          tr(
            "已下载 {0}.zip（因体积或数量限制跳过 {1} 个文件，详情见压缩包内 ARCHIVE_MANIFEST_WARNINGS.txt）",
            cleanName,
            result.skippedCount,
          ),
          true,
        );
      } else {
        toast(tr("已打包下载 {0}.zip", cleanName));
      }
    } catch (err) {
      toast(err instanceof Error ? err.message : tr("打包下载失败"), true);
    } finally {
      setArchivingPath("");
    }
  }

  async function remove(entry: FsEntry) {
    const ok = await confirm({
      title: tr("删除「{0}」？", entry.name),
      text: entry.is_dir ? tr("目录会连同内部所有文件一并删除，无法撤销。") : tr("文件将被永久删除，无法撤销。"),
      okText: tr("删除"),
      tone: "danger",
    });
    if (!ok) return;
    try {
      await removePath(entry.path);
      toast(tr("已删除"));
      if (selected?.path === entry.path) {
        setSelected(null);
        setFile(null);
      }
      await open(listing?.path ?? ROOTS[0].path);
    } catch (err) {
      toast(err instanceof Error ? err.message : tr("删除失败"), true);
    }
  }

  async function runCleanup() {
    const label = cleanScope === "both" ? tr("tmp 与 workspace") : cleanScope;
    const ok = await confirm({
      title: tr("清理 {0}？", label),
      text: tr("清理会删除目录内的临时文件；有任务正在运行或等待人工处理时后端会拒绝执行。"),
      okText: tr("开始清理"),
      tone: "danger",
    });
    if (!ok) return;
    try {
      const res = await cleanup(cleanScope);
      toast(tr("已清理 {0} 项", res.removed));
      await open(listing?.path ?? ROOTS[0].path);
    } catch (err) {
      toast(err instanceof Error ? err.message : tr("清理失败"), true);
    }
  }

  const crumbs = (listing?.rel_path ?? "").split("/").filter(Boolean);
  const parent = parentOf(listing);

  return (
    <div className="min-h-0 flex-1 overflow-auto [scrollbar-gutter:stable]">
      <div className="mx-auto grid w-full max-w-[1180px] grid-cols-1 gap-3 px-3 py-4 sm:px-5 lg:grid-cols-[minmax(0,1.15fr)_minmax(320px,.85fr)] lg:items-start">
        <header className="col-span-full flex flex-wrap items-end gap-3">
          <div>
            <h2 className="text-[17px] font-semibold tracking-tight">{tr("工作空间")}</h2>
            <p className="mt-0.5 text-[11px] text-tx3">
              {tr("沙盒目录只读预览与清理；删除操作会连同子目录一起移除。")}
            </p>
          </div>
          <span className="flex-1" />
          <Segment
            value={cleanScope}
            onChange={(v) => setCleanScope(v)}
            options={[
              { value: "tmp", label: "tmp" },
              { value: "workspace", label: "workspace" },
              { value: "both", label: tr("全部") },
            ]}
          />
          <Button size="sm" onClick={() => void runCleanup()}>
            <Eraser size={13} strokeWidth={1.7} />
            {tr("清理临时文件")}
          </Button>
          <Button size="sm" onClick={() => void open(listing?.path ?? path)} disabled={loading}>
            <RefreshCw size={13} strokeWidth={1.7} className={loading ? "animate-spin" : undefined} />
            {tr("刷新")}
          </Button>
        </header>

        <div className="col-span-full flex flex-wrap items-center gap-1.5 text-[10.5px] text-tx3 [overflow-wrap:anywhere]">
          {ROOTS.map((root) => (
            <Button
              key={root.path}
              size="sm"
              variant={listing?.path === root.path ? "primary" : "outline"}
              onClick={() => void open(root.path)}
            >
              {root.label}
            </Button>
          ))}
          <span className="mx-1 h-3 w-px bg-line-strong" />
          <button
            type="button"
            className="rounded px-1 font-mono hover:text-tx"
            onClick={() => void open("/sandbox")}
          >
            /sandbox
          </button>
          {crumbs.map((c, i) => {
            const target = `/sandbox/${crumbs.slice(0, i + 1).join("/")}`;
            return (
              <span key={target} className="flex items-center gap-1">
                <span>/</span>
                <button
                  type="button"
                  className="rounded px-1 font-mono hover:text-tx"
                  onClick={() => void open(target)}
                >
                  {c}
                </button>
              </span>
            );
          })}
        </div>

        {error && (
          <p role="alert" className="col-span-full rounded-md border border-danger/25 bg-danger/10 px-2.5 py-2 text-[11px] text-danger">
            {error}
          </p>
        )}

        <div className="col-span-full flex flex-wrap items-center gap-2">
          {parent && (
            <Button size="sm" onClick={() => void open(parent)}>
              <ChevronLeft size={13} strokeWidth={1.7} />
              {tr("上一级")}
            </Button>
          )}
          <Input
            value={filter}
            onChange={(e) => setFilter(e.target.value)}
            placeholder={tr("过滤当前目录…")}
            className="max-w-[240px]"
            aria-label={tr("过滤当前目录")}
          />
          <span className="text-[10px] text-tx3">{tr("{0} 项", entries.length)}</span>
          {listing?.is_dir && listing.path !== "/sandbox" && (
            <Button
              size="sm"
              className="ml-auto"
              disabled={Boolean(archivingPath)}
              onClick={() => void downloadZip(listing.path, crumbs[crumbs.length - 1] || "sandbox")}
            >
              <Archive size={13} strokeWidth={1.7} />
              {archivingPath === listing.path ? tr("打包中…") : tr("打包下载当前目录 (.zip)")}
            </Button>
          )}
        </div>

        <div className="min-w-0 overflow-auto rounded-[9px] border border-line bg-panel lg:max-h-[66dvh]">
          <table className="w-full min-w-[490px] table-fixed border-collapse text-left">
            <thead>
              <tr>
                <th className="h-8 border-b border-line bg-accent/5 px-3 text-[9.5px] font-semibold tracking-wide text-tx3">
                  {tr("名称")}
                </th>
                <th className="h-8 w-[88px] border-b border-line bg-accent/5 px-3 text-[9.5px] font-semibold tracking-wide text-tx3">
                  {tr("大小")}
                </th>
                <th className="h-8 w-[115px] border-b border-line bg-accent/5 px-3 text-[9.5px] font-semibold tracking-wide text-tx3">
                  {tr("修改时间")}
                </th>
                <th className="h-8 w-[124px] border-b border-line bg-accent/5 px-3 text-right text-[9.5px] font-semibold tracking-wide text-tx3">
                  {tr("操作")}
                </th>
              </tr>
            </thead>
            <tbody>
              {entries.map((entry) => (
                <tr
                  key={entry.path}
                  className={`cursor-pointer border-b border-line last:border-0 hover:bg-accent/6 ${
                    selected?.path === entry.path ? "bg-accent/10" : ""
                  }`}
                  onClick={() => void activate(entry)}
                >
                  <td className="px-3 py-2">
                    <span className="flex items-center gap-1.5">
                      {entry.is_dir ? (
                        <Folder size={14} strokeWidth={1.7} className="flex-none text-accent" />
                      ) : (
                        <FileIcon size={14} strokeWidth={1.7} className="flex-none text-tx3" />
                      )}
                      <span className="truncate text-[11.5px] text-tx" title={entry.name}>
                        {entry.name}
                      </span>
                    </span>
                  </td>
                  <td className="px-3 py-2 font-mono text-[10px] text-tx3">
                    {fmtBytes(entry.size)}
                  </td>
                  <td className="px-3 py-2 font-mono text-[10px] text-tx3">
                    {fmtDay(entry.mtime)} {fmtTime(entry.mtime)}
                  </td>
                  <td className="px-3 py-2">
                    <div className="flex justify-end gap-0.5" onClick={(e) => e.stopPropagation()}>
                      {entry.is_dir ? (
                        <IconButton
                          label={tr("打包下载 {0}.zip", entry.name)}
                          disabled={Boolean(archivingPath)}
                          onClick={() => void downloadZip(entry.path, entry.name)}
                        >
                          <Archive size={13} strokeWidth={1.7} />
                        </IconButton>
                      ) : (
                        <IconButton label={tr("下载 {0}", entry.name)} onClick={() => void download(entry)}>
                          <Download size={13} strokeWidth={1.7} />
                        </IconButton>
                      )}
                      <IconButton label={tr("复制工作区路径 {0}", entry.name)} onClick={() => void copyText(entry.path).then((ok) => toast(ok ? tr("已复制路径") : tr("复制失败"), !ok))}>
                        <Copy size={13} strokeWidth={1.7} />
                      </IconButton>
                      {!(["/sandbox", "/sandbox/workspace", "/sandbox/tmp", "/sandbox/artifacts"].includes(listing?.path ?? "") && entry.is_dir && entry.path === `/sandbox/${entry.name}`) && (
                        <IconButton
                          label={tr("删除 {0}", entry.name)}
                          onClick={() => void remove(entry)}
                          className="hover:bg-danger/12 hover:text-danger"
                        >
                          <Trash2 size={13} strokeWidth={1.7} />
                        </IconButton>
                      )}
                    </div>
                  </td>
                </tr>
              ))}
              {!entries.length && (
                <tr>
                  <td colSpan={4}>
                    {loading ? (
                      <div className="py-8 text-center text-[11px] text-tx3">{tr("正在读取目录…")}</div>
                    ) : (
                      <EmptyState
                        title={filter ? tr("没有匹配的文件") : tr("目录为空")}
                        desc={filter ? tr("试试清空过滤条件。") : tr("任务运行时会在 workspace / artifacts / tmp 下产生文件。")}
                      />
                    )}
                  </td>
                </tr>
              )}
            </tbody>
          </table>
        </div>

        <Panel
          title={tr("文件预览")}
          extra={selected?.name}
          bodyClassName="p-0"
          className="min-w-0"
        >
          {file ? (
            <>
              {file.truncated && (
                <div className="border-b border-line bg-amber/8 px-2.5 py-1.5 text-[10px] text-amber">
                  {tr("文件较大，仅显示前 {0} 内容。", fmtBytes(file.content.length))}
                </div>
              )}
              <PreviewBody key={file.path} file={file} />
            </>
          ) : (
            <div className="px-3 py-4 text-[11px] text-tx3">
              {selected ? tr("正在读取文件…") : <>{tr("选择")}<span className="hidden lg:inline">{tr("左侧")}</span><span className="lg:hidden">{tr("上方")}</span>{tr("文件查看内容。")}</>}
            </div>
          )}
        </Panel>
      </div>
      {confirmNode}
    </div>
  );
}
