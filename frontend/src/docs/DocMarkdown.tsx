import { lazy, memo, Suspense } from "react";
import ReactMarkdown, { type Components } from "react-markdown";
import remarkGfm from "remark-gfm";

const CodeBlock = lazy(() => import("@/chat/CodeBlock"));
const REMARK_PLUGINS = [remarkGfm];
const DOC_MARKDOWN_COMPONENTS: Components = {
  h1: (p) => <h1 className="mb-2 mt-4 border-b border-line pb-1 text-[16px] font-semibold first:mt-0" {...p} />,
  h2: (p) => <h2 className="mb-1.5 mt-4 text-[14px] font-semibold first:mt-0" {...p} />,
  h3: (p) => <h3 className="mb-1 mt-3 text-[12.5px] font-semibold first:mt-0" {...p} />,
  p: (p) => <p className="mb-2 leading-[1.75]" {...p} />,
  ul: (p) => <ul className="mb-2 ml-5 list-disc space-y-1" {...p} />,
  ol: (p) => <ol className="mb-2 ml-5 list-decimal space-y-1" {...p} />,
  blockquote: (p) => (
    <blockquote className="my-2 border-l-2 border-accent/30 pl-3 text-tx2" {...p} />
  ),
  pre: ({ children }) => <>{children}</>,
  code({ className, children, ...rest }) {
    const raw = String(children ?? "");
    const lang = /language-([^\s]+)/.exec(className ?? "")?.[1] ?? "";
    const inline = !raw.includes("\n") && !lang;
    if (inline) {
      return (
        <code className="rounded bg-accent/10 px-1 py-px font-mono text-[11px]" {...rest}>
          {children}
        </code>
      );
    }
    return (
      <Suspense
        fallback={
          <pre className="my-2 overflow-auto rounded-md border border-line bg-bg p-2.5 font-mono text-[10.5px] leading-relaxed">
            {raw}
          </pre>
        }
      >
        <CodeBlock code={raw.replace(/\n$/, "")} lang={lang} />
      </Suspense>
    );
  },
  table: (p) => (
    <div className="my-2 overflow-auto">
      <table className="w-full border-collapse text-[11px]" {...p} />
    </div>
  ),
  th: (p) => <th className="border border-line bg-panel2 px-2 py-1 text-left font-semibold" {...p} />,
  td: (p) => <td className="border border-line px-2 py-1" {...p} />,
  a: (p) => <a className="text-accent underline" target="_blank" rel="noreferrer" {...p} />,
};

export const DocMarkdown = memo(function DocMarkdown({ text }: { text: string }) {
  return (
    <div className="md-body">
      <ReactMarkdown remarkPlugins={REMARK_PLUGINS} components={DOC_MARKDOWN_COMPONENTS}>
        {text}
      </ReactMarkdown>
    </div>
  );
});
