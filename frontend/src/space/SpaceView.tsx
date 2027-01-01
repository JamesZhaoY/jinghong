import { tr } from "@/i18n";
import { bilingual, useLocaleKey } from "@/i18n/locale";
import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import {
  AlertTriangle,
  Archive,
  ChevronLeft,
  ChevronRight,
  Copy,
  Download,
  Eraser,
  File as FileIcon,
  FileArchive,
  FileCode2,
  FileImage,
  FileJson,
  FileText,
  Folder,
  FolderOpen,
  RefreshCw,
  Search,
  ShieldCheck,
  Trash2,
  X,
} from "lucide-react";
import { Button, EmptyState, IconButton, Input } from "@/components/ui/primitives";
import { Tooltip } from "@/components/ui/Tooltip";
import { useConfirm } from "@/components/ui/Dialog";
import { toast } from "@/stores/toast";
import { get } from "@/lib/api";
import { copyText, fmtBytes, fmtDay, fmtRelative, fmtTime } from "@/lib/format";
import { Markdown } from "@/chat/markdown";
import CodeBlock from "@/chat/CodeBlock";
import { useTopbarSlot } from "@/shell/topbarSlot";
import {
  cleanup,
  downloadArchive,
  downloadFile,
  removePath,
  type FsContent,
  type FsEntry,
  type FsListing,
} from "./spaceApi";

type CleanScope = "tmp" | "artifacts" | "workspace" | "all";

const ROOT_PATH = "/sandbox";
const ROOTS: Array<{ label: string; path: string }> = [
  { label: "workspace", path: "/sandbox/workspace" },
  { label: "artifacts", path: "/sandbox/artifacts" },
  { label: "tmp", path: "/sandbox/tmp" },
];
const PROTECTED_PATHS = new Set<string>([ROOT_PATH, ...ROOTS.map((root) => root.path)]);

export const DIR_SIZE_TRUNCATED_MSG =
  "目录大小统计不完整，部分内容因层级过深或无法读取而未计入，实际大小可能更大。";

export function isEntrySizeTruncated(entry: Pick<FsEntry, "is_dir" | "size_truncated" | "size_complete">): boolean {
  return Boolean(entry.is_dir && (entry.size_truncated || entry.size_complete === false));
}

export function formatEntrySize(entry: Pick<FsEntry, "is_dir" | "size" | "size_truncated" | "size_complete">): string {
  if (!entry.is_dir) return fmtBytes(entry.size);
  const truncated = isEntrySizeTruncated(entry);
  if (truncated) return `≥ ${fmtBytes(entry.size)}`;
  return entry.size > 0 ? fmtBytes(entry.size) : "—";
}

function parentDirOf(path: string): string | null {
  if (!path.startsWith(`${ROOT_PATH}/`)) return null;
  const index = path.lastIndexOf("/");
  if (index < 0) return null;
  const parent = path.slice(0, index);
  return parent.length < ROOT_PATH.length ? ROOT_PATH : parent;
}

function ancestorsOf(path: string): string[] {
  const out: string[] = [];
  let current = parentDirOf(path);
  while (current) {
    out.push(current);
    current = parentDirOf(current);
  }
  return out;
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

function isAbortError(err: unknown): boolean {
  return (
    (err instanceof DOMException && err.name === "AbortError") ||
    (err instanceof Error && err.name === "AbortError")
  );
}

function isSameOrDescendant(path: string, target: string): boolean {
  return path === target || path.startsWith(`${target}/`);
}

function nearestExistingDir(startPath: string, treeMap: Record<string, FsListing>): string {
  let candidate: string | null = startPath;
  while (candidate && !treeMap[candidate]) {
    candidate = parentDirOf(candidate);
  }
  return candidate ?? ROOT_PATH;
}

const fetchDirApi = (path: string, signal?: AbortSignal) =>
  get<FsListing>(`/api/sandbox/fs/list?path=${encodeURIComponent(path)}`, signal);

const readFileApi = (path: string, signal?: AbortSignal) =>
  get<FsContent>(`/api/sandbox/fs/read?path=${encodeURIComponent(path)}`, signal);

function FileTypeIcon({ name, size = 14 }: { name: string; size?: number }) {
  const lower = (name || "").toLowerCase();
  if (/\.(json|ya?ml|toml|har)$/.test(lower)) {
    return <FileJson size={size} strokeWidth={1.7} className="flex-none text-amber" />;
  }
  if (/\.(py|js|mjs|cjs|ts|tsx|jsx|sh|bash|html|css|sql|go|rs|java|c|cpp)$/.test(lower)) {
    return <FileCode2 size={size} strokeWidth={1.7} className="flex-none text-teal" />;
  }
  if (/\.(md|markdown|txt|log|csv)$/.test(lower)) {
    return <FileText size={size} strokeWidth={1.7} className="flex-none text-accent" />;
  }
  if (/\.(png|jpe?g|webp|gif|svg|ico|bmp)$/.test(lower)) {
    return <FileImage size={size} strokeWidth={1.7} className="flex-none text-[var(--tag-violet)]" />;
  }
  if (/\.(zip|tar|gz|tgz|7z|rar)$/.test(lower)) {
    return <FileArchive size={size} strokeWidth={1.7} className="flex-none text-tx2" />;
  }
  return <FileIcon size={size} strokeWidth={1.7} className="flex-none text-tx3" />;
}

function langOf(file: FsContent): string {
  if (file.kind === "binary") return "text";
  return (file.ext || "").replace(/^\./, "").toLowerCase() || "text";
}

function FilePreview({ file }: { file: FsContent }) {
  const [raw, setRaw] = useState(false);
  const markdown = file.kind !== "binary" && /\.(md|markdown)$/i.test(file.name || file.ext);
  if (file.kind === "image" && file.data_url) {
    return (
      <div className="grid min-h-0 flex-1 grid-cols-[minmax(0,1fr)] grid-rows-[minmax(0,1fr)] place-items-center overflow-auto bg-[var(--jh-canvas)] p-4">
        <img
          src={file.data_url}
          alt={file.name}
          className="max-h-full max-w-full rounded-md border border-line object-contain"
        />
      </div>
    );
  }
  if (!file.content) {
    return (
      <div className="grid min-h-0 flex-1 place-items-center bg-[var(--jh-canvas)] p-4 text-[11.5px] text-tx3">
        {tr("（空文件）")}
      </div>
    );
  }
  return (
    <>
      {markdown && (
        <div className="flex flex-none items-center justify-end border-b border-[var(--jh-line)] px-2.5 py-1.5">
          <Button size="sm" onClick={() => setRaw(!raw)}>
            {raw ? tr("渲染预览") : tr("查看原文")}
          </Button>
        </div>
      )}
      {markdown && !raw ? (
        <div className="min-h-0 flex-1 overflow-auto bg-[var(--jh-canvas)] p-4">
          <Markdown text={file.content} localPreview />
        </div>
      ) : (
        <div className="flex min-h-0 flex-1 flex-col overflow-hidden bg-[var(--jh-canvas)] [&>div]:my-0! [&>div]:flex! [&>div]:min-h-0 [&>div]:flex-1 [&>div]:flex-col [&>div]:rounded-none! [&>div]:border-0! [&>div]:bg-transparent! [&>div>div:first-child]:flex-none [&>div>div:last-child]:min-h-0 [&>div>div:last-child]:flex-1 [&>div>div:last-child]:overflow-auto [&>div>pre]:min-h-0 [&>div>pre]:flex-1 [&>div>pre]:overflow-auto">
          <CodeBlock code={file.content} lang={langOf(file)} />
        </div>
      )}
    </>
  );
}

export function SpaceView() {
  const [tree, setTree] = useState<Record<string, FsListing>>({});
  const [expanded, setExpanded] = useState<Set<string>>(() => new Set([ROOT_PATH]));
  const [loadingDirs, setLoadingDirs] = useState<Set<string>>(() => new Set());
  const [selected, setSelected] = useState<FsEntry | null>(null);
  const [activePath, setActivePath] = useState(ROOT_PATH);
  const [file, setFile] = useState<FsContent | null>(null);
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState("");
  const [filter, setFilter] = useState("");
  const [cleanScope, setCleanScope] = useState<CleanScope>("tmp");
  const [archivingPath, setArchivingPath] = useState("");
  const requestId = useRef(0);
  const refreshSeqRef = useRef(0);
  const aliveRef = useRef(true);
  const abortRef = useRef<AbortController | null>(null);
  const userInteractedRef = useRef(false);
  const treeRef = useRef(tree);
  treeRef.current = tree;
  const selectedRef = useRef(selected);
  selectedRef.current = selected;
  const activePathRef = useRef(activePath);
  activePathRef.current = activePath;
  const localeKey = useLocaleKey();
  const { confirm, confirmNode } = useConfirm();

  const fetchDir = useCallback(async (dirPath: string) => {
    setError("");
    setLoadingDirs((prev) => new Set(prev).add(dirPath));
    try {
      const data = await fetchDirApi(dirPath, abortRef.current?.signal);
      if (!aliveRef.current) return null;
      setError("");
      setTree((prev) => ({ ...prev, [dirPath]: data }));
      return data;
    } catch (err) {
      if (!aliveRef.current || isAbortError(err)) return null;
      setError(err instanceof Error ? err.message : tr("目录读取失败"));
      return null;
    } finally {
      if (aliveRef.current) {
        setLoadingDirs((prev) => {
          const next = new Set(prev);
          next.delete(dirPath);
          return next;
        });
      }
    }
  }, []);

  useEffect(() => {
    aliveRef.current = true;
    const ac = new AbortController();
    abortRef.current = ac;
    void (async () => {
      setLoading(true);
      setError("");
      try {
        const root = await fetchDirApi(ROOT_PATH, ac.signal);
        if (!aliveRef.current || ac.signal.aborted) return;
        setTree((prev) => ({ ...prev, [ROOT_PATH]: root }));
        if (!userInteractedRef.current) {
          setExpanded(new Set([ROOT_PATH]));
        }
        const firstRoot = ROOTS[0].path;
        if (root.entries.some((entry) => entry.path === firstRoot && entry.is_dir)) {
          try {
            const sub = await fetchDirApi(firstRoot, ac.signal);
            if (!aliveRef.current || ac.signal.aborted) return;
            setTree((prev) => ({ ...prev, [firstRoot]: sub }));
            if (!userInteractedRef.current) {
              setExpanded((prev) => {
                const next = new Set(prev);
                next.add(ROOT_PATH);
                next.add(firstRoot);
                return next;
              });
              setActivePath(firstRoot);
            }
          } catch {
            /* keep root only */
          }
        }
      } catch (err) {
        if (aliveRef.current && !ac.signal.aborted && !isAbortError(err)) {
          setError(err instanceof Error ? err.message : tr("目录读取失败"));
        }
      } finally {
        if (aliveRef.current && !ac.signal.aborted) setLoading(false);
      }
    })();
    return () => {
      aliveRef.current = false;
      ac.abort();
    };
  }, []);

  const refresh = useCallback(async () => {
    userInteractedRef.current = true;
    const refreshSeq = ++refreshSeqRef.current;
    const startReq = ++requestId.current;
    setLoading(true);
    setError("");
    const curSelected = selectedRef.current;
    const curActive = activePathRef.current;
    const dirs = Array.from(
      new Set([ROOT_PATH, ...Object.keys(treeRef.current), ...(!curSelected && curActive ? [curActive] : [])]),
    );
    const signal = abortRef.current?.signal;
    try {
      const results = await Promise.all(
        dirs.map(async (dirPath) => {
          try {
            return { ok: true as const, dirPath, listing: await fetchDirApi(dirPath, signal) };
          } catch (err) {
            if (isAbortError(err)) throw err;
            return { ok: false as const, dirPath };
          }
        }),
      );
      if (!aliveRef.current || signal?.aborted || refreshSeq !== refreshSeqRef.current) return;
      const okMap = new Map<string, FsListing>();
      const failedPaths = new Set<string>();
      for (const item of results) {
        if (item.ok) okMap.set(item.dirPath, item.listing);
        else failedPaths.add(item.dirPath);
      }
      const rootOk = okMap.has(ROOT_PATH);
      const isFailed = (dirPath: string) => {
        for (const failed of failedPaths) {
          if (isSameOrDescendant(dirPath, failed)) return true;
        }
        return false;
      };

      const nextTreeSnapshot: Record<string, FsListing> = {};
      for (const [dirPath, listing] of Object.entries(treeRef.current)) {
        if (rootOk && isFailed(dirPath)) continue;
        nextTreeSnapshot[dirPath] = listing;
      }
      for (const [dirPath, listing] of okMap.entries()) {
        nextTreeSnapshot[dirPath] = listing;
      }

      if (okMap.size > 0) {
        setTree((prev) => {
          const next: Record<string, FsListing> = {};
          for (const [dirPath, listing] of Object.entries(prev)) {
            if (rootOk && isFailed(dirPath)) continue;
            next[dirPath] = listing;
          }
          for (const [dirPath, listing] of okMap.entries()) {
            next[dirPath] = listing;
          }
          return next;
        });
        if (rootOk && failedPaths.size > 0) {
          setExpanded((prev) => {
            let changed = false;
            const next = new Set<string>();
            for (const dirPath of prev) {
              if (isFailed(dirPath)) {
                changed = true;
                continue;
              }
              next.add(dirPath);
            }
            return changed ? next : prev;
          });
        }
        if (rootOk && !curSelected && !nextTreeSnapshot[curActive] && startReq === requestId.current) {
          setActivePath(nearestExistingDir(parentDirOf(curActive) ?? ROOT_PATH, nextTreeSnapshot));
        }
      } else {
        setError(tr("目录读取失败"));
      }

      if (curSelected && startReq === requestId.current) {
        const fileReq = ++requestId.current;
        try {
          const content = await readFileApi(curSelected.path, signal);
          if (fileReq === requestId.current && aliveRef.current && !signal?.aborted) {
            setFile(content);
          }
        } catch (err) {
          if (isAbortError(err) || fileReq !== requestId.current || !aliveRef.current || signal?.aborted) return;
          setSelected(null);
          setFile(null);
          setActivePath(nearestExistingDir(parentDirOf(curSelected.path) ?? ROOT_PATH, nextTreeSnapshot));
        }
      }
    } catch (err) {
      if (!aliveRef.current || signal?.aborted || isAbortError(err) || refreshSeq !== refreshSeqRef.current) return;
      setError(err instanceof Error ? err.message : tr("目录读取失败"));
    } finally {
      if (aliveRef.current && !signal?.aborted && refreshSeq === refreshSeqRef.current) {
        setLoading(false);
      }
    }
  }, []);

  async function toggleDir(entry: FsEntry) {
    userInteractedRef.current = true;
    requestId.current += 1;
    setError("");
    setSelected(null);
    setFile(null);
    setActivePath(entry.path);
    if (expanded.has(entry.path)) {
      setExpanded((prev) => {
        const next = new Set(prev);
        next.delete(entry.path);
        return next;
      });
      return;
    }
    setExpanded((prev) => new Set(prev).add(entry.path));
    if (!treeRef.current[entry.path]) {
      const data = await fetchDir(entry.path);
      if (!data && aliveRef.current) {
        setExpanded((prev) => {
          if (!prev.has(entry.path)) return prev;
          const next = new Set(prev);
          next.delete(entry.path);
          return next;
        });
      }
    }
  }

  async function enterDir(entry: FsEntry) {
    userInteractedRef.current = true;
    requestId.current += 1;
    setError("");
    setSelected(null);
    setFile(null);
    setActivePath(entry.path);
    setExpanded((prev) => {
      const next = new Set(prev);
      ancestorsOf(entry.path).forEach((dir) => next.add(dir));
      next.add(entry.path);
      return next;
    });
    if (entry.path !== ROOT_PATH && !treeRef.current[ROOT_PATH]) {
      void fetchDir(ROOT_PATH);
    }
    if (!treeRef.current[entry.path]) await fetchDir(entry.path);
  }

  async function goToDir(dirPath: string) {
    userInteractedRef.current = true;
    requestId.current += 1;
    setError("");
    setSelected(null);
    setFile(null);
    setActivePath(dirPath);
    setExpanded((prev) => {
      const next = new Set(prev);
      [...ancestorsOf(dirPath), dirPath].forEach((dir) => next.add(dir));
      return next;
    });
    if (dirPath !== ROOT_PATH && !treeRef.current[ROOT_PATH]) {
      void fetchDir(ROOT_PATH);
    }
    if (!treeRef.current[dirPath]) await fetchDir(dirPath);
  }

  async function openFile(entry: FsEntry) {
    userInteractedRef.current = true;
    const request = ++requestId.current;
    setSelected(entry);
    setFile(null);
    setActivePath(entry.path);
    setError("");
    setExpanded((prev) => {
      const next = new Set(prev);
      ancestorsOf(entry.path).forEach((dir) => next.add(dir));
      return next;
    });
    try {
      const content = await readFileApi(entry.path, abortRef.current?.signal);
      if (request === requestId.current && aliveRef.current) setFile(content);
    } catch (err) {
      if (isAbortError(err) || request !== requestId.current || !aliveRef.current) return;
      setSelected(null);
      setFile(null);
      setActivePath(parentDirOf(entry.path) ?? ROOT_PATH);
      toast(err instanceof Error ? err.message : tr("文件读取失败"), true);
    }
  }

  async function download(entry: FsEntry) {
    try {
      const blob = await downloadFile(entry.path);
      if (!aliveRef.current) return;
      saveBlob(blob, entry.name);
    } catch (err) {
      if (aliveRef.current) toast(err instanceof Error ? err.message : tr("下载失败"), true);
    }
  }

  async function downloadZip(targetPath: string, nameHint: string) {
    if (archivingPath) return;
    setArchivingPath(targetPath);
    try {
      const cleanName = (nameHint || "archive").replace(/[^\w.\-]+/g, "_") || "archive";
      const result = await downloadArchive(targetPath);
      if (!aliveRef.current) return;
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
      if (aliveRef.current) toast(err instanceof Error ? err.message : tr("打包下载失败"), true);
    } finally {
      if (aliveRef.current) setArchivingPath("");
    }
  }

  async function remove(entry: FsEntry) {
    if (PROTECTED_PATHS.has(entry.path)) return;
    const ok = await confirm({
      title: tr("删除「{0}」？", entry.name),
      text: entry.is_dir ? tr("目录会连同内部所有文件一并删除，无法撤销。") : tr("文件将被永久删除，无法撤销。"),
      okText: tr("删除"),
      tone: "danger",
    });
    if (!ok || !aliveRef.current) return;
    userInteractedRef.current = true;
    const req = ++requestId.current;
    try {
      await removePath(entry.path);
      if (!aliveRef.current) return;
      toast(tr("已删除"));
      if (
        req === requestId.current &&
        ((selectedRef.current && isSameOrDescendant(selectedRef.current.path, entry.path)) ||
          isSameOrDescendant(activePathRef.current, entry.path))
      ) {
        setSelected(null);
        setFile(null);
        setActivePath(parentDirOf(entry.path) ?? ROOT_PATH);
      }
      setTree((prev) => {
        const next: Record<string, FsListing> = {};
        for (const [dirPath, listing] of Object.entries(prev)) {
          if (isSameOrDescendant(dirPath, entry.path)) continue;
          next[dirPath] = listing;
        }
        return next;
      });
      setExpanded((prev) => {
        const next = new Set(prev);
        for (const dirPath of prev) {
          if (isSameOrDescendant(dirPath, entry.path)) next.delete(dirPath);
        }
        return next;
      });
      const reloadDirs = Array.from(
        new Set([ROOT_PATH, ...Object.keys(treeRef.current)]),
      ).filter((dirPath) => !isSameOrDescendant(dirPath, entry.path));
      const signal = abortRef.current?.signal;
      const results = await Promise.all(
        reloadDirs.map(async (dirPath) => {
          try {
            return [dirPath, await fetchDirApi(dirPath, signal)] as const;
          } catch {
            return null;
          }
        }),
      );
      if (!aliveRef.current || signal?.aborted) return;
      setTree((prev) => {
        const next = { ...prev };
        for (const item of results) if (item) next[item[0]] = item[1];
        return next;
      });
    } catch (err) {
      if (aliveRef.current && !isAbortError(err)) {
        toast(err instanceof Error ? err.message : tr("删除失败"), true);
      }
    }
  }

  const runCleanup = useCallback(async (overrideScope?: CleanScope) => {
    userInteractedRef.current = true;
    const scope = overrideScope ?? cleanScope;
    const label =
      scope === "all"
        ? bilingual("tmp、artifacts 与 workspace", "tmp, artifacts & workspace")
        : scope;
    const ok = await confirm({
      title: tr("清理 {0}？", label),
      text:
        scope === "artifacts"
          ? bilingual(
              "清理会删除 /sandbox/artifacts 内已归档的抓包（HAR / 网页包 / 截图）等中间产物；有任务正在运行或等待人工处理时后端会拒绝执行。",
              "Clears captured HARs, bundles, and screenshots inside /sandbox/artifacts; blocked while any task is running or waiting for human input.",
            )
          : tr("清理会删除目录内的临时文件；有任务正在运行或等待人工处理时后端会拒绝执行。"),
      okText: tr("开始清理"),
      tone: "danger",
    });
    if (!ok || !aliveRef.current) return;
    try {
      const res = await cleanup(scope);
      if (!aliveRef.current) return;
      toast(tr("已清理 {0} 项", res.removed));
      await refresh();
    } catch (err) {
      if (aliveRef.current) toast(err instanceof Error ? err.message : tr("清理失败"), true);
    }
  }, [cleanScope, confirm, refresh]);

  const rootListing = tree[ROOT_PATH];
  const rootCount = rootListing?.entries.length ?? 0;

  const visibleRows = useMemo(() => {
    const out: Array<{ entry: FsEntry; depth: number }> = [];
    const walk = (dirPath: string, depth: number) => {
      const listing = tree[dirPath];
      if (!listing) return;
      for (const entry of listing.entries) {
        out.push({ entry, depth });
        if (entry.is_dir && expanded.has(entry.path)) walk(entry.path, depth + 1);
      }
    };
    walk(ROOT_PATH, 0);
    return out;
  }, [tree, expanded]);

  const searchMatches = useMemo(() => {
    const query = filter.trim().toLowerCase();
    if (!query) return [];
    const seen = new Set<string>();
    const out: FsEntry[] = [];
    for (const listing of Object.values(tree)) {
      for (const entry of listing.entries) {
        if (seen.has(entry.path)) continue;
        if (entry.name.toLowerCase().includes(query)) {
          seen.add(entry.path);
          out.push(entry);
        }
      }
    }
    return out;
  }, [tree, filter]);

  const activeDir = selected ? null : tree[activePath] ?? null;
  const crumbs = activePath.replace(/^\/sandbox\/?/, "").split("/").filter(Boolean);
  const activeProtected = PROTECTED_PATHS.has(activePath);
  const activeRoot = ROOTS.find((root) => activePath === root.path || activePath.startsWith(`${root.path}/`))?.path ?? null;

  const cleanLabel = cleanScope === "all" ? tr("全部") : cleanScope;

  const topbarStatus = useMemo(
    () => (
      <>
        <span className="inline-flex h-[23px] flex-none items-center rounded-md border border-[var(--jh-line)] bg-[var(--jh-elevated)] px-2 font-mono text-[10.5px] text-tx2">
          /sandbox
        </span>
        <span className="hidden h-[23px] flex-none items-center gap-1 rounded-md border border-teal/24 bg-teal/12 px-2 text-[10.5px] font-medium text-teal sm:inline-flex">
          <ShieldCheck size={12} strokeWidth={1.7} />
          <span className="whitespace-nowrap">{tr("沙盒隔离")}</span>
        </span>
      </>
    ),
    [localeKey],
  );

  const topbarActions = useMemo(
    () => (
      <>
        <select
          aria-label={tr("清理范围")}
          value={cleanScope}
          onChange={(event) => {
            userInteractedRef.current = true;
            setCleanScope(event.target.value as CleanScope);
          }}
          className="hidden h-[26px] flex-none rounded-[7px] border border-[var(--jh-line-strong)] bg-[var(--jh-elevated)] px-1.5 text-[10.5px] text-tx2 outline-none hover:border-[var(--jh-brand-line)] sm:block"
        >
          <option value="tmp">tmp</option>
          <option value="artifacts">artifacts</option>
          <option value="workspace">workspace</option>
          <option value="all">{tr("全部")}</option>
        </select>
        <Button
          size="sm"
          aria-label={`${tr("清理")} ${cleanLabel}`}
          title={`${tr("清理")} ${cleanLabel}`}
          onClick={() => void runCleanup()}
        >
          <Eraser size={13} strokeWidth={1.7} />
          <span className="whitespace-nowrap max-sm:hidden">{tr("清理")} {cleanLabel}</span>
        </Button>
        <IconButton label={tr("刷新")} onClick={() => void refresh()} disabled={loading}>
          <RefreshCw size={13} strokeWidth={1.7} className={loading ? "animate-spin" : undefined} />
        </IconButton>
      </>
    ),
    [cleanScope, cleanLabel, loading, refresh, runCleanup, localeKey],
  );

  useTopbarSlot({
    status: topbarStatus,
    actions: topbarActions,
  });

  const rowClass = (active: boolean) =>
    `flex w-full items-center gap-1.5 rounded-md text-left text-[11.5px] transition-colors ${
      active ? "bg-accent/12 text-tx" : "text-tx2 hover:bg-[var(--jh-hover)] hover:text-tx"
    }`;

  return (
    <div className="flex min-h-0 flex-1 flex-col overflow-hidden bg-[var(--jh-canvas)]">
      <div className="flex min-h-0 flex-1 flex-col lg:flex-row">
        <aside className="flex max-h-[42dvh] w-full shrink-0 flex-col border-b border-[var(--jh-line)] bg-[var(--jh-sidebar)] lg:max-h-none lg:w-[300px] lg:border-b-0 lg:border-r">
          <div className="flex flex-col gap-2 p-2.5">
            <div className="relative">
              <Search
                size={13}
                strokeWidth={1.7}
                className="pointer-events-none absolute left-2.5 top-1/2 -translate-y-1/2 text-tx3"
              />
              <Input
                value={filter}
                onChange={(event) => {
                  userInteractedRef.current = true;
                  setFilter(event.target.value);
                }}
                placeholder={tr("过滤目录或文件名…")}
                aria-label={tr("过滤当前目录")}
                className="h-[30px] pl-7 pr-7 text-[11.5px]"
              />
              {filter && (
                <button
                  type="button"
                  aria-label={tr("清空")}
                  onClick={() => {
                    userInteractedRef.current = true;
                    setFilter("");
                  }}
                  className="absolute right-2 top-1/2 grid h-[18px] w-[18px] -translate-y-1/2 place-items-center rounded text-tx3 hover:bg-[var(--jh-hover)] hover:text-tx"
                >
                  <X size={12} strokeWidth={1.8} />
                </button>
              )}
            </div>
            <div className="flex flex-wrap items-center gap-1">
              <button
                type="button"
                onClick={() => void goToDir(ROOT_PATH)}
                className={`inline-flex h-[23px] items-center rounded-md border px-2 text-[10.5px] transition-colors ${
                  activePath === ROOT_PATH
                    ? "border-[var(--jh-brand-line)] bg-[var(--jh-brand-soft)] text-accent"
                    : "border-[var(--jh-line)] bg-[var(--jh-elevated)] text-tx2 hover:border-[var(--jh-line-strong)] hover:text-tx"
                }`}
              >
                {tr("全部")}
              </button>
              {ROOTS.map((root) => (
                <button
                  key={root.path}
                  type="button"
                  onClick={() => void goToDir(root.path)}
                  className={`inline-flex h-[23px] items-center rounded-md border px-2 font-mono text-[10.5px] transition-colors ${
                    activeRoot === root.path
                      ? "border-[var(--jh-brand-line)] bg-[var(--jh-brand-soft)] text-accent"
                      : "border-[var(--jh-line)] bg-[var(--jh-elevated)] text-tx2 hover:border-[var(--jh-line-strong)] hover:text-tx"
                  }`}
                >
                  {root.label}
                </button>
              ))}
            </div>
            <div className="flex items-center gap-1.5 sm:hidden">
              <span className="shrink-0 text-[10.5px] text-tx3">{tr("清理范围")}</span>
              <select
                aria-label={tr("清理范围")}
                value={cleanScope}
                onChange={(event) => {
                  userInteractedRef.current = true;
                  setCleanScope(event.target.value as CleanScope);
                }}
                className="h-8 min-w-0 flex-1 rounded-[7px] border border-[var(--jh-line-strong)] bg-[var(--jh-elevated)] px-2 text-[11px] text-tx2 outline-none focus:border-[var(--jh-brand-line)]"
              >
                <option value="tmp">tmp</option>
                <option value="artifacts">artifacts</option>
                <option value="workspace">workspace</option>
                <option value="all">{tr("全部")}</option>
              </select>
            </div>
          </div>
          <div className="flex flex-none items-center justify-between gap-2 border-y border-[var(--jh-line)] px-3 py-1.5 text-[10px] text-tx3">
            <span className="font-mono">/sandbox</span>
            <span className="whitespace-nowrap font-mono tabular-nums">{tr("{0} 项", rootCount)}</span>
          </div>
          <div role="tree" aria-label={tr("工作空间")} className="min-h-0 flex-1 overflow-auto px-1.5 py-1.5">
            {filter.trim() ? (
              searchMatches.length ? (
                searchMatches.map((entry) => {
                  const isActive = selected?.path === entry.path || (!selected && activePath === entry.path);
                  return (
                    <button
                      key={entry.path}
                      type="button"
                      role="treeitem"
                      aria-selected={isActive}
                      onClick={() => void (entry.is_dir ? enterDir(entry) : openFile(entry))}
                      className={`${rowClass(isActive)} px-2 py-[5px]`}
                      title={entry.path}
                    >
                      {entry.is_dir ? (
                        <Folder size={13} strokeWidth={1.7} className="flex-none text-accent" />
                      ) : (
                        <FileIcon size={13} strokeWidth={1.7} className="flex-none text-tx3" />
                      )}
                      <span className="min-w-0 flex-1">
                        <span className="block truncate">{entry.name}</span>
                        <span className="block truncate font-mono text-[9px] text-tx3">{entry.rel_path}</span>
                      </span>
                      {!entry.is_dir && (
                        <span className="flex-none whitespace-nowrap font-mono text-[9.5px] tabular-nums text-tx3">
                          {fmtBytes(entry.size)}
                        </span>
                      )}
                    </button>
                  );
                })
              ) : (
                <p className="px-2 py-3 text-[10.5px] text-tx3">{tr("没有匹配的文件")}</p>
              )
            ) : visibleRows.length ? (
              visibleRows.map(({ entry, depth }) => {
                const isDir = entry.is_dir;
                const isExpanded = isDir && expanded.has(entry.path);
                const isActive = selected ? selected.path === entry.path : activePath === entry.path;
                const dirLoading = loadingDirs.has(entry.path);
                const childCount = isDir ? tree[entry.path]?.entries.length : undefined;
                return (
                  <button
                    key={entry.path}
                    type="button"
                    role="treeitem"
                    aria-expanded={isDir ? isExpanded : undefined}
                    aria-selected={isActive}
                    onClick={() => void (isDir ? toggleDir(entry) : openFile(entry))}
                    className={`${rowClass(isActive)} py-[5px] pr-2`}
                    style={{ paddingLeft: `${6 + depth * 14}px` }}
                    title={entry.path}
                  >
                    {isDir ? (
                      <ChevronRight
                        size={11}
                        strokeWidth={1.8}
                        className={`flex-none text-tx3 transition-transform duration-150 ${isExpanded ? "rotate-90" : ""} ${
                          dirLoading ? "animate-pulse" : ""
                        }`}
                      />
                    ) : (
                      <span className="w-[11px] flex-none" />
                    )}
                    {isDir ? (
                      isExpanded ? (
                        <FolderOpen size={13} strokeWidth={1.7} className="flex-none text-accent" />
                      ) : (
                        <Folder size={13} strokeWidth={1.7} className="flex-none text-tx3" />
                      )
                    ) : (
                      <FileTypeIcon name={entry.name} size={13} />
                    )}
                    <span className={`min-w-0 flex-1 truncate ${isActive ? "font-medium" : ""}`}>{entry.name}</span>
                    {isDir ? (
                      childCount !== undefined && (
                        <span className="flex-none whitespace-nowrap font-mono text-[9.5px] tabular-nums text-tx3">
                          {childCount}
                        </span>
                      )
                    ) : (
                      <span className="flex-none whitespace-nowrap font-mono text-[9.5px] tabular-nums text-tx3">
                        {fmtBytes(entry.size)}
                      </span>
                    )}
                  </button>
                );
              })
            ) : loading ? (
              <p className="px-2 py-3 text-[10.5px] text-tx3">{tr("正在读取目录…")}</p>
            ) : error ? (
              <div className="flex flex-col items-start gap-1.5 px-2 py-3 text-[10.5px] text-danger">
                <span>{error}</span>
                <button type="button" className="underline hover:text-tx" onClick={() => void fetchDir(ROOT_PATH)}>
                  {tr("重试")}
                </button>
              </div>
            ) : (
              <p className="px-2 py-3 text-[10.5px] text-tx3">
                {tr("任务执行时会在 workspace / artifacts / tmp 下产生文件。")}
              </p>
            )}
          </div>
        </aside>

        <section className="flex min-h-0 min-w-0 flex-1 flex-col">
          <div className="flex flex-wrap items-start justify-between gap-x-3 gap-y-2 px-3 pb-2 pt-2.5">
            <div className="min-w-0 flex-1">
              <div className="flex min-w-0 flex-wrap items-center gap-x-1 gap-y-0.5 text-[11.5px] text-tx3 [overflow-wrap:anywhere]">
                <button
                  type="button"
                  className="rounded px-0.5 font-mono hover:text-tx"
                  onClick={() => void goToDir(ROOT_PATH)}
                >
                  /sandbox
                </button>
                {crumbs.map((crumb, index) => {
                  const target = `/sandbox/${crumbs.slice(0, index + 1).join("/")}`;
                  const isLast = index === crumbs.length - 1;
                  return (
                    <span key={target} className="flex min-w-0 items-center gap-1">
                      <ChevronRight size={11} strokeWidth={1.8} className="flex-none text-tx3" />
                      <button
                        type="button"
                        className={`max-w-[240px] truncate rounded px-0.5 ${
                          isLast ? "font-medium text-tx" : "font-mono hover:text-tx"
                        }`}
                        onClick={() => {
                          if (!isLast) void goToDir(target);
                        }}
                        title={target}
                      >
                        {crumb}
                      </button>
                    </span>
                  );
                })}
              </div>
              <div className="mt-1 flex flex-wrap items-center gap-x-1.5 gap-y-0.5 text-[10.5px] text-tx3">
                {selected ? (
                  <>
                    <span className="truncate">{crumbs.length > 1 ? crumbs.slice(0, -1).join("/") : "sandbox"}</span>
                    <span>·</span>
                    <span className="whitespace-nowrap font-mono tabular-nums">
                      {fmtBytes(file?.size ?? selected.size)}
                    </span>
                    <span>·</span>
                    <span
                      className="whitespace-nowrap font-mono tabular-nums"
                      title={`${fmtDay(selected.mtime)} ${fmtTime(selected.mtime)}`}
                    >
                      {fmtRelative(selected.mtime)}
                    </span>
                  </>
                ) : (
                  <>
                    <span>{tr("目录")}</span>
                    <span>·</span>
                    <span className="whitespace-nowrap font-mono tabular-nums">
                      {activeDir ? tr("{0} 项", activeDir.entries.length) : "…"}
                    </span>
                  </>
                )}
              </div>
            </div>
            <div className="flex flex-none flex-wrap items-center gap-1.5">
              {parentDirOf(activePath) && (
                <Button size="sm" onClick={() => void goToDir(parentDirOf(activePath) as string)}>
                  <ChevronLeft size={13} strokeWidth={1.7} />
                  {tr("上一级")}
                </Button>
              )}
              <Button
                size="sm"
                onClick={() =>
                  void copyText(activePath).then((ok) => toast(ok ? tr("已复制路径") : tr("复制失败"), !ok))
                }
              >
                <Copy size={13} strokeWidth={1.7} />
                {tr("路径")}
              </Button>
              {selected && !selected.is_dir && (
                <Button size="sm" variant="primary" onClick={() => void download(selected)}>
                  <Download size={13} strokeWidth={1.7} />
                  {tr("下载")}
                </Button>
              )}
              {!selected && activePath !== ROOT_PATH && (
                <Button
                  size="sm"
                  disabled={Boolean(archivingPath)}
                  onClick={() => void downloadZip(activePath, crumbs[crumbs.length - 1] || "sandbox")}
                >
                  <Archive size={13} strokeWidth={1.7} />
                  {archivingPath === activePath ? tr("打包中…") : tr("打包下载")}
                </Button>
              )}
              {!activeProtected && (selected || activeDir) && (
                <IconButton
                  label={tr("删除 {0}", selected?.name ?? crumbs[crumbs.length - 1] ?? "")}
                  className="hover:bg-danger/12 hover:text-danger"
                  onClick={() =>
                    void remove(
                      selected ?? {
                        name: crumbs[crumbs.length - 1] || activePath,
                        path: activePath,
                        rel_path: activePath.replace(/^\/sandbox\/?/, ""),
                        is_dir: true,
                        size: 0,
                        mtime: 0,
                      },
                    )
                  }
                >
                  <Trash2 size={13} strokeWidth={1.7} />
                </IconButton>
              )}
            </div>
          </div>

          {error && (
            <p
              role="alert"
              className="mx-3 mb-2 rounded-md border border-danger/25 bg-danger/10 px-2.5 py-2 text-[11px] text-danger"
            >
              {error}
            </p>
          )}

          <div className="jh-surface mx-3 mb-3 flex min-h-0 flex-1 flex-col overflow-hidden rounded-[11px]">
            {selected ? (
              <>
                {file?.truncated && (
                  <div className="flex-none border-b border-[var(--jh-line)] bg-amber/8 px-2.5 py-1.5 text-[10px] text-amber">
                    {tr("文件较大，仅显示前 {0} 内容。", fmtBytes(file.content.length))}
                  </div>
                )}
                {file ? (
                  <FilePreview key={file.path} file={file} />
                ) : (
                  <div className="grid min-h-0 flex-1 place-items-center px-3 py-6 text-[11px] text-tx3">
                    {tr("正在读取文件…")}
                  </div>
                )}
              </>
            ) : activeDir ? (
              activeDir.entries.length ? (
                <div className="min-h-0 flex-1 overflow-auto">
                  <table className="w-full min-w-[520px] table-fixed border-collapse text-left">
                    <thead className="sticky top-0 z-[1]">
                      <tr>
                        <th className="h-9 whitespace-nowrap border-b border-[var(--jh-line)] bg-[var(--jh-sidebar)] px-3 text-[10px] font-semibold tracking-wide text-tx3">
                          {tr("名称")}
                        </th>
                        <th className="h-9 w-[116px] whitespace-nowrap border-b border-[var(--jh-line)] bg-[var(--jh-sidebar)] px-3 text-[10px] font-semibold tracking-wide text-tx3">
                          {tr("大小")}
                        </th>
                        <th className="h-9 w-[118px] whitespace-nowrap border-b border-[var(--jh-line)] bg-[var(--jh-sidebar)] px-3 text-[10px] font-semibold tracking-wide text-tx3">
                          {tr("修改时间")}
                        </th>
                        <th className="h-9 w-[120px] whitespace-nowrap border-b border-[var(--jh-line)] bg-[var(--jh-sidebar)] px-3 text-right text-[10px] font-semibold tracking-wide text-tx3">
                          {tr("操作")}
                        </th>
                      </tr>
                    </thead>
                    <tbody>
                      {activeDir.entries.map((entry) => (
                        <tr
                          key={entry.path}
                          className="cursor-pointer border-b border-line last:border-0 hover:bg-accent/6"
                          onClick={() => void (entry.is_dir ? enterDir(entry) : openFile(entry))}
                        >
                          <td className="px-3 py-2">
                            <span className="flex items-center gap-1.5">
                              {entry.is_dir ? (
                                <Folder size={14} strokeWidth={1.7} className="flex-none text-accent" />
                              ) : (
                                <FileTypeIcon name={entry.name} size={14} />
                              )}
                              <span className="truncate text-[11.5px] text-tx" title={entry.name}>
                                {entry.name}
                              </span>
                            </span>
                          </td>
                          <td className="whitespace-nowrap px-3 py-2 font-mono text-[10px] tabular-nums text-tx3">
                            {isEntrySizeTruncated(entry) ? (
                              <Tooltip
                                content={bilingual(
                                  DIR_SIZE_TRUNCATED_MSG,
                                  "Directory size is incomplete: some contents were skipped due to nesting depth or read errors; actual size may be larger.",
                                )}
                                side="top"
                              >
                                <span
                                  data-dir-size-truncated={entry.path}
                                  className="inline-flex items-center gap-1 text-amber"
                                >
                                  <AlertTriangle size={11} strokeWidth={1.9} className="shrink-0" />
                                  <span>{formatEntrySize(entry)}</span>
                                </span>
                              </Tooltip>
                            ) : (
                              formatEntrySize(entry)
                            )}
                          </td>
                          <td className="whitespace-nowrap px-3 py-2 font-mono text-[10px] tabular-nums text-tx3">
                            {fmtDay(entry.mtime)} {fmtTime(entry.mtime)}
                          </td>
                          <td className="px-3 py-2">
                            <div className="flex justify-end gap-0.5" onClick={(event) => event.stopPropagation()}>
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
                              <IconButton
                                label={tr("复制工作区路径 {0}", entry.name)}
                                onClick={() =>
                                  void copyText(entry.path).then((ok) =>
                                    toast(ok ? tr("已复制路径") : tr("复制失败"), !ok),
                                  )
                                }
                              >
                                <Copy size={13} strokeWidth={1.7} />
                              </IconButton>
                              {PROTECTED_PATHS.has(entry.path) && (entry.name === "tmp" || entry.name === "artifacts" || entry.name === "workspace") ? (
                                <IconButton
                                  label={bilingual(`清空 ${entry.name}`, `Clear ${entry.name}`)}
                                  className="hover:bg-danger/12 hover:text-danger"
                                  onClick={() => void runCleanup(entry.name as CleanScope)}
                                >
                                  <Eraser size={13} strokeWidth={1.7} />
                                </IconButton>
                              ) : !PROTECTED_PATHS.has(entry.path) ? (
                                <IconButton
                                  label={tr("删除 {0}", entry.name)}
                                  className="hover:bg-danger/12 hover:text-danger"
                                  onClick={() => void remove(entry)}
                                >
                                  <Trash2 size={13} strokeWidth={1.7} />
                                </IconButton>
                              ) : null}
                            </div>
                          </td>
                        </tr>
                      ))}
                    </tbody>
                  </table>
                </div>
              ) : (
                <div className="grid min-h-0 flex-1 place-items-center">
                  <EmptyState
                    icon={Folder}
                    title={tr("目录为空")}
                    desc={tr("任务执行时会在 workspace / artifacts / tmp 下产生文件。")}
                  />
                </div>
              )
            ) : loading || loadingDirs.has(activePath) ? (
              <div className="grid min-h-0 flex-1 place-items-center text-[11px] text-tx3">
                {tr("正在读取目录…")}
              </div>
            ) : error ? (
              <div className="grid min-h-0 flex-1 place-items-center">
                <EmptyState icon={Folder} title={tr("目录读取失败")} desc={error}>
                  <Button
                    size="sm"
                    onClick={() => {
                      if (activePath !== ROOT_PATH && !treeRef.current[ROOT_PATH]) {
                        void fetchDir(ROOT_PATH);
                      }
                      void fetchDir(activePath);
                    }}
                  >
                    <RefreshCw size={12} strokeWidth={1.7} />
                    {tr("重试")}
                  </Button>
                </EmptyState>
              </div>
            ) : (
              <div className="grid min-h-0 flex-1 place-items-center">
                <EmptyState
                  icon={Search}
                  title={tr("目录为空")}
                  desc={tr("任务执行时会在 workspace / artifacts / tmp 下产生文件。")}
                />
              </div>
            )}
          </div>
        </section>
      </div>
      {confirmNode}
    </div>
  );
}
