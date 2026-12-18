"""Salesforce adapter against a fake HTTP transport: no org needed."""

import json

import httpx
import pytest
from pydantic import SecretStr

from sca.agents.crm.adapters import (
    AccountNotFoundError,
    SalesforceAuthError,
    SalesforceCRMAdapter,
    _soql_literal,
)
from sca.config import Settings


def make_settings() -> Settings:
    return Settings(
        _env_file=None,  # type: ignore[call-arg]
        sf_domain="test.my.salesforce.com",
        sf_client_id=SecretStr("id"),
        sf_client_secret=SecretStr("secret"),
    )


class FakeOrg:
    def __init__(self, expire_first_query: bool = False) -> None:
        self.token_calls = 0
        self.queries: list[str] = []
        self._expire = expire_first_query

    def __call__(self, request: httpx.Request) -> httpx.Response:
        if request.url.path == "/services/oauth2/token":
            self.token_calls += 1
            assert b"grant_type=client_credentials" in request.content
            return httpx.Response(200, json={"access_token": f"tok{self.token_calls}"})
        if request.url.path.endswith("/query"):
            if self._expire:
                self._expire = False
                return httpx.Response(401, json=[{"errorCode": "INVALID_SESSION_ID"}])
            q = request.url.params["q"]
            self.queries.append(q)
            if q.startswith("SELECT Id, AccountNumber"):
                if "ACC-404" in q:
                    return httpx.Response(200, json={"done": True, "records": []})
                return httpx.Response(
                    200,
                    json={
                        "done": True,
                        "records": [
                            {
                                "Id": "001X",
                                "AccountNumber": "ACC-001",
                                "Name": "Halden",
                                "Industry": "Transport",
                                "Website": "https://www.halden.com/",
                            }
                        ],
                    },
                )
            if q.startswith("SELECT Id, Name, Title"):
                return httpx.Response(
                    200,
                    json={
                        "done": True,
                        "records": [
                            {
                                "Id": "003X",
                                "Name": "Anna Okafor",
                                "Title": "VP of Sales",
                                "Email": "anna@halden.com",
                            }
                        ],
                    },
                )
            return httpx.Response(
                200,
                json={
                    "done": True,
                    "records": [
                        {
                            "Id": "006X",
                            "Name": "Halden deal",
                            "StageName": "Proposal/Price Quote",
                            "Amount": 72000.0,
                            "CloseDate": "2027-01-31",
                            "NextStep": None,
                            "LastModifiedDate": "2026-10-01T10:00:00.000+0000",
                        }
                    ],
                },
            )
        return httpx.Response(404)


def adapter(org: FakeOrg) -> SalesforceCRMAdapter:
    return SalesforceCRMAdapter(make_settings(), httpx.Client(transport=httpx.MockTransport(org)))


def test_snapshot_maps_salesforce_records() -> None:
    org = FakeOrg()
    snap = adapter(org).get_snapshot("ACC-001")
    assert snap.account.domain == "halden.com"
    assert snap.contacts[0].title == "VP of Sales"
    assert snap.opportunity is not None and snap.opportunity.amount == 72000.0
    assert org.token_calls == 1  # token cached across the three queries


def test_expired_session_reauthenticates_once() -> None:
    org = FakeOrg(expire_first_query=True)
    adapter(org).get_snapshot("ACC-001")
    assert org.token_calls == 2


def test_unknown_account_raises() -> None:
    with pytest.raises(AccountNotFoundError):
        adapter(FakeOrg()).get_snapshot("ACC-404")


def test_soql_injection_is_escaped() -> None:
    org = FakeOrg()
    with pytest.raises(AccountNotFoundError):
        adapter(org).get_snapshot("ACC-404' OR Name != '")
    assert "\\' OR Name != \\'" in org.queries[0]
    assert _soql_literal("a'b\\c") == "a\\'b\\\\c"


def test_auth_failure_does_not_leak_secret() -> None:
    def deny(request: httpx.Request) -> httpx.Response:
        return httpx.Response(400, json={"error": "invalid_client", "secret": "echo"})

    a = SalesforceCRMAdapter(make_settings(), httpx.Client(transport=httpx.MockTransport(deny)))
    with pytest.raises(SalesforceAuthError) as exc:
        a.get_snapshot("ACC-001")
    assert "secret" not in str(exc.value) and json.dumps({"secret": "echo"}) not in str(exc.value)
