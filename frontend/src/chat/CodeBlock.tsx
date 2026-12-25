import { memo, useEffect, useRef, useState } from "react";
import { Check, Copy } from "lucide-react";
import { tr } from "@/i18n";
import { copyText } from "@/lib/format";
import { toast } from "@/stores/toast";
import { useUi } from "@/stores/ui";

interface HighlighterLike {
  renderAsync: (code: string, opts: { lang: string; theme: string }) => Promise<string>;
}

const MAX_CACHE = 200;
const cache = new Map<string, { code: string; html: string }>();

let loader: Promise<HighlighterLike> | null = null;

function normLang(lang: string): string {
  const l = lang.toLowerCase();
  if (l === "ts") return "typescript";
  if (l === "js") return "javascript";
  if (l === "py") return "python";
  if (l === "sh" || l === "shell") return "bash";
  if (l === "md") return "markdown";
  if (l === "yml") return "yaml";
  return l || "text";
}

type GrammarModule = { default: unknown };

const GRAMMARS: Record<string, () => Promise<GrammarModule>> = {
  javascript: () => import("shiki/langs/javascript.mjs"),
  typescript: () => import("shiki/langs/typescript.mjs"),
  json: () => import("shiki/langs/json.mjs"),
  python: () => import("shiki/langs/python.mjs"),
  bash: () => import("shiki/langs/bash.mjs"),
  yaml: () => import("shiki/langs/yaml.mjs"),
  markdown: () => import("shiki/langs/markdown.mjs"),
  html: () => import("shiki/langs/html.mjs"),
};

function fnv1aHash(str: string): string {
  let h = 0x811c9dc5;
  for (let i = 0; i < str.length; i += 1) {
    h ^= str.charCodeAt(i);
    h = Math.imul(h, 0x01000193);
  }
  return (h >>> 0).toString(36);
}

function witness(lang: string): string {
  return GRAMMARS[lang] ? lang : "text";
}

function cacheKeyOf(code: string, lang: string, theme: string): string {
  return `${theme}|${witness(normLang(lang))}|${code.length}|${fnv1aHash(code)}`;
}

function getCachedHtml(code: string, lang: string, theme: string): string {
  const key = cacheKeyOf(code, lang, theme);
  const hit = cache.get(key);
  if (hit && hit.code === code) {
    // Refresh LRU order
    cache.delete(key);
    cache.set(key, hit);
    return hit.html;
  }
  return "";
}

function putCachedHtml(key: string, code: string, html: string) {
  if (cache.has(key)) {
    cache.delete(key);
  } else if (cache.size >= MAX_CACHE) {
    const oldest = cache.keys().next().value;
    if (oldest !== undefined) cache.delete(oldest);
  }
  cache.set(key, { code, html });
}

async function loadHighlighter(): Promise<HighlighterLike> {
  if (!loader) {
    loader = (async () => {
      const [{ createHighlighterCore }, { createJavaScriptRegexEngine }] = await Promise.all([
        import("shiki/core"),
        import("shiki/engine/javascript"),
      ]);

      const engine = createJavaScriptRegexEngine();
      const hl = await createHighlighterCore({
        themes: [import("shiki/themes/github-dark.mjs"), import("shiki/themes/github-light.mjs")],
        langs: [],
        engine,
      });

      const loaded = new Set<string>();
      const loading = new Map<string, Promise<void>>();

      const warm = async (lang: string) => {
        if (loaded.has(lang)) return;
        const factory = GRAMMARS[lang];
        if (!factory) return;
        const inflight = loading.get(lang);
        if (inflight) return inflight;
        const job = factory()
          .then(async (mod) => {
            await hl.loadLanguage(mod.default as never);
            loaded.add(lang);
          })
          .finally(() => {
            loading.delete(lang);
          });
        loading.set(lang, job);
        return job;
      };

      return {
        renderAsync: async (code: string, opts: { lang: string; theme: string }): Promise<string> => {
          const lang = witness(normLang(opts.lang));
          const theme = opts.theme;
          const key = `${theme}|${lang}|${code.length}|${fnv1aHash(code)}`;
          const hit = cache.get(key);
          if (hit && hit.code === code) {
            cache.delete(key);
            cache.set(key, hit);
            return hit.html;
          }
          if (!loaded.has(lang)) {
            await warm(lang);
          }
          const html = hl.codeToHtml(code, { lang, theme });
          putCachedHtml(key, code, html);
          return html;
        },
      };
    })().catch((err) => {
      loader = null;
      throw err;
    });
  }
  return loader;
}

const CodeBlock = memo(function CodeBlock({
  code,
  lang,
  streaming = false,
}: {
  code: string;
  lang: string;
  streaming?: boolean;
}) {
  const uiTheme = useUi((s) => s.theme);
  const theme = uiTheme === "light" ? "github-light" : "github-dark";
  const syncHit = getCachedHtml(code, lang, theme);
  const [rendered, setRendered] = useState<{ key: string; html: string }>(() =>
    syncHit ? { key: cacheKeyOf(code, lang, theme), html: syncHit } : { key: "", html: "" }
  );
  const [failed, setFailed] = useState(false);
  const [copied, setCopied] = useState(false);
  const timerRef = useRef<number | undefined>(undefined);
  const currentKey = cacheKeyOf(code, lang, theme);

  useEffect(() => {
    return () => {
      if (timerRef.current !== undefined) window.clearTimeout(timerRef.current);
    };
  }, []);

  useEffect(() => {
    if (syncHit) {
      setFailed(false);
      setRendered((prev) => (prev.key === currentKey && prev.html === syncHit ? prev : { key: currentKey, html: syncHit }));
      return;
    }
    let alive = true;
    setFailed(false);
    const run = () => {
      loadHighlighter()
        .then((hl) => hl.renderAsync(code, { lang, theme }))
        .then((out) => {
          if (alive && out) setRendered({ key: currentKey, html: out });
        })
        .catch(() => {
          if (alive) setFailed(true);
        });
    };
    // Defer Shiki tokenization while tokens are actively streaming into this code block.
    if (streaming) {
      const debounceId = window.setTimeout(run, 220);
      return () => {
        alive = false;
        window.clearTimeout(debounceId);
      };
    }
    run();
    return () => {
      alive = false;
    };
  }, [code, lang, theme, streaming, syncHit, currentKey]);

  async function onCopy() {
    const ok = await copyText(code);
    if (!ok) {
      toast(tr("复制失败"), true);
      return;
    }
    setCopied(true);
    if (timerRef.current !== undefined) window.clearTimeout(timerRef.current);
    timerRef.current = window.setTimeout(() => setCopied(false), 1800);
  }

  const displayLang = (lang || "").trim().toLowerCase() || "text";
  const activeHtml = syncHit || (rendered.key === currentKey ? rendered.html : "");

  return (
    <div className="my-2 overflow-hidden rounded-md border border-line bg-bg">
      <div className="flex items-center justify-between gap-2 border-b border-line/80 bg-panel2/70 px-2.5 py-1 text-[10px] text-tx3">
        <span className="font-mono">{displayLang}</span>
        <button
          type="button"
          data-copy-code
          aria-label={copied ? tr("已复制") : tr("复制代码")}
          title={copied ? tr("已复制") : tr("复制代码")}
          onClick={() => void onCopy()}
          className={`inline-flex h-5 items-center gap-1 rounded px-1.5 text-[10px] transition-colors ${
            copied ? "text-teal" : "text-tx3 hover:bg-accent/10 hover:text-tx"
          }`}
        >
          {copied ? <Check size={11} strokeWidth={2} /> : <Copy size={11} strokeWidth={1.7} />}
          <span>{copied ? tr("已复制") : tr("复制")}</span>
        </button>
      </div>
      {failed || !activeHtml ? (
        <pre className="overflow-auto px-2.5 py-2 font-mono text-[10.5px] leading-relaxed">
          {code}
        </pre>
      ) : (
        <div
          className="overflow-auto text-[10.5px] [&_pre]:px-2.5 [&_pre]:py-2 [&_pre]:font-mono [&_pre]:leading-relaxed"
          dangerouslySetInnerHTML={{ __html: activeHtml }}
        />
      )}
    </div>
  );
});

export default CodeBlock;
