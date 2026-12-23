import { bilingual } from "@/i18n/locale";
export interface ApiOptions {
  method?: "GET" | "POST" | "PUT" | "PATCH" | "DELETE";
  body?: unknown;
  signal?: AbortSignal;
  headers?: Record<string, string>;
  raw?: boolean;
}

export class ApiError extends Error {
  status: number;
  detail: string;
  constructor(status: number, detail: string) {
    super(detail);
    this.status = status;
    this.detail = detail;
  }
}

function demoFetch(): ((p: string, o?: unknown) => Promise<Response>) | null {
  const fn = (window as any).__demoFetch;
  return typeof fn === "function" ? fn : null;
}

export async function api<T = unknown>(path: string, options: ApiOptions = {}): Promise<T> {
  const opts: RequestInit = {
    method: options.method ?? "GET",
    credentials: "same-origin",
    headers: {
      "Content-Type": "application/json",
      "X-Requested-With": "jinghong",
      ...(options.headers ?? {}),
    },
  };
  if (options.signal) opts.signal = options.signal;
  if (options.body !== undefined) opts.body = JSON.stringify(options.body);

  const demo = demoFetch();
  const resp = demo ? await demo(path, opts) : await fetch(path, opts);

  if (resp.status === 401) {
    const next = location.pathname + location.search;
    location.replace("/login" + (next && next !== "/" ? "?next=" + encodeURIComponent(next) : ""));
    throw new ApiError(401, bilingual("会话已过期，正在跳转登录…", "Session expired. Redirecting to sign-in…"));
  }
  if (options.raw) {
    if (!resp.ok) throw new ApiError(resp.status, `HTTP ${resp.status}`);
    return (await resp.blob()) as unknown as T;
  }
  const data = await resp.json().catch(() => ({}));
  if (!resp.ok) {
    const detail = (data as any)?.detail || (data as any)?.error || `HTTP ${resp.status}`;
    throw new ApiError(resp.status, typeof detail === "string" ? detail : JSON.stringify(detail));
  }
  return data as T;
}

export interface BlobResponse {
  blob: Blob;
  headers: Headers;
}

export async function apiBlob(path: string, options: ApiOptions = {}): Promise<BlobResponse> {
  const opts: RequestInit = {
    method: options.method ?? "GET",
    credentials: "same-origin",
    headers: {
      "X-Requested-With": "jinghong",
      ...(options.headers ?? {}),
    },
  };
  if (options.signal) opts.signal = options.signal;
  const demo = demoFetch();
  const resp = demo ? await demo(path, opts) : await fetch(path, opts);
  if (resp.status === 401) {
    const next = location.pathname + location.search;
    location.replace("/login" + (next && next !== "/" ? "?next=" + encodeURIComponent(next) : ""));
    throw new ApiError(401, bilingual("会话已过期，正在跳转登录…", "Session expired. Redirecting to sign-in…"));
  }
  if (!resp.ok) throw new ApiError(resp.status, `HTTP ${resp.status}`);
  return { blob: await resp.blob(), headers: resp.headers };
}

export const get = <T,>(p: string, signal?: AbortSignal) => api<T>(p, { signal });
export const post = <T,>(p: string, body?: unknown) => api<T>(p, { method: "POST", body });
export const patch = <T,>(p: string, body?: unknown) => api<T>(p, { method: "PATCH", body });
export const put = <T,>(p: string, body?: unknown) => api<T>(p, { method: "PUT", body });
export const del = <T,>(p: string) => api<T>(p, { method: "DELETE" });

export async function uploadBinary<T = unknown>(path: string, file: Blob, filename: string): Promise<T> {
  const opts: RequestInit = {
    method: "POST",
    credentials: "same-origin",
    headers: {
      "Content-Type": file.type || "application/octet-stream",
      "X-Upload-Filename": encodeURIComponent(filename || "upload.bin"),
      "X-Requested-With": "jinghong",
    },
    body: file,
  };
  const demo = demoFetch();
  const resp = demo ? await demo(path, opts) : await fetch(path, opts);
  if (resp.status === 401) {
    const next = location.pathname + location.search;
    location.replace("/login" + (next && next !== "/" ? "?next=" + encodeURIComponent(next) : ""));
    throw new ApiError(401, bilingual("会话已过期，正在跳转登录…", "Session expired. Redirecting to sign-in…"));
  }
  const data = await resp.json().catch(() => ({}));
  if (!resp.ok) {
    const detail = (data as any)?.detail || (data as any)?.error || `HTTP ${resp.status}`;
    throw new ApiError(resp.status, typeof detail === "string" ? detail : JSON.stringify(detail));
  }
  return data as T;
}

export function listOf<T>(data: unknown, keys: string[]): T[] {
  if (Array.isArray(data)) return data as T[];
  if (data && typeof data === "object") {
    for (const k of keys) {
      const v = (data as any)[k];
      if (Array.isArray(v)) return v as T[];
    }
  }
  return [];
}
