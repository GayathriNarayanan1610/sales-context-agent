"""One run = one trace, across the supervisor and both A2A agents."""

from __future__ import annotations

from typing import Any

import httpx
from langfuse import Langfuse
from langgraph.checkpoint.memory import InMemorySaver
from opentelemetry.sdk.trace.export.in_memory_span_exporter import InMemorySpanExporter

from sca.agents.supervisor.graph import build_graph
from sca.config import Settings
from sca.runs.service import RunService, build_deps
from sca.services.agents import RemoteEmailPort, RemoteRiskPort, build_email_app, build_risk_app
from sca.shared.a2a import A2AAgentClient
from sca.shared.tracing import Tracer
from sca.storage.store import MemoryStore
from tests.fakes import OracleLLM
from tests.support import ANCHOR


async def test_run_is_one_trace_spanning_remote_agents(settings: Settings) -> None:
    mem = InMemorySpanExporter()
    lf = Langfuse(
        public_key="pk-test",
        secret_key="sk-test",  # noqa: S106
        base_url="http://localhost:9",
        span_exporter=mem,
    )
    tracer = Tracer(settings, client=lf)
    llm = OracleLLM()

    def client(app: Any, url: str) -> A2AAgentClient:
        return A2AAgentClient(url, token=None, timeout_s=30, transport=httpx.ASGITransport(app=app))

    email = build_email_app(settings, llm, tracer, "http://email")
    risk = build_risk_app(settings, llm, tracer, "http://risk")
    deps = build_deps(settings, MemoryStore(), tracer, llm=llm)
    deps = deps.__class__(
        **{
            **deps.__dict__,
            "email": RemoteEmailPort(client(email, "http://email")),
            "risk": RemoteRiskPort(client(risk, "http://risk")),
        }
    )
    svc = RunService(deps, build_graph(deps, InMemorySaver()))
    run = await svc.start("ACC-002", as_of=ANCHOR)
    lf.flush()

    spans = mem.get_finished_spans()
    names = {s.name for s in spans}
    assert {
        "analyse_account",
        "fetch_crm",
        "extract_emails",
        "email_extraction",
        "risk_health",
        "persist",
    } <= names
    assert len({s.context.trace_id for s in spans}) == 1
    assert run.trace_id == format(spans[0].context.trace_id, "032x")
