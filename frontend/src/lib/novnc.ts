export type VncQuality = "smooth" | "balanced" | "hd";
export type VncScaleMode = "fit" | "native" | "fill";

export function viewerUrl(
  sessionId: string,
  opts: {
    autoconnect?: boolean;
    quality?: VncQuality;
    scale?: "fit" | "native";
    embedded?: boolean;
    viewOnly?: boolean;
  } = {},
) {
  const qs = new URLSearchParams({ session_id: sessionId });
  if (opts.autoconnect) qs.set("autoconnect", "1");
  if (opts.quality) qs.set("quality", opts.quality);
  if (opts.scale) qs.set("scale", opts.scale);
  if (opts.embedded) qs.set("embedded", "1");
  if (opts.viewOnly) qs.set("view_only", "1");
  const demo = typeof window !== "undefined" ? (window as any).__DEMO_VNC__ : undefined;
  if (typeof demo === "string") return demo;
  return `/novnc/viewer.html?${qs.toString()}`;
}
