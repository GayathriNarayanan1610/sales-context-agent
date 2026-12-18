"""Account events and the bus that carries them (Google Pub/Sub, or in-memory for tests).

Producers: the Gmail and Salesforce watchers, and `sca trigger`. Consumer: `EventWorker`.
Locally Pub/Sub runs in its emulator (docker compose service `pubsub`), with
PUBSUB_EMULATOR_HOST set. On Cloud Run the watchers publish to real Pub/Sub and the
worker receives events by push (sca.events.push) instead of pulling.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any, Literal, Protocol

from pydantic import BaseModel, Field

EventKind = Literal["email.received", "crm.changed", "manual"]


class AccountEvent(BaseModel):
    id: str = Field(default_factory=lambda: uuid.uuid4().hex)
    kind: EventKind
    account_key: str | None = None  # known for CRM changes and manual triggers
    domain: str | None = None  # known for email: resolved to an account by the worker
    at: datetime = Field(default_factory=lambda: datetime.now(UTC))
    detail: dict[str, Any] = Field(default_factory=dict)


@dataclass(frozen=True)
class Received:
    ack_id: str
    event: AccountEvent


class EventBus(Protocol):
    async def publish(self, event: AccountEvent) -> None: ...

    async def pull(self, max_messages: int = 10, timeout_s: float = 10.0) -> list[Received]: ...

    async def ack(self, ack_ids: list[str]) -> None: ...


class InMemoryBus:
    def __init__(self) -> None:
        self._queue: list[Received] = []
        self.acked: list[str] = []

    async def publish(self, event: AccountEvent) -> None:
        self._queue.append(Received(ack_id=event.id, event=event))

    async def pull(self, max_messages: int = 10, timeout_s: float = 10.0) -> list[Received]:
        out = [r for r in self._queue if r.ack_id not in self.acked][:max_messages]
        return out

    async def ack(self, ack_ids: list[str]) -> None:
        self.acked += ack_ids


class PubSubBus:
    """Google Cloud Pub/Sub with synchronous pull (simple, works with the emulator).

    In the emulator it creates its topic and subscription. Against real Pub/Sub it only
    publishes and pulls: the resources come from Terraform, and the runtime service accounts
    have no permission to create them.
    """

    def __init__(self, project: str, topic: str, subscription: str) -> None:
        from google.api_core.exceptions import AlreadyExists
        from google.cloud import pubsub_v1

        self._pub = pubsub_v1.PublisherClient()
        self._sub = pubsub_v1.SubscriberClient()
        self._topic = self._pub.topic_path(project, topic)
        self._subscription = self._sub.subscription_path(project, subscription)
        if not os.environ.get("PUBSUB_EMULATOR_HOST"):
            return  # real Pub/Sub: Terraform owns the topic and subscriptions
        with contextlib.suppress(AlreadyExists):
            self._pub.create_topic(request={"name": self._topic})
        with contextlib.suppress(AlreadyExists):
            self._sub.create_subscription(
                request={
                    "name": self._subscription,
                    "topic": self._topic,
                    "ack_deadline_seconds": 600,
                }
            )  # a run can take minutes

    async def publish(self, event: AccountEvent) -> None:
        data = event.model_dump_json().encode()
        future = self._pub.publish(self._topic, data, kind=event.kind)
        await asyncio.to_thread(future.result, 30)

    async def pull(self, max_messages: int = 10, timeout_s: float = 10.0) -> list[Received]:
        from google.api_core.exceptions import DeadlineExceeded

        try:
            resp = await asyncio.to_thread(
                self._sub.pull,
                request={"subscription": self._subscription, "max_messages": max_messages},
                timeout=timeout_s,
            )
        except DeadlineExceeded:
            return []
        out = []
        for m in resp.received_messages:
            try:
                event = AccountEvent.model_validate(json.loads(m.message.data))
            except ValueError:  # malformed message: ack it away rather than loop forever
                await self.ack([m.ack_id])
                continue
            out.append(Received(ack_id=m.ack_id, event=event))
        return out

    async def ack(self, ack_ids: list[str]) -> None:
        if ack_ids:
            await asyncio.to_thread(
                self._sub.acknowledge,
                request={"subscription": self._subscription, "ack_ids": ack_ids},
            )


def build_bus(kind: str, project: str, topic: str, subscription: str) -> EventBus:
    if kind == "pubsub":
        return PubSubBus(project, topic, subscription)
    return InMemoryBus()
