import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { useState } from "react";
import { Link, useParams } from "react-router";
import { Confidence, factText, HealthBadge, Quote, StatusBadge } from "@/components/bits";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from "@/components/ui/card";
import { Input } from "@/components/ui/input";
import { Tabs, TabsContent, TabsList, TabsTrigger } from "@/components/ui/tabs";
import type { AccountProfile, DecisionIn, Fact, RunRecord, StoredProposal } from "@/lib/api";
import { useAuth } from "@/lib/auth";
import { fmtDate, fmtValue } from "@/lib/utils";

export function RunDetailPage() {
  const { runId = "" } = useParams();
  const { api } = useAuth();
  const run = useQuery({
    queryKey: ["run", runId],
    queryFn: () => api.run(runId),
    refetchInterval: (q) => (q.state.data?.status === "running" ? 3_000 : false),
  });

  if (run.isPending) return <p className="text-sm text-muted-foreground">Loading…</p>;
  if (run.error) return <p role="alert" className="text-sm text-bad">{run.error.message}</p>;
  const r = run.data;
  const p = r.profile;

  return (
    <div className="space-y-6">
      <div className="flex flex-wrap items-center gap-3">
        <Link to="/" className="text-sm text-muted-foreground hover:underline">← Runs</Link>
        <h1 className="text-xl font-semibold">{p?.account.name ?? r.account_key}</h1>
        <StatusBadge status={r.status} />
        <HealthBadge health={r.health} />
        {r.trace_url && (
          <a className="text-sm text-muted-foreground underline" href={r.trace_url} target="_blank" rel="noreferrer">
            Trace
          </a>
        )}
      </div>
      {r.error && <p role="alert" className="text-sm text-bad">Run failed: {r.error}</p>}
      {r.status === "running" && <p className="text-sm text-muted-foreground">Analysing… this page refreshes itself.</p>}
      {p && (
        <Tabs defaultValue={r.status === "awaiting_approval" ? "proposals" : "profile"}>
          <TabsList>
            <TabsTrigger value="proposals">Proposals ({p.proposed_updates.length})</TabsTrigger>
            <TabsTrigger value="profile">Profile</TabsTrigger>
            <TabsTrigger value="discrepancies">Discrepancies ({p.discrepancies.length})</TabsTrigger>
            <TabsTrigger value="health">Health</TabsTrigger>
            <TabsTrigger value="action">Next action</TabsTrigger>
            <TabsTrigger value="security">Security ({p.security_flags.length})</TabsTrigger>
            <TabsTrigger value="audit">Audit</TabsTrigger>
          </TabsList>
          <TabsContent value="proposals"><Proposals run={r} /></TabsContent>
          <TabsContent value="profile"><Profile profile={p} /></TabsContent>
          <TabsContent value="discrepancies"><Discrepancies profile={p} /></TabsContent>
          <TabsContent value="health"><Health run={r} /></TabsContent>
          <TabsContent value="action"><NextActionView run={r} /></TabsContent>
          <TabsContent value="security"><Security profile={p} /></TabsContent>
          <TabsContent value="audit"><Audit runId={r.run_id} /></TabsContent>
        </Tabs>
      )}
    </div>
  );
}

function FactList({ title, facts }: { title: string; facts: Fact[] }) {
  return (
    <div>
      <h3 className="mb-2 text-sm font-semibold">{title}</h3>
      {facts.length === 0 && <p className="text-sm text-muted-foreground">None found.</p>}
      <ul className="space-y-3">
        {facts.map((f, i) => (
          <li key={i}>
            <div className="flex items-center gap-2 text-sm">
              <span>{factText(f)}</span>
              <Confidence value={f.confidence} />
            </div>
            {f.evidence.map((e, j) => <Quote key={j} evidence={e} />)}
          </li>
        ))}
      </ul>
    </div>
  );
}

function Profile({ profile: p }: { profile: AccountProfile }) {
  const single = [p.budget, p.timeline].filter((f): f is Fact => f !== null);
  return (
    <Card>
      <CardHeader>
        <CardTitle>Account profile</CardTitle>
        <CardDescription>
          {p.opportunity
            ? `${p.opportunity.name} · ${p.opportunity.stage} · CRM amount ${fmtValue(p.opportunity.amount)} · close ${p.opportunity.close_date ?? "—"}`
            : "No open opportunity"}
          . Every fact below quotes the email it came from.
        </CardDescription>
      </CardHeader>
      <CardContent className="grid gap-6 md:grid-cols-2">
        <FactList title="Decision makers" facts={p.decision_makers} />
        <FactList title="Budget and timeline" facts={single} />
        <FactList title="Requirements" facts={p.requirements} />
        <FactList title="Buying signals" facts={p.buying_signals} />
        <FactList title="Risks" facts={p.risks} />
        <div>
          <h3 className="mb-2 text-sm font-semibold">Open questions</h3>
          {p.open_questions.length === 0 && <p className="text-sm text-muted-foreground">None.</p>}
          <ul className="list-disc pl-5 text-sm">{p.open_questions.map((q) => <li key={q}>{q}</li>)}</ul>
        </div>
      </CardContent>
    </Card>
  );
}

function Discrepancies({ profile: p }: { profile: AccountProfile }) {
  return (
    <Card>
      <CardHeader>
        <CardTitle>CRM vs email</CardTitle>
        <CardDescription>
          Confirmed fields: {p.confirmed_fields.length ? p.confirmed_fields.join(", ") : "none"}
        </CardDescription>
      </CardHeader>
      <CardContent className="space-y-4">
        {p.discrepancies.length === 0 && <p className="text-sm text-muted-foreground">No discrepancies.</p>}
        {p.discrepancies.map((d, i) => (
          <div key={i} className="text-sm">
            <div className="flex flex-wrap items-center gap-2">
              <Badge>{d.rule_id}</Badge>
              <span className="font-medium">{d.field}</span>
              <span className="text-muted-foreground">CRM {fmtValue(d.crm_value)} → email {fmtValue(d.email_value)}</span>
              <Confidence value={d.confidence} />
            </div>
            <p className="mt-1 text-muted-foreground">{d.note}</p>
            {d.evidence.map((e, j) => <Quote key={j} evidence={e} />)}
          </div>
        ))}
      </CardContent>
    </Card>
  );
}

function Health({ run }: { run: RunRecord }) {
  const h = run.health;
  if (!h) return <p className="text-sm text-muted-foreground">No health score.</p>;
  return (
    <Card>
      <CardHeader>
        <CardTitle>Deal health {h.score}/100</CardTitle>
        <CardDescription>
          The score is computed by fixed rules (base 80). The summary is {h.narrative_source === "llm" ? "written by the model and checked against these factors" : "a template"}.
        </CardDescription>
      </CardHeader>
      <CardContent className="space-y-4">
        <p className="text-sm">{h.summary}</p>
        {h.top_concern && <p className="text-sm"><span className="font-medium">Top concern:</span> {h.top_concern}</p>}
        <ul className="space-y-3">
          {h.factors.map((f) => (
            <li key={f.id} className="text-sm">
              <span className={f.points < 0 ? "text-bad" : "text-good"}>{f.points > 0 ? `+${f.points}` : f.points}</span>{" "}
              {f.label}
              {f.evidence.map((e, j) => <Quote key={j} evidence={e} />)}
            </li>
          ))}
        </ul>
      </CardContent>
    </Card>
  );
}

function NextActionView({ run }: { run: RunRecord }) {
  const a = run.next_action;
  if (!a) return <p className="text-sm text-muted-foreground">No next action.</p>;
  return (
    <Card>
      <CardHeader>
        <CardTitle>{a.action}</CardTitle>
        <CardDescription>{a.rationale}</CardDescription>
      </CardHeader>
      <CardContent className="space-y-2">
        <p className="text-xs text-muted-foreground">
          Draft ({a.draft_source}). Never sent automatically: copy it into your mail client if you want to use it.
        </p>
        <div className="rounded-md border border-border bg-muted p-3 text-sm">
          <p className="font-medium">Subject: {a.draft_subject}</p>
          <pre className="mt-2 whitespace-pre-wrap font-sans">{a.draft_body}</pre>
        </div>
        <Button variant="outline" size="sm" onClick={() => void navigator.clipboard?.writeText(`${a.draft_subject}\n\n${a.draft_body}`)}>
          Copy draft
        </Button>
      </CardContent>
    </Card>
  );
}

function Security({ profile: p }: { profile: AccountProfile }) {
  return (
    <Card>
      <CardHeader>
        <CardTitle>Withheld paragraphs</CardTitle>
        <CardDescription>
          Email paragraphs that looked like instructions to an AI were removed before the model read the thread.
        </CardDescription>
      </CardHeader>
      <CardContent className="space-y-3">
        {p.security_flags.length === 0 && <p className="text-sm text-muted-foreground">Nothing withheld.</p>}
        {p.security_flags.map((f, i) => (
          <div key={i} className="text-sm">
            <div className="flex items-center gap-2">
              <Badge tone="bad">{f.detector}</Badge>
              <span className="text-muted-foreground">{f.message_id} · score {f.score.toFixed(2)}</span>
            </div>
            <p className="mt-1 text-muted-foreground">{f.excerpt}</p>
          </div>
        ))}
      </CardContent>
    </Card>
  );
}

function Audit({ runId }: { runId: string }) {
  const { api } = useAuth();
  const audit = useQuery({ queryKey: ["audit", runId], queryFn: () => api.audit(runId) });
  if (audit.isPending) return <p className="text-sm text-muted-foreground">Loading…</p>;
  if (audit.error) return <p role="alert" className="text-sm text-bad">{audit.error.message}</p>;
  return (
    <Card>
      <CardHeader>
        <CardTitle>Audit trail</CardTitle>
        <CardDescription>Append-only: the database rejects updates and deletes on this table.</CardDescription>
      </CardHeader>
      <CardContent>
        <ol className="space-y-2 text-sm">
          {audit.data.map((e) => (
            <li key={e.id} className="flex flex-wrap gap-2">
              <span className="text-muted-foreground">{fmtDate(e.at)}</span>
              <span className="font-medium">{e.action}</span>
              <span className="text-muted-foreground">{e.actor}</span>
            </li>
          ))}
        </ol>
      </CardContent>
    </Card>
  );
}

type Choice = { decision: "approve" | "reject"; edited: string };

function Proposals({ run }: { run: RunRecord }) {
  const { api } = useAuth();
  const qc = useQueryClient();
  const proposals = useQuery({ queryKey: ["proposals", run.run_id], queryFn: () => api.proposals(run.run_id) });
  const [choices, setChoices] = useState<Record<string, Choice>>({});
  const decide = useMutation({
    mutationFn: (d: DecisionIn[]) => api.decide(run.run_id, d),
    onSuccess: (res) => {
      qc.setQueryData(["run", run.run_id], res.run);
      qc.setQueryData(["proposals", run.run_id], res.proposals);
      void qc.invalidateQueries({ queryKey: ["runs"] });
      void qc.invalidateQueries({ queryKey: ["audit", run.run_id] });
    },
  });

  if (proposals.isPending) return <p className="text-sm text-muted-foreground">Loading…</p>;
  if (proposals.error) return <p role="alert" className="text-sm text-bad">{proposals.error.message}</p>;
  const list = proposals.data;
  if (list.length === 0) return <p className="text-sm text-muted-foreground">No CRM changes proposed.</p>;

  const pending = list.filter((p) => p.status === "pending");
  const editable = run.status === "awaiting_approval" && pending.length > 0;
  const allDecided = pending.every((p) => choices[p.id]);

  function submit() {
    const ds: DecisionIn[] = pending.map((p) => {
      const c = choices[p.id]!;
      const d: DecisionIn = { proposal_id: p.id, decision: c.decision };
      if (c.decision === "approve" && c.edited.trim() !== "" && c.edited !== fmtRaw(p.proposal.new)) {
        d.new_value = parseEdited(c.edited, p.proposal.new);
      }
      return d;
    });
    decide.mutate(ds);
  }

  return (
    <Card>
      <CardHeader>
        <CardTitle>Proposed CRM updates</CardTitle>
        <CardDescription>
          {editable
            ? "Approve, reject or edit each change. Nothing is written to Salesforce until you submit."
            : "Decisions recorded."}
        </CardDescription>
      </CardHeader>
      <CardContent className="space-y-5">
        {list.map((sp) => (
          <ProposalRow
            key={sp.id}
            sp={sp}
            editable={editable && sp.status === "pending"}
            choice={choices[sp.id]}
            onChange={(c) => setChoices((prev) => ({ ...prev, [sp.id]: c }))}
          />
        ))}
        {editable && (
          <div className="flex items-center gap-3">
            <Button onClick={submit} disabled={!allDecided || decide.isPending}>
              {decide.isPending ? "Submitting…" : "Submit decisions"}
            </Button>
            {!allDecided && <span className="text-xs text-muted-foreground">Decide every proposal to submit.</span>}
          </div>
        )}
        {decide.error && <p role="alert" className="text-sm text-bad">{decide.error.message}</p>}
      </CardContent>
    </Card>
  );
}

function ProposalRow({
  sp,
  editable,
  choice,
  onChange,
}: {
  sp: StoredProposal;
  editable: boolean;
  choice: Choice | undefined;
  onChange: (c: Choice) => void;
}) {
  const p = sp.proposal;
  const label = `${p.sobject}.${p.field}`;
  const tone = sp.status === "applied" ? "good" : sp.status === "rejected" || sp.status === "failed" ? "bad" : "neutral";
  return (
    <div className="rounded-md border border-border p-3" data-testid={`proposal-${sp.id}`}>
      <div className="flex flex-wrap items-center gap-2 text-sm">
        <Badge>{p.rule_id}</Badge>
        <span className="font-medium">{label}</span>
        <span className="text-muted-foreground">{fmtValue(p.old)} → {fmtValue(p.new)}</span>
        <Confidence value={p.confidence} />
        <Badge tone={tone}>{sp.status.replace("_", " ")}</Badge>
        {sp.reviewer && <span className="text-xs text-muted-foreground">by {sp.reviewer}</span>}
      </div>
      {p.evidence.map((e, j) => <Quote key={j} evidence={e} />)}
      {sp.result_note && <p className="mt-1 text-xs text-muted-foreground">{sp.result_note}</p>}
      {editable && (
        <div className="mt-3 flex flex-wrap items-center gap-2">
          <Button
            size="sm"
            variant={choice?.decision === "approve" ? "good" : "outline"}
            aria-pressed={choice?.decision === "approve"}
            onClick={() => onChange({ decision: "approve", edited: choice?.edited ?? fmtRaw(p.new) })}
          >
            Approve
          </Button>
          <Button
            size="sm"
            variant={choice?.decision === "reject" ? "bad" : "outline"}
            aria-pressed={choice?.decision === "reject"}
            onClick={() => onChange({ decision: "reject", edited: "" })}
          >
            Reject
          </Button>
          {choice?.decision === "approve" && typeof p.new !== "object" && (
            <Input
              className="w-56"
              aria-label={`Value for ${label}`}
              value={choice.edited}
              onChange={(e) => onChange({ decision: "approve", edited: e.target.value })}
            />
          )}
        </div>
      )}
    </div>
  );
}

function fmtRaw(v: unknown): string {
  return v === null || v === undefined ? "" : typeof v === "object" ? JSON.stringify(v) : String(v);
}

function parseEdited(text: string, original: unknown): unknown {
  if (typeof original === "number") {
    const n = Number(text.replace(/[,\s$£€]/g, ""));
    return Number.isFinite(n) ? n : text;
  }
  return text;
}
