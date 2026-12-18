import { useMutation, useQuery } from "@tanstack/react-query";
import { useState } from "react";
import { Link, useNavigate } from "react-router";
import { HealthBadge, StatusBadge } from "@/components/bits";
import { Button } from "@/components/ui/button";
import { Card, CardContent, CardDescription, CardHeader, CardTitle } from "@/components/ui/card";
import { Input } from "@/components/ui/input";
import type { RunStatus } from "@/lib/api";
import { useAuth } from "@/lib/auth";
import { fmtDate } from "@/lib/utils";

export function RunsPage({ status, title }: { status?: RunStatus; title: string }) {
  const { api } = useAuth();
  const runs = useQuery({ queryKey: ["runs", status], queryFn: () => api.runs(status), refetchInterval: 10_000 });
  return (
    <div className="space-y-6">
      {!status && <StartRun />}
      <Card>
        <CardHeader>
          <CardTitle>{title}</CardTitle>
          {status === "awaiting_approval" && (
            <CardDescription>Nothing is written to the CRM until you decide every proposal.</CardDescription>
          )}
        </CardHeader>
        <CardContent>
          {runs.isPending && <p className="text-sm text-muted-foreground">Loading…</p>}
          {runs.error && <p role="alert" className="text-sm text-bad">{runs.error.message}</p>}
          {runs.data?.length === 0 && <p className="text-sm text-muted-foreground">Nothing here.</p>}
          {!!runs.data?.length && (
            <table className="w-full text-sm">
              <thead className="text-left text-muted-foreground">
                <tr>
                  <th className="py-2 font-medium">Account</th>
                  <th className="font-medium">Status</th>
                  <th className="font-medium">Deal health</th>
                  <th className="font-medium">Proposals</th>
                  <th className="font-medium">Updated</th>
                </tr>
              </thead>
              <tbody>
                {runs.data.map((r) => (
                  <tr key={r.run_id} className="border-t border-border">
                    <td className="py-2">
                      <Link className="font-medium underline-offset-4 hover:underline" to={`/runs/${r.run_id}`}>
                        {r.profile?.account.name ?? r.account_key}
                      </Link>
                      <span className="ml-2 text-xs text-muted-foreground">{r.account_key}</span>
                    </td>
                    <td><StatusBadge status={r.status} /></td>
                    <td><HealthBadge health={r.health} /></td>
                    <td>{r.profile?.proposed_updates.length ?? "—"}</td>
                    <td className="text-muted-foreground">{fmtDate(r.updated_at)}</td>
                  </tr>
                ))}
              </tbody>
            </table>
          )}
        </CardContent>
      </Card>
    </div>
  );
}

function StartRun() {
  const { api } = useAuth();
  const navigate = useNavigate();
  const [key, setKey] = useState("");
  const start = useMutation({
    mutationFn: () => api.start(key.trim()),
    onSuccess: (r) => navigate(`/runs/${r.run_id}`),
  });
  return (
    <Card>
      <CardHeader>
        <CardTitle>Analyse an account</CardTitle>
        <CardDescription>Reads Salesforce and the account's email, then proposes CRM updates for review.</CardDescription>
      </CardHeader>
      <CardContent>
        <form
          className="flex gap-2"
          onSubmit={(e) => {
            e.preventDefault();
            if (key.trim()) start.mutate();
          }}
        >
          <Input aria-label="Account key" placeholder="ACC-002" value={key} onChange={(e) => setKey(e.target.value)} />
          <Button type="submit" disabled={!key.trim() || start.isPending}>
            {start.isPending ? "Starting…" : "Analyse"}
          </Button>
        </form>
        {start.error && <p role="alert" className="mt-2 text-sm text-bad">{start.error.message}</p>}
      </CardContent>
    </Card>
  );
}
