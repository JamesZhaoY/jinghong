import { memo, useEffect, useLayoutEffect, useRef } from "react";
import { tr } from "@/i18n";
import { viewerUrl, type VncQuality, type VncScaleMode } from "@/lib/novnc";

export type VncConnState = "connecting" | "connected" | "disconnected";

export const LiveDesktop = memo(function LiveDesktop({
  sessionId,
  scaleMode = "fit",
  quality = "balanced",
  reconnectSeq = 0,
  onStateChange,
}: {
  sessionId: string;
  scaleMode?: VncScaleMode;
  quality?: VncQuality;
  reconnectSeq?: number;
  onStateChange?: (state: VncConnState) => void;
}) {
  const frameRef = useRef<HTMLIFrameElement>(null);
  const viewerScale: "fit" | "native" = scaleMode === "native" ? "native" : "fit";
  // Capture initial quality & scale per sessionId so switching modes uses live postMessage
  // without changing iframe `src` (avoiding a full VNC reconnect).
  const initialRef = useRef<{ sessionId: string; quality: VncQuality; scale: "fit" | "native" }>({
    sessionId,
    quality,
    scale: viewerScale,
  });
  if (initialRef.current.sessionId !== sessionId) {
    initialRef.current = { sessionId, quality, scale: viewerScale };
  }
  const latestQualityRef = useRef<VncQuality>(quality);
  latestQualityRef.current = quality;
  const latestViewerScaleRef = useRef<"fit" | "native">(viewerScale);
  latestViewerScaleRef.current = viewerScale;
  const onStateChangeRef = useRef(onStateChange);
  onStateChangeRef.current = onStateChange;

  useEffect(() => {
    onStateChangeRef.current?.("connecting");
    const frame = frameRef.current;
    if (!frame) return;
    const syncViewerPrefs = () => {
      try {
        if (!frame.contentWindow || new URL(frame.src).origin !== window.location.origin) return;
        frame.contentWindow.postMessage(
          { type: "setQuality", quality: latestQualityRef.current },
          window.location.origin,
        );
        frame.contentWindow.postMessage(
          { type: "setScaleMode", mode: latestViewerScaleRef.current },
          window.location.origin,
        );
      } catch {
        /* ignore cross-origin demo frame */
      }
    };
    const onMessage = (event: MessageEvent) => {
      if (event.source !== frame.contentWindow || event.origin !== window.location.origin) return;
      if (event.data?.source === "autowb_novnc" && event.data.type === "novnc_state") {
        const st = event.data.state;
        if (st === "connecting" || st === "connected" || st === "disconnected") {
          onStateChangeRef.current?.(st);
        }
        if (st === "connected") {
          syncViewerPrefs();
        }
      }
    };
    window.addEventListener("message", onMessage);
    return () => window.removeEventListener("message", onMessage);
  }, [sessionId]);

  useEffect(() => {
    if (!reconnectSeq) return;
    const frame = frameRef.current;
    if (!frame?.contentWindow) return;
    try {
      if (new URL(frame.src).origin !== window.location.origin) return;
      onStateChangeRef.current?.("connecting");
      frame.contentWindow.postMessage({ type: "reconnect" }, window.location.origin);
    } catch {
      /* ignore cross-origin demo frame */
    }
  }, [reconnectSeq]);

  useEffect(() => {
    const frame = frameRef.current;
    if (!frame?.contentWindow) return;
    try {
      if (new URL(frame.src).origin !== window.location.origin) return;
      frame.contentWindow.postMessage({ type: "setQuality", quality }, window.location.origin);
    } catch {
      /* ignore cross-origin demo frame */
    }
  }, [quality, sessionId]);

  useEffect(() => {
    const frame = frameRef.current;
    if (!frame?.contentWindow) return;
    try {
      if (new URL(frame.src).origin !== window.location.origin) return;
      frame.contentWindow.postMessage({ type: "setScaleMode", mode: viewerScale }, window.location.origin);
    } catch {
      /* ignore cross-origin demo frame */
    }
  }, [viewerScale, sessionId]);

  const fill = scaleMode === "fill";

  useLayoutEffect(() => {
    const frame = frameRef.current;
    const pane = frame?.parentElement;
    if (!frame || !pane || !fill || new URL(frame.src).origin !== window.location.origin) return;

    let canvas: HTMLCanvasElement | null = null;
    let resizeRaf: number | null = null;
    const reset = () => {
      canvas = null;
      if (resizeRaf !== null) {
        window.cancelAnimationFrame(resizeRaf);
        resizeRaf = null;
      }
      frame.style.removeProperty("width");
      frame.style.removeProperty("height");
      frame.style.removeProperty("transform");
    };
    const applyResize = () => {
      resizeRaf = null;
      const rect = pane.getBoundingClientRect();
      if (!canvas?.width || !canvas.height || rect.width <= 0 || rect.height <= 0) return;
      const { width, height } = canvas;
      frame.style.width = `${width}px`;
      frame.style.height = `${height}px`;
      frame.style.transform = `scale(${rect.width / width}, ${rect.height / height})`;
    };
    const resize = () => {
      if (resizeRaf !== null) return;
      resizeRaf = window.requestAnimationFrame(applyResize);
    };
    const paneObserver = new ResizeObserver(resize);
    const canvasObserver = new MutationObserver(resize);

    const attach = () => {
      canvasObserver.disconnect();
      reset();
      const doc = frame.contentDocument;
      if (!doc?.querySelector("#banner.hidden")) return;
      canvas = doc.querySelector("#screen canvas");
      if (!canvas) return;
      canvasObserver.observe(canvas, { attributeFilter: ["width", "height"] });
      resize();
    };
    const onState = (event: MessageEvent) => {
      if (event.source !== frame.contentWindow || event.origin !== window.location.origin) return;
      if (event.data?.source === "autowb_novnc" && event.data.type === "novnc_state") attach();
    };

    paneObserver.observe(pane);
    frame.addEventListener("load", attach);
    window.addEventListener("message", onState);
    attach();
    return () => {
      paneObserver.disconnect();
      canvasObserver.disconnect();
      frame.removeEventListener("load", attach);
      window.removeEventListener("message", onState);
      reset();
    };
  }, [fill, sessionId]);

  return (
    <iframe
      ref={frameRef}
      title={tr("Camoucat 实时画面")}
      src={viewerUrl(sessionId, { quality: initialRef.current.quality, scale: initialRef.current.scale })}
      className="absolute inset-0 block h-full w-full origin-top-left border-0"
      allow="clipboard-read; clipboard-write"
    />
  );
});
