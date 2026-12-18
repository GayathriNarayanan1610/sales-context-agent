"""CRM access. The CRM Agent is the only component that holds Salesforce credentials.

`MockCRMAdapter` reads the golden-set fixtures so tests and CI never touch a live org.
`SalesforceCRMAdapter` talks to the REST API with the OAuth 2.0 client credentials flow
(External Client App + Run As user). Writes arrive in Phase 2 behind the approval gate.
"""

from __future__ import annotations

import json
import logging
import time
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any, ClassVar, Protocol

import httpx

from sca.config import Settings
from sca.shared.schemas import Account, Contact, CRMSnapshot, Opportunity

log = logging.getLogger(__name__)


class AccountNotFoundError(LookupError):
    pass


class CRMAdapter(Protocol):
    def get_snapshot(self, account_key: str) -> CRMSnapshot: ...

    def list_account_keys(self) -> list[str]: ...

    # write path (used only by CRMWriter, after human approval)
    def get_field(self, sobject: str, record_id: str, field: str) -> Any: ...

    def update(self, sobject: str, record_id: str, fields: dict[str, Any]) -> None: ...

    def create(self, sobject: str, fields: dict[str, Any]) -> str: ...

    # event routing (watchers and the worker)
    def find_account_key_by_domain(self, domain: str) -> str | None: ...


# --------------------------------------------------------------------------- mock


class MockCRMAdapter:
    """Serves CRM data from `evals/golden/<KEY>.json` -> the "crm" block.

    Writes go to an in-memory overlay (never to the fixture files), and later snapshots
    reflect them, so approval and idempotency flows can be tested end to end offline.
    """

    _FIELD_MAP: ClassVar[dict[tuple[str, str], str]] = {
        ("Opportunity", "CloseDate"): "close_date",
        ("Opportunity", "Amount"): "amount",
        ("Contact", "Title"): "title",
    }

    def __init__(self, golden_dir: Path) -> None:
        self._dir = golden_dir
        self._overlay: dict[tuple[str, str], dict[str, Any]] = {}
        self._created: dict[str, list[dict[str, Any]]] = {}  # account id -> new contacts
        self.writes: list[tuple[str, str, dict[str, Any]]] = []  # for tests

    def list_account_keys(self) -> list[str]:
        return sorted(p.stem for p in self._dir.glob("ACC-*.json"))

    def find_account_key_by_domain(self, domain: str) -> str | None:
        d = domain.lower().removeprefix("www.")
        for key in self.list_account_keys():
            if (self._raw(key)["account"].get("domain") or "").lower() == d:
                return key
        return None

    def _raw(self, account_key: str) -> dict[str, Any]:
        path = self._dir / f"{account_key}.json"
        if not path.exists():
            raise AccountNotFoundError(account_key)
        crm: dict[str, Any] = json.loads(path.read_text())["crm"]
        return crm

    def get_snapshot(self, account_key: str) -> CRMSnapshot:
        crm = self._raw(account_key)
        opp = crm["opportunity"]
        if opp:
            for (sobj, field), key in self._FIELD_MAP.items():
                if sobj == "Opportunity" and field in self._overlay.get((sobj, opp["id"]), {}):
                    opp[key] = self._overlay[(sobj, opp["id"])][field]
        for c in crm["contacts"]:
            if "Title" in self._overlay.get(("Contact", c["id"]), {}):
                c["title"] = self._overlay[("Contact", c["id"])]["Title"]
        crm["contacts"] += self._created.get(crm["account"]["id"], [])
        return CRMSnapshot.model_validate({**crm, "fetched_at": datetime.now(UTC)})

    def _find(self, sobject: str, record_id: str) -> dict[str, Any]:
        for p in self._dir.glob("ACC-*.json"):
            crm = json.loads(p.read_text())["crm"]
            if sobject == "Opportunity" and crm["opportunity"]["id"] == record_id:
                rec: dict[str, Any] = crm["opportunity"]
                return rec
            if sobject == "Contact":
                for c in crm["contacts"]:
                    if c["id"] == record_id:
                        return dict(c)
        raise AccountNotFoundError(f"{sobject} {record_id}")

    def get_field(self, sobject: str, record_id: str, field: str) -> Any:
        overlay = self._overlay.get((sobject, record_id), {})
        if field in overlay:
            return overlay[field]
        return self._find(sobject, record_id).get(self._FIELD_MAP[(sobject, field)])

    def update(self, sobject: str, record_id: str, fields: dict[str, Any]) -> None:
        self._find(sobject, record_id)  # raises if unknown
        self._overlay.setdefault((sobject, record_id), {}).update(fields)
        self.writes.append(("update", f"{sobject}.{record_id}", fields))

    def create(self, sobject: str, fields: dict[str, Any]) -> str:
        new_id = f"003NEW{len(self.writes):09d}"
        name = f"{fields.get('FirstName', '')} {fields['LastName']}".strip()
        self._created.setdefault(fields["AccountId"], []).append(
            {"id": new_id, "name": name, "title": fields.get("Title"), "email": None}
        )
        self.writes.append(("create", sobject, fields))
        return new_id


# --------------------------------------------------------------------- salesforce


class SalesforceAuthError(RuntimeError):
    pass


class SalesforceCRMAdapter:
    """Read path for Phase 1. Accounts are matched on the standard AccountNumber field."""

    def __init__(self, settings: Settings, client: httpx.Client | None = None) -> None:
        if not (settings.sf_domain and settings.sf_client_id and settings.sf_client_secret):
            raise ValueError(
                "SCA_SF_DOMAIN, SCA_SF_CLIENT_ID and SCA_SF_CLIENT_SECRET are required"
            )
        self._settings = settings
        domain = (
            settings.sf_domain.strip()
            .strip("\"'")
            .removeprefix("https://")
            .removeprefix("http://")
            .rstrip("/")
        )
        if not domain.endswith(".my.salesforce.com"):
            raise ValueError(
                f"SCA_SF_DOMAIN should look like <name>.my.salesforce.com, got {domain!r}"
            )
        self._base = f"https://{domain}"
        self._http = client or httpx.Client(timeout=30.0)
        self._token: str | None = None
        self._token_expiry = 0.0

    # ---- auth

    def _access_token(self) -> str:
        if self._token and time.monotonic() < self._token_expiry:
            return self._token
        s = self._settings
        assert s.sf_client_id and s.sf_client_secret
        try:
            resp = self._http.post(
                f"{self._base}/services/oauth2/token",
                data={
                    "grant_type": "client_credentials",
                    "client_id": s.sf_client_id.get_secret_value(),
                    "client_secret": s.sf_client_secret.get_secret_value(),
                },
            )
        except httpx.ConnectError as exc:
            raise SalesforceAuthError(
                f"cannot reach {self._base}: check SCA_SF_DOMAIN and your network"
            ) from exc
        if resp.status_code != 200:
            # never log the body of a token request beyond the error code
            raise SalesforceAuthError(f"token request failed: HTTP {resp.status_code}")
        self._token = str(resp.json()["access_token"])
        # client-credentials tokens follow the org session timeout; refresh conservatively
        self._token_expiry = time.monotonic() + 15 * 60
        return self._token

    def _request(self, method: str, path: str, **kwargs: Any) -> httpx.Response:
        for attempt in (1, 2):
            resp = self._http.request(
                method,
                f"{self._base}/services/data/{self._settings.sf_api_version}{path}",
                headers={"Authorization": f"Bearer {self._access_token()}"},
                **kwargs,
            )
            if resp.status_code == 401 and attempt == 1:
                self._token = None  # expired session: re-auth once
                continue
            if resp.status_code >= 400:
                raise httpx.HTTPStatusError(
                    f"Salesforce {method} {path} -> {resp.status_code}: {resp.text[:300]}",
                    request=resp.request,
                    response=resp,
                )
            return resp
        raise AssertionError("unreachable")

    def query(self, soql: str) -> list[dict[str, Any]]:
        records: list[dict[str, Any]] = []
        resp = self._request("GET", "/query", params={"q": soql})
        body = resp.json()
        records.extend(body["records"])
        while not body.get("done", True):
            next_url = body["nextRecordsUrl"].split(f"/{self._settings.sf_api_version}", 1)[1]
            body = self._request("GET", next_url).json()
            records.extend(body["records"])
        return records

    # ---- reads

    def list_account_keys(self) -> list[str]:
        rows = self.query("SELECT AccountNumber FROM Account WHERE AccountNumber LIKE 'ACC-%'")
        return sorted(r["AccountNumber"] for r in rows)

    def get_snapshot(self, account_key: str) -> CRMSnapshot:
        key = _soql_literal(account_key)
        # SOQL has no bind parameters over REST; values are escaped by _soql_literal or are
        # Salesforce Ids returned by the API itself.
        acc_rows = self.query(
            f"SELECT Id, AccountNumber, Name, Industry, Website FROM Account "  # noqa: S608
            f"WHERE AccountNumber = '{key}' LIMIT 1"
        )
        if not acc_rows:
            raise AccountNotFoundError(account_key)
        a = acc_rows[0]
        contacts = self.query(
            f"SELECT Id, Name, Title, Email FROM Contact WHERE AccountId = '{a['Id']}'"  # noqa: S608
        )
        opps = self.query(
            "SELECT Id, Name, StageName, Amount, CloseDate, NextStep, LastModifiedDate "  # noqa: S608
            f"FROM Opportunity WHERE AccountId = '{a['Id']}' AND IsClosed = false "
            "ORDER BY Amount DESC NULLS LAST LIMIT 1"
        )
        return CRMSnapshot(
            account=Account(
                id=a["Id"],
                key=a["AccountNumber"],
                name=a["Name"],
                industry=a.get("Industry"),
                domain=_domain(a.get("Website")),
            ),
            contacts=[
                Contact(id=c["Id"], name=c["Name"], title=c.get("Title"), email=c.get("Email"))
                for c in contacts
            ],
            opportunity=_opportunity(opps[0]) if opps else None,
            fetched_at=datetime.now(UTC),
        )

    def find_account_key_by_domain(self, domain: str) -> str | None:
        d = _soql_literal(domain.lower().removeprefix("www."))
        rows = self.query(
            f"SELECT AccountNumber FROM Account WHERE Website LIKE '%{d}%' "  # noqa: S608
            "AND AccountNumber != null LIMIT 1"
        )
        return str(rows[0]["AccountNumber"]) if rows else None

    def changed_since(self, since_iso: str) -> list[tuple[str, str]]:
        """(AccountNumber, LastModifiedDate) of open opportunities changed after `since_iso`."""
        rows = self.query(
            "SELECT Account.AccountNumber, LastModifiedDate FROM Opportunity "  # noqa: S608
            f"WHERE LastModifiedDate > {_soql_datetime(since_iso)} AND IsClosed = false "
            "ORDER BY LastModifiedDate"
        )
        return [
            (r["Account"]["AccountNumber"], r["LastModifiedDate"])
            for r in rows
            if r.get("Account") and r["Account"].get("AccountNumber")
        ]

    # ---- writes (approved updates only) and seeding

    def get_field(self, sobject: str, record_id: str, field: str) -> Any:
        body = self._request(
            "GET", f"/sobjects/{sobject}/{record_id}", params={"fields": field}
        ).json()
        return body.get(field)

    def update(self, sobject: str, record_id: str, fields: dict[str, Any]) -> None:
        self._request("PATCH", f"/sobjects/{sobject}/{record_id}", json=fields)  # 204 on success

    def create(self, sobject: str, fields: dict[str, Any]) -> str:
        return str(self._request("POST", f"/sobjects/{sobject}", json=fields).json()["id"])


def _soql_datetime(value: str) -> str:
    """Validate an ISO timestamp for a SOQL datetime literal (unquoted in SOQL)."""
    dt = datetime.fromisoformat(value.replace("Z", "+00:00").replace("+0000", "+00:00"))
    return dt.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _soql_literal(value: str) -> str:
    """Escape a value for a single-quoted SOQL literal (prevents SOQL injection)."""
    return value.replace("\\", "\\\\").replace("'", "\\'")


def _domain(website: str | None) -> str | None:
    if not website:
        return None
    return website.removeprefix("https://").removeprefix("http://").removeprefix("www.").strip("/")


def _opportunity(o: dict[str, Any]) -> Opportunity:
    return Opportunity(
        id=o["Id"],
        name=o["Name"],
        stage=o["StageName"],
        amount=o.get("Amount"),
        close_date=date.fromisoformat(o["CloseDate"]) if o.get("CloseDate") else None,
        next_step=o.get("NextStep"),
        last_modified=datetime.fromisoformat(o["LastModifiedDate"].replace("+0000", "+00:00"))
        if o.get("LastModifiedDate")
        else None,
    )


def build_crm_adapter(settings: Settings) -> CRMAdapter:
    if settings.crm_mode == "salesforce":
        return SalesforceCRMAdapter(settings)
    return MockCRMAdapter(settings.golden_dir)
