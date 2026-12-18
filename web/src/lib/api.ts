// Types mirror the API's JSON (generated from the Pydantic models' output).

export type RunStatus = "running" | "awaiting_approval" | "completed" | "failed";
export type ProposalStatus =
  | "pending"
  | "approved"
  | "rejected"
  | "applied"
  | "skipped_duplicate"
  | "skipped_stale"
  | "failed";

export interface Evidence {
  source: "email" | "crm";
  ref: string;
  quote: string;
  char_span: [number, number] | null;
}

export interface Fact {
  kind: string;
  value: string | { name: string; title?: string | null } | { status: string; amount?: number | null };
  confidence: number;
  evidence: Evidence[];
  confidence_reasons: string[];
}

export interface Discrepancy {
  rule_id: string;
  field: string;
  status: string;
  crm_value: unknown;
  email_value: unknown;
  confidence: number;
  evidence: Evidence[];
  note: string;
}

export interface ProposedUpdate {
  sobject: "Opportunity" | "Contact";
  record_id: string | null;
  field: string;
  old: unknown;
  new: unknown;
  rule_id: string;
  confidence: number;
  evidence: Evidence[];
}

export interface SecurityFlag {
  message_id: string;
  detector: string;
  score: number;
  excerpt: string;
}

export interface AccountProfile {
  account: { id: string; key: string; name: string; industry?: string | null; domain?: string | null };
  opportunity: { name: string; stage: string; amount: number | null; close_date: string | null } | null;
  requirements: Fact[];
  buying_signals: Fact[];
  decision_makers: Fact[];
  budget: Fact | null;
  timeline: Fact | null;
  risks: Fact[];
  confirmed_fields: string[];
  discrepancies: Discrepancy[];
  proposed_updates: ProposedUpdate[];
  open_questions: string[];
  security_flags: SecurityFlag[];
}

export interface HealthFactor {
  id: string;
  label: string;
  points: number;
  evidence: Evidence[];
}

export interface DealHealth {
  score: number;
  band: "healthy" | "at_risk" | "critical";
  factors: HealthFactor[];
  summary: string;
  top_concern: string | null;
  narrative_source: "llm" | "template";
}

export interface NextAction {
  action: string;
  rationale: string;
  draft_subject: string;
  draft_body: string;
  draft_source: "llm" | "template";
}

export interface RunRecord {
  run_id: string;
  account_key: string;
  status: RunStatus;
  created_at: string;
  updated_at: string;
  profile: AccountProfile | null;
  health: DealHealth | null;
  next_action: NextAction | null;
  trace_url: string | null;
  error: string | null;
}

export interface StoredProposal {
  id: string;
  run_id: string;
  proposal: ProposedUpdate;
  status: ProposalStatus;
  reviewer: string | null;
  result_note: string | null;
}

export interface AuditEvent {
  id: number;
  at: string;
  actor: string;
  action: string;
  detail: Record<string, unknown>;
}

export interface Me {
  kind: "reviewer" | "service";
  email: string | null;
  name: string | null;
}

export interface DecisionIn {
  proposal_id: string;
  decision: "approve" | "reject";
  new_value?: unknown;
  comment?: string;
}

export class ApiError extends Error {
  constructor(
    public status: number,
    message: string,
  ) {
    super(message);
  }
}

export const API_URL: string = import.meta.env.VITE_API_URL ?? "http://localhost:8000";

export function createApi(getToken: () => string | null) {
  async function call<T>(path: string, init: RequestInit = {}): Promise<T> {
    const token = getToken();
    const res = await fetch(`${API_URL}${path}`, {
      ...init,
      headers: {
        "Content-Type": "application/json",
        ...(token ? { Authorization: `Bearer ${token}` } : {}),
        ...init.headers,
      },
    });
    if (!res.ok) {
      let detail = res.statusText;
      try {
        detail = (await res.json()).detail ?? detail;
      } catch {
        /* non-JSON error body */
      }
      throw new ApiError(res.status, String(detail));
    }
    return (await res.json()) as T;
  }

  return {
    me: () => call<Me>("/v1/me"),
    runs: (status?: RunStatus) => call<RunRecord[]>(`/v1/runs${status ? `?status=${status}` : ""}`),
    run: (id: string) => call<RunRecord>(`/v1/runs/${id}`),
    proposals: (id: string) => call<StoredProposal[]>(`/v1/runs/${id}/proposals`),
    audit: (id: string) => call<AuditEvent[]>(`/v1/runs/${id}/audit`),
    start: (accountKey: string) =>
      call<{ run_id: string; status: RunStatus }>("/v1/runs", {
        method: "POST",
        body: JSON.stringify({ account_key: accountKey }),
      }),
    decide: (id: string, decisions: DecisionIn[]) =>
      call<{ run: RunRecord; proposals: StoredProposal[] }>(`/v1/runs/${id}/decisions`, {
        method: "POST",
        // the API records the signed-in email as reviewer; this field is ignored for reviewers
        body: JSON.stringify({ decisions: decisions.map((d) => ({ ...d, reviewer: "ui" })) }),
      }),
  };
}

export type Api = ReturnType<typeof createApi>;
