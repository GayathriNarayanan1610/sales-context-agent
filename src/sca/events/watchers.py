"""Watchers turn changes in Gmail and Salesforce into account events on the bus.

Both poll with a stored cursor, so a restart neither misses nor repeats changes:
  - Gmail: users.history since the last historyId; each new message's sender domain becomes
    an `email.received` event (our own domain is ignored).
  - Salesforce: open Opportunities with LastModifiedDate after the last seen timestamp
    become `crm.changed` events.
Phase 4 can replace polling with Gmail push notifications and Salesforce Change Data
Capture; the events and the worker stay the same.
"""

from __future__ import annotations

import asyncio
import logging
from datetime import UTC, datetime

from sca.agents.crm.adapters import SalesforceCRMAdapter
from sca.agents.email_extraction.gmail import GmailEmailSource
from sca.events.bus import AccountEvent, EventBus
from sca.storage.store import Store

log = logging.getLogger(__name__)


class GmailWatcher:
    CURSOR = "gmail.history_id"

    def __init__(
        self, gmail: GmailEmailSource, bus: EventBus, store: Store, seller_domain: str
    ) -> None:
        self._gmail, self._bus, self._store = gmail, bus, store
        self._seller = seller_domain.lower()

    async def poll(self) -> int:
        cursor = await self._store.get_cursor(self.CURSOR)
        if cursor is None:  # first start: begin from now, don't replay the whole mailbox
            await self._store.set_cursor(
                self.CURSOR, await asyncio.to_thread(self._gmail.current_history_id)
            )
            return 0
        senders, latest = await asyncio.to_thread(self._gmail.history_since, cursor)
        domains = sorted({s.split("@", 1)[1] for s in senders if "@" in s} - {self._seller})
        for d in domains:
            await self._bus.publish(AccountEvent(kind="email.received", domain=d))
        await self._store.set_cursor(self.CURSOR, latest)
        return len(domains)


class SalesforceWatcher:
    CURSOR = "salesforce.last_modified"

    def __init__(self, sf: SalesforceCRMAdapter, bus: EventBus, store: Store) -> None:
        self._sf, self._bus, self._store = sf, bus, store

    async def poll(self) -> int:
        cursor = await self._store.get_cursor(self.CURSOR)
        if cursor is None:
            await self._store.set_cursor(self.CURSOR, datetime.now(UTC).isoformat())
            return 0
        changes = await asyncio.to_thread(self._sf.changed_since, cursor)
        for key in sorted({k for k, _ in changes}):
            await self._bus.publish(AccountEvent(kind="crm.changed", account_key=key))
        if changes:
            await self._store.set_cursor(self.CURSOR, max(ts for _, ts in changes))
        return len({k for k, _ in changes})
