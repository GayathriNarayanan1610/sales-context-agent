"""Gmail source against a fake Gmail API (no Google account needed)."""

from __future__ import annotations

import base64
from typing import Any

import httpx

from sca.agents.email_extraction.gmail import GmailEmailSource, strip_quoted

TOKEN = "ya29.test"  # noqa: S105


def b64(text: str) -> str:
    return base64.urlsafe_b64encode(text.encode()).decode().rstrip("=")


def message(
    mid: str, sender: str, when_ms: int, body: str, *, html_only: bool = False
) -> dict[str, Any]:
    part = {"mimeType": "text/html" if html_only else "text/plain", "body": {"data": b64(body)}}
    return {
        "id": mid,
        "internalDate": str(when_ms),
        "payload": {
            "mimeType": "multipart/alternative",
            "headers": [{"name": "From", "value": sender}, {"name": "Subject", "value": "Pricing"}],
            "parts": [part],
        },
    }


class FakeGmail:
    def __init__(self) -> None:
        self.queries: list[str] = []

    def __call__(self, req: httpx.Request) -> httpx.Response:
        assert req.headers["Authorization"] == f"Bearer {TOKEN}"
        path = req.url.path
        if path.endswith("/threads"):
            self.queries.append(req.url.params["q"])
            return httpx.Response(200, json={"threads": [{"id": "t1"}]})
        if path.endswith("/threads/t1"):
            return httpx.Response(
                200,
                json={
                    "messages": [
                        message(
                            "m2",
                            "Anna Okafor <anna@halden.com>",
                            2_000_000_000_000,
                            "Budget is approved.\n\nOn Mon, Priya wrote:\n> what is the budget?",
                        ),
                        message("m1", "Priya <priya@northwind.io>", 1_900_000_000_000, "Hi Anna"),
                        message(
                            "m3",
                            "Anna <anna@halden.com>",
                            2_100_000_000_000,
                            "<p>hi</p>",
                            html_only=True,
                        ),
                    ]
                },
            )
        return httpx.Response(404)


def source(fake: FakeGmail) -> GmailEmailSource:
    client = httpx.Client(
        base_url="https://gmail.test/v1/users/me", transport=httpx.MockTransport(fake)
    )
    return GmailEmailSource(token_file=None, client=client, token_provider=lambda: TOKEN)  # type: ignore[arg-type]


def test_threads_are_found_by_domain_sorted_and_cleaned() -> None:
    fake = FakeGmail()
    (thread,) = source(fake).get_threads("ACC-001", "www.halden.com")
    assert fake.queries == ["(from:@halden.com OR to:@halden.com) newer_than:180d"]
    assert [m.id for m in thread.messages] == ["m1", "m2"]  # oldest first, HTML-only skipped
    assert thread.messages[1].body == "Budget is approved."  # quoted history removed
    assert thread.messages[1].sender_email == "anna@halden.com"


def test_no_domain_means_no_search() -> None:
    fake = FakeGmail()
    assert source(fake).get_threads("ACC-001", None) == []
    assert fake.queries == []


def test_strip_quoted_handles_common_reply_formats() -> None:
    assert strip_quoted("Yes.\n-----Original Message-----\nFrom: x") == "Yes."
    assert strip_quoted("Agreed.\n> earlier text\nThanks") == "Agreed.\nThanks"
