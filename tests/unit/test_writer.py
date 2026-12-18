"""CRMWriter: idempotency, stale-record protection, failure release, contact create."""

from __future__ import annotations

from typing import Any

from sca.agents.crm.adapters import MockCRMAdapter
from sca.agents.crm.writer import CRMWriter
from sca.agents.reconciliation.rules import idempotency_key
from sca.shared.schemas import Evidence, ProposalStatus, ProposedUpdate, StoredProposal
from sca.storage.store import MemoryStore
from tests.support import GOLDEN, load_golden

EV = [Evidence(source="email", ref="m", quote="quoted text for tests")]
OPP = load_golden("ACC-002")["crm"]["opportunity"]


def proposal(
    old: Any = None,
    new: Any = "2027-06-30",
    field: str = "CloseDate",
    record_id: str | None = OPP["id"],
    sobject: str = "Opportunity",
) -> StoredProposal:
    old = OPP["close_date"] if old is None and field == "CloseDate" else old
    p = ProposedUpdate(
        sobject=sobject,
        record_id=record_id,
        field=field,
        old=old,
        new=new,  # type: ignore[arg-type]
        rule_id="R-TEST",
        confidence=0.8,
        evidence=EV,
        idempotency_key=idempotency_key(record_id or "ACC-002", field, old, new),
    )
    return StoredProposal(
        id="run1-p1",
        run_id="run1",
        account_key="ACC-002",
        proposal=p,
        status=ProposalStatus.APPROVED,
    )


async def _store_with(sp: StoredProposal) -> MemoryStore:
    store = MemoryStore()
    await store.create_run("run1", "ACC-002")
    await store.add_proposals("run1", "ACC-002", [sp.proposal])
    return store


async def test_applies_once_then_skips_duplicate() -> None:
    crm, sp = MockCRMAdapter(GOLDEN), proposal()
    store = await _store_with(sp)
    w = CRMWriter(crm, store)
    (first,) = await w.apply("run1", [sp])
    (second,) = await w.apply("run1", [sp])
    assert first.status == ProposalStatus.APPLIED
    assert second.status == ProposalStatus.SKIPPED_DUPLICATE
    assert len(crm.writes) == 1
    assert crm.get_field("Opportunity", OPP["id"], "CloseDate") == "2027-06-30"


async def test_stale_record_is_not_overwritten_and_claim_is_released() -> None:
    crm, sp = MockCRMAdapter(GOLDEN), proposal()
    crm.update("Opportunity", OPP["id"], {"CloseDate": "2027-02-14"})  # someone edited it
    crm.writes.clear()
    store = await _store_with(sp)
    (r,) = await CRMWriter(crm, store).apply("run1", [sp])
    assert r.status == ProposalStatus.SKIPPED_STALE and "2027-02-14" in r.note
    assert crm.writes == [] and store.applied == {}


async def test_failed_write_releases_claim_so_retry_works() -> None:
    class Flaky(MockCRMAdapter):
        fail = True

        def update(self, sobject: str, record_id: str, fields: dict[str, Any]) -> None:
            if self.fail:
                self.fail = False
                raise ConnectionError("salesforce down")
            super().update(sobject, record_id, fields)

    crm, sp = Flaky(GOLDEN), proposal()
    store = await _store_with(sp)
    w = CRMWriter(crm, store)
    (r1,) = await w.apply("run1", [sp])
    (r2,) = await w.apply("run1", [sp])
    assert (r1.status, r2.status) == (ProposalStatus.FAILED, ProposalStatus.APPLIED)


async def test_reviewer_edit_is_written_under_its_own_key() -> None:
    crm, sp = MockCRMAdapter(GOLDEN), proposal()
    edited = sp.model_copy(update={"applied_value": "2027-05-01"})
    store = await _store_with(sp)
    (r,) = await CRMWriter(crm, store).apply("run1", [edited])
    assert r.status == ProposalStatus.APPLIED
    assert crm.get_field("Opportunity", OPP["id"], "CloseDate") == "2027-05-01"
    assert sp.proposal.idempotency_key not in store.applied


async def test_contact_create_skips_when_contact_now_exists() -> None:
    crm = MockCRMAdapter(GOLDEN)
    acc_id = load_golden("ACC-002")["crm"]["account"]["id"]
    new = {"Name": "Leila Haddad", "Title": "CRO", "AccountId": acc_id}
    sp = proposal(old=None, new=new, field="*create*", record_id=None, sobject="Contact")
    store = await _store_with(sp)
    w = CRMWriter(crm, store)
    (r1,) = await w.apply("run1", [sp])
    assert r1.status == ProposalStatus.APPLIED and crm.writes[0][2]["LastName"] == "Haddad"
    store.applied.clear()  # even if the key were lost, the existence check protects the CRM
    (r2,) = await w.apply("run1", [sp])
    assert r2.status == ProposalStatus.SKIPPED_STALE
