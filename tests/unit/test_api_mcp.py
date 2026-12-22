"""REST API and MCP server over an in-memory RunService."""

from __future__ import annotations

import json
from typing import Any

import httpx
import pytest

from sca.api.app import create_app
from sca.config import Settings
from sca.mcp_server.server import build_mcp
from sca.shared.tracing import Tracer
from tests.support import ANCHOR

KEY = {"X-API-Key": "k1"}


@pytest.fixture
async def api(settings: Settings, oracle_service: Any) -> Any:
    s = settings.model_copy(update={"api_keys": "k1,k2"})
    app = create_app(s, Tracer(s), service=oracle_service)
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://api") as c,
    ):
        yield c


async def test_api_key_is_required(api: Any) -> None:
    assert (await api.get("/v1/runs")).status_code == 401
    assert (await api.get("/v1/runs", headers={"X-API-Key": "nope"})).status_code == 401
    assert (await api.get("/healthz")).status_code == 200
    assert (await api.get("/health")).status_code == 200


async def test_run_approve_audit_flow(api: Any) -> None:
    r = await api.post(
        "/v1/runs?wait=true",
        headers=KEY,
        json={"account_key": "ACC-002", "as_of": ANCHOR.isoformat()},
    )
    assert r.status_code == 202, r.text
    run = r.json()
    assert run["status"] == "awaiting_approval"
    rid = run["run_id"]
    pending = (await api.get("/v1/runs?status=awaiting_approval", headers=KEY)).json()
    assert [x["run_id"] for x in pending] == [rid]
    (p,) = (await api.get(f"/v1/runs/{rid}/proposals", headers=KEY)).json()

    bad = await api.post(
        f"/v1/runs/{rid}/decisions",
        headers=KEY,
        json={"decisions": [{"proposal_id": "x", "decision": "approve", "reviewer": "g"}]},
    )
    assert bad.status_code == 409

    ok = await api.post(
        f"/v1/runs/{rid}/decisions",
        headers=KEY,
        json={
            "decisions": [{"proposal_id": p["id"], "decision": "approve", "reviewer": "gayathri"}]
        },
    )
    assert ok.status_code == 200
    assert ok.json()["proposals"][0]["status"] == "applied"
    audit = (await api.get(f"/v1/runs/{rid}/audit", headers=KEY)).json()
    assert {"user:gayathri", "agent:crm-writer"} <= {e["actor"] for e in audit}


async def test_invalid_account_key_is_rejected(api: Any) -> None:
    r = await api.post("/v1/runs", headers=KEY, json={"account_key": "ACC-1; DROP TABLE"})
    assert r.status_code == 422


async def test_mcp_tools_are_read_and_analyse_only(api: Any) -> None:
    api.headers.update(KEY)
    mcp = build_mcp(api)
    names = {t.name for t in await mcp.list_tools()}
    assert names == {
        "analyse_account",
        "get_account_profile",
        "identify_deal_risks",
        "list_pending_approvals",
    }
    assert not any("approve" in n or "decide" in n for n in names)

    res = await mcp.call_tool("analyse_account", {"account_key": "ACC-014"})
    summary = json.loads(res.content[0].text)
    assert summary["proposed_updates"] == 1 and summary["health"]["score"] > 0
    risks = await mcp.call_tool("identify_deal_risks", {"run_id": summary["run_id"]})
    body = json.loads(risks.content[0].text)
    assert any("freeze" in r["value"].lower() for r in body["risks"])
