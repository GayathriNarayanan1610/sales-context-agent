"""Google sign-in for reviewers, API keys for services."""

from __future__ import annotations

from typing import Any

import httpx
import pytest

from sca.api.app import create_app
from sca.config import Settings
from sca.shared.tracing import Tracer
from tests.support import ANCHOR

TOKENS = {
    "good": {"email": "Gayathri@example.com", "email_verified": True, "name": "Gayathri"},
    "stranger": {"email": "someone@else.com", "email_verified": True},
    "unverified": {"email": "gayathri@example.com", "email_verified": False},
}


def fake_verifier(token: str, audience: str) -> dict[str, Any]:
    assert audience == "client-123.apps.googleusercontent.com"
    if token not in TOKENS:
        raise ValueError("Token expired")
    return TOKENS[token]


@pytest.fixture
async def api(settings: Settings, oracle_service: Any) -> Any:
    s = settings.model_copy(
        update={
            "api_keys": "svc-key",
            "google_client_id": "client-123.apps.googleusercontent.com",
            "reviewer_emails": "gayathri@example.com",
        }
    )
    app = create_app(s, Tracer(s), service=oracle_service, verifier=fake_verifier)
    async with (
        app.router.lifespan_context(app),
        httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://api") as c,
    ):
        yield c


def bearer(t: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {t}"}


@pytest.mark.parametrize(
    ("token", "status"), [("good", 200), ("stranger", 403), ("unverified", 401), ("expired", 401)]
)
async def test_google_tokens(api: Any, token: str, status: int) -> None:
    r = await api.get("/v1/me", headers=bearer(token))
    assert r.status_code == status
    if status == 200:
        assert r.json() == {"kind": "reviewer", "email": "gayathri@example.com", "name": "Gayathri"}


async def test_reviewer_cannot_approve_under_someone_elses_name(api: Any) -> None:
    run = (
        await api.post(
            "/v1/runs?wait=true",
            headers={"X-API-Key": "svc-key"},
            json={"account_key": "ACC-002", "as_of": ANCHOR.isoformat()},
        )
    ).json()
    (p,) = (await api.get(f"/v1/runs/{run['run_id']}/proposals", headers=bearer("good"))).json()
    r = await api.post(
        f"/v1/runs/{run['run_id']}/decisions",
        headers=bearer("good"),
        json={
            "decisions": [{"proposal_id": p["id"], "decision": "approve", "reviewer": "the-ceo"}]
        },
    )
    assert r.status_code == 200
    assert r.json()["proposals"][0]["reviewer"] == "gayathri@example.com"


async def test_cors_allows_the_ui_origin_only(api: Any) -> None:
    pre = {
        "Origin": "http://localhost:5173",
        "Access-Control-Request-Method": "GET",
        "Access-Control-Request-Headers": "authorization",
    }
    ok = await api.options("/v1/runs", headers=pre)
    assert ok.headers.get("access-control-allow-origin") == "http://localhost:5173"
    bad = await api.options("/v1/runs", headers=pre | {"Origin": "https://evil.example"})
    assert "access-control-allow-origin" not in bad.headers
