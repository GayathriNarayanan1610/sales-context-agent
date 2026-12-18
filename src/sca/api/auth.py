"""Who is calling the API.

Two kinds of caller:
  - Service: `X-API-Key` (CLI, MCP server, CI). May pass a reviewer name in decisions,
    because a script acts on behalf of whoever ran it.
  - Reviewer: `Authorization: Bearer <Google ID token>` from the review UI. The token is
    verified (signature, audience = our OAuth client id, expiry, verified email) and the email
    must be on SCA_REVIEWER_EMAILS. The reviewer recorded on a decision is always this email;
    whatever name the request body claims is ignored.
"""

from __future__ import annotations

import hmac
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Literal

from fastapi import HTTPException


@dataclass(frozen=True)
class Principal:
    kind: Literal["service", "reviewer"]
    email: str | None = None
    name: str | None = None


TokenVerifier = Callable[[str, str], dict[str, Any]]


def google_verifier(token: str, audience: str) -> dict[str, Any]:
    from google.auth.transport import requests as g_requests
    from google.oauth2 import id_token

    info: dict[str, Any] = id_token.verify_oauth2_token(  # type: ignore[no-untyped-call]
        token, g_requests.Request(), audience
    )
    return info


class Authenticator:
    def __init__(
        self,
        *,
        api_keys: list[str],
        client_id: str | None,
        reviewers: list[str],
        verifier: TokenVerifier = google_verifier,
    ) -> None:
        self._keys = api_keys
        self._client_id = client_id
        self._reviewers = {r.lower() for r in reviewers}
        self._verify = verifier

    def __call__(self, api_key: str | None, authorization: str | None) -> Principal:
        if api_key is not None:
            if self._keys and any(hmac.compare_digest(api_key, k) for k in self._keys):
                return Principal("service")
            raise HTTPException(401, "invalid X-API-Key")
        if authorization and authorization.lower().startswith("bearer "):
            if not self._client_id:
                raise HTTPException(503, "Google sign-in is not configured (SCA_GOOGLE_CLIENT_ID)")
            try:
                info = self._verify(authorization[7:].strip(), self._client_id)
            except ValueError as exc:  # bad signature, wrong audience, expired
                raise HTTPException(401, "invalid or expired sign-in token") from exc
            email = str(info.get("email", "")).lower()
            if not info.get("email_verified") or not email:
                raise HTTPException(401, "Google account email is not verified")
            if email not in self._reviewers:
                raise HTTPException(403, f"{email} is not on the reviewer allowlist")
            return Principal("reviewer", email=email, name=info.get("name"))
        if not self._keys and not self._client_id:
            raise HTTPException(503, "API auth is not configured (SCA_API_KEYS / Google)")
        raise HTTPException(401, "sign in, or send X-API-Key")
