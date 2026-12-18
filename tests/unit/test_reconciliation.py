from datetime import UTC, date, datetime

import pytest

from sca.agents.reconciliation.rules import Reconciler, idempotency_key, match_contact
from sca.config import Settings
from sca.shared.schemas import (
    Account,
    Budget,
    BudgetStatus,
    Contact,
    CRMSnapshot,
    Evidence,
    ExtractedFacts,
    Fact,
    FactKind,
    FieldStatus,
    Opportunity,
    Person,
)

EV = [Evidence(source="email", ref="m1", quote="quoted text for the test")]


def crm(amount: float | None = 100_000, close: date | None = date(2027, 1, 31)) -> CRMSnapshot:
    return CRMSnapshot(
        account=Account(id="001A", key="ACC-T", name="Test Co"),
        contacts=[Contact(id="003A", name="Marcus Fischer", title="VP of Sales")],
        opportunity=Opportunity(
            id="006A", name="Deal", stage="Proposal", amount=amount, close_date=close
        ),
        fetched_at=datetime.now(UTC),
    )


def fact(kind: FactKind, value: object, conf: float = 0.7) -> Fact:
    return Fact(kind=kind, value=value, confidence=conf, evidence=EV)  # type: ignore[arg-type]


def run(settings: Settings, snap: CRMSnapshot, *facts: Fact):  # type: ignore[no-untyped-def]
    return Reconciler(settings).run(snap, ExtractedFacts(account_key="ACC-T", facts=list(facts)))


def test_close_date_within_tolerance_is_confirmed(settings: Settings) -> None:
    r = run(settings, crm(), fact(FactKind.TIMELINE, date(2027, 2, 5)))
    assert r.confirmed_fields == ["Opportunity.CloseDate"]
    assert r.discrepancies == [] and r.proposed_updates == []


def test_close_date_conflict_is_flagged_and_proposed(settings: Settings) -> None:
    r = run(settings, crm(), fact(FactKind.TIMELINE, date(2027, 3, 15)))
    (d,) = r.discrepancies
    assert (d.rule_id, d.status) == ("R-CLOSEDATE", FieldStatus.CONFLICT)
    (u,) = r.proposed_updates
    assert (u.sobject, u.record_id, u.field, u.old, u.new) == (
        "Opportunity",
        "006A",
        "CloseDate",
        "2027-01-31",
        "2027-03-15",
    )


def test_low_confidence_conflict_is_flagged_but_never_proposed(settings: Settings) -> None:
    r = run(settings, crm(), fact(FactKind.TIMELINE, date(2027, 3, 15), conf=0.45))
    assert len(r.discrepancies) == 1 and r.proposed_updates == []
    assert "below" in r.discrepancies[0].note


@pytest.mark.parametrize(("email_amount", "conflict"), [(105_000, False), (70_000, True)])
def test_amount_tolerance(settings: Settings, email_amount: float, conflict: bool) -> None:
    b = Budget(status=BudgetStatus.APPROVED, amount=email_amount)
    r = run(settings, crm(), fact(FactKind.BUDGET, b))
    assert bool(r.proposed_updates) is conflict


def test_amount_missing_everywhere_is_reported(settings: Settings) -> None:
    r = run(settings, crm(amount=None))
    (d,) = r.discrepancies
    assert (d.rule_id, d.status) == ("R-AMOUNT", FieldStatus.MISSING)
    assert r.proposed_updates == []


def test_crm_amount_and_silent_email_is_not_a_discrepancy(settings: Settings) -> None:
    assert run(settings, crm()).discrepancies == []


def test_new_decision_maker_proposes_contact_create(settings: Settings) -> None:
    r = run(
        settings, crm(), fact(FactKind.DECISION_MAKER, Person(name="Leila Haddad", title="CRO"))
    )
    (u,) = r.proposed_updates
    assert u.sobject == "Contact" and u.record_id is None and u.new["Name"] == "Leila Haddad"


def test_title_change_on_existing_contact(settings: Settings) -> None:
    r = run(
        settings,
        crm(),
        fact(FactKind.DECISION_MAKER, Person(name="Marcus Fischer", title="Chief Revenue Officer")),
    )
    (u,) = r.proposed_updates
    assert (u.record_id, u.field, u.old, u.new) == (
        "003A",
        "Title",
        "VP of Sales",
        "Chief Revenue Officer",
    )


def test_equivalent_titles_are_not_conflicts(settings: Settings) -> None:
    r = run(
        settings,
        crm(),
        fact(
            FactKind.DECISION_MAKER, Person(name="Marcus Fischer", title="Vice President of Sales")
        ),
    )
    assert r.proposed_updates == [] and r.confirmed_fields == ["Contact.003A"]


def test_contact_matching_handles_initials() -> None:
    contacts = [Contact(id="1", name="Marcus Fischer")]
    assert match_contact("marcus  FISCHER", contacts) is not None
    assert match_contact("M. Fischer", contacts) is not None
    assert match_contact("Anna Fischer", contacts) is None


def test_idempotency_key_is_stable_per_transition() -> None:
    a = idempotency_key("006A", "CloseDate", "2027-01-31", "2027-03-15")
    assert a == idempotency_key("006A", "CloseDate", "2027-01-31", "2027-03-15")
    assert a != idempotency_key("006A", "CloseDate", "2027-03-15", "2027-01-31")


def test_later_statement_supersedes_earlier(settings: Settings) -> None:
    early = fact(FactKind.TIMELINE, date(2027, 1, 31), conf=0.8).model_copy(
        update={"stated_at": datetime(2026, 10, 1, tzinfo=UTC)}
    )
    late = fact(FactKind.TIMELINE, date(2027, 3, 15), conf=0.7).model_copy(
        update={"stated_at": datetime(2026, 10, 20, tzinfo=UTC)}
    )
    r = run(settings, crm(), early, late)
    assert [u.new for u in r.proposed_updates] == ["2027-03-15"]
