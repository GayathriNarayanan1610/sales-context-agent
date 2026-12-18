r"""Supervisor graph (LangGraph, async, checkpointed).

    START -> fetch_crm -> extract_emails (A2A) -> reconcile -+-> assess_health (A2A) -+
                                                             +-> build_profile -------+
    (both) -> next_action -> persist -> proposals? --no--> END
                                  | yes
                          await_approval (interrupt) -> human decision -> apply_updates -> END

Extraction follows the CRM fetch because Gmail searches by the account's domain, which only
the CRM agent knows.

State holds JSON-serialisable dicts (pydantic `model_dump(mode="json")`), so a checkpoint
written by one process can be resumed by another after a restart.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime
from typing import Any, TypedDict

from langgraph.graph import END, START, StateGraph
from langgraph.types import interrupt

from sca.agents.crm.adapters import CRMAdapter
from sca.agents.crm.writer import CRMWriter
from sca.agents.profile_action.action import ProfileActionAgent
from sca.agents.profile_action.builder import build_profile
from sca.agents.reconciliation.rules import Reconciler
from sca.services.agents import EmailPort, RiskPort
from sca.shared.schemas import (
    AccountProfile,
    CRMSnapshot,
    DealHealth,
    Decision,
    EmailExtractionResult,
    NextAction,
    ProposalStatus,
    ReconciliationResult,
    RunStatus,
)
from sca.shared.tracing import Tracer
from sca.storage.store import Store

log = logging.getLogger(__name__)


class RunState(TypedDict, total=False):
    run_id: str
    account_key: str
    as_of: str
    crm: dict[str, Any]
    extraction: dict[str, Any]
    reconciliation: dict[str, Any]
    health: dict[str, Any]
    profile: dict[str, Any]
    next_action: dict[str, Any]
    proposal_ids: list[str]
    decisions: list[dict[str, Any]]
    write_results: list[dict[str, Any]]


@dataclass(frozen=True)
class Deps:
    crm: CRMAdapter
    email: EmailPort
    risk: RiskPort
    reconciler: Reconciler
    action: ProfileActionAgent
    writer: CRMWriter
    store: Store
    tracer: Tracer


Node = Callable[[RunState], Awaitable[dict[str, Any]]]


def _traced(deps: Deps, name: str, fn: Node) -> Node:
    async def wrapped(state: RunState) -> dict[str, Any]:
        with deps.tracer.span(name, metadata={"run_id": state["run_id"]}):
            return await fn(state)

    return wrapped


def build_graph(deps: Deps, checkpointer: Any = None) -> Any:
    def crm_of(s: RunState) -> CRMSnapshot:
        return CRMSnapshot.model_validate(s["crm"])

    def ext_of(s: RunState) -> EmailExtractionResult:
        return EmailExtractionResult.model_validate(s["extraction"])

    async def fetch_crm(s: RunState) -> dict[str, Any]:
        snap = await asyncio.to_thread(deps.crm.get_snapshot, s["account_key"])
        return {"crm": snap.model_dump(mode="json")}

    async def extract_emails(s: RunState) -> dict[str, Any]:
        domain = crm_of(s).account.domain  # Gmail searches by the customer's domain
        result = await deps.email.extract(s["account_key"], domain, deps.tracer.current_context())
        return {"extraction": result.model_dump(mode="json")}

    async def reconcile(s: RunState) -> dict[str, Any]:
        rec = deps.reconciler.run(crm_of(s), ext_of(s).facts)
        return {"reconciliation": rec.model_dump(mode="json")}

    async def assess_health(s: RunState) -> dict[str, Any]:
        ext = ext_of(s)
        health = await deps.risk.assess(
            crm_of(s),
            ext.facts,
            ext.stats,
            ReconciliationResult.model_validate(s["reconciliation"]),
            datetime.fromisoformat(s["as_of"]),
            deps.tracer.current_context(),
        )
        return {"health": health.model_dump(mode="json")}

    async def profile(s: RunState) -> dict[str, Any]:
        p = build_profile(
            crm_of(s),
            ext_of(s).facts,
            ReconciliationResult.model_validate(s["reconciliation"]),
            s["run_id"],
        )
        return {"profile": p.model_dump(mode="json")}

    async def next_action(s: RunState) -> dict[str, Any]:
        act = await asyncio.to_thread(
            deps.action.next_action,
            AccountProfile.model_validate(s["profile"]),
            DealHealth.model_validate(s["health"]),
        )
        return {"next_action": act.model_dump(mode="json")}

    async def persist(s: RunState) -> dict[str, Any]:
        prof = AccountProfile.model_validate(s["profile"])
        stored = await deps.store.add_proposals(
            s["run_id"], s["account_key"], prof.proposed_updates
        )
        status = RunStatus.AWAITING_APPROVAL if stored else RunStatus.COMPLETED
        await deps.store.update_run(
            s["run_id"],
            status,
            profile=prof,
            health=DealHealth.model_validate(s["health"]),
            next_action=NextAction.model_validate(s["next_action"]),
        )
        await deps.store.audit(
            s["run_id"],
            "agent:supervisor",
            "analysis.completed",
            {"proposals": [p.id for p in stored], "health": s["health"]["score"]},
        )
        return {"proposal_ids": [p.id for p in stored]}

    async def await_approval(s: RunState) -> dict[str, Any]:
        # Pauses the run here. The checkpoint is in Postgres; `RunService.decide` resumes it
        # with the reviewer's decisions, possibly from another process, hours later.
        decisions = interrupt({"run_id": s["run_id"], "proposal_ids": s["proposal_ids"]})
        return {"decisions": decisions}

    async def apply_updates(s: RunState) -> dict[str, Any]:
        decisions = [Decision.model_validate(d) for d in s["decisions"]]
        by_id = {p.id: p for p in await deps.store.get_proposals(s["run_id"])}
        approved = []
        for d in decisions:
            sp = by_id[d.proposal_id]
            if sp.status != ProposalStatus.PENDING:
                continue  # already decided (replayed resume): never act twice
            status = ProposalStatus.APPROVED if d.decision == "approve" else ProposalStatus.REJECTED
            await deps.store.set_proposal(
                sp.id, status, reviewer=d.reviewer, applied_value=d.new_value, note=d.comment
            )
            await deps.store.audit(
                s["run_id"],
                f"user:{d.reviewer}",
                f"proposal.{d.decision}",
                {"proposal_id": sp.id, "new_value": d.new_value, "comment": d.comment},
            )
            if status == ProposalStatus.APPROVED:
                approved.append(
                    sp.model_copy(update={"status": status, "applied_value": d.new_value})
                )
        results = await deps.writer.apply(s["run_id"], approved)
        await deps.store.update_run(s["run_id"], RunStatus.COMPLETED)
        return {"write_results": [r.model_dump(mode="json") for r in results]}

    def after_persist(s: RunState) -> str:
        return "await_approval" if s.get("proposal_ids") else END

    nodes: dict[str, Node] = {
        "fetch_crm": fetch_crm,
        "extract_emails": extract_emails,
        "reconcile": reconcile,
        "assess_health": assess_health,
        "build_profile": profile,
        "next_action": next_action,
        "persist": persist,
        "await_approval": await_approval,
        "apply_updates": apply_updates,
    }
    g = StateGraph(RunState)
    for name, fn in nodes.items():
        action: Any = fn if name == "await_approval" else _traced(deps, name, fn)
        g.add_node(name, action)
    g.add_edge(START, "fetch_crm")
    g.add_edge("fetch_crm", "extract_emails")
    g.add_edge("extract_emails", "reconcile")
    g.add_edge("reconcile", "assess_health")
    g.add_edge("reconcile", "build_profile")
    g.add_edge(["assess_health", "build_profile"], "next_action")
    g.add_edge("next_action", "persist")
    g.add_conditional_edges("persist", after_persist, ["await_approval", END])
    g.add_edge("await_approval", "apply_updates")
    g.add_edge("apply_updates", END)
    return g.compile(checkpointer=checkpointer)
