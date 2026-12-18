"""The two remote agents as A2A services, and the ports the supervisor uses to reach them.

Each port has a local implementation (in-process, used by tests and `--local` runs) and a
remote one (A2A over HTTP). The supervisor depends only on the port, so the same graph runs
in both modes and the A2A wire format is covered by the same tests.

Run a service:  uvicorn --factory sca.services.agents:email_app --port 8101
                uvicorn --factory sca.services.agents:risk_app  --port 8102
"""

from __future__ import annotations

import asyncio
from datetime import datetime
from typing import Any, Protocol

from fastapi import FastAPI

from sca.agents.email_extraction.agent import EmailExtractionAgent, EmailExtractionService
from sca.agents.email_extraction.gmail import GmailEmailSource
from sca.agents.email_extraction.store import EmailSource, SyntheticEmailStore
from sca.agents.risk_health.agent import RiskHealthAgent
from sca.config import Settings, get_settings
from sca.memory.threads import LiteLLMEmbedder, PgVectorStore, ThreadMemory
from sca.shared.a2a import A2AAgentClient, build_agent_app
from sca.shared.gcp_auth import CallerCheck, IdTokenAuth, split_emails
from sca.shared.guard import build_guard
from sca.shared.llm import LLMClient, build_llm_client
from sca.shared.schemas import (
    CRMSnapshot,
    DealHealth,
    EmailExtractionResult,
    ExtractedFacts,
    ReconciliationResult,
    ThreadStats,
)
from sca.shared.tracing import Tracer, get_tracer

# ------------------------------------------------------------------------------ ports


class EmailPort(Protocol):
    async def extract(
        self, account_key: str, domain: str | None, trace: dict[str, str]
    ) -> EmailExtractionResult: ...


class RiskPort(Protocol):
    async def assess(
        self,
        crm: CRMSnapshot,
        facts: ExtractedFacts,
        stats: ThreadStats,
        rec: ReconciliationResult,
        as_of: datetime,
        trace: dict[str, str],
    ) -> DealHealth: ...


class LocalEmailPort:
    def __init__(self, service: EmailExtractionService, tracer: Tracer) -> None:
        self._svc = service
        self._tracer = tracer

    async def extract(
        self, account_key: str, domain: str | None, trace: dict[str, str]
    ) -> EmailExtractionResult:
        with self._tracer.span(
            "email_extraction", as_type="agent", input={"account_key": account_key}
        ):
            return await asyncio.to_thread(self._svc.extract, account_key, domain)


class LocalRiskPort:
    def __init__(self, agent: RiskHealthAgent, tracer: Tracer) -> None:
        self._agent = agent
        self._tracer = tracer

    async def assess(
        self,
        crm: CRMSnapshot,
        facts: ExtractedFacts,
        stats: ThreadStats,
        rec: ReconciliationResult,
        as_of: datetime,
        trace: dict[str, str],
    ) -> DealHealth:
        with self._tracer.span("risk_health", as_type="agent"):
            return await asyncio.to_thread(self._agent.assess, crm, facts, stats, rec, as_of)


class RemoteEmailPort:
    def __init__(self, client: A2AAgentClient) -> None:
        self._client = client

    async def extract(
        self, account_key: str, domain: str | None, trace: dict[str, str]
    ) -> EmailExtractionResult:
        data = await self._client.call({"account_key": account_key, "domain": domain}, trace)
        return EmailExtractionResult.model_validate(data)


class RemoteRiskPort:
    def __init__(self, client: A2AAgentClient) -> None:
        self._client = client

    async def assess(
        self,
        crm: CRMSnapshot,
        facts: ExtractedFacts,
        stats: ThreadStats,
        rec: ReconciliationResult,
        as_of: datetime,
        trace: dict[str, str],
    ) -> DealHealth:
        payload = {
            "crm": crm.model_dump(mode="json"),
            "facts": facts.model_dump(mode="json"),
            "stats": stats.model_dump(mode="json"),
            "reconciliation": rec.model_dump(mode="json"),
            "as_of": as_of.isoformat(),
        }
        return DealHealth.model_validate(await self._client.call(payload, trace))


# ---------------------------------------------------------------------- construction


def make_email_service(settings: Settings, llm: LLMClient) -> EmailExtractionService:
    source: EmailSource
    if settings.email_source == "gmail":
        source = GmailEmailSource(
            settings.gmail_token_file,
            lookback_days=settings.gmail_lookback_days,
            max_threads=settings.gmail_max_threads,
        )
    else:
        source = SyntheticEmailStore(settings.golden_dir)
    memory = None
    if settings.memory_enabled:
        key = settings.embedding_api_key.get_secret_value() if settings.embedding_api_key else None
        memory = ThreadMemory(
            LiteLLMEmbedder(settings.embedding_model, settings.embedding_dim, key),
            PgVectorStore(settings.database_url, settings.embedding_dim),
        )
    guard = build_guard(settings.injection_classifier, settings.injection_threshold)
    return EmailExtractionService(
        source,
        EmailExtractionAgent(llm, settings.seller_domain, guard),
        settings.seller_domain,
        memory=memory,
        max_messages=settings.prompt_max_messages,
        top_k=settings.memory_top_k,
    )


def make_risk_agent(settings: Settings, llm: LLMClient) -> RiskHealthAgent:
    return RiskHealthAgent(
        llm,
        stalled_after_days=settings.stalled_after_days,
        min_confidence=settings.min_confidence_to_propose,
    )


def _token(settings: Settings) -> str | None:
    return settings.a2a_token.get_secret_value() if settings.a2a_token else None


def _caller_check(settings: Settings, public_url: str) -> CallerCheck | None:
    if settings.a2a_auth != "google":
        return None
    return CallerCheck(public_url, split_emails(settings.a2a_allowed_callers))


def agent_client(settings: Settings, url: str) -> A2AAgentClient:
    """The supervisor's client for one agent, authenticated the way SCA_A2A_AUTH says."""
    if settings.a2a_auth == "google":
        return A2AAgentClient(
            url, token=None, timeout_s=settings.a2a_timeout_s, auth=IdTokenAuth(url)
        )
    return A2AAgentClient(url, token=_token(settings), timeout_s=settings.a2a_timeout_s)


def build_email_app(settings: Settings, llm: LLMClient, tracer: Tracer, public_url: str) -> FastAPI:
    service = make_email_service(settings, llm)

    async def handle(payload: dict[str, Any], trace: dict[str, str]) -> dict[str, Any]:
        with tracer.span(
            "email_extraction", as_type="agent", input=payload, trace_context=trace or None
        ):
            result = await asyncio.to_thread(
                service.extract, str(payload["account_key"]), payload.get("domain")
            )
        return result.model_dump(mode="json")

    return build_agent_app(
        name="Email Extraction Agent",
        description="Extracts evidence-backed sales facts from an account's email threads.",
        skill_id="extract_account_facts",
        skill_description="Given an account_key, return grounded facts and thread stats.",
        public_url=public_url,
        handler=handle,
        token=_token(settings),
        caller_check=_caller_check(settings, public_url),
    )


def build_risk_app(settings: Settings, llm: LLMClient, tracer: Tracer, public_url: str) -> FastAPI:
    agent = make_risk_agent(settings, llm)

    async def handle(payload: dict[str, Any], trace: dict[str, str]) -> dict[str, Any]:
        with tracer.span("risk_health", as_type="agent", trace_context=trace or None):
            health = await asyncio.to_thread(
                agent.assess,
                CRMSnapshot.model_validate(payload["crm"]),
                ExtractedFacts.model_validate(payload["facts"]),
                ThreadStats.model_validate(payload["stats"]),
                ReconciliationResult.model_validate(payload["reconciliation"]),
                datetime.fromisoformat(payload["as_of"]),
            )
        return health.model_dump(mode="json")

    return build_agent_app(
        name="Risk & Health Agent",
        description="Scores deal health 0-100 from weighted, evidence-linked factors.",
        skill_id="assess_deal_health",
        skill_description="Given CRM snapshot, facts, thread stats and reconciliation, "
        "return a DealHealth with factors and a grounded summary.",
        public_url=public_url,
        handler=handle,
        token=_token(settings),
        caller_check=_caller_check(settings, public_url),
    )


def email_app() -> FastAPI:  # uvicorn --factory entry point
    s = get_settings()
    return build_email_app(
        s,
        build_llm_client(s, get_tracer()),
        get_tracer(),
        s.email_agent_url or "http://localhost:8101",
    )


def risk_app() -> FastAPI:
    s = get_settings()
    return build_risk_app(
        s,
        build_llm_client(s, get_tracer()),
        get_tracer(),
        s.risk_agent_url or "http://localhost:8102",
    )
