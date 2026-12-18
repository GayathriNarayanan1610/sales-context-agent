"""Run lifecycle: start an analysis, list what needs approval, apply a human decision.

The API, the CLI and the MCP server all go through this one class, so there is exactly one
implementation of the approval rules.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from langgraph.types import Command

from sca.agents.crm.adapters import build_crm_adapter
from sca.agents.crm.writer import CRMWriter
from sca.agents.profile_action.action import ProfileActionAgent
from sca.agents.reconciliation.rules import Reconciler
from sca.agents.supervisor.graph import Deps, build_graph
from sca.config import Settings
from sca.services.agents import (
    LocalEmailPort,
    LocalRiskPort,
    RemoteEmailPort,
    RemoteRiskPort,
    make_email_service,
    make_risk_agent,
)
from sca.shared.a2a import A2AAgentClient
from sca.shared.llm import LLMClient, build_llm_client
from sca.shared.schemas import (
    AuditEvent,
    Decision,
    ProposalStatus,
    RunRecord,
    RunStatus,
    StoredProposal,
)
from sca.shared.tracing import Tracer
from sca.storage.store import MemoryStore, PostgresStore, Store


class DecisionError(ValueError):
    """The decisions do not match the run's pending proposals."""


@dataclass
class RunService:
    deps: Deps
    graph: Any

    def _config(self, run_id: str) -> dict[str, Any]:
        return {"configurable": {"thread_id": run_id}}

    async def start(
        self, account_key: str, *, run_id: str | None = None, as_of: datetime | None = None
    ) -> RunRecord:
        run_id = run_id or uuid.uuid4().hex[:12]
        store, tracer = self.deps.store, self.deps.tracer
        await store.create_run(run_id, account_key)
        await store.audit(run_id, "agent:supervisor", "run.started", {"account_key": account_key})
        with tracer.span(
            "analyse_account", as_type="agent", input={"account_key": account_key, "run_id": run_id}
        ):
            ctx = tracer.current_context()
            await store.update_run(
                run_id,
                RunStatus.RUNNING,
                trace_id=ctx.get("trace_id"),
                trace_url=tracer.trace_url(),
            )
            try:
                await self.graph.ainvoke(
                    {
                        "run_id": run_id,
                        "account_key": account_key,
                        "as_of": (as_of or datetime.now(UTC)).isoformat(),
                    },
                    self._config(run_id),
                )
            except Exception as exc:
                await store.update_run(
                    run_id, RunStatus.FAILED, error=f"{type(exc).__name__}: {str(exc)[:500]}"
                )
                await store.audit(run_id, "agent:supervisor", "run.failed", {"error": str(exc)})
                raise
        tracer.flush()
        run = await store.get_run(run_id)
        assert run is not None
        return run

    async def decide(self, run_id: str, decisions: list[Decision]) -> RunRecord:
        """Validate decisions against the pending proposals, then resume the paused graph."""
        store, tracer = self.deps.store, self.deps.tracer
        run = await store.get_run(run_id)
        if run is None:
            raise DecisionError(f"unknown run {run_id}")
        if run.status != RunStatus.AWAITING_APPROVAL:
            raise DecisionError(f"run {run_id} is {run.status}, not awaiting approval")
        pending = {
            p.id for p in await store.get_proposals(run_id) if p.status == ProposalStatus.PENDING
        }
        given = [d.proposal_id for d in decisions]
        if len(set(given)) != len(given):
            raise DecisionError("each proposal may be decided once")
        if set(given) != pending:
            raise DecisionError(f"decide every pending proposal exactly once: {sorted(pending)}")

        trace_ctx = {"trace_id": run.trace_id} if run.trace_id else None
        with tracer.span(
            "approval",
            as_type="agent",
            trace_context=trace_ctx,
            input=[d.model_dump(mode="json") for d in decisions],
        ):
            await self.graph.ainvoke(
                Command(resume=[d.model_dump(mode="json") for d in decisions]), self._config(run_id)
            )
        tracer.flush()
        updated = await store.get_run(run_id)
        assert updated is not None
        return updated

    async def state(self, run_id: str) -> dict[str, Any]:
        """The graph's checkpointed state (facts, extraction stats, write results...)."""
        snap = await self.graph.aget_state(self._config(run_id))
        values: dict[str, Any] = dict(snap.values)
        return values

    async def get(self, run_id: str) -> RunRecord | None:
        return await self.deps.store.get_run(run_id)

    async def list_runs(self, status: RunStatus | None = None) -> list[RunRecord]:
        return await self.deps.store.list_runs(status)

    async def proposals(self, run_id: str) -> list[StoredProposal]:
        return await self.deps.store.get_proposals(run_id)

    async def audit(self, run_id: str) -> list[AuditEvent]:
        return await self.deps.store.list_audit(run_id)


def build_deps(
    settings: Settings, store: Store, tracer: Tracer, llm: LLMClient | None = None
) -> Deps:
    llm = llm or build_llm_client(settings, tracer)
    crm = build_crm_adapter(settings)
    token = settings.a2a_token.get_secret_value() if settings.a2a_token else None
    email = (
        RemoteEmailPort(
            A2AAgentClient(settings.email_agent_url, token=token, timeout_s=settings.a2a_timeout_s)
        )
        if settings.email_agent_url
        else LocalEmailPort(make_email_service(settings, llm), tracer)
    )
    risk = (
        RemoteRiskPort(
            A2AAgentClient(settings.risk_agent_url, token=token, timeout_s=settings.a2a_timeout_s)
        )
        if settings.risk_agent_url
        else LocalRiskPort(make_risk_agent(settings, llm), tracer)
    )
    return Deps(
        crm=crm,
        email=email,
        risk=risk,
        reconciler=Reconciler(settings),
        action=ProfileActionAgent(llm),
        writer=CRMWriter(crm, store),
        store=store,
        tracer=tracer,
    )


@asynccontextmanager
async def open_service(
    settings: Settings, tracer: Tracer, *, in_memory: bool = False, llm: LLMClient | None = None
) -> AsyncIterator[RunService]:
    """Postgres store + Postgres checkpointer (or in-memory for tests and quick demos)."""
    if in_memory:
        from langgraph.checkpoint.memory import InMemorySaver

        store: Store = MemoryStore()
        deps = build_deps(settings, store, tracer, llm)
        yield RunService(deps, build_graph(deps, InMemorySaver()))
        return

    from langgraph.checkpoint.postgres.aio import AsyncPostgresSaver

    pg = await PostgresStore.open(settings.database_url)
    try:
        async with AsyncPostgresSaver.from_conn_string(settings.database_url) as saver:
            await saver.setup()
            deps = build_deps(settings, pg, tracer, llm)
            yield RunService(deps, build_graph(deps, saver))
    finally:
        await pg.close()
