import { api, apiBlob, del, get, post } from "@/lib/api";

export interface FsEntry {
  name: string;
  path: string;
  rel_path: string;
  is_dir: boolean;
  size: number;
  mtime: number;
  size_complete?: boolean;
  size_truncated?: boolean;
}

export interface FsListing {
  path: string;
  rel_path: string;
  parent_rel_path: string | null;
  is_dir: boolean;
  entries: FsEntry[];
}

export interface FsContent {
  kind: "text" | "image" | "binary";
  path: string;
  rel_path: string;
  name: string;
  ext: string;
  size: number;
  truncated: boolean;
  content: string;
  data_url?: string;
  mime_type?: string;
}

export interface ArchiveDownloadResult {
  blob: Blob;
  truncated: boolean;
  includedCount: number;
  skippedCount: number;
}

export const listDir = (path: string) =>
  get<FsListing>(`/api/sandbox/fs/list?path=${encodeURIComponent(path)}`);

export const readFile = (path: string) =>
  get<FsContent>(`/api/sandbox/fs/read?path=${encodeURIComponent(path)}`);

export const downloadFile = (path: string) =>
  api<Blob>(`/api/sandbox/fs/download?path=${encodeURIComponent(path)}`, { raw: true });

export const downloadArchive = async (path: string): Promise<ArchiveDownloadResult> => {
  const { blob, headers } = await apiBlob(`/api/sandbox/fs/archive?path=${encodeURIComponent(path)}`);
  const skippedCount = Number.parseInt(headers.get("X-Archive-Skipped-Count") || "0", 10) || 0;
  const includedCount = Number.parseInt(headers.get("X-Archive-Included-Count") || "0", 10) || 0;
  const truncated = headers.get("X-Archive-Truncated") === "1" || skippedCount > 0;
  return { blob, truncated, includedCount, skippedCount };
};

export type WorkspaceCleanScope = "tmp" | "artifacts" | "workspace" | "both" | "all";

export const cleanup = (scope: WorkspaceCleanScope) =>
  post<{ scope: string; removed: number }>("/api/sandbox/fs/cleanup", { scope, confirm: true });

export const removePath = (path: string) =>
  del<{ deleted: boolean; path: string; was_dir: boolean }>(
    `/api/sandbox/fs/delete?path=${encodeURIComponent(path)}`
  );
