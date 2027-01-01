import { useEffect, useState } from "react";
import { hasOpenDialog } from "@/components/ui/Dialog";
import { useUi } from "@/stores/ui";

function isEditableFocused(): boolean {
  const el = document.activeElement;
  if (!el) return false;
  return (
    el instanceof HTMLInputElement ||
    el instanceof HTMLTextAreaElement ||
    el instanceof HTMLSelectElement ||
    (el as HTMLElement).isContentEditable
  );
}

export function useGlobalHotkeys() {
  const toggleSidebarAdaptive = useUi((s) => s.toggleSidebarAdaptive);
  const toggleTheme = useUi((s) => s.toggleTheme);
  const setPaletteOpen = useUi((s) => s.setPaletteOpen);

  useEffect(() => {
    const find = () => {
      const ui = useUi.getState();
      if (ui.view !== "chat" || ui.paletteOpen || hasOpenDialog()) return;
      const pane = document.activeElement?.closest<HTMLElement>("[data-pane]");
      ui.setFindPane(pane?.dataset.pane || "main");
      pane?.querySelector<HTMLInputElement>("[type=search]")?.select();
    };
    const onKey = (e: KeyboardEvent) => {
      if (e.defaultPrevented || e.isComposing || hasOpenDialog()) return;
      const ui = useUi.getState();
      if (e.key === "Escape") {
        if (ui.paletteOpen) ui.setPaletteOpen(false);
        else if (ui.mobileSidebarOpen) ui.setMobileSidebarOpen(false);
        else if (ui.mobileInspectorOpen) ui.setMobileInspectorOpen(false);
        else if (ui.findPane) ui.setFindPane("");
        else if (ui.stageOpen && document.fullscreenElement) void document.exitFullscreen();
        else if (ui.stageOpen) ui.setStageOpen(false);
        else return;
        e.preventDefault();
        return;
      }
      const meta = e.metaKey || e.ctrlKey;
      if (!meta) return;
      const key = e.key.toLowerCase();
      if (key === "k" && !e.shiftKey && !e.altKey) {
        e.preventDefault();
        setPaletteOpen(!ui.paletteOpen);
      } else if (key === "n" && !e.shiftKey && !e.altKey) {
        if (ui.paletteOpen || isEditableFocused()) return;
        e.preventDefault();
        ui.openRun("");
      } else if (key === "b" && !e.shiftKey && !e.altKey) {
        if (isEditableFocused()) return;
        e.preventDefault();
        toggleSidebarAdaptive();
      } else if (key === "." && !e.shiftKey && !e.altKey) {
        if (ui.view !== "chat" || ui.paletteOpen) return;
        e.preventDefault();
        ui.toggleInspectorAdaptive();
      } else if (key === "j" && !e.shiftKey && !e.altKey) {
        if (isEditableFocused()) return;
        e.preventDefault();
        toggleTheme();
      } else if (key === "f" && !e.shiftKey && !e.altKey) {
        if (ui.view !== "chat" || ui.paletteOpen) return;
        e.preventDefault();
        window.dispatchEvent(new CustomEvent("jh:find"));
      }
    };
    document.addEventListener("keydown", onKey);
    window.addEventListener("jh:find", find);
    return () => {
      document.removeEventListener("keydown", onKey);
      window.removeEventListener("jh:find", find);
    };
  }, [toggleSidebarAdaptive, toggleTheme, setPaletteOpen]);
}

export function useMediaQuery(query: string) {
  const [matches, setMatches] = useState(() =>
    typeof window === "undefined" ? false : window.matchMedia(query).matches
  );
  useEffect(() => {
    const mq = window.matchMedia(query);
    const onChange = () => setMatches(mq.matches);
    onChange();
    mq.addEventListener("change", onChange);
    return () => mq.removeEventListener("change", onChange);
  }, [query]);
  return matches;
}
