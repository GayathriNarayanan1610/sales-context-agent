"""MCP server (mcp 2.x `MCPServer`, formerly FastMCP) over the REST API.

Tools are deliberately read-and-analyse only. Approving a CRM change is NOT exposed: an AI
client can request an analysis and read its results, but only a human in the review UI, API
or CLI can approve a write.

Run:  uv run python -m sca.mcp_server.server            (stdio, for Claude Desktop etc.)
      uv run python -m sca.mcp_server.server --http     (streamable HTTP on :8200/mcp)
"""

from __future__ import annotations

import os
import sys
from typing import Any

import httpx
from mcp.server.mcpserver import MCPServer

from sca.config import get_settings


def build_mcp(api: httpx.AsyncClient) -> MCPServer:
    mcp = MCPServer(
        name="sales-context-intelligence",
        instructions="Analyse a sales account (Salesforce + email) into an evidence-backed "
        "profile, deal health and proposed CRM corrections. CRM writes need human approval "
        "outside MCP.",
        version="0.2.0",
    )

    async def get(path: str) -> Any:
        r = await api.get(path)
        r.raise_for_status()
        return r.json()

    @mcp.tool()
    async def analyse_account(account_key: str) -> dict[str, Any]:
        """Run a full analysis for an account key (e.g. ACC-002) and return the run summary.

        Proposed CRM updates are returned for information; they are applied only after a
        human approves them."""
        r = await api.post("/v1/runs", params={"wait": "true"}, json={"account_key": account_key})
        r.raise_for_status()
        run = r.json()
        return {
            "run_id": run["run_id"],
            "status": run["status"],
            "health": {k: run["health"][k] for k in ("score", "band", "summary")}
            if run.get("health")
            else None,
            "next_action": run["next_action"]["action"] if run.get("next_action") else None,
            "proposed_updates": len((run.get("profile") or {}).get("proposed_updates", [])),
        }

    @mcp.tool()
    async def get_account_profile(run_id: str) -> dict[str, Any]:
        """Return the evidence-backed account profile of a run: facts with quotes and
        confidence, discrepancies with the CRM, and open questions."""
        run = await get(f"/v1/runs/{run_id}")
        profile: dict[str, Any] = run.get("profile") or {}
        return profile

    @mcp.tool()
    async def identify_deal_risks(run_id: str) -> dict[str, Any]:
        """Return deal health (score, band, weighted factors with evidence) and the risks
        mentioned in email for a run."""
        run = await get(f"/v1/runs/{run_id}")
        return {"health": run.get("health"), "risks": (run.get("profile") or {}).get("risks", [])}

    @mcp.tool()
    async def list_pending_approvals() -> list[dict[str, Any]]:
        """List runs whose proposed CRM updates are waiting for a human decision."""
        runs = await get("/v1/runs?status=awaiting_approval")
        return [
            {"run_id": r["run_id"], "account_key": r["account_key"], "updated_at": r["updated_at"]}
            for r in runs
        ]

    return mcp


def main() -> None:
    s = get_settings()
    key = s.api_key.get_secret_value() if s.api_key else ""
    api = httpx.AsyncClient(base_url=s.api_url, headers={"X-API-Key": key}, timeout=300)
    mcp = build_mcp(api)
    if "--http" in sys.argv:
        port = int(os.environ.get("PORT", "8200"))  # Cloud Run sets PORT
        mcp.run("streamable-http", host="0.0.0.0", port=port)  # noqa: S104 (container)
    else:
        mcp.run("stdio")


if __name__ == "__main__":
    main()
