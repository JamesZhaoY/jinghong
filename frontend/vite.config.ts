import { defineConfig } from "vite";
import react from "@vitejs/plugin-react";
import tailwindcss from "@tailwindcss/vite";
import fs from "node:fs";
import { fileURLToPath } from "node:url";
import path from "node:path";
import { rewriteScalableFontSizes } from "./src/styles/scalableFontCss";

const root = path.dirname(fileURLToPath(import.meta.url));
const isDemo = process.env.VITE_DEMO === "1";
const baseOverride = process.env.VITE_BASE;

/**
 * `web/app.js` 是 v1.3.x 静态前端的唯一入口；旧容器的 app_updater 会强校验它。
 * React 迁移后真正的入口是 assets/main-*.js，所以每次构建都重新生成一个
 * 转发用的兼容入口，指向本次产出的真实 chunk（不写死 hash）。
 */
function legacyEntryPlugin(): import("vite").Plugin {
  let entryFile = "";
  return {
    name: "jinghong-legacy-entry",
    apply: "build",
    generateBundle(_options, bundle) {
      // 多页构建有两个 entry（main / login），旧入口必须转发到主应用那一个。
      const entry = Object.values(bundle).find(
        (chunk) =>
          chunk.type === "chunk" &&
          chunk.isEntry &&
          (chunk.name === "index" || /(^|\/)main-/.test(chunk.fileName))
      );
      if (entry && entry.type === "chunk") entryFile = entry.fileName;
    },
    writeBundle(options) {
      if (!entryFile) return;
      const dir = options.dir ?? path.resolve(root, "../web");
      const body = [
        "// 兼容入口：旧版 app_updater 强校验 web/app.js 存在。",
        "// 真实入口是 React bundle，这里按构建结果转发，避免写死 hash。",
        `import("./${entryFile}").catch(function (err) {`,
        '  console.error("[jinghong] legacy app.js entry failed", err);',
        "});",
        "",
      ].join("\n");
      fs.mkdirSync(dir, { recursive: true });
      fs.writeFileSync(path.join(dir, "app.js"), body, "utf-8");
    },
  };
}

function cleanVendorWhitespacePlugin(): import("vite").Plugin {
  return {
    name: "jinghong-clean-vendor-whitespace",
    transform(code, id) {
      if (id.includes("react-remove-scroll-bar")) {
        return {
          code: code.replace(/^[ \t]+$/gm, "").replace(/\\n[ \t]+(?=\\n)/g, "\\n"),
          map: null,
        };
      }
      return null;
    },
  };
}

const SKIP_CSS_QUERY_RE = /[?&](?:raw|url|worker|sharedworker|commonjs-proxy)\b/;

/**
 * 项目大量使用 Tailwind 精确像素字号类（text-[10px] ~ text-[22px]）和 --text-* 变量。
 * 作为普通插件运行在 `@tailwindcss/vite` (pre) 之后、`vite:css-post` 之前，使开发态与生产
 * 构建都在压缩与内容哈希计算之前改写原始 CSS，保证无闪烁缩放且资产哈希准确。
 */
function scalableFontSizePlugin(): import("vite").Plugin {
  return {
    name: "jinghong-scalable-font-size",
    transform(code, id) {
      if (SKIP_CSS_QUERY_RE.test(id)) return null;
      const cleanId = id.split("?", 1)[0];
      if (!cleanId.endsWith(".css")) return null;
      const next = rewriteScalableFontSizes(code);
      if (next === code) return null;
      return { code: next, map: null };
    },
  };
}

export default defineConfig({
  plugins: [react(), tailwindcss(), scalableFontSizePlugin(), cleanVendorWhitespacePlugin(), legacyEntryPlugin()],
  base: baseOverride ?? (isDemo ? "./" : "/static/"),
  resolve: { alias: { "@": path.resolve(root, "src") } },
  build: {
    outDir: isDemo ? "../site" : "../web",
    emptyOutDir: true,
    assetsDir: "assets",
    sourcemap: false,
    chunkSizeWarningLimit: 900,
    rollupOptions: {
      input: {
        main: path.resolve(root, "index.html"),
        login: path.resolve(root, "login.html"),
      },
      output: {
        manualChunks(id: string) {
          if (!id.includes("node_modules")) return undefined;
          if (/node_modules\/(react|react-dom|scheduler)\//.test(id)) return "react";
          if (/node_modules\/lucide-react\//.test(id)) return "icons";
          if (
            /node_modules\/(react-markdown|remark-gfm|unified|micromark|mdast-|unist-|hast-|vfile|property-information|html-url-attributes|character-entities|decode-named-character-reference|markdown-table|estree-util-|hastscript)/.test(
              id
            )
          ) {
            return "markdown";
          }
          if (/node_modules\/cmdk\//.test(id)) return "ui-cmdk";
          if (
            /node_modules\/(@radix-ui\/|react-remove-scroll|aria-hidden|react-style-singleton|use-callback-ref|use-sidecar|get-nonce)/.test(
              id
            )
          ) {
            return "ui-dialog";
          }
          if (/node_modules\/@tanstack\//.test(id)) return "ui-virtual";
          if (/node_modules\/react-resizable-panels\//.test(id)) return "ui-panels";
          if (/node_modules\/@dnd-kit\//.test(id)) return "ui-dnd";
          if (/node_modules\/(motion|framer-motion)\//.test(id)) return "ui-motion";
          return undefined;
        },
      },
    },
  },
  define: { __DEMO__: JSON.stringify(isDemo) },
});
