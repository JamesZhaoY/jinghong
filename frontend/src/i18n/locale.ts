import { useSyncExternalStore } from "react";

export type Locale = "zh-CN" | "en";

const storageKey = "jh.locale";
const subscribers = new Set<() => void>();

function readPreference(): Locale {
  try {
    if (typeof window === "undefined" || typeof window.localStorage === "undefined") return "zh-CN";
    return window.localStorage.getItem(storageKey) === "en" ? "en" : "zh-CN";
  } catch {
    return "zh-CN";
  }
}

let locale: Locale = readPreference();
let revision = 0;
let onEnglishNeeded: (() => void) | null = null;
if (typeof document !== "undefined") {
  document.documentElement.lang = locale;
}

export function registerEnglishLoader(loader: () => void) {
  onEnglishNeeded = loader;
  if (locale === "en") loader();
}

function emitChange() {
  revision += 1;
  subscribers.forEach((notify) => notify());
}

export function notifyLocaleBundleLoaded() {
  if (locale === "en") emitChange();
}

function applyLocale(next: Locale) {
  if (locale === next) return;
  locale = next;
  if (typeof document !== "undefined") {
    document.documentElement.lang = next;
  }
  if (next === "en" && onEnglishNeeded) {
    onEnglishNeeded();
  }
  emitChange();
}

function onStorage(event: StorageEvent) {
  if (event.key === storageKey || event.key === null) applyLocale(readPreference());
}

function subscribe(notify: () => void) {
  if (!subscribers.size && typeof window !== "undefined") window.addEventListener("storage", onStorage);
  subscribers.add(notify);
  return () => {
    subscribers.delete(notify);
    if (!subscribers.size && typeof window !== "undefined") window.removeEventListener("storage", onStorage);
  };
}

export function toggleLocale() {
  const next = locale === "en" ? "zh-CN" : "en";
  applyLocale(next);
  try {
    if (typeof window !== "undefined" && typeof window.localStorage !== "undefined") {
      window.localStorage.setItem(storageKey, next);
    }
  } catch {
    return;
  }
}

export const getLocale = () => locale;
const getSnapshot = () => `${locale}:${revision}`;
export const useLocaleKey = (): string => useSyncExternalStore(subscribe, getSnapshot, getSnapshot);
export const useLocale = (): Locale => {
  useSyncExternalStore(subscribe, getSnapshot, getSnapshot);
  return locale;
};
export const bilingual = (chinese: string, english: string) => (locale === "en" ? english : chinese);
