.PHONY: install check lint type test test-pg eval record live-eval demo data up down stack logs api \
	web web-install web-check pubsub worker watch watch-stack trigger injection-eval \
	tf-init tf-validate tf-plan tf-apply deploy-bootstrap deploy

install:            ## create .venv and install everything, plus git hooks
	uv sync
	uv run pre-commit install

lint:
	uv run ruff check .
	uv run ruff format --check .

type:
	uv run mypy

test:               ## unit tests + offline evals (oracle + replayed cassettes)
	uv run pytest -m "not live" -q

test-pg: export SCA_TEST_DATABASE_URL := postgresql://sca:sca_local_only@localhost:5432/sca
test-pg:            ## same, plus Postgres store/checkpointer tests (needs `make up`)
	uv run pytest -m "not live" -q

check: lint type test web-check  ## what CI runs (CI also sets SCA_TEST_DATABASE_URL)

eval:               ## golden-set evals with the scorecard printed
	uv run pytest evals -m eval -s -q

record: export SCA_LLM_MODE := record
record:             ## call the real LLM once and save cassettes for offline replay
	uv run pytest evals -m eval -s -q -k llm

live-eval: export SCA_LLM_MODE := live
live-eval:          ## real LLM, nothing recorded
	uv run pytest evals -m eval -s -q -k llm

demo:               ## analyse one account in memory (no Postgres needed)
	uv run sca analyse ACC-002 --memory

data:               ## regenerate the synthetic golden set
	uv run sca gen-data

up:                 ## Postgres only (CLI, approvals, pg tests)
	docker compose up -d postgres

stack:              ## Postgres + email-agent + risk-agent + API + MCP, all in Docker
	docker compose --profile stack up -d --build

api:                ## run the API locally (selector loop: psycopg needs it on Windows)
	uv run uvicorn --factory sca.api.app:app --loop asyncio:SelectorEventLoop --port 8000

# --- Phase 3 ---
web-install:        ## install the review UI's npm packages
	cd web && npm ci

web:                ## review UI dev server on http://localhost:5173 (needs `make api`)
	cd web && npm run dev

web-check:          ## UI typecheck + tests + production build
	cd web && npm run typecheck && npm test && npm run build

pubsub:             ## Pub/Sub emulator only (localhost:8085)
	docker compose up -d pubsub

worker:             ## consume account events and start runs (needs `make up pubsub`)
	uv run sca worker

watch:              ## poll Salesforce for opportunity changes (add --gmail once authorised)
	uv run sca watch --salesforce

watch-stack:        ## the watcher container (SCA_WATCH_ARGS in .env picks the sources)
	docker compose --profile stack --profile watch up -d --build

trigger:            ## publish a manual event: make trigger ACCOUNT=ACC-002
	uv run sca trigger $(ACCOUNT)

injection-eval: export SCA_INJECTION_CLASSIFIER := true
injection-eval:     ## injection suite with the ONNX classifier (needs `uv sync --extra guard`)
	uv run pytest evals/suites/test_injection.py -s -q

# --- Phase 4: GCP (Cloud Run + Cloud SQL + Pub/Sub), see README "Deploy to GCP" ---
TF := terraform -chdir=infra/terraform
REGION ?= europe-west1

tf-init:            ## terraform init with the GCS state bucket: make tf-init PROJECT_ID=...
	$(TF) init -backend-config="bucket=$(PROJECT_ID)-tfstate"

tf-validate:        ## format check + validate, no GCP access needed
	$(TF) fmt -check -recursive
	$(TF) init -backend=false -input=false
	$(TF) validate

tf-plan:
	$(TF) plan -out=sca.tfplan

tf-apply:
	$(TF) apply sca.tfplan

deploy-bootstrap:   ## first image push, before the services exist: make deploy-bootstrap PROJECT_ID=...
	PROJECT_ID=$(PROJECT_ID) REGION=$(REGION) GOOGLE_CLIENT_ID=$(GOOGLE_CLIENT_ID) TAG=bootstrap bash infra/scripts/deploy.sh --push-only

deploy:             ## build, push and roll every Cloud Run service: make deploy PROJECT_ID=...
	PROJECT_ID=$(PROJECT_ID) REGION=$(REGION) GOOGLE_CLIENT_ID=$(GOOGLE_CLIENT_ID) \
		bash infra/scripts/deploy.sh

logs:
	docker compose --profile stack logs -f --tail=50

down:
	docker compose --profile stack down
