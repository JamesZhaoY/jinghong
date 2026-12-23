import { useState } from "react";
import { FileArchive, Github } from "lucide-react";
import { Dialog } from "@/components/ui/Dialog";
import { Button, Input, Pill } from "@/components/ui/primitives";
import { bilingual as bi } from "@/i18n/locale";
import { api, ApiError, post } from "@/lib/api";
import { toast } from "@/stores/toast";
import type { Skill } from "./SkillsTab";
import type { Candidate } from "./skillArchive";

type Preview = { source: string; skills: Candidate[]; skipped: string[] };

export function SkillImport({ installed, close, done }: { installed: Skill[]; close: () => void; done: () => void }) {
  const [github, setGithub] = useState(false);
  const [url, setUrl] = useState("");
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [preview, setPreview] = useState<Preview>();
  const [selected, setSelected] = useState<string[]>([]);
  const existing = new Map(installed.map(skill => [skill.name, skill]));
  const candidates = preview?.skills ?? [];
  const chosen = candidates.filter(skill => selected.includes(skill.path));
  const duplicate = new Set(chosen.map(item => item.name)).size !== chosen.length;
  const limit = chosen.length > 50 || chosen.reduce((size, item) => size + [...item.body].length, 0) > 512000;
  const warning = duplicate ? bi("同名技能只能选择一个。", "Select only one skill per name.") : limit ? bi("请分批导入，每批最多 50 个技能、512000 字。", "Split into batches of up to 50 skills and 512,000 characters.") : "";

  async function scan(file?: File) {
    if (busy) return;
    setBusy(true);
    setError("");
    try {
      const source = file ? "zip" : url.trim();
      const blob = file ?? await api<Blob>("/api/knowledge/skills/github", { method: "POST", body: { url: source }, raw: true });
      const { parseArchive } = await import("./skillArchive");
      const result = await parseArchive(blob);
      setPreview({ source, ...result });
      const fresh = result.skills.filter(item => !existing.has(item.name));
      setSelected(fresh.length === 1 ? [fresh[0].path] : []);
    } catch (err) {
      setError(err instanceof Error ? err.message : bi("无法解析技能", "Could not parse skills"));
    } finally {
      setBusy(false);
    }
  }

  async function submit() {
    if (!preview || busy || warning || !chosen.length) return;
    setBusy(true);
    setError("");
    try {
      const skills = chosen.map(({ name, description, body }) => {
        const current = existing.get(name);
        return { name, description, body, id: current?.id, version: current?.version };
      });
      await post("/api/knowledge/skills/import", { confirmed: true, source: preview.source, skills });
      toast(bi("已导入技能：", "Skills imported: ") + skills.length);
      done();
    } catch (err) {
      setError(err instanceof ApiError ? err.detail : bi("导入失败，请重试。", "Import failed. Please retry."));
    } finally {
      setBusy(false);
    }
  }

  return <Dialog open title={bi("导入技能", "Import skills")} width={620} onClose={busy ? undefined : close}
    description={bi("只读取 SKILL.md 中的名称、描述与正文，不安装脚本或附件。请在导入前核对说明。", "Only the name, description and instructions in SKILL.md are read. No scripts or assets are installed. Review before importing.")}
    footer={<>
      <Button disabled={busy} onClick={() => { if (preview) { setPreview(undefined); setError(""); } else close(); }}>{preview ? bi("重新选择", "Back") : bi("取消", "Cancel")}</Button>
      {preview && <Button variant="primary" disabled={busy || !!warning || !chosen.length} onClick={submit}>{bi("确认导入", "Import selected")} ({chosen.length})</Button>}
    </>}>
    <div className="grid min-w-0 gap-3 text-xs text-tx2">
      {!preview ? <>
        <div className="grid grid-cols-2 gap-1 rounded-lg border border-line bg-bg p-1">
          {[false, true].map(remote => <button key={String(remote)} disabled={busy} aria-pressed={github === remote} className="flex items-center justify-center gap-2 rounded-md py-2 aria-pressed:bg-accent/15 aria-pressed:text-accent" onClick={() => { setGithub(remote); setError(""); }}>
            {remote ? <Github size={15} strokeWidth={1.7} /> : <FileArchive size={15} strokeWidth={1.7} />}
            {remote ? bi("GitHub 仓库", "GitHub repository") : bi("上传 ZIP", "Upload ZIP")}
          </button>)}
        </div>
        {github ? <form className="space-y-2" onSubmit={event => { event.preventDefault(); void scan(); }}>
          <label className="block">{bi("公开仓库地址 · 默认分支 · 最大 20 MiB", "Public repository · default branch · up to 20 MiB")}
            <Input className="mt-2" type="url" required maxLength={200} disabled={busy} value={url} onChange={event => setUrl(event.target.value)} placeholder="https://github.com/owner/repo" />
          </label>
          <Button type="submit" variant="primary" disabled={busy || !url.trim()}>{bi("解析仓库", "Scan repository")}</Button>
        </form> : <label className="relative grid cursor-pointer justify-items-center gap-2 rounded-lg border border-dashed border-line bg-bg py-9 hover:border-accent/50 focus-within:border-accent" onDragOver={event => event.preventDefault()} onDrop={event => {
          event.preventDefault();
          const file = event.dataTransfer.files[0];
          if (file) void scan(file);
        }}>
          <input className="sr-only" type="file" accept=".zip,application/zip" disabled={busy} onChange={event => {
            const file = event.target.files?.[0];
            event.target.value = "";
            if (file) void scan(file);
          }} />
          <FileArchive size={24} strokeWidth={1.7} className="text-accent" />
          {bi("点击选择或拖入 ZIP", "Choose or drop a ZIP file")}
          <span className="text-[11px] text-tx3">{bi("浏览器本地解析 · 最大 20 MiB", "Parsed locally · up to 20 MiB")}</span>
        </label>}
      </> : <>
        {candidates.length > 0 && <div className="flex items-center justify-between gap-2">
          <span>{bi("发现技能：", "Skills found: ")}{candidates.length}</span>
          <Button size="sm" disabled={busy} onClick={() => setSelected(selected.length ? [] : candidates.filter(item => !existing.has(item.name)).map(item => item.path))}>
            {selected.length ? bi("清空选择", "Clear selection") : bi("选择所有新增项", "Select all new")}
          </Button>
        </div>}
        {preview.skipped.length > 0 && <details className="break-words text-amber" open={!candidates.length}>
          <summary className="cursor-pointer">{bi("已跳过无效或超限的文件：", "Invalid or oversized files skipped: ")}{preview.skipped.length}</summary>
          <p>{bi("检查 UTF-8 编码、YAML 头部的 name（小写英文、数字、短横线）、description 和 Markdown 正文。", "Check UTF-8, YAML name (lowercase slug), description and Markdown body.")}</p>
          {preview.skipped.map((path, index) => <div key={index}>{path}</div>)}
        </details>}
        {candidates.map(item => <div key={item.path} className="min-w-0 space-y-2 rounded-lg border border-line p-3">
          <label className="flex cursor-pointer items-start gap-2">
            <input type="checkbox" className="mt-0.5 accent-accent" disabled={busy} checked={selected.includes(item.path)} onChange={event => setSelected(event.target.checked ? [...selected, item.path] : selected.filter(path => path !== item.path))} />
            <span className="grid min-w-0 flex-1 gap-1 break-words">
              <span className="font-mono font-semibold text-tx">{item.name}</span>{item.description}
              <span className="text-[11px] text-tx3">{item.path}</span>
            </span>
            {existing.has(item.name) && <Pill tone="warn">{bi("勾选将覆盖", "Replace existing")}</Pill>}
          </label>
          <details className="pl-5"><summary className="cursor-pointer text-accent">{bi("查看正文", "View instructions")}</summary>
            <pre className="mt-2 max-h-56 overflow-auto whitespace-pre-wrap break-words rounded-md bg-bg p-2">{item.body}</pre>
          </details>
        </div>)}
      </>}
      {busy && <p role="status">{preview ? bi("正在导入…", "Importing…") : bi("正在解析…", "Scanning…")}</p>}
      {(warning || error) && <p role="alert" className="break-words text-danger">{warning || error}</p>}
    </div>
  </Dialog>;
}
