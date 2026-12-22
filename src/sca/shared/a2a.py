"""A2A plumbing shared by the remote agents and the supervisor (a2a-sdk 1.x, JSON-RPC binding).

Each remote agent is a FastAPI app that serves:
  - GET  /.well-known/agent-card.json   its Agent Card (public)
  - POST /a2a                           JSON-RPC `SendMessage` (bearer token required)
  - GET  /healthz                       liveness for Cloud Run

A request is one A2A message with a single data part (the JSON payload) and message
metadata carrying the Langfuse trace context; the reply is one data message. Agents here are
request/response, so they answer with a Message rather than a long-running Task.
"""

from __future__ import annotations

import asyncio
import hmac
from collections.abc import Awaitable, Callable
from typing import Any

import httpx
from a2a.client.client import ClientConfig
from a2a.client.client_factory import create_client
from a2a.helpers.proto_helpers import get_data_parts, new_data_message, new_data_part, new_message
from a2a.server.agent_execution import AgentExecutor, RequestContext
from a2a.server.events import EventQueue
from a2a.server.request_handlers import DefaultRequestHandler
from a2a.server.routes.agent_card_routes import create_agent_card_routes
from a2a.server.routes.fastapi_routes import add_a2a_routes_to_fastapi
from a2a.server.routes.jsonrpc_routes import create_jsonrpc_routes
from a2a.server.tasks import InMemoryTaskStore
from a2a.types import (
    AgentCapabilities,
    AgentCard,
    AgentInterface,
    AgentSkill,
    Role,
    SendMessageRequest,
)
from a2a.utils.constants import TransportProtocol
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse
from google.protobuf.json_format import MessageToDict
from google.protobuf.struct_pb2 import Struct

Handler = Callable[[dict[str, Any], dict[str, str]], Awaitable[dict[str, Any]]]
RPC_PATH = "/a2a"


class A2ACallError(RuntimeError):
    """The remote agent answered with an error, or did not answer with data."""


class _Executor(AgentExecutor):
    def __init__(self, handler: Handler) -> None:
        self._handler = handler

    async def execute(self, context: RequestContext, event_queue: EventQueue) -> None:
        msg = context.message
        assert msg is not None
        parts = get_data_parts(msg.parts)
        trace = MessageToDict(msg.metadata).get("trace", {}) if msg.HasField("metadata") else {}
        try:
            if not parts or not isinstance(parts[0], dict):
                raise ValueError("expected one JSON data part")
            result = await self._handler(parts[0], trace)
            reply = {"ok": True, "result": result}
        except Exception as exc:  # report the failure to the caller instead of a bare 500
            reply = {"ok": False, "error": f"{type(exc).__name__}: {str(exc)[:500]}"}
        await event_queue.enqueue_event(new_data_message(reply, context_id=context.context_id))

    async def cancel(self, context: RequestContext, event_queue: EventQueue) -> None:
        return None


def build_agent_app(
    *,
    name: str,
    description: str,
    skill_id: str,
    skill_description: str,
    public_url: str,
    handler: Handler,
    token: str | None,
    caller_check: Callable[[str | None], bool] | None = None,
    version: str = "0.2.0",
) -> FastAPI:
    """`caller_check` (Cloud Run ID tokens) takes precedence over the shared `token`."""
    card = AgentCard(
        name=name,
        description=description,
        version=version,
        supported_interfaces=[
            AgentInterface(
                url=public_url.rstrip("/") + RPC_PATH,
                protocol_binding=TransportProtocol.JSONRPC,
                protocol_version="1.0",
            )
        ],
        capabilities=AgentCapabilities(streaming=False),
        default_input_modes=["application/json"],
        default_output_modes=["application/json"],
        skills=[
            AgentSkill(id=skill_id, name=name, description=skill_description, tags=["sales", "crm"])
        ],
    )
    handler_ = DefaultRequestHandler(
        agent_executor=_Executor(handler), task_store=InMemoryTaskStore(), agent_card=card
    )
    app = FastAPI(title=name, version=version)

    @app.middleware("http")
    async def require_token(request: Request, call_next: Any) -> Any:
        if request.url.path == RPC_PATH:
            sent = request.headers.get("authorization", "")
            if caller_check is not None:
                if not caller_check(sent):
                    return JSONResponse({"error": "unauthorized"}, status_code=401)
            elif token and not hmac.compare_digest(sent, f"Bearer {token}"):
                return JSONResponse({"error": "unauthorized"}, status_code=401)
        return await call_next(request)

    @app.get("/healthz")
    async def healthz() -> dict[str, str]:
        return {"status": "ok", "agent": name}

    add_a2a_routes_to_fastapi(
        app,
        agent_card_routes=create_agent_card_routes(card),
        jsonrpc_routes=create_jsonrpc_routes(handler_, rpc_url=RPC_PATH),
    )
    return app


class A2AAgentClient:
    """Calls one remote agent. The Agent Card is fetched once and cached by the SDK client."""

    def __init__(
        self,
        base_url: str,
        *,
        token: str | None,
        timeout_s: float,
        transport: httpx.AsyncBaseTransport | None = None,  # tests mount the app in-process
        auth: httpx.Auth | None = None,  # Cloud Run: IdTokenAuth (wins over `token`)
    ) -> None:
        self._base_url = base_url.rstrip("/")
        headers = {"Authorization": f"Bearer {token}"} if token and auth is None else {}
        self._http = httpx.AsyncClient(
            base_url=self._base_url,
            headers=headers,
            timeout=timeout_s,
            transport=transport,
            auth=auth,
        )
        self._client: Any = None
        self._lock = asyncio.Lock()

    async def _sdk_client(self) -> Any:
        async with self._lock:
            if self._client is None:
                self._client = await create_client(
                    self._base_url,
                    client_config=ClientConfig(streaming=False, httpx_client=self._http),
                )
        return self._client

    async def call(self, payload: dict[str, Any], trace: dict[str, str]) -> dict[str, Any]:
        client = await self._sdk_client()
        msg = new_message([new_data_part(payload)], role=Role.ROLE_USER)
        if trace:
            md = Struct()
            md.update({"trace": trace})
            msg.metadata.CopyFrom(md)
        async for event in client.send_message(SendMessageRequest(message=msg)):
            if event.HasField("message"):
                data = get_data_parts(event.message.parts)
                if not data or not isinstance(data[0], dict):
                    raise A2ACallError(f"{self._base_url}: reply had no data part")
                reply: dict[str, Any] = data[0]
                if not reply.get("ok"):
                    raise A2ACallError(f"{self._base_url}: {reply.get('error')}")
                result: dict[str, Any] = reply["result"]
                return result
        raise A2ACallError(f"{self._base_url}: no reply message")

    async def aclose(self) -> None:
        await self._http.aclose()
