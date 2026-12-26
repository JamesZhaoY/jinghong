import { memo, useEffect, useLayoutEffect, useRef, useState } from "react";
import { tr } from "@/i18n";
import { viewerUrl, type VncQuality, type VncScaleMode } from "@/lib/novnc";

export type VncConnState = "connecting" | "connected" | "disconnected";

function isSameOriginFrame(frame: HTMLIFrameElement | null): frame is HTMLIFrameElement {
  if (!frame?.contentWindow || !frame.src) return false;
  try {
    return new URL(frame.src, window.location.href).origin === window.location.origin;
  } catch {
    return false;
  }
}

export const LiveDesktop = memo(function LiveDesktop({
  sessionId,
  scaleMode = "fit",
  quality = "balanced",
  embedded = true,
  viewOnly = false,
  reconnectSeq = 0,
  clipboardToggleSeq = 0,
  focusSeq = 0,
  onStateChange,
  onClipboardChange,
}: {
  sessionId: string;
  scaleMode?: VncScaleMode;
  quality?: VncQuality;
  embedded?: boolean;
  viewOnly?: boolean;
  reconnectSeq?: number;
  clipboardToggleSeq?: number;
  focusSeq?: number;
  onStateChange?: (state: VncConnState) => void;
  onClipboardChange?: (open: boolean) => void;
}) {
  const frameRef = useRef<HTMLIFrameElement>(null);
  const [clipboardOpen, setClipboardOpen] = useState(false);
  const viewerScale: "fit" | "native" = scaleMode === "native" ? "native" : "fit";
  // Capture initial params per sessionId so live changes (quality, scale, viewOnly) use
  // postMessage without changing iframe `src` (avoiding a full VNC reconnect).
  const initialRef = useRef<{
    sessionId: string;
    quality: VncQuality;
    scale: "fit" | "native";
    embedded: boolean;
    viewOnly: boolean;
  }>({
    sessionId,
    quality,
    scale: viewerScale,
    embedded,
    viewOnly,
  });
  if (initialRef.current.sessionId !== sessionId) {
    initialRef.current = { sessionId, quality, scale: viewerScale, embedded, viewOnly };
  }
  const latestQualityRef = useRef<VncQuality>(quality);
  latestQualityRef.current = quality;
  const latestViewerScaleRef = useRef<"fit" | "native">(viewerScale);
  latestViewerScaleRef.current = viewerScale;
  const latestViewOnlyRef = useRef<boolean>(viewOnly);
  latestViewOnlyRef.current = viewOnly;
  const onStateChangeRef = useRef(onStateChange);
  onStateChangeRef.current = onStateChange;
  const onClipboardChangeRef = useRef(onClipboardChange);
  onClipboardChangeRef.current = onClipboardChange;

  // Initialize handled seq refs to the mount-time values so switching sessions (remounting
  // with an already-incremented seq counter) never fires spurious reconnect/toggle commands.
  const lastReconnectSeqRef = useRef(reconnectSeq);
  const lastClipboardSeqRef = useRef(clipboardToggleSeq);
  const lastFocusSeqRef = useRef(focusSeq);

  useEffect(() => {
    onStateChangeRef.current?.("connecting");
    setClipboardOpen(false);
    onClipboardChangeRef.current?.(false);
    const frame = frameRef.current;
    if (!frame) return;
    const syncViewerPrefs = () => {
      try {
        if (!isSameOriginFrame(frame)) return;
        frame.contentWindow!.postMessage(
          { type: "setQuality", quality: latestQualityRef.current },
          window.location.origin,
        );
        frame.contentWindow!.postMessage(
          { type: "setScaleMode", mode: latestViewerScaleRef.current },
          window.location.origin,
        );
        frame.contentWindow!.postMessage(
          { type: "setViewOnly", viewOnly: latestViewOnlyRef.current },
          window.location.origin,
        );
      } catch {
        /* ignore cross-origin demo frame */
      }
    };
    const onMessage = (event: MessageEvent) => {
      if (event.source !== frame.contentWindow || event.origin !== window.location.origin) return;
      if (event.data?.source !== "autowb_novnc") return;
      if (event.data.type === "novnc_state") {
        const st = event.data.state;
        if (st === "connecting" || st === "connected" || st === "disconnected") {
          onStateChangeRef.current?.(st);
        }
        if (st === "connecting" || st === "connected") {
          syncViewerPrefs();
        }
      } else if (event.data.type === "clipboard_state") {
        const nextOpen = Boolean(event.data.open);
        setClipboardOpen(nextOpen);
        onClipboardChangeRef.current?.(nextOpen);
      }
    };
    frame.addEventListener("load", syncViewerPrefs);
    window.addEventListener("message", onMessage);
    return () => {
      frame.removeEventListener("load", syncViewerPrefs);
      window.removeEventListener("message", onMessage);
    };
  }, [sessionId]);

  useEffect(() => {
    if (reconnectSeq === lastReconnectSeqRef.current) return;
    lastReconnectSeqRef.current = reconnectSeq;
    const frame = frameRef.current;
    if (!isSameOriginFrame(frame)) return;
    try {
      onStateChangeRef.current?.("connecting");
      frame.contentWindow!.postMessage({ type: "reconnect" }, window.location.origin);
    } catch {
      /* ignore cross-origin demo frame */
    }
  }, [reconnectSeq]);

  useEffect(() => {
    if (clipboardToggleSeq === lastClipboardSeqRef.current) return;
    lastClipboardSeqRef.current = clipboardToggleSeq;
    const frame = frameRef.current;
    if (!isSameOriginFrame(frame)) return;
    try {
      frame.contentWindow!.postMessage({ type: "toggleClipboard" }, window.location.origin);
    } catch {
      /* ignore cross-origin demo frame */
    }
  }, [clipboardToggleSeq]);

  useEffect(() => {
    if (focusSeq === lastFocusSeqRef.current) return;
    lastFocusSeqRef.current = focusSeq;
    if (latestViewOnlyRef.current) return;
    const frame = frameRef.current;
    if (!isSameOriginFrame(frame)) return;
    try {
      frame.contentWindow!.postMessage({ type: "focus" }, window.location.origin);
    } catch {
      /* ignore cross-origin demo frame */
    }
  }, [focusSeq]);

  useEffect(() => {
    const frame = frameRef.current;
    if (!isSameOriginFrame(frame)) return;
    try {
      frame.contentWindow!.postMessage({ type: "setQuality", quality }, window.location.origin);
    } catch {
      /* ignore cross-origin demo frame */
    }
  }, [quality, sessionId]);

  useEffect(() => {
    const frame = frameRef.current;
    if (!isSameOriginFrame(frame)) return;
    try {
      frame.contentWindow!.postMessage({ type: "setScaleMode", mode: viewerScale }, window.location.origin);
    } catch {
      /* ignore cross-origin demo frame */
    }
  }, [viewerScale, sessionId]);

  useEffect(() => {
    const frame = frameRef.current;
    if (!isSameOriginFrame(frame)) return;
    try {
      frame.contentWindow!.postMessage({ type: "setViewOnly", viewOnly }, window.location.origin);
    } catch {
      /* ignore cross-origin demo frame */
    }
  }, [viewOnly, sessionId]);

  // Pause non-uniform iframe transform while the embedded clipboard popover is open so
  // the popover text and resize handle stay crisp and undistorted.
  const fill = scaleMode === "fill" && !clipboardOpen;

  useLayoutEffect(() => {
    const frame = frameRef.current;
    const pane = frame?.parentElement;
    if (!frame || !pane || !fill || !isSameOriginFrame(frame)) return;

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
      title={tr("Camoucat 内置浏览器")}
      src={viewerUrl(sessionId, {
        quality: initialRef.current.quality,
        scale: initialRef.current.scale,
        embedded: initialRef.current.embedded,
        viewOnly: initialRef.current.viewOnly,
      })}
      className="absolute inset-0 block h-full w-full origin-top-left border-0"
      allow="clipboard-read; clipboard-write"
    />
  );
});
