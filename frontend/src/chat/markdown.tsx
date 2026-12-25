import { lazy, Suspense, memo, useMemo } from "react";
import ReactMarkdown, { type Components } from "react-markdown";
import remarkGfm from "remark-gfm";

const CodeBlock = lazy(() => import("./CodeBlock"));
const REMARK_PLUGINS = [remarkGfm];
const LOCAL_DISALLOWED_ELEMENTS = ["img"];

function buildMarkdownComponents(streaming: boolean): Components {
  return {
    table({ children, ...rest }) {
      return (
        <div className="my-2 overflow-x-auto">
          <table className="w-full border-collapse" {...rest}>
            {children}
          </table>
        </div>
      );
    },
    code({ className, children, ...rest }) {
      const raw = String(children ?? "");
      const lang = /language-(\w+)/.exec(className ?? "")?.[1] ?? "";
      const inline = !raw.includes("\n") && !lang;
      if (inline) {
        return (
          <code className={className} {...rest}>
            {children}
          </code>
        );
      }
      return (
        <Suspense
          fallback={
            <pre className="my-2 overflow-auto rounded-md border border-line bg-bg px-2.5 py-2 font-mono text-[10.5px] leading-relaxed">
              {raw}
            </pre>
          }
        >
          <CodeBlock code={raw.replace(/\n$/, "")} lang={lang} streaming={streaming} />
        </Suspense>
      );
    },
  };
}

const STATIC_COMPONENTS = buildMarkdownComponents(false);
const STREAMING_COMPONENTS = buildMarkdownComponents(true);

const CONTINUATION_LINE_RE = /^(\s*([-*+]\s|\d+[.)]\s|>|\||\[[^\]]+\]:)|[ \t]{2,})/;

/**
 * Split a long actively-streaming reply into a stable completed prefix and a small active tail
 * at a safe top-level blank-line boundary outside fenced code blocks so only the tail re-parses
 * on each streamed token.
 */
function splitStreamingMarkdown(text: string): { prefix: string; tail: string } {
  if (text.length < 640) return { prefix: "", tail: text };
  // Reference link/footnote definitions can span blocks; avoid splitting if present.
  if (/^\s*\[[^\]]+\]:\s+/m.test(text)) return { prefix: "", tail: text };
  const lines = text.split("\n");
  let fenceChar = "";
  let fenceLen = 0;
  let lastSafeLine = -1;
  for (let i = 0; i < lines.length - 1; i += 1) {
    const line = lines[i];
    const m = /^ {0,3}(`{3,}|~{3,})/.exec(line);
    if (m) {
      const token = m[1];
      if (!fenceChar) {
        fenceChar = token[0];
        fenceLen = token.length;
      } else if (token[0] === fenceChar && token.length >= fenceLen && /^\s*$/.test(line.slice(m[0].length))) {
        fenceChar = "";
        fenceLen = 0;
      }
      continue;
    }
    if (!fenceChar && line.trim() === "" && i > 0) {
      const next = lines[i + 1];
      if (next && next.trim() !== "" && !CONTINUATION_LINE_RE.test(next)) {
        lastSafeLine = i;
      }
    }
  }
  if (lastSafeLine < 2) return { prefix: "", tail: text };
  return {
    prefix: lines.slice(0, lastSafeLine).join("\n"),
    tail: lines.slice(lastSafeLine + 1).join("\n"),
  };
}

const MarkdownChunk = memo(function MarkdownChunk({
  text,
  localPreview,
  streaming,
}: {
  text: string;
  localPreview: boolean;
  streaming: boolean;
}) {
  return (
    <ReactMarkdown
      remarkPlugins={REMARK_PLUGINS}
      disallowedElements={localPreview ? LOCAL_DISALLOWED_ELEMENTS : undefined}
      components={streaming ? STREAMING_COMPONENTS : STATIC_COMPONENTS}
    >
      {text}
    </ReactMarkdown>
  );
});

export const Markdown = memo(function Markdown({
  text,
  localPreview = false,
  streaming = false,
}: {
  text: string;
  localPreview?: boolean;
  streaming?: boolean;
}) {
  const split = useMemo(
    () => (streaming ? splitStreamingMarkdown(text) : { prefix: "", tail: text }),
    [text, streaming]
  );

  return (
    <div className="text-[13px] leading-[1.72] [&_p+p]:mt-2.5 [&_code]:rounded [&_code]:bg-accent/10 [&_code]:px-1 [&_code]:py-px [&_code]:font-mono [&_code]:text-[11.5px] [&_code]:[overflow-wrap:anywhere] [&_h1]:mt-4 [&_h1]:text-[14px] [&_h1]:font-semibold [&_h2]:mt-3.5 [&_h2]:text-[13px] [&_h2]:font-semibold [&_h3]:mt-3 [&_h3]:font-semibold [&_li]:my-1 [&_ol]:my-2 [&_ol]:list-decimal [&_ol]:pl-5 [&_ul]:my-2 [&_ul]:list-disc [&_ul]:pl-5 [&_td]:border [&_td]:border-line [&_td]:px-2 [&_td]:py-1 [&_th]:border [&_th]:border-line [&_th]:px-2 [&_th]:py-1">
      {split.prefix ? (
        <>
          <MarkdownChunk text={split.prefix} localPreview={localPreview} streaming={false} />
          <div className="mt-2.5">
            <MarkdownChunk text={split.tail} localPreview={localPreview} streaming />
          </div>
        </>
      ) : (
        <MarkdownChunk text={split.tail} localPreview={localPreview} streaming={streaming} />
      )}
    </div>
  );
});
