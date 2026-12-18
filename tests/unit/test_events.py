"""Event worker (routing, debounce, ack) and watchers (cursors, own-domain filter)."""

from __future__ import annotations

from datetime import timedelta
from typing import Any

from sca.events.bus import AccountEvent, InMemoryBus
from sca.events.watchers import GmailWatcher, SalesforceWatcher
from sca.events.worker import EventWorker
from sca.shared.schemas import Decision, RunStatus
from sca.storage.store import MemoryStore


def worker(bus: InMemoryBus, svc: Any, minutes: int = 10) -> EventWorker:
    return EventWorker(bus, svc, svc.deps.crm, timedelta(minutes=minutes))


async def test_email_event_is_routed_by_domain_and_starts_a_run(oracle_service: Any) -> None:
    bus = InMemoryBus()
    await bus.publish(AccountEvent(kind="email.received", domain="haldenlogistics.com"))
    (o,) = await worker(bus, oracle_service).process_once()
    assert (o.account_key, o.action) == ("ACC-001", "started")
    assert bus.acked == [o.event_id]
    actions = [e.action for e in await oracle_service.audit(o.run_id)]
    assert "run.triggered" in actions


async def test_unknown_domain_is_acked_and_skipped(oracle_service: Any) -> None:
    bus = InMemoryBus()
    await bus.publish(AccountEvent(kind="email.received", domain="not-a-customer.com"))
    (o,) = await worker(bus, oracle_service).process_once()
    assert o.action == "skipped:unknown_account" and bus.acked == [o.event_id]


async def test_burst_of_events_starts_one_run(oracle_service: Any) -> None:
    bus = InMemoryBus()
    for _ in range(3):
        await bus.publish(AccountEvent(kind="crm.changed", account_key="ACC-002"))
    outcomes = await worker(bus, oracle_service).process_once()
    assert [o.action for o in outcomes] == [
        "started",
        "skipped:awaiting_approval",
        "skipped:awaiting_approval",
    ]


async def test_our_own_write_does_not_retrigger_the_account(oracle_service: Any) -> None:
    bus = InMemoryBus()
    await bus.publish(AccountEvent(kind="manual", account_key="ACC-002"))
    (first,) = await worker(bus, oracle_service).process_once()
    (p,) = await oracle_service.proposals(first.run_id)
    await oracle_service.decide(
        first.run_id, [Decision(proposal_id=p.id, decision="approve", reviewer="g")]
    )
    # Salesforce now reports the opportunity as changed, because we just wrote to it
    await bus.publish(AccountEvent(kind="crm.changed", account_key="ACC-002"))
    (second,) = await worker(bus, oracle_service).process_once()
    assert second.action == "skipped:debounced"


async def test_failed_event_is_not_acked(oracle_service: Any) -> None:
    class Broken(InMemoryBus):
        pass

    bus = Broken()
    await bus.publish(AccountEvent(kind="manual", account_key="ACC-404"))  # unknown account
    (o,) = await worker(bus, oracle_service).process_once()
    assert o.action.startswith("failed:") and bus.acked == []


class FakeGmail:
    def __init__(self) -> None:
        self.calls: list[str] = []

    def current_history_id(self) -> str:
        return "100"

    def history_since(self, cursor: str) -> tuple[list[str], str]:
        self.calls.append(cursor)
        return ["anna@halden.com", "priya@northwind.io", "ravi@halden.com", "x@meridian.com"], "140"


async def test_gmail_watcher_starts_at_now_then_publishes_customer_domains() -> None:
    bus, store, gmail = InMemoryBus(), MemoryStore(), FakeGmail()
    w = GmailWatcher(gmail, bus, store, "northwind.io")  # type: ignore[arg-type]
    assert await w.poll() == 0  # first poll only records the cursor
    assert await w.poll() == 2
    assert gmail.calls == ["100"]
    assert sorted(r.event.domain or "" for r in await bus.pull()) == ["halden.com", "meridian.com"]
    assert await store.get_cursor(GmailWatcher.CURSOR) == "140"


class FakeSF:
    def changed_since(self, since: str) -> list[tuple[str, str]]:
        return [
            ("ACC-002", "2026-11-02T10:00:00.000+0000"),
            ("ACC-002", "2026-11-02T10:05:00.000+0000"),
        ]


async def test_salesforce_watcher_dedupes_accounts_and_advances_cursor() -> None:
    bus, store = InMemoryBus(), MemoryStore()
    w = SalesforceWatcher(FakeSF(), bus, store)  # type: ignore[arg-type]
    await w.poll()
    assert await w.poll() == 1
    assert await store.get_cursor(SalesforceWatcher.CURSOR) == "2026-11-02T10:05:00.000+0000"
    assert [r.event.account_key for r in await bus.pull()] == ["ACC-002"]


async def test_running_status_enum_is_what_the_worker_checks() -> None:
    assert RunStatus.AWAITING_APPROVAL.value == "awaiting_approval"
