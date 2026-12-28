export const SCALABLE_FONT_DECL_RE =
  /(?<=[{;\s])(font-size|--text-(?:xs|sm|base|lg|xl|[2-9]xl))\s*:\s*((?:\d+\.?\d*|\.\d+))(px|rem)(\s*!important)?(?=\s*[;}])/gi;

export function rewriteScalableFontSizes(css: string): string {
  return css.replace(
    SCALABLE_FONT_DECL_RE,
    (full, prop: string, rawNum: string, unit: string, important = "") => {
      const val = Number.parseFloat(rawNum);
      if (!Number.isFinite(val) || val <= 0) return full;
      return `${prop}:calc(${rawNum}${unit} * var(--jh-font-scale, 1))${important}`;
    }
  );
}
