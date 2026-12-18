"""RunService end to end: pause for approval, validate decisions, resume after a restart."""

from __future__ import annotations

from typing import Any

import pytest

from sca.config import Settings
from sca.runs.service import DecisionError, open_service
from sca.shared.schemas import Decision, ProposalStatus, RunStatus
from sca.shared.tracing import Tracer
from tests.fakes import OracleLLM
from tests.support import ANCHOR, PG_URL


async def test_clean_account_completes_without_approval(oracle_service: Any) -> None:
    run = await oracle_service.start("ACC-001", as_of=ANCHOR)
    assert run.status == RunStatus.COMPLETED
    assert run.health is not None and run.next_action is not None
    assert await oracle_service.proposals(run.run_id) == []


async def test_conflict_pauses_and_writes_nothing_until_approved(oracle_service: Any) -> None:
    run = await oracle_service.start("ACC-002", as_of=ANCHOR)
    assert run.status == RunStatus.AWAITING_APPROVAL
    assert oracle_service.deps.crm.writes == []
    (p,) = await oracle_service.proposals(run.run_id)
    done = await oracle_service.decide(
        run.run_id, [Decision(proposal_id=p.id, decision="approve", reviewer="g")]
    )
    assert done.status == RunStatus.COMPLETED
    (p,) = await oracle_service.proposals(run.run_id)
    assert p.status == ProposalStatus.APPLIED and p.reviewer == "g"
    actions = [e.action for e in await oracle_service.audit(run.run_id)]
    assert actions == ["run.started", "analysis.completed", "proposal.approve", "write.applied"]


async def test_rejection_writes_nothing(oracle_service: Any) -> None:
    run = await oracle_service.start("ACC-003", as_of=ANCHOR)
    (p,) = await oracle_service.proposals(run.run_id)
    await oracle_service.decide(
        run.run_id,
        [Decision(proposal_id=p.id, decision="reject", reviewer="g", comment="wrong thread")],
    )
    assert oracle_service.deps.crm.writes == []
    (p,) = await oracle_service.proposals(run.run_id)
    assert p.status == ProposalStatus.REJECTED


@pytest.mark.parametrize("bad", ["missing", "unknown", "duplicate"])
async def test_decisions_must_cover_every_pending_proposal(oracle_service: Any, bad: str) -> None:
    run = await oracle_service.start("ACC-012", as_of=ANCHOR)  # two proposals
    p1, _p2 = await oracle_service.proposals(run.run_id)
    d = lambda pid: Decision(proposal_id=pid, decision="approve", reviewer="g")  # noqa: E731
    decisions = {
        "missing": [d(p1.id)],
        "unknown": [d(p1.id), d("nope")],
        "duplicate": [d(p1.id), d(p1.id)],
    }[bad]
    with pytest.raises(DecisionError):
        await oracle_service.decide(run.run_id, decisions)
    assert oracle_service.deps.crm.writes == []


@pytest.mark.skipif(PG_URL is None, reason="set SCA_TEST_DATABASE_URL")
async def test_postgres_run_resumes_in_a_new_process(settings: Settings) -> None:
    """Start a run, drop the service (as if the container restarted), resume from Postgres."""
    s = settings.model_copy(update={"database_url": PG_URL})
    async with open_service(s, Tracer(s), llm=OracleLLM()) as svc:
        run = await svc.start("ACC-002", as_of=ANCHOR)
        (p,) = await svc.proposals(run.run_id)
    async with open_service(s, Tracer(s), llm=OracleLLM()) as fresh:  # new pool, new graph
        assert (await fresh.get(run.run_id)).status == RunStatus.AWAITING_APPROVAL
        done = await fresh.decide(
            run.run_id, [Decision(proposal_id=p.id, decision="approve", reviewer="g")]
        )
        assert done.status == RunStatus.COMPLETED
        (p,) = await fresh.proposals(run.run_id)
        # a different process has a fresh mock CRM, so the shared idempotency table decides
        assert p.status in {ProposalStatus.APPLIED, ProposalStatus.SKIPPED_DUPLICATE}
