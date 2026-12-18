import type { DealHealth, Evidence, Fact, RunStatus } from "@/lib/api";
import { Badge } from "./ui/badge";

const STATUS: Record<RunStatus, { label: string; tone: "neutral" | "good" | "warn" | "bad" }> = {
  running: { label: "Running", tone: "neutral" },
  awaiting_approval: { label: "Awaiting approval", tone: "warn" },
  completed: { label: "Completed", tone: "good" },
  failed: { label: "Failed", tone: "bad" },
};

export function StatusBadge({ status }: { status: RunStatus }) {
  const s = STATUS[status];
  return <Badge tone={s.tone}>{s.label}</Badge>;
}

export function HealthBadge({ health }: { health: DealHealth | null }) {
  if (!health) return <span className="text-muted-foreground">—</span>;
  const tone = health.band === "healthy" ? "good" : health.band === "at_risk" ? "warn" : "bad";
  return (
    <Badge tone={tone} aria-label={`Deal health ${health.score} ${health.band}`}>
      {health.score} · {health.band.replace("_", " ")}
    </Badge>
  );
}

export function Quote({ evidence }: { evidence: Evidence }) {
  return (
    <blockquote className="mt-1 border-l-2 border-border pl-3 text-sm text-muted-foreground">
      “{evidence.quote}” <span className="text-xs">({evidence.ref})</span>
    </blockquote>
  );
}

export function factText(f: Fact): string {
  const v = f.value;
  if (typeof v === "string") return v;
  if ("name" in v) return v.title ? `${v.name}, ${v.title}` : v.name;
  return v.amount ? `${v.status} · ${v.amount.toLocaleString()}` : v.status;
}

export function Confidence({ value }: { value: number }) {
  const tone = value >= 0.6 ? "good" : "warn";
  return <Badge tone={tone}>conf {value.toFixed(2)}</Badge>;
}
