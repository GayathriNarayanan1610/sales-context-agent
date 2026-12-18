"""The real A2A wire format, with both agent services mounted in-process (no network)."""

from __future__ import annotations

from typing import Any

import httpx
import pytest
from pydantic import SecretStr

from sca.agents.supervisor.graph import build_graph
from sca.config import Settings
from sca.runs.service import RunService, build_deps
from sca.services.agents import (
    RemoteEmailPort,
    RemoteRiskPort,
    build_email_app,
    build_risk_app,
)
from sca.shared.a2a import A2AAgentClient, A2ACallError
from sca.shared.schemas import RunStatus
from sca.shared.tracing import Tracer
from sca.storage.store import MemoryStore
from tests.fakes import OracleLLM
from tests.support import ANCHOR

TOKEN = "test-token"  # noqa: S105


def _client(app: Any, url: str, token: str | None = TOKEN) -> A2AAgentClient:
    return A2AAgentClient(url, token=token, timeout_s=30, transport=httpx.ASGITransport(app=app))


@pytest.fixture
def apps(settings: Settings) -> tuple[Any, Any]:
    s = settings.model_copy(update={"a2a_token": SecretStr(TOKEN)})
    llm, tracer = OracleLLM(), Tracer(s)
    return (
        build_email_app(s, llm, tracer, "http://email-agent"),
        build_risk_app(s, llm, tracer, "http://risk-agent"),
    )


async def test_agent_card_is_public_and_describes_the_skill(apps: tuple[Any, Any]) -> None:
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=apps[0]), base_url="http://email-agent"
    ) as c:
        card = (await c.get("/.well-known/agent-card.json")).json()
    assert card["name"] == "Email Extraction Agent"
    assert card["skills"][0]["id"] == "extract_account_facts"
    assert card["supportedInterfaces"][0]["url"] == "http://email-agent/a2a"


async def test_rpc_requires_the_bearer_token(apps: tuple[Any, Any]) -> None:
    client = _client(apps[0], "http://email-agent", token="wrong")  # noqa: S106
    with pytest.raises(Exception):  # noqa: B017  (SDK raises its own transport error)
        await RemoteEmailPort(client).extract("ACC-001", None, {})


async def test_remote_errors_surface_as_a2a_call_error(apps: tuple[Any, Any]) -> None:
    client = _client(apps[0], "http://email-agent")
    with pytest.raises(A2ACallError, match="KeyError"):
        await client.call({"wrong_field": 1}, {})


async def test_full_run_over_a2a_matches_in_process(
    settings: Settings, apps: tuple[Any, Any]
) -> None:
    store, tracer = MemoryStore(), Tracer(settings)
    deps = build_deps(settings, store, tracer, llm=OracleLLM())
    deps = deps.__class__(
        **{
            **deps.__dict__,
            "email": RemoteEmailPort(_client(apps[0], "http://email-agent")),
            "risk": RemoteRiskPort(_client(apps[1], "http://risk-agent")),
        }
    )
    from langgraph.checkpoint.memory import InMemorySaver

    remote = RunService(deps, build_graph(deps, InMemorySaver()))
    run = await remote.start("ACC-012", as_of=ANCHOR)
    assert run.status == RunStatus.AWAITING_APPROVAL
    assert [p.proposal.rule_id for p in await remote.proposals(run.run_id)] == [
        "R-AMOUNT",
        "R-DM-NEW",
    ]

    local_deps = build_deps(settings, MemoryStore(), tracer, llm=OracleLLM())
    local = RunService(local_deps, build_graph(local_deps, InMemorySaver()))
    run_local = await local.start("ACC-012", as_of=ANCHOR)
    assert run.health == run_local.health
    assert run.profile is not None and run_local.profile is not None
    assert run.profile.discrepancies == run_local.profile.discrepancies
