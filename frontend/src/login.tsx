import { bilingual, useLocale } from "@/i18n/locale";
import { LanguageToggle } from "@/components/ui/LanguageToggle";
import { useEffect, useState } from "react";
import { createRoot } from "react-dom/client";
import "@/styles/tokens.css";
import { Button, Checkbox, Input } from "@/components/ui/primitives";
import { post } from "@/lib/api";

function EyeSvg({ hidden }: { hidden: boolean }) {
  return hidden ? (
    <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.7" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
      <path d="M10.733 5.076a10.744 10.744 0 0 1 11.205 6.575 1 1 0 0 1 0 .696 10.747 10.747 0 0 1-1.444 2.49" />
      <path d="M14.084 14.158a3 3 0 0 1-4.242-4.242" />
      <path d="M17.479 17.499a10.75 10.75 0 0 1-15.417-5.151 1 1 0 0 1 0-.696 10.75 10.75 0 0 1 4.446-5.143" />
      <path d="m2 2 20 20" />
    </svg>
  ) : (
    <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" strokeWidth="1.7" strokeLinecap="round" strokeLinejoin="round" aria-hidden="true">
      <path d="M2.062 12.348a1 1 0 0 1 0-.696 10.75 10.75 0 0 1 19.876 0 1 1 0 0 1 0 .696 10.75 10.75 0 0 1-19.876 0" />
      <circle cx="12" cy="12" r="3" />
    </svg>
  );
}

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
        className="w-full max-w-[340px] rounded-xl border border-line-strong bg-panel p-6 shadow-[var(--shadow-overlay)]"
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
        <Input
          id="login-user"
          value={username}
          onChange={(e) => setUsername(e.target.value)}
          autoComplete="username"
          className="mt-1 h-9"
        />

        <label className="mt-3 block text-[10.5px] text-tx3" htmlFor="login-pass">
          {bilingual("密码", "Password")}
        </label>
        <div className="relative mt-1">
          <Input
            id="login-pass"
            type={peek ? "text" : "password"}
            value={password}
            onChange={(e) => setPassword(e.target.value)}
            autoComplete="current-password"
            className="h-9 pr-9"
          />
          <button
            type="button"
            onClick={() => setPeek((v) => !v)}
            aria-label={peek ? bilingual("隐藏密码", "Hide password") : bilingual("显示密码", "Show password")}
            aria-pressed={peek}
            title={peek ? bilingual("隐藏密码", "Hide password") : bilingual("显示密码", "Show password")}
            className="absolute top-1/2 right-1 grid h-7 w-7 -translate-y-1/2 place-items-center rounded text-tx3 hover:text-tx"
          >
            <EyeSvg hidden={peek} />
          </button>
        </div>

        <div
          onClick={() => setRemember((v) => !v)}
          className="mt-3 flex cursor-pointer select-none items-center gap-2 text-[10.5px] text-tx3 hover:text-tx2"
        >
          <Checkbox
            checked={remember}
            onChange={setRemember}
            label={bilingual("在此设备上保持登录 30 天", "Keep me signed in for 30 days")}
          />
          <span>{bilingual("在此设备上保持登录 30 天", "Keep me signed in for 30 days")}</span>
        </div>

        {error && (
          <p role="alert" className="mt-3 rounded-md border border-danger/25 bg-danger/10 px-2 py-1.5 text-[11px] text-danger">
            {error}
          </p>
        )}

        <Button
          type="submit"
          variant="primary"
          disabled={busy || !password}
          className="mt-4 h-9 w-full text-[12px]"
        >
          {busy ? bilingual("正在登录…", "Signing in…") : bilingual("登录", "Sign in")}
        </Button>

        <p className="mt-4 text-center text-[10px] text-tx3">{bilingual("局域网 HTTP 连接 · 会话存储在服务端", "Local HTTP connection · Server-side sessions")}</p>
      </form>
    </div>
  );
}

const root = document.getElementById("login-root");
if (!root) throw new Error("#login-root missing");
createRoot(root).render(<LoginPage />);
