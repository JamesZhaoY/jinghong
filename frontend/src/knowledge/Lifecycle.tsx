import { useEffect, useState } from "react";
import { CalendarCheck2 } from "lucide-react";
import { Dialog } from "@/components/ui/Dialog";
import { Button, Input, Pill, Select } from "@/components/ui/primitives";
import { bilingual as bi } from "@/i18n/locale";
import { ApiError, put } from "@/lib/api";
import { fmtDay } from "@/lib/format";
import type { DocEntry } from "@/lib/types";
import { toast } from "@/stores/toast";

export interface Lifecycle {
  id: string;
  version: number;
  updated_at: number;
  revision: number;
  status: string;
  applicability: string;
  verified_at: number;
  review_at: number;
  expires_at: number;
  tracked: boolean;
}

export function lifecycleOptions() {
  return [
    { value: "unmanaged", label: bi("未设置", "Unmanaged") },
    { value: "draft", label: bi("草稿", "Draft") },
    { value: "pending", label: bi("待审核", "Pending") },
    { value: "verified", label: bi("已验证", "Verified") },
    { value: "review_due", label: bi("待复核", "Review due") },
    { value: "expired", label: bi("已过期", "Expired") },
    { value: "archived", label: bi("已归档", "Archived") },
  ];
}

function dateField(epoch: number) {
  if (!epoch) return "";
  const date = new Date(epoch * 1000);
  return new Date(date.getTime() - date.getTimezoneOffset() * 60000).toISOString().slice(0, 10);
}

function toEpoch(date: string) {
  return date ? new Date(date + "T00:00:00").getTime() / 1000 : 0;
}

export function StatusPill({ item }: { item: Lifecycle }) {
  const status = item.tracked ? item.status : "unmanaged";
  const tone = status === "expired" ? "err" : status === "review_due" ? "warn" : status === "verified" ? "ok" : "idle";
  return <Pill tone={tone} className="h-4 px-1 text-[9.5px]">{lifecycleOptions().find((entry) => entry.value === status)?.label}</Pill>;
}

export function DocumentLifecycle({ item, document, onSaved }: {
  item: Lifecycle;
  document: DocEntry;
  onSaved: (item: Lifecycle) => void;
}) {
  const [open, setOpen] = useState(false);
  const [saving, setSaving] = useState(false);
  const [status, setStatus] = useState(item.status);
  const [versionRange, setVersionRange] = useState(item.applicability);
  const [review, setReview] = useState(dateField(item.review_at));
  const [expires, setExpires] = useState(dateField(item.expires_at));
  const changed = document.version !== item.version || document.updated_at !== item.updated_at;
  useEffect(() => {
    setOpen(false);
  }, [item.id, item.revision]);

  function edit() {
    setStatus(item.status);
    setVersionRange(item.applicability);
    setReview(dateField(item.review_at));
    setExpires(dateField(item.expires_at));
    setOpen(true);
  }

  async function save() {
    setSaving(true);
    try {
      const updated = await put<Lifecycle>("/api/knowledge/documents/" + encodeURIComponent(item.id), {
        version: document.version,
        updated_at: document.updated_at,
        revision: item.revision,
        status,
        applicability: versionRange,
        review_at: toEpoch(review),
        expires_at: toEpoch(expires),
      });
      onSaved(updated);
      setOpen(false);
      toast(bi("已更新文档状态", "Document status updated"));
    } catch (err) {
      toast(err instanceof ApiError ? err.detail : bi("无法保存", "Save failed"), true);
    } finally {
      setSaving(false);
    }
  }

  return (
    <div className="mb-2 flex flex-wrap items-center gap-2 text-[10.5px] text-tx3">
      <StatusPill item={item} />
      {item.applicability && <span className="max-w-48 truncate" title={item.applicability}>{item.applicability}</span>}
      {item.verified_at > 0 && <span>{bi("上次验证 ", "Verified ")}{fmtDay(item.verified_at)}</span>}
      {item.review_at > 0 && <span>{bi("复核 ", "Review ")}{dateField(item.review_at)}</span>}
      {item.expires_at > 0 && <span>{bi("到期 ", "Expires ")}{dateField(item.expires_at)}</span>}
      {changed && <span className="text-amber">{bi("请刷新后复核", "Refresh to review")}</span>}
      <Button size="sm" variant="ghost" className="ml-auto" disabled={changed} onClick={edit}>
        <CalendarCheck2 size={13} strokeWidth={1.7} />{bi("生命周期", "Lifecycle")}
      </Button>
      <Dialog open={open} onClose={saving ? undefined : () => setOpen(false)} title={bi("文档生命周期", "Document lifecycle")}
        description={document.title + " · v" + document.version}
        footer={<>
          <Button disabled={saving} onClick={() => setOpen(false)}>{bi("取消", "Cancel")}</Button>
          <Button variant="primary" disabled={saving || changed} onClick={save}>{status === "verified" ? bi("确认已核验", "Mark verified") : bi("保存", "Save")}</Button>
        </>}>
        <div className="grid gap-3 text-[11.5px] text-tx2">
          <Select value={status} onChange={setStatus} ariaLabel={bi("文档状态", "Document status")} options={lifecycleOptions().slice(1)} />
          <label className="grid gap-1">{bi("适用版本或环境", "Versions or environments")}<Input value={versionRange} onChange={(event) => setVersionRange(event.target.value)} maxLength={120} placeholder="v2.0 – v2.5" /></label>
          <div className="grid gap-2 sm:grid-cols-2">
            <label className="grid gap-1">{bi("复核日期", "Review date")}<Input type="date" value={review} onChange={(event) => setReview(event.target.value)} /></label>
            <label className="grid gap-1">{bi("过期日期", "Expiry date")}<Input type="date" value={expires} onChange={(event) => setExpires(event.target.value)} /></label>
          </div>
          <p className="leading-relaxed text-tx3">{bi("启用后，仅已验证且未到期的文档参与自动检索。内容修改后需复核；日期按本地零点生效。", "Only verified, current documents are used for automatic retrieval once managed. Edits require review. Dates start at local midnight.")}</p>
        </div>
      </Dialog>
    </div>
  );
}
