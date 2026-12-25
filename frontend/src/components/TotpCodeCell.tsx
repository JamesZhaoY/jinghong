import { tr } from "@/i18n";
import { useCallback, useEffect, useRef, useState } from "react";
import { Check, Clock, Copy, EyeOff, KeyRound } from "lucide-react";
import { ApiError, post } from "@/lib/api";
import { copyAsyncText, copyText } from "@/lib/format";
import { toast } from "@/stores/toast";
import { IconButton } from "@/components/ui/primitives";
import { RevealCountdown } from "@/components/SecretReveal";

interface TotpResponse {
  code: string;
  remaining_seconds: number;
  period: number;
  digits: number;
}

export interface TotpCodeCellProps {
  entryId: string;
  label: string;
  seedValue?: string;
  seedSecondsLeft?: number;
  seedExpiresAt?: number;
  onRevealSeed: () => void;
  onHideSeed: () => void;
}

function formatTotpCode(code: string): string {
  const clean = code.replace(/\s+/g, "");
  if (clean.length === 6) return `${clean.slice(0, 3)} ${clean.slice(3)}`;
  if (clean.length === 8) return `${clean.slice(0, 4)} ${clean.slice(4)}`;
  if (clean.length > 4 && clean.length % 2 === 0) {
    const half = clean.length / 2;
    return `${clean.slice(0, half)} ${clean.slice(half)}`;
  }
  return clean;
}

export function TotpCodeCell({
  entryId,
  label,
  seedValue,
  seedSecondsLeft,
  seedExpiresAt,
  onRevealSeed,
  onHideSeed,
}: TotpCodeCellProps) {
  const [code, setCode] = useState<string | null>(null);
  const [remaining, setRemaining] = useState(0);
  const [loadingCode, setLoadingCode] = useState(false);
  const [copying, setCopying] = useState(false);
  const [copied, setCopied] = useState(false);

  const tickerRef = useRef<number | null>(null);
  const expireTimerRef = useRef<number | null>(null);
  const copiedTimerRef = useRef<number | null>(null);
  const expiresAtRef = useRef(0);
  const requestSeqRef = useRef(0);
  const mountedRef = useRef(true);

  const seedVisible = typeof seedValue === "string";
  const codeVisible = !seedVisible && code !== null;

  const clearCode = useCallback(() => {
    if (tickerRef.current !== null) {
      window.clearInterval(tickerRef.current);
      tickerRef.current = null;
    }
    if (expireTimerRef.current !== null) {
      window.clearTimeout(expireTimerRef.current);
      expireTimerRef.current = null;
    }
    expiresAtRef.current = 0;
    setCode(null);
    setRemaining(0);
  }, []);

  const showCode = useCallback(
    (nextCode: string, remainingSeconds: number) => {
      clearCode();
      if (!nextCode || !Number.isFinite(remainingSeconds) || remainingSeconds <= 0) return;
      const remainingMs = remainingSeconds * 1000;
      expiresAtRef.current = Date.now() + remainingMs;
      setCode(nextCode);
      setRemaining(Math.max(1, Math.ceil(remainingSeconds)));
      tickerRef.current = window.setInterval(() => {
        const left = Math.max(0, Math.round((expiresAtRef.current - Date.now()) / 1000));
        if (left <= 0) {
          clearCode();
        } else {
          setRemaining(left);
        }
      }, 1000);
      expireTimerRef.current = window.setTimeout(() => {
        clearCode();
      }, remainingMs + 50);
    },
    [clearCode]
  );

  useEffect(() => {
    mountedRef.current = true;
    const onHideSecrets = () => {
      requestSeqRef.current += 1;
      clearCode();
    };
    window.addEventListener("jh:hide-secrets", onHideSecrets);
    return () => {
      mountedRef.current = false;
      requestSeqRef.current += 1;
      window.removeEventListener("jh:hide-secrets", onHideSecrets);
      if (tickerRef.current !== null) {
        window.clearInterval(tickerRef.current);
        tickerRef.current = null;
      }
      if (expireTimerRef.current !== null) {
        window.clearTimeout(expireTimerRef.current);
        expireTimerRef.current = null;
      }
      if (copiedTimerRef.current !== null) {
        window.clearTimeout(copiedTimerRef.current);
        copiedTimerRef.current = null;
      }
    };
  }, [clearCode]);

  useEffect(() => {
    if (seedVisible) {
      requestSeqRef.current += 1;
      clearCode();
    }
  }, [seedVisible, clearCode]);

  useEffect(() => {
    requestSeqRef.current += 1;
    clearCode();
    if (copiedTimerRef.current !== null) {
      window.clearTimeout(copiedTimerRef.current);
      copiedTimerRef.current = null;
    }
    setCopied(false);
    setLoadingCode(false);
    setCopying(false);
  }, [entryId, clearCode]);

  const toggleCode = async () => {
    if (codeVisible) {
      requestSeqRef.current += 1;
      clearCode();
      return;
    }
    if (loadingCode) return;
    if (seedVisible) onHideSeed();
    const seq = ++requestSeqRef.current;
    setLoadingCode(true);
    try {
      const data = await post<TotpResponse>(
        `/api/vault/entries/${encodeURIComponent(entryId)}/totp`,
        { confirm: true, purpose: "view" }
      );
      if (!mountedRef.current || seq !== requestSeqRef.current) return;
      const rawCode = String(data?.code ?? "").replace(/\s+/g, "");
      const secs = Number(data?.remaining_seconds ?? 0);
      if (!rawCode || !Number.isFinite(secs) || secs <= 0) {
        toast(tr("动态验证码获取失败"), true);
        return;
      }
      showCode(rawCode, secs);
    } catch (err) {
      if (!mountedRef.current || seq !== requestSeqRef.current) return;
      toast(
        err instanceof ApiError ? err.detail : err instanceof Error ? err.message : tr("动态验证码获取失败"),
        true
      );
    } finally {
      if (mountedRef.current) setLoadingCode(false);
    }
  };

  const handleCopyCode = async () => {
    if (copying) return;
    setCopying(true);
    try {
      const canReuseVisible =
        code !== null && remaining >= 2 && expiresAtRef.current - Date.now() >= 2000;
      const ok = canReuseVisible
        ? await copyText(code)
        : await copyAsyncText(async () => {
            const data = await post<TotpResponse>(
              `/api/vault/entries/${encodeURIComponent(entryId)}/totp`,
              { confirm: true, purpose: "copy" }
            );
            const rawCode = String(data?.code ?? "").replace(/\s+/g, "");
            if (!rawCode) throw new Error(tr("动态验证码获取失败"));
            return rawCode;
          });
      if (!mountedRef.current) return;
      if (!ok) {
        toast(tr("复制失败，请检查浏览器剪贴板权限"), true);
        return;
      }
      setCopied(true);
      if (copiedTimerRef.current !== null) window.clearTimeout(copiedTimerRef.current);
      copiedTimerRef.current = window.setTimeout(() => {
        copiedTimerRef.current = null;
        setCopied(false);
      }, 2000);
      toast(tr("已复制动态验证码"));
    } catch (err) {
      if (!mountedRef.current) return;
      toast(
        err instanceof ApiError ? err.detail : err instanceof Error ? err.message : tr("动态验证码获取失败"),
        true
      );
    } finally {
      if (mountedRef.current) setCopying(false);
    }
  };

  const handleToggleSeed = () => {
    if (seedVisible) {
      onHideSeed();
    } else {
      onRevealSeed();
    }
  };

  return (
    <span className="inline-flex min-w-0 max-w-full items-center gap-0.5">
      {seedVisible ? (
        <code
          className="max-w-[92px] truncate font-mono text-[11px] tracking-[.1em] text-tx3"
          title={tr("正在显示明文")}
        >
          {seedValue}
        </code>
      ) : codeVisible ? (
        <code
          className="whitespace-nowrap font-mono text-[11.5px] font-medium tracking-[.06em] tabular-nums text-tx"
          title={tr("动态验证码，剩余 {0} 秒", remaining)}
        >
          {formatTotpCode(code)}
        </code>
      ) : (
        <code
          className="whitespace-nowrap font-mono text-[11px] tracking-[.08em] text-tx3"
          title={tr("已隐藏")}
        >
          ••• •••
        </code>
      )}
      {codeVisible && (
        <span
          className={
            remaining <= 5
              ? "ml-0.5 shrink-0 font-mono text-[9.5px] font-medium tabular-nums text-amber"
              : "ml-0.5 shrink-0 font-mono text-[9.5px] tabular-nums text-teal"
          }
        >
          {remaining}s
        </span>
      )}
      {seedVisible && (seedExpiresAt ? (
        <RevealCountdown expiresAt={seedExpiresAt} className="shrink-0 font-mono text-[9.5px] tabular-nums text-amber" />
      ) : typeof seedSecondsLeft === "number" ? (
        <span className="shrink-0 font-mono text-[9.5px] tabular-nums text-amber">{seedSecondsLeft}s</span>
      ) : null)}
      <IconButton
        label={codeVisible ? tr("隐藏动态验证码（{0}）", label) : tr("查看动态验证码（{0}）", label)}
        onClick={() => void toggleCode()}
        disabled={loadingCode}
        className={
          codeVisible
            ? remaining <= 5
              ? "shrink-0 text-amber"
              : "shrink-0 text-teal"
            : "shrink-0"
        }
      >
        {codeVisible ? <EyeOff size={13} strokeWidth={1.7} /> : <Clock size={13} strokeWidth={1.7} />}
      </IconButton>
      <IconButton
        label={copied ? tr("已复制") : tr("复制动态验证码（{0}，不显示明文）", label)}
        onClick={() => void handleCopyCode()}
        disabled={copying}
        className={copied ? "shrink-0 text-teal" : "shrink-0"}
      >
        {copied ? <Check size={13} strokeWidth={1.9} /> : <Copy size={13} strokeWidth={1.7} />}
      </IconButton>
      <IconButton
        label={seedVisible ? tr("隐藏原始种子（{0}）", label) : tr("查看原始种子（{0}）", label)}
        onClick={handleToggleSeed}
        className={seedVisible ? "shrink-0 text-amber" : "shrink-0 opacity-70 hover:opacity-100"}
      >
        {seedVisible ? <EyeOff size={13} strokeWidth={1.7} /> : <KeyRound size={12.5} strokeWidth={1.7} />}
      </IconButton>
    </span>
  );
}
