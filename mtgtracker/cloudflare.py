"""Cloudflare Access service tokens, minted for people's own agents.

A person's agent reaches the site through Cloudflare Access with a service
token (Client ID + secret). The app creates the token through Cloudflare's
API, keeps only its Client ID and token id (service_credentials), and shows
the secret once. Revoking deletes the token there too.

Config (env): CF_API_TOKEN, an API token limited to "Account > Access:
Service Tokens > Edit", and CF_ACCOUNT_ID. In dev mode, with neither set, a
local fake issuer makes Client IDs that work with X-Dev-Service, so the flow
can be tried without Cloudflare. The token and secrets never appear in
errors or logs.
"""

from __future__ import annotations

import os
import secrets
from dataclasses import dataclass

import httpx

API = "https://api.cloudflare.com/client/v4"
DURATION = "8760h"  # a year; the person makes a new one after that


class IssuerError(Exception):
    """Cloudflare refused or couldn't be reached. The message is safe to show."""


@dataclass(frozen=True)
class Issued:
    token_id: str
    client_id: str
    client_secret: str
    expires_at: str | None


class CloudflareIssuer:
    kind = "cloudflare"

    def __init__(self, api_token: str, account_id: str, *, timeout: float = 20.0):
        self._token = api_token
        self._account = account_id
        self._timeout = timeout

    def __repr__(self) -> str:  # never the API token
        return f"CloudflareIssuer(account_id={self._account!r})"

    def _request(self, method: str, path: str, **kwargs) -> dict:
        url = f"{API}/accounts/{self._account}/access/service_tokens{path}"
        try:
            with httpx.Client(timeout=self._timeout) as client:
                headers = {"Authorization": f"Bearer {self._token}"}
                resp = client.request(method, url, headers=headers, **kwargs)
        except httpx.HTTPError as exc:
            raise IssuerError("Couldn't reach Cloudflare") from exc
        try:
            body = resp.json()
        except ValueError:
            body = {}
        if resp.status_code >= 400 or not body.get("success", False):
            errors = body.get("errors") if isinstance(body, dict) else None
            detail = "; ".join(str(e.get("message", "")) for e in errors or [] if isinstance(e, dict))
            raise IssuerError(f"Cloudflare refused ({resp.status_code}){': ' + detail if detail else ''}")
        return body.get("result") or {}

    def create(self, name: str) -> Issued:
        result = self._request("POST", "", json={"name": name, "duration": DURATION})
        try:
            return Issued(token_id=str(result["id"]), client_id=str(result["client_id"]),
                          client_secret=str(result["client_secret"]), expires_at=result.get("expires_at"))
        except KeyError as exc:
            raise IssuerError("Cloudflare's answer was missing the token") from exc

    def delete(self, token_id: str) -> None:
        self._request("DELETE", f"/{token_id}")


class DevIssuer:
    """Local stand-in: the Client ID works with X-Dev-Service on a dev server."""

    kind = "dev"

    def create(self, name: str) -> Issued:
        return Issued(token_id=f"dev-{secrets.token_hex(8)}", client_id=f"{secrets.token_hex(16)}.access",
                      client_secret="dev-mode-only-no-secret", expires_at=None)

    def delete(self, token_id: str) -> None:
        pass


Issuer = CloudflareIssuer | DevIssuer


def issuer_from_env(mode: str, environ=None) -> Issuer | None:
    """Cloudflare when configured (in cloudflare mode), the fake in dev mode,
    else None (agent credentials aren't set up)."""
    environ = os.environ if environ is None else environ
    token = (environ.get("CF_API_TOKEN") or "").strip()
    account = (environ.get("CF_ACCOUNT_ID") or "").strip()
    if mode == "cloudflare" and token and account:
        return CloudflareIssuer(token, account)
    if mode == "dev":
        return DevIssuer()
    return None
