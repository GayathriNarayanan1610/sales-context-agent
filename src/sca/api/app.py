"""REST API for runs and approvals. The Phase 3 review UI and the MCP server both use it.

    POST /v1/runs                          start an analysis (202; ?wait=true blocks until done)
    GET  /v1/runs?status=awaiting_approval list runs
    GET  /v1/runs/{run_id}                 profile, health, next action, status
    GET  /v1/runs/{run_id}/proposals       proposed CRM updates and their status
    POST /v1/runs/{run_id}/decisions       approve / reject / edit every pending proposal
    GET  /v1/runs/{run_id}/audit           append-only audit trail
    GET  /v1/me                            who the caller is (UI uses it after sign-in)
    GET  /health, /healthz                 liveness (Cloud Run reserves some public paths
                                           ending in z, so check /health from outside)

Auth: `X-API-Key` for services (CLI, MCP, CI), or a Google ID token for reviewers using the UI
(see api/auth.py). A reviewer's decisions are always recorded under their verified email.
"""

import asyncio
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import datetime
from typing import Annotated, Any

from fastapi import Depends, FastAPI, Header, HTTPException, Query, Request
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, Field

from sca.api.auth import Authenticator, Principal, TokenVerifier
from sca.config import Settings, get_settings
from sca.runs.service import DecisionError, RunService, open_service
from sca.shared.schemas import AuditEvent, Decision, RunRecord, RunStatus, StoredProposal
from sca.shared.tracing import Tracer, get_tracer

log = logging.getLogger(__name__)


class StartRun(BaseModel):
    account_key: str = Field(pattern=r"^[A-Za-z0-9_-]{1,40}$")
    as_of: datetime | None = None


class DecisionsIn(BaseModel):
    decisions: list[Decision] = Field(min_length=1)


def create_app(
    settings: Settings | None = None,
    tracer: Tracer | None = None,
    service: RunService | None = None,  # tests inject an in-memory service
    verifier: TokenVerifier | None = None,  # tests inject a fake Google token verifier
) -> FastAPI:
    settings = settings or get_settings()
    tracer = tracer or get_tracer()
    keys = [k.strip() for k in settings.api_keys.split(",") if k.strip()]
    authenticate = Authenticator(
        api_keys=keys,
        client_id=settings.google_client_id,
        reviewers=[e.strip() for e in settings.reviewer_emails.split(",") if e.strip()],
        **({"verifier": verifier} if verifier else {}),
    )
    background: set[asyncio.Task[Any]] = set()

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        if service is not None:
            app.state.svc = service
            yield
            return
        async with open_service(settings, tracer) as svc:
            app.state.svc = svc
            yield

    app = FastAPI(title="Sales Context Intelligence API", version="0.3.0", lifespan=lifespan)
    app.add_middleware(
        CORSMiddleware,
        allow_origins=[o.strip() for o in settings.ui_origins.split(",") if o.strip()],
        allow_methods=["GET", "POST"],
        allow_headers=["Authorization", "Content-Type", "X-API-Key"],
    )

    def svc(request: Request) -> RunService:
        s: RunService = request.app.state.svc
        return s

    def auth(
        x_api_key: Annotated[str | None, Header()] = None,
        authorization: Annotated[str | None, Header()] = None,
    ) -> Principal:
        return authenticate(x_api_key, authorization)

    Svc = Annotated[RunService, Depends(svc)]
    Auth = Depends(auth)
    Who = Annotated[Principal, Depends(auth)]

    @app.get("/health")
    @app.get("/healthz")
    async def healthz() -> dict[str, str]:
        return {"status": "ok"}

    @app.post("/v1/runs", status_code=202, dependencies=[Auth])
    async def start_run(body: StartRun, s: Svc, wait: bool = False) -> dict[str, Any]:
        import uuid

        run_id = uuid.uuid4().hex[:12]
        job = s.start(body.account_key, run_id=run_id, as_of=body.as_of)
        if wait:
            try:
                run = await job
            except Exception as exc:
                raise HTTPException(502, f"run failed: {type(exc).__name__}") from exc
            return run.model_dump(mode="json")
        task = asyncio.create_task(job)
        background.add(task)
        task.add_done_callback(background.discard)
        return {"run_id": run_id, "status": RunStatus.RUNNING}

    @app.get("/v1/runs", dependencies=[Auth])
    async def list_runs(
        s: Svc, status: RunStatus | None = None, limit: Annotated[int, Query(ge=1, le=200)] = 50
    ) -> list[RunRecord]:
        return (await s.list_runs(status))[:limit]

    @app.get("/v1/runs/{run_id}", dependencies=[Auth])
    async def get_run(run_id: str, s: Svc) -> RunRecord:
        run = await s.get(run_id)
        if run is None:
            raise HTTPException(404, "run not found")
        return run

    @app.get("/v1/runs/{run_id}/proposals", dependencies=[Auth])
    async def proposals(run_id: str, s: Svc) -> list[StoredProposal]:
        if await s.get(run_id) is None:
            raise HTTPException(404, "run not found")
        return await s.proposals(run_id)

    @app.post("/v1/runs/{run_id}/decisions")
    async def decide(run_id: str, body: DecisionsIn, s: Svc, who: Who) -> dict[str, Any]:
        decisions = body.decisions
        if who.kind == "reviewer":  # the signed-in identity is the reviewer, always
            decisions = [d.model_copy(update={"reviewer": who.email}) for d in decisions]
        try:
            run = await s.decide(run_id, decisions)
        except DecisionError as exc:
            raise HTTPException(409, str(exc)) from exc
        return {
            "run": run.model_dump(mode="json"),
            "proposals": [p.model_dump(mode="json") for p in await s.proposals(run_id)],
        }

    @app.get("/v1/me")
    async def me(who: Who) -> dict[str, Any]:
        return {"kind": who.kind, "email": who.email, "name": who.name}

    @app.get("/v1/runs/{run_id}/audit", dependencies=[Auth])
    async def audit(run_id: str, s: Svc) -> list[AuditEvent]:
        return await s.audit(run_id)

    return app


def app() -> FastAPI:  # uvicorn --factory sca.api.app:app
    logging.basicConfig(level=logging.INFO)
    return create_app()
