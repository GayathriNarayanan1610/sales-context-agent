"""The event worker as an HTTP service for Pub/Sub push (Cloud Run, Phase 4).

Locally `sca worker` pulls from the subscription in a loop. On Cloud Run nothing runs between
requests, so Pub/Sub pushes each message to POST /pubsub/push instead, and the response is
the acknowledgement:
  - 2xx  the event was handled (run started, or skipped by the debounce rules): acked
  - 5xx  the decision failed: Pub/Sub redelivers with backoff, then dead-letters
  - 204 for a malformed message too, so it is dropped instead of redelivered forever

The service runs with concurrency 1 and one instance, so events are decided one at a time,
as the pull worker does; the debounce rules then stop a redelivered or duplicate event from
starting a second run for the same account.

Run:  uvicorn --factory sca.events.push:app --port 8080
"""

from __future__ import annotations

import base64
import json
import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import timedelta
from typing import Any

from fastapi import FastAPI, Request, Response
from fastapi.responses import JSONResponse

from sca.agents.crm.adapters import build_crm_adapter
from sca.config import Settings, get_settings
from sca.events.bus import AccountEvent, EventBus, Received
from sca.events.worker import EventWorker
from sca.runs.service import RunService, open_service
from sca.shared.gcp_auth import CallerCheck, split_emails
from sca.shared.tracing import Tracer, get_tracer

log = logging.getLogger(__name__)
PUSH_PATH = "/pubsub/push"


class _NoPull:
    """The push worker never pulls or acks: the HTTP status is the acknowledgement."""

    async def publish(self, event: AccountEvent) -> None:
        raise NotImplementedError("the push worker does not publish")

    async def pull(self, max_messages: int = 10, timeout_s: float = 10.0) -> list[Received]:
        return []

    async def ack(self, ack_ids: list[str]) -> None:
        return None


def parse_push(body: Any) -> Received | None:
    """A Pub/Sub push envelope -> the event it carries, or None if it is malformed."""
    try:
        message = body["message"]
        event = AccountEvent.model_validate(json.loads(base64.b64decode(message["data"])))
        return Received(ack_id=str(message.get("messageId", event.id)), event=event)
    except (KeyError, TypeError, ValueError):
        return None


def create_push_app(
    settings: Settings | None = None,
    tracer: Tracer | None = None,
    service: RunService | None = None,  # tests inject an in-memory service
) -> FastAPI:
    settings = settings or get_settings()
    tracer = tracer or get_tracer()
    check: CallerCheck | None = None
    if settings.pubsub_push_audience:
        check = CallerCheck(
            settings.pubsub_push_audience, split_emails(settings.pubsub_push_callers)
        )

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        async def attach(svc: RunService) -> None:
            bus: EventBus = _NoPull()
            app.state.worker = EventWorker(
                bus,
                svc,
                build_crm_adapter(settings),
                timedelta(minutes=settings.run_debounce_minutes),
            )

        if service is not None:
            await attach(service)
            yield
            return
        async with open_service(settings, tracer) as svc:
            await attach(svc)
            yield

    app = FastAPI(title="Sales Context event worker", version="0.4.0", lifespan=lifespan)

    @app.get("/healthz")
    async def healthz() -> dict[str, str]:
        return {"status": "ok"}

    @app.post(PUSH_PATH)
    async def push(request: Request) -> Response:
        if check is not None and not check(request.headers.get("authorization")):
            return JSONResponse({"error": "unauthorized"}, status_code=401)
        try:
            body = await request.json()
        except ValueError:
            body = None
        received = parse_push(body)
        if received is None:
            log.warning("dropping malformed push message")
            return Response(status_code=204)
        worker: EventWorker = request.app.state.worker
        try:
            outcome = await worker.handle(received)
        except Exception:  # 5xx: Pub/Sub redelivers, then dead-letters
            log.exception("event %s failed", received.event.id)
            return JSONResponse({"error": "event failed"}, status_code=500)
        log.info("event %s -> %s %s", received.event.id, outcome.action, outcome.account_key)
        return JSONResponse(
            {"action": outcome.action, "account_key": outcome.account_key, "run_id": outcome.run_id}
        )

    return app


def app() -> FastAPI:  # uvicorn --factory entry point
    logging.basicConfig(level=logging.INFO)
    return create_push_app()
