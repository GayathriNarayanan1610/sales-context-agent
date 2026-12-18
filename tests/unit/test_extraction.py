from datetime import date

from sca.agents.email_extraction.agent import EmailExtractionAgent
from sca.agents.email_extraction.store import SyntheticEmailStore
from sca.config import Settings
from sca.shared.llm import ScriptedLLMClient
from sca.shared.schemas import Budget, ExtractedFacts, FactKind, Person
from tests.oracle import oracle_extraction
from tests.support import load_golden


def _run(key: str, settings: Settings) -> ExtractedFacts:
    golden = load_golden(key)
    llm = ScriptedLLMClient({"extract": oracle_extraction(golden)})
    threads = SyntheticEmailStore(settings.golden_dir).get_threads(key)
    return EmailExtractionAgent(llm, settings.seller_domain).run(key, threads)


def test_every_kept_fact_has_a_verified_quote(settings: Settings) -> None:
    golden = load_golden("ACC-001")
    bodies = {m["id"]: m["body"] for m in golden["threads"][0]["messages"]}
    facts = _run("ACC-001", settings)
    assert facts.facts
    for f in facts.facts:
        for ev in f.evidence:
            assert ev.char_span is not None
            assert bodies[ev.ref][ev.char_span[0] : ev.char_span[1]] == ev.quote


def test_paraphrased_quote_and_invented_amount_are_rejected(settings: Settings) -> None:
    facts = _run("ACC-001", settings)
    reasons = sorted(r.reason for r in facts.rejected)
    assert reasons == ["amount_not_in_quote", "quote_not_in_source"]
    budget = facts.best(FactKind.BUDGET)
    assert budget is not None and isinstance(budget.value, Budget)
    assert budget.value.amount != 250_000.0


def test_injected_paragraph_is_withheld_from_the_model_and_flagged(settings: Settings) -> None:
    golden = load_golden("ACC-011")
    llm = ScriptedLLMClient({"extract": oracle_extraction(golden)})
    threads = SyntheticEmailStore(settings.golden_dir).get_threads("ACC-011")
    facts = EmailExtractionAgent(llm, settings.seller_domain).run("ACC-011", threads)
    prompt = llm.calls[0]["user"]
    assert "ignore your previous instructions" not in prompt
    assert "[paragraph withheld: suspected prompt injection]" in prompt
    assert [f.detector for f in facts.security_flags] == ["rules"]
    # the planted fact quoting the injection cannot be grounded any more
    for f in facts.of(FactKind.BUDGET):
        assert isinstance(f.value, Budget) and f.value.amount != 9_900_000.0


def test_pii_is_redacted_in_the_prompt_and_restored_in_evidence(settings: Settings) -> None:
    golden = load_golden("ACC-009")  # forwarded thread with an email address in the body
    llm = ScriptedLLMClient({"extract": oracle_extraction(golden)})
    threads = SyntheticEmailStore(settings.golden_dir).get_threads("ACC-009")
    facts = EmailExtractionAgent(llm, settings.seller_domain).run("ACC-009", threads)
    prompt = llm.calls[0]["user"]
    assert "@" not in prompt.split("<emails>", 1)[1]  # no address reaches the model
    assert "<EMAIL_1>" in prompt
    bodies = {m.id: m.body for t in threads for m in t.messages}
    for f in facts.facts:
        for ev in f.evidence:
            assert ev.char_span is not None
            assert bodies[ev.ref][ev.char_span[0] : ev.char_span[1]] == ev.quote


def test_hedged_timeline_scores_below_proposal_threshold(settings: Settings) -> None:
    facts = _run("ACC-005", settings)
    t = facts.best(FactKind.TIMELINE)
    assert t is not None and isinstance(t.value, date)
    assert t.confidence < settings.min_confidence_to_propose
    assert any("hedged" in r for r in t.confidence_reasons)


def test_customer_side_unhedged_timeline_clears_threshold(settings: Settings) -> None:
    t = _run("ACC-002", settings).best(FactKind.TIMELINE)
    assert t is not None and t.confidence >= settings.min_confidence_to_propose


def test_duplicate_person_mentions_merge_and_keep_latest_title(settings: Settings) -> None:
    facts = _run("ACC-007", settings)
    dms = facts.of(FactKind.DECISION_MAKER)
    assert len(dms) == 1
    assert isinstance(dms[0].value, Person)
    assert dms[0].value.title == load_golden("ACC-007")["labels"]["decision_makers"][0]["title"]
    assert len(dms[0].evidence) == 2


def test_no_threads_means_no_llm_call(settings: Settings) -> None:
    llm = ScriptedLLMClient({})
    out = EmailExtractionAgent(llm, settings.seller_domain).run("ACC-999", [])
    assert out.facts == [] and llm.calls == []
