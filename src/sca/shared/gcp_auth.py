"""Service-to-service auth on Cloud Run with Google-signed ID tokens (Phase 4).

Callers: `IdTokenAuth` attaches an ID token for the callee's URL (the audience) to every
request. On Cloud Run the token comes from the metadata server for the service's own service
account, so no secret is stored or shared. Tokens last an hour and are cached until five
minutes before expiry.

Callees: Cloud Run IAM is the cryptographic check. An agent or the event worker is deployed
without public access, and only named service accounts hold `roles/run.invoker` on it, so a
request without a valid, Google-signed token never reaches the container. `CallerCheck` then
re-checks the claims in the app (audience, expiry, and that the caller is a service account
we expect), so a mistaken IAM grant alone does not open the endpoint. It deliberately does
not verify the signature again: Cloud Run has done that, and it can strip the signature
before forwarding the token.
"""

from __future__ import annotations

import asyncio
import base64
import json
import threading
import time
from collections.abc import AsyncGenerator, Callable, Generator, Iterable
from typing import Any

import httpx

TokenFetcher = Callable[[str], str]
_REFRESH_MARGIN_S = 300


def jwt_claims(token: str) -> dict[str, Any]:
    """The payload of a JWT, without verifying it. Raises ValueError if it is not a JWT."""
    parts = token.split(".")
    if len(parts) < 2:
        raise ValueError("not a JWT")
    payload = parts[1] + "=" * (-len(parts[1]) % 4)
    try:
        claims = json.loads(base64.urlsafe_b64decode(payload))
    except (ValueError, UnicodeDecodeError) as exc:
        raise ValueError("JWT payload is not JSON") from exc
    if not isinstance(claims, dict):
        raise ValueError("JWT payload is not an object")
    return claims


def google_id_token(audience: str) -> str:
    """An ID token for `audience` from Application Default Credentials (metadata server)."""
    from google.auth.transport.requests import Request
    from google.oauth2 import id_token

    token: str = id_token.fetch_id_token(Request(), audience)  # type: ignore[no-untyped-call]
    return token


class IdTokenAuth(httpx.Auth):
    """httpx auth that sends `Authorization: Bearer <ID token for audience>`."""

    def __init__(self, audience: str, fetch: TokenFetcher = google_id_token) -> None:
        self._audience = audience.rstrip("/")
        self._fetch = fetch
        self._token: str | None = None
        self._expires = 0.0
        self._lock = threading.Lock()

    def _current(self) -> str | None:
        if self._token and time.time() < self._expires - _REFRESH_MARGIN_S:
            return self._token
        return None

    def _refresh(self) -> str:
        with self._lock:
            cached = self._current()
            if cached:
                return cached
            token = self._fetch(self._audience)
            try:
                self._expires = float(jwt_claims(token).get("exp", 0))
            except ValueError:
                self._expires = 0.0  # opaque token: fetch again next time
            self._token = token
            return token

    def sync_auth_flow(self, request: httpx.Request) -> Generator[httpx.Request, Any, None]:
        request.headers["Authorization"] = f"Bearer {self._current() or self._refresh()}"
        yield request

    async def async_auth_flow(self, request: httpx.Request) -> AsyncGenerator[httpx.Request, Any]:
        token = self._current() or await asyncio.to_thread(self._refresh)
        request.headers["Authorization"] = f"Bearer {token}"
        yield request


class CallerCheck:
    """Accepts a bearer ID token only for our audience, unexpired, from an allowed caller."""

    def __init__(self, audience: str, allowed_emails: Iterable[str]) -> None:
        self._audiences = {audience.rstrip("/"), audience.rstrip("/") + "/"}
        self._allowed = {e.strip().lower() for e in allowed_emails if e.strip()}

    def __call__(self, authorization: str | None) -> bool:
        if not self._allowed or not authorization:
            return False
        scheme, _, token = authorization.partition(" ")
        if scheme.lower() != "bearer" or not token:
            return False
        try:
            claims = jwt_claims(token.strip())
        except ValueError:
            return False
        aud = claims.get("aud")
        audiences = set(aud) if isinstance(aud, list) else {aud}
        if not audiences & self._audiences:
            return False
        if float(claims.get("exp", 0)) <= time.time():
            return False
        email = str(claims.get("email", "")).lower()
        return bool(claims.get("email_verified")) and email in self._allowed


def split_emails(value: str) -> list[str]:
    return [e.strip() for e in value.split(",") if e.strip()]
