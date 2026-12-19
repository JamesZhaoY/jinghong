import { lazy, Suspense, memo } from "react";
import ReactMarkdown, { type Components } from "react-markdown";
import remarkGfm from "remark-gfm";

const CodeBlock = lazy(() => import("./CodeBlock"));
const REMARK_PLUGINS = [remarkGfm];
const LOCAL_DISALLOWED_ELEMENTS = ["img"];
const MARKDOWN_COMPONENTS: Components = {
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
        <CodeBlock code={raw.replace(/\n$/, "")} lang={lang} />
      </Suspense>
    );
  },
};

export const Markdown = memo(function Markdown({ text, localPreview = false }: { text: string; localPreview?: boolean }) {
  return (
    <div className="text-[13px] leading-[1.72] [&_p+p]:mt-2.5 [&_code]:rounded [&_code]:bg-accent/10 [&_code]:px-1 [&_code]:py-px [&_code]:font-mono [&_code]:text-[11.5px] [&_code]:[overflow-wrap:anywhere] [&_h1]:mt-4 [&_h1]:text-[14px] [&_h1]:font-semibold [&_h2]:mt-3.5 [&_h2]:text-[13px] [&_h2]:font-semibold [&_h3]:mt-3 [&_h3]:font-semibold [&_li]:my-1 [&_ol]:my-2 [&_ol]:list-decimal [&_ol]:pl-5 [&_ul]:my-2 [&_ul]:list-disc [&_ul]:pl-5 [&_td]:border [&_td]:border-line [&_td]:px-2 [&_td]:py-1 [&_th]:border [&_th]:border-line [&_th]:px-2 [&_th]:py-1">
      <ReactMarkdown
        remarkPlugins={REMARK_PLUGINS}
        disallowedElements={localPreview ? LOCAL_DISALLOWED_ELEMENTS : undefined}
        components={MARKDOWN_COMPONENTS}
      >
        {text}
      </ReactMarkdown>
    </div>
  );
});
