"""The only code path that writes to the CRM. It runs after human approval, never before.

Per approved proposal, in this order:
  1. Claim the change's idempotency key in Postgres. Already claimed -> skip (duplicate).
  2. Re-read the field from the CRM. If it no longer equals the value the proposal was based
     on, someone changed it since the snapshot -> release the claim, skip (stale).
  3. Write. On any error -> release the claim so a retry is possible, mark failed.
  4. Append every outcome to the audit log.
"""

from __future__ import annotations

import asyncio
import logging
from datetime import date
from typing import Any

from sca.agents.crm.adapters import CRMAdapter
from sca.agents.reconciliation.rules import idempotency_key, match_contact
from sca.shared.schemas import ProposalStatus, StoredProposal, WriteResult
from sca.storage.store import Store

log = logging.getLogger(__name__)


def _same(a: Any, b: Any) -> bool:
    if a is None or b is None:
        return a is None and b is None
    if isinstance(a, int | float) or isinstance(b, int | float):
        try:
            return abs(float(a) - float(b)) < 0.005
        except (TypeError, ValueError):
            return False
    if isinstance(a, date) or isinstance(b, date):
        return str(a)[:10] == str(b)[:10]
    return str(a).strip() == str(b).strip()


class CRMWriter:
    def __init__(self, crm: CRMAdapter, store: Store) -> None:
        self._crm = crm
        self._store = store

    async def apply(self, run_id: str, approved: list[StoredProposal]) -> list[WriteResult]:
        results = []
        for sp in approved:
            result = await self._apply_one(run_id, sp)
            await self._store.set_proposal(sp.id, result.status, note=result.note)
            await self._store.audit(
                run_id,
                "agent:crm-writer",
                f"write.{result.status}",
                {"proposal_id": sp.id, "note": result.note, "record_id": result.record_id},
            )
            results.append(result)
        return results

    async def _apply_one(self, run_id: str, sp: StoredProposal) -> WriteResult:
        p = sp.proposal
        value = sp.applied_value if sp.applied_value is not None else p.new
        key = (
            p.idempotency_key
            if _same(value, p.new) or isinstance(value, dict)
            else idempotency_key(p.record_id or sp.account_key, p.field, p.old, value)
        )

        if not await self._store.claim_change(key, sp.id):
            return WriteResult(
                proposal_id=sp.id,
                status=ProposalStatus.SKIPPED_DUPLICATE,
                note="this exact change was already applied",
                record_id=p.record_id,
            )
        try:
            if p.record_id is None:  # create a Contact
                snapshot = await asyncio.to_thread(self._crm.get_snapshot, sp.account_key)
                if match_contact(value["Name"], snapshot.contacts) is not None:
                    await self._store.release_change(key)
                    return WriteResult(
                        proposal_id=sp.id,
                        status=ProposalStatus.SKIPPED_STALE,
                        note="a matching contact now exists in the CRM",
                    )
                first, _, last = value["Name"].rpartition(" ")
                fields = {
                    "FirstName": first or None,
                    "LastName": last,
                    "Title": value.get("Title"),
                    "AccountId": value["AccountId"],
                }
                new_id = await asyncio.to_thread(
                    self._crm.create, p.sobject, {k: v for k, v in fields.items() if v}
                )
                return WriteResult(
                    proposal_id=sp.id,
                    status=ProposalStatus.APPLIED,
                    note=f"created {p.sobject}",
                    record_id=new_id,
                )

            current = await asyncio.to_thread(self._crm.get_field, p.sobject, p.record_id, p.field)
            if not _same(current, p.old):
                await self._store.release_change(key)
                return WriteResult(
                    proposal_id=sp.id,
                    status=ProposalStatus.SKIPPED_STALE,
                    note=f"{p.field} is now {current!r}, proposal was based on {p.old!r}",
                    record_id=p.record_id,
                )
            await asyncio.to_thread(self._crm.update, p.sobject, p.record_id, {p.field: value})
            return WriteResult(
                proposal_id=sp.id,
                status=ProposalStatus.APPLIED,
                note=f"{p.field}: {p.old!r} -> {value!r}",
                record_id=p.record_id,
            )
        except Exception as exc:
            await self._store.release_change(key)
            log.exception("write failed for %s", sp.id)
            return WriteResult(
                proposal_id=sp.id,
                status=ProposalStatus.FAILED,
                note=f"{type(exc).__name__}: {str(exc)[:200]}",
                record_id=p.record_id,
            )
