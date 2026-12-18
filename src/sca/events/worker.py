"""Consumes account events and starts analysis runs, at most one per account at a time.

Rules per event:
  1. Resolve the account (email events carry a domain; the CRM maps it to an account key).
     Unknown domain -> acknowledged and skipped (it is not a customer we track).
  2. Debounce: if the account has a run that is running or awaiting approval, or one that
     finished within `debounce` minutes, skip. This also stops our own approved CRM writes
     from re-triggering the account that produced them.
  3. Otherwise start a run. Acknowledge only after the decision is made, so a crash mid-run
     leaves the event to be redelivered.
"""

from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from sca.agents.crm.adapters import CRMAdapter
from sca.events.bus import EventBus, Received
from sca.runs.service import RunService
from sca.shared.schemas import RunStatus

log = logging.getLogger(__name__)


@dataclass(frozen=True)
class Outcome:
    event_id: str
    account_key: str | None
    action: str  # "started" | "skipped:<reason>" | "failed:<error>"
    run_id: str | None = None


class EventWorker:
    def __init__(
        self, bus: EventBus, service: RunService, crm: CRMAdapter, debounce: timedelta
    ) -> None:
        self._bus = bus
        self._svc = service
        self._crm = crm
        self._debounce = debounce

    async def _resolve(self, r: Received) -> str | None:
        if r.event.account_key:
            return r.event.account_key
        if r.event.domain:
            return await asyncio.to_thread(self._crm.find_account_key_by_domain, r.event.domain)
        return None

    async def handle(self, r: Received) -> Outcome:
        key = await self._resolve(r)
        if key is None:
            return Outcome(r.event.id, None, "skipped:unknown_account")
        latest = await self._svc.deps.store.latest_run(key)
        if latest is not None:
            if latest.status in (RunStatus.RUNNING, RunStatus.AWAITING_APPROVAL):
                return Outcome(r.event.id, key, f"skipped:{latest.status.value}", latest.run_id)
            if datetime.now(UTC) - latest.updated_at < self._debounce:
                return Outcome(r.event.id, key, "skipped:debounced", latest.run_id)
        run = await self._svc.start(key)
        await self._svc.deps.store.audit(
            run.run_id,
            "agent:event-worker",
            "run.triggered",
            {"event": r.event.kind, "event_id": r.event.id},
        )
        return Outcome(r.event.id, key, "started", run.run_id)

    async def process_once(self, max_messages: int = 10) -> list[Outcome]:
        outcomes = []
        for r in await self._bus.pull(max_messages):
            try:
                outcome = await self.handle(r)
            except Exception as exc:  # leave unacked: Pub/Sub redelivers after the deadline
                log.exception("event %s failed", r.event.id)
                outcomes.append(
                    Outcome(r.event.id, r.event.account_key, f"failed:{type(exc).__name__}")
                )
                continue
            await self._bus.ack([r.ack_id])
            log.info("event %s -> %s %s", r.event.id, outcome.action, outcome.account_key)
            outcomes.append(outcome)
        return outcomes

    async def run_forever(self, idle_sleep_s: float = 2.0) -> None:
        while True:
            if not await self.process_once():
                await asyncio.sleep(idle_sleep_s)
