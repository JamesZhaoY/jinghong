import type { english as EnglishDict } from "./en";
import { getLocale, notifyLocaleBundleLoaded, registerEnglishLoader } from "./locale";

type Message = keyof typeof EnglishDict;
type Values<Key extends string> = Key extends `${string}{${number}}${infer Rest}`
  ? [unknown, ...Values<Rest>]
  : [];

let englishBundle: Record<string, string | readonly [string, string]> | null = null;
let bundlePromise: Promise<void> | null = null;

export function ensureEnglishLoaded(): Promise<void> {
  if (englishBundle) return Promise.resolve();
  if (!bundlePromise) {
    bundlePromise = import("./en")
      .then((mod) => {
        englishBundle = mod.english as Record<string, string | readonly [string, string]>;
        notifyLocaleBundleLoaded();
      })
      .catch(() => {
        bundlePromise = null;
      });
  }
  return bundlePromise;
}

registerEnglishLoader(() => {
  void ensureEnglishLoaded();
});

export function tr<Key extends Message>(key: Key, ...values: Values<Key>): string {
  let text: string = key;
  if (getLocale() === "en") {
    if (!englishBundle) {
      void ensureEnglishLoaded();
    } else {
      const translation = englishBundle[key];
      if (typeof translation === "string") {
        text = translation;
      } else if (Array.isArray(translation)) {
        text = translation[Number(values[0]) === 1 ? 0 : 1];
      }
    }
  }
  if (!values.length) return text;
  return text.replace(/\{(\d+)\}/g, (_, index: string) => String(values[Number(index)]));
}
