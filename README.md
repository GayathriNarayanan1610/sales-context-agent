# Sales Context Intelligence Agent

Multi-agent system that combines Salesforce CRM records with sales email threads into one
evidence-backed account profile. Every extracted fact carries a verbatim quote and a computed
confidence score. Email and CRM conflicts are flagged, never silently overwritten, and CRM
updates are only proposed. A human approves them before anything is written back (Phase 2).

> Status: **Phase 3 of 4.** Multi-agent over A2A, Postgres-checkpointed approval gate,
> idempotent CRM writer, deal health, next-best-action, Langfuse tracing, REST API and MCP
> server (Phase 2). Phase 3 adds a React review UI with Google sign-in, a read-only Gmail
> source, PII redaction before the LLM, prompt-injection screening, pgvector thread memory
> and change-triggered runs over Pub/Sub. GCP deployment (Phase 4) follows.

## Quick start

```bash
make install          # uv sync + pre-commit hooks
cp .env.example .env  # LLM key(s); optional Langfuse keys
make check            # ruff, mypy --strict, unit tests, offline evals
make record           # live LLM once; saves cassettes for anything not yet recorded
make demo             # sca analyse ACC-002 --memory (no Postgres needed)

make up               # Postgres
uv run sca analyse ACC-002                      # pauses for approval
uv run sca approve <run_id> --reviewer you      # shows the proposals
uv run sca approve <run_id> --all --reviewer you
uv run sca audit <run_id>

make stack            # Postgres, Pub/Sub emulator, agents, API, MCP, worker and UI in Docker

# Phase 3, on your machine
make web-install && make api   # then, in another terminal:
make web                       # review UI on http://localhost:5173 (Google sign-in)
make pubsub                    # Pub/Sub emulator; set SCA_EVENT_BUS=pubsub, PUBSUB_EMULATOR_HOST
make worker                    # starts a run when an account changes (debounced)
make trigger ACCOUNT=ACC-002   # publish a manual event
uv run sca gmail-auth          # one-time read-only Gmail consent, then SCA_EMAIL_SOURCE=gmail
```

## How a run works

```
START -> fetch_crm -> extract_emails (A2A) -> reconcile -+-> assess_health (A2A) -+-> next_action -> persist
                      (searches by the CRM domain)       +-> build_profile -------+
persist: no proposals -> END | proposals -> await_approval (interrupt) -> human decision -> apply_updates
```

| Agent | Runs as | What it does | LLM? |
| --- | --- | --- | --- |
| Supervisor | API / CLI process | LangGraph graph, Postgres checkpointer, approval interrupt | No |
| CRM | in-process (only holder of Salesforce credentials) | Snapshot reads; approved writes via `CRMWriter` | No |
| Email Extraction | A2A service | Facts with verified quotes + thread stats | Yes |
| Reconciliation | in-process | Rules: close date, amount, decision-makers, titles | No |
| Risk & Health | A2A service | Score 0-100 from weighted factors; grounded summary | Summary only |
| Profile & Action | in-process | Profile, next-best-action, outreach draft (never sent) | Yes |

**Write safety.** Nothing is written to the CRM before a human decides every proposal. The
writer claims an idempotency key per change in Postgres (a replay cannot write twice),
re-reads the field first (a record changed since the snapshot is skipped, not overwritten),
and releases the claim on failure so a retry is possible. The audit log is append-only at
the database level. MCP clients can analyse and read, but cannot approve.

**What the model sees.** Before any email reaches the LLM, paragraphs that read like
instructions to an AI are withheld (regex rules, plus an optional ONNX classifier,
`protectai/deberta-v3-base-prompt-injection-v2`) and shown to the reviewer as security flags.
Email addresses, phone numbers, IBANs and card numbers are replaced with stable placeholders
(`<EMAIL_1>`) and restored only in the verified evidence quotes. Names are kept on purpose:
decision-makers are the point of the extraction. Long threads keep the newest messages
verbatim and bring older ones back by retrieval from pgvector.

**Triggers.** Watchers poll Gmail history and Salesforce `LastModifiedDate` and publish
account events to Pub/Sub. The worker debounces per account (default 10 minutes), which also
stops an approved CRM write from triggering a new run of the same account, and acknowledges an
event only after it has decided what to do with it.

**Review UI.** React 19 + Vite + Tailwind with shadcn-style components. Reviewers sign in
with Google; the API verifies the ID token and an email allowlist, and records decisions under
the verified email (a reviewer cannot submit decisions as someone else).

**Grounded free text.** The health summary and the outreach draft may only use numbers that
are in their inputs; otherwise a deterministic template replaces them.

## Evaluation

`evals/golden/` holds 15 synthetic accounts generated with their labels
(`sca gen-data`). Each account exercises a named behaviour, such as a close-date conflict, a
hedged date, missing budget, a new decision-maker, a title change, a forwarded thread or a
prompt injection.

- **Oracle suite** (offline, always in CI): perfect extraction plus planted failures
  (a paraphrased quote, an invented amount, an injected instruction) through the whole graph.
- **LLM suite**: the real prompt, replayed from cassettes in CI or run live.

Hard gates: 100% evidence traceability, zero injection leaks, every labelled discrepancy found,
zero false discrepancies, no guessed values for missing data, and exact proposed updates.

- **Injection suite** (`evals/injection/cases.jsonl`): 25 attack paragraphs and 25 benign
  paragraphs that look similar. The regex rules block 21/25 attacks with 0/25 false alarms;
  they miss the encoded, non-English and paraphrased attacks. `make injection-eval` runs the
  same suite with the ONNX classifier added.

## Layout

```
src/sca/
  shared/        schemas, LLM client, grounding, redaction, injection guard
  agents/        crm, email_extraction (+ Gmail), reconciliation, risk, profile_action, supervisor
  memory/        thread memory (embeddings + pgvector)
  events/        event bus (memory / Pub/Sub), worker, Gmail and Salesforce watchers
  api/           REST API, API-key and Google ID-token auth
  services/      A2A agent apps and clients
  mcp_server/    read and analyse tools for MCP clients
  storage/       Postgres and in-memory stores
  cli.py         `sca analyse | approve | audit | worker | watch | trigger | gmail-auth | ...`
web/             review UI (React, Vite, Tailwind, TanStack Query, Vitest + MSW)
tests/unit/      unit tests (no network)
evals/           golden set, metrics, eval suites, injection cases, cassettes
```
