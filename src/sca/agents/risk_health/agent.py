"""Risk & Health Agent: deterministic score, LLM-written explanation.

The score is a sum of named, weighted factors computed from evidence, so it is reproducible,
unit-testable and explainable field by field. The LLM only writes the two-sentence summary
for a seller, and that text is grounded: any number not in the inputs triggers a template.
"""

from __future__ import annotations

from datetime import date, datetime
from typing import Literal

from pydantic import BaseModel, Field

from sca.shared.grounding import ungrounded_numbers
from sca.shared.llm import LLMClient
from sca.shared.schemas import (
    Budget,
    BudgetStatus,
    CRMSnapshot,
    DealHealth,
    ExtractedFacts,
    FactKind,
    HealthBand,
    HealthFactor,
    ReconciliationResult,
    ThreadStats,
)

BASE_SCORE = 80
HEALTH_PROMPT_VERSION = "health-v1"


class HealthNarrative(BaseModel):
    summary: str = Field(description="Two sentences for the seller, plain language")
    top_concern: str | None = Field(None, description="The single biggest concern, or null")


SYSTEM = f"""You explain a B2B deal-health score to a salesperson.
Prompt version: {HEALTH_PROMPT_VERSION}.
You are given the score, its band and the factors that produced it. Write:
- summary: at most two sentences on why the deal scores as it does.
- top_concern: the most important negative factor in a short phrase, or null if none.
Use only the factors given. Do not invent numbers, dates, amounts, names or causes.
Do not recommend discounts or commercial terms."""


def band_for(score: int) -> HealthBand:
    if score >= 70:
        return HealthBand.HEALTHY
    if score >= 40:
        return HealthBand.AT_RISK
    return HealthBand.CRITICAL


def score_factors(
    crm: CRMSnapshot,
    facts: ExtractedFacts,
    stats: ThreadStats,
    rec: ReconciliationResult,
    as_of: datetime,
    *,
    stalled_after_days: int,
    min_confidence: float,
) -> list[HealthFactor]:
    f: list[HealthFactor] = []

    dms = facts.of(FactKind.DECISION_MAKER)
    if not dms:
        f.append(
            HealthFactor(id="no_decision_maker", label="No decision-maker identified", points=-15)
        )
    if len(stats.customer_senders) < 2:
        f.append(
            HealthFactor(
                id="single_threaded", label="Only one customer contact is engaging", points=-10
            )
        )

    budget = facts.best(FactKind.BUDGET)
    if budget is None:
        f.append(HealthFactor(id="budget_missing", label="Budget not discussed", points=-20))
    elif isinstance(budget.value, Budget) and budget.value.status == BudgetStatus.PENDING:
        f.append(
            HealthFactor(
                id="budget_pending",
                label="Budget approval pending",
                points=-10,
                evidence=budget.evidence,
            )
        )

    timeline = facts.best(FactKind.TIMELINE)
    if timeline is None:
        f.append(
            HealthFactor(
                id="timeline_missing", label="No target date from the customer", points=-15
            )
        )
    elif timeline.confidence < min_confidence:
        f.append(
            HealthFactor(
                id="timeline_hedged",
                label="Target date is tentative",
                points=-5,
                evidence=timeline.evidence,
            )
        )

    for d in rec.discrepancies:
        if (
            d.rule_id == "R-CLOSEDATE"
            and isinstance(d.email_value, date)
            and isinstance(d.crm_value, date)
            and d.email_value > d.crm_value
        ):
            days = (d.email_value - d.crm_value).days
            f.append(
                HealthFactor(
                    id="close_date_slipping",
                    label=f"Close date slipping by {days} days",
                    points=-15,
                    evidence=d.evidence,
                )
            )
        if (
            d.rule_id == "R-AMOUNT"
            and isinstance(d.email_value, float | int)
            and isinstance(d.crm_value, float | int)
            and d.email_value < d.crm_value
        ):
            f.append(
                HealthFactor(
                    id="amount_below_crm",
                    label="Customer budget is below the CRM amount",
                    points=-10,
                    evidence=d.evidence,
                )
            )

    risk_points = 0
    for i, r in enumerate(facts.of(FactKind.RISK)):
        if risk_points <= -30:
            break
        risk_points -= 10
        f.append(
            HealthFactor(
                id=f"risk_{i + 1}", label=f"Risk: {r.value}", points=-10, evidence=r.evidence
            )
        )

    if stats.last_customer_message_at is None:
        f.append(
            HealthFactor(id="no_customer_reply", label="Customer has never replied", points=-20)
        )
    else:
        idle = (as_of - stats.last_customer_message_at).days
        if idle > stalled_after_days:
            f.append(
                HealthFactor(id="stalled", label=f"No customer reply for {idle} days", points=-15)
            )

    signals = facts.of(FactKind.BUYING_SIGNAL)
    if signals:
        f.append(
            HealthFactor(
                id="buying_signals",
                label=f"{len(signals)} buying signal(s)",
                points=min(5 * len(signals), 10),
                evidence=signals[0].evidence,
            )
        )
    _ = crm  # reserved: stage-based factors arrive with opportunity history
    return f


def template_summary(score: int, band: HealthBand, factors: list[HealthFactor]) -> HealthNarrative:
    negatives = sorted((x for x in factors if x.points < 0), key=lambda x: x.points)
    if not negatives:
        return HealthNarrative(
            summary=f"Deal health is {score} ({band.value}) with no negative factors found.",
            top_concern=None,
        )
    names = ", ".join(x.label.lower() for x in negatives[:2])
    return HealthNarrative(
        summary=f"Deal health is {score} ({band.value}). Main factors: {names}.",
        top_concern=negatives[0].label,
    )


class RiskHealthAgent:
    def __init__(self, llm: LLMClient, *, stalled_after_days: int, min_confidence: float):
        self._llm = llm
        self._stalled = stalled_after_days
        self._min_conf = min_confidence

    def assess(
        self,
        crm: CRMSnapshot,
        facts: ExtractedFacts,
        stats: ThreadStats,
        rec: ReconciliationResult,
        as_of: datetime,
    ) -> DealHealth:
        factors = score_factors(
            crm,
            facts,
            stats,
            rec,
            as_of,
            stalled_after_days=self._stalled,
            min_confidence=self._min_conf,
        )
        score = max(0, min(100, BASE_SCORE + sum(x.points for x in factors)))
        band = band_for(score)

        lines = [f"Score: {score} ({band.value})", "Factors:"]
        lines += [f"- {x.label} ({x.points:+d})" for x in factors] or ["- none"]
        narrative = self._llm.structured(
            task="health", system=SYSTEM, user="\n".join(lines), schema=HealthNarrative
        )
        allowed = _allowed_numbers(score, factors)
        text = f"{narrative.summary} {narrative.top_concern or ''}"
        source: Literal["llm", "template"] = "llm"
        if ungrounded_numbers(text, allowed):
            narrative, source = template_summary(score, band, factors), "template"

        return DealHealth(
            score=score,
            band=band,
            factors=factors,
            summary=narrative.summary,
            top_concern=narrative.top_concern,
            narrative_source=source,
        )


def _allowed_numbers(score: int, factors: list[HealthFactor]) -> set[float]:
    from sca.shared.grounding import numbers_in

    allowed: set[float] = {float(score), 0.0, 100.0}
    for x in factors:
        allowed.add(float(abs(x.points)))
        allowed |= numbers_in(x.label)
    return allowed
