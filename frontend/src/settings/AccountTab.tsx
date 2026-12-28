import { tr } from "@/i18n";
import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { Download, LogOut, RefreshCw, ShieldAlert, ShieldCheck, Upload } from "lucide-react";
import { Button, EmptyState, Input, Panel, Pill, Segment } from "@/components/ui/primitives";
import { useConfirm } from "@/components/ui/Dialog";
import { toast } from "@/stores/toast";
import { useChatProviders } from "@/stores/chatProviders";
import { useEvents } from "@/stores/events";
import { useRuns } from "@/stores/runs";
import { fmtRelative } from "@/lib/format";
import {
  changePassword,
  exportEncryptedBackup,
  importEncryptedBackup,
  loadSessions,
  revokeOthers,
  revokeSession,
  type AuthSession,
  type BackupConflictItem,
} from "./settingsApi";

function passwordIssue(password: string): string {
  if (password.length < 12) return tr("至少 12 位");
  if (!/[a-z]/.test(password)) return tr("需要小写字母");
  if (!/[A-Z]/.test(password)) return tr("需要大写字母");
  if (!/[0-9]/.test(password)) return tr("需要数字");
  if (!/[^A-Za-z0-9]/.test(password)) return tr("需要符号");
  return "";
}

function strengthOf(password: string) {
  let score = 0;
  if (password.length >= 12) score += 1;
  if (password.length >= 18) score += 1;
  if (/[a-z]/.test(password) && /[A-Z]/.test(password)) score += 1;
  if (/[0-9]/.test(password)) score += 1;
  if (/[^A-Za-z0-9]/.test(password)) score += 1;
  return score;
}

export function AccountTab() {
  const [sessions, setSessions] = useState<AuthSession[]>([]);
  const [currentId, setCurrentId] = useState("");
  const [loading, setLoading] = useState(true);
  const [error, setError] = useState("");

  const [oldPassword, setOldPassword] = useState("");
  const [newPassword, setNewPassword] = useState("");
  const [retype, setRetype] = useState("");
  const [saving, setSaving] = useState(false);

  const [backupPw, setBackupPw] = useState("");
  const [exporting, setExporting] = useState(false);
  const [importPw, setImportPw] = useState("");
  const [importMode, setImportMode] = useState<"merge" | "replace">("merge");
  const [importBundle, setImportBundle] = useState("");
  const [importFileName, setImportFileName] = useState("");
  const [importing, setImporting] = useState(false);
  const [importConflicts, setImportConflicts] = useState<BackupConflictItem[]>([]);
  const fileInputRef = useRef<HTMLInputElement>(null);
  const { confirm, confirmNode } = useConfirm();

  async function doExportBackup() {
    if (backupPw.length < 8) {
      toast(tr("备份加密密码至少需要 8 位"), true);
      return;
    }
    setExporting(true);
    try {
      const res = await exportEncryptedBackup(backupPw);
      const blob = new Blob([res.bundle], { type: "text/plain;charset=utf-8" });
      const url = URL.createObjectURL(blob);
      const a = document.createElement("a");
      const day = new Date().toISOString().slice(0, 10);
      a.href = url;
      a.download = `jinghong-backup-${day}.jhbak`;
      document.body.appendChild(a);
      a.click();
      a.remove();
      URL.revokeObjectURL(url);
      setBackupPw("");
      toast(
        tr(
          "已导出加密备份（供应商 {0} / 凭据 {1} / 文档 {2} / 源码 {3}）",
          res.counts.providers,
          res.counts.vault_entries,
          res.counts.documents,
          res.counts.sources
        )
      );
    } catch (err) {
      toast(err instanceof Error ? err.message : tr("导出备份失败"), true);
    } finally {
      setExporting(false);
    }
  }

  async function doImportBackup() {
    if (!importBundle.trim()) {
      toast(tr("请先选择 .jhbak 备份文件"), true);
      return;
    }
    if (importPw.length < 8) {
      toast(tr("请输入至少 8 位备份解密密码"), true);
      return;
    }
    if (importMode === "replace") {
      const ok = await confirm({
        title: tr("确认覆盖恢复整站数据？"),
        text: tr("覆盖模式将清空并替换当前模型供应商、保险库凭据、研究文档、源码脚本、环境档案、代理池、邮箱标签及站点使用记录。"),
        okText: tr("确认覆盖恢复"),
        tone: "danger",
      });
      if (!ok) return;
    }
    setImporting(true);
    setImportConflicts([]);
    try {
      const res = await importEncryptedBackup({
        bundle: importBundle.trim(),
        password: importPw,
        mode: importMode,
      });
      const conflicts = Array.isArray(res.conflicts) ? res.conflicts : [];
      setImportConflicts(conflicts);
      setImportPw("");
      setImportBundle("");
      setImportFileName("");
      void useChatProviders.getState().load({ force: true });
      if ((res.updated_references ?? 0) > 0 || importMode === "replace") {
        useEvents.setState((prev) => {
          const nextByRun = { ...prev.byRun };
          for (const [rid, slice] of Object.entries(nextByRun)) {
            if (slice.status !== "running" && slice.status !== "waiting_for_human") {
              nextByRun[rid] = { ...slice, hydrated: false, hydratedUpdatedAt: 0 };
            }
          }
          return { byRun: nextByRun };
        });
        void useRuns.getState().load({ force: true });
      }
      if (conflicts.length > 0) {
        const hasNonDualConflict = conflicts.some(
          (c) =>
            c.kind === "mail_site_usage" ||
            c.reason === "state_conflict" ||
            c.reason === "active_usage_exists",
        );
        toast(
          tr(
            hasNonDualConflict
              ? "恢复完成：供应商 {0} / 凭据 {1} / 文档 {2} / 源码 {3} / 档案 {4}（发现 {5} 项冲突，请核对明细）"
              : "恢复完成：供应商 {0} / 凭据 {1} / 文档 {2} / 源码 {3} / 档案 {4}（已保留 {5} 项差异版本）",
            res.restored.providers,
            res.restored.vault_entries,
            res.restored.documents,
            res.restored.sources,
            res.restored.browser_profiles,
            conflicts.length
          )
        );
      } else {
        toast(
          tr(
            "恢复完成：供应商 {0} / 凭据 {1} / 文档 {2} / 源码 {3} / 档案 {4}",
            res.restored.providers,
            res.restored.vault_entries,
            res.restored.documents,
            res.restored.sources,
            res.restored.browser_profiles
          )
        );
      }
    } catch (err) {
      toast(err instanceof Error ? err.message : tr("恢复备份失败"), true);
    } finally {
      setImporting(false);
    }
  }

  const load = useCallback(async () => {
    setLoading(true);
    setError("");
    try {
      const res = await loadSessions();
      setSessions(res.sessions);
      setCurrentId(res.currentId);
    } catch (err) {
      setError(err instanceof Error ? err.message : tr("会话列表读取失败"));
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => {
    void load();
  }, [load]);

  const issue = passwordIssue(newPassword);
  const strength = useMemo(() => strengthOf(newPassword), [newPassword]);
  const mismatch = retype.length > 0 && retype !== newPassword;
  const canSubmit = Boolean(oldPassword) && !issue && !mismatch && retype === newPassword && !saving;

  async function submitPassword() {
    if (!canSubmit) return;
    setSaving(true);
    try {
      await changePassword(oldPassword, newPassword);
      toast(tr("密码已更新"));
      setOldPassword("");
      setNewPassword("");
      setRetype("");
      await load();
    } catch (err) {
      toast(err instanceof Error ? err.message : tr("修改密码失败"), true);
    } finally {
      setSaving(false);
    }
  }

  async function doRevoke(session: AuthSession) {
    const ok = await confirm({
      title: tr("踢出该登录会话？"),
      text: tr("{0} 上的会话会立即失效，需要重新登录。", session.ip || tr("未知 IP")),
      okText: tr("踢出"),
      tone: "danger",
    });
    if (!ok) return;
    try {
      await revokeSession(session.id);
      toast(tr("已踢出该会话"));
      await load();
    } catch (err) {
      toast(err instanceof Error ? err.message : tr("操作失败"), true);
    }
  }

  async function doRevokeOthers() {
    const ok = await confirm({
      title: tr("踢出其他所有设备？"),
      text: tr("除当前浏览器外的登录会话都会失效。"),
      okText: tr("全部踢出"),
      tone: "danger",
    });
    if (!ok) return;
    try {
      const res = await revokeOthers();
      toast(tr("已踢出 {0} 个会话", res.revoked));
      await load();
    } catch (err) {
      toast(err instanceof Error ? err.message : tr("操作失败"), true);
    }
  }

  return (
    <div className="flex flex-col gap-2.5">
      <Panel title={tr("修改密码")} extra={tr("至少 12 位，混合大小写、数字与符号")}>
        <div className="grid gap-2 sm:grid-cols-3">
          <label className="flex flex-col gap-1 text-[10px] text-tx3">
            {tr("当前密码")}
            <Input
              type="password"
              value={oldPassword}
              onChange={(e) => setOldPassword(e.target.value)}
              autoComplete="current-password"
              placeholder="••••••••"
            />
          </label>
          <label className="flex flex-col gap-1 text-[10px] text-tx3">
            {tr("新密码")}
            <Input
              type="password"
              value={newPassword}
              onChange={(e) => setNewPassword(e.target.value)}
              autoComplete="new-password"
              placeholder={tr("至少 12 位")}
            />
          </label>
          <label className="flex flex-col gap-1 text-[10px] text-tx3">
            {tr("确认新密码")}
            <Input
              type="password"
              value={retype}
              onChange={(e) => setRetype(e.target.value)}
              autoComplete="new-password"
              placeholder={tr("再输一次")}
            />
          </label>
        </div>
        <div className="mt-2 flex items-center gap-2">
          <div className="flex flex-1 items-center gap-1">
            {[0, 1, 2, 3, 4].map((i) => (
              <span
                key={i}
                className={`h-[3px] flex-1 rounded-full ${
                  i < strength ? (strength >= 4 ? "bg-teal" : strength >= 3 ? "bg-amber" : "bg-danger") : "bg-accent/15"
                }`}
              />
            ))}
          </div>
          <span className="text-[9.5px] text-tx3">
            {newPassword ? (issue || (mismatch ? tr("两次输入不一致") : tr("符合要求"))) : tr("等待输入")}
          </span>
          <Button size="sm" variant="primary" onClick={() => void submitPassword()} disabled={!canSubmit}>
            {saving ? tr("保存中…") : tr("保存")}
          </Button>
        </div>
      </Panel>

      <Panel
        title={tr("登录会话")}
        extra={
          <span className="flex items-center gap-1.5">
            <Button size="sm" onClick={() => void load()} disabled={loading}>
              <RefreshCw size={12} strokeWidth={1.7} className={loading ? "animate-spin" : undefined} />
              {tr("刷新")}
            </Button>
            <Button size="sm" onClick={() => void doRevokeOthers()} disabled={sessions.length <= 1}>
              <LogOut size={12} strokeWidth={1.7} />
              {tr("踢出其他设备")}
            </Button>
          </span>
        }
        bodyClassName="p-0"
      >
        {error && (
          <p role="alert" className="border-b border-danger/25 bg-danger/10 px-2.5 py-2 text-[11px] text-danger">
            {error}
          </p>
        )}
        {sessions.length ? (
          sessions.map((s) => {
            const isCurrent = s.id === currentId;
            return (
              <div key={s.id} className="flex items-center gap-2 border-b border-line px-2.5 py-2 last:border-0">
                <span className={isCurrent ? "text-teal" : "text-tx3"}>
                  {isCurrent ? <ShieldCheck size={14} strokeWidth={1.7} /> : <ShieldAlert size={14} strokeWidth={1.7} />}
                </span>
                <div className="min-w-0 flex-1">
                  <div className="truncate text-[11px] text-tx" title={s.ua}>
                    {s.ip || tr("未知 IP")}
                    <span className="ml-1.5 font-mono text-[9.5px] text-tx3">{s.id}</span>
                  </div>
                  <div className="truncate text-[9.5px] text-tx3" title={s.ua}>
                    {tr("{0}活跃 · 到期 {1}", fmtRelative(s.last_seen_at), fmtRelative(s.expires_at))}
                  </div>
                </div>
                {isCurrent ? (
                  <Pill tone="ok">{tr("当前")}</Pill>
                ) : (
                  <Button size="sm" onClick={() => void doRevoke(s)}>
                    {tr("踢出")}
                  </Button>
                )}
              </div>
            );
          })
        ) : (
          <EmptyState icon={ShieldCheck} title={loading ? tr("正在读取会话…") : tr("没有活跃会话")} desc={tr("登录后会在这里显示设备与到期时间。")} />
        )}
      </Panel>

      <Panel
        title={tr("端到端加密备份与迁移恢复")}
        extra={tr("PBKDF2-SHA256 独立密码加密，支持跨机器不同 vault.key 无损迁移")}
      >
        <div className="grid gap-3 md:grid-cols-2">
          <div className="flex flex-col gap-2 rounded-lg border border-line bg-bg/40 p-2.5">
            <div className="text-[11px] font-medium text-tx">{tr("导出加密备份 (.jhbak)")}</div>
            <p className="text-[9.5px] leading-relaxed text-tx3">
              {tr("打包模型供应商（含多 Key）、保险库密文凭据、研究文档、源码及版本、浏览器环境档案与代理池。")}
            </p>
            <Input
              type="password"
              value={backupPw}
              onChange={(e) => setBackupPw(e.target.value)}
              autoComplete="new-password"
              placeholder={tr("设置备份加密密码（至少 8 位）")}
            />
            <div className="flex justify-end">
              <Button
                size="sm"
                variant="primary"
                disabled={exporting || backupPw.length < 8}
                onClick={() => void doExportBackup()}
              >
                <Download size={12} strokeWidth={1.7} />
                {exporting ? tr("正在加密导出…") : tr("导出加密备份")}
              </Button>
            </div>
          </div>

          <div className="flex flex-col gap-2 rounded-lg border border-line bg-bg/40 p-2.5">
            <div className="flex flex-wrap items-center justify-between gap-2">
              <span className="text-[11px] font-medium text-tx">{tr("导入恢复备份")}</span>
              <Segment
                value={importMode}
                onChange={(v) => setImportMode(v as "merge" | "replace")}
                options={[
                  { value: "merge", label: tr("增量合并") },
                  { value: "replace", label: tr("覆盖恢复") },
                ]}
              />
            </div>
            <input
              ref={fileInputRef}
              type="file"
              accept=".jhbak,.txt"
              className="hidden"
              onChange={(e) => {
                const file = e.target.files?.[0];
                if (!file) return;
                setImportConflicts([]);
                setImportFileName(file.name);
                const reader = new FileReader();
                reader.onload = () => setImportBundle(typeof reader.result === "string" ? reader.result : "");
                reader.readAsText(file);
                e.target.value = "";
              }}
            />
            <div className="flex flex-wrap items-center gap-2">
              <Button size="sm" className="min-w-0 max-w-full" onClick={() => fileInputRef.current?.click()}>
                <Upload size={12} strokeWidth={1.7} className="shrink-0" />
                <span className="truncate">{importFileName || tr("选择 .jhbak 备份文件")}</span>
              </Button>
              {importBundle && <Pill tone="ok">{tr("已就绪")}</Pill>}
            </div>
            <Input
              type="password"
              value={importPw}
              onChange={(e) => setImportPw(e.target.value)}
              autoComplete="new-password"
              placeholder={tr("输入备份加密密码")}
            />
            <div className="flex justify-end">
              <Button
                size="sm"
                variant={importMode === "replace" ? "danger" : "primary"}
                disabled={importing || !importBundle.trim() || importPw.length < 8}
                onClick={() => void doImportBackup()}
              >
                {importing ? tr("正在校验恢复…") : tr("开始恢复")}
              </Button>
            </div>
          </div>
        </div>
        {importConflicts.length > 0 && (() => {
          const hasNonDualConflict = importConflicts.some(
            (c) =>
              c.kind === "mail_site_usage" ||
              c.reason === "state_conflict" ||
              c.reason === "active_usage_exists",
          );
          return (
            <div className="mt-2.5 rounded-lg border border-amber/35 bg-amber/8 p-2.5 text-[10.5px]" data-backup-conflicts>
              <div className="mb-1.5 flex items-center justify-between gap-2">
                <span className="font-medium text-amber">
                  {hasNonDualConflict
                    ? tr("合并冲突明细（共 {0} 项，请逐项核对处理结果）", importConflicts.length)
                    : tr("合并冲突明细（共 {0} 项，已同时保留双版本）", importConflicts.length)}
                </span>
                <Button size="sm" onClick={() => setImportConflicts([])}>
                  {tr("收起")}
                </Button>
              </div>
              <ul className="max-h-36 space-y-1 overflow-auto font-mono text-[10px] text-tx2">
                {importConflicts.map((c, idx) => (
                  <li key={`${c.kind}-${c.restored_id || c.original_id}-${idx}`} className="truncate">
                    [{c.kind}] {c.site ? `${c.site} · ` : ""}
                    {c.title || c.original_id}
                    {c.restored_id ? ` (${c.existing_id} / ${c.restored_id})` : ` (${tr("保留本地记录")})`}
                  </li>
                ))}
              </ul>
            </div>
          );
        })()}
      </Panel>
      {confirmNode}
    </div>
  );
}
