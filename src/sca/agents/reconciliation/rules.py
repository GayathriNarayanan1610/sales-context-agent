"""Reconciliation Agent: deterministic rules, no LLM.

Each rule compares one email-derived fact with its CRM counterpart and returns:
  - a confirmed field, or
  - a `Discrepancy` (conflict / missing / new), plus
  - a `ProposedUpdate` only when the fact's confidence clears the threshold.

Nothing here writes to Salesforce. Proposals wait for human approval (Phase 2).
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import date
from typing import Any, Literal

from sca.config import Settings
from sca.shared.schemas import (
    Budget,
    Contact,
    CRMSnapshot,
    Discrepancy,
    ExtractedFacts,
    Fact,
    FactKind,
    FieldStatus,
    Person,
    ProposedUpdate,
    ReconciliationResult,
)
from sca.shared.text import normalise


@dataclass
class _Acc:
    confirmed: list[str] = field(default_factory=list)
    discrepancies: list[Discrepancy] = field(default_factory=list)
    proposals: list[ProposedUpdate] = field(default_factory=list)


def idempotency_key(record: str, field_name: str, old: Any, new: Any) -> str:
    """Same transition (record, field, old -> new) always yields the same key.

    The writer refuses a key it has already applied, so replaying a run or approving the
    same proposal twice cannot write twice.
    """
    payload = json.dumps([record, field_name, old, new], default=str, sort_keys=True)
    return hashlib.sha256(payload.encode()).hexdigest()[:32]


class Reconciler:
    def __init__(self, settings: Settings) -> None:
        self._s = settings
        self._rules: list[Callable[[CRMSnapshot, ExtractedFacts, _Acc], None]] = [
            self._close_date,
            self._amount,
            self._decision_makers,
        ]

    def run(self, crm: CRMSnapshot, facts: ExtractedFacts) -> ReconciliationResult:
        acc = _Acc()
        for rule in self._rules:
            rule(crm, facts, acc)
        return ReconciliationResult(
            confirmed_fields=acc.confirmed,
            discrepancies=acc.discrepancies,
            proposed_updates=acc.proposals,
        )

    # ----------------------------------------------------------------- helpers

    def _propose(
        self,
        acc: _Acc,
        *,
        fact: Fact,
        sobject: Literal["Opportunity", "Contact"],
        record_id: str | None,
        field_name: str,
        old: Any,
        new: Any,
        rule_id: str,
        record_label: str,
    ) -> bool:
        if fact.confidence < self._s.min_confidence_to_propose:
            return False
        acc.proposals.append(
            ProposedUpdate(
                sobject=sobject,
                record_id=record_id,
                field=field_name,
                old=old,
                new=new,
                rule_id=rule_id,
                confidence=fact.confidence,
                evidence=fact.evidence,
                idempotency_key=idempotency_key(record_id or record_label, field_name, old, new),
            )
        )
        return True

    def _below(self, fact: Fact) -> str:
        return (
            f" Confidence {fact.confidence:.2f} is below "
            f"{self._s.min_confidence_to_propose:.2f}, so no update is proposed."
        )

    # ------------------------------------------------------------------- rules

    def _close_date(self, crm: CRMSnapshot, facts: ExtractedFacts, acc: _Acc) -> None:
        fact = facts.best(FactKind.TIMELINE)
        opp = crm.opportunity
        if fact is None or opp is None:
            return
        assert isinstance(fact.value, date)
        email_date = fact.value
        field_name = "Opportunity.CloseDate"

        if opp.close_date is None:
            status, note = FieldStatus.NEW, "CRM has no close date; email states one."
        elif abs((email_date - opp.close_date).days) <= self._s.close_date_tolerance_days:
            acc.confirmed.append(field_name)
            return
        else:
            diff = (email_date - opp.close_date).days
            status = FieldStatus.CONFLICT
            note = f"Email target date is {abs(diff)} days {'later' if diff > 0 else 'earlier'}."

        proposed = self._propose(
            acc,
            fact=fact,
            sobject="Opportunity",
            record_id=opp.id,
            field_name="CloseDate",
            old=opp.close_date.isoformat() if opp.close_date else None,
            new=email_date.isoformat(),
            rule_id="R-CLOSEDATE",
            record_label=opp.id,
        )
        acc.discrepancies.append(
            Discrepancy(
                rule_id="R-CLOSEDATE",
                field=field_name,
                status=status,
                crm_value=opp.close_date,
                email_value=email_date,
                confidence=fact.confidence,
                evidence=fact.evidence,
                note=note + ("" if proposed else self._below(fact)),
            )
        )

    def _amount(self, crm: CRMSnapshot, facts: ExtractedFacts, acc: _Acc) -> None:
        opp = crm.opportunity
        if opp is None:
            return
        field_name = "Opportunity.Amount"
        budgets = [f for f in facts.of(FactKind.BUDGET) if isinstance(f.value, Budget)]
        with_amount = [f for f in budgets if isinstance(f.value, Budget) and f.value.amount]
        fact = (
            ExtractedFacts(account_key=facts.account_key, facts=with_amount).best(FactKind.BUDGET)
            if with_amount
            else None
        )

        if fact is None:
            if not budgets and opp.amount is None:
                acc.discrepancies.append(
                    Discrepancy(
                        rule_id="R-AMOUNT",
                        field=field_name,
                        status=FieldStatus.MISSING,
                        confidence=1.0,
                        evidence=[],
                        note="No amount in CRM and no budget in email. Ask the customer.",
                    )
                )
            return

        assert isinstance(fact.value, Budget) and fact.value.amount is not None
        email_amount = fact.value.amount
        if opp.amount is not None:
            rel = abs(email_amount - opp.amount) / max(opp.amount, 1.0)
            if rel <= self._s.amount_tolerance_pct:
                acc.confirmed.append(field_name)
                return
            status = FieldStatus.CONFLICT
            note = f"Email budget differs from CRM amount by {rel:.0%}."
        else:
            status, note = FieldStatus.NEW, "CRM has no amount; email states a budget."

        proposed = self._propose(
            acc,
            fact=fact,
            sobject="Opportunity",
            record_id=opp.id,
            field_name="Amount",
            old=opp.amount,
            new=email_amount,
            rule_id="R-AMOUNT",
            record_label=opp.id,
        )
        acc.discrepancies.append(
            Discrepancy(
                rule_id="R-AMOUNT",
                field=field_name,
                status=status,
                crm_value=opp.amount,
                email_value=email_amount,
                confidence=fact.confidence,
                evidence=fact.evidence,
                note=note + ("" if proposed else self._below(fact)),
            )
        )

    def _decision_makers(self, crm: CRMSnapshot, facts: ExtractedFacts, acc: _Acc) -> None:
        for fact in facts.of(FactKind.DECISION_MAKER):
            assert isinstance(fact.value, Person)
            person = fact.value
            contact = match_contact(person.name, crm.contacts)

            if contact is None:
                proposed = self._propose(
                    acc,
                    fact=fact,
                    sobject="Contact",
                    record_id=None,
                    field_name="*create*",
                    old=None,
                    new={"Name": person.name, "Title": person.title, "AccountId": crm.account.id},
                    rule_id="R-DM-NEW",
                    record_label=f"{crm.account.id}:{normalise(person.name)}",
                )
                acc.discrepancies.append(
                    Discrepancy(
                        rule_id="R-DM-NEW",
                        field="Contact",
                        status=FieldStatus.NEW,
                        email_value=person.model_dump(),
                        confidence=fact.confidence,
                        evidence=fact.evidence,
                        note=f"{person.name} is a decision-maker in email but not a CRM contact."
                        + ("" if proposed else self._below(fact)),
                    )
                )
                continue

            if person.title and contact.title and not _same_title(person.title, contact.title):
                proposed = self._propose(
                    acc,
                    fact=fact,
                    sobject="Contact",
                    record_id=contact.id,
                    field_name="Title",
                    old=contact.title,
                    new=person.title,
                    rule_id="R-DM-TITLE",
                    record_label=contact.id,
                )
                acc.discrepancies.append(
                    Discrepancy(
                        rule_id="R-DM-TITLE",
                        field=f"Contact.{contact.id}.Title",
                        status=FieldStatus.CONFLICT,
                        crm_value=contact.title,
                        email_value=person.title,
                        confidence=fact.confidence,
                        evidence=fact.evidence,
                        note=f"Title for {contact.name} differs between email and CRM."
                        + ("" if proposed else self._below(fact)),
                    )
                )
            else:
                acc.confirmed.append(f"Contact.{contact.id}")


def match_contact(name: str, contacts: list[Contact]) -> Contact | None:
    """Exact normalised match, else same last name + same first initial."""
    target = normalise(name)
    for c in contacts:
        if normalise(c.name) == target:
            return c
    parts = target.split()
    if len(parts) < 2:
        return None
    for c in contacts:
        cp = normalise(c.name).split()
        if len(cp) >= 2 and cp[-1] == parts[-1] and cp[0][0] == parts[0][0]:
            return c
    return None


def _same_title(a: str, b: str) -> bool:
    def canon(t: str) -> str:
        t = normalise(t).replace("&", "and").replace(",", "")
        for long, short in (
            ("vice president", "vp"),
            ("chief financial officer", "cfo"),
            ("chief revenue officer", "cro"),
            ("chief technology officer", "cto"),
        ):
            t = t.replace(long, short)
        return " ".join(t.split())

    return canon(a) == canon(b)
