import { tr } from "@/i18n";
import { memo, useCallback, useEffect, useRef, useState } from "react";
import { Check, Copy, Eye, EyeOff } from "lucide-react";
import { IconButton } from "@/components/ui/primitives";

const HOLD_MS = 8000;

export const RevealCountdown = memo(function RevealCountdown({
  expiresAt,
  className = "font-mono text-[9.5px] text-amber tabular-nums",
}: {
  expiresAt?: number;
  className?: string;
}) {
  const [secondsLeft, setSecondsLeft] = useState(() =>
    expiresAt ? Math.max(0, Math.ceil((expiresAt - Date.now()) / 1000)) : 0
  );

  useEffect(() => {
    if (!expiresAt) return;
    const sync = () => {
      if (!document.hidden) {
        setSecondsLeft(Math.max(0, Math.ceil((expiresAt - Date.now()) / 1000)));
      }
    };
    setSecondsLeft(Math.max(0, Math.ceil((expiresAt - Date.now()) / 1000)));
    const id = window.setInterval(sync, 1000);
    document.addEventListener("visibilitychange", sync);
    return () => {
      window.clearInterval(id);
      document.removeEventListener("visibilitychange", sync);
    };
  }, [expiresAt]);

  if (!expiresAt) return null;
  return <span className={className}>{secondsLeft}s</span>;
});

export function useSecretReveal() {
  const [shown, setShown] = useState<Record<string, string>>({});
  const [expiresAt, setExpiresAt] = useState<Record<string, number>>({});
  const timers = useRef<Record<string, number>>({});

  const hide = useCallback((id: string) => {
    window.clearTimeout(timers.current[id]);
    delete timers.current[id];
    setShown((s) => {
      if (!(id in s)) return s;
      const next = { ...s };
      delete next[id];
      return next;
    });
    setExpiresAt((s) => {
      if (!(id in s)) return s;
      const next = { ...s };
      delete next[id];
      return next;
    });
  }, []);

  const show = useCallback(
    (id: string, secret: string) => {
      window.clearTimeout(timers.current[id]);
      const deadline = Date.now() + HOLD_MS;
      setShown((s) => ({ ...s, [id]: secret }));
      setExpiresAt((s) => ({ ...s, [id]: deadline }));
      timers.current[id] = window.setTimeout(() => hide(id), HOLD_MS);
    },
    [hide]
  );

  const hideAll = useCallback(() => {
    Object.keys(timers.current).forEach(hide);
  }, [hide]);

  useEffect(() => {
    const onHide = () => Object.keys(timers.current).forEach(hide);
    window.addEventListener("jh:hide-secrets", onHide);
    return () => {
      window.removeEventListener("jh:hide-secrets", onHide);
      Object.keys(timers.current).forEach((id) => {
        window.clearTimeout(timers.current[id]);
      });
    };
  }, [hide]);

  return { shown, expiresAt, show, hide, hideAll };
}

export function SecretCell({
  value,
  mask = "••••••••",
  onReveal,
  onHide,
  onCopy,
  copied = false,
  copying = false,
  secondsLeft,
  expiresAt,
  label,
}: {
  value?: string;
  mask?: string;
  onReveal: () => void;
  onHide: () => void;
  onCopy?: () => void;
  copied?: boolean;
  copying?: boolean;
  secondsLeft?: number;
  expiresAt?: number;
  label: string;
}) {
  const visible = typeof value === "string";
  return (
    <span className="inline-flex min-w-0 items-center gap-0.5">
      <code
        className="max-w-[92px] truncate font-mono text-[11px] tracking-[.1em] text-tx3"
        title={visible ? tr("正在显示明文") : tr("已隐藏")}
      >
        {visible ? value : mask}
      </code>
      <IconButton
        label={visible ? tr("立即隐藏{0}", label) : tr("显示{0}", label)}
        onClick={visible ? onHide : onReveal}
        className={visible ? "text-amber" : undefined}
      >
        {visible ? <EyeOff size={14} strokeWidth={1.7} /> : <Eye size={14} strokeWidth={1.7} />}
      </IconButton>
      {onCopy && (
        <IconButton
          label={copied ? tr("已复制") : tr("直接复制{0}（不显示明文）", label)}
          onClick={onCopy}
          disabled={copying}
          className={copied ? "text-teal" : undefined}
        >
          {copied ? <Check size={13} strokeWidth={1.9} /> : <Copy size={13} strokeWidth={1.7} />}
        </IconButton>
      )}
      {visible && (expiresAt ? (
        <RevealCountdown expiresAt={expiresAt} />
      ) : typeof secondsLeft === "number" ? (
        <span className="font-mono text-[9.5px] text-amber">{secondsLeft}s</span>
      ) : null)}
    </span>
  );
}
