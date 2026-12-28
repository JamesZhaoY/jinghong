export type ThemePresetId =
  | "obsidian-celadon"
  | "midnight-emerald"
  | "graphite-amber"
  | "nordic-frost"
  | "alabaster-paper"
  | "cool-studio";

export interface ThemePreset {
  id: ThemePresetId;
  polarity: "dark" | "light";
  isDefault?: boolean;
  nameZh: string;
  nameEn: string;
  descZh: string;
  descEn: string;
  preview: {
    canvas: string;
    rail: string;
    sidebar: string;
    elevated: string;
    subtle: string;
    line: string;
    tx1: string;
    tx3: string;
    brand: string;
    brandSoft: string;
    emerald: string;
    amber: string;
    rose: string;
  };
}

export const DEFAULT_DARK_PRESET: ThemePresetId = "obsidian-celadon";
export const DEFAULT_LIGHT_PRESET: ThemePresetId = "alabaster-paper";

export const THEME_PRESETS: readonly ThemePreset[] = [
  {
    id: "obsidian-celadon",
    polarity: "dark",
    isDefault: true,
    nameZh: "黑曜青瓷",
    nameEn: "Obsidian Ink & Celadon",
    descZh: "默认深色 · 中性黑曜石墨底与天青强调色，清晰克制",
    descEn: "Default dark · Neutral obsidian graphite with celadon blue accents",
    preview: {
      canvas: "#0b0c0e",
      rail: "#0f1114",
      sidebar: "#131519",
      elevated: "#191c22",
      subtle: "#21252d",
      line: "rgba(255,255,255,0.085)",
      tx1: "#f1f3f6",
      tx3: "#747e8e",
      brand: "#56a8f5",
      brandSoft: "rgba(86,168,245,0.16)",
      emerald: "#32d296",
      amber: "#f0b24a",
      rose: "#f06a74",
    },
  },
  {
    id: "midnight-emerald",
    polarity: "dark",
    nameZh: "深翠终端",
    nameEn: "Midnight Emerald",
    descZh: "墨绿炭黑底搭配翡翠主色，适合长时间安全与逆向分析",
    descEn: "Deep carbon-slate with emerald highlights for security workflows",
    preview: {
      canvas: "#080c0b",
      rail: "#0c110f",
      sidebar: "#101714",
      elevated: "#151f1b",
      subtle: "#1c2924",
      line: "rgba(220,255,242,0.085)",
      tx1: "#eef6f2",
      tx3: "#6e877d",
      brand: "#34d399",
      brandSoft: "rgba(52,211,153,0.15)",
      emerald: "#38bdf8",
      amber: "#f0b24a",
      rose: "#f87171",
    },
  },
  {
    id: "graphite-amber",
    polarity: "dark",
    nameZh: "石墨琥珀",
    nameEn: "Graphite Amber",
    descZh: "低蓝光暖灰石墨底与琥珀金主色，夜间阅读更柔和",
    descEn: "Warm low-blue charcoal with refined amber-gold accents",
    preview: {
      canvas: "#0e0d0b",
      rail: "#12110f",
      sidebar: "#171512",
      elevated: "#1e1b17",
      subtle: "#27231d",
      line: "rgba(255,244,224,0.085)",
      tx1: "#f5f1ea",
      tx3: "#8a8175",
      brand: "#ebb04d",
      brandSoft: "rgba(235,176,77,0.15)",
      emerald: "#34d399",
      amber: "#f59e0b",
      rose: "#f06a74",
    },
  },
  {
    id: "nordic-frost",
    polarity: "dark",
    nameZh: "极光冷灰",
    nameEn: "Nordic Frost",
    descZh: "冷蓝石板深色底配冰川蓝，层次清透类似经典暗色 IDE",
    descEn: "Arctic blue-slate dark canvas with crisp glacier sky accents",
    preview: {
      canvas: "#0d121a",
      rail: "#101722",
      sidebar: "#141d2b",
      elevated: "#1a2536",
      subtle: "#223045",
      line: "rgba(205,225,255,0.09)",
      tx1: "#eef4fc",
      tx3: "#7c90ad",
      brand: "#7dd3fc",
      brandSoft: "rgba(125,211,252,0.15)",
      emerald: "#4ade80",
      amber: "#fbbf24",
      rose: "#fb7185",
    },
  },
  {
    id: "alabaster-paper",
    polarity: "light",
    isDefault: true,
    nameZh: "暖白宣纸",
    nameEn: "Warm Alabaster Paper",
    descZh: "默认浅色 · 柔和微暖纸感背景，长时间浏览不刺眼",
    descEn: "Default light · Warm alabaster paper surface with crisp blue accents",
    preview: {
      canvas: "#f5f5f2",
      rail: "#ebebea",
      sidebar: "#fafaf8",
      elevated: "#ffffff",
      subtle: "#eeeeea",
      line: "rgba(20,24,31,0.09)",
      tx1: "#15181e",
      tx3: "#78808f",
      brand: "#1f6feb",
      brandSoft: "rgba(31,111,235,0.11)",
      emerald: "#0e9364",
      amber: "#c27808",
      rose: "#cf3846",
    },
  },
  {
    id: "cool-studio",
    polarity: "light",
    nameZh: "清霜浅灰",
    nameEn: "Cool Studio",
    descZh: "中性冷白工作台配钴蓝强调色，适合高密度表格与文档核对",
    descEn: "Crisp neutral-cool daylight workspace with cobalt indigo accents",
    preview: {
      canvas: "#f2f5f9",
      rail: "#e8edf4",
      sidebar: "#f9fbfd",
      elevated: "#ffffff",
      subtle: "#e9eef5",
      line: "rgba(15,23,42,0.09)",
      tx1: "#0f172a",
      tx3: "#64748b",
      brand: "#3b5bdb",
      brandSoft: "rgba(59,91,219,0.11)",
      emerald: "#0d9488",
      amber: "#b45309",
      rose: "#dc2626",
    },
  },
] as const;

const PRESET_MAP = new Map<ThemePresetId, ThemePreset>(THEME_PRESETS.map((p) => [p.id, p]));

export function isValidThemePreset(raw: unknown): raw is ThemePresetId {
  return typeof raw === "string" && PRESET_MAP.has(raw as ThemePresetId);
}

export function getThemePreset(id: ThemePresetId): ThemePreset {
  return PRESET_MAP.get(id) ?? THEME_PRESETS[0];
}

export type FontScalePresetId = "compact" | "default" | "comfortable" | "large";

export interface FontScalePreset {
  id: FontScalePresetId;
  scale: number;
  percent: number;
  isDefault?: boolean;
  nameZh: string;
  nameEn: string;
  descZh: string;
  descEn: string;
}

export const DEFAULT_FONT_SCALE = 1;
export const MIN_FONT_SCALE = 0.85;
export const MAX_FONT_SCALE = 1.25;
export const FONT_SCALE_STEP = 0.05;

export const FONT_SCALE_PRESETS: readonly FontScalePreset[] = [
  {
    id: "compact",
    scale: 0.9,
    percent: 90,
    nameZh: "紧凑",
    nameEn: "Compact",
    descZh: "更高信息密度",
    descEn: "Higher density",
  },
  {
    id: "default",
    scale: 1,
    percent: 100,
    isDefault: true,
    nameZh: "标准",
    nameEn: "Standard",
    descZh: "默认推荐比例",
    descEn: "Default scale",
  },
  {
    id: "comfortable",
    scale: 1.1,
    percent: 110,
    nameZh: "舒适",
    nameEn: "Comfortable",
    descZh: "长文阅读更轻松",
    descEn: "Relaxed reading",
  },
  {
    id: "large",
    scale: 1.2,
    percent: 120,
    nameZh: "超大",
    nameEn: "Large",
    descZh: "高分辨率大字号",
    descEn: "High legibility",
  },
] as const;

export function clampFontScale(raw: unknown): number {
  let num: number;
  if (typeof raw === "number") {
    num = raw;
  } else if (typeof raw === "string") {
    const trimmed = raw.trim();
    if (!trimmed) return DEFAULT_FONT_SCALE;
    num = Number(trimmed);
  } else {
    return DEFAULT_FONT_SCALE;
  }
  if (!Number.isFinite(num)) return DEFAULT_FONT_SCALE;
  const clamped = Math.min(MAX_FONT_SCALE, Math.max(MIN_FONT_SCALE, num));
  return Math.round(clamped * 100) / 100;
}

export function getMatchingFontScalePreset(scale: number): FontScalePreset | undefined {
  const normalized = clampFontScale(scale);
  return FONT_SCALE_PRESETS.find((preset) => Math.abs(preset.scale - normalized) < 0.005);
}
