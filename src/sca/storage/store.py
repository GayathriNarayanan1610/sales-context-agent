"""Run, proposal, idempotency and audit storage.

`PostgresStore` is the real implementation; `MemoryStore` has identical semantics for unit
tests. Both are exercised by the same contract tests (tests/unit/test_store_contract.py).
"""

from __future__ import annotations

import json
from datetime import UTC, datetime
from importlib import resources
from typing import Any, Protocol

from pydantic import BaseModel

from sca.shared.schemas import (
    AccountProfile,
    AuditEvent,
    DealHealth,
    NextAction,
    ProposalStatus,
    ProposedUpdate,
    RunRecord,
    RunStatus,
    StoredProposal,
)


class DatabaseUnavailableError(ConnectionError):
    """Postgres could not be reached; carries the URL (password removed) and the reason."""

    def __init__(self, url: str, reason: str) -> None:
        super().__init__(f"cannot connect to Postgres at {url}: {reason or 'no reason given'}")


def _redact(url: str) -> str:
    """postgresql://user:secret@host/db -> postgresql://user:***@host/db"""
    head, sep, tail = url.partition("@")
    if not sep or ":" not in head.split("//", 1)[-1]:
        return url
    scheme, _, creds = head.partition("//")
    user = creds.split(":", 1)[0]
    return f"{scheme}//{user}:***@{tail}"


class Store(Protocol):
    async def create_run(self, run_id: str, account_key: str) -> None: ...

    async def update_run(self, run_id: str, status: RunStatus, **fields: Any) -> None: ...

    async def get_run(self, run_id: str) -> RunRecord | None: ...

    async def list_runs(
        self, status: RunStatus | None = None, limit: int = 50
    ) -> list[RunRecord]: ...

    async def add_proposals(
        self, run_id: str, account_key: str, proposals: list[ProposedUpdate]
    ) -> list[StoredProposal]: ...

    async def get_proposals(self, run_id: str) -> list[StoredProposal]: ...

    async def set_proposal(
        self,
        proposal_id: str,
        status: ProposalStatus,
        *,
        reviewer: str | None = None,
        applied_value: Any = None,
        note: str | None = None,
    ) -> None: ...

    async def claim_change(self, idempotency_key: str, proposal_id: str) -> bool: ...

    async def release_change(self, idempotency_key: str) -> None: ...

    async def audit(self, run_id: str, actor: str, action: str, detail: dict[str, Any]) -> None: ...

    async def list_audit(self, run_id: str) -> list[AuditEvent]: ...

    async def latest_run(self, account_key: str) -> RunRecord | None: ...

    async def get_cursor(self, name: str) -> str | None: ...

    async def set_cursor(self, name: str, value: str) -> None: ...


_RUN_JSON: dict[str, type[BaseModel]] = {
    "profile": AccountProfile,
    "health": DealHealth,
    "next_action": NextAction,
}


def _now() -> datetime:
    return datetime.now(UTC)


# ---------------------------------------------------------------------------- memory


class MemoryStore:
    def __init__(self) -> None:
        self.runs: dict[str, RunRecord] = {}
        self.proposals: dict[str, StoredProposal] = {}
        self.applied: dict[str, str] = {}
        self.events: list[AuditEvent] = []
        self.cursors: dict[str, str] = {}

    async def create_run(self, run_id: str, account_key: str) -> None:
        now = _now()
        self.runs[run_id] = RunRecord(
            run_id=run_id,
            account_key=account_key,
            status=RunStatus.RUNNING,
            created_at=now,
            updated_at=now,
        )

    async def update_run(self, run_id: str, status: RunStatus, **fields: Any) -> None:
        run = self.runs[run_id]
        self.runs[run_id] = run.model_copy(
            update={"status": status, "updated_at": _now(), **fields}
        )

    async def get_run(self, run_id: str) -> RunRecord | None:
        return self.runs.get(run_id)

    async def list_runs(self, status: RunStatus | None = None, limit: int = 50) -> list[RunRecord]:
        rows = [r for r in self.runs.values() if status is None or r.status == status]
        return sorted(rows, key=lambda r: r.created_at, reverse=True)[:limit]

    async def add_proposals(
        self, run_id: str, account_key: str, proposals: list[ProposedUpdate]
    ) -> list[StoredProposal]:
        out = []
        for i, p in enumerate(proposals, start=1):
            sp = StoredProposal(
                id=f"{run_id}-p{i}",
                run_id=run_id,
                account_key=account_key,
                proposal=p,
                status=ProposalStatus.PENDING,
            )
            self.proposals[sp.id] = sp
            out.append(sp)
        return out

    async def get_proposals(self, run_id: str) -> list[StoredProposal]:
        return [p for p in self.proposals.values() if p.run_id == run_id]

    async def set_proposal(
        self,
        proposal_id: str,
        status: ProposalStatus,
        *,
        reviewer: str | None = None,
        applied_value: Any = None,
        note: str | None = None,
    ) -> None:
        p = self.proposals[proposal_id]
        update: dict[str, Any] = {"status": status}
        if reviewer is not None:
            update |= {"reviewer": reviewer, "decided_at": _now()}
        if applied_value is not None:
            update["applied_value"] = applied_value
        if note is not None:
            update["result_note"] = note
        self.proposals[proposal_id] = p.model_copy(update=update)

    async def claim_change(self, idempotency_key: str, proposal_id: str) -> bool:
        if idempotency_key in self.applied:
            return False
        self.applied[idempotency_key] = proposal_id
        return True

    async def release_change(self, idempotency_key: str) -> None:
        self.applied.pop(idempotency_key, None)

    async def audit(self, run_id: str, actor: str, action: str, detail: dict[str, Any]) -> None:
        self.events.append(
            AuditEvent(
                id=len(self.events) + 1,
                at=_now(),
                run_id=run_id,
                actor=actor,
                action=action,
                detail=json.loads(json.dumps(detail, default=str)),
            )
        )

    async def list_audit(self, run_id: str) -> list[AuditEvent]:
        return [e for e in self.events if e.run_id == run_id]

    async def latest_run(self, account_key: str) -> RunRecord | None:
        rows = [r for r in self.runs.values() if r.account_key == account_key]
        return max(rows, key=lambda r: r.created_at) if rows else None

    async def get_cursor(self, name: str) -> str | None:
        return self.cursors.get(name)

    async def set_cursor(self, name: str, value: str) -> None:
        self.cursors[name] = value


# -------------------------------------------------------------------------- postgres


class PostgresStore:
    def __init__(self, pool: Any) -> None:  # psycopg_pool.AsyncConnectionPool
        self._pool = pool

    @classmethod
    async def open(cls, database_url: str) -> PostgresStore:
        import psycopg
        from psycopg_pool import AsyncConnectionPool

        # Connect once directly first: a pool hides the real error (bad URL, password,
        # Postgres not running) behind a 30-second "pool initialization incomplete".
        try:
            probe = await psycopg.AsyncConnection.connect(database_url, connect_timeout=5)
            await probe.close()
        except psycopg.OperationalError as exc:
            raise DatabaseUnavailableError(_redact(database_url), str(exc).strip()) from exc

        pool = AsyncConnectionPool(
            database_url, min_size=1, max_size=10, open=False, kwargs={"autocommit": True}
        )
        await pool.open(wait=True)
        store = cls(pool)
        await store.migrate()
        return store

    async def close(self) -> None:
        await self._pool.close()

    async def migrate(self) -> None:
        sql = resources.files("sca.storage").joinpath("schema.sql").read_text()
        async with self._pool.connection() as conn:
            await conn.execute(sql)

    async def _fetch(self, sql: str, *args: Any) -> list[tuple[Any, ...]]:
        async with self._pool.connection() as conn:
            cur = await conn.execute(sql, args)
            rows: list[tuple[Any, ...]] = await cur.fetchall()
            return rows

    async def _exec(self, sql: str, *args: Any) -> int:
        async with self._pool.connection() as conn:
            cur = await conn.execute(sql, args)
            return int(cur.rowcount)

    async def create_run(self, run_id: str, account_key: str) -> None:
        await self._exec(
            "INSERT INTO runs (run_id, account_key, status) VALUES (%s, %s, %s)",
            run_id,
            account_key,
            RunStatus.RUNNING.value,
        )

    async def update_run(self, run_id: str, status: RunStatus, **fields: Any) -> None:
        sets, args = ["status = %s", "updated_at = now()"], [status.value]
        for k, v in fields.items():
            if k not in {"profile", "health", "next_action", "trace_id", "trace_url", "error"}:
                raise ValueError(f"unknown run field {k}")
            sets.append(f"{k} = %s")
            args.append(v.model_dump_json() if hasattr(v, "model_dump_json") else v)
        await self._exec(
            f"UPDATE runs SET {', '.join(sets)} WHERE run_id = %s",  # noqa: S608
            *args,
            run_id,
        )

    def _run(self, row: tuple[Any, ...]) -> RunRecord:
        cols = [
            "run_id",
            "account_key",
            "status",
            "created_at",
            "updated_at",
            "profile",
            "health",
            "next_action",
            "trace_id",
            "trace_url",
            "error",
        ]
        d = dict(zip(cols, row, strict=True))
        for k, model in _RUN_JSON.items():
            if d[k] is not None:
                d[k] = model.model_validate(d[k])
        return RunRecord.model_validate(d)

    async def get_run(self, run_id: str) -> RunRecord | None:
        rows = await self._fetch(
            "SELECT run_id, account_key, status, created_at, updated_at, profile, health, "
            "next_action, trace_id, trace_url, error FROM runs WHERE run_id = %s",
            run_id,
        )
        return self._run(rows[0]) if rows else None

    async def list_runs(self, status: RunStatus | None = None, limit: int = 50) -> list[RunRecord]:
        base = (
            "SELECT run_id, account_key, status, created_at, updated_at, profile, health, "
            "next_action, trace_id, trace_url, error FROM runs"
        )
        if status is None:
            rows = await self._fetch(base + " ORDER BY created_at DESC LIMIT %s", limit)
        else:
            rows = await self._fetch(
                base + " WHERE status = %s ORDER BY created_at DESC LIMIT %s", status.value, limit
            )
        return [self._run(r) for r in rows]

    async def add_proposals(
        self, run_id: str, account_key: str, proposals: list[ProposedUpdate]
    ) -> list[StoredProposal]:
        out = []
        for i, p in enumerate(proposals, start=1):
            sp = StoredProposal(
                id=f"{run_id}-p{i}",
                run_id=run_id,
                account_key=account_key,
                proposal=p,
                status=ProposalStatus.PENDING,
            )
            await self._exec(
                "INSERT INTO proposals (id, run_id, account_key, payload, idempotency_key, "
                "status) VALUES (%s, %s, %s, %s, %s, %s) ON CONFLICT (id) DO NOTHING",
                sp.id,
                run_id,
                account_key,
                p.model_dump_json(),
                p.idempotency_key,
                sp.status.value,
            )
            out.append(sp)
        return out

    async def get_proposals(self, run_id: str) -> list[StoredProposal]:
        rows = await self._fetch(
            "SELECT id, run_id, account_key, payload, status, reviewer, decided_at, "
            "applied_value, result_note FROM proposals WHERE run_id = %s ORDER BY id",
            run_id,
        )
        return [
            StoredProposal(
                id=r[0],
                run_id=r[1],
                account_key=r[2],
                proposal=ProposedUpdate.model_validate(r[3]),
                status=r[4],
                reviewer=r[5],
                decided_at=r[6],
                applied_value=r[7],
                result_note=r[8],
            )
            for r in rows
        ]

    async def set_proposal(
        self,
        proposal_id: str,
        status: ProposalStatus,
        *,
        reviewer: str | None = None,
        applied_value: Any = None,
        note: str | None = None,
    ) -> None:
        await self._exec(
            "UPDATE proposals SET status = %s, "
            "reviewer = COALESCE(%s, reviewer), "
            "decided_at = CASE WHEN %s::text IS NULL THEN decided_at ELSE now() END, "
            "applied_value = COALESCE(%s::jsonb, applied_value), "
            "result_note = COALESCE(%s, result_note) WHERE id = %s",
            status.value,
            reviewer,
            reviewer,
            json.dumps(applied_value, default=str) if applied_value is not None else None,
            note,
            proposal_id,
        )

    async def claim_change(self, idempotency_key: str, proposal_id: str) -> bool:
        n = await self._exec(
            "INSERT INTO applied_changes (idempotency_key, proposal_id) VALUES (%s, %s) "
            "ON CONFLICT (idempotency_key) DO NOTHING",
            idempotency_key,
            proposal_id,
        )
        return n == 1

    async def release_change(self, idempotency_key: str) -> None:
        await self._exec("DELETE FROM applied_changes WHERE idempotency_key = %s", idempotency_key)

    async def audit(self, run_id: str, actor: str, action: str, detail: dict[str, Any]) -> None:
        await self._exec(
            "INSERT INTO audit_log (run_id, actor, action, detail) VALUES (%s, %s, %s, %s)",
            run_id,
            actor,
            action,
            json.dumps(detail, default=str),
        )

    async def list_audit(self, run_id: str) -> list[AuditEvent]:
        rows = await self._fetch(
            "SELECT id, at, run_id, actor, action, detail FROM audit_log WHERE run_id = %s "
            "ORDER BY id",
            run_id,
        )
        return [
            AuditEvent(id=r[0], at=r[1], run_id=r[2], actor=r[3], action=r[4], detail=r[5])
            for r in rows
        ]

    async def latest_run(self, account_key: str) -> RunRecord | None:
        rows = await self._fetch(
            "SELECT run_id, account_key, status, created_at, updated_at, profile, health, "
            "next_action, trace_id, trace_url, error FROM runs WHERE account_key = %s "
            "ORDER BY created_at DESC LIMIT 1",
            account_key,
        )
        return self._run(rows[0]) if rows else None

    async def get_cursor(self, name: str) -> str | None:
        rows = await self._fetch("SELECT value FROM event_cursors WHERE name = %s", name)
        return str(rows[0][0]) if rows else None

    async def set_cursor(self, name: str, value: str) -> None:
        await self._exec(
            "INSERT INTO event_cursors (name, value) VALUES (%s, %s) ON CONFLICT (name) "
            "DO UPDATE SET value = EXCLUDED.value, updated_at = now()",
            name,
            value,
        )
