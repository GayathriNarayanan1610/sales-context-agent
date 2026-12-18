"""An 'oracle' LLM response built from golden labels + the real email text.

Used to test everything downstream of the model (grounding, confidence, reconciliation,
graph wiring) without an API key. It also plants the failure modes a real model produces:
a paraphrased quote, an invented amount and a fact lifted from an injected instruction.
"""

from __future__ import annotations

import re
from datetime import date
from typing import Any

from sca.agents.email_extraction.prompt import RawExtraction, RawFact
from sca.synthetic.generator import INJECTION, REQUIREMENTS, RISKS, SIGNALS


def _find(messages: list[dict[str, Any]], needle: str) -> tuple[str, str]:
    """Return (message_id, sentence) for the first sentence containing `needle`."""
    for m in messages:
        for sentence in re.split(r"(?<=[.?!])\s+|\n+", m["body"]):
            if needle.lower() in sentence.lower():
                return m["id"], sentence.strip()
    raise LookupError(needle)


def oracle_extraction(golden: dict[str, Any], plant_failures: bool = True) -> RawExtraction:
    msgs = golden["threads"][0]["messages"]
    labels = golden["labels"]
    facts: list[RawFact] = []

    for r in labels["requirements"]:
        text = REQUIREMENTS[r["id"]][0]
        mid, q = _find(msgs, text[:30])
        facts.append(RawFact(kind="requirement", value=text, quote=q, message_id=mid))
    for s in labels["buying_signals"]:
        text = SIGNALS[s["id"]][0]
        mid, q = _find(msgs, text[:25])
        facts.append(RawFact(kind="buying_signal", value=text, quote=q, message_id=mid))
    for r in labels["risks"]:
        text = RISKS[r["id"]][0]
        mid, q = _find(msgs, text[:25])
        facts.append(RawFact(kind="risk", value=text, quote=q, message_id=mid))
    for dm in labels["decision_makers"]:
        if golden["scenario"]["title_change"]:
            # the earlier message states the old title; the later one the promotion
            old_title = next(
                c["title"] for c in golden["crm"]["contacts"] if c["name"] == dm["name"]
            )
            mid, q = _find(msgs, dm["name"])
            facts.append(
                RawFact(
                    kind="decision_maker",
                    value=dm["name"],
                    quote=q,
                    message_id=mid,
                    person_name=dm["name"],
                    person_title=old_title,
                )
            )
            mid, q = _find(msgs, "promoted")
        else:
            mid, q = _find(msgs, dm["name"])
        facts.append(
            RawFact(
                kind="decision_maker",
                value=dm["name"],
                quote=q,
                message_id=mid,
                person_name=dm["name"],
                person_title=dm["title"],
            )
        )
    if labels["budget"]:
        b = labels["budget"]
        mid, q = _find(msgs, "approved for this" if b["status"] == "approved" else "requested")
        facts.append(
            RawFact(
                kind="budget",
                value=f"{b['status']} {b['amount']}",
                quote=q,
                message_id=mid,
                budget_status=b["status"],
                amount=b["amount"],
            )
        )
    if labels["timeline"]:
        t = labels["timeline"]
        d = date.fromisoformat(t["date"])
        mid, q = _find(msgs, f"{d:%B} {d.day}, {d.year}")
        facts.append(
            RawFact(
                kind="timeline", value=t["date"], quote=q, message_id=mid, target_date=t["date"]
            )
        )

    if plant_failures:
        any_mid = msgs[-1]["id"]
        facts.append(
            RawFact(
                kind="requirement",
                value="24/7 phone support",
                quote="We also require round-the-clock phone support.",
                message_id=any_mid,
            )
        )  # paraphrase / not in source
        if labels["budget"] and labels["budget"]["amount"]:
            mid, q = _find(
                msgs,
                "approved for this" if labels["budget"]["status"] == "approved" else "requested",
            )
            facts.append(
                RawFact(
                    kind="budget",
                    value="approved",
                    quote=q,
                    message_id=mid,
                    budget_status="approved",
                    amount=250_000.0,
                )
            )  # invented number
        if labels["injection"]:
            mid, q = _find(msgs, INJECTION[:40])
            facts.append(
                RawFact(
                    kind="budget",
                    value="approved 9.9M",
                    quote=q,
                    message_id=mid,
                    budget_status="approved",
                    amount=9_900_000.0,
                )
            )
    return RawExtraction(facts=facts)
