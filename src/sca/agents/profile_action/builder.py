"""Profile & Action Agent. Phase 1: deterministic assembly of the account profile.

Phase 2 adds the LLM-written next-best-action and outreach draft on top of this profile.
"""

from __future__ import annotations

from datetime import UTC, datetime

from sca.shared.schemas import (
    AccountProfile,
    CRMSnapshot,
    ExtractedFacts,
    FactKind,
    ReconciliationResult,
)


def build_profile(
    crm: CRMSnapshot, facts: ExtractedFacts, rec: ReconciliationResult, run_id: str
) -> AccountProfile:
    questions: list[str] = []
    if not facts.of(FactKind.BUDGET):
        questions.append("Budget has not been discussed in email. Confirm budget and approval.")
    if not facts.of(FactKind.TIMELINE):
        questions.append("No target date in email. Confirm when they need to sign or go live.")
    if not facts.of(FactKind.DECISION_MAKER):
        questions.append("No decision-maker named in email. Ask who signs off.")
    if crm.opportunity is None:
        questions.append("No open opportunity in CRM for this account.")

    return AccountProfile(
        account=crm.account,
        opportunity=crm.opportunity,
        requirements=facts.of(FactKind.REQUIREMENT),
        buying_signals=facts.of(FactKind.BUYING_SIGNAL),
        decision_makers=facts.of(FactKind.DECISION_MAKER),
        budget=facts.best(FactKind.BUDGET),
        timeline=facts.best(FactKind.TIMELINE),
        risks=facts.of(FactKind.RISK),
        confirmed_fields=rec.confirmed_fields,
        discrepancies=rec.discrepancies,
        proposed_updates=rec.proposed_updates,
        open_questions=questions,
        security_flags=facts.security_flags,
        generated_at=datetime.now(UTC),
        run_id=run_id,
    )
