import { create } from "zustand";
import { del, uploadBinary } from "@/lib/api";
import { onRunRemoved } from "@/stores/runs";
import { toast } from "@/stores/toast";
import { tr } from "@/i18n";
import type { ChatAttachment } from "@/lib/types";

export interface PendingChatUpload {
  localId: string;
  name: string;
  size: number;
  kind: "image" | "file";
  status: "uploading" | "ready" | "error";
  previewUrl?: string;
  attachment?: ChatAttachment;
  error?: string;
}

const MAX_UPLOADS = 6;
const MAX_UPLOAD_BYTES = 10 * 1024 * 1024;
const MAX_IMAGE_BYTES = 8 * 1024 * 1024;

function isPreviewableRasterFile(file: File): boolean {
  const t = (file.type || "").toLowerCase();
  if (t === "image/png" || t === "image/jpeg" || t === "image/gif" || t === "image/webp") return true;
  return /\.(?:png|jpe?g|gif|webp)$/i.test(file.name || "");
}

export function normalizeServerAttachment(raw: Record<string, unknown>): ChatAttachment {
  const id = String(raw.id ?? "");
  const kind = raw.kind === "image" ? "image" : "file";
  return {
    id,
    kind,
    name: String(raw.name ?? "file"),
    mimeType: String(raw.mime_type ?? raw.mimeType ?? "application/octet-stream"),
    size: Number(raw.size ?? 0) || 0,
    sandboxPath: raw.sandbox_path ? String(raw.sandbox_path) : undefined,
    url: String(raw.url ?? (id ? `/api/agent/uploads/${encodeURIComponent(id)}` : "")),
    ...(kind === "image" && raw.width ? { width: Number(raw.width) || 0 } : {}),
    ...(kind === "image" && raw.height ? { height: Number(raw.height) || 0 } : {}),
    ...(raw.is_text !== undefined ? { isText: Boolean(raw.is_text) } : {}),
    ...(raw.unavailable !== undefined ? { unavailable: Boolean(raw.unavailable) } : {}),
  };
}

function revokePreview(item?: PendingChatUpload) {
  if (item?.previewUrl && item.previewUrl.startsWith("blob:")) {
    try {
      URL.revokeObjectURL(item.previewUrl);
    } catch {
      /* ignore */
    }
  }
}

interface ChatUploadsState {
  byComposer: Record<string, PendingChatUpload[]>;
  uploadFiles: (composer: string, files: File[]) => Promise<void>;
  restoreReady: (composer: string, items: ChatAttachment[]) => void;
  remove: (composer: string, localId: string) => void;
  clear: (composer: string) => void;
}

export const useChatUploads = create<ChatUploadsState>((set, get) => ({
  byComposer: {},
  uploadFiles: async (composer, files) => {
    if (!files.length) return;
    const current = get().byComposer[composer] ?? [];
    const remainingSlots = Math.max(0, MAX_UPLOADS - current.length);
    if (remainingSlots <= 0) {
      toast(tr("单条消息最多上传 {0} 个附件", MAX_UPLOADS), true);
      return;
    }
    const accepted = files.slice(0, remainingSlots);
    if (files.length > remainingSlots) {
      toast(tr("单条消息最多上传 {0} 个附件", MAX_UPLOADS), true);
    }

    const tasks: Array<{ file: File; localId: string }> = [];
    const staged: PendingChatUpload[] = [];
    for (const file of accepted) {
      const isImg = isPreviewableRasterFile(file);
      if (file.size <= 0) {
        toast(tr("{0} 为空文件，已跳过", file.name || tr("文件")), true);
        continue;
      }
      if (isImg && file.size > MAX_IMAGE_BYTES) {
        toast(tr("{0} 超过图片 8MB 上限", file.name), true);
        continue;
      }
      if (file.size > MAX_UPLOAD_BYTES) {
        toast(tr("{0} 超过 10MB 单文件上限", file.name), true);
        continue;
      }
      const localId = `loc_${Date.now().toString(36)}_${Math.random().toString(36).slice(2, 8)}`;
      const previewUrl = isImg ? URL.createObjectURL(file) : undefined;
      staged.push({
        localId,
        name: file.name || (isImg ? "image.png" : "file"),
        size: file.size,
        kind: isImg ? "image" : "file",
        status: "uploading",
        previewUrl,
      });
      tasks.push({ file, localId });
    }
    if (!staged.length) return;

    set((state) => ({
      byComposer: {
        ...state.byComposer,
        [composer]: [...(state.byComposer[composer] ?? []), ...staged],
      },
    }));

    await Promise.all(
      tasks.map(async ({ file, localId }) => {
        try {
          const res = await uploadBinary<{ attachment?: Record<string, unknown> }>(
            "/api/agent/uploads",
            file,
            file.name || "upload.bin"
          );
          if (!res?.attachment?.id) throw new Error(tr("上传返回格式无效"));
          const att = normalizeServerAttachment(res.attachment);
          set((state) => {
            const list = state.byComposer[composer];
            if (!list || !list.some((item) => item.localId === localId)) {
              // User already removed this chip before upload finished; clean up server draft.
              void del(`/api/agent/uploads/${encodeURIComponent(att.id)}`).catch(() => {});
              return state;
            }
            return {
              byComposer: {
                ...state.byComposer,
                [composer]: list.map((item) =>
                  item.localId === localId
                    ? {
                        ...item,
                        name: att.name,
                        size: att.size,
                        kind: att.kind,
                        status: "ready",
                        attachment: att,
                      }
                    : item
                ),
              },
            };
          });
        } catch (err) {
          const msg = err instanceof Error ? err.message : tr("上传失败");
          toast(`${file.name || tr("附件")}: ${msg}`, true);
          set((state) => {
            const list = state.byComposer[composer];
            if (!list) return state;
            return {
              byComposer: {
                ...state.byComposer,
                [composer]: list.map((item) =>
                  item.localId === localId ? { ...item, status: "error", error: msg } : item
                ),
              },
            };
          });
        }
      })
    );
  },
  restoreReady: (composer, items) => {
    if (!items.length) return;
    set((state) => {
      const current = state.byComposer[composer] ?? [];
      const existingIds = new Set(current.map((u) => u.attachment?.id).filter(Boolean));
      const toAdd: PendingChatUpload[] = [];
      for (const att of items) {
        if (!att?.id || existingIds.has(att.id)) continue;
        if (current.length + toAdd.length >= MAX_UPLOADS) break;
        existingIds.add(att.id);
        toAdd.push({
          localId: `restored_${att.id}`,
          name: att.name || "file",
          size: att.size || 0,
          kind: att.kind === "image" ? "image" : "file",
          status: "ready",
          attachment: att,
        });
      }
      if (!toAdd.length) return state;
      return {
        byComposer: {
          ...state.byComposer,
          [composer]: [...current, ...toAdd],
        },
      };
    });
  },
  remove: (composer, localId) => {
    const list = get().byComposer[composer] ?? [];
    const target = list.find((item) => item.localId === localId);
    if (target) {
      revokePreview(target);
      if (target.attachment?.id) {
        void del(`/api/agent/uploads/${encodeURIComponent(target.attachment.id)}`).catch(() => {});
      }
    }
    set((state) => ({
      byComposer: {
        ...state.byComposer,
        [composer]: (state.byComposer[composer] ?? []).filter((item) => item.localId !== localId),
      },
    }));
  },
  clear: (composer) => {
    const list = get().byComposer[composer] ?? [];
    list.forEach(revokePreview);
    set((state) => {
      if (!state.byComposer[composer]) return state;
      const next = { ...state.byComposer };
      delete next[composer];
      return { byComposer: next };
    });
  },
}));

onRunRemoved((runId) => {
  if (!runId) return;
  const state = useChatUploads.getState();
  const matching = Object.keys(state.byComposer).filter((k) => k === runId || k.startsWith(`${runId}:`));
  if (!matching.length) return;
  for (const key of matching) {
    (state.byComposer[key] ?? []).forEach(revokePreview);
  }
  useChatUploads.setState((s) => {
    const next = { ...s.byComposer };
    let changed = false;
    for (const key of matching) {
      if (key in next) {
        delete next[key];
        changed = true;
      }
    }
    return changed ? { byComposer: next } : s;
  });
});
