"""Gmail as an email source (read-only scope), for the Email Extraction Agent only.

Threads are found by the customer's domain (from the CRM account's website):
    q = "(from:@acme.com OR to:@acme.com) newer_than:180d"
Each message's text/plain body is decoded and quoted history is stripped, so one email's
words are not attributed to the reply that quoted them.

Auth: `sca gmail-auth` runs the OAuth installed-app flow once and saves a refresh token to
.secrets/gmail-token.json (gitignored). On Cloud Run the same file is mounted read-only from
Secret Manager (SCA_GMAIL_TOKEN_FILE); the refresh token in it does not change.
"""

from __future__ import annotations

import base64
import contextlib
import re
from datetime import UTC, datetime
from email.utils import parseaddr
from pathlib import Path
from typing import Any

import httpx

from sca.shared.schemas import EmailMessage, EmailThread

SCOPES = ["https://www.googleapis.com/auth/gmail.readonly"]
API = "https://gmail.googleapis.com/gmail/v1/users/me"

_QUOTE_HEADER = re.compile(
    r"^(On .+wrote:|-{2,}\s*Original Message\s*-{2,}|From: .+|Sent from my .+)$", re.I | re.M
)


class GmailAuthError(RuntimeError):
    pass


def load_access_token(token_file: Path) -> str:
    """Refresh (if needed) and return an access token from the saved authorized-user file."""
    from google.auth.transport.requests import Request
    from google.oauth2.credentials import Credentials

    if not token_file.exists():
        raise GmailAuthError(f"no Gmail token at {token_file}: run `sca gmail-auth` first")
    creds = Credentials.from_authorized_user_file(str(token_file), SCOPES)  # type: ignore[no-untyped-call]
    if not creds.valid:
        creds.refresh(Request())
        # keep the fresh access token; a Secret Manager mount is read-only, which is fine
        with contextlib.suppress(OSError):
            token_file.write_text(creds.to_json())
    return str(creds.token)


def strip_quoted(body: str) -> str:
    """Drop quoted history: '>' lines and everything after 'On ... wrote:' style headers."""
    m = _QUOTE_HEADER.search(body)
    kept = body[: m.start()] if m else body
    lines = [ln for ln in kept.splitlines() if not ln.lstrip().startswith(">")]
    return "\n".join(lines).strip()


def _text_part(payload: dict[str, Any]) -> str:
    if payload.get("mimeType") == "text/plain" and payload.get("body", {}).get("data"):
        raw = payload["body"]["data"]
        return base64.urlsafe_b64decode(raw + "=" * (-len(raw) % 4)).decode("utf-8", "replace")
    for part in payload.get("parts", []) or []:
        text = _text_part(part)
        if text:
            return text
    return ""


def parse_message(msg: dict[str, Any], thread_id: str) -> EmailMessage | None:
    headers = {h["name"].lower(): h["value"] for h in msg.get("payload", {}).get("headers", [])}
    body = strip_quoted(_text_part(msg.get("payload", {})))
    if not body:
        return None  # HTML-only or empty: skipped rather than guessed at
    name, addr = parseaddr(headers.get("from", ""))
    return EmailMessage(
        id=msg["id"],
        thread_id=thread_id,
        sender_name=name or addr,
        sender_email=addr.lower(),
        sent_at=datetime.fromtimestamp(int(msg["internalDate"]) / 1000, tz=UTC),
        subject=headers.get("subject", ""),
        body=body,
    )


class GmailEmailSource:
    def __init__(
        self,
        token_file: Path,
        *,
        lookback_days: int = 180,
        max_threads: int = 20,
        client: httpx.Client | None = None,
        token_provider: Any = None,  # tests inject a lambda
    ) -> None:
        self._token_file = token_file
        self._lookback = lookback_days
        self._max = max_threads
        self._http = client or httpx.Client(base_url=API, timeout=30.0)
        self._token = token_provider or (lambda: load_access_token(self._token_file))

    def _get(self, path: str, **params: Any) -> dict[str, Any]:
        r = self._http.get(
            path, params=params, headers={"Authorization": f"Bearer {self._token()}"}
        )
        if r.status_code == 401:
            raise GmailAuthError("Gmail rejected the token: run `sca gmail-auth` again")
        r.raise_for_status()
        data: dict[str, Any] = r.json()
        return data

    def get_threads(self, account_key: str, domain: str | None = None) -> list[EmailThread]:
        if not domain:
            return []  # no website on the CRM account: nothing safe to search for
        d = domain.lower().removeprefix("www.")
        q = f"(from:@{d} OR to:@{d}) newer_than:{self._lookback}d"
        listing = self._get("/threads", q=q, maxResults=self._max)
        threads = []
        for t in listing.get("threads", []):
            full = self._get(f"/threads/{t['id']}", format="full")
            msgs = [m for m in (parse_message(x, t["id"]) for x in full.get("messages", [])) if m]
            if msgs:
                threads.append(
                    EmailThread(
                        id=t["id"],
                        account_key=account_key,
                        messages=sorted(msgs, key=lambda m: m.sent_at),
                    )
                )
        return threads

    def history_since(self, start_history_id: str) -> tuple[list[str], str]:
        """Sender addresses of messages added since `start_history_id`, and the new cursor."""
        senders: list[str] = []
        page: str | None = None
        latest = start_history_id
        while True:
            params: dict[str, Any] = {
                "startHistoryId": start_history_id,
                "historyTypes": "messageAdded",
            }
            if page:
                params["pageToken"] = page
            data = self._get("/history", **params)
            latest = str(data.get("historyId", latest))
            for h in data.get("history", []):
                for added in h.get("messagesAdded", []):
                    meta = self._get(
                        f"/messages/{added['message']['id']}",
                        format="metadata",
                        metadataHeaders="From",
                    )
                    hdrs = {
                        x["name"].lower(): x["value"]
                        for x in meta.get("payload", {}).get("headers", [])
                    }
                    senders.append(parseaddr(hdrs.get("from", ""))[1].lower())
            page = data.get("nextPageToken")
            if not page:
                return senders, latest

    def current_history_id(self) -> str:
        return str(self._get("/profile")["historyId"])


def run_oauth_flow(client_secrets: Path, token_file: Path) -> None:
    from google_auth_oauthlib.flow import InstalledAppFlow

    flow = InstalledAppFlow.from_client_secrets_file(str(client_secrets), SCOPES)
    creds = flow.run_local_server(port=0)
    token_file.parent.mkdir(parents=True, exist_ok=True)
    token_file.write_text(creds.to_json())
