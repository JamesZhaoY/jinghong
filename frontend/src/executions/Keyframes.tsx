import { useEffect, useState } from "react";
import { ImagePlus, Trash2 } from "lucide-react";
import { bilingual as t } from "@/i18n/locale";
import { Button, Select } from "@/components/ui/primitives";
import { useConfirm } from "@/components/ui/Dialog";
import { del, uploadBinary } from "@/lib/api";
import { DEMO } from "@/lib/demo";
import { toast } from "@/stores/toast";

const frameUrl = (id: string, seq: number) => "/api/executions/" + encodeURIComponent(id) + "/frames/" + seq;

async function encodeFrame(file: File) {
  if (file.size > 8 * 1024 * 1024 || !["image/png", "image/jpeg"].includes(file.type)) {
    throw new Error(t("请使用 8 MiB 内的 PNG / JPEG", "Choose a PNG or JPEG up to 8 MiB"));
  }
  const image = await createImageBitmap(file);
  try {
    const canvas = document.createElement("canvas");
    const scale = Math.min(1, 1920 / Math.max(image.width, image.height));
    canvas.width = Math.max(1, Math.round(image.width * scale));
    canvas.height = Math.max(1, Math.round(image.height * scale));
    const context = canvas.getContext("2d");
    if (!context) throw new Error(t("图片读取失败", "Image unavailable"));
    context.drawImage(image, 0, 0, canvas.width, canvas.height);
    return await new Promise<Blob>((resolve, reject) => {
      canvas.toBlob(blob => blob ? resolve(blob) : reject(new Error(t("图片处理失败", "Image conversion failed"))), "image/jpeg", 0.88);
    });
  } finally {
    image.close();
  }
}

export function Keyframe({ id, seq, frames, onChange }: {
  id: string; seq: number; frames: number[]; onChange: (next: number[]) => void;
}) {
  const [busy, setBusy] = useState(false);
  const { confirm, confirmNode } = useConfirm();
  const exists = frames.includes(seq);
  if (DEMO) return <p className="text-tx3">{t("演示站不接收截图。", "Screenshot upload is disabled in demo mode.")}</p>;
  const save = async (file?: File) => {
    const accepted = await confirm({
      title: file ? t("确认图片不含敏感信息？", "Confirm there is no sensitive data?") : t("删除此关键帧？", "Delete this frame?"),
      text: file ? t("请先遮盖个人资料与凭据。图片保存在本地，删除任务时一并清理，不发送给模型。", "Mask personal data and credentials first. Frames stay local, are removed with this run and are not sent to the model.") : "",
      tone: file ? "primary" : "danger",
    });
    if (!accepted) return;
    setBusy(true);
    try {
      const url = frameUrl(id, seq);
      if (file) await uploadBinary(url + "?confirmed=true", await encodeFrame(file), "frame.jpg");
      else await del(url);
      onChange(file ? [...frames, seq].sort((left, right) => left - right) : frames.filter(key => key !== seq));
    } catch (error) {
      toast(String(error), true);
    } finally { setBusy(false); }
  };
  return <div className="space-y-2">
    {confirmNode}
    {exists ? <>
      <img src={frameUrl(id, seq)} alt={t("关键帧", "Keyframe")} className="max-h-64 w-full rounded-md border border-line object-contain" />
      <Button size="sm" disabled={busy} onClick={() => void save()}><Trash2 size={13} />{t("删除关键帧", "Remove frame")}</Button>
    </> : <label className="relative inline-flex cursor-pointer items-center gap-2 rounded-md border border-line px-2 py-1.5 text-tx2 focus-within:ring-1 focus-within:ring-accent hover:bg-accent/10">
      <ImagePlus size={14} />{t("关联本地截图", "Attach local screenshot")}
      <input type="file" className="sr-only" disabled={busy} accept="image/png,image/jpeg" onChange={event => {
        const file = event.target.files?.[0];
        event.target.value = "";
        if (file) void save(file);
      }} />
    </label>}
  </div>;
}

async function sample(url: string) {
  const image = new Image();
  image.src = url;
  await image.decode();
  const canvas = document.createElement("canvas");
  canvas.width = 320;
  canvas.height = 180;
  const context = canvas.getContext("2d");
  if (!context) throw new Error();
  context.drawImage(image, 0, 0, canvas.width, canvas.height);
  return context.getImageData(0, 0, canvas.width, canvas.height).data;
}

type Frames = { execution_id: string; frames: number[] };

export function CompareFrames({ current, baseline }: { current: Frames; baseline: Frames }) {
  const [left, setLeft] = useState(current.frames[0]);
  const [right, setRight] = useState(baseline.frames[0]);
  const [difference, setDifference] = useState<number | null>(null);
  const first = frameUrl(current.execution_id, left);
  const second = frameUrl(baseline.execution_id, right);
  useEffect(() => {
    let live = true;
    setDifference(null);
    if (left && right) void Promise.all([sample(first), sample(second)]).then(([before, after]) => {
      let changed = 0;
      for (let offset = 0; offset < before.length; offset += 4) {
        if ([0, 1, 2].some(channel => Math.abs(before[offset + channel] - after[offset + channel]) > 24)) changed++;
      }
      if (live) setDifference(changed * 400 / before.length);
    }).catch(() => { if (live) setDifference(null); });
    return () => { live = false; };
  }, [first, second, left, right]);
  if (!left || !right) return <p className="text-tx3">{t("两轮关联关键帧后可对比画面。", "Attach a keyframe to each execution to compare visuals.")}</p>;
  const frame = (item: Frames, seq: number, set: (seq: number) => void, label: string) => <div className="min-w-0 space-y-2">
    <Select ariaLabel={label} value={String(seq)} onChange={value => set(Number(value))}
      options={item.frames.map(key => ({ value: String(key), label: label + " #" + key }))} />
    <img alt={label} src={frameUrl(item.execution_id, seq)} className="max-h-60 w-full rounded-md border border-line object-contain" />
  </div>;
  return <div className="space-y-2">
    <div className="grid gap-3 sm:grid-cols-2">
      {frame(current, left, setLeft, t("当前", "Current"))}
      {frame(baseline, right, setRight, t("基线", "Baseline"))}
    </div>
    <p className="text-tx3">{t("采样像素变化率（320×180，仅供参考）", "Sampled pixel change (320×180, indicative only)")} · {difference == null ? "—" : difference.toFixed(2) + "%"}</p>
  </div>;
}
