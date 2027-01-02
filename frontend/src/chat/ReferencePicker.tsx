import { tr } from "@/i18n";
import { bilingual } from "@/i18n/locale";
import { useEffect, useMemo, useRef, useState } from "react";
import { AlertTriangle, Code2, FileText, FolderGit2, KeyRound, Mail, Search, Sparkles, Tag } from "lucide-react";
import { get } from "@/lib/api";
import type { AttachmentRef } from "@/stores/attachments";
import type { DocEntry, SourceScript, VaultEntry } from "@/lib/types";
import type { Skill } from "@/knowledge/SkillsTab";

export type ReferencePickerTab = "document" | "source" | "vault" | "mail" | "skill" | "run_file";
type Tab = ReferencePickerTab;

interface SourceFileRow {
  path: string;
  rel_path: string;
  scope: string;
  name: string;
  size: number;
  mtime: number;
}

function fmtFileBytes(bytes: number): string {
  if (!bytes || bytes < 1024) return `${Math.max(0, bytes)}B`;
  if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(bytes < 10 * 1024 ? 1 : 0)}KB`;
  return `${(bytes / (1024 * 1024)).toFixed(1)}MB`;
}

interface MailTagRow {
  id: string;
  name: string;
  color?: string;
  is_system?: boolean;
  account_count?: number;
}

interface MailUsageSite {
  site_key: string;
  purpose?: string;
  status?: string;
}

interface MailAccountRow {
  email: string;
  source?: string;
  kind?: string;
  label?: string;
  status?: string;
  tags?: MailTagRow[];
  usage_summary?: {
    total?: number;
    reserved?: number;
    registered?: number;
    unknown?: number;
    failed?: number;
    active?: number;
    recent_sites?: MailUsageSite[];
  };
}

interface PickerRow extends AttachmentRef {
  usageSummary?: MailAccountRow["usage_summary"];
  skillMeta?: Pick<Skill, "id" | "name" | "version">;
}

export function ReferencePicker({
  onPick,
  onPickSkill,
  onClose,
  initialQuery = "",
  site = "",
  initialTab = "document",
  allowSkill = false,
  allowSourceFiles = false,
  runId = "",
}: {
  onPick: (ref: AttachmentRef) => void;
  onPickSkill?: (skill: Pick<Skill, "id" | "name" | "version">) => void;
  onClose: () => void;
  initialQuery?: string;
  site?: string;
  initialTab?: Tab;
  allowSkill?: boolean;
  allowSourceFiles?: boolean;
  runId?: string;
}) {
  const resolveTab = (t: Tab): Tab => {
    if (t === "skill" && !allowSkill) return "document";
    if (t === "run_file" && (!allowSourceFiles || !runId)) return "document";
    return t;
  };
  const [tab, setTab] = useState<Tab>(() => resolveTab(initialTab));
  const [query, setQuery] = useState(initialQuery);
  const [selectedMailTag, setSelectedMailTag] = useState("");
  const [docs, setDocs] = useState<DocEntry[]>([]);
  const [sources, setSources] = useState<SourceScript[]>([]);
  const [vault, setVault] = useState<VaultEntry[]>([]);
  const [mailAccounts, setMailAccounts] = useState<MailAccountRow[]>([]);
  const [mailTags, setMailTags] = useState<MailTagRow[]>([]);
  const [skills, setSkills] = useState<Skill[]>([]);
  const [sourceFiles, setSourceFiles] = useState<SourceFileRow[]>([]);
  const [sourceDeleted, setSourceDeleted] = useState(false);
  const [sourceTitle, setSourceTitle] = useState("");
  const [loading, setLoading] = useState(false);
  const [active, setActive] = useState(0);
  const seq = useRef(0);
  const listRef = useRef<HTMLDivElement>(null);

  useEffect(() => {
    setTab(resolveTab(initialTab));
  }, [initialTab, allowSkill, allowSourceFiles, runId]);

  useEffect(() => {
    setQuery(initialQuery);
  }, [initialQuery]);

  useEffect(() => {
    const handle = window.setTimeout(() => {
      const current = ++seq.current;
      setLoading(true);
      let path = "";
      if (tab === "document") {
        path = `/api/documents?q=${encodeURIComponent(query.trim())}`;
        if (site) path += `&site=${encodeURIComponent(site)}`;
      } else if (tab === "source") {
        path = `/api/sources?q=${encodeURIComponent(query.trim())}`;
        if (site) path += `&site=${encodeURIComponent(site)}`;
      } else if (tab === "vault") {
        path = `/api/vault/entries?q=${encodeURIComponent(query.trim())}`;
        if (site) path += `&domain=${encodeURIComponent(site)}`;
      } else if (tab === "skill") {
        path = "/api/knowledge/skills?enabled=true";
      } else if (tab === "run_file") {
        path = `/api/agent/runs/${encodeURIComponent(runId)}/source-files`;
      } else {
        const params = new URLSearchParams({ limit: "25" });
        if (query.trim()) params.set("search", query.trim());
        if (selectedMailTag) params.set("tag_id", selectedMailTag);
        path = `/api/mail/accounts?${params.toString()}`;
      }
      get<any>(path)
        .then((data) => {
          if (current !== seq.current) return;
          if (tab === "document") setDocs(data?.documents ?? []);
          else if (tab === "source") setSources(Array.isArray(data?.sources) ? data.sources : []);
          else if (tab === "vault") setVault(data?.entries ?? []);
          else if (tab === "skill") setSkills(Array.isArray(data?.skills) ? data.skills : []);
          else if (tab === "run_file") {
            setSourceDeleted(Boolean(data?.source_deleted));
            setSourceTitle(String(data?.source_title ?? data?.source_run_id ?? ""));
            setSourceFiles(Array.isArray(data?.files) ? data.files : []);
          } else {
            setMailAccounts(Array.isArray(data?.accounts) ? data.accounts : []);
            setMailTags(Array.isArray(data?.mail_tags) ? data.mail_tags : []);
          }
        })
        .catch(() => {
          if (current === seq.current) {
            if (tab === "document") setDocs([]);
            else if (tab === "source") setSources([]);
            else if (tab === "vault") setVault([]);
            else if (tab === "skill") setSkills([]);
            else if (tab === "run_file") {
              setSourceFiles([]);
              setSourceDeleted(false);
            } else {
              setMailAccounts([]);
              setMailTags([]);
            }
          }
        })
        .finally(() => {
          if (current === seq.current) setLoading(false);
        });
    }, 180);
    return () => {
      seq.current++;
      window.clearTimeout(handle);
    };
  }, [tab, query, site, selectedMailTag, runId]);

  const rows = useMemo<PickerRow[]>(() => {
    if (tab === "document") {
      return docs.slice(0, 20).map((doc) => ({
        id: doc.id,
        kind: "document",
        label: doc.title || doc.id,
        detail: doc.site || doc.id,
      }));
    }
    if (tab === "source") {
      return sources.slice(0, 25).map((src) => ({
        id: src.id,
        kind: "source",
        label: src.title || src.filename || src.id,
        detail: [
          src.filename,
          src.language,
          src.site || tr("通用"),
          src.code_lines ? `${src.code_lines}L` : "",
        ]
          .filter(Boolean)
          .join(" · "),
      }));
    }
    if (tab === "vault") {
      return vault.slice(0, 20).map((entry) => ({
        id: entry.id,
        kind: "vault",
        label: entry.label || entry.site || entry.id,
        detail:
          entry.kind === "bank_card" && entry.card_info?.masked_number
            ? [entry.site, entry.card_info.masked_number, entry.card_info.expiry].filter(Boolean).join(" · ")
            : entry.site || entry.id,
      }));
    }
    if (tab === "skill") {
      const qLower = query.trim().toLowerCase();
      return skills
        .filter((sk) => !qLower || sk.name.toLowerCase().includes(qLower) || sk.description.toLowerCase().includes(qLower))
        .slice(0, 25)
        .map((sk) => ({
          id: sk.id,
          kind: "document",
          label: `$${sk.name}`,
          detail: `${sk.description} · v${sk.version}`,
          skillMeta: { id: sk.id, name: sk.name, version: sk.version },
        }));
    }
    if (tab === "run_file") {
      const qLower = query.trim().toLowerCase();
      return sourceFiles
        .filter((f) => !qLower || f.name.toLowerCase().includes(qLower) || f.rel_path.toLowerCase().includes(qLower))
        .slice(0, 40)
        .map((f) => ({
          id: f.path,
          kind: "run_file",
          label: f.name,
          detail: `${f.scope}/${f.rel_path} · ${fmtFileBytes(f.size)}`,
        }));
    }
    const qLower = query.trim().toLowerCase();
    const tagRows: PickerRow[] = !selectedMailTag
      ? mailTags
          .filter((tag) => !qLower || tag.name.toLowerCase().includes(qLower) || tag.id.toLowerCase().includes(qLower))
          .slice(0, 6)
          .map((tag) => ({
            id: tag.id,
            kind: "mail_tag",
            label: `#${tag.name}`,
            detail: tr("{0} 个邮箱 · 按标签引用", tag.account_count ?? 0),
          }))
      : [];
    const acctRows: PickerRow[] = mailAccounts.slice(0, 20).map((acc) => {
      const tagNames = (acc.tags ?? []).map((t) => t.name).filter(Boolean);
      const src = acc.source || acc.kind || "";
      const parts = [src, acc.label, tagNames.length ? tagNames.map((n) => `#${n}`).join(" ") : ""].filter(Boolean);
      return {
        id: acc.email,
        kind: "mail",
        label: acc.email,
        detail: parts.join(" · ") || acc.status || acc.email,
        usageSummary: acc.usage_summary,
      };
    });
    return [...tagRows, ...acctRows];
  }, [tab, docs, sources, vault, mailAccounts, mailTags, skills, sourceFiles, query, selectedMailTag]);

  useEffect(() => {
    setActive(0);
  }, [tab, query, selectedMailTag]);

  useEffect(() => {
    const el = listRef.current?.querySelector<HTMLElement>(`[data-row="${active}"]`);
    el?.scrollIntoView({ block: "nearest" });
  }, [active]);

  const onKeyDown = (event: React.KeyboardEvent) => {
    if (event.nativeEvent.isComposing || event.keyCode === 229) return;
    if (event.key === "Escape") {
      event.preventDefault();
      event.stopPropagation();
      onClose();
      return;
    }
    if (event.key === "ArrowDown" || event.key === "ArrowUp") {
      event.preventDefault();
      if (!rows.length) return;
      const delta = event.key === "ArrowDown" ? 1 : -1;
      setActive((index) => (index + delta + rows.length) % rows.length);
      return;
    }
    if (event.key === "Enter" && !event.nativeEvent.isComposing && rows[active]) {
      event.preventDefault();
      const chosen = rows[active];
      if (chosen.skillMeta) {
        onPickSkill?.(chosen.skillMeta);
      } else {
        onPick({ id: chosen.id, kind: chosen.kind, label: chosen.label, detail: chosen.detail });
      }
    }
  };

  const renderIcon = (row: PickerRow) => {
    if (row.skillMeta) return <Sparkles size={12} className="flex-none text-teal" strokeWidth={1.8} />;
    if (row.kind === "run_file") return <FolderGit2 size={12} className="flex-none text-teal" strokeWidth={1.8} />;
    if (row.kind === "source") return <Code2 size={12} className="flex-none text-teal" strokeWidth={1.8} />;
    if (row.kind === "vault") return <KeyRound size={12} className="flex-none text-amber" strokeWidth={1.7} />;
    if (row.kind === "mail") return <Mail size={12} className="flex-none text-accent" strokeWidth={1.7} />;
    if (row.kind === "mail_tag") return <Tag size={12} className="flex-none text-amber" strokeWidth={1.7} />;
    return <FileText size={12} className="flex-none text-accent" strokeWidth={1.7} />;
  };

  const tabs: Tab[] = [
    "document",
    "source",
    "vault",
    "mail",
    ...(allowSkill ? (["skill"] as const) : []),
    ...(allowSourceFiles && runId ? (["run_file"] as const) : []),
  ];

  return (
    <div data-picker className="w-full overflow-hidden rounded-lg border border-line-strong bg-[var(--jh-popover)] shadow-[var(--shadow-overlay)]">
      <div className="flex flex-wrap items-center gap-1 border-b border-line px-1.5 py-1.5">
        {site && <span className="min-w-0 flex-1 truncate px-2 text-xs text-accent">{site}</span>}
        {tabs.map((key) => (
          <button
            key={key}
            type="button"
            onClick={() => setTab(key)}
            className={`inline-flex h-[24px] items-center gap-1 rounded-md px-2 text-[10.5px] ${
              tab === key ? "bg-accent/14 text-tx" : "text-tx3 hover:text-tx2"
            }`}
          >
            {key === "document" ? (
              <FileText size={11} strokeWidth={1.7} />
            ) : key === "source" ? (
              <Code2 size={11} strokeWidth={1.7} />
            ) : key === "vault" ? (
              <KeyRound size={11} strokeWidth={1.7} />
            ) : key === "skill" ? (
              <Sparkles size={11} strokeWidth={1.7} />
            ) : key === "run_file" ? (
              <FolderGit2 size={11} strokeWidth={1.7} />
            ) : (
              <Mail size={11} strokeWidth={1.7} />
            )}
            {key === "run_file"
              ? bilingual("来源文件", "Source files")
              : tr(key === "document" ? "文档" : key === "source" ? "源码" : key === "vault" ? "密钥" : key === "skill" ? "技能" : "邮箱")}
          </button>
        ))}
      </div>
      <div className="flex items-center gap-1.5 border-b border-line px-2.5 py-1.5">
        <Search size={12} className="flex-none text-tx3" strokeWidth={1.7} />
        <input
          autoFocus={typeof window !== "undefined" && !window.matchMedia?.("(pointer: coarse)").matches}
          value={query}
          onChange={(event) => setQuery(event.target.value)}
          onKeyDown={onKeyDown}
          placeholder={
            tab === "run_file"
              ? bilingual("搜索来源任务的沙盒文件…", "Search files from source task…")
              : tr(
                  tab === "document"
                    ? "搜索归档文档…"
                    : tab === "source"
                      ? "搜索源码库脚本…"
                      : tab === "vault"
                        ? "搜索保险库条目…"
                        : tab === "skill"
                          ? "搜索已启用技能…"
                          : "搜索本地邮箱或标签…",
                )
          }
          className="min-h-6 max-sm:min-h-8 min-w-0 flex-1 bg-transparent text-[11.5px] text-tx outline-none placeholder:text-tx3"
        />
      </div>
      {tab === "mail" && mailTags.length > 0 && (
        <div className="flex flex-wrap items-center gap-1 border-b border-line px-2 py-1.5">
          <button
            type="button"
            onClick={() => setSelectedMailTag("")}
            className={`rounded px-1.5 py-0.5 text-[10px] ${
              !selectedMailTag ? "bg-accent/15 text-accent" : "text-tx3 hover:bg-accent/8 hover:text-tx2"
            }`}
          >
            {tr("全部")}
          </button>
          {mailTags.slice(0, 10).map((tag) => (
            <button
              key={tag.id}
              type="button"
              onClick={() => setSelectedMailTag((prev) => (prev === tag.id ? "" : tag.id))}
              className={`inline-flex items-center gap-0.5 rounded px-1.5 py-0.5 text-[10px] ${
                selectedMailTag === tag.id ? "bg-accent/15 text-accent" : "text-tx3 hover:bg-accent/8 hover:text-tx2"
              }`}
            >
              <span>#{tag.name}</span>
              <span className="font-mono text-[9px] opacity-75">{tag.account_count ?? 0}</span>
            </button>
          ))}
        </div>
      )}
      <div ref={listRef} className="max-h-60 overflow-auto p-1">
        {rows.map((row, index) => {
          const activeUsage = row.usageSummary?.active ?? 0;
          const recentSites = row.usageSummary?.recent_sites ?? [];
          const extraSites = Math.max(0, activeUsage - recentSites.length);
          return (
            <button
              key={`${row.skillMeta ? "skill" : row.kind}:${row.id}`}
              type="button"
              data-row={index}
              onClick={() => {
                if (row.skillMeta) {
                  onPickSkill?.(row.skillMeta);
                } else {
                  onPick({ id: row.id, kind: row.kind, label: row.label, detail: row.detail });
                }
              }}
              onMouseEnter={() => setActive(index)}
              className={`flex w-full items-start gap-2 rounded-md px-2 py-1.5 text-left ${
                index === active ? "bg-accent/10" : "hover:bg-accent/8"
              }`}
            >
              <span className="mt-0.5">{renderIcon(row)}</span>
              <span className="min-w-0 flex-1">
                <span className="flex items-center gap-1.5">
                  <span className="min-w-0 flex-1 truncate text-[11px] text-tx">{row.label}</span>
                  {row.kind === "mail" && (
                    <span
                      className={`flex-none rounded px-1 py-0.5 font-mono text-[9px] ${
                        activeUsage > 0
                          ? "bg-amber/12 text-amber"
                          : "bg-emerald-500/10 text-emerald-400"
                      }`}
                    >
                      {activeUsage > 0 ? tr("占用 {0}", activeUsage) : tr("未占用")}
                    </span>
                  )}
                </span>
                <span className="block truncate font-mono text-[9.5px] text-tx3">{row.detail}</span>
                {row.kind === "mail" && recentSites.length > 0 && (
                  <span className="mt-0.5 flex flex-wrap items-center gap-1">
                    {recentSites.slice(0, 3).map((s, si) => {
                      const dotCls =
                        s.status === "registered"
                          ? "bg-emerald-400"
                          : s.status === "reserved"
                            ? "bg-sky-400"
                            : s.status === "unknown"
                              ? "bg-amber-400"
                              : "bg-tx3";
                      return (
                        <span
                          key={`${s.site_key}:${s.purpose ?? ""}:${si}`}
                          className="inline-flex max-w-[140px] items-center gap-1 rounded bg-surface2/80 px-1 py-0.5 font-mono text-[9px] text-tx2"
                          title={`${s.site_key} (${s.status ?? ""})`}
                        >
                          <span className={`h-1.5 w-1.5 flex-none rounded-full ${dotCls}`} />
                          <span className="truncate">{s.site_key}</span>
                        </span>
                      );
                    })}
                    {extraSites > 0 && (
                      <span className="font-mono text-[9px] text-tx3">+{extraSites}</span>
                    )}
                  </span>
                )}
              </span>
            </button>
          );
        })}
        {!loading && !rows.length && (
          tab === "run_file" && sourceDeleted ? (
            <div className="flex flex-col items-center gap-1 px-3 py-4 text-center text-[10.5px] text-amber">
              <AlertTriangle size={14} strokeWidth={1.8} />
              <span>
                {bilingual(
                  `原任务${sourceTitle ? `「${sourceTitle}」` : ""}已被删除，其沙盒文件已不可用。`,
                  `Source task${sourceTitle ? ` "${sourceTitle}"` : ""} was deleted; its sandbox files are no longer available.`,
                )}
              </span>
            </div>
          ) : (
            <p className="px-2 py-4 text-center text-[10.5px] text-tx3">
              {tab === "run_file"
                ? bilingual("来源任务暂无可引用的沙盒文件", "No sandbox files found in source task")
                : tr(
                    tab === "document"
                      ? "没有匹配的文档"
                      : tab === "source"
                        ? "没有匹配的源码"
                        : tab === "vault"
                          ? "没有匹配的条目"
                          : tab === "skill"
                            ? "没有匹配的技能"
                            : "没有匹配的本地邮箱或标签",
                  )}
            </p>
          )
        )}
      </div>
      <p className="border-t border-line px-2.5 py-1.5 text-[9.5px] leading-relaxed text-tx3">
        {tab === "run_file"
          ? bilingual(
              "仅列出原任务 workspace/artifacts 目录内的常规文件，选中后将安全脱敏并按需提供给本轮任务。",
              "Lists regular files inside the source task's workspace/artifacts; selected files are safely redacted for this turn.",
            )
          : tr(
              tab === "mail"
                ? "可直接点选邮箱或 #标签快速引用，jinghong 将优先读取或筛选对应邮箱。"
                : tab === "skill"
                  ? "选择技能仅对本轮生效，将在发送的消息中显示技能标记。"
                  : "手动选择即授权本次引用；jinghong 自行调用时仍会向你申请批准。",
            )}
      </p>
    </div>
  );
}
