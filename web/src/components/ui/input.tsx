import type { ComponentProps } from "react";
import { cn } from "@/lib/utils";

export function Input({ className, ...p }: ComponentProps<"input">) {
  return (
    <input
      className={cn(
        "h-9 w-full rounded-md border border-border bg-white px-3 text-sm outline-none focus:ring-2 focus:ring-primary/20",
        className,
      )}
      {...p}
    />
  );
}
