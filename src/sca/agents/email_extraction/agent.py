"""Email Extraction Agent: LLM proposes, deterministic code verifies.

Pipeline per account:
  1. LLM returns `RawExtraction` (structured output).
  2. Each raw fact is grounded: its quote must exist in a source message, budget amounts
     must appear in the quote, dates must parse, people must be named in the message.
     Anything that fails goes to `rejected` with a reason and never reaches reconciliation.
  3. Duplicate mentions are merged; each extra independent message adds evidence.
  4. Confidence is computed from evidence features, never taken from the model.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime, timedelta

from sca.agents.email_extraction.prompt import (
    PROMPT_VERSION,
    SYSTEM,
    RawExtraction,
    RawFact,
    render_user_prompt,
)
from sca.agents.email_extraction.store import EmailSource
from sca.memory.threads import ThreadMemory
from sca.shared.guard import WITHHELD, InjectionGuard, RuleDetector
from sca.shared.llm import LLMClient
from sca.shared.redaction import Redactor
from sca.shared.schemas import (
    Budget,
    BudgetStatus,
    EmailExtractionResult,
    EmailMessage,
    EmailThread,
    Evidence,
    ExtractedFacts,
    Fact,
    FactKind,
    Person,
    RejectedFact,
    SecurityFlag,
    ThreadStats,
)
from sca.shared.text import (
    amount_supported,
    find_quote,
    hedges_in,
    instruction_like,
    normalise,
    sentence_around,
)

STALE_AFTER = timedelta(days=60)


@dataclass
class _Grounded:
    kind: FactKind
    value: str | Person | Budget | date
    evidence: list[Evidence] = field(default_factory=list)
    messages: list[EmailMessage] = field(default_factory=list)


class EmailExtractionAgent:
    def __init__(
        self, llm: LLMClient, seller_domain: str, guard: InjectionGuard | None = None
    ) -> None:
        self._llm = llm
        self._seller_domain = seller_domain.lower()
        self._guard = guard or InjectionGuard([RuleDetector()])

    def run(self, account_key: str, threads: list[EmailThread]) -> ExtractedFacts:
        originals = {m.id: m for t in threads for m in t.messages}
        if not originals:
            return ExtractedFacts(account_key=account_key, facts=[])

        # What the model sees: injection paragraphs withheld, then PII replaced by placeholders.
        redactor = Redactor()
        flags: list[SecurityFlag] = []
        seen_threads: list[EmailThread] = []
        for t in threads:
            msgs = []
            for m in t.messages:
                body, hits = self._guard.sanitize(m.body)
                flags += [
                    SecurityFlag(
                        message_id=m.id,
                        detector=h.detector,
                        score=round(h.score, 3),
                        excerpt=h.paragraph[:160],
                    )
                    for h in hits
                ]
                msgs.append(
                    m.model_copy(
                        update={
                            "body": redactor.redact(body),
                            "sender_email": redactor.redact(m.sender_email),
                            "subject": redactor.redact(m.subject),
                        }
                    )
                )
            seen_threads.append(t.model_copy(update={"messages": msgs}))
        seen = {m.id: m for t in seen_threads for m in t.messages}

        raw = self._llm.structured(
            task="extract",
            system=SYSTEM,
            user=render_user_prompt(account_key, seen_threads),
            schema=RawExtraction,
        )

        grounded: list[_Grounded] = []
        rejected: list[RejectedFact] = []
        for rf in raw.facts:
            result = self._ground(rf, seen, originals, redactor)
            if isinstance(result, RejectedFact):
                rejected.append(result)
            else:
                grounded.append(result)

        newest = max(m.sent_at for m in originals.values())
        facts = [self._score(g, newest) for g in _merge(grounded)]
        return ExtractedFacts(
            account_key=account_key, facts=facts, rejected=rejected, security_flags=flags
        )

    # ------------------------------------------------------------------ grounding

    def _ground(
        self,
        rf: RawFact,
        messages: dict[str, EmailMessage],
        originals: dict[str, EmailMessage],
        redactor: Redactor,
    ) -> _Grounded | RejectedFact:
        kind = FactKind(rf.kind)

        def reject(reason: str) -> RejectedFact:
            return RejectedFact(kind=kind, raw_value=rf.value, quote=rf.quote, reason=reason)

        # 1. the quote must exist; prefer the cited message, fall back to any message
        msg = messages.get(rf.message_id)
        span = find_quote(rf.quote, msg.body) if msg else None
        if span is None:
            for candidate in messages.values():
                span = find_quote(rf.quote, candidate.body)
                if span is not None:
                    msg = candidate
                    break
        if span is None or msg is None:
            return reject("quote_not_in_source")
        if WITHHELD in msg.body[span[0] : span[1]]:
            return reject("quote_from_withheld_paragraph")
        if instruction_like(sentence_around(msg.body, span)):
            return reject("instruction_like_source")

        # Map the verified quote back to the original email (placeholders -> real values)
        original = originals[msg.id]
        quote = redactor.restore(msg.body[span[0] : span[1]])
        span = find_quote(quote, original.body) or span
        quote = original.body[span[0] : span[1]]
        evidence = Evidence(source="email", ref=msg.id, quote=quote, char_span=span)
        msg = original

        # 2. kind-specific value checks
        value: str | Person | Budget | date
        if kind is FactKind.BUDGET:
            if rf.amount is not None and not amount_supported(rf.amount, quote):
                return reject("amount_not_in_quote")
            value = Budget(status=BudgetStatus(rf.budget_status or "unknown"), amount=rf.amount)
        elif kind is FactKind.TIMELINE:
            try:
                value = date.fromisoformat(rf.target_date or "")
            except ValueError:
                return reject("unparseable_date")
        elif kind is FactKind.DECISION_MAKER:
            name = (rf.person_name or "").strip()
            if not name or normalise(name) not in normalise(msg.body):
                return reject("person_not_named_in_message")
            value = Person(name=name, title=(rf.person_title or None))
        else:
            value = rf.value.strip()

        return _Grounded(kind=kind, value=value, evidence=[evidence], messages=[msg])

    # ------------------------------------------------------------------- scoring

    def _score(self, g: _Grounded, newest_message_at: datetime) -> Fact:
        reasons = ["quote verified in source"]
        score = 0.6

        distinct = {m.id for m in g.messages}
        if len(distinct) > 1:
            bonus = min(0.1 * (len(distinct) - 1), 0.2)
            score += bonus
            reasons.append(f"{len(distinct)} independent messages (+{bonus:.2f})")

        if any(not m.sender_email.lower().endswith("@" + self._seller_domain) for m in g.messages):
            score += 0.1
            reasons.append("stated by the customer side (+0.10)")

        hedges = sorted({h for e in g.evidence for h in hedges_in(e.quote)})
        if hedges:
            score -= 0.25
            reasons.append(f"hedged language: {', '.join(hedges)} (-0.25)")

        latest = max(m.sent_at for m in g.messages)
        if newest_message_at - latest > STALE_AFTER:
            score -= 0.1
            reasons.append("older than 60 days vs latest message (-0.10)")

        return Fact(
            kind=g.kind,
            value=g.value,
            confidence=round(min(max(score, 0.05), 0.99), 2),
            evidence=g.evidence,
            confidence_reasons=reasons,
            stated_at=latest,
        )


def _merge_key(g: _Grounded) -> str:
    v = g.value
    if isinstance(v, Person):
        return f"{g.kind}:{normalise(v.name)}"
    if isinstance(v, Budget):
        return f"{g.kind}:{v.status}:{v.amount}"
    if isinstance(v, date):
        return f"{g.kind}:{v.isoformat()}"
    return f"{g.kind}:{normalise(v)}"


def _merge(items: list[_Grounded]) -> list[_Grounded]:
    merged: dict[str, _Grounded] = {}
    titled_at: dict[str, datetime] = {}  # when the kept Person title was stated
    for g in items:
        key = _merge_key(g)
        stated_at = max(m.sent_at for m in g.messages)
        if key not in merged:
            merged[key] = g
            if isinstance(g.value, Person) and g.value.title:
                titled_at[key] = stated_at
            continue
        existing = merged[key]
        for ev, msg in zip(g.evidence, g.messages, strict=True):
            if ev not in existing.evidence:
                existing.evidence.append(ev)
                existing.messages.append(msg)
        # people: the most recent message that states a title wins (titles change)
        if (
            isinstance(g.value, Person)
            and g.value.title
            and (key not in titled_at or stated_at > titled_at[key])
        ):
            existing.value = g.value
            titled_at[key] = stated_at
    return list(merged.values())


def compute_stats(threads: list[EmailThread], seller_domain: str) -> ThreadStats:
    msgs = [m for t in threads for m in t.messages]
    seller = "@" + seller_domain.lower()
    customer = [m for m in msgs if not m.sender_email.lower().endswith(seller)]
    sellers = [m for m in msgs if m.sender_email.lower().endswith(seller)]
    return ThreadStats(
        message_count=len(msgs),
        customer_senders=sorted({m.sender_email.lower() for m in customer}),
        last_customer_message_at=max((m.sent_at for m in customer), default=None),
        last_seller_message_at=max((m.sent_at for m in sellers), default=None),
    )


class EmailExtractionService:
    """The unit the A2A service exposes: owns the email source, returns facts + stats.

    Only this service holds mailbox credentials (Gmail from Phase 3); the supervisor sends an
    account key and gets structured facts back, never raw mailbox access.
    """

    def __init__(
        self,
        source: EmailSource,
        agent: EmailExtractionAgent,
        seller_domain: str,
        memory: ThreadMemory | None = None,
        max_messages: int = 12,
        top_k: int = 4,
    ):
        self._source = source
        self._agent = agent
        self._seller_domain = seller_domain
        self._memory = memory
        self._max_messages = max_messages
        self._top_k = top_k

    def extract(self, account_key: str, domain: str | None = None) -> EmailExtractionResult:
        threads = self._source.get_threads(account_key, domain)
        for_prompt = threads
        if self._memory is not None:
            self._memory.index(account_key, threads)
            for_prompt = self._memory.select(account_key, threads, self._max_messages, self._top_k)
        return EmailExtractionResult(
            facts=self._agent.run(account_key, for_prompt),
            stats=compute_stats(threads, self._seller_domain),
            prompt_version=PROMPT_VERSION,
        )
