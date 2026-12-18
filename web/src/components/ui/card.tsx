import type { ComponentProps } from "react";
import { cn } from "@/lib/utils";

export function Card({ className, ...p }: ComponentProps<"div">) {
  return <div className={cn("rounded-xl border border-border bg-white shadow-xs", className)} {...p} />;
}
export function CardHeader({ className, ...p }: ComponentProps<"div">) {
  return <div className={cn("flex flex-col gap-1 p-5 pb-3", className)} {...p} />;
}
export function CardTitle({ className, ...p }: ComponentProps<"h3">) {
  return <h3 className={cn("text-base font-semibold", className)} {...p} />;
}
export function CardDescription({ className, ...p }: ComponentProps<"p">) {
  return <p className={cn("text-sm text-muted-foreground", className)} {...p} />;
}
export function CardContent({ className, ...p }: ComponentProps<"div">) {
  return <div className={cn("p-5 pt-0", className)} {...p} />;
}
