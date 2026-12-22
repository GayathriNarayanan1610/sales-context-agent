# Sales Context Intelligence Agent

Multi-agent system that combines Salesforce CRM records with sales email threads into one
evidence-backed account profile. Every extracted fact carries a verbatim quote and a computed
confidence score. Email and CRM conflicts are flagged, never silently overwritten, and CRM
updates are only proposed. A human approves them before anything is written back (Phase 2).

> Status: **Phase 4 of 4.** Multi-agent over A2A, Postgres-checkpointed approval gate,
> idempotent CRM writer, deal health, next-best-action, Langfuse tracing, REST API and MCP
> server (Phase 2). React review UI with Google sign-in, read-only Gmail source, PII redaction
> before the LLM, prompt-injection screening, pgvector thread memory and change-triggered runs
> over Pub/Sub (Phase 3). Phase 4 deploys it all to GCP: Cloud Run, Cloud SQL, Pub/Sub push,
> Secret Manager and Cloud Scheduler, defined in Terraform and deployed from GitHub Actions
> with Workload Identity Federation.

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

## Deploy to GCP (Phase 4)

```
            browser (Google sign-in)                    MCP client (gcloud run services proxy)
                 |            |                                   |
            sca-web       sca-api  <------- X-API-Key ------- sca-mcp
          (public, nginx) (public; app checks ID token / API key)
                              |  ID token (sca-supervisor)
               +--------------+---------------+
               v                              v
        sca-email-agent                 sca-risk-agent          (IAM: supervisor only)
               |
   Cloud SQL Postgres 16 + pgvector  <---- sca-api, sca-worker, agents, watcher (/cloudsql)

 Cloud Scheduler -> sca-watcher job -> Pub/Sub account-events -> push (OIDC) -> sca-worker
                                                          \-> dead-letter after 5 attempts
```

| Piece | GCP resource | Notes |
| --- | --- | --- |
| API, agents, MCP, worker, UI | Cloud Run services (one `app` image, one `web` image) | scale to zero; API keeps CPU for background runs |
| Service-to-service auth | Google ID tokens (`SCA_A2A_AUTH=google`) | Cloud Run IAM verifies the signature; the app re-checks audience and caller |
| Event worker | Pub/Sub **push** subscription -> `POST /pubsub/push` | concurrency 1, one instance; 2xx acks, 5xx retries with backoff |
| Watchers | Cloud Run job + Cloud Scheduler (`*/5 * * * *`) | `sca watch --once`; cursors in Postgres |
| Database | Cloud SQL Postgres 16 (pgvector) | no authorised networks; connector only; PITR backups |
| Secrets | Secret Manager, one accessor binding per consumer | Gmail token is mounted as a file |
| CI/CD | `deploy.yml` after `ci` passes on main | WIF, no JSON keys; the deployer can only roll images |

Terraform owns configuration; deploys only swap images, so Terraform ignores image changes.

### One-time setup

You need `gcloud`, `terraform` (>= 1.9) and Docker. Commands are for bash; replace the IDs.

```bash
export PROJECT_ID=your-gcp-project REGION=europe-west1
gcloud auth login && gcloud auth application-default login
gcloud config set project $PROJECT_ID
gcloud services enable cloudresourcemanager.googleapis.com serviceusage.googleapis.com \
  iam.googleapis.com pubsub.googleapis.com storage.googleapis.com
gcloud beta services identity create --service=pubsub.googleapis.com   # Pub/Sub's service agent

# 1. State bucket (once)
gcloud storage buckets create gs://$PROJECT_ID-tfstate --location=$REGION --uniform-bucket-level-access
gcloud storage buckets update gs://$PROJECT_ID-tfstate --versioning

# 2. Variables
cp infra/terraform/terraform.tfvars.example infra/terraform/terraform.tfvars   # edit it
make tf-init PROJECT_ID=$PROJECT_ID

# 3. Registry and empty secrets first, then the first images and your LLM key
#    (services need an image and every secret in populated_secrets to start)
terraform -chdir=infra/terraform apply -target=google_artifact_registry_repository.sca \
  -target=google_secret_manager_secret.s
make deploy-bootstrap PROJECT_ID=$PROJECT_ID REGION=$REGION GOOGLE_CLIENT_ID=<oauth client id>
printf %s "$ANTHROPIC_KEY" | gcloud secrets versions add sca-anthropic-api-key --data-file=-

# 4. Everything else
make tf-plan && make tf-apply
```

**Secrets.** Terraform generates the database URL and the API key. Add the others you
use (`terraform output secrets_to_populate`), list them in `populated_secrets` in
`terraform.tfvars`, and apply again:

```bash
gcloud secrets versions add sca-gmail-token --data-file=.secrets/gmail-token.json
gcloud secrets versions access latest --secret=sca-api-key    # the key for the CLI and MCP
```

**Google sign-in.** Add `terraform output -raw web_url` to the OAuth client's authorised
JavaScript origins.

**GitHub deploys.** Set these repository variables (Settings -> Secrets and variables ->
Actions -> Variables) from `terraform output`, and create a `production` environment:
`GCP_PROJECT_ID`, `GCP_REGION`, `GCP_WIF_PROVIDER` (`workload_identity_provider`),
`GCP_DEPLOYER_SA` (`deployer_service_account`), `SCA_API_URL` (`api_url`), and
optionally `SCA_GOOGLE_CLIENT_ID`. Every push to main that passes CI then deploys; until the
variables exist the workflow skips. `make deploy PROJECT_ID=...` does the same by hand.

**MCP.** The MCP server is IAM-protected. Grant yourself `roles/run.invoker` on `sca-mcp`,
then `gcloud run services proxy sca-mcp --region $REGION --port 8200` and point your MCP
client at `http://localhost:8200/mcp`.

**Organisation policy.** The API and UI need `allUsers` as invoker. Projects under an
organisation with Domain Restricted Sharing (`iam.allowedPolicyMemberDomains`) must allow it
for this project, or put the two behind a load balancer with IAP instead.

**Cost.** Everything scales to zero except Cloud SQL (`db-f1-micro` by default) and the
API, which keeps CPU allocated while it has an instance. Tear a demo down with
`deletion_protection = false`, `terraform apply`, then `terraform destroy`.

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
  events/        event bus (memory / Pub/Sub), worker (pull and Cloud Run push), watchers
  api/           REST API, API-key and Google ID-token auth
  services/      A2A agent apps and clients
  mcp_server/    read and analyse tools for MCP clients
  storage/       Postgres and in-memory stores
  cli.py         `sca analyse | approve | audit | worker | watch | trigger | gmail-auth | ...`
web/             review UI (React, Vite, Tailwind, TanStack Query, Vitest + MSW)
infra/terraform/ GCP: Cloud Run, Cloud SQL, Pub/Sub, Secret Manager, Scheduler, WIF
infra/scripts/   deploy.sh (build, push, roll out; used by make deploy and CI)
tests/unit/      unit tests (no network)
evals/           golden set, metrics, eval suites, injection cases, cassettes
```
