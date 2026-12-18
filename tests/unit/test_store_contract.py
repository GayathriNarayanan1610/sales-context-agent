"""The same contract runs against MemoryStore and PostgresStore (when a test DB is set)."""

from __future__ import annotations

from collections.abc import AsyncIterator
from typing import Any

import pytest

from sca.shared.schemas import Evidence, ProposalStatus, ProposedUpdate, RunStatus
from sca.storage.store import MemoryStore, PostgresStore
from tests.support import PG_URL

P = ProposedUpdate(
    sobject="Opportunity",
    record_id="006X",
    field="Amount",
    old=1.0,
    new=2.0,
    rule_id="R-AMOUNT",
    confidence=0.7,
    evidence=[Evidence(source="email", ref="m1", quote="quoted evidence here")],
    idempotency_key="k1",
)


@pytest.fixture(params=["memory", "postgres"])
async def store(request: pytest.FixtureRequest) -> AsyncIterator[Any]:
    if request.param == "memory":
        yield MemoryStore()
        return
    if PG_URL is None:
        pytest.skip("set SCA_TEST_DATABASE_URL")
    pg = await PostgresStore.open(PG_URL)
    async with pg._pool.connection() as conn:  # clean slate; the trigger blocks DELETE on audit
        await conn.execute("TRUNCATE runs, proposals, applied_changes, audit_log CASCADE")
    yield pg
    await pg.close()


async def test_run_lifecycle(store: Any) -> None:
    await store.create_run("r1", "ACC-001")
    await store.update_run("r1", RunStatus.AWAITING_APPROVAL, trace_id="t")
    run = await store.get_run("r1")
    assert run.status == RunStatus.AWAITING_APPROVAL and run.trace_id == "t"
    assert [r.run_id for r in await store.list_runs(RunStatus.AWAITING_APPROVAL)] == ["r1"]


async def test_proposals_roundtrip_and_decision(store: Any) -> None:
    await store.create_run("r1", "ACC-001")
    (sp,) = await store.add_proposals("r1", "ACC-001", [P])
    await store.set_proposal(sp.id, ProposalStatus.APPROVED, reviewer="g", applied_value=3.0)
    (got,) = await store.get_proposals("r1")
    assert got.status == ProposalStatus.APPROVED and got.reviewer == "g"
    assert got.applied_value == 3.0 and got.proposal == P and got.decided_at is not None


async def test_change_can_be_claimed_once(store: Any) -> None:
    assert await store.claim_change("k1", "p1") is True
    assert await store.claim_change("k1", "p2") is False
    await store.release_change("k1")
    assert await store.claim_change("k1", "p3") is True


async def test_audit_is_ordered(store: Any) -> None:
    await store.create_run("r1", "ACC-001")
    await store.audit("r1", "user:g", "a", {"x": 1})
    await store.audit("r1", "agent:w", "b", {})
    assert [e.action for e in await store.list_audit("r1")] == ["a", "b"]


@pytest.mark.skipif(PG_URL is None, reason="set SCA_TEST_DATABASE_URL")
async def test_postgres_audit_log_is_append_only() -> None:
    import psycopg

    pg = await PostgresStore.open(PG_URL or "")
    await pg.create_run("r-audit", "ACC-001") if await pg.get_run("r-audit") is None else None
    await pg.audit("r-audit", "user:g", "x", {})
    with pytest.raises(psycopg.errors.RaiseException, match="append-only"):
        async with pg._pool.connection() as conn:
            await conn.execute("UPDATE audit_log SET action = 'tampered'")
    await pg.close()


async def test_unreachable_database_fails_fast_with_the_reason() -> None:
    import time

    from sca.storage.store import DatabaseUnavailableError

    start = time.monotonic()
    with pytest.raises(DatabaseUnavailableError) as exc:
        await PostgresStore.open("postgresql://sca:topsecret@127.0.0.1:1/sca")
    assert time.monotonic() - start < 10
    assert "topsecret" not in str(exc.value) and "sca:***@" in str(exc.value)
