import { create } from "zustand";

export interface ToastAction {
  label: string;
  onClick: () => void;
}

export interface ToastOptions {
  error?: boolean;
  durationMs?: number;
  action?: ToastAction;
}

interface ToastState {
  message: string;
  error: boolean;
  action: ToastAction | null;
  seq: number;
  show: (message: string, errorOrOpts?: boolean | ToastOptions) => void;
  clear: () => void;
}

let timer: ReturnType<typeof setTimeout> | undefined;

export const useToast = create<ToastState>((set) => ({
  message: "",
  error: false,
  action: null,
  seq: 0,
  show: (message, errorOrOpts = false) => {
    const opts: ToastOptions =
      typeof errorOrOpts === "boolean" ? { error: errorOrOpts } : (errorOrOpts ?? {});
    const error = Boolean(opts.error);
    const action = opts.action ?? null;
    const durationMs = opts.durationMs ?? (action ? 5200 : 2600);
    set((s) => ({ message, error, action, seq: s.seq + 1 }));
    if (timer !== undefined) clearTimeout(timer);
    timer = setTimeout(() => set((s) => ({ ...s, message: "", action: null })), durationMs);
  },
  clear: () => {
    if (timer !== undefined) {
      clearTimeout(timer);
      timer = undefined;
    }
    set((s) => ({ ...s, message: "", action: null }));
  },
}));

export const toast = (message: string, errorOrOpts: boolean | ToastOptions = false) =>
  useToast.getState().show(message, errorOrOpts);
