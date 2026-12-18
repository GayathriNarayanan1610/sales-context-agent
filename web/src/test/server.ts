import { http, HttpResponse } from "msw";
import { setupServer } from "msw/node";
import fixtures from "./fixtures/api.json";

export const API = "http://localhost:8000";
export const calls: { decisions: unknown[] } = { decisions: [] };

export const handlers = [
  http.get(`${API}/v1/me`, ({ request }) =>
    request.headers.get("Authorization") === "Bearer good"
      ? HttpResponse.json({ kind: "reviewer", email: "reviewer@example.com", name: "Rev" })
      : HttpResponse.json({ detail: "not on the reviewer allowlist" }, { status: 403 }),
  ),
  http.get(`${API}/v1/runs`, ({ request }) => {
    const status = new URL(request.url).searchParams.get("status");
    const all = [fixtures.pending_run, fixtures.completed_run, fixtures.flagged_run];
    return HttpResponse.json(status ? all.filter((r) => r.status === status) : all);
  }),
  http.get(`${API}/v1/runs/:id`, ({ params }) => {
    const r = [fixtures.pending_run, fixtures.completed_run, fixtures.flagged_run].find((x) => x.run_id === params.id);
    return r ? HttpResponse.json(r) : HttpResponse.json({ detail: "run not found" }, { status: 404 });
  }),
  http.get(`${API}/v1/runs/:id/proposals`, ({ params }) =>
    HttpResponse.json(params.id === fixtures.pending_run.run_id ? fixtures.proposals : []),
  ),
  http.get(`${API}/v1/runs/:id/audit`, () => HttpResponse.json(fixtures.audit)),
  http.post(`${API}/v1/runs/:id/decisions`, async ({ request }) => {
    const body = (await request.json()) as { decisions: unknown[] };
    calls.decisions.push(body);
    return HttpResponse.json({
      run: { ...fixtures.pending_run, status: "completed" },
      proposals: fixtures.proposals.map((p) => ({ ...p, status: "applied", reviewer: "reviewer@example.com" })),
    });
  }),
];

export const server = setupServer(...handlers);
