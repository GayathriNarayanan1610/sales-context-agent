"""Thread memory: embed once, keep recent mail verbatim, retrieve relevant older mail."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from sca.memory.threads import HashEmbedder, InMemoryVectorStore, PgVectorStore, ThreadMemory
from sca.shared.schemas import EmailMessage, EmailThread
from tests.support import PG_URL

T0 = datetime(2026, 6, 1, tzinfo=UTC)


def thread(n: int) -> EmailThread:
    bodies = {2: "Finance approved the budget of $120,000 for this project."}
    msgs = [
        EmailMessage(
            id=f"m{i}",
            thread_id="t",
            sender_name="A",
            sender_email="a@x.com",
            sent_at=T0 + timedelta(days=i),
            subject="Update",
            body=bodies.get(i, f"Routine scheduling note number {i} about lunch."),
        )
        for i in range(n)
    ]
    return EmailThread(id="t", account_key="ACC-1", messages=msgs)


class CountingEmbedder(HashEmbedder):
    def __init__(self) -> None:
        super().__init__(256)
        self.embedded = 0

    def embed(self, texts):  # type: ignore[no-untyped-def]
        self.embedded += len(texts)
        return super().embed(texts)


def test_short_threads_pass_through_unchanged() -> None:
    mem = ThreadMemory(HashEmbedder(), InMemoryVectorStore())
    t = thread(5)
    mem.index("ACC-1", [t])
    assert mem.select("ACC-1", [t], max_messages=12, top_k=4) == [t]


def test_long_threads_keep_recent_and_retrieve_the_old_budget_email() -> None:
    mem = ThreadMemory(HashEmbedder(), InMemoryVectorStore())
    t = thread(30)
    mem.index("ACC-1", [t])
    (selected,) = mem.select("ACC-1", [t], max_messages=5, top_k=2)
    ids = [m.id for m in selected.messages]
    assert ids[-5:] == ["m25", "m26", "m27", "m28", "m29"]
    assert "m2" in ids and len(ids) == 7  # the old budget approval came back


def test_messages_are_embedded_only_once() -> None:
    emb = CountingEmbedder()
    mem = ThreadMemory(emb, InMemoryVectorStore())
    assert mem.index("ACC-1", [thread(10)]) == 10
    assert mem.index("ACC-1", [thread(12)]) == 2
    assert emb.embedded == 12


def _pgvector_available() -> bool:
    if PG_URL is None:
        return False
    import psycopg

    with psycopg.connect(PG_URL) as c:
        return bool(
            c.execute("SELECT 1 FROM pg_available_extensions WHERE name='vector'").fetchone()
        )


@pytest.mark.skipif(not _pgvector_available(), reason="needs Postgres with pgvector")
def test_pgvector_store_round_trip() -> None:
    import psycopg

    with psycopg.connect(PG_URL or "", autocommit=True) as c:
        c.execute("DROP TABLE IF EXISTS email_chunks")
    mem = ThreadMemory(HashEmbedder(256), PgVectorStore(PG_URL or "", 256))
    t = thread(30)
    assert mem.index("ACC-1", [t]) == 30
    assert mem.index("ACC-1", [t]) == 0
    (selected,) = mem.select("ACC-1", [t], max_messages=5, top_k=2)
    assert "m2" in [m.id for m in selected.messages]
