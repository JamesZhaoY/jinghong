import { useEffect, useLayoutEffect, useRef, type ReactNode } from "react";
import { create } from "zustand";

interface TopbarSlotState {
  owner: symbol | null;
  status: ReactNode;
  actions: ReactNode;
  setSlot: (owner: symbol, slot: { status?: ReactNode; actions?: ReactNode }) => void;
  clearSlot: (owner: symbol) => void;
}

export const useTopbarSlotStore = create<TopbarSlotState>((set, get) => ({
  owner: null,
  status: null,
  actions: null,
  setSlot: (owner, slot) => set({ owner, status: slot.status ?? null, actions: slot.actions ?? null }),
  clearSlot: (owner) => {
    if (get().owner === owner) {
      set({ owner: null, status: null, actions: null });
    }
  },
}));

const useIsomorphicLayoutEffect = typeof window !== "undefined" ? useLayoutEffect : useEffect;

/**
 * Views register their top-bar status pill / primary actions here so the
 * chrome (Topbar) can host them, matching the design where each view's
 * title, status and primary actions live on the single top bar.
 */
export function useTopbarSlot(slot: { status?: ReactNode; actions?: ReactNode }) {
  const ownerRef = useRef<symbol | null>(null);
  if (ownerRef.current === null) ownerRef.current = Symbol("topbar-slot");
  const setSlot = useTopbarSlotStore((s) => s.setSlot);
  const clearSlot = useTopbarSlotStore((s) => s.clearSlot);
  useIsomorphicLayoutEffect(() => {
    setSlot(ownerRef.current!, slot);
  }, [slot.status, slot.actions, setSlot]);
  useIsomorphicLayoutEffect(() => {
    const owner = ownerRef.current!;
    return () => clearSlot(owner);
  }, [clearSlot]);
}
