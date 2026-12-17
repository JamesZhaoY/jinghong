export type VncQuality = "smooth" | "balanced" | "hd";

export function viewerUrl(
  sessionId: string,
  opts: { autoconnect?: boolean; quality?: VncQuality } = {},
) {
  const qs = new URLSearchParams({ session_id: sessionId });
  if (opts.autoconnect) qs.set("autoconnect", "1");
  if (opts.quality) qs.set("quality", opts.quality);
  const demo = (window as any).__DEMO_VNC__;
  if (typeof demo === "string") return demo;
  return `/novnc/viewer.html?${qs.toString()}`;
}
