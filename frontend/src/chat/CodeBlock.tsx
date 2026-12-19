import { useEffect, useRef, useState } from "react";
import { useUi } from "@/stores/ui";

interface HighlighterLike {
  codeToHtml: (code: string, opts: { lang: string; theme: string }) => string;
}

const MAX_CACHE = 200;
const cache = new Map<string, string>();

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
  json: () => import("shiki/langs/json.mjs"),
  python: () => import("shiki/langs/python.mjs"),
  bash: () => import("shiki/langs/bash.mjs"),
  yaml: () => import("shiki/langs/yaml.mjs"),
  markdown: () => import("shiki/langs/markdown.mjs"),
  html: () => import("shiki/langs/html.mjs"),
};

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
        codeToHtml: (code, opts) => {
          const lang = witness(normLang(opts.lang));
          const theme = opts.theme;
          const key = `${theme}|${lang}|${code.length}|${code.slice(0, 48)}`;
          const hit = cache.get(key);
          if (hit) return hit;
          if (!loaded.has(lang)) {
            void warm(lang).catch(() => {});
            return "";
          }
          const html = hl.codeToHtml(code, { lang, theme });
          if (cache.size > MAX_CACHE) cache.clear();
          cache.set(key, html);
          return html;
        },
      };
    })();
  }
  return loader;
}

function witness(lang: string): string {
  return GRAMMARS[lang] ? lang : "text";
}

export default function CodeBlock({ code, lang }: { code: string; lang: string }) {
  const uiTheme = useUi((s) => s.theme);
  const [html, setHtml] = useState("");
  const [failed, setFailed] = useState(false);
  const timer = useRef<number | undefined>(undefined);

  useEffect(() => {
    let alive = true;
    const theme = uiTheme === "light" ? "github-light" : "github-dark";
    const render = () => {
      loadHighlighter()
        .then((hl) => {
          if (!alive) return;
          const out = hl.codeToHtml(code, { lang, theme });
          if (!out) {
            timer.current = window.setTimeout(render, 120);
            return;
          }
          setHtml(out);
        })
        .catch(() => {
          if (alive) setFailed(true);
        });
    };
    render();
    return () => {
      alive = false;
      if (timer.current) window.clearTimeout(timer.current);
    };
  }, [code, lang, uiTheme]);

  if (failed || !html) {
    return (
      <pre className="my-2 overflow-auto rounded-md border border-line bg-bg px-2.5 py-2 font-mono text-[10.5px] leading-relaxed">
        {code}
      </pre>
    );
  }

  return (
    <div
      className="my-2 overflow-auto rounded-md border border-line text-[10.5px] [&_pre]:px-2.5 [&_pre]:py-2 [&_pre]:font-mono [&_pre]:leading-relaxed"
      dangerouslySetInnerHTML={{ __html: html }}
    />
  );
}
