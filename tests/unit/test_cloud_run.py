"""Phase 4: Cloud Run service-to-service auth and the Pub/Sub push worker (no network)."""

from __future__ import annotations

import base64
import json
import time
from typing import Any

import httpx
import pytest
from fastapi.testclient import TestClient

from sca.config import Settings
from sca.events.bus import AccountEvent
from sca.events.push import PUSH_PATH, create_push_app, parse_push
from sca.services.agents import RemoteEmailPort, agent_client, build_email_app
from sca.shared.a2a import A2AAgentClient
from sca.shared.gcp_auth import CallerCheck, IdTokenAuth, jwt_claims
from sca.shared.tracing import Tracer
from tests.fakes import OracleLLM

SUPERVISOR = "sca-api@proj.iam.gserviceaccount.com"
PUSHER = "sca-pubsub-push@proj.iam.gserviceaccount.com"
WORKER_URL = "https://sca-worker-123.europe-west1.run.app"


def _b64(obj: dict[str, Any]) -> str:
    return base64.urlsafe_b64encode(json.dumps(obj).encode()).decode().rstrip("=")


def fake_jwt(**claims: Any) -> str:
    base = {"email_verified": True, "exp": time.time() + 3600}
    return f"{_b64({'alg': 'RS256'})}.{_b64({**base, **claims})}.sig"


# --------------------------------------------------------------------------- CallerCheck


def test_caller_check_accepts_expected_service_account() -> None:
    check = CallerCheck("https://agent/", [SUPERVISOR])
    assert check(f"Bearer {fake_jwt(aud='https://agent', email=SUPERVISOR)}")
    assert check(f"bearer {fake_jwt(aud=['x', 'https://agent/'], email=SUPERVISOR.upper())}")


@pytest.mark.parametrize(
    "header",
    [
        None,
        "",
        "Basic abc",
        "Bearer not-a-jwt",
        f"Bearer {fake_jwt(aud='https://other', email=SUPERVISOR)}",
        f"Bearer {fake_jwt(aud='https://agent', email='intruder@x.iam.gserviceaccount.com')}",
        f"Bearer {fake_jwt(aud='https://agent', email=SUPERVISOR, exp=time.time() - 1)}",
        f"Bearer {fake_jwt(aud='https://agent', email=SUPERVISOR, email_verified=False)}",
    ],
)
def test_caller_check_rejects(header: str | None) -> None:
    assert not CallerCheck("https://agent", [SUPERVISOR])(header)


def test_caller_check_with_empty_allowlist_rejects_everyone() -> None:
    assert not CallerCheck("https://agent", [])(f"Bearer {fake_jwt(aud='https://agent')}")


def test_jwt_claims_rejects_garbage() -> None:
    with pytest.raises(ValueError):
        jwt_claims("only-one-part")
    with pytest.raises(ValueError):
        jwt_claims("a.!!!.c")


# --------------------------------------------------------------------------- IdTokenAuth


async def test_id_token_auth_caches_until_near_expiry() -> None:
    calls: list[str] = []

    def fetch(aud: str) -> str:
        calls.append(aud)
        return fake_jwt(aud=aud, exp=time.time() + 3600)

    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.headers["authorization"])
        return httpx.Response(200)

    auth = IdTokenAuth("https://agent/", fetch)
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler), auth=auth) as c:
        await c.get("https://agent/x")
        await c.get("https://agent/y")
    assert calls == ["https://agent"]
    assert seen[0] == seen[1] and seen[0].startswith("Bearer ")

    auth._expires = time.time() + 60  # inside the refresh margin
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler), auth=auth) as c:
        await c.get("https://agent/z")
    assert len(calls) == 2


def test_agent_client_uses_id_tokens_in_google_mode(settings: Settings) -> None:
    s = settings.model_copy(update={"a2a_auth": "google"})
    client = agent_client(s, "https://agent")
    assert isinstance(client._http.auth, IdTokenAuth)
    assert "authorization" not in client._http.headers


# ------------------------------------------------------------------ A2A over ID tokens


async def test_a2a_agent_accepts_only_allowed_service_accounts(settings: Settings) -> None:
    url = "https://email-agent"
    s = settings.model_copy(update={"a2a_auth": "google", "a2a_allowed_callers": SUPERVISOR})
    app = build_email_app(s, OracleLLM(), Tracer(s), url)

    def client_as(email: str) -> A2AAgentClient:
        auth = IdTokenAuth(url, lambda aud: fake_jwt(aud=aud, email=email))
        transport = httpx.ASGITransport(app=app)
        return A2AAgentClient(url, token=None, timeout_s=30, transport=transport, auth=auth)

    result = await RemoteEmailPort(client_as(SUPERVISOR)).extract("ACC-001", None, {})
    assert result.facts is not None
    with pytest.raises(Exception):  # noqa: B017  (SDK raises its own transport error)
        await RemoteEmailPort(client_as("intruder@x.iam.gserviceaccount.com")).extract(
            "ACC-001", None, {}
        )


# ------------------------------------------------------------------------ push worker


def envelope(event: AccountEvent) -> dict[str, Any]:
    data = base64.b64encode(event.model_dump_json().encode()).decode()
    return {"message": {"data": data, "messageId": "m-1"}, "subscription": "projects/p/subs/s"}


def test_parse_push_roundtrip_and_garbage() -> None:
    ev = AccountEvent(kind="manual", account_key="ACC-001")
    r = parse_push(envelope(ev))
    assert r is not None and r.ack_id == "m-1" and r.event.account_key == "ACC-001"
    assert parse_push(None) is None
    assert parse_push({"message": {"data": "!!notbase64"}}) is None
    assert parse_push({"message": {"data": base64.b64encode(b'{"kind":"nope"}').decode()}}) is None


@pytest.fixture
def push_settings(settings: Settings) -> Settings:
    return settings.model_copy(
        update={"pubsub_push_audience": WORKER_URL, "pubsub_push_callers": PUSHER}
    )


def _push_client(s: Settings, svc: Any) -> TestClient:
    return TestClient(create_push_app(s, Tracer(s), service=svc))


def _auth(email: str = PUSHER) -> dict[str, str]:
    return {"Authorization": f"Bearer {fake_jwt(aud=WORKER_URL, email=email)}"}


def test_push_starts_a_run_then_debounces(push_settings: Settings, oracle_service: Any) -> None:
    ev = AccountEvent(kind="email.received", domain="haldenlogistics.com")
    with _push_client(push_settings, oracle_service) as c:
        first = c.post(PUSH_PATH, json=envelope(ev), headers=_auth())
        again = c.post(PUSH_PATH, json=envelope(ev), headers=_auth())
    assert first.status_code == 200
    assert first.json()["action"] == "started" and first.json()["account_key"] == "ACC-001"
    assert again.status_code == 200 and again.json()["action"].startswith("skipped:")


def test_push_rejects_unexpected_callers(push_settings: Settings, oracle_service: Any) -> None:
    ev = envelope(AccountEvent(kind="manual", account_key="ACC-001"))
    with _push_client(push_settings, oracle_service) as c:
        assert c.post(PUSH_PATH, json=ev).status_code == 401
        assert c.post(PUSH_PATH, json=ev, headers=_auth("x@y.com")).status_code == 401


def test_malformed_push_is_acked_away(push_settings: Settings, oracle_service: Any) -> None:
    with _push_client(push_settings, oracle_service) as c:
        r = c.post(PUSH_PATH, json={"message": {"data": "e30="}}, headers=_auth())
    assert r.status_code == 204


def test_failed_event_returns_5xx_for_redelivery(
    push_settings: Settings, oracle_service: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def boom(*_: Any, **__: Any) -> Any:
        raise RuntimeError("database down")

    monkeypatch.setattr(oracle_service.deps.store, "latest_run", boom)
    ev = envelope(AccountEvent(kind="manual", account_key="ACC-001"))
    with _push_client(push_settings, oracle_service) as c:
        assert c.post(PUSH_PATH, json=ev, headers=_auth()).status_code == 500
