import { tr } from "@/i18n";
import { useCallback, useEffect, useState } from "react";
import { AlertTriangle, ExternalLink, Pencil, Plus, ShieldCheck, Tag, Trash2 } from "lucide-react";
import { Button, Checkbox, EmptyState, IconButton, Input, Pill, Select } from "@/components/ui/primitives";
import { Dialog, useConfirm } from "@/components/ui/Dialog";
import { toast } from "@/stores/toast";
import { useUi } from "@/stores/ui";
import { fmtDay, fmtTime } from "@/lib/format";
import {
  batchUpdateAccountTags,
  createMailTag,
  deleteMailTag,
  loadAccountSiteUsages,
  reportSiteUsageStatus,
  setAccountTags,
  updateMailTag,
  type MailAccountRow,
  type MailSiteUsageRow,
  type MailSiteUsageStatus,
  type MailTag,
  type MailTagColor,
  type MailUsageSummary,
} from "./mailApi";

export const TAG_COLOR_OPTIONS: Array<{ value: MailTagColor; label: () => string; chipClass: string; dotClass: string }> = [
  { value: "slate", label: () => tr("灰"), chipClass: "border-line-strong bg-elev text-tx2", dotClass: "bg-tx3" },
  { value: "blue", label: () => tr("蓝"), chipClass: "border-accent/35 bg-accent/12 text-accent", dotClass: "bg-accent" },
  { value: "teal", label: () => tr("青"), chipClass: "border-teal/35 bg-teal/12 text-teal", dotClass: "bg-teal" },
  {
    value: "emerald",
    label: () => tr("绿"),
    chipClass: "border-[color-mix(in_srgb,var(--tag-emerald)_38%,transparent)] bg-[color-mix(in_srgb,var(--tag-emerald)_12%,transparent)] text-[color:var(--tag-emerald)]",
    dotClass: "bg-[var(--tag-emerald)]",
  },
  { value: "amber", label: () => tr("黄"), chipClass: "border-amber/40 bg-amber/12 text-amber", dotClass: "bg-amber" },
  {
    value: "orange",
    label: () => tr("橙"),
    chipClass: "border-[color-mix(in_srgb,var(--tag-orange)_38%,transparent)] bg-[color-mix(in_srgb,var(--tag-orange)_12%,transparent)] text-[color:var(--tag-orange)]",
    dotClass: "bg-[var(--tag-orange)]",
  },
  { value: "rose", label: () => tr("红"), chipClass: "border-danger/40 bg-danger/12 text-danger", dotClass: "bg-danger" },
  {
    value: "violet",
    label: () => tr("紫"),
    chipClass: "border-[color-mix(in_srgb,var(--tag-violet)_38%,transparent)] bg-[color-mix(in_srgb,var(--tag-violet)_12%,transparent)] text-[color:var(--tag-violet)]",
    dotClass: "bg-[var(--tag-violet)]",
  },
];

export function tagColorStyle(color: string) {
  return TAG_COLOR_OPTIONS.find((opt) => opt.value === color) ?? TAG_COLOR_OPTIONS[0];
}

export function TagChip({ tag, onRemove }: { tag: MailTag; onRemove?: () => void }) {
  const st = tagColorStyle(tag.color);
  return (
    <span
      className={`inline-flex max-w-full items-center gap-1 rounded-md border px-1.5 py-0.5 text-[9.5px] font-medium leading-none ${st.chipClass}`}
      title={tag.is_system ? tr("系统预设标签（管理用途，非注册状态）") : tr("自定义标签（管理用途，非注册状态）")}
    >
      <span className={`h-1.5 w-1.5 flex-none rounded-full ${st.dotClass}`} aria-hidden="true" />
      <span className="truncate">{tag.name}</span>
      {onRemove && (
        <button
          type="button"
          onClick={(e) => {
            e.stopPropagation();
            onRemove();
          }}
          className="ml-0.5 inline-grid h-4 w-4 place-items-center rounded opacity-75 hover:bg-tx/10 hover:opacity-100"
          aria-label={tr("移除标签 {0}", tag.name)}
        >
          ×
        </button>
      )}
    </span>
  );
}

function usageStatusLabel(status: MailSiteUsageStatus): string {
  switch (status) {
    case "registered":
      return tr("已注册");
    case "reserved":
      return tr("预留中");
    case "unknown":
      return tr("待核实");
    case "failed":
      return tr("已失败");
  }
}

function usageStatusTone(status: MailSiteUsageStatus): "ok" | "warn" | "err" | "idle" | "accent" {
  switch (status) {
    case "registered":
      return "ok";
    case "reserved":
      return "accent";
    case "unknown":
      return "warn";
    case "failed":
      return "idle";
  }
}

export function UsageSummaryCell({
  summary,
  onClick,
}: {
  summary?: MailUsageSummary;
  onClick: () => void;
}) {
  const total = summary?.total ?? 0;
  if (!total) {
    return (
      <button
        type="button"
        onClick={onClick}
        className="text-left text-[10px] text-tx3 hover:text-tx hover:underline"
      >
        {tr("无占用记录")}
      </button>
    );
  }
  const reg = summary?.registered ?? 0;
  const res = summary?.reserved ?? 0;
  const unk = summary?.unknown ?? 0;
  const fail = summary?.failed ?? 0;
  return (
    <button
      type="button"
      onClick={onClick}
      className="flex flex-wrap items-center gap-1 rounded px-1 py-0.5 text-left transition-colors hover:bg-accent/8"
      title={tr("查看系统维护的站点注册占用记录")}
    >
      {reg > 0 && <Pill tone="ok">{tr("已注册 {0}", reg)}</Pill>}
      {res > 0 && <Pill tone="accent">{tr("预留 {0}", res)}</Pill>}
      {unk > 0 && <Pill tone="warn">{tr("待核实 {0}", unk)}</Pill>}
      {fail > 0 && !reg && !res && !unk && <Pill tone="idle">{tr("失败 {0}", fail)}</Pill>}
    </button>
  );
}

export function TagManagerDialog({
  open,
  onClose,
  tags,
  onChanged,
}: {
  open: boolean;
  onClose: () => void;
  tags: MailTag[];
  onChanged: () => Promise<void>;
}) {
  const [newName, setNewName] = useState("");
  const [newColor, setNewColor] = useState<MailTagColor>("blue");
  const [editingId, setEditingId] = useState("");
  const [editName, setEditName] = useState("");
  const [editColor, setEditColor] = useState<MailTagColor>("slate");
  const [busy, setBusy] = useState(false);
  const [errMsg, setErrMsg] = useState("");
  const { confirm, confirmNode } = useConfirm();

  useEffect(() => {
    if (!open) {
      setEditingId("");
      setErrMsg("");
    }
  }, [open]);

  async function doCreate() {
    setErrMsg("");
    if (!newName.trim()) {
      setErrMsg(tr("请输入标签名称"));
      return;
    }
    setBusy(true);
    try {
      await createMailTag({ name: newName.trim(), color: newColor });
      setNewName("");
      toast(tr("已创建标签"));
      await onChanged();
    } catch (err) {
      setErrMsg(err instanceof Error ? err.message : tr("创建标签失败"));
    } finally {
      setBusy(false);
    }
  }

  async function doSaveEdit(tag: MailTag) {
    setErrMsg("");
    setBusy(true);
    try {
      await updateMailTag(tag.id, {
        name: tag.is_system ? undefined : editName.trim(),
        color: editColor,
      });
      setEditingId("");
      toast(tr("已更新标签"));
      await onChanged();
    } catch (err) {
      setErrMsg(err instanceof Error ? err.message : tr("更新标签失败"));
    } finally {
      setBusy(false);
    }
  }

  async function doDelete(tag: MailTag) {
    const ok = await confirm({
      title: tr("删除标签「{0}」？", tag.name),
      text: tr("仅会移除该标签与邮箱之间的关联（当前 {0} 个邮箱），不会删除邮箱或解除任何站点注册占用。", tag.account_count ?? 0),
      okText: tr("删除标签"),
      tone: "danger",
    });
    if (!ok) return;
    setBusy(true);
    setErrMsg("");
    try {
      await deleteMailTag(tag.id);
      toast(tr("已删除标签"));
      await onChanged();
    } catch (err) {
      setErrMsg(err instanceof Error ? err.message : tr("删除标签失败"));
    } finally {
      setBusy(false);
    }
  }

  return (
    <>
      <Dialog
        open={open}
        onClose={() => !busy && onClose()}
        title={tr("管理邮箱标签")}
        description={tr("标签仅用于用户分类与筛选辅助；站点注册防重复由系统独立记录，删除标签不会解除占用。")}
        footer={
          <Button size="sm" onClick={onClose} disabled={busy}>
            {tr("完成")}
          </Button>
        }
      >
        <div className="mt-3 flex flex-col gap-3">
          <div className="flex flex-wrap items-center gap-2 rounded-md border border-line bg-bg/50 p-2">
            <Input
              value={newName}
              onChange={(e) => setNewName(e.target.value)}
              placeholder={tr("新标签名称（最多 40 字）")}
              className="h-7 min-w-[140px] flex-1"
              maxLength={40}
              onKeyDown={(e) => {
                if (e.nativeEvent.isComposing || e.keyCode === 229) return;
                if (e.key === "Enter") {
                  e.preventDefault();
                  void doCreate();
                }
              }}
            />
            <Select
              ariaLabel={tr("选择标签颜色")}
              value={newColor}
              onChange={(value) => setNewColor(value as MailTagColor)}
              options={TAG_COLOR_OPTIONS.map((option) => ({ value: option.value, label: option.label() }))}
              searchable={false}
              size="sm"
              className="w-[94px]"
            />
            <Button size="sm" variant="primary" disabled={busy} onClick={() => void doCreate()}>
              <Plus size={12} strokeWidth={1.8} />
              {tr("新建")}
            </Button>
          </div>

          {errMsg && (
            <div className="rounded-md border border-danger/35 bg-danger/10 px-2.5 py-1.5 text-[11px] text-danger">
              {errMsg}
            </div>
          )}

          <div className="max-h-[300px] divide-y divide-line overflow-y-auto rounded-md border border-line">
            {tags.map((tag) => {
              const isEditing = editingId === tag.id;
              return (
                <div key={tag.id} className="flex flex-wrap items-center gap-2 px-2.5 py-2">
                  {isEditing ? (
                    <>
                      <Input
                        value={editName}
                        disabled={tag.is_system}
                        onChange={(e) => setEditName(e.target.value)}
                        onKeyDown={(e) => {
                          if (e.nativeEvent.isComposing || e.keyCode === 229) return;
                          if (e.key === "Enter") {
                            e.preventDefault();
                            void doSaveEdit(tag);
                          }
                        }}
                        className="h-7 min-w-[120px] flex-1"
                        maxLength={40}
                      />
                      <Select
                        ariaLabel={tr("修改标签颜色")}
                        value={editColor}
                        onChange={(value) => setEditColor(value as MailTagColor)}
                        options={TAG_COLOR_OPTIONS.map((option) => ({ value: option.value, label: option.label() }))}
                        searchable={false}
                        size="sm"
                        className="w-[94px]"
                      />
                      <Button size="sm" variant="primary" disabled={busy} onClick={() => void doSaveEdit(tag)}>
                        {tr("保存")}
                      </Button>
                      <Button size="sm" disabled={busy} onClick={() => setEditingId("")}>
                        {tr("取消")}
                      </Button>
                    </>
                  ) : (
                    <>
                      <TagChip tag={tag} />
                      {tag.is_system && (
                        <span className="text-[9.5px] text-tx3">{tr("预设")}</span>
                      )}
                      <span className="ml-auto font-mono text-[10px] text-tx3">
                        {tr("{0} 个邮箱", tag.account_count ?? 0)}
                      </span>
                      <IconButton
                        label={tr("编辑标签 {0}", tag.name)}
                        onClick={() => {
                          setEditingId(tag.id);
                          setEditName(tag.name);
                          setEditColor(tag.color);
                          setErrMsg("");
                        }}
                      >
                        <Pencil size={12} strokeWidth={1.7} />
                      </IconButton>
                      <IconButton
                        label={tr("删除标签 {0}", tag.name)}
                        onClick={() => void doDelete(tag)}
                        className="hover:bg-danger/12 hover:text-danger"
                      >
                        <Trash2 size={12} strokeWidth={1.7} />
                      </IconButton>
                    </>
                  )}
                </div>
              );
            })}
            {!tags.length && (
              <div className="py-5 text-center text-[11px] text-tx3">{tr("暂无标签")}</div>
            )}
          </div>
          <p className="text-[10px] leading-relaxed text-tx3">
            {tr("分配优先级说明：「暂停使用」高于「优先使用」，带有「暂停使用」的邮箱不会参与自动池分配。")}
          </p>
        </div>
      </Dialog>
      {confirmNode}
    </>
  );
}

export function AccountTagsDialog({
  account,
  allTags,
  onClose,
  onSaved,
}: {
  account: MailAccountRow | null;
  allTags: MailTag[];
  onClose: () => void;
  onSaved: () => Promise<void>;
}) {
  const [selectedIds, setSelectedIds] = useState<string[]>([]);
  const [saving, setSaving] = useState(false);
  const [errMsg, setErrMsg] = useState("");

  useEffect(() => {
    if (account) {
      setSelectedIds((account.tags ?? []).map((t) => t.id));
      setErrMsg("");
    }
  }, [account]);

  function toggle(id: string) {
    setSelectedIds((prev) => (prev.includes(id) ? prev.filter((x) => x !== id) : [...prev, id]));
  }

  async function doSave() {
    if (!account) return;
    setSaving(true);
    setErrMsg("");
    try {
      await setAccountTags(account.email, selectedIds);
      toast(tr("已更新邮箱标签"));
      await onSaved();
      onClose();
    } catch (err) {
      setErrMsg(err instanceof Error ? err.message : tr("保存标签失败"));
    } finally {
      setSaving(false);
    }
  }

  return (
    <Dialog
      open={Boolean(account)}
      onClose={() => !saving && onClose()}
      title={tr("编辑标签 · {0}", account?.email ?? "")}
      description={tr("勾选此邮箱要关联的标签。备注 label 字段不会被修改，站点注册状态也不受标签影响。")}
      footer={
        <>
          <Button size="sm" disabled={saving} onClick={onClose}>
            {tr("取消")}
          </Button>
          <Button size="sm" variant="primary" disabled={saving} onClick={() => void doSave()}>
            {saving ? tr("保存中…") : tr("保存标签")}
          </Button>
        </>
      }
    >
      <div className="mt-3 flex flex-col gap-2">
        {errMsg && (
          <div className="rounded-md border border-danger/35 bg-danger/10 px-2.5 py-1.5 text-[11px] text-danger">
            {errMsg}
          </div>
        )}
        <div className="max-h-[260px] divide-y divide-line overflow-y-auto rounded-md border border-line">
          {allTags.map((tag) => {
            const checked = selectedIds.includes(tag.id);
            return (
              <div
                key={tag.id}
                onClick={() => toggle(tag.id)}
                className="flex cursor-pointer items-center gap-2.5 px-2.5 py-2 hover:bg-accent/6"
              >
                <Checkbox checked={checked} onChange={() => toggle(tag.id)} label={tag.name} />
                <TagChip tag={tag} />
                {tag.is_system && <span className="ml-auto text-[9.5px] text-tx3">{tr("预设")}</span>}
              </div>
            );
          })}
          {!allTags.length && (
            <div className="py-5 text-center text-[11px] text-tx3">{tr("请先新建标签")}</div>
          )}
        </div>
      </div>
    </Dialog>
  );
}

export function BatchTagsDialog({
  open,
  mode,
  emails,
  allTags,
  onClose,
  onSaved,
}: {
  open: boolean;
  mode: "add" | "remove";
  emails: string[];
  allTags: MailTag[];
  onClose: () => void;
  onSaved: () => Promise<void>;
}) {
  const [selectedIds, setSelectedIds] = useState<string[]>([]);
  const [busy, setBusy] = useState(false);
  const [errMsg, setErrMsg] = useState("");

  useEffect(() => {
    if (open) {
      setSelectedIds([]);
      setErrMsg("");
    }
  }, [open]);

  function toggle(id: string) {
    setSelectedIds((prev) => (prev.includes(id) ? prev.filter((x) => x !== id) : [...prev, id]));
  }

  async function doApply() {
    if (!selectedIds.length) {
      setErrMsg(tr("请至少选择一个标签"));
      return;
    }
    setBusy(true);
    setErrMsg("");
    try {
      const res = await batchUpdateAccountTags({
        emails,
        add_tag_ids: mode === "add" ? selectedIds : undefined,
        remove_tag_ids: mode === "remove" ? selectedIds : undefined,
      });
      toast(
        mode === "add"
          ? tr("已为 {0} 个邮箱新增 {1} 条标签关联", res.updated_emails, res.added_links)
          : tr("已从 {0} 个邮箱移除 {1} 条标签关联", res.updated_emails, res.removed_links)
      );
      await onSaved();
      onClose();
    } catch (err) {
      setErrMsg(err instanceof Error ? err.message : tr("批量更新标签失败"));
    } finally {
      setBusy(false);
    }
  }

  return (
    <Dialog
      open={open}
      onClose={() => !busy && onClose()}
      title={
        mode === "add"
          ? tr("批量添加标签（{0} 个邮箱）", emails.length)
          : tr("批量移除标签（{0} 个邮箱）", emails.length)
      }
      description={tr("批量操作为原子事务：任一邮箱或标签无效将整体回滚，不会部分写入。")}
      footer={
        <>
          <Button size="sm" disabled={busy} onClick={onClose}>
            {tr("取消")}
          </Button>
          <Button size="sm" variant={mode === "remove" ? "danger" : "primary"} disabled={busy} onClick={() => void doApply()}>
            {busy ? tr("处理中…") : mode === "add" ? tr("确认添加") : tr("确认移除")}
          </Button>
        </>
      }
    >
      <div className="mt-3 flex flex-col gap-2">
        {errMsg && (
          <div className="rounded-md border border-danger/35 bg-danger/10 px-2.5 py-1.5 text-[11px] text-danger">
            {errMsg}
          </div>
        )}
        <div className="max-h-[260px] divide-y divide-line overflow-y-auto rounded-md border border-line">
          {allTags.map((tag) => {
            const checked = selectedIds.includes(tag.id);
            return (
              <div
                key={tag.id}
                onClick={() => toggle(tag.id)}
                className="flex cursor-pointer items-center gap-2.5 px-2.5 py-2 hover:bg-accent/6"
              >
                <Checkbox checked={checked} onChange={() => toggle(tag.id)} label={tag.name} />
                <TagChip tag={tag} />
              </div>
            );
          })}
          {!allTags.length && (
            <div className="py-5 text-center text-[11px] text-tx3">{tr("暂无可选标签")}</div>
          )}
        </div>
      </div>
    </Dialog>
  );
}

export function SiteUsageDialog({
  email,
  onClose,
  onChanged,
}: {
  email: string;
  onClose: () => void;
  onChanged: () => Promise<void>;
}) {
  const [usages, setUsages] = useState<MailSiteUsageRow[]>([]);
  const [loading, setLoading] = useState(false);
  const [errMsg, setErrMsg] = useState("");
  const [busyId, setBusyId] = useState("");
  const [noteInput, setNoteInput] = useState("");
  const { confirm, confirmNode } = useConfirm();
  const openRun = useUi((state) => state.openRun);

  const loadUsages = useCallback(async () => {
    if (!email) return;
    setLoading(true);
    setErrMsg("");
    try {
      const data = await loadAccountSiteUsages(email, 100, 0);
      setUsages(Array.isArray(data.usages) ? data.usages : []);
    } catch (err) {
      setErrMsg(err instanceof Error ? err.message : tr("读取站点占用记录失败"));
    } finally {
      setLoading(false);
    }
  }, [email]);

  useEffect(() => {
    if (email) {
      setNoteInput("");
      void loadUsages();
    }
  }, [email, loadUsages]);

  async function doTransition(row: MailSiteUsageRow, nextStatus: MailSiteUsageStatus) {
    const cleanNote = noteInput.trim();
    if (row.status === "registered" && nextStatus !== "registered" && !cleanNote) {
      setErrMsg(tr("更正「已注册」终态记录时，必须先填写备注原因"));
      return;
    }
    if (nextStatus === "failed") {
      const ok = await confirm({
        title: tr("确认标记为「已失败」？"),
        text: tr(
          "仅在确认 {0} 未在 {1}（用途：{2}）建立账号时才可标记为失败。标记后原记录将保留作历史，并允许后续重试分配新记录。",
          row.email,
          row.site_key,
          row.purpose
        ),
        okText: tr("确认未注册成功"),
        tone: "danger",
      });
      if (!ok) return;
    } else if (nextStatus === "registered" && row.status !== "registered") {
      const ok = await confirm({
        title: tr("确认标记为「已注册」？"),
        text: tr("将锁定 {0} 在 {1}（用途：{2}）为已注册终态，阻止后续重复分配。", row.email, row.site_key, row.purpose),
        okText: tr("标记为已注册"),
        tone: "primary",
      });
      if (!ok) return;
    }
    setBusyId(row.id);
    setErrMsg("");
    try {
      const res = await reportSiteUsageStatus(row.id, {
        status: nextStatus,
        note: cleanNote,
        evidence: nextStatus === "failed" ? cleanNote : "",
      });
      toast(res.updated ? tr("已更新站点占用状态") : tr("状态未变化（幂等）"));
      setNoteInput("");
      await loadUsages();
      await onChanged();
    } catch (err) {
      setErrMsg(err instanceof Error ? err.message : tr("更新状态失败"));
    } finally {
      setBusyId("");
    }
  }

  const hasUnknown = usages.some((u) => u.status === "unknown");

  return (
    <>
      <Dialog
        open={Boolean(email)}
        onClose={onClose}
        title={tr("站点注册占用记录 · {0}", email)}
        description={tr("以下为系统维护的事实记录，独立于邮箱标签与临时收件租约；删除标签不会解除占用。")}
        footer={
          <Button size="sm" onClick={onClose}>
            {tr("关闭")}
          </Button>
        }
      >
        <div className="mt-3 flex flex-col gap-2.5">
          {hasUnknown && (
            <div className="flex items-start gap-2 rounded-md border border-amber/40 bg-amber/10 px-2.5 py-2 text-[10.5px] leading-relaxed text-amber">
              <AlertTriangle size={14} strokeWidth={1.8} className="mt-0.5 flex-none" />
              <span>{tr("存在「待核实」记录：结果不确定，需要人工核实。系统不会自动释放此类占用。")}</span>
            </div>
          )}

          <div className="flex items-center gap-2">
            <Input
              value={noteInput}
              onChange={(e) => setNoteInput(e.target.value)}
              placeholder={tr("可选：操作备注或核实依据（不含密码）")}
              maxLength={200}
              className="flex-1 text-[11px]"
            />
          </div>

          {errMsg && (
            <div className="rounded-md border border-danger/35 bg-danger/10 px-2.5 py-1.5 text-[11px] text-danger">
              {errMsg}
            </div>
          )}

          {loading ? (
            <div className="py-6 text-center text-[11px] text-tx3">{tr("正在读取记录…")}</div>
          ) : usages.length === 0 ? (
            <EmptyState
              icon={Tag}
              title={tr("暂无站点注册占用记录")}
              desc={tr("当通过结构化 site_key 分配此邮箱执行注册或绑定时，系统会自动生成占用记录。")}
            />
          ) : (
            <div className="max-h-[340px] divide-y divide-line overflow-y-auto rounded-md border border-line">
              {usages.map((u) => {
                const isBusy = busyId === u.id;
                return (
                  <div key={u.id} className="flex flex-col gap-1.5 px-3 py-2.5 text-[11px]">
                    <div className="flex flex-wrap items-center gap-2">
                      <ShieldCheck size={13} strokeWidth={1.7} className="flex-none text-tx3" />
                      <span className="font-mono font-medium text-tx">{u.site_key}</span>
                      <span className="rounded bg-elev px-1.5 py-0.5 font-mono text-[9.5px] text-tx2">
                        {u.purpose}
                      </span>
                      <Pill tone={usageStatusTone(u.status)}>{usageStatusLabel(u.status)}</Pill>
                      {u.run_id && (
                        <button
                          type="button"
                          onClick={() => {
                            openRun(u.run_id);
                            onClose();
                          }}
                          className="ml-auto inline-flex items-center gap-0.5 font-mono text-[10px] text-accent hover:underline"
                        >
                          {u.run_id.slice(0, 12)}
                          <ExternalLink size={10} strokeWidth={1.7} />
                        </button>
                      )}
                    </div>
                    <div className="flex flex-wrap gap-x-3 gap-y-0.5 font-mono text-[9.5px] text-tx3">
                      <span>{tr("创建")}: {fmtDay(u.created_at)} {fmtTime(u.created_at)}</span>
                      {u.registered_at ? (
                        <span>{tr("注册完成")}: {fmtDay(u.registered_at)} {fmtTime(u.registered_at)}</span>
                      ) : null}
                    </div>
                    {(u.note || u.evidence) && (
                      <div className="rounded bg-bg/60 px-2 py-1 text-[10px] text-tx2">
                        {u.note || u.evidence}
                      </div>
                    )}
                    <div className="flex flex-wrap justify-end gap-1.5 pt-0.5">
                      {u.status !== "registered" && (
                        <Button size="sm" disabled={isBusy} onClick={() => void doTransition(u, "registered")}>
                          {tr("标记已注册")}
                        </Button>
                      )}
                      {u.status !== "unknown" && u.status !== "failed" && (
                        <Button size="sm" disabled={isBusy} onClick={() => void doTransition(u, "unknown")}>
                          {tr("标记待核实")}
                        </Button>
                      )}
                      {u.status !== "failed" && (
                        <Button size="sm" variant="danger" disabled={isBusy} onClick={() => void doTransition(u, "failed")}>
                          {tr("标记明确失败")}
                        </Button>
                      )}
                    </div>
                  </div>
                );
              })}
            </div>
          )}
        </div>
      </Dialog>
      {confirmNode}
    </>
  );
}

export function TagFilterBar({
  allTags,
  selectedTagIds,
  onToggleTag,
  onClear,
  onOpenManager,
}: {
  allTags: MailTag[];
  selectedTagIds: string[];
  onToggleTag: (tagId: string) => void;
  onClear: () => void;
  onOpenManager: () => void;
}) {
  return (
    <div className="flex flex-wrap items-center gap-1.5">
      <span className="inline-flex items-center gap-1 text-[10px] text-tx3">
        <Tag size={11} strokeWidth={1.7} />
        {tr("标签筛选")}:
      </span>
      {allTags.map((tag) => {
        const active = selectedTagIds.includes(tag.id);
        const st = tagColorStyle(tag.color);
        return (
          <button
            key={tag.id}
            type="button"
            aria-pressed={active}
            onClick={() => onToggleTag(tag.id)}
            className={`inline-flex items-center gap-1 rounded-md border px-1.5 py-0.5 text-[10px] transition-colors ${
              active ? `${st.chipClass} ring-1 ring-accent/50` : "border-line bg-panel text-tx3 hover:bg-accent/6 hover:text-tx2"
            }`}
          >
            <span className={`h-1.5 w-1.5 rounded-full ${st.dotClass}`} aria-hidden="true" />
            <span>{tag.name}</span>
          </button>
        );
      })}
      {selectedTagIds.length > 0 && (
        <button
          type="button"
          onClick={onClear}
          className="px-1 text-[10px] text-accent hover:underline"
        >
          {tr("清除筛选")}
        </button>
      )}
      <Button size="sm" onClick={onOpenManager} className="ml-auto">
        <Tag size={11} strokeWidth={1.7} />
        {tr("管理标签")}
      </Button>
    </div>
  );
}
