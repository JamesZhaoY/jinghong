import { bilingual, useLocale } from "@/i18n/locale";
import { LanguageToggle } from "@/components/ui/LanguageToggle";
import { useEffect, useState } from "react";
import { createRoot } from "react-dom/client";
import "@/styles/tokens.css";
import { post } from "@/lib/api";
import { Check, Eye, EyeOff } from "lucide-react";

const VERSION = String((window as any).__JINGHONG_VERSION__ ?? "");

function nextTarget() {
  const params = new URLSearchParams(location.search);
  const next = params.get("next") ?? "";
  return next.startsWith("/") && !next.startsWith("//") ? next : "/";
}

function LoginPage() {
  const locale = useLocale();
  useEffect(() => {
    document.title = `${bilingual("登录", "Sign in")} · jinghong`;
  }, [locale]);
  const [username, setUsername] = useState("admin");
  const [password, setPassword] = useState("");
  const [remember, setRemember] = useState(false);
  const [peek, setPeek] = useState(false);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");

  async function submit(event: React.FormEvent) {
    event.preventDefault();
    if (busy) return;
    setBusy(true);
    setError("");
    try {
      await post("/api/auth/login", { username, password, remember });
      location.replace(nextTarget());
    } catch (err) {
      setError(err instanceof Error ? err.message : bilingual("登录失败", "Sign-in failed"));
      setBusy(false);
    }
  }

  return (
    <div className="grid h-full place-items-center px-5">
      <form
        onSubmit={submit}
        className="w-full max-w-[340px] rounded-xl border border-line bg-panel p-6 shadow-[0_30px_80px_-40px_rgba(0,0,0,.9)]"
      >
        <div className="mb-5 flex items-center gap-2.5">
          <img src={`${import.meta.env.BASE_URL}logo.svg`} alt={bilingual("翩若惊鸿", "jinghong")} width={32} height={32} className="rounded-lg" />
          <div>
            <div className="text-[13px] font-semibold tracking-tight">{bilingual("翩若惊鸿", "jinghong")}</div>
            <div className="font-mono text-[10px] text-tx3">{VERSION}</div>
          </div>
          <LanguageToggle variant="login" />
        </div>

        <h1 className="text-[15px] font-semibold">{bilingual("登录控制台", "Sign in to jinghong")}</h1>
        <p className="mt-1 text-[11px] text-tx3">{bilingual("需要身份验证才能访问工作台", "Sign in to access the workbench.")}</p>

        <label className="mt-5 block text-[10.5px] text-tx3" htmlFor="login-user">
          {bilingual("用户名", "Username")}
        </label>
        <input
          id="login-user"
          value={username}
          onChange={(e) => setUsername(e.target.value)}
          autoComplete="username"
          className="mt-1 h-9 w-full rounded-md border border-line-strong bg-bg px-2.5 text-[12px] outline-none focus:border-accent/55"
        />

        <label className="mt-3 block text-[10.5px] text-tx3" htmlFor="login-pass">
          {bilingual("密码", "Password")}
        </label>
        <div className="relative mt-1">
          <input
            id="login-pass"
            type={peek ? "text" : "password"}
            value={password}
            onChange={(e) => setPassword(e.target.value)}
            autoComplete="current-password"
            className="h-9 w-full rounded-md border border-line-strong bg-bg px-2.5 pr-9 text-[12px] outline-none focus:border-accent/55"
          />
          <button
            type="button"
            onClick={() => setPeek((v) => !v)}
            aria-label={peek ? bilingual("隐藏密码", "Hide password") : bilingual("显示密码", "Show password")}
            aria-pressed={peek}
            title={peek ? bilingual("隐藏密码", "Hide password") : bilingual("显示密码", "Show password")}
            className="absolute top-1/2 right-1 grid h-7 w-7 -translate-y-1/2 place-items-center rounded text-tx3 hover:text-tx"
          >
            {peek ? <EyeOff size={14} strokeWidth={1.7} /> : <Eye size={14} strokeWidth={1.7} />}
          </button>
        </div>

        <div
          onClick={() => setRemember((v) => !v)}
          className="mt-3 flex cursor-pointer select-none items-center gap-2 text-[10.5px] text-tx3 hover:text-tx2"
        >
          <button
            type="button"
            role="checkbox"
            aria-checked={remember}
            aria-label={bilingual("在此设备上保持登录 30 天", "Keep me signed in for 30 days")}
            onClick={(e) => {
              e.stopPropagation();
              setRemember((v) => !v);
            }}
            className={`grid h-4 w-4 shrink-0 place-items-center rounded-[4px] border transition-colors outline-none ${
              remember
                ? "border-accent bg-accent text-[color:var(--btn-primary-fg)]"
                : "border-line-strong bg-bg hover:border-tx3/70"
            }`}
          >
            {remember && <Check size={11} strokeWidth={2.6} />}
          </button>
          <span>{bilingual("在此设备上保持登录 30 天", "Keep me signed in for 30 days")}</span>
        </div>

        {error && (
          <p role="alert" className="mt-3 rounded-md border border-danger/25 bg-danger/10 px-2 py-1.5 text-[11px] text-danger">
            {error}
          </p>
        )}

        <button
          type="submit"
          disabled={busy || !password}
          className="mt-4 h-9 w-full rounded-md bg-[image:var(--btn-primary-bg)] text-[12px] font-semibold text-[color:var(--btn-primary-fg)] transition hover:brightness-105 disabled:opacity-50"
        >
          {busy ? bilingual("正在登录…", "Signing in…") : bilingual("登录", "Sign in")}
        </button>

        <p className="mt-4 text-center text-[10px] text-tx3">{bilingual("局域网 HTTP 连接 · 会话存储在服务端", "Local HTTP connection · Server-side sessions")}</p>
      </form>
    </div>
  );
}

const root = document.getElementById("login-root");
if (!root) throw new Error("#login-root missing");
createRoot(root).render(<LoginPage />);
