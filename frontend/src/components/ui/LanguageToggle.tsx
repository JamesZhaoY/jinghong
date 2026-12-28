import { toggleLocale, useLocale } from "@/i18n/locale";

function LanguagesSvg() {
  return (
    <svg
      width="16"
      height="16"
      viewBox="0 0 24 24"
      fill="none"
      stroke="currentColor"
      strokeWidth="1.7"
      strokeLinecap="round"
      strokeLinejoin="round"
      aria-hidden="true"
    >
      <path d="m5 8 6 6" />
      <path d="m4 14 6-6 2-3" />
      <path d="M2 5h12" />
      <path d="M7 2h1" />
      <path d="m22 22-5-10-5 10" />
      <path d="M14 18h6" />
    </svg>
  );
}

export function LanguageToggle({ variant, onSelect }: {
  variant: "rail" | "menu" | "login";
  onSelect?: () => void;
}) {
  const english = useLocale() === "en";
  const target = english ? "简体中文" : "English";
  const label = english ? "Switch to 简体中文" : "切换到 English";
  const layout = {
    rail: "grid h-8 w-[38px] place-items-center",
    menu: "flex h-11 items-center gap-2 px-3 text-[12px]",
    login: "ml-auto flex min-h-8 items-center gap-1.5 px-2 text-[11.5px]",
  };

  return (
    <button
      type="button"
      aria-label={label}
      title={label}
      className={`${layout[variant]} rounded-[8px] text-[var(--jh-tx-3)] transition-colors hover:bg-[var(--jh-hover)] hover:text-[var(--jh-tx-1)]`}
      onClick={() => {
        toggleLocale();
        onSelect?.();
      }}
    >
      <LanguagesSvg />
      {variant !== "rail" && <span lang={english ? "zh-CN" : "en"}>{target}</span>}
    </button>
  );
}
