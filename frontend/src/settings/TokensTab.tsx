import { useEffect, useState } from "react";
import { Check, Copy, Minus, Moon, Palette, Plus, RotateCcw, Sun, Type } from "lucide-react";
import { bilingual, useLocaleKey } from "@/i18n/locale";
import { Button, Pill } from "@/components/ui/primitives";
import { useUi } from "@/stores/ui";
import { toast } from "@/stores/toast";
import { copyText } from "@/lib/format";
import {
  DEFAULT_DARK_PRESET,
  DEFAULT_FONT_SCALE,
  DEFAULT_LIGHT_PRESET,
  FONT_SCALE_PRESETS,
  FONT_SCALE_STEP,
  MAX_FONT_SCALE,
  MIN_FONT_SCALE,
  THEME_PRESETS,
  getMatchingFontScalePreset,
  getThemePreset,
  type ThemePreset,
} from "@/styles/themes";

const CORE_SWATCHES: Array<{ label: string; token: string }> = [
  { label: "Canvas", token: "--jh-canvas" },
  { label: "Sidebar", token: "--jh-sidebar" },
  { label: "Elevated", token: "--jh-elevated" },
  { label: "Subtle", token: "--jh-subtle" },
  { label: "Brand", token: "--jh-brand" },
  { label: "Emerald", token: "--jh-emerald" },
  { label: "Amber", token: "--jh-amber" },
  { label: "Rose", token: "--jh-rose" },
];

function readCoreSwatches(): Record<string, string> {
  if (typeof window === "undefined") return {};
  const styles = getComputedStyle(document.documentElement);
  const out: Record<string, string> = {};
  for (const item of CORE_SWATCHES) {
    out[item.token] = styles.getPropertyValue(item.token).trim();
  }
  return out;
}

function ThemeCard({
  preset,
  active,
  onSelect,
}: {
  preset: ThemePreset;
  active: boolean;
  onSelect: () => void;
}) {
  const p = preset.preview;
  return (
    <button
      type="button"
      onClick={onSelect}
      aria-pressed={active}
      data-theme-preset-card={preset.id}
      className={`group flex min-w-0 flex-col overflow-hidden rounded-[11px] border text-left transition-all duration-150 ${
        active
          ? "border-[var(--jh-brand-line)] bg-[var(--jh-elevated)] shadow-[0_0_0_1px_var(--jh-brand-line),var(--jh-sheen)]"
          : "border-[var(--jh-line)] bg-[var(--jh-elevated)] shadow-[var(--jh-sheen)] hover:-translate-y-px hover:border-[var(--jh-line-strong)]"
      }`}
    >
      {/* Live Mini Workstation Preview */}
      <div
        aria-hidden
        className="relative flex h-[96px] w-full overflow-hidden border-b p-2"
        style={{ background: p.canvas, borderColor: p.line }}
      >
        <div
          className="flex h-full w-full overflow-hidden rounded-[7px] border"
          style={{ borderColor: p.line, background: p.canvas }}
        >
          {/* Mini Rail */}
          <div
            className="flex w-[14px] shrink-0 flex-col items-center gap-1 border-r py-1.5"
            style={{ background: p.rail, borderColor: p.line }}
          >
            <span className="h-[6px] w-[6px] rounded-[2px]" style={{ background: p.brand }} />
            <span className="h-[4px] w-[6px] rounded-[1px] opacity-40" style={{ background: p.tx3 }} />
            <span className="h-[4px] w-[6px] rounded-[1px] opacity-40" style={{ background: p.tx3 }} />
            <span className="mt-auto h-[3px] w-[3px] rounded-full" style={{ background: p.emerald }} />
          </div>
          {/* Mini Sidebar */}
          <div
            className="flex w-[42px] shrink-0 flex-col gap-1 border-r p-1.5"
            style={{ background: p.sidebar, borderColor: p.line }}
          >
            <span className="h-[4px] w-7 rounded-full opacity-75" style={{ background: p.tx1 }} />
            <span
              className="mt-0.5 h-[8px] w-full rounded-[3px] border"
              style={{ background: p.brandSoft, borderColor: p.brand }}
            />
            <span className="h-[6px] w-4/5 rounded-[2px]" style={{ background: p.subtle }} />
            <span className="h-[6px] w-3/4 rounded-[2px]" style={{ background: p.subtle }} />
          </div>
          {/* Mini Main Canvas */}
          <div className="flex min-w-0 flex-1 flex-col gap-1.5 p-1.5">
            <div className="flex items-center justify-between gap-1">
              <span className="h-[4px] w-10 rounded-full opacity-80" style={{ background: p.tx1 }} />
              <span
                className="h-[8px] w-8 rounded-[3px] border"
                style={{ background: p.brandSoft, borderColor: p.brand }}
              />
            </div>
            <div className="grid flex-1 grid-cols-2 gap-1">
              <div
                className="flex flex-col justify-between rounded-[4px] border p-1"
                style={{ background: p.elevated, borderColor: p.line }}
              >
                <span className="h-[3px] w-7 rounded-full opacity-55" style={{ background: p.tx3 }} />
                <div className="flex items-center gap-1">
                  <span className="h-[4px] w-[4px] rounded-full" style={{ background: p.emerald }} />
                  <span className="h-[3px] w-8 rounded-full opacity-75" style={{ background: p.tx1 }} />
                </div>
              </div>
              <div
                className="flex flex-col justify-between rounded-[4px] border p-1"
                style={{ background: p.elevated, borderColor: p.line }}
              >
                <span className="h-[3px] w-6 rounded-full opacity-55" style={{ background: p.tx3 }} />
                <div className="flex items-center gap-1">
                  <span className="h-[4px] w-[4px] rounded-full" style={{ background: p.amber }} />
                  <span className="h-[3px] w-7 rounded-full opacity-75" style={{ background: p.tx1 }} />
                </div>
              </div>
            </div>
          </div>
        </div>
        {active && (
          <span
            className="absolute right-3 top-3 inline-flex h-5 items-center gap-1 rounded-full px-1.5 text-[9.5px] font-semibold shadow-sm"
            style={{ background: p.brand, color: preset.polarity === "light" ? "#ffffff" : "#09111a" }}
          >
            <Check size={10} strokeWidth={2.6} />
            {bilingual("当前", "Active")}
          </span>
        )}
      </div>

      {/* Card Metadata & Swatches */}
      <div className="flex flex-1 flex-col gap-1.5 p-3">
        <div className="flex items-center gap-1.5">
          <span className="min-w-0 flex-1 truncate text-[12px] font-semibold text-tx">
            {bilingual(preset.nameZh, preset.nameEn)}
          </span>
          {preset.isDefault && (
            <span className="shrink-0 rounded border border-[var(--jh-line)] bg-[var(--jh-subtle)] px-1.5 py-0.5 text-[9.5px] text-tx3">
              {bilingual("默认", "Default")}
            </span>
          )}
        </div>
        <p className="line-clamp-2 text-[10.5px] leading-relaxed text-tx3">
          {bilingual(preset.descZh, preset.descEn)}
        </p>
        <div className="mt-auto flex items-center gap-1.5 pt-1.5">
          {[p.canvas, p.elevated, p.brand, p.emerald, p.amber, p.rose].map((hex, i) => (
            <span
              key={i}
              aria-hidden
              className="h-3.5 w-3.5 rounded-full border border-[var(--jh-line-strong)]"
              style={{ background: hex }}
            />
          ))}
        </div>
      </div>
    </button>
  );
}

export function TokensTab() {
  useLocaleKey();
  const theme = useUi((state) => state.theme);
  const themePreset = useUi((state) => state.themePreset);
  const setThemePreset = useUi((state) => state.setThemePreset);
  const resetThemePreset = useUi((state) => state.resetThemePreset);
  const fontScale = useUi((state) => state.fontScale);
  const setFontScale = useUi((state) => state.setFontScale);
  const resetFontScale = useUi((state) => state.resetFontScale);
  const [swatches, setSwatches] = useState<Record<string, string>>(readCoreSwatches);
  const [copiedToken, setCopiedToken] = useState("");

  useEffect(() => {
    const sync = () => setSwatches(readCoreSwatches());
    sync();
    const observer = new MutationObserver(sync);
    observer.observe(document.documentElement, {
      attributes: true,
      attributeFilter: ["data-theme", "data-preset", "class"],
    });
    return () => observer.disconnect();
  }, [theme, themePreset]);

  const currentPreset = getThemePreset(themePreset);
  const isDefaultForPolarity =
    theme === "light" ? themePreset === DEFAULT_LIGHT_PRESET : themePreset === DEFAULT_DARK_PRESET;
  const darkPresets = THEME_PRESETS.filter((p) => p.polarity === "dark");
  const lightPresets = THEME_PRESETS.filter((p) => p.polarity === "light");
  const fontPercent = Math.round(fontScale * 100);
  const baseBodyPx = (13 * fontScale).toFixed(1);
  const activeFontPreset = getMatchingFontScalePreset(fontScale);
  const isDefaultFontScale = Math.abs(fontScale - DEFAULT_FONT_SCALE) < 0.005;
  const canDecreaseFont = fontScale > MIN_FONT_SCALE + 0.005;
  const canIncreaseFont = fontScale < MAX_FONT_SCALE - 0.005;

  const handleCopy = async (token: string, value: string) => {
    if (!value) return;
    const ok = await copyText(`${token}: ${value};`);
    if (ok) {
      setCopiedToken(token);
      toast(bilingual(`已复制 ${token}`, `Copied ${token}`));
      window.setTimeout(() => setCopiedToken((cur) => (cur === token ? "" : cur)), 1400);
    }
  };

  return (
    <div className="flex flex-col gap-4">
      <div className="flex flex-wrap items-center gap-2">
        <Palette size={15} strokeWidth={1.7} className="shrink-0 text-[var(--jh-brand)]" />
        <h2 className="text-[13px] font-semibold text-tx">{bilingual("外观主题", "Appearance")}</h2>
        <Pill tone="accent">
          {theme === "light" ? <Sun size={10} strokeWidth={2} /> : <Moon size={10} strokeWidth={2} />}
          {bilingual(currentPreset.nameZh, currentPreset.nameEn)}
        </Pill>
        <span
          className="min-w-0 flex-1 truncate text-[11px] text-tx3"
          title={bilingual(
            "选择内置主题即刻生效，左侧底栏或 ⌘J 会在你选中的深色与浅色主题间切换。",
            "Select a built-in theme to apply instantly. Rail toggle / ⌘J switches between your chosen dark and light themes."
          )}
        >
          {bilingual(
            "选择即刻生效，左侧底栏或 ⌘J 在你选中的深/浅主题间切换。",
            "Applies instantly; Rail toggle / ⌘J switches between your preferred dark & light themes."
          )}
        </span>
        {!isDefaultForPolarity && (
          <Button size="sm" onClick={resetThemePreset}>
            <RotateCcw size={12} strokeWidth={1.7} />
            {bilingual("恢复默认", "Reset default")}
          </Button>
        )}
      </div>

      {/* Dark Themes */}
      <section className="flex flex-col gap-2.5">
        <header className="flex items-center gap-2 px-0.5">
          <Moon size={13} strokeWidth={1.7} className="text-tx3" />
          <h3 className="text-[11.5px] font-semibold text-tx2">{bilingual("深色主题", "Dark themes")}</h3>
          <span className="font-mono text-[10px] tabular-nums text-tx3">{darkPresets.length}</span>
        </header>
        <div className="grid gap-3 sm:grid-cols-2 xl:grid-cols-4">
          {darkPresets.map((preset) => (
            <ThemeCard
              key={preset.id}
              preset={preset}
              active={themePreset === preset.id}
              onSelect={() => setThemePreset(preset.id)}
            />
          ))}
        </div>
      </section>

      {/* Light Themes */}
      <section className="flex flex-col gap-2.5">
        <header className="flex items-center gap-2 px-0.5">
          <Sun size={13} strokeWidth={1.7} className="text-tx3" />
          <h3 className="text-[11.5px] font-semibold text-tx2">{bilingual("浅色主题", "Light themes")}</h3>
          <span className="font-mono text-[10px] tabular-nums text-tx3">{lightPresets.length}</span>
        </header>
        <div className="grid gap-3 sm:grid-cols-2 xl:grid-cols-4">
          {lightPresets.map((preset) => (
            <ThemeCard
              key={preset.id}
              preset={preset}
              active={themePreset === preset.id}
              onSelect={() => setThemePreset(preset.id)}
            />
          ))}
        </div>
      </section>

      {/* Typography / Global Font Size */}
      <section className="flex flex-col gap-2.5" data-font-size-section>
        <header className="flex flex-wrap items-center gap-2 px-0.5">
          <Type size={13} strokeWidth={1.7} className="text-tx3" />
          <h3 className="text-[11.5px] font-semibold text-tx2">{bilingual("字体大小", "Font size")}</h3>
          <Pill tone={isDefaultFontScale ? "idle" : "accent"}>
            <span className="font-mono tabular-nums">{fontPercent}%</span>
            {activeFontPreset ? ` · ${bilingual(activeFontPreset.nameZh, activeFontPreset.nameEn)}` : ""}
          </Pill>
          <span
            className="min-w-0 basis-full text-[11px] text-tx3 sm:basis-auto sm:flex-1 sm:truncate"
            title={bilingual(
              "按比例缩放工作台所有正文字号与代码字号，不影响实时画面坐标。",
              "Scales all workspace UI & code text proportionally without affecting live browser coordinates."
            )}
          >
            {bilingual(
              "按比例缩放工作台所有正文字号与代码字号，不影响实时画面坐标。",
              "Scales all workspace UI & code text proportionally without affecting live browser coordinates."
            )}
          </span>
          {!isDefaultFontScale && (
            <Button size="sm" onClick={resetFontScale} data-font-scale-reset>
              <RotateCcw size={12} strokeWidth={1.7} />
              {bilingual("恢复默认", "Reset default")}
            </Button>
          )}
        </header>

        <div className="jh-surface flex flex-col gap-3.5 rounded-[11px] p-3.5">
          {/* 4 Quick Presets */}
          <div className="grid grid-cols-2 gap-2 sm:grid-cols-4">
            {FONT_SCALE_PRESETS.map((preset) => {
              const active = activeFontPreset?.id === preset.id;
              return (
                <button
                  key={preset.id}
                  type="button"
                  onClick={() => setFontScale(preset.scale)}
                  aria-pressed={active}
                  data-font-scale-preset={preset.id}
                  className={`flex min-w-0 flex-col gap-1 rounded-[9px] border px-3 py-2 text-left transition-all duration-150 ${
                    active
                      ? "border-[var(--jh-brand-line)] bg-[var(--jh-brand-soft)] shadow-[0_0_0_1px_var(--jh-brand-line)]"
                      : "border-[var(--jh-line)] bg-[var(--jh-canvas)]/55 hover:border-[var(--jh-line-strong)] hover:bg-[var(--jh-subtle)]/70"
                  }`}
                >
                  <div className="flex items-center justify-between gap-1.5">
                    <span className="truncate text-[12px] font-semibold text-tx">
                      {bilingual(preset.nameZh, preset.nameEn)}
                    </span>
                    <span className="shrink-0 font-mono text-[10.5px] font-medium tabular-nums text-[var(--jh-brand)]">
                      {preset.percent}%
                    </span>
                  </div>
                  <span className="truncate text-[10px] text-tx3">
                    {bilingual(preset.descZh, preset.descEn)}
                  </span>
                </button>
              );
            })}
          </div>

          {/* Fine-grain Slider & Step Controls */}
          <div className="flex flex-wrap items-center gap-2.5">
            <button
              type="button"
              onClick={() => setFontScale(fontScale - FONT_SCALE_STEP)}
              disabled={!canDecreaseFont}
              aria-label={bilingual("减小字体", "Decrease font size")}
              title={bilingual("减小字体 (-5%)", "Decrease font size (-5%)")}
              data-font-scale-dec
              className="inline-flex h-7 items-center gap-1 rounded-[7px] border border-[var(--jh-line)] bg-[var(--jh-canvas)]/70 px-2 text-[11px] font-medium text-tx2 transition-colors hover:border-[var(--jh-line-strong)] hover:text-tx disabled:opacity-40"
            >
              <Minus size={11} strokeWidth={2} aria-hidden="true" />
              <span aria-hidden="true">A</span>
            </button>

            <div className="flex min-w-[160px] flex-1 flex-col gap-0.5">
              <div className="flex min-h-6 items-center">
                <input
                  type="range"
                  min={Math.round(MIN_FONT_SCALE * 100)}
                  max={Math.round(MAX_FONT_SCALE * 100)}
                  step={Math.round(FONT_SCALE_STEP * 100)}
                  value={fontPercent}
                  onChange={(e) => setFontScale(Number(e.target.value) / 100)}
                  aria-label={bilingual("字体缩放比例", "Font size scale")}
                  aria-valuetext={
                    activeFontPreset
                      ? `${fontPercent}% · ${bilingual(activeFontPreset.nameZh, activeFontPreset.nameEn)} (${baseBodyPx}px)`
                      : `${fontPercent}% (${baseBodyPx}px)`
                  }
                  data-font-scale-slider
                  className="h-1.5 w-full cursor-pointer accent-[var(--jh-brand)]"
                />
              </div>
              <div className="relative flex items-center justify-between font-mono text-[9.5px] tabular-nums text-tx3">
                <span>{Math.round(MIN_FONT_SCALE * 100)}%</span>
                <span
                  className="pointer-events-none absolute -translate-x-1/2"
                  style={{
                    left: `${((DEFAULT_FONT_SCALE - MIN_FONT_SCALE) / (MAX_FONT_SCALE - MIN_FONT_SCALE)) * 100}%`,
                  }}
                >
                  100%
                </span>
                <span>{Math.round(MAX_FONT_SCALE * 100)}%</span>
              </div>
            </div>

            <button
              type="button"
              onClick={() => setFontScale(fontScale + FONT_SCALE_STEP)}
              disabled={!canIncreaseFont}
              aria-label={bilingual("增大字体", "Increase font size")}
              title={bilingual("增大字体 (+5%)", "Increase font size (+5%)")}
              data-font-scale-inc
              className="inline-flex h-7 items-center gap-1 rounded-[7px] border border-[var(--jh-line)] bg-[var(--jh-canvas)]/70 px-2 text-[11px] font-medium text-tx2 transition-colors hover:border-[var(--jh-line-strong)] hover:text-tx disabled:opacity-40"
            >
              <span aria-hidden="true">A</span>
              <Plus size={11} strokeWidth={2} aria-hidden="true" />
            </button>

            <span className="shrink-0 rounded-[7px] border border-[var(--jh-line)] bg-[var(--jh-subtle)]/70 px-2.5 py-1 font-mono text-[10.5px] tabular-nums text-tx2">
              {fontPercent}% · {baseBodyPx}px
            </span>
          </div>

          {/* Live Typography Preview */}
          <div className="flex flex-col gap-1.5 rounded-[9px] border border-[var(--jh-line)] bg-[var(--jh-canvas)]/65 px-3 py-2.5">
            <div className="flex flex-wrap items-center justify-between gap-2">
              <span className="text-[12px] font-semibold text-tx">
                {bilingual("实时排版预览 · 翩若惊鸿工作台", "Live typography preview · Jinghong Workbench")}
              </span>
              <span className="font-mono text-[10px] tabular-nums text-[var(--jh-emerald)]">
                GET /api/system/status · 200 OK · 14ms
              </span>
            </div>
            <p className="text-[11px] leading-relaxed text-tx2">
              {bilingual(
                "当前正文、对话消息、工具卡片与表格字号已同步按比例缩放，设置会自动保存在本地浏览器中。",
                "Body copy, chat turns, tool cards, and tables scale proportionally and persist locally in your browser."
              )}
            </p>
          </div>
        </div>
      </section>

      {/* Collapsible 8-Swatch Developer Palette Reference */}
      <details className="jh-surface group rounded-[11px]">
        <summary className="flex cursor-pointer list-none items-center justify-between gap-2 px-3.5 py-2.5 text-[11.5px] font-medium text-tx2 [&::-webkit-details-marker]:hidden">
          <span>{bilingual("当前主题核心色板（点击色块可复制 CSS 变量）", "Active theme palette (click any swatch to copy CSS var)")}</span>
          <span className="font-mono text-[10px] tabular-nums text-tx3">
            {bilingual("8 项核心色", "8 core tokens")}
          </span>
        </summary>
        <div className="grid grid-cols-2 gap-2 border-t border-[var(--jh-line)] p-3 sm:grid-cols-4 lg:grid-cols-8">
          {CORE_SWATCHES.map(({ label, token }) => {
            const value = swatches[token] || "—";
            const copied = copiedToken === token;
            return (
              <button
                key={token}
                type="button"
                onClick={() => void handleCopy(token, value)}
                title={`${token}: ${value}`}
                className="flex min-w-0 flex-col gap-1.5 rounded-[8px] border border-[var(--jh-line)] bg-[var(--jh-canvas)]/55 p-2 text-left transition-colors hover:border-[var(--jh-line-strong)]"
              >
                <span
                  aria-hidden
                  className="h-7 w-full rounded-[6px] border border-[var(--jh-line-strong)] shadow-[var(--jh-sheen)]"
                  style={value !== "—" ? { background: value } : undefined}
                />
                <span className="flex items-center justify-between gap-1">
                  <span className="truncate text-[10.5px] font-medium text-tx">{label}</span>
                  {copied ? (
                    <Check size={10} className="shrink-0 text-teal" />
                  ) : (
                    <Copy size={10} className="shrink-0 text-tx3 opacity-60" />
                  )}
                </span>
                <span className="truncate font-mono text-[9.5px] text-tx3">{token}</span>
              </button>
            );
          })}
        </div>
      </details>
    </div>
  );
}
