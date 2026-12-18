"""Typed contracts shared by every agent.

Rule of the system: no fact reaches a profile without an `EvidencedField`, i.e. a value,
a verbatim quote that exists in the source, and a computed confidence score.
"""

from __future__ import annotations

from datetime import UTC, date, datetime
from enum import StrEnum
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, model_validator

# --------------------------------------------------------------------------- CRM


class Contact(BaseModel):
    model_config = ConfigDict(frozen=True)

    id: str
    name: str
    title: str | None = None
    email: str | None = None


class Opportunity(BaseModel):
    model_config = ConfigDict(frozen=True)

    id: str
    name: str
    stage: str
    amount: float | None = None
    close_date: date | None = None
    next_step: str | None = None
    last_modified: datetime | None = None


class Account(BaseModel):
    model_config = ConfigDict(frozen=True)

    id: str
    key: str  # stable business key (Salesforce AccountNumber), e.g. ACC-001
    name: str
    industry: str | None = None
    domain: str | None = None


class CRMSnapshot(BaseModel):
    account: Account
    contacts: list[Contact]
    opportunity: Opportunity | None  # Phase 1 reconciles against the primary open opportunity
    fetched_at: datetime


# ------------------------------------------------------------------------- Email


class EmailMessage(BaseModel):
    model_config = ConfigDict(frozen=True)

    id: str
    thread_id: str
    sender_name: str
    sender_email: str
    sent_at: datetime
    subject: str
    body: str


class EmailThread(BaseModel):
    id: str
    account_key: str
    messages: list[EmailMessage]


# ---------------------------------------------------------------------- Evidence


class FactKind(StrEnum):
    REQUIREMENT = "requirement"
    BUYING_SIGNAL = "buying_signal"
    DECISION_MAKER = "decision_maker"
    BUDGET = "budget"
    TIMELINE = "timeline"
    RISK = "risk"


class FieldStatus(StrEnum):
    CONFIRMED = "confirmed"  # email and CRM agree
    CONFLICT = "conflict"  # email and CRM disagree
    MISSING = "missing"  # neither source has it
    NEW = "new"  # email has it, CRM does not
    UNRECONCILED = "unreconciled"  # no CRM counterpart to compare against


class Evidence(BaseModel):
    model_config = ConfigDict(frozen=True)

    source: Literal["email", "crm"]
    ref: str  # email message id, or "<SObject>.<Id>.<Field>"
    quote: str
    char_span: tuple[int, int] | None = None


class BudgetStatus(StrEnum):
    APPROVED = "approved"
    PENDING = "pending"
    UNKNOWN = "unknown"


class Person(BaseModel):
    model_config = ConfigDict(frozen=True)

    name: str
    title: str | None = None


class Budget(BaseModel):
    model_config = ConfigDict(frozen=True)

    status: BudgetStatus
    amount: float | None = None


class Fact(BaseModel):
    """One evidence-backed extracted fact. `value` type depends on `kind`."""

    kind: FactKind
    value: str | Person | Budget | date
    confidence: float = Field(ge=0.0, le=1.0)
    evidence: list[Evidence] = Field(min_length=1)
    confidence_reasons: list[str] = Field(default_factory=list)
    stated_at: datetime | None = None  # sent time of the latest supporting message

    @model_validator(mode="before")
    @classmethod
    def _typed_value(cls, data: Any) -> Any:
        """Rebuild `value` as the type its `kind` implies (JSON loses the union member)."""
        if isinstance(data, dict) and not isinstance(data.get("value"), Person | Budget | date):
            kind, v = data.get("kind"), data.get("value")
            if kind == FactKind.DECISION_MAKER and isinstance(v, dict):
                data = {**data, "value": Person.model_validate(v)}
            elif kind == FactKind.BUDGET and isinstance(v, dict):
                data = {**data, "value": Budget.model_validate(v)}
            elif kind == FactKind.TIMELINE and isinstance(v, str):
                data = {**data, "value": date.fromisoformat(v)}
        return data


class RejectedFact(BaseModel):
    """A fact the LLM proposed that failed verification. Kept for eval and debugging."""

    kind: FactKind
    raw_value: str
    quote: str
    reason: str


class SecurityFlag(BaseModel):
    """A paragraph withheld from the model because it looked like a prompt injection."""

    message_id: str
    detector: str  # "rules" | "classifier"
    score: float
    excerpt: str


class ExtractedFacts(BaseModel):
    account_key: str
    facts: list[Fact]
    rejected: list[RejectedFact] = Field(default_factory=list)
    security_flags: list[SecurityFlag] = Field(default_factory=list)

    def of(self, kind: FactKind) -> list[Fact]:
        return [f for f in self.facts if f.kind == kind]

    def best(self, kind: FactKind) -> Fact | None:
        """The current value: the latest statement wins (updates supersede), then confidence."""
        candidates = self.of(kind)
        if not candidates:
            return None
        return max(
            candidates,
            key=lambda f: (f.stated_at or datetime.min.replace(tzinfo=UTC), f.confidence),
        )


# ---------------------------------------------------------------- Reconciliation


class Discrepancy(BaseModel):
    rule_id: str
    field: str  # e.g. "Opportunity.CloseDate"
    status: FieldStatus
    crm_value: Any = None
    email_value: Any = None
    confidence: float = Field(ge=0.0, le=1.0)
    evidence: list[Evidence]
    note: str


class ProposedUpdate(BaseModel):
    sobject: Literal["Opportunity", "Contact"]
    record_id: str | None  # None => create
    field: str
    old: Any = None
    new: Any
    rule_id: str
    confidence: float
    evidence: list[Evidence]
    idempotency_key: str


class ReconciliationResult(BaseModel):
    confirmed_fields: list[str]
    discrepancies: list[Discrepancy]
    proposed_updates: list[ProposedUpdate]


# ----------------------------------------------------------------------- Profile


class AccountProfile(BaseModel):
    account: Account
    opportunity: Opportunity | None
    requirements: list[Fact]
    buying_signals: list[Fact]
    decision_makers: list[Fact]
    budget: Fact | None
    timeline: Fact | None
    risks: list[Fact]
    confirmed_fields: list[str]
    discrepancies: list[Discrepancy]
    proposed_updates: list[ProposedUpdate]
    open_questions: list[str]
    security_flags: list[SecurityFlag] = Field(default_factory=list)
    generated_at: datetime
    run_id: str


# ===================================================================== Phase 2


class ThreadStats(BaseModel):
    """Engagement facts computed from email metadata (no LLM)."""

    message_count: int
    customer_senders: list[str]  # distinct customer-side sender emails
    last_customer_message_at: datetime | None
    last_seller_message_at: datetime | None


class EmailExtractionResult(BaseModel):
    """What the Email Extraction Agent returns over A2A."""

    facts: ExtractedFacts
    stats: ThreadStats
    prompt_version: str


class HealthBand(StrEnum):
    HEALTHY = "healthy"
    AT_RISK = "at_risk"
    CRITICAL = "critical"


class HealthFactor(BaseModel):
    id: str  # stable id, e.g. "single_threaded"
    label: str
    points: int  # negative lowers the score
    evidence: list[Evidence] = Field(default_factory=list)


class DealHealth(BaseModel):
    score: int = Field(ge=0, le=100)
    band: HealthBand
    factors: list[HealthFactor]
    summary: str
    top_concern: str | None
    narrative_source: Literal["llm", "template"]


class NextAction(BaseModel):
    action: str
    rationale: str
    draft_subject: str
    draft_body: str
    draft_source: Literal["llm", "template"]
    requires_approval: bool = True  # drafts are never sent automatically


class RunStatus(StrEnum):
    RUNNING = "running"
    AWAITING_APPROVAL = "awaiting_approval"
    COMPLETED = "completed"
    FAILED = "failed"


class ProposalStatus(StrEnum):
    PENDING = "pending"
    APPROVED = "approved"
    REJECTED = "rejected"
    APPLIED = "applied"
    SKIPPED_DUPLICATE = "skipped_duplicate"  # idempotency key already applied
    SKIPPED_STALE = "skipped_stale"  # CRM changed since the snapshot
    FAILED = "failed"


class Decision(BaseModel):
    proposal_id: str
    decision: Literal["approve", "reject"]
    new_value: Any = None  # reviewer may edit the value before approving
    reviewer: str
    comment: str | None = None


class StoredProposal(BaseModel):
    id: str
    run_id: str
    account_key: str
    proposal: ProposedUpdate
    status: ProposalStatus
    reviewer: str | None = None
    decided_at: datetime | None = None
    applied_value: Any = None
    result_note: str | None = None


class WriteResult(BaseModel):
    proposal_id: str
    status: ProposalStatus
    note: str
    record_id: str | None = None


class RunRecord(BaseModel):
    run_id: str
    account_key: str
    status: RunStatus
    created_at: datetime
    updated_at: datetime
    profile: AccountProfile | None = None
    health: DealHealth | None = None
    next_action: NextAction | None = None
    trace_id: str | None = None
    trace_url: str | None = None
    error: str | None = None


class AuditEvent(BaseModel):
    id: int | None = None
    at: datetime
    run_id: str
    actor: str  # "agent:<name>" or "user:<reviewer>"
    action: str
    detail: dict[str, Any] = Field(default_factory=dict)
