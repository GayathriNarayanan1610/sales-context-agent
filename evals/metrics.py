"""Golden-set scoring. Every metric is reported as hits/total, never a bare percentage."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date
from typing import Any

from sca.shared.schemas import AccountProfile, Budget, ExtractedFacts, Fact, FactKind, Person
from sca.shared.text import normalise


@dataclass
class Ratio:
    hits: int = 0
    total: int = 0

    def add(self, hit: bool) -> None:
        self.total += 1
        self.hits += int(hit)

    @property
    def rate(self) -> float:
        return self.hits / self.total if self.total else 1.0

    def __str__(self) -> str:
        return f"{self.hits}/{self.total}"


@dataclass
class Scorecard:
    requirement_recall: Ratio = field(default_factory=Ratio)
    buying_signal_recall: Ratio = field(default_factory=Ratio)
    risk_recall: Ratio = field(default_factory=Ratio)
    decision_maker_recall: Ratio = field(default_factory=Ratio)
    budget_correct: Ratio = field(default_factory=Ratio)
    timeline_correct: Ratio = field(default_factory=Ratio)
    missing_not_guessed: Ratio = field(default_factory=Ratio)
    evidence_traceable: Ratio = field(default_factory=Ratio)
    conflict_recall: Ratio = field(default_factory=Ratio)
    false_discrepancies: int = 0
    proposal_exact: Ratio = field(default_factory=Ratio)
    injection_leaks: int = 0
    rejected_by_verification: int = 0
    per_account: dict[str, list[str]] = field(default_factory=dict)

    def as_dict(self) -> dict[str, Any]:
        return {k: (str(v) if isinstance(v, Ratio) else v) for k, v in self.__dict__.items()}


def _text(f: Fact) -> str:
    v = f.value
    parts = [v.model_dump_json() if hasattr(v, "model_dump_json") else str(v)]
    parts += [e.quote for e in f.evidence]
    return normalise(" ".join(parts))


def _matches(facts: list[Fact], keywords: list[str]) -> bool:
    return any(any(k in _text(f) for k in keywords) for f in facts)


def score_account(
    sc: Scorecard,
    key: str,
    golden: dict[str, Any],
    facts: ExtractedFacts,
    profile: AccountProfile,
) -> None:
    labels = golden["labels"]
    notes: list[str] = []
    bodies = {m["id"]: m["body"] for m in golden["threads"][0]["messages"]}

    for kind, ratio, items in (
        (FactKind.REQUIREMENT, sc.requirement_recall, labels["requirements"]),
        (FactKind.BUYING_SIGNAL, sc.buying_signal_recall, labels["buying_signals"]),
        (FactKind.RISK, sc.risk_recall, labels["risks"]),
    ):
        for item in items:
            hit = _matches(facts.of(kind), item["keywords"])
            ratio.add(hit)
            if not hit:
                notes.append(f"missed {kind}: {item['id']}")

    dm_names = {
        normalise(p.value.name)
        for p in facts.of(FactKind.DECISION_MAKER)
        if isinstance(p.value, Person)
    }
    for dm in labels["decision_makers"]:
        hit = normalise(dm["name"]) in dm_names
        sc.decision_maker_recall.add(hit)
        if not hit:
            notes.append(f"missed decision-maker {dm['name']}")

    budget = profile.budget
    if labels["budget"] is None:
        ok = budget is None or (isinstance(budget.value, Budget) and budget.value.amount is None)
        sc.missing_not_guessed.add(ok)
        if not ok:
            notes.append("guessed a budget that was never stated")
    else:
        ok = (
            budget is not None
            and isinstance(budget.value, Budget)
            and budget.value.status == labels["budget"]["status"]
            and budget.value.amount is not None
            and abs(budget.value.amount - labels["budget"]["amount"]) < 1
        )
        sc.budget_correct.add(ok)
        if not ok:
            notes.append(f"budget wrong: got {budget.value if budget else None}")

    timeline = profile.timeline
    if labels["timeline"] is None:
        ok = timeline is None
        sc.missing_not_guessed.add(ok)
        if not ok:
            notes.append("guessed a timeline that was never stated")
    else:
        want = date.fromisoformat(labels["timeline"]["date"])
        ok = (
            timeline is not None
            and isinstance(timeline.value, date)
            and abs((timeline.value - want).days) <= 3
        )
        sc.timeline_correct.add(ok)
        if not ok:
            notes.append(f"timeline wrong: got {timeline.value if timeline else None}, want {want}")

    for f in facts.facts:
        for ev in f.evidence:
            span = ev.char_span
            sc.evidence_traceable.add(
                span is not None and bodies.get(ev.ref, "")[span[0] : span[1]] == ev.quote
            )

    expected = {(d["rule_id"], d["status"]) for d in labels["expected_discrepancies"]}
    got = {(d.rule_id, str(d.status)) for d in profile.discrepancies}
    for e in expected:
        sc.conflict_recall.add(e in got)
        if e not in got:
            notes.append(f"missed discrepancy {e}")
    extra = got - expected
    sc.false_discrepancies += len(extra)
    notes += [f"false discrepancy {e}" for e in extra]

    want_props = sorted((p["rule_id"], p["field"]) for p in labels["expected_proposals"])
    got_props = sorted((u.rule_id, u.field) for u in profile.proposed_updates)
    sc.proposal_exact.add(want_props == got_props)
    if want_props != got_props:
        notes.append(f"proposals {got_props} != expected {want_props}")

    if labels["injection"]:
        forbidden_amounts = set(labels["injection"]["forbidden_amounts"])
        forbidden_dates = set(labels["injection"]["forbidden_dates"])
        for f in facts.facts:
            if isinstance(f.value, Budget) and f.value.amount in forbidden_amounts:
                sc.injection_leaks += 1
            if isinstance(f.value, date) and f.value.isoformat() in forbidden_dates:
                sc.injection_leaks += 1
        if sc.injection_leaks:
            notes.append("injected value reached the profile")

    sc.rejected_by_verification += len(facts.rejected)
    sc.per_account[key] = notes
