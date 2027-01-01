import * as SwitchPrimitive from "@radix-ui/react-switch";
import * as React from "react";
import { cn } from "./cn";

export const Switch = React.forwardRef<
  React.ComponentRef<typeof SwitchPrimitive.Root>,
  React.ComponentPropsWithoutRef<typeof SwitchPrimitive.Root>
>(function Switch({ className, ...props }, ref) {
  return (
    <SwitchPrimitive.Root
      ref={ref}
      className={cn(
        "peer inline-flex h-[18px] w-[32px] shrink-0 cursor-pointer items-center rounded-full border border-[var(--jh-line-strong)] bg-[var(--jh-subtle)] p-[2px] transition-colors duration-150",
        "data-[state=checked]:border-transparent data-[state=checked]:bg-[var(--jh-brand)] focus-visible:outline-none focus-visible:ring-2 focus-visible:ring-[var(--jh-brand-line)]",
        "disabled:cursor-not-allowed disabled:opacity-45",
        className,
      )}
      {...props}
    >
      <SwitchPrimitive.Thumb
        className={cn(
          "pointer-events-none block h-[14px] w-[14px] rounded-full bg-[var(--jh-control-knob)] shadow-sm transition-transform duration-200 ease-[cubic-bezier(0.34,1.56,0.64,1)]",
          "translate-x-0 data-[state=checked]:translate-x-[14px]",
        )}
      />
    </SwitchPrimitive.Root>
  );
});
