"""Thread memory: every email message embedded once into pgvector, retrieved for long threads.

Why: a real account can have hundreds of messages. Sending all of them is slow, costly and
dilutes attention; sending only the newest loses the budget approved three months ago. So
the prompt carries the newest `prompt_max_messages` verbatim, plus the `top_k` older messages
most similar to what extraction looks for (budget, dates, decision-makers, risks).

Messages are embedded once (keyed by message id), so a re-run only embeds new mail.
Retrieved older messages go into the prompt with their original ids, so their quotes are
verified against the source exactly like recent ones.
"""

from __future__ import annotations

import hashlib
import math
import re
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any, Protocol

from sca.shared.schemas import EmailMessage, EmailThread

RETRIEVAL_QUERIES = (
    "budget amount approved funding finance approval",
    "target date timeline sign contract go live deadline",
    "decision maker final approval sign off who decides",
    "risk delay competitor security review legal concern freeze",
)


class Embedder(Protocol):
    dim: int

    def embed(self, texts: Sequence[str]) -> list[list[float]]: ...


class LiteLLMEmbedder:
    def __init__(self, model: str, dim: int, api_key: str | None = None) -> None:
        self.model, self.dim, self._key = model, dim, api_key

    def embed(self, texts: Sequence[str]) -> list[list[float]]:
        import litellm

        kwargs: dict[str, Any] = {"model": self.model, "input": list(texts), "dimensions": self.dim}
        if self._key:
            kwargs["api_key"] = self._key
        resp = litellm.embedding(**kwargs)
        return [list(map(float, d["embedding"])) for d in resp.data]


class HashEmbedder:
    """Deterministic bag-of-words embedding for tests (no model, no network)."""

    def __init__(self, dim: int = 256) -> None:
        self.dim = dim

    def embed(self, texts: Sequence[str]) -> list[list[float]]:
        out = []
        for t in texts:
            v = [0.0] * self.dim
            for w in re.findall(r"[a-z]{3,}", t.lower()):
                v[int(hashlib.md5(w.encode()).hexdigest(), 16) % self.dim] += 1.0  # noqa: S324
            n = math.sqrt(sum(x * x for x in v)) or 1.0
            out.append([x / n for x in v])
        return out


@dataclass(frozen=True)
class Chunk:
    id: str  # message id
    account_key: str
    text: str


class VectorStore(Protocol):
    def known(self, ids: Sequence[str]) -> set[str]: ...

    def add(self, chunks: Sequence[Chunk], vectors: Sequence[list[float]]) -> None: ...

    def search(self, account_key: str, vector: list[float], k: int) -> list[tuple[str, float]]: ...


class InMemoryVectorStore:
    def __init__(self) -> None:
        self.rows: dict[str, tuple[Chunk, list[float]]] = {}

    def known(self, ids: Sequence[str]) -> set[str]:
        return {i for i in ids if i in self.rows}

    def add(self, chunks: Sequence[Chunk], vectors: Sequence[list[float]]) -> None:
        for c, v in zip(chunks, vectors, strict=True):
            self.rows[c.id] = (c, v)

    def search(self, account_key: str, vector: list[float], k: int) -> list[tuple[str, float]]:
        scored = [
            (c.id, sum(a * b for a, b in zip(v, vector, strict=True)))
            for c, v in self.rows.values()
            if c.account_key == account_key
        ]
        return sorted(scored, key=lambda x: -x[1])[:k]


class PgVectorStore:
    """pgvector table `email_chunks` with an HNSW cosine index (sync psycopg pool)."""

    def __init__(self, database_url: str, dim: int) -> None:
        from pgvector.psycopg import register_vector
        from psycopg_pool import ConnectionPool

        self._dim = dim
        with (
            ConnectionPool(
                database_url, min_size=1, max_size=1, kwargs={"autocommit": True}, open=True
            ) as bootstrap,
            bootstrap.connection() as conn,
        ):
            conn.execute("CREATE EXTENSION IF NOT EXISTS vector")
        self._pool = ConnectionPool(
            database_url,
            min_size=1,
            max_size=4,
            kwargs={"autocommit": True},
            configure=register_vector,
            open=True,
        )
        with self._pool.connection() as conn:
            conn.execute(
                f"CREATE TABLE IF NOT EXISTS email_chunks ("
                f" id TEXT PRIMARY KEY, account_key TEXT NOT NULL, text TEXT NOT NULL,"
                f" embedding vector({int(dim)}) NOT NULL)"
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS email_chunks_account ON email_chunks (account_key)"
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS email_chunks_hnsw ON email_chunks "
                "USING hnsw (embedding vector_cosine_ops)"
            )

    def known(self, ids: Sequence[str]) -> set[str]:
        if not ids:
            return set()
        with self._pool.connection() as conn:
            rows = conn.execute(
                "SELECT id FROM email_chunks WHERE id = ANY(%s)", (list(ids),)
            ).fetchall()
        return {r[0] for r in rows}

    def add(self, chunks: Sequence[Chunk], vectors: Sequence[list[float]]) -> None:
        import numpy as np

        with self._pool.connection() as conn:
            for c, v in zip(chunks, vectors, strict=True):
                conn.execute(
                    "INSERT INTO email_chunks (id, account_key, text, embedding) "
                    "VALUES (%s, %s, %s, %s) ON CONFLICT (id) DO NOTHING",
                    (c.id, c.account_key, c.text, np.array(v, dtype=np.float32)),
                )

    def search(self, account_key: str, vector: list[float], k: int) -> list[tuple[str, float]]:
        import numpy as np

        with self._pool.connection() as conn:
            rows = conn.execute(
                "SELECT id, 1 - (embedding <=> %s) AS sim FROM email_chunks "
                "WHERE account_key = %s ORDER BY embedding <=> %s LIMIT %s",
                (
                    np.array(vector, dtype=np.float32),
                    account_key,
                    np.array(vector, dtype=np.float32),
                    k,
                ),
            ).fetchall()
        return [(r[0], float(r[1])) for r in rows]


class ThreadMemory:
    def __init__(self, embedder: Embedder, store: VectorStore) -> None:
        self._embedder = embedder
        self._store = store

    def index(self, account_key: str, threads: Sequence[EmailThread]) -> int:
        """Embed messages not seen before. Returns how many were embedded."""
        msgs = [m for t in threads for m in t.messages]
        seen = self._store.known([m.id for m in msgs])
        new = [m for m in msgs if m.id not in seen]
        if not new:
            return 0
        chunks = [Chunk(m.id, account_key, f"{m.subject}\n{m.body}"[:4000]) for m in new]
        self._store.add(chunks, self._embedder.embed([c.text for c in chunks]))
        return len(new)

    def select(
        self, account_key: str, threads: Sequence[EmailThread], max_messages: int, top_k: int
    ) -> list[EmailThread]:
        """Newest `max_messages` messages, plus up to `top_k` relevant older ones."""
        msgs = sorted((m for t in threads for m in t.messages), key=lambda m: m.sent_at)
        if len(msgs) <= max_messages:
            return list(threads)
        keep: dict[str, EmailMessage] = {m.id: m for m in msgs[-max_messages:]}
        older = {m.id: m for m in msgs[:-max_messages]}
        ranked: dict[str, float] = {}
        for vec in self._embedder.embed(list(RETRIEVAL_QUERIES)):
            for mid, sim in self._store.search(account_key, vec, top_k * 3):
                if mid in older:
                    ranked[mid] = max(ranked.get(mid, -1.0), sim)
        for mid, _ in sorted(ranked.items(), key=lambda x: -x[1])[:top_k]:
            keep[mid] = older[mid]
        return [
            t.model_copy(update={"messages": [m for m in t.messages if m.id in keep]})
            for t in threads
            if any(m.id in keep for m in t.messages)
        ]
