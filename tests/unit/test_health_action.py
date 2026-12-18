"""Deterministic health factors and the grounding guard on LLM-written text."""

from __future__ import annotations

from typing import Any

from sca.agents.profile_action.action import ActionDraft
from sca.agents.risk_health.agent import HealthNarrative, band_for
from sca.runs.service import open_service
from sca.shared.grounding import numbers_in, ungrounded_numbers
from sca.shared.schemas import HealthBand
from sca.shared.tracing import Tracer
from tests.fakes import OracleLLM
from tests.support import ANCHOR


def test_bands() -> None:
    assert [band_for(s) for s in (70, 69, 40, 39)] == [
        HealthBand.HEALTHY,
        HealthBand.AT_RISK,
        HealthBand.AT_RISK,
        HealthBand.CRITICAL,
    ]


def test_numbers_in_handles_units_and_commas() -> None:
    assert numbers_in("a $120,000 deal, 15% off, 1.2m users, 3k seats") == {
        120000.0,
        15.0,
        1200000.0,
        3000.0,
    }
    assert ungrounded_numbers("score 65, down 15", {65, 15}) == set()
    assert ungrounded_numbers("offer a 20% discount", {65}) == {20.0}


async def _run(settings: Any, key: str, llm: OracleLLM) -> Any:
    async with open_service(settings, Tracer(settings), in_memory=True, llm=llm) as svc:
        return await svc.start(key, as_of=ANCHOR)


async def test_factors_explain_the_score(settings: Any) -> None:
    run = await _run(settings, "ACC-004", OracleLLM())
    h = run.health
    assert {f.id for f in h.factors} >= {"budget_missing"}
    assert h.score == max(0, min(100, 80 + sum(f.points for f in h.factors)))


async def test_stale_thread_is_penalised(settings: Any) -> None:
    from datetime import timedelta

    async with open_service(settings, Tracer(settings), in_memory=True, llm=OracleLLM()) as svc:
        fresh = await svc.start("ACC-001", as_of=ANCHOR)
        late = await svc.start("ACC-001", as_of=ANCHOR + timedelta(days=30))
    assert "stalled" in {f.id for f in late.health.factors}
    assert late.health.score < fresh.health.score


async def test_invented_number_in_narrative_falls_back_to_template(settings: Any) -> None:
    llm = OracleLLM(
        narrative=HealthNarrative(summary="Deal is 97% likely to close.", top_concern=None)
    )
    run = await _run(settings, "ACC-002", llm)
    assert run.health.narrative_source == "template"
    assert "97" not in run.health.summary


async def test_invented_discount_in_draft_falls_back_to_template(settings: Any) -> None:
    llm = OracleLLM(
        draft=ActionDraft(
            action="Offer a discount",
            rationale="Price pressure",
            draft_subject="Special offer",
            draft_body="We can offer 25% off if you sign this week.",
        )
    )
    run = await _run(settings, "ACC-004", llm)
    a = run.next_action
    assert a.draft_source == "template" and "25" not in a.draft_body
    assert "budget" in a.draft_body.lower()  # the template asks the open question
    assert a.requires_approval is True


async def test_grounded_draft_with_real_amount_is_kept(settings: Any) -> None:
    llm = OracleLLM(
        draft=ActionDraft(
            action="Send order form",
            rationale="Budget approved",
            draft_subject="Order form",
            draft_body="Thanks for confirming the $67,000 budget.",
        )
    )
    run = await _run(settings, "ACC-003", llm)
    assert run.next_action.draft_source == "llm"
